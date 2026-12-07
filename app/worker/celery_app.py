"""Celery application and beat schedule.

The broker is Redis. No task talks to Redis directly; all durable state lives
in PostgreSQL so a lost broker message cannot lose an accepted job.
"""

from datetime import UTC, datetime, timedelta

from celery import Celery
from celery.schedules import crontab

from app.config import settings
from app.services.morning_quote import resolve_zone

celery_app = Celery(
    "yekis_intelligence",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.worker.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_always_eager=settings.celery_task_always_eager,
    task_eager_propagates=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    task_soft_time_limit=max(1, settings.celery_task_time_limit_seconds - 30),
    task_time_limit=settings.celery_task_time_limit_seconds,
    broker_connection_retry_on_startup=True,
)

celery_app.conf.beat_schedule = {
    "collect-telegram": {
        "task": "yekis.collect_telegram",
        "schedule": settings.collect_interval_seconds,
    },
    "publish-due": {
        "task": "yekis.publish_due",
        "schedule": 60,
    },
    # Autonomous pipeline. The evaluation task classifies pending posts and
    # records the decision; the publish task publishes only what the autonomy
    # engine approved. Both fail closed when autonomy is disabled.
    "autonomy-evaluate": {
        "task": "yekis.autonomy_evaluate",
        "schedule": settings.autonomy_evaluate_interval_seconds,
    },
    "autonomous-publish": {
        "task": "yekis.autonomous_publish",
        "schedule": settings.autonomous_publish_interval_seconds,
    },
}

if settings.morning_quote_enabled:
    # Beat may run anywhere, so the local send hour is converted to UTC here
    # rather than trusted to the host clock. The task recomputes the window
    # itself, which keeps daylight-saving changes and a wrong host zone from
    # silently moving the quote to the wrong hour.
    try:
        _zone = resolve_zone(settings.morning_quote_timezone)
        # Winter and summer offsets differ in zones that observe daylight
        # saving. Take the earliest of the two so the cron never fires before
        # the local hour; the job itself refuses anything outside its window,
        # which keeps the schedule early rather than wrong.
        _today = datetime.now(_zone).date()
        _offsets = {
            datetime(
                _today.year, month, 15, 12, tzinfo=UTC
            ).astimezone(_zone).utcoffset()
            for month in (1, 7)
        }
        _offsets = {value for value in _offsets if value is not None} or {timedelta(0)}
        _offset = min(_offsets)
        _scheduled_utc = (
            datetime(
                _today.year,
                _today.month,
                _today.day,
                settings.morning_quote_hour,
                settings.morning_quote_minute % 60,
            )
            - _offset
        )
        celery_app.conf.beat_schedule["morning-quote"] = {
            "task": "yekis.morning_quote",
            "schedule": crontab(
                hour=_scheduled_utc.hour,
                minute=settings.morning_quote_slot_list,
            ),
        }
    except Exception as exc:  # noqa: BLE001 - a bad zone must be loud, not fatal
        # A worker that will not start because of one schedule entry is worse
        # than a loudly logged one that never fires.
        import logging

        logging.getLogger(__name__).error(
            "morning quote disabled: invalid MORNING_QUOTE_TIMEZONE %r (%s)",
            settings.morning_quote_timezone,
            exc,
        )


__all__ = ["celery_app"]