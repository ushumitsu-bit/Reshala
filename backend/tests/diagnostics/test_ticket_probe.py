import types
import unittest
from unittest.mock import AsyncMock, Mock

from diagnostics.bscheker_preview import Target
from diagnostics.probe_jobs import ProbeError
from diagnostics.shared_probe_broker import BrokerQuote
from diagnostics.ticket_probe import TicketProbe


class TicketProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        history = [{'role': 'client', 'content': 'VPN не работает на мобильном, МТС в СПБ'}]
        self.db = types.SimpleNamespace(tickets=types.SimpleNamespace(find_one=Mock(return_value={'history': history})))
        self.broker = types.SimpleNamespace(
            quote=AsyncMock(return_value=BrokerQuote('fake-quote', 'bridge', 'СЗФО', 20)),
            start_quoted=AsyncMock(return_value=types.SimpleNamespace(state='done')),
            receipt=AsyncMock(return_value=types.SimpleNamespace(state='unknown')),
            resume=AsyncMock(return_value=types.SimpleNamespace(state='done')))
        self.catalog = [{'op_key': 'mts|szfo|on', 'operator': 'mts', 'region_code': 'szfo',
                         'dpi': 'on', 'probeable': True}]
        self.adapter = TicketProbe(project='devx', db=self.db, is_staff=lambda staff: staff == 5,
            broker=self.broker, targets={'bridge': Target('edge.example.com', 443)},
            catalog=self.catalog, allowed_chat_ids={-99})
        self.args = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}

    async def test_only_active_ticket_can_obtain_quote(self):
        result = await self.adapter.quote(**self.args, selected_target_id='bridge')
        self.assertEqual(result.state, 'ready')
        self.assertEqual(result.quote.district, 'СЗФО')
        query = self.db.tickets.find_one.call_args.args[0]
        self.assertEqual((query['client_id'], query['topic_id']), (123, 7))
        self.assertEqual(query['support_chat_id'], -99)
        self.assertEqual(query['status'], {'$ne': 'closed'})
        self.broker.quote.assert_awaited_once()

    async def test_wrong_staff_chat_or_closed_ticket_never_calls_broker(self):
        for changes in ({'staff_id': 6}, {'chat_id': -100}, {'client_id': 0}):
            with self.assertRaises(ProbeError):
                await self.adapter.quote(**(self.args | changes), selected_target_id='bridge')
        self.db.tickets.find_one.return_value = None
        with self.assertRaises(ProbeError):
            await self.adapter.quote(**self.args, selected_target_id='bridge')
        self.broker.quote.assert_not_awaited()

    async def test_non_boolean_staff_permission_fails_closed(self):
        self.adapter.is_staff = lambda staff: 'allowed'
        with self.assertRaises(ProbeError):
            await self.adapter.quote(**self.args, selected_target_id='bridge')
        self.broker.quote.assert_not_awaited()

    async def test_no_district_or_target_no_provider_call(self):
        self.adapter.catalog.clear()
        result = await self.adapter.quote(**self.args, selected_target_id='bridge')
        self.assertEqual(result.state, 'operator_district_unavailable')
        self.adapter.catalog = self.catalog
        result = await self.adapter.quote(**self.args, selected_target_id=None)
        self.assertEqual(result.state, 'verified_target_required')
        self.broker.quote.assert_not_awaited()

    async def test_closed_before_confirm_never_runs(self):
        self.db.tickets.find_one.return_value = None
        with self.assertRaises(ProbeError):
            await self.adapter.start_quoted(**self.args, quote_id='fake-quote')
        self.broker.start_quoted.assert_not_awaited()

    async def test_legacy_ticket_without_chat_binding_fails_closed(self):
        legacy = {'client_id': 123, 'topic_id': 7, 'status': 'open', 'history': []}
        self.db.tickets.find_one.side_effect = lambda query, projection: (
            legacy if legacy.get('support_chat_id') == query.get('support_chat_id') else None)
        with self.assertRaises(ProbeError):
            await self.adapter.quote(**self.args, selected_target_id='bridge')
        self.broker.quote.assert_not_awaited()

    async def test_recovery_rechecks_staff_and_active_chat_bound_ticket(self):
        self.assertEqual((await self.adapter.receipt(**self.args, selected_target_id='bridge',
                                                     quote_id='receipt')).state, 'unknown')
        self.assertEqual((await self.adapter.resume(**self.args, selected_target_id='bridge',
                                                    job_id='job')).state, 'done')
        self.db.tickets.find_one.return_value = None
        with self.assertRaises(ProbeError):
            await self.adapter.resume(**self.args, selected_target_id='bridge', job_id='job')
        self.broker.resume.assert_awaited_once()


if __name__ == '__main__': unittest.main()
