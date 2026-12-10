"""Staging workflow for a support ticket; it does not send messages or run probes."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from .core import Case, DiagnosticResult, ProbeEvidence
from .support_adapter import diagnose_ticket


@dataclass(frozen=True)
class TicketAssessment:
    result: DiagnosticResult
    customer_message: str
    needs_external_probe: bool
    probe_reason: str


async def assess_ticket(settings: dict[str, Any], case: Case, *,
                        probe: ProbeEvidence | None = None,
                        client: httpx.AsyncClient | None = None) -> TicketAssessment:
    """Return an actionable proposal; the caller must authorize the ticket.

    Target IDs must be obtained from trusted project configuration rather than
    arbitrary customer or language-model text. No external job is dispatched.
    """
    result = await diagnose_ticket(settings, case, probe=probe, client=client)
    codes = {f.code for f in result.findings}
    if result.external_check in ('passed', 'failed'):
        return TicketAssessment(result, result.public_text(), False, 'fresh_probe_already_available')
    if case.network != 'mobile':
        return TicketAssessment(result, result.public_text(), False, 'mobile_case_required')
    if not all(isinstance(v, str) and v.strip() for v in (case.operator, case.region, case.target_id)):
        return TicketAssessment(result, result.public_text(), False, 'target_operator_region_required')
    if 'subscription_active' not in codes or not ({'traffic_remaining', 'traffic_unlimited'} & codes):
        return TicketAssessment(result, result.public_text(), False, 'subscription_state_unconfirmed')
    if {'node_disabled', 'node_disconnected', 'status_date_inconsistent', 'traffic_threshold'} & codes:
        return TicketAssessment(result, result.public_text(), False, 'resolve_known_issue_first')
    return TicketAssessment(result, result.public_text(), True, 'eligible_for_configured_probe')
