"""Join registered HTTP operations with a configured Unix socket and dispatcher."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass

from ..config import Config
from ..db import Database
from .evidence import Evidence
from .snapshot import python_tree
from .walker import read_source


@dataclass(slots=True)
class RPCGraph:
    factory_file: str
    factory_file_id: int
    factory_line: int
    client: int
    operations: dict[str, tuple[int, Evidence]]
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
            "INSERT INTO edges(src_id, dst_id, dst_name, type, line, evidence_file_id, "
            "evidence, resolved, confidence) "
            "VALUES (?, ?, ?, 'rpc_socket', ?, ?, ?, ?, 'heuristic')",
            (
                client["id"],
                socket_id,
                rpc.socket_path,
                client["line_start"],
                client["file_id"],
                "Client and Unix socket declared in the RPC configuration",
                int(socket_id is not None),
            ),
        )
        operations: dict[str, tuple[int, Evidence]] = {}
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
                operation: (
                    members[name],
                    Evidence(
                        dispatcher["file_id"],
                        line,
                        "Literal RPC dispatch branch",
                        condition,
                        "heuristic",
                    ),
                )
                for operation, (name, line, condition) in names.items()
                if name in members
            }
        return cls(
            factory["path"],
            factory["file_id"],
            factory["line_start"],
            client["id"],
            operations,
            rpc.skip_when_true,
        )

    def connect(self, db: Database, endpoint: int, operation: str, line: int) -> None:
        # The transport was declared in project settings and can be overridden
        # in application code. The receiver is inferred from a dispatch branch.
        Evidence(
            self.factory_file_id,
            line,
            "HTTP registration names this RPC operation",
            confidence="heuristic",
        ).edge(db, endpoint, self.client, "rpc_client", operation)
        if operation in self.operations:
            target, evidence = self.operations[operation]
            evidence.edge(db, endpoint, target, "rpc_handler", operation)


def _function(db: Database, qualified_name: str):
    rows = db.conn.execute(
        "SELECT n.id, n.parent_id, n.line_start, n.file_id, f.path FROM nodes n "
        "JOIN files f ON f.id=n.file_id WHERE n.qualified_name = ? "
        "AND n.type IN ('function','method')",
        (qualified_name,),
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


def _dispatch_names(
    config: Config, path: str, line: int, parameter: str
) -> dict[str, tuple[str, int, str]]:
    try:
        tree = python_tree(read_source(config.root / path), filename=path)
    except (OSError, SyntaxError, ValueError):
        return {}
    candidates: dict[str, set[tuple[str, int, str]]] = defaultdict(set)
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
                        candidates[operation].add(
                            (target.attr, statement.lineno, ast.unparse(test))
                        )
    return {
        operation: next(iter(names)) for operation, names in candidates.items() if len(names) == 1
    }
