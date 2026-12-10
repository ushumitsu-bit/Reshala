"""Run one bounded diagnostic after a qualifying customer support message."""
from __future__ import annotations

import asyncio
import logging
import os

from bot.handlers.bscheker_pilot import _session
from bot.keyboards import client_keyboard
from diagnostics.auto_probe import AutoProbe, AutoSelectionProbe
from diagnostics.core import Case
from diagnostics.probe_selection import DISTRICTS
from diagnostics.support_adapter import diagnose_ticket
from utils.db_config import get_settings

logger = logging.getLogger(__name__)
_LIMIT = asyncio.Semaphore(2)


async def _subscription_ready(client_id):
    try:
        result = await asyncio.wait_for(diagnose_ticket(get_settings(), Case(telegram_id=client_id)), timeout=6)
        codes = {item.code for item in result.findings}
        return 'subscription_active' in codes and not codes.intersection(
            {'traffic_threshold', 'status_date_inconsistent', 'profile_ambiguous', 'panel_unavailable'})
    except Exception:
        return False


def _engine(context):
    data = context.application.bot_data
    if 'bscheker_auto' not in data:
        manual = _session(context).adapter
        adapter = AutoSelectionProbe(project=manual.project, db=manual.db, is_staff=lambda _: False,
            broker=manual.broker, targets={}, catalog=[], allowed_chat_ids=manual.allowed_chat_ids,
            host_source=manual.host_source, legacy_plans=manual.legacy_plans, subscription_check=_subscription_ready)
        data['bscheker_auto'] = AutoProbe(adapter, subscription_check=_subscription_ready)
    return data['bscheker_auto']


def schedule(context, *, client_id, chat_id, ticket_id):
    if os.environ.get('BSCHEKER_AUTO_ENABLED') != '1':
        return
    if (any(type(x) is not int or x <= 0 for x in (client_id, ticket_id))
            or type(chat_id) is not int or chat_id == 0):
        return
    context.application.create_task(_run(context, client_id=client_id, chat_id=chat_id, ticket_id=ticket_id))


async def _run(context, *, client_id, chat_id, ticket_id):
    if _LIMIT.locked():
        return
    try:
        engine = _engine(context)
        async with _LIMIT:
            state, choice, result = await engine.run(client_id=client_id, chat_id=chat_id, ticket_id=ticket_id)
    except Exception as exc:
        logger.warning('Automatic probe unavailable: %s', type(exc).__name__)
        return
    if state not in ('done', 'limit', 'unknown', 'point_unavailable') or choice is None:
        return
    base = {'client_id': client_id, 'support_chat_id': chat_id, 'topic_id': ticket_id,
            'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}}
    ticket = engine.adapter.db.tickets.find_one(base, {'status': 1, 'ai_disabled': 1})
    if not ticket or chat_id not in engine.adapter.allowed_chat_ids:
        return
    if state == 'done' and result and result.evidence:
        evidence = result.evidence
        if (evidence.target_id != choice.selection.split('_', 1)[0] or evidence.operator != choice.operator
                or DISTRICTS.get(evidence.region) != choice.district or evidence.result not in ('passed', 'failed')):
            logger.warning('Automatic probe evidence did not match selected facts')
            return
        verdict = 'доступен' if evidence.result == 'passed' else 'не ответил'
        cached = ' Использован недавний результат.' if result.reused else ''
        text = (f'📡 Автоматическая проверка: {choice.host_name[:120]} — {verdict} по TCP '
                f'с одной точки {choice.operator} · {choice.district}.{cached}\n'
                'Это не проверяет VPN-туннель, конкретный город, пинг или устройство клиента.')
    elif state == 'point_unavailable':
        text = (f'📡 Автоматическая проверка недоступна: у сервиса проверок сейчас нет доступной точки '
                f'{choice.operator} · {choice.district}. Проверка не выполнялась и причина сбоя не определена.')
    elif state == 'limit':
        text = '📡 Автоматическую сетевую проверку сейчас запустить нельзя: достигнут лимит или интервал. Нужна проверка специалистом.'
    else:
        text = '📡 Результат автоматической проверки не подтверждён. Повторный платный запрос не отправлялся; нужна сверка специалистом.'
    try:
        await context.bot.send_message(chat_id=chat_id, message_thread_id=ticket_id, text=text)
    except Exception as exc:
        logger.warning('Automatic probe support delivery failed: %s', type(exc).__name__)
    if state == 'unknown':
        return
    # A manager may have taken over or the customer may have closed the ticket
    # while the external test was running. Never send the result in that case.
    live = engine.adapter.db.tickets.find_one(base | {'ai_disabled': {'$ne': True},
        'status': {'$nin': ['closed', 'escalated', 'suspicious']}}, {'_id': 1})
    if not live:
        return
    try:
        await context.bot.send_message(chat_id=client_id, text=text, reply_markup=client_keyboard())
    except Exception as exc:
        logger.warning('Automatic probe client delivery failed: %s', type(exc).__name__)
