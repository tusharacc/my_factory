"""GitHub issues for the watcher (M5), through the authenticated host ``gh`` CLI.

Runs on the host only: the GitHub token never reaches a task container (ADR-3).
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlparse


class GitHubError(Exception):
    """A gh call failed. ``rate_limited`` asks the watcher to back off."""

    def __init__(self, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    labels: tuple[str, ...] = ()
    author: str = ""
    url: str = ""


@dataclass(frozen=True)
class Comment:
    id: int
    body: str
    author: str = ""
    # OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, … (GitHub's author_association)
    association: str = "NONE"


@dataclass
class PrState:
    state: str  # OPEN | CLOSED | MERGED
    extra: dict[str, Any] = field(default_factory=dict)


class IssueClient(Protocol):
    def open_issues(self, repo: str, label: str) -> list[Issue]: ...
    def comments(self, repo: str, number: int, after: int | None) -> list[Comment]: ...
    def comment(self, repo: str, number: int, body: str) -> int: ...
    def pr_state(self, repo: str, url: str) -> str: ...
    def download(self, url: str) -> bytes: ...


# Hosts attachments may be fetched from: gh only sends the token to GitHub hosts, and the
# factory never fetches anything else from an issue (no arbitrary URLs from issue text).
ATTACHMENT_HOSTS = ("github.com", "githubusercontent.com")
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024


def attachment_allowed(url: str) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(
        host == h or host.endswith("." + h) for h in ATTACHMENT_HOSTS
    )


class GhIssues:
    """IssueClient backed by ``gh api``."""

    def _run(self, *args: str, stdin: bytes | None = None, timeout: int = 120) -> bytes:
        proc = subprocess.run(
            ["gh", *args], input=stdin, capture_output=True, timeout=timeout, check=False
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()
            limited = "rate limit" in err.lower() or "HTTP 429" in err
            raise GitHubError(f"gh {' '.join(args[:2])} failed: {err}", rate_limited=limited)
        return proc.stdout

    def _items(self, endpoint: str) -> list[dict[str, Any]]:
        # one JSON object per line, across all pages
        out = self._run("api", "--paginate", endpoint, "--jq", ".[] | @json")
        return [json.loads(line) for line in out.decode().splitlines() if line.strip()]

    def open_issues(self, repo: str, label: str) -> list[Issue]:
        items = self._items(f"repos/{repo}/issues?state=open&labels={label}&per_page=100")
        return [
            Issue(
                number=int(i["number"]),
                title=i.get("title") or "",
                body=i.get("body") or "",
                labels=tuple(lb["name"] for lb in i.get("labels") or []),
                author=(i.get("user") or {}).get("login", ""),
                url=i.get("html_url") or "",
            )
            for i in items
            if "pull_request" not in i  # the issues API lists PRs too
        ]

    def comments(self, repo: str, number: int, after: int | None) -> list[Comment]:
        items = self._items(f"repos/{repo}/issues/{number}/comments?per_page=100")
        found = [
            Comment(
                id=int(c["id"]),
                body=c.get("body") or "",
                author=(c.get("user") or {}).get("login", ""),
                association=c.get("author_association") or "NONE",
            )
            for c in items
        ]
        return sorted((c for c in found if after is None or c.id > after), key=lambda c: c.id)

    def comment(self, repo: str, number: int, body: str) -> int:
        out = self._run(
            "api",
            "-X",
            "POST",
            f"repos/{repo}/issues/{number}/comments",
            "--input",
            "-",
            stdin=json.dumps({"body": body}).encode(),
        )
        return int(json.loads(out)["id"])

    def pr_state(self, repo: str, url: str) -> str:
        out = self._run("pr", "view", url, "--repo", repo, "--json", "state")
        return str(json.loads(out)["state"]).upper()

    def download(self, url: str) -> bytes:
        if not attachment_allowed(url):
            raise GitHubError(f"not a GitHub attachment URL: {url}")
        data = self._run("api", "-H", "Accept: application/octet-stream", url, timeout=180)
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise GitHubError(f"attachment too large ({len(data)} bytes): {url}")
        return data
