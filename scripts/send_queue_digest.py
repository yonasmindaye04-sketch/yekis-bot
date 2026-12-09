"""Send the queue reminder to the admin chat.

    python -m scripts.send_queue_digest            # deliver if a window is open
    python -m scripts.send_queue_digest --force    # send now, ignoring the window
    python -m scripts.send_queue_digest --preview  # print the message, send nothing

The reminder fires twice a day, in the morning and at night, so a queue that
nobody opened cannot be forgotten. Exit code is 0 when the run did what the
schedule expected: delivered, already delivered for that slot, or outside every
window. A run that was inside a window and could not deliver exits non-zero.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime

from app.config import settings
from app.db import SessionLocal
from app.services.morning_quote import compute_window, resolve_zone
from app.services.queue_digest import build_summary, format_digest, send_digest


def _slots() -> list[tuple[str, int]]:
    return [
        ("morning", settings.queue_digest_morning_hour),
        ("evening", settings.queue_digest_evening_hour),
    ]


def _current_slot(now: datetime) -> str:
    zone = resolve_zone(settings.morning_quote_timezone)
    hour = now.astimezone(zone).hour
    return "morning" if hour < 12 else "evening"


def main() -> int:
    parser = argparse.ArgumentParser(description="Send the admin queue reminder.")
    parser.add_argument("--force", action="store_true", help="send now, ignoring the window")
    parser.add_argument("--preview", action="store_true", help="print only, send nothing")
    parser.add_argument("--slot", default="", help="morning, evening or empty for the window")
    args = parser.parse_args()

    now = datetime.now(UTC)
    db = SessionLocal()
    try:
        if args.preview:
            summary = build_summary(db, now=now, settings=settings)
            print(format_digest(summary, now=now, settings=settings))
            return 0

        if args.force:
            slot = args.slot or _current_slot(now)
            outcome = send_digest(db, settings, now=now, slot=slot, force=True)
            print(f"forced digest ({slot}): {outcome.get('reason') or 'sent'}")
            if outcome.get("sent"):
                print(outcome.get("text", ""))
                return 0
            return 1

        expected = False
        for slot, hour in _slots():
            window = compute_window(
                now,
                timezone=settings.morning_quote_timezone,
                hour=hour,
                minute=0,
                max_lateness_minutes=settings.queue_digest_max_lateness_minutes,
            )
            if not window.should_send:
                print(f"{slot}: {window.reason}")
                continue
            expected = True
            outcome = send_digest(db, settings, now=now, slot=slot)
            reason = outcome.get("reason")
            if outcome.get("sent"):
                print(f"{slot}: sent ({outcome.get('pending')} waiting)")
                print(outcome.get("text", ""))
                return 0
            if reason == "already_sent":
                print(f"{slot}: already sent today")
                return 0
            print(f"{slot}: failed ({reason}) {outcome}")
            return 1

        print("no digest window is open")
        return 0 if not expected else 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
