"""Conservative ticket-scoped facts for the support AI; no paid probes or sends."""
from __future__ import annotations

import asyncio
import re
import time

from .core import Case
from .support_adapter import diagnose_ticket

_LIMIT = asyncio.Semaphore(2)
_CACHE = {}
_TTL = 120

_ISSUE = re.compile(r'не\s+(?:работа\w*|подключ\w*|открыва\w*|груз\w*|загружа\w*|заход\w*)|ошибк\w*|проблем\w*|обрыв\w*|не\s+могу', re.I)
_CONNECTION = re.compile(r'vpn|впн|подключ\w*|соединен\w*|конфиг\w*|сервер\w*|интернет\w*|сети|сеть|wi[ -]?fi|вайф\w*|мобильн\w*|lte|[345]g|оператор\w*|инстаграм\w*|instagram|threads|тредс', re.I)
_MOBILE = re.compile(r'мобильн\w*|сотов\w*|\blte\b|\b[345]g\b|оператор\w*', re.I)
_WIFI = re.compile(r'wi[ -]?fi|вай[ -]?ф\w*', re.I)
_OPERATORS = {
    'МТС': re.compile(r'(?<!\w)(?:мтс|mts)(?!\w)', re.I),
    'Билайн': re.compile(r'(?<!\w)(?:билайн\w*|beeline)(?!\w)', re.I),
    'МегаФон': re.compile(r'(?<!\w)(?:мегафон\w*|megafon)(?!\w)', re.I),
    'Т2': re.compile(r'(?<!\w)(?:tele2|теле2|т2|t2)(?!\w)', re.I),
    'Yota': re.compile(r'(?<!\w)(?:йота|yota)(?!\w)', re.I),
}
_REGIONS = {
    'Москва': re.compile(r'(?<!\w)москв\w*', re.I),
    'Санкт-Петербург': re.compile(r'(?<!\w)(?:санкт[ -]?петербург\w*|петербург\w*|питер\w*|спб)(?!\w)', re.I),
}
_FINDINGS = {
    'subscription_active': 'Панель показывает активную подписку.',
    'expired': 'Панель показывает истёкший срок.',
    'limited': 'Панель показывает ограничение по трафику.',
    'disabled': 'Панель показывает отключённую подписку.',
    'traffic_remaining': 'По данным панели лимит трафика не исчерпан.',
    'traffic_unlimited': 'В панели у подписки не указан лимит трафика.',
    'traffic_threshold': 'Учтённый расход достиг лимита; состояние требует проверки.',
    'profile_not_found': 'Профиль по этому Telegram ID не найден; аккаунт покупки может отличаться.',
    'profile_ambiguous': 'Профилей несколько; нужный не определён.',
    'panel_unavailable': 'Панель не ответила; состояние подписки не определено.',
    'panel_not_configured': 'Доступ к панели не настроен.',
    'status_date_inconsistent': 'Статус и срок подписки требуют ручной проверки.',
}


def extract(history):
    """Use only bounded client messages and return allowlisted values, never raw text."""
    if not isinstance(history, list):
        return None
    messages = [m.get('content', '')[:500] for m in history[-12:]
                if isinstance(m, dict) and m.get('role') == 'client' and isinstance(m.get('content'), str)]
    text = ' '.join(messages).lower()
    if not _ISSUE.search(text) or not _CONNECTION.search(text):
        return None
    def mentioned(pattern):
        hits = list(pattern.finditer(text))
        if not hits:
            return False
        # A negated mention is ambiguous; do not turn it into a client fact.
        return any(not re.search(r'(?:не|кроме)\s*(?:в\s+)?$', text[max(0, hit.start() - 12):hit.start()])
                   for hit in hits)
    operators = [name for name, pattern in _OPERATORS.items() if mentioned(pattern)]
    regions = [name for name, pattern in _REGIONS.items() if mentioned(pattern)]
    mobile = bool(_MOBILE.search(text) or operators)
    wifi = bool(_WIFI.search(text))
    network = 'mobile' if mobile and not wifi else 'wifi' if wifi and not mobile else None
    return {'network': network, 'operator': operators[0] if len(operators) == 1 else None,
            'region': regions[0] if len(regions) == 1 else None}


def format_context(facts, codes):
    labels = {'mobile': 'мобильная сеть', 'wifi': 'Wi-Fi'}
    parts = ['Диагностика обращения: сведения о сети получены из сообщений клиента и могут быть неточны.']
    parts.append('Сеть: ' + labels.get(facts['network'], 'не уточнена или неоднозначна') + '.')
    parts.append('Оператор: ' + (facts['operator'] or 'не уточнён или неоднозначен') + '.')
    parts.append('Регион: ' + (facts['region'] or 'не уточнён или не распознан') + '.')
    parts.extend(_FINDINGS[code] for code in codes if code in _FINDINGS)
    if not codes:
        parts.append('Текущая проверка панели недоступна или не выполнялась.')
    parts.append('Данные панели могут быть неактуальны после изменения подписки. '
                 'Не утверждай, что VPN, устройство или сеть клиента проверены. '
                 'Если вопрос касается подключения, уточни недостающие данные по ситуации, '
                 'не более двух вопросов за раз; не спрашивай то, что уже ясно. '
                 'При неопределённости предложи помощь специалиста.')
    return '\n'.join(parts)


async def ticket_context(db, user_id, topic_id, settings):
    """Return context only for this user's active ticket; failures stay inconclusive."""
    if type(user_id) is not int or user_id <= 0 or type(topic_id) is not int or topic_id <= 0:
        return ''
    ticket = db.tickets.find_one({'client_id': user_id, 'topic_id': topic_id,
                                  'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}},
                                 {'history': {'$slice': -12}})
    facts = extract(ticket.get('history')) if ticket else None
    if facts is None:
        return ''
    now = time.monotonic()
    for key, value in list(_CACHE.items()):
        if now - value[0] >= _TTL:
            _CACHE.pop(key, None)
    key = (user_id, topic_id)
    cached = _CACHE.get(key)
    codes = cached[1] if cached else []
    if not cached:
        try:
            async def check():
                async with _LIMIT:
                    result = await diagnose_ticket(settings, Case(telegram_id=user_id))
                    return tuple(f.code for f in result.findings if f.code in _FINDINGS)
            codes = await asyncio.wait_for(check(), timeout=5)
            if len(_CACHE) < 1000:
                _CACHE[key] = (time.monotonic(), codes)
        except Exception:
            codes = []
    return format_context(facts, codes)
