"""Read and save a project's living requirements for the dashboard (design §10.4-10.5).

Reading never touches the user's checkout: a git ref is read with ``git show``, a task's
requirements come from its workspace. Saving a diagram goes to the task branch (during a task) or
to a ``factory/req-layout-<project>`` branch delivered like any other factory change.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory.git.delivery import DeliveryResult, deliver
from factory.git.repo import GitError, Workspace, create_workspace, git, github_slug
from factory.requirements.diff import diff
from factory.requirements.generate import YAML_NAME
from factory.requirements.schema import Requirements, RequirementsError, parse

DIAGRAM_RE = re.compile(r"^(use-case|seq-UC-\d{3,})\.excalidraw$")


class ReqError(Exception):
    pass


@dataclass
class Source:
    """Where requirements are read from: a task workspace or a git ref of the project repo."""

    repo: Path
    rel: str  # e.g. docs/requirements
    workspace: Path | None = None
    ref: str | None = None

    def read(self, name: str) -> str | None:
        if self.workspace is not None:
            f = self.workspace / self.rel / name
            return f.read_text(encoding="utf-8") if f.is_file() else None
        try:
            return git("show", f"{self.ref}:{self.rel}/{name}", cwd=self.repo, strip=False)
        except GitError:
            return None

    def list_dir(self, sub: str) -> list[str]:
        if self.workspace is not None:
            d = self.workspace / self.rel / sub
            return sorted(p.name for p in d.iterdir() if p.is_file()) if d.is_dir() else []
        try:
            out = git("ls-tree", "--name-only", f"{self.ref}:{self.rel}/{sub}", cwd=self.repo)
        except GitError:
            return []
        return sorted(out.split())

    def requirements(self) -> Requirements | None:
        raw = self.read(YAML_NAME)
        if raw is None:
            return None
        try:
            return parse(raw)
        except RequirementsError as exc:
            raise ReqError(str(exc)) from exc


def snapshot(src: Source) -> dict[str, Any]:
    req = src.requirements()
    return {
        "exists": req is not None,
        "path": src.rel,
        "source": "task" if src.workspace is not None else "ref",
        "ref": src.ref,
        "version": req.version if req else 0,
        "requirements": req.model_dump(mode="json", by_alias=True) if req else None,
        "diagrams": [d for d in src.list_dir("diagrams") if DIAGRAM_RE.match(d)],
        "changelog": src.read("CHANGELOG.md") or "",
    }


def diagram(src: Source, name: str) -> dict[str, Any]:
    if not DIAGRAM_RE.match(name):
        raise ReqError(f"not a requirements diagram: {name}")
    raw = src.read(f"diagrams/{name}")
    if raw is None:
        raise ReqError(f"{name} not found")
    try:
        data: dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReqError(f"{name} is not valid JSON") from exc
    return data


def versions(repo: Path, ref: str, rel: str) -> list[dict[str, Any]]:
    """Commits that changed use-cases.yaml on ``ref``, newest first, with their version."""
    try:
        out = git("log", "--format=%H%x1f%cI%x1f%s", ref, "--", f"{rel}/{YAML_NAME}", cwd=repo)
    except GitError:
        return []
    result = []
    for line in out.splitlines():
        sha, date, subject = line.split("\x1f", 2)
        raw = Source(repo, rel, ref=sha).read(YAML_NAME)
        version = 0
        if raw:
            m = re.search(r"^version:\s*(\d+)", raw, re.M)
            version = int(m.group(1)) if m else 0
        result.append({"sha": sha, "date": date, "subject": subject, "version": version})
    return result


def compare(old: Source, new: Source) -> dict[str, Any]:
    a, b = old.requirements(), new.requirements()
    if b is None:
        raise ReqError("no requirements at the newer revision")
    d = diff(a, b)
    return {
        "added": d.added,
        "changed": d.changed,
        "retired": d.retired,
        "actors_added": d.actors_added,
        "summary": d.summary(),
    }


def validate_scene(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("type") != "excalidraw":
        raise ReqError("expected an Excalidraw scene ({type: 'excalidraw', elements: [...]})")
    elements = data.get("elements")
    if not isinstance(elements, list) or not all(
        isinstance(e, dict) and "id" in e for e in elements
    ):
        raise ReqError("elements must be a list of objects with ids")
    return {
        "type": "excalidraw",
        "version": data.get("version", 2),
        "source": "my_factory",
        "elements": [e for e in elements if not e.get("isDeleted")],
        "appState": {"viewBackgroundColor": "#ffffff", "gridSize": None},
        "files": data.get("files") or {},
    }


def save_in_workspace(
    ws: Workspace, rel: str, name: str, scene: dict[str, Any], task_id: str | None
) -> str | None:
    """Write the diagram into a workspace and commit it. Returns the commit or None."""
    if not DIAGRAM_RE.match(name):
        raise ReqError(f"not a requirements diagram: {name}")
    target = ws.path / rel / "diagrams" / name
    if not target.exists():
        raise ReqError(f"{name} does not exist in this revision")
    content = json.dumps(scene, indent=2, ensure_ascii=False) + "\n"
    if target.read_text(encoding="utf-8") == content:
        return None
    target.write_text(content, encoding="utf-8")
    trailer = f"\n\nFactory-Task: {task_id}" if task_id else ""
    return ws.commit_all(f"docs(requirements): adjust {name} layout{trailer}")


def save_outside_task(
    *,
    repo: Path,
    workspace_dir: Path,
    project_id: str,
    default_branch: str,
    remote: str | None,
    branch_prefix: str,
    rel: str,
    name: str,
    scene: dict[str, Any],
) -> DeliveryResult | None:
    """Layout edits made while browsing the default branch: committed on a req-layout branch
    and merged into the default branch right away, like a task (§22; no install)."""
    branch = f"{branch_prefix}req-layout-{project_id}"
    ws_path = workspace_dir / f"req-layout-{project_id}"
    if (ws_path / ".git").exists():
        ws = Workspace(ws_path)
    else:
        ws, _ = create_workspace(
            repo, ws_path, branch, default_branch, remote if github_slug(remote) else None
        )
    try:
        try:
            saved = save_in_workspace(ws, rel, name, scene, None)
        except ReqError as exc:
            raise ReqError(
                f"{exc} on the branch the factory starts from ({default_branch} on "
                "GitHub when the repo has a remote): push your requirements first"
            ) from exc
        if saved is None:
            return None
        return deliver(
            ws,
            branch=branch,
            default_branch=default_branch,
            branch_prefix=branch_prefix,
            project_path=repo,
            github_repo=github_slug(remote),
            message="docs(requirements): adjust diagram layout\n\n"
            "Layout changes made in the factory dashboard's requirements editor.\n",
        )
    finally:
        # the next edit starts again from the (now updated) default branch
        shutil.rmtree(ws_path, ignore_errors=True)
