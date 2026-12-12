"""Offline standing-authority contracts; every policy and ledger is temporary."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import hermes_yaml as yaml

from hermes_cli import daily_voice_contract as contract


@pytest.fixture
def standing(tmp_path):
    home = tmp_path / 'profile'
    (home / 'daily-desk').mkdir(parents=True)
    settings = {'internal_preparation_enabled': True,
                'internal_preparation_policy_generation': 7}
    (home / 'config.yaml').write_text(yaml.safe_dump({
        'plugins': {'entries': {'daily-voice-guard': {'settings': settings}}}}))
    key = 'a' * 64
    now = datetime.now(timezone.utc)
    created = now - timedelta(minutes=2)
    request = 'Research public sources and prepare a private draft.'
    plan = ['לבדוק מקורות קיימים ורלוונטיים לבקשה: ' + request,
            'להכין ממצאים וטיוטה פנימית עם מקורות ומגבלות',
            'להציג תוצר לבדיקה או לדווח על חסם מדויק']
    title, body = contract.standing_card_content(request, plan)
    task = SimpleNamespace(id=41, idempotency_key='daily-desk:approved-voice:' + key,
                           title=title, body=body, status='ready')
    item = {'origin': 'standing_owner_internal_v1', 'scope': 'internal_readonly_draft',
            'status': 'authorized_internal', 'authorization_source': 'standing_owner_policy',
            'authorization_at': (now - timedelta(minutes=1)).isoformat(),
            'created_at': created.isoformat(), 'expires_at': (created + timedelta(hours=24)).isoformat(),
            'policy_generation': 7, 'request': request, 'request_sha256': contract._digest(request),
            'plan': plan, 'plan_revision': 1,
            'scope_hash': contract._digest({'request': request, 'scope': 'internal_readonly_draft', 'plan': plan}),
            'task_ids': [task.id], 'source_request_id': key,
            'transcript_snapshot': 'verified transcript snapshot', 'call_identity': 'c' * 64}
    state = {'items': {key: item}}
    return home, task, item, state


def verify(fixture):
    home, task, _, state = fixture
    (home / 'daily-desk' / 'voice-requests.json').write_text(json.dumps(state))
    return contract.authorized_contract(home, task)


def write_settings(home, **settings):
    (home / 'config.yaml').write_text(yaml.safe_dump({
        'plugins': {'entries': {'daily-voice-guard': {'settings': settings}}}}))


def test_installed_capture_snapshot_shape_is_accepted_without_conversion(standing):
    standing[2]['transcript_snapshot'] = {'count': 1, 'prefix': contract._digest([]),
        'last_length': len(standing[2]['request']),
        'last_hash': contract._digest({'role':'owner', 'text':standing[2]['request']})}
    assert verify(standing) == {'scope':'internal_readonly_draft', 'required_evidence':()}


@pytest.mark.parametrize('status', ['authorized_internal', 'queued'])
def test_standing_accepts_exact_policy_bound_card_without_human_approval(standing, status):
    _, task, item, _ = standing
    item['status'] = status
    assert 'approved_at' not in item
    assert 'approval_source' not in item
    assert verify(standing) == {'scope': 'internal_readonly_draft', 'required_evidence': ()}
    assert 'Owner-approved' not in task.body
    assert 'not managerial acceptance' in task.body
    assert contract.standing_card_content(item['request'], item['plan']) != contract.card_content(item['request'], item['plan'])


@pytest.mark.parametrize('enabled,generation', [
    (False, 7), ('true', 7), (1, 7), (True, 8), (True, 0),
    (True, -1), (True, True), (True, '7'), (True, None),
])
def test_policy_must_be_enabled_and_positive_exact_generation(standing, enabled, generation):
    write_settings(standing[0], internal_preparation_enabled=enabled,
                   internal_preparation_policy_generation=generation)
    assert verify(standing) is None


@pytest.mark.parametrize('text', ['', '[]', 'plugins: [', 'plugins: {}',
                                 'plugins: {entries: {daily-voice-guard: {settings: []}}}'])
def test_missing_or_malformed_profile_policy_fails_closed(standing, text):
    (standing[0] / 'config.yaml').write_text(text)
    assert verify(standing) is None


def test_policy_is_profile_local_and_reread_between_guarded_calls(standing):
    home, task, _, _ = standing
    assert verify(standing)
    assert contract.authorized_contract(home.parent / 'other-profile', task) is None
    write_settings(home, internal_preparation_enabled=False, internal_preparation_policy_generation=7)
    assert contract.authorized_contract(home, task) is None
    write_settings(home, internal_preparation_enabled=True, internal_preparation_policy_generation=8)
    assert contract.authorized_contract(home, task) is None
    (home / 'config.yaml').unlink()
    assert contract.authorized_contract(home, task) is None


@pytest.mark.parametrize('field,value', [
    ('origin', 'legacy'), ('origin', None), ('scope', 'proposed_operation_v1'),
    ('scope', 'kanban_comment_v1'), ('authorization_source', 'voice'),
    ('status', 'approved'), ('status', 'revoked'), ('policy_generation', True),
    ('policy_generation', '7'), ('request', ''), ('request', None),
    ('request_sha256', '0' * 64), ('plan', []), ('plan', ['Execute external changes']),
    ('plan_revision', 0), ('plan_revision', True), ('plan_revision', '1'),
    ('scope_hash', '0' * 64), ('task_ids', [42]), ('task_ids', [41, 42]),
    ('source_request_id', 'b' * 64), ('source_request_id', 'not-a-key'),
    ('transcript_snapshot', ''), ('transcript_snapshot', []), ('transcript_snapshot', '  '),
    ('call_identity', ''), ('call_identity', 'not-a-hash'), ('call_identity', 'C' * 64),
    ('approved_at', '2026-01-01T00:00:00+00:00'), ('approval_source', 'voice'),
])
def test_changed_or_fabricated_authority_is_rejected(standing, field, value):
    standing[2][field] = value
    assert verify(standing) is None


@pytest.mark.parametrize('field', [
    'authorization_at', 'created_at', 'expires_at', 'policy_generation', 'plan_revision',
    'source_request_id', 'request_sha256', 'transcript_snapshot', 'call_identity',
])
def test_required_fields_cannot_be_omitted(standing, field):
    del standing[2][field]
    assert verify(standing) is None


@pytest.mark.parametrize('flag', [
    'approval_revoked', 'authorization_revoked', 'revoked', 'post_approval_review',
    'voice_hold_at_approval', 'voice_hold', 'pending_card_reconciliation',
    'capture_reconciliation_required', 'proposal_needs_reconciliation', 'reconciliation_required',
    'conflicting_transcripts', 'pending_card_stage_error', 'pending_card_stage_stopped',
])
@pytest.mark.parametrize('value', [True, 'pending', 0])
def test_revocation_reconciliation_and_holds_refuse_even_running(standing, flag, value):
    standing[1].status = 'running'
    standing[2][flag] = value
    assert verify(standing) is None


def test_dispatch_reconciliation_refuses_even_running(standing):
    standing[1].status = 'running'
    standing[2]['internal_dispatch_state'] = 'reconciliation_required'
    assert verify(standing) is None


def test_positive_revision_reuses_fixed_internal_scope(standing):
    standing[2]['plan_revision'] = 2
    assert verify(standing) == {'scope': 'internal_readonly_draft', 'required_evidence': ()}


def test_call_reconciliation_refuses_continuation(standing):
    _, task, item, state = standing
    task.status = 'running'
    state['call_recovery'] = {item['call_identity']: {'transcript_reconciliation_required': True}}
    assert verify(standing) is None


@pytest.mark.parametrize('field', ['authorization_at', 'created_at', 'expires_at'])
@pytest.mark.parametrize('value', ['not-a-date', '2026-11-08T01:00:00', None])
def test_timestamps_must_be_aware_iso(standing, field, value):
    standing[2][field] = value
    assert verify(standing) is None


@pytest.mark.parametrize('status,accepted', [('ready', False), ('blocked', False),
                                           ('done', False), ('running', True)])
def test_24h_expiry_blocks_queue_but_not_already_running_work(standing, status, accepted):
    _, task, item, _ = standing
    created = datetime.now(timezone.utc) - timedelta(hours=25)
    item.update(created_at=created.isoformat(), authorization_at=created.isoformat(),
                expires_at=(created + timedelta(hours=24)).isoformat())
    task.status = status
    assert bool(verify(standing)) is accepted
    if accepted:
        item['approval_revoked'] = True
        assert verify(standing) is None


@pytest.mark.parametrize('change', ['short_expiry', 'long_expiry', 'before_creation',
                                   'after_expiry', 'future_issue'])
def test_authorization_order_and_exact_queue_ttl(standing, change):
    item = standing[2]
    created = datetime.fromisoformat(item['created_at'])
    if change == 'short_expiry':
        item['expires_at'] = (created + timedelta(hours=23)).isoformat()
    elif change == 'long_expiry':
        item['expires_at'] = (created + timedelta(hours=25)).isoformat()
    elif change == 'before_creation':
        item['authorization_at'] = (created - timedelta(seconds=1)).isoformat()
    elif change == 'after_expiry':
        item['authorization_at'] = (created + timedelta(hours=25)).isoformat()
    else:
        created = datetime.now(timezone.utc) + timedelta(minutes=1)
        item.update(created_at=created.isoformat(), authorization_at=created.isoformat(),
                    expires_at=(created + timedelta(hours=24)).isoformat())
    assert verify(standing) is None


@pytest.mark.parametrize('field', ['title', 'body', 'id', 'idempotency_key'])
def test_exact_task_identity_and_rendering_are_required(standing, field):
    task = standing[1]
    setattr(task, field, 42 if field == 'id' else getattr(task, field) + 'changed')
    assert verify(standing) is None


def test_fixed_plan_cannot_be_expanded_even_with_recomputed_hash_and_card(standing):
    _, task, item, _ = standing
    item['plan'].append('Publish the draft without approval.')
    item['scope_hash'] = contract._digest({name: item[name] for name in ('request', 'scope', 'plan')})
    task.title, task.body = contract.standing_card_content(item['request'], item['plan'])
    assert verify(standing) is None


def test_legacy_card_cannot_substitute_for_standing_renderer(standing):
    _, task, item, _ = standing
    task.title, task.body = contract.card_content(item['request'], item['plan'])
    assert verify(standing) is None


def test_corrupted_standing_origin_cannot_downgrade_to_legacy(standing):
    _, task, item, _ = standing
    item.update(origin='legacy', status='approved', approved_at=item['authorization_at'])
    task.title, task.body = contract.card_content(item['request'], item['plan'])
    assert verify(standing) is None


def test_direct_helper_requires_ledger_key_binding(standing):
    home, task, item, state = standing
    assert contract.standing_authorized_contract(home, task, state, item)
    state['items'] = {'b' * 64: item}
    assert contract.standing_authorized_contract(home, task, state, item) is None


def test_legacy_internal_approval_retains_existing_requirements(standing):
    _, task, item, state = standing
    for field in ('authorization_source', 'authorization_at', 'policy_generation',
                  'source_request_id', 'plan_revision', 'origin'):
        item.pop(field)
    item.update(status='approved', approved_at=item['created_at'])
    task.title, task.body = contract.card_content(item['request'], item['plan'])
    assert verify(standing) == {'scope': 'internal_readonly_draft', 'required_evidence': ()}
    del item['approved_at']
    assert verify(standing) is None


def test_general_operation_flags_remain_disabled():
    assert contract.OPERATION_WORKER_ENABLED is False
    assert contract.TYPED_COMMENT_WORKER_ENABLED is False
