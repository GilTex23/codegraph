"""Statically identified references from test code to symbols and HTTP routes."""

from __future__ import annotations

import ast
from collections import defaultdict

from ..config import Config
from ..db import Database
from .bridge import _normalize_path
from .evidence import Evidence, PythonEvidence, call_name
from .http_frontend import HTTP_METHODS, find_api_calls
from .operations import is_test_path
from .walker import hash_text, read_source


def index_test_references(db: Database, config: Config, python: PythonEvidence | None) -> None:
    files = db.conn.execute(
        "SELECT id,path,language,content_hash FROM files ORDER BY path"
    ).fetchall()
    test_files = {file["id"] for file in files if is_test_path(file["path"])}
    if python is None:
        # A frontend-only build preserved every Python test edge.
        test_files.intersection_update(
            f["id"] for f in files if f["language"] in {"typescript", "tsx", "javascript", "jsx"}
        )
    if not test_files:
        return
    for row in db.conn.execute(
        "SELECT e.src_id,e.dst_id,e.line,e.dst_name,s.file_id,t.file_id AS target_file "
        "FROM edges e JOIN nodes s ON s.id=e.src_id JOIN nodes t ON t.id=e.dst_id "
        "WHERE e.type='calls' AND e.resolved=1 AND e.confidence='exact' AND e.line IS NOT NULL"
    ).fetchall():
        if row["file_id"] in test_files and row["target_file"] not in test_files:
            Evidence(
                row["file_id"],
                row["line"],
                "Resolved call from indexed test code",
            ).edge(db, row["src_id"], row["dst_id"], "tests", row["dst_name"])

    routes: dict[tuple[str, str], list[int]] = defaultdict(list)
    for node in db.conn.execute("SELECT id,name,qualified_name FROM nodes WHERE type='endpoint'"):
        method, _, _ = node["qualified_name"].partition(" ")
        routes[(method, _normalize_path(node["name"]))].append(node["id"])
    if not routes:
        return
    for owner in python.functions if python else ():
        file_id = python.symbols[owner]["file_id"]
        if file_id not in test_files:
            continue
        for node, condition in python.facts(owner):
            if isinstance(node, ast.Call) and call_name(node).lower() in HTTP_METHODS and node.args:
                literal = node.args[0]
                if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
                    _link_route(
                        db,
                        routes,
                        owner,
                        file_id,
                        node.lineno,
                        call_name(node).upper(),
                        literal.value,
                        condition,
                    )

    for file in files:
        file_id = file["id"]
        if file_id not in test_files or file["language"] not in {
            "typescript",
            "tsx",
            "javascript",
            "jsx",
        }:
            continue
        try:
            source = read_source(config.root / file["path"])
        except OSError:
            continue
        if hash_text(source) != file["content_hash"]:
            continue
        for method, path, line in find_api_calls(source, file["language"], file_path=file["path"]):
            if method is None:
                continue
            owner = db.conn.execute(
                "SELECT id FROM nodes WHERE file_id=? AND line_start<=? AND line_end>=? "
                "AND type IN ('function','method','component','module') "
                "ORDER BY (type='module'), line_end-line_start LIMIT 1",
                (file_id, line, line),
            ).fetchone()
            if owner:
                _link_route(db, routes, owner["id"], file_id, line, method, path, None)


def _link_route(
    db: Database,
    routes: dict[tuple[str, str], list[int]],
    owner: int,
    file: int,
    line: int,
    method: str,
    path: str,
    condition: str | None,
) -> None:
    if not path.startswith("/"):
        return
    targets = routes.get((method, _normalize_path(path)), [])
    if len(targets) == 1:
        Evidence(
            file,
            line,
            "HTTP method and literal path in indexed test code",
            condition,
            "heuristic",
        ).edge(db, owner, targets[0], "tests", f"{method} {path}")
