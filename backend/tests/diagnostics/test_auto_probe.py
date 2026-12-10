import asyncio
import copy
from contextlib import closing
import json
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from diagnostics.auto_probe import AutoProbe, AutoSelectionProbe
from diagnostics.broker_api import create_probe_app
from diagnostics.broker_client import RemoteProbeBroker
from diagnostics.bscheker_preview import Target, Unit
from diagnostics.core import ProbeEvidence
from diagnostics.probe_catalog import LiveUnitVerifier
from diagnostics.probe_jobs import ProbeLedger, ProbeLimitError, ProbeOutcome, ProbePreflightError
from diagnostics.probe_selection import HostOption, host_alias
from diagnostics.shared_probe_broker import BrokerQuote, SharedProbeBroker

MISSING = object()


def get_path(value, path):
    for part in path.split('.'):
        if not isinstance(value, dict) or part not in value: return MISSING
        value = value[part]
    return value


def matches(doc, query):
    for key, expected in query.items():
        if key == '$and':
            if not all(matches(doc, item) for item in expected): return False
            continue
        if key == '$or':
            if not any(matches(doc, item) for item in expected): return False
            continue
        got = get_path(doc, key)
        if isinstance(expected, dict):
            for op, value in expected.items():
                if op == '$ne' and got == value: return False
                if op == '$nin' and got in value: return False
                if op == '$in' and got not in value: return False
                if op == '$exists' and (got is not MISSING) != value: return False
                if op == '$gt' and (got is MISSING or got <= value): return False
                if op == '$lte' and (got is MISSING or got > value): return False
        elif got != expected: return False
    return True


class Tickets:
    def __init__(self):
        self.doc = {'client_id': 123, 'support_chat_id': -99, 'topic_id': 7, 'status': 'open',
                    'history': [{'role': 'client', 'content': 'Germany LTE не работает на МТС в ПФО',
                                 'timestamp': '2026-12-10T12:00:00+00:00'}]}

    def find_one(self, query, projection=None):
        return copy.deepcopy(self.doc) if matches(self.doc, query) else None

    def update_one(self, query, update):
        if not matches(self.doc, query): return types.SimpleNamespace(modified_count=0, matched_count=0)
        for path, value in update.get('$set', {}).items():
            target = self.doc
            parts = path.split('.')
            for part in parts[:-1]: target = target.setdefault(part, {})
            target[parts[-1]] = value
        return types.SimpleNamespace(modified_count=1, matched_count=1)

    def find_one_and_update(self, query, update, return_document=None):
        if not self.update_one(query, update).matched_count: return None
        return copy.deepcopy(self.doc)


class AutoProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        self.target = Target('edge.example.com', 443)
        self.alias = host_alias('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', self.target)
        self.host = HostOption(self.alias, 'Germany LTE', self.target)
        self.unit = Unit('mts|пфо|on', 'МТС', 'pfo')
        self.tickets = Tickets()
        self.broker = types.SimpleNamespace(catalog=AsyncMock(return_value=({self.alias: self.target}, [(self.unit, True)])),
            quote=AsyncMock(return_value=BrokerQuote('valid-quote', self.alias, 'pfo', 20)),
            start_quoted=AsyncMock(return_value=ProbeOutcome('job', 'done', ProbeEvidence(
                'bscheker-tcp', self.alias, 'МТС', 'pfo', 'failed', self.now))))
        self.source = types.SimpleNamespace(get=AsyncMock(return_value=[self.host]))
        self.subscription_check = AsyncMock(return_value=True)
        adapter = AutoSelectionProbe(project='saccess', db=types.SimpleNamespace(tickets=self.tickets),
            is_staff=lambda _: False, broker=self.broker, targets={}, catalog=[], allowed_chat_ids={-99},
            host_source=self.source, subscription_check=self.subscription_check, clock=lambda: self.now)
        self.engine = AutoProbe(adapter, subscription_check=self.subscription_check, clock=lambda: self.now)
        self.ids = {'client_id': 123, 'chat_id': -99, 'ticket_id': 7}

    async def test_complete_unambiguous_case_starts_once_and_records_result(self):
        state, choice, result = await self.engine.run(**self.ids)
        self.assertEqual((state, result.evidence.result), ('done', 'failed'))
        self.assertEqual(choice.host_name, 'Germany LTE')
        self.assertEqual(self.tickets.doc['auto_probe']['state'], 'done')
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'done')
        self.subscription_check.reset_mock()
        self.assertEqual((await self.engine.run(**self.ids))[0], 'cooldown_or_pending')
        self.subscription_check.assert_not_awaited()
        self.broker.start_quoted.assert_awaited_once()

    async def test_unavailable_point_is_not_charged_and_notice_is_rate_limited(self):
        self.tickets.doc['history'] = [{'role': 'client', 'content': 'VPN высокий пинг мостов LTE МТС в СПБ',
                                        'timestamp': self.now.isoformat()}]
        state, choice, result = await self.engine.run(**self.ids)
        self.assertEqual((state, choice.operator, choice.district, result),
                         ('point_unavailable', 'МТС', 'СЗФО', None))
        self.assertEqual((await self.engine.run(**self.ids))[0], 'notice_suppressed')
        self.broker.quote.assert_not_awaited()
        self.broker.start_quoted.assert_not_awaited()

    async def test_missing_or_changed_customer_facts_never_start_a_paid_job(self):
        self.tickets.doc['history'] = [{'role': 'client', 'content': 'VPN не работает', 'timestamp': self.now.isoformat()}]
        self.assertEqual((await self.engine.run(**self.ids))[0], 'insufficient')
        self.broker.catalog.assert_not_awaited()
        self.tickets.doc['history'] = [{'role': 'client', 'content': 'Germany LTE не работает на МТС в ПФО',
                                        'timestamp': self.now.isoformat()}]
        async def change(*args, **kwargs):
            self.tickets.doc['history'].append({'role': 'client', 'content': 'не нужно проверять',
                                                 'timestamp': self.now.isoformat()})
            return BrokerQuote('valid-quote', self.alias, 'pfo', 20)
        self.broker.quote.side_effect = change
        self.assertEqual((await self.engine.run(**self.ids))[0], 'preflight')
        self.broker.start_quoted.assert_not_awaited()

    async def test_limit_is_not_recorded_as_unknown_or_paid(self):
        self.broker.start_quoted.side_effect = ProbeLimitError('limit reached')
        self.assertEqual((await self.engine.run(**self.ids))[0], 'limit')
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'unavailable')

    async def test_timeout_remains_unknown_and_is_not_retried(self):
        self.broker.start_quoted.side_effect = httpx.ReadTimeout('timeout')
        self.assertEqual((await self.engine.run(**self.ids))[0], 'unknown')
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'unknown')
        self.assertEqual((await self.engine.run(**self.ids))[0], 'cooldown_or_pending')
        self.broker.start_quoted.assert_awaited_once()

    async def test_simultaneous_events_claim_one_ticket(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def quote(*args, **kwargs):
            entered.set()
            await release.wait()
            return BrokerQuote('valid-quote', self.alias, 'pfo', 20)
        self.broker.quote.side_effect = quote
        first = asyncio.create_task(self.engine.run(**self.ids))
        await entered.wait()
        self.assertEqual((await self.engine.run(**self.ids))[0], 'cooldown_or_pending')
        release.set()
        self.assertEqual((await first)[0], 'done')
        self.broker.start_quoted.assert_awaited_once()

    async def test_recent_manual_check_prevents_an_automatic_one(self):
        self.tickets.doc['probe_session'] = {'state': 'done', 'started_at': self.now - timedelta(hours=5)}
        self.assertEqual((await self.engine.run(**self.ids))[0], 'cooldown_or_pending')
        self.broker.start_quoted.assert_not_awaited()

    async def test_human_takeover_before_payment_prevents_start(self):
        async def quote(*args, **kwargs):
            self.tickets.doc['ai_disabled'] = True
            return BrokerQuote('valid-quote', self.alias, 'pfo', 20)
        self.broker.quote.side_effect = quote
        self.assertEqual((await self.engine.run(**self.ids))[0], 'preflight')
        self.broker.start_quoted.assert_not_awaited()

    async def test_disabled_ai_never_fetches_external_catalog(self):
        self.tickets.doc['ai_disabled'] = True
        with self.assertRaises(ProbePreflightError): await self.engine.run(**self.ids)
        self.broker.catalog.assert_not_awaited()

    async def test_expired_or_unverified_subscription_never_contacts_provider(self):
        self.subscription_check.return_value = False
        self.assertEqual((await self.engine.run(**self.ids))[0], 'subscription_unverified')
        self.broker.catalog.assert_not_awaited()
        self.broker.start_quoted.assert_not_awaited()

    async def test_subscription_change_before_payment_is_rechecked(self):
        self.subscription_check.side_effect = [True, False]
        self.assertEqual((await self.engine.run(**self.ids))[0], 'preflight')
        self.broker.start_quoted.assert_not_awaited()

    async def test_auto_path_through_authenticated_broker_and_shared_ledger(self):
        paid = []
        def provider(req):
            if req.url.path.endswith('/operators'):
                return httpx.Response(200, json={'units': [{'op_key': self.unit.identifier, 'operator': 'mts',
                    'region_code': 'pfo', 'dpi': 'on', 'probeable': True}]})
            body = json.loads(req.content)
            self.assertEqual(set(body), {'targets', 'operators', 'probes', 'dpi'})
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1,
                                                 'selected_units': body['operators']})
            paid.append(body)
            return httpx.Response(200, json={'cost_credits': 20, 'by_target': {
                body['targets'][0]: {'by_operator': {body['operators'][0]: {'ok': True, 'tcp': {'ok': True}}}}}})
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ProbeLedger(Path(tmp) / 'ledger.sqlite')
            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as provider_client:
                verifier = LiveUnitVerifier('https://probe.invalid/v1', 'fake-provider-key', provider_client)
                broker = SharedProbeBroker(client=provider_client, api_url='https://probe.invalid/v1',
                    api_key='fake-provider-key', ledger=ledger, targets={'saccess': {self.alias: self.target}},
                    allowed_units={self.unit}, monthly_limit_kopeks=50000, per_job_limit_kopeks=1000,
                    binding_key=b'k' * 32, enabled=True, unit_verifier=verifier, clock=lambda: self.now.timestamp())
                app = create_probe_app(broker, project_tokens={'saccess': 'a' * 40}, units={self.unit.identifier: self.unit})
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                             base_url='http://127.0.0.1:18123') as client:
                    remote = RemoteProbeBroker(project='saccess', token='a' * 40,
                                               base_url='http://127.0.0.1:18123', client=client)
                    adapter = AutoSelectionProbe(project='saccess', db=types.SimpleNamespace(tickets=self.tickets),
                        is_staff=lambda _: False, broker=remote, targets={}, catalog=[], allowed_chat_ids={-99},
                        host_source=self.source, subscription_check=self.subscription_check, clock=lambda: self.now)
                    engine = AutoProbe(adapter, subscription_check=self.subscription_check, clock=lambda: self.now)
                    state, _, result = await engine.run(**self.ids)
                    self.assertEqual((state, result.evidence.result), ('done', 'passed'))
                    self.assertEqual(len(paid), 1)
                    self.assertEqual((await engine.run(**self.ids))[0], 'cooldown_or_pending')
                    self.assertEqual(len(paid), 1)
                    with closing(ledger._connect()) as con:
                        self.assertEqual(con.execute('SELECT COUNT(*) FROM job_tickets').fetchone()[0], 1)


if __name__ == '__main__': unittest.main()
