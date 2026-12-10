import json
import tempfile
import unittest
from pathlib import Path

import httpx

from diagnostics.broker_api import create_probe_app
from diagnostics.bscheker_preview import Target, Unit
from diagnostics.probe_jobs import ProbeLedger
from diagnostics.shared_probe_broker import SharedProbeBroker


async def online(unit): return True


class BrokerApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.unit = Unit('mts|szfo|on', 'МТС', 'szfo')
        self.token = 'a' * 40
        self.other_token = 'b' * 40
        self.calls = []
        self.body = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7,
                     'target_id': 'entry', 'unit_id': self.unit.identifier}

    def provider(self, req):
        body = json.loads(req.content)
        if req.url.path.endswith('/preview'):
            return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
        self.calls.append(req)
        return httpx.Response(200, json={'cost_credits': 20, 'by_target': {
            body['targets'][0]: {'by_operator': {body['operators'][0]: {'ok': True, 'tcp': {'ok': True}}}}}})

    def app(self, provider, enabled=True):
        broker = SharedProbeBroker(client=provider, api_url='https://provider.invalid/v1', api_key='fake-key',
            ledger=ProbeLedger(Path(self.dir.name) / 'budget.sqlite'),
            targets={'devx': {'entry': Target('edge.example.com', 443)},
                     'saccess': {'entry': Target('saccess.example.com', 443)}},
            allowed_units={self.unit}, monthly_limit_kopeks=50000, per_job_limit_kopeks=1000,
            binding_key=b'k' * 32, enabled=enabled, unit_verifier=online)
        return create_probe_app(broker, project_tokens={'devx': self.token, 'saccess': self.other_token},
                                units={self.unit.identifier: self.unit})

    async def test_loopback_token_scoped_quote_and_single_start(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            app = self.app(provider)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 1234)),
                                         base_url='http://broker') as client:
                quote = await client.post('/quote', json=self.body, headers={'Authorization': 'Bearer ' + self.token})
                self.assertEqual(quote.status_code, 200)
                self.assertEqual(len(self.calls), 0)
                self.assertEqual(quote.json()['district'], 'szfo')
                start = {k: self.body[k] for k in ('staff_id', 'client_id', 'chat_id', 'ticket_id')}
                start['quote_id'] = quote.json()['quote_id']
                wrong = await client.post('/start', json=start, headers={'Authorization': 'Bearer ' + self.other_token})
                self.assertEqual(wrong.status_code, 409)
                result = await client.post('/start', json=start, headers={'Authorization': 'Bearer ' + self.token})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()['result'], 'passed')
                retry = await client.post('/start', json=start, headers={'Authorization': 'Bearer ' + self.token})
                self.assertEqual(retry.status_code, 409)
        self.assertEqual(len(self.calls), 1)

    async def test_remote_peer_and_missing_token_are_rejected(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            app = self.app(provider)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('192.0.2.1', 1234)),
                                         base_url='http://broker') as client:
                reply = await client.post('/quote', json=self.body,
                    headers={'Authorization': 'Bearer ' + self.token, 'X-Forwarded-For': '127.0.0.1'})
                self.assertEqual(reply.status_code, 403)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 1234)),
                                         base_url='http://broker') as client:
                reply = await client.post('/quote', json=self.body)
                self.assertEqual(reply.status_code, 403)
        self.assertEqual(len(self.calls), 0)

    async def test_invalid_or_disabled_request_never_runs(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            app = self.app(provider, enabled=False)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 1234)),
                                         base_url='http://broker') as client:
                headers = {'Authorization': 'Bearer ' + self.token}
                reply = await client.post('/quote', json=self.body | {'url': 'https://other.invalid'}, headers=headers)
                self.assertEqual(reply.status_code, 400)
                reply = await client.post('/quote', json=self.body, headers=headers)
                self.assertEqual(reply.status_code, 409)
        self.assertEqual(len(self.calls), 0)

    def test_project_tokens_must_be_distinct(self):
        with self.assertRaises(ValueError):
            create_probe_app(None, project_tokens={'a': self.token, 'b': self.token}, units={})


if __name__ == '__main__': unittest.main()
