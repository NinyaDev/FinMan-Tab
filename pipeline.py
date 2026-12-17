"""
    Pipeline file that acts as orchestrator connecting the LLM layer and Plaid's data retrieval.
    For each bank: 1) Fetch new transactions. 2) Run each through Gemini. 3) Print structured output to terminal.    
"""

import logging
import time
from datetime import date
from googleapiclient.discovery import build
from plaid import PlaidError
from plaid.core.api_error import ApiError

from config import CONFIG, annual_workbooks, workbook_for_date
from clients.plaid_client import get_client, load_tokens, save_tokens
from clients.gemini_client import clean_description
from clients.google_auth import get_credentials
from clients.insights import maybe_send_monthly_summary
from clients.year_rollover import check_openings
from clients.sync_changes import fetch_changes, apply_changes
from clients.tracked_writer import TrackedWriter, ReconciliationRequired
from clients.sheets_writer import (
    get_or_create_month_tab,
    find_table_in_tab,
    insert_transaction_into_table,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

log = logging.getLogger(__name__)

# Transactions to display for now
MAX_TX_PER_BANK = CONFIG["pipeline"].get("max_tx_per_bank")
START_DATE = CONFIG["pipeline"].get("start_date")
GEMINI_PACING = CONFIG["pipeline"].get("pacing_second", 0.5)  # seconds between Gemini calls to avoid rate limits

# Plaid error codes that mean "this Item needs the user to re-authenticate via
# Plaid Link." When we see one, the access_token is no longer usable until the
# user runs setup/link_banks.py and updates PLAID_ACCESS_TOKENS_JSON. Other
# Plaid errors fall through to the generic exception handler.
PLAID_RELINK_CODES = {
    "ITEM_LOGIN_REQUIRED",
    "INVALID_CREDENTIALS",
    "INVALID_MFA",
    "ITEM_LOCKED",
}

def fetch_recent_transactions(client, access_token, cursor=""):
    added, _, _, next_cursor = fetch_changes(client, access_token, cursor)
    return added, next_cursor

def route_transaction(tx, account_routing):
    # Look up routing config for a transaction
    account_id = tx.account_id
    if account_id not in account_routing:
        return None
    
    routing = account_routing[account_id]
    income_prefix = routing["income_table_prefix"]
    outflow_prefix = routing["outflow_table_prefix"]
    
    # Plaid convention: positive amount is outflow and negative is income
    if tx.amount > 0:
        table_prefix = outflow_prefix
        direction = "outflow"
    else: 
        table_prefix = income_prefix
        direction = "income"
        
    # Single table mode
    if income_prefix == outflow_prefix:
        amount = tx.amount
    else:
        amount = abs(tx.amount)
    
    return routing["bank"], table_prefix, direction, amount

def main(only_banks=None, send_summary=True):
    plaid_client = get_client(env="production")
    creds = get_credentials()
    sheets_service = build("sheets", "v4", credentials=creds)
    
    sheet_config = CONFIG["sheet"]
    books = annual_workbooks(sheet_config)
    account_routing = CONFIG["account_routing"]
    tokens = load_tokens()
    if only_banks and not set(only_banks).issubset(tokens):
        raise ValueError("Requested bank is not configured")
    
    if not tokens:
        log.error("No access tokens found. Please run setup/link_banks.py first.")
        raise SystemExit(1)
    
    log.info(f"Pipeline starting - banks: {list(tokens.keys())}")
    print()
    
    total_processed = 0
    total_skipped = 0
    # Track per-bank failures so we can exit non-zero at the end of the run.
    # GitHub Actions only sends a failure email when the workflow exits non-zero,
    # so silent per-bank errors would otherwise leave the run green and unnoticed.
    bank_errors = []
    today = date.today()

    for nickname, token_data in tokens.items():
        if only_banks and nickname not in only_banks:
            continue
        access_token = token_data["access_token"]
        prior_cursor = token_data.get("cursor", "")
        log.info(f"Syncing {nickname} (cursor={'<empty, first run>' if not prior_cursor else 'set'})...")
        
        late_openings = set()

        def note_posted_date(tx_date):
            if books:
                posted = date.fromisoformat(str(tx_date))
                if posted.month == 12 and posted.year < today.year:
                    opening_year = posted.year + 1
                    if (today.year, today.month) != (opening_year, 1):
                        late_openings.add(opening_year)

        try:
            tracked = (CONFIG["pipeline"].get("track_transaction_ids", False)
                       or nickname in CONFIG["pipeline"].get("tracked_banks", []))
            bank_start = CONFIG["pipeline"].get("bank_start_dates", {}).get(nickname)
            if tracked:
                if not token_data.get("item_id"):
                    raise ValueError("Tracked sync requires the stable Plaid Item ID")
                workbook_ids = books.values() if books else [sheet_config["spreadsheet_id"]]
                writers = {book: TrackedWriter(sheets_service, book, token_data["item_id"])
                           for book in workbook_ids}

                def locate(transaction_id):
                    matches = [book for book, w in writers.items() if w.lookup(transaction_id)]
                    if len(matches) > 1:
                        raise ReconciliationRequired("Transaction tracked in multiple workbooks")
                    return matches[0] if matches else None

                def remove(transaction_id):
                    if len(writers) == 1:
                        next(iter(writers.values())).remove(transaction_id)
                    else:
                        book = locate(transaction_id)
                        if book:
                            writers[book].remove(transaction_id)

                added, modified, removed, new_cursor = fetch_changes(plaid_client, access_token, prior_cursor)
                modified_only = {tx.transaction_id for tx in modified} - {tx.transaction_id for tx in added}

                def write_tracked(tx):
                    nonlocal total_processed, total_skipped
                    cutoff = bank_start or (START_DATE if not prior_cursor else None)
                    if cutoff and str(tx.date) < str(cutoff):
                        total_skipped += 1
                        return
                    route = route_transaction(tx, account_routing)
                    if route is None:
                        total_skipped += 1
                        return
                    spreadsheet_id = workbook_for_date(sheet_config, tx.date)
                    writer = writers[spreadsheet_id]
                    if books or tx.transaction_id in modified_only:
                        owner = locate(tx.transaction_id)
                        if owner and owner != spreadsheet_id:
                            raise ReconciliationRequired("Transaction changed year")
                        if not owner and tx.transaction_id in modified_only:
                            raise ReconciliationRequired("Modified transaction predates row tracking")
                    bank, prefix, direction, amount = route
                    description = clean_description(tx.name, tx.amount, nickname, str(tx.date))
                    time.sleep(GEMINI_PACING)
                    tab, metadata = get_or_create_month_tab(sheets_service, spreadsheet_id, str(tx.date))
                    table = find_table_in_tab(sheets_service, spreadsheet_id, tab["sheetId"], prefix, metadata)
                    total_processed += int(writer.upsert(tx, table, description, amount, prefix))
                    # Include a replay after a lost write response or a failed balance read.
                    note_posted_date(tx.date)

                apply_changes(added, modified, removed, write_tracked, remove)
                for year in sorted(late_openings):
                    check_openings(sheets_service, books, year)
                tokens[nickname]["cursor"] = new_cursor
                save_tokens(tokens)
                continue

            transactions, new_cursor = fetch_recent_transactions(plaid_client, access_token, prior_cursor)
            # Checking if there's no cursor and there is a START DATE (ONETIME)
            if not prior_cursor and START_DATE:
                before = len(transactions)
                transactions = [t for t in transactions if str(t.date) >= START_DATE]
                log.info(f"First-sync filter: kept {len(transactions)}/{before} tx >= {START_DATE}")
            
            # First within this batch
            transactions.sort(key=lambda t: t.date)
            log.info(f"Fetched {len(transactions)} new transactions showing for {nickname}")
            
            tx_slice = transactions
            
            for tx in tx_slice:
                # 1. Routing
                routing = route_transaction(tx, account_routing)
                if routing is None:
                    log.info("Skipping unmapped account")
                    total_skipped +=1
                    continue
                bank, table_prefix, direction, amount = routing
                
                #2. Description with Gemini
                tx_date = str(tx.date)
                spreadsheet_id = workbook_for_date(sheet_config, tx_date)
                cleaned = clean_description(merchant = tx.name, amount = tx.amount, account = nickname, date = tx_date)
                time.sleep(GEMINI_PACING)
                
                #3. Get/create month tab - uses tx.date, not today's date.
                # Reuse the metadata it returns for the table lookup and insert so
                # each transaction costs one value read instead of re-fetching the
                # whole spreadsheet 3+ times (the Sheets read-quota fix).
                tab, sheet_metadata = get_or_create_month_tab(sheets_service, spreadsheet_id, tx_date)

                # 4. Find the right table
                table = find_table_in_tab(sheets_service, spreadsheet_id, tab["sheetId"], table_prefix, metadata=sheet_metadata)

                # 5. Write to table
                row = insert_transaction_into_table(sheets_service, spreadsheet_id, table, description = cleaned, amount = amount, metadata=sheet_metadata)
                
                note_posted_date(tx_date)
                log.info("Transaction written successfully")
                total_processed +=1
        
            # Save cursor only after the bank's full tx loops succeeds.
            # If anything raises, keep old cursor.
            tokens[nickname]["cursor"] = new_cursor
            save_tokens(tokens)
            log.info(f"Saved cursor for {nickname}")
            for year in sorted(late_openings):
                check_openings(sheets_service, books, year)
            
        except ApiError as e:
            code = e.body.error_code if isinstance(e.body, PlaidError) and e.body.error_code else "UNKNOWN"
            if code in PLAID_RELINK_CODES:
                log.error(
                    "Bank %s needs re-link (Plaid error_code=%s). The "
                    "access_token is no longer usable. To recover: locally run "
                    "`python setup/link_banks.py` to re-authenticate this "
                    "Item, then paste the updated access_tokens.json contents "
                    "into the PLAID_ACCESS_TOKENS_JSON GitHub secret. Other "
                    "banks in this run were unaffected.",
                    nickname, code
                )
            else:
                log.error("Plaid API error for %s (error_code=%s)", nickname, code)
            bank_errors.append((nickname, f"Plaid {code}"))
        except ReconciliationRequired as e:
            # These application-defined reasons contain no transaction values,
            # identifiers, credentials, or upstream exception payloads.
            log.error("Bank reconciliation required: %s", e)
            bank_errors.append((nickname, type(e).__name__))
        except Exception as e:
            log.error("Bank sync failed (%s)", type(e).__name__)
            bank_errors.append((nickname, type(e).__name__))
        print()
        
    log.info(f"Pipeline done. wrote: {total_processed} tx."
             f" skipped {total_skipped} across {len(tokens)} banks.")

    if books and today.month == 1:
        check_openings(sheets_service, books, today.year)

    # Monthly summary attempt - non-critical; failures must not crash the pipeline.
    # The orchestrator self-recovers by retrying on the next daily run.
    try:
        if send_summary:
            maybe_send_monthly_summary(creds)
    except Exception as e:
        log.error("Monthly summary failed (%s); will retry next run", type(e).__name__)

    # Exit non-zero if any bank had an error so the GitHub Actions run goes red
    # and the failure email actually fires. Successful banks have already
    # written their data and saved their cursors by this point.
    if bank_errors:
        summary = ", ".join(f"{nick} ({reason})" for nick, reason in bank_errors)
        log.error(
            "%d bank(s) had errors this run: %s. Exiting non-zero to trigger "
            "GitHub Actions failure notification.",
            len(bank_errors), summary
        )
        raise SystemExit(1)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--bank', action='append', help='Sync only this bank; preserve all other cursors')
    parser.add_argument('--skip-summary', action='store_true', help='Do not send a monthly summary')
    args = parser.parse_args()
    try:
        main(only_banks=args.bank, send_summary=not args.skip_summary)
    except Exception as exc:
        log.error("Pipeline failed (%s). Inspect credentials and configuration privately.", type(exc).__name__)
        raise SystemExit(1) from None
