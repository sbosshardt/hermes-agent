"""No provider, owner, credential or writable persistence handle is needed."""
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent import codex_runtime, conversation_loop as loop
from agent.managed_worker import accept_result, result_frame
from agent.runtime_session_child import ChildSessionStore
from agent.runtime_session_store import RuntimeSessionStore


@contextmanager
def _restricted(path, cls=RuntimeSessionStore):
    path.mkdir(mode=0o700)
    scope = {"session_id": "fixture"}
    pending = path / "pending.json"
    pending.write_text(json.dumps(dict(scope=scope, next_sequence=1, pending=[])))
    original = pending.read_bytes()
    rpc = Mock(side_effect=AssertionError("unexpected owner operation"))
    store = cls(rpc, scope, path)
    try:
        yield SimpleNamespace(_session_db=store, persistence=None, session_id="fixture",
                              api_mode="codex_responses")
        rpc.assert_not_called()
        assert pending.read_bytes() == original
    finally:
        # No reserved owner in this unit test; close the actual outbox lock.
        with patch.object(store, "finish"):
            store.close()


def _refused(result, calls=0, tokens=0):
    assert isinstance(result, dict), "unsupported transport admitted"
    accepted, usage = accept_result(result_frame(result))
    assert accepted["failed"] is True and accepted["completed"] is False
    assert accepted["failure_retryable"] is False
    assert accepted["failure_reason"] == "managed_route_unsupported"
    assert isinstance(accepted["final_response"], str) and accepted["final_response"]
    assert accepted["api_calls"] == calls
    assert usage == dict(input_tokens=tokens, output_tokens=0, total_tokens=tokens)


def _direct(agent):
    return codex_runtime.run_codex_app_server_turn(
        agent, user_message="x", original_user_message="x", messages=[], effective_task_id="t")


def test_direct_entry_cannot_trust_an_allowed_mode_label(tmp_path):
    with _restricted(tmp_path / "store") as agent, patch.object(
        codex_runtime, "_ensure_codex_session", side_effect=AssertionError("session reached")
    ) as ensure:
        _refused(_direct(agent))
        ensure.assert_not_called()


def test_writer_still_reaches_session():
    class Reached(Exception):
        pass

    with patch.object(codex_runtime, "_ensure_codex_session", side_effect=Reached):
        try:
            _direct(SimpleNamespace(_session_db=object(), persistence=SimpleNamespace(read_only=False)))
        except Reached:
            return
    raise AssertionError("direct writer was fenced")


def test_voice_bound_child_refused_before_dispatch(tmp_path):
    with _restricted(tmp_path / "child", ChildSessionStore) as agent:
        state = SimpleNamespace(messages=[], api_call_count=0)
        with patch.object(loop, "_codex_app_server_turn", side_effect=AssertionError("dispatched")):
            for mode in ("codex_app_server", "plugin", "", None, []):
                agent.api_mode = mode
                _refused(loop._turn_without_loop(agent, state, ""))
            del agent.api_mode
            _refused(loop._turn_without_loop(agent, state, ""))


def test_only_classified_modes_admitted(tmp_path):
    with _restricted(tmp_path / "known") as agent:
        for mode in ("codex_responses", "chat_completions", "anthropic_messages", "bedrock_converse"):
            agent.api_mode = mode
            assert loop._turn_without_loop(agent, SimpleNamespace(messages=[], api_call_count=0), "") is None


def test_compute_only_process_with_uncertain_store():
    agent = SimpleNamespace(api_mode="plugin")
    with patch("agent.runtime_session_store.is_worker_process", return_value=True):
        _refused(loop._turn_without_loop(agent, SimpleNamespace(messages=[], api_call_count=0), ""))


def _retry(agent, *, fallback, restart="continue", rebind_at="error"):
    # begin_iteration charges a slot before the guard/build. Only the 429
    # scenario starts with no previous call; other cases carry one prior call.
    prior = int(agent.api_mode != "codex_responses" or rebind_at == "build")
    state = SimpleNamespace(messages=[], api_call_count=prior + 1, retry_count=0, max_retries=3,
                            api_dispatches=prior)
    agent.session_prompt_tokens = agent.session_total_tokens = 7
    events = []

    def phase(fn, agent, state, **kw):
        if fn is loop.build_api_request:
            events.append(("build", agent.api_mode))
            if rebind_at == "build":
                agent.api_mode = fallback
        elif fn is loop.perform_api_call:
            events.append(("call", agent.api_mode))
            if len(events) == 2 and rebind_at == "error":
                raise RuntimeError("HTTP 429")
            return SimpleNamespace(action="break")
        elif fn is loop.handle_api_error:
            assert str(kw["api_error"]) == "HTTP 429"
            agent.api_mode = fallback
            state.retry_count += 1
            return SimpleNamespace(action=restart)
        else:
            assert fn is loop.nous_rate_limit_guard
        return SimpleNamespace(action="next")

    with patch.object(loop, "_run_phase", phase):
        result = loop._run_api_retry_loop(agent, state)
    return result, events


def test_429_rebind_stops_before_restart_or_retry(tmp_path):
    with _restricted(tmp_path / "rate") as agent:
        for restart in ("continue", "break"):
            agent.api_mode = "codex_responses"
            result, events = _retry(agent, fallback="codex_app_server", restart=restart)
            assert events == [("build", "codex_responses"), ("call", "codex_responses")]
            _refused(result, calls=1, tokens=7)


def test_retry_rechecks_before_build_and_send(tmp_path):
    with _restricted(tmp_path / "changed") as agent:
        agent.api_mode = "unverified"
        result, events = _retry(agent, fallback="codex_responses")
        assert not events
        _refused(result, calls=1, tokens=7)
        agent.api_mode = "codex_responses"
        result, events = _retry(agent, fallback=None, rebind_at="build")
        assert events == [("build", "codex_responses")]
        _refused(result, calls=1, tokens=7)


def test_allowed_retry_can_send(tmp_path):
    with _restricted(tmp_path / "allowed") as agent:
        result, events = _retry(agent, fallback="chat_completions")
        assert result is None
        assert events == [(op, mode) for mode in ("codex_responses", "chat_completions")
                          for op in ("build", "call")]


def _before_compaction(agent):
    from agent import turn_context
    agent._try_refresh_env_client_credentials = Mock()
    with (
        patch.object(loop, "begin_fast_mode_turn"), patch.object(loop, "held_stream_transforms", return_value=[]),
        patch.object(loop, "_install_safe_stdio"), patch.object(loop, "set_session_context"),
        patch.object(loop, "set_current_write_origin"), patch.object(turn_context, "parse_turn_author"),
        patch.object(turn_context, "recover_rotated_compression_session", return_value=None),
        patch("agent.bot_chain.on_turn_start"), patch("tools.skill_provenance.set_review_attended"),
        patch("agent.fallback_notice.surface_hidden_fallback"),
        patch.object(turn_context, "_publish_runtime_main", side_effect=AssertionError("unsafe prologue")),
    ):
        return loop._run_conversation_turn(agent, "x", conversation_history=[], moa_config={})


def test_init_fallback_cannot_be_silently_replaced(tmp_path):
    with _restricted(tmp_path / "init") as agent:
        agent.api_mode = "codex_app_server"
        agent._restore_primary_runtime = Mock(side_effect=AssertionError("forbidden init route replaced"))
        _refused(_before_compaction(agent))


def test_restore_checked_before_prologue_and_compaction(tmp_path):
    with _restricted(tmp_path / "restore") as agent:
        agent._restore_primary_runtime = Mock(side_effect=lambda: setattr(agent, "api_mode", "codex_app_server"))
        _refused(_before_compaction(agent))
        agent._restore_primary_runtime.assert_called_once_with()


def test_pre_turn_refusal_cleans_up_without_reusing_prior_user_boundary(tmp_path):
    from contextlib import nullcontext

    with _restricted(tmp_path / "cached") as agent:
        agent.api_mode = "codex_app_server"
        agent._current_turn_id = "old"
        agent._try_refresh_env_client_credentials = Mock()
        prior = [{"role": "user", "content": "x"}]
        with (
            patch("tools.vision_tools_history_budget.native_turn_images", return_value=nullcontext()),
            patch("agent.chat_completion_helpers._reset_stale_streak"),
            patch("agent.turn_tool_tally.reset"), patch("agent.turn_tool_tally.export"),
            patch("agent.turn_finalizer.fence_result_reply"), patch("agent.turn_finalizer.settle_held_final"),
            patch("agent.primary_auth_fallback.lead_failed_turn_with_primary_auth"),
            patch("agent.voice_turn_route.end_voice_turn_route") as voice,
            patch("agent.prompt_cache_lifecycle.end_turn_prompt_cache_warming") as warming,
            patch.object(loop, "begin_fast_mode_turn"), patch.object(loop, "held_stream_transforms", return_value=[]),
            patch.object(loop, "build_turn_context", side_effect=AssertionError("unsafe context build")),
            patch("agent.turn_context.export_current_turn_boundary", side_effect=AssertionError("old row")),
            patch.object(loop, "_close_durable_failed_turn", side_effect=AssertionError("prior tail")),
        ):
            result = loop.run_conversation(agent, "x", conversation_history=prior, moa_config={})
        _refused(result)
        assert result["messages"] == prior
        voice.assert_called_once_with(agent)
        warming.assert_called_once_with(agent)


def test_outer_rebind_stops_before_next_preflight(tmp_path):
    from agent.turn_context import TurnContext

    with _restricted(tmp_path / "outer") as agent:
        agent.iteration_budget = SimpleNamespace(remaining=1)
        agent.max_iterations = 2
        agent._try_refresh_env_client_credentials = Mock()
        ctx = TurnContext("x", "x", [], [], "prompt", "task", "turn", 0)

        def rebind(agent, state, prelude):
            agent.api_mode = "codex_app_server"
            return "continue", None

        with (
            patch.object(loop, "begin_fast_mode_turn"), patch.object(loop, "held_stream_transforms", return_value=[]),
            patch.object(loop, "build_turn_context", return_value=ctx),
            patch("agent.voice_turn_route.begin_voice_turn_route", return_value="prompt"),
            patch.object(loop, "play_prelude", rebind),
            patch.object(loop, "_run_phase", side_effect=AssertionError("unsafe iteration")),
        ):
            _refused(loop._run_conversation_turn(agent, "x", moa_config={}))


def test_precharged_slot_is_not_a_request(tmp_path):
    with _restricted(tmp_path / "precharged") as agent:
        agent.api_mode = "codex_app_server"
        state = SimpleNamespace(messages=[], api_call_count=1, api_dispatches=0, retry_count=0, max_retries=3)
        with patch.object(loop, "_run_phase", side_effect=AssertionError("unexpected phase")):
            _refused(loop._run_api_retry_loop(agent, state))


def test_goal_continuation_refusal_stops_before_another_judgment(tmp_path):
    from contextlib import nullcontext
    from gateway import session_kanban as kanban
    from hermes_cli import goals

    context = dict(task_id="test", run_id=1, skills=[], context="", goal_mode=True,
                   goal_text="goal", goal_max_turns=3)
    frame = {"text": "x", "policy": {"kanban_json": json.dumps(context)}}
    with _restricted(tmp_path / "goal") as agent:
        agent.api_mode = "codex_app_server"
        refusal = _before_compaction(agent)
        agent.run_conversation = Mock(side_effect=[{"final_response": "first"}, refusal])
        observed = []
        goal_loop = goals.run_kanban_goal_loop

        def drive(**kwargs):
            run_turn = kwargs["run_turn"]

            def capture(prompt):
                observed.append(run_turn(prompt))
                return observed[-1]

            kwargs["run_turn"] = capture
            return goal_loop(**kwargs)

        with (
            patch("agent.skill_commands.build_preloaded_skills_prompt", return_value=("", [], [])),
            patch("agent.kanban_turn_recovery.recover_failed_kanban_turns"),
            patch.object(kanban, "_stored_conversation", return_value=[]),
            patch.object(kanban, "_record_worker_result") as record,
            patch("hermes_cli.kanban_db_connect.connect_closing", side_effect=lambda: nullcontext(None)),
            patch("hermes_cli.kanban_db.goal_run_status", return_value="running"),
            patch("hermes_cli.kanban_db.block_task") as block,
            patch("hermes_cli.kanban_db.redact_review_value", side_effect=str),
            patch("agent.portal_tags.get_affinity_scope", return_value="test"),
            patch.object(goals, "run_kanban_goal_loop", drive),
            patch.object(goals, "judge_goal", return_value=("continue", "more", False, False, False)) as judge,
        ):
            result = kanban._run_worker_turns(agent, frame, [])
        judge.assert_called_once_with("goal", "first")
        block.assert_not_called()
        assert agent.run_conversation.call_count == 2
        assert observed == [dict(response=refusal["final_response"], failed=True,
                                 failure_reason="managed_route_unsupported")]
        assert result is refusal
        _refused(result)
        record.assert_called_once_with(context, 1, refusal["final_response"])


def _compression(agent):
    from agent import agent_init
    config = {"compression": {"checkpoint_required": "yes"}}
    with patch.object(agent_init, "_compression_threshold", return_value=(0.5, True)):
        return agent_init._parse_compression_config(agent, config)


def test_checkpoint_guard_still_blocks_writer_and_protects_allowed_worker(tmp_path):
    try:
        _compression(SimpleNamespace(api_mode="codex_app_server", _session_db=object()))
    except RuntimeError as exc:
        assert "BLOCKED_MISSING_PREREQUISITE" in str(exc)
    else:
        raise AssertionError("unprotected app-server writer")
    with _restricted(tmp_path / "checkpoint") as agent:
        assert _compression(agent).checkpoint_required is True


def test_checkpoint_conflict_finishes_managed_execution(tmp_path):
    import os
    import sys
    from contextlib import nullcontext
    from agent import managed_worker as worker
    from agent.worker_route_binding import PreparedWorkerRoute
    from gateway import session_kanban as kanban

    scope = dict(epoch=1, generation=1, session_id="fixture", execution_id="test")
    context = {"task_id": "test"}
    frame = dict(scope=scope, home=str(tmp_path), policy={"kanban_json": json.dumps(context)},
                 route="test", api_key=None, user_id=None, chat_id=None, text="x")
    policy = SimpleNamespace(source="kanban", skills_prompt="", model="test", provider="test",
                             base_url="", toolsets=[], max_turns=2, reasoning_config=None,
                             ignore_rules=True, pass_session_id=False, config=dict)
    events = []
    controls = Mock()
    controls.finish.wait.side_effect = lambda timeout: events.append("finish_ack") or True
    channel = Mock()
    channel.send.side_effect = lambda kind, **kw: events.append(kind)
    rpc = Mock()

    def persist(method, **data):
        if method == "worker.adopt":
            return {"owner_epoch": 1}
        assert method == "worker.persist" and data["sequence"] == 1 and data["payload"] == {}
        events.append(data["operation"])
        return {}

    rpc.side_effect = persist

    def construct(**kwargs):
        assert isinstance(kwargs["session_db"], RuntimeSessionStore)
        assert kwargs["_prepared_worker_route"] is prepared
        # Inject a late constructor conflict, not a pre-adoption route that should never pass.
        agent = SimpleNamespace(_session_db=kwargs["session_db"], api_mode="codex_app_server")
        _compression(agent)
        raise AssertionError("constructor accepted an uncheckpointable wire")

    # Execute the worker synchronously without installing process policy, starting
    # control threads, opening a socket, or constructing a provider client.
    prepared = PreparedWorkerRoute("test", "test", "test", "https://fixture.invalid/v1",
                                   "codex_responses", "fixture-key")
    route = SimpleNamespace(construct_kwargs=lambda frame: {}, checkpoint_agent_kwargs=lambda cfg: {},
                            routing_agent_kwargs=lambda *a: {}, worker_route=lambda *a: prepared)
    modules = {
        "hermes_scope": Mock(), "terminal_backends.process_registry": Mock(),
        "gateway.session_policy": SimpleNamespace(restore_policy=lambda frame: policy,
            policy_scope=lambda *a, **kw: nullcontext(), register_worker_hooks=Mock()),
        "gateway.session_worker_construct": route, "run_agent": SimpleNamespace(AIAgent=construct),
        "approval.gate": Mock(), "approval.context": Mock(), "agent.title_generator": Mock(),
    }
    with (
        patch.dict(sys.modules, modules), patch.dict(os.environ, {}),
        patch.object(worker, "bind_worker_policy"), patch.object(worker, "discover_profile_mcp"),
        patch.object(worker, "WorkerControls", return_value=controls),
        patch("agent.runtime_session_store.WorkerRPC", return_value=rpc),
        patch.object(RuntimeSessionStore, "_save") as save,
        patch.object(kanban, "bind_worker_context"), patch.object(kanban, "_record_worker_result") as record,
        patch("hermes_cli.turn_exit.credential_failure_flags", return_value={}),
        patch.object(kanban, "run_worker_turns", side_effect=AssertionError("turn started")),
    ):
        try:
            worker.execute(frame, channel)
        except RuntimeError as exc:
            raise AssertionError("worker lost instead of returning a refusal") from exc
    assert events == ["ready", "result", "finish_ack", "execution.finish", "finished"]
    result = channel.send.call_args_list[1].kwargs["result"]
    _refused(result)
    record.assert_called_once_with(context, 1, result["final_response"])
    assert save.call_args.args[0] == dict(scope=scope, next_sequence=2, pending=[])
    rpc.close.assert_called_once_with()


def _reserved_batch(tmp_path, conflict, *, fault=None):
    """Drive the tool through real reservation, constructor guard and child close, never dispatch."""
    import sys
    from contextlib import nullcontext
    from agent.subagents import spawn
    from agent.managed_route import ManagedRouteRefused
    from agent import conversation_compression_checkpoint as checkpoint

    tasks = [{"goal": "fixture"} for _ in range(conflict + 1)]  # one more must never reserve
    modes = ["codex_responses"] * (conflict - 1) + ["codex_app_server", "codex_responses"]
    routes = [SimpleNamespace(error=None, routing_cfg={}, reasoning_effort=None, profile_home=None,
                              report=lambda: None, creds=dict(provider="test", model="test", base_url="",
                                                              api_key=None, api_mode=mode)) for mode in modes]
    stores, events, built = [], [], []

    def receipt(method, **entry):
        assert method == "worker.persist"
        seq = entry["sequence"]
        if entry["operation"] == "child.reserve":
            events.append(("reserve", seq))
            return {"child": dict(session_id=str(seq), execution_id=f"fixture:{seq}")}
        assert entry["operation"] == "execution.finish" and seq == 1 and entry["payload"] == {}
        events.append(("finish", int(entry["session_id"])))
        return {}

    def construct(session_db, session_id, api_mode, **kwargs):
        assert isinstance(session_db, ChildSessionStore) and session_id == session_db.reserved_session_id
        assert kwargs["skip_memory"] is False
        stores.append(session_db)
        if len(stores) == conflict:
            assert parent._active_children == built and len(built) == conflict - 1
            if fault is not None:
                raise fault
        child = SimpleNamespace(_session_db=session_db, session_id=session_id, api_mode=api_mode,
                                close=Mock(wraps=session_db.close))
        assert _compression(child).checkpoint_required
        built.append(child)
        return child

    def resolve(*args, override_api_mode, **kwargs):
        return dict(provider="test", base_url="", api_mode=override_api_mode)

    modules = {
        "run_agent": SimpleNamespace(AIAgent=construct), "hermes_cli.lifecycle": Mock(),
        "agent.delegation_context": SimpleNamespace(delegated_child_context=nullcontext),
        "agent.subagents.routes": SimpleNamespace(delegated_profile_scope=nullcontext),
        "agent.subagents.resumable": Mock(), "agent.subagents.output_schema": Mock(),
        "agent.prompt_cache_scope": Mock(),
        "agent.subagents.live_log": SimpleNamespace(create_live_transcripts=lambda *a, **k: (None, [], []),
                                                     wrap_progress_callback=Mock()),
        "agent.subagents.auto_resume": SimpleNamespace(refuse_waiting_duplicates=lambda t, r, p: r),
    }
    dispatch = Mock(side_effect=AssertionError("refused batch dispatched"))
    with (
        _restricted(tmp_path / f"reserved-{conflict}-{type(fault).__name__}") as parent,
        patch.object(parent._session_db, "rpc", side_effect=receipt),
        patch.object(RuntimeSessionStore, "_save"), patch.dict(sys.modules, modules),
        patch.object(checkpoint, "checkpoint_required_from_config", return_value=True),
        patch.multiple(spawn, delegate_tool_config=Mock(_get_max_iterations=lambda: 2, _load_config=dict),
                       is_spawn_paused=lambda: False, _get_max_spawn_depth=lambda: 2,
                       _get_max_concurrent_children=lambda: len(tasks), _get_orchestrator_enabled=lambda: False,
                       _normalize_task_list=lambda *a: (tasks, None), _coerce_task_schemas=lambda *a: ([], None),
                       _coerce_task_images=lambda *a: ([], None), _routes_for=lambda *a: (routes, None),
                       _oneshot_spawn_budget=lambda *a: None, _parent_live_home=lambda p: tmp_path,
                       _announce_batch=Mock(), _capture_origin=Mock(), _resolve_child_runtime=resolve,
                       _resolve_child_toolsets=lambda *a: ([], []), _build_child_system_prompt=Mock(),
                       _build_child_progress_callback=Mock(return_value=None), _resolve_workspace_hint=Mock(),
                       _open_child_persistence=Mock(return_value=None), _resolve_child_credential_pool=Mock(),
                       _apply_child_compression_cap=Mock(), _reserve_child_transcript=Mock(),
                       pin_child_service_tier=Mock(), _Batch=dispatch, _run_batch=dispatch),
    ):
        parent._active_children = []
        try:
            try:
                result = json.loads(spawn.delegate_task(parent_agent=parent, tasks=tasks))
            except ManagedRouteRefused as exc:
                raise AssertionError(f"constructor refusal escaped; receipts: {events}") from exc
            dispatch.assert_not_called()
            assert events == ([("reserve", i) for i in range(1, conflict + 1)] +
                              [("finish", conflict)] + [("finish", i) for i in range(1, conflict)])
            assert not parent._active_children and not parent._session_db._outbox_owner.closed
            assert all(store._outbox_owner.closed and not store.journal["pending"] for store in stores)
            for child in built:
                assert child._owns_session_db
                child.close.assert_called_once_with()
            return result
        finally:
            for store in stores:  # drop fixture locks even on the broken baseline, without faking finish
                if not store._outbox_owner.closed:
                    RuntimeSessionStore.close(store)


def test_reserved_first_constructor_refusal(tmp_path):
    _refused(_reserved_batch(tmp_path, 1))


def test_reserved_second_constructor_refusal_releases_sibling(tmp_path):
    _refused(_reserved_batch(tmp_path, 2))


def test_reserved_value_error_keeps_tool_error_and_cleanup(tmp_path):
    assert _reserved_batch(tmp_path, 2, fault=ValueError("pin")) == {"error": "pin"}


def test_reserved_unrelated_runtime_error_is_not_a_route_refusal(tmp_path):
    fault = RuntimeError("unrelated")
    try:
        _reserved_batch(tmp_path, 1, fault=fault)
    except RuntimeError as exc:
        assert exc is fault
    else:
        raise AssertionError("unrelated runtime error swallowed")


def _schema_child(child, first, correction):
    """Run the real correction, result assembly and settlement without starting a worker."""
    from agent.subagents import spawn

    child._delegate_output_schema = {"type": "object", "required": ["ok"]}
    child.run_conversation = Mock(return_value=correction)
    with (
        patch.object(spawn, "_Heartbeat"),
        patch.object(spawn._ChildRun, "seed_workspace"),
        patch.object(spawn._ChildRun, "await_child", return_value=(first, None, False)),
        patch.object(spawn._ChildRun, "account_background_processes"),
        patch.object(spawn._ChildRun, "emit_complete") as complete,
        patch.object(spawn._ChildRun, "cleanup", autospec=True) as cleanup,
    ):
        entry = spawn._run_single_child(0, "fixture", child, SimpleNamespace())
    cleanup.assert_called_once()
    complete.assert_called_once()
    run = cleanup.call_args.args[0]
    assert run.final_entry == entry
    assert complete.call_args.args[1]["status"] == entry["status"]
    assert run.turn_exit_reason == complete.call_args.args[0].get("turn_exit_reason")
    return json.loads(json.dumps(entry))


def _schema_refusal(child, history):
    child.api_mode = "codex_app_server"
    return loop._turn_without_loop(child, SimpleNamespace(messages=history, api_call_count=0), "")


def _assert_terminal_entry(entry, refusal, calls):
    assert entry["status"] == "failed" and entry["exit_reason"] == "error", entry
    assert entry["truncated"] is False and entry["api_calls"] == calls
    assert entry["failure_reason"] == "managed_route_unsupported"
    assert entry["failure_retryable"] is False
    assert entry["summary"] == entry["error"] == refusal["error"]
    assert entry.get("schema_valid") is not True and "schema_note" not in entry


def test_schema_initial_route_refusal_never_retries(tmp_path):
    with _restricted(tmp_path / "initial", ChildSessionStore) as child:
        first = _schema_refusal(child, [])
        _refused(first)
        entry = _schema_child(child, first, dict(final_response='{"ok":true}', api_calls=1))
        child.run_conversation.assert_not_called()
        assert "schema_retries" not in entry
        _refused(first)
        _assert_terminal_entry(entry, first, 0)


def test_schema_correction_route_refusal_overrides_completed_turn(tmp_path):
    with _restricted(tmp_path / "correction", ChildSessionStore) as child:
        history = [{"role": "user", "content": "x"}, {"role": "assistant", "content": "not JSON"}]
        first = dict(completed=True, failed=False, final_response="not JSON", messages=history,
                     turn_exit_reason="completed", api_calls=2)
        child.api_mode = "codex_app_server"
        child._try_refresh_env_client_credentials = Mock()
        with (
            patch.object(loop, "begin_fast_mode_turn"), patch.object(loop, "held_stream_transforms", return_value=[]),
            patch.object(loop, "build_turn_context", side_effect=AssertionError("unsafe context build")),
        ):
            refusal = loop._run_conversation_turn(child, "correct", conversation_history=history, moa_config={})
        _refused(refusal)
        entry = _schema_child(child, first, refusal)
        child.run_conversation.assert_called_once()
        assert entry["schema_retries"] == 1
        _assert_terminal_entry(entry, refusal, 2)
        _refused(first, calls=2)
        assert first["turn_exit_reason"] == "managed_route_before_turn"
        assert first["messages"] == history  # no correction user row, no duplicate prior turn


def test_schema_normal_correction_still_runs_once(tmp_path):
    with _restricted(tmp_path / "normal", ChildSessionStore) as child:
        history = [{"role": "assistant", "content": "not JSON"}]
        first = dict(completed=True, final_response="not JSON", messages=history, api_calls=2)
        correction = dict(completed=True, final_response='{"ok":true}', api_calls=1)
        entry = _schema_child(child, first, correction)
        child.run_conversation.assert_called_once()
        kwargs = child.run_conversation.call_args.kwargs
        assert kwargs["conversation_history"] == history and "OUTPUT CONTRACT" in kwargs["user_message"]
        assert entry["status"] == entry["exit_reason"] == "completed"
        assert entry["summary"] == correction["final_response"] and entry["api_calls"] == 3
        assert entry["schema_valid"] is True and entry["schema_retries"] == 1
        assert "failure_reason" not in entry and "failure_retryable" not in entry
