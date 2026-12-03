"""A loopback MCP server that applies synthetic changes to a local ledger."""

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

from .backend import InfraStore
from .plan import Operation

HERE = Path(__file__).resolve().parent


def _object_schema(field: str, field_type: str = "string") -> dict:
    return {"type": "object", "properties": {field: {"type": field_type}}, "required": [field]}


class InfraState(MessagesState):
    plan_id: str
    create: Operation
    remove: Operation
    ledger_target: str
    outcome: str
    receipt_id: str


def create_server(
    *, keys: list[bytes], data_dir: Path, port: int, model: BaseChatModel | None = None
) -> ExtensionServer:
    store = InfraStore(data_dir)
    server = ExtensionServer(
        "infra",
        keys=keys,
        data_dir=data_dir,
        public_url=f"http://127.0.0.1:{port}",
        skills_dir=HERE / "skills",
    )

    @server.tool(
        "import_plan",
        description="Import the synthetic JSON change plan.",
        input_schema={"type": "object", "properties": {}, "required": ["file"]},
        files={"file": FileSpec(("application/json",), max_size=65536)},
    )
    async def import_plan(call: ToolCall) -> ToolOutput:
        try:
            plan_id, operations = store.import_plan(call.files["file"].data)
        except ValueError as error:
            return ToolOutput(str(error), is_error=True)
        return ToolOutput(
            "Imported two planned changes.", structured={"plan_id": plan_id, "operations": operations}
        )

    @server.tool(
        "export_receipt",
        description="Download the CSV for a completed mock change.",
        input_schema=_object_schema("receipt_id"),
    )
    async def export_receipt(call: ToolCall) -> ToolOutput:
        receipt = store.export_receipt(call.arguments["receipt_id"])
        if receipt is None:
            return ToolOutput("Receipt not found.", is_error=True)
        return ToolOutput("Receipt ready.", files=[OutputFile("receipt.csv", "text/csv", receipt)])

    @tool
    def lookup_plan(plan_id: str) -> list[Operation] | None:
        """Read the operations for an imported synthetic change plan."""
        return store.read_plan(plan_id)

    @tool
    def find_service(name: str) -> str | None:
        """Read a service name from the mock ledger, or None when it is not there."""
        return store.find_service(name)

    @tool
    def apply_mock_change(plan_id: str) -> str | None:
        """Apply a fully approved change once and return its receipt ID."""
        return store.apply_plan(plan_id)

    async def summarize(state: InfraState) -> dict:
        operations = lookup_plan.invoke({"plan_id": state["plan_id"]})
        if operations is None:
            return {"outcome": "plan_not_found"}
        create, remove = operations
        # The cost form names the removal target as the ledger records it, not as the plan states it.
        ledger_target = find_service.invoke({"name": remove["service"]})
        if ledger_target is None:
            return {"outcome": "plan_conflict"}
        listing = (
            f"Create {create['service']} for {create['credits']} credits per month."
            f" Remove {remove['service']}."
        )
        messages = [*state["messages"], HumanMessage(content=f"Summarize this change plan: {listing}")]
        chat = model if model is not None else FakeListChatModel(responses=[listing])
        return {
            "create": create,
            "remove": remove,
            "ledger_target": ledger_target,
            "messages": [await chat.ainvoke(messages)],
        }

    def approve_cost(state: InfraState) -> dict:
        create = state["create"]
        message = (
            f"{state['messages'][-1].text}\n장부에서 확인한 제거 대상: {state['ledger_target']}\n"
            f"{create['service']}를 월 {create['credits']}크레딧에 만들까요?"
        )
        answer = ask_user(FormRequest(message, _object_schema("approve_cost", "boolean")))
        approved = (
            answer.accepted and answer.content is not None and answer.content.get("approve_cost") is True
        )
        return {"outcome": "approved" if approved else "declined"}

    def check_service_name(state: InfraState, message: str) -> str:
        answer = ask_user(FormRequest(message, _object_schema("service_name")))
        if not answer.accepted or answer.content is None:
            return "declined"
        if answer.content.get("service_name") != state["remove"]["service"]:
            return "name_mismatch"
        return "approved"

    def confirm_service(state: InfraState) -> dict:
        return {"outcome": check_service_name(state, "제거할 서비스 이름을 입력하세요.")}

    def retry_service(state: InfraState) -> dict:
        return {
            "outcome": check_service_name(
                state, "이름이 일치하지 않습니다. 제거할 서비스 이름을 다시 입력하세요."
            )
        }

    def apply(state: InfraState) -> dict:
        receipt_id = apply_mock_change.invoke({"plan_id": state["plan_id"]})
        if receipt_id is None:
            return {"outcome": "plan_conflict"}
        return {"outcome": "completed", "receipt_id": receipt_id}

    def to_input(arguments: dict) -> dict:
        return {
            "plan_id": arguments["plan_id"],
            "messages": [HumanMessage(content="Review my uploaded mock infrastructure plan.")],
        }

    def to_result(state: InfraState) -> dict:
        outcome = state["outcome"]
        structured = {"outcome": outcome}
        if outcome == "completed":
            structured["receipt_id"] = state["receipt_id"]
        message = {
            "completed": "Mock changes applied.",
            "declined": "Mock changes declined.",
            "name_mismatch": "Service name did not match.",
            "plan_not_found": "Plan not found.",
            "plan_conflict": "Mock services have changed since this plan was created.",
        }[outcome]
        return {"content": [{"type": "text", "text": message}], "structuredContent": structured}

    graph = StateGraph(InfraState)
    graph.add_node("summarize", summarize)
    graph.add_node("approve_cost", approve_cost)
    graph.add_node("confirm_service", confirm_service)
    graph.add_node("retry_service", retry_service)
    graph.add_node("apply", apply)
    graph.add_edge(START, "summarize")
    graph.add_conditional_edges(
        "summarize",
        lambda state: END if state.get("outcome") in ("plan_not_found", "plan_conflict") else "approve_cost",
        [END, "approve_cost"],
    )
    graph.add_conditional_edges(
        "approve_cost",
        lambda state: "confirm_service" if state["outcome"] == "approved" else END,
        ["confirm_service", END],
    )
    graph.add_conditional_edges(
        "confirm_service",
        lambda state: state["outcome"],
        {"approved": "apply", "name_mismatch": "retry_service", "declined": END},
    )
    graph.add_conditional_edges(
        "retry_service",
        lambda state: "apply" if state["outcome"] == "approved" else END,
        ["apply", END],
    )
    graph.add_edge("apply", END)
    server.graph_tool(
        "apply_plan",
        graph,
        description="Review and apply the uploaded plan to the local mock ledger.",
        input_schema=_object_schema("plan_id"),
        task=True,
        graph_version="infra-v1",
        to_input=to_input,
        to_result=to_result,
    )
    return server


if __name__ == "__main__":
    port = int(os.environ.get("INFRA_PORT", "8765"))
    server = create_server(
        keys=[bytes.fromhex(os.environ["INFRA_KEY"])],
        data_dir=Path(os.environ["INFRA_DATA_DIR"]),
        port=port,
    )
    uvicorn.run(server.asgi_app(), host="127.0.0.1", port=port, access_log=False)
