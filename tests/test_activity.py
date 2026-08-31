"""The activity log must name operations and never expose their payloads."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from fastmcp import FastMCP
from fastmcp.client import Client

from qiao.activity import _clean, _label, ActivityLogMiddleware

SECRET = "correct-horse-battery-staple-9931"


def _ctx(method=None, name=None):
    message = SimpleNamespace(name=name) if name is not None else None
    return SimpleNamespace(method=method, message=message)


def test_label_prefers_the_request_headers(monkeypatch):
    """When the client sends Mcp-Method/Mcp-Name, the parsed body is never read."""
    monkeypatch.setattr(
        "qiao.activity.get_http_headers",
        lambda: {"mcp-method": "tools/call", "mcp-name": "add"},
    )
    # The parsed message says something else; the headers must win, proving the
    # label does not depend on deserializing the body.
    assert _label(_ctx(method="notifications/initialized", name="wrong")) == "tools/call add"


def test_label_falls_back_to_the_parsed_message_without_headers(monkeypatch):
    """A stdio client sends no HTTP headers; observability must survive that."""
    monkeypatch.setattr("qiao.activity.get_http_headers", lambda: {})
    assert _label(_ctx(method="tools/call", name="echo")) == "tools/call echo"
    assert _label(_ctx(method="tools/list", name=None)) == "tools/list"
    assert _label(_ctx(method=None, name=None)) == "?"


def test_clean_strips_control_characters_and_caps_length():
    # A CRLF in a header value could otherwise forge a second log line.
    assert _clean("tools/call\r\nFAKE ok in 0ms") == "tools/callFAKE ok in 0ms"
    assert len(_clean("x" * 500)) == 80
    assert _clean("") is None
    assert _clean("   ") is None
    assert _clean(None) is None


@pytest.fixture
def server():
    mcp = FastMCP("activity-test")

    @mcp.tool
    def stash(token: str) -> str:
        return f"kept {len(token)} chars"

    @mcp.tool
    def explode(token: str) -> str:
        raise ValueError(f"backend refused the value {token!r}")

    mcp.add_middleware(ActivityLogMiddleware())
    return mcp


async def test_logs_the_tool_name(server, caplog):
    with caplog.at_level(logging.INFO, logger="qiao.activity"):
        async with Client(server) as c:
            await c.call_tool("stash", {"token": SECRET})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "tools/call stash" in text
    assert " ok in " in text


async def test_never_logs_arguments(server, caplog):
    with caplog.at_level(logging.INFO, logger="qiao.activity"):
        async with Client(server) as c:
            await c.call_tool("stash", {"token": SECRET})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert SECRET not in text
    assert "token" not in text


async def test_failure_records_the_type_not_the_message(server, caplog):
    """A backend's error text can quote the very argument that caused it."""
    with caplog.at_level(logging.INFO, logger="qiao.activity"):
        async with Client(server) as c:
            with pytest.raises(Exception):
                await c.call_tool("explode", {"token": SECRET})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "tools/call explode" in text
    assert "failed" in text
    assert SECRET not in text
    assert "refused the value" not in text


async def test_logs_non_tool_operations_too(server, caplog):
    with caplog.at_level(logging.INFO, logger="qiao.activity"):
        async with Client(server) as c:
            await c.list_tools()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "tools/list" in text


async def test_the_framing_headers_reach_the_middleware_over_real_http(monkeypatch):
    """The one link the unit tests cannot cover: that get_http_headers actually
    sees Mcp-Method/Mcp-Name where on_message runs. Proven against a real HTTP
    server and a real client, because the fastmcp source does not settle whether
    the request context is populated at that point — this project has been wrong
    about connector/transport behavior from reading source before.
    """
    import socket
    import threading
    import time

    import httpx
    import uvicorn

    import qiao.activity as activity

    seen: list[dict] = []
    real = activity.get_http_headers
    monkeypatch.setattr(
        "qiao.activity.get_http_headers",
        lambda: seen.append(dict(real())) or seen[-1],
    )

    mcp = FastMCP("hdr-integration")

    @mcp.tool
    def ping() -> str:
        return "pong"

    mcp.add_middleware(activity.ActivityLogMiddleware())

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(mcp.http_app(), host="127.0.0.1", port=port, log_level="error")
    )
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(200):
        try:
            httpx.get(f"http://127.0.0.1:{port}/", timeout=0.5, trust_env=False)
            break
        except Exception:
            time.sleep(0.05)

    async with Client(f"http://127.0.0.1:{port}/mcp") as c:
        await c.call_tool("ping", {})
    server.should_exit = True

    assert any(
        h.get("mcp-method") == "tools/call" and h.get("mcp-name") == "ping"
        for h in seen
    ), f"middleware never saw the framing headers; saw: {seen}"


def test_run_gives_the_qiao_logger_a_handler(tmp_path, monkeypatch):
    """Without this the activity lines vanish: frameworks configure only their own."""
    import logging

    from qiao.cli import main
    from qiao.config import EXAMPLE_CONFIG

    cfg = tmp_path / "qiao.toml"
    cfg.write_text(
        EXAMPLE_CONFIG.replace('password_hash = ""', 'password_hash = "scrypt$1$1$1$a$b"')
        .replace('script = "/path/to/your_mcp_server.py"', f'script = "{tmp_path}/s.py"')
    )
    logging.getLogger("qiao").handlers.clear()

    started: dict = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: started.update(kw))
    monkeypatch.setattr("qiao.server.build_bridge", lambda *a, **k: type(
        "B", (), {"http_app": lambda self: None})())

    main(["run", "-c", str(cfg)])

    qiao_log = logging.getLogger("qiao")
    assert qiao_log.handlers, "qiao logger must get a handler or activity lines are lost"
    assert qiao_log.level == logging.INFO


def test_run_outlives_a_proxy_connection_pool(tmp_path, monkeypatch):
    """A keep-alive shorter than the front proxy's idle timeout produces 502s
    that leave no trace on this side — the proxy reuses a socket we closed."""
    from qiao.cli import KEEP_ALIVE_SECONDS, main
    from qiao.config import EXAMPLE_CONFIG

    cfg = tmp_path / "qiao.toml"
    cfg.write_text(
        EXAMPLE_CONFIG.replace('password_hash = ""', 'password_hash = "scrypt$1$1$1$a$b"')
    )
    started: dict = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: started.update(kw))
    monkeypatch.setattr(
        "qiao.server.build_bridge",
        lambda *a, **k: type("B", (), {"http_app": lambda self: None})(),
    )

    main(["run", "-c", str(cfg)])

    # Caddy's reverse_proxy default is 2 minutes; uvicorn's own default is 5s.
    assert started["timeout_keep_alive"] == KEEP_ALIVE_SECONDS
    assert KEEP_ALIVE_SECONDS > 120
