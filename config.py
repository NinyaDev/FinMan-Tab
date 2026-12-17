"""
Loads config.yaml at startup and exposes it as a dict.
"""

import logging
from pathlib import Path
import yaml
CONFIG_FILE = Path("config.yaml")
log = logging.getLogger(__name__)

def _load_config():
    if not CONFIG_FILE.exists():
        log.error(f"{CONFIG_FILE} not found.")
        raise SystemExit(1)
    with CONFIG_FILE.open() as f:
        return yaml.safe_load(f)
CONFIG = _load_config()


def annual_workbooks(sheet):
    """An explicit map prevents an unconfigured year landing in another ledger."""
    if "workbooks_by_year" not in sheet:
        return {}
    entries = sheet["workbooks_by_year"]
    if not isinstance(entries, dict) or not entries:
        raise ValueError("Expected a nonempty workbooks_by_year mapping")
    books = {}
    for key, book in entries.items():
        year = str(key)
        if len(year) != 4 or not year.isascii() or not year.isdigit():
            raise ValueError("Workbook years must be four digits")
        if not isinstance(book, str) or not book.strip():
            raise ValueError("Missing annual spreadsheet ID")
        if int(year) in books or book in books.values():
            raise ValueError("Each year requires a distinct spreadsheet ID")
        books[int(year)] = book
    return books


def workbook_for_date(sheet, date):
    books = annual_workbooks(sheet)
    if not books:
        return sheet["spreadsheet_id"]
    year = int(str(date)[:4])
    if year not in books:
        raise ValueError(f"No finance workbook configured for {year}")
    return books[year]
