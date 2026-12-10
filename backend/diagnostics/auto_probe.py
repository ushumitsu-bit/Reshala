"""Ticket-bound automatic probe; deterministic facts, no AI-generated targets."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from pymongo import ReturnDocument

from .auto_probe_policy import basic_facts, choose, resolve
from .probe_jobs import ProbeError, ProbeLimitError, ProbePreflightError
from .probe_selection import DISTRICTS
from .selection_probe import SelectionProbe
from .ticket_probe_session import TicketProbeSession

AUTO_ACTOR = 9223372036854775807  # Reserved service identity, not a Telegram staff ID.


class AutoSelectionProbe(SelectionProbe):
    def __init__(self, *, subscription_check, clock=lambda: datetime.now(timezone.utc), **kwargs):
        if not callable(subscription_check):
            raise ValueError('subscription check required')
        super().__init__(**kwargs)
        self.clock = clock
        self.subscription_check = subscription_check

    def _active_ticket(self, staff_id, client_id, chat_id, ticket_id):
        if (staff_id != AUTO_ACTOR or any(type(x) is not int or x <= 0 for x in (client_id, ticket_id))
                or type(chat_id) is not int or chat_id not in self.allowed_chat_ids):
            raise ProbePreflightError('invalid automatic ticket identity')
        ticket = self.db.tickets.find_one({'client_id': client_id, 'support_chat_id': chat_id, 'topic_id': ticket_id,
            'is_removed': {'$ne': True}, 'status': {'$nin': ['closed', 'escalated', 'suspicious']},
            'ai_disabled': {'$ne': True}}, {'history': {'$slice': -12}, 'probe_session': 1, 'auto_probe': 1})
        if not ticket:
            raise ProbePreflightError('automatic ticket unavailable')
        return ticket

    async def start_quoted(self, *, staff_id, client_id, chat_id, ticket_id, quote_id):
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        try:
            ticket = self._active_ticket(**ids)
            saved = ticket.get('probe_session')
            if not isinstance(saved, dict) or saved.get('quote_id') != quote_id:
                raise ProbePreflightError('automatic quote unavailable')
            hosts, units = await self.choices(**ids)
            fresh = self._active_ticket(**ids)
            choice = choose(fresh.get('history'), hosts, units, now=self.clock())
            if choice is None or choice.selection != saved.get('target_id'):
                raise ProbePreflightError('customer facts changed')
            if (await self.subscription_check(client_id)) is not True:
                raise ProbePreflightError('subscription no longer ready')
            self._active_ticket(**ids)
            await self._plan(choice.selection, require_live_host=True, require_available=True)
            fresh = self._active_ticket(**ids)
            choice = choose(fresh.get('history'), hosts, units, now=self.clock())
            if choice is None or choice.selection != saved.get('target_id'):
                raise ProbePreflightError('customer facts changed')
        except ProbePreflightError:
            raise
        except (ProbeError, ValueError, TypeError) as exc:
            raise ProbePreflightError('automatic preflight unavailable') from exc
        # All local checks are complete. Any failure from here on can hide a
        # charge and must remain unresolved rather than be retried.
        return await self.broker.start_quoted(self.project, quote_id, **ids)


class AutoProbe:
    def __init__(self, adapter: AutoSelectionProbe, *, subscription_check,
                 clock=lambda: datetime.now(timezone.utc)):
        if not callable(subscription_check):
            raise ValueError('subscription check required')
        self.adapter = adapter
        self.session = TicketProbeSession(adapter, clock=clock)
        self.clock = clock
        self.subscription_check = subscription_check

    @staticmethod
    def _time(value):
        if not isinstance(value, datetime):
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value

    @classmethod
    def _locally_blocked(cls, ticket, now):
        """Cheap fail-closed guard; Mongo and SQLite still enforce atomically."""
        auto = ticket.get('auto_probe')
        if isinstance(auto, dict) and 'next_at' in auto:
            next_at = cls._time(auto['next_at'])
            if next_at is None or next_at > now:
                return True
        session = ticket.get('probe_session')
        if not isinstance(session, dict):
            return False
        if 'started_at' in session:
            started = cls._time(session['started_at'])
            if started is None or started > now - timedelta(hours=6):
                return True
        if session.get('state') in ('starting', 'unknown', 'recovering', 'preparing'):
            return True
        if session.get('state') == 'quoted':
            expires = cls._time(session.get('expires_at'))
            return expires is None or expires > now
        return False

    async def run(self, *, client_id: int, chat_id: int, ticket_id: int):
        ids = {'staff_id': AUTO_ACTOR, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        ticket = self.adapter._active_ticket(**ids)
        if basic_facts(ticket.get('history'), now=self.clock()) is None:
            return 'insufficient', None, None
        if self._locally_blocked(ticket, self.clock()):
            return 'cooldown_or_pending', None, None
        if (await self.subscription_check(client_id)) is not True:
            return 'subscription_unverified', None, None
        hosts, units = await self.adapter.choices(**ids)
        ticket = self.adapter._active_ticket(**ids)
        now = self.clock()
        base = {'client_id': client_id, 'support_chat_id': chat_id, 'topic_id': ticket_id,
                'is_removed': {'$ne': True}, 'status': {'$nin': ['closed', 'escalated', 'suspicious']},
                'ai_disabled': {'$ne': True}}
        status, choice = resolve(ticket.get('history'), hosts, units, now=now)
        if status == 'point_unavailable':
            notice = self.adapter.db.tickets.find_one_and_update(base | {'$or': [
                {'auto_probe_notice.next_at': {'$exists': False}},
                {'auto_probe_notice.next_at': {'$lte': now}},
            ]}, {'$set': {'auto_probe_notice': {'next_at': now + timedelta(hours=1)}}},
                return_document=ReturnDocument.AFTER)
            return ('point_unavailable' if notice else 'notice_suppressed'), choice, None
        if status != 'ready' or choice is None:
            return 'insufficient', None, None
        version = uuid.uuid4().hex
        selector = base | {'$and': [
            {'$or': [{'auto_probe.next_at': {'$exists': False}}, {'auto_probe.next_at': {'$lte': now}}]},
            {'$or': [{'probe_session.started_at': {'$exists': False}},
                     {'probe_session.started_at': {'$lte': now - timedelta(hours=6)}}]},
            {'$or': [{'probe_session': {'$exists': False}},
                     {'probe_session.state': {'$in': ['done', 'unavailable', 'expired']}},
                     {'probe_session.state': 'quoted', 'probe_session.expires_at': {'$lte': now}}]},
        ]}
        claimed = self.adapter.db.tickets.find_one_and_update(selector, {'$set': {'auto_probe': {
            'version': version, 'state': 'claimed', 'next_at': now + timedelta(hours=6),
            'selection': choice.selection, 'created_at': now}}}, return_document=ReturnDocument.AFTER)
        if not claimed:
            return 'cooldown_or_pending', None, None
        current = base | {'auto_probe.version': version}
        try:
            quote = await self.session.quote(**ids, selected_target_id=choice.selection)
            if quote.state != 'ready' or quote.quote is None:
                raise ProbePreflightError('automatic quote unavailable')
        except Exception:
            # Price preview is read-only. No paid request was sent; a later
            # customer message may trigger a fresh attempt after a short pause.
            self.adapter.db.tickets.update_one(current, {'$set': {'auto_probe.state': 'preflight',
                'auto_probe.next_at': self.clock() + timedelta(minutes=5)}})
            return 'preflight', choice, None
        try:
            result = await self.session.start(**ids, expected_quote_id=quote.quote.quote_id)
        except ProbeLimitError:
            self.adapter.db.tickets.update_one(current, {'$set': {'auto_probe.state': 'limit'}})
            return 'limit', choice, None
        except ProbePreflightError:
            self.adapter.db.tickets.update_one(current, {'$set': {'auto_probe.state': 'preflight',
                'auto_probe.next_at': self.clock() + timedelta(minutes=5)}})
            return 'preflight', choice, None
        except Exception:
            # Unknown outcome stays in the ticket and coordinator; no retry.
            self.adapter.db.tickets.update_one(current, {'$set': {'auto_probe.state': 'unknown'}})
            return 'unknown', choice, None
        evidence = result.evidence
        matches = (result.state == 'done' and evidence is not None and evidence.provider == 'bscheker-tcp'
                   and evidence.target_id == choice.selection.split('_', 1)[0]
                   and evidence.operator == choice.operator and DISTRICTS.get(evidence.region) == choice.district
                   and evidence.result in ('passed', 'failed'))
        state = 'done' if matches else 'unknown'
        fields = {'auto_probe.state': state}
        if matches:
            fields['auto_probe.result'] = evidence.result
            fields['auto_probe.checked_at'] = evidence.checked_at
            fields['auto_probe.operator'] = choice.operator
            fields['auto_probe.district'] = choice.district
        self.adapter.db.tickets.update_one(current, {'$set': fields})
        return state, choice, result
