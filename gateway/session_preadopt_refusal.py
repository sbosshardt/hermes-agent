"""Owner-only settlement of a known refusal before a reserved worker adopted.

The proof is the digest ``reserve_admission_worker`` stored: the fingerprint of the
bootstrap scope plus the worker subject, not a second secret. Settlement retires that
still-registered reservation in the same owner write as the board receipt, so a later
launch is not how the attempt ends.
"""
from contextlib import ExitStack, closing, contextmanager
from functools import partial
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreContention

_BOARD_WRITE_WAIT_S = 0.2  # each attempt; settle_with_retry owns the outer budget

_REFUSALS = {
    "managed_route_unsupported": ("managed_route_unsupported", "This model transport is not supported in a managed worker."),
    "credential_quota": ("rate_limit", "The managed worker could not start because the provider is rate limited."),
    "credential_relogin": ("auth_permanent", "The managed worker could not start because the provider requires sign-in."),
}


def capture_refusal(reason, scope, policy, worker_subject):
    from persistence.authority.vocabulary import admission_fingerprint
    if type(reason) is not str or reason not in _REFUSALS:
        raise AuthorityRefusal("invalid_worker_frame")
    failure, text = _REFUSALS[reason]
    claim = admission_fingerprint(canonical_target=scope["session_id"],
        payload={k: v for k, v in scope.items() if k != "epoch"} | {"principal": worker_subject})
    proof = (scope["execution_id"], scope["session_id"], hashlib.sha256(claim.encode("utf-8")).hexdigest())
    return {"result": {"failed": True, "completed": False, "failure_retryable": False,
                       "failure_reason": failure, "api_calls": 0, "messages": [],
                       "final_response": text, "error": text}, "usage": {},
            "_settle_preadopt": partial(_settle, proof, policy.kanban_json, reason)}


@contextmanager
def _board_operation():
    try:
        yield
    except sqlite3.Error as exc:
        # Translate before a lease-check failure can enter the owner SQLite holder's
        # state.db-specific retry and repair paths (e.g. "no more rows available").
        code = getattr(exc, "sqlite_errorcode", 0)
        if isinstance(code, int) and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise StoreContention("Kanban board busy") from exc
        raise PermanentStoreError("Kanban board operation failed") from exc


@contextmanager
def _board_gate(path):
    # Board lock first, then the owner write. Do not migrate this DB or wait for an owner
    # RPC while holding its writer lock.
    with ExitStack() as stack:
        with _board_operation():
            conn = stack.enter_context(closing(sqlite3.connect(
                path.as_uri() + "?mode=rw", uri=True, timeout=_BOARD_WRITE_WAIT_S)))
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        finally:
            with _board_operation():
                conn.rollback()


def _claim_still_live(conn, task_id, run_id, claim_lock):
    """The current run still holds this claim. Sample time after any board wait."""
    row = conn.execute("""
        SELECT t.current_run_id, t.claim_expires, r.claim_expires
        FROM tasks t JOIN task_runs r ON r.id = t.current_run_id AND r.task_id = t.id
        WHERE t.id = ? AND t.status = 'running' AND r.status = 'running' AND r.ended_at IS NULL
          AND t.claim_lock = ? AND r.claim_lock = t.claim_lock
    """, (task_id, claim_lock)).fetchone()
    if row is None or str(row[0]) != str(run_id):
        return False
    now = int(time.time())
    return all(type(expiry) is int and expiry >= now for expiry in row[1:3])


def _owner_marker(conn, task_id, run_id):
    # Missing, ambiguous, or already-bound evidence is not a pre-adoption proof.
    events = conn.execute("SELECT kind,payload FROM task_events WHERE task_id=? AND run_id=? "
                          "AND kind IN ('owner_admitted','worker_bound','worker_lost','worker_result') LIMIT 2",
                          (task_id, run_id)).fetchall()
    if len(events) != 1 or events[0][0] != "owner_admitted":
        return None
    try:
        marker = json.loads(events[0][1])
        keys = ("db", "session_id", "request_id")
        if isinstance(marker, dict) and all(type(marker.get(k)) is str and marker[k] for k in keys):
            return tuple(marker[k] for k in keys)
    except (ValueError, TypeError):
        pass
    return None


def _card_binding(path, task_id, run_id, claim_lock):
    data = json.dumps([str(path), task_id, run_id, claim_lock], separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _settle(proof, kanban_json, reason, store, row, epoch, stored, transfers, boundary):
    args = dict(epoch=epoch, admission_id=row["admission_id"], generation=row["generation"],
                outcome="failed", result=stored, transfers=transfers, boundary=boundary,
                unadopted_reservation=proof)
    if kanban_json is None:
        return store.admissions.settle(**args)

    from persistence_assembly import store_location

    card = json.loads(kanban_json)
    path = Path(card["db"])
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise AuthorityRefusal("stale_kanban_claim")
    task, run, lock = card["task_id"], card["run_id"], card["claim_lock"]
    sid, request = row["target_session_id"], row["request_id"]
    location = store_location(store.scope)
    if location is None:
        raise AuthorityRefusal("stale_kanban_claim")
    marker = (str(location.resolve()), sid, request)
    if request != "kanban:" + json.dumps([card["board"], task, run], separators=(",", ":")):
        raise AuthorityRefusal("stale_kanban_claim")
    binding = _card_binding(path, task, run, lock)
    # The redacted verdict and the reservation retirement commit together. A board reader
    # recovers that receipt after restart instead of launching another worker.
    args["result"] = {**stored, "kanban_preadopt_v1": {"binding": binding, "reason": reason,
        "admission_id": row["admission_id"], "epoch": epoch, "generation": row["generation"]}}
    with _board_gate(path) as conn:
        def check_lease():
            with _board_operation():
                if (_owner_marker(conn, task, run) != marker or not _claim_still_live(conn, task, run, lock)):
                    raise AuthorityRefusal("stale_kanban_claim")

        return store.admissions.settle(**args, check_unadopted=check_lease)
