from __future__ import annotations

from pathlib import Path
import os
import subprocess

import pytest

from aurauv.config import load_config
from aurauv.errors import AurauvError
from aurauv.models import EnvironmentIdentity, RouteSelection, Topology
from aurauv.process import CommandRunner
from aurauv.runtime import find_uv, uv_version
from aurauv.state import read_route_state, write_state


def _configured_project(tmp_path: Path) -> tuple[Path, object]:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '''[project]
name = "state-demo"
version = "0.1.0"
requires-python = ">=3.11"

[project.optional-dependencies]
a = []
b = []

[tool.uv]
conflicts = [[{ extra = "a" }, { extra = "b" }]]

[tool.aurauv]
schema-version = 1
project = "State demo"
minimum-uv = "0.10.0"
python-install-policy = "never"
uv-update-policy = "never"

[tool.aurauv.routes.runtime]
default = "a"
providers = []

[tool.aurauv.routes.runtime.options.a]
extras = ["a"]

[tool.aurauv.routes.runtime.options.b]
extras = ["b"]
''',
        encoding="utf-8",
    )
    return root, load_config(root)


def test_find_uv_rejects_invalid_configured_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing-uv"
    monkeypatch.setenv("AURAUV_UV", str(missing))
    with pytest.raises(AurauvError, match="not runnable"):
        find_uv()


def test_state_is_bound_to_existing_environment_and_machine_signature(
    tmp_path: Path,
) -> None:
    root, config = _configured_project(tmp_path)
    topology = Topology(
        invocation_root=root,
        environment_owner=root,
        kind="standalone",
        is_workspace_member=False,
        is_workspace_root=False,
        is_git_submodule=False,
        superproject_root=None,
        git_submodule_paths=(),
        uv_workspace_members=(root,),
    )
    environment = EnvironmentIdentity(
        target="project",
        path=root / ".venv",
        state_path=root / ".aurauv/state/demo.json",
    )
    environment.path.mkdir()
    selection = RouteSelection(
        route="runtime",
        requested="a",
        selected="a",
        origin="test",
    )
    signature = {"base": {"machine": "one"}, "providers": {}}
    write_state(
        config,
        topology,
        environment,
        {"runtime": selection},
        {},
        uv_version="uv 0.10.0",
        python_executable=Path("/python"),
        python_version="3.13",
        pyproject_sha256="x",
        lock_sha256=None,
        machine_signature=signature,
    )

    assert read_route_state(
        config,
        topology,
        environment,
        refresh=False,
        machine_signature=signature,
    ) == {"runtime": "a"}
    assert read_route_state(
        config,
        topology,
        environment,
        refresh=False,
        machine_signature={"base": {"machine": "two"}, "providers": {}},
    ) == {}

    environment.path.rmdir()
    assert read_route_state(
        config,
        topology,
        environment,
        refresh=False,
        machine_signature=signature,
    ) == {}


@pytest.mark.skipif(os.name != "posix", reason="Unix executable shim contract")
@pytest.mark.parametrize("configured", [False, True])
def test_uv_shim_is_invoked_by_its_tool_name(tmp_path, monkeypatch, configured):
    dispatcher = tmp_path / "dispatcher"
    dispatcher.write_text(
        '#!/bin/sh\ncase "$0" in\n'
        '  */uv) printf "uv 0.13.4 (7456b60bc 2026-10-20)\\n" ;;\n'
        '  *) printf "mise 2026.11.4\\n" ;;\nesac\n',
        encoding="utf-8",
    )
    dispatcher.chmod(0o755)
    shim = tmp_path / "uv"
    shim.symlink_to(dispatcher)
    monkeypatch.delenv("AURAUV_UV", raising=False)
    if configured:
        monkeypatch.setenv("AURAUV_UV", str(shim))
    else:
        monkeypatch.setenv("PATH", str(tmp_path))

    selected = find_uv()
    assert selected == shim
    assert uv_version(selected, CommandRunner())[1] == (0, 13, 4)


@pytest.mark.parametrize("output", ["mise 2026.11.4", "Python 3.13.8", ""])
def test_non_uv_version_is_rejected(monkeypatch, output):
    runner = CommandRunner()
    monkeypatch.setattr(
        runner, "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, output, ""),
    )
    with pytest.raises(AurauvError, match="did not report a uv version"):
        uv_version(Path("/wrong/executable"), runner)
