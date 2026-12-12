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
