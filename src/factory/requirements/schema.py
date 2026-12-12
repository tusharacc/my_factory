"""``use-cases.yaml``: the single source of truth for a project's requirements (design §10.1).

The Analyst edits only this file; Markdown, Mermaid and Excalidraw are generated from it.
"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

UC_ID = r"^UC-\d{3,}$"
ACTOR_ID = r"^A-[a-z0-9][a-z0-9-]*$"
PART_ID = r"^[A-Za-z][A-Za-z0-9_-]*$"


class RequirementsError(Exception):
    """Invalid requirements. ``str()`` is precise enough to feed back to the Analyst."""


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class System(_M):
    name: str
    description: str = ""


class Actor(_M):
    id: str = Field(pattern=ACTOR_ID)
    name: str
    kind: Literal["primary", "secondary", "system"] = "primary"
    description: str = ""


class Stakeholder(_M):
    who: str
    interest: str


class Extension(_M):
    at: str | int = Field(description="Main-flow step number (or e.g. '2a', '*')")
    condition: str
    steps: list[str]


class Postconditions(_M):
    success: list[str] = []
    failure: list[str] = []


class AcceptanceCriterion(_M):
    id: str
    text: str


class Relation(_M):
    type: Literal["include", "extend", "generalize"]
    target: str = Field(pattern=UC_ID)


class Participant(_M):
    id: str = Field(pattern=PART_ID)
    actor: str | None = None  # an actor id; else ``name`` is required
    name: str | None = None


class Message(_M):
    from_: str = Field(alias="from")
    to: str
    msg: str
    reply: bool = False


class Branch(_M):
    when: str = ""
    steps: list[Step]


class AltFrame(_M):
    alt: list[Branch] = Field(min_length=1)


class OptFrame(_M):
    opt: Branch


class LoopFrame(_M):
    loop: Branch


Step = Message | AltFrame | OptFrame | LoopFrame
Branch.model_rebuild()


class Sequence(_M):
    participants: list[Participant] = Field(min_length=1)
    steps: list[Step] = []


class HistoryEntry(_M):
    version: int
    task: str | None = None
    change: str


class UseCase(_M):
    id: str = Field(pattern=UC_ID)
    title: str
    status: Literal["active", "retired"] = "active"
    goal: str = ""
    level: Literal["summary", "user", "subfunction"] = "user"
    primary_actor: str
    secondary_actors: list[str] = []
    stakeholders: list[Stakeholder] = []
    preconditions: list[str] = []
    trigger: str = ""
    main_flow: list[str] = Field(min_length=1)
    extensions: list[Extension] = []
    errors: list[Extension] = Field(default=[], description="Error flows")
    postconditions: Postconditions = Postconditions()
    acceptance_criteria: list[AcceptanceCriterion] = []
    nfr: list[str] = []
    relations: list[Relation] = []
    sequence: Sequence | None = None
    history: list[HistoryEntry] = []


class Requirements(_M):
    version: int = Field(default=1, ge=0)
    system: System
    actors: list[Actor] = []
    use_cases: list[UseCase] = []

    @model_validator(mode="after")
    def _references(self) -> Requirements:
        problems: list[str] = []
        actor_ids = [a.id for a in self.actors]
        uc_ids = [u.id for u in self.use_cases]
        for kind, ids in (("actor", actor_ids), ("use case", uc_ids)):
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            if dupes:
                problems.append(f"duplicate {kind} ids: {', '.join(dupes)}")
        actors, ucs = set(actor_ids), set(uc_ids)
        for uc in self.use_cases:
            where = f"use_cases[{uc.id}]"
            for a in [uc.primary_actor, *uc.secondary_actors]:
                if a not in actors:
                    problems.append(f"{where}: unknown actor {a!r}")
            for r in uc.relations:
                if r.target not in ucs:
                    problems.append(f"{where}.relations: unknown use case {r.target!r}")
                if r.target == uc.id:
                    problems.append(f"{where}.relations: a use case cannot relate to itself")
            ac_ids = [c.id for c in uc.acceptance_criteria]
            for c in ac_ids:
                if not re.fullmatch(rf"{re.escape(uc.id)}-AC\d+", c):
                    problems.append(
                        f"{where}.acceptance_criteria: id {c!r} must look like {uc.id}-AC1"
                    )
            if len(ac_ids) != len(set(ac_ids)):
                problems.append(f"{where}.acceptance_criteria: duplicate ids")
            if uc.sequence:
                problems += _check_sequence(where, uc.sequence, actors)
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def use_case(self, uc_id: str) -> UseCase | None:
        return next((u for u in self.use_cases if u.id == uc_id), None)

    def actor(self, actor_id: str) -> Actor | None:
        return next((a for a in self.actors if a.id == actor_id), None)

    def next_uc_id(self) -> str:
        nums = [int(u.id[3:]) for u in self.use_cases]
        return f"UC-{(max(nums) if nums else 0) + 1:03d}"


def _check_sequence(where: str, seq: Sequence, actors: set[str]) -> list[str]:
    problems: list[str] = []
    ids = [p.id for p in seq.participants]
    if len(ids) != len(set(ids)):
        problems.append(f"{where}.sequence: duplicate participant ids")
    for p in seq.participants:
        if p.actor is None and not p.name:
            problems.append(f"{where}.sequence.participants[{p.id}]: needs `actor` or `name`")
        if p.actor is not None and p.actor not in actors:
            problems.append(f"{where}.sequence.participants[{p.id}]: unknown actor {p.actor!r}")
    known = set(ids)

    def walk(steps: list[Step]) -> None:
        for s in steps:
            if isinstance(s, Message):
                for end in (s.from_, s.to):
                    if end not in known:
                        problems.append(
                            f"{where}.sequence: message {s.msg!r} uses unknown participant {end!r}"
                        )
            elif isinstance(s, AltFrame):
                for b in s.alt:
                    walk(b.steps)
            elif isinstance(s, OptFrame):
                walk(s.opt.steps)
            else:
                walk(s.loop.steps)

    walk(seq.steps)
    return problems


# ------------------------------------------------------------------------ I/O


def _yaml() -> YAML:
    y = YAML()
    y.default_flow_style = False
    y.width = 100
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def parse(text: str, source: str = "use-cases.yaml") -> Requirements:
    try:
        data = YAML(typ="safe").load(text)
    except YAMLError as exc:
        raise RequirementsError(f"{source}: not valid YAML ({exc})") from exc
    if not isinstance(data, dict):
        raise RequirementsError(f"{source}: expected a mapping at the top level")
    try:
        return Requirements.model_validate(data)
    except ValidationError as exc:
        problems = []
        for e in exc.errors():
            loc = ".".join(str(p) for p in e["loc"]) or "<root>"
            problems.append(f"{loc}: {e['msg'].removeprefix('Value error, ')}")
        raise RequirementsError(f"{source}: " + "; ".join(problems)) from exc


def load(path: Path) -> Requirements:
    return parse(path.read_text(encoding="utf-8"), str(path.name))


def dump(req: Requirements) -> str:
    data = req.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    data = {"version": req.version, **data}  # always written, first
    buf = StringIO()
    _yaml().dump(data, buf)
    return buf.getvalue()
