"""Run the collector in short cycles and report each cycle to the admin.

    python -m scripts.collect_loop                    # 300 minutes, 2 min apart
    python -m scripts.collect_loop --cycles 1         # a single cycle
    python -m scripts.collect_loop --no-report        # scrape without a note

A scheduled GitHub Actions workflow has to start a fresh machine for every
cron entry, and GitHub measured the gaps between those starts in hours. One
collection cycle then spent fifteen minutes of that arrival. This loop keeps
the machine and runs the same cycle back to back, so a post is found minutes
after it is posted instead of hours, and the admin hears about it at once.

Every cycle is incremental and idempotent, so stopping the loop at any point
is safe: the next run starts with what the previous one left.
"""

from __future__ import annotations

import argparse
import time

from app.db import SessionLocal


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect in short cycles.")
    parser.add_argument(
        "--minutes", type=float, default=300.0, help="wall clock for the whole loop"
    )
    parser.add_argument(
        "--cycles", type=int, default=0, help="number of cycles, 0 = until the deadline"
    )
    parser.add_argument(
        "--pause", type=float, default=120.0, help="seconds between cycles"
    )
    parser.add_argument("--report", dest="report", action="store_true", default=True)
    parser.add_argument("--no-report", dest="report", action="store_false")
    parser.add_argument(
        "--force-report", action="store_true", help="ignore the report throttle"
    )
    args = parser.parse_args()

    from scripts.run_collection import collect_once

    deadline = time.monotonic() + max(args.minutes, 0) * 60
    cycle = 0
    failures = 0
    succeeded = 0
    try:
        while True:
            if args.cycles and cycle >= args.cycles:
                break
            if cycle and time.monotonic() >= deadline:
                print(f"Deadline reached after {cycle} cycles.")
                break

            cycle += 1
            print(f"=== collection cycle {cycle} ===", flush=True)
            started = time.monotonic()
            db = SessionLocal()
            try:
                result = collect_once(
                    db, report=args.report, force_report=args.force_report
                )
            except Exception as exc:  # noqa: BLE001
                result = {"status": "failed", "error": str(exc)}
            finally:
                db.close()

            status = result.get("status")
            if status in ("succeeded", "completed", "skipped"):
                succeeded += 1
            else:
                failures += 1
            elapsed = time.monotonic() - started
            remaining = max(0.0, deadline - time.monotonic())
            print(
                f"=== cycle {cycle} {result.get('status')} in {elapsed:.1f}s, "
                f"{remaining / 60:.0f} min left ===",
                flush=True,
            )

            if args.pause > 0 and time.monotonic() < deadline:
                time.sleep(args.pause)
    except KeyboardInterrupt:
        print("Stopped.")

    print(f"Loop finished after {cycle} cycles, {succeeded} done, {failures} failed.")
    # One bad cycle is a hiccup the next cycle covers; a loop that mostly
    # fails is a broken deployment and has to be visible.
    return 1 if succeeded == 0 or failures > succeeded else 0


if __name__ == "__main__":
    raise SystemExit(main())
