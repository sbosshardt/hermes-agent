"""Owner-thread checks on real temporary SQLite, not just Lock.locked()."""

import sqlite3
import threading
from pathlib import Path

import pytest

from persistence import StoreContention
from persistence.sqlite import _holder
from persistence.sqlite._state import write
from persistence.sqlite.authority import coordination
from tests.persistence_sqlite.core._lent_store import lent_store


class OwnerLock:
    def __init__(self, lock):
        self.lock = lock
        self.owner = None

    def acquire(self, *args, **kwargs):
        if not self.lock.acquire(*args, **kwargs):
            return False
        self.owner = threading.get_ident()
        return True

    def release(self):
        assert self.owner == threading.get_ident(), "non-owner released writer mutex"
        self.owner = None
        self.lock.release()

    def __enter__(self):
        assert self.acquire()
        return self

    def __exit__(self, *_):
        self.release()


class CheckedConnection:
    def __init__(self, conn, lock):
        self.conn = conn
        self.lock = lock
        self.events = []

    def record(self, operation):
        owned = self.lock.owner == threading.get_ident()
        # Record first: a rollback error can be swallowed by the transaction owner.
        self.events.append((operation, owned))
        assert owned, f"writer connection: {operation} ran without its current-thread mutex"

    def execute(self, sql, *args, **kwargs):
        self.record("begin" if sql == "BEGIN IMMEDIATE" else "execute")
        return self.conn.execute(sql, *args, **kwargs)

    def commit(self):
        self.record("commit")
        return self.conn.commit()

    def rollback(self):
        self.record("rollback")
        return self.conn.rollback()

    def __getattr__(self, name):
        self.record(name)
        return getattr(self.conn, name)


@pytest.fixture
def guarded_store(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[3]
    for module, filename in (
        (_holder, "persistence/sqlite/_holder.py"),
        (write, "persistence/sqlite/_state/write.py"),
        (coordination, "persistence/sqlite/authority/coordination.py"),
    ):
        assert Path(module.__file__).resolve() == root / filename

    with _holder.StoreHolder(tmp_path / "state.db") as holder:
        store = lent_store(holder)
        repo = store.coordination
        holder._execute_write(lambda conn: conn.execute("CREATE TABLE audit_value (value TEXT UNIQUE)"))
        lock = OwnerLock(holder._lock)
        conn = CheckedConnection(holder._conn, lock)
        with monkeypatch.context() as patch:
            patch.setattr(holder, "_lock", lock)
            patch.setattr(holder, "_conn", conn)
            yield holder, repo, lock, conn


def _assert_events(conn, *operations):
    assert conn.events == [(operation, True) for operation in operations]
    assert conn.lock.owner is None


@pytest.mark.parametrize("patience", [None, 0.25], ids=["default", "bounded"])
@pytest.mark.parametrize("settlement", ["commit", "rollback"])
def test_transaction_uses_writer_under_current_thread_mutex(guarded_store, patience, settlement):
    holder, _, _, checked = guarded_store

    def write_value(conn):
        assert conn is checked
        checked.record("callback")
        conn.execute("INSERT INTO audit_value VALUES ('once')")
        if settlement == "rollback":
            # Trigger a real failure after the first statement, not a stubbed rollback.
            conn.execute("INSERT INTO audit_value VALUES ('once')")
        return "written"

    if settlement == "commit":
        assert holder._execute_write(write_value, patience_s=patience) == "written"
        _assert_events(checked, "begin", "callback", "execute", "commit")
        expected = 1
    else:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint"):
            holder._execute_write(write_value, patience_s=patience)
        _assert_events(checked, "begin", "callback", "execute", "execute", "rollback")
        expected = 0
    assert holder._read_one("SELECT count(*) FROM audit_value")[0] == expected


def test_ledger_setup_runs_once_under_writer_mutex(guarded_store):
    holder, repo, _, checked = guarded_store

    def step(conn):
        assert conn is checked
        checked.record("step")
        conn.execute("INSERT INTO audit_value VALUES ('setup')")

    repo._ledger_setup(step)
    repo._ledger_setup(step)
    # Ledger setup runs outside a transaction: it never begins or settles one itself.
    _assert_events(checked, "step", "execute")
    assert holder._read_one("SELECT count(*) FROM audit_value")[0] == 1


def test_failed_ledger_setup_releases_writer_and_can_retry(guarded_store):
    holder, repo, _, checked = guarded_store
    attempts = []

    def step(conn):
        assert conn is checked
        checked.record("step")
        attempts.append(None)
        if len(attempts) == 1:
            conn.execute("SELECT * FROM no_such_audit_table")
        conn.execute("INSERT INTO audit_value VALUES ('setup')")

    # The error is translated at the native repository boundary.
    from persistence import PersistenceError

    with pytest.raises(PersistenceError, match="no such table"):
        repo._ledger_setup(step)
    _assert_events(checked, "step", "execute")
    checked.events.clear()
    repo._ledger_setup(step)
    _assert_events(checked, "step", "execute")
    assert holder._read_one("SELECT count(*) FROM audit_value")[0] == 1


@pytest.mark.parametrize("path", ["transaction", "ledger_setup"])
def test_foreign_owner_contention_refuses_before_using_writer(guarded_store, monkeypatch, path):
    holder, repo, lock, conn = guarded_store
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(coordination, "LEDGER_PATIENCE_S", 0.05)

    def hold_writer():
        with lock:
            entered.set()
            release.wait(5)

    def never_run(_conn):
        pytest.fail("writer callback ran despite foreign writer ownership")

    thread = threading.Thread(target=hold_writer, name="audit-writer-owner")
    thread.start()
    try:
        assert entered.wait(5)
        assert lock.owner == thread.ident != threading.get_ident()
        error = write.WriterMutexTimeout if path == "transaction" else StoreContention
        with pytest.raises(error, match="in-process.*writer mutex"):
            if path == "transaction":
                holder._execute_write(never_run, patience_s=0.05)
            else:
                repo._ledger_setup(never_run)
        assert lock.owner == thread.ident, "refusal must happen while the other thread still owns the mutex"
        assert conn.events == []
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert lock.owner is None
    assert holder._read_one("SELECT count(*) FROM audit_value")[0] == 0
