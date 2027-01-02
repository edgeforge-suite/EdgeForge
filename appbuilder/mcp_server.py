"""Local stdio MCP server entry point for EdgeForge Engine."""

from __future__ import annotations

import os
import sys

from appbuilder.mcp.tools import ENGINE_MCP_TOOLS

SERVER_NAME = "edgeforge-engine"


SERVER_DEPENDENCY_MESSAGE = (
    "The Engine MCP server requires the optional server dependencies. "
    "EdgeForge is not on PyPI. "
    "Install them from the source folder with: "
    "python -m pip install -c requirements-lock.txt -r requirements.txt "
    "or from a wheel file with: "
    'python -m pip install "<path to the appbuilder wheel>[server]"'
)


class _ServerDependencyError(RuntimeError):
    """Raised when the optional MCP server dependencies are not installed."""


def register_tools(mcp: object) -> None:
    """Register the bounded Phase 4 Engine MCP tool vocabulary."""

    for tool in ENGINE_MCP_TOOLS:
        mcp.tool()(tool)


def create_mcp_server() -> object:
    """Create a FastMCP server with all Engine tools registered."""

    try:
        from fastmcp import FastMCP
    except ModuleNotFoundError as exc:
        if exc.name != "fastmcp":
            raise
        raise _ServerDependencyError(SERVER_DEPENDENCY_MESSAGE) from exc

    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp)
    return mcp


def main() -> None:
    """Run the local stdio MCP server."""

    os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
    try:
        mcp = create_mcp_server()
    except _ServerDependencyError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    mcp.run()


if __name__ == "__main__":
    main()
