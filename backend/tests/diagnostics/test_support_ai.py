"""Exercise the modified AI handler without network, database or Telegram."""
import importlib.util
from pathlib import Path
import os
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

spec = importlib.util.spec_from_file_location('staged_client', str(Path(__file__).resolve().parents[2] / 'bot/handlers/support_client.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class AIIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = types.SimpleNamespace(user_data={'user_context': 'cached', 'topic_id': 7,
            'user_data_raw': {}, 'balance_data': {}})
        self.chat = Mock(return_value='Пожалуйста, уточните сеть.')
        self.incident = AsyncMock(return_value='ПРОВЕРЕННЫЙ КОНТЕКСТ')
        self.patches = [patch.object(module, 'get_db', return_value=object()),
                        patch.object(module, 'get_settings', return_value={'ai_enabled': True}),
                        patch.object(module, 'AIProviderManager', return_value=types.SimpleNamespace(chat=self.chat)),
                        patch.object(module, 'format_user_context', return_value='profile'),
                        patch.object(module, 'build_knowledge_context', return_value='kb'),
                        patch.object(module, 'build_system_prompt', return_value='system'),
                        patch.object(module, 'ticket_context', self.incident)]
        for p in self.patches: p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    async def test_context_is_added_only_to_system_message(self):
        reply = await module.get_ai_reply(self.ctx, 'VPN не работает', 123)
        self.assertIn('уточните', reply)
        messages = self.chat.call_args.args[0]
        self.assertIn('не доказывает причину ошибки', messages[0]['content'])
        self.assertIn('ПРОВЕРЕННЫЙ КОНТЕКСТ', messages[0]['content'])
        self.assertEqual(messages[-1]['content'], 'VPN не работает')
        self.assertEqual(self.incident.await_args.args[1:3], (123, 7))

    async def test_failed_context_leaves_existing_ai_flow_working(self):
        self.incident.side_effect = RuntimeError('secret')
        reply = await module.get_ai_reply(self.ctx, 'VPN не работает', 123)
        self.assertIn('уточните', reply)
        self.assertIn('не доказывает причину ошибки', self.chat.call_args.args[0][0]['content'])

    async def test_disabled_ai_does_not_run_diagnostics(self):
        module.get_settings.return_value = {'ai_enabled': False}
        self.assertIsNone(await module.get_ai_reply(self.ctx, 'VPN не работает', 123))
        self.incident.assert_not_awaited()
        self.chat.assert_not_called()


if __name__ == '__main__': unittest.main()
