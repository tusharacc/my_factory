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
    def open_issues(self, repo: str, label: str | None) -> list[Issue]:
        """Open issues (not PRs) with ``label``, or all open issues when it is None."""
        ...

    def create_issue(
        self, repo: str, title: str, body: str, labels: tuple[str, ...] = ()
    ) -> Issue: ...
    def add_labels(self, repo: str, number: int, labels: tuple[str, ...]) -> None: ...
    def comments(self, repo: str, number: int, after: int | None) -> list[Comment]: ...
    def comment(self, repo: str, number: int, body: str) -> int: ...
    def pr_state(self, repo: str, url: str) -> str: ...
    def download(self, url: str) -> bytes: ...


# Labels the factory creates when a repo lacks them (the watch label, size:<size>).
LABEL_COLOR = "5319e7"
LABEL_DESCRIPTION = "my_factory work item"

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


def _api_error_detail(stdout: bytes) -> str:
    """GitHub's error reasons from an API error body, e.g. "Label name already_exists"."""
    try:
        body = json.loads(stdout.decode("utf-8", "replace") or "null")
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    parts = []
    for e in body.get("errors") or []:
        if isinstance(e, dict):
            words = [str(e[k]) for k in ("resource", "field", "code") if e.get(k)]
            parts.append(str(e.get("message") or " ".join(words)))
        elif isinstance(e, str):
            parts.append(e)
    return "; ".join(p for p in parts if p)[:300]


class GhIssues:
    """IssueClient backed by ``gh api``."""

    def _run(self, *args: str, stdin: bytes | None = None, timeout: int = 120) -> bytes:
        proc = subprocess.run(
            ["gh", *args], input=stdin, capture_output=True, timeout=timeout, check=False
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()
            # `gh api` says only "Validation Failed (HTTP 422)" on stderr; GitHub's reason
            # (field, code such as already_exists) is in the response body on stdout
            detail = _api_error_detail(proc.stdout)
            if detail:
                err = f"{err} ({detail})"
            limited = "rate limit" in err.lower() or "HTTP 429" in err
            what = " ".join(a for a in args[:4] if not a.startswith("-"))  # api POST repos/…
            raise GitHubError(f"gh {what} failed: {err}", rate_limited=limited)
        return proc.stdout

    def __init__(self) -> None:
        self._labels: set[tuple[str, str]] = set()  # (repo, label) known to exist

    def _post(self, endpoint: str, payload: dict[str, Any]) -> Any:
        out = self._run(
            "api", "-X", "POST", endpoint, "--input", "-", stdin=json.dumps(payload).encode()
        )
        return json.loads(out) if out.strip() else None

    def _ensure_labels(self, repo: str, labels: tuple[str, ...]) -> None:
        """Create missing labels first: an issue can't carry a label its repo doesn't have."""
        for name in labels:
            if (repo, name) in self._labels:
                continue
            try:
                self._post(
                    f"repos/{repo}/labels",
                    {"name": name, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
                )
            except GitHubError as exc:
                if "already_exists" not in str(exc):
                    raise
            self._labels.add((repo, name))

    def create_issue(self, repo: str, title: str, body: str, labels: tuple[str, ...] = ()) -> Issue:
        self._ensure_labels(repo, labels)
        i = self._post(f"repos/{repo}/issues", {"title": title, "body": body, "labels": labels})
        return Issue(
            number=int(i["number"]),
            title=i.get("title") or title,
            body=i.get("body") or body,
            labels=tuple(lb["name"] for lb in i.get("labels") or []),
            author=(i.get("user") or {}).get("login", ""),
            url=i.get("html_url") or "",
        )

    def add_labels(self, repo: str, number: int, labels: tuple[str, ...]) -> None:
        self._ensure_labels(repo, labels)
        self._post(f"repos/{repo}/issues/{number}/labels", {"labels": list(labels)})

    def _items(self, endpoint: str) -> list[dict[str, Any]]:
        # one JSON object per line, across all pages
        out = self._run("api", "--paginate", endpoint, "--jq", ".[] | @json")
        return [json.loads(line) for line in out.decode().splitlines() if line.strip()]

    def open_issues(self, repo: str, label: str | None) -> list[Issue]:
        only = f"&labels={label}" if label else ""
        items = self._items(f"repos/{repo}/issues?state=open{only}&per_page=100")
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
