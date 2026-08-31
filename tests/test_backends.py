"""How a backend is shared between clients: one process, or one each.

The interesting assertions are about pids. A tool that reports its own process
is the only witness that cannot be faked by a well-behaved server, and the whole
feature is about which process a call lands in.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from fastmcp.client import Client
from fastmcp.client.auth import BearerAuth

from qiao.backends import _retire_idle, per_client_client_factory
from qiao.config import Config, ConfigError
from qiao.passwords import hash_password
from qiao.server import build_bridge

from .test_oauth import PASSWORD, Harness, _free_port

STATEFUL = os.path.join(os.path.dirname(__file__), "fixtures", "stateful_server.py")


def _serve(bridge, base: str, port: int) -> None:
    server = uvicorn.Server(
        uvicorn.Config(
            bridge.http_app(), host="127.0.0.1", port=port, log_level="error"
        )
    )
    threading.Thread(target=server.run, daemon=True).start()
    probe = httpx.Client(timeout=1, trust_env=False)
    for _ in range(200):
        try:
            probe.get(f"{base}/.well-known/oauth-authorization-server")
            return
        except Exception:
            time.sleep(0.05)
    raise RuntimeError("test server never came up")


@pytest.fixture
def bridge_factory(tmp_path):
    """Start a qiao over the stateful stdio backend, sharing or not."""

    def start(*, per_client_process: bool) -> Harness:
        port = _free_port()
        base = f"http://127.0.0.1:{port}"
        bridge = build_bridge(
            STATEFUL,
            base_url=base,
            password_hash=hash_password(PASSWORD),
            db_path=str(tmp_path / f"oauth-{port}.db"),
            per_client_process=per_client_process,
            log_activity=False,
        )
        _serve(bridge, base, port)
        return Harness(base, bridge.auth)

    return start


async def _call(harness: Harness, token: dict, tool: str, **args):
    url = f"{harness.base}/mcp"
    async with Client(url, auth=BearerAuth(token["access_token"])) as c:
        result = await c.call_tool(tool, args)
    return result.data


async def test_one_backend_serves_every_client_by_default(bridge_factory):
    """The default, and a feature: a stateful server usable from two clients."""
    harness = bridge_factory(per_client_process=False)
    alice, bob = harness.full_login(), harness.full_login()

    assert await _call(harness, alice, "whoami") == await _call(
        harness, bob, "whoami"
    )

    await _call(harness, alice, "remember", key="k", value="from alice")
    assert await _call(harness, bob, "recall", key="k") == "from alice"


async def test_per_client_process_gives_each_client_its_own_backend(bridge_factory):
    harness = bridge_factory(per_client_process=True)
    alice, bob = harness.full_login(), harness.full_login()

    alice_pid = await _call(harness, alice, "whoami")
    bob_pid = await _call(harness, bob, "whoami")
    assert alice_pid != bob_pid

    # A client keeps its own backend across calls; the identity is the OAuth
    # client_id, not the protocol session, and claude.ai opens a new session per
    # call. Keying on the session would hand this client a new process here.
    assert await _call(harness, alice, "whoami") == alice_pid

    await _call(harness, alice, "remember", key="k", value="from alice")
    assert await _call(harness, bob, "recall", key="k") == ""
    assert await _call(harness, alice, "recall", key="k") == "from alice"


async def test_a_refreshed_client_keeps_its_backend(bridge_factory):
    """Same client_id, new token: still the same process, not a new one."""
    harness = bridge_factory(per_client_process=True)
    client_id = harness.register()
    first = harness.full_login(client_id=client_id)
    second = harness.full_login(client_id=client_id)
    assert first["access_token"] != second["access_token"]

    assert await _call(harness, first, "whoami") == await _call(
        harness, second, "whoami"
    )


def test_the_fastmcp_factory_hook_is_still_there():
    """Fails loudly if fastmcp moves what qiao.backends reaches for.

    per_client_client_factory goes through a private helper on purpose — it is
    what create_proxy itself calls, and it carries the protocol-era mirroring.
    An upgrade that renames it must not degrade into silently sharing.
    """
    from fastmcp.server.providers.proxy import _create_client_factory

    assert callable(_create_client_factory)
    factory = per_client_client_factory(STATEFUL)
    assert factory.lanes == {}


def _lane(last_used: float, active: int | None = 0):
    """A stand-in for one client's backend, recording whether it was closed."""
    closed = []

    async def disconnect() -> None:
        closed.append(True)

    transport = SimpleNamespace(_active_sessions=active, disconnect=disconnect)
    return SimpleNamespace(
        last_used=last_used, transport=transport, build=None, closed=closed
    )


async def test_an_idle_backend_is_retired():
    lane = _lane(last_used=0.0)
    lanes = {"gone": lane}
    _retire_idle(lanes, now=1000.0, idle_timeout=10.0, keep="other")
    assert lanes == {}
    await asyncio.sleep(0)  # let the fire-and-forget teardown run
    assert lane.closed == [True]


async def test_a_busy_backend_is_never_retired():
    """A long call can outlive the timeout with nothing else on its lane."""
    lane = _lane(last_used=0.0, active=1)
    lanes = {"busy": lane}
    _retire_idle(lanes, now=1000.0, idle_timeout=10.0, keep="other")
    assert set(lanes) == {"busy"}
    await asyncio.sleep(0)
    assert lane.closed == []


async def test_a_backend_fastmcp_no_longer_reports_on_is_left_alone():
    """If the session counter disappears, fail closed rather than kill a call."""
    lane = _lane(last_used=0.0, active=None)
    del lane.transport._active_sessions
    lanes = {"unknown": lane}
    _retire_idle(lanes, now=1000.0, idle_timeout=10.0, keep="other")
    assert set(lanes) == {"unknown"}


async def test_the_caller_being_served_is_never_retired():
    lanes = {"me": _lane(last_used=0.0)}
    _retire_idle(lanes, now=1000.0, idle_timeout=10.0, keep="me")
    assert set(lanes) == {"me"}


async def test_a_zero_timeout_keeps_every_backend():
    lanes = {"old": _lane(last_used=0.0)}
    _retire_idle(lanes, now=1e9, idle_timeout=0.0, keep="other")
    assert set(lanes) == {"old"}


def test_per_client_process_rejects_a_url_backend():
    raw = {
        "base_url": "https://qiao.example.com",
        "auth": {"password_hash": "x"},
        "backend": {"url": "https://upstream.example.com/mcp", "per_client_process": True},
    }
    with pytest.raises(ConfigError, match="starts itself"):
        Config.from_dict(raw)


def test_a_negative_idle_timeout_is_rejected():
    raw = {
        "base_url": "https://qiao.example.com",
        "auth": {"password_hash": "x"},
        "backend": {
            "script": "/tmp/server.py",
            "per_client_process": True,
            "per_client_idle_timeout": -1,
        },
    }
    with pytest.raises(ConfigError, match="negative"):
        Config.from_dict(raw)


def test_the_default_is_a_shared_backend():
    raw = {
        "base_url": "https://qiao.example.com",
        "auth": {"password_hash": "x"},
        "backend": {"script": "/tmp/server.py"},
    }
    config = Config.from_dict(raw)
    assert config.backend.per_client_process is False
    assert config.backend.per_client_idle_timeout == 900.0
