"""Assembling the bridge: a stdio backend behind qiao's authorization server."""

from __future__ import annotations

from typing import Any

from pydantic import AnyHttpUrl

from fastmcp.server import create_proxy
from fastmcp.server.providers.proxy import FastMCPProxy

from qiao.activity import ActivityLogMiddleware
from qiao.backends import DEFAULT_IDLE_TIMEOUT, per_client_client_factory
from qiao.oauth import QiaoOAuthProvider


def build_bridge(
    backend: Any,
    *,
    base_url: AnyHttpUrl | str,
    password_hash: str,
    db_path: str = "qiao_oauth.db",
    mode: str | None = None,
    server_name: str = "qiao",
    log_activity: bool = True,
    per_client_process: bool = False,
    per_client_idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
    **settings: Any,
):
    """Wrap *backend* in an HTTP server that only the owner can reach.

    ``base_url`` must be the **public** URL clients reach, not the local bind
    address: it is what the discovery documents advertise and what the
    authorization response echoes back as ``iss``. Getting it wrong produces a
    server that works over curl and fails in a connector.

    Activity logging is on by default: one line per MCP message giving the
    operation and how it went, never the arguments. Pass ``log_activity=False``
    to silence it.

    ``mode`` pins the protocol era spoken to the backend: ``"legacy"``,
    ``"auto"``, or ``"2026-07-28"``. Left as None, FastMCP mirrors whatever era
    the incoming client negotiated — right when the backend can speak either,
    wrong when it only knows one. Note that every pre-2026 protocol version is
    ``"legacy"``; naming a specific one such as ``"2024-11-05"`` is rejected.

    ``per_client_process`` decides whether one backend process serves everyone
    (the default) or each client gets its own. Neither is safer in general: a
    shared backend is what makes a stateful server usable from several
    connectors at once, and a separate one is what stops them from seeing each
    other's state. See ``qiao.backends`` for what "client" means here.
    """
    provider = QiaoOAuthProvider(
        base_url=base_url,
        password_hash=password_hash,
        db_path=db_path,
        server_name=server_name,
    )
    if per_client_process:
        bridge = FastMCPProxy(
            client_factory=per_client_client_factory(
                backend, mode=mode, idle_timeout=per_client_idle_timeout
            ),
            auth=provider,
            **settings,
        )
    else:
        bridge = create_proxy(backend, mode=mode, auth=provider, **settings)
    if log_activity:
        # Names and outcomes only. Raising the framework's own log level would
        # show the same names and drag the payloads along with them.
        bridge.add_middleware(ActivityLogMiddleware())
    return bridge
