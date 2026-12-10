"""Drop-in boundary for either Reshala project; no sends or writes."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from .core import Case, DiagnosticResult, Finding, ProbeEvidence, diagnose
from .remnawave import RemnawavePanel


async def diagnose_ticket(settings: dict[str, Any], case: Case, *,
                          probe: ProbeEvidence | None = None,
                          client: httpx.AsyncClient | None = None) -> DiagnosticResult:
    """Use each project's own settings; caller controls presentation and access.

    No automatic external checks, persistence, subscriptions updates or sends.
    A caller may provide already obtained and authorized probe evidence.
    """
    base = settings.get('remnawave_api_url')
    token = settings.get('remnawave_api_token')
    if not isinstance(base, str) or not base or not isinstance(token, str) or not token:
        return DiagnosticResult(
            checked_at=datetime.now(timezone.utc).isoformat(),
            findings=[Finding('panel_not_configured', 'unknown', 'Проверка панели пока не настроена.')],
            escalate=True,
        )
    if client is not None:
        return await diagnose(case, RemnawavePanel(base, token, client), probe=probe)
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as local_client:
        return await diagnose(case, RemnawavePanel(base, token, local_client), probe=probe)
