"""Adapters for the claude, codex and gemini CLIs in **host mode** (M1).

Host mode keeps each CLI's own guard rails on: codex runs in its workspace-write
sandbox, claude auto-accepts edits but only whitelisted tools, gemini auto-accepts
edits only. Fully autonomous flags are reserved for container mode (M2), where the
container is the sandbox (design §7.3).
"""

from __future__ import annotations

import json

from factory.backends.base import (
    AgentRequest,
    AgentResponse,
    Backend,
    ErrorKind,
    ExecResult,
    Executor,
)

_READ_TOOLS = [
    "Read",
    "Grep",
    "Glob",
    "Bash(git log:*)",
    "Bash(git diff:*)",
    "Bash(git status:*)",
    "Bash(git show:*)",
    "Bash(ls:*)",
]
_WRITE_TOOLS = ["Edit", "MultiEdit", "Write"]

NO_AUTO_MEMORY = ["env", "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1"]


class ClaudeBackend(Backend):
    name = "claude"

    def command(self, req: AgentRequest) -> list[str]:
        # Claude Code's own auto-memory (notes under ~/.claude/projects/<cwd>) is off: memory is
        # the factory's (chat.memory), and in containers every project shares cwd /workspace
        argv = [*NO_AUTO_MEMORY, "claude", "-p", "--output-format", "json"]
        argv += ["--add-dir", str(req.out_dir)]
        for d in req.writable_dirs:  # file tools only reach listed folders, in any mode
            argv += ["--add-dir", str(d)]
        if req.sandboxed:
            # Inside a task container (non-root, no docker socket, limits) every stage may act
            # freely: review/verify must run tests; the engine reverts read-only stages' writes.
            argv += ["--dangerously-skip-permissions"]
        else:
            # Host: reads plus the project's own test/lint/setup commands; edits only when the
            # stage writes code.
            tools = list(_READ_TOOLS) + [f"Bash({c}:*)" for c in req.allowed_commands]
            if req.writes_code or req.writable_dirs:
                tools += _WRITE_TOOLS
            argv += ["--permission-mode", "acceptEdits", "--allowedTools", ",".join(tools)]
        argv += [
            # Isolation: no user-level settings (hooks, plugins) and no personal MCP servers.
            "--setting-sources",
            "project,local",
            "--strict-mcp-config",
        ]
        if req.model:
            argv += ["--model", req.model]
        return argv

    def final_message(self, result: ExecResult, req: AgentRequest) -> str:
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            return result.stdout
        return str(data.get("result", "")) if isinstance(data, dict) else result.stdout

    def classify(self, result: ExecResult) -> ErrorKind:
        kind = super().classify(result)
        if kind is ErrorKind.NONE:
            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError:
                return kind
            if isinstance(data, dict) and data.get("is_error"):
                text = str(data.get("result", ""))
                return super().classify(ExecResult(1, text, text, result.seconds))
        return kind


class CodexBackend(Backend):
    name = "codex"

    def _last_message_file(self, req: AgentRequest) -> str:
        return str(req.out_dir / "codex-last-message.txt")

    def command(self, req: AgentRequest) -> list[str]:
        argv = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "--color",
            "never",
            "-C",
            str(req.workspace),
            "-o",
            self._last_message_file(req),
        ]
        if req.sandboxed:
            # codex's own Linux sandbox can't nest inside an unprivileged container; the
            # container is the sandbox, and the engine reverts writes from read-only stages.
            argv.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            writes = req.writes_code or bool(req.writable_dirs)
            argv += ["-s", "workspace-write" if writes else "read-only"]
            for d in req.writable_dirs:
                argv += ["--add-dir", str(d)]
        if req.model:
            argv += ["-m", req.model]
        for img in req.images:
            argv += ["-i", str(img)]
        argv.append("-")  # prompt from stdin
        return argv

    def final_message(self, result: ExecResult, req: AgentRequest) -> str:
        assert req.host_out_dir is not None
        path = req.host_out_dir / "codex-last-message.txt"
        return path.read_text(encoding="utf-8") if path.exists() else result.stdout


class GeminiBackend(Backend):
    """gemini CLI >= 0.73. Auth comes from the user's own setup (GEMINI_API_KEY or login).

    ``--skip-trust``: task workspaces are fresh clones the factory created, which gemini would
    otherwise refuse to run in headlessly.
    """

    name = "gemini"

    def command(self, req: AgentRequest) -> list[str]:
        argv = [
            "gemini",
            "--skip-trust",
            "--output-format",
            "json",
            "--approval-mode",
            "yolo"
            if req.sandboxed
            else ("auto_edit" if req.writes_code or req.writable_dirs else "default"),
            "-p",
            "Follow the instructions given on standard input.",
        ]
        for d in req.writable_dirs:  # file tools only reach the workspace's folders
            argv += ["--include-directories", str(d)]
        if req.model:
            argv += ["-m", req.model]
        return argv

    @staticmethod
    def _json(stdout: str) -> dict[str, object] | None:
        start = stdout.find("{")
        if start < 0:
            return None
        try:
            data = json.loads(stdout[start:])
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def final_message(self, result: ExecResult, req: AgentRequest) -> str:
        data = self._json(result.stdout)
        return str(data.get("response") or "") if data else result.stdout

    def classify(self, result: ExecResult) -> ErrorKind:
        kind = super().classify(result)
        data = self._json(result.stdout)
        if data and data.get("error"):
            err = data["error"]
            text = json.dumps(err) if not isinstance(err, str) else err
            inner = super().classify(ExecResult(1, text, text, result.seconds))
            return inner if kind is ErrorKind.NONE else kind
        return kind


class LocalBackend(Backend):
    """code-assistant (``ca``) on Ollama, headless (code-assistant issue #13).

    ``ca --pipeline --non-interactive`` runs one task from ``--req-file`` and exits; the final
    assistant message is written to ``--last-message-file``. Exit code 2 means Ollama is
    unreachable or the model is missing (a configuration problem: fall back at once).
    ``OLLAMA_HOST`` comes from ``backends.local.ollama_url`` inside containers (via
    ``req.env``); on the host, code-assistant's own configuration applies.
    """

    name = "local"
    PROMPT_FILE = "ca-prompt.md"
    LAST_MESSAGE_FILE = "ca-last-message.txt"

    def command(self, req: AgentRequest) -> list[str]:
        env = [f"{k}={v}" for k, v in sorted(req.env.items())]
        argv = ["env", *env] if env else []
        argv += [
            "ca",
            "--pipeline",
            "--non-interactive",
            "--req-file",
            str(req.out_dir / self.PROMPT_FILE),
            "--last-message-file",
            str(req.out_dir / self.LAST_MESSAGE_FILE),
        ]
        if req.model:
            argv += ["--model", req.model]
        return argv

    def stdin(self, req: AgentRequest) -> str | None:
        return None  # the prompt goes in --req-file

    def invoke(self, req: AgentRequest, executor: Executor) -> AgentResponse:
        assert req.host_out_dir is not None
        req.host_out_dir.mkdir(parents=True, exist_ok=True)
        (req.host_out_dir / self.LAST_MESSAGE_FILE).unlink(missing_ok=True)
        (req.host_out_dir / self.PROMPT_FILE).write_text(req.prompt, encoding="utf-8")
        return super().invoke(req, executor)

    def final_message(self, result: ExecResult, req: AgentRequest) -> str:
        assert req.host_out_dir is not None
        path = req.host_out_dir / self.LAST_MESSAGE_FILE
        return path.read_text(encoding="utf-8") if path.exists() else result.stdout

    def classify(self, result: ExecResult) -> ErrorKind:
        if result.exit_code == 2 and not result.timed_out:
            return ErrorKind.CONFIG  # Ollama unreachable / model missing
        return super().classify(result)
