"""Client for a scoped broker over an independently secured loopback tunnel."""
from __future__ import annotations

import asyncio
from datetime import datetime
import re
import time
from urllib.parse import urlsplit

import httpx

from .core import ProbeEvidence
from .bscheker_preview import PreviewError, Target, Unit, _target_string
from .probe_jobs import ProbeError, ProbeLimitError, ProbeOutcome
from .probe_plan import ProbePlan
from .shared_probe_broker import BrokerQuote


class RemoteProbeBroker:
    """The caller still must enforce staff, chat and active-ticket access."""

    def __init__(self, *, project: str, token: str, base_url: str,
                 client: httpx.AsyncClient, clock=time.monotonic):
        parts = urlsplit(base_url)
        if (not project or not isinstance(token, str) or len(token) < 32 or not token.isascii()
                or parts.scheme != 'http' or parts.hostname not in ('127.0.0.1', '::1')
                or parts.username is not None or parts.password is not None
                or parts.path not in ('', '/') or parts.query or parts.fragment):
            raise ValueError('loopback broker URL and project token required')
        try:
            port = parts.port
        except ValueError:
            raise ValueError('invalid broker port') from None
        if not port or not 1 <= port <= 65535:
            raise ValueError('explicit broker port required')
        self.project, self._headers = project, {'Authorization': 'Bearer ' + token}
        self._base, self._client, self._clock = base_url.rstrip('/'), client, clock
        self._quotes = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _identity(staff_id: int, client_id: int, chat_id: int, ticket_id: int) -> dict:
        if (any(type(x) is not int or x <= 0 for x in (staff_id, client_id, ticket_id))
                or type(chat_id) is not int or chat_id == 0):
            raise ProbeError('invalid ticket identity')
        return {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}

    async def _post(self, path: str, data: dict) -> dict:
        try:
            total = {'/quote': 35, '/start': 255, '/resume': 235, '/receipt': 10}.get(path, 10)
            response = await self._client.post(self._base + path, headers=self._headers,
                                               json=data, follow_redirects=False,
                                               timeout=httpx.Timeout(total, connect=5))
            if path == '/start' and response.status_code == 429:
                try:
                    if response.json().get('error') == 'limit_reached':
                        raise ProbeLimitError('probe limit reached')
                except (ValueError, TypeError, AttributeError):
                    pass
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError('invalid response')
            return body
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise ProbeError('broker unavailable or outcome unknown') from exc

    async def catalog(self) -> tuple[dict[str, Target], list[tuple[Unit, bool]]]:
        try:
            response = await self._client.get(self._base + '/catalog', headers=self._headers,
                                              follow_redirects=False, timeout=httpx.Timeout(20, connect=5))
            response.raise_for_status()
            body = response.json()
            targets, units = body['targets'], body['units']
            if not isinstance(targets, dict) or len(targets) > 100 or not isinstance(units, list) or len(units) > 100:
                raise ValueError('invalid catalogue')
            safe_targets = {}
            for alias, item in targets.items():
                if (not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', alias)
                        or not isinstance(item, dict) or set(item) != {'address', 'port'}):
                    raise ValueError('invalid target')
                target = Target(item['address'], item['port'])
                _target_string(target)
                safe_targets[alias] = target
            safe_units, seen = [], set()
            for item in units:
                if (not isinstance(item, dict) or set(item) != {'identifier', 'operator', 'region', 'available'}
                        or any(not isinstance(item[k], str) or not 1 <= len(item[k]) <= 128
                               for k in ('identifier', 'operator', 'region'))
                        or type(item['available']) is not bool or item['identifier'] in seen):
                    raise ValueError('invalid unit')
                seen.add(item['identifier'])
                safe_units.append((Unit(item['identifier'], item['operator'], item['region']), item['available']))
            return safe_targets, safe_units
        except (httpx.HTTPError, ValueError, TypeError, KeyError, PreviewError, AttributeError) as exc:
            raise ProbeError('broker catalogue unavailable') from exc

    async def usage(self) -> dict[str, int]:
        try:
            response = await self._client.get(self._base + '/usage', headers=self._headers,
                                              follow_redirects=False, timeout=httpx.Timeout(10, connect=5))
            response.raise_for_status()
            data = response.json()
            keys = {'daily_count', 'daily_limit', 'monthly_count', 'monthly_limit', 'spent_kopeks', 'budget_kopeks'}
            if (not isinstance(data, dict) or set(data) != keys
                    or any(type(data[key]) is not int or data[key] < 0 for key in keys)):
                raise ValueError('invalid usage')
            return data
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            raise ProbeError('broker usage unavailable') from exc

    async def quote(self, project: str, plan: ProbePlan, *, staff_id: int, client_id: int,
                    chat_id: int, ticket_id: int) -> BrokerQuote:
        ids = self._identity(staff_id, client_id, chat_id, ticket_id)
        if (project != self.project or plan.state != 'ready_for_quote' or not plan.unit or not plan.target_id):
            raise ProbeError('invalid project or plan')
        body = await self._post('/quote', ids | {'target_id': plan.target_id, 'unit_id': plan.unit.identifier})
        ident, cost = body.get('quote_id'), body.get('cost_kopeks')
        if (not isinstance(ident, str) or not ident.isascii() or not 16 <= len(ident) <= 128
                or type(cost) is not int or cost < 0 or body.get('target_id') != plan.target_id
                or body.get('district') != plan.unit.region):
            raise ProbeError('invalid broker quote')
        async with self._lock:
            now = self._clock()
            self._quotes = {k: v for k, v in self._quotes.items() if v[0] > now}
            if len(self._quotes) >= 1000:
                raise ProbeError('too many pending quotes')
            # Shorter than the broker's default 120-second quote lifetime.
            self._quotes[ident] = (now + 90, ids, plan)
        return BrokerQuote(ident, plan.target_id, plan.district_label or plan.unit.region, cost)

    async def start_quoted(self, project: str, quote_id: str, *, staff_id: int, client_id: int,
                           chat_id: int, ticket_id: int) -> ProbeOutcome:
        ids = self._identity(staff_id, client_id, chat_id, ticket_id)
        async with self._lock:
            item = self._quotes.get(quote_id)
            if project != self.project or not item or item[0] <= self._clock() or item[1] != ids:
                raise ProbeError('quote expired or unavailable')
            del self._quotes[quote_id]
        plan = item[2]
        body = await self._post('/start', ids | {'quote_id': quote_id})
        return self._outcome(body, plan)

    async def resume(self, project: str, plan: ProbePlan, job_id: str, *, staff_id: int,
                     client_id: int, chat_id: int, ticket_id: int) -> ProbeOutcome:
        ids = self._identity(staff_id, client_id, chat_id, ticket_id)
        if (project != self.project or plan.state != 'ready_for_quote' or not plan.unit or not plan.target_id
                or not isinstance(job_id, str) or not 1 <= len(job_id) <= 128):
            raise ProbeError('invalid recovery request')
        body = await self._post('/resume', ids | {'job_id': job_id, 'target_id': plan.target_id,
                                                   'unit_id': plan.unit.identifier})
        return self._outcome(body, plan)

    async def receipt(self, project: str, plan: ProbePlan, quote_id: str, *, staff_id: int,
                      client_id: int, chat_id: int, ticket_id: int) -> ProbeOutcome:
        ids = self._identity(staff_id, client_id, chat_id, ticket_id)
        if (project != self.project or plan.state != 'ready_for_quote' or not plan.unit or not plan.target_id
                or not isinstance(quote_id, str) or not quote_id.isascii() or not 1 <= len(quote_id) <= 128):
            raise ProbeError('invalid receipt request')
        body = await self._post('/receipt', ids | {'quote_id': quote_id, 'target_id': plan.target_id,
                                                    'unit_id': plan.unit.identifier})
        return self._outcome(body, plan)

    @staticmethod
    def _outcome(body: dict, plan: ProbePlan) -> ProbeOutcome:
        state = body.get('state')
        if state not in ('done', 'unknown', 'inflight', 'reserved'):
            raise ProbeError('invalid broker outcome')
        evidence = None
        if state == 'done':
            try:
                checked_at = datetime.fromisoformat(body['checked_at'])
            except (KeyError, ValueError, TypeError):
                raise ProbeError('invalid probe timestamp') from None
            if (checked_at.tzinfo is None or body.get('result') not in ('passed', 'failed')
                    or body.get('target_id') != plan.target_id or body.get('operator') != plan.unit.operator
                    or body.get('region') != plan.unit.region):
                raise ProbeError('mismatched probe evidence')
            evidence = ProbeEvidence('bscheker-tcp', plan.target_id, plan.unit.operator,
                                     plan.unit.region, body['result'], checked_at)
        job_id = body.get('job_id')
        if job_id is not None and (not isinstance(job_id, str) or len(job_id) > 128):
            raise ProbeError('invalid broker job')
        if type(body.get('reused')) is not bool or type(body.get('cost_overrun')) is not bool:
            raise ProbeError('invalid broker flags')
        return ProbeOutcome(job_id, state, evidence, body['reused'], body['cost_overrun'])
