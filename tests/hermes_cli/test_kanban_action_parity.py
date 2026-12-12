"""Offline native-row parity, identity, feedback and run-fence regression tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_actions as actions
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / 'hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    for key in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_BOARD', 'HERMES_KANBAN_TASK', 'HERMES_KANBAN_RUN_ID'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(actions, '_active_profile', lambda: 'default')
    monkeypatch.setattr(actions, '_context_allowed', lambda: True)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    actions._MANAGED_FEEDBACK_HANDLERS.clear()
    actions._MANAGED_ACTION_POLICIES.clear()
    kb.init_db(board='default')
    yield 'default'
    actions._MANAGED_FEEDBACK_HANDLERS.clear()
    actions._MANAGED_ACTION_POLICIES.clear()


def make_task(board, **kwargs):
    with kbc.connect_closing(board=board) as conn:
        return kb.create_task(conn, title='native fixture', **kwargs)


def call(board, action, task_id=None, **kwargs):
    return actions.manage_action(board=board, action=action, task_id=task_id, **kwargs)


def test_manifest_is_unique_and_matches_inventory(board):
    rows = actions.action_parity_manifest()
    assert len({r['action'] for r in rows}) == len(rows)
    assert {r['status'] for r in rows} == {'available', 'allowed', 'blocked', 'presentation_only'}
    expected = (set(actions._EXISTING) | actions._READS | actions._INTERNAL |
                set(actions._GATED) | actions._PRESENTATION | {'capabilities'})
    assert {r['action'] for r in rows} == expected
    assert call(board, 'capabilities')['capabilities'] == rows
    # api.ts and drawer.tsx semantics, not just lifecycle calls.
    assert {'archive', 'delete', 'reclaim', 'note_requeue', 'feedback', 'board_import',
            'board_export', 'profile_description', 'orchestration', 'estimate',
            'model_override', 'reasoning_effort', 'bulk', 'dispatch'} <= expected


@pytest.mark.parametrize('action,reason', actions._GATED.items())
def test_gated_actions_do_not_change_native_rows(board, action, reason):
    tid = make_task(board)
    with kbc.connect_closing(board=board) as conn:
        before = kb.get_task(conn, tid)
        events = kb.list_events(conn, tid)
    result = call(board, action, tid, params={'approved': True, 'author': 'owner'})
    assert result['status'] == 'blocked'
    assert result['reason_code'] == reason
    assert result['owner_action_required'] == reason
    with kbc.connect_closing(board=board) as conn:
        assert kb.get_task(conn, tid) == before
        assert kb.list_events(conn, tid) == events


@pytest.mark.parametrize('action,tool', actions._EXISTING.items())
def test_existing_tools_are_available_not_reimplemented(board, action, tool):
    result = call(board, action)
    assert result['status'] == 'available'
    assert result['tool'] == tool


@pytest.mark.parametrize('action', sorted(actions._PRESENTATION))
def test_presentation_has_no_execution_effect(board, action):
    assert call(board, action)['status'] == 'presentation_only'


@pytest.mark.parametrize('action', sorted(actions._READS))
def test_native_reads(board, action):
    tid = make_task(board)
    result = call(board, action, tid)
    assert result['status'] == 'ok', result
    assert result['board'] == board
    assert result['retry_safe'] is True
    assert 'data' in result


def test_edit_priority_and_stale_content_cas(board):
    tid = make_task(board)
    result = call(board, 'edit', tid, params={'title': 'edited', 'body': 'new exact body'})
    assert result['status'] == 'ok', result
    assert result['event_ids']
    assert result['retry_safe'] is False
    assert call(board, 'priority', tid, params={'priority': 3})['task']['priority'] == 3
    stale = call(board, 'edit', tid, params={'body': 'bad', 'expected_content_sha256': '0' * 64})
    assert stale['status'] == 'blocked'
    assert call(board, 'task', tid)['data']['body'] == 'new exact body'
    assert call(board, 'edit', tid, params={'body': 'bad', 'expected_status': 'running'})['reason_code'] == 'stale_status'


def test_reassign_unlink_and_dependency_gating(board):
    parent = make_task(board)
    child = make_task(board, parents=[parent])
    assert call(board, 'ready', child)['status'] == 'blocked'
    assert call(board, 'unlink', child, params={'parent_id': parent})['status'] == 'ok'
    assert call(board, 'reassign', child, params={'assignee': 'default'})['status'] == 'ok'
    assert call(board, 'reassign', child, params={'assignee': 'foreign'})['reason_code'] == 'profile_mismatch'


def test_unblock_and_specify_use_native_transitions(board):
    blocked = make_task(board, initial_status='blocked')
    assert call(board, 'unblock', blocked)['task']['status'] == 'ready'
    triage = make_task(board, triage=True)
    assert call(board, 'specify', triage, params={'body': 'bounded native specification'})['task']['status'] == 'ready'
    assert call(board, 'reopen', triage)['status'] == 'blocked'


def test_missing_board_and_profile_fences(board):
    foreign = make_task(board, assignee='another-profile')
    assert call(board, 'task', foreign)['reason_code'] == 'profile_mismatch'
    assert call(board, 'task', 't_missing')['reason_code'] == 'task_not_found'
    assert call('', 'capabilities')['status'] == 'blocked'
    assert call('does-not-exist', 'capabilities')['reason_code'] == 'board_not_found'
    assert not kb.board_exists('does-not-exist')
    assert call(board, 'edit', foreign, params={'author': 'default'})['status'] == 'blocked'


def test_comment_idempotency_persists_exact_native_readback(board):
    tid = make_task(board)
    kwargs = {'params': {'body': '  תיקון מדויק\nשורה שנייה  '}, 'idempotency_key': 'comment-1'}
    first = call(board, 'comment', tid, **kwargs)
    second = call(board, 'comment', tid, **kwargs)
    assert first['status'] == 'saved', first
    assert first['comment'] == second['comment']
    assert first['comment_id'] == second['comment_id']
    assert first['comment']['body'] == 'תיקון מדויק\nשורה שנייה'
    assert first['comment']['author'] == 'default'
    assert first['event_ids'] == second['event_ids']
    assert call(board, 'comment', tid, params={'body': 'other'}, idempotency_key='comment-1')['reason_code'] == 'idempotency_conflict'
    assert call(board, 'comment', tid, params={'body': 'x'})['reason_code'] == 'idempotency_key_required'
    with kbc.connect_closing(board=board) as conn:
        assert len(kb.list_comments(conn, tid)) == 1


def test_concurrent_feedback_retries_share_one_comment(board):
    tid = make_task(board)
    def send(_):
        return call(board, 'feedback', tid, params={'body': 'exact feedback'}, idempotency_key='same-feedback')
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(send, range(8)))
    assert {r['status'] for r in results} == {'saved'}, results
    assert len({r['comment_id'] for r in results}) == 1
    with kbc.connect_closing(board=board) as conn:
        assert len(kb.list_comments(conn, tid)) == 1


def managed_task(board):
    return make_task(board, assignee='madhatter', initial_status='blocked',
                     tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
                     idempotency_key='daily-desk:approved-voice:' + 'a' * 64)


def test_managed_feedback_callback_receives_persisted_id_not_owner_identity(board, monkeypatch):
    monkeypatch.setattr(actions, '_active_profile', lambda: 'madhatter')
    tid = managed_task(board)
    observed = []
    def handler(**kwargs):
        with kbc.connect_closing(board=kwargs['board']) as conn:
            comment = next(c for c in kb.list_comments(conn, kwargs['task_id']) if c.id == kwargs['comment_id'])
        observed.append((kwargs, comment.body))
        assert 'owner' not in kwargs and 'author' not in kwargs and 'profile' not in kwargs
        return {'status': 'received', 'reason_code': 'manager_received', 'comment_id': comment.id}
    dispose = actions.register_managed_feedback_handler('madhatter', handler)
    result = call(board, 'feedback', tid, params={'body': 'owner words are content', 'expected_revision': 2},
                  idempotency_key='feedback-2')
    assert result['status'] == 'saved'
    assert result['manager_feedback']['status'] == 'received'
    assert observed[0][0]['expected_revision'] == 2
    assert observed[0][0]['source'] == 'orchestrator'
    assert observed[0][1] == 'owner words are content'
    dispose()
    result = call(board, 'feedback', tid, params={'body': 'next'}, idempotency_key='feedback-3')
    assert result['manager_feedback']['reason_code'] == 'manager_handler_unavailable'
    assert result['manager_feedback']['manager_notified'] is False


def test_feedback_failure_never_invokes_callback_or_reclaim(board, monkeypatch):
    monkeypatch.setattr(actions, '_active_profile', lambda: 'madhatter')
    tid = managed_task(board)
    def forbidden(**kwargs):
        pytest.fail('callback must not run after persistence failed')
    actions.register_managed_feedback_handler('madhatter', forbidden)
    monkeypatch.setattr(kb, 'reclaim_task', lambda *a, **kw: pytest.fail('feedback must never reclaim'))
    monkeypatch.setattr(kb, 'add_comment', lambda *a, **kw: (_ for _ in ()).throw(ValueError('fixture write failure')))
    result = call(board, 'feedback', tid, params={'body': 'not persisted'}, idempotency_key='failed')
    assert result['status'] == 'blocked'
    with kbc.connect_closing(board=board) as conn:
        assert kb.list_comments(conn, tid) == []
        assert not any(e.kind == 'manager_comment_receipt' for e in kb.list_events(conn, tid))


def test_running_feedback_preserves_run_and_claim(board, monkeypatch):
    tid = make_task(board, assignee='default')
    with kbc.connect_closing(board=board) as conn:
        assert kb.claim_task(conn, tid, claimer='fixture')
        before = kb.get_task(conn, tid)
        assert before is not None and before.current_run_id is not None
    monkeypatch.setattr(kb, 'reclaim_task', lambda *a, **kw: pytest.fail('no reclaim'))
    result = call(board, 'feedback', tid, params={'body': 'late change'}, idempotency_key='running-feedback')
    assert result['status'] == 'saved'
    with kbc.connect_closing(board=board) as conn:
        after = kb.get_task(conn, tid)
    assert after is not None
    assert (after.current_run_id, after.claim_lock, after.status) == (before.current_run_id, before.claim_lock, 'running')
    assert call(board, 'edit', tid, params={'body': 'no'})['reason_code'] == 'expected_run_id_required'
    assert call(board, 'edit', tid, params={'body': 'no'}, expected_run_id=before.current_run_id + 1)['reason_code'] == 'stale_run'
    assert call(board, 'edit', tid, params={'body': 'no'}, expected_run_id=before.current_run_id)['reason_code'] == 'native_atomic_run_fence_required'


def test_managed_policy_cannot_unlock_destructive_or_spend(board, monkeypatch):
    monkeypatch.setattr(actions, '_active_profile', lambda: 'madhatter')
    tid = managed_task(board)
    assert call(board, 'edit', tid, params={'body': 'new'})['reason_code'] == 'managed_policy_required'
    dispose = actions.register_managed_action_policy('madhatter', lambda **kw: {'status': 'allowed'})
    assert call(board, 'delete', tid)['reason_code'] == 'destructive_authority_required'
    assert call(board, 'estimate', tid)['reason_code'] == 'spend_authority_required'
    assert call(board, 'edit', tid, params={'body': 'new'})['status'] == 'ok'
    dispose()


def test_handler_registration_is_profile_scoped_and_disposer_safe(board):
    first = actions.register_managed_feedback_handler('default', lambda **kw: {'status': 'old'})
    second = actions.register_managed_feedback_handler('default', lambda **kw: {'status': 'new'})
    first()
    result = actions.dispatch_managed_feedback(profile='default', board=board, task_id='t_fixture',
        comment_id=1, expected_revision=None, idempotency_key='x')
    assert result['status'] == 'new'
    assert actions.dispatch_managed_feedback(profile='foreign', board=board, task_id='t_fixture',
        comment_id=1, expected_revision=None, idempotency_key='x')['manager_notified'] is False
    second()


def test_tool_runtime_and_schema_refuse_worker_or_forged_author(board, monkeypatch):
    from tools import kanban_tools as tools
    from tools.kanban_tools_schemas import KANBAN_MANAGE_SCHEMA
    assert KANBAN_MANAGE_SCHEMA['parameters']['additionalProperties'] is False
    assert {'board', 'action'} <= set(KANBAN_MANAGE_SCHEMA['parameters']['required'])
    assert 'author' not in KANBAN_MANAGE_SCHEMA['parameters']['properties']
    monkeypatch.setattr(tools, '_check_kanban_orchestrator_mode', lambda: False)
    result = json.loads(tools._handle_manage({'action': 'capabilities', 'board': board}))
    assert result['reason_code'] == 'orchestrator_required'
    assert 'unknown parameter' in tools._handle_manage({'action': 'capabilities', 'board': board, 'author': 'owner'})
    monkeypatch.setattr(tools, '_check_kanban_orchestrator_mode', lambda: True)
    monkeypatch.setenv('HERMES_KANBAN_TASK', 't_inherited')
    result = json.loads(tools._handle_manage({'action': 'capabilities', 'board': board}))
    assert result['reason_code'] == 'orchestrator_required'


def test_facade_rejects_delegation_before_opening_board(board, monkeypatch):
    monkeypatch.setattr(actions, '_context_allowed', lambda: False)
    assert call(board, 'capabilities')['reason_code'] == 'orchestrator_required'


def test_feedback_connection_provenance_and_invalid_revision(board):
    tid = make_task(board)
    kb.create_board('other')
    with kbc.connect_closing(board='other') as wrong:
        result = actions.save_feedback(wrong, board=board, task_id=tid, body='no', idempotency_key='wrong-db')
        assert result['reason_code'] == 'board_connection_mismatch'
    with kbc.connect_closing(board=board) as conn:
        result = actions.save_feedback(conn, board=board, task_id=tid, body='no',
                                       idempotency_key='bad-revision', expected_revision=True)
        assert result['reason_code'] == 'invalid_revision'
        assert kb.list_comments(conn, tid) == []


def test_feedback_failed_readback_rolls_back_native_comment(board, monkeypatch):
    tid = make_task(board)
    real = kb.list_comments
    monkeypatch.setattr(kb, 'list_comments', lambda *a, **kw: [])
    result = call(board, 'feedback', tid, params={'body': 'must rollback'}, idempotency_key='readback-failure')
    assert result['status'] == 'blocked'
    with kbc.connect_closing(board=board) as conn:
        assert real(conn, tid) == []
        assert not any(e.kind == 'manager_comment_receipt' for e in kb.list_events(conn, tid))


@pytest.mark.parametrize('params', [{'priority': True}, {'body': 123}, {'expected_revision': -1}])
def test_untyped_payloads_cannot_bypass_facade_validation(board, params):
    tid = make_task(board)
    action = 'feedback' if 'expected_revision' in params else 'edit'
    assert call(board, action, tid, params=params)['reason_code'] == 'invalid_parameter'


def test_managed_unassigned_card_does_not_become_foreign_profile_work(board):
    tid = managed_task(board)
    with kbc.connect_closing(board=board) as conn:
        assert kb.assign_task(conn, tid, None)
    assert call(board, 'task', tid)['reason_code'] == 'profile_mismatch'


def claimed_task(board):
    tid = make_task(board, assignee='default')
    with kbc.connect_closing(board=board) as conn:
        assert kb.claim_task(conn, tid, claimer='fixture')
        task = kb.get_task(conn, tid)
        assert task is not None and task.current_run_id is not None
        return task


@pytest.mark.parametrize('operation', ['archive_task', 'reclaim_task'])
@pytest.mark.parametrize('mismatch', ['run', 'assignee'])
def test_native_stale_fences_have_no_effects(board, monkeypatch, operation, mismatch):
    task = claimed_task(board)
    assert task.current_run_id is not None
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', lambda *a, **kw: pytest.fail('stale signal'))
    monkeypatch.setattr(kb, '_cleanup_workspace', lambda *a, **kw: pytest.fail('stale cleanup'))
    with kbc.connect_closing(board=board) as conn:
        events = kb.list_events(conn, task.id)
        runs = kb.list_runs(conn, task.id)
        assert not getattr(kb, operation)(
            conn, task.id,
            expected_run_id=task.current_run_id + (mismatch == 'run'),
            expected_assignee='foreign' if mismatch == 'assignee' else task.assignee)
        assert kb.get_task(conn, task.id) == task
        assert kb.list_events(conn, task.id) == events
        assert kb.list_runs(conn, task.id) == runs


def test_archive_fenced_winner_only_terminates_snapshotted_worker(board, monkeypatch):
    task = claimed_task(board)
    with kbc.connect_closing(board=board) as conn, kb.write_txn(conn):
        conn.execute('UPDATE tasks SET worker_pid=424242, worker_started_at=123 WHERE id=?', (task.id,))
    terminated = []
    def terminate(pid, lock, **kwargs):
        terminated.append((pid, lock, kwargs['started_at']))
        return {'terminated': True}
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', terminate)
    monkeypatch.setattr(kb, '_cleanup_workspace', lambda *a, **kw: None)
    def archive(_):
        with kbc.connect_closing(board=board) as conn:
            return kb.archive_task(conn, task.id, expected_run_id=task.current_run_id,
                                   expected_assignee=task.assignee)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(archive, range(2)))
    assert sorted(results) == [False, True]
    assert terminated == [(424242, task.claim_lock, 123)]
    with kbc.connect_closing(board=board) as conn:
        current = kb.get_task(conn, task.id)
        assert current is not None
        assert (current.status, current.current_run_id, current.claim_lock, current.worker_pid) == ('archived', None, None, None)
        assert len([e for e in kb.list_events(conn, task.id) if e.kind == 'archived']) == 1
        assert kb.list_runs(conn, task.id)[0].outcome == 'reclaimed'


def test_reclaim_fenced_no_registered_worker_is_claim_release_not_stop(board, monkeypatch):
    task = claimed_task(board)
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', lambda *a, **kw: pytest.fail('must not signal'))
    with kbc.connect_closing(board=board) as conn:
        assert kb.reclaim_task(conn, task.id, expected_run_id=task.current_run_id,
                               expected_assignee=task.assignee)
        after = kb.get_task(conn, task.id)
        assert after is not None
        assert (after.current_run_id, after.claim_lock, after.worker_pid) == (None, None, None)
        assert after.status == 'ready'
        assert kb.list_runs(conn, task.id)[0].outcome == 'reclaimed'
        assert not kb.reclaim_task(conn, task.id, expected_run_id=task.current_run_id)
    # Not exposed as a safe stop/requeue: registration may still be in flight.
    assert call(board, 'reclaim', task.id, expected_run_id=task.current_run_id)['blocking_reason'] == 'native_signal_run_fence_required'


def test_fenced_reclaim_refuses_registered_pid_and_composite_before_effects(board, monkeypatch):
    task = claimed_task(board)
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', lambda *a, **kw: pytest.fail('unsafe signal'))
    with kbc.connect_closing(board=board) as conn:
        with kb.write_txn(conn):
            conn.execute('UPDATE tasks SET worker_pid=424242 WHERE id=?', (task.id,))
        before = kb.get_task(conn, task.id)
        events = kb.list_events(conn, task.id)
        with pytest.raises(RuntimeError, match='native_signal_run_fence_required'):
            kb.reclaim_task(conn, task.id, expected_run_id=task.current_run_id)
        with pytest.raises(RuntimeError, match='native_signal_run_fence_required'):
            kb.reassign_task(conn, task.id, 'other', reclaim_first=True,
                             expected_run_id=task.current_run_id, expected_assignee='default')
        assert kb.get_task(conn, task.id) == before
        assert kb.list_events(conn, task.id) == events


@pytest.mark.parametrize('race', ['assignee', 'run'])
def test_facade_reassign_rechecks_native_snapshot_after_race(board, monkeypatch, race):
    tid = make_task(board)
    assign = kb.assign_task
    def raced_assign(conn, task_id, profile, **fences):
        assert fences == {'expected_run_id': None, 'expected_assignee': None}
        with kbc.connect_closing(board=board) as other:
            if race == 'assignee':
                assert assign(other, task_id, 'foreign')
            else:
                assert kb.claim_task(other, task_id, claimer='other')
        return assign(conn, task_id, profile, **fences)
    monkeypatch.setattr(kb, 'assign_task', raced_assign)
    result = call(board, 'reassign', tid, params={'assignee': 'default'})
    assert result['status'] == 'blocked'
    with kbc.connect_closing(board=board) as conn:
        after = kb.get_task(conn, tid)
        assert after is not None
        assert after.assignee == ('foreign' if race == 'assignee' else None)
        assert (after.status == 'running') == (race == 'run')
        assert not any(e.kind == 'assigned' and e.payload.get('assignee') == 'default'
                       for e in kb.list_events(conn, tid))


def test_reassign_cas_two_writers_single_winner_and_legacy_behavior(board):
    tid = make_task(board)
    def assign(profile):
        with kbc.connect_closing(board=board) as conn:
            return kb.reassign_task(conn, tid, profile, expected_assignee=None, expected_run_id=None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(assign, ['first', 'second']))
    assert sorted(results) == [False, True]
    with kbc.connect_closing(board=board) as conn:
        assert len([e for e in kb.list_events(conn, tid) if e.kind == 'assigned']) == 1
        assert kb.assign_task(conn, tid, 'legacy')
        assert kb.get_task(conn, tid).assignee == 'legacy'


@pytest.mark.parametrize('operation', ['archive_task', 'reclaim_task', 'assign_task', 'reassign_task'])
@pytest.mark.parametrize('value', [True, '1', 0, -1, 1.5])
def test_native_fences_reject_malformed_run_ids(board, operation, value):
    tid = make_task(board)
    with kbc.connect_closing(board=board) as conn:
        before = kb.get_task(conn, tid)
        args = (conn, tid, 'default') if 'assign' in operation else (conn, tid)
        with pytest.raises(ValueError, match='expected_run_id'):
            getattr(kb, operation)(*args, expected_run_id=value)
        assert kb.get_task(conn, tid) == before


def test_blocked_alternatives_reference_real_operator_functions_not_permission(board):
    import ast
    source = Path(kb.__file__).parents[1] / 'plugins/kanban/dashboard/plugin_api.py'
    names = {node.name for node in ast.parse(source.read_text()).body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for row in actions.action_parity_manifest():
        if row['status'] != 'blocked':
            continue
        alternative = row['native_alternative']
        assert row['adapter'] is None
        assert alternative['facade_executable'] is False
        assert alternative['authority_required']
        assert alternative['managed_policy_still_applies'] is True
        assert alternative['entry_points'] or row['action'] == 'budget'
        for entry in alternative['entry_points']:
            assert entry.rsplit('.', 1)[-1] in names
        assert call(board, row['action'])['native_alternative'] == alternative


def test_reclaim_cas_two_writers_single_run_closed(board, monkeypatch):
    task = claimed_task(board)
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', lambda *a, **kw: pytest.fail('no signaling'))
    def reclaim(_):
        with kbc.connect_closing(board=board) as conn:
            return kb.reclaim_task(conn, task.id, expected_run_id=task.current_run_id,
                                   expected_assignee=task.assignee)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reclaim, range(2))) == [False, True]
    with kbc.connect_closing(board=board) as conn:
        assert len([e for e in kb.list_events(conn, task.id) if e.kind == 'reclaimed']) == 1
        assert len(kb.list_runs(conn, task.id)) == 1


@pytest.mark.parametrize('operation', ['archive_task', 'reclaim_task', 'assign_task', 'reassign_task'])
def test_explicit_null_run_fence_refuses_new_claim(board, monkeypatch, operation):
    task = claimed_task(board)
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', lambda *a, **kw: pytest.fail('no signaling'))
    with kbc.connect_closing(board=board) as conn:
        before = kb.list_events(conn, task.id)
        args = (conn, task.id, 'default') if 'assign' in operation else (conn, task.id)
        assert not getattr(kb, operation)(*args, expected_run_id=None, expected_assignee='default')
        assert kb.get_task(conn, task.id) == task
        assert kb.list_events(conn, task.id) == before


@pytest.mark.parametrize('operation', ['archive_task', 'reclaim_task', 'assign_task', 'reassign_task'])
def test_native_fences_reject_malformed_assignee(board, operation):
    tid = make_task(board)
    with kbc.connect_closing(board=board) as conn:
        args = (conn, tid, 'default') if 'assign' in operation else (conn, tid)
        with pytest.raises(ValueError, match='expected_assignee'):
            getattr(kb, operation)(*args, expected_assignee=True)


def test_actual_remaining_gates_are_explicit_not_claimed_native_cas_gaps(board):
    rows = {r['action']: r for r in actions.action_parity_manifest()}
    assert rows['archive']['blocking_reason'] == 'destructive_authority_required'
    assert rows['archive']['native_alternative']['authority_required'] == 'destructive_authority_required'
    for action in ('reclaim', 'stop_replace', 'note_requeue'):
        assert rows[action]['status'] == 'blocked'
        assert rows[action]['blocking_reason'] == 'native_signal_run_fence_required'
