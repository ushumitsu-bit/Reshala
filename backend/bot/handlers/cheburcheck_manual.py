"""Staff-only, manual Cheburcheck list lookup; regional probes are not started."""
from __future__ import annotations

import logging
import math
import os
import re
import time
from urllib.parse import urlencode

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from diagnostics.probe_selection import PanelHostSource
from utils.db_config import get_db, get_settings, get_support_group_id
from utils.support_common import check_access, get_support_chat_ids

logger = logging.getLogger(__name__)
_last_run = {}
_PAGE_SIZE = 8


def _authorized(query, client_id):
    message = query.message
    if (os.environ.get('CHEBURCHECK_MANUAL_ENABLED') != '1' or not check_access(query.from_user.id)
            or client_id <= 0 or not message or not message.message_thread_id
            or message.chat.id not in get_support_chat_ids(get_support_group_id())):
        return False
    db = get_db()
    return bool(db is not None and db.tickets.find_one({
        'client_id': client_id, 'support_chat_id': message.chat.id, 'topic_id': message.message_thread_id,
        'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}}, {'_id': 1}))


async def handle_cheburcheck(query, client_id, action):
    if not _authorized(query, client_id):
        await query.answer('Доступно сотруднику в открытом тикете поддержки.', show_alert=True)
        return
    await query.answer('Загружаю…')
    try:
        cfg = get_settings()
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            source = PanelHostSource(cfg.get('remnawave_api_url'), cfg.get('remnawave_api_token'), client)
            hosts = await source.get(None)
            if action == 'ch_menu' or re.fullmatch(r'chp\d{1,3}', action):
                page = 0 if action == 'ch_menu' else int(action[3:])
                pages = max(1, math.ceil(len(hosts) / _PAGE_SIZE))
                if page >= pages:
                    raise ValueError('invalid page')
                rows = [[InlineKeyboardButton(h.name[:52], callback_data=f'sup_act:{client_id}:chh{h.alias}')]
                        for h in hosts[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE]]
                nav = []
                if page:
                    nav.append(InlineKeyboardButton('◀️ Назад', callback_data=f'sup_act:{client_id}:chp{page-1}'))
                if page + 1 < pages:
                    nav.append(InlineKeyboardButton('Дальше ▶️', callback_data=f'sup_act:{client_id}:chp{page+1}'))
                if nav:
                    rows.append(nav)
                if not rows:
                    await query.message.reply_text('Нет доступных хостов для проверки.')
                    return
                await query.message.reply_text(f'🔎 Cheburcheck: выберите хост ({page+1}/{pages}).\n'
                    'Будет проверен адрес по спискам. Для карты регионов используйте сайт.',
                    reply_markup=InlineKeyboardMarkup(rows))
                return
            match = re.fullmatch(r'chh(h[0-9a-f]{16})', action)
            choices = [host for host in hosts if match and host.alias == match.group(1)]
            if len(choices) != 1:
                raise ValueError('host changed')
            host = choices[0]
            now = time.monotonic()
            for key, stamp in list(_last_run.items()):
                if now - stamp >= 30:
                    _last_run.pop(key, None)
            key = (query.message.chat.id, query.message.message_thread_id)
            if key in _last_run or len(_last_run) >= 2048:
                await query.message.reply_text('Повторите проверку через 30 секунд.')
                return
            _last_run[key] = now
            response = await client.get('https://cheburcheck.ru/api/v1/check',
                                        params={'target': host.target.address}, timeout=15)
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict) or type(result.get('blocked')) is not bool:
                raise ValueError('invalid provider response')
            if not _authorized(query, client_id):
                return
            state = 'Найдено совпадение в списках блокировок.' if result['blocked'] else 'Совпадений в проверенных списках не найдено.'
            url = 'https://cheburcheck.ru/check?' + urlencode({'target': host.target.address})
            markup = InlineKeyboardMarkup([[InlineKeyboardButton('🌍 Открыть карту Cheburcheck', url=url)]])
            await query.message.reply_text(f'🔎 Cheburcheck · {host.name}\nАдрес: {host.target.address}\n{state}\n'
                'Это проверка по спискам, не проверка подключения или VPN. '
                'Региональные сканеры в боте пока не подключены.', reply_markup=markup)
    except Exception as exc:
        logger.warning('Cheburcheck manual lookup failed: %s', type(exc).__name__)
        await query.message.reply_text('Не удалось получить результат Cheburcheck. Попробуйте позже.')
