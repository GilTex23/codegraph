"""Linking frontend calls to backend handlers across the HTTP boundary.

Static analysis cannot cross an HTTP request, yet "which endpoint does this
page hit" and "who on the frontend uses this route" are the two questions asked
most often on a split frontend/backend codebase.  This pass reconstructs that
link by matching URL paths.

Isolated on purpose: everything framework-specific lives here, the pass is
skipped entirely when ``[bridge] enabled = false``, and supporting another
backend framework means adding one more ``_scan_*`` function.

Two halves:

* backend -- FastAPI router decorators become ``endpoint`` nodes, with
  ``APIRouter(prefix=...)`` and ``include_router(..., prefix=...)`` folded into
  the final path, plus a ``handles`` edge endpoint -> handler function;
* frontend -- string/template literals that look like API paths inside
  ``frontend_api_dir`` become ``calls_api`` edges from the enclosing function.

Both sides are normalised to ``/tasks/:param`` before matching, so
``/tasks/{task_id}`` and ``/tasks/${id}`` line up.
"""

from __future__ import annotations

import ast
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..config import Config
from ..db import Database
from .http_flow import infer_wrappers
from .http_frontend import HTTP_METHODS, discover_wrappers
from .http_frontend import find_api_calls as _find_api_calls
from .resolver import python_module_keys
from .snapshot import python_tree
from .unix_rpc import RPCGraph
from .walker import read_source

_TEMPLATE_HOLE = re.compile(r"\$\{[^}]*\}")
_PATH_PARAM = re.compile(r"\{[^}]*\}")


@dataclass(slots=True)
class BridgeStats:
    endpoints: int = 0
    handled: int = 0
    api_calls: int = 0
    api_calls_matched: int = 0
    hooks: int = 0
    templates: int = 0
    templates_matched: int = 0


@dataclass(frozen=True, slots=True)
class _Route:
    method: str
    path: str  # as written on the decorator
    handler: str  # handler function name
    line: int
    file_path: str
    router_var: str
    handler_line: int | None
    rpc_operation: str | None = None


@dataclass(slots=True)
class _Router:
    file_path: str
    var: str
    prefix: str
    is_app: bool = False


@dataclass(slots=True)
class _Inclusion:
    parent: tuple[str, str]  # (file_path, var) of the including router/app
    child_hint: str  # module hint from `pkg.router`, '' when a bare name
    child_var: str
    prefix: str


@dataclass(slots=True)
class _Endpoint:
    node_id: int
    method: str
    normalized: str


def run_bridge(
    db: Database, config: Config, *, keep_backend=False, reuse_requests=False
) -> BridgeStats:
    """Build endpoint nodes and the edges around them.  Idempotent."""
    stats = BridgeStats()
    if not reuse_requests:
        db.set_meta("frontend_requests", "")
    if not config.bridge.enabled:
        return stats

    with db.transaction():
        if config.bridge.backend_framework == "wordpress":
            from .wordpress import run_wordpress

            wordpress = run_wordpress(db, config)
            stats.endpoints = wordpress.ajax_endpoints + wordpress.rest_endpoints
            stats.handled = wordpress.hooks_handled
            stats.hooks = wordpress.hooks
            stats.templates = wordpress.templates
            stats.templates_matched = wordpress.templates_matched
            return stats

        if keep_backend:
            endpoints = [
                _Endpoint(row[0], row[1].partition(" ")[0], _normalize_path(row[2]))
                for row in db.conn.execute(
                    "SELECT id,qualified_name,name FROM nodes WHERE type='endpoint'"
                )
            ]
            stats.endpoints = len(endpoints)
            stats.handled = db.conn.execute(
                "SELECT count(*) FROM edges WHERE type='handles' AND resolved=1"
            ).fetchone()[0]
        else:
            endpoints = _index_backend(db, config, stats)
        if endpoints or config.bridge.frontend_api_dir or config.bridge.frontend_wrappers:
            _index_frontend(db, config, endpoints, stats)

    return stats


# --------------------------------------------------------------------- backend


def _index_backend(db: Database, config: Config, stats: BridgeStats) -> list[_Endpoint]:
    python_files = {
        row["path"]: row["id"]
        for row in db.conn.execute("SELECT id, path FROM files WHERE language = 'python'")
    }

    routers: dict[tuple[str, str], _Router] = {}
    inclusions: list[_Inclusion] = []
    routes: list[_Route] = []
    rpc = RPCGraph.load(db, config)

    for rel_path in python_files:
        abs_path = config.root / rel_path
        try:
            source = read_source(abs_path)
            # Python normalizes identifier spelling. Check the same normalized
            # text before skipping the router search or the decorator pass.
            text = unicodedata.normalize("NFKC", source)
            routers_possible = any(
                key in text for key in ("APIRouter", "FastAPI", "include_router")
            )
            routes_possible = "@" in text or "add_api_route" in text
            if not routers_possible and not routes_possible:
                continue
            tree = python_tree(source, filename=rel_path)
        except (OSError, SyntaxError, ValueError):
            continue
        if routers_possible:
            _scan_routers(tree, rel_path, routers, inclusions)
        if routes_possible:
            _scan_route_block(tree.body, rel_path, routers, routes, {}, {}, rpc)

    prefixes = _resolve_prefixes(routers, inclusions, _import_aliases(db))

    endpoints: list[_Endpoint] = []
    for route in dict.fromkeys(routes):
        for prefix in prefixes.get((route.file_path, route.router_var), ("",)):
            full_path = _join_path(prefix, route.path)
            file_id = python_files[route.file_path]
            node_id = _insert_endpoint(db, file_id, route, full_path)
            stats.endpoints += 1
            if rpc is not None and route.rpc_operation:
                rpc.connect(db, node_id, route.rpc_operation, route.line)
            endpoints.append(
                _Endpoint(
                    node_id=node_id, method=route.method, normalized=_normalize_path(full_path)
                )
            )
            handler_id = (
                _handler_node_id(db, file_id, route.handler, route.handler_line)
                if route.handler_line is not None
                else None
            )
            db.conn.execute(
                "INSERT INTO edges(src_id, dst_id, dst_name, dst_full, type, line, resolved, "
                "confidence) VALUES (?, ?, ?, ?, 'handles', ?, ?, 'exact')",
                (
                    node_id,
                    handler_id,
                    route.handler,
                    f"{route.file_path}::{route.handler}",
                    route.line,
                    1 if handler_id else 0,
                ),
            )
            if handler_id:
                stats.handled += 1
    return endpoints


def _scan_routers(
    tree: ast.Module,
    rel_path: str,
    routers: dict[tuple[str, str], _Router],
    inclusions: list[_Inclusion],
) -> None:
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.Assign | ast.AnnAssign):
            _scan_router_assignment(stmt, rel_path, routers)
        elif isinstance(stmt, ast.Call):
            _scan_include_router(stmt, rel_path, inclusions)


_Function = ast.FunctionDef | ast.AsyncFunctionDef
_MAX_ROUTE_LOOP = 256


def _static_route_value(node: ast.AST | None, values: dict[str, object]) -> object:
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str | bool) else None
    if isinstance(node, ast.Name):
        return values.get(node.id)
    if isinstance(node, ast.Tuple | ast.List):
        return tuple(_static_route_value(item, values) for item in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _static_route_value(node.left, values)
        right = _static_route_value(node.right, values)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
    return None


def _route_argument(call: ast.Call, index: int, name: str) -> ast.expr | None:
    return next(
        (kw.value for kw in call.keywords if kw.arg == name),
        call.args[index] if len(call.args) > index else None,
    )


def _start_line(function: _Function) -> int:
    return min((d.lineno for d in function.decorator_list), default=function.lineno)


def _bind_route_value(target: ast.expr, value: object, values: dict[str, object]) -> None:
    if isinstance(target, ast.Name):
        values[target.id] = value
    elif isinstance(target, ast.Tuple | ast.List):
        items = value if isinstance(value, tuple) and len(value) == len(target.elts) else ()
        for index, child in enumerate(target.elts):
            _bind_route_value(child, items[index] if items else None, values)


def _scan_route_block(
    statements: list[ast.stmt],
    path: str,
    routers: dict[tuple[str, str], _Router],
    routes: list[_Route],
    values: dict[str, object],
    functions: dict[str, _Function],
    rpc: RPCGraph | None,
    loop_budget: int = _MAX_ROUTE_LOOP,
) -> None:
    values = values.copy()
    functions = functions.copy()
    for stmt in statements:
        if isinstance(stmt, _Function):
            _scan_route_decorators(stmt, path, routes, values)
            functions[stmt.name] = stmt
            scoped = values.copy()
            args = stmt.args
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
                if arg is not None:
                    scoped.pop(arg.arg, None)
            _scan_route_block(stmt.body, path, routers, routes, scoped, functions, rpc, loop_budget)
        elif isinstance(stmt, ast.Assign | ast.AnnAssign):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            value = _static_route_value(stmt.value, values)
            for target in targets:
                _bind_route_value(target, value, values)
                if isinstance(target, ast.Name):
                    functions.pop(target.id, None)
        elif isinstance(stmt, ast.For):
            items = _static_route_value(stmt.iter, values)
            if not isinstance(items, tuple) or len(items) > loop_budget:
                items = (None,)
            scoped = values.copy()
            for item in items:
                _bind_route_value(stmt.target, item, scoped)
                _scan_route_block(
                    stmt.body,
                    path,
                    routers,
                    routes,
                    scoped,
                    functions,
                    rpc,
                    loop_budget // max(1, len(items)),
                )
            _scan_route_block(
                stmt.orelse,
                path,
                routers,
                routes,
                scoped,
                functions,
                rpc,
                loop_budget,
            )
            _bind_route_value(stmt.target, None, values)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            _scan_route_registration(stmt.value, path, routers, routes, values, functions, rpc)
        else:
            for child in (stmt, *getattr(stmt, "handlers", ()), *getattr(stmt, "cases", ())):
                for field in ("body", "orelse", "finalbody"):
                    if body := getattr(child, field, None):
                        _scan_route_block(
                            body, path, routers, routes, values, functions, rpc, loop_budget
                        )


def _registered_handler(expr: ast.expr | None, functions: dict[str, _Function]) -> _Function | None:
    if isinstance(expr, ast.Name):
        return functions.get(expr.id)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        factory = functions.get(expr.func.id)
        if factory and isinstance(factory.body[-1], ast.Return):
            returned = factory.body[-1].value
            if isinstance(returned, ast.Name):
                return next(
                    (
                        stmt
                        for stmt in factory.body
                        if isinstance(stmt, _Function) and stmt.name == returned.id
                    ),
                    None,
                )
    return None


def _scan_route_registration(
    call: ast.Call,
    file_path: str,
    routers: dict[tuple[str, str], _Router],
    routes: list[_Route],
    values: dict[str, object],
    functions: dict[str, _Function],
    rpc: RPCGraph | None,
) -> None:
    if _short_name(call.func) != "add_api_route":
        return
    router = _receiver_name(call.func)
    if router is None or (file_path, router) not in routers:
        return
    path = _static_route_value(_route_argument(call, 0, "path"), values)
    method_arg = _route_argument(call, len(call.args), "methods")
    methods = _static_route_value(method_arg, values) if method_arg else ("GET",)
    if not isinstance(path, str) or not isinstance(methods, tuple):
        return
    expr = _route_argument(call, 1, "endpoint")
    target = _registered_handler(expr, functions)
    handler = target.name if target else (_short_name(expr) if expr else None) or "?"
    operation = _rpc_operation(expr, file_path, functions, values, rpc)
    for method in methods:
        if isinstance(method, str) and method.lower() in HTTP_METHODS:
            routes.append(
                _Route(
                    method.upper(),
                    path,
                    handler,
                    call.lineno,
                    file_path,
                    router,
                    _start_line(target) if target else None,
                    operation,
                )
            )


def _rpc_operation(
    expr: ast.expr | None,
    path: str,
    functions: dict[str, _Function],
    values: dict[str, object],
    rpc: RPCGraph | None,
) -> str | None:
    if (
        rpc is None
        or path != rpc.factory_file
        or not isinstance(expr, ast.Call)
        or not expr.args
        or not isinstance(expr.func, ast.Name)
    ):
        return None
    factory = functions.get(expr.func.id)
    if factory is None or _start_line(factory) != rpc.factory_line:
        return None
    if rpc.skip_when_true and any(
        kw.arg == rpc.skip_when_true and _static_route_value(kw.value, values) is not False
        for kw in expr.keywords
    ):
        return None
    operation = _static_route_value(expr.args[0], values)
    return operation if isinstance(operation, str) and operation else None


def _scan_router_assignment(
    stmt: ast.Assign | ast.AnnAssign,
    rel_path: str,
    routers: dict[tuple[str, str], _Router],
) -> None:
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    value = stmt.value
    if not isinstance(value, ast.Call):
        return
    factory = _short_name(value.func)
    if factory not in ("APIRouter", "FastAPI"):
        return
    prefix = _string_keyword(value, "prefix") or ""
    for target in targets:
        if isinstance(target, ast.Name):
            routers[(rel_path, target.id)] = _Router(
                file_path=rel_path,
                var=target.id,
                prefix=prefix,
                is_app=factory == "FastAPI",
            )


def _scan_include_router(call: ast.Call, rel_path: str, inclusions: list[_Inclusion]) -> None:
    if _short_name(call.func) != "include_router":
        return
    parent_var = _receiver_name(call.func)
    if parent_var is None or not call.args:
        return
    hint, child_var = _split_router_arg(call.args[0])
    if child_var is None:
        return
    prefix = _string_keyword(call, "prefix") or ""
    inclusions.append(
        _Inclusion(
            parent=(rel_path, parent_var),
            child_hint=hint,
            child_var=child_var,
            prefix=prefix,
        )
    )


def _scan_route_decorators(
    stmt: _Function, rel_path: str, routes: list[_Route], values: dict[str, object]
) -> None:
    for decorator in stmt.decorator_list:
        if not isinstance(decorator, ast.Call):
            continue
        func = decorator.func
        if not isinstance(func, ast.Attribute) or func.attr not in HTTP_METHODS:
            continue
        router_var = _receiver_name(func)
        if router_var is None:
            continue
        path = _static_route_value(_route_argument(decorator, 0, "path"), values)
        if not isinstance(path, str):
            continue
        routes.append(
            _Route(
                method=func.attr.upper(),
                path=path,
                handler=stmt.name,
                line=getattr(decorator, "lineno", stmt.lineno),
                file_path=rel_path,
                router_var=router_var,
                handler_line=_start_line(stmt),
            )
        )


def _resolve_prefixes(
    routers: dict[tuple[str, str], _Router],
    inclusions: list[_Inclusion],
    aliases: dict[str, dict[str, str]],
) -> dict[tuple[str, str], list[str]]:
    module_index: dict[str, list[str]] = {}
    for file_path, _ in routers:
        for name in python_module_keys(file_path):
            module_index.setdefault(name, []).append(file_path)
    parents = {}
    for inclusion in inclusions:
        child = _match_child_router(inclusion, routers, module_index, aliases)
        if child is not None:
            parents.setdefault(child, []).append((inclusion.parent, inclusion.prefix))

    def paths(key, visited):
        if key in visited:
            return
        suffix = routers[key].prefix.rstrip("/") if key in routers else ""
        if key not in parents:
            yield suffix
        for parent, mount in parents.get(key, ()):
            for prefix in paths(parent, visited | {key}):
                yield prefix + mount.rstrip("/") + suffix

    return {key: sorted(set(paths(key, set()))) for key in routers}


def _match_child_router(
    inclusion: _Inclusion,
    routers: dict[tuple[str, str], _Router],
    module_index: dict[str, list[str]],
    aliases: dict[str, dict[str, str]],
) -> tuple[str, str] | None:
    """Find the router that ``include_router(<hint>.<var>, ...)`` refers to."""
    if not inclusion.child_hint:
        same_file = (inclusion.parent[0], inclusion.child_var)
        if same_file in routers:
            return same_file
        candidates = [key for key in routers if key[1] == inclusion.child_var]
        return candidates[0] if len(candidates) == 1 else None

    # `from app.api import settings as settings_router` -- the hint is a local
    # alias, so consult the importing file's bindings before guessing by name.
    hints = [inclusion.child_hint]
    aliased = aliases.get(inclusion.parent[0], {}).get(inclusion.child_hint)
    if aliased:
        hints.insert(0, aliased)
    hints.append(inclusion.child_hint.rsplit(".", 1)[-1])

    for hint in hints:
        for file_path in module_index.get(hint, []):
            key = (file_path, inclusion.child_var)
            if key in routers:
                return key
    return None


def _import_aliases(db: Database) -> dict[str, dict[str, str]]:
    """Per file, the local name each imported module is bound to.

    ``from app.api import settings as settings_router`` yields
    ``{'settings_router': 'app.api.settings'}``, which is what turns an aliased
    ``include_router(settings_router.router, ...)`` into a real match.
    """
    aliases: dict[str, dict[str, str]] = {}
    rows = db.conn.execute(
        "SELECT f.path, i.module, i.symbol, i.alias FROM imports i "
        "JOIN files f ON f.id = i.file_id WHERE f.language = 'python'"
    ).fetchall()
    for row in rows:
        local = row["alias"] or row["symbol"]
        if not local:
            continue
        module = f"{row['module']}.{row['symbol']}" if row["symbol"] else row["module"]
        aliases.setdefault(row["path"], {})[local] = module.lstrip(".")
    return aliases


def _insert_endpoint(db: Database, file_id: int, route: _Route, full_path: str) -> int:
    cursor = db.conn.execute(
        "INSERT INTO nodes(file_id, type, name, qualified_name, parent_id, line_start, "
        "line_end, signature, docstring, is_exported, is_async) "
        "VALUES (?, 'endpoint', ?, ?, NULL, ?, ?, ?, NULL, 1, 0)",
        (
            file_id,
            full_path or "/",
            f"{route.method} {full_path or '/'}",
            route.line,
            route.line,
            f"{route.method} {full_path or '/'} -> {route.handler}()",
        ),
    )
    return int(cursor.lastrowid)


def _handler_node_id(db: Database, file_id: int, name: str, line: int) -> int | None:
    row = db.conn.execute(
        "SELECT id FROM nodes WHERE file_id = ? AND name = ? AND type IN ('function','method') "
        "AND line_start = ? LIMIT 1",
        (file_id, name, line),
    ).fetchone()
    return int(row["id"]) if row else None


# -------------------------------------------------------------------- frontend


def _index_frontend(
    db: Database, config: Config, endpoints: list[_Endpoint], stats: BridgeStats
) -> None:
    # Cache source observations, never matched endpoints. A Python-only
    # edit may change the verb, the path, or which handler receives it.
    cached = db.get_meta("frontend_requests")
    if cached:
        requests = json.loads(cached)
    else:
        requests = list(_frontend_requests(db, config))
        db.set_meta("frontend_requests", json.dumps(requests))
    for file_id, method, raw_path, line, inferred in requests:
        stats.api_calls += 1
        src_id = _enclosing_node_id(db, file_id, line)
        if src_id is None:
            continue
        match, confidence = _match_endpoint(endpoints, method, raw_path)
        if inferred:
            confidence = "heuristic"
        db.conn.execute(
            "INSERT INTO edges(src_id, dst_id, dst_name, dst_full, type, line, resolved, "
            "confidence) VALUES (?, ?, ?, ?, 'calls_api', ?, ?, ?)",
            (
                src_id,
                match,
                f"{method} {raw_path}" if method else raw_path,
                raw_path,
                line,
                1 if match else 0,
                confidence,
            ),
        )
        if match:
            stats.api_calls_matched += 1


def _frontend_requests(db: Database, config: Config):
    api_dir = PurePosixPath((config.bridge.frontend_api_dir or "").replace("\\", "/")).as_posix()
    if api_dir == ".":
        api_dir = ""
    wrapper_dir = api_dir
    if PurePosixPath(api_dir).suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        wrapper_dir = api_dir.rpartition("/")[0]
    rows = db.conn.execute(
        "SELECT id, path, language FROM files "
        "WHERE language IN ('typescript','tsx','javascript','jsx')"
    ).fetchall()

    # Bind automatic wrappers to resolved calls, including renamed imports.
    # An unrelated function of the same name must not acquire HTTP edges.
    declarations = {}
    for row in rows:
        path = row["path"]
        if api_dir and path != api_dir and not path.startswith(api_dir + "/"):
            continue
        source = read_source(config.root / path)
        if "fetch" in source:
            for name, binding in discover_wrappers(source, row["language"], file_path=path).items():
                declarations[(row["id"], name)] = binding
    inferred = infer_wrappers(db, config, rows, declarations)

    for row in rows:
        rel_path: str = row["path"]
        direct = bool(config.bridge.frontend_api_dir) and (
            not api_dir or rel_path == api_dir or rel_path.startswith(api_dir + "/")
        )
        wrappers = config.bridge.frontend_wrappers
        if wrapper_dir and not rel_path.startswith(wrapper_dir + "/"):
            wrappers = {}
        auto = inferred.get(row["id"], {})
        if not direct and not wrappers and not auto:
            continue
        abs_path = config.root / rel_path
        try:
            source = read_source(abs_path)
        except OSError:
            continue
        inferred_calls = set()
        for method, raw_path, line in _find_api_calls(
            source,
            row["language"],
            wrappers,
            config.bridge.frontend_base_path,
            direct=direct,
            file_path=rel_path,
            inferred=auto,
            inferred_calls=inferred_calls,
        ):
            yield row["id"], method, raw_path, line, (method, raw_path, line) in inferred_calls


def _enclosing_node_id(db: Database, file_id: int, line: int) -> int | None:
    """The innermost function/method/component whose line range covers ``line``."""
    row = db.conn.execute(
        "SELECT id FROM nodes WHERE file_id = ? AND line_start <= ? AND line_end >= ? "
        "AND type IN ('function','method','component','class') "
        "ORDER BY (line_end - line_start) ASC LIMIT 1",
        (file_id, line, line),
    ).fetchone()
    if row:
        return int(row["id"])
    module = db.conn.execute(
        "SELECT id FROM nodes WHERE file_id = ? AND type = 'module' LIMIT 1", (file_id,)
    ).fetchone()
    return int(module["id"]) if module else None


def _match_endpoint(
    endpoints: list[_Endpoint], method: str | None, raw_path: str
) -> tuple[int | None, str]:
    normalized = _normalize_path(raw_path)
    exact = [
        endpoint
        for endpoint in endpoints
        if endpoint.normalized == normalized and (not method or endpoint.method == method)
    ]
    if len(exact) == 1:
        return exact[0].node_id, "exact"
    if len(exact) > 1:
        return None, "heuristic"

    # The frontend client usually carries a baseURL the backend path does not
    # know about (`/api`), so fall back to matching on whole trailing segments.
    # `/users` has to reach `/api/users` without being confused by
    # `/api/design-requests/users`, so candidates are ranked by how many leading
    # segments had to be skipped -- fewest wins, ties stay unresolved.
    scored: list[tuple[int, _Endpoint]] = []
    for endpoint in endpoints:
        if method and endpoint.method != method:
            continue
        skipped = _segments_skipped(endpoint.normalized, normalized)
        if skipped is not None:
            scored.append((skipped, endpoint))
    if not scored:
        return None, "heuristic"
    best = min(score for score, _ in scored)
    winners = [endpoint for score, endpoint in scored if score == best]
    if len(winners) == 1:
        return winners[0].node_id, "heuristic"
    return None, "heuristic"


def _segments_skipped(endpoint_path: str, called_path: str) -> int | None:
    """How many leading segments separate the two paths, or ``None`` if unrelated.

    Only whole-segment suffixes count, so ``/users`` matches ``/api/users`` but
    not ``/api/superusers``.
    """
    long, short = endpoint_path, called_path
    if len(short) > len(long):
        long, short = short, long
    if long == short:
        return 0
    if not long.endswith(short):
        return None
    head = long[: -len(short)]
    if short.startswith("/") and not head.endswith("/"):
        return head.count("/")
    return None


# --------------------------------------------------------------------- shared


def _normalize_path(path: str) -> str:
    """``/tasks/{task_id}`` and ``/tasks/${id}`` both become ``/tasks/:param``."""
    path = path.split("?", 1)[0].split("#", 1)[0]
    path = _TEMPLATE_HOLE.sub(":param", path)
    path = _PATH_PARAM.sub(":param", path)
    path = re.sub(r"/:[^/]+", "/:param", path)
    path = re.sub(r"/+", "/", path)
    if len(path) > 1:
        path = path.rstrip("/")
    return path or "/"


def _join_path(prefix: str, path: str) -> str:
    prefix = prefix.rstrip("/")
    if not path or path == "/":
        return prefix or "/"
    if not path.startswith("/"):
        path = "/" + path
    return f"{prefix}{path}"


def _string_keyword(call: ast.Call, name: str) -> str | None:
    for keyword in call.keywords:
        value = keyword.value
        if keyword.arg == name and isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
    return None


def _short_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _receiver_name(expr: ast.expr) -> str | None:
    """``router`` from ``router.get`` / ``app.include_router``."""
    if isinstance(expr, ast.Attribute):
        value = expr.value
        if isinstance(value, ast.Name):
            return value.id
        if isinstance(value, ast.Attribute):
            return value.attr
    return None


def _split_router_arg(expr: ast.expr) -> tuple[str, str | None]:
    """``tasks.router`` -> ('tasks', 'router'); ``router`` -> ('', 'router')."""
    if isinstance(expr, ast.Name):
        return "", expr.id
    if isinstance(expr, ast.Attribute):
        parts: list[str] = []
        current: ast.expr = expr
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
        parts.reverse()
        return ".".join(parts[:-1]), parts[-1]
    return "", None
