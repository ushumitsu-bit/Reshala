import json
import os
import tempfile
import unittest
from pathlib import Path

import httpx

from diagnostics.broker_runtime import build_runtime, load_config, singleton


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        os.chmod(self.data, 0o700)
        self.token = 'a' * 40
        self.provider_key = self.write_secret('provider', 'fake-provider-key')
        self.binding_key = self.write_secret('binding', 'ab' * 32)
        self.project_token = self.write_secret('project', self.token)
        self.config = {'enabled': False, 'provider_url': 'https://provider.invalid/v1',
            'provider_key_file': str(self.provider_key), 'binding_key_file': str(self.binding_key),
            'data_dir': str(self.data), 'monthly_limit_kopeks': 50000, 'per_job_limit_kopeks': 1000,
            'port': 18123, 'projects': {'devx': {'token_file': str(self.project_token),
                'targets': {'entry': {'address': 'edge.example.com', 'port': 443}}}},
            'units': [{'identifier': 'mts|szfo|on', 'operator': 'МТС', 'region': 'szfo'}]}
        self.calls = []

    def write_secret(self, name, value):
        path = self.root / name
        path.write_text(value, encoding='ascii')
        os.chmod(path, 0o600)
        return path

    def provider(self, req):
        self.calls.append(req)
        if req.url.path.endswith('/operators'):
            return httpx.Response(200, json={'units': [{'op_key': 'mts|szfo|on', 'operator': 'mts',
                'region_code': 'szfo', 'dpi': 'on', 'probeable': True}]})
        body = json.loads(req.content)
        if req.url.path.endswith('/preview'):
            return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1,
                                            'selected_units': body['operators']})
        return httpx.Response(200, json={'cost_credits': 20, 'by_target': {
            body['targets'][0]: {'by_operator': {body['operators'][0]: {'ok': True, 'tcp': {'ok': True}}}}}})

    async def test_disabled_runtime_does_not_contact_provider(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            app = build_runtime(self.config, provider)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                         base_url='http://broker') as client:
                result = await client.post('/quote', headers={'Authorization': 'Bearer ' + self.token},
                    json={'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7,
                          'target_id': 'entry', 'unit_id': 'mts|szfo|on'})
                self.assertEqual(result.status_code, 409)
        self.assertEqual(self.calls, [])

    async def test_usage_is_authorized_and_reports_shared_limits(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            app = build_runtime(self.config, provider)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                         base_url='http://broker') as client:
                rejected = await client.get('/usage', headers={'Authorization': 'Bearer ' + 'x' * 40})
                self.assertEqual(rejected.status_code, 403)
                result = await client.get('/usage', headers={'Authorization': 'Bearer ' + self.token})
                self.assertEqual(result.status_code, 200)
                self.assertEqual((result.json()['daily_limit'], result.json()['monthly_limit']), (5, 100))
                self.assertEqual(result.json()['budget_kopeks'], 50000)

    async def test_enabled_runtime_rechecks_live_unit_and_price(self):
        self.config['enabled'] = True
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            app = build_runtime(self.config, provider)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                         base_url='http://broker') as client:
                ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
                headers = {'Authorization': 'Bearer ' + self.token}
                quote = await client.post('/quote', headers=headers,
                    json=ids | {'target_id': 'entry', 'unit_id': 'mts|szfo|on'})
                self.assertEqual(quote.status_code, 200)
                self.assertFalse(any(c.url.path.endswith('/probe') for c in self.calls))
                result = await client.post('/start', headers=headers, json=ids | {'quote_id': quote.json()['quote_id']})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()['result'], 'passed')
        self.assertEqual(sum(c.url.path.endswith('/operators') for c in self.calls), 2)
        self.assertEqual(sum(c.url.path.endswith('/probe') for c in self.calls), 1)

    async def test_invalid_budget_target_or_unit_fails_before_network(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            for change in ({'monthly_limit_kopeks': 0}, {'port': 80}, {'enabled': 'true'},
                           {'units': [{'identifier': 'mts|pfo|on', 'operator': 'МТС', 'region': 'szfo'}]},
                           {'projects': {'devx': {'token_file': str(self.project_token),
                               'targets': {'entry': {'address': '127.0.0.1', 'port': 443}}}}}):
                with self.assertRaises(ValueError): build_runtime(self.config | change, provider)
        self.assertEqual(self.calls, [])

    async def test_provider_unit_key_with_cyrillic_district_is_accepted(self):
        self.config['enabled'] = True
        self.config['units'] = [{'identifier': 'mts|пфо|on', 'operator': 'МТС', 'region': 'pfo'}]
        def provider(req):
            if req.url.path.endswith('/operators'):
                return httpx.Response(200, json={'units': [{'op_key': 'mts|пфо|on', 'operator': 'mts',
                    'region_code': 'pfo', 'dpi': 'on', 'probeable': True}]})
            body = json.loads(req.content)
            return httpx.Response(200, json={'cost_credits': 20, 'n_targets': 1,
                                            'selected_units': body['operators']})
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as provider_client:
            app = build_runtime(self.config, provider_client)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                         base_url='http://broker') as client:
                quote = await client.post('/quote', headers={'Authorization': 'Bearer ' + self.token},
                    json={'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7,
                          'target_id': 'entry', 'unit_id': 'mts|пфо|on'})
                self.assertEqual(quote.status_code, 200)
                self.assertEqual(quote.json()['cost_kopeks'], 20)

    async def test_catalogue_is_project_scoped_and_offline_units_are_not_selectable(self):
        token2 = 'b' * 40
        file2 = self.write_secret('project2', token2)
        self.config['projects']['saccess'] = {'token_file': str(file2),
            'targets': {'only-saccess': {'address': 'other.example.com', 'port': 443}}}
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.provider)) as provider:
            app = build_runtime(self.config, provider)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                         base_url='http://broker') as client:
                first = await client.get('/catalog', headers={'Authorization': 'Bearer ' + self.token})
                second = await client.get('/catalog', headers={'Authorization': 'Bearer ' + token2})
                self.assertEqual(set(first.json()['targets']), {'entry'})
                self.assertEqual(set(second.json()['targets']), {'only-saccess'})
                self.assertTrue(first.json()['units'][0]['available'])

        def offline(req):
            return httpx.Response(503)
        async with httpx.AsyncClient(transport=httpx.MockTransport(offline)) as provider:
            app = build_runtime(self.config, provider)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 42)),
                                         base_url='http://broker') as client:
                result = await client.get('/catalog', headers={'Authorization': 'Bearer ' + self.token})
                self.assertEqual(result.status_code, 200)
                self.assertFalse(result.json()['units'][0]['available'])

    def test_owner_only_config_and_singleton_lock(self):
        config_path = self.root / 'config.json'
        config_path.write_text(json.dumps(self.config, ensure_ascii=True), encoding='ascii')
        os.chmod(config_path, 0o600)
        self.assertEqual(load_config(str(config_path))['monthly_limit_kopeks'], 50000)
        with singleton(self.data):
            with self.assertRaises(OSError):
                with singleton(self.data): pass
        with singleton(self.data): pass
        if os.name != 'nt':
            os.chmod(config_path, 0o644)
            with self.assertRaises(ValueError): load_config(str(config_path))


if __name__ == '__main__': unittest.main()
