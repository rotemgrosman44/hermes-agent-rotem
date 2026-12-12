"""Task claims, not caller-supplied launch policy, authorize Kanban execution."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def test_voice_scope_accepts_only_dispatcher_scratch_workspace(tmp_path, monkeypatch):
    from contextlib import closing
    import hashlib
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw
    from hermes_cli.kanban_db_connect import connect
    # This test isolates workspace validation; pre-claim ledger validation has
    # separate real-ledger coverage in test_daily_voice_claim_guard.py.
    monkeypatch.setattr(kb, '_daily_voice_claim_gate', lambda *args: True)
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    kb.create_board('owned')
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title='Approved', body='Scope', assignee='madhatter',
            initial_status='blocked', tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:scratch', workspace_kind='scratch',
            skills=['daily-voice-guard:daily-desk'], max_runtime_seconds=1800, max_retries=1,
            completion_contract='local-only')
        digest = hashlib.sha256(json.dumps({'title':'Approved', 'body':'Scope'},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        assert kb.unblock_task(conn, tid, expected_content_sha256=digest)
        task = kb.claim_task(conn, tid)
        path = kbw.resolve_workspace(task, board='owned')
        kbw.set_workspace_path(conn, tid, str(path))
        assert kb.daily_voice_scope_is_approved(conn, kb.get_task(conn, tid), board='owned')
        kbw.set_workspace_path(conn, tid, str(tmp_path / 'wrong-workspace'))
        assert not kb.daily_voice_scope_is_approved(conn, kb.get_task(conn, tid), board='owned')


def test_operation_approval_uses_existing_profile_tools_without_draft_override(tmp_path, monkeypatch):
    from contextlib import closing
    import hashlib
    import sys
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.daily_voice_contract import card_content
    from hermes_cli import daily_voice_contract as voice_contract
    from gateway.session_contract import SessionActor
    from gateway.session_kanban import build_kanban_policy
    monkeypatch.setattr(kb, '_daily_voice_claim_gate', lambda *args: True)
    monkeypatch.setattr(voice_contract, 'OPERATION_WORKER_ENABLED', True)
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name:str(tmp_path))
    monkeypatch.setitem(sys.modules, 'gateway.run', SimpleNamespace(_resolve_gateway_model=lambda config:'loop-model'))
    kb.create_board('owned')
    request, plan, key = 'Update fixture', ['Draft-only legacy plan'], 'b' * 64
    proposal = {'actions':['Update draft'], 'targets':['Draft A'],
                'exclusions':['No publication'], 'evidence':['Show diff']}
    title, body = card_content(request, plan, scope='proposed_operation_v1', proposal=proposal)
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title=title, body=body, assignee='madhatter', initial_status='blocked',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + key, workspace_kind='scratch',
            skills=['daily-voice-guard:daily-desk'], max_runtime_seconds=1800, max_retries=1,
            completion_contract='local-only')
        digest = hashlib.sha256(json.dumps({'title':title,'body':body},ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        assert kb.unblock_task(conn, tid, expected_content_sha256=digest)
        task = kb.claim_task(conn, tid)
        kbw.set_workspace_path(conn, tid, str(kbw.resolve_workspace(task, board='owned')))
    scope = {'request':request,'scope':'proposed_operation_v1','proposal':proposal,'revision':1}
    ledger = tmp_path/'daily-desk/voice-requests.json';ledger.parent.mkdir()
    # Capture-only operation proposals deliberately contain no legacy draft plan.
    ledger.write_text(json.dumps({'items':{key:{'request':request,'scope':scope['scope'],
        'proposal':proposal,'proposal_revision':1,'status':'approved','approval_source':'voice',
        'created_at':'2026-11-07T11:00:00+02:00','approved_at':'2026-11-07T12:00:00+02:00',
        'expires_at':'2026-11-08T11:00:00+02:00','task_ids':[tid],
        'scope_hash':hashlib.sha256(json.dumps(scope,ensure_ascii=False,sort_keys=True).encode()).hexdigest()}}}))
    original_ledger = json.loads(ledger.read_text())
    assert voice_contract.authorized_contract(tmp_path, task)['scope'] == 'proposed_operation_v1'
    monkeypatch.setattr(voice_contract, 'OPERATION_WORKER_ENABLED', False)
    assert voice_contract.authorized_contract(tmp_path, task) is None
    monkeypatch.setattr(voice_contract, 'OPERATION_WORKER_ENABLED', True)
    for key_to_corrupt, replacement in [('proposal_revision', 0), ('approval_source', 'unknown'),
                                         ('task_ids', ['wrong']), ('proposal', {'actions': []})]:
        corrupt = json.loads(json.dumps(original_ledger))
        corrupt['items'][key][key_to_corrupt] = replacement
        ledger.write_text(json.dumps(corrupt))
        assert voice_contract.authorized_contract(tmp_path, task) is None
    for invalid_plan in [None, 'not a list', [3]]:
        corrupt = json.loads(json.dumps(original_ledger))
        entry = corrupt['items'][key]
        entry.update(scope='internal_readonly_draft', plan=invalid_plan)
        forged_scope = {'request':request, 'scope':'internal_readonly_draft', 'plan':invalid_plan}
        entry['scope_hash'] = hashlib.sha256(json.dumps(forged_scope,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        ledger.write_text(json.dumps(corrupt))
        assert voice_contract.authorized_contract(tmp_path, task) is None
    reordered = json.loads(json.dumps(original_ledger))
    reordered['items'][key].update(origin='owner_telegram_restatement', call_completion_generation=2,
        owner_restatement_after_completion_generation=1, owner_restatement_transcript_snapshot={'count':1})
    ledger.write_text(json.dumps(reordered))
    assert voice_contract.authorized_contract(tmp_path, task) is None
    reordered['items'][key]['owner_restatement_after_completion_generation'] = 2
    ledger.write_text(json.dumps(reordered))
    assert voice_contract.authorized_contract(tmp_path, task)['scope'] == 'proposed_operation_v1'
    ledger.write_text(json.dumps(original_ledger))
    actor = SessionActor('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    conn = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    policy, _ = build_kanban_policy(conn, dict(board='owned',task_id=tid,run_id=task.current_run_id,
                                               claim_lock=task.claim_lock),
                                    {'model':{'default':'loop-model','provider':'custom'},
                                     'platform_toolsets':{'cli':['terminal']}})
    context = json.loads(policy.kanban_json)['context']
    assert 'Draft A' in context
    assert 'Use daily_voice_read_evidence' not in context
    assert 'terminal' in policy.toolsets
    # Operation completion must not demand a fabricated draft artifact, but
    # a missing approval ledger must not obtain that exemption.
    saved = ledger.read_text()
    ledger.unlink()
    with closing(connect(board='owned')) as native:
        with pytest.raises(kb.ArtifactPreservationError):
            kb.complete_task(native, tid, summary='fixture outcome', expected_run_id=task.current_run_id)
        assert kb.get_task(native, tid).status == 'running'
        ledger.write_text(saved)
        for key, value in {'HERMES_KANBAN_BOARD':'owned','HERMES_TENANT':'madhatter-daily-desk',
                           'HERMES_KANBAN_TASK':tid,'HERMES_KANBAN_CLAIM_LOCK':task.claim_lock}.items():
            monkeypatch.setenv(key, value)
        with pytest.raises(kb.OperationEvidenceError):
            kb.complete_task(native, tid, summary='fixture outcome', expected_run_id=task.current_run_id)
        assert kb.get_task(native, tid).status == 'running'
        evidence = {'operation_result':{'outcome':'Fixture update completed',
                                        'evidence':[{'requirement':'Show diff',
                                                     'observation':'A local diff was recorded'}],
                                        'uncertainties':['Independent verification pending'],
                                        'consequential_effects_unverified':False}}
        uncertain = json.loads(json.dumps(evidence))
        uncertain['operation_result']['consequential_effects_unverified'] = True
        with pytest.raises(kb.OperationEvidenceError):
            kb.complete_task(native, tid, summary='fixture outcome', metadata=uncertain,
                             expected_run_id=task.current_run_id)
        mismatch = json.loads(json.dumps(evidence))
        mismatch['operation_result']['evidence'][0]['requirement'] = 'Different criterion'
        with pytest.raises(kb.OperationEvidenceError):
            kb.complete_task(native, tid, summary='fixture outcome', metadata=mismatch,
                             expected_run_id=task.current_run_id)
        from hermes_cli import kanban_db_notify as notify
        notify.add_notify_sub(native, task_id=tid, platform='telegram', chat_id='fixture-chat',
                              user_id='fixture-owner', chat_type='dm', notifier_profile='madhatter',
                              delivery_mode='wake')
        monkeypatch.setattr(kb, '_fire_task_hook', lambda *args, **kwargs:None)
        assert kb.complete_task(native, tid, summary='fixture outcome', metadata=evidence,
                                expected_run_id=task.current_run_id)
        assert kb.get_task(native, tid).status == 'done'
        from gateway import kanban_watchers_notifier as notifier
        _, events = notify.unseen_events_for_sub(native, task_id=tid, platform='telegram',
                                                chat_id='fixture-chat', kinds=notifier.TERMINAL_KINDS)
        completion = [e for e in events if e.kind == 'completed']
        wake = notifier._KanbanNotification(None, {'sub':notify.list_notify_subs(native, tid)[0],
            'task':kb.get_task(native, tid), 'events':completion}, platform_cls=None, sub_fail_counts={})
        wake.build_wake_text()
        assert 'approved operation' in wake.synth
        assert 'do not imply' in wake.synth
        assert 'completed task draft' not in wake.synth


def test_voice_approval_scope_is_checked_when_owner_builds_policy(tmp_path, monkeypatch):
    from contextlib import closing
    import hashlib
    import sys
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import SessionActor
    from gateway.session_kanban import build_kanban_policy, bind_worker_context
    from persistence.core.errors import AuthorityRefusal
    from hermes_cli.daily_voice_contract import card_content
    import toolsets

    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path))
    monkeypatch.setitem(toolsets.TOOLSETS, 'daily_voice_research',
                        toolsets._ts('fixture', ['daily_voice_read_evidence']))
    monkeypatch.setitem(sys.modules, 'gateway.run', SimpleNamespace(_resolve_gateway_model=lambda config: 'loop-model'))
    kb.create_board('owned')
    request, plan, key = 'Investigate fixture', ['Read existing evidence'], 'a' * 64
    title, body = card_content(request, plan)
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title=title, body=body, assignee='madhatter',
            initial_status='blocked', tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + key, workspace_kind='scratch',
            skills=['daily-voice-guard:daily-desk'], max_runtime_seconds=1800, max_retries=1,
            completion_contract='local-only')
        digest = hashlib.sha256(json.dumps({'title':title, 'body':body},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        assert kb.unblock_task(conn, tid, expected_content_sha256=digest)
        scope = {'request': request, 'scope': 'internal_readonly_draft', 'plan': plan}
        ledger = tmp_path / 'daily-desk' / 'voice-requests.json'
        ledger.parent.mkdir()
        ledger.write_text(json.dumps({'items':{key:{**scope, 'status':'approved', 'approved_at':'2026-11-07T12:00:00+02:00',
            'created_at':'2026-11-07T11:00:00+02:00', 'expires_at':'2026-11-08T11:00:00+02:00',
            'task_ids':[tid], 'scope_hash': hashlib.sha256(json.dumps(scope, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}}}))
        task = kb.claim_task(conn, tid, board='owned')
        assert task is not None
        kbw.set_workspace_path(conn, tid, str(kbw.resolve_workspace(task, board='owned')))
    actor = SessionActor('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    params = dict(board='owned', task_id=tid, run_id=task.current_run_id, claim_lock=task.claim_lock)
    config = {'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': ['terminal']}}
    policy, _ = build_kanban_policy(connection, params, config)
    context = json.loads(policy.kanban_json)
    assert context['context'].startswith(title + '\n\n' + body)
    assert 'kanban_complete' in context['context']
    saved_ledger = ledger.read_text()
    restore_frame = {'policy': {'source':'kanban', 'kanban_json':policy.kanban_json}}
    wrong_context = dict(context, tenant=None)
    with pytest.raises(AuthorityRefusal, match='kanban_voice_restore_scope_invalid'):
        bind_worker_context({'policy': {'source':'kanban', 'kanban_json':json.dumps(wrong_context)}})
    from unittest.mock import patch
    import os
    monkeypatch.setattr('gateway.session_kanban._watch_submitter', lambda *args: None)
    with patch.dict(os.environ, {}, clear=False):
        monkeypatch.setattr(os, 'chdir', lambda path: None)
        bind_worker_context(restore_frame)
        assert os.environ['HERMES_TENANT'] == 'madhatter-daily-desk'
        assert os.environ['HERMES_KANBAN_TASK'] == tid
    ledger.unlink()
    with pytest.raises(AuthorityRefusal, match='kanban_owner_approval_missing'):
        build_kanban_policy(connection, params, config)
    with pytest.raises(AuthorityRefusal, match='kanban_voice_restore_scope_invalid'):
        bind_worker_context(restore_frame)
    ledger.write_text(saved_ledger)
    revoked = json.loads(saved_ledger)
    revoked['items'][key]['approval_revoked'] = True
    ledger.write_text(json.dumps(revoked))
    with pytest.raises(AuthorityRefusal, match='kanban_owner_approval_missing'):
        build_kanban_policy(connection, params, config)
    ledger.write_text(saved_ledger)
    altered = json.loads(saved_ledger)
    altered['items'][key]['plan'] = ['Different plan']
    ledger.write_text(json.dumps(altered))
    with pytest.raises(AuthorityRefusal, match='kanban_owner_approval_missing'):
        build_kanban_policy(connection, params, config)
    ledger.write_text(saved_ledger)
    altered = json.loads(saved_ledger)
    altered['items'][key]['approved_at'] = '2026-11-09T12:00:00+02:00'
    ledger.write_text(json.dumps(altered))
    with pytest.raises(AuthorityRefusal, match='kanban_owner_approval_missing'):
        build_kanban_policy(connection, params, config)
    ledger.write_text(saved_ledger)
    with closing(connect(board='owned')) as conn:
        kb.add_comment(conn, tid, 'fixture', 'Unapproved extra instruction')
    policy_with_comment, _ = build_kanban_policy(connection, params, config)
    assert 'Unapproved extra instruction' not in json.loads(policy_with_comment.kanban_json)['context']
    with closing(connect(board='owned')) as conn:
        assert kb.edit_task(conn, tid, body='Changed after claim')
    with pytest.raises(AuthorityRefusal, match='kanban_approved_scope_changed'):
        build_kanban_policy(connection, params, config)
    with closing(connect(board='owned')) as conn:
        conn.execute("UPDATE tasks SET created_by = ? WHERE id = ?", ('changed-owner', tid))
        conn.commit()
    with pytest.raises(AuthorityRefusal, match='kanban_voice_identity_changed'):
        build_kanban_policy(connection, params, config)
    with closing(connect(board='owned')) as conn:
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))
        conn.commit()
        assert not kb.unblock_task(conn, tid)
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (tid,))
        conn.execute("UPDATE tasks SET created_by = ? WHERE id = ?", ('madhatter-daily-desk', tid))
        conn.commit()
        assert kb.edit_task(conn, tid, body=body)
        assert kb.set_model_override(conn, tid, 'changed-model', 'custom')
    with pytest.raises(AuthorityRefusal, match='kanban_approved_scope_changed'):
        build_kanban_policy(connection, params, config)


def test_voice_infrastructure_spawn_failure_stops_after_three(tmp_path, monkeypatch):
    from contextlib import closing
    import hashlib
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as kd, kanban_db_notify as kn
    from hermes_cli.kanban_db_connect import connect
    monkeypatch.setattr(kb, '_daily_voice_claim_gate', lambda *args: True)
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    with closing(connect()) as conn:
        tid = kb.create_task(conn, title='fixture', body='scope', assignee='madhatter',
            initial_status='blocked', tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + 'a' * 64, workspace_kind='scratch',
            skills=['daily-voice-guard:daily-desk'], max_runtime_seconds=1800, max_retries=1,
            completion_contract='local-only')
        digest = hashlib.sha256(json.dumps({'title':'fixture', 'body':'scope'},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        kn.add_notify_sub(conn, task_id=tid, platform='telegram', chat_id='fixture-chat',
                          user_id='fixture-owner', chat_type='dm', notifier_profile='madhatter', delivery_mode='wake')
        assert kb.unblock_task(conn, tid, expected_content_sha256=digest)
        for attempt in range(1, 4):
            assert kb.claim_task(conn, tid)
            stopped = kd._record_task_failure(conn, tid, 'fixture infrastructure', outcome='spawn_failed',
                infrastructure=True, release_claim=True, end_run=True)
            assert stopped is (attempt == 3)
        assert kb.get_task(conn, tid).status == 'blocked'
        events = [event for event in kb.list_events(conn, tid) if event.kind == 'gave_up']
        assert events[-1].payload['infrastructure_attempts'] == 3
        assert events[-1].payload['sticky'] is True
        from gateway import kanban_watchers_notifier as notifier
        _, unseen = kn.unseen_events_for_sub(conn, task_id=tid, platform='telegram', chat_id='fixture-chat',
                                            kinds=notifier.TERMINAL_KINDS)
        assert [event.kind for event in unseen].count('gave_up') == 1
        assert 'gave_up' in notifier._WAKE_KINDS
        assert kn.list_notify_subs(conn, tid)[0]['delivery_mode'] == 'wake'
        monkeypatch.setattr(notifier, 't', lambda key, **kw: key + ':' + str(kw.get('count', '')))
        rendered, _, _ = notifier._fmt_gave_up(events[-1], SimpleNamespace(head='fixture', task_id=tid))
        assert 'failed_n_times:3' in rendered
        sub = kn.list_notify_subs(conn, tid)[0]
        wake = notifier._KanbanNotification(None, {'sub':sub, 'task':kb.get_task(conn, tid),
                                                    'events':[events[-1]]}, platform_cls=None, sub_fail_counts={})
        wake.build_wake_text()
        assert not wake.wake_diagnostic
        assert 'stopped after 3 infrastructure start failures' in wake.synth


def test_claim_freezes_task_policy_and_rejects_forgery(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import SessionActor
    from persistence.core.errors import AuthorityRefusal
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'pyproject.toml').write_text('[project]\nname = "task"\n')  # a code worktree
    from contextlib import closing
    kb.create_board('owned')  # explicit creation; connect() never creates a board (#43243)
    with closing(connect(board='owned')) as conn:
        task_id = kb.create_task(conn, title='Owned acceptance', body='Goal criteria', assignee='default',
            workspace_kind='dir', workspace_path=str(workspace), skills=['owned-skill'], goal_mode=True,
            goal_max_turns=3, model_override='loop-model', provider_override='custom')
        kb.recompute_ready(conn)
        task = kb.claim_task(conn, task_id)
    actor = SessionActor('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    params = dict(board='owned', task_id=task.id, run_id=task.current_run_id, claim_lock=task.claim_lock)
    from gateway.session_kanban import build_kanban_policy
    config = {'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': ['terminal', 'file']},
              'agent': {'coding_context': 'focus'}}  # the worktree must not collapse a worker into the coding posture
    policy, _secrets = build_kanban_policy(connection, params, config)
    context = json.loads(policy.kanban_json)
    assert policy.source == 'kanban' and policy.cwd == str(workspace)
    assert policy.model == task.model_override and policy.provider == task.provider_override
    assert {'kanban', 'terminal', 'file'} <= set(policy.toolsets)
    assert context['task_id'] == task.id and context['run_id'] == task.current_run_id
    assert context['board'] == 'owned' and context['claim_lock'] == task.claim_lock
    assert context['skills'] == ['owned-skill'] and context['goal_mode'] and context['goal_max_turns'] == 3
    assert context['accept_hooks'] is True and 'Goal criteria' in context['goal_text']
    for changed in ({'run_id': task.current_run_id + 1}, {'board': 'foreign'}, {'claim_lock': 'forged'}, {'cwd': '/tmp'}):
        with pytest.raises(AuthorityRefusal):
            build_kanban_policy(connection, params | changed, config)
    connection.native_owner = False
    with pytest.raises(AuthorityRefusal, match='permission_denied'):
        build_kanban_policy(connection, params, config)
    from gateway.session_policy import build_policy
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        build_policy({'source': 'kanban', 'cwd': str(workspace)}, config)


@pytest.mark.parametrize('mode', ['complete', 'timeout', 'rate_limit', 'billing', 'crash'])
def test_real_dispatcher_lifecycle(tmp_path, mode):
    import os
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[2]
    from tests.gateway.fixtures.local_recovery_probe import child_env
    env = child_env()
    env.update(HOME=str(tmp_path / 'home'), USERPROFILE=str(tmp_path / 'home'), HERMES_HOME=str(tmp_path / 'state'), PYTHONPATH=str(repo), KANBAN_PROBE_MODE=mode)
    result = subprocess.run([sys.executable, str(Path(__file__).parent / 'fixtures' / 'kanban_owner_probe.py')],
        env=env, cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=150, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((tmp_path / 'state' / 'receipt.json').read_text())
    print(json.dumps(receipt))
    if mode != 'complete':
        assert receipt['task_status'] == 'ready'
        return
    assert receipt['task_status'] == 'done' and receipt['source'] == 'kanban'
    assert receipt['tools'] and receipt['task_context'] and receipt['skill_context'] and receipt['hook_effect']
    assert receipt['admissions'] == 1 and receipt['retry_same_session']
    assert receipt['goal_continuation'] and receipt['stable_prefix']
    print(json.dumps(receipt))


def test_late_launcher_cannot_stamp_replacement_claim(tmp_path, monkeypatch):
    from contextlib import closing
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
    from hermes_cli.kanban_db_connect import connect
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    kb.create_board('owned')  # explicit creation; connect() never creates a board (#43243)
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title='Owned race', assignee='default')
        old = kb.claim_task(conn, tid)
        kb.block_task(conn, tid, reason='replace claim', expected_run_id=old.current_run_id)
        kb.unblock_task(conn, tid)
        new = kb.claim_task(conn, tid)
        dispatch._set_worker_pid(conn, tid, 424242, run_id=old.current_run_id, claim_lock=old.claim_lock)
        assert kb.get_task(conn, tid).worker_pid is None
        assert conn.execute('SELECT worker_pid FROM task_runs WHERE id=?', (new.current_run_id,)).fetchone()[0] is None


def test_claim_reclaimed_before_admission_marker_is_refused(tmp_path, monkeypatch):
    """A claim that stops being current between policy/session creation and the marker
    transaction is refused: no owner_admitted row, no resume, no submit."""
    import asyncio
    from contextlib import closing
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import SessionActor
    from persistence.core.errors import AuthorityRefusal
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    kb.create_board('owned')  # explicit creation; connect() never creates a board (#43243)
    with closing(connect(board='owned')) as conn:
        task_id = kb.create_task(conn, title='Owned race', assignee='default', workspace_kind='dir', workspace_path=str(workspace))
        kb.recompute_ready(conn)
        old = kb.claim_task(conn, task_id)
    config = {'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': ['terminal']}}
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda: config)
    calls = []
    def create_local_session(authority, actor, params, *, trusted_policy=None, trusted_secrets=None):
        # Another process reclaims the task while the owner session is being created.
        with closing(connect(board='owned')) as conn:
            kb.block_task(conn, task_id, reason='replace claim', expected_run_id=old.current_run_id)
            kb.unblock_task(conn, task_id)
            kb.claim_task(conn, task_id)
        return SimpleNamespace(session_id='owner-session', profile_id=str(tmp_path))
    monkeypatch.setattr('gateway.session_local.create_local_session', create_local_session)
    async def submit(actor, submission, **kwargs):
        calls.append(('submit', submission))
    async def resume(ref, params):
        calls.append(('resume', ref))
    authority = SimpleNamespace(profile_id=str(tmp_path), persistence=storage_handle(tmp_path), submit=submit)
    actor = SessionActor('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=authority, actor=actor, native_owner=True, resume=resume)
    params = dict(board='owned', task_id=task_id, run_id=old.current_run_id, claim_lock=old.claim_lock)
    from gateway.session_kanban import run_task
    with pytest.raises(AuthorityRefusal, match='stale_kanban_claim'):
        asyncio.run(run_task(connection, params))
    assert calls == []
    with closing(connect(board='owned')) as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='owner_admitted'", (task_id,)).fetchone()[0] == 0
