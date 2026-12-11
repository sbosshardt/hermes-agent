"""Local fork's scoped source-only writer tripwire; not an upstream test pattern."""

import pytest

from tests.persistence_sqlite.core._local_writer_lock_audit import (
    COORDINATION,
    HOLDER,
    ROOT,
    WRITER_LOCK,
    scan,
)


@pytest.mark.parametrize("audit", ["calls", "uses"])
@pytest.mark.parametrize("module", [HOLDER, COORDINATION])
def test_current_writer_sources_match_ownership_contract(module, audit):
    source = (ROOT / module).read_text(encoding="utf-8")
    helper = (ROOT / WRITER_LOCK).read_text(encoding="utf-8")
    assert scan(module, source, helper, audit) == []
