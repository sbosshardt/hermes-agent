"""Worker auto-recall counters update an existing session and do not create one."""
from persistence.sqlite.conversation._store.sessions import get_session
from tests.persistence_sqlite.workers._runtime_worker import setup_store


def test_worker_auto_recall_metrics_round_trip(backend, scope_a, tmp_path):
    owner = backend.open(scope_a)
    holder, store, _scope = setup_store(owner, tmp_path)
    try:
        store.update_auto_recall_metrics("owned", attempts=1, failures=0, latency_ms=12)
        store.update_auto_recall_metrics("owned", attempts=1, failures=1, latency_ms=4)
        row = get_session(holder, "owned")
        assert row is not None
        foreign = get_session(holder, "foreign")
        assert foreign is not None
        assert row["auto_recall_attempt_count"] == 2
        assert row["auto_recall_success_count"] == 1
        assert row["auto_recall_failure_count"] == 1
        assert row["auto_recall_total_latency_ms"] == 16
        assert row["auto_recall_min_latency_ms"] == 4
        assert row["auto_recall_max_latency_ms"] == 12
        assert foreign["auto_recall_attempt_count"] == 0
        projected = owner.sessions.get("owned").as_session_row()
        assert {key: value for key, value in projected.items() if key.startswith("auto_recall_")} == {
            "auto_recall_attempt_count": 2, "auto_recall_success_count": 1, "auto_recall_failure_count": 1,
            "auto_recall_total_latency_ms": 16, "auto_recall_min_latency_ms": 4, "auto_recall_max_latency_ms": 12,
        }
    finally:
        store.close()


def test_failed_prefetch_round_trips_as_failure_through_worker(backend, scope_a, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from agent.turn_context import _memory_turn_start_and_prefetch

    owner = backend.open(scope_a)
    _holder, store, _scope = setup_store(owner, tmp_path)
    try:
        memory = MagicMock()
        memory.prefetch_all.side_effect = TimeoutError("private")
        agent = SimpleNamespace(_session_db=store, _session_db_created=True, session_id="owned",
                                _user_turn_count=1, _memory_manager=memory)
        assert _memory_turn_start_and_prefetch(agent, "What did we decide?", None, "") == ""
        row = owner.sessions.get("owned")
        assert (row.auto_recall_attempt_count, row.auto_recall_success_count, row.auto_recall_failure_count) == (1, 0, 1)
    finally:
        store.close()

