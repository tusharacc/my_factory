"""``factory chat``: ask questions about a project (design §19.2, US-16)."""

from __future__ import annotations

from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table

from factory.chat.service import (
    ChatError,
    ChatService,
    create_chat,
    get_chat,
    list_chats,
)
from factory.cli.work import HomeOpt, _db, _fail, _resolve_project
from factory.core.config import ConfigError, load_config
from factory.core.projects import ProjectError

console = Console()

HELP = "Commands: /new starts a new conversation, /exit (or Ctrl-D) leaves."


def _show(reply: dict[str, Any]) -> None:
    if reply["role"] == "assistant":
        console.print(Markdown(reply["text"]))
        console.print(
            f"[dim]— {reply['backend']} · {reply['seconds'] or 0:.0f}s · "
            f"{(reply['commit'] or '')[:12]}[/dim]"
        )
        if reply.get("memory"):
            console.print(f"[dim]— {escape(reply['memory'])}[/dim]")
    else:
        console.print(f"[red]{reply['text']}[/red]")


def register_chat(app: typer.Typer) -> None:
    @app.command("chat")
    def chat_cmd(
        question: Annotated[
            str | None, typer.Argument(help="Ask one question; leave out to start a session.")
        ] = None,
        project: Annotated[
            str | None,
            typer.Option("--project", "-p", help="Project id, name or path (default: here)."),
        ] = None,
        chat_id: Annotated[
            str | None, typer.Option("--chat", help="Continue this conversation.")
        ] = None,
        new: Annotated[bool, typer.Option("--new", help="Start a new conversation.")] = False,
        list_: Annotated[
            bool, typer.Option("--list", help="List the project's conversations.")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Ask read-only questions about a project's code (its default branch).

        Without --chat or --new, a question continues the newest conversation.
        """
        paths, db = _db(home)
        try:
            with db.session() as s:
                if chat_id:
                    chat = get_chat(s, chat_id)
                    proj_id = chat.project_id
                else:
                    proj = _resolve_project(s, project)
                    proj_id = proj.id
                    chats = list_chats(s, proj.id)
                    if list_:
                        _table(chats)
                        return
                    chat = chats[0] if chats and not new else create_chat(s, proj)
                cid = chat.id
        except (ChatError, ProjectError) as exc:
            raise _fail(str(exc)) from exc
        try:
            cfg = load_config(paths)
        except ConfigError as exc:
            raise _fail(str(exc)) from exc
        service = ChatService(db=db, paths=paths, idle_stop=False)
        try:
            if question:
                _ask(service, cid, question)
                return
            console.print(f"[bold]Chat about {proj_id}[/bold] [dim]({cid}) {HELP}[/dim]")
            while True:
                try:
                    text = console.input("[bold cyan]you> [/bold cyan]").strip()
                except (EOFError, KeyboardInterrupt):
                    console.print()
                    break
                if text in ("/exit", "/quit"):
                    break
                if text == "/new":
                    with db.session() as s:
                        cid = create_chat(s, _resolve_project(s, proj_id)).id
                    console.print(f"[dim]new conversation {cid}[/dim]")
                    continue
                if text:
                    _ask(service, cid, text)
        finally:
            if service.recording:
                console.print("[dim]saving to memory…[/dim]")
                if not service.wait_memory():
                    console.print("[yellow]memory: not saved in time[/yellow]")
            service.stop(proj_id, cfg)


def _ask(service: ChatService, cid: str, text: str) -> None:
    try:
        with console.status("reading the code…"):
            reply = service.ask(cid, text)
    except ChatError as exc:
        raise _fail(str(exc)) from exc
    _show(reply)


def _table(chats: list[Any]) -> None:
    if not chats:
        console.print('No conversations yet. Ask one with: factory chat "your question"')
        return
    table = Table("id", "title", "messages", "updated")
    for c in chats:
        table.add_row(c.id, c.title, str(len(c.messages)), f"{c.updated_at:%Y-%m-%d %H:%M}")
    console.print(table)
