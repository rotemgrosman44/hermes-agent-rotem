"""Offline transaction checks, not authorization or live operation tests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from hermes_cli import daily_voice_operation_receipts as receipts
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect


def test_receipt_replay_is_exact_and_refuses_changed_target_or_content(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        target = kb.create_task(conn, title='fixture')
        other = kb.create_task(conn, title='other fixture')
        kwargs = dict(operation_id='a' * 64, target_id=target, body='approved fixture')
        with pytest.raises(ValueError, match='reconciliation_required'):
            receipts.commit_comment_once(conn, **kwargs)
        first = receipts.commit_comment_once(conn, **kwargs, permit_first_attempt=True)
        assert receipts.commit_comment_once(conn, **kwargs) == first
        with pytest.raises(ValueError, match='receipt_mismatch'):
            receipts.commit_comment_once(conn, **(kwargs | {'body': 'changed'}))
        with pytest.raises(ValueError, match='receipt_mismatch'):
            receipts.commit_comment_once(conn, **(kwargs | {'target_id': other}))
        assert len(kb.list_comments(conn, target)) == 1
        assert len(kb.list_comments(conn, other)) == 0


def test_two_simultaneous_attempts_commit_only_one_comment(tmp_path):
    path = tmp_path / 'board.db'
    with connect(path) as conn:
        target = kb.create_task(conn, title='fixture')
    barrier = Barrier(2)

    def attempt():
        with connect(path) as conn:
            barrier.wait(timeout=5)
            return receipts.commit_comment_once(conn, operation_id='b' * 64,
                target_id=target, body='same fixture', permit_first_attempt=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = list(pool.map(lambda _: attempt(), range(2)))
    assert one == two
    with connect(path) as conn:
        assert len(kb.list_comments(conn, target)) == 1


def test_receipt_failure_rolls_back_comment_and_allows_reconciliation(tmp_path, monkeypatch):
    with connect(tmp_path / 'board.db') as conn:
        target = kb.create_task(conn, title='fixture')
        original = kb._append_event

        def fail_receipt(conn, task_id, kind, *args, **kwargs):
            if kind == 'daily_voice_comment_receipt_v1':
                raise OSError('injected failure')
            return original(conn, task_id, kind, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(kb, '_append_event', fail_receipt)
            with pytest.raises(OSError, match='injected failure'):
                receipts.commit_comment_once(conn, operation_id='c' * 64,
                    target_id=target, body='fixture', permit_first_attempt=True)
        assert not kb.list_comments(conn, target)
        with pytest.raises(ValueError, match='reconciliation_required'):
            receipts.commit_comment_once(conn, operation_id='c' * 64,
                target_id=target, body='fixture')


@pytest.mark.parametrize('mutation', ['changed', 'deleted'])
def test_receipt_does_not_attest_a_changed_or_missing_comment(tmp_path, mutation):
    with connect(tmp_path / 'board.db') as conn:
        target = kb.create_task(conn, title='fixture')
        kwargs = dict(operation_id='d' * 64, target_id=target, body='original fixture')
        comment_id = receipts.commit_comment_once(conn, **kwargs, permit_first_attempt=True)
        with kb.write_txn(conn):
            if mutation == 'changed':
                conn.execute('UPDATE task_comments SET body=? WHERE id=?', ('changed', comment_id))
            else:
                conn.execute('DELETE FROM task_comments WHERE id=?', (comment_id,))
        with pytest.raises(ValueError, match='operation_receipt_unverified'):
            receipts.commit_comment_once(conn, **kwargs)
        assert len(kb.list_comments(conn, target)) == (1 if mutation == 'changed' else 0)


def test_outer_claim_transaction_can_roll_back_comment_and_receipt(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        target = kb.create_task(conn, title='fixture')
        kwargs = dict(operation_id='e' * 64, target_id=target, body='fixture')
        with pytest.raises(RuntimeError, match='abort outer'):
            with kb.write_txn(conn):
                receipts.commit_comment_once(conn, **kwargs, permit_first_attempt=True)
                raise RuntimeError('abort outer')
        assert not kb.list_comments(conn, target)
        with pytest.raises(ValueError, match='reconciliation_required'):
            receipts.commit_comment_once(conn, **kwargs)


def test_receipt_lookup_is_read_only_and_missing_means_unknown(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        target = kb.create_task(conn, title='fixture')
        kwargs = dict(operation_id='f' * 64, target_id=target, body='fixture')
        conn.execute('PRAGMA query_only=ON')
        assert receipts.find_verified_comment_receipt(conn, **kwargs) is None
        conn.execute('PRAGMA query_only=OFF')
        comment_id = receipts.commit_comment_once(conn, **kwargs, permit_first_attempt=True)
        conn.execute('PRAGMA query_only=ON')
        statements = []
        conn.set_trace_callback(statements.append)
        assert receipts.find_verified_comment_receipt(conn, **kwargs) == comment_id
        conn.set_trace_callback(None)
        assert any(sql == 'BEGIN' for sql in statements)
        assert any(sql == 'ROLLBACK' for sql in statements)
        assert not conn.in_transaction
        with pytest.raises(ValueError, match='receipt_mismatch'):
            receipts.find_verified_comment_receipt(conn, **(kwargs | {'body':'changed'}))


def test_unrelated_corrupt_receipt_is_fail_closed(tmp_path):
    with connect(tmp_path / 'board.db') as conn:
        target = kb.create_task(conn, title='fixture')
        kwargs = dict(operation_id='f' * 64, target_id=target, body='fixture')
        with kb.write_txn(conn):
            conn.execute("INSERT INTO task_events(task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                         (target, 'daily_voice_comment_receipt_v1', '{bad json', 1))
        with pytest.raises(ValueError, match='corrupt_operation_receipt'):
            receipts.find_verified_comment_receipt(conn, **kwargs)
        with pytest.raises(ValueError, match='corrupt_operation_receipt'):
            receipts.commit_comment_once(conn, **kwargs, permit_first_attempt=True)
        assert not kb.list_comments(conn, target)
