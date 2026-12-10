"""Verify a single configured unit against the provider's current catalogue."""
from __future__ import annotations

from urllib.parse import urlsplit
import httpx

from .bscheker_preview import Unit
from .probe_jobs import ProbeError

_OPERATORS = {'МТС': 'mts', 'Билайн': 'beeline', 'МегаФон': 'megafon',
              'Т2': 'tele2', 'Yota': 'yota'}


class LiveUnitVerifier:
    def __init__(self, base_url: str, api_key: str, client: httpx.AsyncClient):
        parts = urlsplit(base_url)
        if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.query or parts.fragment or not api_key):
            raise ValueError('secure provider URL and key required')
        self._url, self._headers, self._client = base_url.rstrip('/') + '/operators', {
            'Authorization': 'Bearer ' + api_key}, client

    async def _rows(self) -> list[dict]:
        try:
            response = await self._client.get(self._url, headers=self._headers, params={'dpi': 'on'},
                                              timeout=httpx.Timeout(15, connect=5), follow_redirects=False)
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise ProbeError('unit catalogue unavailable') from exc
        rows = result.get('units') if isinstance(result, dict) and not result.get('error') else None
        if not isinstance(rows, list) or len(rows) > 1000:
            raise ProbeError('invalid unit catalogue')
        return rows

    @staticmethod
    def _matches(rows: list[dict], unit: Unit) -> bool:
        operator = _OPERATORS.get(unit.operator)
        if not operator:
            return False
        matches = [r for r in rows if isinstance(r, dict) and r.get('op_key') == unit.identifier]
        return (len(matches) == 1 and matches[0].get('operator') == operator
                and matches[0].get('region_code') == unit.region and matches[0].get('dpi') == 'on'
                and matches[0].get('probeable') is True)

    async def __call__(self, unit: Unit) -> bool:
        return self._matches(await self._rows(), unit)

    async def availability(self, units: set[Unit]) -> dict[str, bool]:
        """One read for all configured units; no provider credentials exposed."""
        rows = await self._rows()
        return {unit.identifier: self._matches(rows, unit) for unit in units}
