"""Build pipeline: walk -> parse -> resolve -> bridge.

``build`` is incremental by default.  A file whose sha256 matches what is
already in the database is not re-parsed. Deleted files are purged. Changes
to the namespace force project-wide resolution. Body edits can reuse links
between unchanged files.
"""

from __future__ import annotations

import functools
import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .. import __version__
from ..config import Config
from ..db import Database
from ..models import ParseResult
from .bridge import BridgeStats, run_bridge
from .deployment import parse_deployment, resolve_deployment
from .enrichment import clear_derived, enrich, enrich_frontend
from .python_parser import parse_python
from .python_semantics import PythonSemantics
from .resolver import resolve
from .snapshot import activate, inputs
from .walker import DEPLOYMENT_LANGUAGES, walk

__all__ = ["BuildSummary", "build"]


@dataclass(slots=True)
class BuildSummary:
    forced_full: bool = False
    cached: bool = False
    selective: bool = False
    checked_edges: int = 0
    timings: dict[str, float] = field(default_factory=dict)
    parsed: int = 0
    unchanged: int = 0
    removed: int = 0
    files: int = 0
    nodes: int = 0
    edges: int = 0
    unresolved_edges: int = 0
    heuristic_edges: int = 0
    external_edges: int = 0
    dropped_builtin_edges: int = 0
    duration_seconds: float = 0.0
    problems: list[str] = field(default_factory=list)
    parse_errors: list[str] = field(default_factory=list)
    bridge: BridgeStats = field(default_factory=BridgeStats)

    def render(self) -> str:
        lines = [
            f"files:  {self.files} indexed  "
            f"({self.parsed} parsed, {self.unchanged} unchanged, {self.removed} removed)",
            f"graph:  {self.nodes} nodes, {self.edges} edges  "
            f"({self.heuristic_edges} heuristic, {self.external_edges} third-party, "
            f"{self.unresolved_edges - self.external_edges} unknown)"
            + (
                f"  {self.dropped_builtin_edges} builtin calls dropped"
                if self.dropped_builtin_edges
                else ""
            ),
        ]
        if self.bridge.endpoints or self.bridge.api_calls or self.bridge.hooks:
            parts = [f"{self.bridge.endpoints} endpoints ({self.bridge.handled} handled)"]
            if self.bridge.hooks:
                parts.append(f"{self.bridge.hooks} hooks")
            if self.bridge.templates:
                parts.append(
                    f"{self.bridge.templates_matched}/{self.bridge.templates} template parts"
                )
            if self.bridge.api_calls:
                parts.append(
                    f"{self.bridge.api_calls_matched}/{self.bridge.api_calls} frontend calls"
                )
            lines.append("bridge: " + ", ".join(parts))
        for label, items in (("skipped", self.problems), ("parsed with errors", self.parse_errors)):
            if not items:
                continue
            lines.append(f"{label}: {len(items)} file(s)")
            lines.extend(f"  - {item}" for item in items[:10])
            if len(items) > 10:
                lines.append(f"  ... and {len(items) - 10} more")
        if self.cached:
            lines.append("unchanged snapshot, reused graph")
        if self.forced_full:
            lines.append("(rebuilt from scratch: codegraph itself changed)")
        lines.append(f"done in {self.duration_seconds:.2f}s")
        return "\n".join(lines)


def fingerprint_sources(package: Path) -> str:
    """Hash every ``.py`` under ``package``, newline-normalised."""
    digest = hashlib.sha256(__version__.encode())
    for path in sorted(package.rglob("*.py")):
        digest.update(path.relative_to(package).as_posix().encode())
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:16]


@functools.cache
def source_fingerprint() -> str:
    """Identity of the codegraph *code*, not of its version number.

    An editable install runs straight from a working tree, where the version
    string sits still while the resolver changes underneath it -- so keying
    staleness on ``__version__`` would quietly serve graphs built by older
    logic. Hashing the package's own sources means any edit to the tool
    invalidates the graphs it produced, with no discipline required from
    whoever edits it.
    """
    try:
        return fingerprint_sources(Path(__file__).resolve().parent.parent)
    except OSError:  # frozen or unreadable install: the version is all we have
        return __version__


def _built_by_another_build(db_path) -> bool:
    """True when an existing graph was written by different codegraph code."""
    if not Path(db_path).exists():
        return False
    with Database.open(db_path) as db:
        return db.get_meta("codegraph_build") != source_fingerprint()


def parse_source(rel_path: str, source: str, language: str) -> ParseResult:
    """Dispatch to the parser for a file's language."""
    if language == "python":
        return parse_python(rel_path, source)
    if language == "php":
        from .php_parser import parse_php

        return parse_php(rel_path, source)
    if language in DEPLOYMENT_LANGUAGES:
        return parse_deployment(rel_path, source, language)
    from .ts_parser import parse_typescript

    return parse_typescript(rel_path, source, language)


def build(
    config: Config,
    *,
    full: bool = False,
    verbose: bool = False,
    log: Callable[[str], None] = print,
) -> BuildSummary:
    """Index the project described by ``config`` into its graph database."""
    started = time.perf_counter()
    summary = BuildSummary()
    semantics = (
        PythonSemantics(config.root, config.index.python_interpreter)
        if config.index.python_semantics
        else None
    )

    # A codegraph upgrade can change how names resolve or what the parsers
    # extract, and unchanged files are otherwise never revisited.  Rebuild once,
    # automatically, rather than leaving a subtly stale graph behind.
    if not full and _built_by_another_build(config.db_path):
        full = True
        summary.forced_full = True

    discovered, skipped = walk(
        root=config.root,
        include=config.index.include,
        languages=config.index.languages,
        exclude=config.index.exclude,
        max_file_size_kb=config.index.max_file_size_kb,
    )
    summary.problems.extend(f"{item.path}: {item.reason}" for item in skipped)

    digest, aliases, parser_key, settings_key = inputs(config, discovered)
    summary.timings["discovery"] = time.perf_counter() - started
    with (
        Database.open(config.db_path, reset=full) as db,
        activate(discovered, aliases, bridge=config.bridge.enabled),
    ):
        with db.transaction():
            cached = db.get_meta("summary")
            if (
                not full
                and not config.index.python_semantics
                and cached
                and db.get_meta("inputs") == digest
            ):
                fields = json.loads(cached)
                summary = BuildSummary(
                    **fields,
                    unchanged=len(discovered),
                    cached=True,
                    problems=summary.problems,
                    timings=summary.timings,
                )
                summary.bridge = BridgeStats(**fields["bridge"])
            else:
                _update(
                    config,
                    db,
                    discovered,
                    summary,
                    semantics,
                    log if verbose else None,
                    reparse=db.get_meta("parser_key") != parser_key,
                    stable_settings=bool(cached and db.get_meta("settings_key") == settings_key),
                )
                db.set_meta("settings_key", settings_key)
                db.set_meta("parser_key", parser_key)
                db.set_meta("codegraph_version", __version__)
                db.set_meta("codegraph_build", source_fingerprint())
                db.set_meta("inputs", digest)
                db.set_meta(
                    "summary",
                    json.dumps(
                        {
                            k: v
                            for k, v in asdict(summary).items()
                            if k
                            not in {
                                "parsed",
                                "unchanged",
                                "removed",
                                "forced_full",
                                "cached",
                                "selective",
                                "checked_edges",
                                "duration_seconds",
                                "problems",
                                "timings",
                            }
                        }
                    ),
                )
        if not summary.cached:
            db.optimize()
    summary.duration_seconds = time.perf_counter() - started
    if verbose:
        log("phases (ms): " + ", ".join(f"{k}={v * 1000:.1f}" for k, v in summary.timings.items()))
    return summary


def _namespace(result: ParseResult) -> str:
    """All per-file inputs that can affect static name resolution in other files.

    Keep declaration order and duplicates. Locations and body calls belong to
    this file alone. Inheritance and re-exports can change distant targets.
    """
    shape = [
        result.language,
        [
            (
                n.local_id,
                n.parent_local,
                n.type,
                n.name,
                n.qualified_name,
                n.signature,
                n.is_exported,
                n.is_async,
            )
            for n in result.nodes
        ],
        [
            (i.module, i.symbol, i.alias, i.level, i.is_relative, i.is_reexport)
            for i in result.imports
        ],
        [
            (e.src_local, e.type, e.dst_name, e.dst_full)
            for e in result.edges
            if e.type in ("inherits", "implements")
        ],
    ]
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()


def _update(config, db, discovered, summary, semantics, log, *, reparse, stable_settings):
    start = time.perf_counter()
    existing = db.all_files()
    errors = json.loads(db.get_meta("parse_errors") or "{}")
    stale = sorted(set(existing) - {f.path for f in discovered})
    namespaces = json.loads(db.get_meta("namespaces") or "{}")
    selective = (
        stable_settings
        and not reparse
        and not stale
        and semantics is None
        and len(existing) == len(discovered)
        and set(namespaces) == set(existing)
        and config.bridge.backend_framework == "fastapi"
    )
    edited = []
    languages = set()
    summary.removed = db.delete_files(stale)
    for path in stale:
        errors.pop(path, None)
        namespaces.pop(path, None)
        if log:
            log(f"  removed {path}")
    for file in discovered:
        previous = existing.get(file.path)
        if not reparse and previous and previous.content_hash == file.content_hash:
            summary.unchanged += 1
        else:
            file_id = db.upsert_file(file.path, file.language, file.content_hash, file.size_bytes)
            result = parse_source(file.path, file.content, file.language)
            namespace = _namespace(result)
            if result.errors or file.path in errors or namespaces.get(file.path) != namespace:
                selective = False
            namespaces[file.path] = namespace
            edited.append(file_id)
            languages.add(file.language)
            db.write_parse_result(file_id, result)
            summary.parsed += 1
            errors.pop(file.path, None)
            if result.errors:
                errors[file.path] = result.errors
            if log:
                log(f"  parsed {file.path} ({len(result.nodes)} nodes)")
        summary.parse_errors.extend(errors.get(file.path, ()))
    db.set_meta("namespaces", json.dumps(namespaces))
    db.set_meta("parse_errors", json.dumps(errors))
    # Avoid an unbounded IN list for bulk edits.
    summary.selective = selective and 0 < len(edited) <= 128
    frontend_only = summary.selective and languages <= {"typescript", "tsx", "javascript", "jsx"}
    reuse_requests = summary.selective and languages == {"python"}
    clear_derived(db, frontend_only=frontend_only)
    summary.timings["parse_and_write"] = time.perf_counter() - start
    start = time.perf_counter()
    stats = resolve(db, config.root, semantics, edited=edited if summary.selective else None)
    summary.checked_edges = stats.edges
    if log:
        scope = "affected" if summary.selective else "all"
        log(f"  checked {stats.edges} static edges ({scope})")
    summary.dropped_builtin_edges = stats.dropped_builtins
    resolve_deployment(db)
    summary.timings["resolve"] = time.perf_counter() - start
    start = time.perf_counter()
    summary.bridge = run_bridge(
        db, config, keep_backend=frontend_only, reuse_requests=reuse_requests
    )
    summary.timings["bridge"] = time.perf_counter() - start
    start = time.perf_counter()
    if frontend_only:
        enrich_frontend(db, config)
    else:
        enrich(db, config)
    summary.timings["enrich"] = time.perf_counter() - start
    counts = db.counts()
    for key, value in counts.items():
        setattr(summary, key, value)
    summary.heuristic_edges = db.conn.execute(
        "SELECT count(*) FROM edges WHERE confidence='heuristic' AND resolved=1"
    ).fetchone()[0]
