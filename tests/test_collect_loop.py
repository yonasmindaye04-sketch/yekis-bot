"""The loop is what makes the scraper frequent, so it has to survive a bad cycle.

A single cycle can fail for a reason that has nothing to do with the next one
(a database connection killed mid-transaction, a Telegram flood wait). Failing
the whole five hour run over it, and losing the chain that keeps collecting,
was the wrong trade: what matters is that a loop which mostly fails is red.
"""

from __future__ import annotations

import sys

from scripts import collect_loop, run_collection


class _FakeSession:
    def close(self) -> None:
        pass


def _run(monkeypatch, statuses, extra_args=()):
    remaining = list(statuses)

    def fake_collect_once(db, *, report=True, force_report=False):
        return {"status": remaining.pop(0) if remaining else "succeeded"}

    monkeypatch.setattr(run_collection, "collect_once", fake_collect_once)
    monkeypatch.setattr(collect_loop, "SessionLocal", _FakeSession)
    argv = [
        "collect_loop",
        "--cycles",
        str(len(statuses)),
        "--pause",
        "0",
        "--no-report",
        *extra_args,
    ]
    monkeypatch.setattr(sys, "argv", argv)
    return collect_loop.main()


def test_one_bad_cycle_does_not_fail_the_run(monkeypatch):
    assert _run(monkeypatch, ["succeeded", "failed", "succeeded"]) == 0


def test_a_loop_that_mostly_fails_is_reported(monkeypatch):
    assert _run(monkeypatch, ["failed", "failed", "succeeded"]) == 1


def test_a_loop_that_never_collected_anything_is_reported(monkeypatch):
    assert _run(monkeypatch, ["failed"]) == 1


def test_a_successful_loop_is_green(monkeypatch):
    assert _run(monkeypatch, ["succeeded", "succeeded"]) == 0
