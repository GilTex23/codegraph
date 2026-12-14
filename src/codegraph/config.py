"""Reading and validating ``.codegraph.toml``.

Every field has a default, so ``codegraph build`` works in a project with no
config at all.  Validation is explicit: a bad config produces a one-line
human-readable error, never a traceback.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_FILENAME = ".codegraph.toml"
CONFIG_VERSION = 1

DEFAULT_EXCLUDE: tuple[str, ...] = (
    "**/node_modules/**",
    "**/.venv/**",
    "**/venv/**",
    "**/__pycache__/**",
    "**/dist/**",
    "**/build/**",
    "**/*.min.js",
    "**/*.d.ts",
    "**/migrations/**",
    "**/alembic/versions/**",
    "**/.git/**",
    "**/.codegraph/**",
    "**/logs/**",
    "**/vendor/**",
)

KNOWN_LANGUAGES = ("python", "typescript", "javascript", "php", "deployment")
KNOWN_FRAMEWORKS = ("fastapi", "wordpress")
FRONTEND_WRAPPER_KINDS = ("get", "path-options", "request-object")


class ConfigError(Exception):
    """Raised for anything wrong with the config file; printed as-is to the user."""


@dataclass(slots=True)
class ProjectConfig:
    root: Path
    db_path: Path


@dataclass(slots=True)
class IndexConfig:
    include: list[str] = field(default_factory=lambda: ["."])
    languages: list[str] = field(default_factory=lambda: list(KNOWN_LANGUAGES))
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    max_file_size_kb: int = 512
    python_semantics: bool = False
    python_interpreter: str = ""


@dataclass(slots=True)
class ServerConfig:
    max_results: int = 50
    snippet_max_lines: int = 40
    record_usage: bool = True


@dataclass(slots=True)
class AsyncOperationsConfig:
    submitter: str
    worker: str
    executor: str
    enqueue: str
    claim: str
    finish: str
    receipt: str
    poll_operation: str


@dataclass(slots=True)
class UnixRPCConfig:
    socket_path: str
    client: str
    handler_factory: str
    dispatcher: str
    operation_parameter: str = "method"
    skip_when_true: str = ""
    async_operations: AsyncOperationsConfig | None = None


@dataclass(slots=True)
class BridgeConfig:
    enabled: bool = False
    backend_framework: str = "fastapi"
    frontend_api_dir: str | None = None
    frontend_base_path: str = ""
    frontend_wrappers: dict[str, str] = field(default_factory=dict)
    unix_rpc: UnixRPCConfig | None = None


@dataclass(slots=True)
class Config:
    project: ProjectConfig
    index: IndexConfig = field(default_factory=IndexConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    bridge: BridgeConfig = field(default_factory=BridgeConfig)
    source: Path | None = None  # the .codegraph.toml this came from, if any

    @property
    def root(self) -> Path:
        return self.project.root

    @property
    def db_path(self) -> Path:
        return self.project.db_path


def find_config(start: Path | None = None) -> Path | None:
    """Walk up from ``start`` looking for ``.codegraph.toml``."""
    current = (start or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        path = candidate / CONFIG_FILENAME
        if path.is_file():
            return path
    return None


def load_config(explicit_path: Path | None = None, cwd: Path | None = None) -> Config:
    """Load a config, falling back to defaults rooted at ``cwd``.

    ``explicit_path`` may point at the toml file itself or at a directory
    containing one.
    """
    cwd = (cwd or Path.cwd()).resolve()

    path: Path | None
    if explicit_path is not None:
        path = Path(explicit_path).expanduser()
        if path.is_dir():
            path = path / CONFIG_FILENAME
        if not path.is_file():
            raise ConfigError(f"Config file not found: {path}")
    else:
        path = find_config(cwd)

    if path is None:
        return Config(
            project=ProjectConfig(root=cwd, db_path=cwd / ".codegraph" / "graph.db"),
            source=None,
        )

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from None
    except OSError as exc:
        raise ConfigError(f"{path}: cannot be read: {exc}") from None

    return config_from_data(raw, path)


def config_from_data(raw: dict, path: Path) -> Config:
    where = path.name
    _reject_unknown(raw, {"project", "index", "server", "bridge"}, where, "top level")

    base = path.parent

    project_raw = _section(raw, "project", where)
    _reject_unknown(project_raw, {"root", "db_path", "config_version"}, where, "[project]")
    version = _int(project_raw, "config_version", 0, where, "[project]")
    if not 0 <= version <= CONFIG_VERSION:
        raise ConfigError(f"{where}: unsupported config_version {version}. Update Codegraph first.")
    root_str = _str(project_raw, "root", ".", where, "[project]")
    root = Path(root_str) if Path(root_str).is_absolute() else (base / root_str)
    root = root.resolve()
    if not root.is_dir():
        raise ConfigError(f"{where}: [project] root points at a missing directory: {root}")

    db_str = _str(project_raw, "db_path", ".codegraph/graph.db", where, "[project]")
    db_path = Path(db_str) if Path(db_str).is_absolute() else root / db_str

    index_raw = _section(raw, "index", where)
    _reject_unknown(
        index_raw,
        {
            "include",
            "languages",
            "exclude",
            "max_file_size_kb",
            "python_semantics",
            "python_interpreter",
        },
        where,
        "[index]",
    )
    include = _str_list(index_raw, "include", ["."], where, "[index]")
    languages = _str_list(index_raw, "languages", list(KNOWN_LANGUAGES), where, "[index]")
    for lang in languages:
        if lang not in KNOWN_LANGUAGES:
            raise ConfigError(
                f"{where}: [index] unknown language {lang!r}; "
                f"supported: {', '.join(KNOWN_LANGUAGES)}"
            )
    exclude = _str_list(index_raw, "exclude", list(DEFAULT_EXCLUDE), where, "[index]")
    max_kb = _int(index_raw, "max_file_size_kb", 512, where, "[index]")
    if max_kb <= 0:
        raise ConfigError(f"{where}: [index] max_file_size_kb must be positive, got {max_kb}")

    server_raw = _section(raw, "server", where)
    _reject_unknown(
        server_raw, {"max_results", "snippet_max_lines", "record_usage"}, where, "[server]"
    )
    max_results = _int(server_raw, "max_results", 50, where, "[server]")
    snippet_max_lines = _int(server_raw, "snippet_max_lines", 40, where, "[server]")
    if max_results <= 0:
        raise ConfigError(f"{where}: [server] max_results must be positive, got {max_results}")
    if snippet_max_lines <= 0:
        raise ConfigError(
            f"{where}: [server] snippet_max_lines must be positive, got {snippet_max_lines}"
        )

    bridge_raw = _section(raw, "bridge", where)
    _reject_unknown(
        bridge_raw,
        {
            "enabled",
            "backend_framework",
            "frontend_api_dir",
            "frontend_base_path",
            "frontend_wrappers",
            "unix_rpc",
        },
        where,
        "[bridge]",
    )
    enabled = _bool(bridge_raw, "enabled", False, where, "[bridge]")
    framework = _str(bridge_raw, "backend_framework", "fastapi", where, "[bridge]")
    if enabled and framework not in KNOWN_FRAMEWORKS:
        raise ConfigError(
            f"{where}: [bridge] backend_framework {framework!r} is not supported; "
            f"supported: {', '.join(KNOWN_FRAMEWORKS)}"
        )
    frontend_api_dir = bridge_raw.get("frontend_api_dir")
    if frontend_api_dir is not None and not isinstance(frontend_api_dir, str):
        raise ConfigError(f"{where}: [bridge] frontend_api_dir must be a string")
    frontend_base_path = _str(bridge_raw, "frontend_base_path", "", where, "[bridge]")
    if frontend_base_path and not frontend_base_path.startswith("/"):
        raise ConfigError(f"{where}: [bridge] frontend_base_path must start with '/'")
    frontend_wrappers = _section(bridge_raw, "frontend_wrappers", where)
    if not all(name and kind in FRONTEND_WRAPPER_KINDS for name, kind in frontend_wrappers.items()):
        raise ConfigError(
            f"{where}: [bridge.frontend_wrappers] values must be one of "
            f"{', '.join(FRONTEND_WRAPPER_KINDS)}"
        )
    rpc_section = "[bridge.unix_rpc]"
    rpc_raw = _section(bridge_raw, "unix_rpc", where)
    rpc = None
    if "unix_rpc" in bridge_raw:
        _reject_unknown(
            rpc_raw,
            {
                "socket_path",
                "client",
                "handler_factory",
                "dispatcher",
                "operation_parameter",
                "skip_when_true",
                "async_operations",
            },
            where,
            rpc_section,
        )
        rpc = UnixRPCConfig(
            socket_path=_str(rpc_raw, "socket_path", "", where, rpc_section),
            client=_str(rpc_raw, "client", "", where, rpc_section),
            handler_factory=_str(rpc_raw, "handler_factory", "", where, rpc_section),
            dispatcher=_str(rpc_raw, "dispatcher", "", where, rpc_section),
            operation_parameter=_str(rpc_raw, "operation_parameter", "method", where, rpc_section),
            skip_when_true=_str(rpc_raw, "skip_when_true", "", where, rpc_section),
            async_operations=_async_operations(rpc_raw, where),
        )
        if not rpc.socket_path.startswith("/") or not all(
            "::" in name for name in (rpc.client, rpc.handler_factory, rpc.dispatcher)
        ):
            raise ConfigError(
                f"{where}: {rpc_section} needs an absolute socket_path and qualified "
                "client, handler_factory and dispatcher names (path.py::name)"
            )

    return Config(
        project=ProjectConfig(root=root, db_path=db_path),
        index=IndexConfig(
            include=include,
            languages=languages,
            exclude=exclude,
            max_file_size_kb=max_kb,
            python_interpreter=_str(index_raw, "python_interpreter", "", where, "[index]"),
            python_semantics=_bool(index_raw, "python_semantics", False, where, "[index]"),
        ),
        server=ServerConfig(
            max_results=max_results,
            snippet_max_lines=snippet_max_lines,
            record_usage=_bool(server_raw, "record_usage", True, where, "[server]"),
        ),
        bridge=BridgeConfig(
            enabled=enabled,
            backend_framework=framework,
            frontend_api_dir=frontend_api_dir,
            frontend_base_path=frontend_base_path,
            frontend_wrappers=frontend_wrappers,
            unix_rpc=rpc,
        ),
        source=path,
    )


def _async_operations(rpc: dict, where: str) -> AsyncOperationsConfig | None:
    if "async_operations" not in rpc:
        return None
    section = "[bridge.unix_rpc.async_operations]"
    raw = _section(rpc, "async_operations", where)
    symbols = ("submitter", "worker", "executor", "enqueue", "claim", "finish", "receipt")
    _reject_unknown(raw, {*symbols, "poll_operation"}, where, section)
    names = {name: _str(raw, name, "", where, section) for name in symbols}
    poll = _str(raw, "poll_operation", "", where, section)
    if not poll or any("::" not in symbol for symbol in names.values()):
        raise ConfigError(f"{where}: {section} needs qualified function names and poll_operation")
    return AsyncOperationsConfig(**names, poll_operation=poll)


def _section(raw: dict, name: str, where: str) -> dict:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: [{name}] must be a table")
    return value


def _reject_unknown(raw: dict, allowed: set[str], where: str, section: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ConfigError(
            f"{where}: unknown key(s) in {section}: {', '.join(unknown)}. "
            f"Allowed: {', '.join(sorted(allowed))}"
        )


def _str(raw: dict, key: str, default: str, where: str, section: str) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{where}: {section} {key} must be a string, got {type(value).__name__}")
    return value


def _int(raw: dict, key: str, default: int, where: str, section: str) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: {section} {key} must be an integer")
    return value


def _bool(raw: dict, key: str, default: bool, where: str, section: str) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: {section} {key} must be true or false")
    return value


def _str_list(raw: dict, key: str, default: list[str], where: str, section: str) -> list[str]:
    value = raw.get(key, default)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{where}: {section} {key} must be a list of strings")
    return list(value)
