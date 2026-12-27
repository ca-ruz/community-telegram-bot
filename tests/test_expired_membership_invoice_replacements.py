"""Tests for automatically replacing wallet-confirmed expired invoices."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core import membership_payments
from core.membership_exchange import set_monthly_mxn_btc_rate
from core.membership_payments import (
    build_member,
    build_multi_period_payment_state,
    check_payment_invoice_status,
    load_multi_period_payment_state,
    record_payment_invoice,
)
from core.nwc_client import NwcInvoice, NwcInvoiceStatus


OLD_PAYMENT_HASH = "a" * 64
NEW_PAYMENT_HASH = "b" * 64
THIRD_PAYMENT_HASH = "c" * 64
SECOND_OLD_PAYMENT_HASH = "d" * 64
SECOND_NEW_PAYMENT_HASH = "e" * 64
NWC_URI = (
    "nostr+walletconnect://wallet-key?"
    "relay=wss%3A%2F%2Frelay.example&secret=test-secret"
)
PERIOD = "2026-11"
CHECKED_AT = datetime(2026, 11, 5, 15, 0, tzinfo=timezone.utc)
PLANS = {"coworking": {"name": "Coworking", "price_mxn": 1100}}


class FakeRateProvider:
    """Return a current rate that produces fewer sats than the first-day quote."""

    def __init__(self, *args, **kwargs):
        """Accept the production provider configuration."""

    def get_rate(self, now=None):
        """Return a deterministic current MXN-per-BTC rate."""
        return 2_000_000


class FakeNwcClient:
    """Return configured wallet states and capture invoice creation calls."""

    statuses = {}
    make_calls = []
    make_error = None
    replacement_hashes = [NEW_PAYMENT_HASH]

    def __init__(self, connection_uri):
        """Accept the configured connection without retaining it."""

    async def lookup_invoice(self, *, payment_hash):
        """Return the fake wallet status for one invoice hash."""
        return self.statuses[payment_hash]

    async def make_invoice(self, *, amount_msat, description, expiry_seconds):
        """Capture the quote or raise the configured ambiguous failure."""
        replacement_hash = self.replacement_hashes[len(self.make_calls)]
        self.make_calls.append((amount_msat, description, expiry_seconds))
        if self.make_error is not None:
            raise self.make_error
        return NwcInvoice(
            invoice=f"lnbc-replacement-{replacement_hash[:4]}",
            payment_hash=replacement_hash,
            amount_msat=amount_msat,
            expires_at=int(CHECKED_AT.timestamp()) + expiry_seconds,
        )


class FakeBot:
    """Capture Telegram invoice delivery and optionally fail one attempt."""

    def __init__(self):
        """Initialize delivery records and failure controls."""
        self.photo_calls = []
        self.message_calls = []
        self.fail_delivery = False

    async def send_photo(self, *, chat_id, photo, caption):
        """Capture a QR delivery or simulate a Telegram failure."""
        self.photo_calls.append((chat_id, photo, caption))
        if self.fail_delivery:
            raise RuntimeError("simulated photo delivery failure")

    async def send_message(self, *, chat_id, text):
        """Capture copyable invoice text or simulate a Telegram failure."""
        self.message_calls.append((chat_id, text))
        if self.fail_delivery:
            raise RuntimeError("simulated text delivery failure")


def _config(tmp_path):
    """Build enabled payment-verification settings for the replacement tests."""
    return {
        "PAYMENT_STATE_FILE": str(tmp_path / "payment_state.json"),
        "PAYMENT_VERIFICATION_ENABLED": True,
        "PAYMENT_NWC_URI": NWC_URI,
        "ADMIN_ID": 10,
        "PAYMENT_ADMIN_ID": 20,
        "PAYMENT_EXCHANGE_RATE_URL": "https://example.test/rate",
        "PAYMENT_EXCHANGE_RATE_CACHE_FILE": str(tmp_path / "rate.json"),
        "PAYMENT_MONTHLY_EXCHANGE_RATES_FILE": str(
            tmp_path / "monthly_rates.json"
        ),
        "PAYMENT_INVOICE_EXPIRY_SECONDS": 86400,
    }


def _state():
    """Build one unpaid member-period with a tracked invoice."""
    member = build_member("Ada", 101, "coworking")
    payment_state = build_multi_period_payment_state(
        {"member-001": member},
        [PERIOD],
    )
    payment_state = record_payment_invoice(
        payment_state,
        PERIOD,
        "member-001",
        {
            "invoice": "lnbc-expired-invoice",
            "payment_hash": OLD_PAYMENT_HASH,
            "amount_msat": 68_750_000,
            "expires_at": int(CHECKED_AT.timestamp()) + 3600,
        },
    )
    return {
        "members": {"member-001": member},
        "membership_plans": PLANS,
        "payment_state": payment_state,
    }


def _set_rate_snapshot(config):
    """Save the billing period's first-day rate used by replacement pricing."""
    set_monthly_mxn_btc_rate(
        config["PAYMENT_MONTHLY_EXCHANGE_RATES_FILE"],
        PERIOD,
        1_600_000,
        "test fixture",
        actor_id="pytest",
        now=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
    )


def _expired_status():
    """Build an explicit expiry response for the matching old invoice."""
    return NwcInvoiceStatus(
        payment_hash=OLD_PAYMENT_HASH,
        state="expired",
        amount_msat=68_750_000,
        settled_at=None,
        state_present=True,
    )


def _context():
    """Build a bot context with a controllable fake Telegram bot."""
    return SimpleNamespace(bot=FakeBot())


def _install_fakes(monkeypatch):
    """Install deterministic wallet and exchange-rate providers."""
    FakeNwcClient.statuses = {OLD_PAYMENT_HASH: _expired_status()}
    FakeNwcClient.make_calls = []
    FakeNwcClient.make_error = None
    FakeNwcClient.replacement_hashes = [NEW_PAYMENT_HASH]
    monkeypatch.setattr(membership_payments, "NwcInvoiceClient", FakeNwcClient)
    monkeypatch.setattr(
        membership_payments,
        "MxnBtcRateProvider",
        FakeRateProvider,
    )
    monkeypatch.setattr(
        membership_payments,
        "build_invoice_qr",
        lambda invoice: b"fake-qr",
    )


def test_explicit_expiry_creates_priced_replacement_and_delivers_qr_and_text(
    monkeypatch, tmp_path
):
    """Only confirmed expiry creates a linked invoice using saved rate policy."""
    _install_fakes(monkeypatch)
    config = _config(tmp_path)
    _set_rate_snapshot(config)
    state = _state()
    context = _context()

    result = asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )

    member = state["payment_state"]["periods"][PERIOD]["members"]["member-001"]
    old_invoice = member["payment_invoices"][OLD_PAYMENT_HASH]
    replacement = member["payment_invoices"][NEW_PAYMENT_HASH]
    assert result == {"checked": 1, "settled": 0, "failed": 0}
    assert member["status"] == "unpaid"
    assert member["active_invoice_payment_hash"] == NEW_PAYMENT_HASH
    assert old_invoice["state"] == "expired"
    assert old_invoice["expiry_confirmed"] is True
    assert old_invoice["replaced_by_payment_hash"] == NEW_PAYMENT_HASH
    assert replacement["replaces_payment_hash"] == OLD_PAYMENT_HASH
    assert replacement["pricing_snapshot"]["rate_date"] == "2026-11-01"
    assert replacement["pricing_snapshot"]["charged_amount_msat"] == 68_750_000
    assert FakeNwcClient.make_calls == [(
        68_750_000,
        "Ada - membresía noviembre de 2026 (reemplazo)",
        86400,
    )]
    assert len(context.bot.photo_calls) == 1
    assert context.bot.photo_calls[0][0] == 101
    assert "La factura anterior" in context.bot.photo_calls[0][2]
    assert context.bot.message_calls == [(101, "lnbc-replacement-bbbb")]
    assert replacement["replacement_delivery_sent_at"] is not None

    FakeNwcClient.statuses[NEW_PAYMENT_HASH] = NwcInvoiceStatus(
        payment_hash=NEW_PAYMENT_HASH,
        state="pending",
        amount_msat=68_750_000,
        settled_at=None,
        state_present=True,
    )
    restarted_state = {
        "members": state["members"],
        "membership_plans": PLANS,
        "payment_state": load_multi_period_payment_state(
            config["PAYMENT_STATE_FILE"]
        ),
    }
    asyncio.run(
        check_payment_invoice_status(
            config,
            restarted_state,
            now=CHECKED_AT,
            context=context,
        )
    )
    assert len(FakeNwcClient.make_calls) == 1
    assert len(context.bot.photo_calls) == 1
    assert len(context.bot.message_calls) == 1


@pytest.mark.parametrize(
    ("wallet_state", "state_present"),
    [
        ("pending", True),
        ("unmatched", False),
        ("expired", False),
    ],
)
def test_non_explicit_expiry_never_creates_a_replacement(
    monkeypatch, tmp_path, wallet_state, state_present
):
    """Missing or uncertain wallet state cannot authorize invoice creation."""
    _install_fakes(monkeypatch)
    FakeNwcClient.statuses[OLD_PAYMENT_HASH] = NwcInvoiceStatus(
        payment_hash=OLD_PAYMENT_HASH,
        state=wallet_state,
        amount_msat=68_750_000,
        settled_at=None,
        state_present=state_present,
    )
    config = _config(tmp_path)
    _set_rate_snapshot(config)
    state = _state()
    context = _context()

    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )

    member = state["payment_state"]["periods"][PERIOD]["members"]["member-001"]
    assert member["status"] == "unpaid"
    assert NEW_PAYMENT_HASH not in member["payment_invoices"]
    assert FakeNwcClient.make_calls == []


def test_missing_first_day_rate_does_not_create_replacement(monkeypatch, tmp_path):
    """A replacement fails closed when its monthly pricing snapshot is absent."""
    _install_fakes(monkeypatch)
    config = _config(tmp_path)
    state = _state()
    context = _context()

    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )

    old_invoice = state["payment_state"]["periods"][PERIOD]["members"][
        "member-001"
    ]["payment_invoices"][OLD_PAYMENT_HASH]
    assert old_invoice["state"] == "expired"
    assert old_invoice["replacement_attempt_started_at"] is None
    assert FakeNwcClient.make_calls == []


def test_ambiguous_creation_timeout_is_not_retried_after_restart(
    monkeypatch, tmp_path
):
    """A lost NWC response cannot cause a second replacement invoice."""
    _install_fakes(monkeypatch)
    FakeNwcClient.make_error = TimeoutError("simulated NWC timeout")
    config = _config(tmp_path)
    _set_rate_snapshot(config)
    state = _state()
    context = _context()

    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )
    restarted = {
        "members": state["members"],
        "membership_plans": PLANS,
        "payment_state": load_multi_period_payment_state(
            config["PAYMENT_STATE_FILE"]
        ),
    }
    asyncio.run(
        check_payment_invoice_status(
            config,
            restarted,
            now=CHECKED_AT,
            context=context,
        )
    )

    old_invoice = restarted["payment_state"]["periods"][PERIOD]["members"][
        "member-001"
    ]["payment_invoices"][OLD_PAYMENT_HASH]
    assert len(FakeNwcClient.make_calls) == 1
    assert old_invoice["replacement_attempt_started_at"] is not None
    assert old_invoice["replaced_by_payment_hash"] is None
    assert {chat_id for chat_id, _text in context.bot.message_calls} == {10, 20}
    assert all(
        "confirm-no-invoice" in text
        for _chat_id, text in context.bot.message_calls
    )
    assert old_invoice["replacement_attempt_alert_sent_to"] == [10, 20]
    assert len(context.bot.message_calls) == 2


def test_failed_delivery_retries_without_creating_another_invoice(
    monkeypatch, tmp_path
):
    """A recorded replacement can be redelivered after Telegram recovers."""
    _install_fakes(monkeypatch)
    config = _config(tmp_path)
    _set_rate_snapshot(config)
    state = _state()
    context = _context()
    context.bot.fail_delivery = True

    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )
    replacement = state["payment_state"]["periods"][PERIOD]["members"][
        "member-001"
    ]["payment_invoices"][NEW_PAYMENT_HASH]
    assert replacement["replacement_delivery_sent_at"] is None

    context.bot.fail_delivery = False
    FakeNwcClient.statuses[NEW_PAYMENT_HASH] = NwcInvoiceStatus(
        payment_hash=NEW_PAYMENT_HASH,
        state="pending",
        amount_msat=68_750_000,
        settled_at=None,
        state_present=True,
    )
    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )

    assert len(FakeNwcClient.make_calls) == 1
    assert len(context.bot.photo_calls) == 2
    assert context.bot.message_calls[-1] == (101, "lnbc-replacement-bbbb")
    replacement = state["payment_state"]["periods"][PERIOD]["members"][
        "member-001"
    ]["payment_invoices"][NEW_PAYMENT_HASH]
    assert replacement["replacement_delivery_sent_at"] is not None


def test_expired_replacement_can_be_replaced_again(monkeypatch, tmp_path):
    """Each later explicit expiry can advance the invoice history one step."""
    _install_fakes(monkeypatch)
    FakeNwcClient.replacement_hashes = [NEW_PAYMENT_HASH, THIRD_PAYMENT_HASH]
    config = _config(tmp_path)
    _set_rate_snapshot(config)
    state = _state()
    context = _context()
    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )

    FakeNwcClient.statuses[NEW_PAYMENT_HASH] = NwcInvoiceStatus(
        payment_hash=NEW_PAYMENT_HASH,
        state="expired",
        amount_msat=68_750_000,
        settled_at=None,
        state_present=True,
    )
    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )

    member = state["payment_state"]["periods"][PERIOD]["members"]["member-001"]
    assert member["payment_invoices"][OLD_PAYMENT_HASH][
        "replaced_by_payment_hash"
    ] == NEW_PAYMENT_HASH
    assert member["payment_invoices"][NEW_PAYMENT_HASH][
        "replaced_by_payment_hash"
    ] == THIRD_PAYMENT_HASH
    assert member["payment_invoices"][THIRD_PAYMENT_HASH][
        "replaces_payment_hash"
    ] == NEW_PAYMENT_HASH
    assert member["active_invoice_payment_hash"] == THIRD_PAYMENT_HASH
    assert member["status"] == "unpaid"
    assert len(FakeNwcClient.make_calls) == 2


def test_members_and_periods_are_replaced_independently(monkeypatch, tmp_path):
    """Expiry for one member-period does not block another invoice chain."""
    _install_fakes(monkeypatch)
    FakeNwcClient.replacement_hashes = [NEW_PAYMENT_HASH, SECOND_NEW_PAYMENT_HASH]
    second_period = "2026-12"
    second_member_id = "member-002"
    second_old_hash = SECOND_OLD_PAYMENT_HASH
    second_member = build_member("Bea", 202, "coworking")
    first_member = build_member("Ada", 101, "coworking")
    payment_state = build_multi_period_payment_state(
        {"member-001": first_member, second_member_id: second_member},
        [PERIOD, second_period],
    )
    for period, member_id, old_hash in (
        (PERIOD, "member-001", OLD_PAYMENT_HASH),
        (second_period, second_member_id, second_old_hash),
    ):
        payment_state = record_payment_invoice(
            payment_state,
            period,
            member_id,
            {
                "invoice": f"lnbc-expired-{period}",
                "payment_hash": old_hash,
                "amount_msat": 68_750_000,
                "expires_at": int(CHECKED_AT.timestamp()) + 3600,
            },
        )
        FakeNwcClient.statuses[old_hash] = NwcInvoiceStatus(
            payment_hash=old_hash,
            state="expired",
            amount_msat=68_750_000,
            settled_at=None,
            state_present=True,
        )
        set_monthly_mxn_btc_rate(
            str(tmp_path / "monthly_rates.json"),
            period,
            1_600_000,
            "test fixture",
            actor_id="pytest",
            now=datetime.fromisoformat(f"{period}-01T09:00:00+00:00"),
        )
    config = _config(tmp_path)
    state = {
        "members": {"member-001": first_member, second_member_id: second_member},
        "membership_plans": PLANS,
        "payment_state": payment_state,
    }
    context = _context()

    asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=CHECKED_AT,
            context=context,
        )
    )

    first_record = state["payment_state"]["periods"][PERIOD]["members"][
        "member-001"
    ]
    second_record = state["payment_state"]["periods"][second_period]["members"][
        second_member_id
    ]
    assert first_record["payment_invoices"][OLD_PAYMENT_HASH][
        "replaced_by_payment_hash"
    ] == NEW_PAYMENT_HASH
    assert second_record["payment_invoices"][second_old_hash][
        "replaced_by_payment_hash"
    ] == SECOND_NEW_PAYMENT_HASH
    assert len(FakeNwcClient.make_calls) == 2
    assert len(context.bot.photo_calls) == 2
