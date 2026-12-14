"""Field evidence, typed service calls and HTTP/JSX continuity."""

from contextlib import closing

from codegraph.cli import main
from codegraph.config import load_config
from codegraph.db import Database
from codegraph.indexer import build
from codegraph.init_project import detect
from codegraph.server.tools import GraphTools
from codegraph.tokens import token_count


def make_project(root):
    files = {
        "dbmodels.py": """from sqlalchemy.orm import mapped_column, Mapped
class Order:
    __tablename__ = "orders"
    id: Mapped[int]
    status = mapped_column("state")
""",
        "dto.py": """from pydantic import BaseModel
class Summary(BaseModel):
    status: str
class OrderOut(Summary): pass
""",
        "service.py": """from dbmodels import Order as DbOrder
from dto import OrderOut
from sqlalchemy import select, update
async def find(db, key) -> DbOrder:
    return await db.get(DbOrder, key)
async def change(db, key):
    row = await find(db,key)
    row.status = 'ready'
    return OrderOut(status=row.status)
async def scalar(session):
    item=await session.scalar(select(DbOrder).where(DbOrder.status=='done'))
    item.status = 'done'
async def bulk(session):
    await session.execute(update(DbOrder).where(DbOrder.id==5).values(status='ok'))
async def result(session):
    rows=await session.execute(select(DbOrder))
    obj=rows.scalar_one_or_none()
    return obj.status
async def wrong(db):
    unknown=await db.scalar(select(DbOrder.id))
    unknown.status='x'
    obj=await db.get(DbOrder,1)
    obj=object()
    obj.status='x'
    await db.commit()
""",
        "unrelated.py": """from third_party import Order
def other(row: Order):
    row.status = 'x'
""",
        "app.py": """from fastapi import FastAPI
from dto import OrderOut
from service import change
app=FastAPI()
@app.post('/orders/{id}',response_model=OrderOut)
async def save(id, db):
    return await change(db,id)
""",
        "test_app.py": "def test_save(client): client.post('/orders/{id}')\n",
        "api.js": "export const submit = id => fetch(`/orders/${id}`, {method:'POST'})\n",
        "hooks.ts": "import {submit} from './api.js'\n"
        "export function useSave(){return submit(1)}\n",
        "router.tsx": """import {Route as R} from 'react-router-dom'
import {Page} from './view'
export function Root(){return <R path="/panel">
    <R path="orders" element={<Auth><Page/></Auth>}/>
    <R path={dynamic} element={<Page/>}/>
</R>}
""",
        "view.jsx": "import {useSave} from './hooks'\n"
        "export function Page(){useSave(); return <main/>}\n",
    }
    for path, text in files.items():
        (root / path).write_text(text, encoding="utf-8")
    (root / ".codegraph.toml").write_text(
        '[bridge]\nenabled=true\nfrontend_api_dir="api.js"\n', encoding="utf-8"
    )
    cfg = load_config(cwd=root)
    build(cfg)
    return cfg


def test_trace_layers_and_context(tmp_path, capsys):
    cfg = make_project(tmp_path)
    assert "javascript" in detect(tmp_path).languages
    with closing(GraphTools(cfg)) as tools:
        output = tools.trace_field("Order.status")
        assert "orders.state" in output
        for expected in (
            "change  service.py",
            "scalar  service.py",
            "bulk  service.py",
            "result  service.py",
            "Filters (1)",
            "OrderOut.status",
            "save → change",
            "response OrderOut dto.py",
            "POST /orders/{id}",
            "submit  api.js",
            "route /panel/orders · Page → useSave → submit → POST /orders/{id} → save → change",
            "test_save  test_app.py",
        ):
            assert expected in output, output
        callers = tools.get_callers("Page")
        assert callers.count("route /") == 1 and "route /panel/orders" in callers
        assert "wrong" not in output and "other" not in output
        assert tools.context("Кто меняет Order.status?") == output
        assert tools.trace_field("orders.state") == output
        assert token_count(tools.trace_field("Order.status", 40)) <= 40
        assert "no indexed ORM" in tools.trace_field("Other.status")
    assert main(["trace-field", "Order.status", "--config", str(tmp_path)]) == 0
    assert "OrderOut.status" in capsys.readouterr().out


def test_trace_refresh_and_duplicate_models(tmp_path):
    cfg = make_project(tmp_path)
    service = tmp_path / "service.py"
    service.write_text(
        service.read_text(encoding="utf-8")
        .replace("row.status = 'ready'", "pass")
        .replace("status=row.status", "status='ok'"),
        encoding="utf-8",
    )
    assert build(cfg).selective
    with closing(GraphTools(cfg)) as tools:
        trace = tools.trace_field("Order.status")
        assert "change  service.py" not in trace and "OrderOut.status" not in trace
    (tmp_path / "other.py").write_text(
        """from sqlalchemy.orm import mapped_column
class Order:
    __tablename__='archive'
    status=mapped_column()
""",
        encoding="utf-8",
    )
    build(cfg)
    with closing(GraphTools(cfg)) as tools:
        assert "Ambiguous" in tools.trace_field("Order.status")
        assert "bulk" in tools.trace_field("orders.state")
        assert "bulk" not in tools.trace_field("archive.status")
        (tmp_path / "dbmodels.py").write_text("# stale", encoding="utf-8")
        assert "Stale" in tools.trace_field("orders.state")


def test_interface_dispatch_is_conservative(tmp_path):
    (tmp_path / "port.ts").write_text("export interface Store { save():void }", encoding="utf-8")
    source = """import {Store as Port} from './port'
class A implements Port {save(){}}
class B {save(){}}
function write(store:Port){store.save()}
"""
    path = tmp_path / "use.ts"
    path.write_text(source, encoding="utf-8")
    cfg = load_config(cwd=tmp_path)
    build(cfg)
    with closing(GraphTools(cfg)) as tools:
        assert "write" in tools.get_callers("A.save")
        assert "heuristic" in tools.get_callees("write")
    path.write_text(source.replace("class B {", "class B implements Port {"), encoding="utf-8")
    assert not build(cfg).selective
    with Database.open_readonly(cfg.db_path) as db:
        assert (
            db.conn.execute("SELECT dst_id FROM edges WHERE dst_full='store.save'").fetchone()[0]
            is None
        )


def test_query_callback_is_not_a_direct_call(tmp_path):
    cfg = make_project(tmp_path)
    (tmp_path / "view.jsx").write_text(
        """import {useMutation as useEdit} from '@tanstack/react-query'
import {submit} from './api.js'
export function Page(){useEdit({mutationFn:submit}); return <section/>}
export function Fake(useEdit){useEdit({mutationFn:submit}); return <div/>}
export function Shadow(){useEdit({mutationFn:submit,...options}); return <div/>}
""",
        encoding="utf-8",
    )
    build(cfg)
    with closing(GraphTools(cfg)) as tools:
        output = tools.trace_field("orders.state")
        assert "Page [React Query mutationFn] → submit" in output, output
        assert "Fake" not in output and "Shadow" not in output
        assert "Page" not in tools.get_callers("submit")


def test_lazy_route_evidence(tmp_path):
    cfg = make_project(tmp_path)
    (tmp_path / "view.jsx").write_text(
        """import {submit} from './api.js'
export default function Page(){submit(); return <div/>}
""",
        encoding="utf-8",
    )
    (tmp_path / "router.tsx").write_text(
        """import {Route} from 'react-router'
import {lazyWithRetry as loader, fake} from './utils'
const Screen = loader('key', () => import('./view'))
const Other = fake('key', () => import('./view'))
export function Router(){return <>
  <Route path="/orders" element={<Screen/>}/>
  <Route path="/other" element={<Other/>}/>
  <Route path="/unknown" {...options} element={<Screen/>}/>
</>}
""",
        encoding="utf-8",
    )
    build(cfg)
    with closing(GraphTools(cfg)) as tools:
        output = tools.trace_field("orders.state")
        assert "route /orders · Page → submit" in output, output
        calls = tools.get_callers("Page")
        assert "[heuristic]" in calls and "route /orders" in calls
        assert "/other" not in calls and "/unknown" not in calls


def test_quality_stdlib_and_fields(tmp_path):
    from codegraph.diagnostics import quality

    cfg = make_project(tmp_path)
    (tmp_path / "sample.py").write_text(
        """import json as codec
from pathlib import Path
from third_party import send
def use():
    send(codec.dumps(Path('test')))
""",
        encoding="utf-8",
    )
    build(cfg)
    with closing(GraphTools(cfg)) as tools:
        calls = tools.get_callees("use")
        assert calls.count("stdlib") == 2 and "send  third-party" in calls, calls
    report = quality(cfg)
    assert "stdlib calls: 2" in report and "ORM columns" in report and "React Router" in report


def test_sqlalchemy_session_alias_and_dict_keys(tmp_path):
    cfg = make_project(tmp_path)
    (tmp_path / "extra.py").write_text(
        """from dbmodels import Order
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession as Session
async def close(conn: Session):
    item = await conn.scalar(sa.select(Order))
    item.status = 'closed'
async def patch(conn: Session):
    await conn.execute(sa.update(Order).values({Order.status:'ready'}))
def class_patch():
    Order.status = 'x'
""",
        encoding="utf-8",
    )
    build(cfg)
    with closing(GraphTools(cfg)) as tools:
        output = tools.trace_field("Order.status")
        assert "close  extra.py" in output and "patch  extra.py" in output, output
        assert output.count("patch  extra.py") == 1 and "class_patch" not in output


def test_local_callback_does_not_cross_scopes(tmp_path):
    (tmp_path / "a.js").write_text(
        "function box(){function remove(){} remove()}\nfunction other(){remove()}", encoding="utf-8"
    )
    (tmp_path / "b.jsx").write_text("function View(){remove(); return <div/>}", encoding="utf-8")
    cfg = load_config(cwd=tmp_path)
    build(cfg)
    with closing(GraphTools(cfg)) as tools:
        output = tools.get_callers("remove")
        assert "box" in output and "other" not in output and "View" not in output


def test_mcp_field_usage(tmp_path):
    import asyncio

    from codegraph.usage import render_usage, usage_path, usage_report
    from test_usage import call_tools

    cfg = make_project(tmp_path)
    result = asyncio.run(
        call_tools(
            tmp_path,
            "test",
            [
                ("context", {"task": "private prompt Order.status?"}),
                ("trace_field", {"name": "orders.state", "max_tokens": 40}),
                ("context", {"task": "OrderOut"}),
            ],
        )
    )
    assert not any(item.is_error for item in result)
    report = usage_report(usage_path(cfg), None, 10)
    assert report["calls"] == 3 and report["context_modes"]["field"] == 1
    assert report["quality"] == {"declaration_only": 1, "truncated": 1}
    assert report["selection_counts"]["relationships_calls"] == 2
    assert "private" not in str(report) and "relationships across 2" in render_usage(report)


def test_js_discovery_incremental_and_language_boundary(tmp_path):
    (tmp_path / "backend.py").write_text("def python_only(): pass\n", encoding="utf-8")
    (tmp_path / "lib.mjs").write_text("export function run(){}", encoding="utf-8")
    (tmp_path / "legacy.cjs").write_text("function older(){}", encoding="utf-8")
    entry = tmp_path / "app.js"
    entry.write_text(
        "import {run} from './lib.mjs'\nfunction use(){run(); python_only()}", encoding="utf-8"
    )
    cfg = load_config(cwd=tmp_path)
    assert build(cfg).files == 4
    with closing(GraphTools(cfg)) as tools:
        assert "use" in tools.get_callers("run")
        assert "use" not in tools.get_callers("python_only")
    entry.write_text(
        "import {run} from './lib.mjs'\nfunction use(){python_only()}", encoding="utf-8"
    )
    assert build(cfg).selective
    with closing(GraphTools(cfg)) as tools:
        assert "use" not in tools.get_callers("run")
    cfg.index.languages = ["python", "typescript"]
    assert build(cfg).files == 1
