"""Giving each client its own backend process, when the deployment asks for it.

By default one backend process serves every client, so whatever the backend
keeps between calls — variables, open handles, a working directory — is shared
by every connector the owner has added. That is a feature for some MCP servers
and a hazard for others, which makes it a deployment choice rather than
something qiao should decide.

Turning the choice on gives each client its own long-lived backend process. The
mechanism is deliberately dull: qiao asks fastmcp for a separate client factory
per identity, and each factory builds its own transport, which spawns its own
process. Whether that process is a sandbox is the deployment's business — with
the socket-activated container recipe it is one container per client, and with a
plain command it is one more copy of that command.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastmcp.client import Client

logger = logging.getLogger("qiao.backend")

DEFAULT_IDLE_TIMEOUT = 900.0

# Calls that arrive without a verified token share one backend. A deployed qiao
# has none — the authorization server turns them away long before the proxy is
# reached — but an in-process test server has no auth at all, and a bridge built
# straight from `build_bridge` must still work.
ANONYMOUS = ""

# Tearing a backend down is fire-and-forget from a synchronous factory, and a
# task with no reference can be collected before it runs.
_pending: set[asyncio.Task[Any]] = set()


@dataclass
class _Lane:
    """One client's backend: how to build a session on it, and when it was used."""

    build: Callable[[], Client]
    last_used: float
    transport: Any = None


def per_client_client_factory(
    target: Any,
    *,
    mode: str | None = None,
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
) -> Callable[[], Client]:
    """Build a client factory that gives each OAuth client its own backend.

    **Identity is the OAuth ``client_id``**, which is the only stable name a
    connector has here. The protocol session is not usable for this: claude.ai
    opens a fresh one per tool call, and the 2026-07-28 era has no sessions at
    all, so keying on it would hand out a new backend per call and isolate a
    client from itself.

    ``idle_timeout`` recycles a backend that has gone quiet for that many
    seconds, so a connector the owner stopped using does not hold a process
    forever. Pass ``0`` to keep every backend until qiao itself stops. A backend
    is never torn down while a call is running on it.

    ``target`` must be something fastmcp can build a *fresh* transport from — a
    script path, a command config, a URL. Handing in an already-constructed
    ``Client`` would defeat the whole thing, since every lane would share its
    transport and therefore its process.
    """
    # Private, and reached for on purpose: this is exactly what create_proxy
    # calls, and going through it keeps the era mirroring that lets one
    # deployment serve a 2026-07-28 client and a handshake-era client off the
    # same backend. Rebuilding that here would fork the interesting half of
    # fastmcp's proxy. `test_backends.py` fails loudly if the import moves.
    from fastmcp.server.providers.proxy import _create_client_factory

    lanes: dict[str, _Lane] = {}

    def factory() -> Client:
        key = _client_identity()
        now = time.monotonic()
        _retire_idle(lanes, now=now, idle_timeout=idle_timeout, keep=key)
        lane = lanes.get(key)
        if lane is None:
            logger.info(
                "starting a backend for client %s", key or "<unauthenticated>"
            )
            lane = _Lane(
                build=_create_client_factory(target, mode=mode), last_used=now
            )
            lanes[key] = lane
        lane.last_used = now
        client = lane.build()
        # Every client from one factory shares that factory's transport, so this
        # is how the lane gets hold of the thing that owns the process.
        lane.transport = getattr(client, "transport", None)
        return client

    # Tests and future introspection want to see the lanes; nothing in the
    # request path reads this.
    factory.lanes = lanes  # type: ignore[attr-defined]
    return factory


def _client_identity() -> str:
    from fastmcp.server.dependencies import get_access_token

    try:
        token = get_access_token()
    except Exception:  # pragma: no cover - depends on fastmcp's context state
        return ANONYMOUS
    return getattr(token, "client_id", None) or ANONYMOUS


def _retire_idle(
    lanes: dict[str, _Lane], *, now: float, idle_timeout: float, keep: str
) -> None:
    if not idle_timeout:
        return
    for key, lane in list(lanes.items()):
        if key == keep or now - lane.last_used < idle_timeout:
            continue
        if _shut_down(lane):
            logger.info("retiring the idle backend for client %s", key or "<none>")
            del lanes[key]


def _shut_down(lane: _Lane) -> bool:
    """Close a lane's backend. False means it is busy and must be left alone."""
    transport = lane.transport
    if transport is None:
        return True
    # A long tool call can outlive the idle timeout with nothing else arriving
    # on its lane, and killing the process under it would surface as a dead
    # connection to the client. fastmcp counts live sessions on the transport;
    # if a future version stops, the guard fails closed and nothing is retired.
    if getattr(transport, "_active_sessions", None) != 0:
        return False
    disconnect = getattr(transport, "disconnect", None)
    if disconnect is None:
        return False
    try:
        task = asyncio.get_running_loop().create_task(disconnect())
    except RuntimeError:  # pragma: no cover - factory always runs in the loop
        return False
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return True
