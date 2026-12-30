from __future__ import annotations

from pathlib import Path
import tomllib

import pytest

from aurauv.errors import CommandError
from aurauv.member_lock import reconcile_member_lock
from aurauv.models import MemberSpec
from aurauv.process import CommandRunner
from helpers import make_wheel


def test_metadata_member_lock_is_generated_outside_workspace(tmp_path: Path, uv_path: Path) -> None:
    wheel = make_wheel(tmp_path, "member-dep", "member_dep")
    root = tmp_path / "root"
    member = root / "modules/member"
    member.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        """[project]\nname='root'\nversion='0.1.0'\nrequires-python='>=3.11'\n"
        "dependencies=['member']\n[tool.uv.sources]\nmember={workspace=true}\n"
        "[tool.uv.workspace]\nmembers=['modules/member']\n""",
        encoding="utf-8",
    )
    (member / "README.md").write_text("member", encoding="utf-8")
    (member / "pyproject.toml").write_text(
        "[project]\nname='member'\nversion='0.1.0'\nrequires-python='>=3.11'\n"
        f"dependencies=['member-dep @ {wheel.as_uri()}']\n",
        encoding="utf-8",
    )
    spec = MemberSpec(
        name="member",
        path=member,
        distribution="member",
        standalone_lock="metadata",
        metadata_files=("pyproject.toml", "uv.lock", "README.md"),
    )
    changed = reconcile_member_lock(
        uv_path,
        spec,
        CommandRunner(),
        check_only=False,
        env={"UV_PYTHON_DOWNLOADS": "never"},
        offline=True,
    )
    assert changed is True
    assert (member / "uv.lock").is_file()
    changed_again = reconcile_member_lock(
        uv_path,
        spec,
        CommandRunner(),
        check_only=False,
        env={"UV_PYTHON_DOWNLOADS": "never"},
        offline=True,
    )
    assert changed_again is False
    assert not (member / ".venv").exists()


def test_member_upgrade_keeps_current_lock_until_success(tmp_path, uv_path, monkeypatch):
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    make_wheel(wheels, "member-dep", "member_dep", "1.0")
    member = tmp_path / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(
        "[project]\nname='member'\nversion='1.0'\nrequires-python='>=3.11'\n"
        "dependencies=['member-dep']\n[tool.uv]\nno-index=true\n"
        f"find-links=['{wheels.as_uri()}']\n",
        encoding="utf-8",
    )
    spec = MemberSpec("member", member, "member", "metadata", ("pyproject.toml", "uv.lock"))

    def reconcile(*packages: str, check_only: bool = False) -> bool:
        return reconcile_member_lock(
            uv_path, spec, CommandRunner(), check_only=check_only, offline=True,
            env={"UV_PYTHON_DOWNLOADS": "never"}, upgrade_packages=packages,
        )

    lock = member / "uv.lock"
    assert reconcile()
    original = lock.read_bytes()
    make_wheel(wheels, "member-dep", "member_dep", "2.0")
    assert not reconcile("member-dep", check_only=True)
    assert not reconcile()
    assert lock.read_bytes() == original

    with pytest.raises(CommandError):
        reconcile("member-dep==3.0")
    assert lock.read_bytes() == original

    def fail_replace(source, destination):
        assert destination == lock and source.parent == member
        assert source.read_bytes() != original
        raise OSError("cannot replace lock")

    with monkeypatch.context() as patch:
        patch.setattr("aurauv.member_lock.os.replace", fail_replace)
        with pytest.raises(OSError, match="cannot replace lock"):
            reconcile("member-dep")
    assert lock.read_bytes() == original
    assert not list(member.glob(".uv.lock.*.tmp"))

    assert reconcile("member-dep")
    packages = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    assert {pkg["name"]: pkg["version"] for pkg in packages}["member-dep"] == "2.0"
    assert not reconcile("member-dep")
    assert not list(member.glob(".uv.lock.*.tmp"))
    assert not (member / ".venv").exists()
