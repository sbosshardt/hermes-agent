"""Restricted journal recovery must not enlarge the worker write vocabulary."""
import json
from unittest import TestCase
from unittest.mock import Mock

from agent.runtime_session_child import ChildSessionStore
from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError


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
        ('session.auto_recall_metrics', {'attempts': 1, 'success': 1, 'failures': 0,
                                         'total_latency_ms': 4, 'min_latency_ms': 4, 'max_latency_ms': 4}),
        ('tool.dispatch', {'tool_call_id': 'call-1', 'tool_name': 'terminal'}),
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
            store.adopt({'owner_epoch': 2})
        with TestCase().assertRaisesRegex(WorkerPersistenceError, 'unsafe_pending'):
            store.retry_pending()
        assert store.path.read_bytes() == original
        rpc.assert_not_called()
    finally:
        store._outbox_owner.close()
