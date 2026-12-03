"""A demo server with one tool for each feature.

Run it, then run demo_client.py in another terminal:

    uv run python examples/demo_server.py
    uv run python examples/demo_client.py

The key is generated at every start, so state and URLs from an earlier run stop working.
Real servers must load their keys from a secret store and keep them across restarts.
"""

from __future__ import annotations

import csv
import os
import tempfile
from io import StringIO
from pathlib import Path
from typing import TypedDict

import uvicorn
from langgraph.graph import END, START, StateGraph

from mcp_extensions_kit import (
    ExtensionServer,
    FileSpec,
    FormRequest,
    OutputFile,
    ToolCall,
    ToolOutput,
    ask_user,
)

HERE = Path(__file__).parent
PORT = int(os.environ.get("DEMO_PORT", "8765"))
BASE = f"http://127.0.0.1:{PORT}"

server = ExtensionServer(
    "demo",
    keys=[os.urandom(32)],
    data_dir=Path(tempfile.mkdtemp(prefix="mcp-kit-demo-")),
    public_url=BASE,
    skills_dir=HERE / "skills",
)

CONFIRM = {"type": "object", "properties": {"confirm": {"type": "boolean"}}, "required": ["confirm"]}


# Elicitation: ask before a destructive action, and make the action happen at most once.
@server.tool(
    "delete_project",
    description="Delete a project after the user confirms.",
    input_schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
)
async def delete_project(call: ToolCall) -> ToolOutput:
    name = call.arguments["name"]
    answer = call.ask("confirm", FormRequest(f"Delete the project {name}?", CONFIRM))
    if not answer.accepted or not answer.content["confirm"]:
        return ToolOutput(f"Kept {name}.")
    await call.once()  # after the last question, just before the side effect
    return ToolOutput(f"Deleted {name}.")


# File uploads and downloads: count CSV data records and return a summary file.
@server.tool(
    "summarize_csv",
    description="Count the rows of a CSV file and return a summary file.",
    input_schema={"type": "object", "properties": {}, "required": ["file"]},
    files={"file": FileSpec(("text/csv", "text/plain"), max_size=10_000_000)},
)
async def summarize_csv(call: ToolCall) -> ToolOutput:
    data = call.files["file"].data
    source = StringIO(data.decode("utf-8", "replace"), newline="")
    # This demo parses CSV only here. The field size limit is shared across threads.
    previous_limit = csv.field_size_limit()
    csv.field_size_limit(max(previous_limit, len(data)))
    try:
        records = csv.reader(source)
        next(records, None)  # Skip the header if present.
        rows = sum(1 for _ in records)
    finally:
        csv.field_size_limit(previous_limit)
    summary = f"rows,{rows}\n".encode()
    summary_file = OutputFile("summary.csv", "text/csv", summary)
    return ToolOutput(f"The file has {rows} data rows.", files=[summary_file])


# Tasks: a LangGraph workflow that asks for approval half way through.
class Plan(TypedDict, total=False):
    topic: str
    outline: str
    approved: bool


def draft(state: Plan) -> Plan:
    return {"outline": f"1. Why {state['topic']}  2. How  3. Next steps"}


def review(state: Plan) -> Plan:
    answer = ask_user(FormRequest(f"Publish this outline? {state['outline']}", CONFIRM))
    return {"approved": answer.accepted and answer.content["confirm"]}


builder = StateGraph(Plan)
builder.add_node("draft", draft)
builder.add_node("review", review)
builder.add_edge(START, "draft")
builder.add_edge("draft", "review")
builder.add_edge("review", END)

server.graph_tool(
    "plan_article",
    builder,
    description="Draft an article outline and ask for approval.",
    input_schema={"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]},
)

app = server.asgi_app()

if __name__ == "__main__":
    # access_log=False: file URLs carry their own authorization and must not reach the log.
    uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False)
