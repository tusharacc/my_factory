"""Where agents run: on the host (M1) or in a per-task container (M2, design §8.2).

A runtime prepares an :class:`Executor` for a task and manages its lifecycle:
``prepare`` → (``pause`` while waiting for the developer) → ``release``.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from factory.backends.base import ExecResult, Executor, HostExecutor
from factory.containers.docker import Docker, DockerError
from factory.containers.images import AGENT_UID, CACHE_DIR, CRED_DIRS, ImageBuilder
from factory.containers.network import Egress, network_name
from factory.core.config import FactoryConfig
from factory.core.paths import FactoryPaths

WORKSPACE = Path("/workspace")
FACTORY_DIR = Path("/factory")
CLAUDE_TOKEN_FILE = "claude.token"
GEMINI_KEY_FILE = "gemini.key"
# secrets saved by `factory login`, by the variable containers receive them as
STORED_SECRETS = {"CLAUDE_CODE_OAUTH_TOKEN": CLAUDE_TOKEN_FILE, "GEMINI_API_KEY": GEMINI_KEY_FILE}


def credentials_env(paths: FactoryPaths, cfg: FactoryConfig) -> dict[str, str]:
    """Variables a task container gets: the passthrough ones set in this environment, then
    what `factory login` stored (so it works without your shell profile, e.g. from launchd).
    A variable already set in the environment wins over the stored value."""
    env = {k: os.environ[k] for k in cfg.runtime.env_passthrough if os.environ.get(k)}
    for var, name in STORED_SECRETS.items():
        stored = paths.secrets / name
        if var in env or not stored.exists():
            continue
        if var == "GEMINI_API_KEY" and "GOOGLE_API_KEY" in env:
            continue  # gemini already has a key
        env[var] = stored.read_text(encoding="utf-8").strip()
    return env


def container_name(task_id: str) -> str:
    return f"factory-{task_id}"


def cred_volume(backend: str) -> str:
    return f"factory-cred-{backend}"


def cache_volume(project_id: str) -> str:
    return f"factory-cache-{project_id}"


def chat_container_name(project_id: str) -> str:
    return f"factory-chat-{project_id}"


@dataclass
class TaskEnv:
    task_id: str
    project_id: str
    repo: Path
    stack: list[str]
    workspace: Path  # host path of the task clone
    task_dir: Path  # host path of ~/.factory/tasks/<id>
    cfg: FactoryConfig


class Runtime(Protocol):
    def prepare(self, env: TaskEnv) -> Executor: ...
    def pause(self, task_id: str) -> None: ...
    def release(self, task_id: str, *, keep: bool) -> None: ...


class ChatRuntime(Protocol):
    """Where project chat runs (design §19.2)."""

    def prepare_chat(
        self, env: TaskEnv, snapshot: Path, scratch: Path, extra: dict[Path, Path] | None = None
    ) -> Executor: ...
    def stop_chat(self, project_id: str) -> None: ...


class HostRuntime:
    """Agents run directly on the host with each CLI's own guard rails (ADR-8)."""

    def prepare(self, env: TaskEnv) -> Executor:
        return HostExecutor()

    def pause(self, task_id: str) -> None:
        pass

    def release(self, task_id: str, *, keep: bool) -> None:
        pass

    def prepare_chat(
        self, env: TaskEnv, snapshot: Path, scratch: Path, extra: dict[Path, Path] | None = None
    ) -> Executor:
        return HostExecutor()

    def stop_chat(self, project_id: str) -> None:
        pass


@dataclass
class DockerExecutor:
    """Runs agent commands with ``docker exec`` inside a task container."""

    docker: Docker
    name: str
    mounts: dict[Path, Path]  # host → container
    env: dict[str, str] = field(default_factory=dict)
    sandboxed: bool = True

    def agent_path(self, host_path: Path) -> Path:
        host_path = host_path.resolve()
        for host, inside in self.mounts.items():
            try:
                return inside / host_path.relative_to(host.resolve())
            except ValueError:
                continue
        raise DockerError(f"{host_path} is not mounted into {self.name}")

    def exec_argv(self, argv: list[str], cwd: Path, timeout_s: int) -> list[str]:
        args = [self.docker.binary, "exec", "-i", "-w", str(cwd)]
        for k in sorted(self.env):
            args += ["-e", k]  # value comes from our process env, never the command line
        # coreutils `timeout` inside the container kills the agent and its children.
        return [*args, self.name, "timeout", "-k", "10", str(timeout_s), *argv]

    def run(self, argv: list[str], *, stdin: str | None, cwd: Path, timeout_s: int) -> ExecResult:
        start = time.monotonic()
        try:
            proc = subprocess.run(
                self.exec_argv(argv, cwd, timeout_s),
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout_s + 60,
                env={**os.environ, **self.env},
            )
        except subprocess.TimeoutExpired as exc:
            return ExecResult(
                -9, _text(exc.stdout), _text(exc.stderr), time.monotonic() - start, timed_out=True
            )
        code = proc.returncode
        return ExecResult(
            code, proc.stdout, proc.stderr, time.monotonic() - start, timed_out=code == 124
        )


def _text(v: str | bytes | None) -> str:
    if v is None:
        return ""
    return v.decode(errors="replace") if isinstance(v, bytes) else v


@dataclass
class ContainerRuntime:
    paths: FactoryPaths
    docker: Docker = field(default_factory=Docker)
    on_line: Callable[[str], None] | None = None

    def prepare(self, env: TaskEnv) -> Executor:
        self.docker.ensure_running(on_wait=self.on_line)
        name = container_name(env.task_id)
        mounts = {env.workspace: WORKSPACE, env.task_dir: FACTORY_DIR}
        exec_env = self._credentials_env(env.cfg)
        if env.cfg.network.mode == "restricted":
            exec_env.update(Egress(self.paths, self.docker).ensure(env.project_id, env.cfg))
        state = self.docker.container_state(name)
        if state is None:
            image = ImageBuilder(self.docker, self.paths.home / "images").project_image(
                env.project_id, env.repo, env.cfg, env.stack, on_line=self.on_line
            )
            self.docker.create(self.create_args(env, name, image, mounts))
            self.docker.start(name)
            self._setup(env, name, mounts, exec_env)
        elif state != "running":
            self.docker.start(name)
        return DockerExecutor(self.docker, name, mounts, exec_env)

    def create_args(
        self,
        env: TaskEnv,
        name: str,
        image: str,
        mounts: dict[Path, Path],
        *,
        readonly: frozenset[Path] = frozenset(),
        labels: dict[str, str] | None = None,
    ) -> list[str]:
        """``readonly``: host paths of ``mounts`` the container may only read. ``labels``
        replace the default ``factory.task`` label (chat containers aren't tasks)."""
        lim = env.cfg.limits.container
        args = ["--name", name]
        for key, value in (labels or {"factory.task": env.task_id}).items():
            args += ["--label", f"{key}={value}"]
        args += [
            "--label",
            f"factory.project={env.project_id}",
            "--user",
            f"{AGENT_UID}:{AGENT_UID}",
            "--cpus",
            str(lim.cpus),
            "--memory",
            lim.memory,
            "--pids-limit",
            "1024",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--add-host",
            "host.docker.internal:host-gateway",
            "-w",
            str(WORKSPACE),
        ]
        for host, inside in mounts.items():
            ro = ":ro" if host in readonly else ""
            args += ["-v", f"{host.resolve()}:{inside}{ro}"]
        for backend, path in CRED_DIRS.items():
            args += ["-v", f"{cred_volume(backend)}:{path}"]
        args += ["-v", f"{cache_volume(env.project_id)}:{CACHE_DIR}"]
        if env.cfg.network.mode == "restricted":
            # no route out except the project's egress proxy (containers/network.py)
            args += ["--network", network_name(env.project_id)]
        return [*args, image, "sleep", "infinity"]

    def prepare_chat(
        self, env: TaskEnv, snapshot: Path, scratch: Path, extra: dict[Path, Path] | None = None
    ) -> Executor:
        """The project's chat container (design §19.2): the project image with the read-only
        snapshot at /workspace and a scratch dir at /factory, plus ``extra`` writable mounts
        (host → inside; e.g. the memory folder, §21.3). No setup command runs: nothing is
        built. Recreated when the project image or the mounts changed (mounts are fixed when a
        container is created)."""
        self.docker.ensure_running(on_wait=self.on_line)
        name = chat_container_name(env.project_id)
        mounts = {snapshot: WORKSPACE, scratch: FACTORY_DIR}
        for host, inside in (extra or {}).items():
            host.mkdir(parents=True, exist_ok=True)
            mounts[host] = inside
        layout = hashlib.sha256(
            "\n".join(f"{h.resolve()}:{i}" for h, i in sorted(mounts.items())).encode()
        ).hexdigest()[:16]
        exec_env = self._credentials_env(env.cfg)
        if env.cfg.network.mode == "restricted":
            exec_env.update(Egress(self.paths, self.docker).ensure(env.project_id, env.cfg))
        image = ImageBuilder(self.docker, self.paths.home / "images").project_image(
            env.project_id, env.repo, env.cfg, env.stack, on_line=self.on_line
        )
        label = self.docker.container_label(name, "factory.image")
        if label is not None and (
            label != image or self.docker.container_label(name, "factory.mounts") != layout
        ):
            self.docker.remove(name)
            label = None
        if label is None:
            labels = {"factory.chat": env.project_id, "factory.image": image}
            labels["factory.mounts"] = layout
            self.docker.create(
                self.create_args(
                    env, name, image, mounts, readonly=frozenset({snapshot}), labels=labels
                )
            )
        if self.docker.container_state(name) != "running":
            self.docker.start(name)
        return DockerExecutor(self.docker, name, mounts, exec_env)

    def stop_chat(self, project_id: str) -> None:
        self.docker.stop(chat_container_name(project_id))

    def _credentials_env(self, cfg: FactoryConfig) -> dict[str, str]:
        return credentials_env(self.paths, cfg)

    def _setup(
        self, env: TaskEnv, name: str, mounts: dict[Path, Path], exec_env: dict[str, str]
    ) -> None:
        cmd = env.cfg.commands.setup
        if not cmd:
            return
        if self.on_line:
            self.on_line(f"setup: {cmd}")
        res = DockerExecutor(self.docker, name, mounts, exec_env).run(
            ["sh", "-c", cmd], stdin=None, cwd=WORKSPACE, timeout_s=1800
        )
        if res.exit_code != 0:
            tail = (res.stderr or res.stdout).strip()[-800:]
            raise DockerError(f"setup command failed ({cmd}): {tail}")

    def pause(self, task_id: str) -> None:
        self.docker.stop(container_name(task_id))

    def release(self, task_id: str, *, keep: bool) -> None:
        name = container_name(task_id)
        if keep:
            self.docker.stop(name)
        else:
            self.docker.remove(name)


def runtime_for(
    cfg: FactoryConfig, paths: FactoryPaths, on_line: Callable[[str], None] | None = None
) -> HostRuntime | ContainerRuntime:
    if cfg.runtime.mode == "host":
        return HostRuntime()
    return ContainerRuntime(paths, on_line=on_line)
