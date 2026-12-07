"""Join registered HTTP operations with a configured Unix socket and dispatcher."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass

from ..config import Config
from ..db import Database
from .walker import read_source


@dataclass(slots=True)
class RPCGraph:
    factory_file: str
    factory_line: int
    client: int
    operations: dict[str, int]
    skip_when_true: str

    @classmethod
    def load(cls, db: Database, config: Config) -> RPCGraph | None:
        rpc = config.bridge.unix_rpc
        if rpc is None:
            return None
        factory = _function(db, rpc.handler_factory)
        client = _function(db, rpc.client)
        dispatcher = _function(db, rpc.dispatcher)
        if factory is None or client is None or dispatcher is None:
            return None

        sockets = db.conn.execute(
            "SELECT DISTINCT parent_id FROM nodes WHERE type='directive' AND name='ListenStream' "
            "AND signature = ?",
            (f"ListenStream={rpc.socket_path}",),
        ).fetchall()
        socket_id = sockets[0]["parent_id"] if len(sockets) == 1 else None
        db.conn.execute(
            "INSERT INTO edges(src_id, dst_id, dst_name, type, line, resolved, confidence) "
            "VALUES (?, ?, ?, 'rpc_socket', ?, ?, 'heuristic')",
            (
                client["id"],
                socket_id,
                rpc.socket_path,
                client["line_start"],
                int(socket_id is not None),
            ),
        )
        operations: dict[str, int] = {}
        if dispatcher["parent_id"] is not None:
            names = _dispatch_names(
                config, dispatcher["path"], dispatcher["line_start"], rpc.operation_parameter
            )
            members = {
                row["name"]: row["id"]
                for row in db.conn.execute(
                    "SELECT name, id FROM nodes WHERE type='method' AND parent_id = ?",
                    (dispatcher["parent_id"],),
                )
            }
            operations = {
                operation: members[name] for operation, name in names.items() if name in members
            }
        return cls(
            factory["path"],
            factory["line_start"],
            client["id"],
            operations,
            rpc.skip_when_true,
        )

    def connect(self, db: Database, endpoint: int, operation: str, line: int) -> None:
        # The transport was declared in project settings and can be overridden
        # in application code. The receiver is inferred from a dispatch branch.
        edges = [("rpc_client", self.client)]
        if operation in self.operations:
            edges.append(("rpc_handler", self.operations[operation]))
        db.conn.executemany(
            "INSERT INTO edges(src_id, dst_id, dst_name, type, line, resolved, confidence) "
            "VALUES (?, ?, ?, ?, ?, 1, 'heuristic')",
            [(endpoint, target, operation, kind, line) for kind, target in edges],
        )


def _function(db: Database, qualified_name: str):
    rows = db.conn.execute(
        "SELECT n.id, n.parent_id, n.line_start, f.path FROM nodes n "
        "JOIN files f ON f.id=n.file_id WHERE n.qualified_name = ? "
        "AND n.type IN ('function','method')",
        (qualified_name,),
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


def _dispatch_names(config: Config, path: str, line: int, parameter: str) -> dict[str, str]:
    try:
        tree = ast.parse(read_source(config.root / path), filename=path)
    except (OSError, SyntaxError, ValueError):
        return {}
    candidates: dict[str, set[str]] = defaultdict(set)
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if min((deco.lineno for deco in fn.decorator_list), default=fn.lineno) != line:
            continue
        for branch in fn.body:
            if not isinstance(branch, ast.If):
                continue
            test = branch.test
            if not (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and isinstance(test.left, ast.Name)
                and test.left.id == parameter
                and isinstance(test.comparators[0], ast.Constant)
                and isinstance(test.comparators[0].value, str)
            ):
                continue
            operation = test.comparators[0].value
            for statement in branch.body:
                if isinstance(statement, ast.Return) and isinstance(statement.value, ast.Call):
                    target = statement.value.func
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                    ):
                        candidates[operation].add(target.attr)
    return {
        operation: next(iter(names)) for operation, names in candidates.items() if len(names) == 1
    }
