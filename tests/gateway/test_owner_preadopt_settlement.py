"""Owner refusal settlement and both board readers use one durable exact verdict."""
import asyncio
from contextlib import asynccontextmanager, closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from gateway import session_kanban, session_preadopt_refusal, session_settlement_recovery
from hermes_cli import kanban_db as kb, kanban_db_dispatch, kanban_owner_recovery, kanban_worker_client
from hermes_cli.kanban_db_connect import connect_closing
from persistence.core.errors import PermanentStoreError, StoreContention
from persistence_assembly import open_persistence, profile_scope, store_location
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def refusal(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    kb.init_db()
    board = kb.kanban_db_path().resolve()
    with open_persistence(profile_scope(home=tmp_path)) as store, connect_closing(board) as conn:
        seed_session(store, 'sid', 'test')
        epoch = store.runtime.begin_epoch(instance_id='fixture')
        owner_db = store_location(store.scope)
        task_id = kb.create_task(conn, title='fixture', assignee='default')
        task = kb.claim_task(conn, task_id, claimer='fixture-host:worker')
        params = dict(board='default', task_id=task_id, run_id=task.current_run_id, claim_lock=task.claim_lock)
        request = 'kanban:' + json.dumps(['default', task_id, task.current_run_id], separators=(',', ':'))
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, 'owner_admitted',
                             dict(db=str(owner_db), session_id='sid', request_id=request), run_id=task.current_run_id)
        store.admissions.admit(epoch=epoch, principal_id='fixture', session_id='sid', request_id=request,
                               payload={'text': 'test'})
        claim = store.admissions.claim(epoch=epoch, session_id='sid')
        row = {k: getattr(claim, k) for k in ('admission_id', 'generation', 'request_id', 'target_session_id')}
        scope = dict(session_id='sid', execution_id='admission-worker:' + claim.admission_id, epoch=epoch)
        from persistence.authority.vocabulary import admission_fingerprint
        from persistence.sqlite.workers._executions import register_worker_execution
        subject = 'fixture-worker'
        secret = admission_fingerprint(canonical_target='sid', payload={
            'session_id': 'sid', 'execution_id': scope['execution_id'], 'principal': subject})
        register_worker_execution(raw_holder(store), epoch=epoch, execution_id=scope['execution_id'],
                                  session_id='sid', generation=claim.generation, kind='compute', adoption_secret=secret)
        policy = SimpleNamespace(kanban_json=json.dumps(params | {'db': str(board)}))
        def capture(reason):
            return session_preadopt_refusal.capture_refusal(reason, scope, policy, subject)
        def settle(captured):
            return captured['_settle_preadopt'](store, row, epoch, {'result': captured['result']}, None, None)
        yield SimpleNamespace(params=params, board=board, conn=conn, store=store, owner_db=owner_db,
                              row=row, capture=capture, settle=settle, claim=claim)


@pytest.fixture
def terminal_rpc(monkeypatch):
    from hermes_cli import gateway_client
    calls = []
    async def receipt(*_args):
        calls.append('terminal')
        return {'status': 'terminal'}
    @asynccontextmanager
    async def dial():
        yield SimpleNamespace(events=asyncio.Queue())
    monkeypatch.setattr(gateway_client, 'connect_gateway', dial)
    monkeypatch.setattr(kanban_worker_client, '_await_receipt', receipt)
    return calls


@pytest.fixture
def submit_terminal(refusal, terminal_rpc, monkeypatch):
    f = refusal
    for key, value in {'BOARD': f.params['board'], 'TASK': f.params['task_id'], 'RUN_ID': f.params['run_id'],
                       'CLAIM_LOCK': f.params['claim_lock'], 'DB': f.board}.items():
        monkeypatch.setenv(f'HERMES_KANBAN_{key}', str(value))

    def register(params, board_db):
        assert params == f.params and board_db == str(f.board)
        return True

    monkeypatch.setattr(kanban_worker_client, '_register_worker', register)
    return kanban_worker_client.main


@pytest.fixture(params=['open', 'open_os', 'begin', 'select'])
def terminal_board_fault(refusal, monkeypatch, request):
    f = refusal
    stage = request.param
    fault = SimpleNamespace(active=True, reads=0)

    def connect(database, *, uri):
        assert uri and database == f.board.as_uri() + '?mode=ro'
        fault.reads += 1
        if fault.active and stage == 'open':
            # A real read-only SQLite open on a nonexistent fixture path.
            return sqlite3.connect(f.board.with_name('missing-board.db').as_uri() + '?mode=ro', uri=True)
        if fault.active and stage == 'open_os':
            raise PermissionError('fixture board open denied')
        conn = sqlite3.connect(database, uri=True)
        if fault.active:
            def authorize(action, subject, *_):
                deny = ((stage == 'begin' and action == sqlite3.SQLITE_TRANSACTION and subject == 'BEGIN')
                        or (stage == 'select' and action == sqlite3.SQLITE_READ and subject == 'task_events'))
                return sqlite3.SQLITE_DENY if deny else sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(session_kanban, 'sqlite3', SimpleNamespace(connect=connect, Error=sqlite3.Error))
    return fault


@pytest.mark.parametrize('reason, expected', [('credential_quota', 75), ('credential_relogin', 78)])
def test_terminal_submitter_retries_early_board_read(refusal, submit_terminal, terminal_rpc, terminal_board_fault,
                                                   monkeypatch, capsys, reason, expected):
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    refusal.settle(refusal.capture(reason))

    async def recover(_delay):
        terminal_board_fault.active = False

    monkeypatch.setattr(kanban_worker_client.asyncio, 'sleep', recover)
    assert submit_terminal() == expected
    assert capsys.readouterr().err.splitlines() == ['', f'{KANBAN_WORKER_EXIT_TRAILER}{expected}']
    assert terminal_board_fault.reads == 2
    assert terminal_rpc == ['terminal']


def test_terminal_submitter_defers_persistent_early_board_read(refusal, submit_terminal, terminal_rpc,
                                                               terminal_board_fault, monkeypatch, capsys):
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    f = refusal
    f.settle(f.capture('credential_relogin'))
    now = 0.0

    async def advance(delay):
        nonlocal now
        now += delay

    monkeypatch.setattr(kanban_worker_client, 'time', SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(kanban_worker_client.asyncio, 'sleep', advance)
    monkeypatch.setattr(kanban_worker_client, '_RESULT_RECEIPT_WAIT_S', 0.75)
    rc = submit_terminal()
    err = capsys.readouterr().err
    assert KANBAN_WORKER_EXIT_TRAILER not in err
    assert rc == 0  # transport exit, not a worker verdict
    assert 'deferring verdict to dispatcher' in err
    assert now == 0.75 and terminal_board_fault.reads == 2
    assert terminal_rpc == ['terminal']

    task = kb.get_task(f.conn, f.params['task_id'])
    assert (task.status, task.current_run_id, task.claim_lock) == ('running', f.params['run_id'], f.params['claim_lock'])
    terminal_board_fault.active = False
    with kb.write_txn(f.conn):
        f.conn.execute('UPDATE tasks SET claim_expires=1 WHERE id=?', (f.params['task_id'],))
    swept = kanban_db_dispatch._reclaim_dead_workers(f.conn)
    assert [row['exit_code'] for row in swept.exited_hook_payloads] == [78]
    assert kb.get_task(f.conn, f.params['task_id']).status == 'blocked'
    assert not kanban_db_dispatch._reclaim_dead_workers(f.conn).exited_hook_payloads


def test_readable_terminal_absence_keeps_legacy_exit(refusal, submit_terminal, capsys):
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    assert session_kanban.worker_result(refusal.board, refusal.params) == {}
    assert submit_terminal() == 1
    assert capsys.readouterr().err.splitlines() == ['', f'{KANBAN_WORKER_EXIT_TRAILER}1']


def test_readable_worker_result_keeps_exit_and_output(refusal, submit_terminal, capsys):
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    f = refusal
    result = {'claim_lock': f.params['claim_lock'], 'exit_code': 0, 'last_output': 'worker finished'}
    with kb.write_txn(f.conn):
        kb._append_event(f.conn, f.params['task_id'], 'worker_result', result, run_id=f.params['run_id'])
    assert submit_terminal() == 0
    out, err = capsys.readouterr()
    assert out == 'worker finished\n'
    assert err.splitlines() == ['', f'{KANBAN_WORKER_EXIT_TRAILER}0']


@pytest.mark.parametrize('reason, expected', [('credential_quota', 75), ('credential_relogin', 78)])
def test_submitter_waits_for_committed_verdict_and_dispatcher_holds(refusal, terminal_rpc, monkeypatch, reason, expected):
    import persistence_assembly
    f = refusal
    assert session_kanban.worker_result(f.board, f.params) == {}  # readable, no proof yet
    f.settle(f.capture(reason))
    reader = persistence_assembly.open_persistence_reader
    reads = []
    readable = False
    def read(path):
        assert path == f.owner_db
        reads.append(path)
        if not readable:
            raise sqlite3.OperationalError('fixture read unavailable')
        return reader(path)
    monkeypatch.setattr(persistence_assembly, 'open_persistence_reader', read)
    with kb.write_txn(f.conn):
        f.conn.execute('UPDATE tasks SET claim_expires=1 WHERE id=?', (f.params['task_id'],))
    assert kanban_owner_recovery.preadopt_reclaim_deferred(f.conn, f.params['task_id'])
    assert not kanban_db_dispatch._reclaim_dead_workers(f.conn).exited_hook_payloads
    assert kb.get_task(f.conn, f.params['task_id']).status == 'running'

    async def recover(_delay):
        nonlocal readable
        readable = True
    monkeypatch.setattr(kanban_worker_client.asyncio, 'sleep', recover)
    assert asyncio.run(kanban_worker_client.run(f.params, f.board)) == expected
    assert len(reads) >= 4
    swept = kanban_db_dispatch._reclaim_dead_workers(f.conn)
    assert [row['exit_code'] for row in swept.exited_hook_payloads] == [expected]
    assert not kanban_db_dispatch._reclaim_dead_workers(f.conn).exited_hook_payloads
    if expected == 78:
        assert kb.get_task(f.conn, f.params['task_id']).status == 'blocked'


def test_persistently_unreadable_receipt_leaves_no_exit_trailer(refusal, terminal_rpc, monkeypatch, capsys):
    import persistence_assembly
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    f = refusal
    f.settle(f.capture('credential_relogin'))
    def unavailable(path):
        assert path == f.owner_db
        raise sqlite3.OperationalError('fixture read unavailable')
    monkeypatch.setattr(persistence_assembly, 'open_persistence_reader', unavailable)
    monkeypatch.setattr(kanban_worker_client, '_RESULT_RECEIPT_WAIT_S', 0, raising=False)
    monkeypatch.setattr(kanban_worker_client, '_submit', lambda: asyncio.run(kanban_worker_client.run(f.params, f.board)))
    assert kanban_worker_client.main() == 0  # no worker verdict; dispatcher will read the same receipt
    assert KANBAN_WORKER_EXIT_TRAILER not in capsys.readouterr().err


@pytest.mark.parametrize('error, expected, attempts', [
    (sqlite3.SQLITE_ERROR, PermanentStoreError, 1),
    (sqlite3.SQLITE_BUSY | 2 << 8, StoreContention, 3),
    (sqlite3.SQLITE_LOCKED | 1 << 8, StoreContention, 3),
])
def test_board_sqlite_error_keeps_classification_through_owner_transaction(refusal, monkeypatch,
                                                                        error, expected, attempts):
    f = refusal
    captured = f.capture('credential_quota')
    calls = []
    def marker(*_):
        calls.append(error)
        exc = sqlite3.OperationalError('no more rows available')  # not evidence of BOARD contention
        exc.sqlite_errorcode = error
        raise exc
    monkeypatch.setattr(kanban_owner_recovery, '_preadopt_owner_marker', marker)
    async def attempt(*_):
        return await asyncio.to_thread(f.settle, captured)
    monkeypatch.setattr(session_settlement_recovery, '_attempt', attempt)
    monkeypatch.setattr(session_settlement_recovery, '_SETTLE_RETRY_DELAYS_S', (0, 0))
    monkeypatch.setattr(raw_holder(f.store), '_sleep_before_write_retry', lambda *_: False)
    with pytest.raises(expected) as info:
        asyncio.run(session_settlement_recovery.settle_with_retry(
            None, None, None, f.row, '', 'failed', captured, {}))
    assert info.value.__cause__.sqlite_errorcode == error
    assert calls == [error] * attempts
    assert f.store.admissions.get(admission_id=f.claim.admission_id).status == 'started'
    with closing(sqlite3.connect(f.board, timeout=0)) as rival:
        rival.execute('BEGIN IMMEDIATE')  # all board locks released on refusal
