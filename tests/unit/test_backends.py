import json
import sys
from pathlib import Path

import pytest

from factory.backends.base import AgentRequest, ErrorKind, ExecResult, HostExecutor
from factory.backends.cli import ClaudeBackend, CodexBackend, GeminiBackend, LocalBackend
from factory.backends.fake import FakeBackend
from factory.backends.registry import ENV_FAKE, BackendRegistry, BackendUnavailable
from factory.redact import redact


def req(tmp_path: Path, writes: bool = True, **kw: object) -> AgentRequest:
    return AgentRequest(
        role="implement",
        stage="implement",
        prompt="do it",
        workspace=tmp_path,
        out_dir=tmp_path / "out",
        writes_code=writes,
        **kw,
    )  # type: ignore[arg-type]


class TestClaude:
    def test_write_role_command(self, tmp_path: Path) -> None:
        argv = ClaudeBackend().command(req(tmp_path, allowed_commands=["npm test"], model="opus"))
        assert argv[:4] == ["env", "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1", "claude", "-p"]
        assert "--dangerously-skip-permissions" not in argv  # host mode keeps guard rails
        # user hooks/plugins and personal MCP servers stay out of agent sessions
        assert argv[argv.index("--setting-sources") + 1] == "project,local"
        assert "--strict-mcp-config" in argv
        tools = argv[argv.index("--allowedTools") + 1]
        assert "Edit" in tools and "Bash(npm test:*)" in tools
        assert argv[argv.index("--model") + 1] == "opus"

    def test_read_role_has_no_edit_tools(self, tmp_path: Path) -> None:
        argv = ClaudeBackend().command(req(tmp_path, writes=False))
        tools = argv[argv.index("--allowedTools") + 1]
        assert "Edit" not in tools and "Read" in tools

    def test_final_message_from_json(self, tmp_path: Path) -> None:
        out = json.dumps({"type": "result", "result": '{"a":1}', "is_error": False})
        assert ClaudeBackend().final_message(ExecResult(0, out, "", 1), req(tmp_path)) == '{"a":1}'

    def test_is_error_classified(self) -> None:
        out = json.dumps({"is_error": True, "result": "Not logged in · Please run /login"})
        assert ClaudeBackend().classify(ExecResult(0, out, "", 1)) is ErrorKind.AUTH

    def test_non_json_output_passthrough(self, tmp_path: Path) -> None:
        assert (
            ClaudeBackend().final_message(ExecResult(0, "plain", "", 1), req(tmp_path)) == "plain"
        )


class TestCodex:
    def test_sandbox_modes(self, tmp_path: Path) -> None:
        w = CodexBackend().command(req(tmp_path, images=[tmp_path / "s.png"]))
        r = CodexBackend().command(req(tmp_path, writes=False))
        assert w[w.index("-s") + 1] == "workspace-write"
        assert r[r.index("-s") + 1] == "read-only"
        assert "-i" in w and w[-1] == "-"
        assert "--dangerously-bypass-approvals-and-sandbox" not in w

    def test_final_message_file(self, tmp_path: Path) -> None:
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "codex-last-message.txt").write_text('{"ok": true}')
        msg = CodexBackend().final_message(ExecResult(0, "logs…", "", 1), req(tmp_path))
        assert msg == '{"ok": true}'


class TestGemini:
    def test_command(self, tmp_path: Path) -> None:
        argv = GeminiBackend().command(req(tmp_path, model="gemini-3.8-flash"))
        assert argv[:2] == ["gemini", "--skip-trust"]
        assert argv[argv.index("--output-format") + 1] == "json"
        assert argv[argv.index("--approval-mode") + 1] == "auto_edit"
        assert argv[argv.index("-m") + 1] == "gemini-3.8-flash"
        ro = GeminiBackend().command(req(tmp_path, writes=False))
        assert ro[ro.index("--approval-mode") + 1] == "default"
        assert "yolo" not in argv

    def test_final_message_from_json(self, tmp_path: Path) -> None:
        payload = json.dumps({"session_id": "s", "response": '{"a": 1}'})
        r = ExecResult(0, "Ripgrep is not available.\n" + payload, "", 1)
        assert GeminiBackend().classify(r) is ErrorKind.NONE
        assert GeminiBackend().final_message(r, req(tmp_path)) == '{"a": 1}'

    def test_json_error_is_classified(self) -> None:
        out = json.dumps({"error": {"message": "Please set an Auth method", "code": 41}})
        assert GeminiBackend().classify(ExecResult(0, out, "", 1)) is ErrorKind.AUTH
        quota = json.dumps({"error": {"message": "Resource exhausted: quota"}})
        assert GeminiBackend().classify(ExecResult(1, quota, "", 1)) is ErrorKind.RATE_LIMIT
        login = json.dumps({"error": {"message": "Manual authorization is required"}})
        assert GeminiBackend().classify(ExecResult(0, login, "", 1)) is ErrorKind.AUTH

    def test_plain_output_passthrough(self, tmp_path: Path) -> None:
        r = ExecResult(0, "plain", "", 1)
        assert GeminiBackend().final_message(r, req(tmp_path)) == "plain"


@pytest.mark.parametrize(
    ("result", "kind"),
    [
        (ExecResult(0, "ok", "", 1), ErrorKind.NONE),
        (ExecResult(127, "", "", 0), ErrorKind.NOT_INSTALLED),
        (ExecResult(-9, "", "", 9, timed_out=True), ErrorKind.TIMEOUT),
        (ExecResult(1, "", "Error 429 Too Many Requests", 1), ErrorKind.RATE_LIMIT),
        (ExecResult(1, "", "You've hit your usage limit", 1), ErrorKind.RATE_LIMIT),
        (ExecResult(1, "", "Manual authorization is required", 1), ErrorKind.AUTH),
        (ExecResult(1, "", "segfault", 1), ErrorKind.OTHER),
    ],
)
def test_classify(result: ExecResult, kind: ErrorKind) -> None:
    assert GeminiBackend().classify(result) is kind


class TestHostExecutor:
    def test_runs_with_stdin(self, tmp_path: Path) -> None:
        r = HostExecutor().run(
            [sys.executable, "-c", "import sys; print(sys.stdin.read()[::-1])"],
            stdin="abc",
            cwd=tmp_path,
            timeout_s=10,
        )
        assert r.exit_code == 0 and r.stdout.strip() == "cba"

    def test_timeout_kills(self, tmp_path: Path) -> None:
        r = HostExecutor().run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            stdin=None,
            cwd=tmp_path,
            timeout_s=1,
        )
        assert r.timed_out and r.seconds < 4

    def test_missing_binary(self, tmp_path: Path) -> None:
        r = HostExecutor().run(
            ["definitely-not-a-binary-xyz"], stdin=None, cwd=tmp_path, timeout_s=5
        )
        assert r.exit_code == 127

    def test_invoke_end_to_end_with_real_process(self, tmp_path: Path) -> None:
        class Echo(GeminiBackend):
            def command(self, r: AgentRequest) -> list[str]:
                return [sys.executable, "-c", "import sys; print(sys.stdin.read())"]

        resp = Echo().invoke(req(tmp_path), HostExecutor())
        assert resp.error is ErrorKind.NONE and resp.final_message.strip() == "do it"


class TestFakeAndRegistry:
    def test_script_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        script = tmp_path / "s.yaml"
        script.write_text("triage:\n  - artifact: {a: 1}\n  - error: rate_limit\n")
        monkeypatch.setenv(ENV_FAKE, str(script))
        reg = BackendRegistry.from_env()
        fake = reg.get("codex")
        assert reg.get("claude") is fake and reg.has("local")
        r = req(tmp_path)
        r.role = "triage"
        assert json.loads(fake.invoke(r, HostExecutor()).final_message) == {"a": 1}
        assert fake.invoke(r, HostExecutor()).error is ErrorKind.RATE_LIMIT
        assert fake.invoke(r, HostExecutor()).error is ErrorKind.RATE_LIMIT  # last step repeats

    def test_default_output_and_file_ops(self, tmp_path: Path) -> None:
        from factory.backends.fake import FakeStep

        (tmp_path / "old.txt").write_text("x")
        fake = FakeBackend({"implement": [FakeStep(files={"a/b.txt": "hi"}, delete=["old.txt"])]})
        fake.invoke(req(tmp_path), HostExecutor())
        assert (tmp_path / "a" / "b.txt").read_text() == "hi"
        assert not (tmp_path / "old.txt").exists()
        r = req(tmp_path)
        r.role = "spec"
        assert "fake spec output" in fake.invoke(r, HostExecutor()).final_message

    def test_unknown_backend(self) -> None:
        with pytest.raises(BackendUnavailable, match="'nope' is not available"):
            BackendRegistry().get("nope")
        assert BackendRegistry().has("claude") and BackendRegistry().has("local")


class RecordingExecutor:
    sandboxed = False

    def __init__(self, result: ExecResult, write: str | None = None) -> None:
        self.result, self.write, self.argv, self.stdin = result, write, [], "unset"

    def agent_path(self, host_path: Path) -> Path:
        return host_path

    def run(self, argv: list[str], *, stdin: str | None, cwd: Path, timeout_s: int) -> ExecResult:
        self.argv, self.stdin = argv, stdin
        prompt = Path(argv[argv.index("--req-file") + 1]).read_text()
        assert prompt == "do it"  # the prompt is in the file before ca starts
        if self.write is not None:
            Path(argv[argv.index("--last-message-file") + 1]).write_text(self.write)
        return self.result


class TestLocal:
    def test_command_on_the_host(self, tmp_path: Path) -> None:
        argv = LocalBackend().command(req(tmp_path, model="qwen2.5-coder:14b"))
        out = tmp_path / "out"
        assert argv == [
            "ca",
            "--pipeline",
            "--non-interactive",
            "--req-file",
            str(out / "ca-prompt.md"),
            "--last-message-file",
            str(out / "ca-last-message.txt"),
            "--model",
            "qwen2.5-coder:14b",
        ]

    def test_ollama_host_inside_containers(self, tmp_path: Path) -> None:
        argv = LocalBackend().command(req(tmp_path, env={"OLLAMA_HOST": "http://h:1"}))
        assert argv[:3] == ["env", "OLLAMA_HOST=http://h:1", "ca"]

    def test_invoke_reads_the_last_message_file(self, tmp_path: Path) -> None:
        stale = tmp_path / "out" / "ca-last-message.txt"
        stale.parent.mkdir()
        stale.write_text("from an earlier attempt")
        ex = RecordingExecutor(ExecResult(0, "progress noise", "", 1.0), write='{"summary": "ok"}')
        resp = LocalBackend().invoke(req(tmp_path), ex)  # type: ignore[arg-type]
        assert resp.error is ErrorKind.NONE and resp.final_message == '{"summary": "ok"}'
        assert ex.stdin is None
        # without the file, stdout is the answer (and a stale file never leaks into it)
        ex = RecordingExecutor(ExecResult(0, "plain answer", "", 1.0))
        assert LocalBackend().invoke(req(tmp_path), ex).final_message == "plain answer"  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("result", "kind"),
        [
            (ExecResult(2, "", "Ollama is not reachable", 1.0), ErrorKind.CONFIG),
            (ExecResult(1, "", "boom", 1.0), ErrorKind.OTHER),
            (ExecResult(127, "", "ca: not found", 0.1), ErrorKind.NOT_INSTALLED),
            (ExecResult(-9, "", "", 9.0, timed_out=True), ErrorKind.TIMEOUT),
        ],
    )
    def test_classify(self, result: ExecResult, kind: ErrorKind) -> None:
        assert LocalBackend().classify(result) is kind


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "ghp_abcdefghijklmnopqrstuvwxyz0123",
        "github_pat_11ABCDEFGHIJKLMNOPQRSTUV",
        "ya29.a0AfH6SMBabcdefghijklmnopqrstuv",
        "AIzaSyA1234567890abcdefghijklmnopqrst",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijklmnop",
    ],
)
def test_redact(secret: str) -> None:
    out = redact(f"token={secret} end")
    assert secret not in out and "[REDACTED]" in out and out.endswith(" end")


def test_redact_bearer_keeps_prefix() -> None:
    assert (
        redact("Authorization: Bearer abcdefghijklmnopqrstu") == "Authorization: Bearer [REDACTED]"
    )


def test_gemini_missing_auth_method_is_auth_error() -> None:
    from factory.backends.base import ErrorKind, ExecResult
    from factory.backends.cli import GeminiBackend

    res = ExecResult(41, "", "Please set an Auth method in your settings.json", 1.0)
    assert GeminiBackend().classify(res) is ErrorKind.AUTH


class TestWritableDirs:
    """Design §21.3: a read-only agent may still write its memory folder, and only that."""

    def test_claude_gets_write_tools_and_the_folder(self, tmp_path: Path) -> None:
        mem = tmp_path / "memory"
        argv = ClaudeBackend().command(req(tmp_path, writes=False, writable_dirs=[mem]))
        assert [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"] == [
            str(tmp_path / "out"),
            str(mem),
        ]
        assert "Write" in argv[argv.index("--allowedTools") + 1]
        sandboxed = ClaudeBackend().command(
            req(tmp_path, writes=False, writable_dirs=[mem], sandboxed=True)
        )
        assert str(mem) in sandboxed  # file tools only reach listed folders, even in a container

    def test_codex_writes_the_folder_only(self, tmp_path: Path) -> None:
        mem = tmp_path / "memory"
        argv = CodexBackend().command(req(tmp_path, writes=False, writable_dirs=[mem]))
        assert argv[argv.index("-s") + 1] == "workspace-write"
        assert argv[argv.index("--add-dir") + 1] == str(mem)

    def test_gemini_includes_the_folder(self, tmp_path: Path) -> None:
        mem = tmp_path / "memory"
        argv = GeminiBackend().command(req(tmp_path, writes=False, writable_dirs=[mem]))
        assert argv[argv.index("--approval-mode") + 1] == "auto_edit"
        assert argv[argv.index("--include-directories") + 1] == str(mem)
        plain = GeminiBackend().command(req(tmp_path, writes=False))
        assert plain[plain.index("--approval-mode") + 1] == "default"
        assert "--include-directories" not in plain
