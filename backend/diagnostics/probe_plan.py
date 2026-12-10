"""Plan one regional TCP probe from an active ticket without sending requests."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from .bscheker_preview import Target, Unit, _target_string
from .incident_context import extract
from .probe_jobs import ProbeOutcome

# The regular BSCHEKER units catalogue describes districts, not city-level
# locations. Never claim that a district probe was run in a particular city.
_DISTRICTS = {'Москва': ('cfo', 'ЦФО'), 'Санкт-Петербург': ('szfo', 'СЗФО')}
_OPERATORS = {'МТС': 'mts', 'Билайн': 'beeline', 'МегаФон': 'megafon',
              'Т2': 'tele2', 'Yota': 'yota'}


@dataclass(frozen=True)
class ProbePlan:
    state: str
    target_id: str | None = None
    unit: Unit | None = None
    client_region: str | None = None
    district_label: str | None = None


def plan_probe(history: list[dict], selected_target_id: str | None,
               trusted_targets: Mapping[str, Target], catalog: Any) -> ProbePlan:
    """Use explicit trusted target and an exact available operator/district pair.

    No fallback to a different district or operator, no raw ticket text sent to
    the provider, and no paid/free API call in this function.
    """
    facts = extract(history)
    if not facts or facts['network'] != 'mobile' or not facts['operator'] or not facts['region']:
        return ProbePlan('insufficient_or_ambiguous_context')
    district = _DISTRICTS.get(facts['region'])
    operator = _OPERATORS.get(facts['operator'])
    if not district or not operator:
        return ProbePlan('unsupported_location_or_operator')
    if not selected_target_id or selected_target_id not in trusted_targets:
        return ProbePlan('verified_target_required')
    _target_string(trusted_targets[selected_target_id])
    if not isinstance(catalog, list):
        return ProbePlan('catalog_unavailable')
    matched = []
    for row in catalog:
        if not isinstance(row, dict):
            continue
        key = row.get('op_key')
        if (row.get('operator') == operator and row.get('region_code') == district[0]
                and row.get('dpi') == 'on' and row.get('probeable') is True
                and isinstance(key, str) and key.strip()):
            matched.append(key)
    if not matched:
        return ProbePlan('operator_district_unavailable', client_region=facts['region'], district_label=district[1])
    if len(matched) != 1:
        return ProbePlan('operator_district_ambiguous', client_region=facts['region'], district_label=district[1])
    # region is the actual probe district, never the client's city.
    return ProbePlan('ready_for_quote', selected_target_id,
                     Unit(matched[0], facts['operator'], district[0]), facts['region'], district[1])


def describe_probe(plan: ProbePlan, outcome: ProbeOutcome, *, now: datetime | None = None) -> str:
    """Render only matching fresh evidence and clearly state its limits."""
    e = outcome.evidence
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError('timezone required')
    if (outcome.state != 'done' or not e or not plan.unit or e.provider != 'bscheker-tcp'
            or not isinstance(e.checked_at, datetime) or not e.checked_at.tzinfo
            or e.target_id != plan.target_id or e.operator != plan.unit.operator
            or e.region != plan.unit.region or e.result not in ('passed', 'failed')
            or plan.district_label not in {label for _, label in _DISTRICTS.values()}
            or plan.unit.operator not in _OPERATORS):
        return 'Результат TCP-проверки не подтверждён; обратитесь к специалисту.'
    age = (now - e.checked_at).total_seconds()
    if not 0 <= age <= 1800:
        return 'Результат TCP-проверки устарел или имеет неверное время.'
    verdict = 'прошла' if e.result == 'passed' else 'не прошла'
    return (f'TCP-проверка {verdict} с одной точки {plan.unit.operator} в округе {plan.district_label}. '
            'Это не проверка конкретного города, устройства клиента или VPN-туннеля.')
