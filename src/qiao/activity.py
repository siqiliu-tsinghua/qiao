"""Activity logging: what was called, never what was passed.

An operator needs to know that a tool ran, which one, and whether it worked —
to see the bridge is alive, and to have something to look at when a connector
misbehaves. None of that requires the arguments.

Arguments are exactly what qiao must not record. The gateway does not know what
the backend does, so it cannot know whether a tool's inputs are a search term or
a private key. Turning on a framework's debug logging to see method names sweeps
the payloads in with them; this middleware exists so that is never the trade.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware, MiddlewareContext

logger = logging.getLogger("qiao.activity")

_MAX_LABEL_PART = 80


def _clean(value: Any) -> str | None:
    """A short, single-line rendering of a client-supplied label part.

    The method and operation names come from the client, so they are sanitized
    before reaching a log line: non-printable characters are dropped — a CRLF
    would otherwise forge a second log entry — and the length is capped.
    """
    if not isinstance(value, str):
        return None
    cleaned = "".join(c for c in value if c.isprintable()).strip()
    return cleaned[:_MAX_LABEL_PART] or None


def _label(context: MiddlewareContext[Any]) -> str:
    """`method`, plus the operation name — read from the request headers.

    The `2026-07-28` spec puts the method and operation names in the `Mcp-Method`
    and `Mcp-Name` request headers precisely so a middlebox can observe them
    without parsing the body, and both current connectors (ChatGPT and Claude)
    send them. Reading them here keeps the activity log provably independent of
    the payload: with the headers present, this never touches the deserialized
    message at all. The parsed `.method`/`.name` are the fallback for a message
    that arrives without them (a stdio client, a future one), and even those are
    framing — the operation requested, already implied by the backend's tool
    list — never `.arguments`.
    """
    headers = get_http_headers()  # never raises; {} when there is no HTTP request
    method = (
        _clean(headers.get("mcp-method"))
        or _clean(getattr(context, "method", None))
        or "?"
    )
    name = _clean(headers.get("mcp-name")) or _clean(
        getattr(getattr(context, "message", None), "name", None)
    )
    return f"{method} {name}" if name else method


class ActivityLogMiddleware(Middleware):
    """Log one line per MCP message: the operation, the outcome, the duration."""

    async def on_message(self, context: MiddlewareContext[Any], call_next: Any) -> Any:
        label = _label(context)
        started = time.perf_counter()
        try:
            result = await call_next(context)
        except Exception as exc:
            # The type alone, not the message: a backend's error text can quote
            # the arguments that caused it.
            logger.info(
                "%s failed (%s) in %dms",
                label,
                type(exc).__name__,
                (time.perf_counter() - started) * 1000,
            )
            raise
        logger.info("%s ok in %dms", label, (time.perf_counter() - started) * 1000)
        return result
