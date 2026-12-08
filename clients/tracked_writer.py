"""Opt-in transaction identity for existing two-column card tables.

Row contents and identity are saved in ONE Sheets batchUpdate. A lost response
is recovered by searching metadata on the next run, not blindly appending.
Requires serialized writers. Do not edit/sort the Sheet during a sync.
"""
import hashlib
import json

from clients import sheets_writer as sheets
from clients.transaction_kind import transaction_kind


REMOVAL_PREFIX = "[Removed by bank] "
WITHDRAWAL_NOTE = "Plaid previously reported this transaction as withdrawn. Its ledger amount was kept."


class ReconciliationRequired(RuntimeError):
    pass


def identity(item_id, transaction_id):
    return "finance_tx_" + hashlib.sha256(
        (item_id + ":" + transaction_id).encode()).hexdigest()


class TrackedWriter:
    def __init__(self, service, spreadsheet_id, item_id):
        self.service = service
        self.spreadsheet_id = spreadsheet_id
        self.item_id = item_id

    def lookup(self, transaction_id):
        result = sheets._execute_with_backoff(
            self.service.spreadsheets().developerMetadata().search(
                spreadsheetId=self.spreadsheet_id,
                body={"dataFilters": [{"developerMetadataLookup": {
                    "metadataKey": identity(self.item_id, transaction_id)}}]}))
        matches = result.get("matchedDeveloperMetadata", [])
        if len(matches) > 1:
            raise ReconciliationRequired("Duplicate transaction metadata")
        return matches[0]["developerMetadata"] if matches else None

    def _commit(self, requests):
        # NEVER use the generic HTTP retry helper here: a successful commit
        # whose response was lost must be looked up again on the next run.
        self.service.spreadsheets().batchUpdate(
            spreadsheetId=self.spreadsheet_id,
            body={"requests": requests}).execute()

    def _cells(self, sheet_id, row, col, description, amount):
        return {"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": row, "columnIndex": col},
            "rows": [{"values": [
                {"userEnteredValue": {"stringValue": description}},
                {"userEnteredValue": {"numberValue": amount}}]}],
            "fields": "userEnteredValue"}}

    def _read(self, metadata, state):
        location = metadata["location"]["dimensionRange"]
        response = sheets._execute_with_backoff(
            self.service.spreadsheets().values().batchGetByDataFilter(
                spreadsheetId=self.spreadsheet_id, body={
                    "dataFilters": [{"gridRange": {
                        "sheetId": location["sheetId"],
                        "startRowIndex": location["startIndex"],
                        "endRowIndex": location["startIndex"] + 1,
                        "startColumnIndex": state["column"],
                        "endColumnIndex": state["column"] + 2}}],
                    "valueRenderOption": "UNFORMATTED_VALUE"}))
        rows = response["valueRanges"][0]["valueRange"].get("values", [])
        values = rows[0] if rows else []
        return (values + ["", ""])[:2]

    def _metadata_update(self, metadata, state):
        return {"updateDeveloperMetadata": {
            "dataFilters": [{"developerMetadataLookup": {
                "metadataId": metadata["metadataId"]}}],
            "developerMetadata": {"metadataValue": json.dumps(state)},
            "fields": "metadataValue"}}

    def upsert(self, tx, table, description, amount, prefix):
        metadata = self.lookup(tx.transaction_id)
        kind = transaction_kind(tx)
        if metadata:
            state = json.loads(metadata["metadataValue"])
            if state["date"] != str(tx.date) or state["prefix"] != prefix:
                raise ReconciliationRequired("Transaction changed date or table")
            if state.get("removed"):
                current = self._read(metadata, state)
                if current[1] != 0:
                    raise ReconciliationRequired("Reinstated transaction conflicts with edited amount")
                loc = metadata["location"]["dimensionRange"]
                final_description = str(current[0]).removeprefix(REMOVAL_PREFIX)
                if current[0] != REMOVAL_PREFIX + state["written_description"]:
                    state["description_locked"] = True
                state.update(removed=False, source_amount=tx.amount, source_name=tx.name,
                             written_amount=amount, written_description=final_description, kind=kind)
                self._commit([
                    self._cells(loc["sheetId"], loc["startIndex"], state["column"], final_description, amount),
                    self._metadata_update(metadata, state)])
                return True
            # Replayed additions never overwrite the user's Sheet edits.
            if state["source_amount"] == tx.amount and state["source_name"] == tx.name:
                if state.get("kind", "unclassified") != kind:
                    state["kind"] = kind
                    self._commit([self._metadata_update(metadata, state)])
                return False
            current = self._read(metadata, state)
            if current[1] != state["written_amount"]:
                raise ReconciliationRequired("Bank update conflicts with edited amount")
            # Description edits survive subsequent bank updates.
            if current[0] != state["written_description"]:
                state["description_locked"] = True
            final_description = str(current[0]) if state.get("description_locked") else description
            loc = metadata["location"]["dimensionRange"]
            state.update(source_amount=tx.amount, source_name=tx.name,
                         written_amount=amount, written_description=final_description, kind=kind)
            self._commit([
                self._cells(loc["sheetId"], loc["startIndex"], state["column"], final_description, amount),
                self._metadata_update(metadata, state)])
            return True

        row = sheets._find_empty_data_row(self.service, self.spreadsheet_id, table)
        if row is None:
            from clients.table_capacity import expand
            table = expand(self.service, self.spreadsheet_id, table, sheets._execute_with_backoff)
            row = sheets._find_empty_data_row(self.service, self.spreadsheet_id, table)
        if row is None:
            raise ReconciliationRequired("No empty transaction row after expansion")
        col = table["range"]["startColumnIndex"]
        location = {"dimensionRange": {
            "sheetId": table["range"]["sheetId"], "dimension": "ROWS",
            "startIndex": row - 1, "endIndex": row}}
        occupied = self._read({"location": location}, {"column": col})
        if occupied != ["", ""]:
            raise ReconciliationRequired("Candidate row contains user data")
        prior_records = sheets._execute_with_backoff(
            self.service.spreadsheets().developerMetadata().search(
                spreadsheetId=self.spreadsheet_id, body={"dataFilters": [{
                    "developerMetadataLookup": {"metadataLocation": location,
                                                "locationMatchingStrategy": "EXACT_LOCATION"}}]}))
        for match in prior_records.get("matchedDeveloperMetadata", []):
            record = match["developerMetadata"]
            if record.get("metadataKey", "").startswith("finance_tx_"):
                if json.loads(record["metadataValue"])["column"] == col:
                    raise ReconciliationRequired("Empty row still belongs to a tracked transaction")
        state = {"column": col, "date": str(tx.date), "prefix": prefix, "kind": kind,
                 "source_amount": tx.amount, "source_name": tx.name,
                 "written_amount": amount, "written_description": description}
        record = {"metadataKey": identity(self.item_id, tx.transaction_id),
                  "metadataValue": json.dumps(state), "visibility": "DOCUMENT",
                  "location": location}
        self._commit([self._cells(table["range"]["sheetId"], row - 1, col, description, amount),
                      {"createDeveloperMetadata": {"developerMetadata": record}}])
        return True

    def remove(self, transaction_id):
        metadata = self.lookup(transaction_id)
        if not metadata:
            return  # Historical untracked rows are never guessed or deleted.
        state = json.loads(metadata["metadataValue"])
        if state.get("removed") or state.get("withdrawal_noted"):
            return
        loc = metadata["location"]["dimensionRange"]
        cell = {"sheetId": loc["sheetId"], "startRowIndex": loc["startIndex"],
                "endRowIndex": loc["endIndex"], "startColumnIndex": state["column"],
                "endColumnIndex": state["column"] + 1}
        result = sheets._execute_with_backoff(self.service.spreadsheets().getByDataFilter(
            spreadsheetId=self.spreadsheet_id,
            body={"dataFilters": [{"gridRange": cell}], "includeGridData": True},
            fields="sheets(data(rowData(values(note))))"))
        blocks = result["sheets"][0].get("data", [])
        rows = blocks[0].get("rowData", []) if blocks else []
        values = rows[0].get("values", []) if rows else []
        note = values[0].get("note", "") if values else ""
        note = note + "\n\n" + WITHDRAWAL_NOTE if note else WITHDRAWAL_NOTE
        state["withdrawal_noted"] = True
        # This historical flag keeps the row active even if the same ID returns.
        self._commit([{"repeatCell": {"range": cell, "cell": {"note": note}, "fields": "note"}},
                      self._metadata_update(metadata, state)])
