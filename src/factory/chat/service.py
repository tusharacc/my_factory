"""Project chat: read-only questions about a project's code (design §19.2, US-16).

One question at a time per conversation. The answer comes from a CLI agent reading a
read-only snapshot of the default branch (ADR-16), in the project's chat container or on the
host, following ``runtime.mode``. Backends are chosen like a pipeline role (``roles.chat``):
caps are respected and a failing backend falls back to the next one. The reply is stored whole
(ADR-17); ``chat.*`` events report progress.
"""

from __future__ import annotations

import fcntl
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from jinja2 import Environment, StrictUndefined
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from factory.backends.base import AgentRequest, ErrorKind
from factory.backends.registry import BackendRegistry, BackendUnavailable
from factory.chat.memory.base import MemoryContext, MemoryPlan, MemoryProvider
from factory.chat.memory.registry import open_memory
from factory.containers.docker import DockerError
from factory.containers.images import ImageError
from factory.containers.runtime import ChatRuntime, ContainerRuntime, TaskEnv, runtime_for
from factory.core.config import ConfigError, FactoryConfig, Role, load_config
from factory.core.db import Database
from factory.core.models import Chat, ChatIssue, ChatMessage, Invocation, Project
from factory.core.paths import FactoryPaths
from factory.core.tasks import emit, title_from
from factory.git.repo import GitError, default_branch, git, github_slug
from factory.git.snapshot import Snapshot, behind_remote, refresh
from factory.github.backlog import task_for_issue
from factory.learning import memory as project_memory
from factory.metering import candidates, over_cap
from factory.pipeline.engine import _backend_env, _model_name, error_detail
from factory.redact import redact
from factory.requirements.docs import find_docs

DEFAULT_TITLE = "New conversation"
MAX_DOCUMENTS = 30


class ChatError(Exception):
    """A user-facing problem with a chat request."""


class ChatBusy(ChatError):
    """The conversation is already waiting for an answer."""


def new_chat_id(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"c-{now:%Y%m%d}-{secrets.token_hex(3)}"


def chat_dir(paths: FactoryPaths, project_id: str) -> Path:
    return paths.home / "chat" / project_id


# ------------------------------------------------------------------- store


def create_chat(session: Session, project: Project, title: str | None = None) -> Chat:
    chat = Chat(id=new_chat_id(), project_id=project.id, title=(title or DEFAULT_TITLE)[:120])
    session.add(chat)
    session.flush()
    return chat


def get_chat(session: Session, ref: str) -> Chat:
    chat = session.get(Chat, ref)
    if chat is None:
        raise ChatError(f"unknown conversation {ref!r}")
    return chat


def list_chats(session: Session, project_id: str) -> list[Chat]:
    q = select(Chat).where(Chat.project_id == project_id).order_by(Chat.updated_at.desc())
    return list(session.scalars(q))


def rename_chat(session: Session, ref: str, title: str) -> Chat:
    title = title.strip()
    if not title:
        raise ChatError("the title is empty")
    chat = get_chat(session, ref)
    chat.title = title[:120]
    return chat


def delete_chat(session: Session, ref: str) -> None:
    session.delete(get_chat(session, ref))


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt is not None else None


def message_view(m: ChatMessage) -> dict[str, Any]:
    return {
        "id": m.id,
        "chat_id": m.chat_id,
        "role": m.role,
        "text": m.text,
        "backend": m.backend,
        "model": m.model,
        "commit": m.commit,
        "behind": m.behind,
        "memory": m.memory,
        "seconds": m.seconds,
        "created_at": _iso(m.created_at),
        "issues": [issue_view(i) for i in m.issues],
    }


def issue_view(i: ChatIssue) -> dict[str, Any]:
    """An issue filed from an answer; ``task`` once the watcher has picked it up."""
    session = object_session(i)
    task = task_for_issue(session, i.repo, i.number) if session is not None else None
    return {
        "id": i.id,
        "repo": i.repo,
        "number": i.number,
        "url": i.url,
        "title": i.title,
        "task": task,
        "created_at": _iso(i.created_at),
    }


def chat_view(c: Chat, *, with_messages: bool = False) -> dict[str, Any]:
    last = c.messages[-1] if c.messages else None
    out: dict[str, Any] = {
        "id": c.id,
        "project_id": c.project_id,
        "title": c.title,
        "created_at": _iso(c.created_at),
        "updated_at": _iso(c.updated_at),
        "messages_count": len(c.messages),
        # a question without a reply yet: an answer is being written (or the writer crashed)
        "pending": last is not None and last.role == "user",
    }
    if with_messages:
        out["messages"] = [message_view(m) for m in c.messages]
    return out


TRIMMED = "\n\n(trimmed: the rest of this answer is left out)"


def history(
    messages: list[ChatMessage],
    turns: int,
    max_chars: int,
    user_chars: int = 8000,
    answer_max: int = 4000,
) -> list[dict[str, str]]:
    """The earlier conversation to send with a new question, in order (design §21.1).

    The developer's own questions carry the facts they gave (hardware, constraints, decisions)
    and are short, so they go first: all of them, newest first, within ``user_chars``. Answers
    are long and can be worked out again from the code, so they fill what is left of
    ``max_chars``, newest first, only for the last ``turns`` exchanges, each cut to
    ``answer_max``. Anything that doesn't fit is skipped; older messages are still considered.
    """
    convo = [(i, m) for i, m in enumerate(messages) if m.role in ("user", "assistant")]
    picked: dict[int, str] = {}
    used = 0
    for i, m in reversed([(i, m) for i, m in convo if m.role == "user"]):
        if used + len(m.text) > min(user_chars, max_chars):
            continue
        picked[i] = m.text
        used += len(m.text)
    answers = [(i, m) for i, m in convo if m.role == "assistant"][-turns:] if turns else []
    for i, m in reversed(answers):
        text = m.text
        if len(text) > answer_max:
            text = text[: answer_max - len(TRIMMED)].rstrip() + TRIMMED
        if used + len(text) > max_chars:
            continue
        picked[i] = text
        used += len(text)
    return [{"role": messages[i].role, "text": picked[i]} for i in sorted(picked)]


def render_prompt(**context: Any) -> str:
    template = (files("factory.chat") / "prompt.md").read_text(encoding="utf-8")
    env = Environment(undefined=StrictUndefined, keep_trailing_newline=True, autoescape=False)
    return env.from_string(template).render(**context)


def documents(snap: Snapshot, cfg: FactoryConfig) -> list[str]:
    """Requirements documents first, then the repo's other documentation."""
    req = cfg.requirements.path.strip("/")
    out = git("ls-files", "-z", "--", req, cwd=snap.path, strip=False, check=False)
    reqs = sorted(f for f in out.split("\0") if f.endswith((".md", ".yaml")))
    others = find_docs(snap.path, req).files
    return (reqs + [d for d in others if d not in reqs])[:MAX_DOCUMENTS]


# ----------------------------------------------------------------- service


@dataclass
class ChatService:
    db: Database
    paths: FactoryPaths
    backends: BackendRegistry = field(default_factory=BackendRegistry.from_env)
    # None = per project from config; tests pass a host or recording runtime
    runtime: ChatRuntime | None = None
    on_line: Callable[[str], None] | None = None
    idle_stop: bool = True  # stop the chat container after chat.idle_minutes without use
    memory_async: bool = True  # record memory after the answer in a background thread
    memory_timeout_s: float = 10.0  # a provider's prepare() longer than this is skipped
    _timers: dict[str, threading.Timer] = field(default_factory=dict, init=False, repr=False)
    _recording: list[threading.Thread] = field(default_factory=list, init=False, repr=False)

    def ask(self, chat_id: str, text: str) -> dict[str, Any]:
        """Store the question, get the answer (or an error message) and return it."""
        text = text.strip()
        if not text:
            raise ChatError("the question is empty")
        with self._chat_lock(chat_id):
            with self.db.session() as s:
                chat = get_chat(s, chat_id)
                project = s.get(Project, chat.project_id)
                if project is None:
                    raise ChatError(f"the project of {chat_id} no longer exists")
                cfg = self._config(project)
                past = history(
                    chat.messages,
                    cfg.chat.history_turns,
                    cfg.chat.history_max_chars,
                    cfg.chat.history_user_chars,
                    cfg.chat.history_answer_max,
                )
                msg = ChatMessage(role="user", text=text)
                chat.messages.append(msg)
                if chat.title == DEFAULT_TITLE:
                    chat.title = title_from(text, limit=80)
                chat.updated_at = datetime.now(UTC)
                s.flush()
                emit(s, None, "chat.message", **self._event(chat, msg))
                pid, repo, remote = project.id, Path(project.path), project.remote
                branch = project.default_branch or default_branch(repo)
                stack = list(project.stack.get("languages", []))
                name = project.name
            runtime = self.runtime or runtime_for(cfg, self.paths, self.on_line)
            mem, mem_ctx, plan = self._memory(cfg, runtime, pid, name, chat_id, text)
            try:
                snap = refresh(self.paths, pid, repo, branch)
                # the answer reads the local branch; say if GitHub's has moved on (pull to see it)
                behind = behind_remote(snap, remote) if github_slug(remote) and remote else None
                prompt = render_prompt(
                    project=name,
                    branch=branch,
                    commit=snap.short,
                    stack=stack,
                    memory=project_memory.read(self.paths.memory, pid)
                    if cfg.learning.enabled
                    else "",
                    documents=documents(snap, cfg),
                    history=past,
                    chat_memory=plan.prompt,
                    question=text,
                )
                scratch = chat_dir(self.paths, pid) / "scratch"
                out = scratch / chat_id
                out.mkdir(parents=True, exist_ok=True)
                env = TaskEnv(f"chat-{pid}", pid, repo, stack, snap.path, scratch, cfg)
                mounts = {m.host: m.inside for m in plan.mounts}
                executor = runtime.prepare_chat(env, snap.path, scratch, mounts)
            except (GitError, DockerError, ImageError, OSError) as exc:
                return self._reply(chat_id, "error", f"The chat couldn't start: {exc}")
            try:
                reply = self._answer(chat_id, pid, cfg, prompt, snap, executor, out, behind, plan)
                if reply["role"] == "assistant":
                    self._record(mem, mem_ctx, text, reply["text"])
                return reply
            finally:
                if self.idle_stop:
                    self._schedule_stop(runtime, pid, cfg.chat.idle_minutes)

    def fail(self, chat_id: str, text: str) -> None:
        """Record an error reply (used when answering crashed outside the service)."""
        with suppress(ChatError):
            self._reply(chat_id, "error", text)

    def stop(self, project_id: str, cfg: FactoryConfig | None = None) -> None:
        """Stop the project's chat container now (the CLI does this when it's done)."""
        timer = self._timers.pop(project_id, None)
        if timer:
            timer.cancel()
        runtime = self.runtime or runtime_for(cfg or load_config(self.paths), self.paths)
        with suppress(DockerError):
            runtime.stop_chat(project_id)

    def shutdown(self) -> None:
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()

    # ------------------------------------------------------------ memory (§21.2)

    def _memory(
        self,
        cfg: FactoryConfig,
        runtime: ChatRuntime,
        pid: str,
        name: str,
        chat_id: str,
        question: str,
    ) -> tuple[MemoryProvider | None, MemoryContext | None, MemoryPlan]:
        """The provider's plan for this question. Memory never stops an answer: a bad
        config, an error or a slow provider gives a plan with a note and no memory."""
        container = isinstance(runtime, ContainerRuntime)
        try:
            provider, ctx = open_memory(
                self.paths,
                cfg,
                pid,
                name,
                container=container,
                docker=runtime.docker if isinstance(runtime, ContainerRuntime) else None,
                chat_id=chat_id,
            )
        except ConfigError as exc:
            return None, None, MemoryPlan(note=f"memory unavailable: {exc}")
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            plan = pool.submit(provider.prepare, ctx, question).result(self.memory_timeout_s)
        except FutureTimeout:
            return provider, ctx, MemoryPlan(note="memory unavailable: it took too long")
        except Exception as exc:
            return provider, ctx, MemoryPlan(note=f"memory unavailable: {exc}")
        finally:
            pool.shutdown(wait=False)
        return provider, ctx, plan

    def _record(
        self, provider: MemoryProvider | None, ctx: MemoryContext | None, q: str, a: str
    ) -> None:
        if provider is None or ctx is None:
            return

        def run() -> None:
            try:
                provider.record(ctx, q, a)
            except Exception as exc:
                if self.on_line:
                    self.on_line(f"memory: {provider.name} couldn't record: {exc}")

        if self.memory_async:
            thread = threading.Thread(target=run, name=f"memory-{ctx.project_id}", daemon=True)
            self._recording = [t for t in self._recording if t.is_alive()] + [thread]
            thread.start()
        else:
            run()

    def wait_memory(self, timeout_s: float = 600) -> bool:
        """Wait for answers still being recorded (a CLI process must not exit before);
        False if some didn't finish in time."""
        deadline = time.monotonic() + timeout_s
        for thread in self._recording:
            thread.join(max(0.0, deadline - time.monotonic()))
        self._recording = [t for t in self._recording if t.is_alive()]
        return not self._recording

    @property
    def recording(self) -> bool:
        return any(t.is_alive() for t in self._recording)

    # ------------------------------------------------------------ helpers

    def _answer(
        self,
        chat_id: str,
        pid: str,
        cfg: FactoryConfig,
        prompt: str,
        snap: Snapshot,
        executor: Any,
        out: Path,
        behind: int | None = None,
        plan: MemoryPlan | None = None,
    ) -> dict[str, Any]:
        problems: list[str] = []
        with self.db.session() as s:
            usable = []
            for choice in candidates(cfg, Role.CHAT):
                if over_cap(s, cfg, choice.backend):
                    problems.append(f"{choice.backend}: over its daily cap")
                else:
                    usable.append(choice)
        logs = chat_dir(self.paths, pid) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        for n, choice in enumerate(usable, start=1):
            try:
                backend = self.backends.get(choice.backend)
            except BackendUnavailable as exc:
                problems.append(f"{choice.backend}: {exc}")
                continue
            with self.db.session() as s:
                emit(
                    s,
                    None,
                    "chat.writing",
                    chat_id=chat_id,
                    project_id=pid,
                    backend=choice.backend,
                    fallback=choice.fallback,
                )
            model = _model_name(cfg, choice.backend)
            req = AgentRequest(
                role=Role.CHAT.value,
                stage="chat",
                prompt=prompt,
                workspace=executor.agent_path(snap.path),
                out_dir=executor.agent_path(out),
                host_workspace=snap.path,
                host_out_dir=out,
                writes_code=False,
                model=model,
                timeout_s=cfg.chat.timeout_s,
                sandboxed=executor.sandboxed,
                env=_backend_env(cfg, choice.backend, executor.sandboxed),
                writable_dirs=[executor.agent_path(d) for d in (plan.writable if plan else [])],
            )
            resp = backend.invoke(req, executor)
            raw = resp.raw
            log = logs / f"{chat_id}-{datetime.now(UTC):%Y%m%dT%H%M%S}-{n}.log"
            log.write_text(
                redact(
                    f"$ {' '.join(backend.command(req))}\n# exit={raw.exit_code} "
                    f"seconds={raw.seconds:.1f} timed_out={raw.timed_out}\n"
                    f"## prompt\n{prompt}\n## stdout\n{raw.stdout}\n## stderr\n{raw.stderr}\n"
                ),
                encoding="utf-8",
            )
            os.chmod(log, 0o600)
            with self.db.session() as s:
                s.add(
                    Invocation(
                        purpose="chat",
                        backend=choice.backend,
                        model=model,
                        exit_code=raw.exit_code,
                        seconds=raw.seconds,
                        fallback=choice.fallback,
                    )
                )
            answer = resp.final_message.strip()
            if resp.error is ErrorKind.NONE and answer:
                return self._reply(
                    chat_id,
                    "assistant",
                    answer,
                    backend=choice.backend,
                    model=model,
                    commit=snap.commit,
                    behind=behind,
                    memory=(plan.note or plan.used or None) if plan else None,
                    seconds=raw.seconds,
                )
            detail = error_detail(raw.stderr or raw.stdout)[:200] if raw else ""
            kind = resp.error.value if resp.error is not ErrorKind.NONE else "empty answer"
            problems.append(f"{choice.backend}: {kind}{f' ({detail})' if detail else ''}")
        lines = "\n".join(f"- {p}" for p in problems) or "- no backend is configured"
        return self._reply(chat_id, "error", f"No backend could answer:\n{lines}")

    def _reply(self, chat_id: str, role: str, text: str, **fields: Any) -> dict[str, Any]:
        with self.db.session() as s:
            chat = get_chat(s, chat_id)
            msg = ChatMessage(role=role, text=text, **fields)
            chat.messages.append(msg)
            chat.updated_at = datetime.now(UTC)
            s.flush()
            emit(s, None, "chat.message", **self._event(chat, msg))
            return message_view(msg)

    @staticmethod
    def _event(chat: Chat, msg: ChatMessage) -> dict[str, Any]:
        return {
            "chat_id": chat.id,
            "project_id": chat.project_id,
            "message_id": msg.id,
            "role": msg.role,
            "backend": msg.backend,
        }

    def _config(self, project: Project) -> FactoryConfig:
        try:
            return load_config(self.paths, Path(project.path))
        except ConfigError as exc:
            raise ChatError(str(exc)) from exc

    @contextmanager
    def _chat_lock(self, chat_id: str) -> Iterator[None]:
        lock_dir = self.paths.home / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_dir / f"chat-{chat_id}.lock", "w") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ChatBusy("this conversation is still waiting for an answer") from None
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _schedule_stop(self, runtime: ChatRuntime, project_id: str, minutes: int) -> None:
        old = self._timers.pop(project_id, None)
        if old:
            old.cancel()

        def stop() -> None:
            with suppress(DockerError):
                runtime.stop_chat(project_id)

        timer = threading.Timer(minutes * 60, stop)
        timer.daemon = True
        timer.start()
        self._timers[project_id] = timer
