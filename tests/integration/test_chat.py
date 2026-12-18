"""M7 project chat (design §19.2): read-only answers from a snapshot of the default branch."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from factory.backends.base import ErrorKind, HostExecutor
from factory.chat.service import (
    DEFAULT_TITLE,
    ChatBusy,
    ChatError,
    ChatService,
    create_chat,
    delete_chat,
    get_chat,
    list_chats,
    rename_chat,
)
from factory.containers.runtime import HostRuntime, TaskEnv
from factory.core.db import Database
from factory.core.models import Chat, Event, Invocation
from factory.core.paths import FactoryPaths
from factory.core.projects import register, unregister
from factory.git.snapshot import snapshot_dir
from factory.metering import history
from tests.conftest import sh
from tests.integration.test_engine import Fakes, step

ANSWER = "`add` subtracts: see `app.py:2`."


def _chat(db: Database, repo: Path) -> str:
    with db.session() as s:
        project, _ = register(s, repo)
        return create_chat(s, project).id


def _service(db: Database, home: FactoryPaths, fakes: Fakes) -> ChatService:
    return ChatService(
        db=db, paths=home, backends=fakes.registry(), runtime=HostRuntime(), idle_stop=False
    )


def test_answer_is_read_from_a_snapshot_of_the_default_branch(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message=ANSWER)]
    cid = _chat(db, local_repo)
    (local_repo / "app.py").write_text("uncommitted edit\n")  # must not leak into the snapshot

    reply = _service(db, home, fakes).ask(cid, "Why does add() subtract?")

    assert reply["role"] == "assistant"
    assert reply["text"] == ANSWER
    assert reply["backend"] == "claude"
    head = sh("git", "rev-parse", "HEAD", cwd=local_repo)
    assert reply["commit"] == head
    req = fakes.claude.calls[0]
    assert req.role == "chat" and not req.writes_code
    snap = snapshot_dir(home, req.host_workspace.parent.name)  # type: ignore[union-attr]
    assert req.host_workspace == snap
    assert (snap / "app.py").read_text() == "def add(a, b):\n    return a - b\n"
    assert "Why does add() subtract?" in req.prompt
    assert "`path:line`" in req.prompt
    # the user's checkout is untouched
    assert (local_repo / "app.py").read_text() == "uncommitted edit\n"
    with db.session() as s:
        chat = get_chat(s, cid)
        assert [m.role for m in chat.messages] == ["user", "assistant"]
        assert chat.title == "Why does add() subtract?"
        inv = s.scalars(select(Invocation)).one()
        assert (inv.purpose, inv.backend, inv.stage_run_id) == ("chat", "claude", None)
        types = [e.type for e in s.scalars(select(Event).order_by(Event.id))]
        assert types == ["chat.message", "chat.writing", "chat.message"]


def test_answer_flags_when_github_is_ahead_of_the_local_branch(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="one"), step(message="two"), step(message="3")]
    cid = _chat(db, gh_repo)
    svc = _service(db, home, fakes)

    assert svc.ask(cid, "First?")["behind"] == 0  # in step with GitHub

    # a PR merged on GitHub (here: pushed from another clone); the user hasn't pulled
    other = tmp_path / "other"
    sh("git", "clone", "--quiet", "https://github.com/o/r.git", str(other), cwd=tmp_path)
    for n in (1, 2):
        (other / f"mqtt{n}.py").write_text("x\n")
        sh("git", "add", "-A", cwd=other)
        sh("git", "commit", "--quiet", "-m", f"mqtt {n}", cwd=other)
    sh("git", "push", "--quiet", "origin", "main", cwd=other)
    local_head = sh("git", "rev-parse", "HEAD", cwd=gh_repo)

    reply = svc.ask(cid, "Second?")

    assert reply["behind"] == 2
    assert reply["commit"] == local_head  # still answered from the local branch
    assert not (gh_repo / "mqtt1.py").exists()  # the checkout is untouched
    assert sh("git", "rev-parse", "HEAD", cwd=gh_repo) == local_head

    # GitHub unreachable: unknown, not an error
    gitenv.rename(gitenv.with_name("gone.git"))
    reply = svc.ask(cid, "Third?")
    assert reply["role"] == "assistant" and reply["behind"] is None


def test_a_local_project_has_no_github_to_compare(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="one")]
    assert _service(db, home, fakes).ask(_chat(db, local_repo), "Q?")["behind"] is None


def test_snapshot_follows_new_commits_and_drops_stray_files(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [
        step(message="one", files={"stray.txt": "x"}),
        step(message="two"),
    ]
    cid = _chat(db, local_repo)
    svc = _service(db, home, fakes)
    first = svc.ask(cid, "q1")
    (local_repo / "app.py").write_text("def add(a, b):\n    return a + b\n")
    sh("git", "commit", "--quiet", "-am", "fix", cwd=local_repo)
    second = svc.ask(cid, "q2")

    assert first["commit"] != second["commit"]
    snap = fakes.claude.calls[1].host_workspace
    assert snap is not None
    assert "a + b" in (snap / "app.py").read_text()
    assert not (snap / "stray.txt").exists()


def test_earlier_turns_are_part_of_the_next_prompt(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="first answer"), step(message="second answer")]
    cid = _chat(db, local_repo)
    svc = _service(db, home, fakes)
    svc.ask(cid, "first question")
    svc.ask(cid, "and why?")

    prompt = fakes.claude.calls[1].prompt
    assert "first question" in prompt and "first answer" in prompt
    assert prompt.index("first answer") < prompt.index("and why?")


def test_history_is_capped(db: Database, home: FactoryPaths, local_repo: Path) -> None:
    (local_repo / ".factory.yaml").write_text("chat: {history_turns: 1}\n")
    sh("git", "add", "-A", cwd=local_repo)
    sh("git", "commit", "--quiet", "-m", "cfg", cwd=local_repo)
    fakes = Fakes()
    # answers that can't occur by chance (the prompt holds a commit hash, paths…)
    answers = ["answer-number-one", "answer-number-two", "answer-number-three"]
    fakes.claude.script["chat"] = [step(message=a) for a in answers]
    cid = _chat(db, local_repo)
    svc = _service(db, home, fakes)
    for q in ("q-one", "q-two", "q-three"):
        svc.ask(cid, q)

    prompt = fakes.claude.calls[2].prompt
    assert "q-two" in prompt and answers[1] in prompt
    # questions are kept, older answers not
    assert "q-one" in prompt and answers[0] not in prompt


def test_failing_backend_falls_back(db: Database, home: FactoryPaths, local_repo: Path) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(error=ErrorKind.AUTH, stderr="not logged in")]
    fakes.codex.script["chat"] = [step(message="from codex")]
    cid = _chat(db, local_repo)

    reply = _service(db, home, fakes).ask(cid, "q")

    assert (reply["role"], reply["backend"], reply["text"]) == ("assistant", "codex", "from codex")
    with db.session() as s:
        invs = s.scalars(select(Invocation).order_by(Invocation.id)).all()
        assert [(i.backend, i.fallback) for i in invs] == [("claude", False), ("codex", True)]


def test_capped_backend_is_skipped(db: Database, home: FactoryPaths, local_repo: Path) -> None:
    home.config_file.write_text("backends: {claude: {daily_cap: 0}}\n")
    fakes = Fakes()
    fakes.codex.script["chat"] = [step(message="codex here")]
    cid = _chat(db, local_repo)

    reply = _service(db, home, fakes).ask(cid, "q")

    assert reply["backend"] == "codex"
    assert fakes.claude.calls == []


def test_every_backend_failing_stores_an_error(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(error=ErrorKind.RATE_LIMIT, stderr="usage limit")]
    fakes.codex.script["chat"] = [step(message="   ")]  # an empty answer is no answer
    cid = _chat(db, local_repo)

    reply = _service(db, home, fakes).ask(cid, "q")

    assert reply["role"] == "error"
    assert "claude: rate_limit (usage limit)" in reply["text"]
    assert "codex: empty answer" in reply["text"]


def test_snapshot_problem_is_reported_as_a_message(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    fakes = Fakes()
    with db.session() as s:
        project, _ = register(s, local_repo)
        project.default_branch = "nope"
        cid = create_chat(s, project).id

    reply = _service(db, home, fakes).ask(cid, "q")

    assert reply["role"] == "error"
    assert "branch 'nope' not found" in reply["text"]
    assert fakes.claude.calls == []


def test_memory_and_documents_reach_the_prompt(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    (local_repo / "docs" / "requirements").mkdir(parents=True)
    (local_repo / "docs" / "requirements" / "use-cases.md").write_text("# UCs\n")
    sh("git", "add", "-A", cwd=local_repo)
    sh("git", "commit", "--quiet", "-m", "docs", cwd=local_repo)
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="ok")]
    cid = _chat(db, local_repo)
    with db.session() as s:
        pid = get_chat(s, cid).project_id
    home.memory.mkdir(parents=True, exist_ok=True)
    (home.memory / f"{pid}.md").write_text("Tests run with pytest.\n")

    _service(db, home, fakes).ask(cid, "q")

    prompt = fakes.claude.calls[0].prompt
    assert "Tests run with pytest." in prompt
    assert "`docs/requirements/use-cases.md`" in prompt
    assert "`README.md`" in prompt


def test_one_question_at_a_time(db: Database, home: FactoryPaths, local_repo: Path) -> None:
    fakes = Fakes()
    cid = _chat(db, local_repo)
    svc = _service(db, home, fakes)
    with svc._chat_lock(cid), pytest.raises(ChatBusy):
        svc.ask(cid, "q")
    with pytest.raises(ChatError, match="empty"):
        svc.ask(cid, "  ")


class RecordingRuntime(HostRuntime):
    def __init__(self) -> None:
        self.prepared: list[tuple[str, Path, Path]] = []
        self.stopped: list[str] = []

    def prepare_chat(
        self, env: TaskEnv, snapshot: Path, scratch: Path, extra: dict[Path, Path] | None = None
    ) -> HostExecutor:
        self.prepared.append((env.project_id, snapshot, scratch))
        return HostExecutor()

    def stop_chat(self, project_id: str) -> None:
        self.stopped.append(project_id)


def test_runtime_gets_the_snapshot_and_is_stopped(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    fakes = Fakes()
    rt = RecordingRuntime()
    cid = _chat(db, local_repo)
    svc = ChatService(db=db, paths=home, backends=fakes.registry(), runtime=rt, idle_stop=True)
    svc.ask(cid, "q")
    pid, snap, scratch = rt.prepared[0]
    assert snap == snapshot_dir(home, pid)
    assert scratch == home.home / "chat" / pid / "scratch"
    assert pid in svc._timers
    svc.stop(pid)
    assert rt.stopped == [pid] and pid not in svc._timers
    svc.shutdown()


def test_conversations_are_listed_renamed_and_deleted(db: Database, local_repo: Path) -> None:
    cid = _chat(db, local_repo)
    with db.session() as s:
        chat = get_chat(s, cid)
        assert chat.title == DEFAULT_TITLE
        rename_chat(s, cid, "  About add  ")
        assert [c.title for c in list_chats(s, chat.project_id)] == ["About add"]
        with pytest.raises(ChatError):
            rename_chat(s, cid, " ")
        delete_chat(s, cid)
    with db.session() as s, pytest.raises(ChatError):
        get_chat(s, cid)


def test_removing_a_project_removes_its_chats(db: Database, local_repo: Path) -> None:
    _chat(db, local_repo)
    with db.session() as s:
        unregister(s, str(local_repo))
    with db.session() as s:
        assert s.scalars(select(Chat)).all() == []


def test_chat_calls_show_in_stats(db: Database, home: FactoryPaths, local_repo: Path) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="ok")]
    cid = _chat(db, local_repo)
    _service(db, home, fakes).ask(cid, "q")
    with db.session() as s:
        stats = history(s, days=7)
    assert stats["backends"][0]["name"] == "claude"
    assert [st for st in stats["stages"] if st["stage"] == "chat"] == [
        {"stage": "chat", "runs": 1, "succeeded": 1, "failed": 0, "avg_seconds": 0.0}
    ]
