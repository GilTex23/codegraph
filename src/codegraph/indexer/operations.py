"""Reconstruct queued RPC operations with source evidence for each stage."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
from sqlite3 import Row

from ..config import Config
from ..db import Database
from .evidence import Evidence, PythonEvidence, call_name

OPERATION_EDGES = (
    "queues_operation",
    "operation_submit",
    "operation_enqueue",
    "operation_worker",
    "operation_claim",
    "operation_execute",
    "operation_handler",
    "operation_finish",
    "operation_receipt",
    "operation_poll",
    "operation_ui",
)


@dataclass(frozen=True, slots=True)
class _Call:
    source: int
    target: int
    evidence: Evidence


def _calls(python: PythonEvidence, owner: int) -> list[_Call]:
    fn = python.functions.get(owner)
    if fn is None:
        return []
    file_id = python.symbols[owner]["file_id"]
    calls = []
    for expr, condition in python.facts(owner):
        if isinstance(expr, ast.Call):
            target, confidence = python.resolve(owner, expr)
            if target is not None:
                calls.append(
                    _Call(
                        owner,
                        target,
                        Evidence(
                            file_id,
                            expr.lineno,
                            f"Call to {ast.unparse(expr.func)}",
                            condition,
                            confidence,
                        ),
                    )
                )
    return calls


def _call_to(calls: list[_Call], target: int) -> Evidence | None:
    matches = [call.evidence for call in calls if call.target == target]
    return max(matches, key=lambda evidence: evidence.line) if matches else None


def _finish_calls(python: PythonEvidence, calls: list[_Call], target: int) -> list[Evidence]:
    matches = [call.evidence for call in calls if call.target == target]
    for call in calls:
        nested = _call_to(_calls(python, call.target), target)
        if nested is None:
            continue
        conditions = [test for test in (call.evidence.condition, nested.condition) if test]
        matches.append(
            Evidence(
                nested.file_id,
                nested.line,
                f"{nested.reason} via {python.symbols[call.target]['name']}",
                " and ".join(f"({test})" for test in conditions) or None,
                "heuristic",
            )
        )
    return list(dict.fromkeys(matches))


def _operation_name(test: ast.expr, variable: str) -> str | None:
    if (
        not isinstance(test, ast.Compare)
        or len(test.ops) != 1
        or not isinstance(test.ops[0], ast.Eq)
    ):
        return None
    left, right = test.left, test.comparators[0]
    if isinstance(right, ast.Name):
        left, right = right, left
    if (
        isinstance(left, ast.Name)
        and left.id == variable
        and isinstance(right, ast.Constant)
        and isinstance(right.value, str)
    ):
        return right.value
    return None


def _dispatches(python: PythonEvidence, owner: int, variable: str) -> dict[str, _Call]:
    fn = python.functions.get(owner)
    if fn is None:
        return {}
    file_id = python.symbols[owner]["file_id"]
    choices: dict[str, list[_Call]] = defaultdict(list)
    for branch, _ in python.facts(owner):
        if not isinstance(branch, ast.If) or not (
            operation := _operation_name(branch.test, variable)
        ):
            continue
        matches = []
        for stmt in branch.body:
            if not isinstance(stmt, ast.Assign | ast.AnnAssign | ast.Return | ast.Expr):
                continue
            call = stmt.value
            if isinstance(call, ast.Call):
                target, confidence = python.resolve(owner, call)
                if target is not None:
                    matches.append(
                        _Call(
                            owner,
                            target,
                            Evidence(
                                file_id,
                                call.lineno,
                                f"Dispatch to {ast.unparse(call.func)}",
                                ast.unparse(branch.test),
                                confidence,
                            ),
                        )
                    )
        if len(matches) == 1:
            choices[operation].extend(matches)
    return {name: matches[0] for name, matches in choices.items() if len(matches) == 1}


def _endpoints(db: Database) -> dict[str, list[Row]]:
    entries: dict[str, list[Row]] = defaultdict(list)
    for row in db.conn.execute(
        "SELECT n.id, n.file_id, n.qualified_name, e.dst_name, e.line "
        "FROM edges e JOIN nodes n ON n.id=e.src_id WHERE e.type='rpc_client'"
    ):
        entries[row["dst_name"]].append(row)
    return entries


def index_operations(db: Database, config: Config, python: PythonEvidence) -> None:
    rpc = config.bridge.unix_rpc if config.bridge.enabled else None
    settings = rpc.async_operations if rpc else None
    if settings is None:
        return
    names = {
        key: python.unique(getattr(settings, key))
        for key in ("submitter", "worker", "executor", "enqueue", "claim", "finish", "receipt")
    }
    if any(value is None for value in names.values()):
        return
    submitter, worker, executor = (names[key] for key in ("submitter", "worker", "executor"))
    worker_calls = _calls(python, worker)
    enqueue = _call_to(_calls(python, submitter), names["enqueue"])
    claim = _call_to(worker_calls, names["claim"])
    execute = _call_to(worker_calls, executor)
    if not (enqueue and claim and execute):
        return
    finishes = _finish_calls(python, _calls(python, executor), names["finish"])
    dispatches = _dispatches(python, executor, rpc.operation_parameter)
    dispatcher = python.unique(rpc.dispatcher)
    poll = _dispatches(python, dispatcher, rpc.operation_parameter).get(settings.poll_operation)
    endpoints = _endpoints(db)
    poll_endpoints = (
        [
            row
            for row in endpoints.get(settings.poll_operation, [])
            if row["qualified_name"].startswith("GET ")
        ]
        if poll and poll.target == names["receipt"]
        else []
    )

    for operation, dispatch in dispatches.items():
        mutations = [
            row
            for row in endpoints.get(operation, [])
            if row["qualified_name"].split(" ", 1)[0] in {"POST", "PUT", "PATCH", "DELETE"}
        ]
        if not mutations:
            continue
        operation_id = _insert_operation(db, operation, dispatch.evidence)
        for route in mutations:
            route_evidence = Evidence(
                route["file_id"],
                route["line"],
                "HTTP registration names this RPC operation",
                confidence="heuristic",
            )
            route_evidence.edge(db, route["id"], operation_id, "queues_operation", operation)
            route_evidence.edge(db, operation_id, submitter, "operation_submit", operation)
        stages = [
            (enqueue, names["enqueue"], "operation_enqueue"),
            (claim, worker, "operation_worker"),
            (claim, names["claim"], "operation_claim"),
            (execute, executor, "operation_execute"),
            (dispatch.evidence, dispatch.target, "operation_handler"),
            *((finish, names["finish"], "operation_finish") for finish in finishes),
        ]
        for evidence, target, kind in stages:
            if evidence:
                evidence.edge(db, operation_id, target, kind, operation)
        if poll_endpoints:
            poll.evidence.edge(db, operation_id, names["receipt"], "operation_receipt", operation)
        for route in poll_endpoints:
            Evidence(
                route["file_id"],
                route["line"],
                "HTTP registration for the receipt operation",
            ).edge(db, operation_id, route["id"], "operation_poll", operation)
            _polling_clients(db, operation_id, operation, route["id"])


def _insert_operation(db: Database, operation: str, evidence: Evidence) -> int:
    cursor = db.conn.execute(
        "INSERT INTO nodes(file_id,type,name,qualified_name,line_start,line_end,signature) "
        "VALUES (?,'operation',?,?,?,?,?)",
        (evidence.file_id, operation, f"rpc::{operation}", evidence.line, evidence.line, operation),
    )
    return int(cursor.lastrowid)


def refresh_polling_clients(db: Database) -> None:
    """Reattach the UI to preserved operations after rebuilding request links."""
    for operation_id, operation, endpoint in db.conn.execute(
        "SELECT src_id,dst_name,dst_id FROM edges WHERE type='operation_poll' AND resolved=1"
    ).fetchall():
        _polling_clients(db, operation_id, operation, endpoint)


def _polling_clients(db: Database, operation_id: int, operation: str, endpoint: int) -> None:
    for row in db.conn.execute(
        "SELECT e.src_id,e.line,e.confidence,n.file_id FROM edges e "
        "JOIN nodes n ON n.id=e.src_id WHERE e.type='calls_api' AND e.dst_id=? "
        "AND e.line IS NOT NULL",
        (endpoint,),
    ).fetchall():
        Evidence(
            row["file_id"],
            row["line"],
            "Frontend call to the receipt route",
            confidence=row["confidence"],
        ).edge(db, operation_id, row["src_id"], "operation_ui", operation)


def operation_test_refs(db: Database, python: PythonEvidence, config: Config) -> None:
    rpc = config.bridge.unix_rpc
    settings = rpc.async_operations if rpc else None
    if settings is None:
        return
    operations = {
        row["name"]: row["id"]
        for row in db.conn.execute("SELECT id,name FROM nodes WHERE type='operation'")
    }
    if not operations:
        return
    executor, receipt = python.unique(settings.executor), python.unique(settings.receipt)
    expected_submit = settings.submitter.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
    helpers: set[tuple[int, str]] = set()
    for owner, fn in python.functions.items():
        info = python.symbols[owner]
        if (
            info["parent_id"] is None
            or not is_test_path(python.files[info["file_id"]]["path"])
            or not fn.args.args
        ):
            continue
        qualified_calls = {call.target for call in _calls(python, owner)}
        if not {executor, receipt} <= qualified_calls:
            continue
        parameter = fn.args.args[0].arg
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and call_name(node) == expected_submit
            and any(isinstance(arg, ast.Name) and arg.id == parameter for arg in node.args)
            for node, _ in python.facts(owner)
        ):
            helpers.add((info["parent_id"], info["name"]))

    for owner in {parent for parent, _ in helpers}:
        if owner not in python.functions:
            continue
        info = python.symbols[owner]
        for node, condition in python.facts(owner):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and (owner, node.func.id) in helpers
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value in operations
            ):
                continue
            operation = node.args[0].value
            Evidence(
                info["file_id"],
                node.lineno,
                "Literal operation passed to a test job helper",
                condition,
                "heuristic",
            ).edge(db, owner, operations[operation], "tests", operation)


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    stem = parts[-1]
    return (
        any(part in {"test", "tests", "e2e", "__tests__"} for part in parts[:-1])
        or stem.startswith("test_")
        or stem.endswith("_test.py")
        or stem.rsplit(".", 1)[0].endswith((".test", ".spec"))
    )
