"""A managed worker must refuse an unsupported wire before provider recovery."""
from types import SimpleNamespace
from unittest.mock import patch

from agent import codex_runtime, conversation_loop as loop
from agent.managed_worker import accept_result, result_frame


def _worker(**extra):
    agent = SimpleNamespace(
        api_mode="plugin",
        messages=[],
        session_prompt_tokens=0,
        session_completion_tokens=0,
        session_total_tokens=0,
        session_cache_read_tokens=0,
        session_cache_write_tokens=0,
        session_reasoning_tokens=0,
    )
    for key, value in extra.items():
        setattr(agent, key, value)
    return agent


def _state(**extra):
    state = SimpleNamespace(messages=[], retry_count=0, max_retries=3, api_call_count=0)
    for key, value in extra.items():
        setattr(state, key, value)
    return state


def _refused(result, calls=0):
    assert isinstance(result, dict), "unsupported transport admitted"
    accepted, _usage = accept_result(result_frame(result))
    assert accepted["failed"] is True
    assert accepted["completed"] is False
    assert accepted["failure_retryable"] is False
    assert accepted["failure_reason"] == "managed_route_unsupported"
    assert isinstance(accepted["final_response"], str) and accepted["final_response"]
    assert accepted["api_calls"] == calls


def test_unsupported_wire_stops_before_provider_recovery():
    agent = _worker()
    events = []

    def phase(fn, agent, state, **kw):
        events.append(fn.__name__)
        return SimpleNamespace(action="break")

    with patch("agent.runtime_session_store.is_worker_process", return_value=True), patch.object(loop, "_run_phase", phase):
        result = loop._run_api_retry_loop(agent, _state())
    assert events == []
    _refused(result)


def test_error_rebind_rechecks_before_next_build():
    agent = _worker(api_mode="chat_completions")
    events = []

    def phase(fn, agent, state, **kw):
        events.append((fn.__name__, agent.api_mode))
        if len(events) > 6:
            return SimpleNamespace(action="break")
        if fn is loop.perform_api_call and agent.api_mode == "chat_completions":
            raise RuntimeError("HTTP 429")
        if fn is loop.handle_api_error:
            agent.api_mode = "plugin"
            state.retry_count += 1
            return SimpleNamespace(action="continue")
        if fn is loop.perform_api_call:
            return SimpleNamespace(action="break")
        return SimpleNamespace(action="next")

    with patch("agent.runtime_session_store.is_worker_process", return_value=True), patch.object(loop, "_run_phase", phase):
        result = loop._run_api_retry_loop(agent, _state(api_call_count=1))
    assert events == [
        ("nous_rate_limit_guard", "chat_completions"),
        ("build_api_request", "chat_completions"),
        ("perform_api_call", "chat_completions"),
        ("handle_api_error", "chat_completions"),
    ]
    _refused(result, calls=1)


def test_allowed_wire_can_reach_the_call():
    agent = _worker(api_mode="chat_completions")
    events = []

    def phase(fn, agent, state, **kw):
        events.append(fn.__name__)
        if fn is loop.perform_api_call:
            return SimpleNamespace(action="break")
        return SimpleNamespace(action="next")

    with patch("agent.runtime_session_store.is_worker_process", return_value=True), patch.object(loop, "_run_phase", phase):
        result = loop._run_api_retry_loop(agent, _state())
    assert result is None
    assert events == ["nous_rate_limit_guard", "build_api_request", "perform_api_call"]


def test_unclassified_turn_refuses_before_app_server_dispatch():
    agent = _worker(api_mode="codex_app_server")
    state = _state()
    with (
        patch("agent.runtime_session_store.is_worker_process", return_value=True),
        patch.object(loop, "_codex_app_server_turn", side_effect=AssertionError("dispatched")),
    ):
        _refused(loop._turn_without_loop(agent, state, ""))


def test_ordinary_process_is_not_fenced():
    agent = _worker(api_mode="plugin")
    events = []

    def phase(fn, agent, state, **kw):
        events.append(fn.__name__)
        return SimpleNamespace(action="break")

    with patch.object(loop, "_run_phase", phase):
        result = loop._run_api_retry_loop(agent, _state())
    assert result is None
    assert events == ["nous_rate_limit_guard"]


def test_ordinary_writer_still_reaches_app_server_session():
    agent = _worker(api_mode="codex_responses")
    with patch.object(codex_runtime, "_ensure_codex_session", side_effect=AssertionError("session reached")):
        try:
            codex_runtime.run_codex_app_server_turn(
                agent, user_message="x", original_user_message="x", messages=[], effective_task_id="t")
        except AssertionError as exc:
            assert str(exc) == "session reached"
            return
    raise AssertionError("ordinary writer was fenced")


def test_direct_app_server_entry_cannot_trust_an_allowed_label():
    agent = _worker(api_mode="codex_responses")
    with (
        patch("agent.runtime_session_store.is_worker_process", return_value=True),
        patch.object(codex_runtime, "_ensure_codex_session", side_effect=AssertionError("session reached")),
    ):
        _refused(codex_runtime.run_codex_app_server_turn(
            agent, user_message="x", original_user_message="x", messages=[], effective_task_id="t"))
