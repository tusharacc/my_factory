"""Thin wrapper over the ``docker`` CLI (ADR-10).

The CLI is used instead of the Python SDK because it follows Docker Desktop's active
context (socket location) automatically and adds no dependency.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


class DockerError(Exception):
    pass


@dataclass
class Result:
    code: int
    out: str
    err: str


class Docker:
    def __init__(self, binary: str = "docker"):
        self.binary = binary

    # ------------------------------------------------------------------ basics

    def run(
        self, *args: str, check: bool = True, timeout: int = 600, stdin: str | None = None
    ) -> Result:
        try:
            proc = subprocess.run(
                [self.binary, *args], capture_output=True, text=True, timeout=timeout, input=stdin
            )
        except FileNotFoundError as exc:
            raise DockerError("docker CLI not found — install Docker Desktop") from exc
        except subprocess.TimeoutExpired as exc:
            raise DockerError(f"docker {args[0]} timed out after {timeout}s") from exc
        res = Result(proc.returncode, proc.stdout, proc.stderr)
        if check and proc.returncode != 0:
            raise DockerError(f"docker {' '.join(args[:2])} failed: {proc.stderr.strip()[-500:]}")
        return res

    def installed(self) -> bool:
        return shutil.which(self.binary) is not None

    def running(self) -> bool:
        if not self.installed():
            return False
        try:
            return (
                self.run("info", "--format", "{{.ServerVersion}}", check=False, timeout=20).code
                == 0
            )
        except DockerError:
            return False

    def ensure_running(
        self, *, start: bool = True, wait_s: int = 90, on_wait: Callable[[str], None] | None = None
    ) -> None:
        """Make sure the daemon answers; optionally start Docker Desktop (AC-10.9)."""
        if self.running():
            return
        if not self.installed():
            raise DockerError("docker CLI not found — install Docker Desktop")
        if not start:
            raise DockerError("Docker is not running — start Docker Desktop (open -a Docker)")
        if on_wait:
            on_wait("Docker is not running — starting Docker Desktop…")
        subprocess.run(["open", "-a", "Docker"], capture_output=True, check=False)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.running():
                return
            time.sleep(3)
        raise DockerError(f"Docker did not start within {wait_s}s — start Docker Desktop manually")

    # ------------------------------------------------------------------ images

    def image_exists(self, tag: str) -> bool:
        return self.run("image", "inspect", tag, check=False, timeout=30).code == 0

    def build(
        self,
        *,
        context: Path,
        dockerfile: Path,
        tag: str,
        on_line: Callable[[str], None] | None = None,
        timeout: int = 1800,
    ) -> None:
        proc = subprocess.Popen(
            [
                self.binary,
                "build",
                "--progress",
                "plain",
                "-t",
                tag,
                "-f",
                str(dockerfile),
                str(context),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        tail: list[str] = []
        assert proc.stdout is not None
        start = time.monotonic()
        for line in proc.stdout:
            tail = [*tail[-40:], line.rstrip()]
            if on_line:
                on_line(line.rstrip())
            if time.monotonic() - start > timeout:
                proc.kill()
                raise DockerError(f"image build for {tag} timed out")
        if proc.wait() != 0:
            raise DockerError(f"image build for {tag} failed:\n" + "\n".join(tail[-15:]))

    # -------------------------------------------------------------- containers

    def container_state(self, name: str) -> str | None:
        """'running', 'exited', 'created'… or None if it doesn't exist."""
        res = self.run(
            "container", "inspect", "-f", "{{.State.Status}}", name, check=False, timeout=30
        )
        return res.out.strip() if res.code == 0 else None

    def container_label(self, name: str, key: str) -> str | None:
        """A label of an existing container ('' when unset), or None if it doesn't exist."""
        res = self.run(
            "container",
            "inspect",
            "-f",
            f'{{{{index .Config.Labels "{key}"}}}}',
            name,
            check=False,
            timeout=30,
        )
        return res.out.strip() if res.code == 0 else None

    def create(self, args: list[str]) -> str:
        return self.run("create", *args).out.strip()

    def start(self, name: str) -> None:
        self.run("start", name)

    def stop(self, name: str) -> None:
        self.run("stop", "-t", "5", name, check=False)

    def remove(self, name: str) -> None:
        self.run("rm", "-f", name, check=False)

    def list_containers(self, label: str) -> list[str]:
        res = self.run(
            "ps", "-a", "--filter", f"label={label}", "--format", "{{.Names}}", check=False
        )
        return [n for n in res.out.split() if n]

    def volume_exists(self, name: str) -> bool:
        return self.run("volume", "inspect", name, check=False, timeout=30).code == 0
