"""One staff-only manual paid test; no action from customer or AI text."""
from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from diagnostics.broker_client import RemoteProbeBroker
from diagnostics.manual_probe_pilot import ManualPilotProbe, TARGET, TARGET_ID
from diagnostics.probe_jobs import ProbeError, ProbeLimitError
from diagnostics.probe_plan import ProbePlan
from diagnostics.probe_selection import DISTRICTS, PanelHostSource
from diagnostics.selection_probe import SelectionProbe
from diagnostics.ticket_probe_session import TicketProbeSession
from utils.db_config import get_db, get_settings, get_support_group_id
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
        legacy = ManualPilotProbe(project='saccess', db=get_db(), is_staff=check_access, broker=remote,
            targets={TARGET_ID: TARGET}, catalog=[], allowed_chat_ids=set(get_support_chat_ids(get_support_group_id())))
        cfg = get_settings()
        source = PanelHostSource(cfg.get('remnawave_api_url'), cfg.get('remnawave_api_token'), client)
        adapter = SelectionProbe(project='saccess', db=legacy.db, is_staff=check_access, broker=remote,
            targets={}, catalog=[], allowed_chat_ids=legacy.allowed_chat_ids, host_source=source,
            legacy_plans={TARGET_ID: legacy._plan(TARGET_ID)})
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


def _recovery_markup(client_id, quote_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton('🔎 Проверить результат',
        callback_data=f'sup_act:{client_id}:br{quote_id}')]])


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
        point = f'{result.evidence.operator} · {DISTRICTS.get(result.evidence.region, result.evidence.region)}'
        return (f'📡 TCP-проверка {point} {verdict}.{reused}\n'
                'Цель указана в предложении выше. Проверена одна точка провайдера; '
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

    if action == 'bs_quote' or action.startswith(('bp', 'bh', 'bo', 'bq', 'bu')):
        from .bscheker_selection import handle_selection
        await handle_selection(query, session, ids, client_id, action)
        return

    if action.startswith('bc'):
        quote_id = action[2:]
        await query.answer('Запускаю проверку…')
        async def run():
            try:
                result = await session.start(**ids, expected_quote_id=quote_id)
                # Do not publish into a ticket that was closed during the call.
                session.adapter._active_ticket(**ids)
                await query.message.reply_text(_result_text(result),
                    reply_markup=None if result.state == 'done' else _recovery_markup(client_id, quote_id))
            except ProbeLimitError:
                try:
                    session.adapter._active_ticket(**ids)
                    await query.message.reply_text('Лимит проверок или интервал для тикета достигнут. Нового списания нет.')
                except Exception:
                    pass
            except Exception as exc:
                logger.warning('BSCHEKER pilot start failed or outcome unknown: %s', type(exc).__name__)
                try:
                    session.adapter._active_ticket(**ids)
                    result = await session.receipt(**ids, expected_quote_id=quote_id)
                    if result.state == 'done' and result.evidence:
                        session.adapter._active_ticket(**ids)
                        await query.message.reply_text(_result_text(result))
                        return
                except Exception:
                    pass
                try:
                    session.adapter._active_ticket(**ids)
                    await query.message.reply_text('Результат не подтверждён. Не запускайте проверку повторно до сверки.',
                                                   reply_markup=_recovery_markup(client_id, quote_id))
                except Exception:
                    pass
        context.application.create_task(run())
        return

    if action == 'bs_result' or action.startswith('br'):
        await query.answer('Проверяю сохранённый результат…')
        try:
            if action == 'bs_result':
                ticket = session.adapter.db.tickets.find_one({'client_id': client_id, 'support_chat_id': ids['chat_id'],
                    'topic_id': ids['ticket_id'], 'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}},
                    {'probe_session': 1})
                saved = ticket.get('probe_session') if ticket else None
                if not isinstance(saved, dict) or saved.get('target_id') not in session.adapter.legacy_plans:
                    raise ProbeError('legacy receipt button expired')
                quote_id = saved.get('quote_id')
            else:
                quote_id = action[2:]
            result = await session.receipt(**ids, expected_quote_id=quote_id)
            session.adapter._active_ticket(**ids)
            await query.message.reply_text(_result_text(result),
                reply_markup=None if result.state == 'done' else _recovery_markup(client_id, quote_id))
        except Exception:
            logger.warning('BSCHEKER pilot receipt unavailable')
            await query.message.reply_text('Результат не найден или ещё обрабатывается. Новая платная проверка не отправлена.')
        return

    await query.answer('Кнопка устарела. Выберите хост и получите новую цену.', show_alert=True)
