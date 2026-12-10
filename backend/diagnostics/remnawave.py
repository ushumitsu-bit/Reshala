"""Read-only Remnawave v3 adapter. Does not log tokens or user records."""
from __future__ import annotations

from typing import Any
import httpx


class PanelError(Exception):
    """The panel cannot provide trustworthy, complete data."""


class RemnawavePanel:
    def __init__(self, base_url: str, api_token: str, client: httpx.AsyncClient):
        if not base_url or not api_token:
            raise ValueError('Panel URL and token are required')
        self._base = base_url.rstrip('/')
        self._headers = {'Authorization': 'Bearer ' + api_token}
        self._client = client

    async def _get(self, path: str, params: dict | None = None) -> Any:
        try:
            response = await self._client.get(self._base + '/api' + path, headers=self._headers, params=params)
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or 'response' not in body:
                raise PanelError('invalid panel response')
            return body['response']
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            # Never include URL, headers, response body or exception text.
            raise PanelError('panel request failed') from exc

    async def profiles_for_telegram(self, telegram_id: int) -> list[dict]:
        if type(telegram_id) is not int or telegram_id <= 0:
            raise ValueError('telegram_id must be a positive integer')
        matches: list[dict] = []
        start = 0
        initial_total = None
        seen_ids: set[int] = set()
        for _ in range(40):
            response = await self._get('/users', {'start': start, 'size': 500})
            if not isinstance(response, dict):
                raise PanelError('invalid users response')
            batch, total = response.get('users'), response.get('total')
            if not isinstance(batch, list) or type(total) is not int or total < 0:
                raise PanelError('invalid users page')
            if initial_total is None:
                initial_total = total
            elif total != initial_total:
                raise PanelError('users changed during pagination')
            for user in batch:
                if not isinstance(user, dict) or type(user.get('id')) is not int:
                    raise PanelError('invalid user record')
                if user['id'] in seen_ids:
                    raise PanelError('duplicate user page')
                seen_ids.add(user['id'])
                if str(user.get('telegramId') or '') == str(telegram_id):
                    matches.append(user)
            start += len(batch)
            if start > total:
                raise PanelError('inconsistent user count')
            if start == total:
                return matches
            if not batch:
                raise PanelError('incomplete users page')
        raise PanelError('users page limit exceeded')

    async def find_node(self, node_uuid: str) -> dict | None:
        response = await self._get('/nodes')
        nodes = response if isinstance(response, list) else response.get('nodes') if isinstance(response, dict) else None
        if not isinstance(nodes, list):
            raise PanelError('invalid nodes response')
        matches = [node for node in nodes if isinstance(node, dict) and node.get('uuid') == node_uuid]
        if len(matches) > 1:
            raise PanelError('ambiguous node')
        return matches[0] if matches else None
