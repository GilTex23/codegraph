"""``codegraph init`` -- set a project up for indexing.

Everything here writes into the *indexed* project, which the indexer itself
never does. That is the point of a separate, explicitly invoked command: a
build must stay read-only and predictable, while setup is a deliberate act the
user asked for. Nothing is overwritten without ``--force``.

Detection is deliberately shallow and explainable -- it reports what it found
so a wrong guess is obvious and easy to correct by hand.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .config import CONFIG_FILENAME, CONFIG_VERSION, DEFAULT_EXCLUDE, KNOWN_LANGUAGES
from .indexer.walker import DEPLOYMENT_LANGUAGES, file_language, rel_posix, source_paths

MAX_SCANNED_FILES = 20000
FASTAPI_MARKERS = ("from fastapi", "import fastapi", "APIRouter(")
WORDPRESS_MARKERS = ("add_action(", "add_filter(", "get_template_part(", "wp_enqueue_")
API_DIR_NAMES = ("api", "services", "client", "clients")

GITIGNORE_HEADER = "# codegraph index"

# Agent clients init can register the MCP server with.
CLIENTS = ("claude", "codex")

SERVER_NAME = "codegraph"

CODEX_DIR = ".codex"
CODEX_CONFIG = "config.toml"
CODEX_TABLE = f"mcp_servers.{SERVER_NAME}"
CODEX_STARTUP_TIMEOUT_SEC = 30

MCP_JSON = ".mcp.json"
CLAUDE_DIR = ".claude"
CLAUDE_SETTINGS = "settings.local.json"

# Only read-only tools are pre-approved. The client must handle approval for writes.
SERVER_TOOLS = (
    "context",
    "get_index_status",
    "search_symbol",
    "get_definition",
    "get_callers",
    "get_callees",
    "get_file_outline",
    "get_directory_outline",
    "get_change_impact",
    "get_imports",
    "get_neighbors",
    "get_project_overview",
    "get_domain_slice",
    "trace_endpoint",
    "trace_operation",
    "trace_field",
)


@dataclass(slots=True)
class Detected:
    """What the scan believes the project looks like."""

    python_roots: list[str] = field(default_factory=list)
    ts_roots: list[str] = field(default_factory=list)
    php_roots: list[str] = field(default_factory=list)
    deployment_roots: list[str] = field(default_factory=list)
    fastapi: bool = False
    wordpress: bool = False
    frontend_api_dir: str | None = None
    python_files: int = 0
    ts_files: int = 0
    js_files: int = 0
    php_files: int = 0

    @property
    def languages(self) -> list[str]:
        languages = []
        if self.python_files:
            languages.append("python")
        if self.ts_files:
            languages.append("typescript")
        if self.js_files:
            languages.append("javascript")
        if self.php_files:
            languages.append("php")
        if self.deployment_roots:
            languages.append("deployment")
        return languages or ["python", "typescript"]

    @property
    def include(self) -> list[str]:
        roots = [*self.python_roots, *self.ts_roots, *self.php_roots, *self.deployment_roots]
        return sorted(dict.fromkeys(roots)) or ["."]

    @property
    def framework(self) -> str | None:
        """The bridge pack that fits, if any: only one runs per project."""
        if self.wordpress:
            return "wordpress"
        if self.fastapi:
            return "fastapi"
        return None


@dataclass(slots=True)
class ClientResult:
    """Outcome of writing one file on one agent client's behalf."""

    name: str
    path: Path
    written: bool = False
    already_present: bool = False
    # What the file does, for the report: a client can need more than
    # registration -- Claude Code also has to be told the server is approved.
    label: str = "registered"


@dataclass(slots=True)
class InitResult:
    config_path: Path
    config_written: bool
    detected: Detected
    gitignore_path: Path | None = None
    gitignore_added: list[str] = field(default_factory=list)
    clients: list[ClientResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def detect(root: Path) -> Detected:
    """Guess include directories, languages and whether the bridge applies."""
    root = root.resolve()
    found = Detected()
    python_paths: list[str] = []
    ts_paths: list[str] = []
    php_paths: list[str] = []
    deployment_paths: list[str] = []
    for scanned, path in enumerate(source_paths(root, ["."], KNOWN_LANGUAGES, DEFAULT_EXCLUDE)):
        if scanned == MAX_SCANNED_FILES:
            break
        relative = rel_posix(path, root)
        suffix = path.suffix.lower()
        if suffix in (".py", ".pyi"):
            python_paths.append(relative)
            if not found.fastapi and _mentions_fastapi(path):
                found.fastapi = True
        elif file_language(path) in ("typescript", "tsx", "javascript", "jsx"):
            ts_paths.append(relative)
            if file_language(path) in ("javascript", "jsx"):
                found.js_files += 1
        elif suffix == ".php":
            php_paths.append(relative)
            if not found.wordpress and _mentions(path, WORDPRESS_MARKERS):
                found.wordpress = True
        elif file_language(path) in DEPLOYMENT_LANGUAGES:
            deployment_paths.append(relative)

    found.python_files = len(python_paths)
    found.ts_files = len(ts_paths) - found.js_files
    found.php_files = len(php_paths)
    found.python_roots = _source_roots(python_paths, root)
    found.ts_roots = _source_roots(ts_paths, root)
    found.php_roots = _source_roots(php_paths, root)
    found.deployment_roots = sorted(
        {path.split("/", 1)[0] + "/" if "/" in path else path for path in deployment_paths}
    )
    found.frontend_api_dir = _api_dir(found.ts_roots, root)
    return found


def _mentions(path: Path, markers: tuple[str, ...]) -> bool:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return any(marker in head for marker in markers)


def _mentions_fastapi(path: Path) -> bool:
    return _mentions(path, FASTAPI_MARKERS)


def _source_roots(paths: list[str], root: Path) -> list[str]:
    """Shallowest directories that contain the sources, narrowed to ``src/``.

    ``frontend/src/pages/x.tsx`` yields ``frontend/src/`` rather than
    ``frontend/``, so build output and tooling next to it stay out.  The
    majority decides rather than every file: a frontend package almost always
    keeps a ``vite.config.ts`` beside ``src/``, and one such file should not
    widen the whole include.
    """
    if not paths:
        return []
    tops: dict[str, list[str]] = {}
    for relative in paths:
        top = relative.split("/", 1)[0] if "/" in relative else "."
        tops.setdefault(top, []).append(relative)

    roots: list[str] = []
    for top, members in sorted(tops.items()):
        if top == ".":
            return ["."]
        prefix = f"{top}/src/"
        inside = sum(1 for member in members if member.startswith(prefix))
        if (root / top / "src").is_dir() and inside * 2 > len(members):
            roots.append(prefix)
        else:
            roots.append(f"{top}/")
    return roots


def _api_dir(ts_roots: list[str], root: Path) -> str | None:
    """Find a conventional API directory or single-file client."""
    for ts_root in ts_roots:
        base = ts_root.rstrip("/")
        for parent in (base, f"{base}/src"):
            for name in API_DIR_NAMES:
                if (root / parent / name).is_dir():
                    return (Path(parent) / name).as_posix() + "/"
            for name in ("api.ts", "api.tsx", "api.js", "api.jsx", "api.mjs", "api.cjs"):
                if (root / parent / name).is_file():
                    return (Path(parent) / name).as_posix()
    return None


def render_config(detected: Detected) -> str:
    """The ``.codegraph.toml`` text for a detected layout."""
    include = "\n".join(f'    "{entry}",' for entry in detected.include)
    languages = ", ".join(f'"{name}"' for name in detected.languages)
    exclude = "\n".join(f'    "{pattern}",' for pattern in DEFAULT_EXCLUDE)

    framework = detected.framework
    bridge_enabled = "true" if framework else "false"
    # Only the fastapi pack reads frontend_api_dir; emitting it for wordpress
    # would be a dead setting inviting someone to wonder what it does.
    api_dir_line = ""
    if framework == "fastapi":
        api_dir_line = '\nfrontend_base_path = ""'
        if detected.frontend_api_dir:
            api_dir_line += f'\nfrontend_api_dir = "{detected.frontend_api_dir}"'

    return f"""\
# Written by `codegraph init`. Edit freely.
[project]
config_version = {CONFIG_VERSION}
root = "."
db_path = ".codegraph/graph.db"

[index]
include = [
{include}
]
languages = [{languages}]
exclude = [
{exclude}
]
max_file_size_kb = 512
python_semantics = false
python_interpreter = ""

[server]
max_results = 50
snippet_max_lines = 40
record_usage = true

# Reconstructs the links the language cannot express -- HTTP routes for
# fastapi, hooks and template parts for wordpress.
[bridge]
enabled = {bridge_enabled}
backend_framework = "{framework or "fastapi"}"{api_dir_line}
"""


def init_project(
    root: Path,
    *,
    force: bool = False,
    update_gitignore: bool = True,
    share_config: bool = False,
    clients: Sequence[str] | None = None,
) -> InitResult:
    """Write the config, ignore the index, and register the MCP server.

    ``clients`` selects which agents to register with; ``None`` means all of
    them, an empty sequence means none.
    """
    root = root.resolve()
    detected = detect(root)
    config_path = root / CONFIG_FILENAME
    wanted = list(CLIENTS) if clients is None else [c for c in CLIENTS if c in clients]

    result = InitResult(config_path=config_path, config_written=False, detected=detected)

    if config_path.exists() and not force:
        result.notes.append(
            f"{CONFIG_FILENAME} already exists; left untouched (--force to replace)"
        )
    else:
        config_path.write_text(render_config(detected), encoding="utf-8", newline="\n")
        result.config_written = True

    if "claude" in wanted:
        _apply_claude(root, config_path, force, result)
    if "codex" in wanted:
        _apply_codex(root, config_path, force, result)

    if update_gitignore:
        _apply_gitignore(root, gitignore_entries(wanted, share_config=share_config), result)

    if detected.framework is None:
        result.notes.append("no supported framework found; [bridge] left disabled")
    elif detected.framework == "fastapi" and not detected.frontend_api_dir:
        result.notes.append("no frontend API client found; FastAPI handler indexing is enabled")
    return result


def gitignore_entries(clients: Sequence[str], *, share_config=False) -> list[str]:
    """What this run produced that must not reach version control.

    Project settings can contain local paths. Both client configs pin absolute paths to one
    machine's interpreter and checkout -- they name the executable that ran
    ``init`` -- and ``.claude/settings.local.json`` additionally records one
    user's approval of a server the rest of the team may not want.
    """
    entries = [".codegraph/"]
    if not share_config:
        entries.append(CONFIG_FILENAME)
    if "codex" in clients:
        entries.append(f"{CODEX_DIR}/")
    if "claude" in clients:
        entries.append(MCP_JSON)
        entries.append(f"{CLAUDE_DIR}/")
    return entries


# --------------------------------------------------------------------- ignore


def plan_gitignore(root: Path, entries: Sequence[str], notes: list[str]):
    """Return missing patterns and the text to append without touching Git's index."""
    gitignore = root / ".gitignore"
    if gitignore.is_symlink():
        raise OSError("Cannot update a linked .gitignore")
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--", *entries],
            cwd=root,
            capture_output=True,
            timeout=10,
        )
        tracked = (
            result.stdout.decode("utf-8", errors="replace").split("\0")
            if not result.returncode
            else None
        )
    except (OSError, subprocess.TimeoutExpired):
        tracked = None
    if tracked is not None:
        for entry in entries:
            if any(
                path == entry or (entry.endswith("/") and path.startswith(entry))
                for path in tracked
            ):
                notes.append(f"{entry} already tracked by Git. Ignore rules do not untrack files.")
    if not gitignore.exists() and tracked is None:
        notes.append(
            f"no .gitignore here; keep {', '.join(entries)} out of version control yourself"
        )
        return [], ""
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    lines = existing.splitlines()
    missing = [entry for entry in entries if not _is_ignored_already(entry, lines)]
    if not missing:
        return [], ""
    separator = "" if not existing else "\n" if existing.endswith("\n") else "\n\n"
    heading = "" if GITIGNORE_HEADER in lines else f"{GITIGNORE_HEADER}\n"
    return missing, separator + heading + "\n".join(missing) + "\n"


def _apply_gitignore(root: Path, entries: Sequence[str], result: InitResult) -> None:
    gitignore = root / ".gitignore"
    try:
        missing, extra = plan_gitignore(root, entries, result.notes)
        if extra:
            with open(gitignore, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(extra)
            result.gitignore_added = missing
        if gitignore.exists():
            result.gitignore_path = gitignore
    except (OSError, UnicodeError) as error:
        result.notes.append(f".gitignore could not be updated: {error}")


def _is_ignored_already(entry: str, lines: Iterable[str]) -> bool:
    """Whether a .gitignore line already covers this path.

    A directory line covers everything beneath it: a project that ignores
    ``.claude/`` needs no second line for ``.claude/settings.local.json``.
    The last matching literal rule wins.
    """
    target = entry.strip().strip("/")
    covered = False
    for line in lines:
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        negative = pattern.startswith("!")
        pattern = pattern.removeprefix("!").strip("/")
        if not pattern:
            continue
        if target == pattern or target.startswith(f"{pattern}/"):
            covered = not negative
    return covered


# --------------------------------------------------------------------- clients


def _apply_claude(root: Path, config_path: Path, force: bool, result: InitResult) -> None:
    """Register the server in project-scoped .mcp.json, which Claude Code reads.

    Every path is absolute and ``command`` names the executable that ran
    ``init``, for the same reason the Codex entry does: a desktop app launches
    the server with the system PATH and knows nothing about the virtualenv
    codegraph was installed into, so a bare ``codegraph`` is simply not found
    and the server dies before it can say why. That pins the file to one
    machine, which is why ``init`` gitignores it.
    """
    mcp_path = root / MCP_JSON
    client = ClientResult(name="claude", path=mcp_path)
    result.clients.append(client)

    entry = {
        "type": "stdio",
        "command": codegraph_executable(),
        "args": ["serve", "--config", str(config_path)],
    }

    if mcp_path.exists():
        try:
            data = json.loads(mcp_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            result.notes.append(f"{MCP_JSON} exists but could not be parsed ({error}); left alone")
            return
        if not isinstance(data, dict):
            result.notes.append(f"{MCP_JSON} has an unexpected shape; left alone")
            return
        servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            result.notes.append(f"{MCP_JSON} has an unexpected shape; left alone")
            return
        if SERVER_NAME in servers and not force:
            client.already_present = True
            if servers[SERVER_NAME] != entry:
                # Most often an entry from an older codegraph, naming a bare
                # `codegraph` that this machine cannot resolve. Saying nothing
                # would leave a registration that looks done and never starts.
                result.notes.append(
                    f"{MCP_JSON} lists codegraph with different settings; --force refreshes it "
                    f"(and rewrites {CONFIG_FILENAME})"
                )
            _apply_claude_settings(root, result)
            return
        # --force refreshes an entry whose paths a moved venv or checkout has
        # invalidated -- the same reason it refreshes the Codex table.
        servers[SERVER_NAME] = entry
    else:
        data = {"mcpServers": {SERVER_NAME: entry}}

    try:
        mcp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    except OSError as error:
        result.notes.append(f"{MCP_JSON} could not be written: {error}")
        return
    client.written = True
    _apply_claude_settings(root, result)


def _apply_claude_settings(root: Path, result: InitResult) -> None:
    """Approve the server up front in .claude/settings.local.json.

    A server declared in ``.mcp.json`` does not load until the user approves
    it, and an unanswered prompt looks exactly like a working setup: the agent
    reads files instead and never mentions the graph. ``enabledMcpjsonServers``
    is that answer in written form. It belongs in the *local* settings file
    because it is one user's decision about one machine's checkout -- the same
    reason ``.mcp.json`` itself is no longer shareable.
    """
    settings_path = root / CLAUDE_DIR / CLAUDE_SETTINGS
    client = ClientResult(name="claude", path=settings_path, label="approved")
    result.clients.append(client)
    where = f"{CLAUDE_DIR}/{CLAUDE_SETTINGS}"

    data: dict = {}
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            result.notes.append(f"{where} could not be parsed ({error}); left alone")
            return
        if not isinstance(data, dict):
            result.notes.append(f"{where} has an unexpected shape; left alone")
            return

    enabled = data.get("enabledMcpjsonServers", [])
    disabled = data.get("disabledMcpjsonServers", [])
    if not isinstance(enabled, list) or not isinstance(disabled, list):
        result.notes.append(f"{where} lists MCP servers in an unexpected shape; left alone")
        return

    rejected = SERVER_NAME in disabled
    if not rejected and (data.get("enableAllProjectMcpServers") is True or SERVER_NAME in enabled):
        client.already_present = True
        return

    if rejected:
        # A standing rejection is a decision, but running `init` is a newer one
        # saying the opposite. Flip it, and report the flip.
        data["disabledMcpjsonServers"] = [name for name in disabled if name != SERVER_NAME]
        result.notes.append(f"{where} listed {SERVER_NAME} as rejected; re-enabled")
    if SERVER_NAME not in enabled:
        data["enabledMcpjsonServers"] = [*enabled, SERVER_NAME]

    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    except OSError as error:
        result.notes.append(f"{where} could not be written: {error}")
        return
    client.written = True


def _apply_codex(root: Path, config_path: Path, force: bool, result: InitResult) -> None:
    """Register the server in a project-local .codex/config.toml.

    Codex has no notion of a project root when it launches a server, so every
    path here is absolute and ``cwd`` is pinned -- which is also why the file
    is machine-specific and gets gitignored.
    """
    codex_path = root / CODEX_DIR / CODEX_CONFIG
    client = ClientResult(name="codex", path=codex_path)
    result.clients.append(client)

    block = render_codex_entry(codegraph_executable(), config_path, root)

    if not codex_path.exists():
        codex_path.parent.mkdir(parents=True, exist_ok=True)
        codex_path.write_text(block, encoding="utf-8", newline="\n")
        client.written = True
        return

    try:
        existing = codex_path.read_text(encoding="utf-8", errors="replace")
        already = "codegraph" in (tomllib.loads(existing).get("mcp_servers") or {})
    except OSError as error:
        result.notes.append(f"{CODEX_DIR}/{CODEX_CONFIG} could not be read: {error}")
        return
    except tomllib.TOMLDecodeError as error:
        result.notes.append(f"{CODEX_DIR}/{CODEX_CONFIG} is not valid TOML ({error}); left alone")
        return

    if already and not force:
        client.already_present = True
        return

    updated = _replace_codex_block(existing, block) if already else _append_block(existing, block)
    codex_path.write_text(updated, encoding="utf-8", newline="\n")
    client.written = True


def _append_block(existing: str, block: str) -> str:
    separator = "" if existing.endswith("\n") or not existing else "\n"
    return f"{existing}{separator}\n{block}"


def _replace_codex_block(existing: str, block: str) -> str:
    """Swap an existing ``[mcp_servers.codegraph]`` table for a fresh one.

    Only ``--force`` gets here, and only to refresh paths that a moved
    virtualenv or checkout has invalidated.
    """
    lines = existing.splitlines(keepends=True)
    start = next(
        (i for i, line in enumerate(lines) if line.strip() == "[" + CODEX_TABLE + "]"),
        None,
    )
    if start is None:
        return _append_block(existing, block)
    end = len(lines)
    for index in range(start + 1, len(lines)):
        heading = lines[index].strip()
        # The per-tool approval tables are part of our block; stop at the first
        # heading belonging to someone else, or the old tables survive the
        # replacement and TOML rejects a file that declares them twice.
        if heading.startswith("[") and not heading.startswith(f"[{CODEX_TABLE}."):
            end = index
            break
    tail = "".join(lines[end:])
    separator = "\n" if tail and not block.endswith("\n\n") else ""
    return "".join(lines[:start]) + block + separator + tail


def shared_executable() -> Path | None:
    if sys.platform == "win32":
        if not os.environ.get("LOCALAPPDATA"):
            return None
        home = Path(os.environ["LOCALAPPDATA"]) / "Codegraph"
        expected = home / "venv/Scripts/codegraph.exe"
    else:
        home = Path.home() / ".local/share/codegraph"
        expected = home / "venv/bin/codegraph"
    try:
        record = json.loads((home / "installation.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(record, dict)
        and record.get("owner") == "codegraph-installer-v1"
        and record.get("command") == str(expected)
        and expected.is_absolute()
        and expected.is_file()
    ):
        return expected
    return None


def codegraph_executable() -> str:
    """Absolute path to this codegraph, for clients that do not share our PATH.

    A desktop app inherits the system PATH and knows nothing about the
    virtualenv codegraph was installed into, so a bare ``codegraph`` would not
    be found. The console script sits next to the interpreter running us.
    """
    shared = shared_executable()
    if shared:
        return str(shared)
    scripts = Path(sys.executable).parent
    for name in ("codegraph.exe", "codegraph"):
        candidate = scripts / name
        if candidate.exists():
            return str(candidate)
    return shutil.which("codegraph") or "codegraph"


def render_codex_entry(executable: str, config_path: Path, root: Path) -> str:
    """The ``[mcp_servers.codegraph]`` table for a project-local Codex config."""
    header = (
        f"[{CODEX_TABLE}]\n"
        f"enabled = true\n"
        f"command = {_toml_string(executable)}\n"
        f"args = [\n"
        f"    'serve',\n"
        f"    '--config',\n"
        f"    {_toml_string(str(config_path))},\n"
        f"]\n"
        f"cwd = {_toml_string(str(root))}\n"
        f"startup_timeout_sec = {CODEX_STARTUP_TIMEOUT_SEC}\n"
    )
    approvals = "".join(
        f'\n[{CODEX_TABLE}.tools.{tool}]\napproval_mode = "approve"\n' for tool in SERVER_TOOLS
    )
    return header + approvals


def _toml_string(value: str) -> str:
    """Prefer a literal string so Windows backslashes survive verbatim."""
    if "'" in value or "\n" in value:
        return json.dumps(value)  # a valid TOML basic string, backslashes escaped
    return f"'{value}'"


# ---------------------------------------------------------------------- report


def render_report(result: InitResult, *, no_build: bool = True) -> str:
    """Human-readable summary of what init did and what it guessed."""
    detected = result.detected
    lines = [
        f"detected: {detected.python_files} Python file(s), {detected.ts_files} TypeScript file(s)"
        f", {detected.js_files} JavaScript file(s)",
        f"include:  {', '.join(detected.include)}",
        f"bridge:   {detected.framework or 'not detected'}"
        + (f"  api dir: {detected.frontend_api_dir}" if detected.frontend_api_dir else ""),
        "",
        f"{'wrote' if result.config_written else 'kept'} {result.config_path.name}",
    ]
    for client in result.clients:
        where = client.path.relative_to(result.config_path.parent).as_posix()
        if client.written:
            lines.append(f"{client.label} for {client.name} in {where}")
        elif client.already_present:
            lines.append(f"{where} already lists codegraph")
    if result.gitignore_added:
        lines.append(f"added {', '.join(result.gitignore_added)} to .gitignore")
    elif result.gitignore_path is not None:
        lines.append(".gitignore already covers the generated files")
    lines.extend(f"note: {note}" for note in result.notes)
    lines.append("")
    if no_build:
        lines.append("next: codegraph build")
    if result.clients:
        # A server is read once, at startup: a session already running keeps
        # the tool list it began with, and init looks like it did nothing.
        lines.append("      restart the agent after setup to reload MCP servers")
    lines.append("      optional: codegraph instructions -- guidance for an AGENTS.md")
    return "\n".join(lines)
