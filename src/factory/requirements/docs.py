"""Find a project's existing documentation, so the analyst can compare it with the code.

Only tracked files are considered (``git ls-files``). Documentation is prose in the repo root or
in a docs-like folder, plus API descriptions (OpenAPI/Swagger) anywhere. The living requirements
folder itself is left out: the analyst already reads ``use-cases.yaml``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from factory.git.repo import GitError, git

PROSE = {".md", ".mdx", ".markdown", ".rst", ".adoc", ".txt"}
DOC_DIRS = {
    "docs",
    "doc",
    "documentation",
    "adr",
    "adrs",
    "decisions",
    "design",
    "specs",
    "spec",
    "wiki",
    "architecture",
    "requirements",
    "manual",
    "guides",
}
API_RE = re.compile(r"(^|/)(openapi|swagger)[^/]*\.(ya?ml|json)$", re.I)
SKIP_DIRS = {
    "node_modules",
    "vendor",
    "third_party",
    ".venv",
    "venv",
    "dist",
    "build",
    ".git",
    "site-packages",
    "target",
}
SKIP_NAMES = re.compile(
    r"^(license|licence|copying|notice|code_of_conduct|security|"
    r"pull_request_template|issue_template)(\.|$)",
    re.I,
)
LIMIT = 60

FOCUS_RE = re.compile(r"^Focus:\s*(.+?)\s*$", re.M)


@dataclass
class DocList:
    files: list[str] = field(default_factory=list)
    more: int = 0  # how many were left out of ``files``


def _is_doc(path: str, req_rel: str) -> bool:
    p = PurePosixPath(path)
    parts = [s.lower() for s in p.parts]
    if any(s in SKIP_DIRS for s in parts[:-1]) or path.startswith(req_rel.rstrip("/") + "/"):
        return False
    if SKIP_NAMES.match(p.name) or parts[0] == ".github":
        return False
    if API_RE.search(path):
        return True
    if p.suffix.lower() not in PROSE:
        return False
    return len(parts) == 1 or any(s in DOC_DIRS for s in parts[:-1])


def find_docs(repo: Path, req_rel: str, limit: int = LIMIT) -> DocList:
    """Existing documentation in ``repo``, shallowest first (READMEs before deep pages)."""
    try:
        out = git("ls-files", "-z", cwd=repo, strip=False)
    except GitError:
        return DocList()
    docs = [f for f in out.split("\0") if f and _is_doc(f, req_rel)]
    docs.sort(
        key=lambda f: (
            f.count("/"),
            not PurePosixPath(f).name.lower().startswith("readme"),
            f.lower(),
        )
    )
    return DocList(docs[:limit], max(0, len(docs) - limit))


def analysis_text(project: str, focus: str | None = None) -> str:
    """The description of an analysis task (CLI and dashboard use the same words)."""
    text = (
        "Analyze the codebase and document its requirements\n\n"
        f"Reverse-engineer use cases, actors and sequence diagrams for {project} into the living "
        "requirements, compare them with the existing documentation, and report the gaps."
    )
    focus = (focus or "").strip()
    if focus:
        text = text.replace("document its requirements", f"document its requirements: {focus}", 1)
        text += f"\n\nFocus: {focus}"
    return text


def correction_text(text: str, use_case: str | None = None, title: str | None = None) -> str:
    """The description of a requirements correction ("Request a correction"): the developer's
    words, the use case they are about, and what the factory will do with them."""
    text = text.strip()
    if use_case:
        head = f"Requirements correction: {use_case}" + (f" {title}" if title else "")
        about = f"\n\nUse case: {use_case}" + (f" ({title})" if title else "")
    else:
        head = "Requirements correction: " + text.splitlines()[0].strip()
        about = ""
    return (
        f"{head}\n\n{text}{about}\n\n"
        "Correct the use cases (and so the diagrams) as described, then check that the code "
        "follows the corrected use cases and change it where it doesn't."
    )


def analysis_focus(body: str) -> str | None:
    m = FOCUS_RE.search(body)
    return m.group(1) if m else None
