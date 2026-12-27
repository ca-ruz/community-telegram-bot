import asyncio
import copy
import os
import logging
from datetime import datetime, timezone
from functools import partial
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dotenv import load_dotenv
from telegram import BotCommand, BotCommandScopeChat
from telegram.ext import ApplicationBuilder, CommandHandler, CallbackQueryHandler, MessageHandler, filters, ContextTypes
from bot.handlers.user import start, menu, subscriptions, meetup, eventos, bitdevs, web, coffee_schedule, button_click
from bot.handlers.admin import (
    broadcast, send_test_message, handle_send_test_message_confirmation,
    draft, handle_draft_selection, handle_auto_draft,
    handle_publish, handle_clear_pending_promo, add_group, remove_group,
    list_groups, list_users, group_notifications, check_prompt, check_prompts, help_admin, pending_promo, status,
    handle_admin_reply, add_event, handle_add_confirm, delete_event, handle_delete_selection,
    edit_event_start, handle_edit_selection, handle_edit_confirm, handle_admin_chat, handle_voice_admin,
    coffee_host, remind, manual_promo, linked_promo, linked_promo_done,
    linked_promo_cancel, handle_admin_photo, monthly_calendar, payments,
    member_invoice_request, handle_member_invoice_period_selection,
    handle_member_invoice_issue,
    handle_payment_review, handle_payment_period, handle_payment_status,
    payment_recover,
    payment_rate,
    member_invoice_test, handle_member_invoice_confirmation,
    handle_status_detail,
    payment_test,
    manage_members,
    flyers, handle_imported_flyer_selection,
    handle_manual_promo_send_now, handle_manual_promo_test,
    handle_manual_promo_schedule,
    handle_manual_promo_cancel,
)
from core.promoter import check_calendar
from core.coffee_hosts import (
    check_coffee_host_reminders,
    load_coffee_hosts,
    load_coffee_schedule,
    parse_reminder_rules,
)
from core.manual_promos import check_manual_promo_reminders, load_manual_promos
from core.liderazgo_reminders import check_liderazgo_call_reminders
from core.monthly_calendar import load_monthly_calendar
from core.coworking import check_coworking_notifications, load_coworking_state
from core.event_registrations import load_event_registrations
from core.group_notification_routing import load_group_notification_categories
from core.imported_events import load_imported_events
from core.notification_preferences import load_notification_preferences
from core.telegram_metadata import load_telegram_metadata
from core.membership_pricing import load_membership_plans
from core.payment_test_state import (
    load_payment_test_state,
    parse_payment_test_amount_sats,
)
from core.membership_exchange import capture_monthly_mxn_btc_rate
from core.roster_export import (
    parse_roster_export_interval,
    push_roster,
    roster_export_enabled,
)
from core.membership_payments import (
    check_payment_invoice_status,
    check_payment_test_invoice_status,
    check_payment_reminders,
    current_billing_period,
    deliver_membership_settlement_notifications,
    load_members,
    load_multi_period_payment_state,
    next_billing_period,
    save_multi_period_payment_state,
    synchronize_multi_period_payment_state,
)
from tools.local.data_manager import load_json, load_reminder_rules
from tools.local.meetup_ics import (
    DEFAULT_LOOKAHEAD_DAYS,
    DEFAULT_MEETUP_ICS_USER_AGENT,
)
from core.community_timezone import configure_community_timezone
from core.membership_invoice_policy import membership_invoice_policy_summary
from core.payment_sheets import (
    payment_sheets_enabled,
    sync_membership_payment_state_to_sheets,
)
from services.openai_service import OpenAIService

# Load environment
load_dotenv()

# --- LOGGING CONFIGURATION ---
log_file = "data/bot.log"
logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    datefmt='%m/%d %H:%M',
    handlers=[
        logging.FileHandler(log_file),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("BTCGDL_Bot")

# Silence noisy third-party libraries
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("googleapiclient").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.ERROR)


def parse_env_bool(name, default):
    """Parse a boolean environment variable with a safe fallback."""
    raw_value = os.getenv(name)
    if raw_value is None:
        return default

    normalized = raw_value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False

    logger.warning("Invalid boolean value for %s; using default %s.", name, default)
    return default


def parse_env_int(name, default):
    """Parse an integer environment variable with a safe fallback."""
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        return int(raw_value.strip())
    except ValueError:
        logger.warning("Invalid integer value for %s; using default %s.", name, default)
        return default


def parse_positive_env_int(name, default):
    """Parse a positive integer environment variable with a safe fallback."""
    value = parse_env_int(name, default)
    if value > 0:
        return value
    logger.warning("Invalid positive integer value for %s; using default %s.", name, default)
    return default


def parse_env_positive_int_list(name, default):
    """Parse a comma-separated list of unique positive integers."""
    raw_value = os.getenv(name)
    if raw_value is None:
        return tuple(default)
    try:
        values = tuple(dict.fromkeys(
            int(item.strip()) for item in raw_value.split(",") if item.strip()
        ))
    except ValueError:
        values = ()
    if values and all(value > 0 for value in values):
        return values
    logger.warning("Invalid positive integer list for %s; using defaults.", name)
    return tuple(default)


def parse_env_choice(name, default, choices):
    """Parse a case-insensitive environment choice from the allowed values."""
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    value = raw_value.strip().lower()
    if value in choices:
        return value
    logger.warning("Invalid value for %s; using default %s.", name, default)
    return default


def parse_env_hour(name, default):
    """Parse an hour of day in the inclusive 0-23 range."""
    value = parse_env_int(name, default)
    if 0 <= value <= 23:
        return value
    logger.warning("Invalid hour value for %s; using default %s.", name, default)
    return default


def parse_env_string(name, default):
    """Parse a non-empty string environment variable with a safe fallback."""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    return raw_value.strip()


def parse_env_url(name, default):
    """Parse an optional HTTP(S) URL, falling back when a non-empty value is invalid."""
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    value = raw_value.strip()
    if not value:
        return ""

    parsed_url = urlparse(value)
    if parsed_url.scheme in {"http", "https"} and parsed_url.netloc:
        return value

    logger.warning("Invalid URL value for %s; using the configured default.", name)
    return default


def parse_env_timezone(name, default):
    """Parse an IANA timezone name and fall back when it is unknown."""
    timezone_name = parse_env_string(name, default)
    try:
        ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        logger.warning("Invalid timezone value for %s; using default %s.", name, default)
        return default
    return timezone_name


# Configuration
CONFIG = {
    'BOT_TOKEN': os.getenv("TELEGRAM_BOT_TOKEN"),
    'ADMIN_ID': int(os.getenv("TELEGRAM_ADMIN_ID", "0")),
    'PAYMENT_ADMIN_ID': parse_env_int('PAYMENT_ADMIN_ID', 0),
    'COMMUNITY_GROUP_URL': os.getenv('COMMUNITY_GROUP_URL', '').strip(),
    'COMMUNITY_NAME': parse_env_string('COMMUNITY_NAME', 'BTC GDL'),
    'COMMUNITY_DISPLAY_NAME': parse_env_string(
        'COMMUNITY_DISPLAY_NAME',
        'Bitcoin & Lightning GDL',
    ),
    'COMMUNITY_CITY': parse_env_string(
        'COMMUNITY_CITY',
        'Guadalajara, Mexico',
    ),
    'COMMUNITY_TIMEZONE': parse_env_timezone(
        'COMMUNITY_TIMEZONE',
        'America/Mexico_City',
    ),
    'COMMUNITY_WEBSITE_URL': parse_env_url(
        'COMMUNITY_WEBSITE_URL',
        'https://btcgdl.com/',
    ),
    'COMMUNITY_EVENTS_URL': parse_env_url(
        'COMMUNITY_EVENTS_URL',
        'https://btcgdl.com/eventos.html',
    ),
    'COMMUNITY_MEETUP_URL': parse_env_url(
        'COMMUNITY_MEETUP_URL',
        'https://www.meetup.com/guadalajara-bitcoin-and-lightning/',
    ),
    'COMMUNITY_BITDEVS_URL': parse_env_url(
        'COMMUNITY_BITDEVS_URL',
        'https://bitdevs.btcgdl.com/',
    ),
    'WELCOME_IMAGE_PATH': parse_env_string('WELCOME_IMAGE_PATH', 'btcgdl.png'),
    'MEETUP_ICS_USER_AGENT': parse_env_string(
        'MEETUP_ICS_USER_AGENT',
        DEFAULT_MEETUP_ICS_USER_AGENT,
    ),
    'OPENAI_API_KEY': os.getenv("OPENAI_API_KEY"),
    'OPENAI_IMAGE_MODEL': os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-1-mini"),
    'OPENAI_IMAGE_QUALITY': os.getenv("OPENAI_IMAGE_QUALITY", "medium"),
    'OPENAI_IMAGE_SIZE': os.getenv("OPENAI_IMAGE_SIZE", "1024x1536"),
    'EVENT_SOURCE': os.getenv('EVENT_SOURCE', 'google_calendar').strip().lower(),
    'MEETUP_ICS_URL': os.getenv('MEETUP_ICS_URL', '').strip(),
    'MEETUP_ICS_LOOKAHEAD_DAYS': parse_positive_env_int(
        'MEETUP_ICS_LOOKAHEAD_DAYS',
        DEFAULT_LOOKAHEAD_DAYS,
    ),
    'CALENDAR_ID': os.getenv("GOOGLE_CALENDAR_ID"),
    'ENABLE_LIDERAZGO_REMINDERS': parse_env_bool(
        'ENABLE_LIDERAZGO_REMINDERS', False
    ),
    'LIDERAZGO_CALENDAR_ID': parse_env_string(
        'LIDERAZGO_CALENDAR_ID',
        os.getenv('GOOGLE_CALENDAR_ID', '').strip(),
    ),
    'LIDERAZGO_CALL_TITLE_MARKER': parse_env_string(
        'LIDERAZGO_CALL_TITLE_MARKER', 'Liderazgo'
    ),
    'LIDERAZGO_GROUP_ID': parse_env_int('LIDERAZGO_GROUP_ID', 0),
    'LIDERAZGO_REMINDER_DAYS': parse_env_positive_int_list(
        'LIDERAZGO_REMINDER_DAYS', (7, 3, 1)
    ),
    'LIDERAZGO_SAME_DAY_MODE': parse_env_choice(
        'LIDERAZGO_SAME_DAY_MODE', 'morning', {'morning', 'hours_before'}
    ),
    'LIDERAZGO_SAME_DAY_HOUR': parse_env_hour(
        'LIDERAZGO_SAME_DAY_HOUR', 9
    ),
    'LIDERAZGO_SAME_DAY_LEAD_HOURS': parse_positive_env_int(
        'LIDERAZGO_SAME_DAY_LEAD_HOURS', 3
    ),
    'LIDERAZGO_REMINDER_STATE_FILE': os.getenv(
        'LIDERAZGO_REMINDER_STATE_FILE',
        'data/liderazgo_reminders.json',
    ),
    'SERVICE_ACCOUNT_FILE': "google_calendar.json",
    'SCOPES': ["https://www.googleapis.com/auth/calendar"],
    'CHECK_INTERVAL_MINUTES': 30,
    'ENABLE_CALENDAR_POLLING': parse_env_bool('ENABLE_CALENDAR_POLLING', True),
    'ENABLE_COFFEE_HOST_REMINDERS': parse_env_bool('ENABLE_COFFEE_HOST_REMINDERS', True),
    'ENABLE_MANUAL_PROMO_REMINDERS': parse_env_bool('ENABLE_MANUAL_PROMO_REMINDERS', True),
    'ENABLE_PAYMENT_REMINDERS': parse_env_bool('ENABLE_PAYMENT_REMINDERS', True),
    'PAYMENT_GROUP_BROADCASTS_ENABLED': parse_env_bool(
        'PAYMENT_GROUP_BROADCASTS_ENABLED', False
    ),
    'PAYMENT_NAMED_OVERDUE_REMINDERS_ENABLED': parse_env_bool(
        'PAYMENT_NAMED_OVERDUE_REMINDERS_ENABLED', False
    ),
    'PAYMENT_DELIVERY_MODE': os.getenv('PAYMENT_DELIVERY_MODE', 'off'),
    'PAYMENT_PILOT_MEMBER_IDS': os.getenv('PAYMENT_PILOT_MEMBER_IDS', ''),
    'PAYMENT_SHEETS_SPREADSHEET_ID': parse_env_string(
        'PAYMENT_SHEETS_SPREADSHEET_ID', ''
    ),
    'PAYMENT_SHEETS_WORKSHEET_NAME': parse_env_string(
        'PAYMENT_SHEETS_WORKSHEET_NAME', ''
    ),
    'PAYMENT_SHEETS_CREDENTIALS_FILE': parse_env_string(
        'PAYMENT_SHEETS_CREDENTIALS_FILE', 'google_calendar.json'
    ),
    'PAYMENT_SHEETS_COLUMN_MAP': os.getenv('PAYMENT_SHEETS_COLUMN_MAP', ''),
    'PAYMENT_SHEETS_SYNC_INTERVAL_SECONDS': parse_positive_env_int(
        'PAYMENT_SHEETS_SYNC_INTERVAL_SECONDS', 300
    ),
    'EVENT_SAME_DAY_REMINDER_HOUR': parse_env_int('EVENT_SAME_DAY_REMINDER_HOUR', 13),
    'EVENT_MORNING_REMINDER_LEAD_HOURS': parse_env_int('EVENT_MORNING_REMINDER_LEAD_HOURS', 2),
    'REMINDERS_FILE': "data/sent_reminders.json",
    'REMINDER_CONFIG_FILE': "data/reminder_config.json",
    'SUBSCRIBERS_FILE': "data/subscribers.json",
    'TELEGRAM_METADATA_FILE': os.getenv(
        'TELEGRAM_METADATA_FILE', 'data/telegram_metadata.json'
    ),
    'NOTIFICATION_PREFERENCES_FILE': "data/notification_preferences.json",
    'EVENT_REGISTRATIONS_FILE': os.getenv(
        'EVENT_REGISTRATIONS_FILE', 'data/event_registrations.json'
    ),
    'IMPORTED_EVENTS_FILE': os.getenv(
        'IMPORTED_EVENTS_FILE', 'data/imported_events.json'
    ),
    'PROMOTED_FILE': "data/notified_promos.json",
    'GROUPS_FILE': "data/groups.json",
    'GROUP_NOTIFICATION_CATEGORIES_FILE': os.getenv(
        'GROUP_NOTIFICATION_CATEGORIES_FILE',
        'data/group_notification_categories.json',
    ),
    'PROMPT_HISTORY_FILE': "data/prompt_history.json",
    'PENDING_PROMOS_FILE': "data/pending_promos.json",
    'MANUAL_PROMOS_FILE': os.getenv("MANUAL_PROMOS_FILE", "data/manual_promos.json"),
    'MONTHLY_CALENDAR_FILE': os.getenv("MONTHLY_CALENDAR_FILE", "data/monthly_calendar.json"),
    'COFFEE_HOSTS_FILE': os.getenv("COFFEE_HOSTS_FILE", "data/coffee_hosts.json"),
    'COFFEE_HOST_SCHEDULE_FILE': os.getenv("COFFEE_HOST_SCHEDULE_FILE", "data/coffee_host_schedule.json"),
    'COFFEE_HOST_REMINDER_RULES': parse_reminder_rules(
        os.getenv("COFFEE_HOST_REMINDER_RULES", "7d,1d")
    ),
    'COFFEE_DEFAULT_START_TIME': os.getenv("COFFEE_DEFAULT_START_TIME", "11:00"),
    'COFFEE_DEFAULT_VENUE': os.getenv("COFFEE_DEFAULT_VENUE", ""),
    'MEMBERS_FILE': os.getenv("MEMBERS_FILE", "data/members.json"),
    'ROSTER_EXPORT_URL': os.getenv("ROSTER_EXPORT_URL", "").strip(),
    'ROSTER_EXPORT_TOKEN': os.getenv("ROSTER_EXPORT_TOKEN", "").strip(),
    'ROSTER_EXPORT_INTERVAL_SECONDS': parse_roster_export_interval(
        os.getenv("ROSTER_EXPORT_INTERVAL_SECONDS", "")
    ),
    'MEMBERSHIP_PLANS_FILE': os.getenv(
        "MEMBERSHIP_PLANS_FILE", "data/membership_plans.json"
    ),
    'PAYMENT_EXCHANGE_RATE_URL': os.getenv(
        'PAYMENT_EXCHANGE_RATE_URL',
        'https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=mxn',
    ).strip(),
    'PAYMENT_MONTHLY_EXCHANGE_RATES_FILE': os.getenv(
        'PAYMENT_MONTHLY_EXCHANGE_RATES_FILE',
        'data/payment_monthly_exchange_rates.json',
    ),
    'MEMBERSHIP_INVOICE_EXCEPTION_CUTOFF': os.getenv(
        'MEMBERSHIP_INVOICE_EXCEPTION_CUTOFF',
        '2026-12-05T00:00:00',
    ).strip(),
    'MEMBERSHIP_INVOICE_NEW_POLICY_START': os.getenv(
        'MEMBERSHIP_INVOICE_NEW_POLICY_START',
        '2026-12-07T00:00:00',
    ).strip(),
    'MEMBERSHIP_INVOICE_EXCEPTION_EXPIRY_SECONDS': parse_env_int(
        'MEMBERSHIP_INVOICE_EXCEPTION_EXPIRY_SECONDS', 172800
    ),
    'PAYMENT_EXCHANGE_RATE_CACHE_FILE': os.getenv(
        'PAYMENT_EXCHANGE_RATE_CACHE_FILE',
        'data/payment_exchange_rate.json',
    ),
    'PAYMENT_EXCHANGE_RATE_MAX_AGE_SECONDS': parse_env_int(
        'PAYMENT_EXCHANGE_RATE_MAX_AGE_SECONDS', 900
    ),
    'PAYMENT_EXCHANGE_RATE_TIMEOUT_SECONDS': parse_env_int(
        'PAYMENT_EXCHANGE_RATE_TIMEOUT_SECONDS', 10
    ),
    'PAYMENT_STATE_FILE': os.getenv("PAYMENT_STATE_FILE", "data/payment_state.json"),
    'MEMBERS_GROUP_ID': parse_env_int('MEMBERS_GROUP_ID', 0),
    'PAYMENT_REMINDER_HOUR': parse_env_int('PAYMENT_REMINDER_HOUR', 9),
    'PAYMENT_ADVANCE_REMINDER_DAYS': parse_env_int(
        'PAYMENT_ADVANCE_REMINDER_DAYS', 3
    ),
    'PAYMENT_ADMIN_FOLLOWUP_DELAY_HOURS': parse_env_int(
        'PAYMENT_ADMIN_FOLLOWUP_DELAY_HOURS', 2
    ),
    'PAYMENT_VERIFICATION_ENABLED': parse_env_bool(
        'PAYMENT_VERIFICATION_ENABLED', False
    ),
    'PAYMENT_NWC_URI': os.getenv('PAYMENT_NWC_URI', '').strip(),
    'PAYMENT_TEST_INVOICE_AMOUNT_SATS': parse_payment_test_amount_sats(
        os.getenv('PAYMENT_TEST_INVOICE_AMOUNT_SATS', '100')
    ),
    'PAYMENT_TEST_STATE_FILE': os.getenv(
        'PAYMENT_TEST_STATE_FILE', 'data/payment_test_state.json'
    ),
    'PAYMENT_INVOICE_EXPIRY_SECONDS': parse_env_int(
        'PAYMENT_INVOICE_EXPIRY_SECONDS', 259200
    ),
    'PAYMENT_VERIFICATION_POLL_INTERVAL_SECONDS': parse_env_int(
        'PAYMENT_VERIFICATION_POLL_INTERVAL_SECONDS', 300
    ),
    'ENABLE_COWORKING_NOTIFICATIONS': parse_env_bool(
        'ENABLE_COWORKING_NOTIFICATIONS', True
    ),
    'COWORKING_STATE_FILE': os.getenv(
        'COWORKING_STATE_FILE', 'data/coworking_state.json'
    ),
    'COWORKING_WEEKDAY': parse_env_int('COWORKING_WEEKDAY', 2),
    'COWORKING_HOUR': parse_env_int('COWORKING_HOUR', 10),
    'COWORKING_QUIET_WINDOW_HOURS': parse_env_int(
        'COWORKING_QUIET_WINDOW_HOURS', 24
    ),
    'COWORKING_SPACE_NAME': os.getenv(
        'COWORKING_SPACE_NAME', 'Espacio de coworking de la comunidad'
    ),
    'COWORKING_DESCRIPTION': os.getenv(
        'COWORKING_DESCRIPTION',
        'Un espacio para trabajar, aprender y conectar con la comunidad.',
    ),
    'COWORKING_VISIT_URL': os.getenv('COWORKING_VISIT_URL', ''),
    'COWORKING_DAY_PASS_URL': os.getenv('COWORKING_DAY_PASS_URL', ''),
    'COWORKING_MEMBERSHIP_URL': os.getenv('COWORKING_MEMBERSHIP_URL', ''),
}

configure_community_timezone(CONFIG['COMMUNITY_TIMEZONE'])
logger.info(
    "%s",
    membership_invoice_policy_summary(CONFIG, datetime.now(timezone.utc)),
)

# --- STATE INITIALIZATION & MIGRATION ---
raw_notified = load_json(CONFIG['PROMOTED_FILE'], {})
event_subscribers = set(load_json(CONFIG['SUBSCRIBERS_FILE'], []))
# Migration: If the file was an old list format, convert it to the new dict format
if isinstance(raw_notified, list):
    logger.info("Migrating notified_promos.json from list to dictionary format...")
    notified_dict = {event_id: {"notified_thresholds": ["initial"], "flyer_created": False} for event_id in raw_notified}
    raw_notified = notified_dict

members = load_members(CONFIG['MEMBERS_FILE'])
membership_plans = load_membership_plans(CONFIG['MEMBERSHIP_PLANS_FILE'])
payment_test_state = load_payment_test_state(CONFIG['PAYMENT_TEST_STATE_FILE'])
payment_state = synchronize_multi_period_payment_state(
    load_multi_period_payment_state(CONFIG['PAYMENT_STATE_FILE']),
    members,
    [current_billing_period(), next_billing_period()],
)
save_multi_period_payment_state(CONFIG['PAYMENT_STATE_FILE'], payment_state)
broadcast_groups = set(load_json(CONFIG['GROUPS_FILE'], []))
group_notification_categories = load_group_notification_categories(
    CONFIG['GROUP_NOTIFICATION_CATEGORIES_FILE'],
    broadcast_groups,
    CONFIG['MEMBERS_GROUP_ID'],
)

STATE = {
    'subscribers': event_subscribers,
    'telegram_metadata': load_telegram_metadata(
        CONFIG['TELEGRAM_METADATA_FILE']
    ),
    'notification_preferences': load_notification_preferences(
        CONFIG['NOTIFICATION_PREFERENCES_FILE'],
        event_subscribers,
    ),
    'event_registrations': load_event_registrations(
        CONFIG['EVENT_REGISTRATIONS_FILE']
    ),
    'imported_events': load_imported_events(CONFIG['IMPORTED_EVENTS_FILE']),
    'groups': broadcast_groups,
    'group_notification_categories': group_notification_categories,
    'sent_reminders': load_json(CONFIG['REMINDERS_FILE'], {}),
    'liderazgo_reminders': load_json(
        CONFIG['LIDERAZGO_REMINDER_STATE_FILE'], {}
    ),
    'notified_promos': raw_notified,
    'pending_promos': load_json(CONFIG['PENDING_PROMOS_FILE'], {}),
    'manual_promos': load_manual_promos(CONFIG['MANUAL_PROMOS_FILE']),
    'monthly_calendar': load_monthly_calendar(CONFIG['MONTHLY_CALENDAR_FILE']),
    'coffee_hosts': load_coffee_hosts(CONFIG['COFFEE_HOSTS_FILE']),
    'coffee_host_schedule': load_coffee_schedule(CONFIG['COFFEE_HOST_SCHEDULE_FILE']),
    'members': members,
    'membership_plans': membership_plans,
    'payment_test_state': payment_test_state,
    'payment_state': payment_state,
    'coworking': load_coworking_state(CONFIG['COWORKING_STATE_FILE']),
}

# Add reminder rules to config
CONFIG['REMINDER_RULES'] = load_reminder_rules(CONFIG['REMINDER_CONFIG_FILE'])

# Initialize OpenAI Service
AI_SERVICE = (
    OpenAIService(
        CONFIG['OPENAI_API_KEY'],
        image_model=CONFIG['OPENAI_IMAGE_MODEL'],
        image_quality=CONFIG['OPENAI_IMAGE_QUALITY'],
        image_size=CONFIG['OPENAI_IMAGE_SIZE'],
    )
    if CONFIG['OPENAI_API_KEY']
    else None
)

def main():
    """Main entry point for the bot."""
    if not CONFIG['BOT_TOKEN']:
        logger.error("TELEGRAM_BOT_TOKEN not found in .env. Initialization aborted.")
        return

    async def configure_command_menus(application):
        """Configure separate public and administrator Telegram command menus."""
        public_commands = [
            BotCommand("menu", "Abrir el menu"),
            BotCommand("suscripciones", "Administrar suscripciones"),
            BotCommand("meetup", "Ver eventos en Meetup"),
            BotCommand(
                "eventos",
                f"Ver eventos de {CONFIG['COMMUNITY_DISPLAY_NAME']}",
            ),
            BotCommand("bitdevs", "Ver BitDevs"),
            BotCommand("web", "Visitar el sitio web"),
        BotCommand("invoice", "Solicitar factura de membresía"),
        ]
        await application.bot.set_my_commands(public_commands)

        admin_commands = public_commands + [
            BotCommand("cafe", "Ver turnos de café"),
            BotCommand("broadcast", "Enviar un mensaje"),
            BotCommand("sendtest", "Enviar mensaje de prueba a un usuario"),
            BotCommand("status", "Ver el estado del bot"),
            BotCommand("groups", "Administrar grupos"),
            BotCommand("groupnotifications", "Configurar categorías de grupos"),
            BotCommand("users", "Ver usuarios conocidos"),
            BotCommand("draft", "Crear un borrador"),
            BotCommand("flyers", "Asignar flyers a eventos"),
            BotCommand("addevent", "Crear un evento"),
            BotCommand("editevent", "Editar un evento"),
            BotCommand("deleteevent", "Eliminar un evento"),
            BotCommand("addgroup", "Agregar un grupo"),
            BotCommand("removegroup", "Eliminar un grupo"),
            BotCommand("checkprompt", "Revisar un borrador"),
            BotCommand("checkprompts", "Revisar borradores"),
            BotCommand("helpadmin", "Ver ayuda administrativa"),
            BotCommand("pendingpromo", "Ver promociones pendientes"),
            BotCommand("coffeehost", "Administrar anfitriones"),
            BotCommand("remind", "Enviar recordatorios"),
            BotCommand("manualpromo", "Publicar una promoción"),
            BotCommand("linkedpromo", "Crear promo de eventos relacionados"),
            BotCommand("linkedpromodone", "Terminar eventos relacionados"),
            BotCommand("linkedpromocancel", "Cancelar promo relacionada"),
            BotCommand("calendario", "Subir calendario mensual"),
            BotCommand("members", "Administrar miembros"),
            BotCommand("payments", "Revisar pagos"),
            BotCommand("paymentrate", "Consultar o registrar tipo de cambio"),
            BotCommand("paymentrecover", "Recuperar estados de pagos"),
            BotCommand("paymenttest", "Probar pagos NWC"),
            BotCommand("memberinvoice", "Probar una factura de miembro"),
        ]
        if CONFIG['ADMIN_ID']:
            await application.bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=CONFIG['ADMIN_ID']),
            )
        if CONFIG['PAYMENT_ADMIN_ID'] and CONFIG['PAYMENT_ADMIN_ID'] != CONFIG['ADMIN_ID']:
            await application.bot.set_my_commands(
                public_commands + [
                    BotCommand("members", "Administrar miembros"),
                    BotCommand("payments", "Revisar pagos"),
                    BotCommand("paymentrate", "Consultar o registrar tipo de cambio"),
                    BotCommand("paymentrecover", "Recuperar estados de pagos"),
                    BotCommand("memberinvoice", "Probar una factura de miembro"),
                ],
                scope=BotCommandScopeChat(chat_id=CONFIG['PAYMENT_ADMIN_ID']),
            )

    app = (
        ApplicationBuilder()
        .token(CONFIG['BOT_TOKEN'])
        .post_init(configure_command_menus)
        .build()
    )
    # Schedule the proactive calendar checker
    async def calendar_job(context):
        await check_calendar(context, config=CONFIG, state=STATE)

    async def coffee_host_job(context):
        await check_coffee_host_reminders(context, config=CONFIG, state=STATE)

    async def manual_promo_job(context):
        await check_manual_promo_reminders(context, config=CONFIG, state=STATE)

    async def payment_reminder_job(context):
        await check_payment_reminders(context, config=CONFIG, state=STATE)

    async def monthly_rate_snapshot_job(context):
        try:
            snapshot = await asyncio.to_thread(
                capture_monthly_mxn_btc_rate,
                CONFIG,
            )
        except Exception as error:
            logger.warning("Could not capture monthly membership exchange rate: %s", error)
            return
        if snapshot:
            logger.info(
                "Captured first-day membership exchange rate for %s.",
                snapshot["period"],
            )

    async def payment_verification_job(context):
        await check_payment_invoice_status(
            config=CONFIG,
            state=STATE,
            context=context,
        )
        await deliver_membership_settlement_notifications(
            context,
            config=CONFIG,
            state=STATE,
        )
        await check_payment_test_invoice_status(
            context,
            config=CONFIG,
            state=STATE,
        )

    async def payment_sheets_sync_job(context):
        payment_state_snapshot = copy.deepcopy(STATE.get('payment_state', {}))
        members_snapshot = copy.deepcopy(STATE.get('members', {}))
        try:
            result = await asyncio.to_thread(
                sync_membership_payment_state_to_sheets,
                CONFIG,
                payment_state_snapshot,
                members_snapshot,
            )
        except Exception:
            logger.exception("Could not sync membership payment records to Sheets.")
            return
        if result.get('enabled'):
            logger.info(
                "Membership Sheets sync completed: appended=%s updated=%s unchanged=%s.",
                result.get('appended', 0),
                result.get('updated', 0),
                result.get('unchanged', 0),
            )

    async def coworking_job(context):
        await check_coworking_notifications(context, config=CONFIG, state=STATE)

    async def liderazgo_reminder_job(context):
        await check_liderazgo_call_reminders(
            context,
            config=CONFIG,
            state=STATE,
        )

    async def roster_export_job(context):
        await asyncio.to_thread(
            push_roster,
            CONFIG['ROSTER_EXPORT_URL'],
            CONFIG['ROSTER_EXPORT_TOKEN'],
            STATE['members'],
        )

    job_queue = app.job_queue
    interval_seconds = CONFIG['CHECK_INTERVAL_MINUTES'] * 60
    if roster_export_enabled(CONFIG):
        job_queue.run_repeating(
            roster_export_job,
            interval=CONFIG['ROSTER_EXPORT_INTERVAL_SECONDS'],
            first=70,
        )
    payment_sheets_requested = bool(
        CONFIG['PAYMENT_SHEETS_SPREADSHEET_ID']
        or CONFIG['PAYMENT_SHEETS_WORKSHEET_NAME']
    )
    if payment_sheets_enabled(CONFIG):
        job_queue.run_repeating(
            payment_sheets_sync_job,
            interval=CONFIG['PAYMENT_SHEETS_SYNC_INTERVAL_SECONDS'],
            first=15,
        )
    elif payment_sheets_requested:
        logger.error(
            "Payment Sheets sync requires both spreadsheet ID and worksheet name."
        )
    job_queue.run_repeating(
        monthly_rate_snapshot_job,
        interval=3600,
        first=5,
    )
    if CONFIG.get('ENABLE_CALENDAR_POLLING', True):
        job_queue.run_repeating(calendar_job, interval=interval_seconds, first=10)
    if CONFIG.get('ENABLE_COFFEE_HOST_REMINDERS', True):
        job_queue.run_repeating(coffee_host_job, interval=interval_seconds, first=20)
    if CONFIG.get('ENABLE_MANUAL_PROMO_REMINDERS', True):
        job_queue.run_repeating(manual_promo_job, interval=interval_seconds, first=30)
    if CONFIG.get('ENABLE_PAYMENT_REMINDERS', True):
        job_queue.run_repeating(payment_reminder_job, interval=interval_seconds, first=40)
    if CONFIG.get('PAYMENT_VERIFICATION_ENABLED', False):
        verification_interval = max(
            30,
            CONFIG.get('PAYMENT_VERIFICATION_POLL_INTERVAL_SECONDS', 300),
        )
        job_queue.run_repeating(
            payment_verification_job,
            interval=verification_interval,
            first=60,
        )
    if CONFIG.get('ENABLE_COWORKING_NOTIFICATIONS', True):
        job_queue.run_repeating(coworking_job, interval=interval_seconds, first=50)
    if CONFIG.get('ENABLE_LIDERAZGO_REMINDERS', False):
        job_queue.run_repeating(
            liderazgo_reminder_job,
            interval=interval_seconds,
            first=55,
        )

    # User Handlers
    app.add_handler(CommandHandler("start", partial(
        start,
        admin_id=CONFIG['ADMIN_ID'],
        coffee_hosts=STATE['coffee_hosts'],
        telegram_metadata=STATE['telegram_metadata'],
        telegram_metadata_file=CONFIG['TELEGRAM_METADATA_FILE'],
        config=CONFIG,
    )))
    app.add_handler(CommandHandler("menu", partial(
        menu,
        admin_id=CONFIG['ADMIN_ID'],
        coffee_hosts=STATE['coffee_hosts'],
        config=CONFIG,
    )))
    app.add_handler(CommandHandler("suscripciones", partial(
        subscriptions,
        notification_preferences=STATE['notification_preferences'],
        subscribers=STATE['subscribers'],
        notification_preferences_file=CONFIG['NOTIFICATION_PREFERENCES_FILE'],
        telegram_metadata=STATE['telegram_metadata'],
        telegram_metadata_file=CONFIG['TELEGRAM_METADATA_FILE'],
    )))
    app.add_handler(CommandHandler("cafe", partial(
        coffee_schedule,
        admin_id=CONFIG['ADMIN_ID'],
        coffee_hosts=STATE['coffee_hosts'],
        coffee_host_schedule=STATE['coffee_host_schedule'],
    )))
    app.add_handler(CommandHandler("meetup", partial(meetup, config=CONFIG)))
    app.add_handler(CommandHandler("eventos", partial(eventos, config=CONFIG)))
    app.add_handler(CommandHandler("bitdevs", partial(bitdevs, config=CONFIG)))
    app.add_handler(CommandHandler("web", partial(web, config=CONFIG)))
    app.add_handler(CommandHandler("invoice",
        partial(
            member_invoice_request,
            state=STATE,
            config=CONFIG,
        )))
    
    # Admin Command Handlers
    app.add_handler(CommandHandler("broadcast", 
        partial(broadcast, admin_id=CONFIG['ADMIN_ID'], subscribers=STATE['subscribers'])))
    app.add_handler(CommandHandler(
        "sendtest",
        partial(
            send_test_message,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
        ),
    ))
    app.add_handler(CommandHandler("status",
        partial(status, admin_id=CONFIG['ADMIN_ID'], state=STATE, config=CONFIG)))
    app.add_handler(CommandHandler("groups",
        partial(list_groups, admin_id=CONFIG['ADMIN_ID'], state=STATE)))
    app.add_handler(CommandHandler("groupnotifications",
        partial(
            group_notifications,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("users",
        partial(list_users, admin_id=CONFIG['ADMIN_ID'], state=STATE)))
    app.add_handler(CommandHandler("draft",
        partial(draft, admin_id=CONFIG['ADMIN_ID'], config=CONFIG)))
    app.add_handler(CommandHandler("flyers",
        partial(
            flyers,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
        )))
    app.add_handler(CommandHandler("addevent",
        partial(
            add_event,
            admin_id=CONFIG['ADMIN_ID'],
            ai_service=AI_SERVICE,
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("editevent",
        partial(edit_event_start, admin_id=CONFIG['ADMIN_ID'], config=CONFIG)))
    app.add_handler(CommandHandler("deleteevent",
        partial(delete_event, admin_id=CONFIG['ADMIN_ID'], config=CONFIG)))
    app.add_handler(CommandHandler("addgroup",
        partial(add_group, admin_id=CONFIG['ADMIN_ID'], state=STATE, config=CONFIG)))
    app.add_handler(CommandHandler("removegroup",
        partial(remove_group, admin_id=CONFIG['ADMIN_ID'], state=STATE, config=CONFIG)))
    app.add_handler(CommandHandler("checkprompt",
        partial(check_prompt, admin_id=CONFIG['ADMIN_ID'], config=CONFIG)))
    app.add_handler(CommandHandler("checkprompts",
        partial(check_prompts, admin_id=CONFIG['ADMIN_ID'], config=CONFIG)))
    app.add_handler(CommandHandler("helpadmin",
        partial(help_admin, admin_id=CONFIG['ADMIN_ID'])))
    app.add_handler(CommandHandler("pendingpromo",
        partial(pending_promo, admin_id=CONFIG['ADMIN_ID'], state=STATE)))
    app.add_handler(CommandHandler("coffeehost",
        partial(
            coffee_host,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("remind",
        partial(
            remind,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("manualpromo",
        partial(manual_promo, admin_id=CONFIG['ADMIN_ID'])))
    app.add_handler(CommandHandler("linkedpromo",
        partial(linked_promo, admin_id=CONFIG['ADMIN_ID'])))
    app.add_handler(CommandHandler("linkedpromodone",
        partial(linked_promo_done, admin_id=CONFIG['ADMIN_ID'])))
    app.add_handler(CommandHandler("linkedpromocancel",
        partial(linked_promo_cancel, admin_id=CONFIG['ADMIN_ID'])))
    app.add_handler(CommandHandler("calendario",
        partial(monthly_calendar, admin_id=CONFIG['ADMIN_ID'])))
    app.add_handler(CommandHandler("members",
        partial(
            manage_members,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("payments",
        partial(
            payments,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
        )))
    app.add_handler(CommandHandler("paymentrate",
        partial(
            payment_rate,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("paymentrecover",
        partial(
            payment_recover,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("paymenttest",
        partial(
            payment_test,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        )))
    app.add_handler(CommandHandler("memberinvoice",
        partial(
            member_invoice_test,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        )))
    
    # Callback Handlers
    app.add_handler(CallbackQueryHandler(
        partial(handle_draft_selection, admin_id=CONFIG['ADMIN_ID'], ai_service=AI_SERVICE, state=STATE, config=CONFIG),
        pattern="^select_draft_"))
    app.add_handler(CallbackQueryHandler(
        partial(handle_auto_draft, admin_id=CONFIG['ADMIN_ID'], ai_service=AI_SERVICE, state=STATE, config=CONFIG),
        pattern="^auto_draft_"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_imported_flyer_selection,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
        ),
        pattern="^imported_flyer_"))
    app.add_handler(CallbackQueryHandler(
        partial(handle_publish, admin_id=CONFIG['ADMIN_ID'], state=STATE, config=CONFIG),
        pattern="^publish_draft$"))
    app.add_handler(CallbackQueryHandler(
        partial(handle_clear_pending_promo, admin_id=CONFIG['ADMIN_ID'], state=STATE, config=CONFIG),
        pattern="^clear_pending_promo$"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_manual_promo_send_now,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        ),
        pattern="^manual_send_now_"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_manual_promo_test,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        ),
        pattern="^manual_test_"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_manual_promo_schedule,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
        ),
        pattern="^manual_schedule_"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_manual_promo_cancel,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        ),
        pattern="^manual_cancel_"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_send_test_message_confirmation,
            admin_id=CONFIG['ADMIN_ID'],
        ),
        pattern="^sendtest_(?:confirm|cancel):"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_payment_review,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
        ),
        pattern="^payment_review(?::.*)?$"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_payment_period,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
        ),
        pattern="^payment_period:"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_payment_status,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        ),
        pattern="^payment_toggle"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_member_invoice_issue,
            state=STATE,
            config=CONFIG,
        ),
        pattern="^member_invoice_(?:issue|abort):"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_member_invoice_period_selection,
            state=STATE,
            config=CONFIG,
        ),
        pattern="^member_invoice_(?:period|rate):"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_member_invoice_confirmation,
            primary_admin_id=CONFIG['ADMIN_ID'],
            payment_admin_id=CONFIG['PAYMENT_ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        ),
        pattern="^member_invoice_(?:confirm|cancel):"))
    app.add_handler(CallbackQueryHandler(
        partial(
            handle_status_detail,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        ),
        pattern="^status_(detail:|overview$)"))
    app.add_handler(CallbackQueryHandler(
        partial(handle_add_confirm, admin_id=CONFIG['ADMIN_ID'], config=CONFIG),
        pattern="^(confirm_add|cancel_add)$"))
    app.add_handler(CallbackQueryHandler(
        partial(handle_delete_selection, admin_id=CONFIG['ADMIN_ID'], config=CONFIG),
        pattern="^confirm_del_"))
    app.add_handler(CallbackQueryHandler(
        partial(handle_edit_selection, admin_id=CONFIG['ADMIN_ID']),
        pattern="^select_edit_"))
    app.add_handler(CallbackQueryHandler(
        partial(handle_edit_confirm, admin_id=CONFIG['ADMIN_ID'], config=CONFIG),
        pattern="^(confirm_edit|cancel_edit)$"))
    app.add_handler(CallbackQueryHandler(
        partial(
            button_click,
            subscribers=STATE['subscribers'],
            notification_preferences=STATE['notification_preferences'],
            notification_preferences_file=CONFIG['NOTIFICATION_PREFERENCES_FILE'],
            monthly_calendar=STATE['monthly_calendar'],
            manual_promos=STATE['manual_promos'],
            admin_id=CONFIG['ADMIN_ID'],
            coffee_hosts=STATE['coffee_hosts'],
            coffee_host_schedule=STATE['coffee_host_schedule'],
            event_registrations=STATE['event_registrations'],
            event_registrations_file=CONFIG['EVENT_REGISTRATIONS_FILE'],
            community_group_url=CONFIG['COMMUNITY_GROUP_URL'],
            telegram_metadata=STATE['telegram_metadata'],
            telegram_metadata_file=CONFIG['TELEGRAM_METADATA_FILE'],
            config=CONFIG,
        )))

    # Smart Admin Chat Handler (Natural Language)
    app.add_handler(MessageHandler(
        filters.PHOTO
        & filters.User(user_id=CONFIG['ADMIN_ID']),
        partial(
            handle_admin_photo,
            admin_id=CONFIG['ADMIN_ID'],
            state=STATE,
            config=CONFIG,
        ),
    ))

    app.add_handler(MessageHandler(
        filters.TEXT
        & ~filters.COMMAND
        & filters.User(user_id=CONFIG['ADMIN_ID']),
        partial(
            handle_admin_chat,
            admin_id=CONFIG['ADMIN_ID'],
            ai_service=AI_SERVICE,
            state=STATE,
            config=CONFIG,
        ),
    ))

    # Voice Admin Handler
    app.add_handler(MessageHandler(
        filters.VOICE
        & filters.User(user_id=CONFIG['ADMIN_ID']),
        partial(
            handle_voice_admin,
            admin_id=CONFIG['ADMIN_ID'],
            ai_service=AI_SERVICE,
            state=STATE,
            config=CONFIG,
        ),
    ))

    # Global Error Handler
    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log the error and send a telegram message to notify the developer."""
        logger.error(f"Exception while handling an update: {context.error}")
        
        # If the error is a NetworkError (like the httpx.ReadError seen), we just log it
        # and let the bot continue polling.
        if "httpx.ReadError" in str(context.error) or "NetworkError" in str(context.error):
            logger.warning("Network interruption detected. Bot will retry automatically.")
            return

    app.add_error_handler(error_handler)

    # Terminal Branding
    print(r"""
  ____ _____ ____    ____ ____  _       ____   ___ _____ 
 | __ )_   _/ ___|  / ___|  _ \| |     | __ ) / _ \_   _|
 |  _ \ | || |     | |  _| | | | |     |  _ \| | | || |  
 | |_) || || |___  | |_| | |_| | |___  | |_) | |_| || |  
 |____/ |_| \____|  \____|____/|_____| |____/ \___/ |_|  
    """)
    logger.info("------------------------------------------")
    logger.info("Bot started successfully. Press Ctrl+C to stop.")
    logger.info(
        "Scheduled services: calendar=%s, coffee=%s, manual_promos=%s, payments=%s, coworking=%s, liderazgo=%s; interval=%s minutes.",
        CONFIG.get('ENABLE_CALENDAR_POLLING', True),
        CONFIG.get('ENABLE_COFFEE_HOST_REMINDERS', True),
        CONFIG.get('ENABLE_MANUAL_PROMO_REMINDERS', True),
        CONFIG.get('ENABLE_PAYMENT_REMINDERS', True),
        CONFIG.get('ENABLE_COWORKING_NOTIFICATIONS', True),
        CONFIG.get('ENABLE_LIDERAZGO_REMINDERS', False),
        CONFIG['CHECK_INTERVAL_MINUTES'],
    )
    if CONFIG.get('ENABLE_PAYMENT_REMINDERS', True) and not CONFIG.get('MEMBERS_GROUP_ID'):
        logger.warning(
            "Payment reminders are enabled but MEMBERS_GROUP_ID is not configured; "
            "public payment reminders will be skipped."
        )
    logger.info("------------------------------------------")
    
    app.run_polling()

if __name__ == "__main__":
    main()
