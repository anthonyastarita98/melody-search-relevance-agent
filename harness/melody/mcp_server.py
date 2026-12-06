"""stdio MCP server. Same tools the pages and the chat call.

Run: python -m melody.mcp_server
from the harness directory.
"""

from __future__ import annotations

import asyncio
import json
import sys

from melody.tools import call_tool, schemas

PROTOCOL = "2024-11-05"


def _send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


async def _handle(message: dict) -> None:
    method = message.get("method")
    msg_id = message.get("id")
    if method and method.startswith("notifications/"):
        return
    if method == "initialize":
        _send({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "melody", "version": "0.1.0"},
            },
        })
        return
    if method == "tools/list":
        _send({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": schemas()}})
        return
    if method == "tools/call":
        params = message.get("params") or {}
        try:
            result = await call_tool(params.get("name", ""), params.get("arguments") or {})
            text = json.dumps(result)
            _send({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            })
        except Exception as exc:
            _send({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
            })
        return
    if msg_id is not None:
        _send({
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Unknown method {method}"},
        })


def main() -> None:
    async def loop() -> None:
        while True:
            line = sys.stdin.readline()
            if not line:
                return
            line = line.strip()
            if not line:
                continue
            await _handle(json.loads(line))

    asyncio.run(loop())


if __name__ == "__main__":
    main()
