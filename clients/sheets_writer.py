"""

Google sheets writer for the finance pipeline.

"""

import logging
import time
from datetime import datetime
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from config import CONFIG, annual_workbooks
from clients.google_auth import get_credentials

log = logging.getLogger(__name__)

# Google Sheets enforces 60 read and 60 write requests per minute per user. A
# burst (e.g. creating a month tab + carryovers) can briefly cross that and
# return HTTP 429. These statuses are transient, so we retry with exponential
# backoff that escalates past the 60-second quota window (2+4+8+16+32 = 62s)
# instead of letting one rate-limited call crash the whole bank's run.
_RETRYABLE_STATUS = {429, 500, 503}
_MAX_API_ATTEMPTS = 6  # Initial request plus five retries: 62 seconds of waiting.
_API_BASE_DELAY = 2

# Master switch for the read-amplification + retry optimizations. Defaults on.
# When False the module reverts to the pre-fix behavior: every helper refetches
# the full spreadsheet metadata instead of reusing a passed-in copy, and a 429
# is raised immediately with no retry. Tests flip this off to reproduce the
# original throttling and prove the fix changes the outcome.
SHEETS_OPTIMIZATIONS_ENABLED = True


def _execute_with_backoff(request):
    # Execute a googleapiclient request, retrying transient errors with backoff.
    # With optimizations off we make a single attempt so a 429 propagates the
    # same way it did before the fix.
    attempts = _MAX_API_ATTEMPTS if SHEETS_OPTIMIZATIONS_ENABLED else 1
    for attempt in range(attempts):
        try:
            return request.execute()
        except HttpError as e:
            status = getattr(e.resp, "status", None)
            if status in _RETRYABLE_STATUS and attempt < attempts - 1:
                delay = _API_BASE_DELAY * (2 ** attempt)
                log.warning(
                    f"Sheets API returned {status}; retrying in {delay}s "
                    f"(attempt {attempt + 1}/{attempts})"
                )
                time.sleep(delay)
                continue
            raise

SPANISH_MONTHS = {
    1: "Enero",
    2: "Febrero",
    3: "Marzo",
    4: "Abril",
    5: "Mayo",
    6: "Junio",
    7: "Julio",
    8: "Agosto",
    9: "Septiembre",
    10: "Octubre",
    11: "Noviembre",
    12: "Diciembre"
}
ENGLISH_MONTHS = {
    1: "January",
    2: "February",
    3: "March",
    4: "April",
    5: "May",
    6: "June",
    7: "July",
    8: "August",
    9: "September",
    10: "October",
    11: "November",
    12: "December"
}
def _col_letter(idx_0: int) -> str:
    # Convert 0-indexed column to letters
    result = ""
    idx = idx_0+1
    while idx > 0:
        idx, remainder = divmod(idx -1, 26)
        result = chr(65+remainder) + result
    return result

def _month_name_for_date(date: str) -> str:
    # Convert a date string (YYYY-MM-DD) to a month name based on config
    dt = datetime.strptime(date, "%Y-%m-%d")
    naming = CONFIG["tab_strategy"]["naming"]
    if naming == "spanish":
        return SPANISH_MONTHS[dt.month]
    elif naming == "english":
        return ENGLISH_MONTHS[dt.month]
    elif naming == "numeric":
        return f"{dt.year}-{dt.month:02d}"
    else:
        raise ValueError(f"Unknown naming strategy: {naming}")

def _prev_month_name(date_str: str) -> str:
    # Month name for the month BEFORE the given date
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    if dt.month == 1:
        prev_dt = dt.replace(year=dt.year - 1, month=12, day=1)
    else:
        prev_dt = dt.replace(month=dt.month - 1, day = 1)
    return _month_name_for_date(prev_dt.strftime("%Y-%m-%d"))

def _get_sheet_meta(service, spreadsheet_id: str, sheet_id: int, metadata: dict = None) -> dict:
    # Return the sheet object (properties, tables, etc.) for a given sheet_id.
    # When the caller already holds fresh spreadsheet metadata it can pass it in
    # to avoid a redundant read request; otherwise we fetch it ourselves. With
    # optimizations off we always refetch, reproducing the pre-fix read volume.
    if metadata is None or not SHEETS_OPTIMIZATIONS_ENABLED:
        metadata = _execute_with_backoff(service.spreadsheets().get(spreadsheetId=spreadsheet_id))
    for sheet in metadata["sheets"]:
        if sheet["properties"]["sheetId"] == sheet_id:
            return sheet
    raise RuntimeError(f"Sheet ID {sheet_id} not found in spreadsheet")

def _all_configured_prefixes() -> set:
    # Unique table prefixes from account_routing config.
    prefixes = set()
    for entry in CONFIG["account_routing"].values():
        prefixes.add(entry["income_table_prefix"])
        prefixes.add(entry["outflow_table_prefix"])
    return prefixes

def _rename_tables_with_month(service, spreadsheet_id: str, sheet_id: int, month_name: str, metadata=None) -> bool:
    # Rename each table in this sheet to <prefix><month_name>. Idempotent.
    sheet = _get_sheet_meta(service, spreadsheet_id, sheet_id, metadata)
    tables = sheet.get("tables", [])
    prefixes = sorted(_all_configured_prefixes(), key=len, reverse=True)

    requests = []
    for table in tables:
        for prefix in prefixes:
            if table["name"].startswith(prefix):
                new_name = f"{prefix}{month_name}"
                if table["name"] != new_name:
                    requests.append({
                        "updateTable": {
                            "table": {"tableId": table["tableId"], "name": new_name},
                            "fields": "name",
                        }
                    })
                break

    if requests:
        _execute_with_backoff(service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": requests},
        ))
        log.info(f"Renamed {len(requests)} tables in '{month_name}' tab")

    return bool(requests)

def _carry_over_balances(service, spreadsheet_id: str, new_sheet_id: int, date_str: str) -> None:
    # Carry prior month balances into newly created tab per Config
    specs = CONFIG.get("balance_carryover") or []
    if not specs:
        return
    
    prev_month = _prev_month_name(date_str)
    
    metadata = _execute_with_backoff(service.spreadsheets().get(spreadsheetId = spreadsheet_id))
    prior_sheet_id = next(
        (s["properties"]["sheetId"] for s in metadata["sheets"]
         if s["properties"]["title"] ==prev_month), None
    )
    if prior_sheet_id is None:
        log.info(f"No prior month tab '{prev_month}' - skipping carryover")
        return
    
    for spec in specs:
        try:
            _apply_carryover_spec(service, spreadsheet_id, spec, prev_month, prior_sheet_id, new_sheet_id)
        except Exception:
            log.warning(f"Carryover failed for {spec.get('prefix','?')}")

def _apply_carryover_spec(service, spreadsheet_id, spec, prev_month, prior_sheet_id, new_sheet_id):
    prefix = spec["prefix"]
    description = spec["description"].format(prev_month=prev_month)
    
    # Source range: explicit cell, or prior table's footer amount cell
    if "cell" in spec:
        source_range = f"'{prev_month}'!{spec['cell']}"
    else:
        prior_table = find_table_in_tab(service, spreadsheet_id, prior_sheet_id, prefix)
        footer_row = prior_table["range"]["endRowIndex"]
        amount_col = _col_letter(prior_table["range"]["startColumnIndex"] +1)
        source_range = f"'{prev_month}'!{amount_col}{footer_row}"

    result = _execute_with_backoff(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=source_range,
        valueRenderOption="UNFORMATTED_VALUE",
    ))

    values = result.get("values", [])
    if not values or not values[0] or values[0][0] in ("", None):
        log.info(f"Carryover source {source_range} is empty - skipping {prefix}")
        return
    amount = round(float(values[0][0]), 2)
    dest_table = find_table_in_tab(service, spreadsheet_id, new_sheet_id, prefix)
    insert_transaction_into_table(service, spreadsheet_id, dest_table, description, amount)
    log.info("Balance carryover written")

def get_or_create_month_tab(service, spreadsheet_id: str, date: str) -> tuple:
    # If the tab already exists, return it. Otherwise duplicate template and rename duplicate to month name.
    # Returns (tab, metadata) where metadata is the full spreadsheet metadata consistent with the returned
    # tab, so callers can reuse it for find_table/insert instead of issuing fresh read requests.

    target_name = _month_name_for_date(date)
    template_name = CONFIG["sheet"]["template_tab"]

    metadata = _execute_with_backoff(service.spreadsheets().get(spreadsheetId=spreadsheet_id))
    sheets = metadata["sheets"]

    books = annual_workbooks(CONFIG["sheet"])
    dt = datetime.strptime(date, "%Y-%m-%d")
    if books and books.get(dt.year) != spreadsheet_id:
        raise ValueError("Transaction year does not match destination workbook")
    if books and dt.month == 1 and dt.year != min(books):
        from clients.year_rollover import create_january, opening_snapshot
        prior = books.get(dt.year - 1)
        if not prior:
            raise ValueError("January requires adjacent configured workbooks")
        tab = next((s for s in sheets if s["properties"]["title"] == target_name), None)
        if tab is None:
            template = next((s for s in sheets if s["properties"]["title"] == template_name), None)
            if template is None:
                raise ValueError("January template missing")
            create_january(service, spreadsheet_id, prior, date, template, metadata)
            metadata = _execute_with_backoff(service.spreadsheets().get(spreadsheetId=spreadsheet_id))
            tab = next(s for s in metadata["sheets"] if s["properties"]["title"] == target_name)
        opening_snapshot(tab)
        sheet_id = tab["properties"]["sheetId"]
        if _rename_tables_with_month(service, spreadsheet_id, sheet_id, target_name, metadata):
            metadata = _execute_with_backoff(service.spreadsheets().get(spreadsheetId=spreadsheet_id))
        return {"title": target_name, "sheetId": sheet_id}, metadata

    # Look for existing tab with target name
    for sheet in sheets:
        props = sheet["properties"]
        if props["title"] == target_name:
            logging.info(f"Found existing tab for {target_name}")
            # Nothing mutated, so the metadata we just fetched is still valid to reuse.
            return {"title": props["title"], "sheetId": props["sheetId"]}, metadata
    if books and dt.month == 1:
        raise ValueError("Creating January requires the prior year's workbook")
    # Find the Template tab to duplicate from.
    template_id = None
    for sheet in sheets:
        if sheet["properties"]["title"] == template_name:
            template_id = sheet["properties"]["sheetId"]
            break
    if template_id is None:
        raise RuntimeError(f"Template tab '{template_name}' not found in spreadsheet.")
    
    log.info(f"Tab '{target_name}' not found, duplicating from template")
    request_body = {
        "requests": [{
            "duplicateSheet": {
                "sourceSheetId": template_id,
                "newSheetName": target_name,
                # Place tab after the last existing tab
                "insertSheetIndex": len(sheets),
            }
        }]
    }
    response = _execute_with_backoff(service.spreadsheets().batchUpdate(spreadsheetId = spreadsheet_id, body = request_body))

    new_props = response["replies"][0]["duplicateSheet"]["properties"]
    new_sheet_id = new_props["sheetId"]

    # Template is hidden -> duplicate inherits hidden. Force the new tab visible.
    visibility_request = {
        "requests": [{
            "updateSheetProperties": {
                "properties": {"sheetId": new_sheet_id, "hidden": False},
                "fields": "hidden",
            }
        }]
    }
    _execute_with_backoff(service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body=visibility_request,
    ))

    try:
        _rename_tables_with_month(service, spreadsheet_id, new_sheet_id, target_name)
    except Exception:
        log.warning(f"Failed to rename tables in '{target_name}' (continuing)")

    try:
        _carry_over_balances(service, spreadsheet_id, new_sheet_id, date)
    except Exception:
        log.warning(f"Failed to carry over balances for '{target_name}' (continuing)")

    log.info("Created monthly tab and made visible")
    # Creation renamed tables (and carryover may have extended one), so the
    # metadata fetched at the top is stale. Re-fetch once here so the caller
    # gets a copy consistent with the brand-new tab.
    fresh_metadata = _execute_with_backoff(service.spreadsheets().get(spreadsheetId=spreadsheet_id))
    return {"title": new_props["title"], "sheetId": new_sheet_id}, fresh_metadata

def find_table_in_tab(service, spreadsheet_id: str, sheet_id: int, table_name_prefix: str, metadata: dict = None) -> dict:
    # Find a table within a specific tab by name prefix.
    sheet = _get_sheet_meta(service, spreadsheet_id, sheet_id, metadata)
    tables = sheet.get("tables", [])
    for table in tables:
        if table["name"].startswith(table_name_prefix):
            log.info(f"Found table '{table['name']}' matching prefix '{table_name_prefix}'")
            return table
    raise RuntimeError(f"No table starting with '{table_name_prefix}' in sheet {sheet_id}")
    

# When a named table runs out of empty rows we grow it by this many rows in
# one API call. Larger N reduces round-trips and keeps the table layout from
# changing on every transaction; 10 is a comfortable buffer for a monthly tab.
_TABLE_EXTEND_ROWS = 10


def _extend_table_range(service, spreadsheet_id: str, table: dict, additional_rows: int) -> dict:
    # Grow a named table's endRowIndex downward to claim already-blank cells
    # in its own columns. The startColumnIndex/endColumnIndex are unchanged,
    # so adjacent tables in other columns (e.g., OnePay in F-G while
    # Discover lives in C-D) are physically untouched - no row shifting.
    new_end = table["range"]["endRowIndex"] + additional_rows
    request = {
        "updateTable": {
            "table": {
                "tableId": table["tableId"],
                "range": {
                    "sheetId": table["range"]["sheetId"],
                    "startRowIndex": table["range"]["startRowIndex"],
                    "endRowIndex": new_end,
                    "startColumnIndex": table["range"]["startColumnIndex"],
                    "endColumnIndex": table["range"]["endColumnIndex"],
                },
            },
            "fields": "range",
        }
    }
    _execute_with_backoff(service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [request]},
    ))
    log.info(
        f"Extended table '{table['name']}' by {additional_rows} rows "
        f"(end row {table['range']['endRowIndex']} -> {new_end})"
    )

    # Refresh the table dict so the caller's empty-row scan sees the new range.
    sheet = _get_sheet_meta(service, spreadsheet_id, table["range"]["sheetId"])
    for t in sheet.get("tables", []):
        if t["tableId"] == table["tableId"]:
            return t
    raise RuntimeError(f"Table '{table['name']}' missing from sheet after extension")


def _find_empty_data_row(service, spreadsheet_id: str, table: dict, metadata: dict = None):
    # Scan the description column inside the table for the first blank row.
    # Returns the 1-indexed row number, or None if the table is full.
    sheet_id = table["range"]["sheetId"]
    start_row = table["range"]["startRowIndex"]
    end_row = table["range"]["endRowIndex"]
    start_col = table["range"]["startColumnIndex"]

    sheet = _get_sheet_meta(service, spreadsheet_id, sheet_id, metadata)
    tab_name = sheet["properties"]["title"]

    data_start = start_row + 2
    data_end = end_row - 1

    desc_col = _col_letter(start_col)
    range_to_read = f"'{tab_name}'!{desc_col}{data_start}:{desc_col}{data_end}"

    result = _execute_with_backoff(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=range_to_read,
    ))
    values = result.get("values", [])

    for i in range(data_end - data_start + 1):
        if i >= len(values) or not values[i] or not values[i][0].strip():
            return data_start + i
    return None


def insert_transaction_into_table(service, spreadsheet_id: str, table: dict, description: str, amount: float, metadata: dict = None) -> int:
    """Write transaction to first empty row in table; returns 1-indexed row written.

    Auto-extends the table by _TABLE_EXTEND_ROWS when full, then retries the
    empty-row scan once. The retry should always succeed because the extension
    claims previously-blank cells; a second failure means something deeper is
    wrong with the sheet and we surface it as a RuntimeError.

    metadata, when supplied, is reused for the tab-name lookups so a normal
    insert costs one value read instead of three full metadata fetches. It is
    only ever read for the tab title, which never changes within a transaction,
    so it stays valid even after an auto-extension.
    """
    target_row = _find_empty_data_row(service, spreadsheet_id, table, metadata)
    if target_row is None:
        log.info(f"Table '{table['name']}' is full; auto-extending")
        table = _extend_table_range(service, spreadsheet_id, table, _TABLE_EXTEND_ROWS)
        target_row = _find_empty_data_row(service, spreadsheet_id, table, metadata)
        if target_row is None:
            raise RuntimeError(f"Table '{table['name']}' still full after extension")

    start_col = table["range"]["startColumnIndex"]
    desc_col = _col_letter(start_col)
    amount_col = _col_letter(start_col + 1)
    sheet = _get_sheet_meta(service, spreadsheet_id, table["range"]["sheetId"], metadata)
    tab_name = sheet["properties"]["title"]

    target_range = f"'{tab_name}'!{desc_col}{target_row}:{amount_col}{target_row}"
    _execute_with_backoff(service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=target_range,
        valueInputOption="USER_ENTERED",
        body={"values": [[description, amount]]},
    ))

    log.info("Transaction written successfully")
    return target_row

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    creds = get_credentials()
    
    service = build('sheets', 'v4', credentials=creds)
    spreadsheet_id = CONFIG["sheet"]["spreadsheet_id"]
    # Test with today's date
    mayo, _ = get_or_create_month_tab(service, spreadsheet_id, "2026-05-06")
    print(f"\nLooking up tables in '{mayo['title']}' (sheet_id={mayo['sheetId']}):\n")
    
    for prefix in sorted(_all_configured_prefixes()):
        try:
            table = find_table_in_tab(service, spreadsheet_id, mayo["sheetId"], prefix)
            r = table["range"]
            print(
                f"  {prefix:25s} → {table['name']:30s} "
                f"rows {r['startRowIndex']}-{r['endRowIndex']}  "
                f"cols {r['startColumnIndex']}-{r['endColumnIndex']}"
            )
        except RuntimeError as e:
            print(f"  {prefix:25s} → NOT FOUND ({e})")

    # Phase 2.3c test: insert a fake transaction into Gastos_Checkings
    print("\n--- Inserting test transaction ---")
    test_table = find_table_in_tab(service, spreadsheet_id, mayo["sheetId"], "Gastos_Checkings_")
    row = insert_transaction_into_table(
        service, spreadsheet_id, test_table,
        description="Test - delete me",
        amount=1.23,
    )
    print(f"\n Wrote test transaction to row {row}. Open Mayo and verify, then delete it.")

