import pytest
from utils.support_common import should_escalate


@pytest.mark.parametrize('reply', [
    'Если это не помогло — передаю Ваш вопрос менеджеру.',
    'Если не получится, передам вопрос менеджеру.',
    'Попробуйте обновить подписку. Если проблема сохранится, передам менеджеру.',
])
def test_conditional_fallback_does_not_escalate_yet(reply):
    assert not should_escalate(reply)


@pytest.mark.parametrize('reply', [
    'Передаю Ваш вопрос менеджеру.',
    'Если не получится, напишите. Сейчас передам вопрос менеджеру.',
    'Сейчас уточню у менеджера.',
    'I will pass your question to a manager.',
])
def test_real_handoff_still_escalates(reply):
    assert should_escalate(reply)
