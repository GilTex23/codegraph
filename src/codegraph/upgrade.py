"""Upgrade project files in place. Never run pip or edit the Git index."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import tomllib
from pathlib import Path

from . import instructions
from .config import CONFIG_FILENAME, CONFIG_VERSION, Config, ConfigError, config_from_data
from .init_project import gitignore_entries, plan_gitignore
from .registration import plan_registrations


def _header(text, section):
    return re.search(rf"(?m)^[ \t]*\[\s*{section}\s*\][ \t]*(?:#.*)?$", text)


def upgrade_config(text: str, path: Path, *, keep_languages: bool):
    """Edit only known fields. Validate the entire parsed result against the intended change."""
    data = tomllib.loads(text)
    project = data.setdefault("project", {})
    version = project.get("config_version", 0)
    if version == CONFIG_VERSION:
        return text, config_from_data(data, path)

    # v1 introduced JS/JSX alongside the existing TS grammar. This is a one-time
    # migration so that a later deliberate opt-out survives subsequent upgrades.
    languages = data.get("index", {}).get("languages", [])
    if not keep_languages and "typescript" in languages and "javascript" not in languages:
        header = _header(text, "index")
        match = (
            re.search(r"(?m)^[ \t]*languages\s*=\s*\[", text[header.end() :]) if header else None
        )
        if not match:
            raise ConfigError("Cannot safely edit index.languages. Use --keep-languages.")
        start = header.end() + match.end()
        # Insert a new first item without reformatting a multiline list or losing comments.
        separator = "" if text[start : start + 1].isspace() else " "
        text = text[:start] + '"javascript",' + separator + text[start:]
        languages.insert(0, "javascript")
        print("  index.languages + javascript")

    defaults = {
        "project": {"config_version": CONFIG_VERSION},
        "index": {"python_semantics": False, "python_interpreter": ""},
        "server": {"record_usage": True},
    }
    bridge = data.get("bridge", {})
    if bridge.get("enabled") and bridge.get("backend_framework", "fastapi") == "fastapi":
        defaults["bridge"] = {"frontend_base_path": ""}

    for section, values in defaults.items():
        table = data.setdefault(section, {})
        lines = []
        for key, value in values.items():
            if key in table:
                if key != "config_version":
                    continue
                text = re.sub(
                    r"(?m)^([ \t]*config_version\s*=\s*)0\b", rf"\g<1>{value}", text, count=1
                )
            else:
                lines.append(f"{key} = {json.dumps(value)}")
            table[key] = value
            print(f"  {section}.{key} = {json.dumps(value)}")
        if not lines:
            continue
        header = _header(text, section)
        if header is None:
            text += f"\n[{section}]\n" + "\n".join(lines) + "\n"
        else:
            text = text[: header.end()] + "\n" + "\n".join(lines) + text[header.end() :]

    try:
        if tomllib.loads(text) == data:
            return text, config_from_data(data, path)
    except tomllib.TOMLDecodeError:
        pass
    raise ConfigError(f"Cannot safely upgrade {path.name}. Use standard TOML section headers.")


def _check_path(root, path):
    if (
        path.is_symlink()
        or path.resolve() != path.absolute()
        or not path.resolve().is_relative_to(root)
    ):
        raise ConfigError(f"Cannot upgrade a linked file: {path}")


def _replace(path, content):
    """Replace each file atomically, retaining its line endings and permissions."""
    existing = path.read_bytes() if path.exists() else b""
    newline = "\r\n" if b"\r\n" in existing else "\n"
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(content.replace("\n", newline).encode("utf-8"))
        if path.exists():
            temp.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def upgrade_project(
    config: Config,
    *,
    dry_run=False,
    build_index=True,
    update_gitignore=True,
    share_config=False,
    refresh_instructions=True,
    keep_languages=False,
):
    if not config.source:
        raise ConfigError("No project configuration. Run codegraph init first.")
    root = config.source.parent.resolve()
    source = root / config.source.name
    _check_path(root, source)
    if dry_run:
        print("Dry run. No files will be written.")
    print(f"Project settings: {source}")
    original = source.read_text(encoding="utf-8")
    updated, config = upgrade_config(original, source, keep_languages=keep_languages)
    clients, changes = plan_registrations(config, migrate=True, upgrade=True, dry_run=dry_run)
    if original != updated:
        changes.append((source, updated))

    if update_gitignore:
        entries = gitignore_entries(
            clients, share_config=share_config or source.name != CONFIG_FILENAME
        )
        notes = []
        missing, extra = plan_gitignore(root, entries, notes)
        for note in notes:
            print(f"Warning: {note}")
        if missing:
            print(f"  .gitignore + {', '.join(missing)}")
            ignore = root / ".gitignore"
            current = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
            changes.append((ignore, current + extra))

    managed = {}
    if refresh_instructions:
        for name in instructions.AGENT_FILES:
            path = root / name
            if not path.is_file():
                continue
            existing = path.read_text(encoding="utf-8")
            start, end = instructions.MARKER_START, instructions.MARKER_END
            if start not in existing and end not in existing:
                continue
            if (
                existing.count(start) != 1
                or existing.count(end) != 1
                or existing.index(start) > existing.index(end)
            ):
                raise ConfigError(
                    f"Invalid Codegraph markers in {name}. Check them or use --no-instructions."
                )
            _check_path(root, path)
            managed[path] = existing

    for path, _ in changes:
        _check_path(root, path)
        if dry_run:
            print(f"Update {path.relative_to(root)}")
    if dry_run:
        if build_index:
            print("Refresh the index")
        for path in managed:
            print(f"Refresh generated block in {path.name}")
        return

    # A build can take several seconds. Avoid overwriting edits made in that interval.
    originals = {
        path: path.read_bytes() if path.exists() else None
        for path in [*(p for p, _ in changes), *managed]
    }

    # Build with the validated settings first, so missing parsers cannot leave
    # a partially migrated configuration.
    if build_index:
        from .indexer import build

        print(build(config).render())
    if managed:
        block = instructions.render(config)
        for path, existing in managed.items():
            head = existing[: existing.index(instructions.MARKER_START)]
            tail = existing[
                existing.index(instructions.MARKER_END) + len(instructions.MARKER_END) :
            ]
            new = head + block.rstrip("\n") + tail
            if existing != new:
                changes.append((path, new))
    for path, before in originals.items():
        _check_path(root, path)
        if (path.read_bytes() if path.exists() else None) != before:
            raise ConfigError(f"{path} changed during upgrade. Check your edits and retry.")
    for path, content in changes:
        _replace(path, content)
        print(f"Updated {path.relative_to(root)}")
    if not changes:
        print("Project settings already up to date.")
    if not build_index:
        print("Run codegraph build to refresh the index.")
    if clients:
        print("Restart the agent to reconnect.")
