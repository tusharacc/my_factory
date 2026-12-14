"""Install and remove Archify (design §19.4, ADR-19).

The release tarball is downloaded on the host and checked against a pinned SHA-256; only its
``archify/`` folder is kept. Nothing from it runs on the host: it is copied into the
``factory/archify`` image (the factory toolchain + Chromium), and every run happens in a
container from that image.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
import urllib.request
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from factory.containers.docker import Docker, DockerError
from factory.containers.images import AGENT_UID, ImageBuilder, ImageError, _hash
from factory.extensions import ExtContext, ExtensionError

DOWNLOAD_URL = "https://codeload.github.com/tt-a1i/archify/tar.gz/refs/tags/v{version}"
IMAGE_REPO = "factory/archify"
SKILL_DIR = "/opt/archify"
CHROME = "/opt/archify-chrome"
MANIFEST = "installed.json"
IMAGE_REV = "1"  # bump when the Dockerfile below changes

DOCKERFILE = """FROM {base}
USER root
RUN set -eux; export DEBIAN_FRONTEND=noninteractive; apt-get update; \\
    apt-get install -y --no-install-recommends chromium fonts-liberation fonts-noto-color-emoji; \\
    rm -rf /var/lib/apt/lists/*
COPY --chmod=755 archify-chrome {chrome}
COPY --chown={uid}:{uid} archify {skill}
ENV ARCHIFY_CHROME={chrome} ARCHIFY_UPDATE_CHECK_DISABLED=1 ARCHIFY_UPDATE_NOTICE_DISABLED=1
USER {uid}:{uid}
WORKDIR /out
"""

# Chromium refuses to start its own sandbox as an unprivileged container user; the container
# (no capabilities, no network for analysis) is the sandbox.
CHROME_WRAPPER = '#!/bin/sh\nexec /usr/bin/chromium --no-sandbox --disable-dev-shm-usage "$@"\n'


def release_dir(ctx: ExtContext) -> Path:
    return ctx.home / str(ctx.settings.version)


def manifest(ctx: ExtContext) -> dict[str, str] | None:
    f = ctx.home / MANIFEST
    if not f.exists():
        return None
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def image_tag(ctx: ExtContext, base: str) -> str:
    return f"{IMAGE_REPO}:{_hash(IMAGE_REV, str(ctx.settings.version), ctx.settings.sha256, base)}"


Fetch = Callable[[str, Path], None]


def _fetch(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "my-factory"})
    with urllib.request.urlopen(req, timeout=120) as resp, dest.open("wb") as fh:
        shutil.copyfileobj(resp, fh)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_skill(tarball: Path, dest: Path) -> None:
    """Extract only ``<top>/archify/**`` into ``dest`` (files and folders; no links, no
    absolute or ``..`` paths)."""
    tmp = dest.with_name(dest.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    count = 0
    with tarfile.open(tarball, "r:gz") as tar:
        for member in tar.getmembers():
            parts = PurePosixPath(member.name).parts
            if len(parts) < 3 or parts[1] != "archify":
                continue
            rel = PurePosixPath(*parts[2:])
            if rel.is_absolute() or ".." in rel.parts:
                raise ExtensionError(f"unsafe path in the Archify release: {member.name}")
            if not (member.isfile() or member.isdir()):
                continue  # links and devices are never needed
            target = tmp / rel
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            assert src is not None
            with src, target.open("wb") as fh:
                shutil.copyfileobj(src, fh)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)
            count += 1
    if not (tmp / "SKILL.md").is_file() or not (tmp / "bin" / "archify.mjs").is_file():
        shutil.rmtree(tmp, ignore_errors=True)
        raise ExtensionError("the download doesn't contain archify/SKILL.md and bin/archify.mjs")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)


def install(ctx: ExtContext, docker: Docker, fetch: Fetch = _fetch) -> str:
    """Download (once), verify, extract and build the image. Returns the image tag."""
    version, expected = str(ctx.settings.version), str(ctx.settings.sha256).lower()
    skill = release_dir(ctx) / "archify"
    if not (skill / "SKILL.md").is_file():
        ctx.home.mkdir(parents=True, exist_ok=True)
        tarball = ctx.home / f"archify-{version}.tar.gz"
        url = DOWNLOAD_URL.format(version=version)
        ctx.say(f"downloading Archify {version} from {url}")
        try:
            fetch(url, tarball)
        except OSError as exc:
            tarball.unlink(missing_ok=True)
            raise ExtensionError(f"download failed: {exc}") from exc
        actual = sha256_of(tarball)
        if actual != expected:
            tarball.unlink(missing_ok=True)
            raise ExtensionError(
                f"checksum mismatch for Archify {version}: expected {expected}, got {actual}. "
                "Nothing was installed."
            )
        ctx.say("checksum OK; extracting the skill")
        extract_skill(tarball, skill)
        tarball.unlink(missing_ok=True)
    tag = build_image(ctx, docker)
    (ctx.home / MANIFEST).write_text(
        json.dumps({"version": version, "sha256": expected, "image": tag}, indent=2) + "\n",
        encoding="utf-8",
    )
    return tag


def build_image(ctx: ExtContext, docker: Docker) -> str:
    try:
        docker.ensure_running(on_wait=ctx.say)
        builder = ImageBuilder(docker, ctx.paths.home / "images")
        base = builder.toolchain_image(ctx.cfg, on_line=ctx.say)
    except (DockerError, ImageError) as exc:
        raise ExtensionError(str(exc)) from exc
    tag = image_tag(ctx, base)
    if docker.image_exists(tag):
        return tag
    build = ctx.home / "image"
    shutil.rmtree(build, ignore_errors=True)
    build.mkdir(parents=True)
    shutil.copytree(release_dir(ctx) / "archify", build / "archify")
    (build / "archify-chrome").write_text(CHROME_WRAPPER, encoding="utf-8")
    dockerfile = build / "Dockerfile"
    dockerfile.write_text(
        DOCKERFILE.format(base=base, chrome=CHROME, skill=SKILL_DIR, uid=AGENT_UID),
        encoding="utf-8",
    )
    ctx.say(f"building {tag} (toolchain + Chromium + Archify); this takes a few minutes once")
    log = ctx.paths.home / "images" / (tag.replace("/", "_").replace(":", "_") + ".build.log")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("", encoding="utf-8")

    def write(line: str) -> None:
        with log.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    try:
        docker.build(context=build, dockerfile=dockerfile, tag=tag, on_line=write)
    except DockerError as exc:
        raise ExtensionError(f"{exc}\n(full log: {log})") from exc
    finally:
        shutil.rmtree(build, ignore_errors=True)
    return tag


def remove(ctx: ExtContext, docker: Docker, outputs: Path | None) -> list[str]:
    """Delete the release, the images and (unless ``outputs`` is None) every output."""
    removed: list[str] = []
    if docker.running():
        res = docker.run(
            "image", "ls", IMAGE_REPO, "--format", "{{.Repository}}:{{.Tag}}", check=False
        )
        for tag in res.out.split():
            docker.run("image", "rm", "-f", tag, check=False)
            removed.append(f"image {tag}")
        for name in docker.list_containers("factory.ext=archify"):
            docker.remove(name)
            removed.append(f"container {name}")
    if ctx.home.exists():
        shutil.rmtree(ctx.home)
        removed.append(str(ctx.home))
    if outputs is not None and outputs.exists():
        shutil.rmtree(outputs)
        removed.append(str(outputs))
    return removed
