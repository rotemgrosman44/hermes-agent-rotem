"""Freeze a narrow tool surface for locally approved Daily Desk voice tasks.

This is a local deployment adaptation, not a general Hermes security sandbox.
"""
import os

_ALLOWED = frozenset({'daily_voice_read_context', 'daily_voice_read_evidence', 'daily_voice_write_draft', 'daily_voice_read_prior_draft',
                      'kanban_complete', 'kanban_block',
                      'web_search', 'web_extract'})
_REQUIRED = frozenset({'daily_voice_read_evidence', 'daily_voice_write_draft', 'kanban_complete', 'kanban_block'})


def guard_direct_tool_call(name):
    """Recheck the approved voice scope at the lower-level model tool dispatcher."""
    if (os.environ.get('HERMES_DAILY_VOICE_GUARDED') == '1'
            and os.environ.get('HERMES_TENANT') != 'madhatter-daily-desk'):
        raise RuntimeError('daily_voice_descendant_not_permitted')
    if os.environ.get('HERMES_TENANT') != 'madhatter-daily-desk':
        return
    from agent.delegation_context import owned_kanban_task
    if not owned_kanban_task():
        if os.environ.get('HERMES_DAILY_VOICE_GUARDED') == '1':
            raise RuntimeError('daily_voice_descendant_not_permitted')
        return
    scope = validated_voice_scope()
    if scope in ('proposed_operation_v1', 'kanban_comment_v1'):
        # The proposal is descriptive, not an enforceable capability. Until
        # target-bound handlers exist, even a misconfigured worker flag must
        # not expose terminal, MCP, delegation, or other side-effect tools.
        raise RuntimeError('daily_voice_operation_capability_unavailable')
    if scope == 'internal_readonly_draft' and name not in _ALLOWED:
        raise RuntimeError('daily_voice_tool_not_permitted')


def validated_voice_scope():
    # HERMES_TENANT is already bound from the adopted Kanban policy by the
    # native worker launcher. Other profiles never need this workflow's DB read.
    if (os.environ.get('HERMES_DAILY_VOICE_GUARDED') == '1'
            and os.environ.get('HERMES_TENANT') != 'madhatter-daily-desk'):
        raise RuntimeError('daily_voice_descendant_not_permitted')
    if os.environ.get('HERMES_TENANT') != 'madhatter-daily-desk':
        return None
    from agent.delegation_context import owned_kanban_task
    task_id = owned_kanban_task()
    if not task_id:
        if os.environ.get('HERMES_DAILY_VOICE_GUARDED') == '1':
            raise RuntimeError('daily_voice_descendant_not_permitted')
        return None
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    with connect_closing() as conn:
        task = kb.get_task(conn, task_id)
        if task is None:
            raise RuntimeError('kanban_worker_task_missing')
        if not kb.is_daily_voice_task(task):
            if kb.has_daily_voice_guard_event(conn, task_id):
                raise RuntimeError('daily_voice_worker_identity_changed')
            return None
        run_id = os.environ.get('HERMES_KANBAN_RUN_ID', '')
        claim = os.environ.get('HERMES_KANBAN_CLAIM_LOCK', '')
        if (not run_id.isdecimal() or not claim or task.status != 'running'
                or task.current_run_id != int(run_id) or task.claim_lock != claim
                or not kb.daily_voice_scope_is_approved(conn, task, board=os.environ.get('HERMES_KANBAN_BOARD') or 'default')):
            raise RuntimeError('daily_voice_worker_scope_invalid')
        from hermes_constants import get_hermes_home
        from hermes_cli.daily_voice_contract import authorized_scope
        scope = authorized_scope(get_hermes_home(), task)
        if scope is None:
            raise RuntimeError('daily_voice_owner_approval_missing')
    return scope


def restrict_voice_worker_tools(tools):
    scope = validated_voice_scope()
    if scope is None:
        return tools
    if scope in ('proposed_operation_v1', 'kanban_comment_v1'):
        raise RuntimeError('daily_voice_operation_capability_unavailable')
    selected = [item for item in tools if item.get('function', {}).get('name') in _ALLOWED]
    names = {item['function']['name'] for item in selected}
    if not _REQUIRED <= names:
        raise RuntimeError('daily_voice_required_tools_missing')
    return selected
