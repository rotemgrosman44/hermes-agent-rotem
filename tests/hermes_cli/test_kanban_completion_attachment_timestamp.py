"""Completion attachment evidence must survive an integer-second boundary."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_workspace as kbw


@pytest.fixture
def isolated_board(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(kb, '_fire_task_hook', lambda *args, **kwargs: None)
    kb.init_db()
    return home


@pytest.mark.parametrize('claimed', [True, False], ids=['claimed-run', 'manual-completion'])
def test_completion_attachment_and_event_share_timestamp_across_second_boundary(
    isolated_board, monkeypatch, claimed,
):
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title='Preserve bounded fixture artifact')
        kb.recompute_ready(conn)
        if claimed:
            task = kb.claim_task(conn, task_id, claimer='fixture-worker')
            assert task is not None
            expected_run_id = task.current_run_id
        else:
            expected_run_id = None
        workspace = kbw.resolve_workspace(kb.get_task(conn, task_id))
        kbw.set_workspace_path(conn, task_id, workspace)
        artifact = workspace / 'fixture-draft.md'
        artifact.write_text('# Fixture evidence\nBounded source-only draft.\n')

        # The completion captures its timestamp first. Every later sample is in
        # the next second, deterministically modelling a slow copy/lock wait.
        start = int(kb.time.time()) + 1
        samples = iter([start])
        monkeypatch.setattr(kb.time, 'time', lambda: next(samples, start + 1))
        assert kb.complete_task(
            conn, task_id, result='Fixture evidence',
            metadata={'artifacts': [str(artifact)]},
            expected_run_id=expected_run_id, fire_lifecycle_hook=False,
        )

        attachments = kb.list_attachments(conn, task_id)
        assert len(attachments) == 1
        attachment = attachments[0]
        assert attachment.task_id == task_id
        events = kb.list_events(conn, task_id)
        completed = [event for event in events if event.kind == 'completed']
        assert len(completed) == 1
        run = kb.latest_run(conn, task_id)
        assert run is not None and run.task_id == task_id
        assert run.status in ('done', 'completed') and run.outcome == 'completed'
        assert completed[0].run_id == run.id
        if claimed:
            assert run.id == expected_run_id

        # Preserve CampaignRuntime._attachment_run's strict pairing predicate:
        # no tolerance window or retry may invent attachment/run evidence.
        attached = [event for event in events if event.kind == 'attached'
                    and (event.payload or {}).get('filename') == attachment.filename
                    and (event.payload or {}).get('size') == attachment.size
                    and event.created_at == attachment.created_at]
        assert len(attached) == 1, {
            'attachment_created_at': attachment.created_at,
            'attached_event_created_at': [event.created_at for event in events if event.kind == 'attached'],
            'task_id': task_id, 'run_id': run.id,
        }
        assert attached[0].task_id == task_id
        assert attached[0].id < completed[0].id
        assert attached[0].run_id in (None, run.id)
        if claimed:
            assert run.started_at <= attachment.created_at <= run.ended_at
