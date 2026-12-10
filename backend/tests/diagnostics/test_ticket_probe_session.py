import asyncio
import copy
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from diagnostics.bscheker_preview import Target
from diagnostics.core import ProbeEvidence
from diagnostics.probe_jobs import ProbeError, ProbeLimitError, ProbeOutcome
from diagnostics.shared_probe_broker import BrokerQuote
from diagnostics.ticket_probe import TicketProbe
from diagnostics.ticket_probe_session import TicketProbeSession


_MISSING = object()


def get_path(value, path):
    for part in path.split('.'):
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


def matches(doc, query):
    for key, expected in query.items():
        if key == '$or':
            if not any(matches(doc, item) for item in expected): return False
            continue
        got = get_path(doc, key)
        if isinstance(expected, dict):
            for op, value in expected.items():
                if op == '$ne' and got == value: return False
                if op == '$exists' and (got is not _MISSING) != value: return False
                if op == '$in' and got not in value: return False
                if op == '$gt' and (got is _MISSING or got <= value): return False
                if op == '$lte' and (got is _MISSING or got > value): return False
        elif got != expected:
            return False
    return True


class Tickets:
    def __init__(self):
        self.doc = {'client_id': 123, 'support_chat_id': -99, 'topic_id': 7, 'status': 'open',
                    'history': [{'role': 'client', 'content': 'VPN не работает на мобильном, МТС в СПБ'}]}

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
        if not self.update_one(query, update).modified_count: return None
        return copy.deepcopy(self.doc)


class TicketSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.tickets = Tickets()
        self.broker = types.SimpleNamespace(
            quote=AsyncMock(return_value=BrokerQuote('valid-quote', 'bridge', 'СЗФО', 20)),
            start_quoted=AsyncMock(return_value=ProbeOutcome('job', 'unknown')),
            receipt=AsyncMock(return_value=ProbeOutcome('job', 'unknown')),
            resume=AsyncMock(return_value=ProbeOutcome('job', 'unknown')))
        self.adapter = TicketProbe(project='devx', db=types.SimpleNamespace(tickets=self.tickets),
            is_staff=lambda staff: staff == 5, broker=self.broker,
            targets={'bridge': Target('edge.example.com', 443)}, allowed_chat_ids={-99},
            catalog=[{'op_key': 'mts|szfo|on', 'operator': 'mts', 'region_code': 'szfo',
                      'dpi': 'on', 'probeable': True}])
        self.session = TicketProbeSession(self.adapter, clock=lambda: self.now)
        self.ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}

    async def test_confirmation_persists_receipt_before_call_and_blocks_repeats(self):
        quote = await self.session.quote(**self.ids, selected_target_id='bridge')
        self.assertEqual(quote.state, 'ready')

        async def paid(*args, **kwargs):
            self.assertEqual(self.tickets.doc['probe_session']['state'], 'starting')
            self.assertEqual(self.tickets.doc['probe_session']['quote_id'], 'valid-quote')
            evidence = ProbeEvidence('bscheker-tcp', 'bridge', 'МТС', 'szfo', 'passed', self.now)
            return ProbeOutcome('job', 'done', evidence)
        self.broker.start_quoted.side_effect = paid
        self.assertEqual((await self.session.start(**self.ids)).state, 'done')
        with self.assertRaises(ProbeError): await self.session.start(**self.ids)

    async def test_old_confirmation_never_starts_a_new_quote(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        with self.assertRaises(ProbeError):
            await self.session.start(**self.ids, expected_quote_id='other-quote')
        with self.assertRaises(ProbeError):
            await self.session.receipt(**self.ids, expected_quote_id='other-quote')
        self.broker.start_quoted.assert_not_awaited()
        self.broker.receipt.assert_not_awaited()
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'quoted')

    async def test_limit_rejection_clears_quote_without_unknown_charge(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        self.broker.start_quoted.side_effect = ProbeLimitError('limit reached')
        with self.assertRaises(ProbeLimitError): await self.session.start(**self.ids)
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'unavailable')

    async def test_completed_receipt_is_readable_without_new_paid_request(self):
        evidence = ProbeEvidence('bscheker-tcp', 'bridge', 'МТС', 'szfo', 'failed', self.now)
        self.broker.start_quoted.return_value = ProbeOutcome('job', 'done', evidence)
        self.broker.receipt.return_value = ProbeOutcome('job', 'done', evidence, reused=True)
        await self.session.quote(**self.ids, selected_target_id='bridge')
        await self.session.start(**self.ids)
        self.assertEqual((await self.session.receipt(**self.ids)).evidence.result, 'failed')
        self.broker.start_quoted.assert_awaited_once()
        self.broker.receipt.assert_awaited_once()

    async def test_completed_receipt_is_never_downgraded(self):
        evidence = ProbeEvidence('bscheker-tcp', 'bridge', 'МТС', 'szfo', 'failed', self.now)
        self.broker.start_quoted.return_value = ProbeOutcome('job', 'done', evidence)
        await self.session.quote(**self.ids, selected_target_id='bridge')
        await self.session.start(**self.ids)
        with self.assertRaises(ProbeError): await self.session.receipt(**self.ids)
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'done')
        self.broker.start_quoted.assert_awaited_once()

    async def test_timeout_remains_unresolved_and_receipt_never_restarts(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        self.broker.start_quoted.side_effect = ProbeError('timeout')
        with self.assertRaises(ProbeError): await self.session.start(**self.ids)
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'unknown')
        with self.assertRaises(ProbeError): await self.session.quote(**self.ids, selected_target_id='bridge')
        self.assertEqual((await self.session.receipt(**self.ids)).state, 'unknown')
        self.broker.start_quoted.assert_awaited_once()

    async def test_receipt_then_explicit_resume_does_not_start_a_new_job(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        self.broker.start_quoted.side_effect = ProbeError('timeout')
        with self.assertRaises(ProbeError): await self.session.start(**self.ids)
        with self.assertRaises(ProbeError): await self.session.resume(**self.ids)
        await self.session.receipt(**self.ids)
        evidence = ProbeEvidence('bscheker-tcp', 'bridge', 'МТС', 'szfo', 'passed', self.now)
        self.broker.resume.return_value = ProbeOutcome('job', 'done', evidence)
        self.assertEqual((await self.session.resume(**self.ids)).state, 'done')
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'done')
        self.broker.start_quoted.assert_awaited_once()
        self.broker.resume.assert_awaited_once()

    async def test_concurrent_recovery_is_blocked_and_receipt_does_not_unlock_it(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        await self.session.start(**self.ids)
        started, release = asyncio.Event(), asyncio.Event()
        async def slow(*args, **kwargs):
            started.set()
            await release.wait()
            return ProbeOutcome('job', 'unknown')
        self.broker.resume.side_effect = slow
        first = asyncio.create_task(self.session.resume(**self.ids))
        await started.wait()
        with self.assertRaises(ProbeError): await self.session.resume(**self.ids)
        await self.session.receipt(**self.ids)
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'recovering')
        release.set()
        await first
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'unknown')

    async def test_recovery_claim_from_crashed_worker_expires_safely(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        await self.session.start(**self.ids)
        self.tickets.doc['probe_session']['state'] = 'recovering'
        self.tickets.doc['probe_session']['recovery_started_at'] = self.now
        with self.assertRaises(ProbeError): await self.session.resume(**self.ids)
        self.now += timedelta(minutes=5, seconds=1)
        self.assertEqual((await self.session.resume(**self.ids)).state, 'unknown')

    async def test_concurrent_quotes_do_not_overwrite_pending_session(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def slow(*args, **kwargs):
            started.set()
            await release.wait()
            return BrokerQuote('valid-quote', 'bridge', 'СЗФО', 20)
        self.broker.quote.side_effect = slow
        first = asyncio.create_task(self.session.quote(**self.ids, selected_target_id='bridge'))
        await started.wait()
        with self.assertRaises(ProbeError): await self.session.quote(**self.ids, selected_target_id='bridge')
        release.set()
        self.assertEqual((await first).state, 'ready')

    async def test_expired_quote_and_old_free_preview_can_be_replaced(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        self.now += timedelta(seconds=61)
        with self.assertRaises(ProbeError): await self.session.start(**self.ids)
        self.assertEqual((await self.session.quote(**self.ids, selected_target_id='bridge')).state, 'ready')

    async def test_wrong_staff_or_closed_ticket_never_calls_provider(self):
        with self.assertRaises(ProbeError):
            await self.session.quote(**(self.ids | {'staff_id': 6}), selected_target_id='bridge')
        self.tickets.doc['status'] = 'closed'
        with self.assertRaises(ProbeError): await self.session.quote(**self.ids, selected_target_id='bridge')
        self.broker.quote.assert_not_awaited()

    async def test_ticket_closed_during_probe_does_not_return_a_postable_result(self):
        await self.session.quote(**self.ids, selected_target_id='bridge')
        async def closes_ticket(*args, **kwargs):
            self.tickets.doc['status'] = 'closed'
            evidence = ProbeEvidence('bscheker-tcp', 'bridge', 'МТС', 'szfo', 'passed', self.now)
            return ProbeOutcome('job', 'done', evidence)
        self.broker.start_quoted.side_effect = closes_ticket
        with self.assertRaises(ProbeError): await self.session.start(**self.ids)
        self.assertEqual(self.tickets.doc['probe_session']['state'], 'starting')


if __name__ == '__main__': unittest.main()
