import unittest

import httpx

from diagnostics.bscheker_preview import Unit
from diagnostics.probe_catalog import LiveUnitVerifier
from diagnostics.probe_jobs import ProbeError


class CatalogueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.unit = Unit('mts|szfo|on', 'МТС', 'szfo')
        self.row = {'op_key': self.unit.identifier, 'operator': 'mts', 'region_code': 'szfo',
                    'dpi': 'on', 'probeable': True}

    async def evaluate(self, payload):
        def handler(req):
            self.assertEqual(req.method, 'GET')
            self.assertEqual(req.url.path, '/v1/operators')
            self.assertEqual(req.url.params['dpi'], 'on')
            return httpx.Response(200, json=payload)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await LiveUnitVerifier('https://api.invalid/v1', 'fake-key', client)(self.unit)

    async def test_only_exact_live_operator_district_and_mode_is_accepted(self):
        self.assertTrue(await self.evaluate({'units': [self.row]}))
        for changed in ({'probeable': False}, {'region_code': 'pfo'}, {'operator': 'beeline'}, {'dpi': 'off'}):
            self.assertFalse(await self.evaluate({'units': [self.row | changed]}))
        self.assertFalse(await self.evaluate({'units': [self.row, self.row]}))

    async def test_invalid_catalogue_is_unknown_not_a_success(self):
        for payload in ({}, {'units': None}, {'error': {'code': 'bad'}}, {'units': [self.row] * 1001}):
            with self.assertRaises(ProbeError): await self.evaluate(payload)


if __name__ == '__main__': unittest.main()
