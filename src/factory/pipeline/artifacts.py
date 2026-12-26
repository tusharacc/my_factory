"""Stage artifacts: pydantic models, JSON Schema export, extraction from agent output (§7.4).

Every artifact may carry ``questions``: when non-empty the task pauses for the developer.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from factory.core.config import TaskSize


class Artifact(BaseModel):
    model_config = ConfigDict(extra="ignore")

    questions: list[str] = Field(
        default=[], description="Questions for the developer. Non-empty pauses the task."
    )


class TriageReport(Artifact):
    clear: bool = Field(description="Is the task specific enough to implement?")
    size: TaskSize = Field(description="bug | small | medium | large")
    behaviour_change: bool = Field(
        default=True, description="Does the task change user-visible behaviour?"
    )
    summary: str = Field(description="One-paragraph restatement of the task")


class ImplementReport(Artifact):
    summary: str
    files_changed: list[str] = []
    tests_added: list[str] = []
    notes: str = ""


class Criterion(BaseModel):
    id: str = Field(description="e.g. AC1")
    text: str
    uc_ref: str | None = None


class Spec(Artifact):
    approach: str
    files: list[str] = []
    steps: list[str] = []
    test_plan: list[str] = []
    acceptance_criteria: list[Criterion] = []


class Severity(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class Finding(BaseModel):
    severity: Severity
    file: str | None = None
    line: int | None = None
    issue: str
    suggestion: str = ""
    uc_ref: str | None = None


class ReviewReport(Artifact):
    findings: list[Finding] = []
    verdict: Literal["approve", "changes_requested"]
    summary: str = ""

    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity in (Severity.HIGH, Severity.MEDIUM)]


class CriterionResult(BaseModel):
    criterion_id: str
    status: Literal["PASS", "FAIL", "MANUAL"]
    evidence: str = ""


class VerifyReport(Artifact):
    results: list[CriterionResult] = []
    tests_run: list[str] = []
    verdict: Literal["pass", "fail"]
    summary: str = ""

    def failures(self) -> list[CriterionResult]:
        # MANUAL never counts as failure (AC-7.6)
        return [r for r in self.results if r.status == "FAIL"]


class Gap(BaseModel):
    """Where the documentation and the code disagree, or knowledge is missing."""

    model_config = ConfigDict(extra="ignore")

    kind: Literal["undocumented", "contradiction", "outdated", "incomplete"] = Field(
        description="undocumented: the code does it, no document says so; contradiction: a "
        "document says X, the code does Y; outdated: a document describes something the code no "
        "longer has; incomplete: the requirements can't say it from the code (needs the developer)"
    )
    where: str = Field(
        description="Document path and/or code location, e.g. docs/api.md, app/pay.py:40"
    )
    detail: str
    uc_ref: str | None = None
    suggestion: str = ""


GAP_KINDS = ("contradiction", "outdated", "incomplete", "undocumented")  # most urgent first


class AnalystReport(Artifact):
    summary: str = Field(description="What changed in the requirements, in one paragraph")
    rationale: str = Field(default="", description="Why; becomes the CHANGELOG entry text")
    docs_read: list[str] = Field(default=[], description="Existing documents you compared")
    gaps: list[Gap] = []
    # Filled in by the engine from the validated YAML, not by the agent:
    version: int = 0
    affected: list[str] = []
    diff_summary: str = ""


class DeliverySummary(Artifact):
    commit_title: str = Field(max_length=120)
    commit_body: str
    memory_notes: list[str] = Field(
        default=[],
        description="0-5 durable facts about the project worth remembering for future tasks "
        "(architecture, conventions, pitfalls); none that the project memory already has",
    )


ARTIFACTS: dict[str, type[Artifact]] = {
    "triage_report": TriageReport,
    "spec": Spec,
    "implement_report": ImplementReport,
    "review_report": ReviewReport,
    "verify_report": VerifyReport,
    "delivery_summary": DeliverySummary,
    "analyst_report": AnalystReport,
}


def schema_json(model: type[Artifact]) -> str:
    return json.dumps(model.model_json_schema(), indent=2)


class ArtifactError(Exception):
    """The agent's output didn't contain a valid artifact. ``str()`` is fed back to the agent."""


_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _candidates(text: str) -> list[str]:
    """JSON object candidates: fenced blocks (last first), then the outermost {...} span."""
    found = list(reversed(_FENCE_RE.findall(text)))
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        found.append(stripped)
    first, last = text.find("{"), text.rfind("}")
    if 0 <= first < last:
        found.append(text[first : last + 1])
    return found


def extract_json(text: str) -> dict[str, Any]:
    for cand in _candidates(text):
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise ArtifactError("no JSON object found in the final message")


def parse_artifact[A: Artifact](model: type[A], text: str) -> A:
    data = extract_json(text)
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()
        )
        raise ArtifactError(f"JSON does not match the schema: {problems}") from exc
