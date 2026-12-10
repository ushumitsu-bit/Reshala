import os
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

from bot.handlers import auto_probe_runner as runner
from diagnostics.auto_probe_policy import AutoChoice
from diagnostics.core import ProbeEvidence
from diagnostics.probe_jobs import ProbeOutcome


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.choice = AutoChoice('habcdefabcdefabcd_u12345678', 'Germany LTE', 'МТС', 'ПФО')
        self.evidence = ProbeEvidence('bscheker-tcp', 'habcdefabcdefabcd', 'МТС', 'pfo', 'failed',
                                      datetime.now(timezone.utc))
        self.tickets = types.SimpleNamespace(find_one=Mock(return_value={'status': 'open'}))
        self.engine = types.SimpleNamespace(run=AsyncMock(return_value=('done', self.choice,
            ProbeOutcome('job', 'done', self.evidence))),
            adapter=types.SimpleNamespace(db=types.SimpleNamespace(tickets=self.tickets), allowed_chat_ids={-99}))
        self.bot = types.SimpleNamespace(send_message=AsyncMock())
        self.context = types.SimpleNamespace(bot=self.bot, application=types.SimpleNamespace(create_task=Mock()))
        self.ids = {'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        self.patcher = patch.object(runner, '_engine', return_value=self.engine)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def test_result_is_sent_to_the_same_ticket_and_active_client(self):
        await runner._run(self.context, **self.ids)
        self.assertEqual(self.bot.send_message.await_count, 2)
        group, client = self.bot.send_message.await_args_list
        self.assertEqual((group.kwargs['chat_id'], group.kwargs['message_thread_id']), (-99, 7))
        self.assertEqual(client.kwargs['chat_id'], 123)
        self.assertIn('не ответил', client.kwargs['text'])
        self.assertIn('VPN-туннель', client.kwargs['text'])

    async def test_closed_or_taken_over_ticket_is_not_sent_to_client(self):
        self.tickets.find_one.side_effect = [{'status': 'open'}, None]
        await runner._run(self.context, **self.ids)
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'], -99)
        self.bot.send_message.reset_mock()
        self.tickets.find_one.side_effect = None
        self.tickets.find_one.return_value = None
        await runner._run(self.context, **self.ids)
        self.bot.send_message.assert_not_awaited()

    async def test_unknown_does_not_send_client_or_retry(self):
        self.engine.run.return_value = ('unknown', self.choice, None)
        await runner._run(self.context, **self.ids)
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn('не подтверждён', self.bot.send_message.await_args.kwargs['text'])

    async def test_unavailable_point_explains_no_check_or_diagnosis(self):
        self.engine.run.return_value = ('point_unavailable', AutoChoice('', '', 'МТС', 'СЗФО'), None)
        await runner._run(self.context, **self.ids)
        self.assertEqual(self.bot.send_message.await_count, 2)
        text = self.bot.send_message.await_args.kwargs['text']
        self.assertIn('МТС · СЗФО', text)
        self.assertIn('не выполнялась', text)

    async def test_mismatched_evidence_is_never_delivered(self):
        bad = ProbeEvidence('bscheker-tcp', 'other-host', 'МТС', 'pfo', 'passed', datetime.now(timezone.utc))
        self.engine.run.return_value = ('done', self.choice, ProbeOutcome('job', 'done', bad))
        await runner._run(self.context, **self.ids)
        self.bot.send_message.assert_not_awaited()

    def test_feature_flag_is_off_by_default(self):
        with patch.dict(os.environ, {'BSCHEKER_AUTO_ENABLED': '0'}):
            runner.schedule(self.context, **self.ids)
        self.context.application.create_task.assert_not_called()

    async def test_only_confirmed_active_subscription_without_exhausted_traffic_passes(self):
        def result(*codes):
            return types.SimpleNamespace(findings=[types.SimpleNamespace(code=code) for code in codes])
        with patch.object(runner, 'get_settings', return_value={}), \
             patch.object(runner, 'diagnose_ticket', new=AsyncMock(return_value=result('subscription_active'))) as check:
            self.assertTrue(await runner._subscription_ready(123))
            check.return_value = result('subscription_active', 'traffic_threshold')
            self.assertFalse(await runner._subscription_ready(123))
            check.return_value = result('profile_not_found')
            self.assertFalse(await runner._subscription_ready(123))
            check.side_effect = RuntimeError('private exception')
            self.assertFalse(await runner._subscription_ready(123))


if __name__ == '__main__': unittest.main()
