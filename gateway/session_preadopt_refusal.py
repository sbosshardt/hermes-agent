"""Owner-only settlement of a known refusal before a reserved worker adopted."""
from contextlib import ExitStack, closing, contextmanager
from functools import partial
import hashlib
import json
from pathlib import Path
import sqlite3

from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreContention

_BOARD_WRITE_WAIT_S = 0.2  # each attempt; settle_with_retry owns the outer budget

_REFUSALS = {
    'managed_route_unsupported': ('managed_route_unsupported', 'This model transport is not supported in a managed worker.'),
    'credential_quota': ('rate_limit', 'The managed worker could not start because the provider is rate limited.'),
    'credential_relogin': ('auth_permanent', 'The managed worker could not start because the provider requires sign-in.'),
}


def capture_refusal(reason, scope, policy, worker_subject):
    from persistence.authority.vocabulary import admission_fingerprint
    if type(reason) is not str or reason not in _REFUSALS:
        raise AuthorityRefusal('invalid_worker_frame')
    failure, text = _REFUSALS[reason]
    claim = admission_fingerprint(canonical_target=scope['session_id'],
        payload={k: v for k, v in scope.items() if k != 'epoch'} | {'principal': worker_subject})
    proof = (scope['execution_id'], scope['session_id'], hashlib.sha256(claim.encode('utf-8')).hexdigest())
    return {'result': {'failed': True, 'completed': False, 'failure_retryable': False,
                       'failure_reason': failure, 'api_calls': 0, 'messages': [],
                       'final_response': text, 'error': text}, 'usage': {},
            '_settle_preadopt': partial(_settle, proof, policy.kanban_json, reason)}


@contextmanager
def _board_operation():
    try:
        yield
    except sqlite3.Error as exc:
        # Translate before a lease-check failure can enter the owner SQLite holder's
        # state.db-specific retry and repair paths (e.g. "no more rows available").
        code = getattr(exc, 'sqlite_errorcode', 0)
        if isinstance(code, int) and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise StoreContention('Kanban board busy') from exc
        raise PermanentStoreError('Kanban board operation failed') from exc


@contextmanager
def _board_gate(path):
    # Reuse the board -> owner order used by dispatcher recovery. Do not migrate this DB,
    # write a board event, or wait for an owner RPC while holding its SQLite writer lock.
    with ExitStack() as stack:
        with _board_operation():
            conn = stack.enter_context(closing(sqlite3.connect(
                path.as_uri() + '?mode=rw', uri=True, timeout=_BOARD_WRITE_WAIT_S)))
            conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
        finally:
            with _board_operation():
                conn.rollback()


def _settle(proof, kanban_json, reason, store, row, epoch, stored, transfers, boundary):
    args = dict(epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                outcome='failed', result=stored, transfers=transfers, boundary=boundary,
                unadopted_reservation=proof)
    if kanban_json is None:
        return store.admissions.settle(**args)

    from agent.kanban_turn_recovery import claim_rows_live
    from hermes_cli.kanban_owner_recovery import _preadopt_card_binding, _preadopt_owner_marker
    from persistence_assembly import store_location

    card = json.loads(kanban_json)
    path = Path(card['db'])
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise AuthorityRefusal('stale_kanban_claim')
    task, run, lock = card['task_id'], card['run_id'], card['claim_lock']
    sid, request = row['target_session_id'], row['request_id']
    location = store_location(store.scope)
    if location is None:
        raise AuthorityRefusal('stale_kanban_claim')
    marker = (str(location.resolve()), sid, request)
    if request != 'kanban:' + json.dumps([card['board'], task, run], separators=(',', ':')):
        raise AuthorityRefusal('stale_kanban_claim')
    binding = _preadopt_card_binding(path, task, run, lock)
    # Single source of truth: save the redacted verdict in the owner result in the same
    # transaction as reservation retirement. A board reader can recover it after restart.
    args['result'] = {**stored, 'kanban_preadopt_v1': {'binding': binding, 'reason': reason,
        'admission_id': row['admission_id'], 'epoch': epoch, 'generation': row['generation']}}
    with _board_gate(path) as conn:
        def check_lease():
            with _board_operation():
                if (_preadopt_owner_marker(conn, task, run) != marker
                        or not claim_rows_live(conn, task, run, lock, verify_pid=False)):
                    raise AuthorityRefusal('stale_kanban_claim')

        # Run this after acquiring the owner transaction too: leases can expire while
        # waiting even though the board rows cannot be replaced under the board lock.
        return store.admissions.settle(**args, check_unadopted=check_lease)
