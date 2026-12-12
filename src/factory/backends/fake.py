"""Scripted backend for deterministic tests and dry runs.

A script maps a role to a list of steps consumed in order (the last step repeats).
Each step can write files into the workspace, return a message/artifact, or fail.

YAML form (``FACTORY_FAKE_SCRIPT=path``)::

    triage:
      - artifact: {clear: true, size: bug, summary: "…"}
    implement:
      - files: {"app.py": "print('fixed')\\n"}
        artifact: {summary: "fixed", files_changed: ["app.py"]}
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.backends.base import (
    AgentRequest,
    AgentResponse,
    Backend,
    ErrorKind,
    ExecResult,
    Executor,
)
from factory.core.config import read_yaml


@dataclass
class FakeStep:
    artifact: dict[str, Any] | None = None
    message: str | None = None  # raw final message (overrides artifact)
    files: dict[str, str] = field(default_factory=dict)
    delete: list[str] = field(default_factory=list)
    error: ErrorKind = ErrorKind.NONE
    stderr: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FakeStep:
        return cls(
            artifact=d.get("artifact"),
            message=d.get("message"),
            files=dict(d.get("files", {})),
            delete=list(d.get("delete", [])),
            error=ErrorKind(d.get("error", "none")),
            stderr=d.get("stderr", ""),
        )


class FakeBackend(Backend):
    name = "fake"

    def __init__(
        self,
        script: dict[str, list[FakeStep]] | None = None,
        name: str = "fake",
        state_file: Path | None = None,
    ):
        self.name = name
        self.script = script or {}
        self.calls: list[AgentRequest] = []
        self._state_file = state_file
        self._cursor: dict[str, int] = (
            json.loads(state_file.read_text()) if state_file and state_file.exists() else {}
        )

    @classmethod
    def from_file(cls, path: Path, name: str = "fake") -> FakeBackend:
        raw = read_yaml(path)
        # Cursors persist next to the script so a dry run can span several CLI calls.
        return cls(
            {role: [FakeStep.from_dict(s) for s in steps] for role, steps in raw.items()},
            name=name,
            state_file=path.with_name(path.name + ".state.json"),
        )

    def command(self, req: AgentRequest) -> list[str]:
        return ["fake-agent", req.role]

    def _next(self, role: str) -> FakeStep:
        steps = self.script.get(role)
        if not steps:
            return FakeStep(artifact={"summary": f"fake {role} output"})
        i = self._cursor.get(role, 0)
        self._cursor[role] = i + 1
        if self._state_file:
            self._state_file.write_text(json.dumps(self._cursor))
        return steps[min(i, len(steps) - 1)]

    def invoke(self, req: AgentRequest, executor: Executor) -> AgentResponse:
        self.calls.append(req)
        step = self._next(req.role)
        if step.error is not ErrorKind.NONE:
            raw = ExecResult(
                1,
                "",
                step.stderr or step.error.value,
                0.0,
                timed_out=step.error is ErrorKind.TIMEOUT,
            )
            return AgentResponse("", step.error, raw)
        root = req.host_workspace or req.workspace
        for rel, content in step.files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        for rel in step.delete:
            (root / rel).unlink(missing_ok=True)
        message = step.message if step.message is not None else json.dumps(step.artifact or {})
        return AgentResponse(message, ErrorKind.NONE, ExecResult(0, message, "", 0.0))
