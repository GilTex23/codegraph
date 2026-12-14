"""Read-only checks shared by doctor, stats and MCP."""

import json
import sqlite3

from .config import ConfigError, load_config
from .db import Database, SchemaVersionError
from .indexer import source_fingerprint
from .indexer.snapshot import inputs, require
from .indexer.walker import walk


def status(config):
    if not config.db_path.is_file():
        return "missing index. Run codegraph build."
    if config.source and load_config(config.source) != config:
        return "configuration changed. Reconnect MCP before updating."
    files, skipped = walk(
        config.root,
        config.index.include,
        config.index.languages,
        config.index.exclude,
        config.index.max_file_size_kb,
    )
    digest, _, _, _ = inputs(config, files)
    with Database.open_readonly(config.db_path) as db:
        if db.get_meta("codegraph_build") != source_fingerprint():
            return "stale analyzer. Run codegraph build."
        if db.get_meta("inputs") != digest or not db.get_meta("summary"):
            return "stale index. Run codegraph build."
        errors = json.loads(db.get_meta("parse_errors") or "{}")
    warnings = [f"{item.path}: {item.reason}" for item in skipped]
    warnings.extend(s for lines in errors.values() for s in lines)
    if not files:
        warnings.append(
            "No indexed files. Check [index] include, languages, excludes and Git ignores."
        )
    if warnings:
        return "incomplete index\n" + "\n".join(warnings[:10])
    return f"current index ({len(files)} files)"


def quality(config):
    lines = []
    with Database.open_readonly(config.db_path) as db:
        query = db.conn.execute
        for language, count in query("SELECT language,count(*) FROM files GROUP BY language"):
            nodes = query(
                "SELECT count(*) FROM nodes n JOIN files f ON f.id=n.file_id WHERE f.language=?",
                (language,),
            ).fetchone()[0]
            lines.append(f"{language}: {count} files, {nodes} nodes")
            for label, n in query(
                """SELECT CASE WHEN e.resolved THEN e.confidence
                WHEN e.evidence='stdlib' THEN 'stdlib'
                WHEN e.confidence='external' THEN 'external'
                WHEN e.evidence='ambiguous' THEN 'ambiguous' ELSE 'unknown' END AS kind,count(*)
                FROM edges e JOIN nodes s ON s.id=e.src_id JOIN files f ON f.id=s.file_id
                WHERE f.language=? AND e.type='calls' GROUP BY kind ORDER BY kind""",
                (language,),
            ):
                lines.append(f"  {label} calls: {n}")
        jsx, linked = query(
            "SELECT count(*),count(dst_id) FROM edges WHERE type='jsx_render'"
        ).fetchone()
        if jsx:
            lines.append(f"{linked}/{jsx} JSX references linked")
        paths = query(
            "SELECT count(DISTINCT condition) FROM edges "
            "WHERE type='jsx_render' AND resolved=1 AND condition LIKE 'route /%'"
        ).fetchone()[0]
        if paths:
            lines.append(f"{paths} React Router paths linked")
        fields, linked_fields = query(
            "SELECT count(DISTINCT n.id),count(DISTINCT e.dst_id) FROM nodes n "
            "LEFT JOIN edges e ON e.dst_id=n.id AND e.type IN ('reads','writes','serializes') "
            "WHERE n.type='orm_column'"
        ).fetchone()
        if fields:
            lines.append(f"{linked_fields}/{fields} ORM columns with indexed field evidence")
        endpoints = query("SELECT count(*) FROM nodes WHERE type='endpoint'").fetchone()[0]
        handlers = query(
            "SELECT count(*) FROM edges WHERE type='handles' AND resolved=1"
        ).fetchone()[0]
        requests, matched, routes = query(
            "SELECT count(*),count(dst_id),count(distinct dst_id) FROM edges WHERE type='calls_api'"
        ).fetchone()
        lines.append(
            f"{endpoints} endpoints, {handlers} handlers, {matched}/{requests} "
            f"frontend requests matched to {routes} distinct routes"
        )
        if endpoints and config.bridge.frontend_api_dir and not matched:
            lines.append("Check frontend_api_dir, frontend_base_path and frontend_wrappers.")
        for path, line, name, reason in query(
            "SELECT f.path,e.line,e.dst_name,e.evidence FROM edges e "
            "JOIN nodes s ON s.id=e.src_id JOIN files f ON f.id=s.file_id "
            "WHERE e.type='imports' AND e.resolved=0 AND e.confidence!='external' "
            "ORDER BY f.path,e.line LIMIT 10"
        ):
            issue = "Ambiguous alias" if reason == "ambiguous" else "Unresolved import"
            lines.append(f"{issue} {name} at {path}:{line}")
    return "\n".join(lines)


def diagnose(config):
    try:
        if any((config.source.parent / p).is_file() for p in (".codex/config.toml", ".mcp.json")):
            require("mcp")
        state = status(config)
        print(state)
        if config.db_path.exists():
            print(quality(config))
        return state.startswith("current ")
    except (ConfigError, SchemaVersionError, OSError, sqlite3.Error) as error:
        print(f"Check failed: {error}")
        return False
