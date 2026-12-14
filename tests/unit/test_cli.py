from pathlib import Path

from typer.testing import CliRunner

from factory import __version__
from factory.cli.app import app
from factory.core.paths import FactoryPaths

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("init", "config", "db"):
        assert cmd in result.output


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_init_creates_home_config_and_db(home: FactoryPaths) -> None:
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    assert home.config_file.exists()
    assert home.db_file.exists()
    again = runner.invoke(app, ["init"])
    assert "Kept existing config" in again.output


def test_init_force_overwrites(home: FactoryPaths) -> None:
    runner.invoke(app, ["init"])
    home.config_file.write_text("server: {port: 5000}\n")
    result = runner.invoke(app, ["init", "--force"])
    assert "Wrote config" in result.output
    assert "port: 4600" in home.config_file.read_text()


def test_config_show_merges_project(home: FactoryPaths, project_dir: Path) -> None:
    (project_dir / ".factory.yaml").write_text("commands: {test: pytest -x}\n")
    result = runner.invoke(app, ["config", "show", "--project", str(project_dir)])
    assert result.exit_code == 0, result.output
    assert "test: pytest -x" in result.output


def test_config_validate_ok_and_error(home: FactoryPaths, project_dir: Path) -> None:
    assert runner.invoke(app, ["config", "validate"]).exit_code == 0
    (project_dir / ".factory.yaml").write_text("roles: {spec: {backend: nope}}\n")
    result = runner.invoke(app, ["config", "validate", "--project", str(project_dir)])
    assert result.exit_code == 2
    shown = runner.invoke(app, ["config", "show", "--project", str(project_dir)])
    assert shown.exit_code == 2


def test_db_status_before_and_after_upgrade(home: FactoryPaths) -> None:
    before = runner.invoke(app, ["db", "status"])
    assert before.exit_code == 1
    assert "factory init" in before.output
    up = runner.invoke(app, ["db", "upgrade"])
    assert up.exit_code == 0, up.output
    assert "0005" in up.output
    after = runner.invoke(app, ["db", "status"])
    assert after.exit_code == 0
    assert "up to date" in after.output


def test_home_option_overrides_env(home: FactoryPaths, tmp_path: Path) -> None:
    other = tmp_path / "other-home"
    result = runner.invoke(app, ["init", "--home", str(other)])
    assert result.exit_code == 0, result.output
    assert (other / "config.yaml").exists()
    assert not home.config_file.exists()
