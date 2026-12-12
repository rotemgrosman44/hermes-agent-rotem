"""Typed, profile-scoped adapters over native Kanban actions.

The manager tool is an orchestrator surface, never an approval authority.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from contextlib import closing
import hashlib
import json
import os
from typing import Any, Callable, Literal

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.profiles import current_profile_name

from hermes_cli import kanban_db as kb


_MANAGED_FEEDBACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {}
_MANAGED_ACTION_POLICIES: dict[str, Callable[..., dict[str, Any]]] = {}


def register_managed_action_policy(profile: str, handler: Callable[..., dict[str, Any]]) -> Callable[[], None]:
    """Trusted plugin policy: handler(*, board, task_id, action, params) -> envelope.

    Only status='allowed' permits an otherwise safe internal operation. This cannot
    unlock spend/config/destructive operations or bypass native run fences.
    """
    if not profile or not callable(handler):
        raise ValueError("profile and callable handler required")
    _MANAGED_ACTION_POLICIES[profile] = handler

    def dispose() -> None:
        if _MANAGED_ACTION_POLICIES.get(profile) is handler:
            _MANAGED_ACTION_POLICIES.pop(profile, None)
    return dispose


@dataclass(frozen=True)
class ActionRequest:
    action: str
    board: str
    task_id: str | None = None
    params: dict[str, Any] | None = None
    expected_run_id: int | None = None
    idempotency_key: str | None = None


# Inventory of semantic desktop controls. A route's existence is not approval.
# Existing tool capabilities retain their validators and worker ownership checks.
_EXISTING = {
    'create': 'kanban_create', 'link': 'kanban_link', 'complete': 'kanban_complete',
    'block': 'kanban_block', 'schedule': 'kanban_schedule', 'review': 'kanban_request_review',
    'request_changes': 'kanban_request_changes', 'attach': 'kanban_attach',
    'attach_url': 'kanban_attach_url', 'list': 'kanban_list',
}
_READS = {'task', 'events', 'comments', 'runs', 'attachments', 'log', 'stats', 'assignees'}
_INTERNAL = {'edit', 'priority', 'reassign', 'unlink', 'unblock', 'ready', 'specify',
             'comment', 'feedback', 'reopen'}
_GATED = {
    'status': 'transition_authority_required',
    'specify_aux': 'spend_authority_required',
    'archive': 'native_atomic_run_fence_required',
    'delete': 'destructive_authority_required',
    'remove_attachment': 'destructive_authority_required',
    'reclaim': 'native_atomic_run_fence_required',
    'stop_replace': 'native_atomic_run_fence_required',
    'note_requeue': 'native_atomic_run_fence_required',
    'dispatch': 'execution_authority_required',
    'bulk': 'per_target_authority_required',
    'board_create': 'configuration_authority_required',
    'board_edit': 'configuration_authority_required',
    'board_archive': 'destructive_authority_required',
    'board_delete': 'destructive_authority_required',
    'board_switch': 'configuration_authority_required',
    'board_import': 'filesystem_authority_required',
    'board_export': 'filesystem_authority_required',
    'profile_description': 'configuration_authority_required',
    'profile_auto_describe': 'spend_authority_required',
    'orchestration': 'configuration_authority_required',
    'model_override': 'configuration_authority_required',
    'reasoning_effort': 'configuration_authority_required',
    'budget': 'configuration_authority_required',
    'estimate': 'spend_authority_required',
    'decompose': 'spend_authority_required',
}
# Preserve the envelope's existing reason codes for desktop consumers; identify
# the current missing constraint separately (archive now HAS native run CAS).
_GATE_DETAILS = {
    'archive': 'destructive_authority_required',
    'reclaim': 'native_signal_run_fence_required',
    'stop_replace': 'native_signal_run_fence_required',
    'note_requeue': 'native_signal_run_fence_required',
}

# References to existing operator entry points, NOT permission to invoke them.
# Managed-card policy guards still apply there; these are not facade bypasses.
_OPERATOR_EQUIVALENTS = {
    'status': ['update_task'], 'specify_aux': ['specify_task_endpoint'],
    'archive': ['update_task'], 'delete': ['delete_task'],
    'remove_attachment': ['remove_attachment'], 'reclaim': ['reclaim_task_endpoint'],
    'stop_replace': ['terminate_run_endpoint'],
    'note_requeue': ['add_comment', 'reclaim_task_endpoint'],
    'dispatch': ['dispatch'], 'bulk': ['bulk_update'],
    'board_create': ['create_board_endpoint'], 'board_edit': ['rename_board'],
    'board_archive': ['delete_board'], 'board_delete': ['delete_board'],
    'board_switch': ['switch_board'], 'board_import': ['import_board_endpoint'],
    'board_export': ['export_board_endpoint'],
    'profile_description': ['update_profile_description'],
    'profile_auto_describe': ['auto_describe_profile'],
    'orchestration': ['set_orchestration_settings'],
    'model_override': ['update_task'], 'reasoning_effort': ['update_task'],
    'estimate': ['estimate_task_endpoint'], 'decompose': ['decompose_task_endpoint'],
}


def _native_alternative(action: str) -> dict[str, Any]:
    entries = _OPERATOR_EQUIVALENTS.get(action, [])
    return {
        'entry_points': ['plugins.kanban.dashboard.plugin_api.' + name for name in entries],
        'authority_required': ('action_time_execution_authority_and_safe_worker_recovery'
                               if action in {'reclaim', 'stop_replace', 'note_requeue'}
                               else _GATE_DETAILS.get(action, _GATED[action])),
        'facade_executable': False,
        'managed_policy_still_applies': True,
        'limitation': ('No verified native budget-edit equivalent in the Kanban API.'
                      if not entries else
                      'Operator path only; no atomic stop/requeue guarantee. Comment must persist first.'
                      if action in {'reclaim', 'stop_replace', 'note_requeue'} else
                      'Requires the existing operator authorization; not an approval bypass.'),
    }


_PRESENTATION = {'filter', 'tab', 'panel', 'pin_board', 'lane_layout', 'select_board'}
_PARAM_KEYS = {
    'edit': {'title', 'body', 'priority', 'expected_content_sha256', 'expected_status'},
    'priority': {'priority', 'expected_content_sha256', 'expected_status'},
    'reassign': {'assignee'}, 'unlink': {'parent_id'}, 'specify': {'title', 'body'},
    'comment': {'body'}, 'feedback': {'body', 'expected_revision'},
}


def action_parity_manifest() -> list[dict[str, Any]]:
    """Machine-readable inventory; exposed policies do not imply unconditional permission."""
    rows = [{'action': a, 'status': 'available', 'adapter': t} for a, t in _EXISTING.items()]
    rows += [{'action': a, 'status': 'allowed', 'adapter': 'kanban_manage'}
             for a in sorted(_READS | _INTERNAL | {'capabilities'})]
    rows += [{'action': a, 'status': 'blocked', 'reason_code': r,
              'adapter': None, 'blocking_reason': _GATE_DETAILS.get(a, r),
              'native_alternative': _native_alternative(a)}
             for a, r in _GATED.items()]
    rows += [{'action': a, 'status': 'presentation_only'} for a in sorted(_PRESENTATION)]
    return rows


def _result(req: ActionRequest, status: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {'status': status, 'reason_code': reason, 'board': req.board,
            'task_id': req.task_id, 'retry_safe': True, 'owner_action_required': None, **fields}


def _context_allowed() -> bool:
    from agent.delegation_context import is_delegated_child_context, is_delegated_child_process_context
    return not (is_delegated_child_context() or is_delegated_child_process_context()
                or os.environ.get('HERMES_KANBAN_TASK'))


def _active_profile() -> str:
    return current_profile_name('default') or 'default'


def _board_valid(board: str) -> bool:
    # No active-board fallback, implicit init, normalization repair, or archive resurrection.
    return bool(isinstance(board, str) and board and kb._normalize_board_slug(board) == board
                and kb.board_exists(board)
                and not kb.read_board_metadata(board).get('archived'))


def _profile_owns(task: kb.Task, profile: str) -> bool:
    # A shared board isn't permission to operate another profile's assigned card.
    if kb.is_daily_voice_task(task) and profile != 'madhatter':
        return False
    return task.assignee in (None, '', profile)


def _managed(task: kb.Task, conn: Any) -> bool:
    """Native voice protection, independent of campaign management or approval."""
    return kb.is_daily_voice_task(task) or kb.has_daily_voice_guard_event(conn, task.id)


def requires_managed_action_policy(task: kb.Task, conn: Any) -> bool:
    """Keep campaign/unknown voice cards behind policy, not legacy native edits.

    A legacy consent row is positive provenance, NOT current execution authority:
    native scope hashes, approval events and claim-time authorized_scope still
    decide whether it can run. Revocation must not prevent an operator editing
    (and thereby invalidating) that card. Missing, drifted or standing/campaign
    provenance fails closed instead of falling back to the legacy HTTP adapter.
    """
    if not _managed(task, conn):
        return False
    if not kb.is_daily_voice_task(task):
        return True
    from pathlib import Path
    from hermes_cli.profiles import resolve_profile_env
    prefix = 'daily-desk:approved-voice:'
    key = (task.idempotency_key or '').removeprefix(prefix)
    if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
        return True
    try:
        profile = Path(resolve_profile_env('madhatter'))
        state = json.loads((profile / 'daily-desk' / 'voice-requests.json').read_text(encoding='utf-8'))
        row = state['items'][key]
        if (not isinstance(row, dict) or row.get('task_ids') != [task.id]
                or not isinstance(row.get('request'), str) or not row['request'].strip()
                or not isinstance(row.get('plan'), list) or not row['plan']
                or row.get('scope') not in ('internal_readonly_draft', 'proposed_operation_v1',
                                             'kanban_comment_v1')):
            return True
        # Match the contract's anti-downgrade markers; never infer legacy from
        # invalid standing authority, disabled policy, or edited card content.
        if any(name in row for name in (
                'manager_campaign', 'request_version', 'owner_request_binding',
                'authorization_source', 'authorization_at', 'policy_generation',
                'source_request_id', 'plan_revision')):
            return True
        return row.get('origin') not in (None, 'owner_telegram_restatement',
                                         'owner_telegram_capture_review')
    except (OSError, ValueError, KeyError, TypeError):
        return True


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _persist_comment(conn: Any, req: ActionRequest, *, author: str) -> dict[str, Any]:
    """Serialize dedupe and native comment insertion; read exact native bytes back.

    Dedupe receipt lives in the existing task_events journal, not a parallel ledger.
    The event key is profile/action/task-scoped and never interpreted as authority.
    """
    body = (req.params or {}).get('body')
    task_id = req.task_id
    if not task_id:
        return _result(req, 'blocked', 'task_id_required')
    if not isinstance(body, str) or not body.strip():
        return _result(req, 'blocked', 'body_required')
    if not isinstance(req.idempotency_key, str) or not req.idempotency_key.strip():
        return _result(req, 'blocked', 'idempotency_key_required')
    if len(req.idempotency_key) > 256:
        return _result(req, 'blocked', 'idempotency_key_invalid')
    fingerprint = _digest({'body': body, 'params': req.params})
    with kb.write_txn(conn):
        current = kb.get_task(conn, task_id)
        if current is None:
            return _result(req, 'missing', 'task_not_found')
        if not _profile_owns(current, author) or (_managed(current, conn) and author != 'madhatter'):
            return _result(req, 'blocked', 'profile_mismatch')
        receipt = next((e for e in kb.list_events(conn, task_id)
                        if e.kind == 'manager_comment_receipt'
                        and (e.payload or {}).get('profile') == author
                        and (e.payload or {}).get('action') == req.action
                        and (e.payload or {}).get('idempotency_key') == req.idempotency_key), None)
        if receipt:
            payload = receipt.payload or {}
            if payload.get('fingerprint') != fingerprint:
                return _result(req, 'blocked', 'idempotency_conflict')
            comment_id = payload['comment_id']
        else:
            comment_id = kb.add_comment(conn, task_id, author=author, body=body)
            kb._append_event(conn, task_id, 'manager_comment_receipt', {
                'profile': author, 'action': req.action, 'idempotency_key': req.idempotency_key,
                'fingerprint': fingerprint, 'comment_id': comment_id,
            })
        comment = next((c for c in kb.list_comments(conn, task_id) if c.id == comment_id), None)
        if comment is None:
            raise RuntimeError('native comment readback missing')
    return _result(req, 'saved', 'comment_saved', comment=asdict(comment), comment_id=comment_id,
                   event_ids=[e.id for e in kb.list_events(conn, task_id)
                              if e.kind == 'manager_comment_receipt'
                              and (e.payload or {}).get('comment_id') == comment_id])


def save_feedback(conn: Any, *, board: str, task_id: str, body: str | None,
                  idempotency_key: str | None, expected_revision: int | None = None,
                  source: Literal['dashboard', 'orchestrator'] = 'dashboard') -> dict[str, Any]:
    """Dashboard ingress: persist/read back first, then optional scoped plugin callback.

    Does not assert owner identity, reclaim a worker, expand scope, or run revisions.
    Dashboard auth gates transport; the plugin must independently admit owner feedback.
    """
    req = ActionRequest('feedback', board, task_id,
                        {'body': body, 'expected_revision': expected_revision, 'source': source},
                        idempotency_key=idempotency_key)
    if source not in {'dashboard', 'orchestrator'}:
        return _result(req, 'blocked', 'invalid_source')
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        return _result(req, 'blocked', 'invalid_revision')
    if not _board_valid(board):
        return _result(req, 'blocked', 'board_not_found')
    # Check connection provenance without trusting a query parameter to label another DB.
    from pathlib import Path
    db_path = conn.execute('PRAGMA database_list').fetchone()[2]
    if Path(db_path).resolve() != kb.kanban_db_path(board=board).resolve():
        return _result(req, 'blocked', 'board_connection_mismatch')
    task = kb.get_task(conn, task_id)
    if task is None:
        return _result(req, 'missing', 'task_not_found')
    profile = _active_profile()
    if not _profile_owns(task, profile) or (_managed(task, conn) and profile != 'madhatter'):
        return _result(req, 'blocked', 'profile_mismatch')
    result = _persist_comment(conn, req, author=profile)
    if result['status'] != 'saved':
        return result
    assert idempotency_key is not None  # validated by _persist_comment before saving
    if _managed(task, conn):
        result['manager_feedback'] = dispatch_managed_feedback(
            profile=profile, board=board, task_id=task_id, comment_id=result['comment_id'],
            expected_revision=expected_revision, idempotency_key=idempotency_key, source=source)
    else:
        result['manager_feedback'] = {'status': 'saved', 'reason_code': 'unmanaged_comment_only',
                                      'manager_notified': False}
    return result


def manage_action(*, action: str, board: str, task_id: str | None = None,
                  params: dict[str, Any] | None = None, expected_run_id: int | None = None,
                  idempotency_key: str | None = None) -> dict[str, Any]:
    """Orchestrator-only typed native facade. No client author/approval fields accepted.

    Running mutations are held where native APIs lack an atomic expected-run CAS;
    checking run_id and then calling an unfenced mutator would be unsafe. Existing
    lifecycle tools remain the supported run-owner CAS paths.
    """
    req = ActionRequest(action, board, task_id, params, expected_run_id, idempotency_key)
    if not isinstance(action, str) or (task_id is not None and not isinstance(task_id, str)):
        return _result(req, 'blocked', 'invalid_request')
    if expected_run_id is not None and (type(expected_run_id) is not int or expected_run_id < 1):
        return _result(req, 'blocked', 'invalid_run_id')
    if not _context_allowed():
        return _result(req, 'blocked', 'orchestrator_required')
    try:
        if not _board_valid(board):
            return _result(req, 'blocked', 'board_not_found')
        if action == 'capabilities':
            return _result(req, 'ok', 'capabilities', capabilities=action_parity_manifest())
        if action in _PRESENTATION:
            return _result(req, 'presentation_only', 'no_execution_effect')
        if action in _GATED:
            return _result(req, 'blocked', _GATED[action], owner_action_required=_GATED[action],
                           blocking_reason=_GATE_DETAILS.get(action, _GATED[action]),
                           native_alternative=_native_alternative(action))
        if action in _EXISTING:
            return _result(req, 'available', 'use_existing_tool', tool=_EXISTING[action])
        if action not in _READS | _INTERNAL:
            return _result(req, 'blocked', 'unknown_action')
        if params is not None and not isinstance(params, dict):
            return _result(req, 'blocked', 'invalid_parameter')
        if set(params or {}) - _PARAM_KEYS.get(action, set()):
            return _result(req, 'blocked', 'unknown_parameter')
        for key, value in (params or {}).items():
            if key in {'priority', 'expected_revision'}:
                if type(value) is not int or (key == 'expected_revision' and value < 0):
                    return _result(req, 'blocked', 'invalid_parameter')
            elif key == 'assignee' and value is None:
                continue
            elif not isinstance(value, str):
                return _result(req, 'blocked', 'invalid_parameter')
        with kb.scoped_current_board(board), closing(kbc.connect(board=board)) as conn:
            if action == 'stats':
                return _result(req, 'ok', 'read', data=kb.board_stats(conn))
            if action == 'assignees':
                return _result(req, 'ok', 'read', data=kb.known_assignees(conn))
            if not task_id:
                return _result(req, 'blocked', 'task_id_required')
            task = kb.get_task(conn, task_id)
            if task is None:
                return _result(req, 'missing', 'task_not_found')
            profile = _active_profile()
            if not _profile_owns(task, profile) or (_managed(task, conn) and profile != 'madhatter'):
                return _result(req, 'blocked', 'profile_mismatch')
            if action in _READS:
                if action == 'task':
                    data = asdict(task)
                elif action == 'log':
                    data = kb.read_worker_log(task_id, tail_bytes=16384, board=board)
                    return _result(req, 'ok', 'read', data=data, tail_bytes=16384,
                                   truncated=None, bounded=True)
                else:
                    getter = {'comments': kb.list_comments, 'events': kb.list_events,
                              'runs': kb.list_runs, 'attachments': kb.list_attachments}[action]
                    rows = getter(conn, task_id)
                    return _result(req, 'ok', 'read', data=[asdict(r) for r in rows[-200:]],
                                   truncated=len(rows) > 200, total=len(rows))
                return _result(req, 'ok', 'read', data=data)
            if action == 'feedback':
                return save_feedback(conn, board=board, task_id=task_id, body=(params or {}).get('body'),
                                     expected_revision=(params or {}).get('expected_revision'),
                                     idempotency_key=idempotency_key, source='orchestrator')
            if action == 'comment':
                return _persist_comment(conn, req, author=profile)
            p = dict(params or {})
            if task.current_run_id is not None or task.status == 'running' or task.claim_lock:
                reason = ('expected_run_id_required' if expected_run_id is None
                          else 'stale_run' if expected_run_id != task.current_run_id
                          else 'native_atomic_run_fence_required')
                return _result(req, 'blocked', reason, run_id=task.current_run_id)
            if expected_run_id is not None:
                return _result(req, 'blocked', 'stale_run', run_id=task.current_run_id)
            if requires_managed_action_policy(task, conn):
                policy = _MANAGED_ACTION_POLICIES.get(profile)
                if policy is None:
                    return _result(req, 'blocked', 'managed_policy_required')
                try:
                    decision = policy(board=board, task_id=task_id, action=action, params=dict(p))
                except Exception:
                    return _result(req, 'blocked', 'managed_policy_failed')
                if not isinstance(decision, dict):
                    return _result(req, 'blocked', 'managed_policy_denied')
                if decision.get('status') != 'allowed':
                    return _result(req, 'blocked', decision.get('reason_code', 'managed_policy_denied'))
            before = {e.id for e in kb.list_events(conn, task_id)}
            if action in {'edit', 'priority'}:
                if p.get('title') is not None and not str(p['title']).strip():
                    return _result(req, 'blocked', 'title_required')
                if p.get('expected_status', task.status) != task.status:
                    return _result(req, 'blocked', 'stale_status')
                p['expected_status'] = task.status
                p.setdefault('expected_content_sha256', _digest({'title': task.title, 'body': task.body}))
                ok = kb.edit_task(conn, task_id, board=board, **p)
            elif action == 'reassign':
                if 'assignee' not in p:
                    return _result(req, 'blocked', 'assignee_required')
                if p['assignee'] not in (None, '', profile):
                    return _result(req, 'blocked', 'profile_mismatch')
                ok = kb.assign_task(conn, task_id, p['assignee'] or None,
                                    expected_run_id=task.current_run_id,
                                    expected_assignee=task.assignee)
            elif action == 'unlink':
                parent = kb.get_task(conn, p.get('parent_id', ''))
                if parent is None or not _profile_owns(parent, profile):
                    return _result(req, 'blocked', 'parent_not_owned')
                ok = kb.unlink_tasks(conn, parent.id, task_id)
            elif action in {'ready', 'unblock'}:
                # promote_task lacks the guarded voice approval check; never use it
                # as a shortcut around the native unblock gate.
                if task.status == 'blocked':
                    ok = kb.unblock_task(conn, task_id)
                elif task.status == 'todo' and not _managed(task, conn):
                    ok, _ = kb.promote_task(conn, task_id, actor=profile)
                else:
                    ok = False
            elif action == 'specify':
                ok = kb.specify_triage_task(conn, task_id, author=profile, **p)
            elif action == 'reopen':
                # Native reopen_review_task only accepts completed review-phase cards.
                ok = kb.reopen_review_task(conn, task_id)
            else:
                return _result(req, 'blocked', 'unknown_action')
            after = kb.get_task(conn, task_id)
            return _result(req, 'ok' if ok else 'blocked', 'applied' if ok else 'native_refused',
                           retry_safe=not ok, task=asdict(after) if after else None,
                           event_ids=[e.id for e in kb.list_events(conn, task_id) if e.id not in before],
                           run_id=after.current_run_id if after else None)
    except (ValueError, RuntimeError) as exc:
        # Do not turn ledger uncertainty into approval or successful completion.
        return _result(req, 'blocked', 'native_refused', error_type=type(exc).__name__)



def register_managed_feedback_handler(profile: str, handler: Callable[..., dict[str, Any]]) -> Callable[[], None]:
    """Register a trusted plugin callback; model content never supplies identity.

    Callback signature: ``handler(*, board, task_id, comment_id, expected_revision,
    idempotency_key, source) -> dict``. Source is adapter-minted transport provenance,
    NOT owner identity. Return a disposer safe against later registrations.
    """
    if not profile or not callable(handler):
        raise ValueError("profile and callable handler required")
    _MANAGED_FEEDBACK_HANDLERS[profile] = handler

    def dispose() -> None:
        if _MANAGED_FEEDBACK_HANDLERS.get(profile) is handler:
            _MANAGED_FEEDBACK_HANDLERS.pop(profile, None)
    return dispose


def dispatch_managed_feedback(*, profile: str, board: str, task_id: str, comment_id: int,
                              expected_revision: int | None, idempotency_key: str,
                              source: Literal['dashboard', 'orchestrator'] = 'dashboard') -> dict[str, Any]:
    """Notify only the active profile's registered manager after native persistence.

    This callback is not proof that the dashboard caller is the authenticated owner.
    The plugin must authenticate its own source before authorizing any revision.
    Callbacks can be replayed after a saved comment (crash recovery); dedupe on
    board/task/comment_id/idempotency_key before admitting work.
    """
    handler = _MANAGED_FEEDBACK_HANDLERS.get(profile)
    if handler is None:
        return {"status": "saved", "reason_code": "manager_handler_unavailable",
                "comment_id": comment_id, "manager_notified": False}
    try:
        result = handler(board=board, task_id=task_id, comment_id=comment_id,
                         expected_revision=expected_revision, idempotency_key=idempotency_key, source=source)
        if not isinstance(result, dict) or not isinstance(result.get('status'), str):
            return {"status": "saved", "reason_code": "manager_handler_invalid",
                    "comment_id": comment_id, "manager_notified": False}
        return {"reason_code": "manager_handler_result", "manager_notified": False,
                **result, "comment_id": comment_id}
    except Exception:
        return {"status": "saved", "reason_code": "manager_handler_failed",
                "comment_id": comment_id, "manager_notified": False}
