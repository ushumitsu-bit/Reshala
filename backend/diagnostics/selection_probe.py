"""Staff selects a panel host and one configured live BSCHEKER point."""
from __future__ import annotations

import re

from .probe_jobs import ProbeError
from .probe_plan import ProbePlan
from .probe_selection import DISTRICTS, OPERATORS, selection_id, unit_alias
from .ticket_probe import TicketProbe, TicketQuote


class SelectionProbe(TicketProbe):
    def __init__(self, *, host_source, legacy_plans=None, **kwargs):
        super().__init__(**kwargs)
        self.host_source = host_source
        self.legacy_plans = dict(legacy_plans or {})

    async def choices(self, **ids):
        self._active_ticket(**ids)
        targets, units = await self.broker.catalog()
        try:
            hosts = await self.host_source.get(targets)
        except ValueError as exc:
            raise ProbeError('panel catalogue unavailable') from exc
        return hosts, units

    async def _plan(self, selection: str, *, require_live_host: bool, require_available: bool):
        if selection in self.legacy_plans:
            if require_live_host or require_available:
                raise ProbeError('old selection cannot be used for a new check')
            return self.legacy_plans[selection], None
        if not isinstance(selection, str) or not re.fullmatch(r'h[0-9a-f]{16}_u[0-9a-f]{8}', selection):
            raise ProbeError('invalid selection')
        host_id, point_id = selection.split('_')
        targets, units = await self.broker.catalog()
        target = targets.get(host_id)
        matches = [(unit, available) for unit, available in units if unit_alias(unit) == point_id]
        if target is None or len(matches) != 1:
            raise ProbeError('selection unavailable or ambiguous')
        unit, available = matches[0]
        if (unit.operator not in OPERATORS.values() or unit.region not in DISTRICTS
                or require_available and available is not True):
            raise ProbeError('point unavailable')
        host = None
        if require_live_host:
            try:
                hosts = await self.host_source.get(targets)
            except ValueError as exc:
                raise ProbeError('panel catalogue unavailable') from exc
            same = [item for item in hosts if item.alias == host_id]
            if len(same) != 1 or same[0].target != target:
                raise ProbeError('host changed or unavailable')
            host = same[0]
        return ProbePlan('ready_for_quote', host_id, unit, district_label=DISTRICTS[unit.region]), host

    async def quote(self, *, staff_id, client_id, chat_id, ticket_id, selected_target_id):
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        self._active_ticket(**ids)
        plan, _ = await self._plan(selected_target_id, require_live_host=True, require_available=True)
        result = await self.broker.quote(self.project, plan, **ids)
        return TicketQuote('ready', result)

    async def start_quoted(self, *, staff_id, client_id, chat_id, ticket_id, quote_id):
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        self._active_ticket(**ids)
        ticket = self.db.tickets.find_one({'client_id': client_id, 'support_chat_id': chat_id, 'topic_id': ticket_id,
            'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}}, {'probe_session': 1})
        saved = ticket.get('probe_session') if ticket else None
        if not isinstance(saved, dict) or saved.get('quote_id') != quote_id:
            raise ProbeError('quote unavailable')
        await self._plan(saved.get('target_id'), require_live_host=True, require_available=True)
        return await self.broker.start_quoted(self.project, quote_id, **ids)

    async def receipt(self, *, staff_id, client_id, chat_id, ticket_id, selected_target_id, quote_id):
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        self._active_ticket(**ids)
        plan, _ = await self._plan(selected_target_id, require_live_host=False, require_available=False)
        return await self.broker.receipt(self.project, plan, quote_id, **ids)

    async def resume(self, **kwargs):
        raise ProbeError('manual reconciliation required')
