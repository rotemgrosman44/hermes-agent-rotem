"""Regression tests for bounded tool-result UI projections."""

from types import SimpleNamespace

from agent import tool_executor
from agent.tool_executor import _commit_tool_result, _ToolCallRef
from tools.budget_config import BudgetConfig


def test_large_tool_result_progress_uses_persisted_preview(monkeypatch):
    raw_result = "x" * 120_000
    bounded_result = (
        "<persisted-output>\n"
        "Full output saved to: /profile/cache/spillover/call.txt\n"
        "Preview (first 10 chars):\nxxxxxxxxxx\n"
        "</persisted-output>"
    )
    progress = []

    monkeypatch.setattr(tool_executor, "observe_onboarding_result", lambda _agent, _name, _args, result: result)
    monkeypatch.setattr(tool_executor, "get_active_env", lambda _task_id: None)
    monkeypatch.setattr(tool_executor, "maybe_persist_tool_result", lambda **_kwargs: bounded_result)
    monkeypatch.setattr(tool_executor, "note_tool_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_executor.plugin_live_notes, "attach_to_tool_message", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_executor, "_flush_session_db_after_tool_progress", lambda *_args, **_kwargs: True)

    def on_progress(*_args, **kwargs):
        progress.append(kwargs.get("result"))

    agent = SimpleNamespace(
        verbose_logging=False,
        tool_progress_callback=on_progress,
        tool_complete_callback=None,
        _current_tool="skill_view",
        _touch_activity=lambda *_args: None,
        _subdirectory_hints=SimpleNamespace(check_tool_call=lambda *_args: ""),
        _tool_result_content_for_active_model=lambda _name, result: result,
    )
    ref = tool_executor._ToolCallRef("skill_view", {}, "task", "call-1", [])

    committed = tool_executor._commit_tool_result(
        agent,
        [],
        ref,
        raw_result,
        budget=BudgetConfig(default_result_size=100_000),
        tool_duration=0.01,
        is_error=False,
        blocked=False,
        effect_disposition=None,
    )

    assert committed is not None
    assert committed[0] == bounded_result
    assert progress == [bounded_result]
    assert len(progress[0]) < len(raw_result)
