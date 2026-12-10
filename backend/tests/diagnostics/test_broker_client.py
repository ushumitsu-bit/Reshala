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
from diagnostics.probe_jobs import ProbeError, ProbeLimitError, ProbeLedger
from diagnostics.probe_plan import ProbePlan
from diagnostics.shared_probe_broker import SharedProbeBroker
from diagnostics.ticket_probe import TicketProbe


async def online(unit): return True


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
            return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
        self.calls.append(req)
        return httpx.Response(200, json={'cost_credits': 20, 'by_target': {
            body['targets'][0]: {'by_operator': {body['operators'][0]: {'ok': True, 'tcp': {'ok': True}}}}}})

    def test_only_literal_loopback_with_port_is_allowed(self):
        for url in ('https://provider.invalid', 'http://example.com:1234', 'http://localhost:80',
                    'http://user:pass@127.0.0.1:1234', 'http://127.0.0.1:1234/path', 'http://127.0.0.1'):
            with self.assertRaises(ValueError):
                RemoteProbeBroker(project='devx', token=self.token, base_url=url, client=None)

    async def test_authenticated_limit_rejection_is_distinct_from_unknown_outcome(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(429, json={'error': 'limit_reached'}))) as client:
            remote = RemoteProbeBroker(project='devx', token=self.token,
                                       base_url='http://127.0.0.1:8123', client=client)
            with self.assertRaises(ProbeLimitError): await remote._post('/start', {})
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(429, json={'error': 'other'}))) as client:
            remote = RemoteProbeBroker(project='devx', token=self.token,
                                       base_url='http://127.0.0.1:8123', client=client)
            with self.assertRaises(ProbeError) as ctx: await remote._post('/start', {})
            self.assertNotIsInstance(ctx.exception, ProbeLimitError)

    async def test_complete_ticket_quote_and_confirm_through_asgi(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            shared = SharedProbeBroker(client=provider, api_url='https://provider.invalid/v1', api_key='fake-key',
                ledger=ProbeLedger(Path(self.dir.name) / 'budget.sqlite'),
                targets={'devx': {'entry': Target('edge.example.com', 443)}}, allowed_units={self.unit},
                monthly_limit_kopeks=50000, per_job_limit_kopeks=1000, binding_key=b'k' * 32,
                enabled=True, unit_verifier=online)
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

    async def test_recovery_after_restart_through_authenticated_boundary(self):
        attempts = []
        now = [1800000000.0]
        ledger = ProbeLedger(Path(self.dir.name) / 'restart.sqlite')

        def provider(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
            attempts.append((req.headers['Idempotency-Key'], req.content))
            if len(attempts) == 1:
                raise httpx.ReadTimeout('simulated', request=req)
            return self.provider(req)

        def app(client):
            broker = SharedProbeBroker(client=client, api_url='https://provider.invalid/v1', api_key='fake-key',
                ledger=ledger, targets={'devx': {'entry': Target('edge.example.com', 443)}},
                allowed_units={self.unit}, monthly_limit_kopeks=50000, per_job_limit_kopeks=1000,
                binding_key=b'k' * 32, enabled=True, clock=lambda: now[0], unit_verifier=online)
            return create_probe_app(broker, project_tokens={'devx': self.token}, units={self.unit.identifier: self.unit})

        class DropStartResponse(httpx.AsyncBaseTransport):
            def __init__(self, application):
                self.inner = httpx.ASGITransport(app=application, client=('127.0.0.1', 1234))

            async def handle_async_request(self, request):
                result = await self.inner.handle_async_request(request)
                if request.url.path == '/start':
                    await result.aclose()
                    raise httpx.ReadTimeout('lost response', request=request)
                return result

            async def aclose(self):
                await self.inner.aclose()

        ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as gateway:
            async with httpx.AsyncClient(transport=DropStartResponse(app(gateway))) as http:
                remote = RemoteProbeBroker(project='devx', token=self.token,
                                           base_url='http://127.0.0.1:8123', client=http)
                quote = await remote.quote('devx', self.plan, **ids)
                with self.assertRaises(ProbeError):
                    await remote.start_quoted('devx', quote.quote_id, **ids)
            now[0] += 61
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app(gateway), client=('127.0.0.1', 1234))) as http:
                restarted = RemoteProbeBroker(project='devx', token=self.token,
                                               base_url='http://127.0.0.1:8123', client=http)
                with self.assertRaises(ProbeError):
                    await restarted.receipt('devx', self.plan, quote.quote_id, **(ids | {'staff_id': 6}))
                pending = await restarted.receipt('devx', self.plan, quote.quote_id, **ids)
                self.assertEqual(pending.state, 'unknown')
                recovered = await restarted.resume('devx', self.plan, pending.job_id, **ids)
                self.assertEqual(recovered.state, 'done')
                self.assertEqual(recovered.evidence.result, 'passed')
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])


if __name__ == '__main__': unittest.main()
