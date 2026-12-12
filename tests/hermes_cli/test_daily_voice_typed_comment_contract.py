"""Exact action contract tests; no tool registration or production writes."""
import json
from types import SimpleNamespace

import pytest

from hermes_cli import daily_voice_contract as contract


def fixture(tmp_path):
    key = 'a' * 64
    request = 'Record the exact fixture decision'
    proposal = {'kind':'kanban_comment', 'board':'default', 'target_task_id':'t_fixture', 'target_title':'fixture', 'body':'fixture only'}
    scope = {'request':request, 'scope':'kanban_comment_v1', 'proposal':proposal, 'revision':1}
    title, body = contract.card_content(request, None, scope='kanban_comment_v1', proposal=proposal)
    task = SimpleNamespace(id='t_worker', idempotency_key='daily-desk:approved-voice:' + key, title=title, body=body)
    item = {'request':request, 'scope':'kanban_comment_v1', 'proposal':proposal, 'proposal_revision':1,
            'approval_source':'telegram_text', 'status':'approved', 'task_ids':[task.id],
            'created_at':'2026-11-07T11:00:00+02:00', 'approved_at':'2026-11-07T12:00:00+02:00',
            'expires_at':'2026-11-08T11:00:00+02:00', 'scope_hash':contract._digest(scope)}
    ledger = tmp_path/'daily-desk'/'voice-requests.json'
    ledger.parent.mkdir()
    def write(): ledger.write_text(json.dumps({'items':{key:item}}))
    write()
    return task, item, write


def test_typed_scope_is_disabled_and_binds_exact_content(tmp_path, monkeypatch):
    task, item, write = fixture(tmp_path)
    assert contract.authorized_contract(tmp_path, task) is None
    monkeypatch.setattr(contract, 'TYPED_COMMENT_WORKER_ENABLED', True)
    assert contract.authorized_contract(tmp_path, task)['scope'] == 'kanban_comment_v1'
    item['proposal']['body'] = 'different'
    write()
    assert contract.authorized_contract(tmp_path, task) is None
    item['proposal']['body'] = 'fixture only'
    item['approval_revoked'] = True
    write()
    assert contract.authorized_contract(tmp_path, task) is None


@pytest.mark.parametrize('change', [
    {'board':'another'}, {'kind':'shell'}, {'target_task_id':'../outside'},
    {'body':'  trailing '}, {'body':'bad\x00value'}, {'extra':'scope expansion'},
    {'body':'visible\u202ehidden'}, {'body':'invisible\u200btext'}, {'body':'tab\ttext'},
])
def test_typed_scope_rejects_unsupported_or_ambiguous_fields(change):
    proposal = {'kind':'kanban_comment', 'board':'default', 'target_task_id':'t_fixture', 'target_title':'fixture', 'body':'fixture only'}
    proposal.update(change)
    assert not contract.valid_typed_comment(proposal)
    with pytest.raises(ValueError, match='invalid_typed_comment'):
        contract.card_content('request', None, scope='kanban_comment_v1', proposal=proposal)


def test_typed_scope_rejects_detectable_secret_without_echoing_it():
    token = 'sk-proj-' + 'AbCdEf1234567890GhIjKl'
    proposal = {'kind':'kanban_comment', 'board':'default', 'target_task_id':'t_fixture',
                'target_title':'fixture', 'body':'key=' + token}
    assert not contract.valid_typed_comment(proposal)
    with pytest.raises(ValueError) as exc:
        contract.card_content('request', None, scope='kanban_comment_v1', proposal=proposal)
    assert token not in str(exc.value)


def test_multilingual_multiline_text_and_redactor_failure(monkeypatch):
    from agent import redact
    proposal = {'kind':'kanban_comment', 'board':'default', 'target_task_id':'t_fixture',
                'target_title':'משימה', 'body':'שורה ראשונה\nSecond line'}
    assert contract.valid_typed_comment(proposal)
    _, body = contract.card_content('בקשה', None, scope='kanban_comment_v1', proposal=proposal)
    assert json.dumps(proposal, ensure_ascii=False, sort_keys=True) in body
    def fail(*args, **kwargs):
        raise RuntimeError('unavailable')
    monkeypatch.setattr(redact, 'redact_sensitive_text', fail)
    assert not contract.valid_typed_comment(proposal)
