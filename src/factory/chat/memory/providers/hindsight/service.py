"""The Hindsight container (design §21.4): one for the machine, `factory-hindsight`, started on
demand in the background and stopped when idle. Hindsight never runs on the host."""

from __future__ import annotations

import hashlib
import threading
from typing import Any

from factory.containers.docker import Docker, DockerError

NAME = "factory-hindsight"
VOLUME = "factory-hindsight-data"
API, UI = 8888, 9999
DATA = "/home/hindsight/.pg0"

_lock = threading.Lock()
_starting: threading.Thread | None = None
_error: str = ""
_timer: threading.Timer | None = None
_checked = False


def env(options: Any) -> dict[str, str]:
    llm = options.llm
    out = {
        "HINDSIGHT_API_LLM_PROVIDER": llm.provider,
        "HINDSIGHT_API_LLM_MODEL": llm.model,
        "HINDSIGHT_API_LLM_BASE_URL": llm.base_url,
        "HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS": str(llm.max_completion_tokens),
        "HINDSIGHT_API_WORKER_ID": "factory",
        "HINDSIGHT_API_LLM_MAX_CONCURRENT": str(llm.max_concurrent),
        "HINDSIGHT_API_CONSOLIDATION_LLM_MAX_CONCURRENT": str(llm.max_concurrent),
        "HINDSIGHT_API_LLM_TIMEOUT": str(llm.timeout_s),
        "HINDSIGHT_API_WORKER_MAX_SLOTS": str(options.worker_slots),
        "HINDSIGHT_API_ENABLE_OBSERVATIONS": "true" if options.observations else "false",
    }
    if llm.provider == "ollama":
        out["HINDSIGHT_API_LLM_OLLAMA_NUM_CTX"] = str(llm.num_ctx)
    return out


def create_args(options: Any) -> tuple[list[str], str]:
    """`docker create` arguments, and a hash of them: a changed config recreates the container
    (the data lives in the volume and survives)."""
    args = ["--name", NAME, "--shm-size", "1g", "--stop-timeout", "75"]
    args += ["--memory", options.memory, "-p", f"127.0.0.1:{options.port}:{API}"]
    if options.ui_port:
        args += ["-p", f"127.0.0.1:{options.ui_port}:{UI}"]
    args += ["-v", f"{VOLUME}:{DATA}", "--add-host", "host.docker.internal:host-gateway"]
    for k, v in sorted(env(options).items()):
        args += ["-e", f"{k}={v}"]
    layout = hashlib.sha256("\0".join([*args, options.image]).encode()).hexdigest()[:16]
    labels = ["--label", "factory.memory=hindsight", "--label", f"factory.config={layout}"]
    return [*args, *labels, options.image], layout


def start(docker: Docker, options: Any) -> None:
    """Pull, (re)create and start the container; blocking (seconds, minutes on first pull)."""
    docker.ensure_running()
    if not docker.image_exists(options.image):
        docker.run("pull", options.image, timeout=1800)
    args, layout = create_args(options)
    label = docker.container_label(NAME, "factory.config")
    if label is not None and label != layout:
        docker.remove(NAME)
        label = None
    if label is None:
        docker.create(args)
    if docker.container_state(NAME) != "running":
        docker.start(NAME)


def outdated_once(docker: Docker, options: Any) -> bool:
    """Once per process: does the running container carry other settings than these?"""
    global _checked
    with _lock:
        if _checked:
            return False
        _checked = True
    label = docker.container_label(NAME, "factory.config")
    return label is not None and label != create_args(options)[1]


def start_in_background(docker: Docker, options: Any) -> None:
    """Start once; later calls while it is starting do nothing."""
    global _starting
    with _lock:
        if _starting is not None and _starting.is_alive():
            return

        def run() -> None:
            global _error
            try:
                start(docker, options)
            except DockerError as exc:
                _error = str(exc)

        _starting = threading.Thread(target=run, name="hindsight-start", daemon=True)
        _starting.start()


def starting() -> bool:
    return _starting is not None and _starting.is_alive()


def take_error() -> str:
    """The last start failure, once (the next question tries again)."""
    global _error
    with _lock:
        err, _error = _error, ""
    return err


def touch(docker: Docker, idle_minutes: int) -> None:
    """Stop the container after ``idle_minutes`` without use (0: keep it running)."""
    global _timer
    with _lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
        if idle_minutes <= 0:
            return
        _timer = threading.Timer(idle_minutes * 60, docker.stop, args=(NAME,))
        _timer.daemon = True
        _timer.start()


def reset() -> None:
    """Forget the state (tests)."""
    global _starting, _error, _timer, _checked
    with _lock:
        if _timer is not None:
            _timer.cancel()
        _starting, _error, _timer, _checked = None, "", None, False
