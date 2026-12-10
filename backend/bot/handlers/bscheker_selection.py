"""Bounded Telegram selection; all choices revalidated before spending."""
from __future__ import annotations

import logging
import math
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from diagnostics.probe_jobs import ProbeError
from diagnostics.probe_selection import DISTRICTS, OPERATORS, selection_id, unit_alias

logger = logging.getLogger(__name__)
_PAGE_SIZE = 8


def _callback(client_id, action):
    value = f'sup_act:{client_id}:{action}'
    if len(value.encode('utf-8')) > 64:
        raise ProbeError('callback too long')
    return value


async def handle_selection(query, session, ids, client_id, action):
    """Quote only after explicit host and available operator/district choice."""
    await query.answer('Загружаю варианты…')
    try:
        if action == 'bu':
            data = await session.adapter.broker.usage()
            await query.message.reply_text('📊 Общий лимит координатора DevX и S-Access\n'
                f'Сегодня: {data["daily_count"]}/{data["daily_limit"]} новых проверок.\n'
                f'За месяц: {data["monthly_count"]}/{data["monthly_limit"]} новых проверок.\n'
                f'Учтено или зарезервировано: {data["spent_kopeks"] / 100:.2f} ₽ '
                f'из {data["budget_kopeks"] / 100:.2f} ₽.\n'
                'Другие интеграции BSCHEKER здесь не учитываются.')
            return
        hosts, units = await session.adapter.choices(**ids)
        if action == 'bs_quote' or re.fullmatch(r'bp\d{1,3}', action):
            page = 0 if action == 'bs_quote' else int(action[2:])
            pages = max(1, math.ceil(len(hosts) / _PAGE_SIZE))
            if page >= pages:
                raise ProbeError('invalid page')
            rows = [[InlineKeyboardButton(host.name[:52], callback_data=_callback(client_id, 'bh' + host.alias))]
                    for host in hosts[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE]]
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton('◀️ Назад', callback_data=_callback(client_id, f'bp{page-1}')))
            if page + 1 < pages:
                nav.append(InlineKeyboardButton('Дальше ▶️', callback_data=_callback(client_id, f'bp{page+1}')))
            if nav:
                rows.append(nav)
            if not rows:
                await query.message.reply_text('Нет доступных TCP-хостов для проверки. Hysteria работает по UDP.')
                return
            rows.append([InlineKeyboardButton('📊 Лимит проверок', callback_data=_callback(client_id, 'bu'))])
            await query.message.reply_text(f'📡 Выберите хост для TCP-проверки ({page+1}/{pages}).\n'
                'UDP/Hysteria и служебные разделители не показаны.', reply_markup=InlineKeyboardMarkup(rows))
            return

        host_match = re.fullmatch(r'bh(h[0-9a-f]{16})', action)
        operator_match = re.fullmatch(r'bo(h[0-9a-f]{16})_([a-z0-9]{2,12})', action)
        point_match = re.fullmatch(r'bq(h[0-9a-f]{16})_(u[0-9a-f]{8})', action)
        match = host_match or operator_match or point_match
        if not match:
            raise ProbeError('invalid selection')
        host_id = match.group(1)
        eligible = [host for host in hosts if host.alias == host_id]
        if len(eligible) != 1:
            raise ProbeError('host changed or unavailable')
        host = eligible[0]
        available = [(unit, unit_alias(unit)) for unit, online in units if online
                     and unit.operator in OPERATORS.values() and unit.region in DISTRICTS]

        if host_match:
            rows = []
            for code, label in OPERATORS.items():
                if any(unit.operator == label for unit, _ in available):
                    rows.append([InlineKeyboardButton(label, callback_data=_callback(client_id, f'bo{host_id}_{code}'))])
            if not rows:
                await query.message.reply_text('Сейчас нет доступных точек операторов.')
                return
            await query.message.reply_text(f'Хост: {host.name}\nВыберите оператора:',
                                           reply_markup=InlineKeyboardMarkup(rows))
            return

        if operator_match:
            label = OPERATORS.get(operator_match.group(2))
            points = [(unit, short) for unit, short in available if unit.operator == label]
            if not label or not points:
                raise ProbeError('operator unavailable')
            shorts = [short for _, short in points]
            if len(set(shorts)) != len(shorts):
                raise ProbeError('ambiguous unit')
            points.sort(key=lambda pair: (DISTRICTS[pair[0].region], pair[0].identifier))
            rows = [[InlineKeyboardButton(DISTRICTS[unit.region], callback_data=_callback(client_id, f'bq{host_id}_{short}'))]
                    for unit, short in points]
            await query.message.reply_text(f'Хост: {host.name}\nОператор: {label}\nВыберите округ точки:',
                                           reply_markup=InlineKeyboardMarkup(rows))
            return

        points = [(unit, short) for unit, short in available if short == point_match.group(2)]
        if len(points) != 1:
            raise ProbeError('point unavailable or ambiguous')
        unit = points[0][0]
        result = await session.quote(**ids, selected_target_id=selection_id(host_id, unit))
        if result.state != 'ready' or result.quote is None:
            raise ProbeError('quote unavailable')
        # A confirmation references this quote, never whichever quote happens
        # to be current when an old Telegram button is pressed later.
        callback = _callback(client_id, 'bc' + result.quote.quote_id)
        markup = InlineKeyboardMarkup([[InlineKeyboardButton('✅ Подтвердить платную проверку', callback_data=callback)]])
        await query.message.reply_text(f'📡 Хост: {host.name}\n'
            f'Адрес: {host.target.address}:{host.target.port}\n'
            f'Точка: {unit.operator} · {DISTRICTS[unit.region]}\n'
            f'Стоимость: {result.quote.cost_kopeks / 100:.2f} ₽. Оценка действует 60 секунд.\n'
            'Это проверка TCP-подключения с одной точки, а не VPN-туннеля или пинга устройства.', reply_markup=markup)
    except Exception as exc:
        logger.warning('BSCHEKER selection unavailable: %s', type(exc).__name__)
        await query.message.reply_text('Не удалось получить выбранную цель или доступную точку. Списание не выполнялось.')
