"""Schema-less sessions from the v0.23 fork and v1 must not be zipped by width."""
import sqlite3
from contextlib import closing

import pytest

from persistence.sqlite.admin import _lost_and_found as laf
from persistence.sqlite.admin import _recovery
from persistence.sqlite.admin._schema_history import current_declared_columns
from tests.hermes_cli.test_session_recovery_lost_and_found import (
    _create_store,
    _make_schema_unreadable_source,
    _store_file,
)

# v0.23.0 fork DDL (653737dc0f, hermes_state_common.py), independent of the inference registry.
_FORK_COLUMNS = tuple("""
    id runtime_revision runtime_generation source created_source user_id session_key chat_id
    chat_type thread_id display_name origin_json expiry_finalized model model_config system_prompt
    system_prompt_hash parent_session_id started_at ended_at end_reason message_count tool_call_count
    input_tokens output_tokens cache_read_tokens cache_write_tokens reasoning_tokens cwd git_branch
    git_repo_root git_metadata_generation billing_provider billing_base_url billing_mode estimated_cost_usd
    actual_cost_usd cost_status cost_source pricing_version title title_source last_activity_at
    last_activity_description last_activity_provenance api_call_count auto_recall_attempt_count
    auto_recall_success_count auto_recall_failure_count auto_recall_total_latency_ms
    auto_recall_min_latency_ms auto_recall_max_latency_ms handoff_state handoff_platform handoff_error
    compression_failure_cooldown_until compression_failure_error compression_fallback_streak
    compression_ineffective_count compression_recovery_deadline compression_overload_streak profile_name
    transport_profile rewind_count archived auto_archived pinned hidden last_read_at tool_names
    transcript_revision
""".split())
_RECALL_COLUMNS = _FORK_COLUMNS[46:52]
_BASE_COLUMNS = tuple(name for name in _FORK_COLUMNS if name not in _RECALL_COLUMNS)
_V1_TAIL = ("prompt_cache_clock", "project_id")
_V1_COLUMNS = _BASE_COLUMNS + _V1_TAIL + _RECALL_COLUMNS
_SID = "20261107_174500_abc123"
_VALUES = {
    "id": _SID, "source": "cli", "model": "test-model", "started_at": 1_793_973_000.5,
    "title": "Recovered fixture", "api_call_count": 21,
    "handoff_state": "failed", "handoff_platform": "cli", "handoff_error": "Synthetic failure",
    "compression_failure_cooldown_until": 1_793_973_001.5,
    "compression_failure_error": "Synthetic error", "compression_fallback_streak": 23,
    "compression_ineffective_count": 24, "compression_recovery_deadline": 1_793_973_002.5,
    "compression_overload_streak": 25, "profile_name": "fixture", "transport_profile": "fixture",
    "rewind_count": 3, "archived": 0, "auto_archived": 0, "pinned": 1, "hidden": 0,
    "last_read_at": 1_793_973_003.5, "tool_names": '["fixture"]', "transcript_revision": 27,
    **dict(zip(_RECALL_COLUMNS, (11, 7, 4, 163, 2, 43), strict=True)),
}
_V1_VALUES = dict(zip(_V1_TAIL, ('{"captured_at":1}', "fixture-project"), strict=True))


def _lost_and_found(path, *records):
    # Synthetic shell output: no data from a real database and no sqlite3 CLI dependency.
    width = max(map(len, records))
    cells = ", ".join(f"c{i}" for i in range(width))
    placeholders = ", ".join("?" for _ in range(width + 4))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(f"CREATE TABLE lost_and_found (rootpgno, pgno, nfield, id, {cells})")
        for rowid, record in enumerate(records, 1):
            conn.execute(f"INSERT INTO lost_and_found VALUES ({placeholders})", (
                2, 2, len(record), rowid, *record, *((None,) * (width - len(record))),
            ))


@pytest.mark.parametrize("layout,has_v1_tail", [
    pytest.param(_FORK_COLUMNS, False, id="fresh-old-fork"),
    pytest.param(_FORK_COLUMNS + _V1_TAIL, True, id="old-fork-upgraded-to-v1"),
    pytest.param(_V1_COLUMNS, True, id="fresh-v1"),
])
def test_page_salvage_recognizes_discriminated_physical_layout(tmp_path, layout, has_v1_tail):
    expected = {**_VALUES, **(_V1_VALUES if has_v1_tail else {})}
    lf_path = tmp_path / "lost_and_found.db"
    _lost_and_found(lf_path, tuple(expected.get(name) for name in layout))
    output = _store_file(tmp_path / "output")
    _create_store(output)

    with closing(sqlite3.connect(lf_path)) as lf, closing(sqlite3.connect(output)) as dest:
        report = laf.map_lost_and_found_rows(lf, dest)
        assert report["mapped_by_layout"] == 1
        assert report["unrecognized_layout_rows"] == 0
        assert report["ambiguous_fork_layout_rows"] == 0
        assert report["inferred_layouts"]["sessions"][str(len(layout))] == list(layout)
        found = dest.execute(
            f"SELECT {', '.join(expected)} FROM sessions WHERE id = ?", (_SID,),
        ).fetchone()
        assert found == tuple(expected.values())
        assert _recovery._lost_and_found_plausibility_errors(dest) == []
        assert tuple(row[1] for row in dest.execute("PRAGMA table_info(sessions)")) == _V1_COLUMNS
    assert current_declared_columns("sessions") == _V1_COLUMNS


def test_page_salvage_omits_ambiguous_append_only_fork_counters(tmp_path):
    # A pre-fork store received the recall columns via ALTER TABLE. Its last
    # integers also fit a store upgraded from before transcript_revision.
    layout = _BASE_COLUMNS + _RECALL_COLUMNS
    lf_path = tmp_path / "lost_and_found.db"
    _lost_and_found(lf_path, tuple(_VALUES.get(name) for name in layout))
    output = _store_file(tmp_path / "output")
    _create_store(output)

    with closing(sqlite3.connect(lf_path)) as lf, closing(sqlite3.connect(output)) as dest:
        report = laf.map_lost_and_found_rows(lf, dest)
        assert report["mapped_by_layout"] == 1
        assert report["unrecognized_layout_rows"] == 0
        assert report["ambiguous_fork_layout_rows"] == 1
        assert dest.execute(
            "SELECT source, started_at, model, transcript_revision, auto_recall_attempt_count, "
            "auto_recall_max_latency_ms FROM sessions WHERE id = ?", (_SID,),
        ).fetchone() == ("cli", _VALUES["started_at"], _VALUES["model"], 0, 0, None)


def test_page_salvage_does_not_verify_same_width_fork_v1_ambiguity(tmp_path, monkeypatch):
    # These positions line up as INTEGER in both same-width layouts but mean
    # different things; width and affinity alone cannot select a winner.
    assert (_FORK_COLUMNS + _V1_TAIL).index("auto_recall_max_latency_ms") == _V1_COLUMNS.index(
        "compression_fallback_streak"
    )
    cells = {"id": _SID, "source": "cli", "started_at": 1_793_973_000.5, "auto_recall_max_latency_ms": 43}
    source = _store_file(tmp_path / "source")
    _make_schema_unreadable_source(source)
    output = tmp_path / "recovered.db"

    def shell_fixture(snapshot, lf_path, binary):
        assert snapshot != source and tmp_path in snapshot.parents
        _lost_and_found(lf_path, tuple(cells.get(name) for name in _FORK_COLUMNS + _V1_TAIL))
        return {"binary": binary, "attempts": []}

    monkeypatch.setattr(laf, "find_sqlite3_cli", lambda: "fixture-shell")
    monkeypatch.setattr(laf, "run_cli_lost_and_found_recover", shell_fixture)
    report = _recovery.recover_session_database(source, output, work_dir=tmp_path, allow_partial=True)
    assert report["mode"] == "lost_and_found_salvage"
    assert report["source_unchanged"] is True
    assert report["lost_and_found"]["mapped_by_layout"] == 1
    assert report["lost_and_found"]["unrecognized_layout_rows"] == 0
    assert report["lost_and_found"]["ambiguous_fork_layout_rows"] == 1
    assert report["verification"]["healthy"] is False
    assert report["verified"] is False
    assert any("ambiguous" in error for error in report["verification"]["errors"])
    with closing(sqlite3.connect(output)) as dest:
        assert dest.execute(
            "SELECT started_at, auto_recall_max_latency_ms, compression_fallback_streak "
            "FROM sessions WHERE id = ?", (_SID,),
        ).fetchone() == (cells["started_at"], None, 0)
