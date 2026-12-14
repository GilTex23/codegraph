"""Exercise ownership and isolation without network calls or real PATH changes."""

import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def bootstrap(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "installer.py"
    spec = importlib.util.spec_from_file_location("installer", path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setattr(tool.shutil, "which", lambda name: None)
    return tool


@pytest.mark.parametrize("windows", [True, False])
def test_install_update_remove(bootstrap, tmp_path, monkeypatch, windows):
    bootstrap.WINDOWS = windows
    home = tmp_path / ("Codegraph" if windows else ".local/share/codegraph")
    profile = tmp_path / ".zshrc"
    profile.write_text("# existing settings\n", encoding="utf-8")
    project = tmp_path / "app/.venv"
    project.mkdir(parents=True)
    for name in ("VIRTUAL_ENV", "PIP_TARGET", "PYTHONPATH", "PIP_PYTHON"):
        monkeypatch.setenv(name, str(project))
    calls = []

    def create(self, directory):
        assert directory == home / "venv"
        directory.mkdir(exist_ok=True)
        (directory / "pyvenv.cfg").touch()

    def run(command, *, env, check, **kwargs):
        assert Path(command[0]).is_relative_to(home / "venv")
        assert check and str(project) not in env.values()
        calls.append(command)

    monkeypatch.setattr(bootstrap.venv.EnvBuilder, "create", create)
    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    for args in ([], ["--editable"]):
        monkeypatch.setattr(bootstrap.sys, "argv", ["installer.py", *args])
        bootstrap.main()
        record = json.loads((home / "installation.json").read_text(encoding="utf-8"))
        assert record["editable"] == bool(args)
        assert ("-e" in calls[-3]) == bool(args)
        assert calls[-3][-1] == ".[all]"
        assert calls[-2][-1] == "check"
        assert calls[-1] == [record["command"], "--version"]
    assert profile.read_text(encoding="utf-8").count("# codegraph") == int(not windows)
    (home / "extra.txt").touch()
    monkeypatch.setattr(bootstrap.sys, "argv", ["installer.py", "--uninstall"])
    bootstrap.main()
    assert not (home / "venv").exists()
    assert (home / "extra.txt").is_file()
    assert profile.read_text(encoding="utf-8") == "# existing settings\n"
    assert project.is_dir() and not list(project.iterdir())


def test_existing_unowned_environment_is_preserved(bootstrap, tmp_path, monkeypatch):
    bootstrap.WINDOWS = True
    env = tmp_path / "Codegraph/venv"
    env.mkdir(parents=True)
    marker = env / "pyvenv.cfg"
    marker.touch()
    for args in ([], ["--uninstall"]):
        monkeypatch.setattr(bootstrap.sys, "argv", ["installer.py", *args])
        with pytest.raises(SystemExit, match="No managed installation"):
            bootstrap.main()
        assert marker.exists()
