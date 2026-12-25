import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main


def test_parse_env_timezone_accepts_valid_iana_zone(monkeypatch):
    """Timezone configuration accepts a valid IANA name from the environment."""
    monkeypatch.setenv("COMMUNITY_TIMEZONE", "Europe/Madrid")

    assert main.parse_env_timezone("COMMUNITY_TIMEZONE", "America/Mexico_City") == (
        "Europe/Madrid"
    )


def test_parse_env_timezone_falls_back_for_invalid_name(monkeypatch):
    """Invalid timezone configuration falls back to the supplied default."""
    monkeypatch.setenv("COMMUNITY_TIMEZONE", "Not/A_Timezone")

    assert main.parse_env_timezone("COMMUNITY_TIMEZONE", "America/Mexico_City") == (
        "America/Mexico_City"
    )


def test_parse_env_positive_int_list_deduplicates_valid_values(monkeypatch):
    """Positive list parsing preserves order and removes duplicate offsets."""
    monkeypatch.setenv("LIDERAZGO_REMINDER_DAYS", "7, 3, 7, 1")

    assert main.parse_env_positive_int_list(
        "LIDERAZGO_REMINDER_DAYS", (7, 3, 1)
    ) == (7, 3, 1)


def test_parse_env_positive_int_list_uses_defaults_for_invalid_values(monkeypatch):
    """Malformed reminder offsets fall back to safe defaults."""
    monkeypatch.setenv("LIDERAZGO_REMINDER_DAYS", "7,0,invalid")

    assert main.parse_env_positive_int_list(
        "LIDERAZGO_REMINDER_DAYS", (7, 3, 1)
    ) == (7, 3, 1)


def test_parse_liderazgo_timing_config_uses_safe_fallbacks(monkeypatch):
    """Same-day mode and hour values fall back when outside supported values."""
    monkeypatch.setenv("LIDERAZGO_SAME_DAY_MODE", "unknown")
    monkeypatch.setenv("LIDERAZGO_SAME_DAY_HOUR", "24")

    assert main.parse_env_choice(
        "LIDERAZGO_SAME_DAY_MODE",
        "morning",
        {"morning", "hours_before"},
    ) == "morning"
    assert main.parse_env_hour("LIDERAZGO_SAME_DAY_HOUR", 9) == 9


class FakeJobQueue:
    """Record recurring jobs registered by the application bootstrap."""

    def __init__(self):
        self.jobs = []

    def run_repeating(self, callback, interval, first):
        """Record a repeating job without starting a scheduler."""
        self.jobs.append({"name": callback.__name__, "interval": interval, "first": first})


class FakeApplication:
    """Minimal application double for main bootstrap testing."""

    def __init__(self):
        self.job_queue = FakeJobQueue()
        self.handlers = []
        self.bot = SimpleNamespace(set_my_commands=AsyncMock())

    def add_handler(self, handler):
        """Record a Telegram handler registration."""
        self.handlers.append(handler)

    def add_error_handler(self, handler):
        """Accept the application error handler registration."""
        self.error_handler = handler

    def run_polling(self):
        """Avoid starting a real Telegram polling loop in tests."""


class FakeApplicationBuilder:
    """Minimal builder double for application bootstrap testing."""

    def __init__(self, application):
        self.application = application
        self.received_token = None
        self.post_init_callback = None

    def token(self, token):
        """Record the configured bot token and continue the builder chain."""
        self.received_token = token
        return self

    def post_init(self, callback):
        """Record the application post-initialization callback."""
        self.post_init_callback = callback
        return self

    def build(self):
        """Return the fake application."""
        return self.application


def test_main_registers_all_notification_jobs():
    """Application startup registers every enabled notification job."""
    application = FakeApplication()
    builder = FakeApplicationBuilder(application)

    with patch.object(main, "ApplicationBuilder", return_value=builder), patch.dict(
        main.CONFIG,
        {"BOT_TOKEN": "test-token", "CHECK_INTERVAL_MINUTES": 30},
    ):
        main.main()

    assert builder.received_token == "test-token"
    assert application.job_queue.jobs == [
        {"name": "monthly_rate_snapshot_job", "interval": 3600, "first": 5},
        {"name": "calendar_job", "interval": 1800, "first": 10},
        {"name": "coffee_host_job", "interval": 1800, "first": 20},
        {"name": "manual_promo_job", "interval": 1800, "first": 30},
        {"name": "payment_reminder_job", "interval": 1800, "first": 40},
        {"name": "coworking_job", "interval": 1800, "first": 50},
    ]


def test_main_registers_only_enabled_notification_jobs():
    """Disabled scheduler services are not registered at application startup."""
    application = FakeApplication()
    builder = FakeApplicationBuilder(application)

    with patch.object(main, "ApplicationBuilder", return_value=builder), patch.dict(
        main.CONFIG,
        {
            "BOT_TOKEN": "test-token",
            "CHECK_INTERVAL_MINUTES": 15,
            "ENABLE_CALENDAR_POLLING": False,
            "ENABLE_COFFEE_HOST_REMINDERS": True,
            "ENABLE_MANUAL_PROMO_REMINDERS": False,
            "ENABLE_PAYMENT_REMINDERS": False,
            "ENABLE_COWORKING_NOTIFICATIONS": False,
        },
    ):
        main.main()

    assert application.job_queue.jobs == [
        {"name": "monthly_rate_snapshot_job", "interval": 3600, "first": 5},
        {"name": "coffee_host_job", "interval": 900, "first": 20},
    ]


def test_main_registers_liderazgo_job_only_when_enabled():
    """Liderazgo reminder polling is registered only after explicit enablement."""
    application = FakeApplication()
    builder = FakeApplicationBuilder(application)
    config = {
        "BOT_TOKEN": "test-token",
        "CHECK_INTERVAL_MINUTES": 30,
        "ENABLE_CALENDAR_POLLING": False,
        "ENABLE_COFFEE_HOST_REMINDERS": False,
        "ENABLE_MANUAL_PROMO_REMINDERS": False,
        "ENABLE_PAYMENT_REMINDERS": False,
        "PAYMENT_VERIFICATION_ENABLED": False,
        "ENABLE_COWORKING_NOTIFICATIONS": False,
        "ENABLE_LIDERAZGO_REMINDERS": True,
        "ROSTER_EXPORT_URL": "",
        "ROSTER_EXPORT_TOKEN": "",
    }

    with patch.object(main, "ApplicationBuilder", return_value=builder), patch.dict(
        main.CONFIG,
        config,
    ):
        main.main()

    assert application.job_queue.jobs == [
        {"name": "monthly_rate_snapshot_job", "interval": 3600, "first": 5},
        {
            "name": "liderazgo_reminder_job",
            "interval": 1800,
            "first": 55,
        },
    ]


def test_main_registers_payment_verification_job_when_enabled():
    """Invoice verification uses its own configured polling interval."""
    application = FakeApplication()
    builder = FakeApplicationBuilder(application)

    with patch.object(main, "ApplicationBuilder", return_value=builder), patch.dict(
        main.CONFIG,
        {
            "BOT_TOKEN": "test-token",
            "CHECK_INTERVAL_MINUTES": 30,
            "PAYMENT_VERIFICATION_ENABLED": True,
            "PAYMENT_VERIFICATION_POLL_INTERVAL_SECONDS": 45,
        },
    ):
        main.main()

    assert application.job_queue.jobs[-2:] == [
        {
            "name": "payment_verification_job",
            "interval": 45,
            "first": 60,
        },
        {"name": "coworking_job", "interval": 1800, "first": 50},
    ]


def test_main_configures_public_and_admin_command_scopes():
    """Startup configures localized public commands and a private admin scope."""
    application = FakeApplication()
    builder = FakeApplicationBuilder(application)

    with patch.object(main, "ApplicationBuilder", return_value=builder), patch.dict(
        main.CONFIG,
        {"BOT_TOKEN": "test-token", "ADMIN_ID": 42},
    ):
        main.main()
        asyncio.run(builder.post_init_callback(application))

    command_calls = application.bot.set_my_commands.await_args_list
    assert len(command_calls) == 2
    public_commands = command_calls[0].args[0]
    admin_commands = command_calls[1].args[0]
    public_names = [command.command for command in public_commands]
    admin_names = [command.command for command in admin_commands]

    assert public_names == [
        "menu",
        "suscripciones",
        "meetup",
        "eventos",
        "bitdevs",
        "web",
        "invoice",
    ]
    assert "events" not in admin_names
    assert "website" not in admin_names
    assert "manualpromo" in admin_names
    assert "groupnotifications" in admin_names
    assert "memberinvoice" in admin_names
    assert "invoice" in admin_names
    assert "paymentrecover" in admin_names
    assert command_calls[1].kwargs["scope"].chat_id == 42
    registered_commands = [
        handler for handler in application.handlers
        if getattr(handler, "commands", set()) == {"memberinvoice"}
    ]
    assert len(registered_commands) == 1
    member_invoice_handlers = [
        handler for handler in application.handlers
        if getattr(handler, "commands", set()) == {"invoice"}
    ]
    assert len(member_invoice_handlers) == 1
    recovery_handlers = [
        handler for handler in application.handlers
        if getattr(handler, "commands", set()) == {"paymentrecover"}
    ]
    assert len(recovery_handlers) == 1


def test_parse_env_bool_accepts_common_values(monkeypatch):
    """Environment boolean parsing accepts true and false spellings."""
    monkeypatch.setenv("TEST_FLAG", "yes")
    assert main.parse_env_bool("TEST_FLAG", False) is True

    monkeypatch.setenv("TEST_FLAG", "off")
    assert main.parse_env_bool("TEST_FLAG", True) is False


def test_parse_env_bool_uses_default_for_invalid_values(monkeypatch):
    """Invalid environment boolean values fall back to the configured default."""
    monkeypatch.setenv("TEST_FLAG", "sometimes")
    assert main.parse_env_bool("TEST_FLAG", True) is True


def test_parse_env_int_accepts_numeric_values(monkeypatch):
    """Integer environment parsing accepts valid numeric values."""
    monkeypatch.setenv("TEST_HOUR", "13")
    assert main.parse_env_int("TEST_HOUR", 9) == 13


def test_parse_env_int_uses_default_for_invalid_values(monkeypatch):
    """Invalid integer environment values use the configured default."""
    monkeypatch.setenv("TEST_HOUR", "afternoon")
    assert main.parse_env_int("TEST_HOUR", 13) == 13
