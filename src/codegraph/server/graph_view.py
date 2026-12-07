"""Export an interactive, local HTML view of a graph snapshot."""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path

from ..config import Config
from .tools import GraphTools


def export_graph(config: Config, output: Path, focus: str = "") -> Path:
    tools = GraphTools(config)
    try:
        tools.db.conn.execute("BEGIN")
        nodes = [
            dict(row)
            for row in tools.db.conn.execute(
                "SELECT n.id,n.name,n.type,n.qualified_name,f.path,n.line_start AS line "
                "FROM nodes n JOIN files f ON f.id=n.file_id ORDER BY f.path,n.line_start,n.id"
            )
        ]
        edges = [
            dict(row)
            for row in tools.db.conn.execute(
                "SELECT e.id,e.src_id,e.dst_id,e.type,e.confidence,e.line,e.evidence,e.condition,"
                "COALESCE(ef.path,f.path) AS path FROM edges e "
                "JOIN nodes s ON s.id=e.src_id JOIN files f ON f.id=s.file_id "
                "LEFT JOIN files ef ON ef.id=e.evidence_file_id "
                "WHERE e.resolved=1 AND e.dst_id IS NOT NULL ORDER BY e.id"
            )
        ]
        operations = {
            node["id"]: tools.operation_steps(node["qualified_name"])
            for node in nodes
            if node["type"] == "operation"
        }
    finally:
        tools.close()
    payload = json.dumps(
        {
            "project": config.root.name,
            "nodes": nodes,
            "edges": edges,
            "operations": operations,
            "focus": focus,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")
    resources = files(__package__)
    template = resources.joinpath("graph_view.html").read_text(encoding="utf-8")
    for marker, asset in (
        ("GRAPH_STYLE", "graph_view.css"),
        ("GRAPH_TOPOLOGY", "graph_topology.js"),
        ("GRAPH_CANVAS", "graph_canvas.js"),
        ("GRAPH_APP", "graph_app.js"),
    ):
        template = template.replace(
            f"/* {marker} */", resources.joinpath(asset).read_text(encoding="utf-8"), 1
        )
    path = output.expanduser().resolve()
    if path == config.db_path.resolve():
        raise ValueError("the HTML output must differ from the index database")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        template.replace("<!--GRAPH_DATA-->", payload, 1), encoding="utf-8", newline="\n"
    )
    return path
