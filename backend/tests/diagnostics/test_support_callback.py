"""Exercise the staged handler with fakes inside the production bot image."""
import importlib.util
from pathlib import Path
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

manager = load('staged_manager', str(Path(__file__).resolve().parents[2] / 'bot/handlers/support_manager.py'))
keyboard = load('staged_keyboard', str(Path(__file__).resolve().parents[2] / 'bot/keyboards/__init__.py'))


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        manager._diagnostic_last_run.clear()
        self.message = types.SimpleNamespace(chat=types.SimpleNamespace(id=99), message_thread_id=7,
                                             reply_text=AsyncMock())
        self.query = types.SimpleNamespace(data='sup_act:123:diagnose', from_user=types.SimpleNamespace(id=5),
                                           message=self.message, answer=AsyncMock())
        self.update = types.SimpleNamespace(callback_query=self.query)
        self.db = types.SimpleNamespace(tickets=types.SimpleNamespace(find_one=Mock(return_value={'_id': 1})))
        self.result = types.SimpleNamespace(public_text=lambda: 'Панель показывает активную подписку.')
        self.diagnose = AsyncMock(return_value=self.result)
        self.patches = [patch.object(manager, 'check_access', return_value=True),
                        patch.object(manager, 'get_support_group_id', return_value=99),
                        patch.object(manager, 'get_support_chat_ids', return_value={99}),
                        patch.object(manager, 'get_db', return_value=self.db),
                        patch.object(manager, 'get_settings', return_value={}),
                        patch.object(manager, 'diagnose_ticket', self.diagnose)]
        for item in self.patches: item.start()
        self.addCleanup(lambda: [item.stop() for item in self.patches])

    async def test_authorized_open_ticket_and_cooldown(self):
        await manager.support_action_callback(self.update, None)
        self.diagnose.assert_awaited_once()
        self.message.reply_text.assert_awaited_once()
        self.assertIn('активную подписку', self.message.reply_text.await_args.args[0])
        selector = self.db.tickets.find_one.call_args.args[0]
        self.assertEqual(selector['client_id'], 123)
        self.assertEqual(selector['topic_id'], 7)
        await manager.support_action_callback(self.update, None)
        self.diagnose.assert_awaited_once()

    async def test_denies_nonstaff_wrong_chat_and_closed_ticket(self):
        for scenario in ('nonstaff', 'wrong_chat', 'closed'):
            manager._diagnostic_last_run.clear()
            manager.check_access.return_value = scenario != 'nonstaff'
            self.message.chat.id = 1 if scenario == 'wrong_chat' else 99
            self.db.tickets.find_one.return_value = None if scenario == 'closed' else {'_id': 1}
            await manager.support_action_callback(self.update, None)
        self.diagnose.assert_not_awaited()
        self.message.reply_text.assert_not_awaited()

    async def test_closed_while_running_does_not_post_result(self):
        self.db.tickets.find_one.side_effect = [{'_id': 1}, None]
        await manager.support_action_callback(self.update, None)
        self.message.reply_text.assert_not_awaited()

    async def test_error_does_not_leak_details(self):
        self.diagnose.side_effect = RuntimeError('secret')
        await manager.support_action_callback(self.update, None)
        self.assertNotIn('secret', self.message.reply_text.await_args.args[0])

    def test_button_is_available_for_unknown_user(self):
        markup = keyboard.build_support_keyboard(123, {}, {}, True)
        callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn('sup_act:123:diagnose', callbacks)


if __name__ == '__main__': unittest.main()
