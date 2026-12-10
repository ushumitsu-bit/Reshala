"""Explicit, staff-confirmed pilot; never infer a customer's location."""
from __future__ import annotations

from .bscheker_preview import Target, Unit
from .probe_jobs import ProbeError
from .probe_plan import ProbePlan
from .ticket_probe import TicketProbe, TicketQuote

TARGET_ID = 'saccess-lte-pilot'
TARGET = Target('160.5.219.230', 8456)
UNIT = Unit('mts|пфо|on', 'МТС', 'pfo')


class ManualPilotProbe(TicketProbe):
    """One fixed target/point; authorization is rechecked on every call."""

    def _plan(self, target_id):
        if target_id != TARGET_ID or self.targets.get(target_id) != TARGET:
            raise ProbeError('pilot target unavailable')
        return ProbePlan('ready_for_quote', target_id, UNIT, district_label='ПФО')

    async def quote(self, *, staff_id, client_id, chat_id, ticket_id, selected_target_id):
        self._active_ticket(staff_id, client_id, chat_id, ticket_id)
        plan = self._plan(selected_target_id)
        quote = await self.broker.quote(self.project, plan, staff_id=staff_id, client_id=client_id,
                                        chat_id=chat_id, ticket_id=ticket_id)
        return TicketQuote('ready', quote)

    async def receipt(self, *, staff_id, client_id, chat_id, ticket_id, selected_target_id, quote_id):
        self._active_ticket(staff_id, client_id, chat_id, ticket_id)
        plan = self._plan(selected_target_id)
        return await self.broker.receipt(self.project, plan, quote_id, staff_id=staff_id, client_id=client_id,
                                         chat_id=chat_id, ticket_id=ticket_id)

    async def resume(self, **kwargs):
        # Provider idempotency lifetime has not been confirmed. A pilot never
        # sends a second request to recover an uncertain operation.
        raise ProbeError('manual reconciliation required')
