"""A loopback-only example for reviewing and issuing synthetic allocations."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph

from mcp_extensions_kit import (
    ExtensionServer,
    FileSpec,
    FormRequest,
    OutputFile,
    ToolCall,
    ToolOutput,
    ask_user,
)

from .backend import AllocationBackend

HERE = Path(__file__).parent
ISSUE_SCHEMA = {
    "type": "object",
    "properties": {"issue": {"type": "boolean", "title": "발행 승인"}},
    "required": ["issue"],
}


class AllocationState(MessagesState):
    document_id: str
    rows: list[tuple[str, int]]
    total: int
    outcome: str
    statement_id: str


def object_schema(field: str) -> dict:
    return {"type": "object", "properties": {field: {"type": "string"}}, "required": [field]}


def create_server(
    *, keys: list[bytes], data_dir: Path, port: int, model: BaseChatModel | None = None
) -> ExtensionServer:
    ledger = AllocationBackend(data_dir)
    server = ExtensionServer(
        "docs",
        keys=keys,
        data_dir=data_dir,
        public_url=f"http://127.0.0.1:{port}",
        skills_dir=HERE / "skills",
    )

    @server.tool(
        "import_allocation",
        description="Import a synthetic allocation CSV.",
        input_schema={"type": "object", "properties": {}, "required": ["file"]},
        files={"file": FileSpec(("text/csv",), max_size=65536)},
    )
    async def import_allocation(call: ToolCall) -> ToolOutput:
        try:
            document_id, count = ledger.import_allocation(call.files["file"].data)
        except ValueError:
            return ToolOutput("Invalid allocation CSV.", is_error=True)
        return ToolOutput(
            f"Imported {count} allocation rows.",
            structured={"document_id": document_id, "count": count},
        )

    @server.tool(
        "export_statement",
        description="Download a completed mock issuance statement.",
        input_schema=object_schema("statement_id"),
    )
    async def export_statement(call: ToolCall) -> ToolOutput:
        try:
            data = ledger.export_statement(call.arguments["statement_id"])
        except ValueError:
            return ToolOutput("Statement not found.", is_error=True)
        return ToolOutput("Statement ready.", files=[OutputFile("statement.csv", "text/csv", data)])

    @tool
    def read_allocation(document_id: str) -> list[tuple[str, int]]:
        """Read the holder IDs and units from an imported synthetic allocation."""
        return ledger.read_allocation(document_id)

    @tool
    def write_statement(document_id: str) -> str:
        """Commit one mock issuance for an approved allocation."""
        return ledger.issue_allocation(document_id)

    def prepare(state: AllocationState) -> dict:
        try:
            rows = read_allocation.invoke({"document_id": state["document_id"]})
        except ValueError:
            return {"outcome": "document_not_found"}
        total = sum(units for _, units in rows)
        prompt = HumanMessage(content=f"Explain how allocation rows {rows} add up to {total} units.")
        return {"rows": rows, "total": total, "messages": [prompt]}

    async def explain(state: AllocationState) -> dict:
        addends = " + ".join(str(units) for _, units in state["rows"])
        chat = model if model is not None else FakeListChatModel(
            responses=[f"The total is {addends} = {state['total']} units."]
        )
        return {"messages": [await chat.ainvoke(state["messages"])]}

    def approve(state: AllocationState) -> dict:
        quantities = ", ".join(f"{holder}에 {units}단위" for holder, units in state["rows"])
        question = f"{state['messages'][-1].text}\n{quantities}, 총 {state['total']}단위를 모의 발행할까요?"
        answer = ask_user(FormRequest(question, ISSUE_SCHEMA))
        approved = answer.accepted and answer.content is not None and answer.content.get("issue") is True
        return {"outcome": "approved" if approved else "declined"}

    def issue(state: AllocationState) -> dict:
        statement_id = write_statement.invoke({"document_id": state["document_id"]})
        return {"outcome": "issued", "statement_id": statement_id}

    def to_input(arguments: dict) -> dict:
        return {
            "document_id": arguments["document_id"],
            "messages": [HumanMessage(content="Review my uploaded mock allocation.")],
        }

    def to_result(state: AllocationState) -> dict:
        outcome = state["outcome"]
        structured = {"outcome": outcome}
        if outcome == "issued":
            structured["statement_id"] = state["statement_id"]
            text = f"Mock issuance recorded. {state['messages'][-1].text}"
        else:
            text = {
                "declined": "Mock issuance declined.",
                "document_not_found": "Document not found.",
            }[outcome]
        return {"content": [{"type": "text", "text": text}], "structuredContent": structured}

    graph = StateGraph(AllocationState)
    graph.add_node("prepare", prepare)
    graph.add_node("explain", explain)
    graph.add_node("approve", approve)
    graph.add_node("issue", issue)
    graph.add_edge(START, "prepare")
    graph.add_conditional_edges(
        "prepare", lambda state: "explain" if "rows" in state else END, ["explain", END]
    )
    graph.add_edge("explain", "approve")
    graph.add_conditional_edges(
        "approve", lambda state: "issue" if state["outcome"] == "approved" else END, ["issue", END]
    )
    graph.add_edge("issue", END)
    server.graph_tool(
        "issue_allocation",
        graph,
        description="Review an imported allocation and optionally commit one mock issuance.",
        input_schema=object_schema("document_id"),
        task=True,
        graph_version="docs-v1",
        to_input=to_input,
        to_result=to_result,
    )
    return server


if __name__ == "__main__":
    port = int(os.environ.get("DOCS_PORT", "8765"))
    server = create_server(
        keys=[bytes.fromhex(os.environ["DOCS_KEY"])],
        data_dir=Path(os.environ["DOCS_DATA_DIR"]),
        port=port,
    )
    uvicorn.run(server.asgi_app(), host="127.0.0.1", port=port, access_log=False)
