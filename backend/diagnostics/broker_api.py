"""Local-only authenticated ASGI boundary for a single shared probe broker.

No server is started by importing this module. The trusted caller must check
staff, chat, client, active ticket and target ownership before both requests.
Run only on loopback behind an authenticated transport; never expose publicly.
"""
from __future__ import annotations

import hmac
import json
import sqlite3
from typing import Mapping

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .bscheker_preview import PreviewError, Unit
from .probe_jobs import ProbeError, ProbeLimitError
from .probe_plan import ProbePlan
from .shared_probe_broker import SharedProbeBroker

_QUOTE_KEYS = {'staff_id', 'client_id', 'chat_id', 'ticket_id', 'target_id', 'unit_id'}
_START_KEYS = {'staff_id', 'client_id', 'chat_id', 'ticket_id', 'quote_id'}
_RESUME_KEYS = {'staff_id', 'client_id', 'chat_id', 'ticket_id', 'job_id', 'target_id', 'unit_id'}
_RECEIPT_KEYS = {'staff_id', 'client_id', 'chat_id', 'ticket_id', 'quote_id', 'target_id', 'unit_id'}


def create_probe_app(broker: SharedProbeBroker, *, project_tokens: Mapping[str, str],
                     units: Mapping[str, Unit]) -> FastAPI:
    tokens = dict(project_tokens)
    if (not tokens or any(not isinstance(p, str) or not p or not isinstance(t, str) or len(t) < 32 or not t.isascii()
                          for p, t in tokens.items()) or len(set(tokens.values())) != len(tokens)):
        raise ValueError('distinct project tokens of at least 32 characters required')
    permitted_units = dict(units)
    if any(not isinstance(k, str) or not k or not isinstance(v, Unit) or k != v.identifier
           for k, v in permitted_units.items()):
        raise ValueError('invalid unit registry')
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def reject(status: int, code: str) -> JSONResponse:
        return JSONResponse({'error': code}, status_code=status, headers={'Cache-Control': 'no-store'})

    def identity(request: Request) -> str | None:
        # Disable proxy headers on the ASGI server: only the socket peer counts.
        if not request.client or request.client.host not in ('127.0.0.1', '::1'):
            return None
        auth = request.headers.get('authorization', '')
        if not auth.startswith('Bearer ') or len(auth) > 1024 or not auth.isascii():
            return None
        supplied = auth[7:]
        return next((project for project, token in tokens.items() if hmac.compare_digest(supplied, token)), None)

    async def data(request: Request, keys: set[str]) -> dict | None:
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
            return None
        try:
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 4096:
                    return None
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            return None
        return value if isinstance(value, dict) and set(value) == keys else None

    def ids(value: dict) -> dict:
        return {k: value[k] for k in ('staff_id', 'client_id', 'chat_id', 'ticket_id')}

    def outcome(result) -> JSONResponse:
        payload = {'state': result.state, 'job_id': result.job_id,
                   'result': result.evidence.result if result.evidence else None,
                   'checked_at': result.evidence.checked_at.isoformat() if result.evidence else None,
                   'target_id': result.evidence.target_id if result.evidence else None,
                   'operator': result.evidence.operator if result.evidence else None,
                   'region': result.evidence.region if result.evidence else None,
                   'reused': result.reused, 'cost_overrun': result.cost_overrun}
        return JSONResponse(payload, headers={'Cache-Control': 'no-store'})

    @app.get('/catalog')
    async def catalog(request: Request):
        project = identity(request)
        if project is None:
            return reject(403, 'not_authorized')
        try:
            try:
                availability = await broker._unit_verifier.availability(broker.units)
            except (ProbeError, httpx.HTTPError):
                # Keep the immutable registry available for receipt recovery;
                # no unavailable unit can be selected for a new paid check.
                availability = {}
            targets = broker.targets[project]
            payload = {
                'targets': {alias: {'address': target.address, 'port': target.port}
                            for alias, target in targets.items()},
                'units': [{'identifier': unit.identifier, 'operator': unit.operator, 'region': unit.region,
                           'available': availability.get(unit.identifier) is True}
                          for unit in sorted(broker.units, key=lambda x: x.identifier)],
            }
            return JSONResponse(payload, headers={'Cache-Control': 'no-store'})
        except (ProbeError, KeyError, ValueError, AttributeError, httpx.HTTPError):
            return reject(503, 'catalog_unavailable')

    @app.get('/usage')
    async def usage(request: Request):
        if identity(request) is None:
            return reject(403, 'not_authorized')
        try:
            data = broker.ledger.usage('shared-bscheker', broker.clock())
            data.update(daily_limit=broker.DAILY_JOB_LIMIT, monthly_limit=broker.MONTHLY_JOB_LIMIT,
                        budget_kopeks=broker.monthly_limit)
            return JSONResponse(data, headers={'Cache-Control': 'no-store'})
        except (ValueError, TypeError, OSError, sqlite3.Error):
            return reject(503, 'usage_unavailable')

    @app.post('/quote')
    async def quote(request: Request):
        project = identity(request)
        if project is None:
            return reject(403, 'not_authorized')
        value = await data(request, _QUOTE_KEYS)
        if value is None or any(not isinstance(value[k], str) or not 1 <= len(value[k]) <= 128
                                for k in ('target_id', 'unit_id')):
            return reject(400, 'invalid_request')
        unit = permitted_units.get(value['unit_id'])
        if unit is None:
            return reject(403, 'unit_not_allowed')
        plan = ProbePlan('ready_for_quote', value['target_id'], unit, district_label=unit.region)
        try:
            result = await broker.quote(project, plan, **ids(value))
            return JSONResponse({'quote_id': result.quote_id, 'target_id': result.target_id,
                                 'district': result.district, 'cost_kopeks': result.cost_kopeks},
                                headers={'Cache-Control': 'no-store'})
        except (ProbeError, PreviewError, ValueError, httpx.HTTPError):
            return reject(409, 'quote_unavailable')

    @app.post('/start')
    async def start(request: Request):
        project = identity(request)
        if project is None:
            return reject(403, 'not_authorized')
        value = await data(request, _START_KEYS)
        if value is None or not isinstance(value['quote_id'], str) or not 1 <= len(value['quote_id']) <= 128:
            return reject(400, 'invalid_request')
        try:
            result = await broker.start_quoted(project, value['quote_id'], **ids(value))
            return outcome(result)
        except ProbeLimitError:
            return reject(429, 'limit_reached')
        except (ProbeError, PreviewError, ValueError, httpx.HTTPError):
            return reject(409, 'start_unavailable')

    @app.post('/resume')
    async def resume(request: Request):
        project = identity(request)
        if project is None:
            return reject(403, 'not_authorized')
        value = await data(request, _RESUME_KEYS)
        if value is None or any(not isinstance(value[k], str) or not 1 <= len(value[k]) <= 128
                                for k in ('target_id', 'unit_id', 'job_id')):
            return reject(400, 'invalid_request')
        unit = permitted_units.get(value['unit_id'])
        if unit is None:
            return reject(403, 'unit_not_allowed')
        plan = ProbePlan('ready_for_quote', value['target_id'], unit, district_label=unit.region)
        try:
            return outcome(await broker.resume(project, plan, value['job_id'], **ids(value)))
        except (ProbeError, PreviewError, ValueError, httpx.HTTPError):
            return reject(409, 'resume_unavailable')

    @app.post('/receipt')
    async def receipt(request: Request):
        project = identity(request)
        if project is None:
            return reject(403, 'not_authorized')
        value = await data(request, _RECEIPT_KEYS)
        if value is None or any(not isinstance(value[k], str) or not 1 <= len(value[k]) <= 128
                                for k in ('target_id', 'unit_id', 'quote_id')):
            return reject(400, 'invalid_request')
        unit = permitted_units.get(value['unit_id'])
        if unit is None:
            return reject(403, 'unit_not_allowed')
        plan = ProbePlan('ready_for_quote', value['target_id'], unit, district_label=unit.region)
        try:
            return outcome(await broker.receipt(project, plan, value['quote_id'], **ids(value)))
        except (ProbeError, PreviewError, ValueError, httpx.HTTPError):
            return reject(409, 'receipt_unavailable_or_pending')

    return app
