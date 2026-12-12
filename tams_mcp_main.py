"""
TAMS MCP Server Entry Point.

Runs the Model Context Protocol (MCP) JSON-RPC 2.0 server over stdio so
external AI agents (Claude Desktop, Cursor, Antigravity, etc.) can read
and manage TAMS coaching center data, including bulk student imports from
sheet photos.
"""

from app.services.mcp_server import run_mcp_stdio


def main() -> None:
    run_mcp_stdio()


if __name__ == "__main__":
    main()
