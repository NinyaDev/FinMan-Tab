"""Exercise the installed Plaid SDK with synthetic HTTP responses and no sockets."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx
from plaid import Plaid, PlaidEnvironment

import pipeline
from clients.sync_changes import fetch_changes
from onboarding.app import create_app


class PlaidSdkTests(unittest.TestCase):
    def client(self, handler):
        http = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http.close)
        return Plaid(environment=PlaidEnvironment.SANDBOX, client_id='test-client',
                     secret='test-secret', httpx_client=http)

    def page(self, cursor):
        tx = {'account_id': 'account', 'transaction_id': 'purchase', 'date': '2026-01-01',
              'amount': 1.25, 'pending': False, 'name': 'Synthetic purchase'}
        first = cursor == 'saved'
        return httpx.Response(200, json={
            'accounts': [], 'added': [tx] if first else [],
            'modified': [] if first else [dict(tx, amount=2.50)],
            'removed': [] if first else [{'transaction_id': 'removed'}],
            'next_cursor': 'page-two' if first else 'final', 'has_more': first,
            'request_id': 'request',
        })

    def test_sync_collects_typed_changes_and_final_cursor(self):
        cursors = []

        def respond(request):
            self.assertEqual(request.url.path, '/transactions/sync')
            body = json.loads(request.content)
            self.assertEqual(body['access_token'], 'test-token')
            cursors.append(body['cursor'])
            return self.page(body['cursor'])

        added, modified, removed, final = fetch_changes(self.client(respond), 'test-token', 'saved')
        self.assertEqual(cursors, ['saved', 'page-two'])
        self.assertEqual((added[0].transaction_id, added[0].date), ('purchase', date(2026, 1, 1)))
        self.assertEqual((modified[0].amount, removed[0].transaction_id, final), (2.50, 'removed', 'final'))

    def test_second_page_relink_error_preserves_cursor_and_skips_writes(self):
        tokens = {'bank': {'access_token': 'test-token', 'item_id': 'item', 'cursor': 'saved'}}
        config = {'pipeline': {'track_transaction_ids': True}, 'sheet': {'spreadsheet_id': 'sheet'},
                  'account_routing': {}}

        def respond(request):
            if json.loads(request.content)['cursor'] == 'saved':
                return self.page('saved')
            return httpx.Response(400, json={'error_type': 'ITEM_ERROR', 'error_code': 'ITEM_LOGIN_REQUIRED',
                                             'error_message': 'synthetic-private-message', 'request_id': 'request'})

        with (
            patch.dict(pipeline.CONFIG, config, clear=True),
            patch.object(pipeline, 'get_client', return_value=self.client(respond)),
            patch.object(pipeline, 'load_tokens', return_value=tokens),
            patch.object(pipeline, 'get_credentials'), patch.object(pipeline, 'build'),
            patch.object(pipeline, 'apply_changes') as apply,
            patch.object(pipeline, 'save_tokens') as save,
            self.assertLogs(pipeline.log, level='ERROR') as logs, self.assertRaises(SystemExit),
        ):
            pipeline.main(send_summary=False)
        apply.assert_not_called()
        save.assert_not_called()
        self.assertEqual(tokens['bank']['cursor'], 'saved')
        self.assertIn('needs re-link (Plaid error_code=ITEM_LOGIN_REQUIRED)', ' '.join(logs.output))
        self.assertNotIn('synthetic-private-message', ' '.join(logs.output))

    def test_onboarding_exchanges_token_and_reads_accounts(self):
        requests = []
        replies = {
            '/link/token/create': {'link_token': 'link'},
            '/item/public_token/exchange': {'access_token': 'access', 'item_id': 'item'},
            '/accounts/get': {'accounts': [{'account_id': 'account', 'name': 'Synthetic',
                                            'type': 'credit', 'mask': '0000'}]},
        }

        def respond(request):
            requests.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json=dict(replies[request.url.path], request_id='request'))

        with tempfile.TemporaryDirectory() as directory:
            web = create_app(self.client(respond), directory).test_client()
            web.get('/')
            with web.session_transaction() as session:
                headers = {'X-CSRF-Token': session['csrf']}
            self.assertEqual(web.post('/link-token', headers=headers).json, {'link_token': 'link'})
            accounts = web.post('/exchange', headers=headers, json={'public_token': 'public'}).json
            self.assertEqual(accounts['accounts'][0]['account_id'], 'account')
            connection, = Path(directory).glob('connection-*.json')
            self.assertEqual(json.loads(connection.read_text())['access_token'], 'access')
        self.assertEqual([path for path, _ in requests], list(replies))
        self.assertEqual(requests[0][1]['user'], {'client_user_id': 'finance-manager-owner'})
        self.assertEqual(requests[1][1]['public_token'], 'public')
        self.assertEqual(requests[2][1]['access_token'], 'access')
