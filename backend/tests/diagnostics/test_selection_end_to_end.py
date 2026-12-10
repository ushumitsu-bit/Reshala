import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

import httpx

from diagnostics.broker_api import create_probe_app
from diagnostics.broker_client import RemoteProbeBroker
from diagnostics.bscheker_preview import Target, Unit
from diagnostics.probe_catalog import LiveUnitVerifier
from diagnostics.probe_jobs import ProbeError, ProbeLedger
from diagnostics.probe_selection import PanelHostSource, host_alias, selection_id
from diagnostics.selection_probe import SelectionProbe
from diagnostics.shared_probe_broker import SharedProbeBroker


class SelectionEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_boundaries_prevent_changed_host_and_use_one_shared_ledger(self):
        unit = Unit('mts|пфо|on', 'МТС', 'pfo')
        target = Target('edge.example.com', 443)
        uuid = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        alias = host_alias(uuid, target)
        host = {'uuid': uuid, 'remark': 'Germany LTE', 'address': target.address, 'port': target.port,
                'isDisabled': False, 'isHidden': False,
                'inbound': {'configProfileUuid': 'profile', 'configProfileInboundUuid': 'inbound'}}
        profiles = [{'uuid': 'profile', 'inbounds': [{'uuid': 'inbound', 'type': 'vless', 'network': 'tcp'}]}]
        calls = []

        def provider(req):
            calls.append(req.url.path)
            if req.url.path.endswith('/operators'):
                return httpx.Response(200, json={'units': [{'op_key': unit.identifier, 'operator': 'mts',
                    'region_code': 'pfo', 'dpi': 'on', 'probeable': True}]})
            data = json.loads(req.content)
            if req.url.path.endswith('/preview'):
                return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1,
                                                 'selected_units': data['operators']})
            return httpx.Response(200, json={'cost_credits': 20, 'by_target': {
                data['targets'][0]: {'by_operator': {data['operators'][0]: {'ok': True, 'tcp': {'ok': True}}}}}})

        def panel(req):
            if req.url.path == '/api/hosts': return httpx.Response(200, json={'response': [host]})
            return httpx.Response(200, json={'response': {'configProfiles': profiles}})

        with tempfile.TemporaryDirectory() as tmp:
            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as provider_client:
                verifier = LiveUnitVerifier('https://probe.invalid/v1', 'fake-provider-key', provider_client)
                broker = SharedProbeBroker(client=provider_client, api_url='https://probe.invalid/v1',
                    api_key='fake-provider-key', ledger=ProbeLedger(Path(tmp) / 'ledger.sqlite'),
                    targets={'saccess': {alias: target}, 'devx': {'other': Target('other.example.com', 443)}},
                    allowed_units={unit}, monthly_limit_kopeks=50000, per_job_limit_kopeks=100,
                    binding_key=b'k' * 32, enabled=True, unit_verifier=verifier)
                app = create_probe_app(broker, project_tokens={'saccess': 'a' * 40, 'devx': 'b' * 40},
                                       units={unit.identifier: unit})
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                             base_url='http://127.0.0.1:18123') as broker_client, \
                           httpx.AsyncClient(transport=httpx.MockTransport(panel)) as panel_client:
                    remote = RemoteProbeBroker(project='saccess', token='a' * 40,
                                               base_url='http://127.0.0.1:18123', client=broker_client)
                    source = PanelHostSource('https://panel.invalid', 'fake-panel-key', panel_client)
                    row = {'history': [], 'probe_session': {'target_id': selection_id(alias, unit), 'quote_id': ''}}
                    db = types.SimpleNamespace(tickets=types.SimpleNamespace(find_one=Mock(return_value=row)))
                    adapter = SelectionProbe(project='saccess', db=db, is_staff=lambda x: x == 5, broker=remote,
                        targets={}, catalog=[], allowed_chat_ids={-99}, host_source=source)
                    ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
                    hosts, units = await adapter.choices(**ids)
                    self.assertEqual([x.alias for x in hosts], [alias])
                    self.assertEqual(units, [(unit, True)])
                    quoted = await adapter.quote(**ids, selected_target_id=selection_id(alias, unit))
                    row['probe_session']['quote_id'] = quoted.quote.quote_id
                    host['port'] = 444
                    with self.assertRaises(ProbeError): await adapter.start_quoted(**ids, quote_id=quoted.quote.quote_id)
                    self.assertFalse(any(path.endswith('/probe') for path in calls))
                    host['port'] = 443
                    result = await adapter.start_quoted(**ids, quote_id=quoted.quote.quote_id)
                    self.assertEqual(result.evidence.result, 'passed')
                    self.assertEqual(sum(path.endswith('/probe') for path in calls), 1)
                    receipt = await adapter.receipt(**ids, selected_target_id=selection_id(alias, unit),
                                                    quote_id=quoted.quote.quote_id)
                    self.assertEqual(receipt.evidence.result, 'passed')
                    self.assertEqual(sum(path.endswith('/probe') for path in calls), 1)


if __name__ == '__main__': unittest.main()
