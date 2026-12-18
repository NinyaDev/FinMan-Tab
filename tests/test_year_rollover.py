import copy
from contextlib import ExitStack
from datetime import date
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pipeline
from clients import insights, sheets_writer, year_rollover
from config import CONFIG, workbook_for_date
from tests.test_tracked_sync import Request


BOOKS = {2026: "old", 2027: "new"}
SPECS = [{"prefix": "Checking_", "cell": "J21", "description": "Checking"},
         {"prefix": "Card_", "description": "{prev_month} Expenses"}]


def tab(title, sheet_id):
    tables = []
    for col, prefix in enumerate(("Checking_", "Card_")):
        tables.append({"name": prefix + title, "tableId": prefix + title,
                       "range": {"sheetId": sheet_id, "startColumnIndex": col * 2,
                                 "endColumnIndex": col * 2 + 2, "startRowIndex": 3,
                                 "endRowIndex": 12}})
    return {"properties": {"title": title, "sheetId": sheet_id}, "tables": tables}


class Workbooks:
    def __init__(self):
        self.tabs = {"old": [tab("Diciembre", 1)], "new": [tab("Template", 1)]}
        self.cells = {"old": {"'Diciembre'!J21": [[0]], "'Diciembre'!D12": [[12.34]]},
                      "new": {}}
        self.opening_rows = []
        self.lose_response = False

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, **kwargs):
        return Request(lambda: {"sheets": copy.deepcopy(self.tabs[spreadsheetId])})

    def batchGet(self, spreadsheetId, ranges, **kwargs):
        return Request(lambda: {"valueRanges": [{"values": self.cells[spreadsheetId].get(r, [])}
                                                 for r in ranges]})

    def batchUpdate(self, spreadsheetId, body):
        def commit():
            assert spreadsheetId == "new"
            for op in body["requests"]:
                if "duplicateSheet" in op:
                    dup = op["duplicateSheet"]
                    new_tab = copy.deepcopy(self.tabs["new"][0])
                    new_tab["properties"].update(title=dup["newSheetName"], sheetId=dup["newSheetId"])
                    for t in new_tab["tables"]:
                        t["tableId"] += "_copy"
                        t["range"]["sheetId"] = dup["newSheetId"]
                    self.tabs["new"].append(new_tab)
                elif "createDeveloperMetadata" in op:
                    self.tabs["new"][-1]["developerMetadata"] = [
                        op["createDeveloperMetadata"]["developerMetadata"]]
                elif "updateCells" in op:
                    self.opening_rows.append(op["updateCells"]["rows"][0]["values"])
                elif "updateTable" in op:
                    change = op["updateTable"]["table"]
                    for t in self.tabs["new"][-1]["tables"]:
                        if t["tableId"] == change["tableId"]:
                            t.update(change)
            if self.lose_response:
                self.lose_response = False
                raise TimeoutError
            return {}
        return Request(commit)


class RolloverTests(unittest.TestCase):
    def setUp(self):
        self.sheet = Workbooks()
        self.config = {"sheet": {"spreadsheet_id": "old", "workbooks_by_year": BOOKS,
                                 "template_tab": "Template"},
                       "tab_strategy": {"naming": "spanish"}, "balance_carryover": SPECS,
                       "pipeline": {"track_transaction_ids": True},
                       "account_routing": {"a": {"bank": "bank", "income_table_prefix": "Card_",
                                                 "outflow_table_prefix": "Checking_"}}}
        self.enterContext(patch.dict(CONFIG, self.config, clear=True))

    def january(self):
        return sheets_writer.get_or_create_month_tab(self.sheet, "new", "2027-01-01")

    def test_lost_response_retry_and_late_december_balance(self):
        self.sheet.lose_response = True
        with self.assertRaises(TimeoutError):
            self.january()
        props, _ = self.january()
        self.assertEqual(props["title"], "Enero")
        self.january()
        self.assertEqual(len(self.sheet.tabs["new"]), 2)
        self.assertEqual([r[1]["userEnteredValue"]["numberValue"] for r in self.sheet.opening_rows],
                         [0, 12.34])
        self.assertEqual([t["name"] for t in self.sheet.tabs["new"][1]["tables"]],
                         ["Checking_Enero", "Card_Enero"])
        self.sheet.cells["old"]["'Diciembre'!D12"] = [[10]]
        with self.assertLogs(year_rollover.log, "WARNING") as logs:
            year_rollover.check_openings(self.sheet, BOOKS, 2027)
        self.assertIn("Card_", logs.output[0])
        self.assertEqual(len(self.sheet.opening_rows), 2)

    def test_blank_source_or_occupied_template_preserves_workbook(self):
        self.sheet.cells["new"]["'Template'!A5:B5"] = [["", "=0"]]
        with self.assertRaisesRegex(ValueError, "occupied"):
            self.january()
        self.sheet.cells["new"].clear()
        self.sheet.cells["old"].clear()
        with self.assertRaisesRegex(ValueError, "number"):
            self.january()
        self.assertEqual(len(self.sheet.tabs["new"]), 1)

    def test_unknown_year_and_unmarked_january(self):
        with self.assertRaisesRegex(ValueError, "2028"):
            workbook_for_date(CONFIG["sheet"], "2028-01-01")
        with self.assertRaisesRegex(ValueError, "prior year"):
            sheets_writer.get_or_create_month_tab(self.sheet, "old", "2026-01-01")
        self.sheet.tabs["new"].append(tab("Enero", 2))
        with self.assertRaisesRegex(ValueError, "verification"):
            self.january()

    def test_january_summary_reads_december_file(self):
        with patch.object(insights, "_load_summary_state", return_value={}), \
                patch.object(insights, "build", return_value=self.sheet), \
                patch.object(insights, "_gather_month_transactions", side_effect=StopIteration) as gather:
            with self.assertRaises(StopIteration):
                insights.maybe_send_monthly_summary(None, today=date(2027, 1, 4))
            gather.assert_called_once_with(self.sheet, "old", "2026-12-01")

    def test_opening_checks_follow_calendar_and_posting_date(self):
        for run_date, posted, expected_years in [
            ("2026-12-31", "2026-12-30", []),
            ("2027-01-01", None, [2027]),
            ("2027-01-15", "2026-12-31", [2027]),
            ("2027-07-01", "2027-07-01", []),
            ("2027-07-01", "2026-12-31", [2027]),
        ]:
            with self.subTest(run=run_date, posted=posted), ExitStack() as stack:
                writer = Mock()
                writer.lookup.return_value = None
                # A replay must retry the balance check even when the row already exists.
                writer.upsert.return_value = False
                entries = [] if posted is None else [SimpleNamespace(transaction_id="late",
                    date=posted, pending=False, name="Synthetic", account_id="a", amount=10)]
                clock = Mock(wraps=date)
                clock.today.return_value = date.fromisoformat(run_date)
                check = Mock()
                tokens = {"bank": {"access_token": "fake", "cursor": "before", "item_id": "item"}}
                for name, value in {
                    "build": Mock(return_value=self.sheet), "get_client": Mock(),
                    "get_credentials": Mock(), "fetch_changes": Mock(return_value=(entries, [], [], "after")),
                    "load_tokens": Mock(return_value=tokens), "save_tokens": Mock(),
                    "TrackedWriter": Mock(return_value=writer),
                    "get_or_create_month_tab": Mock(return_value=({"sheetId": 1}, {})),
                    "clean_description": Mock(return_value="clean"), "find_table_in_tab": Mock(),
                    "date": clock, "check_openings": check, "GEMINI_PACING": 0,
                }.items():
                    stack.enter_context(patch.object(pipeline, name, value))
                pipeline.main(send_summary=False)
                self.assertEqual([c.args[2] for c in check.call_args_list], expected_years)
                self.assertEqual(tokens["bank"]["cursor"], "after")

    def test_mixed_batch_routes_additions_corrections_and_undated_withdrawal(self):
        def tx(key, day):
            return SimpleNamespace(transaction_id=key, date=day, pending=False, name="Synthetic",
                                   pending_transaction_id=None, account_id="a", amount=10)
        dec, jan = tx("late", "2026-12-31"), tx("new", "2027-01-01")
        corrected = tx("edited", "2026-12-30")
        writers = {book: Mock() for book in BOOKS.values()}
        writers["old"].lookup.side_effect = lambda key: key in ("edited", "withdrawn")
        writers["new"].lookup.return_value = None
        tokens = {"bank": {"access_token": "fake", "cursor": "before", "item_id": "item"}}
        with ExitStack() as stack:
            for name, value in {
                "build": Mock(return_value=self.sheet), "get_client": Mock(), "get_credentials": Mock(),
                "fetch_changes": Mock(return_value=([jan, dec], [corrected], [SimpleNamespace(transaction_id="withdrawn")], "after")),
                "load_tokens": Mock(return_value=tokens), "save_tokens": Mock(),
                "TrackedWriter": lambda service, book, item: writers[book],
                "get_or_create_month_tab": Mock(return_value=({"sheetId": 1}, {})),
                "clean_description": Mock(return_value="clean"), "find_table_in_tab": Mock(),
                "GEMINI_PACING": 0,
            }.items():
                stack.enter_context(patch.object(pipeline, name, value))
            for writer in writers.values():
                writer.upsert.return_value = True
            pipeline.main(send_summary=False)
            self.assertEqual([c.args[0] for c in writers["old"].upsert.call_args_list], [corrected, dec])
            self.assertIs(writers["new"].upsert.call_args.args[0], jan)
            writers["old"].remove.assert_called_once_with("withdrawn")
            self.assertEqual(tokens["bank"]["cursor"], "after")
