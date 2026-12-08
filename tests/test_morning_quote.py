"""Morning quote: the free source, the local window, the card, and the guard.

The point of these tests is that "every morning" is a guarantee, not a hope:
the same local date must never be delivered twice, a run outside the window
must never post, and a failing quote API must not cost the message.
"""

from __future__ import annotations

import io
from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.models import JobExecution
from app.services.morning_quote import (
    BOLD_FONT_CANDIDATES,
    FONT_CANDIDATES,
    FreeQuoteClient,
    Quote,
    QuoteError,
    channel_is_allowed,
    compute_window,
    fallback_quote,
    format_caption,
    next_run_local,
    render_quote_image,
)
from app.worker.tasks import morning_quote_job
from scripts.send_morning_quote import exit_code

ADDIS = "Africa/Addis_Ababa"


def _settings(**overrides) -> Settings:
    base = {
        "database_url": "sqlite+pysqlite:///:memory:",
        "publishing_allowed_channels": "@yekis_channel_quote_test",
        "autonomy_target_channel": "@yekis_channel_quote_test",
        "platform_url": "https://yekis.com",
        "morning_quote_enabled": True,
        "morning_quote_channel": "@yekis_channel_quote_test",
        "morning_quote_timezone": ADDIS,
        "morning_quote_hour": 7,
        "morning_quote_minute": 0,
    }
    base.update(overrides)
    return Settings(**base)


class FakeQuoteClient:
    def __init__(self, quote: Quote | None = None, error: Exception | None = None):
        self._quote = quote
        self._error = error
        self.calls = 0

    def fetch(self) -> Quote:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._quote or Quote(text="Test quote.", author="Tester", source="fake")


class FakePoster:
    """Stands in for TelegramPoster; records instead of posting."""

    def __init__(self, error: Exception | None = None):
        self.sent: list[dict] = []
        self._error = error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, channel: str, *, caption: str, image: bytes | None):
        if self._error is not None:
            raise self._error
        self.sent.append({"channel": channel, "caption": caption, "image": image})

        class Ref:
            external_message_id = f"fake-{len(self.sent)}"

        return Ref()


def test_window_opens_at_local_time_not_utc():
    # 04:00 UTC is 07:00 in Addis Ababa.
    window = compute_window(
        datetime(2026, 8, 6, 4, 1, tzinfo=UTC),
        timezone=ADDIS,
        hour=7,
        minute=0,
        max_lateness_minutes=15,
    )
    assert window.should_send is True
    assert window.local_date == "2026-08-06"
    assert window.minutes_since_scheduled == 1


def test_window_rejects_the_same_hour_in_utc():
    """The bug this feature exists to avoid: sending at 07:00 UTC.

    In UTC that is 10:00 local, long after the morning window closed.
    """
    window = compute_window(
        datetime(2026, 8, 6, 7, 0, tzinfo=UTC),
        timezone=ADDIS,
        hour=7,
        minute=0,
        max_lateness_minutes=15,
    )
    assert window.should_send is False
    assert window.reason == "window_closed"


def test_window_is_closed_before_the_hour_and_after_the_tolerance():
    settings = {"timezone": ADDIS, "hour": 7, "minute": 0, "max_lateness_minutes": 15}
    early = compute_window(datetime(2026, 8, 6, 3, 30, tzinfo=UTC), **settings)
    assert early.should_send is False
    assert early.reason == "before_window"
    late = compute_window(datetime(2026, 8, 6, 4, 40, tzinfo=UTC), **settings)
    assert late.should_send is False
    assert late.reason == "window_closed"


def test_window_handles_a_wrong_scheduler_clock_but_still_sends_today():
    """A beat that woke an hour late still delivers the same morning."""
    window = compute_window(
        datetime(2026, 8, 6, 5, 0, tzinfo=UTC),
        timezone=ADDIS,
        hour=7,
        minute=0,
        max_lateness_minutes=180,
    )
    assert window.should_send is True
    assert window.local_key == "morning-quote:2026-08-06"


def test_local_date_follows_the_timezone_across_midnight():
    # 22:30 UTC on the 6th is already the 7th in Addis Ababa.
    window = compute_window(
        datetime(2026, 8, 6, 22, 30, tzinfo=UTC),
        timezone=ADDIS,
        hour=7,
        minute=0,
        max_lateness_minutes=1440,
    )
    assert window.local_date == "2026-08-07"


def test_next_run_is_the_upcoming_morning():
    upcoming = next_run_local(
        datetime(2026, 8, 6, 9, 0, tzinfo=UTC), timezone=ADDIS, hour=7, minute=0
    )
    assert upcoming.date() == date(2026, 8, 7)


def test_unknown_timezone_is_a_loud_error():
    with pytest.raises(QuoteError):
        compute_window(
            datetime(2026, 8, 6, 4, 0, tzinfo=UTC),
            timezone="Mars/Olympus_Mons",
            hour=7,
            minute=0,
            max_lateness_minutes=10,
        )


def test_quote_client_parses_both_free_api_shapes():
    def handler(request: httpx.Request) -> httpx.Response:
        if "quoteslate" in str(request.url):
            return httpx.Response(200, json={"quote": "Stay hungry.", "author": "Steve Jobs"})
        return httpx.Response(200, json=[{"q": "Fallback works.", "a": "Tester"}])

    client = FreeQuoteClient(transport=httpx.MockTransport(handler))
    quote = client.fetch()
    assert (quote.text, quote.author) == ("Stay hungry.", "Steve Jobs")


def test_quote_client_falls_through_a_broken_source():
    def handler(request: httpx.Request) -> httpx.Response:
        if "quoteslate" in str(request.url):
            return httpx.Response(503, json={})
        return httpx.Response(200, json=[{"q": "Second source.", "a": "Somebody"}])

    quote = FreeQuoteClient(transport=httpx.MockTransport(handler)).fetch()
    assert quote.text == "Second source."
    assert quote.attribution_url == "https://zenquotes.io"


def test_quote_client_reports_when_every_source_is_down():
    client = FreeQuoteClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500, json={}))
    )
    with pytest.raises(QuoteError):
        client.fetch()


def test_fallback_quote_is_offline_and_stable():
    first = fallback_quote(date(2026, 8, 6))
    second = fallback_quote(date(2026, 8, 6))
    assert first == second
    assert first.source == "builtin"
    assert first.text and first.author


def test_caption_stays_inside_the_telegram_limit():
    long_quote = Quote(text="word " * 400, author="Verbose", source="fake")
    caption = format_caption(long_quote, local_date=date(2026, 8, 6))
    assert len(caption) <= 1024
    assert "Verbose" in caption


def test_caption_credits_zenquotes_when_it_is_the_source():
    caption = format_caption(
        Quote(text="Q", author="A", source="zen", attribution_url="https://zenquotes.io"),
        local_date=date(2026, 8, 6),
    )
    assert "Quote via https://zenquotes.io" in caption


def test_card_renders_a_real_png():
    image = render_quote_image(
        Quote(text="Small steps, taken daily, build work that lasts.", author="Tester"),
        local_date=date(2026, 8, 6),
    )
    assert image.startswith(b"\x89PNG")
    assert len(image) > 5000


def test_card_holds_a_long_quote_without_overflowing():
    image = render_quote_image(
        Quote(text="A much longer quote. " * 6, author="Tester"),
        local_date=date(2026, 8, 6),
    )
    from PIL import Image

    assert Image.open(io.BytesIO(image)).size == (1080, 1350)


@pytest.mark.skipif(
    not any(__import__("pathlib").Path(p).exists() for p in FONT_CANDIDATES + BOLD_FONT_CANDIDATES),
    reason="no TrueType font installed on this host",
)
def test_card_uses_a_real_typeface_when_one_exists():
    from app.services.morning_quote import _load_font

    font = _load_font(_settings(), 40)
    assert font.__class__.__name__ == "FreeTypeFont"


def test_channels_outside_the_publication_allowlist_are_refused():
    settings = _settings(publishing_allowed_channels="@another_channel")
    assert channel_is_allowed(settings, "@yekis_channel_quote_test") is False
    allowed = _settings()
    assert channel_is_allowed(allowed, "yekis_channel_quote_test") is True
    assert channel_is_allowed(allowed, "") is False


def test_job_delivers_once_inside_the_window(db_session):
    settings = _settings(morning_quote_channel="")
    poster = FakePoster()
    local_now = datetime(2026, 8, 6, 4, 2, tzinfo=UTC)

    from app.services.morning_quote import plan_morning_quote, send_morning_quote

    plan = plan_morning_quote(now=local_now, settings=settings)
    intent = send_morning_quote(
        plan, settings=settings, quote_client=FakeQuoteClient(), poster=lambda: poster
    )
    assert intent.value["outcome"] == "sent"
    assert intent.value["local_date"] == "2026-08-06"
    assert intent.value["with_image"] is True
    assert poster.sent[0]["channel"] == "@yekis_channel_quote_test"
    assert poster.sent[0]["image"].startswith(b"\x89PNG")


def test_the_sender_drives_the_real_poster(monkeypatch):
    """The sender wraps the poster in a plain `with`.

    Every other test injects a fake, so only this one exercises the class the
    deployment actually uses. It raised TypeError on every real delivery while
    the fakes kept passing, because a fake speaks whatever protocol the test
    needs and the real poster only spoke the async one.
    """
    from app.integrations.telegram.publisher import MessageRef, TelegramPoster
    from app.services.morning_quote import plan_morning_quote, send_morning_quote

    delivered: dict = {}

    def fake_post(self, channel, *, caption, image):
        delivered.update(channel=channel, caption=caption, image=image)
        return MessageRef(external_message_id="42")

    monkeypatch.setattr(TelegramPoster, "post", fake_post)
    settings = _settings(morning_quote_channel="")
    plan = plan_morning_quote(now=datetime(2026, 8, 6, 4, 2, tzinfo=UTC), settings=settings)
    intent = send_morning_quote(
        plan, settings=settings, quote_client=FakeQuoteClient(), poster=TelegramPoster
    )

    assert intent.value["outcome"] == "sent"
    assert intent.value["external_message_id"] == "42"
    assert delivered["channel"] == "@yekis_channel_quote_test"
    assert delivered["image"].startswith(b"\x89PNG")


def test_job_is_silent_outside_the_window(db_session):
    poster = FakePoster()
    outcome = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 20, 0, tzinfo=UTC),
        # A bounded window, like production: 15 minutes from 07:00 local.
        settings_override=_settings(morning_quote_max_lateness_minutes=15),
        quote_client=FakeQuoteClient(),
        poster=lambda: poster,
    )
    # 20:00 UTC is 23:00 local: today's window is over, and it stays over.
    assert outcome.value["outcome"] == "missed_window"
    assert poster.sent == []
    # No job row is written, so the day stays free.
    assert db_session.scalars(select(JobExecution)).all() == []


def test_job_is_silent_before_the_window_and_writes_no_row(db_session):
    poster = FakePoster()
    outcome = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 1, 0, tzinfo=UTC),  # 04:00 local, too early
        settings_override=_settings(morning_quote_max_lateness_minutes=15),
        quote_client=FakeQuoteClient(),
        poster=lambda: poster,
    )
    assert outcome.value["outcome"] == "not_in_window"
    assert poster.sent == []
    # Nothing is recorded, so the 07:00 slot is still free to deliver.
    assert db_session.scalars(select(JobExecution)).all() == []


def test_a_broken_quote_api_still_sends_the_builtin_quote(db_session):
    from app.services.morning_quote import plan_morning_quote, send_morning_quote

    settings = _settings()
    poster = FakePoster()
    plan = plan_morning_quote(now=datetime(2026, 8, 6, 4, 2, tzinfo=UTC), settings=settings)
    intent = send_morning_quote(
        plan,
        settings=settings,
        quote_client=FakeQuoteClient(error=QuoteError("all sources down")),
        poster=lambda: poster,
    )
    assert intent.value["outcome"] == "sent"
    assert intent.value["quote_source"] == "builtin"
    assert len(poster.sent) == 1


def test_a_failed_send_is_recorded_and_reopened_by_the_next_slot(db_session):
    """A morning that could not post is not written off as done."""
    settings = _settings(morning_quote_max_lateness_minutes=15)
    attempts: list[FakePoster] = []

    def failing_first():
        if not attempts:
            # First slot: Telegram refuses.
            created = FakePoster(error=RuntimeError("telegram 502"))
        else:
            created = FakePoster()
        attempts.append(created)
        return created

    first = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 4, 1, tzinfo=UTC),
        settings_override=settings,
        quote_client=FakeQuoteClient(),
        poster=failing_first,
    )
    assert first.status in ("failed", "dead_lettered")
    assert "telegram 502" in (first.error or "")

    # The next slot inside the window tries again and succeeds.
    second = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 4, 7, tzinfo=UTC),
        settings_override=settings,
        quote_client=FakeQuoteClient(),
        poster=failing_first,
    )
    assert second.status == "succeeded"
    assert second.value["outcome"] == "sent"
    assert [len(one.sent) for one in attempts] == [0, 1]
    rows = db_session.scalars(select(JobExecution)).all()
    assert len(rows) == 1
    assert rows[0].status == "succeeded"
    rows = db_session.scalars(select(JobExecution)).all()
    assert len(rows) == 1
    assert rows[0].idempotency_key == "morning-quote:2026-08-06"


def test_every_slot_of_the_morning_posts_exactly_once(db_session):
    """The real guarantee: several slots, one delivery, one job row."""
    deliveries: list[FakePoster] = []

    def poster_factory():
        # A fresh context per slot, exactly like production.
        created = FakePoster()
        deliveries.append(created)
        return created

    statuses = []
    # 07:00, 07:03 and 07:06 local on the same morning.
    for minute in (1, 4, 7):
        outcome = morning_quote_job(
            db_session,
            now=datetime(2026, 8, 6, 4, minute, tzinfo=UTC),
            settings_override=_settings(morning_quote_max_lateness_minutes=15),
            quote_client=FakeQuoteClient(),
            poster=poster_factory,
        )
        statuses.append(outcome.status)

    # One post. The later slots stop before they contact anyone.
    assert [len(one.sent) for one in deliveries] == [1]
    assert len(deliveries) == 1
    # The later slots report the first delivery rather than sending again.
    assert statuses[0] == "succeeded"
    assert statuses[1] == statuses[2] == "succeeded"
    assert db_session.scalars(select(JobExecution)).one().status == "succeeded"
    rows = db_session.scalars(select(JobExecution)).all()
    assert len(rows) == 1
    assert rows[0].idempotency_key == "morning-quote:2026-08-06"


def test_a_channel_outside_the_allowlist_is_never_messaged(db_session):
    poster = FakePoster()
    outcome = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 4, 2, tzinfo=UTC),
        settings_override=_settings(
            morning_quote_channel="@not_allowed",
            morning_quote_max_lateness_minutes=15,
        ),
        quote_client=FakeQuoteClient(),
        poster=lambda: poster,
    )
    assert outcome.value["outcome"] == "channel_not_allowed"
    assert poster.sent == []


def test_a_misconfigured_channel_fails_the_scheduled_run(db_session):
    """A run that can never deliver must not report success to the scheduler."""
    outcome = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 4, 2, tzinfo=UTC),
        settings_override=_settings(
            morning_quote_channel="@not_allowed",
            morning_quote_max_lateness_minutes=15,
        ),
        quote_client=FakeQuoteClient(),
        poster=lambda: FakePoster(),
    )
    assert outcome.status == "succeeded"
    assert exit_code(outcome) == 1


def test_a_morning_that_has_passed_is_not_a_failed_run(db_session):
    """Nothing to do is not an error: the next morning brings its own run."""
    outcome = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 9, 0, tzinfo=UTC),
        settings_override=_settings(morning_quote_max_lateness_minutes=15),
        quote_client=FakeQuoteClient(),
        poster=lambda: FakePoster(),
    )
    assert outcome.value["outcome"] in {"missed_window", "not_in_window"}
    assert exit_code(outcome) == 0


def test_a_delivered_quote_is_a_successful_run(db_session):
    poster = FakePoster()
    first = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 4, 1, tzinfo=UTC),
        settings_override=_settings(morning_quote_max_lateness_minutes=15),
        quote_client=FakeQuoteClient(),
        poster=lambda: poster,
    )
    second = morning_quote_job(
        db_session,
        now=datetime(2026, 8, 6, 4, 4, tzinfo=UTC),
        settings_override=_settings(morning_quote_max_lateness_minutes=15),
        quote_client=FakeQuoteClient(),
        poster=lambda: poster,
    )
    assert first.value["outcome"] == "sent"
    assert second.value["outcome"] == "already_delivered"
    assert exit_code(first) == 0
    assert exit_code(second) == 0
    assert len(poster.sent) == 1
