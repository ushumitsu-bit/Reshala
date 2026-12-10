"""Explicit, single-process loopback runtime; importing starts nothing."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

import httpx

from .broker_api import create_probe_app
from .bscheker_preview import PreviewError, Target, Unit, _target_string
from .probe_catalog import LiveUnitVerifier
from .probe_jobs import ProbeLedger
from .shared_probe_broker import SharedProbeBroker

_OPERATORS = {'МТС': 'mts', 'Билайн': 'beeline', 'МегаФон': 'megafon',
              'Т2': 'tele2', 'Yota': 'yota'}
_DISTRICTS = {'cfo', 'szfo', 'pfo', 'urfo', 'sfo', 'dfo', 'yufo', 'skfo', 'kgd', 'krym'}
_PROVIDER_DISTRICTS = {'cfo': 'цфо', 'szfo': 'сзфо', 'pfo': 'пфо', 'urfo': 'уфо',
                       'sfo': 'сфо', 'dfo': 'дфо', 'yufo': 'юфо', 'skfo': 'скфо',
                       'kgd': 'kgd', 'krym': 'krym'}
_KEYS = {'enabled', 'provider_url', 'provider_key_file', 'binding_key_file', 'data_dir',
         'monthly_limit_kopeks', 'per_job_limit_kopeks', 'port', 'projects', 'units'}


def _private_bytes(path: str, *, limit: int = 65536) -> bytes:
    """Read an owner-only regular file without following its final symlink."""
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError('absolute private file required')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    if Path(path).is_symlink():
        raise ValueError('symlink not allowed')
    try:
        fd = os.open(path, flags)
        try:
            meta = os.fstat(fd)
            if (not stat.S_ISREG(meta.st_mode) or meta.st_size > limit
                    or (os.name != 'nt' and (meta.st_uid != os.geteuid() or meta.st_mode & 0o077))):
                raise ValueError('private file permissions required')
            result = bytearray()
            while len(result) <= limit:
                chunk = os.read(fd, min(4096, limit + 1 - len(result)))
                if not chunk:
                    break
                result.extend(chunk)
            if len(result) > limit:
                raise ValueError('private file too large')
            return bytes(result)
        finally:
            os.close(fd)
    except OSError as exc:
        raise ValueError('private file unavailable') from exc


def _secret(path: str) -> str:
    try:
        value = _private_bytes(path, limit=4096).decode('ascii').strip()
    except UnicodeError as exc:
        raise ValueError('invalid private secret') from exc
    if not value or any(c.isspace() for c in value):
        raise ValueError('invalid private secret')
    return value


def _private_dir(path: Any) -> Path:
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError('absolute data directory required')
    p = Path(path)
    if p.is_symlink() or not p.is_dir() or (os.name != 'nt' and p.resolve() != p.absolute()):
        raise ValueError('private data directory required')
    meta = p.stat()
    if os.name != 'nt' and (meta.st_uid != os.geteuid() or meta.st_mode & 0o077):
        raise ValueError('private data directory permissions required')
    return p


@contextmanager
def singleton(data_dir: Path):
    """Hold a nonblocking OS lock so two workers cannot bypass the paid-call gate."""
    lock_path = data_dir / 'broker.lock'
    if lock_path.is_symlink():
        raise ValueError('symlink not allowed')
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode)
                or (os.name != 'nt' and (meta.st_uid != os.geteuid() or meta.st_mode & 0o077))):
            raise ValueError('private lock permissions required')
        if os.name == 'nt':
            import msvcrt
            if not meta.st_size:
                os.write(fd, b'0')
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def load_config(path: str) -> dict:
    try:
        value = json.loads(_private_bytes(path))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('invalid broker config') from exc
    if not isinstance(value, dict) or set(value) != _KEYS:
        raise ValueError('invalid broker config fields')
    return value


def build_runtime(config: dict, client: httpx.AsyncClient):
    """Validate settings and construct an ASGI app; never start it or make network calls."""
    if not isinstance(config, dict) or set(config) != _KEYS or type(config['enabled']) is not bool:
        raise ValueError('invalid broker config fields')
    monthly, job, port = (config['monthly_limit_kopeks'], config['per_job_limit_kopeks'], config['port'])
    if (type(monthly) is not int or monthly <= 0 or type(job) is not int or not 0 < job <= monthly
            or type(port) is not int or not 1024 <= port <= 65535):
        raise ValueError('invalid budget or port')
    data_dir = _private_dir(config['data_dir'])
    provider_key = _secret(config['provider_key_file'])
    try:
        binding_key = bytes.fromhex(_secret(config['binding_key_file']))
    except ValueError as exc:
        raise ValueError('invalid binding key') from exc
    if len(binding_key) != 32:
        raise ValueError('invalid binding key')
    projects = config['projects']
    if not isinstance(projects, dict) or not projects or not set(projects) <= {'devx', 'saccess'}:
        raise ValueError('invalid projects')
    tokens, targets = {}, {}
    for project, item in projects.items():
        if not isinstance(item, dict) or set(item) != {'token_file', 'targets'}:
            raise ValueError('invalid project configuration')
        tokens[project] = _secret(item['token_file'])
        if len(tokens[project]) < 32:
            raise ValueError('invalid project token')
        values = item['targets']
        if not isinstance(values, dict) or not values or len(values) > 100:
            raise ValueError('invalid project targets')
        targets[project] = {}
        for alias, raw in values.items():
            if (not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', alias)
                    or not isinstance(raw, dict) or set(raw) != {'address', 'port'}
                    or not isinstance(raw['address'], str)):
                raise ValueError('invalid configured target')
            target = Target(raw['address'], raw['port'])
            try:
                _target_string(target)
            except PreviewError:
                raise ValueError('invalid configured target') from None
            targets[project][alias] = target
    if len(set(tokens.values())) != len(tokens):
        raise ValueError('project tokens must differ')
    raw_units = config['units']
    if not isinstance(raw_units, list) or not raw_units or len(raw_units) > 100:
        raise ValueError('invalid units')
    units = {}
    for raw in raw_units:
        if not isinstance(raw, dict) or set(raw) != {'identifier', 'operator', 'region'}:
            raise ValueError('invalid unit')
        op, region, ident = raw['operator'], raw['region'], raw['identifier']
        if (not isinstance(op, str) or not isinstance(region, str) or op not in _OPERATORS
                or region not in _DISTRICTS or not isinstance(ident, str)
                or ident not in {f'{_OPERATORS[op]}|{region}|on',
                                 f'{_OPERATORS[op]}|{_PROVIDER_DISTRICTS[region]}|on'}
                or ident in units):
            raise ValueError('invalid unit')
        units[ident] = Unit(ident, op, region)
    ledger_path = data_dir / 'broker.sqlite'
    if ledger_path.is_symlink():
        raise ValueError('symlink not allowed')
    verifier = LiveUnitVerifier(config['provider_url'], provider_key, client)
    broker = SharedProbeBroker(client=client, api_url=config['provider_url'], api_key=provider_key,
        ledger=ProbeLedger(ledger_path), targets=targets, allowed_units=set(units.values()),
        monthly_limit_kopeks=monthly, per_job_limit_kopeks=job, binding_key=binding_key,
        enabled=config['enabled'], unit_verifier=verifier)
    return create_probe_app(broker, project_tokens=tokens, units=units)


async def serve(config_path: str) -> None:
    """Serve locally only, one worker, without proxy headers or access logs."""
    import uvicorn

    config = load_config(config_path)
    data_dir = _private_dir(config['data_dir'])
    with singleton(data_dir):
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            app = build_runtime(config, client)
            options = uvicorn.Config(app, host='127.0.0.1', port=config['port'], workers=1,
                                     proxy_headers=False, access_log=False, server_header=False,
                                     log_level='warning')
            await uvicorn.Server(options).serve()


if __name__ == '__main__':
    import sys
    if len(sys.argv) != 2:
        raise SystemExit('usage: python -m diagnostics.broker_runtime /absolute/private/config.json')
    asyncio.run(serve(sys.argv[1]))
