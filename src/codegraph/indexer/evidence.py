"""Source coordinates and bounded Python analysis shared by graph enrichments."""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass
from sqlite3 import Row

from ..config import Config
from ..db import Database
from .resolver import python_module_keys
from .snapshot import python_tree
from .walker import hash_text, read_source

Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class Evidence:
    file_id: int
    line: int
    reason: str
    condition: str | None = None
    confidence: str = "exact"

    def edge(self, db: Database, source: int, target: int, kind: str, name: str) -> None:
        db.conn.execute(
            "INSERT INTO edges(src_id,dst_id,dst_name,type,line,evidence_file_id,evidence,"
            "condition,resolved,confidence) VALUES (?,?,?,?,?,?,?,?,1,?)",
            (
                source,
                target,
                name,
                kind,
                self.line,
                self.file_id,
                self.reason,
                self.condition,
                self.confidence,
            ),
        )


def start_line(function: Function) -> int:
    return min((deco.lineno for deco in function.decorator_list), default=function.lineno)


def _functions(tree: ast.Module) -> Iterator[Function]:
    """Functions occur only in statement lists, including handlers and match cases."""
    pending = deque(tree.body)
    while pending:
        stmt = pending.popleft()
        if isinstance(stmt, Function):
            yield stmt
        for field in ("body", "orelse", "finalbody", "handlers", "cases"):
            children = getattr(stmt, field, None)
            if isinstance(children, list):
                pending.extend(children)


_FACTS = (ast.Call, ast.Subscript, ast.Attribute, ast.Assign, ast.AnnAssign, ast.If)
_SKIP = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.Name,
    ast.Constant,
    ast.expr_context,
    ast.operator,
    ast.unaryop,
    ast.boolop,
    ast.cmpop,
)


def guarded(body: list[ast.stmt]) -> Iterator[tuple[ast.AST, str | None]]:
    """Collect only nodes consumed by data, ORM, test and RPC analyses."""
    pending: list[tuple[ast.AST, tuple[str, ...]]] = [(stmt, ()) for stmt in reversed(body)]
    while pending:
        node, conditions = pending.pop()
        if isinstance(node, _SKIP):
            continue
        if isinstance(node, _FACTS):
            if len(conditions) > 1:
                condition = " and ".join(f"({condition})" for condition in conditions)
            else:
                condition = conditions[0] if conditions else None
            yield node, condition
        if isinstance(node, ast.If):
            test = ast.unparse(node.test)
            yes = (*conditions, test)
            no = (*conditions, f"not ({test})")
            pending.extend((stmt, no) for stmt in reversed(node.orelse))
            pending.extend((stmt, yes) for stmt in reversed(node.body))
            pending.append((node.test, conditions))
        elif isinstance(node, ast.ExceptHandler) and node.type is not None:
            branch = (*conditions, f"except {ast.unparse(node.type)}")
            pending.extend((stmt, branch) for stmt in reversed(node.body))
        else:
            pending.extend(
                (child, conditions) for child in reversed(list(ast.iter_child_nodes(node)))
            )


def call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    return call.func.attr if isinstance(call.func, ast.Attribute) else ""


class PythonEvidence:
    """Indexed modules and their parsed bodies from the same source snapshot."""

    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.trees: dict[int, ast.Module] = {}
        self.modules: dict[str, list[int]] = defaultdict(list)
        self.files: dict[int, Row] = {}
        self.functions: dict[int, Function] = {}
        self._facts: dict[int, list[tuple[ast.AST, str | None]]] = {}
        self.symbols: dict[int, Row] = {}
        self.qualified: dict[str, list[int]] = defaultdict(list)
        self.calls: dict[tuple[int, int, str], list[Row]] = defaultdict(list)
        for file in db.conn.execute(
            "SELECT id,path,content_hash FROM files WHERE language='python' ORDER BY path"
        ):
            try:
                source = read_source(config.root / file["path"])
                if hash_text(source) != file["content_hash"]:
                    continue
                tree = python_tree(source, filename=file["path"])
            except (OSError, SyntaxError, ValueError):
                continue
            file_id = file["id"]
            self.files[file_id] = file
            self.trees[file_id] = tree
            for name in python_module_keys(file["path"]):
                self.modules[name].append(file_id)

        by_line = {
            (file_id, start_line(node), node.name): node
            for file_id, tree in self.trees.items()
            for node in _functions(tree)
        }
        for row in db.conn.execute(
            "SELECT id,file_id,type,name,qualified_name,parent_id,line_start "
            "FROM nodes WHERE type IN ('function','method','module','class')"
        ):
            self.symbols[row["id"]] = row
            self.qualified[row["qualified_name"]].append(row["id"])
            key = row["file_id"], row["line_start"], row["name"]
            if row["type"] in ("function", "method") and key in by_line:
                self.functions[row["id"]] = by_line[key]

        for row in db.conn.execute(
            "SELECT src_id,dst_id,dst_name,line,confidence FROM edges "
            "WHERE type='calls' AND resolved=1 AND line IS NOT NULL"
        ):
            self.calls[(row["src_id"], row["line"], row["dst_name"])].append(row)

    def facts(self, owner: int) -> list[tuple[ast.AST, str | None]]:
        """Walk each function once, retaining source order and branch conditions."""
        if owner not in self._facts:
            self._facts[owner] = list(guarded(self.functions[owner].body))
        return self._facts[owner]

    def unique(self, name: str) -> int | None:
        ids = self.qualified.get(name, ())
        return ids[0] if len(ids) == 1 else None

    def resolve(self, source: int, call: ast.Call) -> tuple[int | None, str]:
        targets = {
            row["dst_id"]: row["confidence"]
            for row in self.calls.get((source, call.lineno, call_name(call)), ())
        }
        return next(iter(targets.items())) if len(targets) == 1 else (None, "heuristic")
