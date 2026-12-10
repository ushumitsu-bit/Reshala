"""One staff-only manual paid test; no action from customer or AI text."""
from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from diagnostics.broker_client import RemoteProbeBroker
from diagnostics.manual_probe_pilot import ManualPilotProbe, TARGET, TARGET_ID
from diagnostics.probe_jobs import ProbeError
from diagnostics.ticket_probe_session import TicketProbeSession
from utils.db_config import get_db, get_support_group_id
from utils.support_common import check_access, get_support_chat_ids

logger = logging.getLogger(__name__)


def pilot_enabled():
    return os.environ.get('BSCHEKER_PILOT_ENABLED') == '1'


def _session(context):
    data = context.application.bot_data
    if 'bscheker_pilot' not in data:
        token = Path('/data/bscheker-pilot/token').read_text(encoding='ascii').strip()
        client = httpx.AsyncClient(trust_env=False)
        remote = RemoteProbeBroker(project='saccess', token=token,
                                   base_url='http://127.0.0.1:18123', client=client)
        adapter = ManualPilotProbe(project='saccess', db=get_db(), is_staff=check_access, broker=remote,
            targets={TARGET_ID: TARGET}, catalog=[], allowed_chat_ids=set(get_support_chat_ids(get_support_group_id())))
        data['bscheker_pilot'] = TicketProbeSession(adapter)
    return data['bscheker_pilot']


def _ids(query, client_id):
    message = query.message
    if (not pilot_enabled() or not check_access(query.from_user.id) or not message
            or message.chat.id not in get_support_chat_ids(get_support_group_id())
            or not message.message_thread_id):
        raise ProbeError('support access required')
    return {'staff_id': query.from_user.id, 'client_id': client_id,
            'chat_id': message.chat.id, 'ticket_id': message.message_thread_id}


def _recovery_markup(client_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton('🔎 Проверить результат',
        callback_data=f'sup_act:{client_id}:bs_result')]])


def _bind_verified_legacy_ticket(query, context, session, ids):
    """Bind only a unique open legacy ticket after a click on its own bot card."""
    message = query.message
    sender = getattr(getattr(message, 'from_user', None), 'id', None)
    bot_id = getattr(context.bot, 'id', None)
    if (type(bot_id) is not int or sender != bot_id
            or getattr(message, 'forward_origin', None) is not None
            or getattr(message, 'forward_date', None) is not None):
        return False
    selector = {'client_id': ids['client_id'], 'topic_id': ids['ticket_id'],
                'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}}
    tickets = session.adapter.db.tickets
    matches = list(tickets.find(selector, {'_id': 1, 'support_chat_id': 1}).limit(2))
    if len(matches) != 1 or 'support_chat_id' in matches[0]:
        return False
    selector.update({'_id': matches[0]['_id'], 'support_chat_id': {'$exists': False}})
    updated = tickets.update_one(selector, {'$set': {'support_chat_id': ids['chat_id']}})
    return updated.modified_count == 1


def _result_text(result):
    if result.state == 'done' and result.evidence:
        verdict = 'прошла' if result.evidence.result == 'passed' else 'не прошла'
        reused = ' Использован недавний результат; повторного списания не было.' if result.reused else ''
        return (f'📡 TCP-проверка МТС · ПФО {verdict}.{reused}\n'
                'Цель: вход Germany LTE (160.5.219.230:8456). Проверена одна точка провайдера; '
                'VPN-туннель, конкретный город и устройство клиента не проверялись.')
    return ('⏳ Результат пока не подтверждён. Повторно платный запрос не отправлялся. '
            'Проверьте результат позднее; если он неизвестен, нужна ручная сверка.')


async def handle_pilot(query, context, client_id, action):
    try:
        ids = _ids(query, client_id)
        session = _session(context)
        try:
            session.adapter._active_ticket(**ids)
        except ProbeError:
            if not _bind_verified_legacy_ticket(query, context, session, ids):
                raise
            session.adapter._active_ticket(**ids)
    except (OSError, ValueError, ProbeError, TypeError, AttributeError):
        await query.answer('Нужен доступ и открытый тикет с подтверждённым чатом.', show_alert=True)
        return

    if action == 'bs_quote':
        await query.answer('Уточняю доступность точки и цену…')
        try:
            result = await session.quote(**ids, selected_target_id=TARGET_ID)
        except Exception:
            logger.warning('BSCHEKER pilot quote unavailable')
            await query.message.reply_text('Не удалось получить цену или точка недоступна. Списание не выполнялось.')
            return
        cost = result.quote.cost_kopeks
        markup = InlineKeyboardMarkup([[InlineKeyboardButton('✅ Подтвердить платную проверку',
                       callback_data=f'sup_act:{client_id}:bs_start')]])
        await query.message.reply_text(
            f'📡 Тест: МТС · ПФО → вход Germany LTE (160.5.219.230:8456)\n'
            f'Стоимость: {cost / 100:.2f} ₽. Оценка действует 60 секунд.\n'
            'Проверка одной точки, без проверки VPN-туннеля или конкретного города.', reply_markup=markup)
        return

    if action == 'bs_start':
        await query.answer('Запускаю проверку…')
        async def run():
            try:
                result = await session.start(**ids)
                # Do not publish into a ticket that was closed during the call.
                session.adapter._active_ticket(**ids)
                await query.message.reply_text(_result_text(result),
                    reply_markup=None if result.state == 'done' else _recovery_markup(client_id))
            except Exception as exc:
                logger.warning('BSCHEKER pilot start failed or outcome unknown: %s', type(exc).__name__)
                try:
                    session.adapter._active_ticket(**ids)
                    result = await session.receipt(**ids)
                    if result.state == 'done' and result.evidence:
                        session.adapter._active_ticket(**ids)
                        await query.message.reply_text(_result_text(result))
                        return
                except Exception:
                    pass
                try:
                    session.adapter._active_ticket(**ids)
                    await query.message.reply_text('Результат не подтверждён. Не запускайте проверку повторно до сверки.',
                                                   reply_markup=_recovery_markup(client_id))
                except Exception:
                    pass
        context.application.create_task(run())
        return

    if action == 'bs_result':
        await query.answer('Проверяю сохранённый результат…')
        try:
            result = await session.receipt(**ids)
            session.adapter._active_ticket(**ids)
            await query.message.reply_text(_result_text(result),
                reply_markup=None if result.state == 'done' else _recovery_markup(client_id))
        except Exception:
            logger.warning('BSCHEKER pilot receipt unavailable')
            await query.message.reply_text('Результат не найден или ещё обрабатывается. Новая платная проверка не отправлена.')
