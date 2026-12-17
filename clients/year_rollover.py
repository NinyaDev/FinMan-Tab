"""January openings between separately configured annual workbooks."""
import json
import logging
import secrets

from config import CONFIG
from clients import sheets_writer as sheets

log = logging.getLogger(__name__)
MARKER = "finance_january_opening"


def _read_ranges(service, book, ranges, render):
    response = sheets._execute_with_backoff(service.spreadsheets().values().batchGet(
        spreadsheetId=book, ranges=ranges, valueRenderOption=render))
    results = [item.get("values", []) for item in response["valueRanges"]]
    if len(results) != len(ranges):
        raise RuntimeError("Incomplete rollover range read")
    return results


def _table(tab, prefix):
    matches = [t for t in tab.get("tables", []) if t["name"].startswith(prefix)]
    if len(matches) != 1:
        raise ValueError("Expected exactly one table per rollover prefix")
    return matches[0]["range"]


def _closing_balances(service, book, month, specs):
    metadata = sheets._execute_with_backoff(service.spreadsheets().get(
        spreadsheetId=book, fields="sheets(properties(title),tables(name,range))"))
    prior = next((s for s in metadata["sheets"] if s["properties"]["title"] == month), None)
    if prior is None:
        raise ValueError("December tab missing in prior workbook")
    ranges = []
    for spec in specs:
        cell = spec.get("cell")
        if not cell:
            table = _table(prior, spec["prefix"])
            col = sheets._col_letter(table.get("startColumnIndex", 0) + 1)
            cell = f"{col}{table['endRowIndex']}"
        ranges.append(f"'{month}'!{cell}")
    totals = {}
    for spec, values in zip(specs, _read_ranges(service, book, ranges, "UNFORMATTED_VALUE")):
        amount = values[0][0] if values and values[0] else None
        if type(amount) not in (float, int):
            raise ValueError("December opening source must contain a number")
        totals[spec["prefix"]] = round(amount, 2)
    if len(totals) != len(specs):
        raise ValueError("Duplicate rollover prefix")
    return totals


def create_january(service, book, prior_book, date, template, metadata):
    """Duplicate the template, write openings and record their baseline atomically."""
    month = sheets._month_name_for_date(date)
    december = sheets._prev_month_name(date)
    specs = CONFIG.get("balance_carryover") or []
    totals = _closing_balances(service, prior_book, december, specs) if specs else {}
    used = {s["properties"]["sheetId"] for s in metadata["sheets"]}
    new_id = secrets.randbelow(2**30)
    while new_id in used:
        new_id = secrets.randbelow(2**30)
    requests = [{"duplicateSheet": {"sourceSheetId": template["properties"]["sheetId"],
                                    "newSheetId": new_id, "newSheetName": month,
                                    "insertSheetIndex": len(used)}},
                {"updateSheetProperties": {"properties": {"sheetId": new_id, "hidden": False},
                                            "fields": "hidden"}}]
    ranges = []
    for spec in specs:
        prefix = spec["prefix"]
        table = _table(template, prefix)
        row = table.get("startRowIndex", 0) + 1
        col = table.get("startColumnIndex", 0)
        if row >= table["endRowIndex"] - 1 or col + 2 > table["endColumnIndex"]:
            raise ValueError("Opening row outside the template table")
        first, last = sheets._col_letter(col), sheets._col_letter(col + 1)
        title = template["properties"]["title"].replace("'", "''")
        ranges.append(f"'{title}'!{first}{row + 1}:{last}{row + 1}")
        description = spec["description"].format(prev_month=december)
        requests.append({"updateCells": {
            "start": {"sheetId": new_id, "rowIndex": row, "columnIndex": col},
            "rows": [{"values": [{"userEnteredValue": {"stringValue": description}},
                                  {"userEnteredValue": {"numberValue": totals[prefix]}}]}],
            "fields": "userEnteredValue"}})
    if ranges and any(_read_ranges(service, book, ranges, "FORMULA")):
        raise ValueError("An opening row in Template is already occupied")
    requests.append({"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": MARKER, "metadataValue": json.dumps(totals),
        "visibility": "DOCUMENT", "location": {"sheetId": new_id}}}})
    # A lost response is recovered by reading the existing tab on the next run.
    service.spreadsheets().batchUpdate(spreadsheetId=book, body={"requests": requests}).execute()


def opening_snapshot(tab):
    records = [m for m in tab.get("developerMetadata", []) if m["metadataKey"] == MARKER]
    if len(records) != 1:
        raise ValueError("January tab requires verification of opening balances")
    return json.loads(records[0]["metadataValue"])


def check_openings(service, books, year):
    """Compare one January's original openings to the prior December."""
    specs = CONFIG.get("balance_carryover") or []
    if not specs or year not in books or year - 1 not in books:
        return
    january = f"{year}-01-01"
    title = sheets._month_name_for_date(january)
    meta = sheets._execute_with_backoff(service.spreadsheets().get(
        spreadsheetId=books[year], fields="sheets(properties(title),developerMetadata)"))
    tab = next((s for s in meta["sheets"] if s["properties"]["title"] == title), None)
    if tab is None:
        return
    initial = opening_snapshot(tab)
    totals = _closing_balances(service, books[year - 1], sheets._prev_month_name(january), specs)
    for prefix, amount in totals.items():
        if initial.get(prefix) != amount:
            log.warning("Review %s January opening for %s: December closing balance changed",
                        year, prefix)
