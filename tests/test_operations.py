"""Operation stages, their source evidence, and the standalone graph view."""

import json
from pathlib import Path

from codegraph.cli import main
from codegraph.config import load_config
from codegraph.db import Database
from codegraph.indexer import build
from codegraph.server.tools import GraphTools


def test_queued_rpc_operation_has_data_test_and_condition_evidence(tmp_path: Path):
    (tmp_path / "app.py").write_text(
        """\
import os
import sqlite3
from pathlib import Path
from fastapi import FastAPI

app = FastAPI()
STATE = Path("/var/example") / "records.json"

def native_call(): pass

def endpoint(operation):
    def handler(): return operation
    return handler

app.add_api_route('/dns', endpoint('dns.replace'), methods=['PUT'])
app.add_api_route('/operations/{job}', endpoint('jobs.get'))

class Journal:
    def setup(self):
        sqlite3.connect("jobs.db").execute("CREATE TABLE jobs (id TEXT)")
    def admit(self, method):
        self.db.execute("INSERT INTO jobs VALUES (?)", (method,))
    def work(self):
        return self.db.execute("SELECT id FROM jobs").fetchone()
    def finish(self, result):
        self.db.execute("UPDATE jobs SET id=?", (result,))
    def operation(self, job):
        return self.db.execute("SELECT id FROM jobs WHERE id=?", (job,)).fetchone()

class Agent:
    def submit(self, method):
        return self.journal.admit(method)
    def execute(self, entry):
        method = entry["method"]
        if method == "dns.replace":
            result = self.replace()
        else:
            return
        self.complete(result)
    def complete(self, result):
        self.journal.finish(result)
    def read(self, method):
        if method == "jobs.get":
            return self.journal.operation("current")
    def replace(self):
        if os.getenv("ALLOW_DNS"):
            STATE.write_text("{}")
        return "ok"

def worker(controller: Agent):
    entry = controller.journal.work()
    if entry is not None:
        controller.execute(entry)
""",
        encoding="utf-8",
    )
    (tmp_path / "ui.ts").write_text(
        "export function save() { return send({ path: '/dns', method: 'PUT' }); }\n"
        "export function poll(id: string) { return read(`/operations/${id}`); }\n",
        encoding="utf-8",
    )
    (tmp_path / "test_api.py").write_text(
        "def test_put(client): return client.put('/dns')\n", encoding="utf-8"
    )
    (tmp_path / "api.socket").write_text(
        "[Socket]\nListenStream=/run/example.sock\n", encoding="utf-8"
    )
    (tmp_path / ".codegraph.toml").write_text(
        """\
[bridge]
enabled = true
frontend_api_dir = "ui.ts"
[bridge.frontend_wrappers]
send = "request-object"
read = "get"
[bridge.unix_rpc]
socket_path = "/run/example.sock"
client = "app.py::native_call"
handler_factory = "app.py::endpoint"
dispatcher = "app.py::Agent.read"
[bridge.unix_rpc.async_operations]
submitter = "app.py::Agent.submit"
worker = "app.py::worker"
executor = "app.py::Agent.execute"
enqueue = "app.py::Journal.admit"
claim = "app.py::Journal.work"
finish = "app.py::Journal.finish"
receipt = "app.py::Journal.operation"
poll_operation = "jobs.get"
""",
        encoding="utf-8",
    )
    config = load_config(cwd=tmp_path)
    assert build(config).bridge.api_calls_matched == 2
    build(config)
    with Database.open_readonly(config.db_path) as db:
        assert (
            db.conn.execute("SELECT count(*) FROM nodes WHERE type='operation'").fetchone()[0] == 1
        )
        evidence = db.conn.execute(
            "SELECT e.evidence,e.condition,f.path FROM edges e "
            "JOIN nodes n ON n.id=e.dst_id JOIN files f ON f.id=e.evidence_file_id "
            "WHERE n.type='state_file' AND e.type='writes'"
        ).fetchone()
        assert tuple(evidence) == (
            "File access via STATE.write_text",
            "os.getenv('ALLOW_DNS')",
            "app.py",
        )
        assert (
            db.conn.execute(
                "SELECT count(*) FROM edges WHERE type='tests' AND dst_name='PUT /dns'"
            ).fetchone()[0]
            == 1
        )

    tools = GraphTools(config)
    try:
        trace = tools.trace_operation("dns.replace")
        for expected in (
            "Initiating UI: save",
            "HTTP route: PUT /dns",
            "Unix socket: /run/example.sock",
            "Worker: worker",
            "Handler: Agent.replace",
            "method == 'dns.replace'",
            "Persist result: Journal.finish",
            "Polling UI: poll",
            "sqlite_table.jobs",
            "Writes: /var/example/records.json",
            "ALLOW_DNS",
        ):
            assert expected in trace
        assert "test_api.py:" in tools.get_neighbors("PUT /dns")
    finally:
        tools.close()

    ui = tmp_path / "ui.ts"
    original = ui.read_text(encoding="utf-8")
    for route, expected in [("unrelated", 0), ("operations", 1)]:
        ui.write_text("\n" + original.replace("operations", route), encoding="utf-8")
        assert build(config).selective
        with Database.open_readonly(config.db_path) as db:
            rows = db.conn.execute("SELECT line FROM edges WHERE type='operation_ui'").fetchall()
            assert [r["line"] for r in rows] == [3] * expected
            assert (
                db.conn.execute("SELECT count(*) FROM nodes WHERE type='operation'").fetchone()[0]
                == 1
            )

    output = tmp_path / "graph.html"
    assert (
        main(
            [
                "view",
                "dns.replace",
                "--config",
                str(config.source),
                "--output",
                str(output),
                "--no-open",
            ]
        )
        == 0
    )
    html = output.read_text(encoding="utf-8")
    assert 'id="canvas"' in html
    assert "class CodeTopology" in html and "class CodeCanvas" in html
    assert "/* GRAPH_APP */" not in html
    snapshot = html.split('<script id="snapshot" type="application/json">')[1].split("</script>")[0]
    data = json.loads(snapshot)
    assert data["focus"] == "dns.replace"
    assert any(
        step["type"] == "operation_handler"
        for steps in data["operations"].values()
        for step in steps
    )
