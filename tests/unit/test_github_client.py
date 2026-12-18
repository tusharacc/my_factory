"""GhIssues: the gh calls the watcher makes, against a recorded fake ``gh``."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from factory.github import client as gc
from factory.github.client import GhIssues, GitHubError, attachment_allowed


class FakeGh:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], bytes | None]] = []
        self.replies: list[tuple[int, bytes, bytes]] = []

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((argv, kw.get("input")))
        code, out, err = self.replies.pop(0) if self.replies else (0, b"", b"")
        return subprocess.CompletedProcess(argv, code, out, err)

    def lines(self, *items: dict[str, Any]) -> None:
        self.replies.append((0, "\n".join(json.dumps(i) for i in items).encode() + b"\n", b""))


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    fake = FakeGh()
    monkeypatch.setattr(gc.subprocess, "run", fake)
    return fake


def test_open_issues_skips_pull_requests(gh: FakeGh) -> None:
    gh.lines(
        {
            "number": 4,
            "title": "Bug",
            "body": None,
            "labels": [{"name": "factory"}],
            "user": {"login": "dev"},
            "html_url": "https://github.com/o/r/issues/4",
        },
        {"number": 5, "title": "PR", "pull_request": {}},
    )
    (issue,) = GhIssues().open_issues("o/r", "factory")
    assert (issue.number, issue.body, issue.labels, issue.author) == (4, "", ("factory",), "dev")
    argv = gh.calls[0][0]
    assert argv[:3] == ["gh", "api", "--paginate"]
    assert "repos/o/r/issues?state=open&labels=factory&per_page=100" in argv


def test_comments_after_an_id_in_order(gh: FakeGh) -> None:
    gh.lines(
        {"id": 30, "body": "c", "user": {"login": "a"}, "author_association": "MEMBER"},
        {"id": 10, "body": "a", "user": {"login": "a"}, "author_association": "OWNER"},
        {"id": 20, "body": "b", "user": None},
    )
    found = GhIssues().comments("o/r", 4, after=10)
    assert [(c.id, c.association) for c in found] == [(20, "NONE"), (30, "MEMBER")]


def test_comment_posts_json_body(gh: FakeGh) -> None:
    gh.replies.append((0, b'{"id": 99}', b""))
    assert GhIssues().comment("o/r", 4, "hi `there`") == 99
    argv, stdin = gh.calls[0]
    assert argv[:5] == ["gh", "api", "-X", "POST", "repos/o/r/issues/4/comments"]
    assert json.loads(stdin or b"") == {"body": "hi `there`"}


def test_pr_state_and_errors(gh: FakeGh) -> None:
    gh.replies.append((0, b'{"state": "merged"}', b""))
    assert GhIssues().pr_state("o/r", "https://github.com/o/r/pull/1") == "MERGED"
    gh.replies.append((1, b"", b"HTTP 403: API rate limit exceeded"))
    with pytest.raises(GitHubError) as exc:
        GhIssues().pr_state("o/r", "u")
    assert exc.value.rate_limited
    gh.replies.append((1, b"", b"HTTP 404: Not Found"))
    with pytest.raises(GitHubError) as exc:
        GhIssues().open_issues("o/r", "factory")
    assert not exc.value.rate_limited and "404" in str(exc.value)


def test_download_only_github_and_size_capped(gh: FakeGh, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://github.com/user-attachments/assets/abc"
    gh.replies.append((0, b"img", b""))
    assert GhIssues().download(url) == b"img"
    assert gh.calls[0][0] == ["gh", "api", "-H", "Accept: application/octet-stream", url]
    with pytest.raises(GitHubError, match="not a GitHub attachment"):
        GhIssues().download("https://evil.example/a.png")
    monkeypatch.setattr(gc, "MAX_ATTACHMENT_BYTES", 2)
    gh.replies.append((0, b"big", b""))
    with pytest.raises(GitHubError, match="too large"):
        GhIssues().download(url)


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://github.com/user-attachments/assets/x", True),
        ("https://user-images.githubusercontent.com/1/a.png", True),
        ("https://github.com.evil.example/a.png", False),
        ("https://notgithub.com/a.png", False),
        ("http://github.com/a.png", False),
    ],
)
def test_attachment_hosts(url: str, ok: bool) -> None:
    assert attachment_allowed(url) is ok


ALREADY_EXISTS = json.dumps(
    {
        "message": "Validation Failed",
        "errors": [{"resource": "Label", "code": "already_exists", "field": "name"}],
        "status": "422",
    }
).encode()


def test_an_existing_label_is_not_an_error(gh: FakeGh) -> None:
    """gh puts a 422's reason on stdout; stderr only says "Validation Failed (HTTP 422)"."""
    gh.replies = [
        (1, ALREADY_EXISTS, b"gh: Validation Failed (HTTP 422)\n"),  # factory: exists
        (0, b"{}", b""),  # size:small: created
        (0, b"", b""),  # labels added
    ]
    issues = GhIssues()
    issues.add_labels("o/r", 9, ("factory", "size:small"))
    endpoints = [c[0][4] for c in gh.calls]
    assert endpoints == ["repos/o/r/labels", "repos/o/r/labels", "repos/o/r/issues/9/labels"]
    issues.add_labels("o/r", 10, ("factory",))  # known now: no second label call
    assert [c[0][4] for c in gh.calls][3:] == ["repos/o/r/issues/10/labels"]


def test_api_errors_carry_githubs_reason(gh: FakeGh) -> None:
    body = json.dumps(
        {"message": "Validation Failed", "errors": [{"message": "title is too long"}]}
    ).encode()
    gh.replies = [(0, b"{}", b""), (1, body, b"gh: Validation Failed (HTTP 422)\n")]
    with pytest.raises(GitHubError) as exc:
        GhIssues().create_issue("o/r", "t" * 300, "body", ("factory",))
    assert str(exc.value) == (
        "gh api POST repos/o/r/issues failed: gh: Validation Failed (HTTP 422) (title is too long)"
    )
    gh.replies = [(1, b"not json", b"gh: Not Found (HTTP 404)\n")]
    with pytest.raises(GitHubError, match=r"failed: gh: Not Found \(HTTP 404\)$"):
        GhIssues().comment("o/r", 1, "hi")
