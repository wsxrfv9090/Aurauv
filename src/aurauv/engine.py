"""Aurauv orchestration around uv's native project commands."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Collection, Iterable, Sequence

from .config import load_config
from .errors import (
    AurauvError,
    CommandError,
    ProviderVerificationError,
)
from .invocation import UV_GLOBAL_VALUE_OPTIONS
from .member_lock import reconcile_member_lock
from .models import (
    AuraOptions,
    AurauvConfig,
    EnvironmentIdentity,
    ParsedInvocation,
    PythonSelection,
    RouteSelection,
    Topology,
)
from .process import CommandRunner
from .providers import Provider, build_provider
from .routes import select_routes, selected_extras
from .runtime import (
    child_environment,
    confirm,
    ensure_python,
    ensure_uv_version,
    find_uv,
    uv_version,
)
from .state import (
    config_digest,
    environment_python,
    read_route_state,
    resolve_environment,
    write_state,
)
from .topology import discover_topology
from .transaction import MetadataTransaction
from .utils import (
    command_text,
    contains_option,
    file_sha256,
    info,
    insert_after_command,
    option_value,
    option_values,
    warn,
)


_MANAGED_COMMANDS = {"sync", "run", "add", "remove", "lock", "export", "tree"}
_ROUTED_COMMANDS = {"sync", "run", "export"}
_AURA_READ_ONLY_FLAGS = {"--check", "--dry-run", "--locked", "--frozen"}
_MEMBER_CHECK_ONLY_FLAGS = {"--check", "--dry-run", "--locked", "--frozen"}
_RUN_EPHEMERAL_FLAGS = {"--no-project", "--isolated", "--script", "-s", "--gui-script"}
_BUILD_HASH_FLAGS = ("--require-build-hashes", "--no-require-build-hashes")

# Options that belong to `uv run` before the child command.  We only need this
# parser to separate uv's option stream from arguments passed to the program.
# Unknown dash-prefixed options are retained until the first positional token,
# which keeps the wrapper forward-compatible with newer uv releases.
_RUN_VALUE_OPTIONS = {
    *UV_GLOBAL_VALUE_OPTIONS,
    "--extra", "--no-extra", "--group", "--no-group", "--only-group",
    "--env-file", "--with", "--with-editable", "--with-requirements",
    "--package", "--python-platform", "--index", "--default-index",
    "--index-url", "--extra-index-url", "--find-links", "--index-strategy",
    "--keyring-provider", "--upgrade-package", "--resolution", "--prerelease",
    "--fork-strategy", "--exclude-newer", "--exclude-newer-package",
    "--no-sources-package", "--reinstall-package", "--link-mode",
    "--no-editable-package", "--upgrade-group", "--prerelease-package",
    "--config-setting", "--config-settings-package",
    "--no-build-isolation-package", "--no-build-package",
    "--no-binary-package", "--refresh-package", "--python",
    "--max-recursion-depth", "-w", "-P", "-C", "-f", "-i", "-p",
}
_RUN_FLAG_OPTIONS = {
    *_BUILD_HASH_FLAGS,
    "--all-extras", "--no-dev", "--no-default-groups", "--all-groups",
    "--only-dev", "--no-editable", "--exact", "--no-env-file",
    "--isolated", "--active", "--no-sync", "--locked", "--frozen",
    "--all-packages", "--no-project", "--no-index", "--upgrade",
    "--no-sources", "--reinstall", "--compile-bytecode",
    "--no-build-isolation", "--no-build", "--no-binary", "--no-cache",
    "--refresh", "--managed-python", "--no-managed-python",
    "--no-python-downloads", "--quiet", "--verbose", "--native-tls",
    "--offline", "--no-progress", "--no-config", "--system-certs", "-q", "-v", "-U", "-n",
}
_RUN_MODE_FLAGS = {"--module", "-m", "--script", "-s", "--gui-script"}

_UV_SHORT_FLAGS = {
    "m": "--module", "s": "--script", "q": "--quiet", "v": "--verbose",
    "U": "--upgrade", "n": "--no-cache", "h": "--help", "V": "--version",
}
_UV_SHORT_VALUES = {
    "w": "--with", "P": "--upgrade-package", "C": "--config-setting",
    "f": "--find-links", "i": "--index-url", "p": "--python",
}
_UV_OPTION_ALIASES = {
    "--trusted-host": "--allow-insecure-host",
    "--preview-feature": "--preview-features",
    "--config-settings": "--config-setting",
    "--no_workspace": "--no-project",
    "--no-exact": "--inexact",
    "--force-reinstall": "--reinstall",
    "--compile": "--compile-bytecode",
    "--no-compile": "--no-compile-bytecode",
}


def _uv_option_tokens(token: str) -> tuple[str, ...]:
    """Normalize known aliases for inspection without changing uv's original argv."""

    name, equals, value = token.partition("=")
    if name in _UV_OPTION_ALIASES:
        return (_UV_OPTION_ALIASES[name] + (f"={value}" if equals else ""),)
    if not token.startswith("-") or token.startswith("--") or token == "-":
        return (token,)
    result: list[str] = []
    for index, short in enumerate(token[1:], start=1):
        if short in _UV_SHORT_VALUES:
            attached = token[index + 1 :]
            name = _UV_SHORT_VALUES[short]
            result.append(name + (f"={attached.removeprefix('=')}" if attached else ""))
            return tuple(result)
        if short not in _UV_SHORT_FLAGS:
            # Do not guess the meaning of an unknown short option or its value.
            return (token,)
        result.append(_UV_SHORT_FLAGS[short])
    return tuple(result)


def _uv_options(args: Sequence[str]) -> list[str]:
    """Normalize uv aliases without interpreting anything after a separator."""
    options = []
    for token in args:
        if token == "--":
            break
        options.extend(_uv_option_tokens(token))
    return options


def _copy_options(
    options: Sequence[str], values: Collection[str], flags: Collection[str]
) -> list[str]:
    """Preserve value spelling and last-one-wins ordering in generated commands."""
    copied = []
    remaining = iter(options)
    for token in remaining:
        name, equals, _ = token.partition("=")
        if name in values:
            copied.append(token)
            if not equals:
                value = next(remaining, None)
                if value is not None:
                    copied.append(value)
        elif name in flags:
            copied.append(token)
    return copied


_SYNC_COPY_VALUE_OPTIONS = {
    # The generated sync selects the owner project itself.
    *(UV_GLOBAL_VALUE_OPTIONS - {"--project"}),
    "--extra", "--no-extra", "--group", "--no-group", "--only-group",
    "--package", "--python-platform", "--index", "--default-index",
    "--index-url", "--extra-index-url", "--find-links", "--index-strategy",
    "--keyring-provider", "--upgrade-package", "--resolution", "--prerelease",
    "--fork-strategy", "--exclude-newer", "--exclude-newer-package",
    "--no-sources-package", "--reinstall-package", "--link-mode",
    "--no-editable-package", "--upgrade-group", "--prerelease-package",
    "--config-setting", "--config-settings-package",
    "--no-build-isolation-package", "--no-build-package",
    "--no-binary-package", "--refresh-package", "--python",
}
_SYNC_COPY_FLAGS = (
    *_BUILD_HASH_FLAGS,
    "--no-dev", "--no-default-groups", "--all-groups", "--only-dev",
    "--no-editable", "--active", "--locked", "--frozen", "--all-packages",
    "--no-index", "--upgrade", "--no-sources", "--reinstall",
    "--compile-bytecode", "--no-build-isolation", "--no-build",
    "--no-binary", "--no-cache", "--refresh", "--managed-python",
    "--no-managed-python", "--no-python-downloads", "--native-tls",
    "--offline", "--no-progress", "--no-config", "--system-certs",
    "--no-system-certs", "--no-native-tls", "--no-offline",
    "--preview", "--no-preview", "--no-color", "--no-installer-metadata",
    "--allow-python-downloads", "--quiet", "--verbose",
    "--dev", "--editable", "--no-active", "--no-locked", "--no-frozen",
    "--no-upgrade", "--no-reinstall", "--no-compile-bytecode",
    "--build-isolation", "--no-refresh", "--exact", "--inexact",
)


@dataclass(frozen=True, slots=True)
class ExecutionCapabilities:
    may_update_uv: bool
    may_install_python: bool
    may_refresh_member_locks: bool
    may_repair_providers: bool
    may_resync_fallback: bool
    may_write_state: bool


_FULL_CAPABILITIES = ExecutionCapabilities(True, True, True, True, True, True)
_READ_ONLY_CAPABILITIES = ExecutionCapabilities(False, False, False, False, False, False)


class AurauvEngine:
    """Own one invocation's project context, providers, and execution capabilities.

    Construction locates uv. Execution prepares the owner environment context,
    then delegates commands and runtime checks under the invocation's policy.
    """

    def __init__(
        self,
        parsed: ParsedInvocation,
        *,
        cwd: Path | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.parsed = parsed
        self.cwd = (cwd or Path.cwd()).resolve()
        self.runner = runner or CommandRunner()
        self.uv = find_uv()
        self.topology: Topology | None = None
        self.config: AurauvConfig | None = None
        self.providers: dict[str, Provider] = {}
        self.provider_contracts: dict[str, dict[str, Any]] = {}
        self.python: PythonSelection | None = None
        self.environment: EnvironmentIdentity | None = None
        self._forward_redirect = False
        self.uv_version_text = ""
        self.effective_aura = parsed.aura
        self.capabilities = _FULL_CAPABILITIES

    def _lock_existence_check(self) -> bool:
        return self.parsed.command == "lock" and contains_option(
            self.parsed.uv_args, "--check-exists"
        )

    def _execution_capabilities(self) -> ExecutionCapabilities:
        """Limit shorthand to existing-environment execution and retain uv policies."""
        if self.parsed.script_path is not None or self._lock_existence_check():
            return _READ_ONLY_CAPABILITIES
        option_view = (
            self._run_option_view()
            if self.parsed.command == "run"
            else self.parsed.uv_args
        )
        if any(contains_option(option_view, flag) for flag in _AURA_READ_ONLY_FLAGS):
            return _READ_ONLY_CAPABILITIES
        return _FULL_CAPABILITIES

    def _prepare_project(
        self,
        *,
        target: str | None = None,
        capabilities: ExecutionCapabilities | None = None,
    ) -> None:
        """Resolve ownership, runtime, and providers before executing a command.

        Explicit commands may authorize Python installation or uv updates.
        Python-file shorthand requires an existing owner environment and disables
        those setup actions while retaining provider runtime preparation.
        """
        if self.topology is not None:
            return
        self.capabilities = capabilities or self.capabilities
        topology_args = (
            self._run_option_view()
            if self.parsed.command == "run"
            else self.parsed.uv_args
        )
        topology = discover_topology(
            self.uv,
            topology_args,
            cwd=self.cwd,
            runner=self.runner,
        )
        config = load_config(topology.environment_owner)
        if topology.kind == "unmanaged-submodule" and not config.allow_unmanaged_submodule:
            raise AurauvError(
                f"{topology.invocation_root} is a Git submodule but is not managed by an "
                "ancestor uv workspace. Aurauv will not create a second .venv inside it. "
                "Add it to the superproject workspace and [tool.aurauv.members], or run the "
                "submodule as a truly standalone clone outside the superproject."
            )
        if topology.is_workspace_member:
            configured = [
                member
                for member in config.members.values()
                if member.path == topology.invocation_root
            ]
            if topology.is_git_submodule and not configured:
                raise AurauvError(
                    "The current Git submodule is a uv workspace member, but the environment "
                    "owner does not declare it in [tool.aurauv.members]. Aurauv refuses to "
                    "guess its standalone-lock contract."
                )
        python_submodules = {
            path for path in topology.git_submodule_paths
            if (path / "pyproject.toml").is_file()
        }
        workspace_members = set(topology.uv_workspace_members)
        unmanaged_python = sorted(python_submodules - workspace_members)
        if unmanaged_python and not config.allow_unmanaged_submodule:
            raise AurauvError(
                "The environment owner contains Python Git submodules that are not uv "
                "workspace members: "
                + ", ".join(str(path) for path in unmanaged_python)
                + ". Aurauv cannot guarantee one shared .venv until they are added to "
                "tool.uv.workspace.members (or explicitly exempted)."
            )
        configured_member_paths = {member.path for member in config.members.values()}
        missing_contracts = sorted((python_submodules & workspace_members) - configured_member_paths)
        if missing_contracts and not config.allow_unmanaged_submodule:
            raise AurauvError(
                "Python Git submodules are present in the uv workspace but have no "
                "[tool.aurauv.members] ownership/standalone-lock contract: "
                + ", ".join(str(path) for path in missing_contracts)
            )
        self.topology = topology
        self.config = config
        self.effective_aura = replace(
            self.parsed.aura,
            install_python=(
                self.parsed.aura.install_python
                if self.capabilities.may_install_python
                else False
            ),
            update_uv=(
                self.parsed.aura.update_uv
                if self.capabilities.may_update_uv
                else False
            ),
            no_input=(
                self.parsed.aura.no_input
                if self.capabilities.may_install_python
                or self.capabilities.may_update_uv
                else True
            ),
        )
        selected_target = target or self.effective_aura.target
        self.environment, redirected = resolve_environment(
            config,
            target=selected_target,
            uv_args=topology_args,
            current_prefix=Path(sys.prefix),
        )
        if redirected:
            self._forward_redirect = self._validate_redirect()
        elif self.parsed.script_path is not None and not self._environment_python().is_file():
            raise AurauvError(
                f"No usable Python environment exists at {self.environment.path}. "
                f"Run `aurauv sync` from {config.owner_root} to prepare it, "
                "then retry the script. No environment was created."
            )
        self.uv_version_text = ensure_uv_version(
            self.uv, config, self.effective_aura, self.runner
        )
        self.python = ensure_python(
            self.uv,
            config,
            self.effective_aura,
            self.runner,
            target=selected_target,
        )
        self.providers = {
            name: build_provider(spec, config=config, runner=self.runner)
            for name, spec in config.providers.items()
        }
        self.provider_contracts = {
            name: provider.validate_contract()
            for name, provider in self.providers.items()
        }
        self._announce_topology()

    @property
    def cfg(self) -> AurauvConfig:
        if self.config is None:
            raise AurauvError("Aurauv project context has not been prepared.")
        return self.config

    @property
    def topo(self) -> Topology:
        if self.topology is None:
            raise AurauvError("Aurauv topology has not been prepared.")
        return self.topology

    @property
    def py(self) -> PythonSelection:
        if self.python is None:
            raise AurauvError("Aurauv Python has not been prepared.")
        return self.python

    @property
    def env_identity(self) -> EnvironmentIdentity:
        if self.environment is None:
            raise AurauvError("Aurauv environment has not been prepared.")
        return self.environment

    def _announce_topology(self) -> None:
        topology = self.topo
        if topology.kind == "standalone":
            info(f"Standalone project: {topology.invocation_root}")
        elif topology.kind == "workspace-root":
            info(
                f"Workspace root owns one environment: {topology.environment_owner / '.venv'}"
            )
            if topology.git_submodule_paths:
                info(
                    "Detected Git submodules: "
                    + ", ".join(
                        str(path.relative_to(topology.environment_owner))
                        for path in topology.git_submodule_paths
                    )
                )
        elif topology.kind in {"workspace-member", "workspace-member-root"}:
            label = "workspace member that is also an inner root" if topology.kind.endswith(
                "root"
            ) else "workspace member"
            info(
                f"Current project is a {label}: {topology.invocation_root}; "
                f"environment owner is {topology.environment_owner}."
            )
            if topology.is_git_submodule:
                info("Git submodule semantics are active; no member-local .venv will be used.")
        if self.cfg.members:
            descriptions = [
                f"{member.name}={member.distribution} "
                f"({member.path.relative_to(self.cfg.owner_root)}; "
                f"standalone-lock={member.standalone_lock})"
                for member in self.cfg.members.values()
            ]
            info("Managed workspace members: " + "; ".join(descriptions))

    def _child_env(self) -> dict[str, str]:
        return dict(child_environment(self.py))

    def _validate_redirect(self) -> bool:
        """Never turn a broken pointer into permission for uv to create a venv."""
        path = self.env_identity.path
        python = self._environment_python()
        if (path / "pyvenv.cfg").is_file() and python.is_file() and os.access(python, os.X_OK):
            return True

        # Metadata-only commands can still work without an environment.
        command = self.parsed.command
        mutation_sync = command in {"add", "remove"} and not contains_option(
            self.parsed.uv_args, "--no-sync"
        )
        special = self.parsed.special_command
        if command in {"run", "sync"} or mutation_sync or (special and special[0] == "upgrade"):
            raise AurauvError(
                f"No usable Python environment exists at the redirect target {path}. "
                "No environment was created."
            )
        return False

    def _project_env(self) -> dict[str, str]:
        env = self._child_env()
        if self._forward_redirect:
            # Older uv may reject the file or resolve it relative to the symlink.
            env["UV_PROJECT_ENVIRONMENT"] = str(self.env_identity.path)
        return env

    def _runtime_env(self, selections: dict[str, RouteSelection]) -> dict[str, str]:
        """Combine provider-owned runtime settings for child processes only.

        Retained optional installations may need settings even without an active
        installation extra. Conflicting provider overrides fail before execution.
        """
        overrides: dict[str, str] = {}
        python = self._environment_python()
        for route_name, route in self.cfg.routes.items():
            for name in route.providers:
                values = self.providers[name].runtime_environment(
                    python, option=selections[route_name].selected,
                    cwd=self.cfg.owner_root,
                )
                for key, value in values.items():
                    if key in overrides and overrides[key] != value:
                        raise AurauvError(f"Providers supplied conflicting runtime values for {key}.")
                    overrides[key] = value
        return {**self._project_env(), **overrides}

    def _environment_python(self) -> Path:
        return environment_python(self.env_identity)

    def _machine_signature(self) -> dict[str, Any]:
        from .utils import machine_fingerprint

        return {
            "base": machine_fingerprint(),
            "providers": {
                name: provider.machine_fingerprint()
                for name, provider in self.providers.items()
            },
        }

    def _persisted(self) -> dict[str, str]:
        return read_route_state(
            self.cfg,
            self.topo,
            self.env_identity,
            refresh=self.effective_aura.refresh,
            machine_signature=self._machine_signature(),
        )

    def _select(self, uv_args: Sequence[str] | None = None) -> dict[str, RouteSelection]:
        return select_routes(
            self.cfg,
            self.providers,
            self.effective_aura,
            tuple(self.parsed.uv_args if uv_args is None else uv_args),
            self._persisted(),
            self._environment_python(),
        )

    def _validate_extra_flags(
        self, args: Sequence[str], selections: dict[str, RouteSelection]
    ) -> None:
        if contains_option(args, "--all-extras"):
            raise AurauvError(
                "--all-extras is unsafe for machine-routed mutually exclusive options. "
                "Select routes through automatic detection, --extra, or --aura-route."
            )
        excluded = set(option_values(args, "--no-extra"))
        for extra in selected_extras(self.cfg, selections):
            if extra in excluded:
                raise AurauvError(
                    f"--no-extra {extra} contradicts the selected Aurauv route."
                )

    def _routed_args(
        self,
        original: Sequence[str],
        command_index: int,
        selections: dict[str, RouteSelection],
        *,
        owner_project: bool = True,
        add_no_sync: bool = False,
        selection_args: Sequence[str] | None = None,
    ) -> list[str]:
        option_view = original if selection_args is None else selection_args
        self._validate_extra_flags(option_view, selections)
        injected: list[str] = []
        existing_extras = set(option_values(option_view, "--extra"))
        for extra in selected_extras(self.cfg, selections):
            if extra not in existing_extras:
                injected.extend(("--extra", extra))
        if owner_project and option_value(option_view, "--project") is None:
            injected.extend(("--project", str(self.cfg.owner_root)))
        if add_no_sync and not contains_option(original, "--no-sync"):
            injected.append("--no-sync")
        return insert_after_command(original, command_index, injected)

    def _run_option_view(self) -> tuple[str, ...]:
        """Return uv's `run` options without inspecting the child command arguments."""

        if self.parsed.command != "run" or self.parsed.command_index is None:
            return self.parsed.uv_args
        original = self.parsed.uv_args
        args = (
            *original[: self.parsed.command_index + 1],
            *_uv_options(original[self.parsed.command_index + 1 :]),
        )
        result = list(args[: self.parsed.command_index + 1])
        index = self.parsed.command_index + 1
        while index < len(args):
            token = args[index]
            if token in {"--", "-"}:
                break
            name = token.split("=", 1)[0]
            if name in _RUN_MODE_FLAGS:
                result.append(token)
                index += 1
                continue
            if name in _RUN_VALUE_OPTIONS:
                result.append(token)
                if "=" not in token and index + 1 < len(args):
                    index += 1
                    result.append(args[index])
                index += 1
                continue
            if name in _RUN_FLAG_OPTIONS or token.startswith("-"):
                result.append(token)
                index += 1
                continue
            break
        return tuple(result)

    def _fresh_sync_args(
        self,
        selections: dict[str, RouteSelection],
        *,
        reinstall_packages: Iterable[str] = (),
        no_sync: bool = False,
        inexact: bool = False,
        source_args: Sequence[str] | None = None,
    ) -> list[str]:
        """Build a sync to run from the invocation cwd, preserving relative paths."""

        source = tuple(
            (self._run_option_view() if self.parsed.command == "run" else self.parsed.uv_args)
            if source_args is None else source_args
        )
        globals_before = (
            list(source[: self.parsed.command_index])
            if self.parsed.command_index is not None
            else []
        )
        args = [*globals_before, "sync"]
        if option_value(globals_before, "--project") is None:
            args.extend(("--project", str(self.cfg.owner_root)))
        # Preserve option order: uv has last-one-wins flag pairs. Copy only the
        # command's options, since its global prefix was already retained above.
        command_args = (
            source[self.parsed.command_index + 1 :]
            if self.parsed.command_index is not None else source
        )
        options = _uv_options(command_args)
        args.extend(_copy_options(options, _SYNC_COPY_VALUE_OPTIONS, _SYNC_COPY_FLAGS))
        existing_extras = set(option_values(source, "--extra"))
        for extra in selected_extras(self.cfg, selections):
            if extra not in existing_extras:
                args.extend(("--extra", extra))
        if inexact and not any(contains_option(options, flag) for flag in ("--exact", "--inexact")):
            args.append("--inexact")
        if no_sync:
            args.append("--check")
        for package in reinstall_packages:
            args.extend(("--reinstall-package", package))
        return args

    def _run_uv(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        capture_output: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        return self.runner.run(
            [str(self.uv), *args],
            cwd=cwd or self.cwd,
            capture_output=capture_output,
            env=self._project_env(),
        )

    def _member_targets(self, *, all_members: bool = False) -> list[Any]:
        if all_members:
            return [
                member
                for member in self.cfg.members.values()
                if member.standalone_lock != "none"
            ]
        for member in self.cfg.members.values():
            if member.path == self.topo.invocation_root:
                return [member] if member.standalone_lock != "none" else []
        package = option_value(self.parsed.uv_args, "--package")
        if package:
            for member in self.cfg.members.values():
                from .utils import normalized_name

                if (
                    normalized_name(member.distribution) == normalized_name(package)
                    and member.standalone_lock != "none"
                ):
                    return [member]
        return []

    def _reconcile_members(
        self,
        *,
        all_members: bool,
        check_only: bool,
        upgrade_provider: str | None = None,
    ) -> None:
        packages: tuple[str, ...] = ()
        if upgrade_provider is not None:
            if upgrade_provider not in self.providers:
                raise AurauvError(f"Unknown provider {upgrade_provider!r}.")
            packages = self.providers[upgrade_provider].protected_packages()
        elif not check_only and self.parsed.command_index is not None:
            options = _uv_options(self.parsed.uv_args[self.parsed.command_index + 1 :])
            packages = tuple(option_values(options, "--upgrade-package"))
        offline = contains_option(self.parsed.uv_args, "--offline")
        for member in self._member_targets(all_members=all_members):
            reconcile_member_lock(
                self.uv,
                member,
                self.runner,
                check_only=check_only,
                env=self._child_env(),
                upgrade_packages=packages,
                offline=offline,
            )

    def _verify_imports(self, python: Path, *, env: dict[str, str] | None = None) -> None:
        """Check configured imports with the same runtime settings as managed runs."""
        if not self.cfg.verify_imports:
            return
        code = (
            "import importlib; "
            f"mods={list(self.cfg.verify_imports)!r}; "
            "[importlib.import_module(name) for name in mods]; "
            "print('[aurauv] VERIFY: imports succeeded: ' + ', '.join(mods))"
        )
        self.runner.run([str(python), "-c", code], cwd=self.cfg.owner_root, env=env)

    def _verify_providers(
        self,
        selections: dict[str, RouteSelection],
        *,
        allow_repair: bool,
    ) -> dict[str, dict[str, Any]]:
        python = self._environment_python()
        if not python.is_file():
            raise AurauvError(
                f"The managed environment interpreter does not exist: {python}."
            )
        results: dict[str, dict[str, Any]] = {}
        repaired = False
        for route_name, route in self.cfg.routes.items():
            option = selections[route_name].selected
            for provider_name in route.providers:
                provider = self.providers[provider_name]
                try:
                    verified = provider.verify(
                        python, option=option, cwd=self.cfg.owner_root
                    )
                except ProviderVerificationError as failure:
                    if allow_repair and failure.repairable and not repaired:
                        packages = provider.protected_packages()
                        warn(
                            f"{failure}; retrying one routed uv sync with focused reinstall of "
                            f"{', '.join(packages)}."
                        )
                        self._run_uv(
                            self._fresh_sync_args(
                                selections, reinstall_packages=packages
                            ),
                            cwd=self.cwd,
                        )
                        repaired = True
                        verified = provider.verify(
                            python, option=option, cwd=self.cfg.owner_root
                        )
                    else:
                        raise
                results[provider_name] = verified.details
        self._verify_imports(python, env=self._runtime_env(selections))
        return results

    def _verify_with_runtime_fallback(
        self,
        selections: dict[str, RouteSelection],
        *,
        allow_repair: bool,
        allow_resync: bool,
    ) -> tuple[dict[str, RouteSelection], dict[str, dict[str, Any]]]:
        """Verify providers and, only when authorized, resync a safe fallback.

        Preflight catches most invalid routes before uv changes the environment.  Some
        failures are visible only after import/runtime probing (for example a CUDA wheel
        with ``torch.cuda.is_available() == False``).  Those failures use the same explicit
        authorization model as preflight fallback; no silent downgrade is permitted.
        """

        try:
            return selections, self._verify_providers(
                selections, allow_repair=allow_repair
            )
        except ProviderVerificationError as failure:
            if not allow_resync or not failure.fallback_safe:
                raise
            route = self.cfg.routes[failure.route]
            explicit = self.effective_aura.fallback_overrides.get(failure.route)
            fallback = explicit or route.fallbacks.get(failure.option)
            if fallback is None:
                raise
            if fallback not in route.options:
                raise AurauvError(
                    f"Fallback {failure.route}={fallback} is not a configured option."
                )
            approved = explicit is not None or self.effective_aura.assume_yes
            if not approved:
                approved = confirm(
                    f"{failure}. Resynchronize with {failure.route}={fallback}?",
                    self.effective_aura,
                )
            if not approved:
                raise AurauvError(
                    f"{failure}. Runtime fallback to {failure.route}={fallback} "
                    "was not authorized."
                ) from failure

            preflight: dict[str, Any] = {}
            for provider_name in route.providers:
                preflight[provider_name] = self.providers[provider_name].preflight(
                    fallback
                )
            original = selections[failure.route]
            updated = dict(selections)
            updated[failure.route] = replace(
                original,
                selected=fallback,
                origin=f"authorized runtime fallback from {failure.option}",
                fallback_from=failure.option,
                fallback_reason=str(failure),
                details={**original.details, "runtime_fallback_preflight": preflight},
            )
            self._run_uv(self._fresh_sync_args(updated), cwd=self.cwd)
            return updated, self._verify_providers(updated, allow_repair=allow_repair)

    def _write_state(
        self,
        selections: dict[str, RouteSelection],
        provider_results: dict[str, dict[str, Any]],
    ) -> None:
        if not self.capabilities.may_write_state:
            raise AurauvError("Read-only execution cannot write Aurauv state.")
        path = write_state(
            self.cfg,
            self.topo,
            self.env_identity,
            selections,
            provider_results,
            uv_version=self.uv_version_text,
            python_executable=self._environment_python(),
            python_version=self.py.version,
            pyproject_sha256=file_sha256(self.cfg.owner_root / "pyproject.toml") or "",
            lock_sha256=file_sha256(self.cfg.owner_root / "uv.lock"),
            machine_signature=self._machine_signature(),
        )
        info(f"Persisted environment routes in {path}.")

    def passthrough(self) -> int:
        completed = self.runner.run(
            [str(self.uv), *self.parsed.uv_args],
            cwd=self.cwd,
            allowed_exit_codes=tuple(range(0, 256)),
        )
        return completed.returncode

    def execute(self) -> int:
        """Dispatch a command, preserving shorthand's existing-environment boundary."""
        command = self.parsed.command
        if self.parsed.script_path is not None and (
            self.parsed.aura.no_route
            or self.parsed.aura.target != "project"
            or any(
                contains_option(self._run_option_view(), flag)
                for flag in _RUN_EPHEMERAL_FLAGS
            )
        ):
            raise AurauvError(
                "Python-file shorthand uses the managed project environment. "
                "Use explicit `aurauv run ...` for bypass, current-interpreter, "
                "or isolated execution."
            )
        # uv alone decides whether the requested lock exists. Preparing a project
        # or checking standalone lock freshness can change its exit status.
        if self.parsed.aura.no_route or self._lock_existence_check():
            return self.passthrough()
        if command not in _MANAGED_COMMANDS:
            return self.passthrough()
        option_view = (
            self._run_option_view() if command == "run" else self.parsed.uv_args
        )
        global_args = self.parsed.uv_args[: self.parsed.command_index]
        if any("--version" in _uv_option_tokens(token) for token in global_args):
            return self.passthrough()
        for token in option_view:
            if token == "--":
                break
            if "--help" in _uv_option_tokens(token):
                return self.passthrough()
        if command == "run" and any(
            contains_option(option_view, flag) for flag in _RUN_EPHEMERAL_FLAGS
        ):
            info("Ephemeral/no-project uv run detected; passing through without project routing.")
            return self.passthrough()
        capabilities = self._execution_capabilities()
        self._prepare_project(capabilities=capabilities)
        if command == "sync":
            return self._execute_sync()
        if command == "run":
            return self._execute_run()
        if command in {"add", "remove"}:
            return self._execute_mutation(command)
        if command == "lock":
            return self._execute_lock()
        if command == "export":
            return self._execute_export()
        if command == "tree":
            return self._execute_tree()
        raise AurauvError(f"Unhandled managed command {command!r}.")

    def _execute_sync(self) -> int:
        assert self.parsed.command_index is not None
        selections = self._select()
        check_only_members = any(
            contains_option(self.parsed.uv_args, flag) for flag in _MEMBER_CHECK_ONLY_FLAGS
        ) or not self.capabilities.may_refresh_member_locks
        self._reconcile_members(all_members=True, check_only=check_only_members)
        args = self._routed_args(
            self.parsed.uv_args,
            self.parsed.command_index,
            selections,
            owner_project=True,
        )
        self._run_uv(args)
        if contains_option(args, "--dry-run"):
            return 0
        selections, provider_results = self._verify_with_runtime_fallback(
            selections,
            allow_repair=self.capabilities.may_repair_providers,
            allow_resync=self.capabilities.may_resync_fallback,
        )
        if self.capabilities.may_write_state:
            self._write_state(selections, provider_results)
        return 0

    def _execute_run(self) -> int:
        assert self.parsed.command_index is not None
        run_view = self._run_option_view()
        selections = self._select(run_view)
        no_sync = contains_option(run_view, "--no-sync")
        if not no_sync:
            # `uv run` should stay lightweight.  Member standalone locks are maintained
            # by sync/lock/add/remove or `aura lock-members`, not on every program run.
            self._run_uv(
                self._fresh_sync_args(
                    selections, inexact=True, source_args=run_view
                ),
                cwd=self.cwd,
            )
        selections, provider_results = self._verify_with_runtime_fallback(
            selections,
            allow_repair=self.capabilities.may_repair_providers and not no_sync,
            allow_resync=self.capabilities.may_resync_fallback and not no_sync,
        )
        if not no_sync and self.capabilities.may_write_state:
            self._write_state(selections, provider_results)
        routed = self._routed_args(
            self.parsed.uv_args,
            self.parsed.command_index,
            selections,
            owner_project=True,
            selection_args=run_view,
        )
        if not no_sync:
            routed = insert_after_command(routed, self.parsed.command_index, ["--no-sync"])
        completed = self.runner.run(
            [str(self.uv), *routed],
            cwd=self.cwd,
            allowed_exit_codes=tuple(range(0, 256)),
            env=self._runtime_env(selections),
        )
        return completed.returncode

    def _mutation_transaction_paths(self) -> tuple[Path, ...]:
        project_roots = {
            self.cfg.owner_root,
            self.topo.invocation_root,
            *self.topo.uv_workspace_members,
            *(member.path for member in self.cfg.members.values()),
        }
        paths: list[Path] = []
        for project_root in sorted(project_roots):
            paths.extend((project_root / "pyproject.toml", project_root / "uv.lock"))
        paths.append(self.env_identity.state_path)
        return tuple(dict.fromkeys(paths))

    def _rollback_sync_args(
        self, selections: dict[str, RouteSelection]
    ) -> list[str]:
        args = ["sync", "--locked", "--project", str(self.cfg.owner_root)]
        # Restore from the old lock without replaying the failed mutation's upgrades.
        # Relative variant targets still need the original directory and preview flags.
        options = _uv_options(self.parsed.uv_args)
        values = {"--tls-ca-store"}
        flags = set(_BUILD_HASH_FLAGS)
        if contains_option(options, "--variants-target"):
            values.update(("--variants-target", "--directory", "--preview-features"))
            flags.update(("--preview", "--no-preview"))
        args.extend(_copy_options(options, values, flags))
        for extra in selected_extras(self.cfg, selections):
            args.extend(("--extra", extra))
        if contains_option(self.parsed.uv_args, "--offline"):
            args.insert(0, "--offline")
        return args

    def _rollback_mutation(
        self,
        transaction: MetadataTransaction,
        *,
        selections: dict[str, RouteSelection] | None,
        environment_may_have_changed: bool,
        failure: BaseException,
    ) -> None:
        root_lock = self.cfg.owner_root / "uv.lock"
        try:
            restored = transaction.rollback()
        except AurauvError as rollback_error:
            invalidation = (
                self._invalidate_transaction_state()
                if environment_may_have_changed
                else ""
            )
            raise AurauvError(
                f"Mutation failed ({failure}) and metadata rollback also failed: "
                f"{rollback_error}{invalidation}"
            ) from failure
        if restored:
            info("Restored mutation metadata: " + ", ".join(str(path) for path in restored))
        if not environment_may_have_changed:
            return
        if selections is None or not transaction.existed(root_lock):
            invalidation = self._invalidate_transaction_state()
            raise AurauvError(
                f"Mutation failed ({failure}). Metadata was restored, but the transaction "
                "started without a root uv.lock, so Aurauv could not safely reconstruct the "
                "previous environment. Run a reviewed routed sync before continuing."
                f"{invalidation}"
            ) from failure
        try:
            args = self._rollback_sync_args(selections)
            cwd = self.cwd if contains_option(args, "--variants-target") else self.cfg.owner_root
            self._run_uv(args, cwd=cwd)
        except (AurauvError, CommandError) as rollback_error:
            invalidation = self._invalidate_transaction_state()
            raise AurauvError(
                f"Mutation failed ({failure}). Metadata was restored, but environment rollback "
                f"from the original root lock failed: {rollback_error}{invalidation}"
            ) from failure
        info("Restored the managed environment from the original root uv.lock.")

    def _invalidate_transaction_state(self) -> str:
        path = self.env_identity.state_path
        existed = path.exists() or path.is_symlink()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            return f" Aurauv also could not invalidate state {path}: {exc}."
        if existed:
            return f" Aurauv invalidated restored state {path}."
        return ""

    def _execute_mutation(self, command: str) -> int:
        assert self.parsed.command_index is not None
        transaction = MetadataTransaction(self._mutation_transaction_paths())
        sync_selections: dict[str, RouteSelection] | None = None
        environment_may_have_changed = False
        rollback_attempted = False
        user_no_sync = contains_option(self.parsed.uv_args, "--no-sync")
        try:
            if user_no_sync:
                completed = self.runner.run(
                    [str(self.uv), *self.parsed.uv_args],
                    cwd=self.cwd,
                    allowed_exit_codes=tuple(range(0, 256)),
                    env=self._project_env(),
                )
                if completed.returncode != 0:
                    rollback_attempted = True
                    self._rollback_mutation(
                        transaction,
                        selections=None,
                        environment_may_have_changed=False,
                        failure=AurauvError(
                            f"uv {command} exited with code {completed.returncode}"
                        ),
                    )
                    return completed.returncode
                self._reconcile_members(
                    all_members=False,
                    check_only=not self.capabilities.may_refresh_member_locks or any(
                        contains_option(self.parsed.uv_args, flag)
                        for flag in ("--locked", "--frozen")
                    ),
                )
                transaction.commit()
                return 0

            mutation_args = insert_after_command(
                self.parsed.uv_args, self.parsed.command_index, ["--no-sync"]
            )
            self._run_uv(mutation_args)
            self._reconcile_members(
                all_members=False,
                check_only=not self.capabilities.may_refresh_member_locks or any(
                    contains_option(self.parsed.uv_args, flag)
                    for flag in ("--locked", "--frozen")
                ),
            )
            sync_selections = self._select()
            environment_may_have_changed = True
            self._run_uv(
                self._fresh_sync_args(sync_selections), cwd=self.cwd
            )
            selections, results = self._verify_with_runtime_fallback(
                sync_selections,
                allow_repair=self.capabilities.may_repair_providers,
                allow_resync=self.capabilities.may_resync_fallback,
            )
            if self.capabilities.may_write_state:
                self._write_state(selections, results)
            transaction.commit()
            return 0
        except BaseException as failure:
            if not rollback_attempted:
                self._rollback_mutation(
                    transaction,
                    selections=sync_selections,
                    environment_may_have_changed=environment_may_have_changed,
                    failure=failure,
                )
            raise

    def _execute_lock(self) -> int:
        check_only = any(
            contains_option(self.parsed.uv_args, flag) for flag in _MEMBER_CHECK_ONLY_FLAGS
        ) or not self.capabilities.may_refresh_member_locks
        self._run_uv(self.parsed.uv_args)
        self._reconcile_members(all_members=True, check_only=check_only)
        return 0

    def _execute_export(self) -> int:
        assert self.parsed.command_index is not None
        selections = self._select()
        args = self._routed_args(
            self.parsed.uv_args,
            self.parsed.command_index,
            selections,
            owner_project=True,
        )
        self._run_uv(args)
        return 0

    def _execute_tree(self) -> int:
        assert self.parsed.command_index is not None
        selections = self._select()
        args = self._routed_args(
            self.parsed.uv_args,
            self.parsed.command_index,
            selections,
            owner_project=True,
        )
        self._run_uv(args)
        return 0

    def status(self) -> dict[str, Any]:
        self._prepare_project(capabilities=_READ_ONLY_CAPABILITIES)
        selections = self._select()
        payload = {
            "aurauv": {
                "project": self.cfg.project_label,
                "uv": self.uv_version_text,
                "python": {
                    "executable": str(self.py.executable),
                    "version": self.py.version,
                    "origin": self.py.origin,
                },
                "environment": {
                    "target": self.env_identity.target,
                    "path": str(self.env_identity.path),
                    "state": str(self.env_identity.state_path),
                },
                "config_sha256": config_digest(self.cfg),
            },
            "topology": {
                "kind": self.topo.kind,
                "invocation_root": str(self.topo.invocation_root),
                "environment_owner": str(self.topo.environment_owner),
                "git_submodule": self.topo.is_git_submodule,
                "superproject_root": (
                    str(self.topo.superproject_root)
                    if self.topo.superproject_root is not None
                    else None
                ),
                "workspace_members": [str(path) for path in self.topo.uv_workspace_members],
                "git_submodules": [str(path) for path in self.topo.git_submodule_paths],
            },
            "routes": {
                name: {
                    "selected": selection.selected,
                    "requested": selection.requested,
                    "origin": selection.origin,
                    "fallback_from": selection.fallback_from,
                    "extras": list(
                        self.cfg.routes[name].options[selection.selected].extras
                    ),
                    "details": selection.details,
                }
                for name, selection in selections.items()
            },
            "providers": self.provider_contracts,
            "members": {
                name: {
                    "path": str(member.path),
                    "distribution": member.distribution,
                    "standalone_lock": member.standalone_lock,
                }
                for name, member in self.cfg.members.items()
            },
        }
        return payload

    def doctor(self) -> int:
        self._prepare_project(capabilities=_READ_ONLY_CAPABILITIES)
        selections = self._select()
        self._reconcile_members(all_members=True, check_only=True)
        sync_args = self._fresh_sync_args(selections, no_sync=True)
        self._run_uv(sync_args, cwd=self.cwd)
        results = self._verify_providers(selections, allow_repair=False)
        info("Doctor completed without modifying locks, environment, or Aurauv state.")
        if self.parsed.aura.json_output:
            print(json.dumps({"provider_results": results}, indent=2, sort_keys=True))
        return 0

    def lock_members(self, *, check_only: bool) -> int:
        self._prepare_project(
            capabilities=_READ_ONLY_CAPABILITIES if check_only else _FULL_CAPABILITIES
        )
        self._reconcile_members(all_members=True, check_only=check_only)
        return 0

    def upgrade_provider(self, provider_name: str) -> int:
        """Refresh one routed package family in member and root lock contracts."""

        self._prepare_project()
        provider = self.providers.get(provider_name)
        if provider is None:
            available = ", ".join(sorted(self.providers)) or "(none)"
            raise AurauvError(
                f"Unknown provider {provider_name!r}; available providers: {available}."
            )
        packages = provider.protected_packages()
        if not packages:
            raise AurauvError(
                f"Provider {provider_name!r} declares no upgradable package family."
            )

        for member in self.cfg.members.values():
            if member.path == provider.project_root and member.standalone_lock != "none":
                reconcile_member_lock(
                    self.uv,
                    member,
                    self.runner,
                    check_only=False,
                    env=self._child_env(),
                    upgrade_packages=packages,
                    offline=contains_option(self.parsed.uv_args, "--offline"),
                )

        lock_args: list[str] = ["lock", "--project", str(self.cfg.owner_root)]
        if contains_option(self.parsed.uv_args, "--offline"):
            lock_args.insert(0, "--offline")
        for package in packages:
            lock_args.extend(("--upgrade-package", package))
        self._run_uv(lock_args, cwd=self.cfg.owner_root)

        selection_args = list(self.parsed.uv_args)
        activation_extra = self.cfg.routes[provider.spec.route].activation_extra
        if activation_extra is not None:
            selection_args.extend(("--extra", activation_extra))
        selections = self._select(selection_args)
        self._run_uv(self._fresh_sync_args(selections), cwd=self.cwd)
        selections, results = self._verify_with_runtime_fallback(
            selections, allow_repair=True, allow_resync=True
        )
        self._write_state(selections, results)
        info(f"Upgraded provider {provider_name!r}: " + ", ".join(packages))
        return 0

    @staticmethod
    def _is_installable_project(path: Path) -> bool:
        from .utils import load_toml

        pyproject = load_toml(path / "pyproject.toml")
        uv = pyproject.get("tool", {}).get("uv", {})
        package = uv.get("package") if isinstance(uv, dict) else None
        if package is False:
            return False
        if package is True:
            return True
        return isinstance(pyproject.get("build-system"), dict)

    def bootstrap_current(self) -> int:
        self._prepare_project(target="current")
        selections = self._select()
        extras = selected_extras(self.cfg, selections)
        with tempfile.TemporaryDirectory(prefix="aurauv-bootstrap-") as temporary:
            requirements = Path(temporary) / "requirements.txt"
            export_args = [
                "export",
                "--locked",
                "--format",
                "requirements.txt",
                "--no-emit-project",
                "--no-emit-workspace",
                "--output-file",
                str(requirements),
                "--project",
                str(self.cfg.owner_root),
            ]
            for extra in extras:
                export_args.extend(("--extra", extra))
            if contains_option(self.parsed.uv_args, "--offline"):
                export_args.insert(0, "--offline")
            self._run_uv(export_args, cwd=self.cfg.owner_root)
            install_args = [
                "pip",
                "install",
                "--python",
                str(self.py.executable),
                "--requirements",
                str(requirements),
            ]
            for provider_name, provider in self.providers.items():
                option = selections[provider.spec.route].selected
                install_args.extend(provider.current_target_install_args(option))
            if contains_option(self.parsed.uv_args, "--offline"):
                install_args.insert(0, "--offline")
            self._run_uv(install_args, cwd=self.cfg.owner_root)

        editable_paths = [self.cfg.owner_root]
        editable_paths.extend(member.path for member in self.cfg.members.values())
        for path in editable_paths:
            pyproject = path / "pyproject.toml"
            if not pyproject.is_file() or not self._is_installable_project(path):
                continue
            self._run_uv(
                [
                    "pip",
                    "install",
                    "--python",
                    str(self.py.executable),
                    "--no-deps",
                    "--editable",
                    str(path),
                ],
                cwd=self.cfg.owner_root,
            )
        results = self._verify_providers(selections, allow_repair=False)
        self._write_state(selections, results)
        info("Current-interpreter bootstrap completed without exact-syncing the host kernel.")
        return 0
