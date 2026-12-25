"""Calendar-driven reminders for Liderazgo calls."""

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core.community_timezone import DEFAULT_COMMUNITY_TIMEZONE
from tools.local.calendar_api import (
    fetch_upcoming_events,
    get_calendar_service_with_creds,
)
from tools.local.data_manager import save_json


logger = logging.getLogger(__name__)


def _event_start(event, timezone):
    """Return a timed Google Calendar event start in the community timezone."""
    start = event.get("start", {})
    value = start.get("dateTime")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    return parsed.astimezone(timezone)


def _event_key(event, start):
    """Build a stable key for one recurring event occurrence."""
    series_id = event.get("recurringEventId") or event.get("id")
    if not series_id:
        return None
    return f"{series_id}:{start.isoformat()}"


def _event_matches(event, marker):
    """Return whether a non-cancelled event title contains the configured marker."""
    if event.get("status") == "cancelled":
        return False
    title = str(event.get("summary", "")).strip()
    return bool(marker and marker.casefold() in title.casefold())


def _due_stage(event_start, now, config):
    """Return the most urgent configured reminder stage currently due."""
    if event_start <= now:
        return None

    same_day_mode = config.get("LIDERAZGO_SAME_DAY_MODE", "morning")
    same_day_due = False
    if same_day_mode == "hours_before":
        lead_hours = config.get("LIDERAZGO_SAME_DAY_LEAD_HOURS", 3)
        same_day_due = now >= event_start - timedelta(hours=lead_hours)
    elif event_start.date() == now.date():
        send_hour = config.get("LIDERAZGO_SAME_DAY_HOUR", 9)
        scheduled = event_start.replace(
            hour=send_hour,
            minute=0,
            second=0,
            microsecond=0,
        )
        same_day_due = scheduled < event_start and now >= scheduled
    if same_day_due:
        return "same_day"

    remaining = event_start - now
    for days in sorted(config.get("LIDERAZGO_REMINDER_DAYS", (7, 3, 1))):
        if remaining <= timedelta(days=days):
            return f"{days}d"
    return None


def _format_reminder(event, event_start, stage, timezone_name):
    """Format a concise Spanish group and private reminder."""
    title = str(event.get("summary", "Llamada de Liderazgo")).strip()
    if stage == "same_day":
        lead = "La llamada de Liderazgo es hoy."
    else:
        days = int(stage[:-1])
        day_label = "día" if days == 1 else "días"
        lead = f"Recordatorio de {days} {day_label} antes de la llamada de Liderazgo."

    lines = [
        lead,
        title,
        f"Fecha y hora: {event_start.strftime('%d/%m/%Y, %I:%M %p')} ({timezone_name})",
    ]
    location = str(event.get("location", "")).strip()
    if location:
        lines.append(f"Lugar: {location}")
    event_url = str(event.get("htmlLink", "")).strip()
    if event_url:
        lines.append(event_url)
    return "\n".join(lines)


def _fetch_liderazgo_events(config, lookahead_days):
    """Fetch expanded Google Calendar occurrences from the configured calendar."""
    service = get_calendar_service_with_creds(
        config["SCOPES"],
        config["SERVICE_ACCOUNT_FILE"],
    )
    return fetch_upcoming_events(
        service,
        config["LIDERAZGO_CALENDAR_ID"],
        days=lookahead_days,
    )


def _known_user_ids(state):
    """Return unique Telegram IDs with stored bot-user metadata."""
    metadata = state.get("telegram_metadata", {})
    if not isinstance(metadata, dict):
        return ()
    users = metadata.get("users", {})
    if not isinstance(users, dict):
        return ()

    user_ids = set()
    for key, user in users.items():
        if not isinstance(user, dict):
            continue
        try:
            user_id = int(user.get("id", key))
        except (TypeError, ValueError):
            continue
        if user_id > 0:
            user_ids.add(user_id)
    return tuple(sorted(user_ids))


def _is_current_group_member(chat_member):
    """Return whether Telegram reports an active group membership."""
    status = str(getattr(chat_member, "status", "")).lower()
    if status in {"creator", "administrator", "member"}:
        return True
    return status == "restricted" and bool(getattr(chat_member, "is_member", False))


async def _save_reminder_state(config, reminders):
    """Persist successful reminder deliveries atomically."""
    try:
        await asyncio.to_thread(
            save_json,
            config["LIDERAZGO_REMINDER_STATE_FILE"],
            reminders,
            raise_on_error=True,
        )
    except Exception:
        logger.exception("Could not persist Liderazgo reminder delivery state.")


async def _deliver_stage(context, config, state, event, event_key, stage, text):
    """Deliver one stage independently to the group and verified current members."""
    group_id = config.get("LIDERAZGO_GROUP_ID", 0)
    if not group_id:
        logger.warning("Liderazgo reminders are enabled without a group ID.")
        return

    reminders = state.get("liderazgo_reminders")
    if not isinstance(reminders, dict):
        reminders = {}
        state["liderazgo_reminders"] = reminders
    event_state = reminders.get(event_key)
    if not isinstance(event_state, dict):
        event_state = {"stages": {}}
        reminders[event_key] = event_state
    event_state["event_id"] = event.get("id")
    event_state["event_start"] = event.get("start", {}).get("dateTime")
    stages = event_state.get("stages")
    if not isinstance(stages, dict):
        stages = {}
        event_state["stages"] = stages
    stage_state = stages.get(stage)
    if not isinstance(stage_state, dict):
        stage_state = {"group_sent": False, "users_sent": []}
        stages[stage] = stage_state
    if not isinstance(stage_state.get("users_sent"), list):
        stage_state["users_sent"] = []
    if not stage_state.get("group_sent", False):
        try:
            await context.bot.send_message(
                chat_id=group_id,
                text=text,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception(
                "Could not send Liderazgo reminder to group for event %s stage %s.",
                event_key,
                stage,
            )
        else:
            stage_state["group_sent"] = True
            await _save_reminder_state(config, reminders)

    sent_users = {str(user_id) for user_id in stage_state.get("users_sent", [])}
    for user_id in _known_user_ids(state):
        user_key = str(user_id)
        if user_key in sent_users:
            continue
        try:
            chat_member = await context.bot.get_chat_member(group_id, user_id)
        except Exception:
            logger.warning(
                "Could not verify Liderazgo group membership for user %s; skipping DM.",
                user_id,
                exc_info=True,
            )
            continue
        if not _is_current_group_member(chat_member):
            continue
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=text,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception(
                "Could not send Liderazgo reminder to user %s for event %s stage %s.",
                user_id,
                event_key,
                stage,
            )
            continue
        stage_state.setdefault("users_sent", []).append(user_key)
        sent_users.add(user_key)
        await _save_reminder_state(config, reminders)

async def check_liderazgo_call_reminders(context, config, state, now=None):
    """Send due call reminders to the configured group and verified members."""
    if not config.get("ENABLE_LIDERAZGO_REMINDERS", False):
        return

    calendar_id = str(config.get("LIDERAZGO_CALENDAR_ID", "")).strip()
    marker = str(config.get("LIDERAZGO_CALL_TITLE_MARKER", "")).strip()
    if not calendar_id or not marker:
        logger.warning(
            "Liderazgo reminders are enabled but the calendar ID or title marker is missing."
        )
        return

    timezone_name = config.get(
        "COMMUNITY_TIMEZONE",
        DEFAULT_COMMUNITY_TIMEZONE,
    )
    try:
        timezone = ZoneInfo(timezone_name)
    except Exception:
        logger.exception("Invalid timezone for Liderazgo reminders.")
        return

    reminder_days = config.get("LIDERAZGO_REMINDER_DAYS", (7, 3, 1))
    lookahead_days = max(8, max(reminder_days, default=7) + 1)
    try:
        events, _ = await asyncio.to_thread(
            _fetch_liderazgo_events,
            config,
            lookahead_days,
        )
    except Exception:
        logger.exception("Could not fetch Liderazgo calls from Google Calendar.")
        return

    current_time = now or datetime.now(timezone)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone)
    current_time = current_time.astimezone(timezone)
    for event in events:
        if not _event_matches(event, marker):
            continue
        event_start = _event_start(event, timezone)
        if event_start is None:
            logger.warning("Skipping untimed Liderazgo event %s.", event.get("id"))
            continue
        event_key = _event_key(event, event_start)
        if event_key is None:
            logger.warning("Skipping Liderazgo event without an ID.")
            continue
        stage = _due_stage(event_start, current_time, config)
        if stage is None:
            continue
        text = _format_reminder(event, event_start, stage, timezone_name)
        try:
            await _deliver_stage(
                context,
                config,
                state,
                event,
                event_key,
                stage,
                text,
            )
        except Exception:
            logger.exception(
                "Could not persist Liderazgo reminder for event %s stage %s.",
                event_key,
                stage,
            )
