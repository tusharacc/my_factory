"""`factory chat` (design §19.2) with the scripted fake backend, in host mode."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.backends.registry import ENV_FAKE
from factory.cli.app import app
from factory.core.paths import FactoryPaths

runner = CliRunner()


@pytest.fixture
def scripted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: FactoryPaths) -> None:
    script = tmp_path / "script.yaml"
    script.write_text(
        "chat:\n  - message: 'It **subtracts**: `app.py:2`.'\n  - message: 'Second answer.'\n"
    )
    monkeypatch.setenv(ENV_FAKE, str(script))
    home.home.mkdir(parents=True, exist_ok=True)
    home.config_file.write_text("runtime: {mode: host}\n")


def test_one_question_then_list_and_continue(
    scripted: None, local_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(local_repo)
    r = runner.invoke(app, ["chat", "What does add do?"])
    assert r.exit_code == 0, r.output
    assert "subtracts" in r.output and "app.py:2" in r.output

    listed = runner.invoke(app, ["chat", "--list"])
    assert "What does add do?" in listed.output
    chat_id = next(w for w in listed.output.split() if w.startswith("c-"))

    r = runner.invoke(app, ["chat", "--chat", chat_id, "And then?"])
    assert r.exit_code == 0 and "Second answer." in r.output
    listed = runner.invoke(app, ["chat", "--list"])
    assert listed.output.count("c-") == 1 and " 4 " in listed.output


def test_session_with_new_conversation(
    scripted: None, local_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = runner.invoke(app, ["chat", "--project", str(local_repo)], input="q1\n/new\nq2\n/exit\n")
    assert r.exit_code == 0, r.output
    assert "subtracts" in r.output and "Second answer." in r.output
    assert "new conversation c-" in r.output
    listed = runner.invoke(app, ["chat", "--project", str(local_repo), "--list"])
    assert listed.output.count("c-") == 2


def test_unknown_conversation_fails(scripted: None) -> None:
    r = runner.invoke(app, ["chat", "--chat", "c-nope", "q"])
    assert r.exit_code == 1 and "unknown conversation" in r.output


def test_no_conversations_yet(scripted: None, local_repo: Path) -> None:
    r = runner.invoke(app, ["chat", "--project", str(local_repo), "--list"])
    assert "No conversations yet" in r.output
