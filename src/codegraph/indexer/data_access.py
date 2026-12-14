"""Statically identified Python access to SQLite, files, and configuration."""

from __future__ import annotations

import ast
import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..db import Database
from .evidence import Evidence, Function, PythonEvidence, call_name, guarded

_SQL_TOKEN = re.compile(
    r"""--[^\n]*|/\*[\s\S]*?\*/|'(?:''|[^'])*'|"(?:""|[^"])*"|"""
    r"""`[^`]*`|\[[^\]]+\]|[\w]+|[.;(),]"""
)
_IDENTIFIER = re.compile(r"[A-Za-z_][\w$]*\Z")
_CONFIG_FILES = {".cfg", ".conf", ".ini", ".toml", ".yaml", ".yml", ".env"}
_PLAN_DEPTH = 2
_ENVIRON = ("os.environ", "environ")


@dataclass(frozen=True, slots=True)
class _Parameter:
    name: str


_Path = tuple[str | _Parameter, ...]


@dataclass(frozen=True, slots=True)
class _Access:
    owner: int
    object_type: str
    action: str
    resource: _Path
    evidence: Evidence


def _interactions(sql: str) -> set[tuple[str, str]]:
    tokens = [token for token in _SQL_TOKEN.findall(sql) if not token.startswith(("--", "/*"))]
    upper = [token.upper() for token in tokens]
    if not upper or upper[0] not in {"CREATE", "INSERT", "REPLACE", "UPDATE", "DELETE", "SELECT"}:
        return set()
    result = set()
    deleting = False
    for i, token in enumerate(upper):
        if token == "DELETE":
            deleting = True
        if token == ";":
            deleting = False
        next_index = i + 1
        if token == "TABLE" and i and upper[i - 1] in {"CREATE", "TEMP", "TEMPORARY"}:
            action = "defines"
            if upper[next_index : next_index + 3] == ["IF", "NOT", "EXISTS"]:
                next_index += 3
        elif token in {"FROM", "JOIN"}:
            action = "writes" if token == "FROM" and deleting else "reads"
            deleting = False
        elif token in {"UPDATE", "INTO"}:
            action = "writes"
            if token == "UPDATE" and upper[next_index : next_index + 1] == ["OR"]:
                next_index += 2
        else:
            continue
        if next_index >= len(tokens):
            continue
        if tokens[next_index + 1 : next_index + 2] == ["."]:
            next_index += 2
        if next_index < len(tokens):
            name = tokens[next_index].strip('"`[]')
            if _IDENTIFIER.fullmatch(name) and name.upper() not in {"SET", "SELECT", "ONLY"}:
                result.add((action, name.lower()))
    return result


def _assignments(body: list[ast.stmt]) -> dict[str, ast.expr]:
    candidates: dict[str, list[ast.expr]] = defaultdict(list)
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    candidates[target.id].append(stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            candidates[stmt.target.id].append(stmt.value)
    return {
        name: expressions[0] for name, expressions in candidates.items() if len(expressions) == 1
    }


class _Paths:
    def __init__(self, python: PythonEvidence) -> None:
        self.globals = {file: _assignments(tree.body) for file, tree in python.trees.items()}
        self.modules: dict[int, dict[str, str]] = {}
        for file, tree in python.trees.items():
            path = python.files[file]["path"]
            parts = path.split("/")[:-1]
            imports: dict[str, str] = {}
            for stmt in tree.body:
                if isinstance(stmt, ast.Import):
                    imports.update((item.asname or item.name, item.name) for item in stmt.names)
                elif isinstance(stmt, ast.ImportFrom):
                    package = parts[: len(parts) - stmt.level + 1] if stmt.level else []
                    if stmt.module:
                        package = [*package, stmt.module]
                    imports.update(
                        (item.asname or item.name, ".".join([*package, item.name]))
                        for item in stmt.names
                    )
            self.modules[file] = imports
        self.python = python

    def value(
        self,
        node: ast.expr | None,
        file: int,
        local: dict[str, ast.expr],
        params: set[str],
        depth: int = 0,
    ) -> _Path | None:
        if depth > 10:
            return None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return (node.value,) if node.value and "\0" not in node.value else None
        if isinstance(node, ast.Name):
            if node.id in local:
                return self.value(local[node.id], file, local, params, depth + 1)
            if node.id in params:
                return (_Parameter(node.id),)
            return self.value(self.globals[file].get(node.id), file, {}, set(), depth + 1)
        if isinstance(node, ast.Attribute):
            module = self.modules[file].get(_dotted(node.value))
            files = self.python.modules.get(module, ()) if module else ()
            if len(files) == 1:
                return self.value(
                    self.globals[files[0]].get(node.attr), files[0], {}, set(), depth + 1
                )
        if (
            isinstance(node, ast.Call)
            and node.args
            and _dotted(node.func) in {"Path", "pathlib.Path"}
        ):
            return self.value(node.args[0], file, local, params, depth + 1)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left = self.value(node.left, file, local, params, depth + 1)
            right = self.value(node.right, file, local, params, depth + 1)
            return (*left, *right) if left and right else None
        return None

    def path_type(self, node: ast.expr, local: dict[str, ast.expr], file: int) -> bool:
        if isinstance(node, ast.Name):
            node = local.get(node.id, self.globals[file].get(node.id, node))
        return isinstance(node, ast.Call) and _dotted(node.func) in {"Path", "pathlib.Path"}

    def target(self, owner: int, call: ast.Call, file: int) -> int | None:
        if isinstance(call.func, ast.Attribute):
            module = self.modules[file].get(_dotted(call.func.value))
            files = self.python.modules.get(module, ()) if module else ()
            if len(files) == 1:
                path = self.python.files[files[0]]["path"]
                symbol = self.python.unique(f"{path}::{call.func.attr}")
                if symbol is not None:
                    return symbol
        return self.python.resolve(owner, call)[0]


def _params(fn: Function) -> list[str]:
    return [arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)]


def _dotted(expr: ast.expr) -> str:
    """Only plain identifiers can match a known import or built-in path."""
    if isinstance(expr, ast.Name):
        return expr.id
    parts = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if not isinstance(expr, ast.Name):
        return ""
    return ".".join((expr.id, *reversed(parts)))


def _file_expr(
    call: ast.Call, paths: _Paths, file: int, local: dict[str, ast.expr]
) -> tuple[str, ast.expr] | None:
    name = _dotted(call.func)
    if name in {"open", "io.open", "os.open"} and call.args:
        if name == "os.open":
            flags = ast.unparse(call.args[1]) if len(call.args) > 1 else ""
            if "O_RDONLY" in flags:
                return "reads", call.args[0]
            if any(flag in flags for flag in ("O_WRONLY", "O_RDWR")):
                return "writes", call.args[0]
            return None
        mode = _open_mode(call)
        return (mode, call.args[0]) if mode else None
    if name in {"os.replace", "os.rename"} and len(call.args) >= 2:
        return "writes", call.args[1]
    if isinstance(call.func, ast.Attribute):
        receiver = call.func.value
        if call.func.attr in {"read_text", "read_bytes", "write_text", "write_bytes"}:
            return ("reads" if call.func.attr.startswith("read_") else "writes"), receiver
        if (
            call.func.attr in {"replace", "rename"}
            and call.args
            and paths.path_type(receiver, local, file)
        ):
            return "writes", call.args[0]
        if call.func.attr == "open" and paths.path_type(receiver, local, file):
            mode = _open_mode(call, argument=0)
            return (mode, receiver) if mode else None
    return None


def _open_mode(call: ast.Call, argument: int = 1) -> str | None:
    mode = next(
        (kw.value for kw in call.keywords if kw.arg == "mode"),
        call.args[argument] if len(call.args) > argument else ast.Constant("r"),
    )
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return "writes" if any(flag in mode.value for flag in "+wax") else "reads"
    return None


def _arg_bindings(call: ast.Call, target: Function, is_method: bool) -> dict[str, ast.expr]:
    positional = [arg.arg for arg in (*target.args.posonlyargs, *target.args.args)]
    if is_method and isinstance(call.func, ast.Attribute):
        positional = positional[1:]
    result = {}
    for name, arg in zip(positional, call.args):
        if isinstance(arg, ast.Starred):
            break
        result[name] = arg
    result.update((kw.arg, kw.value) for kw in call.keywords if kw.arg)
    return result


def index_data(db: Database, python: PythonEvidence) -> None:
    paths = _Paths(python)
    access: dict[int, set[_Access]] = defaultdict(set)
    pending: list[tuple[int, int, ast.Call, str | None]] = []
    bodies = {owner: fn.body for owner, fn in python.functions.items()}
    bodies.update(
        (row["id"], python.trees[row["file_id"]].body)
        for row in python.symbols.values()
        if row["type"] == "module" and row["file_id"] in python.trees
    )
    scopes = {
        owner: (
            _assignments(body),
            set(_params(python.functions[owner])) if owner in python.functions else set(),
        )
        for owner, body in bodies.items()
    }
    for owner, body in bodies.items():
        file = python.symbols[owner]["file_id"]
        local, params = scopes[owner]
        is_sqlite = "sqlite3" in paths.modules[file].values()
        facts = python.facts(owner) if owner in python.functions else guarded(body)
        for node, condition in facts:
            if isinstance(node, ast.Subscript) and _dotted(node.value) in _ENVIRON:
                action = "writes" if isinstance(node.ctx, ast.Store) else "reads"
                if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                    access[owner].add(
                        _Access(
                            owner,
                            "config_key",
                            action,
                            (node.slice.value,),
                            Evidence(file, node.lineno, "Literal environment key", condition),
                        )
                    )
            if not isinstance(node, ast.Call):
                continue
            _direct_access(paths, owner, file, local, params, node, condition, is_sqlite, access)
            target = paths.target(owner, node, file)
            if target in python.functions and target != owner:
                pending.append((owner, target, node, condition))

    # Resolve parameterized wrappers such as load(name) and store(name, value).
    for _ in range(_PLAN_DEPTH):
        derived: dict[int, set[_Access]] = defaultdict(set)
        for owner, target, call, condition in pending:
            if target not in access:
                continue
            local, params = scopes[owner]
            file = python.symbols[owner]["file_id"]
            target_node = python.symbols[target]
            args = _arg_bindings(call, python.functions[target], target_node["type"] == "method")
            for item in access.get(target, ()):
                if item.object_type != "state_file" or not any(
                    isinstance(part, _Parameter) for part in item.resource
                ):
                    continue
                result = []
                for part in item.resource:
                    value = (
                        paths.value(args.get(part.name), file, local, params)
                        if isinstance(part, _Parameter)
                        else (part,)
                    )
                    if not value:
                        break
                    result.extend(value)
                else:
                    derived[owner].add(
                        _Access(
                            owner,
                            item.object_type,
                            item.action,
                            tuple(result),
                            Evidence(
                                file,
                                call.lineno,
                                f"Path argument passed to {ast.unparse(call.func)}",
                                condition,
                                "heuristic",
                            ),
                        )
                    )
        for owner, items in derived.items():
            access[owner].update(items)
    _write_resources(db, access)


def _direct_access(
    paths: _Paths,
    owner: int,
    file: int,
    local: dict[str, ast.expr],
    params: set[str],
    node: ast.Call,
    condition: str | None,
    is_sqlite: bool,
    access: dict[int, set[_Access]],
) -> None:
    if (
        is_sqlite
        and call_name(node) in {"execute", "executemany", "executescript"}
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        for action, table in _interactions(node.args[0].value):
            access[owner].add(
                _Access(
                    owner,
                    "sqlite_table",
                    action,
                    (table,),
                    Evidence(file, node.lineno, f"Literal SQLite statement on {table}", condition),
                )
            )
    if (
        call_name(node) in ("getenv", "get")
        and _dotted(node.func) in {"os.getenv", "getenv", "os.environ.get", "environ.get"}
        and node.args
    ):
        key = node.args[0]
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            access[owner].add(
                _Access(
                    owner,
                    "config_key",
                    "reads",
                    (key.value,),
                    Evidence(file, node.lineno, "Literal environment key", condition),
                )
            )
    if file_access := _file_expr(node, paths, file, local):
        action, file_expr = file_access
        if resource := paths.value(file_expr, file, local, params):
            access[owner].add(
                _Access(
                    owner,
                    "state_file",
                    action,
                    resource,
                    Evidence(
                        file, node.lineno, f"File access via {ast.unparse(node.func)}", condition
                    ),
                )
            )


def _write_resources(db: Database, access: dict[int, set[_Access]]) -> None:
    tables: dict[str, set[int]] = defaultdict(set)
    resources: dict[tuple[str, str, int | None], int] = {}
    items = sorted(
        (
            item
            for entries in access.values()
            for item in entries
            if all(isinstance(part, str) for part in item.resource)
        ),
        key=lambda item: (
            item.action != "defines",
            item.evidence.file_id,
            item.evidence.line,
            item.action,
            item.object_type,
            item.resource,
            item.owner,
            item.evidence.condition or "",
            item.evidence.reason,
        ),
    )
    for item in items:
        if item.object_type == "sqlite_table" and item.action == "defines":
            tables[item.resource[0]].add(item.evidence.file_id)
    for item in items:
        evidence = item.evidence
        kind = item.object_type
        name = (
            posixpath.normpath(posixpath.join(*item.resource))
            if kind == "state_file"
            else item.resource[0]
        )
        location = evidence.file_id
        if kind == "sqlite_table":
            declared = tables[name]
            if location not in declared and len(declared) == 1:
                location = next(iter(declared))
                evidence = Evidence(
                    evidence.file_id,
                    evidence.line,
                    evidence.reason + " (unique indexed schema)",
                    evidence.condition,
                    "heuristic",
                )
        if kind == "state_file" and PurePosixPath(name).suffix in _CONFIG_FILES:
            kind = "config_file"
        scope = None if kind == "config_key" or name.startswith("/") else location
        key = kind, name, scope
        target = resources.get(key)
        if target is None:
            owner_path = db.conn.execute(
                "SELECT path FROM files WHERE id=?", (location,)
            ).fetchone()[0]
            qualified = f"{kind}::{name}" if scope is None else f"{owner_path}::{kind}.{name}"
            cursor = db.conn.execute(
                "INSERT INTO nodes(file_id,type,name,qualified_name,line_start,line_end) "
                "VALUES (?,?,?,?,?,?)",
                (location, kind, name, qualified, evidence.line, evidence.line),
            )
            target = resources[key] = int(cursor.lastrowid)
        evidence.edge(db, item.owner, target, item.action, name)
