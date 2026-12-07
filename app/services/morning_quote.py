"""Morning motivation quote delivered to the Telegram channel with a card image.

The quote comes from a free public API. Every external call is optional: a
refused request degrades to a built-in quote and the card is omitted, because a
missing picture is not a reason to miss the morning.

Delivery is guarded twice. The Celery beat slot only decides when the job runs;
the job itself recomputes the send time in the configured timezone and refuses
a second delivery for the same local date. The beat container and GitHub both
run in UTC, which is why a slot is never trusted on its own.

Strict zero-emoji corporate style (rules.md 2.1): the card is typography and a
sunburst drawn with plain lines, never a pictographic character.
"""

from __future__ import annotations

import io
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.config import Settings
from app.config import settings as default_settings
from app.integrations.telegram.channel import channel_reference

if TYPE_CHECKING:
    from app.integrations.telegram.publisher import TelegramPoster

logger = logging.getLogger(__name__)

QUIPPI_URL = "https://quoteslate.vercel.app/api/quotes/random"
ZENQUOTES_URL = "https://zenquotes.io/api/random"
ZENQUOTES_HOMEPAGE = "https://zenquotes.io"

# Sent rather than nothing when every source fails.
FALLBACK_QUOTES: tuple[tuple[str, str], ...] = (
    ("The secret of getting ahead is getting started.", "Mark Twain"),
    ("Do what you can, with what you have, where you are.", "Theodore Roosevelt"),
    ("It always seems impossible until it is done.", "Nelson Mandela"),
    ("Quality is not an act, it is a habit.", "Aristotle"),
    ("The future depends on what you do today.", "Mahatma Gandhi"),
    ("Well begun is half done.", "Aristotle"),
    ("Great things are done by a series of small things brought together.", "Vincent van Gogh"),
    ("You miss one hundred percent of the shots you do not take.", "Wayne Gretzky"),
)

# Used by the preview runner, which must never need the network.
FREE_SAMPLE_QUOTE = ("The secret of getting ahead is getting started.", "Mark Twain")

# Matches the publication guard: a reader is never asked to open a quote card.
TELETHON_MESSAGE_LIMIT = 1024

# Card palette: deep navy to slate, gold rule, ivory type. Fixed on purpose,
# because the card is an image and not a themed surface.
CARD_TOP = (16, 24, 44)
CARD_BOTTOM = (38, 50, 76)
CARD_GLYPHS = (247, 243, 233)
CARD_MUTED = (178, 188, 205)
CARD_GOLD = (214, 178, 92)


class QuoteError(Exception):
    """No quote source could be reached."""


class QuoteImageError(Exception):
    """The card could not be rendered."""


@dataclass(frozen=True)
class Quote:
    text: str
    author: str
    source: str = "unknown"
    # ZenQuotes permits reuse only with a visible credit and a link back.
    attribution_url: str | None = None


@dataclass(frozen=True)
class DeliveryWindow:
    """Whether this instant is the right moment to send the local quote."""

    should_send: bool
    reason: str
    local_date: str
    local_now: datetime
    scheduled_for: datetime
    minutes_since_scheduled: int

    @property
    def local_key(self) -> str:
        """One delivery per local date, and the job idempotency key."""
        return f"morning-quote:{self.local_date}"


def _as_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def resolve_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise QuoteError(f"unknown timezone {name!r}") from exc


def compute_window(
    now_utc: datetime,
    *,
    timezone: str,
    hour: int,
    minute: int,
    max_lateness_minutes: int,
) -> DeliveryWindow:
    """Decide whether the given instant is inside today's send window.

    The window opens at the configured local time and closes a fixed number of
    minutes later. Waking late, for example when the scheduler ran an hour
    behind, still sends the quote; waking early never does.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)
    else:
        now_utc = now_utc.astimezone(UTC)
    zone = resolve_zone(timezone)
    local_now = now_utc.astimezone(zone)
    scheduled_local = datetime.combine(
        local_now.date(), clock_time(hour=hour, minute=minute), tzinfo=zone
    )
    elapsed = int((local_now - scheduled_local).total_seconds() // 60)
    should_send = 0 <= elapsed <= max_lateness_minutes
    if should_send:
        reason = "inside_window"
    elif elapsed < 0:
        reason = "before_window"
    else:
        reason = "window_closed"
    return DeliveryWindow(
        should_send=should_send,
        reason=reason,
        local_date=local_now.date().isoformat(),
        local_now=local_now,
        scheduled_for=scheduled_local,
        minutes_since_scheduled=elapsed,
    )


def next_run_local(now_utc: datetime, *, timezone: str, hour: int, minute: int) -> datetime:
    """The next local send time, for the operations log and the run summary."""
    zone = resolve_zone(timezone)
    local_now = now_utc.astimezone(zone)
    candidate = datetime.combine(local_now.date(), clock_time(hour, minute), tzinfo=zone)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate


def _parse_quote(payload: object, source: str, attribution_url: str | None) -> Quote | None:
    """Read both free-API answer shapes and ignore anything else."""
    if isinstance(payload, list):
        # ZenQuotes answers with [{q: ..., a: ..., h: ...}].
        payload = payload[0] if payload else None
    if not isinstance(payload, dict):
        return None
    for text_key, author_key in (("quote", "author"), ("q", "a"), ("text", "author")):
        text = _as_text(payload.get(text_key))
        if not text:
            continue
        return Quote(
            text=text,
            author=_as_text(payload.get(author_key)) or "Unknown",
            source=source,
            attribution_url=attribution_url,
        )
    return None


class FreeQuoteClient:
    """Quote source over the free public APIs; the first usable answer wins.

    A transport can be injected so the tests exercise the parser without the
    network (rules.md 8.3), and the whole object can be replaced by a fake.
    """

    def __init__(
        self,
        *,
        timeout: float = 12.0,
        transport: httpx.BaseTransport | None = None,
        sources: tuple[tuple[str, str | None], ...] = (
            (QUIPPI_URL, None),
            (ZENQUOTES_URL, ZENQUOTES_HOMEPAGE),
        ),
    ) -> None:
        self._timeout = timeout
        self._transport = transport
        self._sources = sources

    def fetch(self) -> Quote:
        errors: list[str] = []
        with httpx.Client(
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=True,
            headers={"User-Agent": "YekisIntelligence/0.3 (morning quote)"},
        ) as client:
            for url, attribution_url in self._sources:
                try:
                    response = client.get(url)
                    response.raise_for_status()
                    quote = _parse_quote(response.json(), url, attribution_url)
                except Exception as exc:  # noqa: BLE001 - every source is optional
                    errors.append(f"{url}: {type(exc).__name__}")
                    continue
                if quote is None:
                    errors.append(f"{url}: empty answer")
                    continue
                return quote
        raise QuoteError("no quote source answered: " + "; ".join(errors))


def fallback_quote(local_date: date) -> Quote:
    """A fixed offline quote so the morning is never silent."""
    text, author = FALLBACK_QUOTES[local_date.toordinal() % len(FALLBACK_QUOTES)]
    return Quote(text=text, author=author, source="builtin")


def format_caption(
    quote: Quote,
    *,
    local_date: date,
    platform_url: str = "https://yekis.com",
    sign_off: str = "",
) -> str:
    """The message body. Plain text, so no Markdown entity can break it."""
    lines = [quote.text.strip(), "", f"- {quote.author.strip() or 'Unknown'}"]
    if sign_off:
        lines += ["", sign_off.strip()]
    if quote.attribution_url:
        lines.append(f"Quote via {quote.attribution_url}")
    if platform_url:
        lines += ["", platform_url]
    caption = "\n".join(lines)
    if len(caption) <= TELETHON_MESSAGE_LIMIT:
        return caption
    # Only an unusually long quote reaches this; the author always survives.
    overflow = len(caption) - TELETHON_MESSAGE_LIMIT
    head = quote.text.strip()[: max(40, len(quote.text.strip()) - overflow - 3)].rstrip()
    return format_caption(
        Quote(
            text=head + "...",
            author=quote.author,
            source=quote.source,
            attribution_url=quote.attribution_url,
        ),
        local_date=local_date,
        platform_url=platform_url,
        sign_off=sign_off,
    )


def _soft_burst(width: int, height: int, radius: int, rays: int = 28):
    """The sunburst, barely softened: crisp lines read as intention, a heavy
    blur just reads as a smudge over the type."""
    from PIL import ImageFilter

    mask = _burst_mask((width, height), (width // 2, height // 2), radius, rays)
    return mask.filter(ImageFilter.GaussianBlur(radius=0.8))


def _add_light(card, mask, position: tuple[int, int], color, *, strength: float) -> None:
    """Add coloured light through a mask instead of pasting flat colour.

    A paste would cover the gradient with an opaque disc and leave a visible
    circle around the light; addition keeps the background intact.
    """
    from PIL import Image, ImageChops

    layer = Image.new("RGB", card.size, (0, 0, 0))
    light = Image.new("RGB", mask.size, color).point(lambda value: int(value * strength))
    layer.paste(light, position, mask)
    # ImageChops.add works in linear light, which keeps gold gold. The default
    # "add" blend on an RGB image is sRGB and turns the warm light grey.
    card.paste(ImageChops.add(card, layer))


def _burst_mask(size: tuple[int, int], center: tuple[int, int], radius: int, rays: int = 28):
    """A sunburst drawn with plain lines; no character is involved."""
    from PIL import Image, ImageDraw

    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    cx, cy = center
    for index in range(rays):
        angle = (2 * math.pi * index) / rays
        inner = radius * 0.3
        outer = radius if index % 2 == 0 else radius * 0.74
        # Thick strokes: a one-pixel line survives antialiasing as a faint
        # grey instead of gold light.
        draw.line(
            [
                (cx + inner * math.cos(angle), cy + inner * math.sin(angle)),
                (cx + outer * math.cos(angle), cy + outer * math.sin(angle)),
            ],
            fill=255,
            width=4 if index % 2 == 0 else 2,
        )
    return mask


FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSerif.ttf",
    "C:/Windows/Fonts/georgia.ttf",
    "C:/Windows/Fonts/times.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/System/Library/Fonts/Supplemental/Georgia.ttf",
    "/Library/Fonts/Georgia.ttf",
)

BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/georgiab.ttf",
    "C:/Windows/Fonts/timesbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "/System/Library/Fonts/Supplemental/Georgia Bold.ttf",
    "/Library/Fonts/Georgia Bold.ttf",
)


def _load_font(settings: Settings, size: int, *, bold: bool = False):
    """First usable font, then the built-in Pillow font as a last resort."""
    from PIL import ImageFont

    candidates = list(BOLD_FONT_CANDIDATES if bold else FONT_CANDIDATES)
    if bold:
        candidates.insert(
            0, settings.morning_quote_font_bold_path or settings.morning_quote_font_path
        )
    else:
        candidates.insert(0, settings.morning_quote_font_path)
    for path in candidates:
        if not path:
            continue
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    logger.warning("morning quote: no TrueType font found, using the built-in font")
    return ImageFont.load_default(size=size)


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and draw.textlength(candidate, font=font) > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _fit_quote(draw, text: str, settings: Settings, max_width: int, max_height: int):
    """The largest type size whose wrapped block fits the card."""
    for size in range(76, 31, -4):
        font = _load_font(settings, size)
        lines = _wrap(draw, text, font, max_width)
        line_height = int(size * 1.42)
        if len(lines) * line_height <= max_height:
            return font, lines, line_height, size
    font = _load_font(settings, 32)
    return font, _wrap(draw, text, font, max_width), int(32 * 1.42), 32


def render_quote_image(
    quote: Quote,
    *,
    local_date: date,
    platform_url: str = "https://yekis.com",
    settings: Settings | None = None,
) -> bytes:
    """Render the quote card as PNG bytes.

    Raises QuoteImageError when Pillow is missing or the card cannot be built;
    the caller then sends the text alone.
    """
    settings = settings or default_settings
    try:
        from PIL import Image, ImageDraw
    except ImportError as exc:  # pragma: no cover - depends on the installation
        raise QuoteImageError("Pillow is not installed") from exc

    width = max(640, int(settings.morning_quote_image_width or 1080))
    height = max(800, int(settings.morning_quote_image_height or 1350))
    try:
        gradient = Image.new("RGB", (1, height))
        for y in range(height):
            ratio = y / max(1, height - 1)
            gradient.putpixel(
                (0, y),
                tuple(int(CARD_TOP[i] + (CARD_BOTTOM[i] - CARD_TOP[i]) * ratio) for i in range(3)),
            )
        card = gradient.resize((width, height))
        draw = ImageDraw.Draw(card)
        margin = int(width * 0.09)
        inner_width = width - 2 * margin

        # Lay the quote out first: the light has to be placed behind the block,
        # not behind a single line, or it fights the type and looks accidental.
        text = quote.text.strip().strip("\u201c\u201d\"'")
        font, lines, line_height, size = _fit_quote(
            draw, text, settings, inner_width, int(height * 0.40)
        )
        start_y = int(height * 0.50) - (len(lines) * line_height) // 2

        # The light lives in the gap between the last quote line and the
        # attribution: centred on that gap, never on the type, so it reads as an
        # accent rather than a smudge behind the words.
        text_bottom = start_y + len(lines) * line_height
        attribution_y = text_bottom + int(height * 0.035)
        # The gap itself is only as tall as the line spacing allows, and the
        # attribution text sits inside it: measure the free band between them
        # instead of assuming the spacing is empty.
        attribution_font = _load_font(settings, 30, bold=True)
        attribution_left = margin + 62 + draw.textlength(
            (quote.author or "Unknown").upper(), font=attribution_font
        )
        # getbbox returns (left, top, right, bottom) as offsets from the draw
        # origin: top is above the baseline and bottom below it, both positive.
        quote_ink_bottom = font.getbbox("Ag.")[3]
        attribution_cap = attribution_font.getbbox("A")[1]
        # The last quote line's origin plus its descender; the attribution's
        # cap-height, measured up from its own draw origin.
        gap_top = text_bottom - line_height + quote_ink_bottom
        gap_bottom = attribution_y + attribution_cap
        radius = max(30, min(96, (gap_bottom - gap_top) // 2))
        glow_size = (radius * 7, radius * 4)
        burst = _soft_burst(*glow_size, radius)
        # Keep the whole light clear of the attribution: half the ring width on
        # either side. A long author name leaves no room, and then the card is
        # better without the accent than with it touching the words.
        free_left = attribution_left + glow_size[0] // 2 + 24
        free_right = width - margin - glow_size[0] // 2
        gap_center_y = int((gap_top + gap_bottom) // 2)
        if free_left <= free_right and radius >= 34:
            center_x = int(max(free_left, min(width // 2, free_right)))
            _add_light(
                card,
                burst,
                (center_x - glow_size[0] // 2, gap_center_y - glow_size[1] // 2),
                CARD_GOLD,
                strength=0.9,
            )
        draw = ImageDraw.Draw(card)

        label_y = int(height * 0.10)
        draw.text(
            (margin, label_y),
            "MOTIVATION",
            font=_load_font(settings, 26, bold=True),
            fill=CARD_GOLD,
        )
        draw.line([(margin, label_y + 42), (margin + 96, label_y + 42)], fill=CARD_GOLD, width=2)

        # Sits above the first line, clear of the type rather than touching it.
        draw.text(
            (margin - 8, start_y - int(size * 1.15)),
            "\u201c",
            font=_load_font(settings, max(64, size * 2), bold=True),
            fill=CARD_GOLD,
        )
        cursor = start_y
        for line in lines:
            draw.text((margin, cursor), line, font=font, fill=CARD_GLYPHS)
            cursor += line_height

        rule_y = attribution_y
        draw.line([(margin + 4, rule_y), (margin + 44, rule_y)], fill=CARD_GOLD, width=2)
        draw.text(
            (margin + 62, rule_y - 20),
            (quote.author or "Unknown").upper(),
            font=_load_font(settings, 30, bold=True),
            fill=CARD_GOLD,
        )

        footer_font = _load_font(settings, 24)
        footer_y = height - int(height * 0.10)
        draw.text(
            (margin, footer_y),
            local_date.strftime("%A, %d %B %Y").upper(),
            font=footer_font,
            fill=CARD_MUTED,
        )
        if platform_url:
            host = platform_url.split("//")[-1].rstrip("/")
            draw.text(
                (width - margin - draw.textlength(host, font=footer_font), footer_y),
                host,
                font=footer_font,
                fill=CARD_MUTED,
            )

        buffer = io.BytesIO()
        card.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()
    except QuoteImageError:
        raise
    except Exception as exc:  # noqa: BLE001 - any render failure degrades to text
        raise QuoteImageError(f"{type(exc).__name__}: {exc}") from exc


def _default_poster(settings: Settings) -> TelegramPoster:
    """Imported here so a disabled quote never pays for the Telegram imports."""
    from app.integrations.telegram.publisher import TelegramPoster

    return TelegramPoster(settings=settings)


def channel_is_allowed(settings: Settings, channel: str) -> bool:
    """Reuse the publication allowlist; never invent a second policy."""
    from app.services.publishing import allowed_channels

    try:
        reference = channel_reference(channel)
    except Exception:  # noqa: BLE001 - an unparsable channel cannot be allowed
        return False
    return reference in allowed_channels(settings)


@dataclass(frozen=True)
class DeliveryPlan:
    """What this run would do, decided without contacting anyone."""

    local_date: str
    local_time: str
    timezone: str
    scheduled_for: str
    next_run: str
    minutes_since_scheduled: int
    outcome: str
    channel: str = ""

    @property
    def local_key(self) -> str:
        return f"morning-quote:{self.local_date}"

    @property
    def sends(self) -> bool:
        return self.outcome == "send_now"

    def as_value(self, *extra: tuple[str, object]) -> dict:
        payload: dict = {
            "local_date": self.local_date,
            "local_time": self.local_time,
            "timezone": self.timezone,
            "scheduled_for": self.scheduled_for,
            "next_run": self.next_run,
            "minutes_since_scheduled": self.minutes_since_scheduled,
            "outcome": self.outcome,
        }
        if self.channel:
            payload["channel"] = self.channel
        for key, item in extra:
            payload[key] = item
        return payload


@dataclass(frozen=True)
class MorningQuoteIntent:
    """What a send reported, so the worker can decide whether to retry."""

    status: str
    value: dict
    send_failed: bool = False


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _plan_common(window: DeliveryWindow, now_utc: datetime, settings: Settings) -> dict:
    return {
        "local_date": window.local_date,
        "local_time": window.local_now.isoformat(),
        "timezone": settings.morning_quote_timezone,
        "scheduled_for": window.scheduled_for.isoformat(),
        "next_run": next_run_local(
            now_utc,
            timezone=settings.morning_quote_timezone,
            hour=settings.morning_quote_hour,
            minute=settings.morning_quote_minute,
        ).isoformat(),
        "minutes_since_scheduled": window.minutes_since_scheduled,
    }


def plan_morning_quote(*, now: datetime, settings: Settings | None = None) -> DeliveryPlan:
    """Decide what this run would do, without fetching, rendering, or sending.

    The caller must be able to check whether the day is already delivered
    *before* the quote is fetched: a slot that posts first and only then
    discovers the day is done has already sent twice.
    """
    settings = settings or default_settings
    now_utc = _as_utc(now)
    window = compute_window(
        now_utc,
        timezone=settings.morning_quote_timezone,
        hour=settings.morning_quote_hour,
        minute=settings.morning_quote_minute,
        max_lateness_minutes=settings.morning_quote_timezone_tolerance_minutes,
    )
    logger.info(
        "morning quote tick at %s: %s (scheduled %s)",
        window.local_now.isoformat(),
        window.reason,
        window.scheduled_for.isoformat(),
    )
    common = _plan_common(window, now_utc, settings)
    if not window.should_send:
        # The whole delivery window is behind us for today.
        deadline = max(settings.morning_quote_slot_list) + 5
        outcome = "missed_window" if window.minutes_since_scheduled > deadline else "not_in_window"
        return DeliveryPlan(**common, outcome=outcome)

    channel = settings.morning_quote_target_channel
    if not channel_is_allowed(settings, channel):
        # The publication guard: an unlisted channel is never messaged.
        logger.error("morning quote target %r is not in the publishing allowlist", channel)
        return DeliveryPlan(**common, outcome="channel_not_allowed", channel=channel)
    return DeliveryPlan(**common, outcome="send_now", channel=channel)


def send_morning_quote(
    plan: DeliveryPlan,
    *,
    settings: Settings | None = None,
    quote_client: FreeQuoteClient | None = None,
    poster: Callable[[], TelegramPoster] | None = None,
) -> MorningQuoteIntent:
    """Fetch, render, and post the quote described by a plan that sends."""
    if not plan.sends:
        raise ValueError(f"plan {plan.outcome!r} must not be sent")
    settings = settings or default_settings
    local_date = date.fromisoformat(plan.local_date)
    client = quote_client or FreeQuoteClient(timeout=settings.morning_quote_http_timeout_seconds)
    try:
        quote = client.fetch()
    except QuoteError as exc:
        logger.warning("morning quote source unavailable, built-in quote used: %s", exc)
        quote = fallback_quote(local_date)
    extra: list[tuple[str, object]] = [
        ("quote_source", quote.source),
        ("quote_author", quote.author),
    ]

    image: bytes | None = None
    try:
        image = render_quote_image(
            quote,
            local_date=local_date,
            platform_url=settings.platform_url,
            settings=settings,
        )
    except QuoteImageError as exc:
        # Text is better than silence; the quote still goes out.
        logger.warning("morning quote card not rendered, sending text only: %s", exc)
    extra.append(("image_bytes", len(image) if image else 0))

    caption = format_caption(
        quote,
        local_date=local_date,
        platform_url=settings.platform_url,
        sign_off=settings.morning_quote_sign_off,
    )
    factory = poster or (lambda: _default_poster(settings))
    try:
        with factory() as publisher:
            ref = publisher.post(plan.channel, caption=caption, image=image)
    except Exception as exc:  # noqa: BLE001 - the caller records and retries
        logger.error("morning quote could not be delivered: %s", exc)
        return MorningQuoteIntent(
            status="failed",
            value=plan.as_value(
                ("outcome", "send_failed"),
                ("error", f"{type(exc).__name__}: {exc}"[:400]),
                *extra,
            ),
            send_failed=True,
        )

    logger.info("morning quote delivered to %s for %s", plan.channel, plan.local_date)
    return MorningQuoteIntent(
        status="succeeded",
        value=plan.as_value(
            ("outcome", "sent"),
            ("with_image", image is not None),
            ("external_message_id", ref.external_message_id),
            *extra,
        ),
    )