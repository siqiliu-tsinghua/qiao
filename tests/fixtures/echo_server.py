"""A trivial stdio MCP server used as a stand-in upstream during development.

Deliberately dumb: two tools, no state, no dependencies beyond fastmcp. Its only
job is to give the bridge something real to proxy so that transport and auth can
be exercised without involving a heavyweight backend.
"""

import asyncio

from fastmcp import Context, FastMCP

mcp = FastMCP("echo-backend")


@mcp.tool
def echo(text: str) -> str:
    """Return the text unchanged."""
    return text


@mcp.tool
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


@mcp.tool
async def drip(ctx: Context, steps: int = 4, delay: float = 1.0) -> str:
    """Report progress slowly.

    Exists to prove the deployed chain streams: a reverse proxy that buffers
    responses delivers every notification at once when the call finishes, which
    looks identical to a working server until something takes a long time.
    """
    for i in range(steps):
        await ctx.report_progress(progress=i + 1, total=steps, message=f"step {i + 1}")
        await asyncio.sleep(delay)
    return f"dripped {steps}"


if __name__ == "__main__":
    mcp.run()
