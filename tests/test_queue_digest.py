"""The queue reminder must survive an empty queue and never repeat a slot."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.config import get_settings
from app.services.queue_digest import (
    build_keyboard,
    build_summary,
    format_digest,
    send_digest,
)

NOW = datetime(2026, 12, 9, 16, 30, tzinfo=UTC)


def _settings():
    settings = get_settings()
    settings.admin_alert_chat_id = "12345678"
    settings.telegram_bot_token = "mock-bot-token"
    settings.morning_quote_timezone = "Africa/Addis_Ababa"
    settings.admin_console_url = "https://yekis-bot.vercel.app"
    return settings


def _create_opp(db_session, source_id, ext_id, title, status="pending_review"):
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


def test_an_empty_queue_is_still_reported(client, db_session):
    """The reminder exists to say "nothing is waiting", not only to nag."""
    settings = _settings()
    summary = build_summary(db_session, now=NOW, settings=settings)
    text = format_digest(summary, now=NOW, settings=settings)

    assert "Waiting for a decision: 0 posts" in text
    assert "Nothing is stuck." in text
    assert "OPENAI" not in text
    assert "QUEUE REMINDER" in text


def test_the_queue_is_summarised_by_type_and_category(client, db_session):
    settings = _settings()
    source = _source(client, "digest_source")
    first = _create_opp(db_session, source["id"], "dig-1", "Backend engineer")
    second = _create_opp(db_session, source["id"], "dig-2", "Frontend engineer")
    first.category = "software"
    second.category = "design"
    first.classification = "freelance_job"
    second.classification = "full_time_employment"
    db_session.commit()

    summary = build_summary(db_session, now=NOW, settings=settings)
    text = format_digest(summary, now=NOW, settings=settings)

    assert "Waiting for a decision: 2 posts" in text
    assert "freelance_job" in text
    assert "full_time_employment" in text
    assert "software (1)" in text and "design (1)" in text
    assert f"#{first.id}" in text and f"#{second.id}" in text

    keyboard = build_keyboard(summary, settings)
    rows = keyboard["inline_keyboard"]
    assert len(rows) == 2 + 1  # one row per queued post, one dashboard link
    assert rows[0][0]["callback_data"].startswith("app:")
    assert rows[0][1]["callback_data"].startswith("rej:")
    assert rows[-1][0]["url"].endswith("/admin/")


def test_the_same_slot_is_never_sent_twice(client, db_session):
    settings = _settings()
    with patch("httpx.Client.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        first = send_digest(db_session, settings, now=NOW, slot="evening")
        assert first["sent"] is True
        assert mock_post.call_count == 1

        second = send_digest(db_session, settings, now=NOW, slot="evening")
        assert second["sent"] is False
        assert second["reason"] == "already_sent"
        assert mock_post.call_count == 1

        # The other slot of the same day is still free.
        third = send_digest(db_session, settings, now=NOW, slot="morning")
        assert third["sent"] is True
        assert mock_post.call_count == 2


def test_a_reminder_without_a_chat_id_is_not_sent(db_session):
    settings = _settings()
    settings.admin_alert_chat_id = ""

    with patch("httpx.Client.post") as mock_post:
        outcome = send_digest(db_session, settings, now=NOW, slot="morning")

    assert outcome["sent"] is False
    assert outcome["reason"] == "not_configured"
    mock_post.assert_not_called()


def test_a_telegram_error_is_reported_and_retried(client, db_session):
    settings = _settings()
    with patch("httpx.Client.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 502
        mock_resp.text = "bad gateway"
        mock_post.return_value = mock_resp

        failed = send_digest(db_session, settings, now=NOW, slot="morning")
        assert failed["sent"] is False
        assert failed["reason"] == "telegram_error"

        # Nothing was recorded, so the next run tries again.
        mock_resp.status_code = 200
        retried = send_digest(db_session, settings, now=NOW, slot="morning")
        assert retried["sent"] is True


@pytest.mark.parametrize("text", ["QUEUE REMINDER - Wed 09 Dec 2026"])
def test_the_reminder_uses_no_emoji(client, db_session, text):
    import re

    settings = _settings()
    summary = build_summary(db_session, now=NOW, settings=settings)
    rendered = format_digest(summary, now=NOW, settings=settings)

    assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", rendered)
