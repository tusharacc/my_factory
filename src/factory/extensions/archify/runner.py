"""Archify runs (design §19.4): code analysis (no LLM, no network) and an architecture diagram
written by an agent following Archify's skill. Both read an immutable copy of the default
branch's newest commit and write to ``~/.factory/archify/<project>/<commit>/<run>/``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections import Counter
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from jinja2 import Environment, StrictUndefined

from factory.backends.base import AgentRequest, ErrorKind
from factory.backends.registry import BackendRegistry, BackendUnavailable
from factory.containers.docker import Docker, DockerError
from factory.containers.images import AGENT_UID
from factory.containers.network import Egress
from factory.containers.runtime import ContainerRuntime, DockerExecutor, TaskEnv, credentials_env
from factory.core.config import Role
from factory.core.models import Invocation
from factory.extensions import ExtContext, ExtensionError, ProjectInfo, Run
from factory.git.repo import GitError, default_branch, git
from factory.git.snapshot import refresh
from factory.metering import candidates, over_cap
from factory.pipeline.engine import _backend_env, _model_name, error_detail
from factory.redact import redact

from .install import SKILL_DIR, manifest

RUN_FILE = "run.json"
LOG_FILE = "run.log"
SOURCES = PurePosixPath("/src")


def repo_mount(project: ProjectInfo) -> Path:
    """Where the copy is mounted: Archify names its pages after this folder, so it is the
    project's name (``/src/my_factory``), not a generic ``/workspace``."""
    name = re.sub(r"[^\w.-]+", "-", project.name).strip(".-") or project.id
    return Path(str(SOURCES / name))


OUT = Path("/out")

# Archify's adapters, by file extension
LANGUAGES = {
    ".py": "py",
    ".ts": "ts",
    ".tsx": "ts",
    ".js": "ts",
    ".jsx": "ts",
    ".mjs": "ts",
    ".cjs": "ts",
    ".java": "java",
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
}
LANGUAGE_NAMES = {
    "py": "Python",
    "ts": "JavaScript/TypeScript",
    "java": "Java",
    "go": "Go",
    "rust": "Rust",
    "c": "C",
    "cpp": "C++",
}
MIN_FILES = 5


def languages(repo: Path) -> list[str]:
    """Archify languages in ``repo``'s tracked files, most files first (at least MIN_FILES)."""
    out = git("ls-files", "-z", cwd=repo, strip=False, check=False)
    counts = Counter(
        LANGUAGES[s]
        for f in out.split("\0")
        if f and (s := PurePosixPath(f).suffix.lower()) in LANGUAGES
    )
    return [lang for lang, n in counts.most_common() if n >= MIN_FILES]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _write_run(folder: Path, run: Run) -> Run:
    (folder / RUN_FILE).write_text(run.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return run


def origin_url(project: ProjectInfo) -> str:
    """The URL the copy's ``origin`` gets: Archify's repository evidence wants a
    credential-free HTTP(S) or SSH URL that matches ``origin``, never a local path. The
    project's own remote when it has one, else a name that can't resolve."""
    remote = (project.remote or "").strip()
    if remote.startswith(("https://", "http://")):
        url = urlsplit(remote)
        host = url.hostname or ""
        netloc = f"{host}:{url.port}" if url.port else host
        return urlunsplit((url.scheme, netloc, url.path, "", ""))
    if remote.startswith("ssh://") or re.fullmatch(r"[\w.-]+@[\w.-]+:[^\s]+", remote):
        return remote
    return f"https://local.invalid/{project.id}.git"


def _checkout(ctx: ExtContext, project: ProjectInfo, work: Path) -> str:
    """An immutable copy of the default branch's newest commit at ``work``; returns it.
    Its ``origin`` is :func:`origin_url`, never the snapshot's path."""
    branch = project.branch or default_branch(project.path)
    try:
        snap = refresh(ctx.paths, project.id, project.path, branch)
        shutil.rmtree(work, ignore_errors=True)
        work.parent.mkdir(parents=True, exist_ok=True)
        git(
            "clone",
            "--quiet",
            "--local",
            "--no-checkout",
            str(snap.path),
            str(work),
            cwd=work.parent,
        )
        git("checkout", "--quiet", "--detach", snap.commit, cwd=work)
        git("remote", "set-url", "origin", origin_url(project), cwd=work)
    except GitError as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise ExtensionError(str(exc)) from exc
    return snap.commit


def _image(ctx: ExtContext, docker: Docker) -> str:
    info = manifest(ctx)
    if not info or not info.get("image"):
        raise ExtensionError("Archify isn't installed: run `factory ext install archify`")
    try:
        docker.ensure_running(on_wait=ctx.say)
    except DockerError as exc:
        raise ExtensionError(str(exc)) from exc
    if not docker.image_exists(info["image"]):
        raise ExtensionError(
            f"the Archify image {info['image']} is missing: run `factory ext install archify`"
        )
    return info["image"]


def _locked_down(ctx: ExtContext, name: str) -> list[str]:
    lim = ctx.cfg.limits.container
    return [
        "--name",
        name,
        "--label",
        "factory.ext=archify",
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
        "--shm-size",
        "512m",
    ]


def prune(root: Path, keep: int) -> None:
    """Keep the newest ``keep`` commit folders (by their newest run)."""
    commits = [d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")]

    def newest(d: Path) -> float:
        times = [f.stat().st_mtime for f in d.glob(f"*/{RUN_FILE}")]
        return max(times, default=d.stat().st_mtime)

    for old in sorted(commits, key=newest, reverse=True)[keep:]:
        shutil.rmtree(old, ignore_errors=True)


def list_runs(root: Path) -> list[Run]:
    runs: list[Run] = []
    for f in root.glob(f"*/*/{RUN_FILE}"):
        try:
            runs.append(Run.model_validate_json(f.read_text(encoding="utf-8")))
        except ValueError:
            continue
    return sorted(runs, key=lambda r: r.at or "", reverse=True)


# --------------------------------------------------------------- analysis


def analysis(
    ctx: ExtContext, project: ProjectInfo, root: Path, language: str | None, docker: Docker
) -> Run:
    image = _image(ctx, docker)
    langs = languages(project.path)
    lang = language or (langs[0] if langs else None)
    if lang is None:
        raise ExtensionError(
            "no language Archify can analyse was found (Python, JS/TS, Java, Go, Rust, C, C++)"
        )
    if lang not in LANGUAGE_NAMES:
        raise ExtensionError(f"unknown language {lang!r}; use one of {', '.join(LANGUAGE_NAMES)}")
    work = root / ".work"
    commit = _checkout(ctx, project, work)
    folder = root / commit[:12] / f"analysis-{lang}"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    title = f"Code analysis ({LANGUAGE_NAMES[lang]})"
    run_id = f"{commit[:12]}/analysis-{lang}"
    ctx.say(f"analysing {project.name} @ {commit[:12]} ({LANGUAGE_NAMES[lang]}), no network")
    args = [
        "run",
        "--rm",
        *_locked_down(ctx, f"factory-archify-{project.id}"),
        "--network",
        "none",
        "-v",
        f"{work.resolve()}:{repo_mount(project)}:ro",
        "-v",
        f"{folder.resolve()}:{OUT}",
        "-w",
        str(OUT),
        image,
        "node",
        f"{SKILL_DIR}/bin/archify.mjs",
        "code-analysis",
        "prepare",
        str(repo_mount(project)),
        "--out",
        str(OUT),
        "--language",
        lang,
    ]
    timeout = int(ctx.settings.analysis_timeout_minutes) * 60
    started = datetime.now(UTC)
    try:
        res = docker.run(*args, check=False, timeout=timeout)
        code, out, err = res.code, res.out, res.err
    except DockerError as exc:
        docker.remove(f"factory-archify-{project.id}")
        code, out, err = -9, "", str(exc)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    seconds = (datetime.now(UTC) - started).total_seconds()
    (folder / LOG_FILE).write_text(
        redact(f"# exit={code} seconds={seconds:.0f}\n## stdout\n{out}\n## stderr\n{err}\n"),
        encoding="utf-8",
    )
    html = folder / "analysis" / "repo.analysis.html"
    ok = code == 0 and html.is_file()
    message = (
        _receipt_summary(out)
        if ok
        else (_diagnostic(out) or error_detail(err or out) or f"exit code {code}")
    )
    run = Run(
        id=run_id,
        title=title,
        status="ok" if ok else "failed",
        at=_now(),
        commit=commit,
        message=message[:500],
        path=f"{run_id}/analysis/repo.analysis.html" if ok else None,
        log=f"{run_id}/{LOG_FILE}",
    )
    _write_run(folder, run)
    prune(root, int(ctx.settings.keep))
    return run


def _receipt(stdout: str) -> dict[str, Any]:
    """Archify's JSON receipt: the last JSON object on stdout."""
    start = stdout.find("{")
    while start >= 0:
        try:
            data = json.loads(stdout[start:])
        except ValueError:
            start = stdout.find("{", start + 1)
            continue
        return data if isinstance(data, dict) else {}
    return {}


def _diagnostic(stdout: str) -> str:
    """The first error diagnostic of a receipt, first line only."""
    for d in _receipt(stdout).get("diagnostics") or []:
        if isinstance(d, dict) and d.get("message"):
            return f"{d.get('code', 'error')}: {str(d['message']).splitlines()[0]}"
    return ""


def _receipt_summary(stdout: str) -> str:
    """E.g. "62 files analysed · 14 findings: 2 warnings, 12 info"."""
    summary = _receipt(stdout).get("summary")
    if not isinstance(summary, dict):
        return "analysis ready"
    counts = summary.get("counts") or {}
    files = ((summary.get("coverage") or {}).get("files") or {}).get("analyzed")
    parts = []
    if isinstance(files, int):
        parts.append(f"{files} files analysed")
    if isinstance(counts.get("findings"), int):
        kinds = [
            f"{counts[k]} {k if counts[k] == 1 or k == 'info' else k + 's'}"
            for k in ("error", "warning", "info")
            if counts.get(k)
        ]
        parts.append(f"{counts['findings']} findings" + (f": {', '.join(kinds)}" if kinds else ""))
    return " · ".join(parts) or "analysis ready"


# ---------------------------------------------------------------- diagram


def render_prompt(**context: str) -> str:
    template = (files("factory.extensions.archify") / "prompt.md").read_text(encoding="utf-8")
    env = Environment(undefined=StrictUndefined, keep_trailing_newline=True, autoescape=False)
    return env.from_string(template).render(**context)


def diagram(
    ctx: ExtContext,
    project: ProjectInfo,
    root: Path,
    docker: Docker,
    backends: BackendRegistry,
) -> Run:
    image = _image(ctx, docker)
    work = root / ".work"
    commit = _checkout(ctx, project, work)
    folder = root / commit[:12] / "architecture"
    shutil.rmtree(folder, ignore_errors=True)
    (folder / ".agent").mkdir(parents=True)
    run_id = f"{commit[:12]}/architecture"
    name = f"factory-archify-{project.id}"
    mounts = {work: repo_mount(project), folder: OUT}
    env = TaskEnv(
        f"archify-{project.id}", project.id, project.path, project.stack, work, folder, ctx.cfg
    )
    exec_env = credentials_env(ctx.paths, ctx.cfg)
    if ctx.cfg.network.mode == "restricted":
        exec_env.update(Egress(ctx.paths, docker).ensure(project.id, ctx.cfg))
    args = ContainerRuntime(ctx.paths, docker).create_args(
        env, name, image, mounts, readonly=frozenset({work}), labels={"factory.ext": "archify"}
    )
    ctx.say(f"drawing the architecture of {project.name} @ {commit[:12]} (an LLM agent)")
    docker.remove(name)
    problems: list[str] = []
    started = datetime.now(UTC)
    log_lines: list[str] = []
    try:
        docker.create(args)
        docker.start(name)
        executor = DockerExecutor(docker, name, mounts, exec_env)
        prompt = render_prompt(
            project=project.name,
            repo=str(repo_mount(project)),
            commit=commit[:12],
            origin=origin_url(project),
            skill=SKILL_DIR,
            out=str(OUT),
        )
        answer = _agent(ctx, executor, folder, prompt, backends, problems, log_lines)
    except DockerError as exc:
        answer = None
        problems.append(str(exc))
    finally:
        docker.remove(name)
        shutil.rmtree(work, ignore_errors=True)
    seconds = (datetime.now(UTC) - started).total_seconds()
    (folder / LOG_FILE).write_text(
        redact(f"# seconds={seconds:.0f}\n" + "\n".join(log_lines)), encoding="utf-8"
    )
    os.chmod(folder / LOG_FILE, 0o600)
    html = folder / "architecture.html"
    ok = html.is_file()
    if ok:
        message = _plain(answer or "") or "diagram ready"
    else:
        message = "; ".join(problems) or (answer or "the agent didn't produce architecture.html")
    run = Run(
        id=run_id,
        title="Architecture diagram",
        status="ok" if ok else "failed",
        at=_now(),
        commit=commit,
        message=_clip(message, 800),
        path=f"{run_id}/architecture.html" if ok else None,
        log=f"{run_id}/{LOG_FILE}",
    )
    _write_run(folder, run)
    prune(root, int(ctx.settings.keep))
    return run


def _clip(text: str, limit: int) -> str:
    """At most ``limit`` characters, ending at a sentence (or word) when it has to cut."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    end = cut.rfind(". ")
    if end > limit // 2:
        return cut[: end + 1]
    return cut.rsplit(" ", 1)[0] + "…"


def _plain(text: str) -> str:
    """The agent's summary without links to its sandbox paths (they mean nothing here)."""
    text = re.sub(r"\[([^\]]*)\]\((?:sandbox:|/out/)[^)]*\)", r"\1", text)
    text = re.sub(r"\s*\((?:sandbox:)?/out/[^)\s]*\)", "", text)
    return " ".join(text.split())


def _agent(
    ctx: ExtContext,
    executor: DockerExecutor,
    folder: Path,
    prompt: str,
    backends: BackendRegistry,
    problems: list[str],
    log_lines: list[str],
) -> str | None:
    """The first ``roles.chat`` backend under its cap that produces architecture.html."""
    with ctx.db.session() as s:
        usable = []
        for choice in candidates(ctx.cfg, Role.CHAT):
            if over_cap(s, ctx.cfg, choice.backend):
                problems.append(f"{choice.backend}: over its daily cap")
            else:
                usable.append(choice)
    for choice in usable:
        try:
            backend = backends.get(choice.backend)
        except BackendUnavailable as exc:
            problems.append(f"{choice.backend}: {exc}")
            continue
        model = _model_name(ctx.cfg, choice.backend)
        req = AgentRequest(
            role=Role.CHAT.value,
            stage="archify",
            prompt=prompt,
            workspace=OUT,
            out_dir=OUT / ".agent",
            host_workspace=folder,
            host_out_dir=folder / ".agent",
            writes_code=True,
            model=model,
            timeout_s=int(ctx.settings.diagram_timeout_minutes) * 60,
            sandboxed=True,
            env=_backend_env(ctx.cfg, choice.backend, True),
        )
        ctx.say(f"  {choice.backend} is working on it")
        resp = backend.invoke(req, executor)
        raw = resp.raw
        log_lines.append(
            f"$ {' '.join(backend.command(req))}\n# exit={raw.exit_code} "
            f"seconds={raw.seconds:.1f} timed_out={raw.timed_out}\n"
            f"## stdout\n{raw.stdout}\n## stderr\n{raw.stderr}\n"
        )
        with ctx.db.session() as s:
            s.add(
                Invocation(
                    purpose="archify",
                    backend=choice.backend,
                    model=model,
                    exit_code=raw.exit_code,
                    seconds=raw.seconds,
                    fallback=choice.fallback,
                )
            )
        if resp.error is ErrorKind.NONE and (folder / "architecture.html").is_file():
            return resp.final_message
        detail = error_detail(raw.stderr or raw.stdout)[:200]
        kind = resp.error.value if resp.error is not ErrorKind.NONE else "no architecture.html"
        problems.append(f"{choice.backend}: {kind}{f' ({detail})' if detail else ''}")
    return None
