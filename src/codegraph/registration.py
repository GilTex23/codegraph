"""Inspect and repair only the Codegraph paths in existing client settings."""

import json
import re
import shutil
import tomllib
from pathlib import Path

from . import __version__
from .config import Config, ConfigError
from .init_project import CODEX_TABLE, SERVER_TOOLS, codegraph_executable, shared_executable


def _patch_codex(text, expected):
    # Only edit the three path settings of an ordinary generated table.
    # Parse the result again to reject unusual TOML layouts safely.
    original = tomllib.loads(text)
    target = original["mcp_servers"]["codegraph"]
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.strip() == f"[{CODEX_TABLE}]"), None)
    if start is None:
        raise ConfigError("Unsupported Codex table layout. Left unchanged.")
    i = start + 1
    while i < len(lines) and not lines[i].lstrip().startswith("["):
        found = re.match(r"\s*(command|args|cwd)\s*=", lines[i])
        if found:
            end = i + 1
            while True:
                try:
                    tomllib.loads("".join(lines[i:end]))
                    break
                except tomllib.TOMLDecodeError:
                    if end >= len(lines):
                        raise ConfigError("Cannot safely update Codex settings") from None
                    end += 1
            del lines[i:end]
        else:
            i += 1
    lines.insert(
        start + 1,
        "".join(
            f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in expected.items()
        ),
    )
    target.update(expected)
    updated = "".join(lines)
    if tomllib.loads(updated) != original:
        raise ConfigError("Cannot safely update Codex settings")
    return updated


def _add_tools(text, missing):
    expected = tomllib.loads(text)
    tools = expected["mcp_servers"]["codegraph"].setdefault("tools", {})
    for tool in missing:
        tools[tool] = {"approval_mode": "approve"}
        text += f'\n[{CODEX_TABLE}.tools.{tool}]\napproval_mode = "approve"\n'
    try:
        if tomllib.loads(text) == expected:
            return text
    except tomllib.TOMLDecodeError:
        pass
    raise ConfigError("Cannot safely extend Codex tools. Check inline or custom tables.")


def plan_registrations(config: Config, *, migrate=False, upgrade=False, dry_run=False):
    if not config.source:
        raise ConfigError("No project configuration. Run codegraph init first.")
    root = config.source.resolve().parent
    command = codegraph_executable()
    print(f"Codegraph {__version__}  {command}\nProject: {config.root}")
    if not Path(command).is_file():
        raise ConfigError("Missing codegraph executable. Run the installer again.")
    current = shutil.which("codegraph")
    if current and Path(current) != Path(command):
        launcher = (
            Path(command).parent.parent.parent
            / "bin"
            / ("codegraph.cmd" if Path(command).suffix == ".exe" else "codegraph")
        )
        if Path(current) != launcher:
            print(f"Warning: {current} precedes this installation. Use {command} explicitly.")
    shared = shared_executable()
    local_command = False
    for folder in (".venv", "venv"):
        local = (
            root
            / folder
            / ("Scripts/codegraph.exe" if Path(command).suffix == ".exe" else "bin/codegraph")
        )
        if local.is_file() and local != shared:
            print(f"Warning: activating {folder} can select {local}.")
            if shared:
                print(f"Run {shared} explicitly.")
            elif migrate and Path(command) == local:
                local_command = True
    expected = {"command": command, "args": ["serve", "--config", str(config.source.resolve())]}
    changed = []
    clients = []
    for name, file, key in (
        ("Codex", root / ".codex/config.toml", "mcp_servers"),
        ("Claude", root / ".mcp.json", "mcpServers"),
    ):
        if not file.exists():
            continue
        text = file.read_text(encoding="utf-8")
        try:
            settings = (tomllib.loads if name == "Codex" else json.loads)(text)
            entry = settings.get(key, {}).get("codegraph")
        except (ValueError, AttributeError) as exc:
            raise ConfigError(f"Cannot parse {file}: {exc}") from exc
        if entry is None:
            continue
        if not isinstance(entry, dict) or "url" in entry or entry.get("type", "stdio") != "stdio":
            raise ConfigError(f"Unsupported Codegraph registration in {file}")
        if local_command:
            message = "Install the shared command before migrating a project-local installation."
            if not dry_run:
                raise ConfigError(message)
            print(f"Warning: {message}")
        clients.append(name.lower())
        desired = expected.copy()
        args = entry.get("args")
        if isinstance(args, list) and args[:1] == ["serve"]:
            updated = list(args)
            if "--config" in args and args.index("--config") + 1 == len(args):
                updated.append(str(config.source.resolve()))
            elif "--config" in args:
                updated[args.index("--config") + 1] = str(config.source.resolve())
            elif any(isinstance(v, str) and v.startswith("--config=") for v in args):
                updated = [
                    f"--config={config.source.resolve()}"
                    if isinstance(v, str) and v.startswith("--config=")
                    else v
                    for v in args
                ]
            else:
                updated.extend(["--config", str(config.source.resolve())])
            desired["args"] = updated
        if name == "Codex" or "cwd" in entry:
            desired["cwd"] = str(root)
        missing = []
        if name == "Codex":
            tools = entry.get("tools", {})
            allowed = entry.get("enabled_tools", SERVER_TOOLS)
            disabled = entry.get("disabled_tools", [])
            if (
                not isinstance(tools, dict)
                or not isinstance(allowed, (list, tuple))
                or not isinstance(disabled, list)
            ):
                raise ConfigError(f"Unsupported Codex tool settings in {file}")
            missing = [
                t for t in SERVER_TOOLS if t not in tools and t in allowed and t not in disabled
            ]
            if missing:
                action = (
                    "add read-only tool settings" if upgrade else "no explicit tool settings for"
                )
                print(f"{name}: {action} {', '.join(missing)}")
        diff = [k for k, v in desired.items() if entry.get(k) != v]
        if not diff:
            print(f"{name}: paths OK")
            if not (upgrade and missing):
                continue
        else:
            print(f"{name}: mismatched {', '.join(diff)} in {file}")
        if migrate:
            if name == "Codex":
                new = _patch_codex(text, desired) if diff else text
                if upgrade and missing:
                    new = _add_tools(new, missing)
            else:
                entry.update(desired)
                new = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
            changed.append((file, new))
        else:
            changed.append((file, None))
    if not clients:
        print("No client registrations found. Use codegraph init to add clients.")
    return clients, changed


def registrations(config: Config, migrate=False):
    _, changed = plan_registrations(config, migrate=migrate)
    root = config.source.resolve().parent
    if migrate:
        for path, _ in changed:
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ConfigError(f"Cannot migrate a linked client file: {path}")
        for path, content in changed:
            path.write_text(content, encoding="utf-8", newline="\n")
            print(f"Updated {path}")
        if changed:
            print("Restart the agent to reconnect.")
    elif changed:
        print("Run codegraph migrate from the shared installation to repair paths.")
        return False
    return True
