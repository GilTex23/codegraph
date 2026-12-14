"""Build-local source and Python and TypeScript syntax trees shared across passes."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from pathlib import Path

from ..config import ConfigError


@dataclass
class Snapshot:
    sources: dict[Path, str]
    aliases: dict[Path, str]
    trees: dict[str, ast.Module] = field(default_factory=dict)
    ts_budget: int = 0
    ts_trees: dict[str, tuple[object, bytes]] = field(default_factory=dict)


current: ContextVar[Snapshot | None] = ContextVar("build_snapshot", default=None)


@contextmanager
def activate(files, aliases, *, bridge=False):
    # Bound retained Tree-sitter input. The native trees can be much larger.
    snapshot = Snapshot(
        {f.abs_path: f.content for f in files}, aliases, ts_budget=4 * 1024 * 1024 if bridge else 0
    )
    token = current.set(snapshot)
    try:
        yield
    finally:
        current.reset(token)


def python_tree(source: str, filename: str) -> ast.Module:
    snapshot = current.get()
    if snapshot is None:
        return ast.parse(source, filename=filename)
    if filename not in snapshot.trees:
        snapshot.trees[filename] = ast.parse(source, filename=filename)
    return snapshot.trees[filename]


def typescript_tree(path: str | None, source: str, language: str):
    """Reuse the repaired byte buffer together with its tree for this file."""
    from .ts_parser import parse_tree

    snap = current.get()
    if path and snap and path in snap.ts_trees:
        return snap.ts_trees[path]
    result = parse_tree(
        "tsx" if language in {"javascript", "jsx"} else language, source.encode("utf-8")
    )
    if path and snap and snap.ts_budget >= len(result[1]):
        snap.ts_trees[path] = result
        snap.ts_budget -= len(result[1])
    return result


def alias_sources(root, paths):
    dirs = set()
    for path in paths:
        for directory in (root / path).parents:
            if not directory.is_relative_to(root) or directory in dirs:
                break
            dirs.add(directory)
    result = {}
    for candidate in sorted(p for directory in dirs for p in directory.glob("tsconfig*.json")):
        try:
            result[candidate] = candidate.read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            continue
    return result


EXTRAS = {
    "typescript": ("tree_sitter", "tree_sitter_typescript"),
    "php": ("tree_sitter", "tree_sitter_php"),
    "deployment": ("yaml",),
    "semantic": ("jedi",),
    "mcp": ("mcp",),
}


def require(extra):
    for package in EXTRAS[extra]:
        if find_spec(package) is None:
            raise ConfigError(
                f"Missing {package}. Install codegraph[{extra}] in the tool environment."
            )


def inputs(config, files):
    languages = {f.language for f in files}
    ts = [f.path for f in files if f.language in ("typescript", "tsx", "javascript", "jsx")]
    aliases = alias_sources(config.root, ts)
    if ts:
        require("typescript")
    if "php" in languages:
        require("php")
    if "compose" in languages:
        require("deployment")
    if config.index.python_semantics:
        require("semantic")
    versions = {}
    for name in ("tree-sitter", "tree-sitter-typescript", "tree-sitter-php", "PyYAML", "jedi"):
        with suppress(PackageNotFoundError):
            versions[name] = version(name)
    parser_key = json.dumps([sys.version, versions], sort_keys=True)
    payload = [
        str(config.root),
        asdict(config.index),
        asdict(config.bridge),
        [(str(path), text) for path, text in aliases.items()],
        parser_key,
    ]
    settings_key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    payload = [settings_key, [(f.path, f.content_hash, f.language) for f in files]]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return digest, aliases, parser_key, settings_key
