"""Experimental transaction primitive, not an authorized operation handler.

Never register this primitive as a tool or call it on production state: it has
no owner, task-claim, proposal, or ledger-lock authentication. Those gates must
be implemented and reviewed before it can be composed into a real handler.
"""
import hashlib
import json
import re
from contextlib import contextmanager

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import write_txn

_KIND = 'daily_voice_comment_receipt_v1'


def validate_comment_request(*, operation_id: str, target_id: str, body: str) -> None:
    """Validate deterministic input only; this does not grant authority."""
    if not isinstance(operation_id, str) or not re.fullmatch(r'[0-9a-f]{64}', operation_id):
        raise ValueError('invalid_operation_id')
    if not isinstance(target_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', target_id):
        raise ValueError('invalid_target')
    if not isinstance(body, str) or not 1 <= len(body) <= 3000 or body != body.strip() or '\x00' in body:
        raise ValueError('invalid_comment')


@contextmanager
def _read_snapshot(conn):
    """Use one SQLite snapshot, preserving any caller-owned transaction."""
    own = not conn.in_transaction
    if own:
        conn.execute('BEGIN')
    try:
        yield
    finally:
        if own:
            conn.rollback()


def find_verified_comment_receipt(conn, *, operation_id: str, target_id: str, body: str):
    """Read-only snapshot lookup; None means unknown, never proof of no effect."""
    with _read_snapshot(conn):
        return _find_verified_comment_receipt(conn, operation_id=operation_id, target_id=target_id, body=body)


def _find_verified_comment_receipt(conn, *, operation_id: str, target_id: str, body: str):
    validate_comment_request(operation_id=operation_id, target_id=target_id, body=body)
    body_hash = hashlib.sha256(body.encode('utf-8')).hexdigest()
    matches = []
    for row in conn.execute('SELECT task_id, payload FROM task_events WHERE kind = ?', (_KIND,)):
        try:
            payload = json.loads(row[1])
        except (TypeError, ValueError):
            raise ValueError('corrupt_operation_receipt')
        if not isinstance(payload, dict):
            raise ValueError('corrupt_operation_receipt')
        if payload.get('operation_id') == operation_id:
            matches.append((row[0], payload))
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError('duplicate_operation_receipt')
    saved_target, saved = matches[0]
    comment_id = saved.get('comment_id')
    if saved_target != target_id or saved.get('body_sha256') != body_hash or type(comment_id) is not int:
        raise ValueError('operation_receipt_mismatch')
    row = conn.execute('SELECT task_id, author, body FROM task_comments WHERE id = ?', (comment_id,)).fetchone()
    if row is None or tuple(row) != (target_id, 'madhatter-daily-desk', body):
        raise ValueError('operation_receipt_unverified')
    return comment_id


def commit_comment_once(conn, *, operation_id: str, target_id: str, body: str,
                        permit_first_attempt: bool = False) -> int:
    """Test primitive: missing receipt on a retry is ambiguous, not permission."""
    if type(permit_first_attempt) is not bool:
        raise ValueError('invalid_attempt_mode')
    validate_comment_request(operation_id=operation_id, target_id=target_id, body=body)
    # A future authorizing handler must verify the active claim under the same
    # outer write transaction. A nested savepoint is not independently durable:
    # failure of the outer authorization/claim transaction rolls this back.
    with write_txn(conn, allow_nested=True):
        comment_id = find_verified_comment_receipt(conn, operation_id=operation_id, target_id=target_id, body=body)
        if comment_id is not None:
            return comment_id
        if not permit_first_attempt:
            raise ValueError('operation_receipt_missing_reconciliation_required')
        comment_id = kb.add_comment(conn, target_id, 'madhatter-daily-desk', body)
        body_hash = hashlib.sha256(body.encode('utf-8')).hexdigest()
        kb._append_event(conn, target_id, _KIND, {'operation_id':operation_id, 'body_sha256':body_hash,
                                                   'comment_id':comment_id})
        return comment_id
