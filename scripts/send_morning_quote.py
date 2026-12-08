"""Direct runner for the morning quote (cron, GitHub Actions, or a manual check).

    python -m scripts.send_morning_quote            # deliver if the window is open
    python -m scripts.send_morning_quote --force    # send now, ignoring the window
    python -m scripts.send_morning_quote --preview  # write the card to var/, send nothing

Exit code is 0 when the run did what the schedule expected: delivered, already
delivered today, or outside the window. A run that was inside the window and
could not deliver exits non-zero so a cron wakes someone up.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.config import settings
from app.services.morning_quote import (
    FREE_SAMPLE_QUOTE,
    Quote,
    QuoteImageError,
    channel_is_allowed,
    compute_window,
    format_caption,
    render_quote_image,
)


def _preview() -> int:
    """Render today's card locally without contacting Telegram."""
    now = datetime.now(UTC)
    zone = settings.morning_quote_timezone
    window = compute_window(
        now,
        timezone=zone,
        hour=settings.morning_quote_hour,
        minute=settings.morning_quote_minute,
        max_lateness_minutes=settings.morning_quote_max_lateness_minutes,
    )
    quote = Quote(text=FREE_SAMPLE_QUOTE[0], author=FREE_SAMPLE_QUOTE[1], source="sample")
    target = Path("var") / "morning-quote-preview.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.write_bytes(
            render_quote_image(
                quote,
                local_date=window.local_now.date(),
                platform_url=settings.platform_url,
                settings=settings,
            )
        )
    except QuoteImageError as exc:
        print(f"card not rendered: {exc}")
        return 1
    print(f"local time: {window.local_now.isoformat()}")
    print(f"send window: {window.scheduled_for.isoformat()} (currently {window.reason})")
    print(f"channel: {settings.morning_quote_target_channel or 'not set'}")
    print(f"allowed: {channel_is_allowed(settings, settings.morning_quote_target_channel)}")
    print(f"card written to {target}")
    print()
    print(
        format_caption(
            quote,
            local_date=window.local_now.date(),
            platform_url=settings.platform_url,
            sign_off=settings.morning_quote_sign_off,
        )
    )
    return 0


# Outcomes that legitimately send nothing. Being outside the local morning,
# finding the day already delivered, and posting the quote are all normal.
QUIET_OUTCOMES = frozenset(
    {"sent", "already_delivered", "not_in_window", "missed_window"}
)


def exit_code(outcome) -> int:
    """Map a job outcome to a process exit code.

    A scheduled run exists to deliver the quote, so anything that can never
    deliver has to fail the run: a channel outside the allowlist would
    otherwise post nothing, day after day, while every run reported success.
    A window that has passed is not a failure, because the next morning brings
    its own run.
    """
    result = (outcome.value or {}).get("outcome")
    if outcome.status == "succeeded" and result in QUIET_OUTCOMES:
        return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send the morning motivation quote.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="deliver now even when the local send window is closed",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="render the card to var/ and send nothing",
    )
    args = parser.parse_args(argv)

    if args.preview:
        return _preview()

    if args.force:
        # Keep the guard honest: forcing is an explicit operator decision, and
        # the run is only for one local date either way.
        settings.morning_quote_max_lateness_minutes = 24 * 60

    from app.db import SessionLocal
    from app.worker.tasks import morning_quote_job

    with SessionLocal() as db:
        outcome = morning_quote_job(db)

    value = outcome.value or {}
    print(f"status: {outcome.status}")
    print(f"outcome: {value.get('outcome')}")
    if value.get("local_time"):
        print(f"local time: {value.get('local_time')} ({value.get('timezone')})")
    if value.get("next_run"):
        print(f"next run: {value.get('next_run')}")
    print(f"channel: {value.get('channel') or 'not set'}")
    if value.get("quote_source"):
        print(f"quote source: {value.get('quote_source')} ({value.get('quote_author')})")
    if value.get("external_message_id"):
        print(f"message id: {value.get('external_message_id')}")
    if outcome.error:
        print(f"error: {outcome.error}")

    return exit_code(outcome)


if __name__ == "__main__":
    sys.exit(main())
