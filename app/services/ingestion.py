"""Reusable ingestion pipeline.

The HTTP router, the Telegram collector, and the background worker all call
``ingest_post`` so deduplication, extraction, and classification cannot drift
between entry points.

Every ingested post is classified before it reaches the review queue. The
classification is stored on the opportunity, and the initial review status
follows from it:

* a publishable candidate starts in ``pending_review``;
* an uncertain post starts in ``needs_review``;
* clearly non-job content is rejected automatically and kept for audit;
* unsafe content is quarantined for a human and can never be published.
"""

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import CollectedPost, Opportunity, Source
from app.services.classification.pipeline import (
    DECISION_AUTO_REJECT,
    DECISION_QUARANTINE,
    ClassificationResult,
    classify_post,
)
from app.services.classification.taxonomy import PUBLISHABLE_SET, UNCERTAIN_SET
from app.services.extractor import ExtractedOpportunity
from app.services.llm.base import ExtractionProvider
from app.services.llm.orchestrator import extract_with_provider


class IngestionError(Exception):
    """Base class for expected ingestion failures."""

    code = "ingestion_error"
    status_code = 400


class SourceNotFoundError(IngestionError):
    code = "source_not_found"
    status_code = 404


class SourceInactiveError(IngestionError):
    code = "source_inactive"
    status_code = 409


class DuplicatePostError(IngestionError):
    code = "duplicate_post"
    status_code = 409


class PostTooOldError(IngestionError):
    """The post was published long ago and cannot be acted on any more.

    This is not a failure: the collector skips the post, advances its
    checkpoint and moves on. A channel whose history reaches back years
    would otherwise fill the review queue with posts from the previous
    decade.
    """

    code = "post_too_old"
    status_code = 409


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _build_opportunity(
    post: CollectedPost, extracted: ExtractedOpportunity, extraction_method: str
) -> Opportunity:
    return Opportunity(
        collected_post_id=post.id,
        opportunity_type=extracted.opportunity_type,
        title=extracted.title,
        client_name=extracted.client_name,
        category=extracted.category,
        skills=extracted.skills,
        budget_amount=extracted.budget_amount,
        budget_currency=extracted.budget_currency,
        duration=extracted.duration,
        remote=extracted.remote,
        description=extracted.description,
        quality_score=extracted.quality_score,
        risk_flags=extracted.risk_flags,
        risk_score=extracted.risk_score,
        review_status="needs_review" if extracted.risk_flags else "pending_review",
        extraction_method=extraction_method,
    )


def _apply_classification(
    opportunity: Opportunity, result: ClassificationResult
) -> Opportunity:
    """Store the classification verdict and derive the initial review status."""
    from app.services.autonomy import apply_classification

    apply_classification(opportunity, result)

    if result.decision == DECISION_QUARANTINE:
        opportunity.review_status = "needs_review"
        opportunity.quarantined = True
        opportunity.approval_method = "auto"
        opportunity.approval_reason = "; ".join(result.rejection_reasons) or (
            "Quarantined by the deterministic risk engine."
        )
    elif result.decision == DECISION_AUTO_REJECT:
        opportunity.review_status = "rejected"
        opportunity.approval_method = "auto"
        opportunity.approval_reason = "; ".join(result.rejection_reasons) or (
            "The post is not a publishable freelance or contract opportunity."
        )
    elif result.classification in UNCERTAIN_SET:
        opportunity.review_status = "needs_review"
    elif result.classification in PUBLISHABLE_SET:
        opportunity.review_status = "pending_review"
    return opportunity


def ingest_post(
    db: Session,
    *,
    source_id: int,
    external_id: str,
    original_text: str,
    original_url: str | None = None,
    published_at: datetime | None = None,
    max_age_days: int | None = None,
    require_active_source: bool = True,
    extracted: ExtractedOpportunity | None = None,
    provider: ExtractionProvider | None = None,
) -> tuple[Opportunity, bool]:
    """Persist one collected post and its opportunity.

    Returns ``(opportunity, created)``. A duplicate ``(source_id, external_id)``
    raises :class:`DuplicatePostError`; the collector catches it and treats the
    post as already handled. The pre-check is only a fast path: the unique
    constraint is the real guarantee, and an IntegrityError is translated into
    the same typed error instead of leaking a 500.

    ``published_at`` is the date the post was published in the channel. When
    ``max_age_days`` is given and the post is older than that, a
    :class:`PostTooOldError` is raised before any work is done: the post is
    never stored, never extracted and never queued for review.
    """

    source = db.get(Source, source_id)
    if source is None:
        raise SourceNotFoundError(f"Source {source_id} not found")
    if require_active_source and not source.is_active:
        raise SourceInactiveError(f"Source {source_id} is inactive")

    if max_age_days and published_at is not None:
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=UTC)
        if published_at < datetime.now(UTC) - timedelta(days=max_age_days):
            raise PostTooOldError(
                f"Post {external_id} was published on {published_at.date().isoformat()} "
                f"and is older than {max_age_days} days."
            )

    existing = db.scalar(
        select(CollectedPost.id).where(
            CollectedPost.source_id == source_id,
            CollectedPost.external_id == external_id,
        )
    )
    if existing is not None:
        raise DuplicatePostError(f"Post {external_id} already ingested for source {source_id}")

    if extracted is None:
        # The model call can take minutes, and it used to run with a flushed
        # row holding a transaction open. The database killed that connection
        # (idle in transaction) and the post was lost. Close the transaction
        # here (a rollback would silently drop work the caller had staged)
        # and keep only the insertion transactional.
        db.commit()
        extracted, extraction_method = extract_with_provider(
            original_text, provider=provider
        )
    else:
        extraction_method = "rules"

    post = CollectedPost(
        source_id=source_id,
        external_id=external_id,
        original_text=original_text,
        original_url=original_url,
        content_hash=content_hash(original_text),
        published_at=published_at,
    )
    db.add(post)
    try:
        db.flush()
        opportunity = _build_opportunity(post, extracted, extraction_method)
        db.add(opportunity)
        db.flush()
        # The AI stage runs in the background worker: a model call must never
        # block ingestion. The deterministic stage is fast and always runs.
        classification = classify_post(original_text, use_ai=False)
        _apply_classification(opportunity, classification)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise DuplicatePostError(
            f"Post {external_id} already ingested for source {source_id}"
        ) from exc
    except Exception:
        db.rollback()
        raise

    db.refresh(opportunity)
    return opportunity, True
