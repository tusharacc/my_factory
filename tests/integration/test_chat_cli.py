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


def test_memory_show_and_clear(
    home: FactoryPaths, local_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design §21.5: `factory memory show|clear`."""
    home.home.mkdir(parents=True, exist_ok=True)
    home.config_file.write_text("runtime: {mode: host}\n")
    monkeypatch.chdir(local_repo)
    r = runner.invoke(app, ["memory", "show"])
    assert r.exit_code == 0, r.output
    assert "No memory (none)" in r.output and "provider" in r.output

    (local_repo / ".factory.yaml").write_text("chat: {memory: {provider: folder}}\n")
    r = runner.invoke(app, ["memory", "show"])
    assert r.exit_code == 0 and "nothing remembered yet" in r.output
    pid = next((home.home / "chat").iterdir(), None) if (home.home / "chat").exists() else None
    assert pid is None  # showing never creates the folder

    from factory.chat.memory.registry import open_memory
    from factory.core.config import load_config
    from factory.core.db import Database

    with Database(home.db_file).session() as s:
        from factory.core.projects import find_by_path

        project = find_by_path(s, local_repo)
        assert project is not None
        project_id, name = project.id, project.name
    provider, ctx = open_memory(
        home, load_config(home, local_repo), project_id, name, container=False
    )
    provider.write(ctx, "hardware.md", "64x32 panel\n")

    r = runner.invoke(app, ["memory", "show"])
    assert "hardware.md" in r.output
    r = runner.invoke(app, ["memory", "show", "--file", "hardware.md"])
    assert r.output.strip() == "64x32 panel"
    r = runner.invoke(app, ["memory", "clear"], input="n\n")
    assert r.exit_code == 1 and provider.view(ctx).files
    r = runner.invoke(app, ["memory", "clear", "--yes"])
    assert r.exit_code == 0 and "Cleared" in r.output
    assert provider.view(ctx).files == []


def test_memory_cli_errors(home: FactoryPaths, local_repo: Path) -> None:
    home.home.mkdir(parents=True, exist_ok=True)
    home.config_file.write_text("runtime: {mode: host}\n")
    r = runner.invoke(app, ["memory", "show", "no-such-project"])
    assert r.exit_code == 1 and "no-such-project" in r.output
    (local_repo / ".factory.yaml").write_text("chat: {memory: {provider: folder}}\n")
    r = runner.invoke(app, ["memory", "show", str(local_repo), "--file", "missing.md"])
    assert r.exit_code == 1 and "no remembered file 'missing.md'" in r.output
    (local_repo / ".factory.yaml").write_text("chat: {memory: {provider: nope}}\n")
    r = runner.invoke(app, ["memory", "clear", str(local_repo), "--yes"])
    assert r.exit_code == 1 and "chat.memory.provider" in r.output


def test_chat_shows_what_memory_did(
    scripted: None, local_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (local_repo / ".factory.yaml").write_text("chat: {memory: {provider: folder}}\n")
    monkeypatch.chdir(local_repo)
    r = runner.invoke(app, ["chat", "What does add do?"])
    assert r.exit_code == 0, r.output
    assert "— memory folder: 1 file" in r.output
