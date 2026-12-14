"""The Archify extension (design §19.4) with a fake Docker, a fake download and fake agents."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from factory import extensions as exts
from factory.backends.base import ErrorKind
from factory.cli.app import app as cli_app
from factory.containers.docker import Docker, Result
from factory.core.config import load_config
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.core.projects import register
from factory.extensions import ProjectInfo, signing
from factory.extensions.archify import Archify
from factory.extensions.archify import install as inst
from factory.extensions.archify import runner as arun
from factory.extensions.jobs import ExtJobs, job_lock, run_action
from tests.conftest import sh
from tests.integration.test_engine import Fakes, step
from tests.integration.test_server import Harness

HTML = "<!doctype html><title>archify</title><script>1</script>"


class FakeDocker(Docker):
    """Records calls; `run` acts like Archify's code analysis writing into /out."""

    def __init__(self) -> None:
        super().__init__("docker")
        self.calls: list[tuple[str, ...]] = []
        self.images: set[str] = set()
        self.analysis_code = 0

    def running(self) -> bool:
        return True

    def ensure_running(self, **_: Any) -> None:
        return None

    def image_exists(self, tag: str) -> bool:
        return tag in self.images

    def build(self, *, context: Path, dockerfile: Path, tag: str, **_: Any) -> None:
        self.calls.append(("build", tag, dockerfile.read_text()))
        if tag.startswith("factory/archify:"):
            assert (context / "archify" / "SKILL.md").is_file()
        self.images.add(tag)

    def run(self, *args: str, check: bool = True, timeout: int = 600, stdin: Any = None) -> Result:
        self.calls.append(args)
        if args[:2] == ("run", "--rm"):
            out = Path(next(a.split(":")[0] for a in args if a.endswith(":/out")))
            if self.analysis_code == 0:
                (out / "analysis").mkdir(parents=True)
                (out / "analysis" / "repo.analysis.html").write_text(HTML)
                receipt = {
                    "status": "ok",
                    "summary": {
                        "counts": {"findings": 3, "error": 0, "warning": 1, "info": 2},
                        "coverage": {"files": {"analyzed": 7}},
                    },
                }
                return Result(0, "progress…\n" + json.dumps(receipt), "")
            diag = {"code": "analysis/prepare-failed", "message": "adapter crashed\nUsage: …"}
            return Result(self.analysis_code, json.dumps({"diagnostics": [diag]}), "")
        if args[:2] == ("image", "ls"):
            return Result(0, "\n".join(sorted(self.images)), "")
        return Result(0, "", "")

    def create(self, args: list[str]) -> str:
        self.calls.append(("create", *args))
        return "id"

    def start(self, name: str) -> None:
        self.calls.append(("start", name))

    def remove(self, name: str) -> None:
        self.calls.append(("rm", name))

    def list_containers(self, label: str) -> list[str]:
        return []


def serve(data: bytes) -> inst.Fetch:
    def fetch(url: str, dest: Path) -> None:
        dest.write_bytes(data)

    return fetch


def release_tarball(*, evil: bool = False) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:

        def add(name: str, data: bytes = b"x", mode: int = 0o644) -> None:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))

        add("archify-3.3.5/README.md")
        add("archify-3.3.5/archify/SKILL.md", b"---\nname: archify\n---\n")
        add("archify-3.3.5/archify/bin/archify.mjs", b"console.log(1)", 0o755)
        link = tarfile.TarInfo("archify-3.3.5/archify/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
        if evil:
            add("archify-3.3.5/archify/../../escape.txt")
    return buf.getvalue()


@pytest.fixture
def tarball() -> bytes:
    return release_tarball()


def configure(home: FactoryPaths, data: bytes, **settings: Any) -> None:
    home.ensure()
    sha = hashlib.sha256(data).hexdigest()
    s = {"sha256": sha, **settings}
    home.config_file.write_text(
        "runtime: {mode: host}\n"
        f"extensions: {{archify: {{enabled: true, settings: {json.dumps(s)}}}}}\n"
    )


@pytest.fixture
def ext(home: FactoryPaths, tarball: bytes, monkeypatch: pytest.MonkeyPatch) -> Iterator[Archify]:
    configure(home, tarball)
    fakes = Fakes()
    a = Archify(docker=FakeDocker(), backends=fakes.registry())
    a.fakes = fakes  # type: ignore[attr-defined]
    a.fetch = serve(tarball)
    monkeypatch.setattr("factory.extensions.archify.extension", a)
    yield a


def ctx_of(home: FactoryPaths, db: Database) -> exts.ExtContext:
    return exts.context_for(exts.load("archify"), home, db, load_config(home))


def project(db: Database, repo: Path) -> ProjectInfo:
    with db.session() as s:
        return ProjectInfo.of(register(s, repo)[0])


def py_repo(repo: Path) -> Path:
    for i in range(6):
        (repo / f"m{i}.py").write_text(f"x = {i}\n")
    for i in range(5):
        (repo / f"ui{i}.ts").write_text("export {}\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "--quiet", "-m", "code", cwd=repo)
    return repo


# ----------------------------------------------------------------- install


def test_install_verifies_extracts_and_builds(
    home: FactoryPaths, db: Database, ext: Archify
) -> None:
    ctx = ctx_of(home, db)
    assert not ext.installed(ctx)
    ext.install(ctx, None)
    skill = home.home / "extensions" / "archify" / "3.3.5" / "archify"
    assert (skill / "SKILL.md").is_file() and (skill / "bin" / "archify.mjs").stat().st_mode & 0o100
    assert not (skill / "link").exists() and not (skill.parent / "README.md").exists()
    assert not list((home.home / "extensions" / "archify").glob("*.tar.gz"))
    calls = ext.docker.calls  # type: ignore[attr-defined]
    build = next(c for c in calls if c[0] == "build" and c[1].startswith("factory/archify:"))
    assert "FROM factory/toolchain:" in build[2]
    assert "chromium" in build[2] and "ARCHIFY_UPDATE_CHECK_DISABLED=1" in build[2]
    assert "USER 1000:1000" in build[2]
    assert ext.installed(ctx)
    # a second install neither downloads nor rebuilds
    ext.fetch = lambda url, dest: pytest.fail("downloaded again")
    n = len(ext.docker.calls)  # type: ignore[attr-defined]
    ext.install(ctx, None)
    assert not any(c[0] == "build" for c in ext.docker.calls[n:])  # type: ignore[attr-defined]


def test_checksum_mismatch_installs_nothing(home: FactoryPaths, db: Database, ext: Archify) -> None:
    ext.fetch = serve(b"tampered")
    ctx = ctx_of(home, db)
    with pytest.raises(exts.ExtensionError, match="checksum mismatch"):
        ext.install(ctx, None)
    assert not list((home.home / "extensions" / "archify").rglob("*.md"))
    assert not ext.installed(ctx)


def test_unsafe_paths_are_refused(home: FactoryPaths, db: Database, ext: Archify) -> None:
    evil = release_tarball(evil=True)
    configure(home, evil)
    ext.fetch = serve(evil)
    with pytest.raises(exts.ExtensionError, match="unsafe path"):
        ext.install(ctx_of(home, db), None)
    assert not (home.home / "escape.txt").exists()


def test_other_release_needs_its_checksum(home: FactoryPaths, db: Database, ext: Archify) -> None:
    with pytest.raises(exts.ExtensionError, match="sha256"):
        ext.install(ctx_of(home, db), "9.9.9")


def test_remove_deletes_everything(home: FactoryPaths, db: Database, ext: Archify) -> None:
    ctx = ctx_of(home, db)
    ext.install(ctx, None)
    (home.home / "archify" / "p1").mkdir(parents=True)
    ext.remove(ctx, keep_outputs=False)
    assert not (home.home / "extensions" / "archify").exists()
    assert not (home.home / "archify").exists()
    assert any(c[:2] == ("image", "rm") for c in ext.docker.calls)  # type: ignore[attr-defined]


# -------------------------------------------------------------------- runs


def test_languages_by_file_count(local_repo: Path) -> None:
    assert arun.languages(py_repo(local_repo)) == ["py", "ts"]


def test_analysis_runs_offline_on_an_immutable_copy(
    home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    py_repo(local_repo)
    ctx = ctx_of(home, db)
    ext.install(ctx, None)
    info = project(db, local_repo)
    (local_repo / "m0.py").write_text("uncommitted\n")

    run = ext.run(ctx, info, "analysis", {})

    head = sh("git", "rev-parse", "HEAD", cwd=local_repo)
    assert run.status == "ok" and run.commit == head and run.title == "Code analysis (Python)"
    assert run.path == f"{head[:12]}/analysis-py/analysis/repo.analysis.html"
    assert run.message == "7 files analysed · 3 findings: 1 warning, 2 info"
    call = next(c for c in ext.docker.calls if c[:2] == ("run", "--rm"))  # type: ignore[attr-defined]
    joined = " ".join(call)
    assert "--network none" in joined and f":/src/{local_repo.name}:ro" in joined
    assert "--cap-drop ALL" in joined and joined.endswith("--language py")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in joined and "factory-cred" not in joined
    out = home.home / "archify" / info.id
    assert not (out / ".work").exists()  # the copy is gone afterwards
    assert [r.id for r in arun.list_runs(out)] == [run.id]

    ts = ext.run(ctx, info, "analysis", {"language": "ts"})
    assert ts.title == "Code analysis (JavaScript/TypeScript)"
    with pytest.raises(exts.ExtensionError, match="unknown language"):
        ext.run(ctx, info, "analysis", {"language": "cobol"})


def test_failed_analysis_is_recorded(
    home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    py_repo(local_repo)
    ctx = ctx_of(home, db)
    ext.install(ctx, None)
    ext.docker.analysis_code = 1  # type: ignore[attr-defined]
    run = ext.run(ctx, project(db, local_repo), "analysis", {})
    assert run.status == "failed" and run.path is None
    assert run.message == "analysis/prepare-failed: adapter crashed"
    assert run.log and run.log.endswith("run.log")


def test_runs_need_an_install(
    home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    with pytest.raises(exts.ExtensionError, match="factory ext install archify"):
        ext.run(ctx_of(home, db), project(db, py_repo(local_repo)), "analysis", {})


def test_diagram_is_drawn_by_an_agent_in_the_archify_image(
    home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    py_repo(local_repo)
    ctx = ctx_of(home, db)
    ext.install(ctx, None)
    fakes: Fakes = ext.fakes  # type: ignore[attr-defined]
    fakes.claude.script["chat"] = [step(error=ErrorKind.RATE_LIMIT, stderr="usage limit")]
    fakes.codex.script["chat"] = [
        step(files={"architecture.html": HTML}, message="Finalize passed; 6 components.")
    ]

    run = ext.run(ctx, project(db, local_repo), "diagram", {})

    assert run.status == "ok" and run.message == "Finalize passed; 6 components."
    assert run.path and run.path.endswith("/architecture/architecture.html")
    req = fakes.codex.calls[0]
    assert req.stage == "archify" and req.sandboxed and str(req.workspace) == "/out"
    assert (
        "/opt/archify/SKILL.md" in req.prompt
        and f"--repo-root /src/{local_repo.name}" in req.prompt
    )
    assert "https://local.invalid/" in req.prompt  # the origin Archify's evidence must cite
    create = next(c for c in ext.docker.calls if c[0] == "create")  # type: ignore[attr-defined]
    joined = " ".join(create)
    assert f":/src/{local_repo.name}:ro" in joined and "factory.ext=archify" in joined
    assert "factory.task" not in joined
    assert ext.docker.calls[-1][0] == "rm"  # type: ignore[attr-defined]


def test_diagram_without_output_fails(
    home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    py_repo(local_repo)
    ctx = ctx_of(home, db)
    ext.install(ctx, None)
    run = ext.run(ctx, project(db, local_repo), "diagram", {})
    assert run.status == "failed"
    assert "claude: no architecture.html" in run.message


def test_only_the_newest_commits_are_kept(tmp_path: Path) -> None:
    for i, name in enumerate(["a", "b", "c"]):
        d = tmp_path / name / "analysis-py"
        d.mkdir(parents=True)
        (d / "run.json").write_text("{}")
        t = time.time() - 100 + i
        import os

        os.utime(d / "run.json", (t, t))
    arun.prune(tmp_path, 2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b", "c"]


def test_view_offers_language_choice(
    home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    ctx = ctx_of(home, db)
    info = project(db, py_repo(local_repo))
    assert not ext.view(ctx, info).ready
    ext.install(ctx, None)
    view = ext.view(ctx, info)
    assert view.ready and [a.id for a in view.actions] == ["analysis", "diagram"]
    assert view.actions[0].options == {"language": ["py", "ts"]}


# -------------------------------------------------------------- jobs + API


def test_jobs_report_events_and_one_at_a_time(
    home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    from sqlalchemy import select

    from factory.core.models import Event

    ext.install(ctx_of(home, db), None)
    info = project(db, py_repo(local_repo))
    run = run_action(db, home, "archify", info.id, "analysis", {})
    with job_lock(home, "archify", info.id), pytest.raises(exts.ExtensionError, match="already"):
        run_action(db, home, "archify", info.id, "analysis", {})
    with pytest.raises(exts.ExtensionError, match="unknown project"):
        run_action(db, home, "archify", "nope", "analysis", {})
    with db.session() as s:
        types = [e.type for e in s.scalars(select(Event).order_by(Event.id))]
        finished = [e for e in s.scalars(select(Event)) if e.type == "ext.archify.finished"]
    assert types == [
        "ext.archify.started",
        "ext.archify.finished",
        "ext.archify.failed",
        "ext.archify.failed",
    ]
    assert finished[0].payload["run"]["id"] == run.id

    jobs = ExtJobs(db, home)
    fut = jobs.submit("archify", info.id, "analysis", {})
    with pytest.raises(exts.ExtensionError):
        jobs.submit("archify", info.id, "analysis", {})
    assert fut.result(10) is not None and jobs.running("archify", info.id) is None
    jobs.shutdown(wait=True)


@pytest.fixture
def h(home: FactoryPaths, db: Database, fake_github: Any, ext: Archify) -> Iterator[Harness]:
    harness = Harness(home, db, fake_github)
    yield harness
    harness.runner.shutdown()
    harness.app.state.ext_jobs.shutdown(wait=True)


def test_api_view_action_and_sandboxed_files(
    h: Harness, home: FactoryPaths, db: Database, ext: Archify, local_repo: Path
) -> None:
    ext.install(ctx_of(home, db), None)
    p = h.post("/api/projects", {"path": str(py_repo(local_repo))}, code=201)
    assert h.get("/api/extensions") == [
        {
            "name": "archify",
            "title": "Architecture",
            "description": ext.description,
            "enabled": True,
        }
    ]
    view = h.get(f"/api/ext/archify/projects/{p['id']}")
    assert view["ready"] and view["runs"] == [] and view["running"] is None

    h.post(
        f"/api/ext/archify/projects/{p['id']}/actions/analysis",
        {"options": {"language": "py"}},
        code=202,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        view = h.get(f"/api/ext/archify/projects/{p['id']}")
        if view["runs"] and view["running"] is None:
            break
        time.sleep(0.05)
    run = view["runs"][0]
    assert run["status"] == "ok" and run["url"].startswith("/x/archify/")

    page = h.client.get(run["url"])
    assert page.status_code == 200 and page.text == HTML
    csp = page.headers["content-security-policy"]
    assert "sandbox allow-scripts" in csp and "connect-src 'none'" in csp
    assert "allow-same-origin" not in csp
    log = h.client.get(run["log_url"])
    assert log.status_code == 200 and log.headers["content-type"].startswith("text/plain")

    # the same signature covers the run's other files, but nothing else
    prefix, _, _ = run["url"].rpartition("/analysis/")
    assert h.client.get(prefix + "/run.json").status_code == 404
    for evil in ("/../../../../secrets/server.token", "/%2e%2e/%2e%2e/%2e%2e/secrets/server.token"):
        r = h.client.get(prefix + evil)
        assert r.status_code in (403, 404) and h.token not in r.text
    other = run["url"].replace("/analysis-py/", "/architecture/")
    assert h.client.get(other).status_code == 403
    sig = run["url"].split("/")[3]
    assert h.client.get(run["url"].replace(sig, "1." + "0" * 32)).status_code == 403
    no_token = h.client.get(run["url"], headers={"X-Factory-Token": ""})
    assert no_token.status_code == 200  # the link itself is the credential, not the API token

    h.post(f"/api/ext/archify/projects/{p['id']}/actions/nope", {}, code=404)


def test_api_when_off(h: Harness, home: FactoryPaths, local_repo: Path) -> None:
    home.config_file.write_text("runtime: {mode: host}\n")
    p = h.post("/api/projects", {"path": str(local_repo)}, code=201)
    assert h.client.get(f"/api/ext/archify/projects/{p['id']}").status_code == 404
    assert h.get("/api/extensions")[0]["enabled"] is False
    sig = signing.sign(home, f"archify/{p['id']}/abc/analysis-py")
    url = f"/x/archify/{sig}/{p['id']}/abc/analysis-py/x.html"
    assert h.client.get(url).status_code == 404


def test_api_action_before_install_is_refused(h: Harness, local_repo: Path) -> None:
    p = h.post("/api/projects", {"path": str(local_repo)}, code=201)
    r = h.client.post(f"/api/ext/archify/projects/{p['id']}/actions/analysis", json={})
    assert r.status_code == 409 and "factory ext install archify" in r.text


# --------------------------------------------------------------------- CLI

runner = CliRunner()


def test_cli_install_run_list_remove(
    home: FactoryPaths, ext: Archify, local_repo: Path, tarball: bytes
) -> None:
    configure(home, tarball)
    home.config_file.write_text(
        home.config_file.read_text().replace("enabled: true", "enabled: false")
    )
    off = runner.invoke(cli_app, ["archify", str(py_repo(local_repo))])
    assert off.exit_code == 1 and "extension is off" in off.output

    r = runner.invoke(cli_app, ["ext", "install", "archify"])
    assert r.exit_code == 0, r.output
    assert "checksum OK" in r.output and "installed and on" in r.output
    assert "on" in runner.invoke(cli_app, ["ext", "list"]).output

    r = runner.invoke(cli_app, ["archify", str(local_repo)])
    assert r.exit_code == 0, r.output
    assert "Code analysis (Python)" in r.output and "repo.analysis.html" in r.output

    ext.docker.analysis_code = 2  # type: ignore[attr-defined]
    r = runner.invoke(cli_app, ["archify", str(local_repo), "-l", "ts"])
    assert r.exit_code == 1 and "failed" in r.output and "run.log" in r.output

    r = runner.invoke(cli_app, ["ext", "remove", "archify"], input="n\n")
    assert r.exit_code == 1 and (home.home / "archify").exists()
    r = runner.invoke(cli_app, ["ext", "remove", "archify", "--yes"])
    assert r.exit_code == 0 and "removed" in r.output
    assert not (home.home / "archify").exists()
    assert not exts.is_enabled(load_config(home), "archify")
    assert "off" in runner.invoke(cli_app, ["ext", "list"]).output


def test_cli_install_failure(home: FactoryPaths, ext: Archify) -> None:
    ext.fetch = serve(b"bad")
    r = runner.invoke(cli_app, ["ext", "install", "archify"])
    assert r.exit_code == 1 and "checksum mismatch" in r.output
    r = runner.invoke(cli_app, ["ext", "install", "nope"])
    assert r.exit_code == 1 and "unknown extension" in r.output


def test_install_fetch_errors(home: FactoryPaths, db: Database, ext: Archify) -> None:
    def broken(url: str, dest: Path) -> None:
        raise OSError("no network")

    ext.fetch = broken
    with pytest.raises(exts.ExtensionError, match="download failed: no network"):
        ext.install(ctx_of(home, db), None)
    assert inst.manifest(ctx_of(home, db)) is None


def test_origin_is_a_url_archify_accepts(local_repo: Path) -> None:
    def info(remote: str | None) -> exts.ProjectInfo:
        return exts.ProjectInfo("p-1", "p", local_repo, "main", [], remote)

    assert arun.origin_url(info(None)) == "https://local.invalid/p-1.git"
    assert arun.origin_url(info("/Users/me/repo")) == "https://local.invalid/p-1.git"
    assert (
        arun.origin_url(info("https://x-access-token:secret@github.com/o/r.git"))
        == "https://github.com/o/r.git"
    )
    assert arun.origin_url(info("git@github.com:o/r.git")) == "git@github.com:o/r.git"


def test_diagram_summary_drops_sandbox_links() -> None:
    text = "The [diagram](sandbox:/out/architecture.html) passed.\nThe (sandbox:/out/c.json) too."
    assert arun._plain(text) == "The diagram passed. The too."


def test_work_copy_origin_is_never_a_local_path(
    home: FactoryPaths, db: Database, local_repo: Path
) -> None:
    info = project(db, py_repo(local_repo))
    work = home.home / "w" / ".work"
    commit = arun._checkout(ctx_of(home, db), info, work)
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=work, capture_output=True, text=True
    ).stdout.strip()
    assert origin == arun.origin_url(info) and len(commit) == 40


def test_copy_is_mounted_under_the_project_name(local_repo: Path) -> None:
    def mount(name: str) -> str:
        return str(arun.repo_mount(exts.ProjectInfo("p-1", name, local_repo, None, [])))

    assert mount("my_factory") == "/src/my_factory"
    assert mount("My App/../x") == "/src/My-App-..-x"
    assert mount("..") == "/src/p-1"


def test_long_summaries_end_at_a_sentence() -> None:
    text = "First sentence is here. " * 10 + "Last words that run on"
    clipped = arun._clip(text, 100)
    assert len(clipped) <= 100 and clipped.endswith("here.")
    assert arun._clip("short", 100) == "short"
    assert arun._clip("a" * 60 + " " + "b" * 60, 100) == "a" * 60 + "…"
