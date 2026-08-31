"""A stdio MCP server that keeps state, for testing how backends are shared.

Two tools are enough to tell the two arrangements apart: `whoami` reports the
process, and `remember`/`recall` hold a value in it. Clients that land on one
backend see one pid and each other's values; clients with their own backend see
different pids and nothing of each other's.
"""

import os

from fastmcp import FastMCP

mcp = FastMCP("stateful-backend")

_remembered: dict[str, str] = {}


@mcp.tool
def whoami() -> int:
    """Return the pid of the process serving this call."""
    return os.getpid()


@mcp.tool
def remember(key: str, value: str) -> str:
    """Store a value in this process."""
    _remembered[key] = value
    return value


@mcp.tool
def recall(key: str) -> str:
    """Read back a value stored in this process, or "" if there is none."""
    return _remembered.get(key, "")


if __name__ == "__main__":
    mcp.run()
