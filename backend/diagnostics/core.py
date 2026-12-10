"""Evidence-based diagnosis. No user mutations, paid probes or message sending."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .remnawave import PanelError, RemnawavePanel


@dataclass(frozen=True)
class Case:
    telegram_id: int
    network: str | None = None  # 'mobile', 'wifi' or None
    operator: str | None = None
    region: str | None = None
    selected_node_uuid: str | None = None
    target_id: str | None = None  # exact external test target / host ID
    wifi_works: bool | None = None


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # ok, warning, unknown
    text: str


@dataclass(frozen=True)
class ProbeEvidence:
    """Result supplied by a trusted future adapter; never a customer VPN key."""
    provider: str
    target_id: str
    operator: str
    region: str
    result: str  # 'passed' or 'failed'
    checked_at: datetime


@dataclass
class DiagnosticResult:
    checked_at: str
    findings: list[Finding] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)
    escalate: bool = False
    external_check: str = 'not_run'

    def public_text(self) -> str:
        """Deterministic customer-facing text; no IDs, IPs, keys or tokens."""
        parts = ['Проверил доступные данные:']
        parts.extend('• ' + item.text for item in self.findings)
        if self.questions:
            parts.append('Чтобы продолжить, уточните: ' + '; '.join(self.questions) + '.')
        parts.extend(self.recommendations)
        if self.escalate:
            parts.append('Если проблему не удастся решить, передадим её специалисту вместе с результатами проверки.')
        return '\n'.join(parts)


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except ValueError:
        return None


def _pick_profile(profiles: list[dict]) -> dict | None:
    # Do not silently select one of several equally plausible subscriptions.
    if len(profiles) == 1:
        return profiles[0]
    active = [p for p in profiles if str(p.get('status') or '').upper() == 'ACTIVE']
    return active[0] if len(active) == 1 else None


async def diagnose(case: Case, panel: RemnawavePanel, now: datetime | None = None,
                   probe: ProbeEvidence | None = None) -> DiagnosticResult:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError('now must be timezone aware')
    if case.network not in (None, 'mobile', 'wifi'):
        raise ValueError('network must be mobile, wifi, or None')
    result = DiagnosticResult(checked_at=now.astimezone(timezone.utc).isoformat())
    try:
        profiles = await panel.profiles_for_telegram(case.telegram_id)
    except PanelError:
        result.findings.append(Finding('panel_unavailable', 'unknown', 'Не удалось проверить подписку: панель временно недоступна.'))
        result.escalate = True
        return result
    if not profiles:
        result.findings.append(Finding('profile_not_found', 'unknown', 'Профиль для этого Telegram-аккаунта не найден.'))
        result.questions.append('с какого аккаунта оформляли подписку')
        result.escalate = True
        return result
    profile = _pick_profile(profiles)
    if profile is None:
        result.findings.append(Finding('profile_ambiguous', 'unknown', 'Найдено несколько профилей, нужный пока не определён.'))
        result.questions.append('какую подписку используете')
        result.escalate = True
        return result
    if len(profiles) > 1:
        result.findings.append(Finding('multiple_profiles', 'warning', 'Найдено несколько профилей; проверен единственный активный.'))
    status = str(profile.get('status') or '').upper()
    expiry = _when(profile.get('expireAt'))
    if status == 'EXPIRED':
        result.findings.append(Finding('expired', 'warning', 'Срок подписки закончился.'))
        result.recommendations.append('Продлите подписку и обновите её в приложении.')
        return result
    if status == 'LIMITED':
        result.findings.append(Finding('limited', 'warning', 'Подписка ограничена по трафику.'))
        result.recommendations.append('Проверьте доступные варианты продления или пополнения в боте.')
        return result
    if status == 'DISABLED':
        result.findings.append(Finding('disabled', 'warning', 'Подписка отключена.'))
        result.escalate = True
        return result
    if status != 'ACTIVE':
        result.findings.append(Finding('status_unknown', 'unknown', 'Не удалось однозначно определить состояние подписки.'))
        result.escalate = True
        return result
    if expiry is None or expiry <= now:
        result.findings.append(Finding('status_date_inconsistent', 'unknown', 'Панель показывает активную подписку, но срок требует дополнительной проверки.'))
        result.escalate = True
    else:
        result.findings.append(Finding('subscription_active', 'ok', 'Панель показывает активную подписку.'))
    limit = profile.get('trafficLimitBytes')
    traffic = profile.get('userTraffic') or {}
    used = traffic.get('usedTrafficBytes') if isinstance(traffic, dict) else None
    if type(limit) is int and limit == 0:
        result.findings.append(Finding('traffic_unlimited', 'ok', 'В панели у подписки не указан лимит трафика.'))
    elif type(limit) is int and limit > 0 and type(used) is int and used >= 0:
        if used >= limit:
            result.findings.append(Finding('traffic_threshold', 'warning', 'Учтённый расход достиг лимита; состояние подписки нужно перепроверить.'))
            result.escalate = True
        else:
            result.findings.append(Finding('traffic_remaining', 'ok', 'По данным панели лимит трафика ещё не исчерпан.'))
    else:
        result.findings.append(Finding('traffic_unknown', 'unknown', 'Данные о лимите трафика недоступны или неполны.'))
    if case.selected_node_uuid:
        try:
            node = await panel.find_node(case.selected_node_uuid)
        except PanelError:
            node = None
        if not node:
            result.findings.append(Finding('node_unknown', 'unknown', 'Состояние выбранной ноды не удалось проверить.'))
            result.escalate = True
        elif node.get('isDisabled') is True:
            result.findings.append(Finding('node_disabled', 'warning', 'Выбранная нода отключена в панели.'))
            result.recommendations.append('Выберите другой доступный конфиг и попробуйте снова.')
        elif node.get('isConnected') is False:
            result.findings.append(Finding('node_disconnected', 'warning', 'Панель сейчас не видит выбранную ноду.'))
            result.recommendations.append('Попробуйте другой доступный конфиг.')
            result.escalate = True
        elif node.get('isConnected') is True:
            result.findings.append(Finding('node_connected', 'ok', 'Панель видит выбранную ноду; подключение с вашей сети ещё не проверено.'))
        else:
            result.findings.append(Finding('node_unknown', 'unknown', 'Состояние выбранной ноды неизвестно.'))
    else:
        result.questions.append('название выбранного конфига')
    if case.network is None:
        result.questions.append('не работает через Wi-Fi или мобильную сеть')
    elif case.network == 'mobile':
        if not case.operator:
            result.questions.append('мобильного оператора')
        if not case.region:
            result.questions.append('город или регион')
        if case.wifi_works is True:
            result.findings.append(Finding('wifi_mobile_difference', 'warning', 'По вашему сообщению через Wi-Fi работает, а через мобильную сеть нет.'))
    if probe is not None:
        # A result from another target/network or an old test must never be
        # presented as a test of this client's connection.
        timestamp = probe.checked_at if isinstance(probe.checked_at, datetime) else None
        age = (now - timestamp).total_seconds() if timestamp and timestamp.tzinfo else None
        matches = (case.network == 'mobile' and bool(case.target_id and case.operator and case.region)
                   and probe.target_id == case.target_id
                   and probe.operator.casefold() == case.operator.casefold()
                   and probe.region.casefold() == case.region.casefold()
                   and probe.result in ('passed', 'failed') and age is not None and 0 <= age <= 1800)
        if matches:
            result.external_check = probe.result
            if probe.provider == 'bscheker-tcp':
                text = ('Внешняя TCP-проверка порта в указанной сети прошла; VPN-туннель и ваше устройство не проверены.'
                        if probe.result == 'passed' else
                        'Внешняя TCP-проверка порта в указанной сети не прошла; причина и доступность в других сетях не установлены.')
            else:
                text = ('Внешняя проверка выбранной цели в указанной сети прошла; подключение на вашем устройстве ещё не проверено.'
                        if probe.result == 'passed' else
                        'Внешняя проверка выбранной цели в указанной сети не прошла; причина и доступность в других сетях не установлены.')
            result.findings.append(Finding('external_probe', 'ok' if probe.result == 'passed' else 'warning', text))
        else:
            result.external_check = 'ignored_mismatch_or_stale'
    result.recommendations.append('Обновите подписку в приложении и повторите подключение.')
    return result
