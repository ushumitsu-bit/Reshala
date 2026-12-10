import unittest
import httpx

from diagnostics import Case
from diagnostics.triage import assess_ticket


class TicketTests(unittest.IsolatedAsyncioTestCase):
    async def evaluate(self, case, status='ACTIVE', used=10, limit=100):
        def handler(req):
            self.assertEqual(req.method, 'GET')
            self.assertEqual(req.url.path, '/api/users')
            return httpx.Response(200, json={'response': {'total': 1, 'users': [{
                'id': 42, 'telegramId': 123, 'status': status, 'expireAt': '2099-01-01T00:00:00Z',
                'trafficLimitBytes': limit, 'userTraffic': {'usedTrafficBytes': used},
            }]}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await assess_ticket({'remnawave_api_url': 'https://panel.invalid',
                                        'remnawave_api_token': 'test-token'}, case, client=client)

    async def test_complete_mobile_case_recommends_external_check_without_running_it(self):
        case = Case(123, network='mobile', operator='MTS', region='Moscow', target_id='allowed-host')
        result = await self.evaluate(case)
        self.assertTrue(result.needs_external_probe)
        self.assertEqual(result.probe_reason, 'eligible_for_configured_probe')
        self.assertEqual(result.result.external_check, 'not_run')
        self.assertNotIn('test-token', result.customer_message)

    async def test_missing_network_details_does_not_propose_paid_probe(self):
        result = await self.evaluate(Case(123, network='mobile'))
        self.assertFalse(result.needs_external_probe)
        self.assertEqual(result.probe_reason, 'target_operator_region_required')

    async def test_expired_or_limit_reached_does_not_propose_paid_probe(self):
        case = Case(123, network='mobile', operator='MTS', region='Moscow', target_id='allowed-host')
        for kwargs in ({'status': 'EXPIRED'}, {'used': 100, 'limit': 100}):
            result = await self.evaluate(case, **kwargs)
            self.assertFalse(result.needs_external_probe)

    async def test_wifi_case_does_not_propose_mobile_probe(self):
        case = Case(123, network='wifi', operator='MTS', region='Moscow', target_id='allowed-host')
        result = await self.evaluate(case)
        self.assertFalse(result.needs_external_probe)
        self.assertEqual(result.probe_reason, 'mobile_case_required')
