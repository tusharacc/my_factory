"""M3 engine scenarios: Analyst stage, approval gate, `analyze`, layout preservation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.core.config import TaskSize
from factory.core.db import Database
from factory.core.models import TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.tasks import TaskError, approve, get_task, request_changes
from factory.git.repo import Workspace
from tests.conftest import sh
from tests.integration.test_engine import (
    ANALYST,
    PASS,
    REQ_FILE,
    REQ_V1,
    TRIAGE_BUG,
    Fakes,
    engine,
    new_task,
    stages,
    step,
    task_of,
)

MEDIUM = {**TRIAGE_BUG, "size": "medium"}
REQ_V2 = (
    REQ_V1
    + """  - id: UC-002
    title: Subtract two numbers
    primary_actor: A-user
    main_flow: ["User enters two numbers", "System shows the difference"]
    acceptance_criteria: [{ id: UC-002-AC1, text: "sub(5, 2) returns 3" }]
"""
)


def ws(home: FactoryPaths, tid: str) -> Workspace:
    return Workspace(home.workspaces / tid)


def delivered(home: FactoryPaths, tid: str) -> str:
    """The delivery description: the merge message and the factory's report."""
    return (home.tasks / tid / "delivery.md").read_text()


def branch_files(home: FactoryPaths, tid: str) -> list[str]:
    return sh("git", "ls-tree", "-r", "--name-only", "HEAD", cwd=ws(home, tid).path).split()


def test_medium_task_pauses_for_approval_then_delivers(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy(triage=MEDIUM)
    tid = new_task(db, gh_repo)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.AWAITING_APPROVAL
    assert stages(db, tid)[-2:] == [
        ("analyst", "claude", "succeeded"),
        ("approval", "-", "waiting"),
    ]
    # the agent wrote only the YAML; the factory generated and committed the rest
    files = branch_files(home, tid)
    for f in (
        "use-cases.yaml",
        "README.md",
        "CHANGELOG.md",
        "use-cases/UC-001.md",
        "diagrams/use-case.excalidraw",
        "diagrams/seq-UC-001.excalidraw",
        "diagrams/sequences/UC-001.mmd",
    ):
        assert f"docs/requirements/{f}" in files, f
    yaml_text = (ws(home, tid).path / REQ_FILE).read_text()
    assert yaml_text.startswith("version: 1") and f"task: {tid}" in yaml_text
    assert "add() must add." in (ws(home, tid).path / "docs/requirements/CHANGELOG.md").read_text()
    assert not (home.tasks / tid / "delivery.md").exists()  # nothing delivered yet

    with pytest.raises(TaskError, match="not waiting for input"):
        from factory.core.tasks import answer

        with db.session() as s:
            answer(s, get_task(s, tid), "yes")
    with db.session() as s:
        approve(s, get_task(s, tid))
    assert eng.run(tid) == TaskStatus.DONE
    assert ("approval", "-", "succeeded") in stages(db, tid)
    # traceability: use-case criteria reach spec/verify, UC ids reach the PR
    spec_prompt = next(c.prompt for c in fakes.claude.calls if c.stage == "spec")
    assert "UC-001-AC1: add(2, 2) returns 4" in spec_prompt
    verify_prompt = next(c.prompt for c in fakes.claude.calls if c.stage.startswith("verify"))
    assert "UC-001-AC1" in verify_prompt
    body = delivered(home, tid)
    assert (
        "**Requirements v1**" in body and "[UC-001](docs/requirements/use-cases/UC-001.md)" in body
    )


def test_request_changes_reruns_analyst_with_feedback(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy(triage=MEDIUM)
    fakes.claude.script["analyst"] = [
        step(files={REQ_FILE: REQ_V1}, artifact=ANALYST),
        step(files={REQ_FILE: REQ_V2}, artifact={"summary": "added UC-002"}),
    ]
    tid = new_task(db, gh_repo)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.AWAITING_APPROVAL
    with db.session() as s:
        with pytest.raises(TaskError, match="say what should change"):
            request_changes(s, get_task(s, tid), "  ")
        request_changes(s, get_task(s, tid), "Also cover subtraction")
    assert eng.run(tid) == TaskStatus.AWAITING_APPROVAL
    second = [c for c in fakes.claude.calls if c.stage == "analyst"][1]
    assert "requested changes" in second.prompt and "Also cover subtraction" in second.prompt
    yaml_text = (ws(home, tid).path / REQ_FILE).read_text()
    # still one iteration of the requirements (v1 relative to the base branch)
    assert yaml_text.startswith("version: 1") and "UC-002" in yaml_text
    assert yaml_text.count(f"task: {tid}") == 2  # one history entry per use case, not doubled
    with db.session() as s:
        approve(s, get_task(s, tid))
    assert eng.run(tid) == TaskStatus.DONE
    with db.session() as s, pytest.raises(TaskError, match="not awaiting approval"):
        approve(s, get_task(s, tid))


def test_invalid_yaml_gets_corrective_retry(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    fakes = Fakes().happy(triage=MEDIUM)
    bad = REQ_V1.replace("primary_actor: A-user", "primary_actor: A-ghost")
    fakes.claude.script["analyst"] = [
        step(files={REQ_FILE: bad}, artifact=ANALYST),
        step(files={REQ_FILE: REQ_V1}, artifact=ANALYST),
    ]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    retry = [c for c in fakes.claude.calls if c.stage == "analyst"][1].prompt
    assert "unknown actor 'A-ghost'" in retry
    assert [st for s, _, st in stages(db, tid) if s == "analyst"] == ["failed", "succeeded"]


def test_missing_yaml_is_rejected(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    fakes = Fakes().happy(triage=MEDIUM)
    fakes.claude.script["analyst"] = [step(artifact=ANALYST)]
    fakes.gemini.script["analyst"] = [step(artifact=ANALYST)]  # the fallback forgets too
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.FAILED
    with db.session() as s:
        err = [e for e in get_task(s, tid).events if e.type == "task.failed"][-1]
        assert "did not write docs/requirements/use-cases.yaml" in err.payload["error"]


def test_analyst_cannot_touch_code(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    fakes = Fakes().happy(triage=MEDIUM)
    fakes.claude.script["analyst"] = [
        step(files={REQ_FILE: REQ_V1, "app.py": "hacked\n"}, artifact=ANALYST)
    ]
    fakes.codex.script["implement"] = [step(artifact={"summary": "nothing"})]
    tid = new_task(db, gh_repo)
    engine(db, home, fakes).run(tid)
    analyst_commit = sh("git", "log", "--format=%H %s", cwd=gh_repo).splitlines()
    sha = next(line.split()[0] for line in analyst_commit if "factory(analyst)" in line)
    changed = sh("git", "show", "--name-only", "--format=", sha, cwd=gh_repo).split()
    assert changed and all(f.startswith("docs/requirements/") for f in changed)


def test_existing_requirements_cannot_lose_use_cases(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    _seed_requirements(gh_repo, gitenv, REQ_V2)
    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    fakes = Fakes().happy(triage=MEDIUM)
    fakes.claude.script["analyst"] = [step(files={REQ_FILE: REQ_V1}, artifact=ANALYST)] * 2
    fakes.gemini.script["analyst"] = [step(files={REQ_FILE: REQ_V1}, artifact=ANALYST)] * 2
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.FAILED
    retry = [c for c in fakes.claude.calls if c.stage == "analyst"][1].prompt
    assert "UC-002 was deleted; set `status: retired` instead" in retry


def test_unchanged_requirements_skip_the_gate(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    _seed_requirements(gh_repo, gitenv, REQ_V1)
    fakes = Fakes().happy(triage=MEDIUM)
    fakes.claude.script["analyst"] = [step(artifact=ANALYST)]  # reads, changes nothing
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert ("approval", "-", "skipped") in stages(db, tid)
    assert "**Requirements" not in delivered(home, tid)


def test_small_behaviour_change_runs_analyst_without_gate(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy(triage={**TRIAGE_BUG, "size": "small"})
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    names = [s for s, _, _ in stages(db, tid)]
    assert names[:2] == ["triage", "analyst"] and "approval" not in names


def test_analyze_reverse_engineers_without_triage(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    # analysis is always reviewed, even when the config gates no sizes (old config files)
    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    fakes = Fakes().happy()
    tid = new_task(db, gh_repo, text="Reverse-engineer the requirements", size=TaskSize.ANALYSIS)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.AWAITING_APPROVAL
    assert [s for s, _, _ in stages(db, tid)] == ["analyst", "approval"]
    prompt = fakes.claude.calls[0].prompt
    assert "reverse-engineer the requirements" in prompt
    with db.session() as s:
        approve(s, get_task(s, tid))
    assert eng.run(tid) == TaskStatus.DONE
    assert [s for s, _, _ in stages(db, tid)][-1] == "deliver-summary"
    assert fakes.gemini.calls == [] and fakes.codex.calls == []
    assert task_of(db, tid).delivery_url


def test_manual_layout_survives_the_next_iteration(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    """AC-ANL-5: positions/colours set in the editor and hand-drawn notes are kept."""
    from factory.requirements.generate import regenerate

    req_dir = gh_repo / "docs" / "requirements"
    req_dir.mkdir(parents=True)
    (req_dir / "use-cases.yaml").write_text(REQ_V1)
    regenerate(req_dir)
    diagram = req_dir / "diagrams" / "use-case.excalidraw"
    doc = json.loads(diagram.read_text())
    for el in doc["elements"]:
        if el["id"] == "uc:UC-001":
            el.update(x=900, y=700, backgroundColor="#ffc9c9")
    doc["elements"].append({**doc["elements"][0], "id": "UserNote123", "x": 5, "y": 5})
    diagram.write_text(json.dumps(doc))
    _commit_all(gh_repo, gitenv, "docs: requirements with manual layout")

    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    fakes = Fakes().happy(triage=MEDIUM)
    fakes.claude.script["analyst"] = [step(files={REQ_FILE: REQ_V2}, artifact=ANALYST)]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE

    out = json.loads((gh_repo / "docs/requirements/diagrams/use-case.excalidraw").read_text())
    by_id = {e["id"]: e for e in out["elements"]}
    assert (by_id["uc:UC-001"]["x"], by_id["uc:UC-001"]["y"]) == (900, 700)
    assert by_id["uc:UC-001"]["backgroundColor"] == "#ffc9c9"
    assert "UserNote123" in by_id and "uc:UC-002" in by_id
    new, old = by_id["uc:UC-002"], by_id["uc:UC-001"]
    assert not (
        abs(new["x"] - old["x"]) < old["width"] and abs(new["y"] - old["y"]) < old["height"]
    )
    yaml_text = (gh_repo / REQ_FILE).read_text()
    assert yaml_text.startswith("version: 2")


def _commit_all(repo: Path, gitenv: Path, msg: str) -> None:
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", msg, cwd=repo)
    sh("git", "push", "-q", "origin", "HEAD", cwd=repo)


def _seed_requirements(repo: Path, gitenv: Path, yaml_text: str) -> None:
    from factory.requirements.generate import iterate

    req_dir = repo / "docs" / "requirements"
    req_dir.mkdir(parents=True)
    (req_dir / "use-cases.yaml").write_text(yaml_text)
    iterate(req_dir, base=None, task_id=None)
    _commit_all(repo, gitenv, "docs: requirements")


def test_analysis_compares_existing_docs_and_reports_gaps(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    from factory.requirements.docs import analysis_text

    (gh_repo / "docs").mkdir()
    (gh_repo / "docs" / "math.md").write_text("add() returns the sum.\n")
    sh("git", "add", "-A", cwd=gh_repo)
    sh("git", "commit", "-qm", "docs", cwd=gh_repo)
    sh("git", "push", "-q", "origin", "HEAD", cwd=gh_repo)
    fakes = Fakes().happy()
    fakes.claude.script["analyst"] = [
        step(
            files={REQ_FILE: REQ_V1},
            artifact={
                **ANALYST,
                "docs_read": ["README.md", "docs/math.md"],
                "gaps": [
                    {
                        "kind": "undocumented",
                        "where": "app.py:1",
                        "detail": "add() exists",
                        "uc_ref": "UC-001",
                    },
                    {
                        "kind": "contradiction",
                        "where": "docs/math.md",
                        "detail": "says sum",
                        "suggestion": "fix add()",
                    },
                    {"kind": "bogus", "where": "x", "detail": "rejected kind"},
                ],
            },
        ),
        step(
            files={REQ_FILE: REQ_V1},
            artifact={
                **ANALYST,
                "gaps": [
                    {
                        "kind": "undocumented",
                        "where": "app.py:1",
                        "detail": "add() exists",
                        "uc_ref": "UC-001",
                    },
                    {
                        "kind": "contradiction",
                        "where": "docs/math.md",
                        "detail": "says sum",
                        "suggestion": "fix add()",
                    },
                ],
            },
        ),
    ]
    tid = new_task(db, gh_repo, text=analysis_text("calc", "arithmetic"), size=TaskSize.ANALYSIS)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.AWAITING_APPROVAL
    prompt = fakes.claude.calls[0].prompt
    assert "**Focus: arithmetic.**" in prompt
    assert "- `docs/math.md`" in prompt and "- `README.md`" in prompt
    assert "use-cases.yaml`" in prompt and "- `docs/requirements" not in prompt
    # an invalid gap kind is an artifact error: corrected on the retry
    assert len(fakes.claude.calls) == 2
    with db.session() as s:
        waiting = [e for e in get_task(s, tid).events if e.type == "task.awaiting_approval"]
        assert waiting[-1].payload["gaps"] == 2 and waiting[-1].payload["version"] == 1
    with db.session() as s:
        approve(s, get_task(s, tid))
    assert eng.run(tid) == TaskStatus.DONE
    body = delivered(home, tid)
    assert "**Documentation gaps** (2)" in body
    # most urgent first
    assert body.index("Docs contradict the code") < body.index("Not in any document")
    assert "`docs/math.md`: says sum Suggestion: fix add()" in body
    assert "`app.py:1` (UC-001): add() exists" in body


# ------------------------------------------------------- request a correction


REQ_CORRECTED = REQ_V1.replace("add(2, 2) returns 4", "add(2, 3) returns 5")
CORRECTION = "Requirements correction: UC-001\n\nThe example must be add(2, 3) = 5."


def correction_task(db: Database, home: FactoryPaths, repo: Path) -> str:
    # gating no sizes in the config doesn't matter: a correction is always approved
    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    return new_task(db, repo, text=CORRECTION, size=TaskSize.CORRECTION)


def test_correction_that_the_code_already_follows_merges_the_docs_only(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    _seed_requirements(gh_repo, gitenv, REQ_V1)
    fakes = Fakes().happy()
    fakes.claude.script["analyst"] = [step(files={REQ_FILE: REQ_CORRECTED}, artifact=ANALYST)]
    tid = correction_task(db, home, gh_repo)
    eng = engine(db, home, fakes)

    assert eng.run(tid) == TaskStatus.AWAITING_APPROVAL
    assert [s for s, _, _ in stages(db, tid)] == ["analyst", "approval"]  # no triage
    analyst_prompt = fakes.claude.calls[0].prompt
    assert "This is a correction from the developer" in analyst_prompt
    with db.session() as s:
        approve(s, get_task(s, tid))
    assert eng.run(tid) == TaskStatus.DONE

    assert stages(db, tid)[2:4] == [
        ("conformance", "claude", "succeeded"),
        ("implement", "-", "skipped"),
    ]
    check = next(c for c in fakes.claude.calls if c.stage == "conformance")
    assert "Conformance check" in check.prompt and "UC-001-AC1: add(2, 3) returns 5" in check.prompt
    assert check.role == "verify"
    assert fakes.codex.calls == [] and fakes.gemini.calls == []  # no code was touched
    assert "add(2, 3) returns 5" in sh("git", "show", f"main:{REQ_FILE}", cwd=gitenv)
    assert "a - b" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert task_of(db, tid).delivery_url


def test_correction_the_code_does_not_follow_changes_the_code(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    _seed_requirements(gh_repo, gitenv, REQ_V1)
    fakes = Fakes().happy()
    fakes.claude.script["analyst"] = [step(files={REQ_FILE: REQ_CORRECTED}, artifact=ANALYST)]
    not_followed = {
        "verdict": "fail",
        "results": [
            {"criterion_id": "UC-001-AC1", "status": "FAIL", "evidence": "app.py subtracts"}
        ],
    }
    fakes.claude.script["verify"] = [step(artifact=not_followed), step(artifact=PASS)]
    tid = correction_task(db, home, gh_repo)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.AWAITING_APPROVAL
    with db.session() as s:
        approve(s, get_task(s, tid))

    assert eng.run(tid) == TaskStatus.DONE

    names = [s for s, _, status in stages(db, tid) if status == "succeeded"]
    assert names[:5] == ["analyst", "approval", "conformance", "implement", "review-1"]
    assert "verify-1" in names
    impl = fakes.codex.calls[0].prompt
    assert "doesn't follow the corrected use cases" in impl
    assert "UC-001-AC1: app.py subtracts" in impl
    assert "a + b" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert "add(2, 3) returns 5" in sh("git", "show", f"main:{REQ_FILE}", cwd=gitenv)


def test_correction_that_changes_nothing_checks_nothing(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    _seed_requirements(gh_repo, gitenv, REQ_V1)
    fakes = Fakes().happy()
    fakes.claude.script["analyst"] = [step(artifact=ANALYST)]  # the use cases were right
    tid = correction_task(db, home, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert stages(db, tid) == [
        ("analyst", "claude", "succeeded"),
        ("approval", "-", "skipped"),
        ("conformance", "-", "skipped"),
        ("deliver-summary", "claude", "succeeded"),
    ]
