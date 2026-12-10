import json
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from diagnostics import Case, PanelError, ProbeEvidence, RemnawavePanel, diagnose
from diagnostics.support_adapter import diagnose_ticket
from diagnostics.bscheker_preview import BschekerPreview, PreviewError, Target, Unit


NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def profile(uid=1, status='ACTIVE', expiry='2027-01-01T00:00:00Z', limit=100, used=10):
    return {'id': uid, 'telegramId': 123, 'status': status, 'expireAt': expiry,
            'trafficLimitBytes': limit, 'userTraffic': {'usedTrafficBytes': used}}


class FakePanel:
    def __init__(self, profiles=None, node=None, fail=False):
        self.profiles = profiles or []
        self.node = node
        self.fail = fail

    async def profiles_for_telegram(self, _):
        if self.fail:
            raise PanelError('failure')
        return self.profiles

    async def find_node(self, _):
        return self.node


class CoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_not_found_and_api_failure_are_distinct(self):
        missing = await diagnose(Case(123), FakePanel(), NOW)
        unavailable = await diagnose(Case(123), FakePanel(fail=True), NOW)
        self.assertEqual(missing.findings[0].code, 'profile_not_found')
        self.assertEqual(unavailable.findings[0].code, 'panel_unavailable')
        self.assertTrue(missing.escalate and unavailable.escalate)

    async def test_multiple_profiles_do_not_select_arbitrarily(self):
        result = await diagnose(Case(123), FakePanel([profile(1), profile(2)]), NOW)
        self.assertEqual(result.findings[0].code, 'profile_ambiguous')
        result = await diagnose(Case(123), FakePanel([profile(1, 'EXPIRED'), profile(2)]), NOW)
        self.assertIn('multiple_profiles', [x.code for x in result.findings])
        self.assertIn('subscription_active', [x.code for x in result.findings])

    async def test_statuses_and_zero_traffic_limit(self):
        for status, expected in [('EXPIRED', 'expired'), ('LIMITED', 'limited'), ('DISABLED', 'disabled')]:
            r = await diagnose(Case(123), FakePanel([profile(status=status)]), NOW)
            self.assertEqual(r.findings[0].code, expected)
        r = await diagnose(Case(123), FakePanel([profile(limit=0, used=1234)]), NOW)
        self.assertIn('traffic_unlimited', [x.code for x in r.findings])
        self.assertNotIn('traffic_threshold', [x.code for x in r.findings])

    async def test_active_but_expired_or_limit_reached_is_inconsistent_not_blocked(self):
        p = profile(expiry='2020-01-01T00:00:00Z', limit=100, used=100)
        r = await diagnose(Case(123), FakePanel([p]), NOW)
        codes = [x.code for x in r.findings]
        self.assertIn('status_date_inconsistent', codes)
        self.assertIn('traffic_threshold', codes)
        self.assertNotIn('limited', codes)
        self.assertTrue(r.escalate)

    async def test_node_connected_does_not_prove_customer_connection(self):
        node = {'uuid': 'a', 'isConnected': True, 'isDisabled': False}
        r = await diagnose(Case(123, selected_node_uuid='a'), FakePanel([profile()], node), NOW)
        message = next(x.text for x in r.findings if x.code == 'node_connected')
        self.assertIn('ещё не проверено', message)
        self.assertNotIn('123', r.public_text())

    async def test_probe_must_match_case_and_be_fresh(self):
        case = Case(123, network='mobile', operator='МТС', region='Москва', target_id='host-1')
        probe = ProbeEvidence('bscheker', 'host-1', 'МТС', 'Москва', 'failed', NOW - timedelta(minutes=5))
        r = await diagnose(case, FakePanel([profile()]), NOW, probe)
        self.assertEqual(r.external_check, 'failed')
        self.assertIn('не установлены', next(x.text for x in r.findings if x.code == 'external_probe'))
        wrong = ProbeEvidence('bscheker', 'different', 'МТС', 'Москва', 'failed', NOW)
        r = await diagnose(case, FakePanel([profile()]), NOW, wrong)
        self.assertEqual(r.external_check, 'ignored_mismatch_or_stale')
        stale = ProbeEvidence('bscheker', 'host-1', 'МТС', 'Москва', 'failed', NOW - timedelta(minutes=31))
        r = await diagnose(case, FakePanel([profile()]), NOW, stale)
        self.assertEqual(r.external_check, 'ignored_mismatch_or_stale')


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_project_settings_are_isolated_and_missing_config_fails_closed(self):
        missing = await diagnose_ticket({}, Case(123))
        self.assertEqual(missing.findings[0].code, 'panel_not_configured')
        self.assertTrue(missing.escalate)
        calls = []
        def handler(req):
            calls.append((req.url.host, req.headers.get('authorization')))
            return httpx.Response(200, json={'response': {'total': 1, 'users': [profile()]}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for name in ('devx', 'saccess'):
                result = await diagnose_ticket({'remnawave_api_url': f'https://{name}.invalid',
                                                'remnawave_api_token': name + '-token'}, Case(123), client=client)
                self.assertEqual(result.findings[0].code, 'subscription_active')
        self.assertEqual(calls, [('devx.invalid', 'Bearer devx-token'), ('saccess.invalid', 'Bearer saccess-token')])

    async def test_pagination_uses_get_only_and_matches_telegram(self):
        calls = []
        def handler(req):
            calls.append((req.method, req.url.path))
            if req.url.path.endswith('/users'):
                rows = [profile(), {**profile(2), 'telegramId': 456}]
                return httpx.Response(200, json={'response': {'total': 2, 'users': rows}})
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            panel = RemnawavePanel('https://panel.invalid', 'test-token', client)
            rows = await panel.profiles_for_telegram(123)
        self.assertEqual(len(rows), 1)
        self.assertEqual(calls, [('GET', '/api/users')])

    async def test_incomplete_or_duplicate_pages_fail_closed(self):
        for duplicate in (False, True):
            def handler(req):
                first = int(req.url.params['start']) == 0
                row = [profile()] if first or duplicate else []
                return httpx.Response(200, json={'response': {'total': 2, 'users': row}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                panel = RemnawavePanel('https://panel.invalid', 'test-token', client)
                with self.assertRaises(PanelError):
                    await panel.profiles_for_telegram(123)

    async def test_api_401_does_not_leak_response_body_or_token(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(401, text='secret'))) as client:
            panel = RemnawavePanel('https://panel.invalid', 'secret-token', client)
            with self.assertRaises(PanelError) as cm:
                await panel.profiles_for_telegram(123)
            self.assertNotIn('secret', str(cm.exception))


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    def service(self, client, targets=None, units=None):
        return BschekerPreview('https://bsbord.invalid/v1', 'secret', targets or {'host': Target('example.com', 443)},
                               units or [Unit('unit-1', 'МТС', 'Москва')], 1000, client)

    async def test_only_preview_is_called_with_one_configured_tcp_target(self):
        requests = []
        def handler(req):
            requests.append(req)
            return httpx.Response(200, json={'cost_credits': 120, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await self.service(client).quote('host', 'МТС', 'Москва')
        self.assertEqual(result.cost_kopeks, 120)
        self.assertTrue(result.within_job_limit)
        self.assertEqual([(r.method, r.url.path) for r in requests], [('POST', '/v1/probe/preview')])
        self.assertNotIn('vless://', requests[0].content.decode())

    async def test_invalid_target_or_ambiguous_unit_fails_before_network(self):
        def handler(req):
            self.fail('unexpected external request')
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(PreviewError):
                await self.service(client).quote('unknown', 'МТС', 'Москва')
            with self.assertRaises(PreviewError):
                await self.service(client, {'host': Target('127.0.0.1', 443)}).quote('host', 'МТС', 'Москва')
            with self.assertRaises(PreviewError):
                await self.service(client, units=[Unit('a', 'МТС', 'Москва'), Unit('b', 'МТС', 'Москва')]).quote('host', 'МТС', 'Москва')

    async def test_unknown_price_fails_closed_and_over_limit_is_marked(self):
        for value in (None, -1, True):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={'cost_credits': value, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']}))) as client:
                with self.assertRaises(PreviewError):
                    await self.service(client).quote('host', 'МТС', 'Москва')
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={'cost_credits': 1001, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']}))) as client:
            self.assertFalse((await self.service(client).quote('host', 'МТС', 'Москва')).within_job_limit)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={'cost_credits': 0, 'error': {'code': 'bad'}}))) as client:
            with self.assertRaises(PreviewError):
                await self.service(client).quote('host', 'МТС', 'Москва')

    async def test_preview_must_confirm_exactly_requested_unit_and_target(self):
        for result in ({'cost_credits': 20},
                       {'cost_credits': 20, 'n_targets': 2, 'selected_units': ['unit-1']},
                       {'cost_credits': 20, 'n_targets': 1, 'selected_units': []},
                       {'cost_credits': 20, 'n_targets': 1, 'selected_units': ['different-unit']}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=result))) as client:
                with self.assertRaises(PreviewError):
                    await self.service(client).quote('host', 'МТС', 'Москва')


if __name__ == '__main__':
    unittest.main()
