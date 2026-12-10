import os
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot.handlers import cheburcheck_manual as manual
from bot.keyboards import build_support_keyboard
from diagnostics.bscheker_preview import Target
from diagnostics.probe_selection import HostOption, host_alias


class ManualTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        manual._last_run.clear()
        self.message = types.SimpleNamespace(chat=types.SimpleNamespace(id=-99), message_thread_id=7,
                                             reply_text=AsyncMock())
        self.query = types.SimpleNamespace(message=self.message, from_user=types.SimpleNamespace(id=5),
                                           answer=AsyncMock())
        self.target = Target('example.com', 443)
        self.host = HostOption(host_alias('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', self.target), 'Host', self.target)
        self.source = types.SimpleNamespace(get=AsyncMock(return_value=[self.host]))
        self.response = Mock()
        self.response.json.return_value = {'blocked': False}
        self.client = types.SimpleNamespace(get=AsyncMock(return_value=self.response))
        context = AsyncMock()
        context.__aenter__.return_value = self.client
        patches = [patch.object(manual, '_authorized', return_value=True),
                   patch.object(manual, 'get_settings', return_value={}),
                   patch.object(manual, 'PanelHostSource', return_value=self.source),
                   patch.object(manual.httpx, 'AsyncClient', return_value=context)]
        for item in patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in patches])

    async def test_menu_does_not_run_provider_check(self):
        await manual.handle_cheburcheck(self.query, 123, 'ch_menu')
        self.client.get.assert_not_awaited()
        button = self.message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertTrue(button.callback_data.endswith('chh' + self.host.alias))

    async def test_check_is_static_and_does_not_claim_connection_works(self):
        await manual.handle_cheburcheck(self.query, 123, 'chh' + self.host.alias)
        self.client.get.assert_awaited_once()
        self.assertEqual(self.client.get.await_args.kwargs['params'], {'target': 'example.com'})
        text = self.message.reply_text.await_args.args[0]
        self.assertIn('по спискам', text)
        self.assertIn('не проверка подключения', text)
        self.assertIn('пока не подключены', text)
        self.assertIn('target=example.com', self.message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].url)

    async def test_repeat_is_throttled(self):
        await manual.handle_cheburcheck(self.query, 123, 'chh' + self.host.alias)
        await manual.handle_cheburcheck(self.query, 123, 'chh' + self.host.alias)
        self.client.get.assert_awaited_once()

    async def test_invalid_or_expired_host_never_calls_provider(self):
        await manual.handle_cheburcheck(self.query, 123, 'chh' + 'h' + '0' * 16)
        self.client.get.assert_not_awaited()

    async def test_denied_staff_cannot_fetch_catalogue_or_provider(self):
        with patch.object(manual, '_authorized', return_value=False):
            await manual.handle_cheburcheck(self.query, 123, 'ch_menu')
        self.source.get.assert_not_awaited()
        self.client.get.assert_not_awaited()

    def test_feature_disabled_by_default(self):
        with patch.dict(os.environ, {'CHEBURCHECK_MANUAL_ENABLED': '0'}):
            buttons = build_support_keyboard(123).inline_keyboard
        self.assertFalse(any('Cheburcheck' in button.text for row in buttons for button in row))


class AccessTests(unittest.TestCase):
    def test_requires_matching_open_ticket_and_staff(self):
        query = types.SimpleNamespace(from_user=types.SimpleNamespace(id=5),
                                      message=types.SimpleNamespace(chat=types.SimpleNamespace(id=-99), message_thread_id=7))
        tickets = types.SimpleNamespace(find_one=Mock(return_value={'_id': 1}))
        with patch.dict(os.environ, {'CHEBURCHECK_MANUAL_ENABLED': '1'}), \
             patch.object(manual, 'check_access', return_value=True), \
             patch.object(manual, 'get_support_group_id', return_value=-99), \
             patch.object(manual, 'get_support_chat_ids', return_value={-99}), \
             patch.object(manual, 'get_db', return_value=types.SimpleNamespace(tickets=tickets)):
            self.assertTrue(manual._authorized(query, 123))
            selector = tickets.find_one.call_args.args[0]
            self.assertEqual(selector['support_chat_id'], -99)
            self.assertEqual(selector['topic_id'], 7)
            tickets.find_one.return_value = None
            self.assertFalse(manual._authorized(query, 123))


if __name__ == '__main__':
    unittest.main()
