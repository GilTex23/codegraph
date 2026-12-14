"""Regression cases for upgrades, graph equivalence and isolated registration."""

import json
import tomllib
from collections import Counter

import pytest

from codegraph import indexer
from codegraph.cli import main
from codegraph.config import load_config
from codegraph.db import Database
from codegraph.diagnostics import status
from codegraph.indexer import build
from codegraph.server.tools import GraphTools


def snapshot(config):
    with Database.open_readonly(config.db_path) as db:
        return tuple(
            Counter(tuple(r) for r in db.conn.execute(sql))
            for sql in (
                """SELECT f.path,n.qualified_name,n.type,n.signature,n.line_start,n.line_end,
            p.qualified_name,n.docstring,n.is_exported,n.is_async
            FROM nodes n JOIN files f ON f.id=n.file_id
            LEFT JOIN nodes p ON p.id=n.parent_id""",
                """SELECT s.qualified_name,s.line_start,e.line,e.type,e.dst_name,e.dst_full,
            t.qualified_name,t.line_start,e.confidence,e.resolved,e.evidence,f.path,e.condition,
            sf.path,tf.path,e.binding_target,e.receiver_type
            FROM edges e JOIN nodes s ON s.id=e.src_id LEFT JOIN nodes t ON t.id=e.dst_id
            JOIN files sf ON sf.id=s.file_id LEFT JOIN files tf ON tf.id=t.file_id
            LEFT JOIN files f ON f.id=e.evidence_file_id""",
            )
        )


def equivalent(config):
    incremental = build(config)
    result = snapshot(config)
    repeat = build(config)
    assert repeat.cached
    assert result == snapshot(config)
    full = build(config, full=True)
    assert result == snapshot(config)
    assert full.parse_errors == incremental.parse_errors == repeat.parse_errors
    return full


def test_move_preserves_project_and_client_settings(tmp_path, capsys):
    project = tmp_path / "project"
    project.mkdir()
    (project / "hello.py").write_text("print(1)", encoding="utf-8")
    assert main(["init", str(project), "--no-build"]) == 0
    assert not (project / ".codegraph/graph.db").exists()
    config = project / ".codegraph.toml"
    original = config.read_bytes()
    codex = project / ".codex/config.toml"
    claude = project / ".mcp.json"
    text = codex.read_text(encoding="utf-8").replace("enabled = true", "enabled = false")
    codex.write_text(text + "\n[other]\nkey = 8\n", encoding="utf-8")
    data = json.loads(claude.read_text(encoding="utf-8"))
    data["mcpServers"]["codegraph"]["env"] = {"CUSTOM": "ok"}
    claude.write_text(json.dumps(data), encoding="utf-8")
    import shutil

    new = tmp_path / "moved"
    shutil.copytree(project, new)
    cfg = new / ".codegraph.toml"
    args = ["--config", str(cfg)]
    assert main(["build", *args]) == 0
    assert main(["doctor", *args]) == 1
    assert "mismatched" in capsys.readouterr().out
    assert main(["migrate", *args]) == 0
    assert main(["doctor", *args]) == 0
    assert cfg.read_bytes() == original
    t = tomllib.loads((new / ".codex/config.toml").read_text(encoding="utf-8"))
    assert not t["mcp_servers"]["codegraph"]["enabled"]
    assert t["mcp_servers"]["codegraph"]["cwd"] == str(new)
    assert t["other"]["key"] == 8
    server = json.loads((new / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["codegraph"]
    assert server["env"] == {"CUSTOM": "ok"} and server["args"][-1] == str(cfg)
    previous = (new / ".codex/config.toml").stat().st_mtime_ns
    assert main(["migrate", *args]) == 0
    assert previous == (new / ".codex/config.toml").stat().st_mtime_ns


def test_cold_warm_and_edited_equivalence(tmp_path):
    cfg = load_config(cwd=tmp_path)
    caller = tmp_path / "caller.py"
    caller.write_text(
        "from helpers import filter\ndef run(items): return filter(items)\n", encoding="utf-8"
    )
    broken = tmp_path / "bad.py"
    broken.write_text("def broken(:", encoding="utf-8")
    assert equivalent(cfg).parse_errors
    helper = tmp_path / "helpers.py"
    helper.write_text("def filter(items): return items\n", encoding="utf-8")
    assert equivalent(cfg).parse_errors
    tools = GraphTools(cfg)
    try:
        assert "caller.py" in tools.get_callers("filter")
    finally:
        tools.close()
    helper.rename(tmp_path / "renamed.py")
    equivalent(cfg)
    broken.unlink()
    assert not equivalent(cfg).parse_errors


def test_invalidated_and_interrupted_build(tmp_path, monkeypatch):
    cfg = load_config(cwd=tmp_path)
    path = tmp_path / "demo.py"
    path.write_text("def ok(): pass", encoding="utf-8")
    build(cfg)
    before = snapshot(cfg)

    def fail(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(indexer, "enrich", fail)
        assert build(cfg).cached
        path.write_text("def changed(): pass", encoding="utf-8")
        with pytest.raises(RuntimeError, match="interrupted"):
            build(cfg)
    assert snapshot(cfg) == before
    assert "stale" in status(cfg)
    assert not build(cfg).cached
    assert "current" in status(cfg)
    (tmp_path / ".codegraph.toml").write_text("", encoding="utf-8")
    assert main(["stats", "--quality", "--config", str(tmp_path)]) == 0


def test_router_mounts_and_disabled_bridge(tmp_path):
    cfg = load_config(cwd=tmp_path)
    cfg.bridge.enabled = True
    (tmp_path / "app.py").write_text(
        """from fastapi import FastAPI, APIRouter
app = FastAPI()
router = APIRouter()
@router.get('/orders')
def orders(): return []
app.include_router(router, prefix='/v1')
app.include_router(router, prefix='/v1')
app.include_router(router, prefix='/v2')
""",
        encoding="utf-8",
    )
    assert equivalent(cfg).bridge.endpoints == 2
    cfg.bridge.enabled = False
    equivalent(cfg)
    assert not any(n[2] == "endpoint" for n in snapshot(cfg)[0])


def test_tsconfig_boundaries_and_callback_shadowing(tmp_path):
    cfg = load_config(cwd=tmp_path)
    for folder in ("a", "b"):
        root = tmp_path / folder
        (root / "src").mkdir(parents=True)
        (root / "tsconfig.json").write_text(
            '{"compilerOptions":{"paths":{"@/*":["src/*"]}}}', encoding="utf-8"
        )
        (root / "src/api.ts").write_text("export function save() {}", encoding="utf-8")
        (root / "src/view.ts").write_text(
            """import {save} from '@/api'
export function show(){ save() }
function other(save:()=>void){ save() }
""",
            encoding="utf-8",
        )
    equivalent(cfg)
    tools = GraphTools(cfg)
    try:
        assert "b/src/api.ts" in tools.get_callees("b/src/view.ts::show")
        assert "unresolved" in tools.get_callees("b/src/view.ts::other")
    finally:
        tools.close()
    (tmp_path / "b/tsconfig.app.json").write_text(
        '{"compilerOptions":{"paths":{"@/*":["../a/src/*"]}}}', encoding="utf-8"
    )
    equivalent(cfg)
    from codegraph.diagnostics import quality

    assert "Ambiguous alias @/api" in quality(cfg)
    (tmp_path / "b/tsconfig.app.json").unlink()
    (tmp_path / "b/tsconfig.json").write_text("{}", encoding="utf-8")
    assert not build(cfg).cached
    equivalent(cfg)


def test_typed_members_do_not_compete_with_tables_or_library_methods(tmp_path):
    cfg = load_config(cwd=tmp_path)
    (tmp_path / "demo.py").write_text(
        """import sqlite3
class Journal:
    def meta(self): pass
class Controller:
    def __init__(self,journal: Journal | None=None):
        self.journal = journal or Journal()
    def execute(self): pass
    def run(self,db: sqlite3.Connection):
        db.execute("CREATE TABLE meta (id TEXT)")
        self.journal.meta()
def unrelated(db): db.execute('SELECT 1')
""",
        encoding="utf-8",
    )
    build(cfg)
    (tmp_path / "extra.py").write_text("OTHER = 1", encoding="utf-8")
    equivalent(cfg)
    tools = GraphTools(cfg)
    try:
        assert "run  method" in tools.get_callers("Journal.meta")
        assert "no resolved callers" in tools.get_callers("Controller.execute")
    finally:
        tools.close()


def test_jsx_render_is_distinct_from_passing_callback(tmp_path):
    (tmp_path / "card.tsx").write_text(
        "export default function Card(){ return <div/> }", encoding="utf-8"
    )
    (tmp_path / "page.tsx").write_text(
        """import Child from './card'
function remove() {}
export function Page(){return <Child onDelete={remove}/>}
""",
        encoding="utf-8",
    )
    cfg = load_config(cwd=tmp_path)
    equivalent(cfg)
    tools = GraphTools(cfg)
    try:
        assert "[JSX]" in tools.get_callers("Card")
        assert "passes_callback" in tools.get_neighbors("remove")
        assert "no callers" in tools.get_callers("remove")
    finally:
        tools.close()


def test_fetch_wrapper_is_tied_to_its_import(tmp_path):
    (tmp_path / "api.ts").write_text(
        """const prefix = '/api'
export function http(path:string, init?:RequestInit) {
    return fetch(prefix+path,{method:init?.method,...(init && {mode:"same-origin"})})
}
export function uncertain(path:string, init?:RequestInit) {
    return fetch(prefix+path,{method:init?.method,...(init && {method:"DELETE"})})
}
""",
        encoding="utf-8",
    )
    (tmp_path / "page.ts").write_text(
        """import {http as send, uncertain} from './api'
uncertain('/data',{method:'POST'})
export function page(){return send('/data',{method:'POST'})}
""",
        encoding="utf-8",
    )
    (tmp_path / "unrelated.ts").write_text(
        "function send(path:string){}; send('/data')", encoding="utf-8"
    )
    (tmp_path / "app.py").write_text(
        """from fastapi import FastAPI
app=FastAPI()
@app.post('/api/data')
def store(): pass
@app.get('/')
def home(): pass
""",
        encoding="utf-8",
    )
    cfg = load_config(cwd=tmp_path)
    cfg.bridge.enabled = True
    cfg.bridge.frontend_api_dir = "api.ts"
    stats = equivalent(cfg).bridge
    assert stats.api_calls == stats.api_calls_matched == 1
    tools = GraphTools(cfg)
    try:
        assert "frontend page" in tools.trace_endpoint("/api/data")
        assert "GET / " in tools.context("/") and "/api/data" not in tools.context("/")
    finally:
        tools.close()


def test_mcp_snapshot_updates_and_usage_details(project, config, summary):
    import asyncio

    from codegraph.server.mcp_server import build_server
    from codegraph.usage import usage_path, usage_report
    from test_usage import call_tools

    server = build_server(config)

    async def call(name, args):
        result = await server.call_tool(name, args)
        return result.content[0].text

    for broken in ("backend/app/broken.py", "frontend/src/broken.ts"):
        (project / broken).unlink()
    path = project / "backend/app/main.py"
    path.write_text("def added(): pass\n", encoding="utf-8")
    assert "stale" in asyncio.run(call("get_index_status", {}))
    assert "indexed" in asyncio.run(call("update_index", {}))
    assert "added" in asyncio.run(call("get_file_outline", {"path": "backend/app/main.py"}))
    assert "current" in asyncio.run(call("get_index_status", {}))
    asyncio.run(
        call_tools(
            project,
            "tester",
            [
                ("context", {"task": "private prompt backend/app/main.py", "max_tokens": 3}),
                ("get_file_outline", {"path": "backend/app/main.py"}),
            ],
        )
    )
    report = usage_report(usage_path(config), None, 10)
    assert report["calls"] == 2
    assert report["context_modes"] == {"file_outline": 1}
    assert report["quality"] == {"truncated": 1}
    assert "private" not in str(report)


def test_orm_fields_and_access_require_evidence(tmp_path):
    (tmp_path / "models.py").write_text(
        """from sqlalchemy.orm import mapped_column
class Order:
    __tablename__ = "orders"
    status = mapped_column("state")
""",
        encoding="utf-8",
    )
    (tmp_path / "service.py").write_text(
        """from models import Order
from sqlalchemy import select
async def search(session):
    return await session.execute(select(Order).where(Order.status == 'new'))
def save(session, order: Order):
    order.status='new'
    session.add(order)
def unrelated(session):
    session.commit()
""",
        encoding="utf-8",
    )
    cfg = load_config(cwd=tmp_path)
    equivalent(cfg)
    tools = GraphTools(cfg)
    try:
        assert "reads search" in tools.get_neighbors("orders.state")
        assert "writes save" in tools.get_neighbors("orders.state")
        assert "unrelated" not in tools.get_neighbors("orders")
    finally:
        tools.close()


def test_receivers_and_explanation_queries(tmp_path):
    (tmp_path / "service.py").write_text(
        """class Base:
    def go(self): pass
class Task(Base): pass
def factory() -> Task: return Task()
def start():
    task=factory()
    task.go()
def injected(task=Depends(factory)): task.go()
def hidden(task:Task,other):
    if other: task=other
    task.go()
""",
        encoding="utf-8",
    )
    (tmp_path / "service.ts").write_text(
        """class A{run(){}}
class B{run(){}}
function trigger(){const job=new A(); job.run()}
""",
        encoding="utf-8",
    )
    cfg = load_config(cwd=tmp_path)
    equivalent(cfg)
    tools = GraphTools(cfg)
    try:
        callers = tools.get_callers("Base.go")
        assert "start" in callers and "injected" in callers and "hidden" not in callers
        assert "trigger" in tools.get_callers("A.run")
        assert "trigger" not in tools.get_callers("B.run")
        assert "Base.go" in tools.context("Как работает start?")
        assert "Base.go" in tools.context("Explain start")
        assert "Base.go" not in tools.context("start")
    finally:
        tools.close()


def test_empty_index_and_parser_upgrade(tmp_path, monkeypatch):
    from codegraph.indexer import snapshot as source

    cfg = load_config(cwd=tmp_path)
    build(cfg)
    assert "No indexed files" in status(cfg)
    (tmp_path / "app.py").write_text("def f(): pass", encoding="utf-8")
    assert build(cfg).parsed == 1
    assert build(cfg).cached
    monkeypatch.setattr(source, "version", lambda _: "future")
    assert "stale" in status(cfg)
    assert build(cfg).parsed == 1
    assert build(cfg).cached


def test_usage_upgrades_history(project, config, summary):
    import asyncio
    import sqlite3
    from contextlib import closing

    from codegraph.usage import usage_path, usage_report
    from test_usage import call_tools

    path = usage_path(config)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE calls (at INTEGER, session TEXT, client TEXT, tool TEXT, target TEXT, "
            "elapsed_ms INTEGER, failed INTEGER, tokens INTEGER)"
        )
        db.execute("INSERT INTO calls VALUES (10,'legacy','agent','context','main',10,0,42)")
    assert usage_report(path, None, 5)["versions"] == {"unknown": 1}
    asyncio.run(call_tools(project, "tester", [("context", {"task": "backend/app/main.py"})]))
    report = usage_report(path, None, 5)
    assert report["calls"] == 2
    assert report["context_modes"] == {"file_outline": 1, "unknown": 1}
    assert report["recent"][-1]["details"] is None
    assert report["recent"][-1]["response_tokens"] == 42


def test_shared_installation_takes_precedence(tmp_path, monkeypatch):
    import sys

    from codegraph.init_project import codegraph_executable

    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        root = tmp_path / "Codegraph"
        command = root / "venv/Scripts/codegraph.exe"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        root = tmp_path / ".local/share/codegraph"
        command = root / "venv/bin/codegraph"
    command.parent.mkdir(parents=True)
    command.touch()
    meta = root / "installation.json"
    meta.write_text(
        json.dumps({"owner": "codegraph-installer-v1", "command": "unrelated"}), encoding="utf-8"
    )
    assert codegraph_executable() != str(command)
    meta.write_text(
        json.dumps({"owner": "codegraph-installer-v1", "command": str(command)}), encoding="utf-8"
    )
    assert codegraph_executable() == str(command)


def _check_selective(cfg, expected):
    logs = []
    result = build(cfg, verbose=True, log=logs.append)
    assert result.selective is expected
    assert any("static edges" in line for line in logs)
    graph = snapshot(cfg)
    repeat = build(cfg)
    assert repeat.cached and not repeat.selective and repeat.checked_edges == 0
    full = build(cfg, full=True)
    assert not full.selective
    assert full.dropped_builtin_edges == result.dropped_builtin_edges
    assert full.bridge == result.bridge and full.parse_errors == result.parse_errors
    assert snapshot(cfg) == graph
    return result


def test_selective_resolution_retargets_aliases_inherited_methods_and_calls(tmp_path):
    cfg = load_config(cwd=tmp_path)
    base = tmp_path / "base.py"
    source = """class Base:
    def work(self):
        return first()
def first(): return len([])
def second(): return 42
"""
    base.write_text(source, encoding="utf-8")
    (tmp_path / "exports.py").write_text("from base import Base as Parent\n", encoding="utf-8")
    (tmp_path / "child.py").write_text(
        """from exports import Parent
class Child(Parent): pass
def job(obj: Child): return obj.work()
""",
        encoding="utf-8",
    )
    (tmp_path / "other.py").write_text(
        """def independent(): pass
def run():
    independent()
    independent()
    return len([])
""",
        encoding="utf-8",
    )
    before = build(cfg)
    base.write_text("\n" + source.replace("return first()", "return second()"), encoding="utf-8")
    updated = _check_selective(cfg, True)
    assert 0 < updated.checked_edges < before.checked_edges
    tools = GraphTools(cfg)
    try:
        assert "job" in tools.get_callers("Base.work")
        assert "second" in tools.get_callees("Base.work")
    finally:
        tools.close()
    base.write_text(source + "def len(x): return 1\n", encoding="utf-8")
    _check_selective(cfg, False)
    base.write_text(source, encoding="utf-8")
    _check_selective(cfg, False)


def test_selective_bridge_reuses_only_unchanged_inputs(tmp_path, monkeypatch):
    from codegraph.indexer import bridge

    cfg = load_config(cwd=tmp_path)
    cfg.bridge.enabled = True
    cfg.bridge.frontend_api_dir = "api.ts"
    backend = tmp_path / "app.py"
    code = """from fastapi import FastAPI
import os
app=FastAPI()
@app.get('/items')
def get_items():
    if os.getenv("ALLOW"):
        return os.environ["ITEMS"]
"""
    backend.write_text(code, encoding="utf-8")
    api = tmp_path / "api.ts"
    client = "export function load(){return fetch('/items')}\n"
    api.write_text(client, encoding="utf-8")
    test = tmp_path / "test_api.ts"
    test.write_text(client, encoding="utf-8")
    assert build(cfg).bridge.api_calls_matched == 1

    def unexpected(*args, **kwargs):
        pytest.fail("unnecessary analysis pass")

    backend.write_text(code.replace("/items", "/jobs"), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(bridge, "_frontend_requests", unexpected)
        result = build(cfg)
        assert result.selective and result.bridge.api_calls_matched == 0
    previous = snapshot(cfg)
    build(cfg, full=True)
    assert snapshot(cfg) == previous
    api.write_text(client.replace("/items", "/jobs"), encoding="utf-8")
    test.write_text(client.replace("/items", "/jobs"), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(bridge, "_index_backend", unexpected)
        patch.setattr(indexer, "enrich", unexpected)
        result = build(cfg)
        assert result.selective and result.bridge.api_calls_matched == 1
    previous = snapshot(cfg)
    build(cfg, full=True)
    assert snapshot(cfg) == previous
    backend.write_text(code, encoding="utf-8")
    api.write_text(client, encoding="utf-8")
    _check_selective(cfg, True)
    cfg.bridge.enabled = False
    _check_selective(cfg, False)


def test_selective_fallback_for_imports_aliases_membership_and_errors(tmp_path):
    cfg = load_config(cwd=tmp_path)
    for name in ("one", "two"):
        (tmp_path / f"{name}.ts").write_text("export function save(){}", encoding="utf-8")
    view = tmp_path / "view.ts"
    view.write_text("import {save} from './one'\nexport function view(){save()}", encoding="utf-8")
    build(cfg)
    view.write_text("import {save} from './two'\nexport function view(){save()}", encoding="utf-8")
    _check_selective(cfg, False)
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    _check_selective(cfg, False)
    view.rename(tmp_path / "page.ts")
    _check_selective(cfg, False)
    new = tmp_path / "new.py"
    new.write_text("def bad(:", encoding="utf-8")
    assert _check_selective(cfg, False).parse_errors
    new.write_text("def bad(): pass", encoding="utf-8")
    assert not _check_selective(cfg, False).parse_errors
    new.unlink()
    _check_selective(cfg, False)
