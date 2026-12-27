"""Build and reconcile member-period payment rows in Google Sheets."""

import json
import logging
from decimal import Decimal, DecimalException

from tools.local.sheets_api import get_sheets_service, upsert_rows

logger = logging.getLogger(__name__)

DEFAULT_PAYMENT_SHEETS_COLUMN_MAP = {
    "record_key": "Record Key",
    "period": "Period",
    "member_id": "Member ID",
    "member_name": "Member Name",
    "membership_plan": "Membership Plan",
    "membership_quantity": "Membership Quantity",
    "member_status": "Member Status",
    "paid_at": "Paid At (UTC)",
    "invoice_state": "Invoice State",
    "amount_mxn": "Amount MXN",
    "amount_sats": "Amount sats",
    "rate_mxn_per_btc": "MXN per BTC",
}


def parse_payment_sheets_column_map(raw_mapping):
    """Parse a complete mapping from payment fields to worksheet headers."""
    if raw_mapping in (None, ""):
        mapping = dict(DEFAULT_PAYMENT_SHEETS_COLUMN_MAP)
    elif isinstance(raw_mapping, str):
        try:
            mapping = json.loads(raw_mapping)
        except json.JSONDecodeError as exc:
            raise ValueError("Payment Sheets column map must be valid JSON.") from exc
    else:
        mapping = raw_mapping

    if not isinstance(mapping, dict):
        raise ValueError("Payment Sheets column map must be a JSON object.")
    if set(mapping) != set(DEFAULT_PAYMENT_SHEETS_COLUMN_MAP):
        raise ValueError("Payment Sheets column map must include every supported field.")
    if any(not isinstance(value, str) or not value.strip() for value in mapping.values()):
        raise ValueError("Payment Sheets column names must be non-empty strings.")
    if len({value.strip() for value in mapping.values()}) != len(mapping):
        raise ValueError("Payment Sheets column names must be unique.")
    return {key: value.strip() for key, value in mapping.items()}


def payment_sheets_enabled(config):
    """Return whether both the destination spreadsheet and worksheet are set."""
    spreadsheet_id = str(config.get("PAYMENT_SHEETS_SPREADSHEET_ID", "")).strip()
    worksheet_name = str(config.get("PAYMENT_SHEETS_WORKSHEET_NAME", "")).strip()
    return bool(spreadsheet_id and worksheet_name)


def _latest_payment_invoice(payment_record):
    """Return the active invoice, or the newest tracked invoice when absent."""
    invoices = payment_record.get("payment_invoices", {})
    if not isinstance(invoices, dict):
        return None

    active_hash = payment_record.get("active_invoice_payment_hash")
    active_invoice = invoices.get(active_hash)
    if isinstance(active_invoice, dict):
        return active_invoice

    valid_invoices = [
        invoice for invoice in invoices.values() if isinstance(invoice, dict)
    ]
    if not valid_invoices:
        return None
    return max(
        valid_invoices,
        key=lambda invoice: str(invoice.get("created_at") or ""),
    )


def _sats_from_msat(amount_msat):
    """Format millisatoshis as a decimal sats string without trailing zeros."""
    try:
        sats = Decimal(str(amount_msat)) / Decimal(1000)
    except (DecimalException, TypeError, ValueError):
        return ""
    return format(sats.normalize(), "f")


def build_member_period_sheet_row(period, member_id, member, payment_record):
    """Build a non-secret spreadsheet row for one member and billing period."""
    member = member if isinstance(member, dict) else {}
    payment_record = payment_record if isinstance(payment_record, dict) else {}
    invoice = _latest_payment_invoice(payment_record) or {}
    pricing_snapshot = invoice.get("pricing_snapshot")
    if not isinstance(pricing_snapshot, dict):
        pricing_snapshot = {}

    return {
        "record_key": f"{period}|{member_id}",
        "period": str(period),
        "member_id": str(member_id),
        "member_name": str(member.get("name", member_id)),
        "membership_plan": str(member.get("membership_plan", "")),
        "membership_quantity": str(member.get("membership_quantity", 1)),
        "member_status": str(payment_record.get("status", "unpaid")),
        "paid_at": str(payment_record.get("paid_at") or ""),
        "invoice_state": str(invoice.get("state", "")),
        "amount_mxn": str(pricing_snapshot.get("amount_mxn") or ""),
        "amount_sats": _sats_from_msat(invoice.get("amount_msat")),
        "rate_mxn_per_btc": str(pricing_snapshot.get("mxn_per_btc") or ""),
    }


def build_member_period_sheet_rows(payment_state, members):
    """Build deterministic rows for every persisted member-period record."""
    if not isinstance(payment_state, dict):
        return []
    members = members if isinstance(members, dict) else {}
    periods = payment_state.get("periods", {})
    if not isinstance(periods, dict):
        return []

    rows = []
    for period, period_state in sorted(periods.items()):
        period_members = period_state.get("members", {})
        if not isinstance(period_members, dict):
            continue
        for member_id, payment_record in sorted(period_members.items()):
            rows.append(
                build_member_period_sheet_row(
                    period,
                    member_id,
                    members.get(str(member_id), {}),
                    payment_record,
                )
            )
    return rows


def sync_membership_payment_state_to_sheets(config, payment_state, members):
    """Reconcile all local member-period records to the configured worksheet."""
    spreadsheet_id = str(config.get("PAYMENT_SHEETS_SPREADSHEET_ID", "")).strip()
    worksheet_name = str(config.get("PAYMENT_SHEETS_WORKSHEET_NAME", "")).strip()
    if not spreadsheet_id and not worksheet_name:
        return {"enabled": False, "appended": 0, "updated": 0, "unchanged": 0}
    if not spreadsheet_id or not worksheet_name:
        raise ValueError("Both Payment Sheets spreadsheet ID and worksheet are required.")

    column_map = parse_payment_sheets_column_map(
        config.get("PAYMENT_SHEETS_COLUMN_MAP")
    )
    rows = [
        {
            column_map[field]: value
            for field, value in row.items()
        }
        for row in build_member_period_sheet_rows(payment_state, members)
    ]
    service = get_sheets_service(
        config.get("PAYMENT_SHEETS_CREDENTIALS_FILE", "google_calendar.json")
    )
    result = upsert_rows(
        service,
        spreadsheet_id,
        worksheet_name,
        rows,
        column_map["record_key"],
    )
    result["enabled"] = True
    return result
