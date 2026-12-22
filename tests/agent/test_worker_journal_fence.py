"""Restricted journal recovery must not enlarge the worker write vocabulary."""
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from agent.runtime_session_child import ChildSessionStore
from agent.runtime_session_store import FRESH_ADMISSION, RuntimeSessionStore, WorkerPersistenceError


_SCOPE = dict(execution_id='admission-worker:one', session_id='s', generation=1, epoch=1)


def _seed(directory, operation, payload):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'pending.json'
    entry = dict(sequence=2, operation=operation, payload=payload)
    path.write_text(json.dumps(dict(scope=_SCOPE, next_sequence=3, pending=[entry])))
    return path


def test_reopen_fences_before_reconcile_or_replay(tmp_path):
    for i, (operation, payload) in enumerate([
        ('session.sidecars', {'patch': {'codex_thread_id': None}}),
        ('session.sidecars', {'patch': {'codex_thread_id': 'old'}}),
        ('session.sidecars', {'patch': {'unknown': 1}}),
        ('compression.archive', {'model_config_patch': {'codex_thread_id': None}}),
        ('compression.publish', {'model_config': {'codex_thread_id': 'old'}}),
        ('session.create', {'model_config': {'codex_thread_id': 'old'}}),
        ('unknown.operation', {}),
    ]):
        path = _seed(tmp_path / str(i), operation, payload)
        original = path.read_bytes()
        rpc = Mock(return_value={})
        for cls, epoch in [(RuntimeSessionStore, 2), (ChildSessionStore, 1)]:
            proof = dict(_SCOPE, owner_epoch=epoch, status='running')
            with TestCase().assertRaisesRegex(WorkerPersistenceError, 'unsafe_pending'):
                cls(rpc, dict(_SCOPE, epoch=epoch), path.parent, adopted=proof)
            rpc.assert_not_called()
            assert path.read_bytes() == original


def test_ordinary_replay_then_finish(tmp_path):
    for i, (operation, payload) in enumerate([
        ('usage.main', {'input_tokens': 3}),
        ('session.sidecars', {'patch': {'_usage_anchor': None}}),
        ('session.api_content', {'content': 'text', 'api_content': 'codex_thread_id'}),
    ]):
        path = _seed(tmp_path / str(i), operation, payload)
        rpc = Mock(return_value={})
        scope = dict(_SCOPE, epoch=2)
        store = RuntimeSessionStore(rpc, scope, path.parent, adopted=dict(scope, owner_epoch=2, status='running'))
        try:
            assert store.retry_pending() == []
            store.finish()
            assert [c.kwargs['sequence'] for c in rpc.call_args_list] == [2, 3]
            assert rpc.call_args_list[0].kwargs == dict(scope, sequence=2, operation=operation, payload=payload)
            assert json.loads(path.read_bytes())['pending'] == []
        finally:
            store.close()


def test_no_new_binding_or_pending_retry(tmp_path):
    rpc = Mock(return_value={})
    store = RuntimeSessionStore(rpc, _SCOPE, tmp_path)
    try:
        original = store.path.read_bytes()
        for value in (None, 'thread'):
            with TestCase().assertRaisesRegex(WorkerPersistenceError, 'unsafe_pending'):
                store.patch_session_model_config('s', {'codex_thread_id': value})
        assert store.path.read_bytes() == original
        assert store.journal['pending'] == []
        rpc.assert_not_called()
        store.finish()
        assert rpc.call_args.kwargs['sequence'] == 1
    finally:
        store.close()


def test_explicit_adoption_and_retry_cannot_bypass_fence(tmp_path):
    rpc = Mock(return_value={})
    store = RuntimeSessionStore(rpc, _SCOPE, tmp_path)
    try:
        original = store.path.read_bytes()
        store.journal.update(next_sequence=2, pending=[dict(sequence=1, operation='session.sidecars',
                             payload={'patch': {'codex_thread_id': None}})])
        with TestCase().assertRaisesRegex(WorkerPersistenceError, 'unsafe_pending'):
            store.adopt(2)
        with TestCase().assertRaisesRegex(WorkerPersistenceError, 'unsafe_pending'):
            store.retry_pending()
        assert store.path.read_bytes() == original
        rpc.assert_not_called()
    finally:
        store._outbox_owner.close()


def test_owner_refuses_collision_before_spawn_but_not_next_admission(tmp_path):
    from types import SimpleNamespace
    from agent.managed_worker import outbox_dir
    from gateway import session_managed_worker as gateway

    async def inline(fn, *args):
        return fn(*args)

    authority = SimpleNamespace(profile_id=str(tmp_path), pending_results={})
    directory = outbox_dir(tmp_path, _SCOPE['execution_id'])
    path = _seed(directory / 'child-one', 'session.sidecars', {'patch': {'codex_thread_id': None}})
    before = path.read_bytes()
    with (patch('gateway.session_policy.workspace_ready', return_value=True),
          patch('asyncio.to_thread', inline),
          patch.object(gateway, 'execute_managed', return_value='next') as dispatch):
        for admission in ('one', 'two'):
            row = dict(admission_id=admission, payload={})
            with TestCase().assertRaises(StopIteration) as done:
                gateway.admit_managed(authority, SimpleNamespace(session_id='s'), row, None).send(None)
            assert not getattr(authority, '_managed_spawning', {})
            if admission == 'one':
                dispatch.assert_not_called()
                refusal = authority.pending_results['one']['result']
                assert refusal['failed'] and not refusal['completed'] and not refusal['failure_retryable']
                assert refusal['failure_reason'] == 'managed_route_unsupported'
                assert path.read_bytes() == before
            else:
                dispatch.assert_awaited_once()
                assert done.exception.value == 'next'


def test_shutdown_during_outbox_await_never_dispatches(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from gateway import session_managed_worker as gateway
    from gateway.run_runtime import stop_authority_turns

    async def paused(fn, *args):
        assert fn is gateway._fresh_worker_outbox
        await asyncio.sleep(0)
        return fn(*args)

    ref = SimpleNamespace(session_id='s')
    authority = SimpleNamespace(profile_id=str(tmp_path), pending_results={}, pending_stops={})
    with (patch('gateway.session_policy.workspace_ready', return_value=True),
          patch('asyncio.to_thread', paused),
          patch.object(gateway, 'execute_managed', return_value='next') as dispatch):
        for generation, admission in enumerate(('stop', 'next'), 1):
            row = dict(admission_id=admission, generation=generation, payload={})
            turn = gateway.admit_managed(authority, ref, row, None)
            assert turn.send(None) is None  # suspended inside the outbox check
            if admission == 'stop':
                count = stop_authority_turns(authority, reason='shutdown')
            with TestCase().assertRaises(StopIteration) as done:
                turn.send(None)
            if admission == 'stop':
                dispatch.assert_not_called()
                assert count == 1 and done.exception.value == ''
                assert authority.pending_results['stop'] == {'usage': {}, 'result': {
                    'final_response': '', 'interrupted': True, 'interrupt_message': 'shutdown'}}
            elif admission == 'next':
                dispatch.assert_awaited_once()
                assert done.exception.value == 'next'
            assert not authority._managed_spawning and not authority.pending_stops
            assert not authority.pending_stop_causes


def test_cancel_outbox_settles_started_fifo(tmp_path):
    import asyncio
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace
    from gateway import session_managed_worker as gateway
    from gateway.session_results import prepare_result
    from persistence.sqlite.authority._admission_store import claim_session_input, settle_session_input

    path = tmp_path / 'fifo.db'

    def write(fn):
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA journal_mode=MEMORY')
            return fn(db)

    write(lambda db: db.executescript("""
        CREATE TABLE runtime_epoch(singleton,epoch);
        INSERT INTO runtime_epoch VALUES(1,1);
        CREATE TABLE sessions(id,chat_id,runtime_generation,runtime_revision,parent_session_id,end_reason,
                              model_config,source,session_key);
        INSERT INTO sessions(id,runtime_generation,runtime_revision) VALUES('s',0,0);
        CREATE TABLE messages(id);
        CREATE TABLE state_meta(key PRIMARY KEY,value);
        CREATE TABLE worker_executions(session_id,generation,owner_epoch,status,execution_id);
        CREATE TABLE session_admissions(seq,admission_id,target_session_id,status,owner_epoch,generation,
                                        payload_json,payload_digest,lineage_json,outcome);
        INSERT INTO session_admissions VALUES(1,'first','s','queued',1,NULL,'{}','','["s"]',NULL),
                                             (2,'next','s','queued',1,NULL,'{}','','["s"]',NULL);
    """))
    holder = SimpleNamespace(_execute_write=write)
    ref = SimpleNamespace(session_id='s')
    authority = SimpleNamespace(profile_id=str(tmp_path), pending_results={}, pending_stops={})

    def claim():
        return claim_session_input(holder, epoch=1, session_id='s')

    async def cancel(row):
        async def paused(fn, *args):
            assert fn is gateway._fresh_worker_outbox
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        with (patch('gateway.session_policy.workspace_ready', return_value=True),
              patch('asyncio.to_thread', paused), patch.object(gateway, 'execute_managed') as dispatch):
            response = await gateway.admit_managed(authority, ref, row, None)
            dispatch.assert_not_called()
            return response

    row = claim()
    assert row['status'] == 'started' and row['admission_id'] == 'first' and claim() is None
    try:
        response = asyncio.run(cancel(row))
    except asyncio.CancelledError:
        response = None  # no normal return, so the drain cannot settle
    if response is not None:
        outcome, _ = prepare_result(row, response, 'completed', authority.pending_results['first'])
        settle_session_input(holder, epoch=1, admission_id='first', generation=row['generation'], outcome=outcome)
    following = claim()
    assert following and (following['admission_id'], following['generation']) == ('next', 2)
    assert write(lambda db: [tuple(r) for r in db.execute(
        'SELECT status,outcome FROM session_admissions ORDER BY seq')]) == [('terminal', 'interrupted'), ('started', None)]
    assert not authority._managed_spawning and not authority.pending_stops


def _board(tmp_path):
    import sqlite3
    from contextlib import closing

    board = tmp_path / 'board.db'
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript("""
            CREATE TABLE tasks(id, status, worker_pid, current_run_id, claim_lock, claim_expires);
            CREATE TABLE task_runs(id, ended_at, worker_pid, claim_expires, task_id, claim_lock, status);
            CREATE TABLE task_events(id INTEGER PRIMARY KEY, task_id, run_id, kind, payload, created_at);
            INSERT INTO tasks VALUES ('card', 'running', NULL, 7, 'current', 4000000000);
            INSERT INTO task_runs VALUES (7, NULL, NULL, 4000000000, 'card', 'current', 'running');
        """)
        original = db.serialize()
        board.write_bytes(original)
    context = dict(db=str(board), task_id='card', run_id=7, claim_lock='current',
                   workspace=str(tmp_path), workspaces_root=str(tmp_path), profile='fixture',
                   board='test', branch=None, tenant=None, goal_mode=False, max_runtime_seconds=None)
    return board, original, context


_BROKEN = (
    "tasks SET status='done'", "tasks SET current_run_id=8", "tasks SET claim_lock='other'",
    "tasks SET claim_expires=1", "tasks SET claim_expires=NULL",
    "task_runs SET status='released'", "task_runs SET task_id='other'", "task_runs SET claim_lock='other'",
    "task_runs SET ended_at=1", "task_runs SET claim_expires=1", "task_runs SET claim_expires=NULL",
)


def test_recovery_checks_both_claim_rows(tmp_path):
    import sqlite3
    from contextlib import closing
    from agent.kanban_turn_recovery import worker_claim_is_live

    board, original, context = _board(tmp_path)
    def live():
        return worker_claim_is_live(task_id='card', run_id='7', claim_lock='current', db_path=str(board))

    assert live()
    with closing(sqlite3.connect(':memory:')) as db:
        for mutation in _BROKEN:
            db.deserialize(original)
            with db:
                db.execute('UPDATE ' + mutation)
            board.write_bytes(db.serialize())
            assert not live(), mutation


def test_binding_rechecks_both_rows_in_transaction(tmp_path):
    import os
    import sqlite3
    from contextlib import closing, nullcontext
    from types import SimpleNamespace
    from gateway import session_kanban as kanban
    from persistence.core.errors import AuthorityRefusal

    board, original, context = _board(tmp_path)
    frame = dict(policy=dict(source='kanban', kanban_json=json.dumps(context)))
    activate = kanban.bind_worker_context(frame)
    with (closing(sqlite3.connect(':memory:')) as db,
          patch('hermes_cli.kanban_db_connect.connect_closing', return_value=nullcontext(db)),
          patch('hermes_cli.kanban_db.write_txn', return_value=db),
          patch('hermes_cli.kanban_db.get_task', side_effect=lambda conn, key: SimpleNamespace(
              **dict(conn.execute('SELECT * FROM tasks WHERE id=?', (key,)).fetchone()))),
          patch('hermes_cli.kanban_db_dispatch._process_fingerprint', return_value=1),
          patch.object(kanban, '_watch_submitter') as watch, patch('os.chdir') as cd, patch.dict(os.environ)):
        db.row_factory = sqlite3.Row
        for mutation in _BROKEN:
            db.deserialize(original)
            db.execute('UPDATE ' + mutation)  # visible only on the binding connection
            with TestCase().assertRaisesRegex(AuthorityRefusal, 'stale_kanban_claim'):
                activate()
            assert not db.execute('SELECT * FROM task_events').fetchall()
            watch.assert_not_called()
            cd.assert_not_called()
        db.deserialize(original)
        activate()
        board.write_bytes(db.serialize())
        assert kanban._bound_claim_is_live(context)
        watch.assert_called_once_with(board, 7)
        cd.assert_called_once_with(str(tmp_path))
        with db:
            db.execute("UPDATE task_runs SET status='failed'")
        board.write_bytes(db.serialize())
        assert not kanban._bound_claim_is_live(context)


def test_stale_claim_precedes_adoption(tmp_path):
    from agent import managed_worker as worker
    from persistence.core.errors import AuthorityRefusal

    board, original, context = _board(tmp_path)
    frame = dict(home=str(tmp_path), scope=_SCOPE, policy={'source': 'kanban'}, api_key=None)
    with (patch.object(worker, 'bind_worker_policy'), patch('hermes_scope.push_state'),
          patch('gateway.session_policy.restore_policy', create=True), patch('gateway.session_policy.policy_scope'),
          patch('gateway.session_worker_construct.worker_route', return_value={'api_mode': 'codex_responses'}),
          patch('agent.runtime_session_store.WorkerRPC') as factory):
        rpc = factory.return_value
        rpc.side_effect = AuthorityRefusal('unexpected_adoption')  # no real RPC, even on regression
        for changes in ({'claim_lock': 'old'}, {'run_id': 6}, {'task_id': 'other'}):
            frame['policy']['kanban_json'] = json.dumps(context | changes)
            with TestCase().assertRaisesRegex(AuthorityRefusal, 'stale_kanban_claim'):
                worker.execute(frame, None)
            rpc.assert_not_called()
            assert not worker.outbox_dir(tmp_path, _SCOPE['execution_id']).exists()
        frame['policy']['kanban_json'] = json.dumps(context)
        with TestCase().assertRaisesRegex(AuthorityRefusal, 'unexpected_adoption'):
            worker.execute(frame, None)
        rpc.assert_called_once_with('worker.adopt', **{k: v for k, v in _SCOPE.items() if k != 'epoch'})
        assert board.read_bytes() == original


def test_worker_refuses_retained_claim_before_adopt(tmp_path):
    from agent import managed_worker as worker

    directory = worker.outbox_dir(tmp_path, _SCOPE['execution_id'])
    path = _seed(directory, 'session.sidecars', {'patch': {'codex_thread_id': 'old'}})
    before = path.read_bytes()
    frame = dict(home=str(tmp_path), scope=_SCOPE, policy={}, api_key=None)
    with (patch.object(worker, 'bind_worker_policy'), patch('hermes_scope.push_state'),
          patch('gateway.session_policy.restore_policy', create=True), patch('gateway.session_policy.policy_scope'),
          patch('gateway.session_worker_construct.worker_route', return_value={'api_mode': 'codex_responses'}),
          patch('agent.runtime_session_store.WorkerRPC') as factory):
        rpc = factory.return_value
        rpc.return_value = {'owner_epoch': 1}
        with TestCase().assertRaises(WorkerPersistenceError):
            worker.execute(frame, None)
        rpc.assert_not_called()
        assert path.read_bytes() == before


def test_fresh_claim_never_consumes_journal_appearing_during_adopt(tmp_path):
    directory = tmp_path / 'fresh'
    calls = []

    def rpc(method, **params):
        calls.append(method)
        if method == 'worker.adopt':
            _seed(directory, 'usage.main', {'input_tokens': 4})
            return {'owner_epoch': 1}
        return {}

    with TestCase().assertRaisesRegex(WorkerPersistenceError, 'unsafe_outbox'):
        RuntimeSessionStore(rpc, _SCOPE, directory, FRESH_ADMISSION)
    assert calls == ['worker.adopt']
    assert json.loads((directory / 'pending.json').read_bytes())['pending']


def test_fresh_claim_adopts_under_lock_then_finishes(tmp_path):
    directory = tmp_path / 'fresh'
    calls = []

    def rpc(method, **params):
        calls.append(method)
        if method == 'worker.adopt':
            assert 'epoch' not in params
            with TestCase().assertRaisesRegex(WorkerPersistenceError, 'outbox_in_use'):
                RuntimeSessionStore(rpc, _SCOPE, directory)
            return {'owner_epoch': 1}
        assert params['sequence'] == 1 and params['operation'] == 'execution.finish'
        return {}

    store = RuntimeSessionStore(rpc, _SCOPE, directory, FRESH_ADMISSION)
    try:
        store.finish()
        assert calls == ['worker.adopt', 'worker.persist']
    finally:
        store.close()


def test_effective_route_before_durable_adoption(tmp_path):
    import sqlite3
    from contextlib import closing, nullcontext
    from types import SimpleNamespace
    from agent import managed_worker as worker
    from agent.managed_route import ManagedRouteRefused
    from persistence.sqlite.authority._runtime import _secret_digest
    from persistence.sqlite.workers._executions import adopt_worker_execution

    chain = [{'provider': 'backup', 'model': 'second'}]
    policy = dict(source='cli', platform='cli', cwd=str(tmp_path), model='first', toolsets=[],
                  terminal_json=json.dumps({'TERMINAL_CWD': str(tmp_path)}),
                  config_json=json.dumps({'model': {'provider': 'custom:relay', 'api_mode': 'chat_completions'}}),
                  request_json=json.dumps({'construct_v1': dict(fallback_model=chain,
                      ephemeral_system_prompt=None, prefill_messages=None)}))
    frame = dict(home=str(tmp_path), scope=_SCOPE, policy=policy, api_key=None)
    with (closing(sqlite3.connect(':memory:')) as db, patch.object(worker, 'bind_worker_policy'),
          patch('hermes_scope.push_state'), patch('gateway.session_policy.policy_scope', return_value=nullcontext()),
          patch('gateway.session_worker_construct.route_runtime') as resolve,
          patch('agent.runtime_session_store.WorkerRPC') as factory):
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE runtime_epoch(singleton,epoch);
            INSERT INTO runtime_epoch VALUES(1,1);
            CREATE TABLE sessions(id,runtime_generation);
            INSERT INTO sessions VALUES('s',1);
            CREATE TABLE session_admissions(seq,admission_id,target_session_id,generation,owner_epoch,status,lineage_json);
            INSERT INTO session_admissions VALUES(1,'one','s',1,1,'started','[]');
            CREATE TABLE worker_executions(execution_id,session_id,generation,owner_epoch,status,adoption_digest);
        """)
        db.execute("INSERT INTO worker_executions VALUES(?, 's',1,1,'registered',?)",
                   (_SCOPE['execution_id'], _secret_digest('fixture')))
        db.commit()

        def adopt(method, **params):
            assert method == 'worker.adopt'
            with db:
                adopt_worker_execution(SimpleNamespace(_execute_write=lambda fn: fn(db)),
                                       epoch=1, adoption_secret='fixture', **params)
            raise RuntimeError('fixture adopted')

        factory.return_value.side_effect = adopt
        for mode, fallback in [('codex_app_server', None), ('unknown', None), (None, None),
                               ('codex_app_server', chain[0])]:
            resolve.return_value = ({'provider': 'custom', 'api_mode': mode}, fallback)
            try:
                worker.execute(frame, None)
            except ManagedRouteRefused as failure:
                assert failure.result['failure_retryable'] is False
            finally:
                assert db.execute('SELECT status FROM worker_executions').fetchone()[0] == 'registered'
            assert not worker.outbox_dir(tmp_path, _SCOPE['execution_id']).exists()
            factory.return_value.assert_not_called()
        resolve.reset_mock()
        resolve.return_value = ({'provider': 'openrouter', 'api_mode': 'chat_completions'}, None)
        with TestCase().assertRaisesRegex(RuntimeError, 'fixture adopted'):
            worker.execute(frame, None)
        resolve.assert_called_once()
        assert resolve.call_args.args[1]['fallback_providers'] == chain
        assert resolve.call_args.args[2:] == ('first', None)
        assert db.execute('SELECT status FROM worker_executions').fetchone()[0] == 'running'


def test_invalid_saved_policy_stops_before_claim(tmp_path):
    from agent import managed_worker as worker

    frame = dict(home=str(tmp_path), scope=_SCOPE, policy={})
    with (patch.object(worker, 'bind_worker_policy'), patch('hermes_scope.push_state'),
          patch('gateway.session_policy.restore_policy', side_effect=ValueError('invalid policy'), create=True),
          patch('agent.runtime_session_store.WorkerRPC') as factory):
        factory.return_value.return_value = {'owner_epoch': 0}
        with TestCase().assertRaisesRegex(ValueError, 'invalid policy'):
            worker.execute(frame, None)
        factory.return_value.assert_not_called()
        assert not worker.outbox_dir(tmp_path, _SCOPE['execution_id']).exists()
