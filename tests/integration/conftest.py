"""Fixtures shared by the engine scenario tests."""

from __future__ import annotations

import pytest

from factory.core.db import Database
from factory.core.paths import FactoryPaths


@pytest.fixture
def db(home: FactoryPaths) -> Database:
    home.ensure()
    d = Database(home.db_file)
    d.migrate()
    return d
