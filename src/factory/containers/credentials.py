"""LLM credentials for task containers (ADR-3).

- claude: long-lived token from ``claude setup-token`` stored in ``~/.factory/secrets``
  (passed as CLAUDE_CODE_OAUTH_TOKEN), or an interactive login kept in a volume.
- codex: ``~/.codex/auth.json`` imported into the ``factory-cred-codex`` volume, or a
  device-code login inside a container. Token refreshes persist in the volume.
- gemini: GEMINI_API_KEY/GOOGLE_API_KEY passed through from the host environment, or an
  interactive login kept in a volume.
GitHub credentials are never handled here.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from factory.backends.base import ExecResult
from factory.containers.docker import Docker, DockerError
from factory.containers.images import AGENT_UID, CRED_DIRS
from factory.containers.runtime import CLAUDE_TOKEN_FILE, cred_volume
from factory.core.config import FactoryConfig
from factory.core.paths import FactoryPaths

CRED_FILES = {
    "claude": ".credentials.json",
    "codex": "auth.json",
    "gemini": "oauth_creds.json",
}
INTERACTIVE = {
    "claude": ["claude"],  # then /login, then /exit
    "codex": ["codex", "login", "--device-auth"],
    "gemini": ["gemini"],
}
BACKENDS = tuple(CRED_FILES)


@dataclass
class CredStatus:
    backend: str
    ok: bool
    source: str  # human-readable: where the credential comes from, or what's missing


def _volume_has(docker: Docker, image: str, backend: str) -> bool:
    if not docker.volume_exists(cred_volume(backend)):
        return False
    path = f"{CRED_DIRS[backend]}/{CRED_FILES[backend]}"
    res = docker.run(
        "run",
        "--rm",
        "--user",
        f"{AGENT_UID}:{AGENT_UID}",
        "-v",
        f"{cred_volume(backend)}:{CRED_DIRS[backend]}",
        "--entrypoint",
        "test",
        image,
        "-s",
        path,
        check=False,
        timeout=60,
    )
    return res.code == 0


def status(
    backend: str, *, docker: Docker, image: str | None, paths: FactoryPaths, cfg: FactoryConfig
) -> CredStatus:
    passthrough = [k for k in cfg.runtime.env_passthrough if os.environ.get(k)]
    if backend == "claude":
        if "CLAUDE_CODE_OAUTH_TOKEN" in passthrough:
            return CredStatus(backend, True, "CLAUDE_CODE_OAUTH_TOKEN from environment")
        if (paths.secrets / CLAUDE_TOKEN_FILE).exists():
            return CredStatus(backend, True, "token in ~/.factory/secrets (factory login claude)")
    if backend == "gemini":
        keys = [k for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY") if k in passthrough]
        if keys:
            return CredStatus(backend, True, f"{keys[0]} from environment")
    if image and _volume_has(docker, image, backend):
        return CredStatus(backend, True, f"login stored in volume {cred_volume(backend)}")
    return CredStatus(backend, False, f"not configured — run: factory login {backend}")


def save_claude_token(paths: FactoryPaths, token: str) -> Path:
    token = token.strip()
    if not token or any(c.isspace() for c in token):
        raise ValueError("that doesn't look like a token (empty or contains spaces)")
    paths.ensure()
    target = paths.secrets / CLAUDE_TOKEN_FILE
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(token + "\n")
    return target


def import_codex_auth(docker: Docker, image: str, source: Path) -> None:
    """Copy the host's codex auth.json into the credential volume (read-only source mount)."""
    if not source.is_file():
        raise DockerError(
            f"{source} not found — log in with `codex login` first, or use "
            "`factory login codex --device`"
        )
    docker.run(
        "run",
        "--rm",
        "--user",
        f"{AGENT_UID}:{AGENT_UID}",
        "-v",
        f"{source}:/tmp/src-auth.json:ro",
        "-v",
        f"{cred_volume('codex')}:{CRED_DIRS['codex']}",
        "--entrypoint",
        "sh",
        image,
        "-c",
        f"cp /tmp/src-auth.json {CRED_DIRS['codex']}/auth.json && "
        f"chmod 600 {CRED_DIRS['codex']}/auth.json",
        timeout=120,
    )


def interactive_login(docker: Docker, image: str, backend: str) -> int:
    """Run the CLI's own login in a throwaway container attached to the terminal."""
    argv = [
        docker.binary,
        "run",
        "-it",
        "--rm",
        "--user",
        f"{AGENT_UID}:{AGENT_UID}",
        "-v",
        f"{cred_volume(backend)}:{CRED_DIRS[backend]}",
        image,
        *INTERACTIVE[backend],
    ]
    return subprocess.call(argv)


@dataclass
class OneShotExecutor:
    """Executor for `doctor --deep`: each command runs in a fresh throwaway container."""

    docker: Docker
    image: str
    env: dict[str, str]
    workdir: Path
    sandboxed: bool = True

    def agent_path(self, host_path: Path) -> Path:
        return Path("/workspace") / host_path.resolve().relative_to(self.workdir.resolve())

    def run(self, argv: list[str], *, stdin: str | None, cwd: Path, timeout_s: int) -> ExecResult:
        args = [
            self.docker.binary,
            "run",
            "--rm",
            "-i",
            "--user",
            f"{AGENT_UID}:{AGENT_UID}",
            "-v",
            f"{self.workdir.resolve()}:/workspace",
            "-w",
            str(cwd),
        ]
        for backend, path in CRED_DIRS.items():
            args += ["-v", f"{cred_volume(backend)}:{path}"]
        for k in sorted(self.env):
            args += ["-e", k]
        args += [self.image, "timeout", "-k", "5", str(timeout_s), *argv]
        start = time.monotonic()
        try:
            proc = subprocess.run(
                args,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout_s + 60,
                env={**os.environ, **self.env},
            )
        except subprocess.TimeoutExpired:
            return ExecResult(-9, "", "timed out", time.monotonic() - start, timed_out=True)
        return ExecResult(
            proc.returncode,
            proc.stdout,
            proc.stderr,
            time.monotonic() - start,
            timed_out=proc.returncode == 124,
        )


def deep_check(
    backend_name: str, *, docker: Docker, image: str, env: dict[str, str], model: str | None
) -> tuple[bool, str]:
    """Ask the backend for one word inside a container; returns (ok, detail)."""
    from factory.backends.base import AgentRequest, ErrorKind
    from factory.backends.registry import BackendRegistry

    backend = BackendRegistry().get(backend_name)
    with tempfile.TemporaryDirectory(prefix="factory-doctor-") as tmp:
        work = Path(tmp)
        (work / "out").mkdir()
        executor = OneShotExecutor(docker, image, env, work)
        req = AgentRequest(
            role="doctor",
            stage="doctor",
            prompt="Reply with exactly the word OK.",
            workspace=Path("/workspace"),
            out_dir=Path("/workspace/out"),
            writes_code=False,
            model=model,
            timeout_s=180,
            sandboxed=True,
            host_workspace=work,
            host_out_dir=work / "out",
        )
        resp = backend.invoke(req, executor)
    if resp.error is not ErrorKind.NONE:
        tail = (resp.raw.stderr or resp.raw.stdout).strip().splitlines()[-1:] or [""]
        return False, f"{resp.error.value}: {tail[0][:160]}"
    ok = "OK" in resp.final_message.upper()
    return (
        ok,
        f"answered in {resp.raw.seconds:.0f}s"
        if ok
        else f"unexpected reply: {resp.final_message[:80]!r}",
    )
