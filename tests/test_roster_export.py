"""Tests for publishing the active member roster."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from core.roster_export import (
    DEFAULT_ROSTER_EXPORT_INTERVAL_SECONDS,
    build_roster_export,
    parse_roster_export_interval,
    push_roster,
    roster_export_enabled,
)

MEMBERS = {
    "member-001": {"name": "Ana", "telegram_id": "222", "active": True},
    "member-002": {"name": "Beto", "telegram_id": 111},
    "member-003": {"name": "Caro", "telegram_id": "333", "active": False},
    "member-004": {"name": "Dani", "telegram_id": ""},
    "member-005": {"name": "Eli", "telegram_id": "not-a-number"},
    "member-006": {"name": "Ana again", "telegram_id": 222, "active": True},
    "member-007": "broken record",
}


def test_export_lists_only_active_members_with_valid_ids():
    """Inactive members and records without a usable Telegram ID are left out."""
    assert build_roster_export(MEMBERS) == {"telegram_ids": [111, 222]}


def test_export_contains_no_personal_data():
    """Only Telegram IDs leave the bot."""
    payload = json.dumps(build_roster_export(MEMBERS))
    assert "Ana" not in payload and "name" not in payload


@pytest.mark.parametrize("members", [None, [], "x", {}])
def test_export_of_empty_or_invalid_roster_is_empty(members):
    assert build_roster_export(members) == {"telegram_ids": []}


def test_enabled_only_with_url_and_token():
    assert roster_export_enabled({"ROSTER_EXPORT_URL": "https://x/r", "ROSTER_EXPORT_TOKEN": "t"})
    assert not roster_export_enabled({"ROSTER_EXPORT_URL": "https://x/r", "ROSTER_EXPORT_TOKEN": ""})
    assert not roster_export_enabled({"ROSTER_EXPORT_URL": "", "ROSTER_EXPORT_TOKEN": "t"})
    assert not roster_export_enabled({})


@pytest.mark.parametrize(
    "value, expected",
    [("", DEFAULT_ROSTER_EXPORT_INTERVAL_SECONDS), ("abc", DEFAULT_ROSTER_EXPORT_INTERVAL_SECONDS),
     ("300", 300), ("5", 60)],
)
def test_interval_parsing(value, expected):
    assert parse_roster_export_interval(value) == expected


def test_plain_http_to_a_remote_host_is_refused():
    """The token must never travel unencrypted."""
    assert push_roster("http://members.example.org/roster", "token", MEMBERS) is False


def test_malformed_url_is_rejected_without_raising():
    """Invalid URL configuration must not escape the scheduled export job."""
    assert push_roster("https://[invalid/roster", "token", MEMBERS) is False


@pytest.fixture
def receiver():
    """A local stand-in for the website that records what it receives."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_PUT(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("Authorization"), json.loads(body)))
            ok = self.headers.get("Authorization") == "Bearer good-token"
            self.send_response(200 if ok else 401)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/roster", seen
    server.shutdown()
    server.server_close()


def test_push_sends_roster_with_bearer_token(receiver):
    url, seen = receiver
    assert push_roster(url, "good-token", MEMBERS) is True
    assert seen == [("/roster", "Bearer good-token", {"telegram_ids": [111, 222]})]


def test_push_reports_rejection_without_raising(receiver):
    url, _ = receiver
    assert push_roster(url, "wrong-token", MEMBERS) is False


def test_push_survives_unreachable_service():
    assert push_roster("http://127.0.0.1:9/roster", "token", MEMBERS) is False
