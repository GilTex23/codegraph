"""Local history of MCP tool requests, independent of the rebuildable graph."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING
from uuid import uuid4

from . import __version__
from .config import Config
from .server.context import capture_context_target
from .tokens import token_count

if TYPE_CHECKING:
    from mcp.server.context import CallNext, HandlerResult, ServerRequestContext


def usage_path(config: Config) -> Path:
    return config.db_path.with_name(config.db_path.name + ".usage.sqlite3")


def _label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(c if c.isprintable() else " " for c in value[:256]).strip()


def _target(args: object) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("name", "path", "query", "domain", "path_or_name", "base"):
        if key in args:
            return _label(args[key])
    return ""


class UsageRecorder:
    def __init__(self, path: Path):
        self.path = path
        self.session = uuid4().hex  # One server process per stdio connection.
        self.warned = False

    async def __call__(self, ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        start = time.perf_counter()
        result = None
        with capture_context_target() as selection:
            try:
                result = await call_next(ctx)
                return result
            finally:
                elapsed_ms = round((time.perf_counter() - start) * 1000)
                try:
                    await asyncio.to_thread(self._write, ctx, selection, elapsed_ms, result)
                except Exception:
                    # A read-only checkout must still serve the tool response.
                    if not self.warned:
                        logging.getLogger(__name__).exception("Could not record MCP usage")
                        self.warned = True

    def _write(self, ctx: ServerRequestContext, selected, elapsed_ms: int, result) -> None:
        params = ctx.params or {}
        tool = _label(params.get("name")) or "(unknown)"
        target = _label(selected.target) or _target(params.get("arguments"))
        client_params = ctx.session.client_params
        client = _label(client_params.client_info.name) if client_params else "(unknown)"
        # MCP middleware receives the response in its serialized wire shape.
        blocks = result.get("content", []) if result else []
        tokens = sum(token_count(b["text"]) for b in blocks if b.get("type") == "text")
        failed = result is None or bool(result.get("isError"))
        content = "\n".join(b["text"] for b in blocks if b.get("type") == "text")
        details = {
            "version": __version__,
            "selection": selected.mode or None,
            "matches": selected.matches,
            "relationships": selected.relationships,
            "declaration_only": selected.mode == "declaration",
            "ambiguous": selected.mode == "ambiguous"
            or content.startswith("Ambiguous ")
            or " definitions named " in content.partition("\n")[0],
            "truncated": selected.truncated or "... truncated" in content or content.endswith("…"),
            "empty": (selected.relationships == 0 and selected.mode in ("callers", "callees"))
            or "no endpoint or function matches" in content
            or " calls nothing (or has no body in the graph)" in content
            or content.startswith(
                (
                    "no symbol",
                    "no definition",
                    "no endpoint",
                    "no callers",
                    "no resolved",
                    "no indexed",
                    "nothing matches",
                )
            ),
            "stale": "Stale index" in content
            or selected.mode == "stale"
            or (
                tool == "get_index_status"
                and content.startswith(("stale ", "configuration changed"))
            ),
        }
        with closing(sqlite3.connect(self.path, timeout=2)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS calls (at INTEGER NOT NULL, session TEXT NOT NULL, "
                "client TEXT NOT NULL, tool TEXT NOT NULL, target TEXT NOT NULL, "
                "elapsed_ms INTEGER NOT NULL, failed INTEGER NOT NULL, tokens INTEGER NOT NULL)"
            )
            if not any(r[1] == "details" for r in conn.execute("PRAGMA table_info(calls)")):
                conn.execute("ALTER TABLE calls ADD COLUMN details TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS calls_at ON calls(at)")
            conn.execute(
                "INSERT INTO calls (at, session, client, tool, target, "
                "elapsed_ms, failed, tokens,details) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?,?)",
                (
                    int(time.time()),
                    self.session,
                    client,
                    tool,
                    target,
                    elapsed_ms,
                    failed,
                    tokens,
                    json.dumps(details),
                ),
            )


def usage_report(path: Path, days: int | None, limit: int) -> dict:
    report = {
        "calls": 0,
        "sessions": 0,
        "errors": 0,
        "response_tokens": 0,
        "tools": [],
        "clients": [],
        "targets": [],
        "recent": [],
    }
    if not path.exists():
        return report
    since = max(0, int(time.time()) - days * 86400) if days is not None else 0
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")  # Consistent totals while other processes keep writing.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='calls'").fetchone():
            return report
        totals = conn.execute(
            "SELECT count(*) AS calls, count(DISTINCT session) AS sessions, "
            "coalesce(sum(failed), 0) AS errors, coalesce(sum(tokens), 0) AS response_tokens "
            "FROM calls WHERE at >= ?",
            (since,),
        ).fetchone()
        report.update(dict(totals))

        def rows(sql: str, *params: int) -> list[dict]:
            return [dict(row) for row in conn.execute(sql, (since, *params))]

        report["tools"] = rows(
            "SELECT tool, count(*) AS calls, sum(failed) AS errors, "
            "sum(tokens) AS response_tokens, round(avg(elapsed_ms), 1) AS avg_ms "
            "FROM calls WHERE at >= ? GROUP BY tool ORDER BY calls DESC, tool"
        )
        report["clients"] = rows(
            "SELECT client, count(*) AS calls, count(DISTINCT session) AS sessions "
            "FROM calls WHERE at >= ? GROUP BY client ORDER BY calls DESC, client"
        )
        report["targets"] = rows(
            "SELECT target, count(*) AS calls FROM calls WHERE at >= ? AND target != '' "
            "GROUP BY target ORDER BY calls DESC, target LIMIT ?",
            limit,
        )
        details = (
            "details"
            if any(r[1] == "details" for r in conn.execute("PRAGMA table_info(calls)"))
            else "NULL AS details"
        )
        durations = []
        modes = Counter()
        versions = Counter()
        quality = Counter()
        counts = Counter()
        for row in conn.execute(
            f"SELECT tool,elapsed_ms,{details} FROM calls WHERE at>=? ORDER BY elapsed_ms", (since,)
        ):
            durations.append(row["elapsed_ms"])
            info = json.loads(row["details"] or "{}")
            versions[info.get("version", "unknown")] += 1
            if row["tool"] == "context":
                modes[info.get("selection") or "unknown"] += 1
            quality.update(
                k
                for k in ("empty", "truncated", "stale", "declaration_only", "ambiguous")
                if info.get(k)
            )
            for metric in ("matches", "relationships"):
                if info.get(metric) is not None:
                    counts[metric] += info[metric]
                    counts[metric + "_calls"] += 1
        report.update(
            context_modes=dict(modes),
            versions=dict(versions),
            quality=dict(quality),
            selection_counts=dict(counts),
            median_ms=median(durations) if durations else None,
            p95_ms=durations[(95 * len(durations) - 1) // 100] if durations else None,
        )
        report["repeat_targets"] = conn.execute(
            "SELECT count(*)-count(DISTINCT session||':'||target) "
            "FROM calls WHERE at>=? AND target!=''",
            (since,),
        ).fetchone()[0]
        report["recent"] = rows(
            "SELECT datetime(at, 'unixepoch') AS time_utc, client, tool, target, "
            f"elapsed_ms, failed, tokens AS response_tokens,{details} FROM calls WHERE at >= ? "
            "ORDER BY at DESC, rowid DESC LIMIT ?",
            limit,
        )
        for item in report["recent"]:
            item["details"] = json.loads(item["details"]) if item["details"] else None
    return report


def render_usage(report: dict) -> str:
    lines = [
        f"{report['calls']} MCP calls | {report['sessions']} sessions | "
        f"{report['errors']} errors | {report['response_tokens']} response tokens"
    ]
    if report["calls"]:
        lines += ["", "Tools    calls / errors / response tokens / mean ms"]
        lines += [
            f"  {r['tool']}    {r['calls']} / {r['errors']} / "
            f"{r['response_tokens']} / {r['avg_ms']}"
            for r in report["tools"]
        ]
        lines.append(
            f"Median {report['median_ms']} ms | p95 {report['p95_ms']} ms | "
            f"{report['repeat_targets']} repeated targets in session"
        )
        for label, key in (
            ("Context resolved as", "context_modes"),
            ("Result flags", "quality"),
            ("Codegraph versions", "versions"),
        ):
            if report[key]:
                lines += ["", label] + [f"  {k}  {v}" for k, v in sorted(report[key].items())]
        counts = report["selection_counts"]
        for metric in ("matches", "relationships"):
            if metric in counts:
                lines.append(
                    f"{counts[metric]} {metric} across {counts[metric + '_calls']} measured calls"
                )
        lines += ["", "Clients"]
        lines += [
            f"  {r['client']}    {r['calls']} calls in {r['sessions']} sessions"
            for r in report["clients"]
        ]
        if report["targets"]:
            lines += ["", "Most requested targets"]
            lines += [f"  {r['calls']}  {r['target']}" for r in report["targets"]]
        lines += ["", "Recent calls (UTC)"]
        lines += [
            f"  {r['time_utc']}  {r['client']}  {r['tool']}  {r['target']}  "
            f"{'error' if r['failed'] else 'ok'}  {r['elapsed_ms']} ms  {r['response_tokens']} tok"
            for r in report["recent"]
        ]
    return "\n".join(lines)
