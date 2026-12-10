"""Prepare a single BSCHEKER TCP probe; never submit a paid job.

Targets and modem identifiers must come from administrator-controlled project
configuration, never from a message or the language model.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
from urllib.parse import urlsplit

import httpx


class PreviewError(Exception):
    pass


@dataclass(frozen=True)
class Target:
    address: str
    port: int


@dataclass(frozen=True)
class Unit:
    identifier: str
    operator: str
    region: str


@dataclass(frozen=True)
class Quote:
    target_id: str
    unit_id: str
    cost_kopeks: int
    within_job_limit: bool


def _target_string(target: Target) -> str:
    if type(target.port) is not int or not 1 <= target.port <= 65535:
        raise PreviewError('invalid port')
    address = target.address.strip().lower()
    if not address or len(address) > 253 or any(c in address for c in ('/', '@', '?', '#', ':')):
        raise PreviewError('invalid target')
    try:
        value = ipaddress.ip_address(address)
    except ValueError:
        if not re.fullmatch(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', address):
            raise PreviewError('invalid domain') from None
        if address.endswith(('.local', '.internal', '.localhost')):
            raise PreviewError('non-public domain')
    else:
        if not value.is_global:
            raise PreviewError('non-public IP')
    return f'{address}:{target.port}'


class BschekerPreview:
    def __init__(self, base_url: str, api_key: str, targets: dict[str, Target], units: list[Unit],
                 job_limit_kopeks: int, client: httpx.AsyncClient):
        if not isinstance(base_url, str) or not api_key or type(job_limit_kopeks) is not int or job_limit_kopeks <= 0:
            raise ValueError('API and positive job limit are required')
        parsed = urlsplit(base_url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError('secure provider URL required')
        self._base = base_url.rstrip('/')
        self._headers = {'Authorization': 'Bearer ' + api_key}
        self._targets = dict(targets)
        self._units = list(units)
        self._limit = job_limit_kopeks
        self._client = client

    def prepare(self, target_id: str, operator: str, region: str) -> tuple[Unit, dict]:
        target = self._targets.get(target_id)
        if target is None:
            raise PreviewError('target not configured')
        matching = [u for u in self._units if u.operator.casefold() == operator.casefold()
                    and u.region.casefold() == region.casefold()]
        if len(matching) != 1 or not matching[0].identifier:
            raise PreviewError('unit missing or ambiguous')
        unit = matching[0]
        body = {'targets': [_target_string(target)], 'operators': [unit.identifier],
                'probes': {'icmp': False, 'tcp': True, 'sni': False}, 'dpi': 'on'}
        return unit, body

    async def quote(self, target_id: str, operator: str, region: str) -> Quote:
        unit, body = self.prepare(target_id, operator, region)
        try:
            response = await self._client.post(self._base + '/probe/preview', headers=self._headers, json=body,
                                               timeout=httpx.Timeout(15, connect=5), follow_redirects=False)
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise PreviewError('preview unavailable') from exc
        if not isinstance(result, dict) or result.get('error'):
            raise PreviewError('preview unavailable')
        # A price alone does not prove that the requested unit survived the
        # provider's live availability filtering.
        if type(result.get('n_targets')) is not int or result['n_targets'] != 1 or result.get('selected_units') != [unit.identifier]:
            raise PreviewError('requested unit or target unavailable')
        cost = result.get('cost_credits')
        if type(cost) is not int or cost < 0:
            raise PreviewError('price unknown')
        return Quote(target_id, unit.identifier, cost, cost <= self._limit)
