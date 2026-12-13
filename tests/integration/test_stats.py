"""M6 stats: usage history (API, CLI) and the cap fallback seen in it."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from typer.testing import CliRunner

from factory.cli.app import app
from factory.core.db import Database
from factory.core.models import utcnow
from factory.core.paths import FactoryPaths
from factory.metering import history, stage_family
from tests.conftest import FakeGitHub
from tests.integration.test_engine import APPROVE, HIGH, Fakes, engine, new_task, step
from tests.integration.test_server import Harness


def test_stage_family() -> None:
    assert stage_family("review-2") == "review"
    assert stage_family("verify-fix-1") == "verify-fix"
    assert stage_family("deliver-summary") == "deliver-summary"


def test_history_counts_calls_fallbacks_and_stages(
    db: Database, home: FactoryPaths, gh_repo: Path, fake_github: FakeGitHub
) -> None:
    # gemini is capped: triage and review fall back to claude (design §7.5)
    home.config_file.write_text("backends: {gemini: {daily_cap: 0}}\n")
    fakes = Fakes().happy()
    fakes.claude.script["triage"] = fakes.gemini.script["triage"]
    fakes.claude.script["review"] = [step(artifact=HIGH), step(artifact=APPROVE)]
    fakes.codex.script["implement"] = [step(artifact={"summary": "x"})]
    engine(db, home, fakes, fake_github).run(new_task(db, gh_repo))

    with db.session() as s:
        data = history(s, 7)
    by_name = {b["name"]: b for b in data["backends"]}
    assert "gemini" not in by_name
    assert by_name["claude"]["fallback"] == 3  # triage, review-1, review-2
    assert by_name["claude"]["calls"] == 5 and by_name["codex"]["calls"] == 2
    assert by_name["claude"]["failed"] == 0 and by_name["claude"]["avg_seconds"] >= 0
    assert len(data["days"]) == 7 and data["days"][-1]["calls"] == {"claude": 5, "codex": 2}
    assert all(d["calls"] == {} for d in data["days"][:-1])
    stages = {st["stage"]: st for st in data["stages"]}
    assert stages["review"]["runs"] == 2 and stages["fix"]["succeeded"] == 1
    assert data["tasks"] == {"by_status": {"done": 1}, "by_size": {"bug": 1}, "total": 1}

    with db.session() as s:
        later = history(s, 3, today=utcnow().date() + timedelta(days=10))
    assert later["backends"] == [] and later["stages"] == [] and later["tasks"]["total"] == 0

    out = CliRunner().invoke(app, ["stats", "--days", "7"])
    assert out.exit_code == 0, out.output
    assert "claude" in out.output and "0/0" in out.output  # gemini today / cap
    assert "review" in out.output and "Tasks: 1 (done 1)" in out.output


def test_stats_cli_without_any_tasks(home: FactoryPaths) -> None:
    out = CliRunner().invoke(app, ["stats"])
    assert out.exit_code == 0, out.output
    assert "Tasks: 0" in out.output and "Stage" not in out.output


def test_history_api(
    home: FactoryPaths, db: Database, fake_github: FakeGitHub, gh_repo: Path
) -> None:
    h = Harness(home, db, fake_github)
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    h.post("/api/tasks", {"project": p["id"], "text": "Fix add()"}, code=201)
    h.wait()
    data = h.get("/api/stats/history", params={"days": 14})
    assert len(data["days"]) == 14 and data["tasks"]["total"] == 1
    assert {b["name"] for b in data["backends"]} == {"claude", "codex", "gemini"}
    assert h.client.get("/api/stats/history", params={"days": 0}).status_code == 422
