"""Best-effort recall writes are bounded and never enter transcript recovery."""
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.turn_context import _memory_turn_start_and_prefetch
from persistence import PermanentStoreError, StoreContention
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId
from persistence.sqlite import _holder as holder_module
from persistence.sqlite._backend import SQLiteBackend
from persistence.sqlite._state import dbfile, health
from persistence_assembly import open_persistence, profile_scope


@pytest.fixture
def local_store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.sessions.create(NewSession(session_id="owned", source="cli"))
        yield store


def test_direct_prefetch_accounts_success_and_failure_without_upsert(local_store):
    memory = MagicMock()
    memory.prefetch_all.side_effect = ["fact", TimeoutError("private"), "another fact"]
    agent = SimpleNamespace(_session_db_created=True, session_id="owned", _user_turn_count=1,
                            persistence=local_store, _session_db=local_store, _memory_manager=memory)
    assert _memory_turn_start_and_prefetch(agent, "What did we decide?", None, "") == "fact"
    assert _memory_turn_start_and_prefetch(agent, "What did we decide?", None, "") == ""
    row = local_store.sessions.get("owned")
    assert (row.auto_recall_attempt_count, row.auto_recall_success_count, row.auto_recall_failure_count) == (2, 1, 1)
    agent.session_id = "missing"
    assert _memory_turn_start_and_prefetch(agent, "What did we decide?", None, "") == "another fact"
    assert local_store.sessions.get("missing") is None


def test_optional_writer_cannot_use_closed_backend_with_shared_holder(tmp_path):
    scope = profile_scope(home=tmp_path)
    owned = SessionId("owned")
    with open_persistence(scope) as reader_backing:
        reader_backing.sessions.create(NewSession(session_id=owned, source="cli"))
        peer = SQLiteBackend({scope.hermes_home_key: tmp_path / "state.db"})
        try:
            peer_store = peer.open(scope)
            repo = peer_store.sessions
            assert repo.get(owned) is not None
            assert peer_store.holder() is reader_backing._bound_store().holder()
        finally:
            peer.close()
        with pytest.raises(RuntimeError, match="used after close"):
            repo.update_auto_recall_metrics(owned, attempts=1, latency_ms=12)
        assert reader_backing.sessions.get(owned).auto_recall_attempt_count == 0


@pytest.mark.parametrize("detach", ["close", "reopen"])
def test_optional_writer_refuses_detached_shared_holder_in_admission_gap(tmp_path, monkeypatch, detach):
    scope = profile_scope(home=tmp_path)
    owned = SessionId("owned")
    at_mutex, resume = Event(), Event()
    acquire_mutex = holder_module.writer_mutex_until

    @contextmanager
    def pause_before_mutex(*args, **kwargs):
        at_mutex.set()
        assert resume.wait(timeout=5)
        with acquire_mutex(*args, **kwargs):
            yield

    with open_persistence(scope) as sibling:
        sibling.sessions.create(NewSession(session_id=owned, source="cli"))
        peer = SQLiteBackend({scope.hermes_home_key: tmp_path / "state.db"})
        try:
            peer_store = peer.open(scope)
            assert peer_store.holder() is sibling._bound_store().holder()
            monkeypatch.setattr(holder_module, "writer_mutex_until", pause_before_mutex)
            with ThreadPoolExecutor(max_workers=2) as pool:
                update = pool.submit(peer_store.sessions.update_auto_recall_metrics, owned,
                                     attempts=1, latency_ms=12)
                try:
                    assert at_mutex.wait(timeout=2)
                    pool.submit(getattr(peer, detach)).result(timeout=2)
                finally:
                    resume.set()
                if detach == "close":
                    with pytest.raises(RuntimeError, match="used after close"):
                        update.result(timeout=2)
                else:
                    update.result(timeout=2)
            assert sibling.sessions.get(owned).auto_recall_attempt_count == 0
        finally:
            peer.close()


@pytest.mark.parametrize("contention", ["local", "sqlite"])
def test_optional_writer_refuses_while_contended_and_restores_sqlite_budget(local_store, contention):
    holder = local_store._bound_store().holder()
    conn = holder._conn
    previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    blocker = None
    if contention == "local":
        holder._lock.acquire()
    else:
        blocker = sqlite3.connect(holder.db_path)
        blocker.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with pytest.raises(StoreContention):
            local_store.sessions.update_auto_recall_metrics("owned", attempts=1, latency_ms=12)
        # 0.05s mutex and 0.1s SQLite budgets; leave room for scheduling on shared CI.
        assert time.monotonic() - started < 0.6
    finally:
        if blocker is not None:
            blocker.close()
        else:
            holder._lock.release()
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == previous
    assert local_store.sessions.get("owned").auto_recall_attempt_count == 0
    local_store.sessions.update_auto_recall_metrics("owned", attempts=1, latency_ms=12)
    assert local_store.sessions.get("owned").auto_recall_attempt_count == 1


def test_trigger_failure_rolls_back_without_repair_or_maintenance(local_store, monkeypatch):
    holder = local_store._bound_store().holder()
    holder._write_sql("CREATE TRIGGER fail_optional BEFORE UPDATE OF auto_recall_attempt_count ON sessions "
                      "BEGIN SELECT RAISE(FAIL, 'fts5: messages_fts corrupt'); END")
    attempted = []

    def forbidden(*args, **kwargs):
        attempted.append(True)
        raise AssertionError("telemetry must not repair or checkpoint")

    monkeypatch.setattr(holder, "_try_wal_checkpoint", forbidden)
    monkeypatch.setattr("persistence.sqlite._holder._enter_fts_fail_open", forbidden)
    writes_before = holder._write_count
    with pytest.raises(PermanentStoreError, match="fts5: messages_fts corrupt") as refusal:
        local_store.sessions.update_auto_recall_metrics("owned", attempts=1, latency_ms=9)
    assert isinstance(refusal.value.__cause__, sqlite3.IntegrityError)
    assert not attempted and not holder._conn.in_transaction
    assert holder._write_count == writes_before
    assert local_store.sessions.get("owned").auto_recall_attempt_count == 0


@pytest.mark.platforms("linux", "macos")
def test_optional_writer_refuses_busy_header_probe_before_sql(local_store):
    holder = local_store._bound_store().holder()
    statements = []
    holder._conn.set_trace_callback(statements.append)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, dbfile._HEADER_PROBE_LOCK:
            pending = pool.submit(local_store.sessions.update_auto_recall_metrics,
                                  "owned", attempts=1, latency_ms=12)
            with pytest.raises(StoreContention, match="header"):
                pending.result(timeout=2)
    finally:
        holder._conn.set_trace_callback(None)
    assert not statements
    assert local_store.sessions.get("owned").auto_recall_attempt_count == 0


@pytest.mark.parametrize("header", [None, 0], ids=["unreadable", "unstamped"])
def test_optional_writer_refuses_unverifiable_header(local_store, monkeypatch, header):
    with monkeypatch.context() as patch:
        patch.setattr("persistence.sqlite._holder._read_sqlite_application_id",
                      lambda *args, **kwargs: header)
        with pytest.raises(StoreContention, match="header"):
            local_store.sessions.update_auto_recall_metrics("owned", attempts=1, latency_ms=12)
    assert local_store.sessions.get("owned").auto_recall_attempt_count == 0


def test_optional_writer_refuses_busy_health_latch_without_sql_or_backend_wait(local_store):
    store = local_store._bound_store()
    conn = store.holder()._conn
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool, health._lock:
            update = pool.submit(local_store.sessions.update_auto_recall_metrics,
                                 "owned", attempts=1, latency_ms=12)
            with pytest.raises(StoreContention, match="health"):
                update.result(timeout=2)
            pool.submit(store.require_open).result(timeout=2)
    finally:
        conn.set_trace_callback(None)
    assert not statements
    assert local_store.sessions.get("owned").auto_recall_attempt_count == 0

