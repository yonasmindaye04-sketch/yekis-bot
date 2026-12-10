"""Tell the admin what a collection cycle just found, while it is fresh.

The queue reminder speaks twice a day. Between those two messages a post can
sit in the database for hours before anyone hears about it, and a run that
collected nothing looks exactly like a run that collected ten. The collector
now runs in short cycles, so it reports what it stored, on the spot, with the
same Approve and Reject buttons.

The cursor is the last report, not a fixed window: a cycle that finds nothing
stays silent, and whatever arrives while the report is throttled is carried
into the next one instead of being skipped.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.config import settings as default_settings
from app.models import JobExecution, Opportunity, Publication
from app.services.morning_quote import resolve_zone
from app.services.queue_digest import PENDING_STATUSES, build_keyboard, build_summary

FRESH_TASK = "admin:fresh_report"
#: How far back the very first report looks. A deployment that has been
#: collecting for weeks must not replay its whole history into the chat.
FIRST_REPORT_WINDOW = timedelta(hours=1)


@dataclass(frozen=True)
class FreshReport:
    """The posts stored since the previous report, and the queue behind them."""

    posts: list[Opportunity]
    published_ids: set[int]
    waiting: int
    since: datetime


def last_report_at(db: Session) -> datetime | None:
    """When the previous report was delivered, or None on a fresh install."""
    return db.scalar(
        select(func.max(JobExecution.created_at)).where(JobExecution.task_name == FRESH_TASK)
    )


def _waiting_count(db: Session) -> int:
    """How many posts wait for a decision, however old they are.

    Only the number is needed here, and the queue can hold thousands of rows
    once the collector is keeping up: counting in the database keeps the
    report cheap enough to run in every cycle.
    """
    total = db.scalar(
        select(func.count())
        .select_from(Opportunity)
        .where(Opportunity.review_status.in_(PENDING_STATUSES))
        .where(Opportunity.quarantined.is_(False))
    )
    return int(total or 0)


def build_report(
    db: Session,
    *,
    since: datetime,
    now: datetime | None = None,
    settings: Settings = default_settings,
) -> FreshReport:
    now = now or datetime.now(UTC)
    cutoff = since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
    posts = list(
        db.scalars(
            select(Opportunity)
            .where(Opportunity.created_at > cutoff)
            .order_by(Opportunity.id.desc())
            .limit(settings.fresh_report_limit)
        ).all()
    )
    ids = [post.id for post in posts]
    published: set[int] = set()
    if ids:
        published = set(
            db.scalars(
                select(Publication.opportunity_id)
                .where(Publication.opportunity_id.in_(ids))
                .where(Publication.status == "published")
            ).all()
        )
    return FreshReport(
        posts=posts,
        published_ids=published,
        waiting=_waiting_count(db),
        since=cutoff,
    )


def _status(post: Opportunity, published_ids: set[int]) -> str:
    if post.id in published_ids:
        return "published"
    if post.review_status == "rejected":
        return "rejected"
    if post.review_status == "approved":
        return "approved, waiting to publish"
    if post.review_status == "quarantined" or post.quarantined:
        return "quarantined"
    return "waiting for review"


def format_report(
    report: FreshReport,
    *,
    now: datetime | None = None,
    settings: Settings = default_settings,
) -> str:
    """The message, plain text: no markdown, no emoji, no parsing surprises."""
    now = now or datetime.now(UTC)
    zone = resolve_zone(settings.morning_quote_timezone)
    local_now = now.astimezone(zone)
    stamp = local_now.strftime("%a %d %b %Y, %H:%M")
    label = local_now.tzname() or zone.key
    since = report.since.astimezone(zone).strftime("%H:%M")

    lines = [f"FRESH POSTS - {stamp} {label}", ""]
    count = len(report.posts)
    noun = "post" if count == 1 else "posts"
    lines.append(f"Collected {count} {noun} since {since}.")
    for post in report.posts:
        category = post.category or "no category"
        title = post.title if len(post.title) <= 70 else post.title[:67] + "..."
        lines.append(f"  #{post.id}  {title} ({category}) - {_status(post, report.published_ids)}")
    lines.append("")
    waiting = "post is" if report.waiting == 1 else "posts are"
    lines.append(f"Waiting for a decision: {report.waiting} {waiting} in the queue.")
    console = settings.admin_console_url.rstrip("/")
    lines.append(f"Mission Control: {console}/admin/")
    return "\n".join(lines)


def send_fresh_report(
    db: Session,
    settings: Settings = default_settings,
    *,
    now: datetime | None = None,
    since: datetime | None = None,
    force: bool = False,
) -> dict:
    """Deliver one fresh-post note. Never raises on a transport failure."""
    now = now or datetime.now(UTC)
    if not settings.fresh_report_enabled:
        return {"sent": False, "reason": "disabled"}
    chat_id = settings.admin_alert_chat_id
    token = settings.telegram_bot_token
    if not chat_id or not token:
        return {"sent": False, "reason": "not_configured"}

    cursor = since or last_report_at(db)
    if cursor is None:
        cursor = now - FIRST_REPORT_WINDOW
    if cursor.tzinfo is None:
        cursor = cursor.replace(tzinfo=UTC)

    interval = timedelta(minutes=max(settings.fresh_report_min_interval_minutes, 0))
    if not force and interval and now - cursor < interval:
        # Leave the cursor where it is so these posts are reported with the
        # next batch instead of being dropped.
        return {"sent": False, "reason": "too_soon"}

    report = build_report(db, since=cursor, now=now, settings=settings)
    if not report.posts:
        return {"sent": False, "reason": "nothing_new"}

    queue = _queue_view(db, now, settings)
    payload = {
        "chat_id": chat_id,
        "text": format_report(report, now=now, settings=settings),
        "disable_web_page_preview": True,
    }
    if queue.pending:
        payload["reply_markup"] = build_keyboard(queue, settings)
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
            task_name=FRESH_TASK,
            idempotency_key=f"{FRESH_TASK}:{now.isoformat()}",
            status="succeeded",
            attempts=1,
            payload={"since": cursor.isoformat()},
            result={"posts": len(report.posts)},
            created_at=now,
            started_at=now,
            finished_at=now,
        )
    )
    db.commit()
    return {
        "sent": True,
        "posts": len(report.posts),
        "waiting": report.waiting,
        "text": payload["text"],
    }


def _queue_view(db: Session, now: datetime, settings: Settings = default_settings):
    """The queue summary the shared keyboard builder expects."""
    return build_summary(db, now=now, settings=settings)
