"""Celery tasks. Thin wrappers around the testable job runner."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import CollectedPost, Opportunity
from app.services.ingestion import DuplicatePostError, ingest_post
from app.services.jobs import JobOutcome, run_job
from app.worker.celery_app import celery_app


def _ingest_work(
    db: Session, *, source_id: int, external_id: str, original_text: str,
    original_url: str | None,
) -> dict:
    try:
        opportunity, created = ingest_post(
            db,
            source_id=source_id,
            external_id=external_id,
            original_text=original_text,
            original_url=original_url,
        )
        return {"opportunity_id": opportunity.id, "created": created}
    except DuplicatePostError:
        # A replay after a transient failure is success, not a new row.
        existing = db.scalar(
            select(Opportunity)
            .join(CollectedPost, Opportunity.collected_post_id == CollectedPost.id)
            .where(
                CollectedPost.source_id == source_id,
                CollectedPost.external_id == external_id,
            )
        )
        if existing is None:
            raise
        return {"opportunity_id": existing.id, "created": False}


def ingest_job(
    db: Session,
    *,
    source_id: int,
    external_id: str,
    original_text: str,
    original_url: str | None = None,
    idempotency_key: str | None = None,
    max_attempts: int | None = None,
    sleep=None,
) -> JobOutcome:
    key = idempotency_key or f"ingest:{source_id}:{external_id}"
    kwargs = {
        "task_name": "yekis.ingest_post",
        "idempotency_key": key,
        "payload": {
            "source_id": source_id,
            "external_id": external_id,
            "original_url": original_url,
        },
        "fn": lambda: _ingest_work(
            db,
            source_id=source_id,
            external_id=external_id,
            original_text=original_text,
            original_url=original_url,
        ),
        "max_attempts": max_attempts,
    }
    if sleep is not None:
        kwargs["sleep"] = sleep
    return run_job(db, **kwargs)


def collect_job(
    db: Session,
    *,
    source_ids: list[int] | None = None,
    limit: int | None = None,
    idempotency_key: str | None = None,
    max_attempts: int | None = None,
) -> JobOutcome:
    from app.integrations.telegram.client import TelethonClient
    from app.integrations.telegram.collector import collect_sources

    if not settings.telegram_ready:
        return JobOutcome(
            status="skipped",
            attempts=0,
            value={"reason": "telegram_disabled_or_unconfigured"},
        )

    key = idempotency_key or f"collect:{datetime.now(UTC).strftime('%Y%m%d%H%M')}"

    # The collection phase is bounded so that a backlog of new posts can never
    # push the scheduled run past its job timeout: the publishing phase that
    # follows in the same run has to be reached even when collection is slow.
    budget = settings.collection_time_budget_seconds
    deadline = time.monotonic() + budget if budget > 0 else None

    async def _collect() -> list[dict]:
        client = TelethonClient()
        try:
            results = await collect_sources(
                db, client, source_ids=source_ids, limit=limit, deadline=deadline
            )
            return [asdict(result) for result in results]
        finally:
            await client.close()

    def work() -> dict:
        return {"sources": asyncio.run(_collect())}

    return run_job(
        db,
        task_name="yekis.collect_telegram",
        idempotency_key=key,
        fn=work,
        payload={"source_ids": source_ids, "limit": limit},
        max_attempts=max_attempts,
    )


def morning_quote_job(
    db: Session,
    *,
    now: datetime | None = None,
    settings_override=None,
    quote_client=None,
    poster=None,
) -> JobOutcome:
    """Deliver today's quote once, inside the local send window.

    The idempotency key is the local date, so a deployment that fires the same
    slot twice never posts the quote twice. The day is checked *before* the
    quote is fetched: a slot that posts first and only then finds the day done
    has already sent twice.
    """
    from app.models import JobExecution
    from app.services.morning_quote import plan_morning_quote, send_morning_quote

    effective = settings_override or settings
    plan = plan_morning_quote(now=now or datetime.now(UTC), settings=effective)

    # A run that sent nothing never writes a job row, so the day stays free for
    # the slot that actually delivers.
    if not plan.sends:
        return JobOutcome(status="succeeded", attempts=0, value=plan.as_value())

    delivered = db.scalar(
        select(JobExecution).where(
            JobExecution.idempotency_key == plan.local_key,
            JobExecution.status == "succeeded",
        )
    )
    if delivered is not None:
        return JobOutcome(
            status="succeeded",
            attempts=delivered.attempts,
            value=plan.as_value(("outcome", "already_delivered")),
            job_id=delivered.id,
        )

    def work() -> dict:
        intent = send_morning_quote(
            plan,
            settings=effective,
            quote_client=quote_client,
            poster=poster,
        )
        if intent.send_failed:
            # The runner records the exception type; this is the retry signal.
            reason = str(intent.value.get("error") or "morning quote send failed")
            raise RuntimeError(re.sub(r"^\w+(?:Error|Exception):\s*", "", reason))
        return intent.value

    return run_job(
        db,
        task_name="yekis.morning_quote",
        idempotency_key=plan.local_key,
        fn=work,
        payload={"local_date": plan.local_date},
        # A failed delivery is recorded against the local date and retried by
        # the next slot in the window, not with backoff inside this run.
        record_failure=True,
        max_attempts=1,
    )


@celery_app.task(bind=True, name="yekis.ingest_post")
def ingest_task(self, payload: dict) -> dict:
    with SessionLocal() as db:
        outcome = ingest_job(
            db,
            source_id=int(payload["source_id"]),
            external_id=str(payload["external_id"]),
            original_text=str(payload["original_text"]),
            original_url=payload.get("original_url"),
            idempotency_key=payload.get("idempotency_key"),
        )
    return {
        "status": outcome.status,
        "attempts": outcome.attempts,
        "value": outcome.value,
        "error": outcome.error,
        "job_id": outcome.job_id,
    }


@celery_app.task(bind=True, name="yekis.collect_telegram")
def collect_telegram_task(
    self, source_ids: list[int] | None = None, limit: int | None = None
) -> dict:
    task_id = getattr(getattr(self, "request", None), "id", None)
    key = f"collect:{task_id}" if task_id else None
    with SessionLocal() as db:
        outcome = collect_job(
            db,
            source_ids=source_ids,
            limit=limit,
            idempotency_key=key,
            max_attempts=settings.celery_task_max_retries,
        )
    return {
        "status": outcome.status,
        "attempts": outcome.attempts,
        "value": outcome.value,
        "error": outcome.error,
        "job_id": outcome.job_id,
    }


@celery_app.task(bind=True, name="yekis.morning_quote")
def morning_quote_task(self) -> dict:
    outcome = morning_quote_job(SessionLocal())
    return {
        "status": outcome.status,
        "attempts": outcome.attempts,
        "value": outcome.value,
        "error": outcome.error,
        "job_id": outcome.job_id,
    }


@celery_app.task(bind=True, name="yekis.publish_due")
def publish_due_task(self) -> dict:
    from app.integrations.telegram.publisher import TelethonPublisher
    from app.services.publishing import publish_due

    task_id = getattr(getattr(self, "request", None), "id", None)
    key = f"publish-due:{task_id}" if task_id else None

    with SessionLocal() as db:
        def work() -> dict:
            async def _publish():
                publisher = TelethonPublisher()
                try:
                    results = await publish_due(db, publisher=publisher, settings=settings)
                finally:
                    await publisher.close()
                return [
                    {"id": item.id, "status": item.status}
                    for item in results
                ]

            return {"publications": asyncio.run(_publish())}

        outcome = run_job(
            db,
            task_name="yekis.publish_due",
            idempotency_key=key or "publish-due",
            fn=work,
            payload=None,
            max_attempts=1,
        )
    return {
        "status": outcome.status,
        "attempts": outcome.attempts,
        "value": outcome.value,
        "error": outcome.error,
        "job_id": outcome.job_id,
    }


@celery_app.task(bind=True, name="yekis.autonomy_evaluate")
def autonomy_evaluate_task(self, limit: int = 50) -> dict:
    """Classify pending opportunities and apply the autonomy decision.

    This is where the AI classification stage runs: the model call must never
    block the ingestion request path.
    """
    from app.services.autonomy import evaluate_pending_opportunities

    task_id = getattr(getattr(self, "request", None), "id", None)
    key = f"autonomy-evaluate:{task_id}" if task_id else None

    with SessionLocal() as db:
        def work() -> dict:
            outcomes = evaluate_pending_opportunities(db, settings=settings, limit=limit)
            return {
                "evaluated": len(outcomes),
                "decisions": [outcome.decision for outcome in outcomes],
            }

        outcome = run_job(
            db,
            task_name="yekis.autonomy_evaluate",
            idempotency_key=key or "autonomy-evaluate",
            fn=work,
            payload={"limit": limit},
            max_attempts=1,
        )
    return {
        "status": outcome.status,
        "attempts": outcome.attempts,
        "value": outcome.value,
        "error": outcome.error,
        "job_id": outcome.job_id,
    }


@celery_app.task(bind=True, name="yekis.autonomous_publish")
def autonomous_publish_task(self, limit: int = 10) -> dict:
    """Publish eligible opportunities without human approval."""
    from app.integrations.telegram.publisher import TelethonPublisher
    from app.services.autonomy import run_autonomous_publish_cycle

    task_id = getattr(getattr(self, "request", None), "id", None)
    key = f"autonomous-publish:{task_id}" if task_id else None

    with SessionLocal() as db:
        def work() -> dict:
            async def _publish():
                publisher = TelethonPublisher()
                try:
                    return await run_autonomous_publish_cycle(
                        db, publisher=publisher, settings=settings, limit=limit
                    )
                finally:
                    await publisher.close()

            return asyncio.run(_publish())

        outcome = run_job(
            db,
            task_name="yekis.autonomous_publish",
            idempotency_key=key or "autonomous-publish",
            fn=work,
            payload={"limit": limit},
            max_attempts=1,
        )
    return {
        "status": outcome.status,
        "attempts": outcome.attempts,
        "value": outcome.value,
        "error": outcome.error,
        "job_id": outcome.job_id,
    }
