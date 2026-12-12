from pathlib import Path

import pytest

from factory.core.paths import ENV_HOME, FactoryPaths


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
