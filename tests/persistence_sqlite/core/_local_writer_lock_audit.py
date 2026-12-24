"""Lexical tripwire for the two v1 SQLite writer owners, not a Python alias proof.

Only the exact native bounded contexts can extend ownership. Source is parsed,
never executed. Arbitrary dynamic rebinding, receiver aliases and interprocedural
connection propagation are outside this audit; runtime ownership is tested separately.
"""

import ast
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HOLDER = "persistence/sqlite/_holder.py"
COORDINATION = "persistence/sqlite/authority/coordination.py"
WRITER_LOCK = "persistence/sqlite/_state/write.py"

_RECEIVER = {HOLDER: "self", COORDINATION: "holder"}
_OWNER = {
    # Clean tag has _execute_write and _ledger_setup. The third named owner is
    # local to the recall-telemetry carry and is absent on the clean tag.
    HOLDER: ("StoreHolder", ("_execute_write", "_execute_optional_write")),
    COORDINATION: ("SQLiteCoordinationRepository", ("_ledger_setup",)),
}
_CONTEXT = {
    HOLDER: ("writer_mutex_until(self._lock, deadline, db=self, site=write_site(fn))",),
    COORDINATION: (
        "translated()", "writer_mutex_until(holder._lock, deadline, db=holder, site=write_site(step))",
    ),
}
_LOCK_NAME = "writer_mutex_until"
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_EXPECTED_HELPER = ast.parse('''
@contextmanager
def writer_mutex_until(lock, deadline, *, db=None, site=None):
    if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        if db is not None:
            _log_writer_owner(db, site)
        raise WriterMutexTimeout(
            "database is locked (in-process state.db writer mutex exceeded write patience)"
        )
    if db is not None:
        db._writer_owner = (threading.current_thread().name, site, time.monotonic())
    try:
        yield
    finally:
        if db is not None:
            db._writer_owner = None
        lock.release()
''').body[0]


def _shape(node):
    return ast.dump(node, include_attributes=False)


def _expr(text):
    return _shape(ast.parse(text, mode="eval").body)


def _local_nodes(body):
    """Enumerate a lexical scope, including control flow but not nested bodies."""
    for node in body:
        yield node
        if not isinstance(node, _DEFS):
            yield from _local_nodes(ast.iter_child_nodes(node))


def _bindings(nodes, name):
    for node in nodes:
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            if any((a.asname or a.name.partition(".")[0]) in {name, "*"} for a in node.names):
                yield node
        elif isinstance(node, ast.Name):
            if node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
                yield node
        elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler,
                                ast.MatchAs, ast.MatchStar)) and node.name == name
              or isinstance(node, ast.MatchMapping) and node.rest == name):
            yield node


def _unique_statement(body, name, kind):
    matches = list(_bindings(_local_nodes(body), name))
    if len(matches) == 1 and isinstance(matches[0], kind) and matches[0] in body:
        return matches[0]
    return None


def _canonical_import(tree, name, source):
    node = _unique_statement(tree.body, name, ast.ImportFrom)
    return node is not None and node.level == 0 and node.module == source and any(
        alias.name == name and alias.asname is None for alias in node.names
    )


def _verified_helper(tree):
    helper = _unique_statement(tree.body, _LOCK_NAME, ast.FunctionDef)
    if helper is None or not _canonical_import(tree, "contextmanager", "contextlib"):
        return False
    # Match the actual timed acquire, refusal, yield and finally-release. Ignore docstring only.
    if ast.get_docstring(helper) is not None:
        helper.body = helper.body[1:]
    return _shape(helper) == _shape(_EXPECTED_HELPER)


def _bounded_withs(tree, module, helper_tree):
    if not _verified_helper(helper_tree) or not _canonical_import(
        tree, _LOCK_NAME, "persistence.sqlite._state.write"
    ):
        return set()
    cls_name, method_names = _OWNER[module]
    cls = _unique_statement(tree.body, cls_name, ast.ClassDef)
    if cls is None:
        return set()
    expected = tuple(map(_expr, _CONTEXT[module]))
    admitted = set()
    for method_name in method_names:
        owner = _unique_statement(cls.body, method_name, ast.FunctionDef)
        if owner is None or owner.decorator_list:
            continue
        local = list(_local_nodes(owner.body))
        if any(_bindings(local, _LOCK_NAME)) or any(_bindings(local, "self")):
            continue
        if any(arg.arg == _LOCK_NAME for arg in ast.walk(owner.args) if isinstance(arg, ast.arg)):
            continue
        if module == COORDINATION:
            binding = list(_bindings(local, "holder"))
            body = owner.body[1:] if ast.get_docstring(owner) is not None else owner.body
            first = body[0] if body else None
            if (len(binding) != 1 or not isinstance(first, ast.Assign) or first.targets != binding
                    or _shape(first.value) != _expr("self._store.holder()")):
                continue
        matches = [node for node in local if isinstance(node, ast.With)
                   and all(item.optional_vars is None for item in node.items)
                   and tuple(_shape(item.context_expr) for item in node.items) == expected]
        if len(matches) == 1:
            admitted.add(matches[0])
    return admitted


@dataclass(frozen=True, order=True)
class Site:
    line: int
    scope: str
    kind: str
    expression: str


# Exact existing construction/teardown sites, not method-wide exemptions. The
# checkpoint toggle also has a pre/post-lock structural-corruption caller; it is
# a known pre-existing outside-mutex path, NOT a verified lock-owned boundary.
# Values are exact occurrence counts: a duplicate statement under the same key
# is not covered. The read fallback and PASSIVE WAL checkpoint below are
# upstream v1.0.8 paths that hold ``self._lock`` directly with their own
# bounded wait instead of the timed writer_mutex_until context.
_KNOWN_HOLDER_SITES = {
    ("StoreHolder.__init__", "reference", "conn, self._conn = (self._conn, None)"): 1,
    ("StoreHolder.__init__", "handoff", "self._close_connection_quietly(conn)"): 1,
    ("StoreHolder._open_writer", "handoff", "self._close_connection_quietly(self._conn)"): 1,
    ("StoreHolder._connect_and_init_with_lock_patience", "handoff", "self._close_connection_quietly(self._conn)"): 1,
    ("StoreHolder._settle_lost_generation_locked", "handoff", "self._pin_connection(self._conn)"): 1,
    ("StoreHolder._disable_close_time_checkpoint", "reference", "conn = self._conn"): 1,
    ("StoreHolder._disable_close_time_checkpoint", "handoff", "getattr(conn, 'setconfig', None)"): 1,
    ("StoreHolder._disable_close_time_checkpoint", "call", "setconfig(flag, True)"): 1,
    # These are the earlier pooled-reader arm, not the later locked fallback
    # which also binds `conn`. Alias collection is deliberately flow-insensitive.
    ("StoreHolder._read_ctx_gen", "reference", "self._thread_read_conn.conn = conn"): 1,
    ("StoreHolder._read_ctx_gen", "reference", "yield conn"): 3,
    ("StoreHolder._read_ctx_gen", "reference", "conn = self._conn"): 1,
    ("StoreHolder._read_ctx_gen", "call", "conn.execute('PRAGMA busy_timeout')"): 1,
    ("StoreHolder._read_ctx_gen", "call", "conn.execute(f'PRAGMA busy_timeout={int(_READ_BUSY_TIMEOUT_S * 1000)}')"): 1,
    ("StoreHolder._read_ctx_gen", "call", "conn.execute(f'PRAGMA busy_timeout={int(previous_ms)}')"): 1,
    ("StoreHolder._try_wal_checkpoint", "call", "self._conn.execute('PRAGMA wal_checkpoint(PASSIVE)')"): 1,
}


def _result_refs(node):
    """Alternatives that can supply a syntactically bound alias (not a call graph)."""
    if isinstance(node, ast.IfExp):
        yield from _result_refs(node.body)
        yield from _result_refs(node.orelse)
    elif isinstance(node, ast.Attribute):
        yield node
        yield from _result_refs(node.value)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and node.args:
        yield node.args[0]
    else:
        yield node


def _assignment_pairs(node):
    if isinstance(node, ast.Assign):
        targets, value = node.targets, node.value
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
        targets, value = [node.target], node.value
    else:
        return
    for target in targets:
        if isinstance(target, ast.Name):
            yield target.id, value
        elif isinstance(target, (ast.List, ast.Tuple)) and isinstance(value, (ast.List, ast.Tuple)):
            for item, part in zip(target.elts, value.elts):
                if isinstance(item, ast.Name):
                    yield item.id, part


def scan(module, source, helper_source, audit):
    tree = ast.parse(source, filename=module)
    bounded = _bounded_withs(tree, module, ast.parse(helper_source, filename=WRITER_LOCK))
    receiver = _RECEIVER[module]
    native_lock = _expr("self._lock")
    holder_class = _unique_statement(tree.body, "StoreHolder", ast.ClassDef) if module == HOLDER else None
    sites = []
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def direct(node):
        return (isinstance(node, ast.Attribute) and node.attr == "_conn" and isinstance(node.ctx, ast.Load)
                and isinstance(node.value, ast.Name) and node.value.id == receiver)

    def ref(node, aliases):
        return direct(node) or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in aliases

    def aliases_for(body, inherited):
        pairs = [pair for node in _local_nodes(body) for pair in _assignment_pairs(node)]
        aliases = set(inherited)
        while True:
            updated = {name for name, value in pairs if any(ref(n, aliases) for n in _result_refs(value))}
            if updated <= aliases:
                return aliases
            aliases.update(updated)

    def record(node, scope, kind, known_owner):
        site = Site(node.lineno, ".".join(scope) or "<module>", kind, ast.unparse(node))
        statement = node
        while not isinstance(statement, ast.stmt) and statement in parents:
            statement = parents[statement]
        accepted = (site.scope, kind, ast.unparse(statement) if kind == "reference" else site.expression)
        sites.append((site, known_owner, accepted))

    def visit(node, scope=(), aliases=frozenset(), held=False, deferred=False, known_owner=False, consumed=False):
        if isinstance(node, _DEFS):
            name = "<lambda>" if isinstance(node, ast.Lambda) else node.name
            # Decorators, defaults, class bases and annotations evaluate outside the
            # deferred body; do not silently drop their connection expressions.
            body = [node.body] if isinstance(node, ast.Lambda) else node.body
            for child in ast.iter_child_nodes(node):
                if child not in body:
                    visit(child, scope, aliases, held, deferred, known_owner)
            is_method = (len(scope) == 1 and holder_class is not None and scope[0] == holder_class.name
                         and node in holder_class.body
                         and _unique_statement(holder_class.body, name, ast.FunctionDef) is node)
            local_aliases = aliases_for(body, aliases)
            for statement in body:
                visit(statement, scope + (name,), local_aliases, False,
                      deferred or len(scope) > 1 or isinstance(node, ast.Lambda), is_method)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for i, item in enumerate(node.items):
                visit(item.context_expr, scope, aliases, held, deferred, known_owner)
                if isinstance(node, ast.With) and (
                    node in bounded and i == len(node.items) - 1
                    or known_owner and _shape(item.context_expr) == native_lock
                ):
                    held = True
                if item.optional_vars is not None:
                    visit(item.optional_vars, scope, aliases, held, deferred, known_owner)
            for statement in node.body:
                visit(statement, scope, aliases, held, deferred, known_owner)
            return
        used = set()
        if isinstance(node, ast.Call):
            func = node.func
            args = [*node.args, *(kw.value for kw in node.keywords)]
            handoffs = {arg for arg in args if ref(arg, aliases)}
            target = func.value if isinstance(func, ast.Attribute) else func
            call = ref(target, aliases)
            if call or handoffs:
                used = handoffs | ({target} if call else set())
                if not held:
                    record(node, scope, "call" if call else "handoff", known_owner)
        if isinstance(node, ast.Compare) and all(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops):
            # Identity/None checks do not invoke SQLite (notably the setup cache's unlocked fast path).
            used.update({node.left, *node.comparators})
        if ref(node, aliases) and not consumed and not held and (audit == "uses" or deferred):
            record(node, scope, "reference", known_owner)
        for child in ast.iter_child_nodes(node):
            # A direct method call consumes the receiver, not an entire arbitrary subtree.
            if isinstance(node, ast.Call) and child is node.func and isinstance(child, ast.Attribute) and child.value in used:
                visit(child.value, scope, aliases, held, deferred, known_owner, True)
            else:
                visit(child, scope, aliases, held, deferred, known_owner, child in used)

    visit(tree, aliases=aliases_for(tree.body, ()))
    counts = Counter(key for _, _, key in sites)
    return sorted(site for site, known, key in sites if not (
        module == HOLDER and known and key in _KNOWN_HOLDER_SITES
        and counts[key] == _KNOWN_HOLDER_SITES[key]
    ))
