"""Configuration: one TOML file, with secrets overridable from the environment."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ENV_PASSWORD_HASH = "QIAO_PASSWORD_HASH"

# Mirrors what fastmcp's Client accepts. Every pre-2026 protocol version is
# "legacy" — you cannot name a specific handshake-era version here, which is the
# mistake worth catching before the backend is even launched. fastmcp is the
# authority; if it gains an era, this list follows.
BACKEND_MODES = ("legacy", "auto", "2026-07-28")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9000
DEFAULT_DB = "qiao_oauth.db"
# Seconds a per-client backend may sit unused before it is recycled. Only read
# when per_client_process is on; see qiao.backends.
DEFAULT_IDLE_TIMEOUT = 900.0


class ConfigError(Exception):
    """Configuration is missing or self-contradictory."""


@dataclass
class BackendConfig:
    """How to launch or reach the MCP server being bridged."""

    script: str | None = None
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    mode: str | None = None
    per_client_process: bool = False
    per_client_idle_timeout: float = DEFAULT_IDLE_TIMEOUT

    def target(self) -> Any:
        """The value to hand to ``create_proxy``."""
        chosen = [k for k in ("script", "command", "url") if getattr(self, k)]
        if len(chosen) != 1:
            raise ConfigError(
                "[backend] needs exactly one of script, command, or url "
                f"(got: {', '.join(chosen) or 'none'})"
            )
        if self.script:
            return self.script
        if self.url:
            return self.url
        server: dict[str, Any] = {"command": self.command}
        if self.args:
            server["args"] = self.args
        if self.env:
            server["env"] = self.env
        return {"mcpServers": {"backend": server}}


@dataclass
class Config:
    base_url: str
    password_hash: str
    backend: BackendConfig
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    db_path: str = DEFAULT_DB
    server_name: str = "qiao"

    @classmethod
    def load(cls, path: str | Path) -> Config:
        path = Path(path)
        try:
            raw = tomllib.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            raise ConfigError(f"No config file at {path}") from None
        except PermissionError:
            # A deployed config is owned by root and readable only by the
            # service group, so this is the expected outcome of running a CLI
            # command against it as yourself. Say so rather than raising.
            raise ConfigError(
                f"Cannot read {path}: permission denied — try again with sudo"
            ) from None
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path} is not valid TOML: {exc}") from None
        return cls.from_dict(raw, source=str(path))

    @classmethod
    def from_dict(cls, raw: dict[str, Any], source: str = "config") -> Config:
        base_url = raw.get("base_url")
        if not base_url:
            raise ConfigError(f"{source}: base_url is required")
        if not str(base_url).startswith(("http://", "https://")):
            raise ConfigError(f"{source}: base_url must be an http(s) URL")
        # The public URL is what discovery advertises and what `iss` echoes. A
        # loopback address here yields a bridge that answers curl and is
        # unreachable from a connector, which is a miserable thing to debug.
        if str(base_url).startswith("http://") and not _is_loopback(str(base_url)):
            raise ConfigError(
                f"{source}: base_url must use https for a non-loopback host — "
                "connectors will not accept a plaintext endpoint"
            )

        auth = raw.get("auth") or {}
        password_hash = os.environ.get(ENV_PASSWORD_HASH) or auth.get("password_hash")
        if not password_hash:
            raise ConfigError(
                f"{source}: set [auth].password_hash, or the {ENV_PASSWORD_HASH} "
                "environment variable. Generate one with: qiao hash-password"
            )

        backend_raw = raw.get("backend") or {}
        if not backend_raw:
            raise ConfigError(f"{source}: a [backend] section is required")
        backend = BackendConfig(
            script=backend_raw.get("script"),
            command=backend_raw.get("command"),
            args=list(backend_raw.get("args") or []),
            env={str(k): str(v) for k, v in (backend_raw.get("env") or {}).items()},
            url=backend_raw.get("url"),
            mode=backend_raw.get("mode"),
            per_client_process=bool(backend_raw.get("per_client_process", False)),
            per_client_idle_timeout=float(
                backend_raw.get("per_client_idle_timeout", DEFAULT_IDLE_TIMEOUT)
            ),
        )
        backend.target()  # surface a bad combination now, not at startup
        if backend.per_client_process and backend.url:
            # The option gives each client its own backend *process*, and a URL
            # backend is a process qiao does not start. Separate sessions to one
            # remote server isolate nothing that server does not isolate itself.
            raise ConfigError(
                f"{source}: [backend].per_client_process needs a backend qiao "
                "starts itself (script or command); with url = … the server is "
                "already running and qiao cannot give each client its own"
            )
        if backend.per_client_idle_timeout < 0:
            raise ConfigError(
                f"{source}: [backend].per_client_idle_timeout must not be "
                "negative (0 keeps every backend until qiao stops)"
            )
        if backend.mode is not None and backend.mode not in BACKEND_MODES:
            raise ConfigError(
                f"{source}: [backend].mode must be one of {', '.join(BACKEND_MODES)} "
                f"(got {backend.mode!r}). A backend speaking any pre-2026 protocol "
                'version — 2024-11-05, 2025-06-18 — is mode = "legacy".'
            )

        server = raw.get("server") or {}
        return cls(
            base_url=str(base_url).rstrip("/"),
            password_hash=str(password_hash),
            backend=backend,
            host=str(server.get("host", DEFAULT_HOST)),
            port=int(server.get("port", DEFAULT_PORT)),
            db_path=str(auth.get("db_path", DEFAULT_DB)),
            server_name=str(raw.get("name", "qiao")),
        )


def _is_loopback(url: str) -> bool:
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


EXAMPLE_CONFIG = """\
# qiao — bridge a local stdio MCP server to a public HTTPS + OAuth endpoint

# The public URL clients reach. This is what the OAuth discovery documents
# advertise, so it must be the address a connector can actually resolve —
# not the local bind address below.
base_url = "https://qiao.example.com"
name = "qiao"

[auth]
# Generate with: qiao hash-password
# Can also be supplied as the QIAO_PASSWORD_HASH environment variable, which
# takes precedence and keeps the hash out of this file.
password_hash = ""
db_path = "qiao_oauth.db"

[server]
# Where qiao listens locally. Put a TLS-terminating reverse proxy in front;
# this port should not be exposed to the internet.
host = "127.0.0.1"
port = 9000

[backend]
# Exactly one of script / command / url.
script = "/path/to/your_mcp_server.py"

# command = "/usr/local/bin/some-mcp-server"
# args = ["--flag", "value"]
# env = { SOME_VAR = "value" }

# Protocol era spoken to the backend: "legacy", "auto", or "2026-07-28".
# Leave unset to mirror whatever era the incoming client negotiated. Pin it when
# the backend only speaks one era, or a modern client will negotiate something
# the backend cannot answer. Every pre-2026 version (2024-11-05, 2025-06-18, …)
# is "legacy" — you cannot name a specific one.
# mode = "legacy"

# One backend process serves every client by default, so whatever your server
# keeps between calls is shared by all of them. For many servers that is the
# point. Turn this on to give each client its own backend process instead —
# each connector then gets its own copy of whatever the server remembers.
# Needs a backend qiao starts itself (script or command), not url.
# per_client_process = true

# How long one client's backend may sit unused before it is recycled, in
# seconds. Only read when per_client_process is on. 0 keeps every backend until
# qiao stops. A backend is never recycled while a call is running on it.
# per_client_idle_timeout = 900
"""
