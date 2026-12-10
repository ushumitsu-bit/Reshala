"""Single-host budget coordinator; not an HTTP endpoint or bot integration.

Only a trusted, authenticated caller may select the project. Network transport,
staff/ticket authorization and durable recovery worker must be built separately.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import secrets
import time
from typing import Mapping

import httpx

from .bscheker_preview import BschekerPreview, Target, Unit
from .probe_jobs import BschekerJobs, ProbeError, ProbeLedger, ProbeOutcome
from .probe_plan import ProbePlan


@dataclass(frozen=True)
class BrokerQuote:
    quote_id: str
    target_id: str
    district: str
    cost_kopeks: int


class SharedProbeBroker:
    """One instance / one ledger for every project sharing this account."""

    def __init__(self, *, client: httpx.AsyncClient, api_url: str, api_key: str,
                 ledger: ProbeLedger, targets: Mapping[str, Mapping[str, Target]],
                 allowed_units: set[Unit], monthly_limit_kopeks: int,
                 per_job_limit_kopeks: int, enabled: bool = False,
                 clock=time.time, quote_ttl: int = 120):
        if type(enabled) is not bool or not 30 <= quote_ttl <= 600:
            raise ValueError('invalid broker configuration')
        if type(monthly_limit_kopeks) is not int or monthly_limit_kopeks <= 0:
            raise ValueError('positive monthly limit required')
        self.client, self.api_url, self.api_key, self.ledger = client, api_url, api_key, ledger
        self.targets = {project: dict(project_targets) for project, project_targets in targets.items()}
        self.units = set(allowed_units)
        self.monthly_limit, self.job_limit = monthly_limit_kopeks, per_job_limit_kopeks
        self.enabled, self.clock, self.quote_ttl = enabled, clock, quote_ttl
        self._quotes: dict[str, tuple] = {}
        self._lock = asyncio.Lock()
        self._run_lock = asyncio.Lock()
        self._last_finished = 0.0

    def _runner(self, project: str, plan: ProbePlan) -> BschekerJobs:
        if not self.enabled:
            raise ProbeError('broker disabled')
        if (project not in self.targets or plan.state != 'ready_for_quote'
                or not plan.unit or plan.unit not in self.units
                or not plan.target_id or plan.target_id not in self.targets[project]):
            raise ProbeError('project, target or unit not authorized')
        preview = BschekerPreview(self.api_url, self.api_key,
            {plan.target_id: self.targets[project][plan.target_id]}, [plan.unit], self.job_limit, self.client)
        # A stable server-owned account label ensures all projects use one budget.
        return BschekerJobs(preview, self.ledger, 'shared-bscheker', self.monthly_limit,
                            enabled=True, clock=self.clock)

    async def quote(self, project: str, plan: ProbePlan, *, staff_id: int, client_id: int,
                    chat_id: int, ticket_id: int) -> BrokerQuote:
        if (any(type(x) is not int or x <= 0 for x in (staff_id, client_id, ticket_id))
                or type(chat_id) is not int or chat_id == 0):
            raise ProbeError('staff, client, chat and ticket required')
        runner = self._runner(project, plan)
        quoted = await runner.preview.quote(plan.target_id, plan.unit.operator, plan.unit.region)
        if not quoted.within_job_limit:
            raise ProbeError('job budget exceeded')
        async with self._lock:
            now = self.clock()
            self._quotes = {k: v for k, v in self._quotes.items() if v[0] > now}
            if len(self._quotes) >= 1000:
                raise ProbeError('too many pending quotes')
            ident = secrets.token_urlsafe(24)
            self._quotes[ident] = (now + self.quote_ttl, project, staff_id, client_id, chat_id,
                                   ticket_id, plan, quoted.cost_kopeks)
        return BrokerQuote(ident, plan.target_id, plan.district_label or plan.unit.region, quoted.cost_kopeks)

    async def start_quoted(self, project: str, quote_id: str, *, staff_id: int, client_id: int,
                           chat_id: int, ticket_id: int) -> ProbeOutcome:
        if (any(type(x) is not int or x <= 0 for x in (staff_id, client_id, ticket_id))
                or type(chat_id) is not int or chat_id == 0):
            raise ProbeError('staff, client, chat and ticket required')
        # One paid operation at a time. Reject rather than make a Telegram
        # handler wait behind a potentially 210-second provider request.
        if self._run_lock.locked():
            raise ProbeError('broker busy')
        async with self._run_lock:
            async with self._lock:
                item = self._quotes.get(quote_id)
                if (not item or item[1:6] != (project, staff_id, client_id, chat_id, ticket_id)
                        or item[0] <= self.clock()):
                    raise ProbeError('quote expired or unavailable')
                del self._quotes[quote_id]
            _, _, _, _, _, _, plan, amount = item
            runner = self._runner(project, plan)
            remaining = 1.0 - (time.monotonic() - self._last_finished)
            if remaining > 0:
                await asyncio.sleep(remaining)
            if item[0] <= self.clock():
                raise ProbeError('quote expired')
            try:
                return await runner.start(plan.target_id, plan.unit.operator, plan.unit.region,
                                          max_quote_kopeks=amount)
            finally:
                self._last_finished = time.monotonic()
