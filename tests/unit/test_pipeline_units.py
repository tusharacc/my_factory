from pathlib import Path

import pytest

from factory.core.config import FactoryConfig
from factory.pipeline.agents import AgentDefError, load_agent, parse_agent
from factory.pipeline.artifacts import (
    ArtifactError,
    ReviewReport,
    TriageReport,
    VerifyReport,
    extract_json,
    parse_artifact,
)
from factory.pipeline.engine import _model_for_stage, _normalize, _output_rules, load_routes

ROLES = ["triage", "analyst", "spec", "implement", "review", "verify", "foreman"]


class TestExtraction:
    def test_plain_json(self) -> None:
        assert extract_json('{"a": 1}') == {"a": 1}

    def test_fenced_json_last_wins(self) -> None:
        text = 'draft:\n```json\n{"a": 1}\n```\nfinal:\n```json\n{"a": 2}\n```'
        assert extract_json(text) == {"a": 2}

    def test_json_inside_prose(self) -> None:
        assert extract_json('Here you go: {"a": {"b": 2}} done') == {"a": {"b": 2}}

    def test_no_json(self) -> None:
        with pytest.raises(ArtifactError, match="no JSON object"):
            extract_json("nothing here")

    def test_non_object_json_rejected(self) -> None:
        with pytest.raises(ArtifactError):
            extract_json("[1, 2]")

    def test_schema_errors_name_fields(self) -> None:
        with pytest.raises(ArtifactError, match="size"):
            parse_artifact(TriageReport, '{"clear": true, "summary": "x"}')

    def test_extra_keys_ignored(self) -> None:
        a = parse_artifact(TriageReport, '{"clear": true, "size": "bug", "summary": "s", "x": 1}')
        assert a.size == "bug" and a.questions == []


class TestReportLogic:
    def test_blocking_findings(self) -> None:
        r = ReviewReport.model_validate(
            {
                "verdict": "changes_requested",
                "findings": [
                    {"severity": "LOW", "issue": "nit"},
                    {"severity": "MEDIUM", "issue": "m"},
                ],
            }
        )
        assert [f.issue for f in r.blocking()] == ["m"]

    def test_manual_is_not_failure(self) -> None:
        v = VerifyReport.model_validate(
            {
                "verdict": "pass",
                "results": [
                    {"criterion_id": "AC1", "status": "MANUAL"},
                    {"criterion_id": "AC2", "status": "FAIL"},
                ],
            }
        )
        assert [r.criterion_id for r in v.failures()] == ["AC2"]


class TestAgents:
    @pytest.mark.parametrize("role", ROLES)
    def test_builtin_agents_render_with_full_context(self, role: str, tmp_path: Path) -> None:
        agent = load_agent(role, None, tmp_path)
        text = agent.render(**_full_context())
        assert "Task t-1" in text or "task t-1" in text
        assert "{{" not in text and "{%" not in text

    def test_implement_renders_fix_findings(self, tmp_path: Path) -> None:
        from factory.pipeline.artifacts import Finding

        ctx = _full_context()
        ctx["fix_findings"] = [Finding(severity="HIGH", file="a.py", line=3, issue="bug")]
        ctx["round"] = 2
        text = load_agent("implement", None, tmp_path).render(**ctx)
        assert "Fix round 2" in text and "[HIGH] a.py:3 — bug" in text

    def test_implement_renders_a_merge_conflict(self, tmp_path: Path) -> None:
        ctx = _full_context()
        ctx["conflict"] = {"branch": "main", "files": ["UU app.py"], "incoming": ["abc theirs"]}
        text = load_agent("implement", None, tmp_path).render(**ctx)
        assert "Merge conflict: resolve it" in text and "- `UU app.py`" in text
        assert "- abc theirs" in text and "don't run `git merge`" in text
        assert "Merge conflict" not in load_agent("implement", None, tmp_path).render(
            **_full_context()
        )

    def test_a_correction_reaches_analyst_verify_and_implement(self, tmp_path: Path) -> None:
        ctx = _full_context()
        assert "Conformance check" not in load_agent("verify", None, tmp_path).render(**ctx)
        ctx["conformance"] = True
        verify = load_agent("verify", None, tmp_path).render(**ctx)
        assert "Conformance check" in verify and "Only the use-case criteria" in verify
        ctx["verify_failures"] = [{"criterion_id": "UC-001-AC1", "evidence": "subtracts"}]
        implement = load_agent("implement", None, tmp_path).render(**ctx)
        assert "doesn't follow the corrected use cases" in implement
        assert "Verification failed" not in implement
        ctx["task"] = {**ctx["task"], "size": "correction"}  # type: ignore[dict-item]
        analyst = load_agent("analyst", None, tmp_path).render(**ctx)
        assert "This is a correction from the developer" in analyst

    def test_affected_use_cases_reach_downstream_agents(self, tmp_path: Path) -> None:
        for role in ("spec", "implement", "review", "verify", "foreman"):
            text = load_agent(role, None, tmp_path).render(**_full_context())
            assert "UC-001-AC1: 2+2=4" in text, role

    def test_learning_reaches_the_right_agents(self, tmp_path: Path) -> None:
        for role in ROLES:
            text = load_agent(role, None, tmp_path).render(**_full_context())
            assert ("no test (app.py) → add a test" in text) == (
                role in ("spec", "implement", "review")
            ), role
            assert ("Tests run with pytest" in text) == (
                role in ("spec", "implement", "review", "foreman")
            ), role

    @pytest.mark.parametrize("role", ROLES)
    def test_every_agent_sees_the_developers_answers(self, role: str, tmp_path: Path) -> None:
        """A stage that asked a question must see the answer when it re-runs."""
        text = load_agent(role, None, tmp_path).render(**_full_context())
        assert "Which?" in text and "add" in text

    def test_analyst_modes(self, tmp_path: Path) -> None:
        agent = load_agent("analyst", None, tmp_path)
        ctx = _full_context()
        update = agent.render(**ctx)
        assert "update it **incrementally**" in update and "- Split UC-002" in update
        assert "Existing documentation" not in update and "Report gaps only" in update
        req = dict(ctx["requirements"])  # type: ignore[call-overload]
        ctx["requirements"] = req | {"mode": "reverse", "exists": False}
        ctx["feedback"] = []
        reverse = agent.render(**ctx)
        assert "reverse-engineer" in reverse and "requested changes" not in reverse
        assert "`docs/api.md`" in reverse and "and 3 more" in reverse
        assert "Be specific and complete" in reverse
        assert 'use cases at the "user goal" level' in reverse
        ctx["requirements"] = req | {
            "mode": "reverse",
            "exists": True,
            "focus": "billing",
            "docs": [],
            "more_docs": 0,
        }
        focused = agent.render(**ctx)
        assert "**Focus: billing.**" in focused and 'user goal" level' not in focused
        assert "no documentation besides the code" in focused
        assert "already exists: complete and correct it" in focused
        ctx["requirements"] = req | {"mode": "update", "exists": False}
        assert "There are no requirements yet" in agent.render(**ctx)

    def test_project_override_wins(self, tmp_path: Path) -> None:
        proj = tmp_path / "p"
        (proj / ".factory" / "agents").mkdir(parents=True)
        (proj / ".factory" / "agents" / "triage.md").write_text(
            "---\nrole: triage\noutput: triage_report\n---\nCustom {{ task.id }}\n"
        )
        agent = load_agent("triage", proj, tmp_path / "home")
        assert agent.render(task={"id": "t-9"}).strip() == "Custom t-9"

    def test_home_override(self, tmp_path: Path) -> None:
        (tmp_path / "agents").mkdir()
        (tmp_path / "agents" / "spec.md").write_text(
            "---\nrole: spec\noutput: spec\n---\nHome spec\n"
        )
        assert "Home spec" in load_agent("spec", None, tmp_path).template

    @pytest.mark.parametrize(
        ("text", "match"),
        [
            ("no frontmatter", "missing YAML frontmatter"),
            ("---\nrole: x\n", "unterminated"),
            ("---\nrole: x\noutput: nope\n---\nbody", "unknown output"),
            ("---\nrole: x\noutput: spec\nbogus: 1\n---\nbody", "bogus"),
        ],
    )
    def test_invalid_definitions(self, text: str, match: str) -> None:
        with pytest.raises(AgentDefError, match=match):
            parse_agent(text, "test.md")

    def test_unknown_role(self, tmp_path: Path) -> None:
        with pytest.raises(AgentDefError, match="no agent definition"):
            load_agent("astronaut", None, tmp_path)


class TestEngineHelpers:
    def test_routes(self) -> None:
        routes = load_routes()
        assert set(routes) == {"bug", "small", "medium", "large", "analysis", "correction"}
        assert routes["analysis"] == ["analyst", "gate:approval", "deliver"]
        assert routes["bug"][0] == "implement" and routes["bug"][-1] == "deliver"
        assert "gate:approval" in routes["medium"]

    @pytest.mark.parametrize(
        ("stage", "name"),
        [
            ("triage", "TriageReport"),
            ("spec", "Spec"),
            ("implement", "ImplementReport"),
            ("fix-2", "ImplementReport"),
            ("review-3", "ReviewReport"),
            ("verify-1", "VerifyReport"),
            ("verify-fix-1", "ImplementReport"),
            ("deliver-summary", "DeliverySummary"),
            ("other", "ImplementReport"),
        ],
    )
    def test_model_for_stage(self, stage: str, name: str) -> None:
        assert _model_for_stage(stage).__name__ == name

    def test_normalize_unclear_triage(self) -> None:
        t = _normalize("triage", TriageReport(clear=False, size="bug", summary="vague"))
        assert t.questions and "vague" in t.questions[0]

    def test_output_rules_include_schema_and_correction(self, tmp_path: Path) -> None:
        text = _output_rules(TriageReport, tmp_path, "bad json")
        assert '"size"' in text and "## Correction" in text and "bad json" in text
        assert "## Correction" not in _output_rules(TriageReport, tmp_path, None)


def _full_context() -> dict[str, object]:
    from factory.pipeline.artifacts import Criterion, Spec

    return {
        "task": {"id": "t-1", "title": "Fix add", "body": "add() subtracts", "size": "bug"},
        "project": {"name": "app", "path": "/x"},
        "commands": FactoryConfig().commands.model_dump() | {"test": "pytest"},
        "answers": [{"q": "Which?", "a": "add"}],
        "triage": TriageReport(clear=True, size="bug", summary="add subtracts"),
        "spec": Spec(
            approach="edit", steps=["s1"], acceptance_criteria=[Criterion(id="AC1", text="adds")]
        ),
        "base": "origin/main",
        "diff": "+x",
        "diff_stat": " app.py | 1 +",
        "memory": "Tests run with pytest",
        "lessons": ["no test (app.py) → add a test"],
        "fix_findings": [],
        "verify_failures": [],
        "conflict": None,
        "conformance": False,
        "round": 0,
        "history": ["triage: ok"],
        "feedback": ["Split UC-002"],
        "requirements": {
            "path": "docs/requirements",
            "file": "docs/requirements/use-cases.yaml",
            "mode": "update",
            "exists": True,
            "focus": None,
            "docs": ["README.md", "docs/api.md"],
            "more_docs": 3,
            "affected": [
                {
                    "id": "UC-001",
                    "title": "Add numbers",
                    "status": "active",
                    "acceptance_criteria": [{"id": "UC-001-AC1", "text": "2+2=4"}],
                }
            ],
            "version": 2,
            "summary": "changed UC-001",
        },
    }


def test_error_detail_skips_json_closers() -> None:
    from factory.pipeline.engine import error_detail

    out = '{\n  "error": {\n    "message": "Please set an Auth method",\n    "code": 41\n  }\n}\n'
    assert error_detail(out) == "Please set an Auth method"
    assert error_detail("boom\nError: token expired\n") == "token expired"
    assert error_detail("Traceback\nValueError boom\n") == "ValueError boom"
    assert error_detail("}\n") == ""
    assert error_detail("") == ""


def test_local_backend_reaches_ollama_only_inside_containers() -> None:
    from factory.pipeline.engine import _backend_env

    cfg = FactoryConfig()
    assert _backend_env(cfg, "local", sandboxed=True) == {
        "OLLAMA_HOST": "http://host.docker.internal:11434"
    }
    assert _backend_env(cfg, "local", sandboxed=False) == {}
    assert _backend_env(cfg, "claude", sandboxed=True) == {}


def test_learning_config_is_a_project_key(tmp_path: Path) -> None:
    from factory.core.config import load_config
    from factory.core.paths import FactoryPaths

    (tmp_path / ".factory.yaml").write_text("learning: {lessons: 2, memory_max_chars: 2000}\n")
    cfg = load_config(FactoryPaths(tmp_path / "home"), tmp_path)
    assert cfg.learning.lessons == 2 and cfg.learning.memory_max_chars == 2000
