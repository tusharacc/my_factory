"""Project images = project base + factory toolchain layer (design §8.1).

Base resolution order (AC-10.1):
1. ``.factory.yaml`` ``image.dockerfile`` / ``image.name``
2. the project's ``.devcontainer/devcontainer.json`` (``image`` or ``build.dockerfile``)
3. a ``Dockerfile`` at the repo root
4. an image chosen from the detected stack

The toolchain layer adds git, a private Node 20 at ``/opt/factory-node`` and the
claude/codex/gemini CLIs behind wrappers in ``/opt/factory/bin``. The project's own Node,
if any, stays first for the project's commands. It also creates ``/home/agent`` (uid 1000)
with pre-owned credential/cache dirs, so named volumes mounted there are writable.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from factory.containers.docker import Docker, DockerError
from factory.core.config import FactoryConfig, ToolchainConfig

AGENT_UID = 1000
AGENT_HOME = "/home/agent"
CRED_DIRS = {
    "claude": f"{AGENT_HOME}/.claude",
    "codex": f"{AGENT_HOME}/.codex",
    "gemini": f"{AGENT_HOME}/.gemini",
}
CACHE_DIR = f"{AGENT_HOME}/.cache"
TOOLCHAIN_REV = "2"  # bump when the layer below changes
CLIS = ("claude", "codex", "gemini")
# Runs a CLI on the factory's Node, whatever Node (if any) the project image has.
WRAPPER = """#!/bin/sh
# Native binaries run directly; JS entry points run on the factory's own Node.
target="$(readlink -f /opt/factory-node/bin/{cli})"
case "$(head -c 2 "$target")" in
  "#!") exec /opt/factory-node/bin/node "$target" "$@" ;;
  *) exec "$target" "$@" ;;
esac
"""

STACK_IMAGES = {
    "node": "node:20-bookworm-slim",
    "python": "python:3.12-slim-bookworm",
    "go": "golang:1.23-bookworm",
    "rust": "rust:1-slim-bookworm",
    "java": "eclipse-temurin:21-jdk",
}
DEFAULT_IMAGE = "debian:bookworm-slim"


@dataclass(frozen=True)
class BaseSpec:
    kind: str  # "image" | "dockerfile"
    image: str | None = None
    dockerfile: Path | None = None
    context: Path | None = None
    source: str = ""

    def fingerprint(self) -> str:
        if self.kind == "image":
            return f"image:{self.image}"
        assert self.dockerfile is not None
        return f"dockerfile:{self.dockerfile.read_text(encoding='utf-8')}"


class ImageError(Exception):
    pass


def _strip_jsonc(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"(^|[^:\"'])//.*$", r"\1", text, flags=re.M)
    return re.sub(r",(\s*[}\]])", r"\1", text)


def resolve_base(repo: Path, cfg: FactoryConfig, stack: list[str]) -> BaseSpec:
    if cfg.image.dockerfile:
        df = (repo / cfg.image.dockerfile).resolve()
        if not df.is_file():
            raise ImageError(f".factory.yaml image.dockerfile not found: {cfg.image.dockerfile}")
        return BaseSpec("dockerfile", dockerfile=df, context=repo, source=".factory.yaml")
    if cfg.image.name:
        return BaseSpec("image", image=cfg.image.name, source=".factory.yaml")
    dc = repo / ".devcontainer" / "devcontainer.json"
    if dc.is_file():
        try:
            data = json.loads(_strip_jsonc(dc.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            raise ImageError(f"{dc}: cannot parse ({exc})") from exc
        if isinstance(data.get("image"), str):
            return BaseSpec("image", image=data["image"], source="devcontainer.json")
        build = data.get("build") or {}
        if isinstance(build.get("dockerfile"), str):
            df = (dc.parent / build["dockerfile"]).resolve()
            ctx = (dc.parent / build.get("context", ".")).resolve()
            return BaseSpec("dockerfile", dockerfile=df, context=ctx, source="devcontainer.json")
    if (repo / "Dockerfile").is_file():
        return BaseSpec(
            "dockerfile", dockerfile=repo / "Dockerfile", context=repo, source="Dockerfile"
        )
    for lang in stack:
        if lang in STACK_IMAGES:
            return BaseSpec("image", image=STACK_IMAGES[lang], source=f"stack:{lang}")
    return BaseSpec("image", image=DEFAULT_IMAGE, source="default")


def toolchain_dockerfile(base_ref: str, tc: ToolchainConfig) -> str:
    lines = [f"FROM {tc.node_image} AS factory-node", f"FROM {base_ref}", "USER root"]
    if tc.install_packages:
        lines.append(
            "RUN set -eux; "
            "if command -v apt-get >/dev/null; then "
            "  export DEBIAN_FRONTEND=noninteractive; apt-get update; "
            "  apt-get install -y --no-install-recommends git ca-certificates coreutils procps; "
            "  rm -rf /var/lib/apt/lists/*; "
            "elif command -v apk >/dev/null; then apk add --no-cache git ca-certificates "
            "coreutils bash gcompat libstdc++; "
            "elif command -v microdnf >/dev/null; then microdnf install -y git; "
            "fi"
        )
    lines.append("COPY --from=factory-node /usr/local /opt/factory-node")
    if tc.install_clis:
        lines += [
            "RUN set -eux; export PATH=/opt/factory-node/bin:$PATH; "
            "npm install -g --prefix /opt/factory-node --no-fund --no-audit "
            f"@anthropic-ai/claude-code@{tc.claude} @openai/codex@{tc.codex} "
            f"@google/gemini-cli@{tc.gemini}; npm cache clean --force",
            "COPY --chmod=755 bin/ /opt/factory/bin/",
        ]
    dirs = " ".join([AGENT_HOME, *CRED_DIRS.values(), CACHE_DIR, "/workspace", "/factory"])
    lines += [
        f"RUN set -eux; mkdir -p {dirs}; chown -R {AGENT_UID}:{AGENT_UID} {dirs}; "
        "(git config --system --add safe.directory '*' || true)",
        f"ENV HOME={AGENT_HOME} PATH=/opt/factory/bin:$PATH "
        f"CLAUDE_CONFIG_DIR={CRED_DIRS['claude']} CODEX_HOME={CRED_DIRS['codex']} "
        f"XDG_CACHE_HOME={CACHE_DIR} NPM_CONFIG_CACHE={CACHE_DIR}/npm "
        f"PIP_CACHE_DIR={CACHE_DIR}/pip GOMODCACHE={CACHE_DIR}/go "
        f"GOCACHE={CACHE_DIR}/go-build CI=1 NO_COLOR=1 GEMINI_CLI_TRUST_WORKSPACE=true",
        f"USER {AGENT_UID}:{AGENT_UID}",
        "WORKDIR /workspace",
        'CMD ["sleep", "infinity"]',
    ]
    return "\n".join(lines) + "\n"


def _hash(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:12]


@dataclass
class ImageBuilder:
    docker: Docker
    build_root: Path  # ~/.factory/images

    @staticmethod
    def project_tag(project_id: str, repo: Path, cfg: FactoryConfig, stack: list[str]) -> str:
        """The tag the project's image has for its current inputs (nothing is built)."""
        spec = resolve_base(repo, cfg, stack)
        digest = _hash(TOOLCHAIN_REV, spec.fingerprint(), cfg.runtime.toolchain.model_dump_json())
        return f"factory/{project_id}:{digest}"

    def project_image(
        self,
        project_id: str,
        repo: Path,
        cfg: FactoryConfig,
        stack: list[str],
        on_line: Callable[[str], None] | None = None,
    ) -> str:
        """Return the tag of the project's image, building it when its inputs changed."""
        spec = resolve_base(repo, cfg, stack)
        tc = cfg.runtime.toolchain
        tag = self.project_tag(project_id, repo, cfg, stack)
        digest = tag.rsplit(":", 1)[1]
        if self.docker.image_exists(tag):
            return tag
        base_ref = spec.image or ""
        if spec.kind == "dockerfile":
            assert spec.dockerfile and spec.context
            if not spec.dockerfile.is_file():
                raise ImageError(f"Dockerfile not found: {spec.dockerfile}")
            base_ref = f"factory/{project_id}-base:{digest}"
            if on_line:
                on_line(f"building project base from {spec.source} ({spec.dockerfile.name})")
            self.docker.build(
                context=spec.context,
                dockerfile=spec.dockerfile,
                tag=base_ref,
                on_line=self._logger(base_ref),
            )
        if on_line:
            on_line(f"building factory image {tag} on {base_ref} ({spec.source})")
        self._build_layer(tag, base_ref, tc, on_line)
        return tag

    def toolchain_image(
        self, cfg: FactoryConfig, on_line: Callable[[str], None] | None = None
    ) -> str:
        """A project-independent image (node base + toolchain) for login and doctor."""
        tc = cfg.runtime.toolchain
        tag = f"factory/toolchain:{_hash(TOOLCHAIN_REV, tc.model_dump_json())}"
        if not self.docker.image_exists(tag):
            self._build_layer(tag, tc.node_image, tc, on_line)
        return tag

    def _logger(self, tag: str) -> Callable[[str], None]:
        """Full build output goes to a log file under ~/.factory/images, not the console."""
        self.build_root.mkdir(parents=True, exist_ok=True)
        log = self.build_root / (tag.replace("/", "_").replace(":", "_") + ".build.log")
        log.write_text("", encoding="utf-8")

        def write(line: str) -> None:
            with log.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

        return write

    def _build_layer(
        self, tag: str, base_ref: str, tc: ToolchainConfig, on_line: Callable[[str], None] | None
    ) -> None:
        ctx = self.build_root / tag.replace("/", "_").replace(":", "_")
        ctx.mkdir(parents=True, exist_ok=True)
        dockerfile = ctx / "Dockerfile"
        dockerfile.write_text(toolchain_dockerfile(base_ref, tc), encoding="utf-8")
        bin_dir = ctx / "bin"
        bin_dir.mkdir(exist_ok=True)
        for cli in CLIS:
            (bin_dir / cli).write_text(WRAPPER.format(cli=cli), encoding="utf-8")
        try:
            self.docker.build(
                context=ctx, dockerfile=dockerfile, tag=tag, on_line=self._logger(tag)
            )
        except DockerError as exc:
            raise ImageError(str(exc)) from exc
