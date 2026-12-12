"""Agent definitions: markdown files with YAML frontmatter (design §7.1).

Lookup order: ``<repo>/.factory/agents/<role>.md`` → ``~/.factory/agents/<role>.md`` → built-in.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from jinja2 import Environment, StrictUndefined
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ruamel.yaml import YAML

from factory.pipeline.artifacts import ARTIFACTS


class AgentDefError(Exception):
    pass


class AgentMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str
    writes_code: bool = False
    output: str
    timeout_minutes: int = Field(default=20, ge=1, le=240)
    description: str = ""


@dataclass
class AgentDef:
    meta: AgentMeta
    template: str
    source: Path | str

    def render(self, **context: object) -> str:
        env = Environment(
            undefined=StrictUndefined,
            keep_trailing_newline=True,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        return env.from_string(self.template).render(**context)


def parse_agent(text: str, source: Path | str) -> AgentDef:
    if not text.startswith("---"):
        raise AgentDefError(f"{source}: missing YAML frontmatter")
    try:
        _, front, body = text.split("---", 2)
    except ValueError as exc:
        raise AgentDefError(f"{source}: unterminated frontmatter") from exc
    data = YAML(typ="safe").load(front) or {}
    try:
        meta = AgentMeta.model_validate(data)
    except ValidationError as exc:
        raise AgentDefError(f"{source}: {exc}") from exc
    if meta.output not in ARTIFACTS:
        raise AgentDefError(
            f"{source}: unknown output {meta.output!r} (one of: {', '.join(ARTIFACTS)})"
        )
    return AgentDef(meta=meta, template=body.lstrip("\n"), source=source)


def load_agent(role: str, project_dir: Path | None, home: Path) -> AgentDef:
    candidates: list[Path] = []
    if project_dir:
        candidates.append(project_dir / ".factory" / "agents" / f"{role}.md")
    candidates.append(home / "agents" / f"{role}.md")
    for path in candidates:
        if path.exists():
            return parse_agent(path.read_text(encoding="utf-8"), path)
    builtin = files("factory") / "agents" / f"{role}.md"
    if not builtin.is_file():
        raise AgentDefError(f"no agent definition for role {role!r}")
    return parse_agent(builtin.read_text(encoding="utf-8"), f"builtin:{role}.md")
