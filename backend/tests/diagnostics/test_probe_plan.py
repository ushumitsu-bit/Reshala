import unittest
from datetime import datetime, timedelta, timezone

from diagnostics.bscheker_preview import PreviewError, Target
from diagnostics.core import ProbeEvidence
from diagnostics.probe_jobs import ProbeOutcome
from diagnostics.probe_plan import describe_probe, plan_probe


class ProbePlanTests(unittest.TestCase):
    def setUp(self):
        self.targets = {'bridge': Target('edge.example.com', 443)}
        self.history = [{'role': 'client', 'content': 'VPN не работает на мобильном, МТС в СПБ'}]
        self.unit = {'op_key': 'mts|szfo|on', 'operator': 'mts', 'region_code': 'szfo',
                     'dpi': 'on', 'probeable': True}

    def test_exact_district_only_and_label_does_not_claim_city(self):
        plan = plan_probe(self.history, 'bridge', self.targets, [self.unit])
        self.assertEqual(plan.state, 'ready_for_quote')
        self.assertEqual(plan.unit.region, 'szfo')
        self.assertEqual(plan.district_label, 'СЗФО')
        self.assertEqual(plan.client_region, 'Санкт-Петербург')

    def test_no_fallback_to_mts_another_district(self):
        unit = dict(self.unit, region_code='pfo')
        plan = plan_probe(self.history, 'bridge', self.targets, [unit])
        self.assertEqual(plan.state, 'operator_district_unavailable')
        self.assertIsNone(plan.unit)

    def test_refuses_unavailable_or_duplicate_units(self):
        self.assertEqual(plan_probe(self.history, 'bridge', self.targets,
                                   [dict(self.unit, probeable=False)]).state, 'operator_district_unavailable')
        self.assertEqual(plan_probe(self.history, 'bridge', self.targets,
                                   [self.unit, self.unit]).state, 'operator_district_ambiguous')

    def test_target_must_be_explicit_and_from_project_configuration(self):
        for selected in (None, 'other'):
            self.assertEqual(plan_probe(self.history, selected, self.targets, [self.unit]).state,
                             'verified_target_required')
        with self.assertRaises(PreviewError):
            plan_probe(self.history, 'bridge', {'bridge': Target('127.0.0.1', 443)}, [self.unit])

    def test_no_guess_for_missing_or_ambiguous_network(self):
        for text in ('VPN не работает', 'VPN не работает через Wi-Fi и 4G МТС в СПБ'):
            self.assertEqual(plan_probe([{'role': 'client', 'content': text}], 'bridge', self.targets,
                                        [self.unit]).state, 'insufficient_or_ambiguous_context')

    def test_result_describes_district_not_client_city_or_vpn_success(self):
        plan = plan_probe(self.history, 'bridge', self.targets, [self.unit])
        now = datetime.now(timezone.utc)
        evidence = ProbeEvidence('bscheker-tcp', 'bridge', 'МТС', 'szfo', 'passed', now)
        text = describe_probe(plan, ProbeOutcome('job', 'done', evidence), now=now)
        self.assertIn('округе СЗФО', text)
        self.assertIn('не проверка конкретного города', text)
        self.assertIn('VPN-туннеля', text)
        self.assertNotIn('Санкт-Петербург', text)

    def test_old_or_mismatched_results_are_not_reported_as_current(self):
        plan = plan_probe(self.history, 'bridge', self.targets, [self.unit])
        now = datetime.now(timezone.utc)
        for region, stamp in [('pfo', now), ('szfo', now - timedelta(minutes=31))]:
            evidence = ProbeEvidence('bscheker-tcp', 'bridge', 'МТС', region, 'passed', stamp)
            text = describe_probe(plan, ProbeOutcome('job', 'done', evidence), now=now)
            self.assertNotIn('TCP-проверка прошла', text)


if __name__ == '__main__': unittest.main()
