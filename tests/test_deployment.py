"""Trace declaration-only Linux deployment paths and a native RPC operation."""

from pathlib import Path

from codegraph.config import load_config
from codegraph.indexer import build
from codegraph.init_project import init_project
from codegraph.server.tools import GraphTools


def test_deployment_links_survive_an_incremental_build(tmp_path: Path):
    sources = {
        "agent/example/__main__.py": "def main(): pass\n",
        "backend/app.py": "def deployed_app(): pass\n",
        "backend/Dockerfile": 'CMD ["python", "-m", "uvicorn", "backend.app:deployed_app"]\n',
        "backend/Dockerfile.dockerignore": "SECURITY-IGNORED\n",
        "deploy/api.socket": "[Socket]\nListenStream=/run/example/api.sock\n",
        "deploy/api.service": "[Service]\nExecStart=/opt/venv/bin/python -m example _api\n",
        "deploy/refresh.timer": "[Timer]\nOnActiveSec=30s\nUnit=refresh.service\n",
        "deploy/refresh.service": "[Service]\nExecStart=/opt/venv/bin/python -I -m example tick\n",
        "deploy/compose.yaml": (
            "services:\n  backend:\n    build:\n      context: ..\n"
            "      dockerfile: backend/Dockerfile\n"
            "    volumes:\n      - /run/example:/run/example:ro\n"
        ),
        "install.sh": "source ./scripts/common.sh\n",
        "scripts/common.sh": "# Shared launcher\n",
    }
    for path, content in sources.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
    init_project(tmp_path, clients=(), update_gitignore=False)
    config = load_config(cwd=tmp_path)
    assert "deployment" in config.index.languages

    summary = build(config)
    assert summary.parse_errors == []
    assert summary.files == len(sources) - 1
    assert build(config).unchanged == summary.files
    tools = GraphTools(config)
    try:
        timer = tools.get_neighbors("refresh.timer", depth=2)
        assert "activates refresh.service" in timer
        assert "starts main  function  agent/example/__main__.py:1" in timer
        assert "tick" in tools.get_file_outline("deploy/refresh.service")
        outline = tools.get_neighbors("deploy/compose.yaml::backend", depth=2)
        assert "builds Dockerfile" in outline
        assert "starts deployed_app" in outline
        assert "mounts_socket api.socket" in outline
        assert "sources common.sh" in tools.get_neighbors("install.sh::install.sh")
    finally:
        tools.close()


def test_rpc_trace_uses_operation_dispatch_and_skips_gated_routes(tmp_path: Path):
    (tmp_path / "api.socket").write_text(
        "[Socket]\nListenStream=/run/example.sock\n", encoding="utf-8"
    )
    (tmp_path / "app.py").write_text(
        "from fastapi import FastAPI\n"
        "def native_call(): pass\n"
        "app = FastAPI()\n"
        "def endpoint(operation, gated=False):\n"
        "    def handler(): return operation\n"
        "    return handler\n"
        "app.add_api_route('/status', endpoint('status.get'))\n"
        "app.add_api_route('/later', endpoint('status.get', gated=True))\n"
        "class Agent:\n"
        "    def read(self, method):\n"
        "        if method == 'status.get': return self.status()\n"
        "    def status(self): return {}\n",
        encoding="utf-8",
    )
    (tmp_path / ".codegraph.toml").write_text(
        "[bridge]\nenabled = true\n[bridge.unix_rpc]\n"
        'socket_path = "/run/example.sock"\nclient = "app.py::native_call"\n'
        'handler_factory = "app.py::endpoint"\ndispatcher = "app.py::Agent.read"\n'
        'skip_when_true = "gated"\n',
        encoding="utf-8",
    )
    config = load_config(cwd=tmp_path)
    assert build(config).bridge.handled == 2
    build(config)
    tools = GraphTools(config)
    try:
        trace = tools.trace_endpoint("GET /status")
        assert "Unix RPC status.get via /run/example.sock  api.socket:1" in trace
        assert "RPC client native_call" in trace
        assert "native handler status" in trace
        assert trace.count("Unix RPC") == 1
        assert "Unix RPC" not in tools.trace_endpoint("GET /later")
        socket = tools.get_neighbors("api.socket")
        assert "<- rpc_socket native_call" in socket
        assert "/status" not in socket
    finally:
        tools.close()
