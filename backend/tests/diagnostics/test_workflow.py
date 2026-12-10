"""Synthetic end-to-end ticket checks; no network or production credentials."""
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from diagnostics import Case
from diagnostics.bscheker_preview import BschekerPreview, Target, Unit
from diagnostics.probe_jobs import BschekerJobs, ProbeLedger
from diagnostics.triage import assess_ticket


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_projects_use_their_own_panel_and_share_ledger(self):
        calls = []

        def handler(req):
            calls.append((req.url.host, req.url.path))
            if req.url.host in ('devx.invalid', 'saccess.invalid'):
                expected = 'Bearer ' + ('devx-test' if req.url.host == 'devx.invalid' else 'saccess-test')
                self.assertEqual(req.headers['Authorization'], expected)
                return httpx.Response(200, json={'response': {'total': 1, 'users': [{
                    'id': 42, 'telegramId': 123, 'status': 'ACTIVE',
                    'expireAt': '2099-01-01T00:00:00Z', 'trafficLimitBytes': 100,
                    'userTraffic': {'usedTrafficBytes': 10}}]}})
            self.assertEqual(req.url.host, 'probe.invalid')
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1, 'selected_units': json.loads(req.content)['operators']})
            body = json.loads(req.content)
            return httpx.Response(200, json={'cost_credits': 20, 'by_target': {
                body['targets'][0]: {'by_operator': {body['operators'][0]: {
                    'ok': True, 'tcp': {'ok': True}}}}}})

        with tempfile.TemporaryDirectory() as tmp:
            ledger = ProbeLedger(Path(tmp) / 'jobs.sqlite')
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                for project in ('devx', 'saccess'):
                    settings = {'remnawave_api_url': 'https://' + project + '.invalid',
                                'remnawave_api_token': project + '-test'}
                    case = Case(123, network='mobile', operator='MTS', region='Moscow', target_id=project)
                    assessment = await assess_ticket(settings, case, client=client)
                    self.assertTrue(assessment.needs_external_probe)
                    preview = BschekerPreview('https://probe.invalid/v1', 'fake-key',
                        {project: Target(project + '.example.com', 443)},
                        [Unit('sim-1', 'MTS', 'Moscow')], 100, client)
                    jobs = BschekerJobs(preview, ledger, 'shared-account', 100, enabled=True)
                    outcome = await jobs.start(project, 'MTS', 'Moscow')
                    self.assertEqual(outcome.state, 'done')
                    result = await assess_ticket(settings, case, probe=outcome.evidence, client=client)
                    self.assertFalse(result.needs_external_probe)
                    self.assertEqual(result.result.external_check, 'passed')
                    self.assertIn('TCP', result.customer_message)
                    self.assertIn('VPN-туннель и ваше устройство не проверены', result.customer_message)
                    other_case = Case(123, network='mobile', operator='MTS', region='Other', target_id=project)
                    mismatch = await assess_ticket(settings, other_case, probe=outcome.evidence, client=client)
                    self.assertEqual(mismatch.result.external_check, 'ignored_mismatch_or_stale')
        self.assertEqual(sum(path.endswith('/probe') for _, path in calls), 2)


if __name__ == '__main__':
    unittest.main()
