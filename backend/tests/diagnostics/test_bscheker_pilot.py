import os
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

from bot.handlers import bscheker_pilot as pilot
from bot.keyboards import build_support_keyboard
from diagnostics.core import ProbeEvidence
from diagnostics.probe_jobs import ProbeError, ProbeOutcome
from diagnostics.shared_probe_broker import BrokerQuote
from diagnostics.ticket_probe import TicketQuote


class PilotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = types.SimpleNamespace(chat=types.SimpleNamespace(id=-99), message_thread_id=7,
                                             reply_text=AsyncMock())
        self.query = types.SimpleNamespace(from_user=types.SimpleNamespace(id=5), message=self.message,
                                           answer=AsyncMock())
        self.session = types.SimpleNamespace(adapter=types.SimpleNamespace(_active_ticket=Mock()),
            quote=AsyncMock(return_value=TicketQuote('ready', BrokerQuote('quote-id', pilot.TARGET_ID, 'ПФО', 20))),
            start=AsyncMock(return_value=ProbeOutcome('job', 'done', ProbeEvidence(
                'bscheker-tcp', pilot.TARGET_ID, 'МТС', 'pfo', 'failed', datetime.now(timezone.utc)))),
            receipt=AsyncMock(return_value=ProbeOutcome('job', 'unknown')))
        self.tasks = []
        def create_task(coro):
            self.tasks.append(coro)
        self.context = types.SimpleNamespace(application=types.SimpleNamespace(create_task=create_task))
        patches = [patch.dict(os.environ, {'BSCHEKER_PILOT_ENABLED': '1'}),
                   patch.object(pilot, 'check_access', return_value=True),
                   patch.object(pilot, 'get_support_group_id', return_value=-99),
                   patch.object(pilot, 'get_support_chat_ids', return_value={-99}),
                   patch.object(pilot, '_session', return_value=self.session)]
        for item in patches: item.start()
        self.addCleanup(lambda: [item.stop() for item in patches])

    async def test_quote_shows_cost_and_does_not_start_paid_request(self):
        await pilot.handle_pilot(self.query, self.context, 123, 'bs_quote')
        self.session.quote.assert_awaited_once()
        self.session.start.assert_not_awaited()
        text = self.message.reply_text.await_args.args[0]
        self.assertIn('0.20', text)
        self.assertIn('ПФО', text)
        self.assertIn('конкретного города', text)

    async def test_confirmation_schedules_exactly_one_start(self):
        await pilot.handle_pilot(self.query, self.context, 123, 'bs_start')
        self.session.start.assert_not_awaited()
        self.assertEqual(len(self.tasks), 1)
        await self.tasks.pop()
        self.session.start.assert_awaited_once()
        self.assertIn('не прошла', self.message.reply_text.await_args.args[0])

    async def test_duplicate_confirmation_displays_saved_result_without_restart(self):
        evidence = ProbeEvidence('bscheker-tcp', pilot.TARGET_ID, 'МТС', 'pfo', 'failed', datetime.now(timezone.utc))
        self.session.start.side_effect = ProbeError('already confirmed')
        self.session.receipt.return_value = ProbeOutcome('job', 'done', evidence, reused=True)
        await pilot.handle_pilot(self.query, self.context, 123, 'bs_start')
        await self.tasks.pop()
        self.session.receipt.assert_awaited_once()
        self.assertIn('не прошла', self.message.reply_text.await_args.args[0])
        self.assertNotIn('не подтверждён', self.message.reply_text.await_args.args[0])

    async def test_denies_wrong_chat_and_inactive_ticket(self):
        self.message.chat.id = -100
        await pilot.handle_pilot(self.query, self.context, 123, 'bs_quote')
        self.message.chat.id = -99
        self.session.adapter._active_ticket.side_effect = ProbeError('closed')
        await pilot.handle_pilot(self.query, self.context, 123, 'bs_quote')
        self.session.quote.assert_not_awaited()
        self.session.start.assert_not_awaited()

    async def test_receipt_lookup_does_not_start_a_paid_request(self):
        await pilot.handle_pilot(self.query, self.context, 123, 'bs_result')
        self.session.receipt.assert_awaited_once()
        self.session.start.assert_not_awaited()

    def test_button_is_gated(self):
        markup = build_support_keyboard(123)
        self.assertIn('sup_act:123:bs_quote', [b.callback_data for row in markup.inline_keyboard for b in row])
        with patch.dict(os.environ, {'BSCHEKER_PILOT_ENABLED': '0'}):
            markup = build_support_keyboard(123)
            self.assertNotIn('sup_act:123:bs_quote', [b.callback_data for row in markup.inline_keyboard for b in row])

    def test_legacy_ticket_binding_requires_unique_bot_authored_card(self):
        self.message.from_user = types.SimpleNamespace(id=42)
        self.context.bot = types.SimpleNamespace(id=42)
        self.session.adapter.db = types.SimpleNamespace(tickets=types.SimpleNamespace(
            find=Mock(return_value=types.SimpleNamespace(limit=Mock(return_value=[{'_id': 'one'}]))),
            update_one=Mock(return_value=types.SimpleNamespace(modified_count=1))))
        ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        self.assertTrue(pilot._bind_verified_legacy_ticket(self.query, self.context, self.session, ids))
        selector = self.session.adapter.db.tickets.update_one.call_args.args[0]
        self.assertEqual(selector['support_chat_id'], {'$exists': False})
        self.message.from_user.id = 99
        self.assertFalse(pilot._bind_verified_legacy_ticket(self.query, self.context, self.session, ids))
        self.message.from_user.id = 42
        self.session.adapter.db.tickets.find.return_value.limit.return_value = [{'_id': 'a'}, {'_id': 'b'}]
        self.assertFalse(pilot._bind_verified_legacy_ticket(self.query, self.context, self.session, ids))
