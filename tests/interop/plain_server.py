"""A kit server with plain tools only, for the mcpfs interop check.

The demo and example servers have no tool that runs in one call without a question,
an upload or a task. This server adds two. If PLAIN_SKILLS_DIR is set, it also serves the
skills there, so the check can use a catalog large enough to need more than one page.

    PLAIN_PORT=8770 PLAIN_SKILLS_DIR=/path/to/skills uv run python tests/interop/plain_server.py
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import uvicorn

from mcp_extensions_kit import ExtensionServer, ToolCall, ToolOutput

PORT = int(os.environ.get("PLAIN_PORT", "8770"))

server = ExtensionServer(
    "plain",
    keys=[os.urandom(32)],
    data_dir=Path(tempfile.mkdtemp(prefix="mcp-kit-plain-")),
    public_url=f"http://127.0.0.1:{PORT}",
    skills_dir=os.environ.get("PLAIN_SKILLS_DIR") or None,
)


@server.tool(
    "greet",
    description="Greet someone, optionally more than once and in capitals.",
    input_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "times": {"type": "integer", "minimum": 1, "maximum": 5},
            "loud": {"type": "boolean"},
        },
        "required": ["name"],
    },
)
async def greet(call: ToolCall) -> ToolOutput:
    text = f"Hello, {call.arguments['name']}!"
    if call.arguments.get("loud"):
        text = text.upper()
    return ToolOutput("\n".join([text] * call.arguments.get("times", 1)))


@server.tool(
    "add",
    description="Add two numbers and return the sum as structured content.",
    input_schema={
        "type": "object",
        "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        "required": ["a", "b"],
    },
)
async def add(call: ToolCall) -> ToolOutput:
    total = call.arguments["a"] + call.arguments["b"]
    return ToolOutput(str(total), structured={"sum": total})


app = server.asgi_app()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False)
