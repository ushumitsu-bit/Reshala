import asyncio
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx

from diagnostics.bscheker_preview import BschekerPreview, Target, Unit
from diagnostics.probe_jobs import BschekerJobs, ProbeError, ProbeLedger


class JobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = ProbeLedger(Path(self.dir.name) / 'jobs.sqlite')
        self.now = 1800000000.0
        self.calls = []

    def tearDown(self):
        self.dir.cleanup()

    def test_incompatible_ledger_is_not_silently_used(self):
        path = Path(self.dir.name) / 'old.sqlite'
        with closing(sqlite3.connect(path)) as con:
            con.execute('CREATE TABLE jobs (job_id TEXT)')
            con.commit()
        with self.assertRaises(ProbeError):
            ProbeLedger(path)

    def make_runner(self, client, *, enabled=True, monthly=100, account='shared-account'):
        preview = BschekerPreview('https://api.invalid/v1', 'secret-api-key',
            {'a': Target('example.com', 443), 'b': Target('example.net', 443)},
            [Unit('sim-1', 'MTS', 'Moscow')], 100, client)
        return BschekerJobs(preview, self.ledger, account, monthly, enabled=enabled, clock=lambda: self.now)

    @staticmethod
    def reply(request, ok=True, amount=20):
        data = json.loads(request.content)
        return {'cost_credits': amount, 'by_target': {data['targets'][0]: {'by_operator': {
            data['operators'][0]: {'ok': True, 'tcp': {'ok': ok}}}}}}

    async def test_disabled_default_does_not_contact_provider(self):
        def handler(req):
            self.fail('unexpected request')
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await self.make_runner(client, enabled=False).start('a', 'MTS', 'Moscow')
        self.assertEqual(result.state, 'disabled')
        self.assertIsNone(result.job_id)

    async def test_timeout_keeps_reservation_and_retry_reuses_same_key_and_body(self):
        first = True
        def handler(req):
            nonlocal first
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20})
            self.calls.append((req.headers['Idempotency-Key'], req.content))
            if first:
                first = False
                raise httpx.ReadTimeout('simulated', request=req)
            return httpx.Response(200, json=self.reply(req))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            jobs = self.make_runner(client)
            result = await jobs.start('a', 'MTS', 'Moscow')
            self.assertEqual(result.state, 'unknown')
            again = await jobs.start('a', 'MTS', 'Moscow')
            self.assertEqual(again.job_id, result.job_id)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual((await jobs.resume(result.job_id)).state, 'unknown')
            self.assertEqual(len(self.calls), 1)
            self.now += 61
            recovered = await jobs.resume(result.job_id)
            self.assertEqual(recovered.state, 'done')
            self.assertEqual(recovered.evidence.result, 'passed')
            self.assertEqual(self.calls[0], self.calls[1])
        raw = Path(self.ledger.path).read_bytes()
        self.assertNotIn(b'secret-api-key', raw)
        self.assertNotIn(b'vless://', raw)

    async def test_budget_and_cache_are_enforced(self):
        def handler(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20})
            self.calls.append(req)
            return httpx.Response(200, json=self.reply(req))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            jobs = self.make_runner(client, monthly=30)
            result = await jobs.start('a', 'MTS', 'Moscow')
            cached = await jobs.start('a', 'MTS', 'Moscow')
            self.assertTrue(cached.reused)
            self.assertEqual(cached.job_id, result.job_id)
            self.assertEqual(len(self.calls), 1)
            with self.assertRaises(ProbeError):
                await jobs.start('b', 'MTS', 'Moscow')

    async def test_cached_result_does_not_require_new_provider_preview(self):
        available = True
        def handler(req):
            nonlocal available
            if req.url.path.endswith('/preview'):
                if not available:
                    raise httpx.ReadTimeout('preview unavailable', request=req)
                return httpx.Response(200, json={'cost_credits': 20})
            return httpx.Response(200, json=self.reply(req))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            jobs = self.make_runner(client)
            first = await jobs.start('a', 'MTS', 'Moscow')
            available = False
            cached = await jobs.start('a', 'MTS', 'Moscow')
            self.assertEqual(cached.job_id, first.job_id)
            self.assertTrue(cached.reused)

    async def test_simultaneous_identical_requests_start_one_paid_call(self):
        started = asyncio.Event()
        finish = asyncio.Event()
        async def handler(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20})
            self.calls.append(req)
            started.set()
            await finish.wait()
            return httpx.Response(200, json=self.reply(req))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            jobs = self.make_runner(client)
            task = asyncio.create_task(jobs.start('a', 'MTS', 'Moscow'))
            await started.wait()
            other = await jobs.start('a', 'MTS', 'Moscow')
            self.assertTrue(other.reused)
            self.assertEqual(other.state, 'inflight')
            finish.set()
            self.assertEqual((await task).state, 'done')
            self.assertEqual(len(self.calls), 1)

    async def test_actual_cost_above_quote_is_reported_and_held_in_budget(self):
        def handler(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20})
            return httpx.Response(200, json=self.reply(req, amount=50))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            jobs = self.make_runner(client, monthly=40)
            result = await jobs.start('a', 'MTS', 'Moscow')
            self.assertTrue(result.cost_overrun)
            self.assertEqual(self.ledger.get(result.job_id)['amount'], 50)
            with self.assertRaises(ProbeError):
                await jobs.start('b', 'MTS', 'Moscow')

    def test_expired_lease_cannot_be_finished_by_previous_worker(self):
        row, _ = self.ledger.reserve(account='a', fingerprint='f', request='{}', target_id='x',
            operator='MTS', region='Moscow', amount=20, monthly_limit=100, now=1000, cache_ttl=1800)
        first = self.ledger.claim(row['job_id'], 'a', 1000, 30)
        second = self.ledger.claim(row['job_id'], 'a', 1031, 30)
        self.ledger.finish(row['job_id'], first['lease_id'], 1032, 'passed', 20)
        self.assertEqual(self.ledger.get(row['job_id'])['state'], 'inflight')
        self.ledger.finish(row['job_id'], second['lease_id'], 1033, 'failed', 20)
        self.assertEqual(self.ledger.get(row['job_id'])['verdict'], 'failed')

    async def test_changed_request_is_never_sent(self):
        def handler(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20})
            raise httpx.ReadTimeout('simulated', request=req)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            jobs = self.make_runner(client)
            result = await jobs.start('a', 'MTS', 'Moscow')
            with closing(sqlite3.connect(self.ledger.path)) as con:
                con.execute("UPDATE jobs SET request='{}' WHERE job_id=?", (result.job_id,))
                con.commit()
            self.now += 61
            with self.assertRaises(ProbeError):
                await jobs.resume(result.job_id)


if __name__ == '__main__':
    unittest.main()
