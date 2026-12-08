import copy
import json
import unittest
from types import SimpleNamespace as Tx
from unittest.mock import patch

from clients.sync_changes import apply_changes, fetch_changes
from clients.tracked_writer import TrackedWriter, ReconciliationRequired, WITHDRAWAL_NOTE


class Request:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class FakeSheet:
    def __init__(self):
        self.records = []
        self.cells = {}
        self.notes = {}
        self.lose_response = False
        self.fail_before = False
        self.writes = 0

    def spreadsheets(self):
        return self

    def developerMetadata(self):
        return self

    def values(self):
        return self

    def search(self, **kwargs):
        lookup = kwargs['body']['dataFilters'][0]['developerMetadataLookup']
        return Request(lambda: {'matchedDeveloperMetadata': [
            {'developerMetadata': copy.deepcopy(m)} for m in self.records
            if (m['metadataKey'] == lookup['metadataKey'] if 'metadataKey' in lookup
                else m['location'] == lookup['metadataLocation'])]})

    def batchGetByDataFilter(self, **kwargs):
        grid = kwargs['body']['dataFilters'][0]['gridRange']
        return Request(lambda: {'valueRanges': [{'valueRange': {'values': [self.cells.get(
            (grid['sheetId'], grid['startRowIndex'], grid['startColumnIndex']), [])]}}]})

    def getByDataFilter(self, **kwargs):
        grid = kwargs['body']['dataFilters'][0]['gridRange']
        key = (grid['sheetId'], grid['startRowIndex'], grid['startColumnIndex'])
        cell = {'note': self.notes[key]} if key in self.notes else {}
        return Request(lambda: {'sheets': [{'data': [{'rowData': [{'values': [cell]}]}]}]})

    def batchUpdate(self, **kwargs):
        def commit():
            if self.fail_before:
                raise TimeoutError('request not delivered')
            for request in kwargs['body']['requests']:
                if 'updateCells' in request:
                    update = request['updateCells']
                    start = update['start']
                    self.cells[(start['sheetId'], start['rowIndex'], start['columnIndex'])] = [
                        next(iter(cell['userEnteredValue'].values())) for cell in update['rows'][0]['values']]
                elif 'repeatCell' in request:
                    update = request['repeatCell']
                    grid = update['range']
                    assert update['fields'] == 'note'
                    assert grid['endRowIndex'] == grid['startRowIndex'] + 1
                    assert grid['endColumnIndex'] == grid['startColumnIndex'] + 1
                    self.notes[(grid['sheetId'], grid['startRowIndex'], grid['startColumnIndex'])] = update['cell']['note']
                elif 'createDeveloperMetadata' in request:
                    metadata = copy.deepcopy(request['createDeveloperMetadata']['developerMetadata'])
                    metadata['metadataId'] = len(self.records) + 1
                    self.records.append(metadata)
                else:
                    update = request['updateDeveloperMetadata']
                    record_id = update['dataFilters'][0]['developerMetadataLookup']['metadataId']
                    self.records[record_id - 1]['metadataValue'] = update['developerMetadata']['metadataValue']
            self.writes += 1
            if self.lose_response:
                self.lose_response = False
                raise TimeoutError('response lost after commit')
            return {}
        return Request(commit)


class TrackedTests(unittest.TestCase):
    def test_migrated_description_survives_bank_updates(self):
        self.write()
        record = self.sheet.records[0]
        state = json.loads(record['metadataValue'])
        state['description_locked'] = True
        record['metadataValue'] = json.dumps(state)
        previous = self.sheet.cells[(7, 2, 2)][0]
        self.tx.amount = 20
        self.writer.upsert(self.tx, self.table, 'New bank wording', 20, 'Card_')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], [previous, 20])

    def test_full_table_stops_without_moving_or_overwriting_footer(self):
        with patch('clients.tracked_writer.sheets._find_empty_data_row', return_value=None):
            with patch('clients.table_capacity.expand', side_effect=ValueError('Occupied space')):
                with self.assertRaises(ValueError):
                    self.writer.upsert(self.tx, self.table, 'Coffee', 12.5, 'Card_')
        self.assertEqual(self.sheet.writes, 0)

    def setUp(self):
        self.sheet = FakeSheet()
        self.writer = TrackedWriter(self.sheet, 'fake-sheet', 'fake-item')
        self.table = {'range': {'sheetId': 7, 'startColumnIndex': 2}}
        self.tx = Tx(transaction_id='fake-tx', date='2026-11-07', amount=12.5,
                     name='Coffee', pending=False, pending_transaction_id=None)
        self.empty = patch('clients.tracked_writer.sheets._find_empty_data_row', return_value=3)
        self.empty.start()
        self.addCleanup(self.empty.stop)

    def write(self, description='Coffee', amount=None):
        return self.writer.upsert(self.tx, self.table, description,
                                  self.tx.amount if amount is None else amount, 'Card_')

    def test_lost_response_retry_does_not_duplicate_or_overwrite_edit(self):
        self.sheet.lose_response = True
        with self.assertRaises(TimeoutError):
            self.write()
        self.sheet.cells[(7, 2, 2)][0] = 'My custom description'
        self.assertFalse(self.write())
        self.assertEqual(len(self.sheet.records), 1)
        self.assertEqual(self.sheet.writes, 1)
        self.assertEqual(self.sheet.cells[(7, 2, 2)][0], 'My custom description')

    def test_failure_before_write_is_retryable(self):
        self.sheet.fail_before = True
        with self.assertRaises(TimeoutError):
            self.write()
        self.assertEqual(self.sheet.records, [])
        self.sheet.fail_before = False
        self.assertTrue(self.write())

    def test_credit_keeps_negative_sign(self):
        self.tx.amount = -10
        self.write('Reward credit')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['Reward credit', -10])

    def test_modified_amount_preserves_edited_description(self):
        self.write()
        self.sheet.cells[(7, 2, 2)][0] = 'School supplies'
        self.tx.amount = 15
        self.write('Bank changed description')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['School supplies', 15])
        self.tx.amount = 16
        self.write('Another bank update')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['School supplies', 16])

    def test_modified_amount_conflict_stops_without_overwriting(self):
        self.write()
        self.sheet.cells[(7, 2, 2)][1] = 7
        self.tx.amount = 15
        with self.assertRaises(ReconciliationRequired):
            self.write()
        self.assertEqual(self.sheet.cells[(7, 2, 2)][1], 7)

    def test_remove_is_idempotent_and_retains_identity(self):
        self.write()
        self.writer.remove('fake-tx')
        self.writer.remove('fake-tx')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['Coffee', 12.5])
        self.assertEqual(self.sheet.notes[(7, 2, 2)], WITHDRAWAL_NOTE)
        self.assertEqual(len(self.sheet.records), 1)
        self.assertEqual(self.sheet.writes, 2)

    def test_unknown_removal_never_touches_legacy_rows(self):
        self.writer.remove('untracked')
        self.assertEqual(self.sheet.writes, 0)

    def test_renamed_transaction_survives_removal_retry_and_reinstatement(self):
        self.write()
        self.sheet.cells[(7, 2, 2)][0] = 'My coffee'
        self.sheet.notes[(7, 2, 2)] = 'Receipt filed'
        self.sheet.lose_response = True
        with self.assertRaises(TimeoutError):
            self.writer.remove('fake-tx')
        self.writer.remove('fake-tx')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['My coffee', 12.5])
        self.assertEqual(self.sheet.notes[(7, 2, 2)], 'Receipt filed\n\n' + WITHDRAWAL_NOTE)
        self.assertFalse(self.write('New bank label'))
        self.tx.amount = 18
        self.write('Newer bank label')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['My coffee', 18])
        self.assertEqual(len(self.sheet.records), 1)

    def test_removal_still_protects_edited_amount(self):
        self.write()
        self.sheet.cells[(7, 2, 2)] = ['My coffee', 7]
        self.writer.remove('fake-tx')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['My coffee', 7])
        self.assertEqual(self.sheet.writes, 2)

    def seed_legacy_removal(self):
        # Model an existing row written by the older zero-amount removal policy.
        record = self.sheet.records[0]
        state = json.loads(record['metadataValue'])
        state['removed'] = True
        record['metadataValue'] = json.dumps(state)
        self.sheet.cells[(7, 2, 2)] = ['[Removed by bank] ' + state['written_description'], 0]
        self.sheet.writes += 1

    def test_withdrawal_keeps_purchase_and_separate_adjustment_in_balance(self):
        self.write()
        credit = Tx(**vars(self.tx))
        credit.transaction_id = 'separate-credit'
        credit.name = 'Adjustment'
        credit.amount = -self.tx.amount
        with patch('clients.tracked_writer.sheets._find_empty_data_row', return_value=4):
            self.writer.upsert(credit, self.table, credit.name, credit.amount, 'Card_')
        before = copy.deepcopy(self.sheet.cells)
        self.writer.remove(self.tx.transaction_id)
        self.assertEqual(self.sheet.cells, before)
        self.assertEqual(sum(row[1] for row in self.sheet.cells.values()), 0)
        self.assertEqual(set(self.sheet.notes), {(7, 2, 2)})
        self.assertTrue(json.loads(self.sheet.records[0]['metadataValue'])['withdrawal_noted'])
        self.assertNotIn('withdrawal_noted', json.loads(self.sheet.records[1]['metadataValue']))

    def test_removed_credit_is_restored_in_place_with_original_description(self):
        self.tx.amount = -21.34
        self.write('My refund')
        self.seed_legacy_removal()
        self.assertTrue(self.write('New cleaner wording'))
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['My refund', -21.34])
        self.assertEqual(len(self.sheet.records), 1)
        self.assertFalse(json.loads(self.sheet.records[0]['metadataValue'])['removed'])
        self.assertFalse(self.write())
        self.assertEqual(self.sheet.writes, 3)

    def test_reinstatement_lost_response_replay_does_not_duplicate(self):
        self.write()
        self.seed_legacy_removal()
        self.sheet.lose_response = True
        with self.assertRaises(TimeoutError):
            self.write()
        self.assertFalse(self.write())
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['Coffee', 12.5])
        self.assertEqual(len(self.sheet.records), 1)
        self.assertEqual(self.sheet.writes, 3)

    def test_reinstatement_failure_before_write_is_retryable(self):
        self.write()
        self.seed_legacy_removal()
        self.sheet.fail_before = True
        with self.assertRaises(TimeoutError):
            self.write()
        self.assertTrue(json.loads(self.sheet.records[0]['metadataValue'])['removed'])
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['[Removed by bank] Coffee', 0])
        self.sheet.fail_before = False
        self.assertTrue(self.write())

    def test_reinstatement_keeps_latest_label_edited_while_removed(self):
        for label in ('My revised label', '[Removed by bank] My revised label'):
            with self.subTest(label=label):
                self.write()
                self.seed_legacy_removal()
                self.sheet.cells[(7, 2, 2)][0] = label
                self.assertTrue(self.write())
                self.assertEqual(self.sheet.cells[(7, 2, 2)], ['My revised label', self.tx.amount])
                self.tx.amount += 1
                self.write('Bank wording')
                self.assertEqual(self.sheet.cells[(7, 2, 2)], ['My revised label', self.tx.amount])

    def test_reinstatement_protects_edited_or_empty_amount(self):
        self.write()
        self.seed_legacy_removal()
        for cells in (['[Removed by bank] Coffee', 9], ['', '']):
            with self.subTest(cells=cells):
                self.sheet.cells[(7, 2, 2)] = cells[:]
                with self.assertRaises(ReconciliationRequired):
                    self.write()
                self.assertEqual(self.sheet.cells[(7, 2, 2)], cells)
                self.assertEqual(self.sheet.writes, 2)

    def test_reinstatement_uses_latest_amount_and_can_be_removed_again(self):
        self.write('Personal label')
        self.seed_legacy_removal()
        self.tx.amount = 15
        self.tx.name = 'Corrected merchant'
        self.write('New wording')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['Personal label', 15])
        state = json.loads(self.sheet.records[0]['metadataValue'])
        self.assertEqual(state['source_amount'], 15)
        self.assertEqual(state['source_name'], 'Corrected merchant')
        self.writer.remove('fake-tx')
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['Personal label', 15])
        self.assertFalse(self.write())
        self.assertEqual(len(self.sheet.records), 1)

    def test_reinstatement_date_or_table_change_still_requires_review(self):
        self.write()
        self.seed_legacy_removal()
        self.tx.date = '2026-12-01'
        with self.assertRaises(ReconciliationRequired):
            self.write()
        self.tx.date = '2026-11-07'
        with self.assertRaises(ReconciliationRequired):
            self.writer.upsert(self.tx, self.table, 'Coffee', 12.5, 'Other_')
        self.assertEqual(self.sheet.writes, 2)

    def test_reinstatement_allows_later_transactions_and_batch_replay(self):
        self.write()
        self.seed_legacy_removal()
        later = Tx(transaction_id='later', date='2026-11-20', amount=15.31,
                   name='Lunch', pending=False, pending_transaction_id=None)
        def upsert(tx):
            self.writer.upsert(tx, self.table, tx.name, tx.amount, 'Card_')
        with patch('clients.tracked_writer.sheets._find_empty_data_row',
                   side_effect=lambda *a: len(self.sheet.records) + 3):
            apply_changes([later, self.tx], [], [], upsert, self.writer.remove)
            apply_changes([later, self.tx], [], [], upsert, self.writer.remove)
        self.assertEqual(self.sheet.cells[(7, 2, 2)], ['Coffee', 12.5])
        self.assertEqual(self.sheet.cells[(7, 3, 2)], ['Lunch', 15.31])
        self.assertEqual(len(self.sheet.records), 2)
        self.assertEqual(self.sheet.writes, 4)

    def test_date_change_requires_reconciliation(self):
        self.write()
        self.tx.date = '2026-12-01'
        with self.assertRaises(ReconciliationRequired):
            self.write()

    def test_row_metadata_follows_moved_row(self):
        self.write()
        self.sheet.cells[(7, 8, 2)] = self.sheet.cells.pop((7, 2, 2))
        self.sheet.records[0]['location']['dimensionRange'].update(startIndex=8, endIndex=9)
        self.tx.amount = 20
        self.write()
        self.assertEqual(self.sheet.cells[(7, 8, 2)][1], 20)

    def test_same_amount_different_id_is_not_deduplicated(self):
        self.write()
        self.tx.transaction_id = 'another-purchase'
        with patch('clients.tracked_writer.sheets._find_empty_data_row', return_value=4):
            self.write()
        self.assertEqual(len(self.sheet.records), 2)

    def test_empty_description_does_not_allow_overwriting_amount(self):
        self.sheet.cells[(7, 2, 2)] = ['', 42]
        with self.assertRaises(ReconciliationRequired):
            self.write()
        self.assertEqual(self.sheet.writes, 0)

    def test_cleared_row_with_metadata_cannot_be_reused(self):
        self.write()
        self.sheet.cells[(7, 2, 2)] = ['', '']
        self.tx.transaction_id = 'new-id'
        with self.assertRaises(ReconciliationRequired):
            self.write()
        self.assertEqual(len(self.sheet.records), 1)


class ChangeTests(unittest.TestCase):
    def test_posted_transactions_are_written_oldest_first(self):
        txs = [Tx(transaction_id=str(i), date=day, pending=False) for i, day in
               enumerate(['2026-11-07','2026-11-01','2026-11-04'])]
        writes = []
        apply_changes(txs, [], [], writes.append, lambda _: None)
        self.assertEqual([t.date for t in writes], ['2026-11-01','2026-11-04','2026-11-07'])

    def test_pending_replaced_by_posted_and_removed_wins(self):
        pending = Tx(transaction_id='pending', pending=True)
        posted = Tx(transaction_id='posted', pending=False, pending_transaction_id='pending')
        writes, removals = [], []
        apply_changes([pending, posted], [], [Tx(transaction_id='pending')], writes.append, removals.append)
        self.assertEqual(writes, [posted])
        self.assertIn('pending', removals)

    def test_modified_wins_over_added(self):
        old = Tx(transaction_id='t', pending=False, amount=1)
        new = Tx(transaction_id='t', pending=False, amount=2)
        writes = []
        apply_changes([old], [new], [], writes.append, lambda _: None)
        self.assertEqual(writes, [new])

    def test_pagination_collects_all_change_types(self):
        responses = iter([Tx(added=[1], modified=[], removed=[], next_cursor='b', has_more=True),
                          Tx(added=[], modified=[2], removed=[3], next_cursor='c', has_more=False)])
        client = Tx(transactions=Tx(sync=lambda **kwargs: next(responses)))
        self.assertEqual(fetch_changes(client, 'fake-token', 'a'), ([1], [2], [3], 'c'))

    def test_fetch_error_prevents_any_apply(self):
        def fail(**kwargs):
            raise RuntimeError('pagination mutation')
        with self.assertRaises(RuntimeError):
            fetch_changes(Tx(transactions=Tx(sync=fail)), 'fake-token', 'a')


class PipelineRecoveryTests(unittest.TestCase):
    def test_amex_only_tracking_preserves_legacy_path_and_ignores_pre_start_updates(self):
        import pipeline
        from contextlib import ExitStack
        from unittest.mock import Mock
        old = Tx(transaction_id='old', account_id='amex-account', date='2026-10-30',
                 amount=10, name='Before import window', pending=False, pending_transaction_id=None)
        writer = Mock()
        legacy = Mock(return_value=([], 'legacy-next'))
        tracked = Mock(return_value=([], [old], [], 'amex-next'))
        saved = []
        config = {'sheet': {'spreadsheet_id': 'fake'}, 'account_routing': {},
                  'pipeline': {'tracked_banks': ['amex'], 'bank_start_dates': {'amex': '2026-11-01'}}}
        with ExitStack() as stack:
            stack.enter_context(patch.dict(pipeline.CONFIG, config, clear=True))
            for name, value in {
                'get_client': lambda **_: None, 'get_credentials': lambda: None,
                'build': lambda *a, **k: None,
                'load_tokens': lambda: {'existing': {'access_token':'legacy','cursor':'legacy-before'},
                                       'amex': {'access_token':'amex','item_id':'new-item','cursor':'amex-before'}},
                'fetch_recent_transactions': legacy, 'fetch_changes': tracked,
                'TrackedWriter': lambda *args: writer,
                'save_tokens': lambda x: saved.append(copy.deepcopy(x)),
                'maybe_send_monthly_summary': lambda *args: None,
            }.items():
                stack.enter_context(patch.object(pipeline, name, value))
            pipeline.main()
            self.assertEqual(saved[-1]['existing']['cursor'], 'legacy-next')
            legacy.reset_mock()
            tracked.reset_mock()
            pipeline.main(only_banks=['amex'], send_summary=False)
            legacy.assert_not_called()
            tracked.assert_called_once_with(None, 'amex', 'amex-before')
            self.assertEqual(saved[-1]['existing']['cursor'], 'legacy-before')
        writer.upsert.assert_not_called()
        writer.lookup.assert_not_called()
        self.assertEqual(saved[-1]['amex']['cursor'], 'amex-next')

    def test_partial_success_keeps_cursor_and_retry_does_not_duplicate(self):
        import pipeline
        sheet = FakeSheet()
        txs = [Tx(transaction_id=str(i), account_id='account', date='2026-11-07', amount=10.0,
                  name='Same merchant', pending=False, pending_transaction_id=None) for i in (1, 2)]
        tokens = {'bank': {'access_token': 'fake', 'item_id': 'item', 'cursor': 'before'}}
        saved = []
        table = {'range': {'sheetId': 7, 'startColumnIndex': 2}}
        class FailOnceWriter(TrackedWriter):
            def upsert(self, tx, *args):
                if tx.transaction_id == '2' and not self.lookup('2'):
                    sheet.lose_response = True
                return super().upsert(tx, *args)
        config = {'sheet': {'spreadsheet_id': 'fake'},
                  'pipeline': {'track_transaction_ids': True},
                  'account_routing': {'account': {'bank': 'bank', 'income_table_prefix': 'Card_',
                                                  'outflow_table_prefix': 'Card_'}}}
        from contextlib import ExitStack
        with ExitStack() as stack:
            stack.enter_context(patch.dict(pipeline.CONFIG, config, clear=True))
            for name, value in {
                'get_client': lambda **_: None, 'get_credentials': lambda: None,
                'build': lambda *a, **k: sheet, 'load_tokens': lambda: copy.deepcopy(tokens),
                'save_tokens': lambda result: saved.append(copy.deepcopy(result)),
                'fetch_changes': lambda *args: (txs, [], [], 'after'),
                'clean_description': lambda *args: 'Same merchant',
                'get_or_create_month_tab': lambda *args: ({'sheetId': 7}, {}),
                'find_table_in_tab': lambda *args: table,
                'maybe_send_monthly_summary': lambda *args: None,
                'TrackedWriter': FailOnceWriter, 'GEMINI_PACING': 0,
            }.items():
                stack.enter_context(patch.object(pipeline, name, value))
            stack.enter_context(patch('clients.tracked_writer.sheets._find_empty_data_row',
                                      side_effect=lambda *a: len(sheet.records) + 3))
            with self.assertRaises(SystemExit):
                pipeline.main()
            self.assertEqual(saved, [])
            self.assertEqual(tokens['bank']['cursor'], 'before')
            self.assertEqual(len(sheet.records), 2)
            pipeline.main()
            self.assertEqual(len(sheet.records), 2)
            self.assertEqual(sheet.writes, 2)
            self.assertEqual(saved[0]['bank']['cursor'], 'after')

    def test_atomic_cursor_replace_failure_keeps_original(self):
        import tempfile
        from pathlib import Path
        from clients import plaid_client
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'access_tokens.json'
            target.write_text('{"cursor": "before"}')
            with patch.object(plaid_client, 'TOKENS_FILE', target):
                with patch('clients.plaid_client.os.replace', side_effect=OSError('interrupted')):
                    with self.assertRaises(OSError):
                        plaid_client.save_tokens({'cursor': 'after'})
            self.assertEqual(json.loads(target.read_text()), {'cursor': 'before'})
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_untracked_modified_transaction_does_not_append_or_advance_cursor(self):
        import pipeline
        from contextlib import ExitStack
        from unittest.mock import Mock
        tx = Tx(transaction_id='legacy-id', account_id='account', date='2026-11-07',
                amount=10.0, name='Historical row', pending=False, pending_transaction_id=None)
        writer = Mock()
        writer.lookup.return_value = None
        save = Mock()
        config = {'sheet': {'spreadsheet_id': 'fake'}, 'pipeline': {'track_transaction_ids': True},
                  'account_routing': {'account': {'bank': 'bank', 'income_table_prefix': 'Card_',
                                                  'outflow_table_prefix': 'Card_'}}}
        with ExitStack() as stack:
            stack.enter_context(patch.dict(pipeline.CONFIG, config, clear=True))
            for name, value in {
                'get_client': lambda **_: None, 'get_credentials': lambda: None,
                'build': lambda *a, **k: None,
                'load_tokens': lambda: {'bank': {'access_token': 'fake', 'item_id': 'item', 'cursor': 'old'}},
                'save_tokens': save, 'fetch_changes': lambda *args: ([], [tx], [], 'next'),
                'TrackedWriter': lambda *args: writer,
                'maybe_send_monthly_summary': lambda *args: None,
            }.items():
                stack.enter_context(patch.object(pipeline, name, value))
            with self.assertLogs(pipeline.log, level='ERROR') as captured:
                with self.assertRaises(SystemExit):
                    pipeline.main()
        output = '\n'.join(captured.output)
        self.assertIn('Modified transaction predates row tracking', output)
        self.assertNotIn('legacy-id', output)
        self.assertNotIn('Historical row', output)
        writer.upsert.assert_not_called()
        save.assert_not_called()
