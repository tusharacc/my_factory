"""`factory memory eval` (design §21.6, AC-19.8) with fakes: no real model, no real Hindsight."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict
from typer.testing import CliRunner

from factory.backends.base import AgentRequest, AgentResponse, ErrorKind, ExecResult, Executor
from factory.backends.fake import FakeBackend
from factory.backends.registry import BackendRegistry
from factory.chat.memory import registry
from factory.chat.memory.base import MemoryContext, MemoryPlan, MemoryView
from factory.chat.memory.eval import (
    Answer,
    Check,
    ProviderResult,
    Script,
    _config,
    load_script,
    run_eval,
    score,
)
from factory.cli.app import app
from factory.containers.runtime import HostRuntime
from factory.core.config import ConfigError
from factory.core.paths import FactoryPaths


class EchoBackend(FakeBackend):
    """Answers with the memory the prompt carries: a provider is scored on what it recalls."""

    def invoke(self, req: AgentRequest, executor: Executor) -> AgentResponse:
        self.calls.append(req)
        if "## Memory" in req.prompt:
            text = req.prompt.split("## Memory", 1)[1].split("\n## ", 1)[0]
        else:
            text = "I don't know."
        return AgentResponse(text, ErrorKind.NONE, ExecResult(0, text, "", 0.0))


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecallAll:
    """Remembers every question it was told and recalls them all."""

    name = "recall-all"
    title = "Recall all"
    description = "test"
    editable = False
    options_model: type[BaseModel] = Options
    told: ClassVar[list[str]] = []
    settled: ClassVar[int] = 0

    def prepare(self, ctx: MemoryContext, question: str) -> MemoryPlan:
        if not RecallAll.told:
            return MemoryPlan(used="nothing yet")
        return MemoryPlan(
            prompt="## Memory\n\n" + "\n".join(f"- {t}" for t in RecallAll.told),
            used=f"{len(RecallAll.told)} facts",
        )

    def record(self, ctx: MemoryContext, question: str, answer: str) -> None:
        RecallAll.told.append(question)

    def view(self, ctx: MemoryContext) -> MemoryView:
        return MemoryView(kind="items")

    def clear(self, ctx: MemoryContext) -> None:
        RecallAll.told = []

    def write(self, ctx: MemoryContext, name: str, text: str) -> None:
        pass

    def settle(self, ctx: MemoryContext, timeout_s: float) -> str:
        RecallAll.settled += 1
        return "1 fact extraction(s) failed" if RecallAll.settled == 2 else ""


@pytest.fixture
def recall_all(monkeypatch: pytest.MonkeyPatch) -> type[RecallAll]:
    monkeypatch.setitem(registry.PROVIDERS, "recall-all", RecallAll)
    RecallAll.told, RecallAll.settled = ["left over from an earlier run"], 0
    return RecallAll


def _backends() -> BackendRegistry:
    return BackendRegistry({"claude": EchoBackend(name="claude")})


def test_a_provider_that_recalls_scores_and_none_does_not(
    home: FactoryPaths, recall_all: type[RecallAll]
) -> None:
    home.ensure()
    lines: list[str] = []
    results = run_eval(
        home,
        ["none", "recall-all"],
        backend="claude",
        backends=_backends(),
        runtime=HostRuntime(),
        on_line=lines.append,
    )
    none, recall = results
    n = len(load_script().questions)
    assert (none.score, none.used_memory, none.error) == (0, 0, "")
    assert (recall.score, recall.used_memory) == (n, n)
    assert RecallAll.settled == 2  # before telling (start the service) and before asking
    assert recall.note == "1 fact extraction(s) failed" and none.note == ""
    assert "   1 fact extraction(s) failed" in lines
    assert "left over from an earlier run" not in RecallAll.told  # cleared first
    assert lines[0] == "── none" and "   asked 10/10: pass" in lines
    # scratch homes only: the real factory home has no project, chat or database
    assert not home.db_file.exists()
    assert Path(recall.home) == home.home / "eval" / "memory" / "recall-all"
    assert (Path(recall.home) / "led-sign" / "README.md").exists()


def test_a_failing_provider_is_reported_and_the_rest_still_run(
    home: FactoryPaths, recall_all: type[RecallAll], monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.chat.memory.base import MemoryError

    def down(self: RecallAll, ctx: MemoryContext, timeout_s: float) -> None:
        raise MemoryError("Hindsight didn't come up within 3600s")

    monkeypatch.setattr(RecallAll, "settle", down)
    first, second = run_eval(
        home, ["recall-all", "none"], backend="claude", backends=_backends(), on_line=print
    )
    assert first.error == "Hindsight didn't come up within 3600s" and first.answers == []
    assert second.error == "" and len(second.answers) == 10


def test_a_chat_error_while_telling_fails_that_provider(home: FactoryPaths) -> None:
    broken = FakeBackend(name="claude", script={"chat": []})
    broken.script["chat"] = [
        __import__("factory.backends.fake", fromlist=["FakeStep"]).FakeStep(error=ErrorKind.AUTH)
    ]
    (result,) = run_eval(
        home, ["none"], backend="claude", backends=BackendRegistry({"claude": broken})
    )
    assert result.error.startswith("telling fact 1 failed")


def test_unknown_providers_are_refused(home: FactoryPaths) -> None:
    with pytest.raises(ConfigError, match="unknown memory provider"):
        run_eval(home, ["nope"])


@pytest.mark.parametrize(
    ("answer", "passed"),
    [
        ("A **64x32** HUB75 panel on a Raspberry `Pi 4`.", True),
        ("A 64x32 hub75 panel on an RPi 4", True),
        ("A **64\u00d732 HUB75** panel on a Raspberry Pi 4 (4 GB)", True),
        ("A 64x32 panel on a Pi 4", False),
    ],
)
def test_scoring_terms(answer: str, passed: bool) -> None:
    check = Check(ask="?", expect=["64x32", "hub75", "pi 4|rpi 4"])
    assert score(check, answer)[0] is passed


def test_forbidden_terms_fail_an_answer() -> None:
    check = Check(ask="?", expect=["24"], forbid=["30 fps"])
    assert score(check, "24 fps") == (True, [], [])
    assert score(check, "24 or 30 fps") == (False, [], ["30 fps"])


def test_the_built_in_script_has_a_question_per_fact_and_a_correction() -> None:
    script = load_script()
    assert len(script.facts) == len(script.questions) == 10
    assert [q.correction for q in script.questions].count(True) == 1
    assert script.facts[-1].startswith("Correction:")


def test_the_scratch_config_keeps_yours_but_runs_on_the_host() -> None:
    mine = {
        "server": {"port": 4600},
        "roles": {"chat": {"backend": "gemini"}},
        "chat": {
            "timeout_s": 200,
            "memory": {"provider": "hindsight", "options": {"llm": {"model": "gemma3:12b"}}},
        },
    }
    cfg = _config(mine, "hindsight", None)
    assert "server" not in cfg and cfg["runtime"] == {"mode": "host"}
    assert cfg["roles"]["chat"] == {"backend": "gemini"}
    assert cfg["chat"]["timeout_s"] == 200
    assert cfg["chat"]["memory"]["options"] == {"llm": {"model": "gemma3:12b"}}
    folder = _config(mine, "folder", "claude")
    assert folder["chat"]["memory"] == {"provider": "folder", "options": {}}
    assert folder["roles"]["chat"] == {"backend": "claude"}


def test_your_own_script(tmp_path: Path) -> None:
    path = tmp_path / "s.yaml"
    path.write_text("facts: [a]\nquestions:\n  - {ask: 'q?', expect: [a]}\n")
    assert load_script(path) == Script(facts=["a"], questions=[Check(ask="q?", expect=["a"])])


# ------------------------------------------------------------------ CLI


def test_cli_prints_a_table_and_saves_the_report(
    home: FactoryPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(paths: FactoryPaths, names: list[str], **kw: Any) -> list[ProviderResult]:
        seen.update(names=names, backend=kw["backend"])
        good = ProviderResult(provider="folder", tell_s=40, settle_s=0, ask_s=30)
        good.answers = [
            Answer("Which panel?", "64x32 HUB75 on a Pi 4", True, [], [], "memory folder", 3),
            Answer("Frame rate?", "30 fps", False, ["24"], [], "memory folder", 3),
        ]
        good.note = "2 fact extraction(s) failed"
        return [good, ProviderResult(provider="hindsight", error="Hindsight didn't come up")]

    monkeypatch.setattr("factory.cli.memory.run_eval", fake_run)
    runner = CliRunner()
    env = {"FACTORY_HOME": str(home.home), "COLUMNS": "200"}
    r = runner.invoke(app, ["memory", "eval"], input="n\n", env=env)
    assert r.exit_code == 1 and "chat calls per provider" in " ".join(r.output.split())
    r = runner.invoke(
        app,
        ["memory", "eval", "-p", "folder", "-p", "hindsight", "-b", "claude", "--yes"],
        env=env,
    )
    assert r.exit_code == 0, r.output
    assert seen == {"names": ["folder", "hindsight"], "backend": "claude"}
    assert "1/2" in r.output and "Hindsight didn't come up" in r.output
    assert "Frame rate? → missing '24'" in r.output
    assert "folder 2 fact extraction(s) failed" in r.output
    report = next((home.home / "eval" / "memory").glob("report-*.json"))
    data = json.loads(report.read_text())
    assert data[0]["score"] == 1 and data[0]["answers"][1]["missing"] == ["24"]
    assert data[1]["error"] == "Hindsight didn't come up"
    assert not home.db_file.exists()  # the eval never opens your projects' database
