"""Register the Telegram webhook that makes the review buttons work.

    python -m scripts.setup_telegram_webhook            # register the default URL
    python -m scripts.setup_telegram_webhook --status   # only report the current state
    python -m scripts.setup_telegram_webhook --url https://host/api/v1/telegram/webhook

The Approve and Reject buttons only work when Telegram has somewhere to
deliver the click. Without a webhook the buttons are inert and every reminder
looks broken. The secret is derived from the bot token, so nothing has to be
configured on the deployment side.
"""

from __future__ import annotations

import argparse

import httpx

from app.config import settings
from app.routers.telegram import webhook_secret


def _info(token: str) -> dict:
    response = httpx.get(
        f"https://api.telegram.org/bot{token}/getWebhookInfo", timeout=30.0
    )
    return response.json().get("result", {})


def _report(info: dict) -> None:
    print(f"url:            {info.get('url') or '(none)'}")
    print(f"pending:        {info.get('pending_update_count')}")
    print(f"last error:     {info.get('last_error_message') or '(none)'}")
    print(f"allowed:        {info.get('allowed_updates') or ['all']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Register the Telegram webhook.")
    parser.add_argument("--url", default="", help="webhook URL, defaults to the console host")
    parser.add_argument("--status", action="store_true", help="report without registering")
    args = parser.parse_args()

    token = settings.telegram_bot_token
    if not token:
        print("TELEGRAM_BOT_TOKEN is not configured")
        return 1

    if args.status:
        _report(_info(token))
        return 0

    url = args.url or f"{settings.admin_console_url.rstrip('/')}/api/v1/telegram/webhook"
    payload = {
        "url": url,
        "secret_token": webhook_secret(settings),
        "allowed_updates": ["callback_query"],
        "drop_pending_updates": False,
    }
    response = httpx.post(
        f"https://api.telegram.org/bot{token}/setWebhook", json=payload, timeout=30.0
    )
    body = response.json()
    print(f"setWebhook: {body.get('ok')} {body.get('description') or ''}")
    if not body.get("ok"):
        return 1
    _report(_info(token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
