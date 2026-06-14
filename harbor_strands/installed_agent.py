"""Harbor BaseInstalledAgent that runs Strands Agents inside the task container."""

from __future__ import annotations

import hashlib
import os
import shlex
import uuid
from pathlib import Path
from typing import ClassVar

from harbor.agents.installed.base import (
    BaseInstalledAgent,
    CliFlag,
    EnvVar,
    with_prompt_template,
)
from harbor.agents.utils import get_api_key_var_names_from_model_name
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

_RUNNER_SOURCE = Path(__file__).with_name("runner.py")
_RUNNER_CONTAINER_PATH = "/installed-agent/strands_runner.py"
_RUNNER_HASH_PATH = "/installed-agent/.strands_runner.sha256"
_PREBUILT_MARKER = "/installed-agent/.prebuilt"
_VENV_PYTHON = "/installed-agent/venv/bin/python"

# Prepended to every task instruction so models act instead of writing long plans.
_INSTRUCTION_PREFIX = """\
You are in a non-interactive Linux sandbox. Complete the task using the shell tool.

- Your first action must be a shell command (e.g. `pwd` and `ls -la`).
- Do not write long plans; run commands, read output, iterate until deliverables exist.
- Use non-interactive flags (e.g. `-y`) when a command would otherwise prompt.

---

"""

# Only skip package install when ensurepip works (python3 alone is not enough on Debian).
_INSTALL_SYSTEM_PYTHON = (
    "command -v python3 >/dev/null 2>&1 && python3 -c 'import ensurepip' 2>/dev/null && exit 0; "
    "if command -v apt-get >/dev/null 2>&1; then "
    "  export DEBIAN_FRONTEND=noninteractive && "
    "  apt-get update -qq && "
    "  PYVER=$(python3 -c 'import sys; print(f\"{sys.version_info.major}.{sys.version_info.minor}\")' 2>/dev/null || true) && "
    "  apt-get install -y -qq python3 python3-pip python3-venv && "
    "  if [ -n \"$PYVER\" ]; then apt-get install -y -qq \"python${PYVER}-venv\" 2>/dev/null || true; fi; "
    "elif command -v apk >/dev/null 2>&1; then "
    "  apk add --no-cache python3 py3-pip py3-virtualenv; "
    "fi"
)
# Reuse persisted venv (configs/fast.yaml volume); only pip when import missing.
_INSTALL_STRANDS_VENV = (
    "if test -x /installed-agent/venv/bin/python && "
    "/installed-agent/venv/bin/python -c 'import strands' 2>/dev/null; then exit 0; "
    "fi; "
    "if test -d /installed-agent/venv && ! /installed-agent/venv/bin/python -c 'import sys' 2>/dev/null; then "
    "rm -rf /installed-agent/venv; "
    "fi; "
    "if test -x /installed-agent/venv/bin/python; then "
    "/installed-agent/venv/bin/pip install --quiet --disable-pip-version-check "
    "'strands-agents[litellm,anthropic]' strands-agents-tools; "
    "else "
    "python3 -m venv /installed-agent/venv && "
    "/installed-agent/venv/bin/pip install --quiet --disable-pip-version-check "
    "'strands-agents[litellm,anthropic]' strands-agents-tools; "
    "fi"
)


class StrandsInstalledAgent(BaseInstalledAgent):
    """Install Strands in the sandbox and solve tasks with the shell tool."""

    CLI_FLAGS: ClassVar[list[CliFlag]] = [
        CliFlag("max_turns", cli="--max-turns", type="int", default=80),
        CliFlag("max_tokens", cli="--max-tokens", type="int", default=8192),
    ]
    ENV_VARS: ClassVar[list[EnvVar]] = [
        EnvVar(
            "shell_timeout",
            env="SHELL_DEFAULT_TIMEOUT",
            type="int",
            default=60,
        ),
        EnvVar(
            "strands_non_interactive",
            env="STRANDS_NON_INTERACTIVE",
            type="bool",
            default=True,
            bool_true="true",
            bool_false="false",
        ),
    ]

    @staticmethod
    def name() -> str:
        return "strands"

    def version(self) -> str | None:
        return "0.1.0"

    def get_version_command(self) -> str | None:
        return (
            f"{_VENV_PYTHON} -c 'import strands; print(strands.__version__)' 2>/dev/null "
            f"|| {_VENV_PYTHON} -m pip show strands-agents 2>/dev/null | grep ^Version"
        )

    def parse_version(self, stdout: str) -> str:
        for line in stdout.splitlines():
            line = line.strip()
            if line.startswith("Version:"):
                return line.split(":", 1)[1].strip()
            if line and not line.startswith("Name:"):
                return line
        return stdout.strip() or "unknown"

    async def _is_prebuilt(self, environment: BaseEnvironment) -> bool:
        check = await environment.exec(
            f"test -f {shlex.quote(_PREBUILT_MARKER)} && "
            f"test -x {shlex.quote(_VENV_PYTHON)} && "
            f"{shlex.quote(_VENV_PYTHON)} -c 'import strands' 2>/dev/null && echo yes || true"
        )
        return bool(check.stdout and check.stdout.strip() == "yes")

    async def install(self, environment: BaseEnvironment) -> None:
        if await self._is_prebuilt(environment):
            await self._upload_runner_if_changed(environment)
            return
        await self.exec_as_root(environment, command=_INSTALL_SYSTEM_PYTHON)
        await self.exec_as_agent(environment, command=_INSTALL_STRANDS_VENV)
        await self._upload_runner_if_changed(environment)

    async def _upload_runner_if_changed(self, environment: BaseEnvironment) -> None:
        runner_hash = hashlib.sha256(_RUNNER_SOURCE.read_bytes()).hexdigest()
        check = await environment.exec(
            f"test -f {shlex.quote(_RUNNER_HASH_PATH)} && "
            f"cat {shlex.quote(_RUNNER_HASH_PATH)} || true"
        )
        if check.stdout and check.stdout.strip() == runner_hash:
            return
        await environment.upload_file(_RUNNER_SOURCE, _RUNNER_CONTAINER_PATH)
        await self.exec_as_agent(
            environment,
            command=f"printf '%s' {shlex.quote(runner_hash)} > {shlex.quote(_RUNNER_HASH_PATH)}",
        )

    def _api_env(self) -> dict[str, str]:
        if not self.model_name or "/" not in self.model_name:
            raise ValueError(
                "Model must be provider/model (e.g. anthropic/claude-sonnet-4-6). "
                "Pass -m/--model to harbor run."
            )
        env: dict[str, str] = {}
        try:
            key_vars = get_api_key_var_names_from_model_name(self.model_name)
        except ValueError as exc:
            raise ValueError(
                f"Cannot resolve API keys for model {self.model_name}: {exc}"
            ) from exc

        missing: list[str] = []
        for var in key_vars:
            if self._has_env(var):
                env[var] = self._get_env(var)  # type: ignore[assignment]
            elif var in os.environ:
                env[var] = os.environ[var]
            else:
                missing.append(var)

        if missing:
            raise ValueError(
                f"Missing API key env var(s) for {self.model_name}: {', '.join(missing)}. "
                "Export them on the host before running harbor."
            )
        return env

    def _default_run_env(self) -> dict[str, str]:
        """Terminus-like defaults: non-interactive shell, 60s command timeout."""
        env: dict[str, str] = {
            "STRANDS_NON_INTERACTIVE": "true",
            "SHELL_DEFAULT_TIMEOUT": "60",
            "LITELLM_LOG": "ERROR",
        }
        env.update(self.resolve_env_vars())
        return env

    def render_instruction(self, instruction: str) -> str:
        """Wrap task text so models prioritize shell execution over long prose."""
        text = super().render_instruction(instruction)
        if text.startswith(_INSTRUCTION_PREFIX):
            return text
        return _INSTRUCTION_PREFIX + text

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        del context  # trajectory export can be added later

        model_arg = shlex.quote(self.model_name)
        instruction_arg = shlex.quote(instruction)
        log_path = f"/logs/agent/strands-{uuid.uuid4().hex[:8]}.log"
        cli_flags = self.build_cli_flags()

        merged_env = {**self._api_env(), **self._default_run_env()}

        await self.exec_as_agent(
            environment,
            command=(
                f"{_VENV_PYTHON} {_RUNNER_CONTAINER_PATH} "
                f"--model {model_arg} --instruction {instruction_arg} "
                f"{cli_flags} "
                f"2>&1 | tee {shlex.quote(log_path)}"
            ),
            env=merged_env,
        )

    def populate_context_post_run(self, context: AgentContext) -> None:
        pass
