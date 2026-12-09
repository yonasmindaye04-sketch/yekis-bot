"""The queue reminder sent to the admin chat twice a day.

The opportunistic batch alert only speaks when ten items are waiting and the
operator enabled it, so a queue of three waits forever in silence and a queue
of zero is invisible. This reminder reports the queue whatever its size, with
the same Approve and Reject buttons the batch alert carries, so a forgotten
queue takes seconds to clear instead of never.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, time
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.config import settings as default_settings
from app.models import CollectedPost, JobExecution, Opportunity, Publication
from app.services.alerts import build_batch_inline_keyboard
from app.services.morning_quote import resolve_zone

DIGEST_TASK = "admin:queue_digest"
PENDING_STATUSES = ("pending_review", "needs_review")


@dataclass(frozen=True)
class QueueSummary:
    """Everything the reminder reports, computed once from the database."""

    pending: list[Opportunity]
    by_classification: dict[str, int]
    by_category: dict[str, int]
    oldest_wait: str
    collected_today: int
    rejected_today: int
    published_today: int
    last_published_at: datetime | None


def _count(db: Session, model: Any, *conditions: Any) -> int:
    statement = select(func.count()).select_from(model)
    for condition in conditions:
        statement = statement.where(condition)
    return int(db.scalar(statement) or 0)


def _pending_opportunities(db: Session) -> list[Opportunity]:
    statement = (
        select(Opportunity)
        .where(Opportunity.review_status.in_(PENDING_STATUSES))
        .where(Opportunity.classification != "closed_or_filled_job")
        .where(Opportunity.quarantined.is_(False))
        .order_by(Opportunity.id.desc())
    )
    return list(db.scalars(statement).all())


def _humanise_age(moment: datetime | None, now: datetime) -> str:
    if moment is None:
        return "unknown"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = max(0, int((now - moment).total_seconds()))
    days, rest = divmod(seconds, 86_400)
    hours = rest // 3_600
    if days:
        return f"{days}d {hours}h"
    minutes = rest // 60
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def build_summary(
    db: Session, *, now: datetime, settings: Settings = default_settings
) -> QueueSummary:
    zone = resolve_zone(settings.morning_quote_timezone)
    local_now = now.astimezone(zone)
    day_start = datetime.combine(local_now.date(), time.min, tzinfo=zone).astimezone(UTC)

    pending = _pending_opportunities(db)
    by_classification = Counter(
        (opportunity.classification or "unknown") for opportunity in pending
    )
    by_category = Counter(
        (opportunity.category or "unclassified") for opportunity in pending
    )
    oldest = min(
        (opportunity.created_at for opportunity in pending if opportunity.created_at),
        default=None,
    )
    last_published = db.scalar(select(func.max(Publication.published_at)))

    return QueueSummary(
        pending=pending,
        by_classification=dict(by_classification.most_common()),
        by_category=dict(by_category.most_common(3)),
        oldest_wait=_humanise_age(oldest, now),
        collected_today=_count(
            db, CollectedPost, CollectedPost.collected_at >= day_start
        ),
        rejected_today=_count(
            db,
            Opportunity,
            Opportunity.review_status == "rejected",
            Opportunity.approved_at >= day_start,
        ),
        published_today=_count(
            db, Publication, Publication.published_at >= day_start
        ),
        last_published_at=last_published,
    )


def format_digest(
    summary: QueueSummary,
    *,
    now: datetime,
    settings: Settings = default_settings,
) -> str:
    zone = resolve_zone(settings.morning_quote_timezone)
    local_now = now.astimezone(zone)
    stamp = local_now.strftime("%a %d %b %Y, %H:%M")
    label = local_now.tzname() or zone.key
    lines = [f"QUEUE REMINDER - {stamp} {label}", ""]

    waiting = len(summary.pending)
    if waiting:
        lines.append(f"Waiting for a decision: {waiting} posts")
        for name, count in summary.by_classification.items():
            lines.append(f"  {name:<28} {count}")
        if summary.by_category:
            categories = ", ".join(
                f"{name} ({count})" for name, count in summary.by_category.items()
            )
            lines.append(f"Categories: {categories}")
        lines.append(f"Oldest waits {summary.oldest_wait}")
        lines.append("")
        for opportunity in summary.pending[: settings.queue_digest_max_buttons]:
            title = (opportunity.title or "untitled").strip()[:70]
            category = opportunity.category or "no category"
            lines.append(f"  #{opportunity.id}  {title} ({category})")
    else:
        lines.append("Waiting for a decision: 0 posts")
        lines.append("Nothing is stuck.")

    lines.append("")
    lines.append("Today:")
    lines.append(f"  collected      {summary.collected_today}")
    lines.append(f"  rejected       {summary.rejected_today}")
    lines.append(f"  published      {summary.published_today}")
    lines.append(f"  still waiting  {waiting}")
    if summary.last_published_at is not None:
        moment = summary.last_published_at
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        stamp = moment.astimezone(zone).strftime("%Y-%m-%d %H:%M")
        lines.append("")
        lines.append(f"Last published: {stamp}")

    lines.append("")
    console = settings.admin_console_url.rstrip("/")
    lines.append(f"Mission Control: {console}/admin/")
    if waiting:
        lines.append("Use the buttons below to clear the queue.")
    return "\n".join(lines)


def build_keyboard(
    summary: QueueSummary, settings: Settings = default_settings
) -> dict:
    items = summary.pending[: settings.queue_digest_max_buttons]
    return build_batch_inline_keyboard(items, settings.admin_console_url)


def send_digest(
    db: Session,
    settings: Settings = default_settings,
    *,
    now: datetime | None = None,
    slot: str = "morning",
    force: bool = False,
) -> dict:
    """Deliver one reminder. Returns what happened, never raises on transport."""
    now = now or datetime.now(UTC)
    chat_id = settings.admin_alert_chat_id
    token = settings.telegram_bot_token
    if not chat_id or not token:
        return {"sent": False, "reason": "not_configured"}

    zone = resolve_zone(settings.morning_quote_timezone)
    local_date = now.astimezone(zone).date().isoformat()
    key = f"{DIGEST_TASK}:{slot}:{local_date}"
    if not force:
        existing = db.scalar(
            select(JobExecution.id).where(JobExecution.idempotency_key == key)
        )
        if existing is not None:
            return {"sent": False, "reason": "already_sent", "key": key}

    summary = build_summary(db, now=now, settings=settings)
    text = format_digest(summary, now=now, settings=settings)
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
        "reply_markup": build_keyboard(summary, settings),
    }
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.post(url, json=payload)
    except Exception as exc:  # noqa: BLE001
        return {"sent": False, "reason": "transport_error", "error": str(exc)}
    if response.status_code != 200:
        return {
            "sent": False,
            "reason": "telegram_error",
            "status": response.status_code,
            "body": response.text[:200],
        }

    db.add(
        JobExecution(
            task_name=DIGEST_TASK,
            idempotency_key=key,
            status="succeeded",
            attempts=1,
            payload={"slot": slot, "local_date": local_date},
            result={"pending": len(summary.pending)},
            started_at=now,
            finished_at=now,
        )
    )
    db.commit()
    return {
        "sent": True,
        "key": key,
        "pending": len(summary.pending),
        "collected_today": summary.collected_today,
        "text": text,
    }
