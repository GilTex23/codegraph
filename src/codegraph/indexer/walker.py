"""File discovery, filtering and hashing.

Cross-platform rules enforced here, because everything downstream depends on
them:

* every path stored anywhere is relative to ``project.root`` and uses ``/``;
* files are read as UTF-8 explicitly with universal newlines, so a CRLF file
  and an LF file with the same content hash identically and report the same
  line numbers the editor shows;
* ignore patterns are matched against the POSIX form of the relative path.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

# extension -> value stored in files.language
LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".php": "php",
    ".sh": "shell",
    ".service": "systemd",
    ".socket": "systemd",
    ".timer": "systemd",
}

DEPLOYMENT_LANGUAGES = frozenset({"shell", "systemd", "compose", "dockerfile"})
COMPOSE_FILENAMES = {
    f"{stem}.{suffix}"
    for stem in ("compose", "compose.override", "docker-compose", "docker-compose.override")
    for suffix in ("yaml", "yml")
}


def file_language(path: Path) -> str:
    name = path.name.lower()
    if name in COMPOSE_FILENAMES:
        return "compose"
    if name == "dockerfile" or (
        name.startswith("dockerfile.") and not name.endswith(".dockerignore")
    ):
        return "dockerfile"
    return LANGUAGE_BY_SUFFIX.get(path.suffix.lower(), "")


@dataclass(slots=True)
class DiscoveredFile:
    """One candidate file, already read and hashed."""

    path: str  # relative to root, POSIX separators
    abs_path: Path
    language: str
    content: str  # newline-normalised
    content_hash: str
    size_bytes: int


@dataclass(slots=True)
class SkippedFile:
    path: str
    reason: str


def rel_posix(path: Path, root: Path) -> str:
    """Path relative to ``root``, always with forward slashes."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        pass
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return Path(os.path.relpath(path, root)).as_posix()


def compile_ignore(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    """Translate gitignore-ish globs into regexes matched against POSIX paths."""
    return [re.compile(_glob_to_regex(pattern)) for pattern in patterns]


def _glob_to_regex(pattern: str) -> str:
    pattern = pattern.replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    if pattern.endswith("/"):
        pattern += "**"
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        char = pattern[i]
        if char == "*":
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern.startswith("**", i):
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if char == "?":
            out.append("[^/]")
            i += 1
            continue
        out.append(re.escape(char))
        i += 1
    return "^" + "".join(out) + "$"


def is_ignored(rel_path: str, patterns: list[re.Pattern[str]]) -> bool:
    return any(pattern.match(rel_path) for pattern in patterns)


def normalize_text(raw: str) -> str:
    """Collapse CRLF/CR to LF so hashes and line numbers are platform-stable."""
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_source(path: Path) -> str:
    """Read a source file as UTF-8 with normalised newlines.

    ``newline=""`` plus an explicit normalisation keeps the behaviour identical
    on Windows and Linux; undecodable bytes are replaced rather than raising,
    so one broken file cannot abort a build.
    """
    from .snapshot import current

    snapshot = current.get()
    if snapshot and path in snapshot.sources:
        return snapshot.sources[path]
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        return normalize_text(handle.read())


def _include_roots(root: Path, include: Iterable[str]) -> list[Path]:
    roots: list[Path] = []
    for entry in include:
        candidate = (root / entry).resolve() if not Path(entry).is_absolute() else Path(entry)
        if candidate.exists():
            roots.append(candidate)
    return roots


def source_paths(
    root: Path, include: Iterable[str], languages: Iterable[str], exclude: Iterable[str]
) -> Iterator[Path]:
    """Discover sources in a working tree or fall back to a filesystem walk."""
    roots = _include_roots(root, include)
    selected = set(languages)
    if "typescript" in selected:
        selected.add("tsx")
    if "javascript" in selected:
        selected.add("jsx")
    if "deployment" in selected:
        selected.update(DEPLOYMENT_LANGUAGES)
    patterns = compile_ignore(exclude)
    git_paths = _git_paths(root)
    if git_paths is not None:
        for relative in git_paths:
            path = root / relative
            if file_language(path) not in selected:
                continue
            if not any(path == start or path.is_relative_to(start) for start in roots):
                continue
            if is_ignored(relative, patterns) or any(
                is_ignored(parent.as_posix(), patterns)
                for parent in Path(relative).parents
                if parent != Path(".")
            ):
                continue
            if path.is_file():
                yield path
        roots = [start for start in roots if not start.is_relative_to(root)]
    for start in roots:
        yield from _iter_candidates(start, root, patterns, selected)


def _git_paths(root: Path) -> list[str] | None:
    # Git supplies its own nested ignores, negations, and local excludes.
    # Keep tracked files even when a later ignore rule matches them.
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    return sorted(set(result.stdout.split("\0")) - {""})


def walk(
    root: Path,
    include: Iterable[str],
    languages: Iterable[str],
    exclude: Iterable[str],
    max_file_size_kb: int = 512,
) -> tuple[list[DiscoveredFile], list[SkippedFile]]:
    """Discover, read and hash every indexable file.

    Returns the files plus the ones deliberately skipped (too large, unreadable).
    """
    root = root.resolve()
    max_bytes = max_file_size_kb * 1024

    found: dict[str, DiscoveredFile] = {}
    skipped: list[SkippedFile] = []

    for abs_path in source_paths(root, include, languages, exclude):
        rel = rel_posix(abs_path, root)
        if rel in found:
            continue
        try:
            stat = abs_path.stat()
        except OSError as exc:
            skipped.append(SkippedFile(rel, f"cannot stat: {exc}"))
            continue
        if stat.st_size > max_bytes:
            skipped.append(
                SkippedFile(rel, f"larger than max_file_size_kb ({stat.st_size // 1024} KB)")
            )
            continue
        try:
            content = read_source(abs_path)
        except OSError as exc:
            skipped.append(SkippedFile(rel, f"cannot read: {exc}"))
            continue
        found[rel] = DiscoveredFile(
            path=rel,
            abs_path=abs_path,
            language=file_language(abs_path),
            content=content,
            content_hash=hash_text(content),
            size_bytes=len(content.encode("utf-8")),
        )

    return sorted(found.values(), key=lambda f: f.path), skipped


def _iter_candidates(
    start: Path,
    root: Path,
    patterns: list[re.Pattern[str]],
    languages: set[str],
) -> Iterator[Path]:
    if start.is_file():
        if file_language(start) in languages and not is_ignored(rel_posix(start, root), patterns):
            yield start
        return

    for dirpath, dirnames, filenames in os.walk(start):
        current = Path(dirpath)
        # Prune ignored directories in place so os.walk never descends into them.
        kept: list[str] = []
        for name in dirnames:
            rel_dir = rel_posix(current / name, root)
            if is_ignored(rel_dir, patterns) or is_ignored(rel_dir + "/", patterns):
                continue
            kept.append(name)
        dirnames[:] = kept

        for name in filenames:
            file_path = current / name
            if file_language(file_path) not in languages:
                continue
            if is_ignored(rel_posix(file_path, root), patterns):
                continue
            yield file_path
