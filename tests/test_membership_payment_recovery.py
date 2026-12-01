"""Tests for administrator recovery of false membership settlements."""

import asyncio
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers.admin import payment_recover
from core import membership_payments
from core.membership_payments import (
    PaymentInvoiceConflict,
    build_member,
    build_multi_period_payment_state,
    check_payment_invoice_status,
    deliver_membership_settlement_notifications,
    get_or_create_payment_invoice,
    recover_false_membership_settlement,
    record_payment_invoice,
)
from core.nwc_client import NwcInvoiceClient
from tools.local.data_manager import load_json


PAYMENT_PREIMAGE = "00" * 32
PAYMENT_HASH = hashlib.sha256(bytes.fromhex(PAYMENT_PREIMAGE)).hexdigest()
SETTLED_AT = "2026-11-12T02:10:00+00:00"
RECOVERED_AT = datetime(2026, 11, 13, 9, 0, tzinfo=timezone.utc)
NWC_URI = (
    "nostr+walletconnect://wallet-key?"
    "relay=wss%3A%2F%2Frelay.example&secret=test-secret"
)


class RawLookupSession:
    """Expose one raw NWC lookup response without SDK-derived fields."""

    def __init__(self, lookup_response):
        """Store the exact wallet response for one lookup."""
        self.lookup_response = lookup_response

    async def __aenter__(self):
        """Open the fake NWC session."""
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        """Close the fake NWC session."""
        return None

    async def _send_request(self, method, params):
        """Return the next raw lookup response."""
        assert method == "lookup_invoice"
        assert params == {"payment_hash": PAYMENT_HASH}
        return self.lookup_response


def _settled_payment_state():
    """Build one paid period with a settled invoice and queued notices."""
    member = build_member("Ada", 101, "coworking")
    payment_state = build_multi_period_payment_state(
        {"member-001": member},
        ["2026-11"],
    )
    payment_state = record_payment_invoice(
        payment_state,
        "2026-11",
        "member-001",
        {
            "invoice": "lnbc-original-invoice",
            "payment_hash": PAYMENT_HASH,
            "amount_msat": 25_000,
            "expires_at": 1_800_000_000,
        },
    )
    record = payment_state["periods"]["2026-11"]["members"]["member-001"]
    invoice = record["payment_invoices"][PAYMENT_HASH]
    invoice["state"] = "settled"
    invoice["settled_at"] = SETTLED_AT
    invoice["settlement_notifications"] = {
        "period": "2026-11",
        "member_id": "member-001",
        "member_name": "Ada",
        "member_chat_id": 101,
        "member_sent_at": "2026-11-12T02:11:00+00:00",
        "admin_chat_ids": [42, 84],
        "admin_sent_at": {
            "42": None,
            "84": "2026-11-12T02:12:00+00:00",
        },
        "amount_mxn": "1100",
        "amount_msat": 25_000,
    }
    record["status"] = "paid"
    record["paid_at"] = SETTLED_AT
    record["active_invoice_payment_hash"] = None
    return payment_state


def test_recovery_reopens_invoice_and_preserves_audit_and_delivery_history():
    """Recovery clears the false paid state while retaining its invoice record."""
    recovered_state, result = recover_false_membership_settlement(
        _settled_payment_state(),
        "2026-11",
        "member-001",
        10,
        now=RECOVERED_AT,
    )

    member = recovered_state["periods"]["2026-11"]["members"]["member-001"]
    invoice = member["payment_invoices"][PAYMENT_HASH]
    notification = invoice["settlement_notifications"]

    assert result == {
        "member_id": "member-001",
        "period": "2026-11",
        "payment_hash": PAYMENT_HASH,
        "suppressed_notifications": 1,
    }
    assert member["status"] == "unpaid"
    assert member["paid_at"] is None
    assert member["active_invoice_payment_hash"] == PAYMENT_HASH
    assert invoice["invoice"] == "lnbc-original-invoice"
    assert invoice["state"] == "unmatched"
    assert invoice["expiry_confirmed"] is False
    assert invoice["settled_at"] is None
    assert invoice["recovery_history"] == [{
        "recovered_at": RECOVERED_AT.isoformat(),
        "recovered_by": "10",
        "previous_state": "settled",
        "previous_settled_at": SETTLED_AT,
        "previous_member_status": "paid",
        "previous_paid_at": SETTLED_AT,
        "suppressed_notifications": 1,
    }]
    assert notification["member_sent_at"] == "2026-11-12T02:11:00+00:00"
    assert notification["admin_sent_at"]["84"] == "2026-11-12T02:12:00+00:00"
    assert notification["admin_sent_at"]["42"] is None
    assert notification["suppressed_at"] == RECOVERED_AT.isoformat()
    assert notification["suppressed_by"] == "10"


def test_recovered_unresolved_invoice_cannot_be_replaced():
    """An unresolved recovered invoice remains the active invoice to reconcile."""
    payment_state, _result = recover_false_membership_settlement(
        _settled_payment_state(),
        "2026-11",
        "member-001",
        10,
        now=RECOVERED_AT,
    )

    invoice, created = asyncio.run(
        get_or_create_payment_invoice(
            payment_state,
            "2026-11",
            "member-001",
            {
                "PAYMENT_VERIFICATION_ENABLED": True,
                "PAYMENT_NWC_URI": (
                    "nostr+walletconnect://wallet-key?"
                    "relay=wss%3A%2F%2Frelay.example&secret=test-secret"
                ),
                "PAYMENT_INVOICE_EXPIRY_SECONDS": 259_200,
            },
        )
    )

    assert invoice is None
    assert created is False


def test_recovery_refuses_missing_or_ambiguous_settled_invoice():
    """Only one settled invoice can be safely targeted for recovery."""
    with pytest.raises(PaymentInvoiceConflict):
        recover_false_membership_settlement(
            build_multi_period_payment_state(
                {"member-001": build_member("Ada", 101)},
                ["2026-11"],
            ),
            "2026-11",
            "member-001",
            10,
            now=RECOVERED_AT,
        )

    payment_state = _settled_payment_state()
    record = payment_state["periods"]["2026-11"]["members"]["member-001"]
    second_invoice = dict(record["payment_invoices"][PAYMENT_HASH])
    second_invoice["payment_hash"] = "b" * 64
    second_invoice["invoice"] = "lnbc-another-invoice"
    record["payment_invoices"]["b" * 64] = second_invoice

    with pytest.raises(PaymentInvoiceConflict):
        recover_false_membership_settlement(
            payment_state,
            "2026-11",
            "member-001",
            10,
            now=RECOVERED_AT,
        )


def test_payment_recovery_requires_authorization_and_explicit_confirmation():
    """Unauthorized or unconfirmed commands cannot mutate payment state."""
    for user_id, arguments, chat_type, expected_reply in (
        (30, ["member-001", "2026-11", "confirm-unpaid"], "private", "permisos"),
        (20, ["member-001", "2026-11"], "private", "Uso:"),
        (20, ["member-001", "2026-11", "confirm-unpaid"], "group", "chat privado"),
    ):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(type=chat_type),
            message=message,
        )
        state = {"payment_state": _settled_payment_state()}

        asyncio.run(
            payment_recover(
                update,
                SimpleNamespace(args=arguments),
                primary_admin_id=10,
                payment_admin_id=20,
                state=state,
                config={"PAYMENT_STATE_FILE": "unused.json"},
            )
        )

        message.reply_text.assert_awaited_once()
        assert expected_reply in message.reply_text.await_args.args[0]
        assert state["payment_state"]["periods"]["2026-11"]["members"][
            "member-001"
        ]["status"] == "paid"


def test_payment_recovery_command_persists_private_confirmed_recovery(tmp_path):
    """An authorized private command persists the targeted recovery safely."""
    payment_state = _settled_payment_state()
    state = {"payment_state": payment_state}
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=20),
        effective_chat=SimpleNamespace(type="private"),
        message=message,
    )
    config = {"PAYMENT_STATE_FILE": str(tmp_path / "payment_state.json")}

    asyncio.run(
        payment_recover(
            update,
            SimpleNamespace(
                args=["member-001", "2026-11", "confirm-unpaid"]
            ),
            primary_admin_id=10,
            payment_admin_id=20,
            state=state,
            config=config,
        )
    )

    persisted = load_json(config["PAYMENT_STATE_FILE"], {})
    record = persisted["periods"]["2026-11"]["members"]["member-001"]
    invoice = record["payment_invoices"][PAYMENT_HASH]
    assert record["status"] == "unpaid"
    assert invoice["state"] == "unmatched"
    assert invoice["recovery_history"][0]["recovered_by"] == "20"
    assert invoice["settlement_notifications"]["suppressed_at"]
    assert "no se generará otra factura" in message.reply_text.await_args.args[0]


def test_recovered_invoice_does_not_deliver_stale_settlement_notifications():
    """Pending false-settlement notices stay suppressed after recovery."""
    payment_state, _result = recover_false_membership_settlement(
        _settled_payment_state(),
        "2026-11",
        "member-001",
        10,
        now=RECOVERED_AT,
    )
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    config = {"PAYMENT_STATE_FILE": "unused.json"}

    delivery = asyncio.run(
        deliver_membership_settlement_notifications(
            context,
            config,
            {"payment_state": payment_state},
        )
    )

    assert delivery == {"sent": 0, "failed": 0}
    context.bot.send_message.assert_not_awaited()


def test_recovered_invoice_settles_only_after_explicit_wallet_confirmation(
    monkeypatch, tmp_path
):
    """Recovery stays unpaid until explicit valid settlement evidence arrives."""
    payment_state, _recovery = recover_false_membership_settlement(
        _settled_payment_state(),
        "2026-11",
        "member-001",
        10,
        now=RECOVERED_AT,
    )
    wallet_responses = [
        {
            "payment_hash": PAYMENT_HASH,
            "amount": 24_288,
            "settled_at": 1_800_000_100,
            "preimage": PAYMENT_PREIMAGE,
        },
        {
            "payment_hash": PAYMENT_HASH,
            "state": "settled",
            "amount": 24_288,
            "settled_at": 1_800_000_100,
            "preimage": PAYMENT_PREIMAGE,
        },
    ]
    monkeypatch.setattr(
        membership_payments,
        "NwcInvoiceClient",
        lambda connection_uri: NwcInvoiceClient(
            connection_uri,
            client_factory=lambda _: RawLookupSession(wallet_responses.pop(0)),
        ),
    )
    member = build_member("Ada", 101, "coworking")
    state = {
        "payment_state": payment_state,
        "members": {"member-001": member},
    }
    config = {
        "PAYMENT_STATE_FILE": str(tmp_path / "payment_state.json"),
        "PAYMENT_VERIFICATION_ENABLED": True,
        "PAYMENT_NWC_URI": NWC_URI,
        "PAYMENT_INVOICE_EXPIRY_SECONDS": 259_200,
        "ADMIN_ID": 42,
        "PAYMENT_ADMIN_ID": 84,
    }
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))

    ambiguous_result = asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=RECOVERED_AT,
        )
    )
    record = state["payment_state"]["periods"]["2026-11"]["members"][
        "member-001"
    ]
    assert ambiguous_result == {"checked": 1, "settled": 0, "failed": 0}
    assert record["status"] == "unpaid"
    assert record["payment_invoices"][PAYMENT_HASH]["state"] == "unmatched"

    no_notice = asyncio.run(
        deliver_membership_settlement_notifications(context, config, state)
    )
    assert no_notice == {"sent": 0, "failed": 0}
    context.bot.send_message.assert_not_awaited()

    settled_result = asyncio.run(
        check_payment_invoice_status(
            config,
            state,
            now=datetime(2026, 11, 14, 9, 0, tzinfo=timezone.utc),
        )
    )
    record = state["payment_state"]["periods"]["2026-11"]["members"][
        "member-001"
    ]
    assert settled_result == {"checked": 1, "settled": 1, "failed": 0}
    assert record["status"] == "paid"
    assert record["payment_invoices"][PAYMENT_HASH]["state"] == "settled"

    delivered = asyncio.run(
        deliver_membership_settlement_notifications(context, config, state)
    )
    assert delivered == {"sent": 3, "failed": 0}
    assert [
        call.kwargs["chat_id"] for call in context.bot.send_message.await_args_list
    ] == [101, 42, 84]
