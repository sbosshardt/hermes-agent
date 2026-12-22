"""The real frame reader must not turn pre-adoption traffic into normal output."""
import asyncio
from io import BytesIO
from threading import RLock
from types import SimpleNamespace

import pytest

from gateway import session_managed_worker as managed


@pytest.mark.parametrize('frames, outcome, want_events', [
    ([{'type': 'delta', 'text': 'ordinary'}], 'unknown', []),
    ([{'type': 'result', 'result': {'final_response': 'answer'}}, {'type': 'finished'}], 'unknown', []),
    ([{'type': 'prompt_settled', 'prompt_id': 'p'}], 'unknown', []),
    ([{'type': 'activity'}, {'type': 'preadopt_refused', 'reason': 'credential_quota'}], 'unknown', []),
    ([{'type': 'ready', 'pid': 71}, {'type': 'ready', 'pid': 71},
      {'type': 'delta', 'text': 'ordinary'}], 'unknown', []),
    ([{'type': 'ready', 'pid': 71.0}, {'type': 'delta', 'text': 'ordinary'}], 'unknown', []),
    ([{'type': 'ready', 'pid': 71}, {'type': 'activity'}, {'type': 'delta', 'text': 'ordinary'},
      {'type': 'result', 'result': {'final_response': 'answer'}}, {'type': 'finished'}], 'answer', ['ordinary']),
    ([{'type': 'preadopt_refused', 'reason': 'credential_quota'}], 'refusal', []),
    ([{'type': 'ready', 'pid': 71}, {'type': 'preadopt_refused', 'reason': 'credential_quota'}], 'unknown', []),
], ids=['delta', 'completion', 'prompt', 'activity', 'duplicate-ready', 'untyped-ready',
        'validated-ready', 'early-refusal', 'late-refusal'])
def test_owner_enforces_adoption_frame_order(monkeypatch, frames, outcome, want_events):
    from gateway import session_context_refs, session_runtime_workers

    writes = []
    class ControlsPipe(BytesIO):
        def write(self, data):
            writes.append(data)
            return super().write(data)

    wire = [{'type': 'hello', 'pid': 71}, *frames]
    process = SimpleNamespace(stdin=ControlsPipe(), stdout=BytesIO(b''.join(map(managed.encode_frame, wire))),
                              stderr=None, pid=71, poll=lambda: 0, wait=lambda *_a, **_kw: 0)
    worker = managed.ManagedWorker(process)
    events, prompts = [], []
    controls = SimpleNamespace(snapshot=lambda *_: None, remote_responders={'p': object()}, pending={})
    stream = SimpleNamespace(lock=RLock(), publish=lambda *_: None)
    authority = SimpleNamespace(
        sessions={'sid': SimpleNamespace(controls=controls, event_stream=stream)},
        _managed_workers={'sid': worker}, pending_results={}, waiters={}, executing={'sid': 1},
        adopt_agent=lambda *_: None, _publish_pending=lambda *_: None,
        publish_execution=lambda sid, generation, kind, value: events.append(value['text']))
    scope = {'pid': 71, 'birth': 'synthetic', 'secret': 'fixture', 'session_id': 'sid', 'execution_id': 'eid'}

    async def assent(*_args): return scope
    async def spawn(*_args): return worker, process
    async def text(*_args): return 'input', None
    async def lost(*_args): return None

    monkeypatch.setattr(session_context_refs, 'managed_turn_text', text)
    monkeypatch.setattr(session_runtime_workers, 'tracked_write', assent)
    monkeypatch.setattr(managed, '_spawn_registered_worker', spawn)
    monkeypatch.setattr(managed, '_bootstrap', lambda *_: {'api_key': None})
    monkeypatch.setattr(managed, '_record_lost_attempt', lambda *args: prompts.append(args[3]))
    monkeypatch.setattr(managed, '_settle_lost', lost)
    monkeypatch.setattr(managed, '_settled_session_usage', lambda *_: {})
    ref = SimpleNamespace(session_id='sid')
    row = {'admission_id': 'aid', 'generation': 1, 'principal_id': 'fixture'}
    policy = SimpleNamespace(kanban_json=None)

    async def run():
        async with asyncio.timeout(3):
            return await managed.execute_managed(authority, ref, row, policy)

    if outcome == 'unknown':
        with pytest.raises(managed.ManagedExecutionUnknown):
            asyncio.run(run())
        assert not authority.pending_results
        assert prompts == ['invalid_worker_frame']
        assert len(writes) == 1  # only bootstrap; no finish sent to an unadopted worker
        assert 'p' in controls.remote_responders
    else:
        response = asyncio.run(run())
        result = authority.pending_results['aid']['result']
        if outcome == 'refusal':
            assert result['failure_reason'] == 'rate_limit'
            assert len(writes) == 1
        else:
            assert response == result['final_response'] == 'answer'
            assert len(writes) == 2
    assert events == want_events
