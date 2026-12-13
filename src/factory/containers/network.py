"""Restricted network mode (DESIGN §9, AC-5.3): task containers reach only allow-listed hosts.

For a project with ``network: {mode: restricted}``:

- its task containers join ``factory-net-<project>``, a Docker ``--internal`` network with no
  route out;
- their only way out is ``factory-egress-<project>``, a tinyproxy container on that network and
  on the default bridge. It allows CONNECT/HTTP only to the allow-list: the LLM APIs, the package
  registries and the project's ``network.allow`` additions (each entry also covers subdomains);
- containers get ``HTTPS_PROXY``/``HTTP_PROXY`` (and lower-case and npm variants).

The proxy is recreated when the allow-list changes (its hash is a container label).
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from factory.containers.docker import Docker, DockerError
from factory.core.config import FactoryConfig
from factory.core.paths import FactoryPaths

PROXY_PORT = 8888
EGRESS_IMAGE = "factory/egress:1"  # bump with EGRESS_DOCKERFILE
EGRESS_DOCKERFILE = """\
FROM alpine:3.20
RUN apk add --no-cache tinyproxy
USER nobody
ENTRYPOINT ["tinyproxy", "-d", "-c", "/etc/factory-egress/tinyproxy.conf"]
"""

# What the agents need to work: the LLM CLIs' APIs and the common package registries.
DEFAULT_ALLOW = (
    # claude
    "anthropic.com",
    "claude.ai",
    # codex (ChatGPT sign-in uses chatgpt.com; API keys use api.openai.com)
    "openai.com",
    "chatgpt.com",
    # gemini
    "generativelanguage.googleapis.com",
    "cloudcode-pa.googleapis.com",
    "oauth2.googleapis.com",
    # package registries
    "registry.npmjs.org",
    "registry.yarnpkg.com",
    "pypi.org",
    "files.pythonhosted.org",
    "proxy.golang.org",
    "sum.golang.org",
    "crates.io",
    "rubygems.org",
    "repo.maven.apache.org",
    "repo1.maven.org",
)

_HOST = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


class NetworkError(DockerError):
    """Restricted network setup failed (a DockerError: the task fails with this message)."""


def network_name(project_id: str) -> str:
    return f"factory-net-{project_id}"


def proxy_name(project_id: str) -> str:
    return f"factory-egress-{project_id}"


def allow_list(cfg: FactoryConfig) -> list[str]:
    out: list[str] = []
    for raw in (*DEFAULT_ALLOW, *cfg.network.allow):
        host = raw.strip().lower().rstrip(".")
        if not _HOST.match(host):
            raise NetworkError(
                f"network.allow: {raw!r} is not a host name (e.g. api.stripe.com or stripe.com)"
            )
        host = host.removeprefix("*.")
        if host not in out:
            out.append(host)
    return out


def filter_rules(hosts: list[str]) -> str:
    """tinyproxy filter (extended regex, matched against the host): each host and its
    subdomains."""
    return "".join(f"(^|\\.){re.escape(h)}$\n" for h in hosts)


def tinyproxy_conf() -> str:
    return (
        f"Port {PROXY_PORT}\n"
        "Listen 0.0.0.0\n"
        "Timeout 900\n"
        "MaxClients 200\n"
        "DisableViaHeader Yes\n"
        "LogLevel Connect\n"
        "FilterDefaultDeny Yes\n"
        "FilterType ere\n"
        "FilterCaseSensitive No\n"
        'Filter "/etc/factory-egress/filter"\n'
        "ConnectPort 443\n"
        "ConnectPort 80\n"
    )


def proxy_env(project_id: str) -> dict[str, str]:
    url = f"http://{proxy_name(project_id)}:{PROXY_PORT}"
    no_proxy = "localhost,127.0.0.1"
    return {
        "HTTPS_PROXY": url,
        "HTTP_PROXY": url,
        "https_proxy": url,
        "http_proxy": url,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
        "npm_config_proxy": url,
        "npm_config_https_proxy": url,
    }


@dataclass
class Egress:
    """Set up (idempotently) the internal network and the egress proxy of one project."""

    paths: FactoryPaths
    docker: Docker

    def ensure(self, project_id: str, cfg: FactoryConfig) -> dict[str, str]:
        """Returns the env the task container needs."""
        hosts = allow_list(cfg)
        digest = hashlib.sha256("\n".join(hosts).encode()).hexdigest()[:12]
        conf_dir = self.paths.home / "egress" / project_id
        conf_dir.mkdir(parents=True, exist_ok=True)
        (conf_dir / "tinyproxy.conf").write_text(tinyproxy_conf(), encoding="utf-8")
        (conf_dir / "filter").write_text(filter_rules(hosts), encoding="utf-8")
        (conf_dir / "allow.txt").write_text("\n".join(hosts) + "\n", encoding="utf-8")

        net = network_name(project_id)
        if self.docker.run("network", "inspect", net, check=False).code != 0:
            self.docker.run("network", "create", "--internal", "--label", "factory.egress=1", net)
        self._image()
        name = proxy_name(project_id)
        current = self.docker.run(
            "inspect", "-f", '{{index .Config.Labels "factory.allow"}}', name, check=False
        )
        if current.code == 0 and current.out.strip() != digest:
            self.docker.remove(name)  # allow-list changed
        state = self.docker.container_state(name)
        if state is None:
            self.docker.create(
                [
                    "--name",
                    name,
                    "--label",
                    f"factory.allow={digest}",
                    "--label",
                    f"factory.project={project_id}",
                    "--label",
                    "factory.egress=1",
                    "--restart",
                    "unless-stopped",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--read-only",
                    "--tmpfs",
                    "/tmp",
                    "-v",
                    f"{conf_dir.resolve()}:/etc/factory-egress:ro",
                    EGRESS_IMAGE,
                ]
            )
            self.docker.run("network", "connect", net, name)
            self.docker.start(name)
        elif state != "running":
            self.docker.start(name)
        return proxy_env(project_id)

    def _image(self) -> None:
        if self.docker.image_exists(EGRESS_IMAGE):
            return
        with tempfile.TemporaryDirectory() as tmp:
            dockerfile = Path(tmp) / "Dockerfile"
            dockerfile.write_text(EGRESS_DOCKERFILE, encoding="utf-8")
            try:
                self.docker.build(context=Path(tmp), dockerfile=dockerfile, tag=EGRESS_IMAGE)
            except DockerError as exc:
                raise NetworkError(f"building the egress proxy image failed: {exc}") from exc
