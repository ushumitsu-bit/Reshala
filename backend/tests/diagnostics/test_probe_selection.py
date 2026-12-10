import unittest

from diagnostics.bscheker_preview import Target, Unit
from diagnostics.probe_selection import host_alias, panel_hosts, selection_id


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.host = {'uuid': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'remark': 'Germany LTE',
                     'address': 'edge.example.com', 'port': 443, 'isDisabled': False, 'isHidden': False,
                     'inbound': {'configProfileUuid': 'profile', 'configProfileInboundUuid': 'inbound'}}
        self.profiles = [{'uuid': 'profile', 'inbounds': [{'uuid': 'inbound', 'type': 'vless', 'network': 'tcp'}]}]
        self.target = Target('edge.example.com', 443)
        self.alias = host_alias(self.host['uuid'], self.target)

    def test_only_exact_live_host_and_configured_destination_are_accepted(self):
        allowed = {self.alias: self.target}
        self.assertEqual(panel_hosts([self.host], self.profiles, allowed)[0].alias, self.alias)
        self.assertEqual(panel_hosts([dict(self.host, address='other.example.com')], self.profiles, allowed), [])
        self.assertEqual(panel_hosts([dict(self.host, port=444)], self.profiles, allowed), [])
        self.assertEqual(panel_hosts([dict(self.host, isDisabled=True)], self.profiles, allowed), [])
        self.assertEqual(panel_hosts([dict(self.host, isHidden=True)], self.profiles, allowed), [])

    def test_excludes_headings_auto_private_udp_and_unknown_inbounds(self):
        bad = [dict(self.host, remark='Мосты ⬇️'), dict(self.host, remark='Авто'),
               dict(self.host, address='127.0.0.1'), dict(self.host, port=1),
               dict(self.host, inbound={'configProfileUuid': 'unknown', 'configProfileInboundUuid': 'inbound'})]
        self.assertEqual(panel_hosts(bad, self.profiles), [])
        udp = [{'uuid': 'profile', 'inbounds': [{'uuid': 'inbound', 'type': 'hysteria', 'network': 'hysteria'}]}]
        self.assertEqual(panel_hosts([self.host], udp), [])

    def test_selection_is_bounded_and_depends_on_actual_unit(self):
        a = selection_id(self.alias, Unit('mts|пфо|on', 'МТС', 'pfo'))
        b = selection_id(self.alias, Unit('mts|сфо|on', 'МТС', 'sfo'))
        self.assertLessEqual(len(a), 32)
        self.assertNotEqual(a, b)


if __name__ == '__main__': unittest.main()
