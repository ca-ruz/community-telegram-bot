"""Publish the active member roster to an external members-only service.

A community website can let members log in with Telegram and needs to know
which Telegram accounts are active members. This module sends only the
Telegram IDs of active members, never names, plans or payment data.
"""

import json
import logging
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

DEFAULT_ROSTER_EXPORT_INTERVAL_SECONDS = 900
MIN_ROSTER_EXPORT_INTERVAL_SECONDS = 60


def build_roster_export(members):
    """Return the export payload: sorted Telegram IDs of active members."""
    telegram_ids = set()
    if isinstance(members, dict):
        for member in members.values():
            if not isinstance(member, dict) or not member.get("active", True):
                continue
            try:
                telegram_id = int(str(member.get("telegram_id", "")).strip())
            except ValueError:
                continue
            if telegram_id > 0:
                telegram_ids.add(telegram_id)
    return {"telegram_ids": sorted(telegram_ids)}


def parse_roster_export_interval(value):
    """Parse the interval setting, falling back to the default when invalid."""
    try:
        seconds = int(str(value).strip())
    except ValueError:
        return DEFAULT_ROSTER_EXPORT_INTERVAL_SECONDS
    return max(MIN_ROSTER_EXPORT_INTERVAL_SECONDS, seconds)


def roster_export_enabled(config):
    """Export runs only when both the URL and the token are configured."""
    return bool(config.get("ROSTER_EXPORT_URL") and config.get("ROSTER_EXPORT_TOKEN"))


def push_roster(url, token, members, timeout_seconds=15):
    """Send the roster with an HTTP PUT. Returns True when the service accepts it.

    Only https URLs are accepted (plus http to localhost for tests), so the
    token and the roster never travel unencrypted.
    """
    try:
        parts = urlsplit(url)
        local = parts.hostname in ("127.0.0.1", "localhost", "::1")
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            logger.error("Roster export skipped: ROSTER_EXPORT_URL must use https.")
            return False
        payload = build_roster_export(members)
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="PUT",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        with urlopen(request, timeout=timeout_seconds) as response:
            accepted = 200 <= response.status < 300
    except Exception as error:  # network errors must never stop the bot
        logger.warning("Roster export failed: %s", type(error).__name__)
        return False
    if accepted:
        logger.info("Roster export sent: %d active members.", len(payload["telegram_ids"]))
    return accepted
