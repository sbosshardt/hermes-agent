"""A known refusal before adoption settles on the owner board and does not launch."""
import json
from types import SimpleNamespace

import pytest

import agent.managed_worker as worker
from gateway import session_preadopt_refusal
from gateway.session_results import finish_result
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_owner_recovery
from hermes_cli.kanban_db_connect import connect_closing
from persistence.authority.vocabulary import admission_fingerprint
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.workers._executions import register_worker_execution
from persistence_assembly import open_persistence, profile_scope, store_location
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def refusal(tmp_path, monkeypatch):
    import gateway.session_settlement_recovery as recovery
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(recovery, "owner_stop_notice", lambda *args, **kwargs: None)
    monkeypatch.setattr(recovery, "gateway_refusal_boundary", lambda *args, **kwargs: None)
    kb.init_db()
    board = kb.kanban_db_path().resolve()
    with open_persistence(profile_scope(home=tmp_path)) as store, connect_closing(board) as conn:
        seed_session(store, "sid", "test")
        epoch = store.runtime.begin_epoch(instance_id="fixture")
        owner_db = store_location(store.scope)
        assert owner_db is not None
        task_id = kb.create_task(conn, title="fixture", assignee="default")
        task = kb.claim_task(conn, task_id, claimer="fixture-host:worker")
        assert task is not None
        params = dict(board="default", task_id=task_id, run_id=task.current_run_id, claim_lock=task.claim_lock)
        request = "kanban:" + json.dumps(["default", task_id, task.current_run_id], separators=(",", ":"))
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "owner_admitted", {
                "db": str(owner_db.resolve()), "session_id": "sid", "request_id": request,
                "pid": 1, "birth": 1.0,
            }, run_id=task.current_run_id)
        store.admissions.admit(epoch=epoch, principal_id="fixture", session_id="sid", request_id=request,
                               payload={"text": "test"})
        claim = store.admissions.claim(epoch=epoch, session_id="sid")
        secret = "preadopt-secret"
        subject = "fixture-worker"
        execution_id = "admission-worker:" + claim.admission_id
        scope = dict(profile_id="fixture", session_id="sid", execution_id=execution_id,
                     generation=claim.generation, pid=1, birth=1.0, secret=secret)
        adoption_secret = admission_fingerprint(canonical_target="sid", payload=scope | {"principal": subject})
        register_worker_execution(raw_holder(store), epoch=epoch, execution_id=execution_id, session_id="sid",
                                  generation=claim.generation, kind="compute", adoption_secret=adoption_secret)
        row = {k: getattr(claim, k) for k in ("admission_id", "generation", "request_id", "target_session_id")}
        row["payload"] = {"text": "test"}
        policy = SimpleNamespace(kanban_json=json.dumps(params | {"db": str(board)}))
        yield SimpleNamespace(store=store, conn=conn, board=board, row=row, epoch=epoch,
                              scope=scope | {"epoch": epoch}, policy=policy, claim=claim, params=params,
                              secret=secret, subject=subject)


def _worker_status(store, execution_id):
    holder = raw_holder(store)
    with holder._read_ctx() as conn:
        return conn.execute("SELECT status FROM worker_executions WHERE execution_id=?", (execution_id,)).fetchone()[0]


def _settle(f, reason):
    captured = session_preadopt_refusal.capture_refusal(reason, f.scope, f.policy, f.subject)
    text = captured["result"]["final_response"]
    return finish_result(f.store, epoch=f.epoch, row=f.row, response=text, outcome="failed", result=captured)


@pytest.mark.parametrize("reason, expected", [
    ("credential_quota", 75),
    ("credential_relogin", 78),
    ("managed_route_unsupported", 1),
])
def test_known_refusal_settles_on_owner_board_without_launch(refusal, reason, expected):
    f = refusal
    settled, response = _settle(f, reason)
    assert settled["status"] == "terminal" and settled["outcome"] == "failed"
    assert response
    assert _worker_status(f.store, f.scope["execution_id"]) == "terminal"
    saved = f.store.admissions.settled_result(admission_id=f.claim.admission_id)
    receipt = saved.result["kanban_preadopt_v1"]
    assert receipt["reason"] == reason and receipt["admission_id"] == f.claim.admission_id
    assert kanban_owner_recovery.preadopt_exit_code(
        f.conn, f.params["task_id"], f.params["run_id"], f.params["claim_lock"]) == expected
    assert kanban_owner_recovery.preadopt_reclaim_deferred(f.conn, f.params["task_id"])
    assert kb.get_task(f.conn, f.params["task_id"]).status == "running"
    from gateway.session_kanban import worker_result
    assert worker_result(f.board, f.params) == {"exit_code": expected}


def test_stale_board_lease_does_not_settle_or_retire(refusal):
    f = refusal
    with kb.write_txn(f.conn):
        f.conn.execute("UPDATE tasks SET claim_expires=1 WHERE id=?", (f.params["task_id"],))
        f.conn.execute("UPDATE task_runs SET claim_expires=1 WHERE id=?", (f.params["run_id"],))
    with pytest.raises(AuthorityRefusal) as info:
        _settle(f, "credential_quota")
    assert info.value.reason == "stale_kanban_claim"
    assert f.store.admissions.get(admission_id=f.claim.admission_id).status == "started"
    assert _worker_status(f.store, f.scope["execution_id"]) == "registered"


def test_adopted_reservation_cannot_settle_as_unadopted(refusal):
    f = refusal
    changed = []

    def mark_adopted(conn):
        cur = conn.execute(
            "UPDATE worker_executions SET status='running' WHERE execution_id=? AND status='registered'",
            (f.scope["execution_id"],))
        changed.append(cur.rowcount)

    raw_holder(f.store)._execute_write(mark_adopted)
    assert changed == [1]
    with pytest.raises(AuthorityRefusal) as info:
        _settle(f, "credential_relogin")
    assert info.value.reason == "stale_generation"
    assert f.store.admissions.get(admission_id=f.claim.admission_id).status == "started"
    assert _worker_status(f.store, f.scope["execution_id"]) == "running"


def test_execute_returns_before_adopt(monkeypatch):
    monkeypatch.setattr(worker, "bind_worker_policy", lambda frame: None)
    monkeypatch.setattr(worker, "_preadopt_refusal", lambda frame: "managed_route_unsupported")
    adopted = []
    monkeypatch.setattr(worker, "_adopt_worker", lambda *args, **kwargs: adopted.append(True))
    sent = []
    channel = SimpleNamespace(send=lambda kind, **payload: sent.append((kind, payload)))
    assert worker.execute({}, channel) == 1
    assert sent == [("preadopt_refused", {"reason": "managed_route_unsupported"})]
    assert adopted == []


def test_resolved_none_mode_is_not_a_preadopt_refusal(monkeypatch):
    monkeypatch.setattr("gateway.session_worker_construct.worker_route", lambda *_: {"api_mode": None})
    assert worker._refusal_from_route(SimpleNamespace(), {"api_key": "k"}) is None


def test_explicit_unsupported_mode_is_a_preadopt_refusal(monkeypatch):
    monkeypatch.setattr("gateway.session_worker_construct.worker_route", lambda *_: {"api_mode": "responses"})
    assert worker._refusal_from_route(SimpleNamespace(), {"api_key": "k"}) == "managed_route_unsupported"
