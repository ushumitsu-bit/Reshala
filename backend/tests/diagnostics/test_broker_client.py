import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

import httpx

from diagnostics.broker_api import create_probe_app
from diagnostics.broker_client import RemoteProbeBroker
from diagnostics.bscheker_preview import Target, Unit
from diagnostics.probe_jobs import ProbeError, ProbeLedger
from diagnostics.probe_plan import ProbePlan
from diagnostics.shared_probe_broker import SharedProbeBroker
from diagnostics.ticket_probe import TicketProbe


class BrokerClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.unit = Unit('mts|szfo|on', 'МТС', 'szfo')
        self.plan = ProbePlan('ready_for_quote', 'entry', self.unit, 'Санкт-Петербург', 'СЗФО')
        self.token = 'a' * 40
        self.calls = []

    def provider(self, req):
        body = json.loads(req.content)
        if req.url.path.endswith('/preview'):
            return httpx.Response(200, json={'cost_credits': 20})
        self.calls.append(req)
        return httpx.Response(200, json={'cost_credits': 20, 'by_target': {
            body['targets'][0]: {'by_operator': {body['operators'][0]: {'ok': True, 'tcp': {'ok': True}}}}}})

    def test_only_literal_loopback_with_port_is_allowed(self):
        for url in ('https://provider.invalid', 'http://example.com:1234', 'http://localhost:80',
                    'http://user:pass@127.0.0.1:1234', 'http://127.0.0.1:1234/path', 'http://127.0.0.1'):
            with self.assertRaises(ValueError):
                RemoteProbeBroker(project='devx', token=self.token, base_url=url, client=None)

    async def test_complete_ticket_quote_and_confirm_through_asgi(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            shared = SharedProbeBroker(client=provider, api_url='https://provider.invalid/v1', api_key='fake-key',
                ledger=ProbeLedger(Path(self.dir.name) / 'budget.sqlite'),
                targets={'devx': {'entry': Target('edge.example.com', 443)}}, allowed_units={self.unit},
                monthly_limit_kopeks=50000, per_job_limit_kopeks=1000, enabled=True)
            app = create_probe_app(shared, project_tokens={'devx': self.token}, units={self.unit.identifier: self.unit})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 1234))) as http:
                remote = RemoteProbeBroker(project='devx', token=self.token,
                                           base_url='http://127.0.0.1:8123', client=http)
                history = [{'role': 'client', 'content': 'VPN не работает на мобильном, МТС в СПБ'}]
                db = types.SimpleNamespace(tickets=types.SimpleNamespace(find_one=Mock(return_value={'history': history})))
                catalog = [{'op_key': self.unit.identifier, 'operator': 'mts', 'region_code': 'szfo',
                            'dpi': 'on', 'probeable': True}]
                ticket = TicketProbe(project='devx', db=db, is_staff=lambda staff: staff == 5,
                    broker=remote, targets={'entry': Target('edge.example.com', 443)},
                    catalog=catalog, allowed_chat_ids={-99})
                ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
                quote = await ticket.quote(**ids, selected_target_id='entry')
                self.assertEqual(quote.state, 'ready')
                self.assertEqual(quote.quote.district, 'СЗФО')
                self.assertEqual(quote.quote.cost_kopeks, 20)
                self.assertEqual(len(self.calls), 0)
                result = await ticket.start_quoted(**ids, quote_id=quote.quote.quote_id)
                self.assertEqual(result.state, 'done')
                self.assertEqual(result.evidence.region, 'szfo')
                self.assertEqual(result.evidence.result, 'passed')
                with self.assertRaises(ProbeError):
                    await ticket.start_quoted(**ids, quote_id=quote.quote.quote_id)
        self.assertEqual(len(self.calls), 1)

    async def test_mismatched_region_in_response_is_refused(self):
        def fake(req):
            return httpx.Response(200, json={'quote_id': 'x' * 32, 'cost_kopeks': 20,
                                             'target_id': 'entry', 'district': 'pfo'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            broker = RemoteProbeBroker(project='devx', token=self.token,
                                       base_url='http://127.0.0.1:8123', client=client)
            with self.assertRaises(ProbeError):
                await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)


if __name__ == '__main__': unittest.main()
