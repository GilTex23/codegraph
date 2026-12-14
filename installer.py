"""Per-user Codegraph installation. Run through the platform scripts."""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import venv
from pathlib import Path

WINDOWS = os.name == "nt"
SOURCE = Path(__file__).resolve().parent
MARKER = "codegraph-installer-v1"


def update_profile(profile, line, remove):
    text = profile.read_text(encoding="utf-8") if profile.exists() else ""
    if remove:
        updated = "".join(s for s in text.splitlines(True) if s.rstrip("\n") != line)
    elif line in text.splitlines():
        return False
    else:
        updated = text + ("\n" if text and not text.endswith("\n") else "") + line + "\n"
    if updated != text:
        profile.write_text(updated, encoding="utf-8")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--editable", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--no-path", action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 11):  # noqa: UP036 - bootstrap runs before package checks
        sys.exit("Codegraph requires Python 3.11+")
    home = (
        Path(os.environ["LOCALAPPDATA"]) / "Codegraph"
        if WINDOWS
        else Path.home() / ".local" / "share" / "codegraph"
    )
    env = home / "venv"
    launcher = home / "bin" / ("codegraph.cmd" if WINDOWS else "codegraph")
    meta = home / "installation.json"
    if any(
        p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
        for p in (home, env, launcher.parent, launcher, meta)
    ):
        sys.exit(f"Refusing to modify linked installation at {home}")
    record = {"owner": MARKER}
    if meta.exists():
        record = json.loads(meta.read_text(encoding="utf-8"))
        if record.get("owner") != MARKER:
            sys.exit(f"Unknown installation at {home}")
    elif args.uninstall or env.exists() or launcher.exists():
        sys.exit(f"No managed installation at {home}")
    if not WINDOWS:
        profile = Path.home() / (
            ".zshrc"
            if os.environ.get("SHELL", "").endswith("zsh")
            else ".bashrc"
            if os.environ.get("SHELL", "").endswith("bash")
            else ".profile"
        )
        line = 'export PATH="$PATH":' + shlex.quote(str(launcher.parent)) + " # codegraph"
    if args.uninstall:
        if not WINDOWS and record.get("profile") in {".profile", ".bashrc", ".zshrc"}:
            update_profile(Path.home() / record["profile"], line, True)
        if env.exists():
            if env.resolve().parent != home.resolve() or not (env / "pyvenv.cfg").is_file():
                sys.exit(f"Unexpected environment at {env}")
            shutil.rmtree(env)
        launcher.unlink(missing_ok=True)
        meta.unlink()
        for directory in (launcher.parent, home):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        print("Removed Codegraph. Project configuration and indexes preserved.")
        return

    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not meta.exists():
        meta.write_text(json.dumps(record), encoding="utf-8")
    venv.EnvBuilder(with_pip=True).create(env)
    scripts = env / ("Scripts" if WINDOWS else "bin")
    python = scripts / ("python.exe" if WINDOWS else "python")
    command = scripts / ("codegraph.exe" if WINDOWS else "codegraph")
    clean = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "VIRTUAL_ENV",
            "PYTHONPATH",
            "PYTHONHOME",
            "PIP_TARGET",
            "PIP_PREFIX",
            "PIP_USER",
            "PIP_PYTHON",
            "PIP_ROOT",
        }
    }
    clean["PIP_CONFIG_FILE"] = os.devnull
    subprocess.run(
        [
            str(python),
            "-I",
            "-m",
            "pip",
            "install",
            "--upgrade",
            *(["-e"] if args.editable else []),
            ".[all]",
        ],
        env=clean,
        cwd=SOURCE,
        check=True,
    )
    subprocess.run([str(python), "-I", "-m", "pip", "check"], env=clean, check=True)
    subprocess.run([str(command), "--version"], env=clean, check=True)
    if WINDOWS:
        script = '@echo off\r\n"%~dp0..\\venv\\Scripts\\codegraph.exe" %*\r\n'
    else:
        script = "#!/bin/sh\nexec " + shlex.quote(str(command)) + ' "$@"\n'
        if not args.no_path and not record.get("profile") and update_profile(profile, line, False):
            record["profile"] = profile.name
    launcher.write_text(script, encoding="utf-8", newline="")
    if not WINDOWS:
        launcher.chmod(0o755)
    record.update(editable=args.editable, command=str(command))
    meta.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(f"Installed {command}")
    current = shutil.which("codegraph")
    if current and Path(current) not in (launcher, command):
        print(f"Warning: {current} shadows the shared command. Run {command} doctor.")
    print("Restart existing IDEs and terminals if necessary. Run codegraph init in your project.")


if __name__ == "__main__":
    main()
