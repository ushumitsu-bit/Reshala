"""Persist quote/confirmation before calls; no Telegram messages or paid retries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import uuid

from pymongo import ReturnDocument

from .probe_jobs import ProbeError, ProbeLimitError, ProbeOutcome, ProbePreflightError
from .ticket_probe import TicketProbe, TicketQuote


class TicketProbeSession:
    """One active proposal per ticket; Mongo updates serialize concurrent presses."""

    def __init__(self, adapter: TicketProbe, *, clock=lambda: datetime.now(timezone.utc)):
        self.adapter, self.clock = adapter, clock

    def _base(self, ids: dict) -> dict:
        self.adapter._active_ticket(ids['staff_id'], ids['client_id'], ids['chat_id'], ids['ticket_id'])
        return {'client_id': ids['client_id'], 'support_chat_id': ids['chat_id'], 'topic_id': ids['ticket_id'],
                'is_removed': {'$ne': True}, 'status': {'$ne': 'closed'}}

    async def quote(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int,
                    selected_target_id: str) -> TicketQuote:
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        base = self._base(ids)
        if not isinstance(selected_target_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', selected_target_id):
            raise ProbeError('invalid configured target identifier')
        version = uuid.uuid4().hex
        now = self.clock()
        selector = base | {'$or': [{'probe_session': {'$exists': False}},
                                   {'probe_session.state': {'$in': ['unavailable', 'expired', 'done']}},
                                   {'probe_session.state': 'preparing',
                                    'probe_session.created_at': {'$lte': now - timedelta(minutes=3)}},
                                   {'probe_session.state': 'quoted', 'probe_session.expires_at': {'$lte': now}}]}
        claimed = self.adapter.db.tickets.find_one_and_update(selector, {'$set': {'probe_session': {
            'version': version, 'state': 'preparing', 'staff_id': staff_id, 'target_id': selected_target_id,
            'created_at': now}}}, return_document=ReturnDocument.AFTER)
        if not claimed:
            raise ProbeError('ticket already has an unresolved probe')
        try:
            result = await self.adapter.quote(**ids, selected_target_id=selected_target_id)
        except Exception:
            self.adapter.db.tickets.update_one(base | {'probe_session.version': version,
                'probe_session.state': 'preparing'}, {'$set': {'probe_session.state': 'unavailable'}})
            raise
        if result.state != 'ready' or result.quote is None:
            self.adapter.db.tickets.update_one(base | {'probe_session.version': version,
                'probe_session.state': 'preparing'}, {'$set': {'probe_session.state': 'unavailable'}})
            return result
        update = self.adapter.db.tickets.update_one(base | {'probe_session.version': version,
            'probe_session.state': 'preparing'}, {'$set': {'probe_session.state': 'quoted',
            'probe_session.quote_id': result.quote.quote_id, 'probe_session.cost_kopeks': result.quote.cost_kopeks,
            'probe_session.expires_at': now + timedelta(seconds=60)}})
        if not update.modified_count:
            raise ProbeError('ticket changed during quote')
        return result

    async def start(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int,
                    expected_quote_id: str | None = None) -> ProbeOutcome:
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        base = self._base(ids)
        selector = base | {'probe_session.staff_id': staff_id, 'probe_session.state': 'quoted',
                           'probe_session.expires_at': {'$gt': self.clock()}}
        if expected_quote_id is not None:
            if not isinstance(expected_quote_id, str) or not expected_quote_id.isascii() or not 1 <= len(expected_quote_id) <= 64:
                raise ProbeError('invalid confirmation')
            selector['probe_session.quote_id'] = expected_quote_id
        claimed = self.adapter.db.tickets.find_one_and_update(selector,
            {'$set': {'probe_session.state': 'starting', 'probe_session.started_at': self.clock()}},
            return_document=ReturnDocument.AFTER)
        if not claimed:
            raise ProbeError('quote unavailable or already confirmed')
        session = claimed['probe_session']
        if (not isinstance(session, dict) or not isinstance(session.get('version'), str)
                or not isinstance(session.get('quote_id'), str)):
            raise ProbeError('invalid saved quote')
        current = base | {'probe_session.version': session['version'], 'probe_session.state': 'starting'}
        try:
            result = await self.adapter.start_quoted(**ids, quote_id=session['quote_id'])
        except (ProbeLimitError, ProbePreflightError):
            self.adapter.db.tickets.update_one(current, {'$set': {'probe_session.state': 'unavailable'}})
            raise
        except Exception:
            # A lost response might hide a charge; never create a new job here.
            self.adapter.db.tickets.update_one(current, {'$set': {'probe_session.state': 'unknown'}})
            raise
        fields = {'probe_session.state': 'done' if result.state == 'done' and result.evidence else 'unknown',
                  'probe_session.job_id': result.job_id, 'probe_session.cost_overrun': result.cost_overrun}
        if result.evidence:
            fields['probe_session.result'] = result.evidence.result
            fields['probe_session.checked_at'] = result.evidence.checked_at
        updated = self.adapter.db.tickets.update_one(current, {'$set': fields})
        if not updated.matched_count:
            raise ProbeError('ticket changed during probe; outcome remains in broker')
        return result

    async def receipt(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int,
                      expected_quote_id: str | None = None) -> ProbeOutcome:
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        base = self._base(ids)
        selector = base | {'probe_session.staff_id': staff_id,
            'probe_session.state': {'$in': ['starting', 'unknown', 'recovering', 'done']}}
        if expected_quote_id is not None:
            if not isinstance(expected_quote_id, str) or not expected_quote_id.isascii() or not 1 <= len(expected_quote_id) <= 64:
                raise ProbeError('invalid confirmation')
            selector['probe_session.quote_id'] = expected_quote_id
        ticket = self.adapter.db.tickets.find_one(selector)
        if not ticket or not isinstance(ticket.get('probe_session'), dict):
            raise ProbeError('unresolved probe not found')
        session = ticket['probe_session']
        if any(not isinstance(session.get(k), str) for k in ('version', 'target_id', 'quote_id')):
            raise ProbeError('invalid saved receipt')
        result = await self.adapter.receipt(**ids, selected_target_id=session['target_id'], quote_id=session['quote_id'])
        if session.get('state') == 'done' and (result.state != 'done' or result.evidence is None):
            raise ProbeError('saved completed result cannot be downgraded')
        state = ('done' if result.state == 'done' and result.evidence else
                 'recovering' if session.get('state') == 'recovering' else 'unknown')
        fields = {'probe_session.state': state,
                  'probe_session.job_id': result.job_id, 'probe_session.cost_overrun': result.cost_overrun}
        if result.evidence:
            fields['probe_session.result'] = result.evidence.result
            fields['probe_session.checked_at'] = result.evidence.checked_at
        updated = self.adapter.db.tickets.update_one(base | {'probe_session.version': session['version'],
            'probe_session.state': {'$in': ['starting', 'unknown', 'recovering', 'done']}}, {'$set': fields})
        if not updated.matched_count:
            raise ProbeError('ticket changed during receipt lookup')
        return result

    async def resume(self, *, staff_id: int, client_id: int, chat_id: int, ticket_id: int) -> ProbeOutcome:
        """Explicitly retry a known job, with the original provider key only."""
        ids = {'staff_id': staff_id, 'client_id': client_id, 'chat_id': chat_id, 'ticket_id': ticket_id}
        base = self._base(ids)
        ticket = self.adapter.db.tickets.find_one(base | {'probe_session.staff_id': staff_id,
                                                         'probe_session.state': {'$in': ['unknown', 'recovering']}})
        session = ticket.get('probe_session') if ticket else None
        if (not isinstance(session, dict) or any(not isinstance(session.get(k), str)
                                                 for k in ('version', 'target_id', 'job_id'))):
            raise ProbeError('known unresolved job required')
        selector = base | {'probe_session.staff_id': staff_id, 'probe_session.version': session['version'],
                           'probe_session.job_id': session['job_id'], '$or': [
                               {'probe_session.state': 'unknown'},
                               {'probe_session.state': 'recovering',
                                'probe_session.recovery_started_at': {'$lte': self.clock() - timedelta(minutes=5)}}]}
        claimed = self.adapter.db.tickets.find_one_and_update(selector,
            {'$set': {'probe_session.state': 'recovering', 'probe_session.recovery_started_at': self.clock()}},
            return_document=ReturnDocument.AFTER)
        if not claimed:
            raise ProbeError('job is already being recovered')
        current = base | {'probe_session.staff_id': staff_id, 'probe_session.version': session['version'],
                          'probe_session.job_id': session['job_id'], 'probe_session.state': 'recovering'}
        try:
            result = await self.adapter.resume(**ids, selected_target_id=session['target_id'], job_id=session['job_id'])
        except Exception:
            self.adapter.db.tickets.update_one(current, {'$set': {'probe_session.state': 'unknown'}})
            raise
        fields = {'probe_session.state': 'done' if result.state == 'done' and result.evidence else 'unknown',
                  'probe_session.job_id': result.job_id, 'probe_session.cost_overrun': result.cost_overrun}
        if result.evidence:
            fields['probe_session.result'] = result.evidence.result
            fields['probe_session.checked_at'] = result.evidence.checked_at
        updated = self.adapter.db.tickets.update_one(current, {'$set': fields})
        if not updated.matched_count:
            raise ProbeError('ticket changed during recovery; outcome remains in broker')
        return result
