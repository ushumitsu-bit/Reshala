"""Disabled-by-default, durable single-target BSCHEKER probe coordinator.

This module is not wired to either support bot. Never persist API keys or
customer subscription links here. Unknown outcomes keep their budget reserved.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo

import httpx

from .bscheker_preview import BschekerPreview, PreviewError
from .core import ProbeEvidence


class ProbeError(Exception):
    pass


class ProbeLimitError(ProbeError):
    """Rejected before creating a billable reservation."""


class ProbePreflightError(ProbeError):
    """A local check failed before the broker was asked to spend."""


@dataclass(frozen=True)
class ProbeOutcome:
    job_id: str | None
    state: str
    evidence: ProbeEvidence | None = None
    reused: bool = False
    cost_overrun: bool = False


class ProbeLedger:
    """Single-host SQLite ledger. A shared account requires a shared ledger."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not self.path.parent.is_dir():
            raise ValueError('ledger directory must exist')
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        if os.name != 'nt':
            os.chmod(self.path, 0o600)
        with closing(self._connect()) as con:
            con.execute('''CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY, account TEXT NOT NULL, fingerprint TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE, request TEXT NOT NULL,
                target_id TEXT NOT NULL, operator TEXT NOT NULL, region TEXT NOT NULL,
                amount INTEGER NOT NULL, estimated INTEGER NOT NULL, budget_month TEXT NOT NULL,
                state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
                lease_until REAL NOT NULL DEFAULT 0, lease_id TEXT, verdict TEXT, checked_at TEXT
            )''')
            expected = {'job_id', 'account', 'fingerprint', 'idempotency_key', 'request',
                        'target_id', 'operator', 'region', 'amount', 'estimated', 'budget_month',
                        'state', 'created', 'updated', 'lease_until', 'lease_id', 'verdict', 'checked_at'}
            columns = {row['name'] for row in con.execute('PRAGMA table_info(jobs)')}
            if columns != expected:
                raise ProbeError('incompatible ledger schema; migration required')
            con.execute('''CREATE TABLE IF NOT EXISTS job_bindings (
                job_id TEXT NOT NULL, owner_hash TEXT NOT NULL,
                PRIMARY KEY (job_id, owner_hash)
            )''')
            if {r['name'] for r in con.execute('PRAGMA table_info(job_bindings)')} != {'job_id', 'owner_hash'}:
                raise ProbeError('incompatible binding schema; migration required')
            con.execute('''CREATE TABLE IF NOT EXISTS job_receipts (
                receipt_hash TEXT NOT NULL, owner_hash TEXT NOT NULL, job_id TEXT NOT NULL,
                PRIMARY KEY (receipt_hash, owner_hash)
            )''')
            if {r['name'] for r in con.execute('PRAGMA table_info(job_receipts)')} != {'receipt_hash', 'owner_hash', 'job_id'}:
                raise ProbeError('incompatible receipt schema; migration required')
            con.execute('''CREATE TABLE IF NOT EXISTS job_tickets (
                job_id TEXT PRIMARY KEY, ticket_hash TEXT NOT NULL
            )''')
            if {r['name'] for r in con.execute('PRAGMA table_info(job_tickets)')} != {'job_id', 'ticket_hash'}:
                raise ProbeError('incompatible ticket binding schema; migration required')
            con.execute('CREATE INDEX IF NOT EXISTS job_tickets_hash_idx ON job_tickets(ticket_hash)')

    def _connect(self):
        con = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        con.row_factory = sqlite3.Row
        return con

    def usage(self, account: str, now: float) -> dict[str, int]:
        local_now = datetime.fromtimestamp(now, ZoneInfo('Europe/Moscow'))
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        month = local_now.strftime('%Y-%m')
        with closing(self._connect()) as con:
            day = con.execute('SELECT COUNT(*) FROM jobs WHERE account=? AND created>=?',
                              (account, day_start)).fetchone()[0]
            month_count = con.execute('SELECT COUNT(*) FROM jobs WHERE account=? AND budget_month=?',
                                      (account, month)).fetchone()[0]
            amount = con.execute("SELECT COALESCE(SUM(amount),0) FROM jobs WHERE account=? AND (budget_month=? OR state!='done')",
                                 (account, month)).fetchone()[0]
        return {'daily_count': day, 'monthly_count': month_count, 'spent_kopeks': amount}

    def reserve(self, *, account: str, fingerprint: str, request: str, target_id: str,
                operator: str, region: str, amount: int, monthly_limit: int, now: float,
                cache_ttl: int, owner_hash: str | None = None,
                receipt_hash: str | None = None, ticket_hash: str | None = None,
                daily_jobs: int | None = None, monthly_jobs: int | None = None,
                ticket_cooldown: int | None = None) -> tuple[dict, bool]:
        # The owner's budget month is Moscow local time, not UTC.
        local_now = datetime.fromtimestamp(now, ZoneInfo('Europe/Moscow'))
        month = local_now.strftime('%Y-%m')
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        if any(value is not None and (type(value) is not int or value <= 0)
               for value in (daily_jobs, monthly_jobs, ticket_cooldown)):
            raise ProbeError('invalid count or cooldown limit')
        if ticket_cooldown is not None and (not isinstance(ticket_hash, str)
                                             or not re.fullmatch(r'[0-9a-f]{64}', ticket_hash)):
            raise ProbeError('ticket binding required')
        con = self._connect()
        try:
            con.execute('BEGIN IMMEDIATE')
            existing = con.execute('''SELECT * FROM jobs WHERE account=? AND fingerprint=?
                AND (state!='done' OR created>=?) ORDER BY created DESC LIMIT 1''',
                (account, fingerprint, now - cache_ttl)).fetchone()
            if existing:
                self._bind(con, existing['job_id'], owner_hash, receipt_hash)
                con.commit()
                return dict(existing), True
            if daily_jobs is not None:
                count = con.execute('SELECT COUNT(*) FROM jobs WHERE account=? AND created>=?',
                                    (account, day_start)).fetchone()[0]
                if count >= daily_jobs:
                    raise ProbeLimitError('daily job count reached')
            if monthly_jobs is not None:
                count = con.execute('SELECT COUNT(*) FROM jobs WHERE account=? AND budget_month=?',
                                    (account, month)).fetchone()[0]
                if count >= monthly_jobs:
                    raise ProbeLimitError('monthly job count reached')
            if ticket_cooldown is not None:
                recent = con.execute('''SELECT 1 FROM job_tickets t JOIN jobs j ON j.job_id=t.job_id
                    WHERE j.account=? AND t.ticket_hash=? AND j.created>? LIMIT 1''',
                    (account, ticket_hash, now - ticket_cooldown)).fetchone()
                if recent:
                    raise ProbeLimitError('ticket cooldown active')
            spent = con.execute("SELECT COALESCE(SUM(amount),0) FROM jobs WHERE account=? AND (budget_month=? OR state!='done')",
                                (account, month)).fetchone()[0]
            if spent + amount > monthly_limit:
                raise ProbeLimitError('monthly budget reached')
            ident, idem = str(uuid.uuid4()), str(uuid.uuid4())
            con.execute('''INSERT INTO jobs (job_id,account,fingerprint,idempotency_key,request,target_id,
                operator,region,amount,estimated,budget_month,state,created,updated)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (ident, account, fingerprint, idem, request, target_id, operator, region,
                 amount, amount, month, 'reserved', now, now))
            record = con.execute('SELECT * FROM jobs WHERE job_id=?', (ident,)).fetchone()
            self._bind(con, ident, owner_hash, receipt_hash)
            if ticket_hash:
                con.execute('INSERT INTO job_tickets (job_id,ticket_hash) VALUES (?,?)', (ident, ticket_hash))
            con.commit()
            return dict(record), False
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def get(self, job_id: str) -> dict | None:
        with closing(self._connect()) as con:
            row = con.execute('SELECT * FROM jobs WHERE job_id=?', (job_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _bind(con, job_id: str, owner_hash: str | None, receipt_hash: str | None) -> None:
        if receipt_hash and not owner_hash:
            raise ProbeError('receipt requires owner binding')
        if owner_hash:
            con.execute('INSERT OR IGNORE INTO job_bindings (job_id,owner_hash) VALUES (?,?)', (job_id, owner_hash))
        if receipt_hash:
            row = con.execute('SELECT job_id FROM job_receipts WHERE receipt_hash=? AND owner_hash=?',
                              (receipt_hash, owner_hash)).fetchone()
            if row and row['job_id'] != job_id:
                raise ProbeError('receipt already belongs to another job')
            con.execute('INSERT OR IGNORE INTO job_receipts (receipt_hash,owner_hash,job_id) VALUES (?,?,?)',
                        (receipt_hash, owner_hash, job_id))

    def bind_owner(self, account: str, job_id: str, owner_hash: str, receipt_hash: str | None = None) -> None:
        con = self._connect()
        try:
            con.execute('BEGIN IMMEDIATE')
            if not con.execute('SELECT 1 FROM jobs WHERE job_id=? AND account=?', (job_id, account)).fetchone():
                raise ProbeError('job not found')
            self._bind(con, job_id, owner_hash, receipt_hash)
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def owned_by(self, account: str, job_id: str, owner_hash: str) -> bool:
        with closing(self._connect()) as con:
            row = con.execute('''SELECT 1 FROM jobs j JOIN job_bindings b ON b.job_id=j.job_id
                                 WHERE j.job_id=? AND j.account=? AND b.owner_hash=?''',
                              (job_id, account, owner_hash)).fetchone()
            return bool(row)

    def receipt_job(self, account: str, receipt_hash: str, owner_hash: str) -> dict | None:
        with closing(self._connect()) as con:
            row = con.execute('''SELECT j.* FROM jobs j JOIN job_receipts r ON r.job_id=j.job_id
                                 WHERE j.account=? AND r.receipt_hash=? AND r.owner_hash=?''',
                              (account, receipt_hash, owner_hash)).fetchone()
            return dict(row) if row else None

    def reusable(self, account: str, fingerprint: str, now: float, cache_ttl: int) -> dict | None:
        with closing(self._connect()) as con:
            row = con.execute('''SELECT * FROM jobs WHERE account=? AND fingerprint=?
                AND (state!='done' OR created>=?) ORDER BY created DESC LIMIT 1''',
                (account, fingerprint, now - cache_ttl)).fetchone()
            return dict(row) if row else None

    def claim(self, job_id: str, account: str, now: float, lease_seconds: int) -> dict | None:
        con = self._connect()
        try:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM jobs WHERE job_id=? AND account=?', (job_id, account)).fetchone()
            if (not row or row['state'] == 'done'
                    or (row['state'] == 'inflight' and row['lease_until'] > now)
                    or (row['state'] == 'unknown' and row['updated'] + 60 > now)):
                con.commit()
                return None
            lease_id = str(uuid.uuid4())
            con.execute("UPDATE jobs SET state='inflight',updated=?,lease_until=?,lease_id=? WHERE job_id=?",
                        (now, now + lease_seconds, lease_id, job_id))
            row = con.execute('SELECT * FROM jobs WHERE job_id=?', (job_id,)).fetchone()
            con.commit()
            return dict(row)
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def finish(self, job_id: str, lease_id: str, now: float, verdict: str | None, actual: int | None) -> None:
        # A usable network result without a verifiable charge is not a settled
        # job: keep its reservation across month boundaries until reconciled.
        state = 'done' if verdict in ('passed', 'failed') and type(actual) is int and actual >= 0 else 'unknown'
        timestamp = datetime.fromtimestamp(now, timezone.utc).isoformat() if state == 'done' else None
        with closing(self._connect()) as con:
            # Keep the higher figure: a refund or unclear provider response does
            # not release budget automatically, and a higher charge is counted.
            con.execute('''UPDATE jobs SET state=?,updated=?,lease_until=0,lease_id=NULL,verdict=?,checked_at=?,
                amount=MAX(amount,?) WHERE job_id=? AND state='inflight' AND lease_id=? ''',
                (state, now, verdict, timestamp, actual if type(actual) is int and actual >= 0 else 0, job_id, lease_id))


def _verdict(payload: object, body: dict) -> str | None:
    if not isinstance(payload, dict) or payload.get('error'):
        return None
    try:
        leg = payload['by_target'][body['targets'][0]]['by_operator'][body['operators'][0]]
        tcp = leg['tcp']
        if leg.get('ok') is not True or not isinstance(tcp, dict):
            return None
        if tcp.get('ok') is True:
            return 'passed'
        if tcp.get('ok') is False:
            return 'failed'
    except (KeyError, TypeError, IndexError, AttributeError):
        pass
    return None


class BschekerJobs:
    def __init__(self, preview: BschekerPreview, ledger: ProbeLedger, account: str,
                 monthly_limit_kopeks: int, *, enabled: bool = False, cache_ttl: int = 1800,
                 lease_seconds: int = 240, clock=time.time, owner_hash: str | None = None,
                 receipt_hash: str | None = None, ticket_hash: str | None = None,
                 daily_jobs: int | None = None, monthly_jobs: int | None = None,
                 ticket_cooldown: int | None = None):
        if not account or type(monthly_limit_kopeks) is not int or monthly_limit_kopeks <= 0 or type(enabled) is not bool:
            raise ValueError('account and positive monthly limit required')
        if not 60 <= cache_ttl <= 3600 or not 30 <= lease_seconds <= 3600:
            raise ValueError('invalid cache or lease interval')
        if owner_hash is not None and (not isinstance(owner_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', owner_hash)):
            raise ValueError('invalid owner binding')
        if receipt_hash is not None and (not owner_hash or not isinstance(receipt_hash, str)
                                         or not re.fullmatch(r'[0-9a-f]{64}', receipt_hash)):
            raise ValueError('invalid receipt binding')
        self.preview, self.ledger, self.account = preview, ledger, account
        self.monthly_limit, self.enabled, self.cache_ttl, self.lease_seconds = monthly_limit_kopeks, enabled, cache_ttl, lease_seconds
        self.clock = clock
        self.owner_hash = owner_hash
        self.receipt_hash = receipt_hash
        self.ticket_hash, self.daily_jobs, self.monthly_jobs = ticket_hash, daily_jobs, monthly_jobs
        self.ticket_cooldown = ticket_cooldown

    async def start(self, target_id: str, operator: str, region: str, *,
                    max_quote_kopeks: int | None = None) -> ProbeOutcome:
        if not self.enabled:
            return ProbeOutcome(None, 'disabled')
        if max_quote_kopeks is not None and (type(max_quote_kopeks) is not int or max_quote_kopeks < 0):
            raise ValueError('invalid approved quote')
        unit, body = self.preview.prepare(target_id, operator, region)
        request = json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        fingerprint = hashlib.sha256(request.encode()).hexdigest()
        existing = self.ledger.reusable(self.account, fingerprint, self.clock(), self.cache_ttl)
        if existing:
            if self.owner_hash:
                self.ledger.bind_owner(self.account, existing['job_id'], self.owner_hash, self.receipt_hash)
            return self._outcome_for_case(existing, target_id, operator, region, True)
        quote = await self.preview.quote(target_id, operator, region)
        if not quote.within_job_limit or quote.unit_id != unit.identifier:
            raise ProbeError('job budget exceeded')
        if max_quote_kopeks is not None and quote.cost_kopeks > max_quote_kopeks:
            raise ProbeError('price increased; new quote required')
        record, reused = self.ledger.reserve(account=self.account, fingerprint=fingerprint, request=request,
            target_id=target_id, operator=operator, region=region, amount=quote.cost_kopeks,
            monthly_limit=self.monthly_limit, now=self.clock(), cache_ttl=self.cache_ttl,
            owner_hash=self.owner_hash, receipt_hash=self.receipt_hash, ticket_hash=self.ticket_hash,
            daily_jobs=self.daily_jobs, monthly_jobs=self.monthly_jobs, ticket_cooldown=self.ticket_cooldown)
        if reused:
            return self._outcome_for_case(record, target_id, operator, region, True)
        return await self.resume(record['job_id'])

    async def resume(self, job_id: str) -> ProbeOutcome:
        """Resume only with persisted request and idempotency key after a timeout."""
        if not self.enabled:
            return ProbeOutcome(None, 'disabled')
        record = self.ledger.get(job_id)
        if not record or record['account'] != self.account:
            raise ProbeError('job not found')
        if record['state'] == 'done':
            return self._outcome(record, True)
        # Do not assume the provider remembers an idempotency key indefinitely.
        # Old or clock-inconsistent jobs stay reserved for manual reconciliation.
        age = self.clock() - record['created']
        if not 0 <= age <= 3600:
            raise ProbeError('recovery window expired; manual reconciliation required')
        claimed = self.ledger.claim(job_id, self.account, self.clock(), self.lease_seconds)
        if claimed is None:
            return self._outcome(self.ledger.get(job_id), True)
        if hashlib.sha256(claimed['request'].encode()).hexdigest() != claimed['fingerprint']:
            self.ledger.finish(job_id, claimed['lease_id'], self.clock(), None, None)
            raise ProbeError('saved request integrity check failed')
        body = json.loads(claimed['request'])
        headers = dict(self.preview._headers, **{'Idempotency-Key': claimed['idempotency_key']})
        verdict = None
        actual = None
        try:
            # Provider checks can take minutes; the lease is longer than this timeout.
            response = await self.preview._client.post(self.preview._base + '/probe', headers=headers, json=body,
                                                       timeout=httpx.Timeout(210, connect=5), follow_redirects=False)
            response.raise_for_status()
            payload = response.json()
            verdict = _verdict(payload, body)
            actual = payload.get('cost_credits') if isinstance(payload, dict) else None
        except (httpx.HTTPError, ValueError, TypeError):
            # On timeout, error or malformed response we cannot know if charged.
            pass
        self.ledger.finish(job_id, claimed['lease_id'], self.clock(), verdict, actual)
        return self._outcome(self.ledger.get(job_id), False)

    @staticmethod
    def _outcome(record: dict, reused: bool) -> ProbeOutcome:
        evidence = None
        if record['state'] == 'done':
            evidence = ProbeEvidence('bscheker-tcp', record['target_id'], record['operator'], record['region'],
                                     record['verdict'], datetime.fromisoformat(record['checked_at']))
        return ProbeOutcome(record['job_id'], record['state'], evidence, reused, record['amount'] > record['estimated'])

    @classmethod
    def _outcome_for_case(cls, record: dict, target_id: str, operator: str, region: str, reused: bool) -> ProbeOutcome:
        # A match was made on the full identical external request, including
        # destination and unit; labels may differ between project configurations.
        result = cls._outcome(record, reused)
        if result.evidence is None:
            return result
        e = result.evidence
        return ProbeOutcome(result.job_id, result.state,
                            ProbeEvidence(e.provider, target_id, operator, region, e.result, e.checked_at), reused, result.cost_overrun)
