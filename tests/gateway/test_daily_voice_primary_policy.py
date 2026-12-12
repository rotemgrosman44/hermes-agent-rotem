"""Guarded research never inherits a profile's unrelated fallback chain."""
import json
from types import SimpleNamespace

import pytest

from gateway.session_worker_construct import _fallback_chain


def policy(*, tenant='madhatter-daily-desk', profile='madhatter', source='kanban'):
    return SimpleNamespace(safe_mode=False, ignore_user_config=False, source=source,
        kanban_json=json.dumps({'tenant':tenant, 'profile':profile}))


def test_guarded_research_uses_only_approved_primary():
    authority = SimpleNamespace(runner=SimpleNamespace(
        _refresh_fallback_model=lambda: pytest.fail('profile fallback must not be consulted')))
    assert _fallback_chain(authority, policy()) is None


@pytest.mark.parametrize('tenant,profile,source', [
    ('other','madhatter','kanban'), ('madhatter-daily-desk','other','kanban'),
    ('madhatter-daily-desk','madhatter','cli')])
def test_other_sessions_keep_existing_fallback_semantics(tenant, profile, source):
    expected = [{'provider':'fixture', 'model':'fixture-model'}]
    authority = SimpleNamespace(runner=SimpleNamespace(_refresh_fallback_model=lambda:expected))
    assert _fallback_chain(authority, policy(tenant=tenant, profile=profile, source=source)) == expected


def test_safe_mode_remains_primary_only():
    p = policy(tenant='other');p.safe_mode=True
    authority = SimpleNamespace(runner=SimpleNamespace(
        _refresh_fallback_model=lambda: pytest.fail('safe mode must not refresh fallback')))
    assert _fallback_chain(authority, p) is None
