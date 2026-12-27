"""Helpers for idempotent writes to a Google Sheets worksheet."""

import os

from google.oauth2 import service_account
from googleapiclient.discovery import build

SPREADSHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"


def get_sheets_service(credential_file):
    """Create a Sheets API client using a service-account credential file."""
    if not credential_file or not os.path.isfile(credential_file):
        raise FileNotFoundError("Google Sheets service-account file is missing.")

    credentials = service_account.Credentials.from_service_account_file(
        credential_file,
        scopes=[SPREADSHEETS_SCOPE],
    )
    return build("sheets", "v4", credentials=credentials, cache_discovery=False)


def upsert_row(service, spreadsheet_id, worksheet_name, row_data, key_column):
    """Append or update a worksheet row identified by one unique column."""
    result = upsert_rows(
        service,
        spreadsheet_id,
        worksheet_name,
        [row_data],
        key_column,
    )
    return result["rows"][0]


def upsert_rows(service, spreadsheet_id, worksheet_name, rows_data, key_column):
    """Append or update multiple worksheet rows in one API write."""
    if not spreadsheet_id or not worksheet_name:
        raise ValueError("Spreadsheet ID and worksheet name are required.")
    if not isinstance(rows_data, list):
        raise ValueError("Rows data must be a list.")
    if not rows_data:
        return {"appended": 0, "updated": 0, "unchanged": 0, "rows": []}

    incoming_by_key = {}
    for row_data in rows_data:
        if not isinstance(row_data, dict) or not row_data:
            raise ValueError("Each row must be a non-empty mapping.")
        if key_column not in row_data or row_data[key_column] in (None, ""):
            raise ValueError("Each row must include a non-empty key column.")
        key_value = str(row_data[key_column]).strip()
        if key_value in incoming_by_key:
            raise ValueError("Rows data contains duplicate key values.")
        incoming_by_key[key_value] = row_data

    quoted_sheet = "'{}'".format(worksheet_name.replace("'", "''"))
    header_range = f"{quoted_sheet}!1:1"
    header_response = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=header_range)
        .execute()
    )
    header_rows = header_response.get("values", [])
    if not header_rows:
        raise ValueError("The worksheet must have a header row.")

    headers = header_rows[0]
    if any(not str(header).strip() for header in headers):
        raise ValueError("The worksheet header row cannot contain blank columns.")
    if len(headers) != len(set(headers)):
        raise ValueError("The worksheet header row contains duplicate columns.")
    if key_column not in headers:
        raise ValueError(f"Key column '{key_column}' is missing from the worksheet.")

    for row_data in rows_data:
        unknown_columns = set(row_data) - set(headers)
        if unknown_columns:
            unknown_list = ", ".join(sorted(unknown_columns))
            raise ValueError(
                f"Row data contains unknown worksheet columns: {unknown_list}."
            )

    last_column = _column_label(len(headers))
    data_range = f"{quoted_sheet}!A2:{last_column}"
    data_response = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=data_range)
        .execute()
    )
    rows = data_response.get("values", [])
    key_index = headers.index(key_column)
    existing_by_key = {}
    duplicate_keys = set()
    for index, existing_row in enumerate(rows):
        if len(existing_row) <= key_index:
            continue
        existing_key = str(existing_row[key_index]).strip()
        if existing_key in existing_by_key:
            duplicate_keys.add(existing_key)
        else:
            existing_by_key[existing_key] = (index + 2, existing_row)

    batch_data = []
    result_rows = []
    appended = 0
    updated = 0
    unchanged = 0
    next_row_number = len(rows) + 2
    for key_value, row_data in incoming_by_key.items():
        if key_value in duplicate_keys:
            raise ValueError(
                "The worksheet contains duplicate rows for a supplied key."
            )

        existing = existing_by_key.get(key_value)
        if existing:
            row_number, existing_row = existing
            values_by_header = {
                header: existing_row[index] if index < len(existing_row) else ""
                for index, header in enumerate(headers)
            }
            values_by_header.update(row_data)
            values = [values_by_header[header] for header in headers]
            current_values = [
                existing_row[index] if index < len(existing_row) else ""
                for index in range(len(headers))
            ]
            if all(
                str(current).strip() == str(new).strip()
                for current, new in zip(current_values, values)
            ):
                unchanged += 1
                result_rows.append({"action": "unchanged", "row_number": row_number})
                continue
            updated += 1
            action = "updated"
        else:
            row_number = next_row_number
            next_row_number += 1
            values = [row_data.get(header, "") for header in headers]
            appended += 1
            action = "appended"

        batch_data.append({
            "range": f"{quoted_sheet}!A{row_number}:{last_column}{row_number}",
            "values": [values],
        })
        result_rows.append({"action": action, "row_number": row_number})

    if batch_data:
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "RAW", "data": batch_data},
        ).execute()

    return {
        "appended": appended,
        "updated": updated,
        "unchanged": unchanged,
        "rows": result_rows,
    }


def _column_label(column_number):
    """Convert a one-based column number to its spreadsheet column label."""
    if column_number < 1:
        raise ValueError("Column number must be positive.")

    label = ""
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        label = chr(ord("A") + remainder) + label
    return label
