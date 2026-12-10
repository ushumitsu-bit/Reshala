from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.ticket_service import TicketService
from utils.support_common import confirmed_support_chat_id


def test_confirmed_chat_requires_telegram_return_and_known_support_group():
    message = SimpleNamespace(chat=SimpleNamespace(id=-1000000000123))
    assert confirmed_support_chat_id(message, -123) == -1000000000123
    assert confirmed_support_chat_id(message, -456) is None
    assert confirmed_support_chat_id(None, -123) is None
    assert confirmed_support_chat_id(SimpleNamespace(chat=SimpleNamespace(id=True)), -123) is None


@pytest.mark.asyncio
async def test_created_topic_records_its_own_chat_id():
    db = SimpleNamespace(tickets=SimpleNamespace(insert_one=MagicMock(return_value=SimpleNamespace(inserted_id='id'))))
    telegram = SimpleNamespace(create_forum_topic=AsyncMock(return_value=7), send_message=AsyncMock())
    svc = TicketService(db, telegram, support_group_id=-100123)
    with patch('services.ticket_service.build_support_header', return_value='header'):
        await svc.create_ticket(123, 'test', 'test', user_data={})
    record = db.tickets.insert_one.call_args.args[0]
    assert record['topic_id'] == 7
    assert record['support_chat_id'] == -100123


@pytest.mark.asyncio
async def test_failed_or_non_numeric_chat_is_never_guessed():
    for chat_id, topic in [('@example', 7), (-100123, None)]:
        db = SimpleNamespace(tickets=SimpleNamespace(insert_one=MagicMock(return_value=SimpleNamespace(inserted_id='id'))))
        telegram = SimpleNamespace(create_forum_topic=AsyncMock(return_value=topic), send_message=AsyncMock())
        svc = TicketService(db, telegram, support_group_id=chat_id)
        with patch('services.ticket_service.build_support_header', return_value='header'):
            await svc.create_ticket(123, 'test', 'test', user_data={})
        assert 'support_chat_id' not in db.tickets.insert_one.call_args.args[0]
