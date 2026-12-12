import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.core.ids import TASK_ID_RE, new_task_id, slugify
from factory.core.paths import ENV_HOME, FactoryPaths


def test_task_id_format_and_date() -> None:
    tid = new_task_id(datetime(2026, 12, 12, tzinfo=UTC))
    assert TASK_ID_RE.match(tid)
    assert tid.startswith("t-20261212-")


def test_task_ids_sort_by_date() -> None:
    a = new_task_id(datetime(2026, 1, 2, tzinfo=UTC))
    b = new_task_id(datetime(2026, 11, 30, tzinfo=UTC))
    assert a < b


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("Add rate limiting to /api/login!", "add-rate-limiting-to-api-login"),
        ("  ---  ", "task"),
        ("Fix ümlaut bug", "fix-mlaut-bug"),
        ("x" * 80, "x" * 40),
    ],
)
def test_slugify(text: str, slug: str) -> None:
    assert slugify(text) == slug


def test_paths_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "h"))
    p = FactoryPaths.resolve()
    assert p.home == (tmp_path / "h").resolve()
    assert p.db_file.name == "factory.db"


def test_paths_default_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_HOME, raising=False)
    assert FactoryPaths.resolve().home == (Path.home() / ".factory").resolve()


def test_ensure_creates_dirs_with_private_secrets(home: FactoryPaths) -> None:
    home.ensure()
    home.ensure()  # idempotent
    for d in (home.workspaces, home.tasks, home.feedback, home.memory, home.secrets):
        assert d.is_dir()
    assert stat.S_IMODE(home.secrets.stat().st_mode) == 0o700
