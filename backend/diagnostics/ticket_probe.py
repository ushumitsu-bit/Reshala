"""Ticket boundary for shared probe broker; no Telegram or network transport.

Tickets without verified support_chat_id fail closed; existing deployments need
an explicit safe migration before they can use paid actions.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .bscheker_preview import Target
from .probe_jobs import ProbeError, ProbeOutcome
from .probe_plan import plan_probe
from .shared_probe_broker import BrokerQuote, SharedProbeBroker


@dataclass(frozen=True)
class TicketQuote:
    state: str
    quote: BrokerQuote | None = None


class TicketProbe:
    def __init__(self, *, project: str, db: Any, is_staff: Callable[[int], bool],
                 broker: SharedProbeBroker, targets: Mapping[str, Target], catalog: list[dict],
                 allowed_chat_ids: set[int]):
        self.project, self.db, self.is_staff, self.broker = project, db, is_staff, broker
        self.targets, self.catalog = dict(targets), list(catalog)
        self.allowed_chat_ids = set(allowed_chat_ids)

    def _active_ticket(self, staff_id: int, client_id: int, chat_id: int, ticket_id: int) -> dict:
        if any(type(x) is not int or x <= 0 for x in (staff_id, client_id, ticket_id)):
            raise ProbeError('invalid ticket identity')
        if self.is_staff(staff_id) is not True:
            raise ProbeError('staff access required')
        if type(chat_id) is not int or chat_id not in self.allowed_chat_ids:
            raise ProbeError('support chat required')
        ticket = self.db.tickets.find_one(
            {'client_id': client_id, 'support_chat_id': chat_id, 'topic_id': ticket_id,
             'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}},
            {'history': {'$slice': -12}},
        )
        if not ticket:
            raise ProbeError('active ticket required')
        return ticket

    async def quote(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int,
                    selected_target_id: str | None) -> TicketQuote:
        ticket = self._active_ticket(staff_id, client_id, chat_id, ticket_id)
        plan = plan_probe(ticket.get('history'), selected_target_id, self.targets, self.catalog)
        if plan.state != 'ready_for_quote':
            return TicketQuote(plan.state)
        quote = await self.broker.quote(self.project, plan, staff_id=staff_id, client_id=client_id,
                                        chat_id=chat_id, ticket_id=ticket_id)
        return TicketQuote('ready', quote)

    async def start_quoted(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int,
                           quote_id: str) -> ProbeOutcome:
        # Recheck access and ticket status at the moment of spending.
        self._active_ticket(staff_id, client_id, chat_id, ticket_id)
        return await self.broker.start_quoted(self.project, quote_id, staff_id=staff_id, client_id=client_id,
                                              chat_id=chat_id, ticket_id=ticket_id)

    async def resume(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int,
                     selected_target_id: str | None, job_id: str) -> ProbeOutcome:
        ticket = self._active_ticket(staff_id, client_id, chat_id, ticket_id)
        plan = plan_probe(ticket.get('history'), selected_target_id, self.targets, self.catalog)
        if plan.state != 'ready_for_quote':
            raise ProbeError('trusted target and available unit required')
        return await self.broker.resume(self.project, plan, job_id, staff_id=staff_id, client_id=client_id,
                                        chat_id=chat_id, ticket_id=ticket_id)

    async def receipt(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int,
                      selected_target_id: str | None, quote_id: str) -> ProbeOutcome:
        ticket = self._active_ticket(staff_id, client_id, chat_id, ticket_id)
        plan = plan_probe(ticket.get('history'), selected_target_id, self.targets, self.catalog)
        if plan.state != 'ready_for_quote':
            raise ProbeError('trusted target and available unit required')
        return await self.broker.receipt(self.project, plan, quote_id, staff_id=staff_id, client_id=client_id,
                                         chat_id=chat_id, ticket_id=ticket_id)
