"""Conservative deterministic extraction for a single paid diagnostic."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
import unicodedata

from .probe_selection import DISTRICTS, OPERATORS, HostOption, selection_id

_ISSUE = re.compile(r'не\s+(?:работа\w*|подключ\w*|открыва\w*|груз\w*|заход\w*)|'
                    r'ошибк\w*|проблем\w*|обрыв\w*|не\s+могу|'
                    r'(?:высок\w*|больш\w*)\s+пинг\w*|пинг\w*\s*(?:высок\w*|\d{3,5})|'
                    r'медленн\w*|тормоз\w*', re.I)
_NETWORK = re.compile(r'vpn|впн|подключ\w*|соединен\w*|конфиг\w*|сервер\w*|хост\w*|'
                      r'мост\w*|интернет\w*|\blte\b|лте|оператор\w*|мобильн\w*', re.I)
_WIFI = re.compile(r'wi[ -]?fi|вай[ -]?ф\w*', re.I)
_DONT_CHECK = re.compile(r'не\s+(?:надо|нужно|хочу|проверя\w*)|'
                         r'не\s+(?:высок\w*|больш\w*)\s+пинг|нет\s+(?:проблем\w*|ошиб\w*|сбо\w*)|'
                         r'(?:все|всё|теперь)\s+(?:работает|отлично)|заработало|'
                         r'вопрос\s+реш[её]н|проблема\s+(?:решена|устранена)', re.I)
_OPERATOR_PATTERNS = {
    'МТС': r'мтс|mts', 'Билайн': r'билайн\w*|beeline', 'МегаФон': r'мегафон\w*|megafon',
    'Т2': r'tele2|теле2|т2|t2', 'Yota': r'йота|yota',
}
_REGION_PATTERNS = {
    'cfo': r'москв\w*|мск|цфо', 'szfo': r'санкт[ -]?петербург\w*|петербург\w*|питер\w*|спб|сзфо',
    'pfo': r'пфо', 'urfo': r'уфо', 'sfo': r'сфо', 'dfo': r'дфо', 'yufo': r'юфо',
    'skfo': r'скфо', 'kgd': r'калининград\w*', 'krym': r'крым\w*',
}
_SYNONYMS = {'германия': 'germany', 'germany': 'germany', 'польша': 'poland', 'poland': 'poland',
             'финляндия': 'finland', 'finland': 'finland', 'эстония': 'estonia', 'estonia': 'estonia',
             'нидерланды': 'netherlands', 'netherlands': 'netherlands', 'лте': 'lte', 'lte': 'lte',
             'вайфай': 'wifi', 'wifi': 'wifi'}


@dataclass(frozen=True)
class AutoChoice:
    selection: str
    host_name: str
    operator: str
    district: str


def _client_messages(history, now=None):
    now = now or datetime.now(timezone.utc)
    if not isinstance(history, list) or not isinstance(now, datetime) or now.tzinfo is None:
        return []
    messages = []
    for item in history[-12:]:
        if not isinstance(item, dict) or item.get('role') != 'client' or not isinstance(item.get('content'), str):
            continue
        try:
            stamp = datetime.fromisoformat(item['timestamp'].replace('Z', '+00:00'))
            if stamp.tzinfo is None or not 0 <= (now - stamp).total_seconds() <= 1800:
                continue
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        messages.append(item['content'][:500])
    return messages


def _one(patterns, text):
    positive = set()
    for label, pattern in patterns.items():
        for match in re.finditer(r'(?<!\w)(?:' + pattern + r')(?!\w)', text, re.I):
            prefix = text[max(0, match.start() - 15):match.start()]
            if re.search(r'(?:не|кроме)\s*(?:в\s+)?$', prefix, re.I):
                return None
            positive.add(label)
    return next(iter(positive)) if len(positive) == 1 else None


def basic_facts(history, *, now=None):
    """Return only explicit, unambiguous customer facts; never use AI text."""
    messages = _client_messages(history, now)
    text = ' '.join(messages)
    if not _ISSUE.search(text) or not _NETWORK.search(text) or _WIFI.search(text) or _DONT_CHECK.search(text):
        return None
    operator, region = _one(_OPERATOR_PATTERNS, text), _one(_REGION_PATTERNS, text)
    return (operator, region) if operator and region else None


def _normalized(text):
    tokens = re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', text).casefold(), re.UNICODE)
    return ' '.join(_SYNONYMS.get(token, token) for token in tokens)


def resolve(history, hosts, units, *, now=None):
    facts = basic_facts(history, now=now)
    if facts is None or not isinstance(hosts, list) or not isinstance(units, list):
        return 'insufficient', None
    operator, region = facts
    points = [unit for unit, available in units if available is True and unit.operator == operator
              and unit.region == region and unit.operator in OPERATORS.values() and region in DISTRICTS]
    if not points:
        return 'point_unavailable', AutoChoice('', '', operator, DISTRICTS[region])
    if len(points) != 1:
        return 'insufficient', None
    messages = [_normalized(x) for x in _client_messages(history, now)]
    hits = []
    for host in hosts:
        if not isinstance(host, HostOption):
            return 'insufficient', None
        name = _normalized(host.name)
        if not name or len(name) < 3:
            continue
        patterns = [re.compile(r'(?<!\w)' + re.escape(name) + r'(?!\w)')]
        parts = name.split()
        if len(parts) == 2 and parts[1] == 'lte' and parts[0] in {
                'germany', 'poland', 'finland', 'estonia', 'netherlands'}:
            patterns.append(re.compile(r'(?<!\w)lte\s+' + re.escape(parts[0]) + r'(?!\w)'))
        for index, message in enumerate(messages):
            for pattern in patterns:
                for match in pattern.finditer(message):
                    prefix = message[max(0, match.start() - 15):match.start()]
                    if re.search(r'(?:не|кроме|без)\s*$', prefix):
                        return 'insufficient', None
                    hits.append((host, index, match.start(), match.end()))
    # A specific longer label such as "Germany LTE" wins over the generic
    # "Germany" only when the shorter match is wholly inside that label.
    maximal = [hit for hit in hits if not any(other[1] == hit[1] and other[2] <= hit[2]
               and other[3] >= hit[3] and (other[3] - other[2]) > (hit[3] - hit[2]) for other in hits)]
    unique = {hit[0].alias: hit[0] for hit in maximal}
    if len(unique) != 1:
        return 'insufficient', None
    host = next(iter(unique.values()))
    return 'ready', AutoChoice(selection_id(host.alias, points[0]), host.name, operator, DISTRICTS[region])


def choose(history, hosts, units, *, now=None):
    status, choice = resolve(history, hosts, units, now=now)
    return choice if status == 'ready' else None
