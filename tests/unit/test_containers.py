"""M2 container layer: image resolution, toolchain layer, runtime args, credentials.

A fake ``docker`` executable records every call; tests that need a real daemon are marked
``docker`` and skipped unless FACTORY_DOCKER_TESTS=1.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from factory.backends.base import AgentRequest
from factory.backends.cli import ClaudeBackend, CodexBackend, GeminiBackend
from factory.containers import credentials as creds
from factory.containers.docker import Docker, DockerError
from factory.containers.images import (
    DEFAULT_IMAGE,
    WRAPPER,
    ImageBuilder,
    ImageError,
    resolve_base,
    toolchain_dockerfile,
)
from factory.containers.runtime import (
    ContainerRuntime,
    DockerExecutor,
    TaskEnv,
    cache_volume,
    chat_container_name,
    container_name,
    cred_volume,
)
from factory.core.config import FactoryConfig, ToolchainConfig, load_config
from factory.core.paths import FactoryPaths

FAKE_DOCKER = """#!{python}
import json, os, sys
log = os.environ["FAKE_DOCKER_LOG"]
rules = json.load(open(os.environ["FAKE_DOCKER_RULES"]))
with open(log, "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if "-i" in sys.argv and sys.argv[1] == "exec":
    sys.stdin.read()
for prefix, (code, out) in rules.items():
    if " ".join(sys.argv[1:]).startswith(prefix):
        sys.stdout.write(out)
        sys.exit(code)
sys.exit(0)
"""


class FakeDocker:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bin = tmp / "docker"
        self.bin.write_text(FAKE_DOCKER.format(python=sys.executable))
        self.bin.chmod(0o755)
        self.log = tmp / "docker.log"
        self.rules_file = tmp / "rules.json"
        self.rules: dict[str, tuple[int, str]] = {}
        self.save()
        monkeypatch.setenv("FAKE_DOCKER_LOG", str(self.log))
        monkeypatch.setenv("FAKE_DOCKER_RULES", str(self.rules_file))
        self.docker = Docker(str(self.bin))

    def rule(self, prefix: str, code: int = 0, out: str = "") -> None:
        self.rules[prefix] = (code, out)
        self.save()

    def save(self) -> None:
        self.rules_file.write_text(json.dumps(self.rules))

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    (tmp_path / "fd").mkdir()
    return FakeDocker(tmp_path / "fd", monkeypatch)


# ---------------------------------------------------------------- base images


def test_base_from_factory_yaml_image(tmp_path: Path) -> None:
    cfg = FactoryConfig.model_validate({"image": {"name": "ruby:3.3"}})
    spec = resolve_base(tmp_path, cfg, ["python"])
    assert (spec.kind, spec.image, spec.source) == ("image", "ruby:3.3", ".factory.yaml")


def test_base_from_factory_yaml_dockerfile(tmp_path: Path) -> None:
    (tmp_path / "ci").mkdir()
    (tmp_path / "ci" / "Dev.Dockerfile").write_text("FROM alpine\n")
    cfg = FactoryConfig.model_validate({"image": {"dockerfile": "ci/Dev.Dockerfile"}})
    spec = resolve_base(tmp_path, cfg, [])
    assert spec.kind == "dockerfile" and spec.context == tmp_path
    assert spec.fingerprint() == "dockerfile:FROM alpine\n"


def test_missing_configured_dockerfile_is_an_error(tmp_path: Path) -> None:
    cfg = FactoryConfig.model_validate({"image": {"dockerfile": "nope"}})
    with pytest.raises(ImageError, match="not found"):
        resolve_base(tmp_path, cfg, [])


def test_base_from_devcontainer_with_comments(tmp_path: Path) -> None:
    dc = tmp_path / ".devcontainer"
    dc.mkdir()
    (dc / "devcontainer.json").write_text(
        '{\n  // the dev image\n  "image": "mcr.microsoft.com/devcontainers/python:3.12",\n'
        '  /* trailing */ "features": {},\n}\n'
    )
    spec = resolve_base(tmp_path, FactoryConfig(), [])
    assert spec.image == "mcr.microsoft.com/devcontainers/python:3.12"
    assert spec.source == "devcontainer.json"


def test_base_from_devcontainer_build(tmp_path: Path) -> None:
    dc = tmp_path / ".devcontainer"
    dc.mkdir()
    (dc / "Dockerfile").write_text("FROM node:20\n")
    (dc / "devcontainer.json").write_text(
        '{"build": {"dockerfile": "Dockerfile", "context": ".."}}'
    )
    spec = resolve_base(tmp_path, FactoryConfig(), [])
    assert spec.kind == "dockerfile"
    assert spec.dockerfile == (dc / "Dockerfile").resolve()
    assert spec.context == tmp_path.resolve()


def test_broken_devcontainer_is_reported(tmp_path: Path) -> None:
    (tmp_path / ".devcontainer").mkdir()
    (tmp_path / ".devcontainer" / "devcontainer.json").write_text("{nope")
    with pytest.raises(ImageError, match="cannot parse"):
        resolve_base(tmp_path, FactoryConfig(), [])


def test_base_from_root_dockerfile_then_stack_then_default(tmp_path: Path) -> None:
    assert resolve_base(tmp_path, FactoryConfig(), ["python"]).image == "python:3.12-slim-bookworm"
    assert resolve_base(tmp_path, FactoryConfig(), ["cobol"]).image == DEFAULT_IMAGE
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    assert resolve_base(tmp_path, FactoryConfig(), ["python"]).source == "Dockerfile"


# ------------------------------------------------------------ toolchain layer


def test_toolchain_dockerfile_pins_clis_and_runs_as_agent() -> None:
    df = toolchain_dockerfile("python:3.12-slim", ToolchainConfig())
    lines = df.splitlines()
    assert lines[0].startswith("FROM node:20") and lines[1] == "FROM python:3.12-slim"
    assert "@anthropic-ai/claude-code@2.1.346" in df and "@openai/codex@0.177.3" in df
    assert "@google/gemini-cli@0.73.0" in df
    assert "USER 1000:1000" in df and "WORKDIR /workspace" in df
    assert "CODEX_HOME=/home/agent/.codex" in df and "PATH=/opt/factory/bin:$PATH" in df
    no_cli = toolchain_dockerfile("x", ToolchainConfig(install_clis=False, install_packages=False))
    assert "npm install" not in no_cli and "apt-get" not in no_cli


def test_wrapper_handles_native_and_js_entrypoints() -> None:
    w = WRAPPER.format(cli="claude")
    assert w.startswith("#!/bin/sh") and "/opt/factory-node/bin/claude" in w
    assert '"#!") exec /opt/factory-node/bin/node' in w and '*) exec "$target"' in w


def test_project_image_is_cached_by_inputs(tmp_path: Path, fake_docker: FakeDocker) -> None:
    fake_docker.rule("image inspect", 1)
    builder = ImageBuilder(fake_docker.docker, tmp_path / "images")
    repo = tmp_path / "repo"
    repo.mkdir()
    tag = builder.project_image("p1", repo, FactoryConfig(), ["python"])
    assert tag.startswith("factory/p1:")
    build = [c for c in fake_docker.calls() if c[0] == "build"]
    assert len(build) == 1 and build[0][-1].endswith(tag.replace("/", "_").replace(":", "_"))
    ctx = Path(build[0][-1])
    assert "FROM python:3.12-slim-bookworm" in (ctx / "Dockerfile").read_text()
    assert (ctx / "bin" / "codex").read_text() == WRAPPER.format(cli="codex")
    assert (tmp_path / "images" / f"{ctx.name}.build.log").exists()

    fake_docker.rule("image inspect", 0)
    assert builder.project_image("p1", repo, FactoryConfig(), ["python"]) == tag
    assert len([c for c in fake_docker.calls() if c[0] == "build"]) == 1
    other = FactoryConfig.model_validate({"runtime": {"toolchain": {"codex": "9.9.9"}}})
    assert builder.project_image("p1", repo, other, ["python"]) != tag


def test_project_dockerfile_is_built_as_base_first(tmp_path: Path, fake_docker: FakeDocker) -> None:
    fake_docker.rule("image inspect", 1)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM python:3.12\n")
    tag = ImageBuilder(fake_docker.docker, tmp_path / "images").project_image(
        "p1", repo, FactoryConfig(), []
    )
    builds = [c for c in fake_docker.calls() if c[0] == "build"]
    assert builds[0][builds[0].index("-t") + 1].startswith("factory/p1-base:")
    assert builds[0][-1] == str(repo)
    base_tag = builds[0][builds[0].index("-t") + 1]
    layer = Path(builds[1][-1]) / "Dockerfile"
    assert f"FROM {base_tag}" in layer.read_text()
    assert builds[1][builds[1].index("-t") + 1] == tag


def test_failed_build_raises_image_error(tmp_path: Path, fake_docker: FakeDocker) -> None:
    fake_docker.rule("image inspect", 1)
    fake_docker.rule("build", 1, "#5 ERROR: npm ERR! 404\n")
    with pytest.raises(ImageError, match="npm ERR"):
        ImageBuilder(fake_docker.docker, tmp_path / "images").toolchain_image(FactoryConfig())


# -------------------------------------------------------------------- docker


def test_docker_wrapper_errors(fake_docker: FakeDocker) -> None:
    with pytest.raises(DockerError, match="docker CLI not found"):
        Docker("/nonexistent/docker").run("info")
    fake_docker.rule("rm", 1, "")
    fake_docker.rule("create", 1, "")
    with pytest.raises(DockerError, match="docker create"):
        fake_docker.docker.create(["x"])
    fake_docker.docker.remove("gone")  # tolerated
    assert Docker("/nonexistent/docker").running() is False


def test_container_state_and_listing(fake_docker: FakeDocker) -> None:
    fake_docker.rule("container inspect -f {{.State.Status}} factory-a", 0, "exited\n")
    fake_docker.rule("container inspect", 1)
    fake_docker.rule("ps -a", 0, "factory-a\nfactory-b\n")
    d = fake_docker.docker
    assert d.container_state("factory-a") == "exited"
    assert d.container_state("factory-zzz") is None
    assert d.list_containers("factory.task") == ["factory-a", "factory-b"]


def test_ensure_running_does_not_start_when_told_not_to(fake_docker: FakeDocker) -> None:
    fake_docker.rule("info", 1)
    with pytest.raises(DockerError, match="not running"):
        fake_docker.docker.ensure_running(start=False)


# ------------------------------------------------------------------- runtime


@pytest.fixture
def env(tmp_path: Path) -> TaskEnv:
    ws, td = tmp_path / "ws", tmp_path / "task"
    ws.mkdir()
    td.mkdir()
    return TaskEnv(
        task_id="t-1",
        project_id="p1",
        repo=tmp_path,
        stack=["python"],
        workspace=ws,
        task_dir=td,
        cfg=FactoryConfig(),
    )


def test_create_args_are_locked_down(env: TaskEnv, home: FactoryPaths) -> None:
    rt = ContainerRuntime(home, Docker("docker"))
    args = rt.create_args(
        env,
        "factory-t-1",
        "img:1",
        {env.workspace: Path("/workspace"), env.task_dir: Path("/factory")},
    )
    joined = " ".join(args)
    assert "--cap-drop ALL" in joined and "--security-opt no-new-privileges" in joined
    assert "--user 1000:1000" in joined and "--memory 4g" in joined and "--cpus 2" in joined
    assert f"-v {env.workspace.resolve()}:/workspace" in joined
    assert f"-v {cred_volume('codex')}:/home/agent/.codex" in joined
    assert f"-v {cache_volume('p1')}:/home/agent/.cache" in joined
    assert "docker.sock" not in joined and "GH_TOKEN" not in joined
    assert args[-3:] == ["img:1", "sleep", "infinity"]


def test_executor_maps_paths_and_keeps_secrets_off_argv(env: TaskEnv) -> None:
    ex = DockerExecutor(
        Docker("docker"),
        "factory-t-1",
        {env.workspace: Path("/workspace"), env.task_dir: Path("/factory")},
        {"GEMINI_API_KEY": "sekret"},
    )
    assert ex.agent_path(env.task_dir / "out" / "spec") == Path("/factory/out/spec")
    assert ex.agent_path(env.workspace) == Path("/workspace")
    with pytest.raises(DockerError, match="not mounted"):
        ex.agent_path(Path("/etc"))
    argv = ex.exec_argv(["gemini", "-p", "x"], Path("/workspace"), 60)
    assert "sekret" not in " ".join(argv)
    assert argv[argv.index("-e") + 1] == "GEMINI_API_KEY"
    assert argv[-7:] == ["timeout", "-k", "10", "60", "gemini", "-p", "x"]


def test_executor_runs_through_docker_exec(env: TaskEnv, fake_docker: FakeDocker) -> None:
    fake_docker.rule("exec", 0, "hello\n")
    ex = DockerExecutor(fake_docker.docker, "factory-t-1", {env.workspace: Path("/workspace")})
    res = ex.run(["echo", "hello"], stdin="in", cwd=Path("/workspace"), timeout_s=30)
    assert res.exit_code == 0 and res.stdout == "hello\n" and not res.timed_out
    call = fake_docker.calls()[-1]
    assert call[:4] == ["exec", "-i", "-w", "/workspace"] and call[4] == "factory-t-1"
    fake_docker.rule("exec", 124, "")
    assert ex.run(["sleep", "99"], stdin=None, cwd=Path("/workspace"), timeout_s=1).timed_out


def test_prepare_creates_starts_and_reuses(
    env: TaskEnv, home: FactoryPaths, fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.ensure()
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    creds.save_claude_token(home, "tok-123")
    fake_docker.rule("container inspect", 1)
    fake_docker.rule("image inspect", 0)
    env.cfg = FactoryConfig.model_validate({"commands": {"setup": "pip install -e ."}})
    rt = ContainerRuntime(home, fake_docker.docker)
    ex = rt.prepare(env)
    assert isinstance(ex, DockerExecutor)
    assert ex.env == {"GEMINI_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "tok-123"}
    verbs = [c[0] for c in fake_docker.calls()]
    assert verbs[verbs.index("create") :] == ["create", "start", "exec"]
    setup = fake_docker.calls()[-1]
    assert setup[-3:] == ["sh", "-c", "pip install -e ."]

    fake_docker.rule("container inspect", 0, "exited\n")
    rt.prepare(env)
    assert [c[0] for c in fake_docker.calls()][-2:] == ["container", "start"]
    rt.pause("t-1")
    rt.release("t-1", keep=False)
    assert fake_docker.calls()[-2][:1] == ["stop"]
    assert fake_docker.calls()[-1] == ["rm", "-f", container_name("t-1")]


def test_failing_setup_command_is_reported(
    env: TaskEnv, home: FactoryPaths, fake_docker: FakeDocker
) -> None:
    fake_docker.rule("container inspect", 1)
    fake_docker.rule("image inspect", 0)
    fake_docker.rule("exec", 1, "No matching distribution\n")
    env.cfg = FactoryConfig.model_validate({"commands": {"setup": "pip install nope"}})
    with pytest.raises(DockerError, match=r"setup command failed.*No matching"):
        ContainerRuntime(home, fake_docker.docker).prepare(env)


# ----------------------------------------------------------- backend flags


def _req(tmp: Path, *, sandboxed: bool, writes: bool) -> AgentRequest:
    return AgentRequest(
        role="implement",
        stage="implement",
        prompt="p",
        workspace=Path("/workspace"),
        out_dir=Path("/factory/out/x"),
        writes_code=writes,
        sandboxed=sandboxed,
        host_workspace=tmp,
        host_out_dir=tmp,
    )


def test_sandboxed_requests_use_full_autonomy(tmp_path: Path) -> None:
    claude = ClaudeBackend().command(_req(tmp_path, sandboxed=True, writes=True))
    assert "--dangerously-skip-permissions" in claude and "--allowedTools" not in claude
    assert "--setting-sources" in claude
    codex = CodexBackend().command(_req(tmp_path, sandboxed=True, writes=False))
    assert "--dangerously-bypass-approvals-and-sandbox" in codex and "-s" not in codex
    assert "/factory/out/x/codex-last-message.txt" in codex
    gemini = GeminiBackend().command(_req(tmp_path, sandboxed=True, writes=True))
    assert gemini[gemini.index("--approval-mode") + 1] == "yolo"


def test_host_requests_keep_guard_rails(tmp_path: Path) -> None:
    claude = ClaudeBackend().command(_req(tmp_path, sandboxed=False, writes=True))
    assert "--allowedTools" in claude and "--dangerously-skip-permissions" not in claude
    read_only = ClaudeBackend().command(_req(tmp_path, sandboxed=True, writes=False))
    assert "--dangerously-skip-permissions" in read_only  # verify must run tests
    host_ro = _req(tmp_path, sandboxed=False, writes=False)
    host_ro.allowed_commands = ["pytest -q"]
    argv = ClaudeBackend().command(host_ro)
    tools = argv[argv.index("--allowedTools") + 1]
    assert "Bash(pytest -q:*)" in tools and "Edit" not in tools
    g_ro = GeminiBackend().command(_req(tmp_path, sandboxed=True, writes=False))
    assert g_ro[g_ro.index("--approval-mode") + 1] == "yolo"
    codex = CodexBackend().command(_req(tmp_path, sandboxed=False, writes=True))
    assert codex[codex.index("-s") + 1] == "workspace-write"
    gemini = GeminiBackend().command(_req(tmp_path, sandboxed=False, writes=True))
    assert gemini[gemini.index("--approval-mode") + 1] == "auto_edit"


def test_codex_reads_last_message_from_host_side(tmp_path: Path) -> None:
    from factory.backends.base import ExecResult

    req = _req(tmp_path, sandboxed=True, writes=True)
    (tmp_path / "codex-last-message.txt").write_text("done")
    assert CodexBackend().final_message(ExecResult(0, "", "", 1.0), req) == "done"


# --------------------------------------------------------------- credentials


def test_claude_token_is_stored_owner_only(home: FactoryPaths) -> None:
    path = creds.save_claude_token(home, "  tok-abc\n")
    assert path.read_text() == "tok-abc\n" and oct(path.stat().st_mode)[-3:] == "600"
    with pytest.raises(ValueError):
        creds.save_claude_token(home, "two words")


def test_credential_status_sources(
    home: FactoryPaths, fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.ensure()
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    cfg = load_config(home)
    d = fake_docker.docker
    fake_docker.rule("volume inspect", 1)
    st = creds.status("gemini", docker=d, image="img", paths=home, cfg=cfg)
    assert not st.ok and "factory login gemini" in st.source
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert creds.status("gemini", docker=d, image="img", paths=home, cfg=cfg).ok
    monkeypatch.delenv("GEMINI_API_KEY")
    creds.save_gemini_key(home, "AIza-stored")
    st = creds.status("gemini", docker=d, image="img", paths=home, cfg=cfg)
    assert st.ok and "factory login gemini" in st.source

    creds.save_claude_token(home, "t")
    assert "secrets" in creds.status("claude", docker=d, image="img", paths=home, cfg=cfg).source
    fake_docker.rule("volume inspect", 0)
    fake_docker.rule("run --rm", 0)
    st = creds.status("codex", docker=d, image="img", paths=home, cfg=cfg)
    assert st.ok and "factory-cred-codex" in st.source


def test_codex_import_mounts_source_read_only(tmp_path: Path, fake_docker: FakeDocker) -> None:
    with pytest.raises(DockerError, match="codex login"):
        creds.import_codex_auth(fake_docker.docker, "img", tmp_path / "missing.json")
    src = tmp_path / "auth.json"
    src.write_text("{}")
    creds.import_codex_auth(fake_docker.docker, "img", src)
    call = fake_docker.calls()[-1]
    assert f"{src}:/tmp/src-auth.json:ro" in call
    assert "factory-cred-codex:/home/agent/.codex" in call


# --------------------------------------------------------------- real docker

docker_only = pytest.mark.skipif(
    os.environ.get("FACTORY_DOCKER_TESTS") != "1",
    reason="set FACTORY_DOCKER_TESTS=1 to run against Docker",
)


@pytest.mark.docker
@docker_only
def test_toolchain_image_runs_all_clis(home: FactoryPaths) -> None:
    home.ensure()
    docker = Docker()
    tag = ImageBuilder(docker, home.home / "images").toolchain_image(load_config(home))
    out = docker.run(
        "run",
        "--rm",
        tag,
        "sh",
        "-c",
        shlex.join(["sh", "-c", "id -u; claude --version; codex --version; gemini --version"]),
    ).out
    assert out.splitlines()[0] == "1000"
    assert "Claude Code" in out and "codex-cli" in out


def test_interactive_login_attaches_terminal_and_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(creds.subprocess, "call", lambda argv: seen.append(argv) or 0)
    assert creds.interactive_login(Docker("docker"), "img", "codex") == 0
    argv = seen[0]
    assert argv[:4] == ["docker", "run", "-it", "--rm"]
    assert "factory-cred-codex:/home/agent/.codex" in argv
    assert argv[-3:] == ["codex", "login", "--device-auth"]


def test_deep_check_runs_backend_in_throwaway_container(fake_docker: FakeDocker) -> None:
    fake_docker.rule("run --rm -i", 0, json.dumps({"response": "OK"}))
    ok, detail = creds.deep_check(
        "gemini", docker=fake_docker.docker, image="img", env={"GEMINI_API_KEY": "k"}, model=None
    )
    assert ok and detail.startswith("answered")
    call = fake_docker.calls()[-1]
    assert "-e" in call and "k" not in call and "img" in call and "gemini" in call
    fake_docker.rule("run --rm -i", 0, json.dumps({"response": "maybe"}))
    assert creds.deep_check("gemini", docker=fake_docker.docker, image="img", env={}, model="m")[
        1
    ].startswith("unexpected reply")
    fake_docker.rule("run --rm -i", 41, "Please set an Auth method")
    ok, detail = creds.deep_check(
        "gemini", docker=fake_docker.docker, image="img", env={}, model=None
    )
    assert not ok and detail.startswith("auth")


def test_credentials_env_prefers_the_environment(
    home: FactoryPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.containers.runtime import credentials_env

    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    cfg = FactoryConfig()
    assert credentials_env(home, cfg) == {}
    creds.save_claude_token(home, "tok")
    creds.save_gemini_key(home, "AIza-stored")
    assert credentials_env(home, cfg) == {
        "CLAUDE_CODE_OAUTH_TOKEN": "tok",
        "GEMINI_API_KEY": "AIza-stored",
    }
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-env")
    assert credentials_env(home, cfg)["GEMINI_API_KEY"] == "AIza-env"
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    assert credentials_env(home, cfg) == {"GOOGLE_API_KEY": "g", "CLAUDE_CODE_OAUTH_TOKEN": "tok"}


# ------------------------------------------------------------ restricted network


def test_allow_list_and_filter() -> None:
    from factory.containers.network import NetworkError, allow_list, filter_rules

    cfg = FactoryConfig.model_validate(
        {"network": {"mode": "restricted", "allow": ["API.Stripe.com.", "*.sentry.io", "pypi.org"]}}
    )
    hosts = allow_list(cfg)
    assert "anthropic.com" in hosts and "registry.npmjs.org" in hosts
    assert hosts[-2:] == ["api.stripe.com", "sentry.io"] and hosts.count("pypi.org") == 1
    rules = filter_rules(["api.stripe.com"])
    assert rules == "(^|\\.)api\\.stripe\\.com$\n"
    import re

    rx = re.compile(rules.strip())
    assert rx.search("api.stripe.com") and rx.search("eu.api.stripe.com")
    assert not rx.search("api.stripe.com.evil.io") and not rx.search("xapi.stripe.com")
    for bad in ("https://x.com", "x.com/path", "localhost", "1.2.3.4:80"):
        with pytest.raises(NetworkError, match="not a host name"):
            allow_list(FactoryConfig.model_validate({"network": {"allow": [bad]}}))


def test_restricted_container_uses_the_egress_proxy(
    env: TaskEnv, home: FactoryPaths, fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.ensure()
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    env.cfg = FactoryConfig.model_validate(
        {"network": {"mode": "restricted", "allow": ["api.stripe.com"]}}
    )
    fake_docker.rule("network inspect", 1)  # first time: no network
    fake_docker.rule("inspect -f", 1)  # no proxy container
    fake_docker.rule("container inspect", 1)
    fake_docker.rule("image inspect", 0)
    ex = ContainerRuntime(home, fake_docker.docker).prepare(env)
    assert isinstance(ex, DockerExecutor)
    assert ex.env["HTTPS_PROXY"] == "http://factory-egress-p1:8888"
    assert ex.env["npm_config_https_proxy"] == ex.env["https_proxy"] == ex.env["HTTPS_PROXY"]
    calls = [" ".join(c) for c in fake_docker.calls()]
    assert any(c.startswith("network create --internal") and "factory-net-p1" in c for c in calls)
    proxy = next(c for c in calls if c.startswith("create --name factory-egress-p1"))
    assert "--read-only" in proxy and "--cap-drop ALL" in proxy and "factory/egress:1" in proxy
    assert "network connect factory-net-p1 factory-egress-p1" in calls
    task = next(c for c in calls if c.startswith("create --name factory-t-1"))
    assert "--network factory-net-p1" in task
    conf = home.home / "egress" / "p1"
    assert "FilterDefaultDeny Yes" in (conf / "tinyproxy.conf").read_text()
    assert "api\\.stripe\\.com" in (conf / "filter").read_text()
    assert "HTTPS_PROXY" not in " ".join(task.split())  # proxy vars go to exec, not argv


def test_egress_proxy_recreated_when_allow_list_changes(
    home: FactoryPaths, fake_docker: FakeDocker
) -> None:
    from factory.containers.network import Egress

    home.ensure()
    cfg = FactoryConfig.model_validate({"network": {"mode": "restricted"}})
    fake_docker.rule("network inspect", 0)
    fake_docker.rule("image inspect", 1)  # proxy image must be built
    fake_docker.rule("inspect -f", 0, "old-digest\n")
    fake_docker.rule("container inspect", 1)
    Egress(home, fake_docker.docker).ensure("p1", cfg)
    calls = [" ".join(c) for c in fake_docker.calls()]
    assert any(c.startswith("build ") and "factory/egress:1" in c for c in calls)
    assert "rm -f factory-egress-p1" in calls
    assert not any(c.startswith("network create") for c in calls)


def test_chat_container_mounts_the_snapshot_read_only(
    env: TaskEnv, home: FactoryPaths, fake_docker: FakeDocker, tmp_path: Path
) -> None:
    """Design §19.2: project image, snapshot :ro at /workspace, no setup command, own label."""
    home.ensure()
    snap, scratch = tmp_path / "snap", tmp_path / "scratch"
    snap.mkdir()
    scratch.mkdir()
    env.cfg = FactoryConfig.model_validate({"commands": {"setup": "pip install -e ."}})
    tag = ImageBuilder.project_tag(env.project_id, env.repo, env.cfg, env.stack)
    fake_docker.rule("image inspect", 0)
    mounts_label = 'container inspect -f {{index .Config.Labels "factory.mounts"}}'
    fake_docker.rule(mounts_label, 1)  # before the general label rule: rules match in order
    fake_docker.rule("container inspect -f {{index", 1)  # no chat container yet
    fake_docker.rule("container inspect -f {{.State", 0, "created\n")
    rt = ContainerRuntime(home, fake_docker.docker)

    ex = rt.prepare_chat(env, snap, scratch)

    assert isinstance(ex, DockerExecutor) and ex.name == chat_container_name("p1")
    assert ex.agent_path(snap / "app.py") == Path("/workspace/app.py")
    create = next(c for c in fake_docker.calls() if c[0] == "create")
    joined = " ".join(create)
    assert f"-v {snap.resolve()}:/workspace:ro" in joined
    assert f"-v {scratch.resolve()}:/factory " in joined
    assert "factory.chat=p1" in joined and f"factory.image={tag}" in joined
    assert "factory.task" not in joined
    assert [c[0] for c in fake_docker.calls()][-1] == "start"
    assert not any(c[0] == "exec" for c in fake_docker.calls())  # setup never runs

    layout = next(a for a in create if a.startswith("factory.mounts=")).split("=", 1)[1]
    fake_docker.rule(mounts_label, 0, layout + "\n")

    # same image and mounts: reused; a new project image: recreated
    fake_docker.rule("container inspect -f {{index", 0, tag + "\n")
    fake_docker.rule("container inspect -f {{.State", 0, "running\n")
    n = len(fake_docker.calls())
    rt.prepare_chat(env, snap, scratch)
    assert not any(c[0] in ("create", "rm", "start") for c in fake_docker.calls()[n:])
    fake_docker.rule("container inspect -f {{index", 0, "factory/p1:old\n")
    n = len(fake_docker.calls())
    rt.prepare_chat(env, snap, scratch)
    assert [c[0] for c in fake_docker.calls()[n:] if c[0] in ("rm", "create")] == ["rm", "create"]

    # a memory folder (design §21.3): mounted writable, and the container is recreated for it
    fake_docker.rule("container inspect -f {{index", 0, tag + "\n")
    memory = tmp_path / "memory"
    n = len(fake_docker.calls())
    ex = rt.prepare_chat(env, snap, scratch, {memory: Path("/memory")})
    new = fake_docker.calls()[n:]
    assert [c[0] for c in new if c[0] in ("rm", "create")] == ["rm", "create"]
    joined = " ".join(next(c for c in new if c[0] == "create"))
    assert f"-v {memory.resolve()}:/memory " in joined  # writable: no :ro
    assert memory.is_dir()
    assert ex.agent_path(memory / "README.md") == Path("/memory/README.md")
    rt.stop_chat("p1")
    assert fake_docker.calls()[-1][:1] == ["stop"]
