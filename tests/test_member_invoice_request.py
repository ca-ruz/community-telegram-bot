"""End-to-end tests for member-requested membership invoices."""

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import admin
from core import membership_payments
from core.membership_exchange import (
    set_monthly_mxn_btc_rate,
)
from core.membership_payments import (
    build_member,
    build_multi_period_payment_state,
    check_payment_invoice_status,
    current_billing_period,
    deliver_membership_settlement_notifications,
    get_active_payment_invoice,
    load_multi_period_payment_state,
    quote_member_payment_invoice,
    record_payment_invoice,
    update_payment_invoice,
)
from core.nwc_client import NwcInvoice, NwcInvoiceStatus


NWC_URI = (
    "nostr+walletconnect://wallet-key?"
    "relay=wss%3A%2F%2Frelay.example&secret=test-secret"
)
MEMBERSHIP_PLANS = {
    "coworking": {"name": "Coworking", "price_mxn": 1100},
    "private_office": {"name": "Private office", "price_mxn": 5500},
}


class FixedRateProvider:
    """Supply a deterministic pre-period quote without network access."""

    def __init__(self, *args, **kwargs):
        """Accept the production exchange-rate provider arguments."""

    def get_rate(self, now=None):
        """Return the test's live MXN-per-BTC rate."""
        return 1_700_000


class FakeWallet:
    """Create invoices and return explicitly queued settlement responses."""

    def __init__(self):
        """Initialize the invoice and lookup records."""
        self.created = []
        self.statuses = []
        self.lookups = []

    async def make_invoice(self, *, amount_msat, description, expiry_seconds):
        """Return a unique invoice with a matching test preimage."""
        preimage = bytes([len(self.created) + 1]) * 32
        payment_hash = hashlib.sha256(preimage).hexdigest()
        invoice = NwcInvoice(
            invoice=f"lnbc-member-request-{len(self.created) + 1}",
            payment_hash=payment_hash,
            amount_msat=amount_msat,
            expires_at=int(datetime.now(timezone.utc).timestamp()) + expiry_seconds,
        )
        self.created.append({
            "invoice": invoice,
            "preimage": preimage.hex(),
            "description": description,
            "expiry_seconds": expiry_seconds,
        })
        return invoice

    async def lookup_invoice(self, *, payment_hash):
        """Return a queued wallet status for the requested invoice hash."""
        self.lookups.append(payment_hash)
        return self.statuses.pop(0)


def _state(periods, *, members=None):
    """Build member roster and payment records for the selected periods."""
    roster = members or {
        "member-001": build_member("Ada", 101, "coworking"),
        "member-002": build_member("Lin", 202, "private_office", 1.5),
    }
    return {
        "members": roster,
        "membership_plans": MEMBERSHIP_PLANS,
        "payment_state": build_multi_period_payment_state(roster, periods),
    }


def _config(tmp_path):
    """Build private invoice and verifier configuration for a test bot."""
    return {
        "PAYMENT_STATE_FILE": str(tmp_path / "payment_state.json"),
        "PAYMENT_MONTHLY_EXCHANGE_RATES_FILE": str(
            tmp_path / "monthly_rates.json"
        ),
        "PAYMENT_EXCHANGE_RATE_URL": "https://example.test/rate",
        "PAYMENT_EXCHANGE_RATE_CACHE_FILE": str(tmp_path / "live_rate.json"),
        "PAYMENT_EXCHANGE_RATE_MAX_AGE_SECONDS": 900,
        "PAYMENT_EXCHANGE_RATE_TIMEOUT_SECONDS": 10,
        "PAYMENT_VERIFICATION_ENABLED": True,
        "PAYMENT_NWC_URI": NWC_URI,
        "PAYMENT_INVOICE_EXPIRY_SECONDS": 259_200,
        "PAYMENT_VERIFICATION_POLL_INTERVAL_SECONDS": 60,
        "ADMIN_ID": 42,
        "PAYMENT_ADMIN_ID": 777,
    }


def _seed_rate(config, period, rate=1_600_000):
    """Persist a valid test snapshot for one billing period."""
    return set_monthly_mxn_btc_rate(
        config["PAYMENT_MONTHLY_EXCHANGE_RATES_FILE"],
        period,
        rate,
        "test fixture",
        actor_id="pytest",
        now=datetime.now(timezone.utc),
    )


def _command_update(user_id=101, chat_type="private"):
    """Create a Telegram command update for a member chat."""
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(type=chat_type),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )


def _callback_update(data, user_id=101, chat_type="private"):
    """Create a callback update carrying the user's private-chat identity."""
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(type=chat_type),
        callback_query=SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=user_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        ),
    )


def _context():
    """Build callback user-data and fake Telegram delivery methods."""
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock()),
    )


@pytest.fixture
def fake_wallet(monkeypatch):
    """Inject deterministic wallet and live-rate clients."""
    wallet = FakeWallet()
    monkeypatch.setattr(
        membership_payments,
        "NwcInvoiceClient",
        lambda connection_uri: wallet,
    )
    monkeypatch.setattr(
        membership_payments,
        "MxnBtcRateProvider",
        FixedRateProvider,
    )
    return wallet


async def _select_period(period, context, state, config, user_id=101):
    """Run the member's period-selection callback."""
    update = _callback_update(f"member_invoice_period:{period}", user_id)
    await admin.handle_member_invoice_period_selection(
        update,
        context,
        state,
        config,
    )
    return update


async def _confirm_invoice(period, context, state, config, user_id=101):
    """Run the explicit create-and-send confirmation callback."""
    await admin.handle_member_invoice_issue(
        _callback_update(f"member_invoice_issue:{period}", user_id),
        context,
        state,
        config,
    )


def test_member_invoice_request_creates_sends_and_verifies_one_invoice(
    fake_wallet, tmp_path
):
    """A member can request an invoice and follow it through verified settlement."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    state = _state([period])
    context = _context()

    command = _command_update()
    asyncio.run(admin.member_invoice_request(command, context, state, config))
    assert "Hola Ada" in command.message.reply_text.await_args.args[0]
    assert command.message.reply_text.await_args.kwargs["reply_markup"]

    selection = asyncio.run(_select_period(period, context, state, config))
    preview = context.user_data["member_invoice_quote"]
    assert preview["pricing_snapshot"]["rate_basis"] == "first_day_snapshot"
    preview_text = selection.callback_query.edit_message_text.await_args.args[0]
    assert "MXN 1100" in preview_text
    assert "Monto a pagar" in preview_text
    assert "Tipo de cambio del periodo" in preview_text
    assert "Tipo de cambio actual" in preview_text
    assert "Diferencia entre cálculos" in preview_text
    assert "https://www.coingecko.com/coins/bitcoin/mxn" in preview_text
    assert "Vigencia: 24 horas" in preview_text
    assert fake_wallet.created == []

    confirmation = _callback_update(f"member_invoice_issue:{period}")
    asyncio.run(
        admin.handle_member_invoice_issue(confirmation, context, state, config)
    )

    assert len(fake_wallet.created) == 1
    issued = fake_wallet.created[0]
    assert issued["expiry_seconds"] == 86_400
    invoice_record = get_active_payment_invoice(
        state["payment_state"], period, "member-001"
    )
    assert invoice_record["payment_hash"] == issued["invoice"].payment_hash
    assert invoice_record["pricing_snapshot"]["rate_date"] == f"{period}-01"
    context.bot.send_photo.assert_awaited_once()
    assert context.bot.send_photo.await_args.kwargs["chat_id"] == 101
    assert "lnbc-member-request-1" not in context.bot.send_photo.await_args.kwargs[
        "caption"
    ]
    assert context.bot.send_message.await_args.kwargs == {
        "chat_id": 101,
        "text": "lnbc-member-request-1",
    }

    state["payment_state"] = load_multi_period_payment_state(
        config["PAYMENT_STATE_FILE"]
    )
    resend = asyncio.run(_select_period(period, context, state, config))
    assert len(fake_wallet.created) == 1
    assert context.bot.send_photo.await_count == 2
    assert "misma factura" in resend.callback_query.edit_message_text.await_args.args[0]

    fake_wallet.statuses.append(
        NwcInvoiceStatus(
            payment_hash=issued["invoice"].payment_hash,
            state="settled",
            amount_msat=issued["invoice"].amount_msat,
            settled_at=int(datetime.now(timezone.utc).timestamp()),
            preimage=issued["preimage"],
        )
    )
    result = asyncio.run(check_payment_invoice_status(config, state))
    notifications = asyncio.run(
        deliver_membership_settlement_notifications(context, config, state)
    )

    assert result == {"checked": 1, "settled": 1, "failed": 0}
    assert notifications == {"sent": 3, "failed": 0}
    assert state["payment_state"]["periods"][period]["members"][
        "member-001"
    ]["status"] == "paid"
    settlement_chats = [
        call.kwargs["chat_id"] for call in context.bot.send_message.await_args_list
    ]
    assert settlement_chats == [101, 101, 101, 42, 777]


def test_member_can_request_distinct_invoices_for_two_unpaid_periods(
    fake_wallet, tmp_path
):
    """Each selected billing period receives its own invoice identity."""
    current_period = current_billing_period()
    current = datetime.strptime(f"{current_period}-01", "%Y-%m-%d")
    previous_month = (current.replace(day=1) - timedelta(days=1))
    previous_period = previous_month.strftime("%Y-%m")
    config = _config(tmp_path)
    _seed_rate(config, current_period)
    _seed_rate(config, previous_period)
    state = _state([previous_period, current_period])
    context = _context()

    for period in (previous_period, current_period):
        asyncio.run(_select_period(period, context, state, config))
        asyncio.run(_confirm_invoice(period, context, state, config))

    assert len(fake_wallet.created) == 2
    first_hash = fake_wallet.created[0]["invoice"].payment_hash
    second_hash = fake_wallet.created[1]["invoice"].payment_hash
    assert first_hash != second_hash
    assert get_active_payment_invoice(
        state["payment_state"], previous_period, "member-001"
    )["payment_hash"] == first_hash
    assert get_active_payment_invoice(
        state["payment_state"], current_period, "member-001"
    )["payment_hash"] == second_hash


def test_member_invoice_uses_registered_plan_and_fractional_quantity(
    fake_wallet, tmp_path
):
    """The member's stored plan and quantity determine the invoice amount."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    state = _state([period])
    context = _context()

    asyncio.run(_select_period(period, context, state, config, user_id=202))
    asyncio.run(_confirm_invoice(period, context, state, config, user_id=202))

    assert len(fake_wallet.created) == 1
    assert fake_wallet.created[0]["invoice"].amount_msat == 515_625_000
    assert fake_wallet.created[0]["description"].startswith("Lin - ")
    assert context.bot.send_photo.await_args.kwargs["chat_id"] == 202


def test_member_request_blocks_locally_expired_unconfirmed_invoice(
    fake_wallet, tmp_path
):
    """An elapsed local expiry alone cannot authorize another invoice."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    state = _state([period])
    old_invoice = {
        "invoice": "lnbc-old-unresolved",
        "payment_hash": "old-unresolved-hash",
        "amount_msat": 68_750_000,
        "expires_at": int(datetime.now(timezone.utc).timestamp()) - 1,
    }
    state["payment_state"] = record_payment_invoice(
        state["payment_state"], period, "member-001", old_invoice
    )
    context = _context()

    selection = asyncio.run(_select_period(period, context, state, config))

    assert fake_wallet.created == []
    assert context.bot.send_photo.await_count == 0
    assert "No se creó otra factura" in (
        selection.callback_query.edit_message_text.await_args.args[0]
    )


def test_member_request_allows_replacement_after_wallet_confirmed_expiry(
    fake_wallet, tmp_path
):
    """A wallet-confirmed expired invoice can be replaced without losing history."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    state = _state([period])
    state["payment_state"] = record_payment_invoice(
        state["payment_state"],
        period,
        "member-001",
        {
            "invoice": "lnbc-old-expired",
            "payment_hash": "old-expired-hash",
            "amount_msat": 68_750_000,
            "expires_at": 1,
        },
    )
    state["payment_state"] = update_payment_invoice(
        state["payment_state"],
        period,
        "member-001",
        "old-expired-hash",
        state="expired",
        expiry_confirmed=True,
    )
    context = _context()

    asyncio.run(_select_period(period, context, state, config))
    asyncio.run(_confirm_invoice(period, context, state, config))

    record = state["payment_state"]["periods"][period]["members"]["member-001"]
    assert len(fake_wallet.created) == 1
    assert record["payment_invoices"]["old-expired-hash"]["expiry_confirmed"] is True
    assert record["active_invoice_payment_hash"] == (
        fake_wallet.created[0]["invoice"].payment_hash
    )
    assert len(record["payment_invoices"]) == 2


def test_member_request_quotes_current_rate_without_monthly_snapshot(
    fake_wallet, tmp_path
):
    """A missing first-day snapshot allows a quote using only the live rate."""
    period = current_billing_period()
    config = _config(tmp_path)
    state = _state([period])
    context = _context()

    selection = asyncio.run(_select_period(period, context, state, config))

    assert fake_wallet.created == []
    selection.callback_query.edit_message_text.assert_awaited_once()
    assert "Confirma tu factura de membresía" in (
        selection.callback_query.edit_message_text.await_args.args[0]
    )
    snapshot = context.user_data["member_invoice_quote"]["pricing_snapshot"]
    assert snapshot["rate_basis"] == "live_quote_at_creation"
    assert snapshot["current_amount_msat"] == snapshot["charged_amount_msat"]
    assert "first_day_amount_msat" not in snapshot


def test_member_request_rejects_ambiguous_identity_and_group_chat(
    fake_wallet, tmp_path
):
    """Only one active roster record in a private chat can request invoices."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    duplicate_members = {
        "member-001": build_member("Ada", 101, "coworking"),
        "member-002": build_member("Another Ada", 101, "coworking"),
    }
    state = _state([period], members=duplicate_members)
    context = _context()

    ambiguous = _command_update()
    asyncio.run(admin.member_invoice_request(ambiguous, context, state, config))
    group = _command_update(chat_type="group")
    asyncio.run(admin.member_invoice_request(group, context, state, config))

    assert "más de un registro" in ambiguous.message.reply_text.await_args.args[0]
    assert "chat privado" in group.message.reply_text.await_args.args[0]
    assert fake_wallet.created == []


def test_member_request_blocks_paid_and_settled_periods(fake_wallet, tmp_path):
    """A paid or settled period is never offered for another invoice."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    state = _state([period])
    member_record = state["payment_state"]["periods"][period]["members"][
        "member-001"
    ]
    member_record["status"] = "paid"
    paid_command = _command_update()
    asyncio.run(
        admin.member_invoice_request(paid_command, _context(), state, config)
    )
    assert "registrados como pagados" in paid_command.message.reply_text.await_args.args[0]

    member_record["status"] = "unpaid"
    state["payment_state"] = record_payment_invoice(
        state["payment_state"],
        period,
        "member-001",
        {
            "invoice": "lnbc-settled-history",
            "payment_hash": "settled-history-hash",
            "amount_msat": 68_750_000,
            "expires_at": 1_800_000_000,
        },
    )
    state["payment_state"] = update_payment_invoice(
        state["payment_state"],
        period,
        "member-001",
        "settled-history-hash",
        state="settled",
        settled_at=datetime.now(timezone.utc).isoformat(),
    )
    settled_command = _command_update()
    asyncio.run(
        admin.member_invoice_request(settled_command, _context(), state, config)
    )

    assert "en proceso de verificación" in (
        settled_command.message.reply_text.await_args.args[0]
    )
    assert fake_wallet.created == []


def test_member_confirmation_expires_after_ten_minutes(fake_wallet, tmp_path):
    """An old confirmation cannot create an invoice from a stale quote."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    state = _state([period])
    context = _context()
    asyncio.run(_select_period(period, context, state, config))
    context.user_data["member_invoice_quote"]["created_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=11)
    ).isoformat()

    confirmation = _callback_update(f"member_invoice_issue:{period}")
    asyncio.run(
        admin.handle_member_invoice_issue(confirmation, context, state, config)
    )

    assert fake_wallet.created == []
    assert context.bot.send_photo.await_count == 0
    assert "cotización venció" in (
        confirmation.callback_query.edit_message_text.await_args.args[0]
    )


def test_member_can_cancel_quote_without_creating_invoice(fake_wallet, tmp_path):
    """Cancelling an invoice quote leaves wallet and payment state unchanged."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period)
    state = _state([period])
    context = _context()
    asyncio.run(_select_period(period, context, state, config))
    cancellation = _callback_update(f"member_invoice_abort:{period}")

    asyncio.run(
        admin.handle_member_invoice_issue(cancellation, context, state, config)
    )

    assert fake_wallet.created == []
    assert state["payment_state"]["periods"][period]["members"][
        "member-001"
    ].get("payment_invoices", {}) == {}
    assert "No se creó ni envió" in (
        cancellation.callback_query.edit_message_text.await_args.args[0]
    )


def test_changed_live_quote_requires_confirmation_again(monkeypatch, fake_wallet, tmp_path):
    """A pre-period price change refreshes the quote before invoice creation."""
    current_period = current_billing_period()
    month_start = datetime.strptime(f"{current_period}-01", "%Y-%m-%d")
    next_period = (month_start + timedelta(days=32)).strftime("%Y-%m")
    config = _config(tmp_path)
    state = _state([next_period])
    context = _context()

    class ChangingRateProvider:
        """Return a changed rate once, then stabilize for final confirmation."""

        calls = 0

        def __init__(self, *args, **kwargs):
            """Accept the production exchange-rate provider arguments."""

        def get_rate(self, now=None):
            """Return the next deterministic quote value."""
            type(self).calls += 1
            return 1_700_000 if type(self).calls == 1 else 1_800_000

    monkeypatch.setattr(
        membership_payments,
        "MxnBtcRateProvider",
        ChangingRateProvider,
    )

    asyncio.run(_select_period(next_period, context, state, config))
    first_confirmation = _callback_update(f"member_invoice_issue:{next_period}")
    asyncio.run(
        admin.handle_member_invoice_issue(
            first_confirmation,
            context,
            state,
            config,
        )
    )

    assert fake_wallet.created == []
    assert context.user_data["member_invoice_quote"]["pricing_snapshot"][
        "mxn_per_btc"
    ] == "1800000"
    assert "confirma la cotización actualizada" in (
        first_confirmation.callback_query.answer.await_args.args[0]
    )

    asyncio.run(_confirm_invoice(next_period, context, state, config))
    assert len(fake_wallet.created) == 1
    assert fake_wallet.created[0]["invoice"].amount_msat == 61_111_112


def test_before_period_start_quote_uses_higher_sats_amount(monkeypatch, tmp_path):
    """An early quote charges the higher sats amount when a snapshot exists."""
    period = (datetime.now().replace(day=1) + timedelta(days=32)).strftime("%Y-%m")
    config = _config(tmp_path)
    _seed_rate(config, period, rate=1_500_000)
    monkeypatch.setattr(
        membership_payments,
        "MxnBtcRateProvider",
        FixedRateProvider,
    )
    period_start = datetime.strptime(period, "%Y-%m").replace(tzinfo=timezone.utc)
    quote_time = period_start - timedelta(days=2)

    amount_msat, snapshot = quote_member_payment_invoice(
        build_member("Ada", 101, "coworking"),
        MEMBERSHIP_PLANS,
        config,
        now=quote_time,
        period=period,
    )

    assert amount_msat == 73_333_334
    assert snapshot["mxn_per_btc"] == "1500000"
    assert snapshot["current_rate_mxn_per_btc"] == "1700000"
    assert snapshot["current_amount_msat"] == 64_705_883
    assert snapshot["first_day_rate_mxn_per_btc"] == "1500000"
    assert snapshot["first_day_amount_msat"] == 73_333_334
    assert snapshot["charged_amount_msat"] == 73_333_334
    assert snapshot["rate_basis"] == "first_day_snapshot"
    assert snapshot["rate_date"] == f"{period}-01"


def test_after_period_start_quote_compares_current_and_saved_rates(
    monkeypatch, tmp_path
):
    """A current-period quote charges the higher sats amount of both rates."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period, rate=1_500_000)

    monkeypatch.setattr(
        membership_payments,
        "MxnBtcRateProvider",
        FixedRateProvider,
    )
    now = datetime.strptime(f"{period}-02", "%Y-%m-%d").replace(
        tzinfo=timezone.utc
    )

    amount_msat, snapshot = quote_member_payment_invoice(
        build_member("Ada", 101, "coworking"),
        MEMBERSHIP_PLANS,
        config,
        now=now,
        period=period,
    )

    assert amount_msat == 73_333_334
    assert snapshot["mxn_per_btc"] == "1500000"
    assert snapshot["current_rate_mxn_per_btc"] == "1700000"
    assert snapshot["current_amount_msat"] == 64_705_883
    assert snapshot["first_day_rate_mxn_per_btc"] == "1500000"
    assert snapshot["first_day_amount_msat"] == 73_333_334
    assert snapshot["charged_amount_msat"] == 73_333_334
    assert snapshot["rate_basis"] == "first_day_snapshot"
    assert snapshot["rate_date"] == f"{period}-01"


def test_current_rate_wins_when_it_produces_more_sats(monkeypatch, tmp_path):
    """A lower current MXN/BTC rate cannot reduce the member's sats due."""
    period = current_billing_period()
    config = _config(tmp_path)
    _seed_rate(config, period, rate=1_500_000)

    class LowerCurrentRateProvider:
        """Return a current rate that produces a larger sats amount."""

        def __init__(self, *args, **kwargs):
            """Accept the production rate-provider settings."""

        def get_rate(self, now=None):
            """Return the test current rate."""
            return 1_400_000

    monkeypatch.setattr(
        membership_payments,
        "MxnBtcRateProvider",
        LowerCurrentRateProvider,
    )
    now = datetime.strptime(f"{period}-02", "%Y-%m-%d").replace(
        tzinfo=timezone.utc
    )

    amount_msat, snapshot = quote_member_payment_invoice(
        build_member("Ada", 101, "coworking"),
        MEMBERSHIP_PLANS,
        config,
        now=now,
        period=period,
    )

    assert amount_msat == 78_571_429
    assert snapshot["mxn_per_btc"] == "1400000"
    assert snapshot["current_amount_msat"] == 78_571_429
    assert snapshot["first_day_amount_msat"] == 73_333_334
    assert snapshot["charged_amount_msat"] == 78_571_429
    assert snapshot["rate_basis"] == "live_quote_at_creation"


def test_missing_first_day_snapshot_uses_only_current_rate(monkeypatch, tmp_path):
    """A missing first-day snapshot is not treated as a zero-valued rate."""
    period = (datetime.now().replace(day=1) + timedelta(days=32)).strftime("%Y-%m")
    config = _config(tmp_path)
    monkeypatch.setattr(
        membership_payments,
        "MxnBtcRateProvider",
        FixedRateProvider,
    )

    amount_msat, snapshot = quote_member_payment_invoice(
        build_member("Ada", 101, "coworking"),
        MEMBERSHIP_PLANS,
        config,
        now=datetime.now(timezone.utc),
        period=period,
    )

    assert amount_msat == 64_705_883
    assert snapshot["current_amount_msat"] == 64_705_883
    assert snapshot["charged_amount_msat"] == 64_705_883
    assert "first_day_amount_msat" not in snapshot
    assert snapshot["rate_basis"] == "live_quote_at_creation"
