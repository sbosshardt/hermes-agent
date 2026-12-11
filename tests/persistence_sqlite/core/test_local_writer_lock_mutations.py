"""In-memory source mutations. The reported line and expression must be the intended site."""

import ast
from textwrap import dedent

import pytest

from tests.persistence_sqlite.core._local_writer_lock_audit import COORDINATION, HOLDER, ROOT, WRITER_LOCK, scan


@pytest.fixture(scope="module")
def sources():
    return {path: (ROOT / path).read_text(encoding="utf-8") for path in (HOLDER, COORDINATION, WRITER_LOCK)}


def _method(tree, cls, name):
    owner = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == cls)
    return next(node for node in owner.body if isinstance(node, ast.FunctionDef) and node.name == name)


def _stmt(text):
    return ast.parse(dedent(text)).body[0]


def _assert_refused(module, tree, helper, audit, scope, expression):
    source = ast.unparse(ast.fix_missing_locations(tree))
    probe = ast.parse(expression, mode="eval").body
    lines = [node.lineno for node in ast.walk(ast.parse(source)) if isinstance(node, ast.expr)
             and ast.dump(node) == ast.dump(probe)]
    assert len(lines) == 1, (expression, lines)
    sites = scan(module, source, helper, audit)
    assert any((site.line, site.scope, site.expression) == (lines[0], scope, expression) for site in sites), sites


@pytest.mark.parametrize("audit", ["calls", "uses"])
@pytest.mark.parametrize("module, owner_class, owner_method, receiver", [
    (HOLDER, "StoreHolder", "_execute_write", "self"),
    (COORDINATION, "SQLiteCoordinationRepository", "_ledger_setup", "holder"),
])
@pytest.mark.parametrize("change", [
    "unlocked", "handoff", "context_expr", "wrong_lock", "extra_manager", "lookalike", "rebind", "duplicate_import",
    "ignored_acquire", "wrong_release", "def", "async_def", "lambda", "class",
])
def test_native_context_accepts_only_its_owned_body(sources, audit, module, owner_class, owner_method, receiver, change):
    tree = ast.parse(sources[module])
    owner = _method(tree, owner_class, owner_method)
    lock = next(node for node in ast.walk(owner) if isinstance(node, ast.With) and any(
        isinstance(item.context_expr, ast.Call) and isinstance(item.context_expr.func, ast.Name)
        and item.context_expr.func.id == "writer_mutex_until" for item in node.items
    ))
    helper = sources[WRITER_LOCK]
    scope = f"{owner_class}.{owner_method}"
    expr = f"{receiver}._conn.execute('AUDIT_PROBE')"
    if change in {"unlocked", "handoff"}:
        if change == "handoff":
            expr = f"audit_probe({receiver}._conn)"
        owner.body.insert(2, _stmt(expr))
    elif change == "context_expr":
        lock.items.insert(0, ast.withitem(ast.parse(expr, mode="eval").body, None))
    elif change == "lookalike":
        # Same context in another method must not receive the exemption.
        owner.name = "audit_lookalike"
        scope = f"{owner_class}.audit_lookalike"
        lock.body.append(_stmt(expr))
    elif change in {"wrong_lock", "extra_manager", "rebind", "duplicate_import", "ignored_acquire", "wrong_release"}:
        if change == "wrong_lock":
            lock.items[-1].context_expr.args[0].attr = "_read_conns_lock"
        elif change == "extra_manager":
            lock.items.append(ast.withitem(ast.parse("nullcontext()", mode="eval").body, None))
        elif change == "rebind":
            tree.body.append(_stmt("writer_mutex_until = nullcontext"))
        elif change == "duplicate_import":
            # Python assigns both aliases in order; the second shadows the actual mutex helper.
            binding = next(node for node in tree.body if isinstance(node, ast.ImportFrom)
                           and node.module == "persistence.sqlite._state.write"
                           and any(a.name == "writer_mutex_until" for a in node.names))
            binding.names.append(ast.alias(name="audit_noop_context", asname="writer_mutex_until"))
        elif change == "ignored_acquire":
            helper = helper.replace("if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):",
                                    "if lock.acquire(timeout=max(0.0, deadline - time.monotonic())):")
        else:
            helper = helper.replace("        lock.release()", "        other.release()")
        lock.body.append(_stmt(expr))
    else:
        # Audit both direct operations and alias handoffs in deferred scopes.
        expr = "audit_probe(audit_alias)" if change == "lambda" else "audit_alias.execute('AUDIT_DEFERRED')"
        lock.body.append(_stmt(f"audit_alias = {receiver}._conn"))
        declaration, suffix = {
            "def": (f"def audit_deferred():\n    {expr}", "audit_deferred"),
            "async_def": (f"async def audit_deferred():\n    {expr}", "audit_deferred"),
            "lambda": (f"callback = lambda: {expr}", "<lambda>"),
            "class": (f"class AuditDeferred:\n    {expr}", "AuditDeferred"),
        }[change]
        lock.body.append(_stmt(declaration))
        scope += "." + suffix
    _assert_refused(module, tree, helper, audit, scope, expr)


@pytest.mark.parametrize("audit", ["calls", "uses"])
def test_plain_lock_context_is_not_held_while_its_preceding_item_evaluates(sources, audit):
    tree = ast.parse(sources[HOLDER])
    owner = _method(tree, "StoreHolder", "_try_wal_checkpoint")
    lock = next(node for node in ast.walk(owner) if isinstance(node, ast.With))
    expr = "audit_probe(self._conn)"
    lock.items.insert(0, ast.withitem(ast.parse(expr, mode="eval").body, None))
    _assert_refused(HOLDER, tree, sources[WRITER_LOCK], audit, "StoreHolder._try_wal_checkpoint", expr)


@pytest.mark.parametrize("audit", ["calls", "uses"])
def test_checkpoint_toggle_exception_does_not_admit_new_operations(sources, audit):
    tree = ast.parse(sources[HOLDER])
    owner = _method(tree, "StoreHolder", "_disable_close_time_checkpoint")
    expr = "conn.execute('AUDIT_CHECKPOINT')"
    owner.body.append(_stmt(expr))
    _assert_refused(HOLDER, tree, sources[WRITER_LOCK], audit, "StoreHolder._disable_close_time_checkpoint", expr)


@pytest.mark.parametrize("audit", ["calls", "uses"])
@pytest.mark.parametrize("method, expected", [("_execute_optional_write", True), ("_other_optional_write", False)])
def test_only_the_local_optional_owner_may_add_a_third_timed_context(sources, audit, method, expected):
    # This is a source-only stand-in, not evidence about the optional transaction at runtime.
    tree = ast.parse(sources[HOLDER])
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "StoreHolder")
    cls.body[:] = [node for node in cls.body if not (
        isinstance(node, ast.FunctionDef) and node.name == "_execute_optional_write"
    )]
    expr = "self._conn.execute('AUDIT_OPTIONAL')"
    cls.body.append(_stmt(f'''
        def {method}(self, fn):
            deadline = time.monotonic() + 0.05
            with writer_mutex_until(self._lock, deadline, db=self, site=write_site(fn)):
                {expr}
    '''))
    if expected:
        assert scan(HOLDER, ast.unparse(ast.fix_missing_locations(tree)), sources[WRITER_LOCK], audit) == []
    else:
        _assert_refused(HOLDER, tree, sources[WRITER_LOCK], audit, f"StoreHolder.{method}", expr)
