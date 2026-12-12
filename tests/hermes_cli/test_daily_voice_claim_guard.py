"""Isolated checks for Daily voice claim after a direct board status change."""
import hashlib
import json
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect


def test_dragged_unapproved_voice_card_cannot_open_worker_run(tmp_path, monkeypatch):
    with connect(tmp_path / 'board.db') as conn:
        hooks = []
        def record_hook(name, task, task_id, run_id, **kwargs):
            assert not conn.in_transaction
            hooks.append((name, task.status, kwargs.get('reason')))
        monkeypatch.setattr(kb, '_fire_task_hook', record_hook)
        task_id = kb.create_task(conn, title='fixture', body='fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'a' * 64, initial_status='blocked')
        # Simulate the dashboard's direct status move without a prior approval.
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (task_id,))
        assert kb.claim_task(conn, task_id, claimer='fixture') is None
        task = kb.get_task(conn, task_id)
        assert task.status == 'blocked'
        assert task.block_kind == 'needs_input'
        assert task.current_run_id is None
        assert any(e.kind == 'claim_rejected' for e in kb.list_events(conn, task_id))
        block = [e for e in kb.list_events(conn, task_id) if e.kind == 'blocked'][-1]
        from gateway.kanban_watchers_notifier import _WAKE_KINDS
        assert block.kind in _WAKE_KINDS
        assert block.payload['kind'] == 'needs_input'
        assert block.payload['recurrences'] == 1
        assert 'אישור' in block.payload['reason']
        assert len(hooks) == 1 and hooks[0][0:2] == ('kanban_task_blocked', 'blocked')


def test_unapproved_voice_card_remains_guarded_after_identity_drift(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        task_id = kb.create_task(conn, title='fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'a' * 64, initial_status='blocked')
        assert kb.has_daily_voice_guard_event(conn, task_id)
        assert not kb.has_daily_voice_approval_event(conn, task_id)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready', tenant=NULL, created_by='user', "
                         "idempotency_key=NULL WHERE id=?", (task_id,))
        assert kb.claim_task(conn, task_id, claimer='fixture') is None
        task = kb.get_task(conn, task_id)
        assert task.status == 'blocked'
        assert task.current_run_id is None
        assert not kb.unblock_task(conn, task_id)


def test_repeated_unapproved_claims_use_existing_loop_escalation(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        tid = kb.create_task(conn, title='fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'e' * 64, initial_status='blocked')
        for attempt in range(1, kb.BLOCK_RECURRENCE_LIMIT + 1):
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
            assert kb.claim_task(conn, tid, claimer='fixture') is None
        assert kb.get_task(conn, tid).status == 'triage'
        events = [e for e in kb.list_events(conn, tid) if e.kind == 'block_loop_detected']
        from gateway.kanban_watchers_notifier import _WAKE_KINDS
        assert events[-1].kind in _WAKE_KINDS
        assert events[-1].payload['recurrences'] == kb.BLOCK_RECURRENCE_LIMIT


def test_dangling_claim_is_not_killed_or_logged_on_every_tick(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        tid = kb.create_task(conn, title='fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'f' * 64, initial_status='blocked')
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready', claim_lock='fixture-lock' WHERE id=?", (tid,))
        for _ in range(3):
            assert kb.claim_task(conn, tid, claimer='fixture') is None
        task = kb.get_task(conn, tid)
        assert task.claim_lock == 'fixture-lock'
        rejections = [e for e in kb.list_events(conn, tid) if e.kind == 'claim_rejected']
        assert len(rejections) == 1


def test_claim_refusal_is_visible_to_existing_notifier_subscription(tmp_path):
    from hermes_cli import kanban_db_notify as notify
    from gateway import kanban_watchers_notifier as watcher
    with connect(tmp_path / 'board.db') as conn:
        tid = kb.create_task(conn, title='fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + '9' * 64, initial_status='blocked')
        notify.add_notify_sub(conn, task_id=tid, platform='telegram', chat_id='fixture-chat',
                              user_id='fixture-owner', chat_type='dm', notifier_profile='madhatter',
                              delivery_mode='wake')
        # Ignore the original blocked event by moving the subscription cursor.
        notify.claim_unseen_events_for_sub(conn, task_id=tid, platform='telegram', chat_id='fixture-chat',
                                           thread_id='', kinds=watcher.TERMINAL_KINDS)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer='fixture') is None
        _, events = notify.unseen_events_for_sub(conn, task_id=tid, platform='telegram', chat_id='fixture-chat',
                                                 thread_id='', kinds=watcher.TERMINAL_KINDS)
        assert [event.kind for event in events] == ['blocked']
        assert 'אישור' in events[0].payload['reason']


def test_normal_card_claim_is_unaffected(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        task_id = kb.create_task(conn, title='normal', assignee='madhatter')
        assert kb.claim_task(conn, task_id, claimer='fixture') is not None


def test_voice_completion_requires_current_approved_ledger(tmp_path, monkeypatch):
    from hermes_cli import daily_voice_contract, profiles
    (tmp_path / 'daily-desk').mkdir()
    monkeypatch.setattr(profiles, 'resolve_profile_env', lambda profile: str(tmp_path))
    with connect(tmp_path / 'board.db') as conn:
        tid = kb.create_task(conn, title='voice fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'a'*64, initial_status='blocked')
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='running', current_run_id=1, claim_lock='fixture' WHERE id=?", (tid,))
        monkeypatch.setattr(daily_voice_contract, 'authorized_contract', lambda *args: None)
        monkeypatch.setattr(kb, '_validate_daily_voice_artifacts',
            lambda *args: (_ for _ in ()).throw(AssertionError('unapproved path reached artifact validation')))
        with pytest.raises(kb.ArtifactPreservationError, match='approval missing or changed'):
            kb.complete_task(conn, tid, summary='fixture report', metadata={'artifacts':['fixture']}, expected_run_id=1)
        assert kb.get_task(conn, tid).status == 'running'
        with pytest.raises(kb.ArtifactPreservationError, match='approval missing or changed'):
            kb.complete_task(conn, tid, summary='fixture report', metadata={'artifacts':['fixture']}, force=True)
        monkeypatch.setattr(daily_voice_contract, 'authorized_contract', lambda *args: {'scope':'kanban_comment_v1'})
        with pytest.raises(kb.OperationEvidenceError, match='typed comment completion not enabled'):
            kb.complete_task(conn, tid, summary='fixture report', metadata={'artifacts':['fixture']}, expected_run_id=1)
        assert kb.get_task(conn, tid).status == 'running'


def test_revocation_before_completion_lock_blocks_terminal_transition(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event
    from hermes_cli import daily_voice_contract as contract, profiles
    from hermes_cli.kanban_db_connect import connect_closing
    root = tmp_path/'profile'
    (root/'daily-desk').mkdir(parents=True)
    ledger = root/'daily-desk'/'voice-requests.json'
    path = tmp_path/'board.db'
    monkeypatch.setattr(profiles, 'resolve_profile_env', lambda profile: str(root))
    request, plan, key = 'Investigate fixture', ['Read existing evidence'], 'f'*64
    title, body = contract.card_content(request, plan)
    scope = {'request':request, 'scope':'internal_readonly_draft', 'plan':plan}
    with connect_closing(path) as conn:
        tid = kb.create_task(conn, title=title, body=body, assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + key, initial_status='blocked',
            workspace_kind='scratch', skills=['daily-voice-guard:daily-desk'],
            max_runtime_seconds=1800, max_retries=1, completion_contract='local-only')
        assert kb.unblock_task(conn, tid, expected_content_sha256=contract._digest({'title':title,'body':body}))
        item = {**scope, 'status':'approved', 'approved_at':'2026-11-07T12:00:00+02:00',
                'created_at':'2026-11-07T11:00:00+02:00', 'expires_at':'2026-11-08T11:00:00+02:00',
                'task_ids':[tid], 'scope_hash':contract._digest(scope)}
        ledger.write_text(json.dumps({'items':{key:item}}))
        claimed = kb.claim_task(conn, tid, claimer='fixture')
        assert claimed is not None
    monkeypatch.setattr(kb, '_validate_daily_voice_artifacts', lambda *args: None)
    actual_lock = contract.voice_ledger_lock
    trying = Event()
    @contextmanager
    def observed_lock(home):
        trying.set()
        with actual_lock(home):
            yield
    monkeypatch.setattr(contract, 'voice_ledger_lock', observed_lock)

    def complete():
        with connect_closing(path) as conn:
            try:
                kb.complete_task(conn, tid, summary='fixture report', expected_run_id=claimed.current_run_id)
            except kb.ArtifactPreservationError as exc:
                return str(exc)
        return 'unexpected success'

    with ThreadPoolExecutor(max_workers=1) as pool:
        with actual_lock(root):
            future = pool.submit(complete)
            assert trying.wait(5)
            item['approval_revoked'] = True
            ledger.write_text(json.dumps({'items':{key:item}}))
        assert 'approval missing or changed' in future.result(timeout=5)
    with connect_closing(path) as conn:
        assert kb.get_task(conn, tid).status == 'running'


def test_voice_ledger_lock_contention_is_bounded(tmp_path):
    from hermes_cli.daily_voice_contract import voice_ledger_lock
    (tmp_path/'daily-desk').mkdir()
    with voice_ledger_lock(tmp_path):
        with pytest.raises(TimeoutError, match='lock unavailable'):
            with voice_ledger_lock(tmp_path, timeout=0.05):
                pass


def test_ordinary_completion_does_not_acquire_voice_ledger_lock(tmp_path, monkeypatch):
    from hermes_cli import daily_voice_contract
    monkeypatch.setattr(daily_voice_contract, 'voice_ledger_lock',
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('unrelated lock')))
    monkeypatch.setattr(kb, '_fire_task_hook', lambda *args, **kwargs: None)
    with connect(tmp_path/'board.db') as conn:
        tid = kb.create_task(conn, title='normal fixture', assignee='madhatter')
        assert kb.complete_task(conn, tid, summary='fixture result')
        assert kb.get_task(conn, tid).status == 'done'


def test_unapproved_voice_review_cannot_open_worker_run(tmp_path, monkeypatch):
    with connect(tmp_path / 'board.db') as conn:
        hooks = []
        def record_lifecycle(name, task_id, **fields):
            assert not conn.in_transaction
            hooks.append((name, fields))
        monkeypatch.setattr(kb, '_fire_kanban_lifecycle_hook', record_lifecycle)
        task_id = kb.create_task(conn, title='fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'c' * 64, initial_status='blocked')
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='review' WHERE id=?", (task_id,))
        assert kb.claim_review_task(conn, task_id, claimer='fixture', board='owned') is None
        task = kb.get_task(conn, task_id)
        assert task.status == 'blocked'
        assert task.current_run_id is None
        assert len(hooks) == 1
        assert hooks[0][0] == 'kanban_task_blocked'
        assert hooks[0][1]['board'] == 'owned'


def test_approved_voice_card_can_be_claimed_when_both_checks_pass(tmp_path, monkeypatch):
    from hermes_cli import daily_voice_contract, profiles
    monkeypatch.setattr(kb, 'daily_voice_scope_is_approved', lambda *args, **kwargs: True)
    monkeypatch.setattr(daily_voice_contract, 'authorized_scope', lambda *args: 'internal_readonly_draft')
    monkeypatch.setattr(profiles, 'resolve_profile_env', lambda profile: str(tmp_path / profile))
    with connect(tmp_path / 'board.db') as conn:
        task_id = kb.create_task(conn, title='fixture', assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'b' * 64)
        assert kb.claim_task(conn, task_id, claimer='fixture') is not None


def test_real_ledger_approval_and_revocation_on_named_board(tmp_path, monkeypatch):
    from hermes_cli.daily_voice_contract import card_content
    root = tmp_path / 'hermes'
    profile = root / 'profiles' / 'madhatter'
    profile.mkdir(parents=True)
    (profile / 'config.yaml').write_text('{}')
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(root))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    kb.create_board('owned')
    request, plan, key = 'Investigate fixture', ['Read existing evidence'], 'd' * 64
    title, body = card_content(request, plan)
    digest = lambda obj: hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    scope = {'request':request, 'scope':'internal_readonly_draft', 'plan':plan}
    with connect(board='owned') as conn:
        tid = kb.create_task(conn, title=title, body=body, assignee='madhatter', initial_status='blocked',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + key, workspace_kind='scratch',
            skills=['daily-voice-guard:daily-desk'], max_runtime_seconds=1800, max_retries=1,
            completion_contract='local-only')
        assert kb.unblock_task(conn, tid, expected_content_sha256=digest({'title':title, 'body':body}))
        ledger = profile / 'daily-desk' / 'voice-requests.json'
        ledger.parent.mkdir()
        row = {**scope, 'status':'approved', 'approved_at':'2026-11-07T12:00:00+02:00',
               'created_at':'2026-11-07T11:00:00+02:00', 'expires_at':'2026-11-08T11:00:00+02:00',
               'task_ids':[tid], 'scope_hash':digest(scope)}
        ledger.write_text(json.dumps({'items':{key:row}}))
        assert kb.claim_task(conn, tid, claimer='fixture', board='owned') is not None
        assert kb.reclaim_task(conn, tid, reason='fixture')
        # After allocation, a named-board scratch path must not be accepted as
        # belonging to a different board.
        with kb.write_txn(conn):
            conn.execute('UPDATE tasks SET workspace_path=? WHERE id=?',
                         (str(kb.workspaces_root(board='owned') / tid), tid))
        assert kb.claim_task(conn, tid, claimer='fixture', board='default') is None
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer='fixture', board='owned') is not None
        assert kb.reclaim_task(conn, tid, reason='fixture')
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        assert kb.claim_review_task(conn, tid, claimer='fixture', board='owned') is not None
        assert kb.reclaim_task(conn, tid, reason='fixture')
        row['approval_revoked'] = True
        ledger.write_text(json.dumps({'items':{key:row}}))
        assert kb.claim_review_task(conn, tid, claimer='fixture', board='owned') is None
        assert kb.get_task(conn, tid).status == 'triage'
