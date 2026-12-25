"""Tests for calendar-driven Liderazgo call reminders."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from core import liderazgo_reminders
from tools.local.data_manager import load_json


COMMUNITY_TZ = "America/Mexico_City"


def _config(state_file, **overrides):
    """Build a minimal enabled Liderazgo reminder configuration."""
    config = {
        "ENABLE_LIDERAZGO_REMINDERS": True,
        "LIDERAZGO_CALENDAR_ID": "liderazgo-calendar@example.com",
        "LIDERAZGO_CALL_TITLE_MARKER": "Liderazgo",
        "LIDERAZGO_GROUP_ID": -100123,
        "LIDERAZGO_REMINDER_DAYS": (7, 3, 1),
        "LIDERAZGO_SAME_DAY_MODE": "morning",
        "LIDERAZGO_SAME_DAY_HOUR": 9,
        "LIDERAZGO_SAME_DAY_LEAD_HOURS": 3,
        "LIDERAZGO_REMINDER_STATE_FILE": str(state_file),
        "COMMUNITY_TIMEZONE": COMMUNITY_TZ,
        "SCOPES": ["calendar.readonly"],
        "SERVICE_ACCOUNT_FILE": "google_calendar.json",
    }
    config.update(overrides)
    return config


def _event(*, event_id="call-series", title="Liderazgo call", start=None, **fields):
    """Build a timed Google Calendar event occurrence."""
    event = {
        "id": event_id,
        "summary": title,
        "start": {"dateTime": start or "2027-01-12T22:00:00Z"},
        "htmlLink": "https://calendar.example/call",
    }
    event.update(fields)
    return event


def test_event_matching_ignores_canceled_events_and_is_case_insensitive():
    """Only active events whose title contains the configured marker match."""
    assert liderazgo_reminders._event_matches(
        _event(title="LIDERAZGO: sesión"), "Liderazgo"
    )
    assert not liderazgo_reminders._event_matches(
        _event(title="Community meetup"), "Liderazgo"
    )
    assert not liderazgo_reminders._event_matches(
        _event(status="cancelled"), "Liderazgo"
    )


def test_recurring_occurrences_have_distinct_stable_keys():
    """Recurring occurrences use the series ID plus their local start time."""
    from zoneinfo import ZoneInfo

    timezone_info = ZoneInfo(COMMUNITY_TZ)
    first = _event(
        event_id="occurrence-a",
        recurringEventId="call-series",
        start="2027-01-12T22:00:00Z",
    )
    second = _event(
        event_id="occurrence-b",
        recurringEventId="call-series",
        start="2027-01-26T22:00:00Z",
    )
    first_start = liderazgo_reminders._event_start(first, timezone_info)
    second_start = liderazgo_reminders._event_start(second, timezone_info)

    assert liderazgo_reminders._event_key(first, first_start) == (
        "call-series:2027-01-12T16:00:00-06:00"
    )
    assert liderazgo_reminders._event_key(first, first_start) != (
        liderazgo_reminders._event_key(second, second_start)
    )


def test_reminder_stages_follow_offsets_and_same_day_configuration():
    """Configured day offsets and both same-day modes select the expected stage."""
    from zoneinfo import ZoneInfo

    timezone_info = ZoneInfo(COMMUNITY_TZ)
    event_start = datetime(2027, 1, 12, 16, 0, tzinfo=timezone_info)
    config = {
        "LIDERAZGO_REMINDER_DAYS": (7, 3, 1),
        "LIDERAZGO_SAME_DAY_MODE": "morning",
        "LIDERAZGO_SAME_DAY_HOUR": 9,
        "LIDERAZGO_SAME_DAY_LEAD_HOURS": 3,
    }

    assert liderazgo_reminders._due_stage(
        event_start, event_start - timedelta(days=7), config
    ) == "7d"
    assert liderazgo_reminders._due_stage(
        event_start, event_start - timedelta(days=3), config
    ) == "3d"
    assert liderazgo_reminders._due_stage(
        event_start, event_start - timedelta(days=1), config
    ) == "1d"
    assert liderazgo_reminders._due_stage(
        event_start,
        datetime(2027, 1, 12, 9, 0, tzinfo=timezone_info),
        config,
    ) == "same_day"

    config["LIDERAZGO_SAME_DAY_MODE"] = "hours_before"
    assert liderazgo_reminders._due_stage(
        event_start,
        datetime(2027, 1, 12, 13, 0, tzinfo=timezone_info),
        config,
    ) == "same_day"
    assert liderazgo_reminders._due_stage(event_start, event_start, config) is None


def test_event_fetch_uses_configured_calendar_and_expands_lookahead(monkeypatch):
    """Calendar lookup uses the Liderazgo calendar and the longest offset window."""
    received = {}
    service = object()

    def get_service(scopes, credentials_file):
        received["service_args"] = (scopes, credentials_file)
        return service

    def fetch_events(actual_service, calendar_id, days):
        received["fetch_args"] = (actual_service, calendar_id, days)
        return [], datetime.now(timezone.utc)

    monkeypatch.setattr(
        liderazgo_reminders,
        "get_calendar_service_with_creds",
        get_service,
    )
    monkeypatch.setattr(
        liderazgo_reminders,
        "fetch_upcoming_events",
        fetch_events,
    )
    config = _config("unused.json", LIDERAZGO_REMINDER_DAYS=(10, 3, 1))

    liderazgo_reminders._fetch_liderazgo_events(config, lookahead_days=11)

    assert received["service_args"] == (
        ["calendar.readonly"],
        "google_calendar.json",
    )
    assert received["fetch_args"] == (
        service,
        "liderazgo-calendar@example.com",
        11,
    )


class FakeBot:
    """Track sends and return configured Telegram membership states."""

    def __init__(self):
        """Initialize message attempts and user membership responses."""
        self.send_attempts = []
        self.delivered = []
        self.member_checks = []
        self.user_202_attempts = 0

    async def get_chat_member(self, chat_id, user_id):
        """Return membership, or fail closed for one configured user."""
        self.member_checks.append((chat_id, user_id))
        if user_id == 404:
            raise RuntimeError("membership lookup unavailable")
        status = {
            101: "member",
            202: "administrator",
            303: "left",
            505: "restricted",
        }[user_id]
        return SimpleNamespace(status=status, is_member=user_id == 505)

    async def send_message(self, *, chat_id, text, disable_web_page_preview):
        """Fail the first DM attempt to user 202, then record successful sends."""
        self.send_attempts.append(chat_id)
        if chat_id == 202:
            self.user_202_attempts += 1
            if self.user_202_attempts == 1:
                raise RuntimeError("temporary DM delivery failure")
        self.delivered.append(chat_id)


def test_due_reminders_are_deduplicated_and_member_failures_are_isolated(
    monkeypatch, tmp_path
):
    """Successful group and member deliveries persist across polls and restart."""
    state_file = tmp_path / "liderazgo-reminders.json"
    current_time = datetime(2027, 1, 5, 22, 0, tzinfo=timezone.utc)
    call = _event(
        recurringEventId="leadership-biweekly",
        event_id="leadership-instance-2027-01-12",
        title="Liderazgo: llamada quincenal",
    )
    events = [
        call,
        _event(title="Public community event"),
        _event(title="Liderazgo cancelada", status="cancelled"),
    ]
    lookahead = []

    def fetch(config, days):
        lookahead.append((config["LIDERAZGO_CALENDAR_ID"], days))
        return events, current_time

    monkeypatch.setattr(
        liderazgo_reminders,
        "_fetch_liderazgo_events",
        fetch,
    )
    config = _config(state_file)
    state = {
        "telegram_metadata": {
            "users": {
                str(user_id): {"id": user_id}
                for user_id in (101, 202, 303, 404, 505)
            }
        }
    }
    bot = FakeBot()
    context = SimpleNamespace(bot=bot)

    asyncio.run(
        liderazgo_reminders.check_liderazgo_call_reminders(
            context, config, state, now=current_time
        )
    )
    state = {"liderazgo_reminders": load_json(str(state_file), {})}
    state["telegram_metadata"] = {
        "users": {
            str(user_id): {"id": user_id}
            for user_id in (101, 202, 303, 404, 505)
        }
    }
    asyncio.run(
        liderazgo_reminders.check_liderazgo_call_reminders(
            context, config, state, now=current_time
        )
    )
    persisted = load_json(str(state_file), {})
    restarted_state = {
        "liderazgo_reminders": persisted,
        "telegram_metadata": state["telegram_metadata"],
    }
    asyncio.run(
        liderazgo_reminders.check_liderazgo_call_reminders(
            context, config, restarted_state, now=current_time
        )
    )

    assert lookahead == [(config["LIDERAZGO_CALENDAR_ID"], 8)] * 3
    assert bot.delivered.count(config["LIDERAZGO_GROUP_ID"]) == 1
    assert bot.delivered.count(101) == 1
    assert bot.delivered.count(202) == 1
    assert bot.delivered.count(505) == 1
    assert 303 not in bot.delivered
    assert 404 not in bot.delivered
    assert bot.user_202_attempts == 2
    assert bot.send_attempts.count(config["LIDERAZGO_GROUP_ID"]) == 1
    assert persisted["leadership-biweekly:2027-01-12T16:00:00-06:00"][
        "stages"
    ]["7d"]["group_sent"] is True


def test_disabled_reminders_do_not_fetch_or_send(monkeypatch, tmp_path):
    """The disabled-by-default job has no calendar or Telegram side effects."""
    def unexpected_fetch(*args, **kwargs):
        raise AssertionError("disabled Liderazgo reminders must not fetch events")

    monkeypatch.setattr(
        liderazgo_reminders,
        "_fetch_liderazgo_events",
        unexpected_fetch,
    )
    bot = FakeBot()
    config = _config(tmp_path / "state.json", ENABLE_LIDERAZGO_REMINDERS=False)

    asyncio.run(
        liderazgo_reminders.check_liderazgo_call_reminders(
            SimpleNamespace(bot=bot),
            config,
            {},
        )
    )

    assert bot.send_attempts == []
