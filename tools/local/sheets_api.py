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
    if not spreadsheet_id or not worksheet_name:
        raise ValueError("Spreadsheet ID and worksheet name are required.")
    if not isinstance(row_data, dict) or not row_data:
        raise ValueError("Row data must be a non-empty mapping.")
    if key_column not in row_data or row_data[key_column] in (None, ""):
        raise ValueError("Row data must include a non-empty key column.")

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

    unknown_columns = set(row_data) - set(headers)
    if unknown_columns:
        unknown_list = ", ".join(sorted(unknown_columns))
        raise ValueError(f"Row data contains unknown worksheet columns: {unknown_list}.")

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
    key_value = str(row_data[key_column]).strip()
    matches = [
        (index + 2, row)
        for index, row in enumerate(rows)
        if len(row) > key_index and str(row[key_index]).strip() == key_value
    ]
    if len(matches) > 1:
        raise ValueError("The worksheet contains duplicate rows for the supplied key.")

    if matches:
        row_number, existing_row = matches[0]
        values_by_header = {
            header: existing_row[index] if index < len(existing_row) else ""
            for index, header in enumerate(headers)
        }
        values_by_header.update(row_data)
        values = [[values_by_header[header] for header in headers]]
        target_range = f"{quoted_sheet}!A{row_number}:{last_column}{row_number}"
        response = (
            service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range=target_range,
                valueInputOption="RAW",
                body={"values": values},
            )
            .execute()
        )
        return {"action": "updated", "row_number": row_number, "response": response}

    values = [[row_data.get(header, "") for header in headers]]
    response = (
        service.spreadsheets()
        .values()
        .append(
            spreadsheetId=spreadsheet_id,
            range=f"{quoted_sheet}!A:{last_column}",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": values},
        )
        .execute()
    )
    return {"action": "appended", "response": response}


def _column_label(column_number):
    """Convert a one-based column number to its spreadsheet column label."""
    if column_number < 1:
        raise ValueError("Column number must be positive.")

    label = ""
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        label = chr(ord("A") + remainder) + label
    return label
