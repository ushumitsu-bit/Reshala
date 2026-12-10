import unittest
from datetime import datetime, timedelta, timezone

from diagnostics.auto_probe_policy import basic_facts, choose, resolve
from diagnostics.bscheker_preview import Target, Unit
from diagnostics.probe_selection import HostOption, host_alias


class AutoPolicyTests(unittest.TestCase):
    def setUp(self):
        target = Target('edge.example.com', 443)
        self.germany = HostOption(host_alias('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', target),
                                  '🇩🇪 Germany LTE ⚡', target)
        self.poland = HostOption(host_alias('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', Target('pl.example.com', 443)),
                                 '🇵🇱 Poland LTE', Target('pl.example.com', 443))
        self.plain = HostOption(host_alias('cccccccc-cccc-4ccc-8ccc-cccccccccccc', Target('de.example.com', 443)),
                                '🇩🇪 Germany', Target('de.example.com', 443))
        self.unit = Unit('mts|пфо|on', 'МТС', 'pfo')

    def history(self, text):
        return [{'role': 'client', 'content': text, 'timestamp': datetime.now(timezone.utc).isoformat()}]

    def test_explicit_host_operator_district_and_issue_are_required(self):
        history = self.history('Germany LTE не работает на МТС в ПФО')
        result = choose(history, [self.germany, self.plain], [(self.unit, True)])
        self.assertEqual(result.host_name, self.germany.name)
        self.assertEqual(result.operator, 'МТС')
        self.assertEqual(result.district, 'ПФО')
        for text in ['VPN не работает на МТС в ПФО', 'Germany LTE не работает в ПФО',
                     'Germany LTE не работает на МТС', 'Germany LTE на МТС в ПФО работает хорошо']:
            self.assertIsNone(choose(self.history(text), [self.germany], [(self.unit, True)]))

    def test_russian_country_and_lte_aliases_are_unambiguous(self):
        result = choose(self.history('Германия ЛТЕ не работает на МТС в ПФО'), [self.germany], [(self.unit, True)])
        self.assertIsNotNone(result)

    def test_reversed_lte_name_matches_only_one_non_negated_host(self):
        result = choose(self.history('VPN плохо работает, пинг 5000 на МТС в ПФО. Happ LTE Германия'),
                        [self.germany, self.poland], [(self.unit, True)])
        self.assertEqual(result.host_name, self.germany.name)
        for text in ['VPN не работает МТС ПФО LTE Германия и LTE Польша',
                     'VPN не работает МТС ПФО не LTE Германия']:
            self.assertIsNone(choose(self.history(text), [self.germany, self.poland], [(self.unit, True)]))

    def test_unavailable_point_is_reported_without_selecting_or_guessing_host(self):
        status, choice = resolve(self.history('VPN высокий пинг мостов LTE МТС в СПБ'),
                                 [self.germany], [(self.unit, True)])
        self.assertEqual((status, choice.operator, choice.district, choice.selection),
                         ('point_unavailable', 'МТС', 'СЗФО', ''))

    def test_customer_can_provide_the_lte_host_in_a_followup_message(self):
        stamp = datetime.now(timezone.utc).isoformat()
        history = [
            {'role': 'client', 'content': 'VPN плохо работает через мобильный интернет МТС в СПБ высокий пинг 5000 мс через мосты LTE', 'timestamp': stamp},
            {'role': 'client', 'content': 'happ lte эстония', 'timestamp': stamp},
        ]
        target = Target('ee.example.com', 443)
        estonia = HostOption(host_alias('dddddddd-dddd-4ddd-8ddd-dddddddddddd', target), '🇪🇪 Эстония LTE 🔴', target)
        point = Unit('mts|szfo|on', 'МТС', 'szfo')
        result = choose(history, [estonia], [(point, True)])
        self.assertEqual((result.host_name, result.district), (estonia.name, 'СЗФО'))
        self.assertEqual(resolve(history, [estonia], [(self.unit, True)])[0], 'point_unavailable')

    def test_ambiguous_network_host_operator_region_or_unavailable_point_never_spends(self):
        for text in ['Germany LTE и Poland LTE не работают на МТС в ПФО',
                     'Germany LTE не работает на МТС и Билайн в ПФО',
                     'Germany LTE не работает на МТС в ПФО или Москве',
                     'Germany LTE не работает на МТС в ПФО и на Wi-Fi',
                     'Germany LTE не работает на МТС в ПФО, не нужно проверять',
                     'Germany LTE раньше не работал на МТС в ПФО, теперь работает']:
            self.assertIsNone(choose(self.history(text), [self.germany, self.poland], [(self.unit, True)]))
        self.assertIsNone(choose(self.history('Germany LTE не работает на МТС в ПФО'),
                                 [self.germany], [(self.unit, False)]))
        self.assertIsNone(choose(self.history('Germany LTE не работает на МТС в ПФО'),
                                 [self.germany], [(self.unit, True), (self.unit, True)]))

    def test_other_people_and_ai_messages_are_not_used_as_evidence(self):
        stamp = datetime.now(timezone.utc).isoformat()
        history = [{'role': 'client', 'content': 'VPN не работает', 'timestamp': stamp},
                   {'role': 'ai', 'content': 'Germany LTE на МТС в ПФО', 'timestamp': stamp},
                   {'role': 'manager', 'content': 'Germany LTE на МТС в ПФО', 'timestamp': stamp}]
        self.assertIsNone(choose(history, [self.germany], [(self.unit, True)]))

    def test_stale_or_undated_messages_do_not_authorize_a_check(self):
        text = 'Germany LTE не работает на МТС в ПФО'
        self.assertIsNone(choose([{'role': 'client', 'content': text}], [self.germany], [(self.unit, True)]))
        old = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
        self.assertIsNone(choose([{'role': 'client', 'content': text, 'timestamp': old}],
                                 [self.germany], [(self.unit, True)]))

    def test_high_ping_is_issue_but_good_ping_is_not(self):
        self.assertEqual(basic_facts(self.history('высокий пинг Germany LTE МТС в ПФО')), ('МТС', 'pfo'))
        self.assertIsNone(basic_facts(self.history('пинг отличный Germany LTE МТС в ПФО')))
        self.assertIsNone(basic_facts(self.history('нет проблем Germany LTE МТС в ПФО')))
        self.assertIsNone(basic_facts(self.history('не высокий пинг Germany LTE МТС в ПФО')))


if __name__ == '__main__': unittest.main()
