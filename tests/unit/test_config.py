from pathlib import Path

import pytest

from factory.core.config import (
    Backend,
    ConfigError,
    FactoryConfig,
    Role,
    TaskSize,
    deep_merge,
    default_config_yaml,
    load_config,
    read_yaml,
    write_default_config,
)
from factory.core.paths import FactoryPaths


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestDefaults:
    def test_defaults_match_design(self, home: FactoryPaths) -> None:
        cfg = load_config(home)
        assert cfg.server.port == 4600
        assert cfg.server.host == "127.0.0.1"
        assert cfg.limits.max_concurrent_tasks == 2
        assert cfg.limits.container.cpus == 2
        assert cfg.limits.container.memory == "4g"
        assert cfg.github.poll_seconds == 180
        assert cfg.network.mode == "open"
        assert cfg.pipeline.fix_rounds == 3
        assert cfg.pipeline.approval_gate == [TaskSize.MEDIUM, TaskSize.LARGE]
        assert cfg.branch_prefix == "factory/"

    def test_default_role_mapping(self, home: FactoryPaths) -> None:
        roles = load_config(home).roles
        assert set(roles) == set(Role)
        assert roles[Role.IMPLEMENT].backend is Backend.CODEX
        assert roles[Role.REVIEW].backend is Backend.GEMINI
        assert roles[Role.REVIEW].second_opinion is Backend.CLAUDE
        assert all(r.fallback is not None for r in roles.values())

    def test_daily_caps(self, home: FactoryPaths) -> None:
        backends = load_config(home).backends
        assert backends[Backend.CLAUDE].daily_cap == 50
        assert backends[Backend.LOCAL].ollama_url == "http://host.docker.internal:11434"


class TestGlobalFile:
    def test_partial_override_keeps_other_defaults(self, home: FactoryPaths) -> None:
        write(home.config_file, "server: {port: 5000}\nroles: {triage: {backend: claude}}\n")
        cfg = load_config(home)
        assert cfg.server.port == 5000
        assert cfg.server.host == "127.0.0.1"
        assert cfg.roles[Role.TRIAGE].backend is Backend.CLAUDE
        # untouched roles keep defaults, including the overridden role's fallback
        assert cfg.roles[Role.TRIAGE].fallback is Backend.CLAUDE
        assert cfg.roles[Role.SPEC].backend is Backend.CLAUDE

    def test_empty_file_is_defaults(self, home: FactoryPaths) -> None:
        write(home.config_file, "")
        assert load_config(home) == FactoryConfig()

    def test_unknown_key_reports_field_path(self, home: FactoryPaths) -> None:
        write(home.config_file, "server: {prot: 5000}\n")
        with pytest.raises(ConfigError, match=r"server\.prot"):
            load_config(home)

    def test_bad_value_reports_field_path(self, home: FactoryPaths) -> None:
        write(home.config_file, "roles: {spec: {backend: gpt9}}\n")
        with pytest.raises(ConfigError, match=r"roles\.spec\.backend"):
            load_config(home)

    def test_invalid_yaml(self, home: FactoryPaths) -> None:
        write(home.config_file, "server: [unclosed\n")
        with pytest.raises(ConfigError, match="invalid YAML"):
            load_config(home)

    def test_non_mapping_top_level(self, home: FactoryPaths) -> None:
        write(home.config_file, "- a\n- b\n")
        with pytest.raises(ConfigError, match="must be a mapping"):
            load_config(home)


class TestReviewDiffersFromImplement:
    def test_same_backend_rejected(self, home: FactoryPaths) -> None:
        write(home.config_file, "roles: {review: {backend: codex}}\n")
        with pytest.raises(ConfigError, match="must differ"):
            load_config(home)

    def test_same_backend_allowed_with_override(self, home: FactoryPaths) -> None:
        write(
            home.config_file,
            "roles: {review: {backend: codex}}\npipeline: {allow_same_review_backend: true}\n",
        )
        assert load_config(home).roles[Role.REVIEW].backend is Backend.CODEX


class TestProjectFile:
    def test_project_overrides_global(self, home: FactoryPaths, project_dir: Path) -> None:
        write(home.config_file, "limits: {container: {memory: 6g}}\n")
        write(
            project_dir / ".factory.yaml",
            "roles: {implement: {backend: claude}}\n"
            "commands: {test: npm test}\n"
            "limits: {container: {cpus: 4}}\n"
            "network: {mode: restricted, allow: [registry.npmjs.org]}\n",
        )
        cfg = load_config(home, project_dir)
        assert cfg.roles[Role.IMPLEMENT].backend is Backend.CLAUDE
        assert cfg.commands.test == "npm test"
        assert cfg.limits.container.cpus == 4
        assert cfg.limits.container.memory == "6g"  # from global, deep-merged
        assert cfg.network.allow == ["registry.npmjs.org"]

    def test_missing_project_file_uses_global(self, home: FactoryPaths, project_dir: Path) -> None:
        assert load_config(home, project_dir) == load_config(home)

    def test_machine_wide_keys_rejected(self, home: FactoryPaths, project_dir: Path) -> None:
        write(project_dir / ".factory.yaml", "server: {port: 1234}\n")
        with pytest.raises(ConfigError, match="server: not allowed in a project file"):
            load_config(home, project_dir)

    def test_max_concurrent_rejected_in_project(
        self, home: FactoryPaths, project_dir: Path
    ) -> None:
        write(project_dir / ".factory.yaml", "limits: {max_concurrent_tasks: 9}\n")
        with pytest.raises(ConfigError, match="max_concurrent_tasks"):
            load_config(home, project_dir)

    def test_error_names_both_files(self, home: FactoryPaths, project_dir: Path) -> None:
        write(project_dir / ".factory.yaml", "commands: {tset: x}\n")
        with pytest.raises(ConfigError) as exc:
            load_config(home, project_dir)
        assert ".factory.yaml" in str(exc.value)
        assert "commands.tset" in str(exc.value)

    def test_image_dockerfile_and_name_exclusive(
        self, home: FactoryPaths, project_dir: Path
    ) -> None:
        write(project_dir / ".factory.yaml", "image: {dockerfile: D, name: python:3.12}\n")
        with pytest.raises(ConfigError, match="either 'dockerfile' or 'name'"):
            load_config(home, project_dir)

    def test_branch_prefix_must_end_with_slash(self, home: FactoryPaths, project_dir: Path) -> None:
        write(project_dir / ".factory.yaml", "branch_prefix: bot\n")
        with pytest.raises(ConfigError, match="branch_prefix"):
            load_config(home, project_dir)


class TestHelpers:
    def test_deep_merge(self) -> None:
        base = {"a": {"b": 1, "c": [1]}, "d": 1}
        assert deep_merge(base, {"a": {"c": [2]}, "e": 3}) == {
            "a": {"b": 1, "c": [2]},
            "d": 1,
            "e": 3,
        }
        assert base == {"a": {"b": 1, "c": [1]}, "d": 1}  # not mutated

    def test_read_missing_file(self, tmp_path: Path) -> None:
        assert read_yaml(tmp_path / "nope.yaml") == {}

    def test_default_yaml_round_trips(self, home: FactoryPaths) -> None:
        write(home.config_file, default_config_yaml())
        assert load_config(home) == FactoryConfig()

    def test_write_default_respects_existing(self, home: FactoryPaths) -> None:
        assert write_default_config(home) is True
        write(home.config_file, "server: {port: 5000}\n")
        assert write_default_config(home) is False
        assert load_config(home).server.port == 5000
        assert write_default_config(home, overwrite=True) is True
        assert load_config(home).server.port == 4600
