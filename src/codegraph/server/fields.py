"""Read bounded, source-backed paths from an ORM column to its consumers."""

from __future__ import annotations

from collections import defaultdict

from ..tokens import fit_lines
from .context import record_field_counts

# SQL parameters remain bounded even on wide graphs.
_WIDTH = 120
_DEPTH = 4


def _incoming(tools, frontier, kinds):
    if not frontier:
        return []
    frontier = list(frontier)[: _WIDTH * (_DEPTH + 1)]
    ids = ",".join("?" for _ in frontier)
    types = ",".join("?" for _ in kinds)
    return tools._query(
        "SELECT e.src_id,e.dst_id,e.line,e.type,e.confidence,e.condition,n.name,n.type AS kind,"
        "n.qualified_name,f.path FROM edges e JOIN nodes n ON e.src_id=n.id "
        "JOIN files f ON f.id=n.file_id "
        f"WHERE e.resolved=1 AND e.dst_id IN ({ids}) AND e.type IN ({types}) "
        "AND (e.evidence IS NULL OR e.evidence!='unique_name') "
        "ORDER BY (e.confidence='heuristic'),f.path,e.line,n.name LIMIT ?",
        (*frontier, *kinds, _WIDTH * 4),
    )


def _upstream(tools, roots, kinds, witnesses=None):
    """Keep the shortest available witness for each caller. Never follow unresolved edges."""
    paths = dict(roots)
    frontier = list(roots)[:_WIDTH]
    for _ in range(_DEPTH):
        new = []
        for edge in _incoming(tools, frontier, kinds):
            if edge["type"] == "passes_callback" and not (edge["condition"] or "").startswith(
                "React Query "
            ):
                continue
            if edge["src_id"] in paths or edge["kind"] == "module":
                continue
            if len(new) >= _WIDTH:
                break
            chain, weak = paths[edge["dst_id"]]
            if witnesses is not None:
                witnesses[edge["src_id"]] = edge
            label = edge["name"]
            if edge["type"] == "passes_callback":
                label += f" [{edge['condition']}]"
            paths[edge["src_id"]] = (
                [label, *chain],
                weak or edge["confidence"] == "heuristic",
            )
            new.append(edge["src_id"])
        if not new:
            break
        frontier = new
    return paths


def _location(row):
    return f"{row['path']}:{row['line']}"


def _show(title, items, cap):
    values = list(dict.fromkeys(items))
    if not values:
        return [f"{title} · no indexed evidence"]
    lines = [f"{title} ({len(values)})", *values[:cap]]
    if len(values) > cap:
        lines.append(f"... truncated, {len(values) - cap} more")
    return lines


def trace_field(tools, name, max_tokens):
    if max_tokens < 1:
        raise ValueError("max_tokens must be positive")
    found = tools._query(
        "SELECT n.id,n.name,n.signature,n.qualified_name,n.line_start AS line,f.path,"
        "f.content_hash "
        "FROM nodes n JOIN files f ON n.file_id=f.id WHERE n.type='orm_column' "
        "AND (n.name=? OR n.qualified_name=? OR n.signature=?) ORDER BY f.path,n.line_start",
        (name, name, name),
    )
    record_field_counts(len(found))
    if not found:
        return fit_lines(
            f"no indexed ORM field {name!r}. Use Model.field or table.column.", max_tokens
        )
    if len(found) > 1:
        return fit_lines(
            "Ambiguous field. Use a qualified name\n"
            + "\n".join(row["qualified_name"] for row in found[: tools.limit]),
            max_tokens,
        )
    field = found[0]
    _, warning = tools._checked_source(field["path"], field["content_hash"])
    if warning:
        return fit_lines(warning, max_tokens)
    lines = [
        f"{field['signature']} → {field['name']}  {_location(field)}",
        "Static access [heuristic]. Call paths show possible dependencies.",
    ]
    access = tools._query(
        "SELECT e.src_id,e.type,e.evidence,e.line,n.name,n.type AS kind,f.path "
        "FROM edges e JOIN nodes n ON n.id=e.src_id JOIN files f ON f.id=e.evidence_file_id "
        "WHERE e.dst_id=? AND e.type IN ('reads','writes','serializes') "
        "ORDER BY (e.type='writes') DESC,(e.evidence LIKE '%filter%') DESC,f.path,e.line,n.name",
        (field["id"],),
    )
    record_field_counts(1, len(access))
    cap = min(tools.limit, max(4, max_tokens // 300))
    groups = defaultdict(list)
    roots = {}
    for row in access:
        if row["type"] == "serializes":
            groups["Schema mapping"].append(f"{row['evidence']}  {_location(row)}")
            continue
        label = (
            "Writes"
            if row["type"] == "writes"
            else "Filters"
            if "filter" in row["evidence"]
            else "Reads"
        )
        source = " [constructor]" if row["evidence"] == "SQLAlchemy constructor" else ""
        groups[label].append(f"{row['name']}  {_location(row)}{source}")
        roots.setdefault(row["src_id"], ([row["name"]], False))
    for title in ("Writes", "Filters", "Reads"):
        lines.extend(_show(title, groups[title], cap))
    if groups["Schema mapping"]:
        lines.extend(_show("Schema mapping", groups["Schema mapping"], cap))

    backend = _upstream(tools, roots, ("calls",))
    routes = {}
    for edge in _incoming(tools, backend, ("handles",)):
        chain, weak = backend[edge["dst_id"]]
        routes[edge["src_id"]] = (
            edge["qualified_name"],
            edge["dst_id"],
            chain,
            weak,
            _location(edge),
        )
    responses = defaultdict(list)
    if routes:
        handlers = sorted({r[1] for r in routes.values()})
        slots = ",".join("?" for _ in handlers)
        for row in tools._query(
            "SELECT e.src_id,n.name,f.path,n.line_start AS line FROM edges e "
            "JOIN nodes n ON n.id=e.dst_id JOIN files f ON f.id=n.file_id "
            f"WHERE e.type='response_schema' AND e.src_id IN ({slots}) ORDER BY n.name",
            tuple(handlers),
        ):
            responses[row["src_id"]].append(f"{row['name']} {_location(row)}")
    api = []
    clients = {}
    witnesses = {}
    for edge in _incoming(tools, routes, ("calls_api",)):
        route, _, chain, weak, _ = routes[edge["dst_id"]]
        clients.setdefault(
            edge["src_id"],
            ([edge["name"], route, *chain], weak or edge["confidence"] == "heuristic"),
        )
        witnesses.setdefault(edge["src_id"], edge)
        mark = " [heuristic]" if edge["confidence"] == "heuristic" else ""
        groups["Client"].append(f"{edge['name']}  {_location(edge)} → {route}{mark}")
    for route, handler, chain, weak, location in sorted(
        routes.values(), key=lambda r: (r[3], len(r[2]), r[0])
    ):
        line = route + " → " + " → ".join(chain) + "  " + location
        if weak:
            line += " [heuristic]"
        if handler in responses:
            line += " · response " + ", ".join(responses[handler])
        api.append(line)
    lines.extend(_show("API", api, min(tools.limit, cap + 1)))
    lines.extend(_show("Client", groups["Client"], cap))
    ui = _upstream(tools, clients, ("calls", "jsx_render", "passes_callback"), witnesses)
    pages = {}
    for render in _incoming(tools, ui, ("jsx_render",)):
        if (render["condition"] or "").startswith("route /"):
            pages.setdefault(render["dst_id"], render)
    components = [key for key, row in witnesses.items() if row["kind"] == "component"]
    for key in sorted(components, key=lambda k: (k not in pages, ui[k][1], len(ui[k][0]))):
        chain, weak = ui[key]
        prefix = ""
        if key in pages:
            prefix = f"{pages[key]['condition']} · "
            weak = weak or pages[key]["confidence"] == "heuristic"
        groups["UI"].append(
            prefix
            + " → ".join(chain)
            + f"  {_location(witnesses[key])}"
            + (" [heuristic]" if weak else "")
        )
    lines.extend(_show("UI", groups["UI"], cap))
    tests = []
    for ids in (routes, roots, backend, ui):
        for row in _incoming(tools, ids, ("tests",)):
            tests.append(f"{row['name']}  {_location(row)}")
    lines.extend(_show("Related tests", tests, cap))
    return fit_lines("\n".join(lines), max_tokens)
