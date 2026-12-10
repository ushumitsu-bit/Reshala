"""Match configured destinations to live panel hosts without trusting ticket text."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import asyncio

import httpx

from .bscheker_preview import PreviewError, Target, Unit, _target_string

_TCP_PROTOCOLS = {'vless', 'vmess', 'trojan', 'shadowsocks'}
_TCP_NETWORKS = {'raw', 'tcp', 'grpc', 'xhttp', 'ws', 'httpupgrade', 'splithttp'}
OPERATORS = {'mts': 'МТС', 'beeline': 'Билайн', 'megafon': 'МегаФон', 'tele2': 'Т2', 'yota': 'Yota'}
DISTRICTS = {'cfo': 'ЦФО', 'szfo': 'СЗФО', 'pfo': 'ПФО', 'urfo': 'УФО', 'sfo': 'СФО',
             'dfo': 'ДФО', 'yufo': 'ЮФО', 'skfo': 'СКФО', 'kgd': 'Калининградская область', 'krym': 'Крым'}


@dataclass(frozen=True)
class HostOption:
    alias: str
    name: str
    target: Target


def host_alias(uuid: str, target: Target) -> str:
    if not isinstance(uuid, str) or not re.fullmatch(r'[0-9a-fA-F-]{36}', uuid):
        raise ValueError('invalid host id')
    content = (uuid.lower() + '|' + _target_string(target)).encode('utf-8')
    return 'h' + hashlib.sha256(content).hexdigest()[:16]


def unit_alias(unit: Unit) -> str:
    return 'u' + hashlib.sha256(unit.identifier.encode('utf-8')).hexdigest()[:8]


def selection_id(host_id: str, unit: Unit) -> str:
    if not re.fullmatch(r'h[0-9a-f]{16}', host_id):
        raise ValueError('invalid host alias')
    return host_id + '_' + unit_alias(unit)


def panel_hosts(hosts: object, profiles: object, allowed: dict[str, Target] | None = None) -> list[HostOption]:
    """Return enabled, advertised TCP hosts; recheck against frozen allowlist."""
    if not isinstance(hosts, list) or not isinstance(profiles, list) or len(hosts) > 1000 or len(profiles) > 1000:
        raise ValueError('invalid panel catalogue')
    inbounds = {}
    for profile in profiles:
        if not isinstance(profile, dict) or not isinstance(profile.get('inbounds'), list):
            raise ValueError('invalid panel profile')
        for inbound in profile['inbounds']:
            if not isinstance(inbound, dict):
                raise ValueError('invalid panel inbound')
            key = (profile.get('uuid'), inbound.get('uuid'))
            if key in inbounds:
                raise ValueError('ambiguous inbound')
            inbounds[key] = inbound
    selected = []
    seen = set()
    for item in hosts:
        if not isinstance(item, dict) or item.get('isDisabled') is not False or item.get('isHidden') is True:
            continue
        name, binding = item.get('remark'), item.get('inbound')
        if not isinstance(name, str) or not name.strip() or len(name) > 256 or not isinstance(binding, dict):
            continue
        if '⬇' in name or re.search(r'\b(?:авто|auto)\b', name, re.IGNORECASE):
            continue
        inbound = inbounds.get((binding.get('configProfileUuid'), binding.get('configProfileInboundUuid')))
        if not isinstance(inbound, dict) or inbound.get('type') not in _TCP_PROTOCOLS or inbound.get('network') not in _TCP_NETWORKS:
            continue
        target = Target(item.get('address'), item.get('port'))
        try:
            if not isinstance(target.address, str) or target.port == 1:
                continue
            alias = host_alias(item.get('uuid'), target)
        except (ValueError, PreviewError, AttributeError):
            continue
        if allowed is not None and allowed.get(alias) != target:
            continue
        if alias in seen:
            raise ValueError('ambiguous host')
        seen.add(alias)
        selected.append(HostOption(alias, name.strip(), target))
    return selected


class PanelHostSource:
    """Read only host and inbound metadata; never emit raw profiles or credentials."""

    def __init__(self, base_url: str, api_token: str, client: httpx.AsyncClient):
        if not isinstance(base_url, str) or not base_url or not isinstance(api_token, str) or not api_token:
            raise ValueError('panel configuration required')
        self._base = base_url.rstrip('/')
        self._headers = {'Authorization': 'Bearer ' + api_token}
        self._client = client

    async def get(self, allowed: dict[str, Target]) -> list[HostOption]:
        try:
            responses = await asyncio.gather(*(
                self._client.get(self._base + path, headers=self._headers, timeout=httpx.Timeout(15, connect=5),
                                 follow_redirects=False)
                for path in ('/api/hosts', '/api/config-profiles')))
            for response in responses:
                response.raise_for_status()
            first, second = [response.json()['response'] for response in responses]
            hosts = first if isinstance(first, list) else first['hosts']
            profiles = second['configProfiles']
            return panel_hosts(hosts, profiles, allowed)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError('panel catalogue unavailable') from exc
