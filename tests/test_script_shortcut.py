"""Behavioral checks for script arguments, environment ownership, and setup policy."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def _project(tmp_path: Path, uv_path: Path, *, environment: bool = True) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        f'''[project]
name = "shortcut-demo"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["aurauv-shortcut-must-not-install==9999"]

[project.optional-dependencies]
local = []

[tool.aurauv]
schema-version = 1
python-request = "{sys.version_info.major}.{sys.version_info.minor}"
python-install-policy = "always"
uv-update-policy = "always"

[tool.aurauv.routes.runtime]
default = "local"
providers = []

[tool.aurauv.routes.runtime.options.local]
extras = ["local"]
''', encoding="utf-8",
    )
    if environment:
        subprocess.run(
            [str(uv_path), "venv", "--offline", "--python", sys.executable, str(project / ".venv")],
            check=True, text=True, capture_output=True,
        )
    return project


def _script(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '# /// script\n# dependencies = ["aurauv-inline-must-not-install==9999"]\n# ///\n'
        'import json, os, sys\n'
        'print(json.dumps({"prefix": sys.prefix, "cwd": os.getcwd(), "argv": sys.argv[1:]}))\n'
        'if "exit-23" in sys.argv: raise SystemExit(23)\n',
        encoding="utf-8",
    )


def _run(cwd: Path, uv_path: Path, *args: str, active: Path | None = None):
    environment = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "AURAUV_UV": str(uv_path),
        "UV_PYTHON_DOWNLOADS": "never",
    }
    environment.pop("VIRTUAL_ENV", None)
    environment.pop("UV_PROJECT_ENVIRONMENT", None)
    if active is not None:
        environment["VIRTUAL_ENV"] = str(active)
        executable_dir = active / ("Scripts" if os.name == "nt" else "bin")
        environment["PATH"] = str(executable_dir) + os.pathsep + environment.get("PATH", "")
    return subprocess.run(
        [sys.executable, "-m", "aurauv", "--offline", *args],
        cwd=cwd, env=environment, check=False, text=True, capture_output=True,
    )


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("location", ["test1.py", "scripts/two words.py", "absolute"])
def test_shortcut_uses_existing_environment_without_resolving_dependencies(tmp_path, uv_path, active, location):
    project = _project(tmp_path, uv_path)
    script = project / ("absolute.py" if location == "absolute" else location)
    _script(script)
    invocation = str(script) if location == "absolute" else location
    arguments = ["--help", "--aura-no-route", "--isolated", "--", "two words"]
    before = (project / "pyproject.toml").read_bytes()
    result = _run(project, uv_path, invocation, *arguments, active=project / ".venv" if active else None)
    assert result.returncode == 0, result.stderr + result.stdout
    payload = json.loads(next(line for line in result.stdout.splitlines() if line.startswith("{")))
    assert Path(payload["prefix"]) == project / ".venv"
    assert Path(payload["cwd"]) == project
    assert payload["argv"] == arguments
    assert (project / "pyproject.toml").read_bytes() == before
    assert not (project / "uv.lock").exists()
    assert not (project / ".aurauv").exists()


@pytest.mark.parametrize("kind", ["missing", "empty", "broken"])
def test_missing_environment_fails_without_automatic_setup(tmp_path, uv_path, kind):
    project = _project(tmp_path, uv_path, environment=False)
    _script(project / "test1.py")
    if kind != "missing":
        executable_dir = project / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        executable_dir.mkdir(parents=True)
        if kind == "broken":
            if os.name == "nt":
                pytest.skip("Unix dangling-interpreter regression")
            (executable_dir / "python").symlink_to(project / "absent-python")
    before = set(project.rglob("*"))
    result = _run(
        project, uv_path, "--aura-yes", "--aura-install-python", "--aura-update-uv", "test1.py",
    )
    assert result.returncode != 0
    assert "No usable Python environment" in result.stderr
    assert "aurauv sync" in result.stderr
    assert set(project.rglob("*")) == before


def test_shortcut_preserves_exit_status_and_missing_file_diagnostic(tmp_path, uv_path):
    project = _project(tmp_path, uv_path)
    _script(project / "test1.py")
    assert _run(project, uv_path, "test1.py", "exit-23").returncode == 23
    missing = _run(project, uv_path, "missing.py")
    assert missing.returncode == 2
    assert "missing.py" in missing.stderr
    assert not (project / "uv.lock").exists()


@pytest.mark.parametrize("use_directory", [False, True])
def test_shortcut_keeps_workspace_owner_and_invocation_directory(tmp_path, uv_path, use_directory):
    project = _project(tmp_path, uv_path)
    member = project / "member"
    member.mkdir()
    with (project / "pyproject.toml").open("a") as file:
        file.write('\n[tool.uv.workspace]\nmembers = ["member"]\n')
    (member / "pyproject.toml").write_text(
        '[project]\nname="shortcut-member"\nversion="0.1.0"\nrequires-python=">=3.11"\n',
        encoding="utf-8",
    )
    _script(member / "test1.py")
    arguments = ["--directory", str(member), "test1.py"] if use_directory else ["test1.py"]
    result = _run(tmp_path if use_directory else member, uv_path, *arguments)
    assert result.returncode == 0, result.stderr + result.stdout
    payload = json.loads(next(line for line in result.stdout.splitlines() if line.startswith("{")))
    assert Path(payload["prefix"]) == project / ".venv"
    assert Path(payload["cwd"]) == member
    assert not (member / ".venv").exists()
    assert not (project / "uv.lock").exists()
    assert not (project / ".aurauv").exists()
