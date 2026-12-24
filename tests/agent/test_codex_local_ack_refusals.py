"""C08/C09 refusal controls: invalid ACK, row identity and compaction."""
import pytest

from agent.codex_runtime_history_seed import SIDECAR_PROVENANCE_KEY, sidecar_provenance
from agent.turn_context import compose_user_api_content
from persistence.conversation.messages import NewMessage
from tests.agent._local_codex_carry_helpers import (
    accepted_turn,
    append_user,
    close_local,
    compact_live,
    inert_codex_boundaries,
    local_db_agent,
    stored_rows,
)
from tests.agent.test_codex_local_ack_persistence import _run_with_local_turn

pytestmark = pytest.mark.usefixtures("inert_codex_boundaries")


@pytest.mark.parametrize("mutation", [
    {"input_accepted": False}, {"input_accepted": None}, {"input_accepted": 1},
    {"input_accepted": "true"}, {"turn_id": None}, {"turn_id": ""},
    {"turn_id": "  "}, {"turn_id": 7}, {"submitted_user_text": None},
    {"submitted_user_text": "foreign input"}, {"submitted_user_text": ["not text"]},
])
def test_invalid_ack_never_authorizes_current_context(tmp_path, monkeypatch, mutation):
    db, agent = local_db_agent(tmp_path, session_id="invalid-ack")
    recall = "private selected history"
    _run_with_local_turn(agent, monkeypatch,
                         lambda wire: accepted_turn(wire, **mutation), recall=recall)
    try:
        agent.run_conversation("What was approved?")
        user = [row for row in stored_rows(db, agent.session_id) if row["role"] == "user"]
        assert len(user) == 1 and user[0]["api_content"] is None
        assert "_codex_history_sidecar" not in (user[0]["display_metadata"] or {})
    finally:
        close_local(db, agent)


@pytest.mark.parametrize("guard", ["other-session", "wrong-role", "archived", "rewritten", "invalid-id"])
@pytest.mark.parametrize("worker", [False, True], ids=["owner", "worker"])
def test_native_row_id_writer_rejects_unauthorized_equal_text_fallback(tmp_path, guard, worker):
    db, agent = local_db_agent(tmp_path, session_id="row-owner", worker_store=worker)
    try:
        sid, content = agent.session_id, "same repeated text"
        other = "other-owner"
        from tests.fixtures.storage_seed import seed_session
        seed_session(db, other, "cli", model="codex")
        old_id = append_user(db, sid, content)
        row_id = old_id
        if guard == "other-session":
            row_id = append_user(db, other, content)
        elif guard == "wrong-role":
            row_id = append_user(db, sid, content, role="assistant")
        elif guard == "archived":
            db.messages.compact(sid, [NewMessage.from_live({"role": "user", "content": content})])
        elif guard == "rewritten":
            assert db.messages.set_user_message_content(sid, old_id, "rewritten") is True
        elif guard == "invalid-id":
            row_id = True
        append_user(db, sid, content)
        before = stored_rows(db, sid, include_inactive=True)
        before_other = stored_rows(db, other, include_inactive=True)
        if worker and guard == "invalid-id":
            # Refused before journaling: the turn boundary never submits a bool
            # to the owner (which would reject it and fence the receipt stream).
            from agent.turn_context import _stamp_acknowledged_codex_sidecar
            agent.persistence = None
            journal = agent._session_db.journal
            message = {"role": "user", "content": content, "_row_id": row_id}
            _stamp_acknowledged_codex_sidecar(agent, message, "unsent replay text", preflight_compressed=False)
            assert agent._session_db.journal is journal and "_codex_input_accepted" not in message
        else:
            writer = agent._session_db if worker else db.messages
            assert writer.set_message_api_content(sid, row_id, content, "unsent replay text") == 0
        assert stored_rows(db, sid, include_inactive=True) == before
        assert stored_rows(db, other, include_inactive=True) == before_other
    finally:
        close_local(db, agent)


@pytest.mark.parametrize("worker", [False, True], ids=["owner", "worker"])
def test_native_in_place_compaction_retained_id_updates_only_compacted_row(tmp_path, worker):
    db, agent = local_db_agent(tmp_path, session_id="compacted-row", worker_store=worker)
    try:
        sid = agent.session_id
        old = append_user(db, sid, "old turn")
        copied = [{"role": "user", "content": "current turn"}]
        current = compact_live(db, sid, copied)
        wire = compose_user_api_content("current turn", "new selected fact", "")
        writer = agent._session_db if worker else db.messages
        assert writer.set_message_api_content(sid, old, "old turn", "wrong") == 0
        marker = {SIDECAR_PROVENANCE_KEY: sidecar_provenance("current turn", wire)}
        assert writer.set_message_api_content(
            sid, current, "current turn", wire, display_metadata=marker) == 1
        stored = stored_rows(db, sid)[0]
        assert stored["api_content"] == wire
        assert stored["display_metadata"][SIDECAR_PROVENANCE_KEY] == marker[SIDECAR_PROVENANCE_KEY]
    finally:
        close_local(db, agent)
