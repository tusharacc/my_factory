"""Chat answers to GitHub issues (DESIGN §20): an open item from an answer becomes a backlog
issue, with the conversation's context, so the work and its history start on GitHub."""

from __future__ import annotations

from sqlalchemy.orm import Session

from factory.chat.service import ChatError, get_chat
from factory.core.models import ChatIssue, ChatMessage, Project
from factory.github.backlog import BacklogError, file_issue
from factory.github.client import IssueClient

QUESTION_MAX = 1500


def _quote(text: str) -> str:
    text = text.strip()
    if len(text) > QUESTION_MAX:
        text = text[: QUESTION_MAX - 1].rsplit(" ", 1)[0] + "…"
    return "\n".join(f"> {line}" if line.strip() else ">" for line in text.splitlines())


def issue_body(project: Project, question: str | None, answer: ChatMessage, text: str) -> str:
    """The issue's description, then where it came from: the question asked and the commit
    the answer was read at (the agents working on the issue see this too)."""
    where = f"`{project.default_branch}`" if project.default_branch else "the default branch"
    if answer.commit:
        where += f" at `{answer.commit[:12]}`"
    parts = [text.strip(), "---", f"<sub>Filed from a my_factory chat about {where}.</sub>"]
    if question:
        parts.append(
            "<details><summary>The question in the chat</summary>\n\n"
            + _quote(question)
            + "\n\n</details>"
        )
    return "\n\n".join(p for p in parts if p)


def file_from_chat(
    client: IssueClient,
    s: Session,
    chat_ref: str,
    message_id: int,
    title: str,
    text: str,
    *,
    label: str,
) -> ChatIssue:
    """A backlog issue (no watch label) from an answer; recorded on the answer."""
    chat = get_chat(s, chat_ref)
    answer = next((m for m in chat.messages if m.id == message_id), None)
    if answer is None or answer.role != "assistant":
        raise ChatError(f"message {message_id} isn't an answer in {chat.id}")
    project = s.get(Project, chat.project_id)
    assert project is not None  # a chat's project can't be removed while it has chats
    earlier = [m for m in chat.messages if m.id < answer.id and m.role == "user"]
    question = earlier[-1].text if earlier else None
    try:
        filed = file_issue(
            client,
            s,
            project,
            title,
            issue_body(project, question, answer, text),
            label=label,
            start=False,
        )
    except BacklogError as exc:
        raise ChatError(str(exc)) from exc
    issue = ChatIssue(
        message_id=answer.id, repo=filed.repo, number=filed.number, url=filed.url, title=filed.title
    )
    answer.issues.append(issue)
    s.flush()
    return issue
