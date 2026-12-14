"""Chat over the API (design §19.2): conversations, background answers, events."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from factory.backends.base import AgentRequest, AgentResponse, Executor
from factory.backends.fake import FakeBackend
from factory.chat.service import ChatService
from factory.containers.runtime import HostRuntime
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.server.app import create_app
from tests.conftest import FakeGitHub
from tests.integration.test_engine import Fakes, step
from tests.integration.test_server import Harness


class ChatHarness(Harness):
    def __init__(self, home: FactoryPaths, db: Database, gh: FakeGitHub) -> None:
        super().__init__(home, db, gh)
        self.chat_fakes = Fakes()
        self.chats = ChatService(
            db=db,
            paths=home,
            backends=self.chat_fakes.registry(),
            runtime=HostRuntime(),
            idle_stop=False,
        )
        self.app = create_app(
            home, db=db, runner=self.runner, github=gh, poll_s=0.01, chats=self.chats
        )
        self.client = TestClient(self.app, headers={"X-Factory-Token": self.token})

    def settle(self, chat_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            chat = self.get(f"/api/chats/{chat_id}")
            if not chat["pending"]:
                return chat  # type: ignore[no-any-return]
            time.sleep(0.02)
        raise AssertionError("no answer")


@pytest.fixture
def ch(home: FactoryPaths, db: Database, fake_github: FakeGitHub) -> Iterator[ChatHarness]:
    harness = ChatHarness(home, db, fake_github)
    yield harness
    harness.runner.shutdown()
    harness.app.state.chat_pool.shutdown(wait=True)


def test_ask_answers_in_the_background(ch: ChatHarness, local_repo: Path) -> None:
    ch.chat_fakes.claude.script["chat"] = [step(message="It subtracts (`app.py:2`).")]
    p = ch.post("/api/projects", {"path": str(local_repo)}, code=201)
    c = ch.post(f"/api/projects/{p['id']}/chats", {}, code=201)
    assert c["title"] == "New conversation" and c["messages"] == []

    assert ch.post(f"/api/chats/{c['id']}/messages", {"text": "What does add do?"}, code=202)
    chat = ch.settle(c["id"])

    assert [(m["role"], m["text"]) for m in chat["messages"]] == [
        ("user", "What does add do?"),
        ("assistant", "It subtracts (`app.py:2`)."),
    ]
    assert chat["title"] == "What does add do?"
    listed = ch.get(f"/api/projects/{p['id']}/chats")
    assert [x["id"] for x in listed] == [c["id"]] and listed[0]["messages_count"] == 2

    with ch.client.stream("GET", "/api/events", params={"after": 0, "once": True}) as r:
        body = "".join(r.iter_text())
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    chat_events = [e for e in events if e["type"].startswith("chat.")]
    assert [e["type"] for e in chat_events] == ["chat.message", "chat.writing", "chat.message"]
    assert chat_events[1]["payload"]["backend"] == "claude"
    assert all(e["payload"]["chat_id"] == c["id"] for e in chat_events)


class SlowBackend(FakeBackend):
    def __init__(self, gate: threading.Event) -> None:
        super().__init__({"chat": [step(message="done")]}, name="claude")
        self.gate = gate

    def invoke(self, req: AgentRequest, executor: Executor) -> AgentResponse:
        self.gate.wait(10)
        return super().invoke(req, executor)


def test_one_question_at_a_time_and_no_delete_while_answering(
    ch: ChatHarness, local_repo: Path
) -> None:
    gate = threading.Event()
    ch.chat_fakes.claude = SlowBackend(gate)
    ch.chats.backends = ch.chat_fakes.registry()
    p = ch.post("/api/projects", {"path": str(local_repo)}, code=201)
    c = ch.post(f"/api/projects/{p['id']}/chats", {"title": "Mine"}, code=201)
    assert c["title"] == "Mine"
    ch.post(f"/api/chats/{c['id']}/messages", {"text": "q1"}, code=202)
    assert ch.get(f"/api/chats/{c['id']}")["pending"] is True
    ch.post(f"/api/chats/{c['id']}/messages", {"text": "q2"}, code=409)
    assert ch.client.delete(f"/api/chats/{c['id']}").status_code == 409
    gate.set()
    assert ch.settle(c["id"])["messages"][-1]["text"] == "done"


def test_rename_delete_and_errors(ch: ChatHarness, local_repo: Path) -> None:
    p = ch.post("/api/projects", {"path": str(local_repo)}, code=201)
    c = ch.post(f"/api/projects/{p['id']}/chats", None, code=201)
    r = ch.client.patch(f"/api/chats/{c['id']}", json={"title": "Renamed"})
    assert r.status_code == 200 and r.json()["title"] == "Renamed"
    assert ch.client.patch(f"/api/chats/{c['id']}", json={"title": " "}).status_code == 422
    ch.post(f"/api/chats/{c['id']}/messages", {"text": "  "}, code=422)
    assert ch.client.get("/api/chats/c-nope").status_code == 404
    assert ch.client.get("/api/projects/nope/chats").status_code == 404
    assert ch.client.delete(f"/api/chats/{c['id']}").json() == {"deleted": c["id"]}
    assert ch.get(f"/api/projects/{p['id']}/chats") == []


def test_a_crash_becomes_an_error_reply(ch: ChatHarness, local_repo: Path) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("kaboom")

    p = ch.post("/api/projects", {"path": str(local_repo)}, code=201)
    c = ch.post(f"/api/projects/{p['id']}/chats", {}, code=201)
    original = ch.chats._answer
    ch.chats._answer = boom  # type: ignore[method-assign]
    try:
        ch.post(f"/api/chats/{c['id']}/messages", {"text": "q"}, code=202)
        chat = ch.settle(c["id"])
    finally:
        ch.chats._answer = original  # type: ignore[method-assign]
    assert chat["messages"][-1]["role"] == "error"
    assert "kaboom" in chat["messages"][-1]["text"]
