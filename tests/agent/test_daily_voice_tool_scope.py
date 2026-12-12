"""Per-task tool surface is narrow and fails closed if a required tool is absent."""
from contextlib import nullcontext
from types import SimpleNamespace
from pathlib import Path

import pytest


def test_voice_scope_filters_other_tools_and_requires_reader(monkeypatch):
    from agent import delegation_context
    from agent.daily_voice_tool_scope import restrict_voice_worker_tools
    from hermes_cli import kanban_db as kb, kanban_db_connect as db, daily_voice_contract as contract
    import hermes_constants
    task = SimpleNamespace(tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
        idempotency_key='daily-desk:approved-voice:fixture', status='running', current_run_id=4, claim_lock='lock')
    monkeypatch.setattr(delegation_context, 'owned_kanban_task', lambda: 'fixture')
    monkeypatch.setattr(db, 'connect_closing', lambda: nullcontext(object()))
    monkeypatch.setattr(kb, 'get_task', lambda conn, task_id: task)
    monkeypatch.setattr(kb, 'daily_voice_scope_is_approved', lambda *args, **kwargs: True)
    monkeypatch.setattr(contract, 'authorized_scope', lambda *args: 'internal_readonly_draft')
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: Path('/tmp/fixture'))
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', '4')
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', 'lock')
    monkeypatch.setenv('HERMES_TENANT', 'madhatter-daily-desk')
    monkeypatch.setenv('HERMES_KANBAN_TASK', 'fixture')
    monkeypatch.delenv('HERMES_DELEGATED_CHILD_CONTEXT', raising=False)
    names = ['daily_voice_read_evidence', 'daily_voice_write_draft', 'kanban_complete', 'kanban_block',
             'terminal', 'write_file', 'tool_search', 'delegate_task', 'web_search']
    tools = [{'function': {'name': name}} for name in names]
    result = restrict_voice_worker_tools(tools)
    assert {item['function']['name'] for item in result} == {
        'daily_voice_read_evidence', 'daily_voice_write_draft', 'kanban_complete', 'kanban_block', 'web_search'}
    import json
    import model_tools
    attempted = []
    monkeypatch.setattr(model_tools, '_execute_tool', lambda name, *a, **kw: attempted.append(name) or '{}')
    monkeypatch.setattr(model_tools, '_pre_dispatch_guards', lambda name, args, *a, **kw: (args, None))
    monkeypatch.setattr(model_tools, '_emit_post_tool_call_hook', lambda **kw: None)
    monkeypatch.setattr(model_tools, '_apply_transform_tool_result_hook', lambda name, args, result, *a: result)
    blocked = model_tools.handle_function_call('terminal', {'command':'fixture'}, skip_tool_request_middleware=True)
    assert 'error' in json.loads(blocked)
    assert attempted == []
    model_tools.handle_function_call('daily_voice_read_evidence', {'path':'fixture.md'}, skip_tool_request_middleware=True)
    assert attempted == ['daily_voice_read_evidence']
    with pytest.raises(RuntimeError, match='required_tools_missing'):
        restrict_voice_worker_tools([item for item in tools if item['function']['name'] != 'daily_voice_read_evidence'])
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', 'wrong')
    with pytest.raises(RuntimeError, match='scope_invalid'):
        restrict_voice_worker_tools(tools)
    monkeypatch.setattr(kb, 'get_task', lambda conn, task_id: None)
    with pytest.raises(RuntimeError, match='task_missing'):
        restrict_voice_worker_tools(tools)


def test_non_voice_worker_tool_surface_is_unchanged(monkeypatch):
    from agent import delegation_context
    from agent.daily_voice_tool_scope import restrict_voice_worker_tools
    monkeypatch.setattr(delegation_context, 'owned_kanban_task', lambda: '')
    monkeypatch.setenv('HERMES_TENANT', 'madhatter-daily-desk')
    tools = [{'function': {'name': 'terminal'}}]
    assert restrict_voice_worker_tools(tools) is tools


def test_guarded_voice_descendants_fail_closed_without_affecting_other_sessions(monkeypatch):
    from agent.delegation_context import delegated_child_context, non_dispatcher_owned_context, scrub_kanban_env
    from agent.daily_voice_tool_scope import guard_direct_tool_call, restrict_voice_worker_tools
    monkeypatch.setenv('HERMES_TENANT', 'madhatter-daily-desk')
    monkeypatch.setenv('HERMES_KANBAN_TASK', 'fixture')
    monkeypatch.setenv('HERMES_DAILY_VOICE_GUARDED', '1')
    for context in (delegated_child_context, non_dispatcher_owned_context):
        with context(), pytest.raises(RuntimeError, match='descendant_not_permitted'):
            guard_direct_tool_call('terminal')
        with context(), pytest.raises(RuntimeError, match='descendant_not_permitted'):
            restrict_voice_worker_tools([])
    child = scrub_kanban_env(dict(__import__('os').environ))
    assert child['HERMES_DAILY_VOICE_GUARDED'] == '1'
    assert 'HERMES_KANBAN_TASK' not in child
    monkeypatch.setenv('HERMES_TENANT', 'another-profile')
    with pytest.raises(RuntimeError, match='descendant_not_permitted'):
        guard_direct_tool_call('terminal')
    monkeypatch.delenv('HERMES_DAILY_VOICE_GUARDED')
    guard_direct_tool_call('terminal')


@pytest.mark.parametrize('tenant', [None, 'another-profile'])
def test_direct_model_dispatch_checks_marker_when_tenant_changes(monkeypatch, tenant):
    import json
    import model_tools
    attempted = []
    monkeypatch.setattr(model_tools, '_execute_tool', lambda *args, **kwargs: attempted.append(args) or '{}')
    monkeypatch.setenv('HERMES_DAILY_VOICE_GUARDED', '1')
    if tenant is None:
        monkeypatch.delenv('HERMES_TENANT', raising=False)
    else:
        monkeypatch.setenv('HERMES_TENANT', tenant)
    result = model_tools.handle_function_call('terminal', {'command':'fixture'}, skip_tool_request_middleware=True)
    assert 'error' in json.loads(result)
    assert not attempted


def test_agent_tool_initialization_checks_marker_when_tenant_missing(monkeypatch):
    import sys
    # Importing process bootstrap in a git worktree probes the shared update
    # marker. This unit fixture does not need bootstrap or production home I/O.
    monkeypatch.setitem(sys.modules, 'agent.process_bootstrap', SimpleNamespace(_install_safe_stdio=lambda: None))
    from agent import agent_init
    from hermes_cli import left_core_migration, plugins
    import model_tools
    import toolsets
    monkeypatch.setenv('HERMES_DAILY_VOICE_GUARDED', '1')
    monkeypatch.delenv('HERMES_TENANT', raising=False)
    monkeypatch.setattr(left_core_migration, 'recover_at_startup', lambda: None)
    monkeypatch.setattr(plugins, 'discover_plugins', lambda: None)
    monkeypatch.setattr(model_tools, 'get_tool_definitions', lambda **kwargs: [])
    monkeypatch.setattr(toolsets, 'agent_tool_surface', lambda agent, tools: tools)
    agent = SimpleNamespace(quiet_mode=True)
    with pytest.raises(RuntimeError, match='descendant_not_permitted'):
        agent_init._load_tools(agent, [], [])


@pytest.mark.parametrize('scope', ['proposed_operation_v1', 'kanban_comment_v1'])
def test_operation_worker_fails_closed_without_target_bound_capability(monkeypatch, scope):
    from agent import delegation_context
    from agent.daily_voice_tool_scope import restrict_voice_worker_tools, guard_direct_tool_call
    from hermes_cli import kanban_db as kb, kanban_db_connect as db, daily_voice_contract as contract
    import hermes_constants
    task = SimpleNamespace(tenant='madhatter-daily-desk', created_by='madhatter-daily-desk',
        idempotency_key='daily-desk:approved-voice:fixture', status='running', current_run_id=4, claim_lock='lock')
    monkeypatch.setattr(delegation_context, 'owned_kanban_task', lambda:'fixture')
    monkeypatch.setattr(db, 'connect_closing', lambda:nullcontext(object()))
    monkeypatch.setattr(kb, 'get_task', lambda *args:task)
    monkeypatch.setattr(kb, 'daily_voice_scope_is_approved', lambda *args, **kwargs:True)
    monkeypatch.setattr(contract, 'authorized_scope', lambda *args:scope)
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda:Path('/tmp/fixture'))
    for key, value in {'HERMES_KANBAN_RUN_ID':'4','HERMES_KANBAN_CLAIM_LOCK':'lock',
                       'HERMES_TENANT':'madhatter-daily-desk','HERMES_KANBAN_TASK':'fixture'}.items():
        monkeypatch.setenv(key,value)
    tools = [{'function':{'name':'terminal'}},{'function':{'name':'kanban_complete'}}]
    with pytest.raises(RuntimeError, match='operation_capability_unavailable'):
        restrict_voice_worker_tools(tools)
    with pytest.raises(RuntimeError, match='operation_capability_unavailable'):
        guard_direct_tool_call('terminal')
    monkeypatch.setattr(contract, 'authorized_scope', lambda *args:None)
    with pytest.raises(RuntimeError, match='owner_approval_missing'):
        guard_direct_tool_call('terminal')


def test_unrelated_kanban_worker_keeps_its_existing_tools(monkeypatch):
    from agent import delegation_context
    from agent.daily_voice_tool_scope import restrict_voice_worker_tools
    from hermes_cli import kanban_db as kb, kanban_db_connect as db
    monkeypatch.setenv('HERMES_TENANT', 'madhatter-daily-desk')
    monkeypatch.setattr(delegation_context, 'owned_kanban_task', lambda: 'another-task')
    monkeypatch.setattr(db, 'connect_closing', lambda: nullcontext(object()))
    monkeypatch.setattr(kb, 'get_task', lambda conn, task_id: SimpleNamespace(
        tenant='another-profile', created_by='another-owner', idempotency_key='normal'))
    monkeypatch.setattr(kb, 'has_daily_voice_guard_event', lambda conn, task_id: False)
    tools = [{'function': {'name': 'terminal'}}, {'function': {'name': 'kanban_complete'}}]
    assert restrict_voice_worker_tools(tools) is tools
    monkeypatch.setattr(kb, 'has_daily_voice_guard_event', lambda conn, task_id: True)
    with pytest.raises(RuntimeError, match='worker_identity_changed'):
        restrict_voice_worker_tools(tools)


def test_other_tenant_does_not_depend_on_voice_board_or_plugin(monkeypatch):
    from agent.daily_voice_tool_scope import restrict_voice_worker_tools
    from hermes_cli import kanban_db_connect as db
    monkeypatch.setenv('HERMES_TENANT', 'another-profile')
    monkeypatch.setattr(db, 'connect_closing', lambda: (_ for _ in ()).throw(AssertionError('unexpected board access')))
    tools = [{'function': {'name': 'terminal'}}]
    assert restrict_voice_worker_tools(tools) is tools


def test_scoped_voice_worker_does_not_expand_tools_during_mcp_refresh(monkeypatch):
    from tools.mcp_tool_agent import refresh_agent_mcp_tools
    import model_tools
    agent = SimpleNamespace(_daily_voice_scoped=True,
        tools=[{'function': {'name': 'daily_voice_read_evidence'}}],
        valid_tool_names={'daily_voice_read_evidence'})
    monkeypatch.setattr(model_tools, 'get_tool_definitions',
                        lambda **kwargs: (_ for _ in ()).throw(AssertionError('unexpected refresh')))
    assert refresh_agent_mcp_tools(agent, preserve_prefix=True) == set()
    assert agent.valid_tool_names == {'daily_voice_read_evidence'}


def test_scoped_voice_worker_does_not_restore_broader_saved_tools():
    from tools.mcp_tool_agent import restore_agent_tool_prefix
    agent = SimpleNamespace(_daily_voice_scoped=True,
        tools=[{'function': {'name': 'daily_voice_read_evidence'}}],
        valid_tool_names={'daily_voice_read_evidence'})
    saved = {'tools':[{'function':{'name':'terminal'}}, {'function':{'name':'tool_search'}}]}
    assert restore_agent_tool_prefix(agent, saved) is False
    assert agent.valid_tool_names == {'daily_voice_read_evidence'}


def test_native_turn_validation_rejects_unadvertised_terminal(monkeypatch):
    from agent.turn_tool_validation import validate_tool_calls
    import sys
    import types
    import hermes_cli.observability.shared_metrics_model as metrics
    conversation = types.ModuleType('agent.conversation_loop')
    conversation._invalid_tool_name_error_content = lambda name, valid: 'tool unavailable'
    monkeypatch.setitem(sys.modules, 'agent.conversation_loop', conversation)
    monkeypatch.setattr(metrics, 'record_tool_call_quality', lambda *args, **kwargs: None)
    agent = SimpleNamespace(valid_tool_names={'daily_voice_read_evidence', 'daily_voice_write_draft',
        'kanban_complete', 'kanban_block'}, log_prefix='', _invalid_tool_retries=0, _invalid_json_retries=0,
        _repair_tool_call=lambda name: None, _buffer_vprint=lambda *args, **kwargs: None,
        _uniquify_tool_call_ids=lambda *args, **kwargs: None,
        _build_assistant_message=lambda *args: {'role':'assistant', 'content':''})
    call = SimpleNamespace(id='call_1', type='function',
        function=SimpleNamespace(name='terminal', arguments='{"command":"fixture"}'))
    messages = []
    verdict = validate_tool_calls(agent, SimpleNamespace(content='', tool_calls=[call]), 'tool_calls',
        messages=messages, conversation_history=[], api_call_count=1, effective_task_id='fixture')
    assert verdict.action == 'continue'
    assert any(message.get('role') == 'tool' and message.get('tool_call_id') == 'call_1'
               for message in messages)


def test_inline_tool_parse_fails_closed_for_scoped_worker(monkeypatch):
    from agent import tool_executor
    from agent import daily_voice_tool_scope as scope
    monkeypatch.setattr(tool_executor, '_canonical_tool_name', lambda name: name)
    monkeypatch.setattr(tool_executor, '_unwrap_tool_search_call', lambda agent, name, args, **kwargs: (name, args, None))
    monkeypatch.setattr(scope, 'guard_direct_tool_call', lambda name: (_ for _ in ()).throw(RuntimeError('denied')))
    monkeypatch.setenv('HERMES_TENANT', 'madhatter-daily-desk')
    monkeypatch.setenv('HERMES_KANBAN_TASK', 'fixture')
    monkeypatch.delenv('HERMES_DELEGATED_CHILD_CONTEXT', raising=False)
    call = SimpleNamespace(id='call_1', function=SimpleNamespace(name='memory', arguments='{}'))
    assert tool_executor._parse_tool_call(SimpleNamespace(_daily_voice_scoped=True), call).scope_block
    assert tool_executor._parse_tool_call(SimpleNamespace(_daily_voice_scoped=False), call).scope_block is None
    monkeypatch.delenv('HERMES_TENANT')
    assert tool_executor._parse_tool_call(SimpleNamespace(_daily_voice_scoped=True), call).scope_block
