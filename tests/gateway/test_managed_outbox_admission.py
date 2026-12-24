"""A new admission owns a fresh outbox; retained work is refused before a worker exists."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent.managed_worker import outbox_dir
from gateway import session_managed_worker as gateway


def _authority(home):
    return SimpleNamespace(profile_id=str(home), pending_results={})


@pytest.mark.asyncio
async def test_retained_outbox_is_refused_before_a_worker_exists(tmp_path):
    authority = _authority(tmp_path)
    directory = outbox_dir(tmp_path, 'admission-worker:one')
    directory.mkdir(parents=True)
    (directory / 'pending.json').write_text('{}')
    ref = SimpleNamespace(session_id='s')
    with (patch('gateway.session_policy.workspace_ready', return_value=True),
          patch.object(gateway, 'execute_managed', new=AsyncMock(return_value='next')) as dispatch):
        result = await gateway.admit_managed(authority, ref, {'admission_id': 'one', 'payload': {}}, None)
    dispatch.assert_not_awaited()
    refusal = authority.pending_results['one']['result']
    assert refusal['failed'] and not refusal['completed'] and not refusal['failure_retryable']
    assert refusal['failure_reason'] == 'managed_route_unsupported'
    assert result == refusal['final_response']


@pytest.mark.asyncio
async def test_a_fresh_namespace_still_dispatches(tmp_path):
    authority = _authority(tmp_path)
    ref = SimpleNamespace(session_id='s')
    with (patch('gateway.session_policy.workspace_ready', return_value=True),
          patch.object(gateway, 'execute_managed', new=AsyncMock(return_value='next')) as dispatch):
        result = await gateway.admit_managed(authority, ref, {'admission_id': 'two', 'payload': {}}, None)
    dispatch.assert_awaited_once()
    assert result == 'next'
