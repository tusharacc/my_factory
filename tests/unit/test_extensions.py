"""Extension hook (design §19.3): registry, config, settings, signed links."""

from __future__ import annotations

import pytest

from factory import extensions as exts
from factory.core.config import FactoryConfig, load_config
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.extensions import signing


def test_registry_and_unknown_names() -> None:
    assert exts.load("archify").name == "archify"
    with pytest.raises(exts.ExtensionError, match="unknown extension 'nope'"):
        exts.load("nope")
    cfg = FactoryConfig.model_validate({"extensions": {"nope": {"enabled": True}}})
    with pytest.raises(exts.ExtensionError, match=r"extensions\.nope"):
        exts.enabled(cfg)


def test_off_by_default_and_enabled_by_config() -> None:
    assert exts.enabled(FactoryConfig()) == []
    assert not exts.is_enabled(FactoryConfig(), "archify")
    cfg = FactoryConfig.model_validate({"extensions": {"archify": {"enabled": True}}})
    assert [e.name for e in exts.enabled(cfg)] == ["archify"]
    with pytest.raises(ValueError):  # the extension entry itself forbids unknown keys
        FactoryConfig.model_validate({"extensions": {"archify": {"enable": True}}})


def test_settings_errors_name_the_path(home: FactoryPaths) -> None:
    home.ensure()
    cfg = FactoryConfig.model_validate(
        {"extensions": {"archify": {"enabled": True, "settings": {"keep": 0}}}}
    )
    ext = exts.load("archify")
    with pytest.raises(exts.ExtensionError, match=r"extensions\.archify\.settings\.keep"):
        exts.context_for(ext, home, Database(home.db_file), cfg)
    ok = FactoryConfig.model_validate({"extensions": {"archify": {"settings": {"keep": 2}}}})
    ctx = exts.context_for(ext, home, Database(home.db_file), ok)
    assert ctx.settings.keep == 2
    assert ctx.home == home.home / "extensions" / "archify"


def test_set_enabled_keeps_comments_and_other_keys(home: FactoryPaths) -> None:
    home.ensure()
    home.config_file.write_text("# my comment\nserver:\n  port: 4601  # keep\n")
    exts.set_enabled(home, "archify", True)
    text = home.config_file.read_text()
    assert "# my comment" in text and "# keep" in text
    cfg = load_config(home)
    assert cfg.server.port == 4601 and exts.is_enabled(cfg, "archify")
    exts.set_enabled(home, "archify", False)
    assert not exts.is_enabled(load_config(home), "archify")


def test_set_enabled_creates_the_file(home: FactoryPaths) -> None:
    exts.set_enabled(home, "archify", True)
    assert exts.is_enabled(load_config(home), "archify")


def test_signed_links(home: FactoryPaths) -> None:
    sig = signing.sign(home, "archify/p1/abc/analysis-py", now=1000)
    assert signing.verify(home, "archify/p1/abc/analysis-py", sig, now=1000)
    assert not signing.verify(home, "archify/p1/abc/architecture", sig, now=1000)
    assert not signing.verify(home, "archify/p1/abc/analysis-py", sig, now=1000 + 3601)
    assert not signing.verify(home, "archify/p1/abc/analysis-py", "garbage", now=1000)
    assert not signing.verify(home, "archify/p1/abc/analysis-py", "1.x", now=0)
    assert (home.secrets / signing.KEY_FILE).stat().st_mode & 0o077 == 0
