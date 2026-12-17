"""Backend protocol: how one agent invocation is run (design §7.3).

A backend turns an :class:`AgentRequest` into a command line, and an
:class:`ExecResult` back into the agent's final message plus an error class.
Where the command runs (host now, container in M2) is the executor's job.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol


@dataclass
class AgentRequest:
    """One agent invocation. ``workspace``/``out_dir``/``images`` are paths *as the agent sees
    them* (inside the container in container mode); ``host_*`` are the same places on the host.
    """

    role: str
    stage: str
    prompt: str
    workspace: Path  # cwd for the agent
    out_dir: Path  # scratch dir the agent may write to
    writes_code: bool
    model: str | None = None
    timeout_s: int = 1200
    allowed_commands: list[str] = field(default_factory=list)  # e.g. test/lint commands
    images: list[Path] = field(default_factory=list)
    sandboxed: bool = False  # True inside a task container: the container is the sandbox
    env: dict[str, str] = field(default_factory=dict)  # extra environment for the CLI
    host_workspace: Path | None = None
    host_out_dir: Path | None = None
    # folders (as the agent sees them) it may write in although it doesn't write code, e.g.
    # the chat's memory folder (design §21.3); only needed outside a container
    writable_dirs: list[Path] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.host_workspace = self.host_workspace or self.workspace
        self.host_out_dir = self.host_out_dir or self.out_dir


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool = False


class ErrorKind(StrEnum):
    NONE = "none"
    NOT_INSTALLED = "not_installed"
    AUTH = "auth"
    CONFIG = "config"  # e.g. the CLI's configured model isn't available to this account
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    OTHER = "other"


@dataclass
class AgentResponse:
    final_message: str
    error: ErrorKind
    raw: ExecResult


class Executor(Protocol):
    sandboxed: bool

    def run(
        self, argv: list[str], *, stdin: str | None, cwd: Path, timeout_s: int
    ) -> ExecResult: ...

    def agent_path(self, host_path: Path) -> Path:
        """Where ``host_path`` appears to the agent."""
        ...


class HostExecutor:
    """Runs commands on the host in their own process group, killed on timeout."""

    sandboxed = False

    def agent_path(self, host_path: Path) -> Path:
        return host_path

    def run(self, argv: list[str], *, stdin: str | None, cwd: Path, timeout_s: int) -> ExecResult:
        start = time.monotonic()
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                env={**os.environ, "NO_COLOR": "1", "CI": "1"},
            )
        except FileNotFoundError as exc:
            return ExecResult(127, "", str(exc), time.monotonic() - start)
        try:
            out, err = proc.communicate(stdin, timeout=timeout_s)
            return ExecResult(proc.returncode, out, err, time.monotonic() - start)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
            return ExecResult(-9, out, err, time.monotonic() - start, timed_out=True)
        except KeyboardInterrupt:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise


_AUTH_RE = re.compile(
    r"not logged in|please run /login|unauthori[sz]ed|authentication|invalid api key|"
    r"manual authorization is required|login required|set an auth method|401\b",
    re.I,
)
# Interactive login prompts can appear with exit code 0 (seen with gemini 0.3.x).
_INTERACTIVE_AUTH_RE = re.compile(
    r"enter the authorization code|visit the following url to authori[sz]e", re.I
)
_CONFIG_RE = re.compile(
    r"model_not_found|model[^\n]{0,40}(?:is )?not supported|unknown model|invalid model", re.I
)
_RATE_RE = re.compile(
    r"rate.?limit|usage limit|quota|too many requests|429\b|resource.?exhausted|limit reached",
    re.I,
)


class Backend(ABC):
    name: str

    @abstractmethod
    def command(self, req: AgentRequest) -> list[str]: ...

    def stdin(self, req: AgentRequest) -> str | None:
        return req.prompt

    def final_message(self, result: ExecResult, req: AgentRequest) -> str:
        return result.stdout

    def classify(self, result: ExecResult) -> ErrorKind:
        if result.timed_out:
            return ErrorKind.TIMEOUT
        if result.exit_code == 127:
            return ErrorKind.NOT_INSTALLED
        text = f"{result.stderr}\n{result.stdout}"
        if _INTERACTIVE_AUTH_RE.search(text):
            return ErrorKind.AUTH
        if result.exit_code == 0:
            return ErrorKind.NONE
        if _CONFIG_RE.search(text):
            return ErrorKind.CONFIG
        if _AUTH_RE.search(text):
            return ErrorKind.AUTH
        if _RATE_RE.search(text):
            return ErrorKind.RATE_LIMIT
        return ErrorKind.OTHER

    def invoke(self, req: AgentRequest, executor: Executor) -> AgentResponse:
        result = executor.run(
            self.command(req), stdin=self.stdin(req), cwd=req.workspace, timeout_s=req.timeout_s
        )
        error = self.classify(result)
        message = self.final_message(result, req) if error is ErrorKind.NONE else ""
        return AgentResponse(final_message=message, error=error, raw=result)
