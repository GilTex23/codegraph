"""Project upgrades must preserve personal choices, text, Git state and usage."""

import json
import subprocess
import tomllib

import pytest

from codegraph.cli import main
from codegraph.config import CONFIG_VERSION, load_config
from codegraph.init_project import SERVER_TOOLS, codegraph_executable
from codegraph.usage import usage_path


@pytest.fixture
def legacy(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web/app.jsx").write_text("export function App(){return <div/>}", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("custom/\n.codegraph/\n", encoding="utf-8")
    (tmp_path / ".codegraph.toml").write_text(
        """# Мой проект
[project]
db_path = ".codegraph/custom.db"
[index] # local
include = ["web/"]
languages = [
    "typescript", # legacy
    "python",
]
exclude = ["custom/**"]
python_interpreter = "env/python"
[server]
max_results = 14
record_usage = false
[bridge]
enabled = true
frontend_base_path = "/api"
[bridge.frontend_wrappers]
send = "request-object"
""",
        encoding="utf-8",
        newline="\r\n",
    )
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text(
        """[mcp_servers.codegraph]
command = "old"
enabled = false
args = [
    "serve", "--config", "old.toml"
]
disabled_tools = ["get_neighbors"]
[mcp_servers.codegraph.tools.context]
approval_mode = "prompt"

[other] # keep this
some = 42
""",
        encoding="utf-8",
    )
    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "codegraph": {"command": "old", "env": {"K": "V"}},
                    "other": {"command": "keep"},
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text(
        "Привет\n<!-- codegraph:start -->\nold\n<!-- codegraph:end -->\n\n\nTail", encoding="utf-8"
    )
    (tmp_path / "CLAUDE.md").write_text("Manual Codegraph notes", encoding="utf-8")
    return tmp_path


def snapshot(root):
    return {
        f.relative_to(root): (f.read_bytes(), f.stat().st_mtime_ns)
        for f in root.rglob("*")
        if f.is_file() and f.suffix not in (".db", ".db-shm", ".db-wal")
    }


def test_preview_then_upgrade(legacy, capsys):
    args = ["upgrade", "--config", str(legacy)]
    before = snapshot(legacy)
    assert main([*args, "--dry-run"]) == 0
    assert "trace_field" in capsys.readouterr().out
    assert snapshot(legacy) == before and not (legacy / ".codegraph").exists()
    history = usage_path(load_config(legacy))
    history.parent.mkdir()
    history.write_bytes(b"keep")
    assert main(args) == 0
    cfg = load_config(legacy)
    assert cfg.db_path.is_file() and history.read_bytes() == b"keep"
    assert set(cfg.index.languages) == {"javascript", "typescript", "python"}
    assert cfg.index.include == ["web/"] and cfg.index.exclude == ["custom/**"]
    assert cfg.index.python_interpreter == "env/python" and not cfg.index.python_semantics
    assert not cfg.server.record_usage and cfg.server.max_results == 14
    assert cfg.bridge.frontend_wrappers == {"send": "request-object"}
    assert cfg.bridge.frontend_base_path == "/api"
    text = cfg.source.read_bytes().decode("utf-8")
    assert "# Мой проект\r\n" in text and "# legacy\r\n" in text
    assert tomllib.loads(text)["project"]["config_version"] == CONFIG_VERSION
    assert "trace_field" in (legacy / "AGENTS.md").read_text(encoding="utf-8")
    assert (legacy / "AGENTS.md").read_text(encoding="utf-8").endswith("\n\n\nTail")
    assert (legacy / "CLAUDE.md").read_text(encoding="utf-8") == "Manual Codegraph notes"
    codex = tomllib.loads((legacy / ".codex/config.toml").read_text(encoding="utf-8"))
    entry = codex["mcp_servers"]["codegraph"]
    assert not entry["enabled"] and entry["command"] == codegraph_executable()
    assert entry["args"] == ["serve", "--config", str(cfg.source)] and entry["cwd"] == str(legacy)
    assert codex["other"]["some"] == 42
    assert set(entry["tools"]) == set(SERVER_TOOLS) - {"get_neighbors"}
    assert entry["tools"]["context"]["approval_mode"] == "prompt"
    assert entry["tools"]["trace_field"]["approval_mode"] == "approve"
    assert "update_index" not in entry["tools"]
    claude = json.loads((legacy / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert claude["other"] == {"command": "keep"} and claude["codegraph"]["env"] == {"K": "V"}
    assert claude["codegraph"]["args"] == entry["args"]
    assert (legacy / ".gitignore").read_text(encoding="utf-8").count(".codegraph.toml") == 1
    assert main(["doctor", "--config", str(legacy)]) == 0
    after = snapshot(legacy)
    assert main(args) == 0
    assert snapshot(legacy) == after


def test_preserve_opt_out(legacy):
    args = ["upgrade", "--config", str(legacy), "--no-build", "--no-gitignore", "--no-instructions"]
    assert main([*args, "--keep-languages"]) == 0
    assert main(args) == 0
    assert load_config(legacy).index.languages == ["typescript", "python"]
    assert not (legacy / ".codegraph").exists()
    assert "old" in (legacy / "AGENTS.md").read_text(encoding="utf-8")
    assert ".codegraph.toml" not in (legacy / ".gitignore").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".mcp.json", "{"),
        (".codex/config.toml", "[oops"),
        ("AGENTS.md", "<!-- codegraph:start -->"),
        (".codegraph.toml", "[project]\nconfig_version = 99999"),
    ],
)
def test_preflight_leaves_files_alone(legacy, name, text):
    (legacy / name).write_text(text, encoding="utf-8")
    before = snapshot(legacy)
    assert main(["upgrade", "--config", str(legacy)]) == 2
    assert before == snapshot(legacy) and not (legacy / ".codegraph").exists()


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, encoding="utf-8", check=True
    ).stdout


def test_ignore_new_config_in_git(tmp_path):
    git(tmp_path, "init", "-q")
    assert main(["init", str(tmp_path), "--no-clients", "--no-build"]) == 0
    assert git(tmp_path, "check-ignore", ".codegraph.toml").strip() == ".codegraph.toml"


def test_share_and_existing_git_tracking(tmp_path, capsys):
    git(tmp_path, "init", "-q")
    assert main(["init", str(tmp_path), "--share-config", "--no-clients", "--no-build"]) == 0
    assert ".codegraph.toml" not in (tmp_path / ".gitignore").read_text(encoding="utf-8")
    git(tmp_path, "add", ".codegraph.toml")
    args = ["upgrade", "--config", str(tmp_path), "--no-build"]
    assert main([*args, "--share-config"]) == 0
    assert ".codegraph.toml" not in (tmp_path / ".gitignore").read_text(encoding="utf-8")
    before = git(tmp_path, "ls-files", "--stage")
    assert main(args) == 0
    assert "already tracked by Git" in capsys.readouterr().out
    assert git(tmp_path, "ls-files", "--stage") == before
    assert ".codegraph.toml" in (tmp_path / ".gitignore").read_text(encoding="utf-8")


def test_minimal_upgrade_without_clients(tmp_path):
    path = tmp_path / ".codegraph.toml"
    path.write_text("[index]\nlanguages=['python']\n", encoding="utf-8")
    assert main(["upgrade", "--config", str(path), "--no-build"]) == 0
    assert tomllib.loads(path.read_text(encoding="utf-8"))["server"]["record_usage"]
    assert load_config(path).index.languages == ["python"]
    assert not (tmp_path / ".codex").exists() and not (tmp_path / ".mcp.json").exists()


def test_repeat_after_user_edit(legacy):
    args = ["upgrade", "--config", str(legacy), "--no-build"]
    assert main(args) == 0
    config = legacy / ".codegraph.toml"
    content = config.read_text(encoding="utf-8").replace('"javascript",', "")
    config.write_text(content, encoding="utf-8")
    assert main(args) == 0
    assert config.read_text(encoding="utf-8") == content


def test_allow_list(legacy):
    path = legacy / ".codex/config.toml"
    path.write_text(
        '[mcp_servers.codegraph]\nenabled_tools=["trace_field","update_index"]\n', encoding="utf-8"
    )
    assert main(["upgrade", "--config", str(legacy), "--no-build"]) == 0
    entry = tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]["codegraph"]
    assert list(entry["tools"]) == ["trace_field"]
    assert entry["enabled_tools"] == ["trace_field", "update_index"]


def test_reject_concurrent_edit(legacy, monkeypatch):
    cfg = legacy / ".codegraph.toml"
    before = cfg.read_bytes()

    def concurrent_change(config):
        (legacy / "AGENTS.md").write_text("new notes", encoding="utf-8")
        from types import SimpleNamespace

        return SimpleNamespace(render=lambda: "done")

    monkeypatch.setattr("codegraph.indexer.build", concurrent_change)
    assert main(["upgrade", "--config", str(legacy)]) == 2
    assert cfg.read_bytes() == before
    assert (legacy / "AGENTS.md").read_text(encoding="utf-8") == "new notes"


def test_local_executable_allows_preview_but_not_mcp_rewrite(legacy, monkeypatch):
    from codegraph import registration

    exe = legacy / ".venv/Scripts/codegraph.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    monkeypatch.setattr(registration, "codegraph_executable", lambda: str(exe))
    monkeypatch.setattr(registration, "shared_executable", lambda: None)
    args = ["upgrade", "--config", str(legacy), "--no-build"]
    before = snapshot(legacy)
    assert main([*args, "--dry-run"]) == 0
    assert main(args) == 2
    assert snapshot(legacy) == before
    (legacy / ".codex/config.toml").write_text("[other]\n", encoding="utf-8")
    (legacy / ".mcp.json").write_text("{}", encoding="utf-8")
    assert main(args) == 0
