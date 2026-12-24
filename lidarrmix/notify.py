"""Optional webhook notifications (webHook=... in extended.conf)."""
from __future__ import annotations

import logging

import requests

log = logging.getLogger("notify")


def webhook(settings, event: str, message: str) -> None:
    url = settings.str("webHook")
    if not url:
        return
    try:
        requests.post(url, json={"event": event, "message": message, "content": f"{event}: {message}"},
                      timeout=15)
    except requests.RequestException as e:
        log.warning("Webhook failed: %s", e)
