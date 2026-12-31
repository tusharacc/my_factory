"""Factory configuration: global ``~/.factory/config.yaml`` deep-merged with an optional
per-project ``<repo>/.factory.yaml`` (design §4).

Every model forbids unknown keys, so a typo is reported with its field path
instead of being silently ignored (AC-5.4).
"""

from __future__ import annotations

import io
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from factory.core.paths import PROJECT_CONFIG_NAME, FactoryPaths


class ConfigError(Exception):
    """A configuration file is unreadable or invalid. ``str()`` is user-facing."""


class Backend(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    GEMINI = "gemini"
    LOCAL = "local"
    FAKE = "fake"


class Role(StrEnum):
    TRIAGE = "triage"
    ANALYST = "analyst"
    SPEC = "spec"
    IMPLEMENT = "implement"
    REVIEW = "review"
    VERIFY = "verify"
    FOREMAN = "foreman"
    CHAT = "chat"  # project chat and on-demand helpers (M7); not a pipeline stage


class TaskSize(StrEnum):
    BUG = "bug"
    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"
    ANALYSIS = "analysis"  # `factory analyze`: reverse-engineer requirements only
    # "Request a correction" on the Requirements page: fix the use cases, then make the code
    # follow them (no triage; always approved by the developer)
    CORRECTION = "correction"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)


class ServerConfig(_Model):
    host: str = "127.0.0.1"
    port: int = Field(default=4600, ge=1024, le=65535)


class ContainerLimits(_Model):
    cpus: float = Field(default=2, gt=0)
    memory: str = Field(default="4g", pattern=r"^\d+[kmgKMG]?$")


class LimitsConfig(_Model):
    max_concurrent_tasks: int = Field(default=2, ge=1, le=16)
    max_concurrent_chats: int = Field(default=2, ge=1, le=8)
    container: ContainerLimits = ContainerLimits()


class GitHubConfig(_Model):
    poll_seconds: int = Field(default=180, ge=30)
    label: str = "factory"


class BackendConfig(_Model):
    model: str | None = None
    daily_cap: int = Field(default=50, ge=0)
    ollama_url: str | None = None


class RoleConfig(_Model):
    backend: Backend
    fallback: Backend | None = None
    second_opinion: Backend | None = None


class PipelineConfig(_Model):
    fix_rounds: int = Field(default=3, ge=0, le=10)
    # Sizes that pause for requirements approval. `analysis` and `correction` tasks always do.
    approval_gate: list[TaskSize] = [TaskSize.MEDIUM, TaskSize.LARGE]
    allow_same_review_backend: bool = False
    install_timeout_s: int = Field(default=900, ge=10, le=7200)


class ToolchainConfig(_Model):
    """What the factory layers onto every project image (design §8.1). Versions are pinned to
    the ones verified with the adapters; bump deliberately."""

    node_image: str = "node:20-bookworm-slim"
    claude: str = "2.1.346"
    codex: str = "0.177.3"
    gemini: str = "0.73.0"
    install_packages: bool = True  # git, ca-certificates, coreutils
    install_clis: bool = True


class RuntimeConfig(_Model):
    mode: Literal["container", "host"] = "container"
    # Host environment variables passed into task containers when set (LLM credentials only).
    env_passthrough: list[str] = ["GEMINI_API_KEY", "GOOGLE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"]
    toolchain: ToolchainConfig = ToolchainConfig()


class NetworkConfig(_Model):
    mode: Literal["open", "restricted"] = "open"
    allow: list[str] = []


class CommandsConfig(_Model):
    setup: str | None = None
    test: str | None = None
    lint: str | None = None
    # runs on the host in your checkout after a task is merged, before the push (§22)
    install: str | None = None


class ImageConfig(_Model):
    dockerfile: str | None = None
    name: str | None = None

    @model_validator(mode="after")
    def _one_source(self) -> ImageConfig:
        if self.dockerfile and self.name:
            raise ValueError("set either 'dockerfile' or 'name', not both")
        return self


class RequirementsConfig(_Model):
    path: str = "docs/requirements"


class LearningConfig(_Model):
    """Lessons from past mistakes and per-project memory (design §13)."""

    enabled: bool = True
    lessons: int = Field(default=5, ge=0, le=20)  # "common mistakes" shown to an agent
    memory_max_chars: int = Field(default=8000, ge=1000)


class ChatMemoryConfig(_Model):
    """Long-term chat memory (design §21.2, ADR-20). ``provider`` names one registered in
    ``factory.chat.memory.registry``; ``options`` is validated by that provider."""

    provider: str = "none"
    options: dict[str, Any] = {}


class ChatConfig(_Model):
    """Project chat (design §19.2)."""

    # The conversation sent with each question (design §21.1): every earlier question of the
    # developer (newest first, up to history_user_chars), then the answers of the last
    # history_turns exchanges, newest first, in what is left of history_max_chars; an answer
    # is cut to history_answer_max, and one that doesn't fit is skipped, not a stop.
    history_turns: int = Field(default=6, ge=0, le=50)
    history_max_chars: int = Field(default=12000, ge=1000)
    history_user_chars: int = Field(default=8000, ge=0)
    history_answer_max: int = Field(default=4000, ge=500)
    timeout_s: int = Field(default=300, ge=30, le=3600)
    idle_minutes: int = Field(default=15, ge=1)  # stop the chat container after this
    memory: ChatMemoryConfig = ChatMemoryConfig()


class ExtensionConfig(_Model):
    """One optional extension (design §19.3). ``settings`` is validated by the extension."""

    enabled: bool = False
    settings: dict[str, Any] = {}


def _default_backends() -> dict[Backend, BackendConfig]:
    return {
        Backend.CLAUDE: BackendConfig(),
        Backend.CODEX: BackendConfig(),
        Backend.GEMINI: BackendConfig(),
        Backend.LOCAL: BackendConfig(
            model="qwen2.5-coder:14b",
            daily_cap=1000,
            ollama_url="http://host.docker.internal:11434",
        ),
    }


def _default_roles() -> dict[Role, RoleConfig]:
    b = Backend
    return {
        Role.TRIAGE: RoleConfig(backend=b.GEMINI, fallback=b.CLAUDE),
        Role.ANALYST: RoleConfig(backend=b.CLAUDE, fallback=b.GEMINI),
        Role.SPEC: RoleConfig(backend=b.CLAUDE, fallback=b.CODEX),
        Role.IMPLEMENT: RoleConfig(backend=b.CODEX, fallback=b.CLAUDE),
        Role.REVIEW: RoleConfig(backend=b.GEMINI, fallback=b.CLAUDE, second_opinion=b.CLAUDE),
        Role.VERIFY: RoleConfig(backend=b.CLAUDE, fallback=b.CODEX),
        Role.FOREMAN: RoleConfig(backend=b.CLAUDE, fallback=b.GEMINI),
        Role.CHAT: RoleConfig(backend=b.CLAUDE, fallback=b.CODEX),
    }


class FactoryConfig(_Model):
    """The effective configuration for one project (global merged with project overrides)."""

    server: ServerConfig = ServerConfig()
    limits: LimitsConfig = LimitsConfig()
    github: GitHubConfig = GitHubConfig()
    backends: dict[Backend, BackendConfig] = Field(default_factory=_default_backends)
    roles: dict[Role, RoleConfig] = Field(default_factory=_default_roles)
    pipeline: PipelineConfig = PipelineConfig()
    network: NetworkConfig = NetworkConfig()
    runtime: RuntimeConfig = RuntimeConfig()
    # Project-level settings (meaningful in .factory.yaml, defaults otherwise).
    commands: CommandsConfig = CommandsConfig()
    image: ImageConfig = ImageConfig()
    branch_prefix: str = Field(default="factory/", pattern=r"^[A-Za-z0-9._/-]+/$")
    requirements: RequirementsConfig = RequirementsConfig()
    learning: LearningConfig = LearningConfig()
    chat: ChatConfig = ChatConfig()
    extensions: dict[str, ExtensionConfig] = {}  # machine-wide; see factory.extensions

    @model_validator(mode="after")
    def _check_roles(self) -> FactoryConfig:
        missing = [r.value for r in Role if r not in self.roles]
        if missing:
            raise ValueError(f"roles missing: {', '.join(missing)}")
        review, implement = self.roles[Role.REVIEW], self.roles[Role.IMPLEMENT]
        if review.backend == implement.backend and not self.pipeline.allow_same_review_backend:
            raise ValueError(
                "roles.review.backend must differ from roles.implement.backend "
                "(set pipeline.allow_same_review_backend: true to override)"
            )
        return self


# Keys a project file may set. Server, limits.max_concurrent_tasks and github are machine-wide.
PROJECT_KEYS = frozenset(
    {
        "roles",
        "pipeline",
        "network",
        "commands",
        "image",
        "branch_prefix",
        "requirements",
        "learning",
        "chat",
        "limits",
        "backends",
        "runtime",
    }
)


def _yaml() -> YAML:
    y = YAML(typ="safe")
    y.default_flow_style = False
    return y


def read_yaml(path: Path) -> dict[str, Any]:
    """Read a YAML mapping. A missing or empty file is an empty mapping."""
    if not path.exists():
        return {}
    try:
        data = _yaml().load(path.read_text(encoding="utf-8"))
    except YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge mappings; ``override`` wins. Lists and scalars are replaced."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _format_errors(exc: ValidationError, source: str) -> str:
    lines = [f"{source}: invalid configuration"]
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        lines.append(f"  {loc}: {err['msg']}")
    return "\n".join(lines)


def _check_project_keys(data: dict[str, Any], source: Path) -> None:
    unknown = sorted(set(data) - PROJECT_KEYS)
    if unknown:
        raise ConfigError(
            f"{source}: invalid configuration\n"
            + "\n".join(f"  {k}: not allowed in a project file" for k in unknown)
        )
    limits = data.get("limits")
    for key in ("max_concurrent_tasks", "max_concurrent_chats"):
        if isinstance(limits, dict) and key in limits:
            raise ConfigError(
                f"{source}: invalid configuration\n  limits.{key}: not allowed in a project file"
            )


def load_config(
    paths: FactoryPaths | None = None, project_dir: Path | None = None
) -> FactoryConfig:
    """Load the global config, merged with ``project_dir/.factory.yaml`` when given."""
    paths = paths or FactoryPaths.resolve()
    global_data = read_yaml(paths.config_file)
    merged = global_data
    source = str(paths.config_file)
    if project_dir is not None:
        project_file = project_dir / PROJECT_CONFIG_NAME
        project_data = read_yaml(project_file)
        if project_data:
            _check_project_keys(project_data, project_file)
            merged = deep_merge(global_data, project_data)
            source = f"{paths.config_file} + {project_file}"
    try:
        return FactoryConfig.model_validate(_fill_role_defaults(merged))
    except ValidationError as exc:
        raise ConfigError(_format_errors(exc, source)) from exc


def _fill_role_defaults(data: dict[str, Any]) -> dict[str, Any]:
    """Let files override single roles/backends without restating the rest."""
    data = dict(data)
    for key, defaults in (("roles", _default_roles()), ("backends", _default_backends())):
        if key in data and isinstance(data[key], dict):
            base = {k.value: v.model_dump(mode="json") for k, v in defaults.items()}
            data[key] = deep_merge(base, data[key])
    return data


def dump_yaml(data: dict[str, Any]) -> str:
    buf = io.StringIO()
    _yaml().dump(data, buf)
    return buf.getvalue()


def default_config_yaml() -> str:
    header = (
        "# My Factory global configuration. Project overrides go in <repo>/.factory.yaml.\n"
        "# See docs/design/DESIGN.md §4.\n"
    )
    data = FactoryConfig().model_dump(
        mode="json", exclude={"commands", "image", "branch_prefix", "requirements"}
    )
    return header + dump_yaml(data)


def write_default_config(paths: FactoryPaths, *, overwrite: bool = False) -> bool:
    """Write the default global config. Returns False if it exists and ``overwrite`` is off."""
    if paths.config_file.exists() and not overwrite:
        return False
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(default_config_yaml(), encoding="utf-8")
    return True
