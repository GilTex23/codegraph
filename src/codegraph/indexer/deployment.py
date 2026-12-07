"""Static entry points and dependencies declared by Linux deployment files."""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
from collections import defaultdict
from collections.abc import Iterator
from pathlib import PurePosixPath

from ..db import Database
from ..models import NodeBuilder, ParseResult
from .resolver import python_module_keys

UNIT_DEPENDENCIES = {"Requires": "requires", "Wants": "wants", "After": "after"}
UNIT_COMMANDS = {"ExecStart", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecReload"}
DEPLOYMENT_EDGES = (
    "requires",
    "wants",
    "after",
    "activates",
    "starts",
    "sources",
    "builds",
    "mounts_socket",
)


def parse_deployment(path: str, source: str, language: str) -> ParseResult:
    builder = NodeBuilder()
    builder.result.language = language
    builder.add_node(
        type="module", name=path, qualified_name=path, line_start=1, line_end=source.count("\n") + 1
    )
    if language == "compose":
        _compose(builder, path, source)
        return builder.result

    name = PurePosixPath(path).name
    owner = builder.add_node(
        type={"systemd": "unit", "shell": "script", "dockerfile": "image"}[language],
        name=name,
        qualified_name=f"{path}::{name}",
        line_start=1,
        line_end=source.count("\n") + 1,
    ).local_id
    if language == "systemd":
        _systemd(builder, path, source, owner)
    elif language == "shell":
        _shell(builder, path, source, owner)
    else:
        for line, text in _logical_lines(source):
            operation, _, command = text.partition(" ")
            if operation.upper() in ("CMD", "ENTRYPOINT"):
                _command(builder, owner, line, command, operation.upper())
    return builder.result


def _logical_lines(source: str) -> Iterator[tuple[int, str]]:
    start = 1
    pending = ""
    for line, text in enumerate(source.splitlines(), 1):
        if not pending:
            start = line
        text = text.strip()
        if not text or text.startswith(("#", ";")):
            continue
        if text.endswith("\\"):
            pending += text[:-1] + " "
        else:
            yield start, pending + text
            pending = ""


def _systemd(builder: NodeBuilder, path: str, source: str, owner: int) -> None:
    name = PurePosixPath(path).name
    target = ""
    target_line = 1
    accept = False
    kind = PurePosixPath(path).suffix
    activation_key = {".socket": "Service", ".timer": "Unit"}.get(kind)
    section = ""
    for line, text in _logical_lines(source):
        if text.startswith("[") and text.endswith("]"):
            section = text[1:-1]
            continue
        key, sep, value = text.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if section == "Unit" and key in UNIT_DEPENDENCIES:
            _directive(builder, path, owner, line, key, value)
            for dependency in value.split():
                builder.add_edge(
                    src_local=owner, type=UNIT_DEPENDENCIES[key], dst_name=dependency, line=line
                )
        elif section == "Service" and key in UNIT_COMMANDS:
            _command(builder, owner, line, value, key)
        elif section == "Socket" and key in {"ListenStream", "Accept", "ExecStartPre"}:
            if key == "ExecStartPre":
                _command(builder, owner, line, value, key)
            elif key == "Accept":
                accept = value.lower() in {"yes", "true", "1", "on"}
            else:
                _directive(builder, path, owner, line, key, value)
        if section == kind[1:].title() and key == activation_key:
            target, target_line = value, line
        elif section in ("Timer", "Socket") and key in {
            "ListenStream",
            "OnActiveSec",
            "OnCalendar",
            "OnUnitInactiveSec",
        }:
            if target_line == 1:
                target_line = line
            if section == "Timer":
                _directive(builder, path, owner, line, key, value)
    if activation_key is not None:
        target = target or name.removesuffix(kind) + ("@.service" if accept else ".service")
        _directive(builder, path, owner, target_line, activation_key, target)
        builder.add_edge(src_local=owner, type="activates", dst_name=target, line=target_line)


def _directive(
    builder: NodeBuilder, path: str, owner: int, line: int, name: str, value: str
) -> None:
    builder.add_node(
        type="directive",
        name=name,
        qualified_name=f"{path}::{name}@{line}",
        parent_local=owner,
        line_start=line,
        line_end=line,
        signature=f"{name}={value}",
    )


def _command(
    builder: NodeBuilder, owner: int, line: int, command: str | list[str], key: str
) -> None:
    parent = builder.result.nodes[owner]
    display = shlex.join(command) if isinstance(command, list) else command
    display = display.partition("\n")[0]
    builder.add_node(
        type="command",
        name=key,
        qualified_name=f"{parent.qualified_name}.{key}@{line}",
        parent_local=owner,
        line_start=line,
        line_end=line,
        signature=f"{key} {display}",
    )
    if isinstance(command, str):
        try:
            command = json.loads(command) if command.startswith("[") else shlex.split(command)
        except ValueError:
            return
    if not isinstance(command, list) or not command or not all(isinstance(t, str) for t in command):
        return
    for name in _command_targets(command):
        if not any(marker in name for marker in ("$", "%", "`")):
            builder.add_edge(src_local=owner, type="starts", dst_name=name, line=line)


def _command_targets(args: list[str]) -> Iterator[str]:
    executable = PurePosixPath(args[0].lstrip("-+!:@|")).name
    if executable == "env":
        for i, arg in enumerate(args[1:], 1):
            if not arg.startswith("-") and "=" not in arg:
                if PurePosixPath(arg).name != "env":
                    yield from _command_targets(args[i:])
                break
    elif re.fullmatch(r"python(?:[23](?:\.\d+)?)?", executable):
        for i, arg in enumerate(args[1:], 1):
            if arg == "-m" and i + 1 < len(args):
                module = args[i + 1]
                if module == "uvicorn" and i + 2 < len(args) and ":" in args[i + 2]:
                    yield args[i + 2]
                else:
                    yield f"{module}:__main__"
                return
            if arg == "-c" and i + 1 < len(args):
                yield from _inline_python(args[i + 1])
                return
            if not arg.startswith("-"):
                if arg.endswith(".py"):
                    yield arg
                return
    elif executable.endswith((".sh", ".py")):
        yield args[0]
    elif executable in {"sh", "bash"} and len(args) > 1 and args[1].endswith(".sh"):
        yield args[1]


def _inline_python(text: str) -> Iterator[str]:
    try:
        tree = ast.parse(text.strip())
    except (SyntaxError, ValueError):
        return
    imports = {
        alias.asname or alias.name: f"{stmt.module}:{alias.name}"
        for stmt in tree.body
        if isinstance(stmt, ast.ImportFrom) and stmt.module and not stmt.level
        for alias in stmt.names
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in imports
        ):
            yield imports[node.func.id]


def _shell(builder: NodeBuilder, path: str, source: str, owner: int) -> None:
    lines = source.splitlines()
    hint = ""
    for i, line in enumerate(lines):
        text = line.strip()
        if text.startswith("# shellcheck source="):
            hint = text.partition("=")[2].strip()
            continue
        match = re.match(r"(source|\.|exec)\s+(.+)", text)
        if not match:
            if text and not text.startswith("#"):
                hint = ""
            continue
        action, command = match.groups()
        if action == "exec":
            for end in range(i + 1, min(len(lines), i + 32)):
                try:
                    shlex.split(command)
                except ValueError:
                    command += "\n" + lines[end]
                else:
                    break
            _command(builder, owner, i + 1, command, "exec")
        else:
            try:
                script = shlex.split(command, comments=True)[0]
            except (ValueError, IndexError):
                continue
            _directive(builder, path, owner, i + 1, "source", script)
            literal = script if "$" not in script and "`" not in script else hint
            if literal and literal != "/dev/null":
                builder.add_edge(
                    src_local=owner,
                    type="sources",
                    dst_name=literal,
                    line=i + 1,
                    dst_full="hint" if literal != script else None,
                )
        hint = ""


def _compose(builder: NodeBuilder, path: str, source: str) -> None:
    from yaml import MappingNode, SafeLoader, ScalarNode, SequenceNode, YAMLError, compose

    def fields(node) -> dict:
        return (
            {key.value: value for key, value in node.value if isinstance(key, ScalarNode)}
            if isinstance(node, MappingNode)
            else {}
        )

    def scalar(node) -> str:
        return node.value if isinstance(node, ScalarNode) else ""

    def items(node) -> list:
        return node.value if isinstance(node, SequenceNode) else []

    try:
        document = compose(source, Loader=SafeLoader)
    except YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark else 1
        builder.result.errors.append(f"{path}:{line}: {getattr(exc, 'problem', 'invalid YAML')}")
        return

    services = fields(fields(document).get("services"))
    for name, body in services.items():
        line = body.start_mark.line + 1
        owner = builder.add_node(
            type="service",
            name=name,
            qualified_name=f"{path}::{name}",
            line_start=line,
            line_end=max(line, body.end_mark.line + int(body.end_mark.column > 0)),
        ).local_id
        service = fields(body)
        dependencies = service.get("depends_on")
        for dep in fields(dependencies) or [scalar(item) for item in items(dependencies)]:
            if dep:
                builder.add_edge(
                    src_local=owner,
                    type="requires",
                    dst_name=dep,
                    dst_full=f"{path}::{dep}",
                    line=dependencies.start_mark.line + 1,
                )
        build = service.get("build")
        if build is not None:
            definition = fields(build)
            context = scalar(definition.get("context")) or scalar(build) or "."
            dockerfile = scalar(definition.get("dockerfile")) or "Dockerfile"
            if not any(marker in context or marker in dockerfile for marker in ("$", "://")):
                target = _relative(path, posixpath.join(context, dockerfile))
                builder.add_edge(
                    src_local=owner, type="builds", dst_name=target, line=build.start_mark.line + 1
                )
        for key in ("entrypoint", "command"):
            node = service.get(key)
            if node is not None:
                command = scalar(node) or [scalar(item) for item in items(node)]
                _command(builder, owner, node.start_mark.line + 1, command, key)
        for volume in items(service.get("volumes")):
            info = fields(volume)
            mount = scalar(info.get("source")) or scalar(volume).partition(":")[0]
            if mount.startswith("/") and "$" not in mount:
                builder.add_edge(
                    src_local=owner,
                    type="mounts_socket",
                    dst_name=mount,
                    line=volume.start_mark.line + 1,
                )


def _relative(source: str, target: str) -> str:
    return posixpath.normpath(posixpath.join(posixpath.dirname(source), target))


def resolve_deployment(db: Database) -> int:
    """Re-resolve deployment edges after an incremental build."""
    placeholders = ", ".join("?" for _ in DEPLOYMENT_EDGES)
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT e.id, e.type, e.dst_name, e.dst_full, f.path FROM edges e "
            "JOIN nodes n ON n.id=e.src_id JOIN files f ON f.id=n.file_id "
            f"WHERE e.type IN ({placeholders})",
            DEPLOYMENT_EDGES,
        ).fetchall()
        if not rows:
            return 0

        by_path: dict[str, int] = {}
        named_paths: dict[str, list[int]] = defaultdict(list)
        symbols: dict[str, list[int]] = defaultdict(list)
        sockets: dict[str, list[int]] = defaultdict(list)
        for node in conn.execute(
            "SELECT n.id, n.name, n.qualified_name, n.type, n.parent_id, n.signature, f.path "
            "FROM nodes n JOIN files f ON f.id=n.file_id "
            "WHERE n.type IN ('module','unit','script','image','function','directive','service') "
            "ORDER BY (n.type != 'module'), n.id"
        ):
            kind, path, name, node_id = node["type"], node["path"], node["name"], node["id"]
            if kind in {"module", "unit", "script", "image"}:
                by_path[path] = node_id
            if kind in {"unit", "script"} or (kind == "module" and path.endswith(".py")):
                named_paths[PurePosixPath(path).name].append(node_id)
            if kind == "service":
                symbols[node["qualified_name"]].append(node_id)
            if kind == "function" and node["parent_id"] is None and path.endswith(".py"):
                for module in python_module_keys(path):
                    symbols[f"{module}:{name}"].append(node_id)
                    if module.endswith(".__main__") and name == "main":
                        symbols[f"{module.removesuffix('.__main__')}:__main__"].append(node_id)
            if kind == "directive" and name == "ListenStream":
                sockets[node["signature"].partition("=")[2]].append(node["parent_id"])

        updates = []
        heuristic = 0
        for row in rows:
            kind, target, queued, path = row["type"], row["dst_name"], row["dst_full"], row["path"]
            match, confidence = None, "exact"
            if kind == "mounts_socket":
                candidates = {
                    node_id
                    for socket, ids in sockets.items()
                    if socket == target or socket.startswith(target.rstrip("/") + "/")
                    for node_id in ids
                }
                if len(candidates) == 1:
                    match = next(iter(candidates))
            elif queued and queued != "hint":
                match = _unique(symbols.get(queued))
            elif kind == "starts" and ":" in target:
                match = _unique(symbols.get(target))
            else:
                candidate = _relative(path, target)
                if kind == "builds" or queued == "hint":
                    match = by_path.get(target) or by_path.get(candidate)
                else:
                    match = by_path.get(candidate) or by_path.get(target)
                if match is None and kind != "builds" and ("/" not in target or kind == "starts"):
                    match = _unique(named_paths.get(PurePosixPath(target).name))
                    if match is not None:
                        confidence = "heuristic"
                if queued == "hint" and match is not None:
                    confidence = "heuristic"
            heuristic += confidence == "heuristic"
            updates.append((match, int(match is not None), confidence, row["id"]))
        conn.executemany("UPDATE edges SET dst_id=?, resolved=?, confidence=? WHERE id=?", updates)
        return heuristic


def _unique(items: list[int] | None) -> int | None:
    return items[0] if items and len(items) == 1 else None
