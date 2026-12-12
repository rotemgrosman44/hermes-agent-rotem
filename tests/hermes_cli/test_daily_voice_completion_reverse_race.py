"""The completion/voice-revocation lock has a single observable order."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from hermes_cli import daily_voice_contract as contract
from hermes_cli import kanban_db as kb
from hermes_cli import profiles
from hermes_cli.kanban_db_connect import connect_closing


def test_completion_commits_before_waiting_revocation(tmp_path, monkeypatch):
    profile = tmp_path / 'profile'
    (profile / 'daily-desk').mkdir(parents=True)
    ledger = profile / 'daily-desk' / 'voice-requests.json'
    db = tmp_path / 'board.db'
    monkeypatch.setattr(profiles, 'resolve_profile_env', lambda name: str(profile))
    request, plan, key = 'Investigate fixture', ['Read existing evidence'], 'f' * 64
    title, body = contract.card_content(request, plan)
    scope = {'request': request, 'scope': 'internal_readonly_draft', 'plan': plan}
    with connect_closing(db) as conn:
        tid = kb.create_task(conn, title=title, body=body, assignee='madhatter',
            tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
            idempotency_key='daily-desk:approved-voice:' + key, initial_status='blocked',
            workspace_kind='scratch', skills=['daily-voice-guard:daily-desk'],
            max_runtime_seconds=1800, max_retries=1, completion_contract='local-only')
        assert kb.unblock_task(conn, tid, expected_content_sha256=contract._digest({'title': title, 'body': body}))
        item = {**scope, 'status': 'approved', 'approved_at': '2026-11-07T12:00:00+02:00',
                'created_at': '2026-11-07T11:00:00+02:00', 'expires_at': '2026-11-08T11:00:00+02:00',
                'task_ids': [tid], 'scope_hash': contract._digest(scope)}
        ledger.write_text(json.dumps({'items': {key: item}}))
        claimed = kb.claim_task(conn, tid, claimer='fixture')
        assert claimed is not None

    completion_inside = Event()
    allow_completion = Event()
    revocation_attempted = Event()
    revocation_acquired = Event()

    def hold_completion(*args):
        completion_inside.set()
        assert allow_completion.wait(5), 'completion barrier timed out'

    monkeypatch.setattr(kb, '_validate_daily_voice_artifacts', hold_completion)

    def complete():
        with connect_closing(db) as conn:
            return kb.complete_task(conn, tid, summary='fixture report',
                expected_run_id=claimed.current_run_id, fire_lifecycle_hook=False)

    def revoke():
        revocation_attempted.set()
        with contract.voice_ledger_lock(profile, timeout=5):
            revocation_acquired.set()
            with connect_closing(db) as conn:
                status_when_acquired = kb.get_task(conn, tid).status
            current = json.loads(ledger.read_text())
            current['items'][key]['approval_revoked'] = True
            ledger.write_text(json.dumps(current))
            return status_when_acquired

    with ThreadPoolExecutor(max_workers=2) as pool:
        completion = pool.submit(complete)
        try:
            assert completion_inside.wait(5)
            revocation = pool.submit(revoke)
            assert revocation_attempted.wait(5)
            assert not revocation_acquired.wait(0.15), 'revocation entered while completion held lock'
        finally:
            allow_completion.set()
        assert completion.result(timeout=5) is True
        assert revocation.result(timeout=5) == 'done'
    assert json.loads(ledger.read_text())['items'][key]['approval_revoked'] is True
    with connect_closing(db) as conn:
        assert kb.get_task(conn, tid).status == 'done'
