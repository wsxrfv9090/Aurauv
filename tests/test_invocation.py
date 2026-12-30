from __future__ import annotations

import pytest

from aurauv.errors import AurauvError
from aurauv.invocation import parse_invocation


def test_namespaced_options_are_removed_before_uv_command() -> None:
    parsed = parse_invocation(
        [
            "--aura-route",
            "accelerator=cuda",
            "--aura-fallback=accelerator=cpu",
            "--offline",
            "sync",
            "--locked",
        ]
    )
    assert parsed.command == "sync"
    assert parsed.uv_args == ("--offline", "sync", "--locked")
    assert parsed.aura.route_overrides == {"accelerator": "cuda"}
    assert parsed.aura.fallback_overrides == {"accelerator": "cpu"}


def test_aura_option_after_uv_command_is_preserved_for_uv() -> None:
    parsed = parse_invocation(["run", "python", "--aura-route", "x=y"])
    assert parsed.aura.route_overrides == {}
    assert parsed.uv_args == ("run", "python", "--aura-route", "x=y")


def test_invalid_assignment_fails() -> None:
    with pytest.raises(AurauvError, match="ROUTE=OPTION"):
        parse_invocation(["--aura-route", "cuda", "sync"])


def test_uv_global_option_value_named_like_command_is_not_misparsed() -> None:
    parsed = parse_invocation(["--project", "run", "sync"])
    assert parsed.uv_args == ("--project", "run", "sync")
    assert parsed.command == "sync"
    assert parsed.command_index == 2


def test_friendly_accelerator_aliases_are_namespaced() -> None:
    parsed = parse_invocation(
        [
            "--aura-device",
            "cuda",
            "--aura-fallback",
            "cpu",
            "--aura-no-route",
            "sync",
        ]
    )
    assert parsed.aura.route_overrides == {"accelerator": "cuda"}
    assert parsed.aura.fallback_overrides == {"accelerator": "cpu"}
    assert parsed.aura.no_route is True
    assert parsed.uv_args == ("sync",)


def test_child_project_and_aura_flags_after_run_are_not_wrapper_options() -> None:
    parsed = parse_invocation(
        ["--aura-device", "cpu", "run", "python", "--project", "child", "--aura-no-route"]
    )
    assert parsed.aura.route_overrides == {"accelerator": "cpu"}
    assert parsed.aura.no_route is False
    assert parsed.uv_args == (
        "run",
        "python",
        "--project",
        "child",
        "--aura-no-route",
    )


@pytest.mark.parametrize('command', ['workspace', 'future-command'])
def test_unknown_command_preserves_its_entire_argument_stream(command: str) -> None:
    args = [command, 'run', '--aura-no-route', 'aura', 'version']
    parsed = parse_invocation(args)
    assert parsed.command == command
    assert parsed.command_index == 0
    assert parsed.uv_args == tuple(args)
    assert parsed.special_command is None
    assert parsed.aura.no_route is False


def test_global_separator_is_forwarded_without_consuming_aura_options() -> None:
    args = ['--', 'sync', '--aura-no-route']
    parsed = parse_invocation(args)
    assert parsed.uv_args == tuple(args)
    assert parsed.command is None
    assert parsed.aura.no_route is False


@pytest.mark.parametrize("option,value", [
    ("--python-preference", "only-system"),
    ("--python-fetch", "never"),
    ("--preview-features", "all"),
    ("--preview-feature", "all"),
    ("--trusted-host", "localhost"),
    ("--tls-ca-store", "system"),
    ("--variants-target", "config.py"),
    ("--variants-target", "run"),
])
def test_current_global_value_options_do_not_hide_the_command(option, value) -> None:
    args = [option, value, "--aura-no-input", "sync"]
    parsed = parse_invocation(args)
    assert parsed.command == "sync"
    assert parsed.command_index == 2
    assert parsed.uv_args == (option, value, "sync")
    assert parsed.aura.no_input is True


def test_inline_global_values_keep_script_and_child_boundary():
    flags = ["--tls-ca-store=bundled", "--variants-target=target file.py"]
    parsed = parse_invocation([*flags, "--aura-no-input", "app.py", "--aura-yes"])
    assert parsed.script_path == "app.py"
    assert parsed.command_index == len(flags)
    assert parsed.aura.no_input and not parsed.aura.assume_yes
    assert parsed.uv_args == (*flags, "run", "--no-sync", "python", "app.py", "--aura-yes")


@pytest.mark.parametrize("script", ["test1.py", "./tools/check.py", "/tmp/a file.py", "check.PY"])
def test_python_file_shortcut_preserves_child_argument_boundary(script):
    child = ["--help", "--aura-no-route", "--isolated", "--", "two words"]
    parsed = parse_invocation([script, *child])
    assert parsed.script_path == script
    assert parsed.command == "run"
    assert parsed.command_index == 0
    assert parsed.uv_args == ("run", "--no-sync", "python", script, *child)
    assert parsed.aura.no_route is False


def test_shortcut_retains_wrapper_and_global_options():
    parsed = parse_invocation([
        "--aura-device", "cuda", "--offline", "--project", "project.py",
        "script.py", "--aura-device", "cpu",
    ])
    assert parsed.aura.route_overrides == {"accelerator": "cuda"}
    assert parsed.command_index == 3
    assert parsed.uv_args == (
        "--offline", "--project", "project.py", "run", "--no-sync", "python",
        "script.py", "--aura-device", "cpu",
    )


@pytest.mark.parametrize("arguments", [
    ["run", "python", "test1.py"],
    ["run", "--no-sync", "python", "test1.py"],
    ["sync"], ["future-command", "test1.py"],
    ["--project", "project.py", "sync"],
    ["--", "test1.py"],
])
def test_explicit_commands_and_option_values_are_not_shortcuts(arguments):
    parsed = parse_invocation(arguments)
    assert parsed.script_path is None
    assert parsed.uv_args == tuple(arguments)
