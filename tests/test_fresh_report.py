"""A cycle of fresh posts must reach the admin, and nothing may be lost.

The buffer is what makes the throttle safe: a report the interval skipped is
not a report that is dropped, it is carried into the next one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from app.config import get_settings
from app.services.fresh_report import (
    FRESH_TASK,
    build_report,
    format_report,
    last_report_at,
    send_fresh_report,
)

NOW = datetime(2026, 12, 9, 16, 42, tzinfo=UTC)


def _settings():
    settings = get_settings()
    settings.admin_alert_chat_id = "12345678"
    settings.telegram_bot_token = "mock-bot-token"
    settings.morning_quote_timezone = "Africa/Addis_Ababa"
    settings.admin_console_url = "https://yekis-bot.vercel.app"
    settings.fresh_report_enabled = True
    settings.fresh_report_min_interval_minutes = 5
    settings.fresh_report_limit = 12
    return settings


def _post(db_session, source_id, ext_id, title, status="pending_review"):
    from app.services.ingestion import ingest_post

    opp, _ = ingest_post(
        db_session,
        source_id=source_id,
        external_id=ext_id,
        original_text=f"Looking for a software engineer. Job Title: {title}. Budget $500.",
    )
    opp.review_status = status
    db_session.commit()
    return opp


def _source(client, name):
    return client.post(
        "/api/v1/sources",
        json={
            "name": name,
            "source_type": "manual",
            "source_url": f"https://t.me/{name}",
            "is_active": True,
        },
    ).json()


def test_a_report_carries_what_the_cycle_stored(client, db_session):
    source = _source(client, "fresh_source")
    first = _post(db_session, source["id"], "fresh-1", "Backend engineer")
    second = _post(db_session, source["id"], "fresh-2", "Frontend engineer", "approved")
    expected = {first.id, second.id}

    # The report is about the cycle, so it reads the stored rows, not what the
    # test process happens to be holding.
    db_session.expunge_all()

    report = build_report(db_session, since=NOW - timedelta(minutes=6), now=NOW)
    text = format_report(report, now=NOW, settings=_settings())

    assert len(report.posts) == 2
    assert {post.id for post in report.posts} == expected
    assert f"#{first.id}" in text and f"#{second.id}" in text
    assert "approved, waiting to publish" in text
    assert "waiting for review" in text
    assert "Waiting for a decision: 1 post is in the queue." in text


def test_nothing_new_sends_nothing(client, db_session):
    settings = _settings()
    with patch("httpx.Client.post") as mock_post:
        outcome = send_fresh_report(db_session, settings, now=NOW)

    assert outcome["sent"] is False
    assert outcome["reason"] == "nothing_new"
    mock_post.assert_not_called()


def test_a_report_advances_the_cursor(client, db_session):
    settings = _settings()
    source = _source(client, "cursor_source")
    _post(db_session, source["id"], "cursor-1", "Data engineer")

    assert last_report_at(db_session) is None

    with patch("httpx.Client.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp
        first = send_fresh_report(db_session, settings, now=NOW)

    assert first["sent"] is True
    assert last_report_at(db_session) is not None


def test_a_throttled_report_carries_its_posts_into_the_next_one(client, db_session):
    """The throttle must not lose anything: it only delays it."""
    settings = _settings()
    source = _source(client, "throttle_source")
    _post(db_session, source["id"], "throttle-1", "Mobile engineer")

    with patch("httpx.Client.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        sent = send_fresh_report(db_session, settings, now=NOW)
        assert sent["sent"] is True

        _post(db_session, source["id"], "throttle-2", "Security engineer")

        # Inside the interval: quiet, and the cursor must not move.
        early = send_fresh_report(db_session, settings, now=NOW + timedelta(minutes=1))
        assert early["sent"] is False
        assert early["reason"] == "too_soon"

        later = send_fresh_report(db_session, settings, now=NOW + timedelta(minutes=6))
        assert later["sent"] is True, later
        # The post collected while throttled is in that report, not lost.
        assert "Security engineer" in later["text"]


def test_the_first_report_does_not_replay_the_whole_history(client, db_session):
    settings = _settings()
    source = _source(client, "history_source")
    old = _post(db_session, source["id"], "history-1", "Old engineer")
    from datetime import timedelta as td

    from app.models import Opportunity

    old.created_at = NOW - td(days=3)
    db_session.commit()

    with patch("httpx.Client.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp
        outcome = send_fresh_report(db_session, settings, now=NOW)

    assert outcome["sent"] is False
    assert outcome["reason"] == "nothing_new"
    assert db_session.get(Opportunity, old.id) is not None


def test_a_report_without_a_chat_is_not_sent(db_session):
    settings = _settings()
    settings.admin_alert_chat_id = ""
    with patch("httpx.Client.post") as mock_post:
        outcome = send_fresh_report(db_session, settings, now=NOW)
    assert outcome["reason"] == "not_configured"
    mock_post.assert_not_called()


def test_the_report_is_recorded_under_its_own_task(client, db_session):
    settings = _settings()
    source = _source(client, "task_source")
    _post(db_session, source["id"], "task-1", "iOS engineer")
    with patch("httpx.Client.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp
        send_fresh_report(db_session, settings, now=NOW)

    from sqlalchemy import select

    from app.models import JobExecution

    keys = db_session.scalars(
        select(JobExecution.idempotency_key).where(JobExecution.task_name == FRESH_TASK)
    ).all()
    assert keys and all(key.startswith(FRESH_TASK) for key in keys)
