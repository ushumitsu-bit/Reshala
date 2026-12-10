import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from diagnostics.bscheker_preview import Target, Unit
from diagnostics.probe_jobs import ProbeError, ProbeLedger, ProbeLimitError
from diagnostics.probe_plan import ProbePlan
from diagnostics.shared_probe_broker import SharedProbeBroker


async def online(unit): return True


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ledger = ProbeLedger(Path(self.dir.name) / 'budget.sqlite')
        self.unit = Unit('mts|szfo|on', 'МТС', 'szfo')
        self.plan = ProbePlan('ready_for_quote', 'entry', self.unit, 'Санкт-Петербург', 'СЗФО')
        self.now = 1800000000.0
        self.calls = []
        self.price = 20

    def broker(self, client, enabled=True, monthly=50000):
        return SharedProbeBroker(client=client, api_url='https://provider.invalid/v1', api_key='fake-key',
            ledger=self.ledger, targets={'devx': {'entry': Target('devx.example.com', 443)},
                'saccess': {'entry': Target('saccess.example.com', 443)}},
            allowed_units={self.unit}, monthly_limit_kopeks=monthly, per_job_limit_kopeks=50000, binding_key=b'k' * 32,
            enabled=enabled, clock=lambda: self.now, unit_verifier=online)

    def handler(self, req):
        body = json.loads(req.content)
        if req.url.path.endswith('/preview'):
            return httpx.Response(200, json={'cost_credits': self.price, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
        self.calls.append(req)
        return httpx.Response(200, json={'cost_credits': self.price,
            'by_target': {body['targets'][0]: {'by_operator': {body['operators'][0]: {
                'ok': True, 'tcp': {'ok': True}}}}}})

    async def test_disabled_default_makes_no_request(self):
        def unexpected(req): self.fail('unexpected network')
        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
            with self.assertRaises(ProbeError): await self.broker(client, enabled=False).quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)

    async def test_unit_that_goes_offline_between_quote_and_start_never_runs(self):
        available = [True]
        async def verifier(unit): return available[0]
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            broker = self.broker(client)
            broker._unit_verifier = verifier
            quote = await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            available[0] = False
            with self.assertRaises(ProbeError):
                await broker.start_quoted('devx', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 0)

    async def test_enabled_broker_requires_live_unit_verifier(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            with self.assertRaises(ValueError):
                SharedProbeBroker(client=client, api_url='https://provider.invalid/v1', api_key='fake-key',
                    ledger=self.ledger, targets={'devx': {}}, allowed_units={self.unit}, monthly_limit_kopeks=50000,
                    per_job_limit_kopeks=1000, binding_key=b'k' * 32, enabled=True)

    async def test_shared_budget_across_two_projects(self):
        self.price = 40000
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            broker = self.broker(client)
            quote = await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            self.assertEqual(quote.district, 'СЗФО')
            self.assertEqual((await broker.start_quoted('devx', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)).state, 'done')
            self.price = 20000
            other = await broker.quote('saccess', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            with self.assertRaises(ProbeError): await broker.start_quoted('saccess', other.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 1)

    async def test_ticket_cooldown_does_not_depend_on_staff_identity(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            broker = self.broker(client)
            broker.targets['devx']['entry2'] = Target('second.example.com', 443)
            first = await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            await broker.start_quoted('devx', first.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            other_plan = ProbePlan('ready_for_quote', 'entry2', self.unit)
            second = await broker.quote('devx', other_plan, staff_id=6, client_id=123, chat_id=-99, ticket_id=7)
            with self.assertRaises(ProbeError):
                await broker.start_quoted('devx', second.quote_id, staff_id=6, client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 1)

    async def test_daily_job_count_is_shared_between_projects(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            broker = self.broker(client)
            for n in range(6):
                project = 'devx' if n % 2 == 0 else 'saccess'
                alias = 'extra' + str(n)
                broker.targets[project][alias] = Target('host' + str(n) + '.example.com', 443)
                plan = ProbePlan('ready_for_quote', alias, self.unit)
                ids = {'staff_id': 5, 'client_id': 123 + n, 'chat_id': -99, 'ticket_id': 7 + n}
                quote = await broker.quote(project, plan, **ids)
                broker._last_finished = 0
                if n < 5:
                    await broker.start_quoted(project, quote.quote_id, **ids)
                else:
                    with self.assertRaises(ProbeLimitError):
                        await broker.start_quoted(project, quote.quote_id, **ids)
        self.assertEqual(len(self.calls), 5)

    async def test_quote_bound_to_project_and_single_use(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            broker = self.broker(client)
            quote = await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            with self.assertRaises(ProbeError): await broker.start_quoted('saccess', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            with self.assertRaises(ProbeError): await broker.start_quoted('devx', quote.quote_id, staff_id=6, client_id=123, chat_id=-99, ticket_id=7)
            with self.assertRaises(ProbeError): await broker.start_quoted('devx', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=8)
            self.assertEqual((await broker.start_quoted('devx', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)).state, 'done')
            with self.assertRaises(ProbeError): await broker.start_quoted('devx', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 1)

    async def test_higher_requote_and_expired_quote_do_not_run(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            broker = self.broker(client)
            quote = await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            self.price += 1
            with self.assertRaises(ProbeError): await broker.start_quoted('devx', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            later = await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            self.now += 121
            with self.assertRaises(ProbeError): await broker.start_quoted('devx', later.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 0)

    async def test_untrusted_project_target_or_unit_is_refused(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            broker = self.broker(client)
            for project, plan in [('other', self.plan), ('devx', ProbePlan('ready_for_quote', 'other', self.unit)),
                                  ('devx', ProbePlan('ready_for_quote', 'entry', Unit('bad', 'МТС', 'szfo')))]:
                with self.assertRaises(ProbeError): await broker.quote(project, plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 0)

    async def test_parallel_projects_reserve_against_the_same_cap(self):
        paid_started = asyncio.Event()
        release = asyncio.Event()
        self.price = 40000

        async def handler(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': self.price, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
            self.calls.append(req)
            paid_started.set()
            await release.wait()
            body = json.loads(req.content)
            return httpx.Response(200, json={'cost_credits': self.price,
                'by_target': {body['targets'][0]: {'by_operator': {body['operators'][0]: {
                    'ok': True, 'tcp': {'ok': True}}}}}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            broker = self.broker(client)
            first = await broker.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            second = await broker.quote('saccess', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            task = asyncio.create_task(broker.start_quoted('devx', first.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7))
            await paid_started.wait()
            with self.assertRaises(ProbeError):
                await broker.start_quoted('saccess', second.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            release.set()
            self.assertEqual((await task).state, 'done')
            # Busy did not consume the quote; after the first finishes the
            # shared budget, rather than a second charge, rejects this one.
            with self.assertRaises(ProbeError):
                await broker.start_quoted('saccess', second.quote_id, staff_id=5,
                                          client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 1)

    async def test_spending_is_preserved_when_broker_is_recreated(self):
        self.price = 40000
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            first = self.broker(client)
            quote = await first.quote('devx', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            await first.start_quoted('devx', quote.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            second = self.broker(client)
            quote2 = await second.quote('saccess', self.plan, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
            with self.assertRaises(ProbeError): await second.start_quoted('saccess', quote2.quote_id, staff_id=5, client_id=123, chat_id=-99, ticket_id=7)
        self.assertEqual(len(self.calls), 1)

    async def test_recovery_after_restart_uses_same_key_and_ticket_binding(self):
        attempts = []

        def handler(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
            attempts.append((req.headers['Idempotency-Key'], req.content))
            if len(attempts) == 1:
                raise httpx.ReadTimeout('simulated', request=req)
            return self.handler(req)

        ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            broker = self.broker(client)
            quote = await broker.quote('devx', self.plan, **ids)
            pending = await broker.start_quoted('devx', quote.quote_id, **ids)
            self.assertEqual(pending.state, 'unknown')
            self.now += 61
            restarted = self.broker(client)
            for other_ids in (ids | {'staff_id': 6}, ids | {'ticket_id': 8}, ids | {'chat_id': -100}):
                with self.assertRaises(ProbeError):
                    await restarted.resume('devx', self.plan, pending.job_id, **other_ids)
            with self.assertRaises(ProbeError):
                await restarted.resume('saccess', self.plan, pending.job_id, **ids)
            self.assertEqual(len(attempts), 1)
            done = await restarted.resume('devx', self.plan, pending.job_id, **ids)
            self.assertEqual(done.state, 'done')
            self.assertEqual(attempts[0], attempts[1])
        self.assertNotIn(b'fake-key', Path(self.ledger.path).read_bytes())
        self.assertNotIn(b'kkkkkkkkkkkkkkkk', Path(self.ledger.path).read_bytes())

    async def test_recovery_refuses_a_changed_configured_target(self):
        def timeout(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
            raise httpx.ReadTimeout('simulated', request=req)
        ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
            broker = self.broker(client)
            quote = await broker.quote('devx', self.plan, **ids)
            pending = await broker.start_quoted('devx', quote.quote_id, **ids)
            broker.targets['devx']['entry'] = Target('changed.example.com', 443)
            self.now += 61
            with self.assertRaises(ProbeError):
                await broker.resume('devx', self.plan, pending.job_id, **ids)

    async def test_old_unknown_job_is_never_replayed_automatically(self):
        attempts = []
        def timeout(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
            attempts.append(req)
            raise httpx.ReadTimeout('simulated', request=req)
        ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
            broker = self.broker(client)
            quote = await broker.quote('devx', self.plan, **ids)
            pending = await broker.start_quoted('devx', quote.quote_id, **ids)
            self.now += 3601
            with self.assertRaises(ProbeError):
                await broker.resume('devx', self.plan, pending.job_id, **ids)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.ledger.get(pending.job_id)['state'], 'unknown')

    async def test_lost_start_response_can_find_bound_job_without_provider_call(self):
        attempts = []
        def timeout(req):
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
            attempts.append(req)
            raise httpx.ReadTimeout('simulated', request=req)
        ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
            broker = self.broker(client)
            quote = await broker.quote('devx', self.plan, **ids)
            # The caller may lose this return value after the provider request.
            pending = await broker.start_quoted('devx', quote.quote_id, **ids)
            restarted = self.broker(client)
            with self.assertRaises(ProbeError):
                await restarted.receipt('devx', self.plan, quote.quote_id, **(ids | {'client_id': 124}))
            found = await restarted.receipt('devx', self.plan, quote.quote_id, **ids)
            self.assertEqual(found.job_id, pending.job_id)
            self.assertEqual(found.state, 'unknown')
            self.assertEqual(len(attempts), 1)
        self.assertNotIn(quote.quote_id.encode(), Path(self.ledger.path).read_bytes())


if __name__ == '__main__': unittest.main()
