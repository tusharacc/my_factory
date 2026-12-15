from pathlib import Path
from typing import Any

import pytest

from factory.core.paths import ENV_HOME, FactoryPaths
from factory.github.client import Comment, GitHubError, Issue


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FactoryPaths:
    """An isolated factory state home; FACTORY_HOME points at it."""
    h = tmp_path / "factory-home"
    monkeypatch.setenv(ENV_HOME, str(h))
    return FactoryPaths.resolve()


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    p = tmp_path / "proj"
    p.mkdir()
    return p


# ---------------------------------------------------------------- git fixtures

import subprocess  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402


def sh(*args: str, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def gitenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated global git config: identity + https://github.com/o/r.git → local bare repo."""
    bare = tmp_path / "github" / "o" / "r.git"
    bare.parent.mkdir(parents=True)
    sh("git", "init", "--quiet", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    cfg = tmp_path / "gitconfig"
    cfg.write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
        f'[url "{bare}"]\n\tinsteadOf = https://github.com/o/r.git\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return bare


def make_repo(root: Path, *, github: bool, bare: Path | None = None) -> Path:
    repo = root / "app"
    repo.mkdir()
    sh("git", "init", "--quiet", "-b", "main", cwd=repo)
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "README.md").write_text("# app\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "--quiet", "-m", "init", cwd=repo)
    if github:
        sh("git", "remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)
        sh("git", "push", "--quiet", "-u", "origin", "main", cwd=repo)
    return repo


@pytest.fixture
def gh_repo(tmp_path: Path, gitenv: Path) -> Path:
    return make_repo(tmp_path, github=True, bare=gitenv)


@pytest.fixture
def local_repo(tmp_path: Path, gitenv: Path) -> Path:
    return make_repo(tmp_path, github=False)


@dataclass
class FakeGitHub:
    created: list[dict[str, str]] = field(default_factory=list)
    updated: list[dict[str, str]] = field(default_factory=list)
    existing: str | None = None

    def find_pr(self, repo: str, branch: str) -> str | None:
        return self.existing

    def create_draft_pr(self, repo: str, head: str, base: str, title: str, body: str) -> str:
        self.created.append(
            {"repo": repo, "head": head, "base": base, "title": title, "body": body}
        )
        self.existing = f"https://github.com/{repo}/pull/{len(self.created)}"
        return self.existing

    def update_pr(self, repo: str, url: str, title: str, body: str) -> None:
        self.updated.append({"url": url, "title": title, "body": body})


@pytest.fixture
def fake_github() -> FakeGitHub:
    return FakeGitHub()


@dataclass
class FakeIssues:
    issues: dict[str, list[Issue]] = field(default_factory=dict)
    thread: dict[tuple[str, int], list[Comment]] = field(default_factory=dict)
    prs: dict[str, str] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    fail: GitHubError | None = None
    calls: list[str] = field(default_factory=list)
    _next: int = 100

    def open_issues(self, repo: str, label: str | None) -> list[Issue]:
        self.calls.append(f"issues {repo} {label}")
        if self.fail:
            raise self.fail
        if label is None:
            return list(self.issues.get(repo, []))
        # fixtures added by hand carry no labels: they count as labelled
        return [i for i in self.issues.get(repo, []) if not i.labels or label in i.labels]

    def create_issue(self, repo: str, title: str, body: str, labels: tuple[str, ...] = ()) -> Issue:
        self.calls.append(f"create {repo} {title} {','.join(labels)}")
        if self.fail:
            raise self.fail
        self._next += 1
        number = self._next
        issue = Issue(
            number,
            title,
            body,
            tuple(labels) or ("backlog",),
            "me",
            f"https://github.com/{repo}/issues/{number}",
        )
        self.issues.setdefault(repo, []).append(issue)
        return issue

    def add_labels(self, repo: str, number: int, labels: tuple[str, ...]) -> None:
        self.calls.append(f"label {repo}#{number} {','.join(labels)}")
        if self.fail:
            raise self.fail
        found = self.issues.setdefault(repo, [])
        for k, i in enumerate(found):
            if i.number == number:
                found[k] = Issue(
                    i.number,
                    i.title,
                    i.body,
                    tuple(dict.fromkeys((*i.labels, *labels))),
                    i.author,
                    i.url,
                )
                return
        raise GitHubError(f"no issue #{number}")

    def labelled(self, repo: str, number: int) -> tuple[str, ...]:
        return next(i.labels for i in self.issues.get(repo, []) if i.number == number)

    def comments(self, repo: str, number: int, after: int | None) -> list[Comment]:
        return [c for c in self.thread.get((repo, number), []) if after is None or c.id > after]

    def comment(self, repo: str, number: int, body: str) -> int:
        self._next += 1
        self.thread.setdefault((repo, number), []).append(Comment(self._next, body, "me", "OWNER"))
        return self._next

    def reply(self, number: int, body: str, association: str = "OWNER") -> None:
        self._next += 1
        self.thread.setdefault(("o/r", number), []).append(
            Comment(self._next, body, "dev", association)
        )

    def ours(self, number: int) -> list[str]:
        return [c.body for c in self.thread.get(("o/r", number), []) if "factory:" in c.body]

    def pr_state(self, repo: str, url: str) -> str:
        return self.prs.get(url, "OPEN")

    def download(self, url: str) -> bytes:
        if url not in self.files:
            raise GitHubError("404")
        return self.files[url]


@pytest.fixture(autouse=True)
def no_real_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server built without an issue client must never reach the real GitHub."""

    class Refuse:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"a test called the real GitHub ({name}); pass issues=")

    monkeypatch.setattr("factory.server.app.GhIssues", Refuse)
