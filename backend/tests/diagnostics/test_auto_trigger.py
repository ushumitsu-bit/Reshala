import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot.handlers import auto_probe_runner, support_client


class AutoTriggerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = types.SimpleNamespace(text='Germany LTE не работает на МТС в ПФО', caption=None,
            photo=None, video=None, document=None, voice=None, video_note=None, sticker=None, audio=None,
            animation=None, reply_text=AsyncMock())
        self.user = types.SimpleNamespace(id=123, username='test', first_name='test')
        self.update = types.SimpleNamespace(message=self.message, effective_user=self.user)
        bot = types.SimpleNamespace(send_message=AsyncMock(), edit_forum_topic=AsyncMock())
        app = types.SimpleNamespace(bot_data={'support_topic_by_client': {123: {'message_thread_id': 7}}})
        self.ctx = types.SimpleNamespace(bot=bot, application=app, user_data={'topic_id': 7})
        self.ticket = {'client_id': 123, 'topic_id': 7, 'status': 'open', 'ai_disabled': False}
        db = types.SimpleNamespace(tickets=types.SimpleNamespace(find_one=Mock(return_value=self.ticket),
                                                                  update_one=Mock()))
        self.schedule = Mock()
        self.patches = [patch.object(support_client, 'get_settings', return_value={}),
            patch.object(support_client, 'get_db', return_value=db),
            patch.object(support_client, 'get_support_group_id', return_value=-99),
            patch.object(support_client, 'detect_subscription_link', return_value=None),
            patch.object(support_client, 'forward_media_to_support', new=AsyncMock(return_value=(None, None))),
            patch.object(support_client, 'get_ai_reply', new=AsyncMock(return_value='Уточняю проблему.')),
            patch.object(support_client, 'should_escalate', return_value=False),
            patch.object(auto_probe_runner, 'schedule', self.schedule)]
        for item in self.patches: item.start()
        self.addCleanup(lambda: [item.stop() for item in self.patches])

    async def test_normal_client_reply_schedules_exact_ticket(self):
        await support_client.handle_client_message(self.update, self.ctx)
        self.schedule.assert_called_once_with(self.ctx, client_id=123, chat_id=-99, ticket_id=7)

    async def test_escalation_is_rechecked_before_payment_and_disabled_ai_never_schedules(self):
        support_client.should_escalate.return_value = True
        await support_client.handle_client_message(self.update, self.ctx)
        self.schedule.assert_called_once()
        self.schedule.reset_mock()
        self.ticket['ai_disabled'] = True
        support_client.should_escalate.return_value = False
        await support_client.handle_client_message(self.update, self.ctx)
        self.schedule.assert_not_called()

    async def test_globally_disabled_ai_never_schedules(self):
        support_client.get_settings.return_value = {'ai_enabled': False}
        await support_client.handle_client_message(self.update, self.ctx)
        self.schedule.assert_not_called()
