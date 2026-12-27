# Google Sheets Payment Sync

The bot can periodically reconcile its local membership payment state to a
Google Sheets worksheet. The bot's local JSON state remains authoritative;
editing mapped cells in Sheets does not change bot payment state.

## Worksheet Setup

Create a test spreadsheet and a worksheet with this header row, in this order:

```text
Record Key | Period | Member ID | Member Name | Membership Plan | Membership Quantity | Member Status | Paid At (UTC) | Invoice State | Amount MXN | Amount sats | MXN per BTC
```

The bot maintains one row per member and billing period. `Record Key` is the
stable `period|member_id` key, such as `2026-12|member-001`. Existing rows with
the same key are updated; duplicate keys cause the sync to fail closed. Rows
not represented in local payment state are not deleted.

The sync exports member identity and plan fields, membership status, payment
timestamp, and the latest tracked invoice's state, fiat amount, sats amount,
and exchange rate. It never exports the BOLT11 invoice, payment hash, or
preimage. Extra worksheet columns are preserved on updates and left blank for
new rows.

## Configuration

Set these variables in the bot's private `.env`:

```dotenv
PAYMENT_SHEETS_SPREADSHEET_ID=your_test_spreadsheet_id
PAYMENT_SHEETS_WORKSHEET_NAME=Membership Payments
PAYMENT_SHEETS_CREDENTIALS_FILE=google_calendar.json
PAYMENT_SHEETS_SYNC_INTERVAL_SECONDS=300
```

Enable the Google Sheets API in the credential's Google Cloud project, then
share the spreadsheet with the service account email as an editor. The bot
requests the Sheets API scope only. Keep the service-account JSON private and
out of Git.

The field-to-header map defaults to the canonical header names above. To map
them to an existing worksheet's different headers, set
`PAYMENT_SHEETS_COLUMN_MAP` to a JSON object whose keys are the field names
below and whose values are unique, non-empty worksheet header names:

```json
{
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
  "rate_mxn_per_btc": "MXN per BTC"
}
```

Keep the spreadsheet ID and worksheet name empty to leave the integration
disabled. Configure both; setting only one is reported as an error and does
not schedule writes.

## Reconciliation Behavior

The default sync interval is five minutes. Each run reads the current local
member-period records and batches only changed or newly appended rows. A
Google API failure does not change or block local payment state; the next
scheduled sync retries the reconciliation. Start with the test spreadsheet,
confirm the row mapping and results, and only then configure the production
spreadsheet ID and worksheet.
