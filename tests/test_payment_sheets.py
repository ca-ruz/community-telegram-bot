"""Tests for idempotent membership payment synchronization to Google Sheets."""

import pytest

from core import payment_sheets
from tools.local.sheets_api import upsert_rows


class FakeRequest:
    """Minimal request object with the Google API execute interface."""

    def __init__(self, response=None):
        self.response = response or {}

    def execute(self):
        """Return the configured API response."""
        return self.response


class FakeValues:
    """In-memory subset of the Sheets values API used by the sync client."""

    def __init__(self, headers, rows=None):
        self.headers = headers
        self.rows = list(rows or [])
        self.batch_requests = []

    def get(self, spreadsheetId, range):
        """Return headers or worksheet rows for a requested range."""
        if range.endswith("!1:1"):
            return FakeRequest({"values": [self.headers]})
        return FakeRequest({"values": self.rows})

    def batchUpdate(self, spreadsheetId, body):
        """Apply batch value updates to the in-memory worksheet."""
        self.batch_requests.append(body)
        for item in body["data"]:
            row_number = int(item["range"].rsplit("A", 1)[1].split(":", 1)[0])
            row_index = row_number - 2
            while len(self.rows) <= row_index:
                self.rows.append([])
            self.rows[row_index] = item["values"][0]
        return FakeRequest({"totalUpdatedRows": len(body["data"])})


class FakeSheetsService:
    """Provide the nested service interface used by the API helper."""

    def __init__(self, values):
        self.values_resource = values

    def spreadsheets(self):
        """Return this object as the spreadsheet resource."""
        return self

    def values(self):
        """Return the in-memory values resource."""
        return self.values_resource


def test_upsert_rows_appends_then_skips_unchanged_rows():
    """Repeated syncs for the same member-period do not add duplicate rows."""
    values = FakeValues(["Record Key", "Period", "Member Name"])
    service = FakeSheetsService(values)
    row = {
        "Record Key": "2026-12|member-001",
        "Period": "2026-12",
        "Member Name": "Carlos",
    }

    first = upsert_rows(service, "sheet-id", "Payments", [row], "Record Key")
    second = upsert_rows(service, "sheet-id", "Payments", [row], "Record Key")

    assert first["appended"] == 1
    assert second["unchanged"] == 1
    assert len(values.rows) == 1
    assert len(values.batch_requests) == 1


def test_upsert_rows_updates_existing_record_and_preserves_other_columns():
    """Mapped updates preserve existing worksheet columns they do not own."""
    values = FakeValues(
        ["Record Key", "Period", "Admin Notes"],
        [["2026-12|member-001", "2026-11", "Keep this note"]],
    )
    service = FakeSheetsService(values)

    result = upsert_rows(
        service,
        "sheet-id",
        "Payments",
        [{"Record Key": "2026-12|member-001", "Period": "2026-12"}],
        "Record Key",
    )

    assert result["updated"] == 1
    assert values.rows[0] == ["2026-12|member-001", "2026-12", "Keep this note"]


def test_upsert_rows_rejects_ambiguous_keys_before_writing():
    """Duplicate incoming or existing keys fail closed without a write."""
    duplicate_existing = FakeValues(
        ["Record Key", "Period"],
        [["2026-12|member-001", "2026-12"], ["2026-12|member-001", "2026-12"]],
    )
    service = FakeSheetsService(duplicate_existing)

    with pytest.raises(ValueError, match="duplicate rows"):
        upsert_rows(
            service,
            "sheet-id",
            "Payments",
            [{"Record Key": "2026-12|member-001", "Period": "2026-12"}],
            "Record Key",
        )
    assert not duplicate_existing.batch_requests


def test_upsert_rows_rejects_duplicate_keys_in_input():
    """The same member-period cannot be appended twice in one batch."""
    values = FakeValues(["Record Key", "Period"])
    service = FakeSheetsService(values)

    with pytest.raises(ValueError, match="duplicate key values"):
        upsert_rows(
            service,
            "sheet-id",
            "Payments",
            [
                {"Record Key": "2026-12|member-001", "Period": "2026-12"},
                {"Record Key": "2026-12|member-001", "Period": "2026-12"},
            ],
            "Record Key",
        )
    assert not values.batch_requests


def test_column_mapping_accepts_custom_unique_headers():
    """Every payment field can map to a custom, non-duplicated header."""
    custom = {
        field: f"Custom {field}"
        for field in payment_sheets.DEFAULT_PAYMENT_SHEETS_COLUMN_MAP
    }

    assert payment_sheets.parse_payment_sheets_column_map(custom) == custom


def test_column_mapping_rejects_missing_or_duplicate_headers():
    """Incomplete or ambiguous field mappings cannot start a Sheets sync."""
    incomplete = dict(payment_sheets.DEFAULT_PAYMENT_SHEETS_COLUMN_MAP)
    incomplete.pop("member_name")
    duplicate = dict(payment_sheets.DEFAULT_PAYMENT_SHEETS_COLUMN_MAP)
    duplicate["member_name"] = duplicate["member_id"]

    for mapping in (incomplete, duplicate):
        try:
            payment_sheets.parse_payment_sheets_column_map(mapping)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid column mapping should be rejected.")


def test_member_period_row_contains_payment_summary_but_no_invoice_secrets():
    """Rows include useful invoice facts without exporting payment credentials."""
    row = payment_sheets.build_member_period_sheet_row(
        "2026-12",
        "member-001",
        {
            "name": "Carlos",
            "membership_plan": "coworking",
            "membership_quantity": 1,
        },
        {
            "status": "paid",
            "paid_at": "2026-12-05T10:00:00+00:00",
            "active_invoice_payment_hash": "secret-hash",
            "payment_invoices": {
                "secret-hash": {
                    "invoice": "lnbc-secret",
                    "payment_hash": "secret-hash",
                    "state": "settled",
                    "amount_msat": 80282712,
                    "created_at": "2026-12-04T10:00:00+00:00",
                    "pricing_snapshot": {
                        "amount_mxn": "1100",
                        "mxn_per_btc": "1172428",
                        "preimage": "secret-preimage",
                    },
                },
            },
        },
    )

    assert row == {
        "record_key": "2026-12|member-001",
        "period": "2026-12",
        "member_id": "member-001",
        "member_name": "Carlos",
        "membership_plan": "coworking",
        "membership_quantity": "1",
        "member_status": "paid",
        "paid_at": "2026-12-05T10:00:00+00:00",
        "invoice_state": "settled",
        "amount_mxn": "1100",
        "amount_sats": "80282.712",
        "rate_mxn_per_btc": "1172428",
    }
    assert "invoice" not in row
    assert "payment_hash" not in row
    assert "preimage" not in row
    assert "lnbc-secret" not in row.values()
    assert "secret-hash" not in row.values()
    assert "secret-preimage" not in row.values()


def test_disabled_sheet_sync_does_not_create_a_google_client(monkeypatch):
    """Empty destination settings leave the optional integration inactive."""
    def fail_if_called(_path):
        """Fail if disabled settings attempt to create an API client."""
        raise AssertionError("client was created")

    monkeypatch.setattr(
        payment_sheets,
        "get_sheets_service",
        fail_if_called,
    )

    result = payment_sheets.sync_membership_payment_state_to_sheets({}, {}, {})

    assert result == {
        "enabled": False,
        "appended": 0,
        "updated": 0,
        "unchanged": 0,
    }


def test_sync_uses_custom_headers_and_member_period_key(monkeypatch):
    """Configured headers are mapped while retaining the stable composite key."""
    column_map = {
        field: f"Custom {field}"
        for field in payment_sheets.DEFAULT_PAYMENT_SHEETS_COLUMN_MAP
    }
    values = FakeValues(list(column_map.values()))
    service = FakeSheetsService(values)
    monkeypatch.setattr(payment_sheets, "get_sheets_service", lambda _path: service)
    config = {
        "PAYMENT_SHEETS_SPREADSHEET_ID": "sheet-id",
        "PAYMENT_SHEETS_WORKSHEET_NAME": "Payments",
        "PAYMENT_SHEETS_COLUMN_MAP": column_map,
    }

    result = payment_sheets.sync_membership_payment_state_to_sheets(
        config,
        {
            "periods": {
                "2026-12": {
                    "members": {"member-001": {"status": "unpaid"}},
                },
            },
        },
        {"member-001": {"name": "Carlos"}},
    )

    assert result["enabled"] is True
    assert result["appended"] == 1
    saved_row = dict(zip(values.headers, values.rows[0]))
    assert saved_row["Custom record_key"] == "2026-12|member-001"
    assert saved_row["Custom member_name"] == "Carlos"
