"""Exercise the mock allocation ledger through the official MCP client."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from typing import Literal

import anyio
import httpx
import httpx2
import pytest
from mcp import ClientSession, types
from mcp.client.extension import ResultClaim
from mcp.client.streamable_http import streamable_http_client
from pydantic import ConfigDict, Field

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = ROOT / "examples" / "docs"
EXPLANATION = "The total is 40 + 60 = 100 units."
QUESTION = EXPLANATION + "\nH-01에 40단위, H-02에 60단위, 총 100단위를 모의 발행할까요?"
FILES = "io.modelcontextprotocol/files"
TASKS = "io.modelcontextprotocol/tasks"
SKILLS = "io.modelcontextprotocol/skills"
CAPABILITIES = {FILES: {"upload": {}, "download": {}}, TASKS: {}, SKILLS: {}}
POLL = 0.05


class UploadRequired(types.Result):
    model_config = ConfigDict(extra="allow")

    result_type: Literal["upload_required"] = Field(alias="resultType")
    uploads: list[dict]


class TaskStarted(types.Result):
    result_type: Literal["task"] = Field(alias="resultType")
    task_id: str = Field(alias="taskId")
    status: str


class ExtensionRequest(types.Request[dict, str]):
    pass


class TaskRequest(ExtensionRequest):
    name_param = "taskId"


class ExtensionResult(types.Result):
    model_config = ConfigDict(extra="allow")


async def explicit_followup(*_):
    raise AssertionError("This test handles claimed results explicitly.")


async def form_capability(*_):
    raise AssertionError("This test answers task forms through tasks/update.")


CLAIMS = {
    FILES: [ResultClaim(result_type="upload_required", model=UploadRequired, resolve=explicit_followup)],
    TASKS: [ResultClaim(result_type="task", model=TaskStarted, resolve=explicit_followup)],
}


@contextmanager
def running_server(data_dir: Path, key: str, port: int, *, compare_replay=False):
    env = {**os.environ, "DOCS_DATA_DIR": str(data_dir), "DOCS_KEY": key, "DOCS_PORT": str(port)}
    command = [sys.executable, "-m", "examples.docs.server"]
    if compare_replay:
        command = [
            sys.executable, "-c",
            "import runpy; runpy.run_path('tests/test_docs_example.py')['run_comparison_server']()",
        ]
    child = subprocess.Popen(
        command,
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=2)
            pytest.fail("Allocation server did not stop after SIGTERM.")


async def ready(port, child):
    # Importing the example server can take several seconds on a loaded CI worker.
    # Keep polling for readiness, but leave the child-exit check inside the loop so
    # a process that terminates early still fails with its exit status.
    with anyio.fail_after(30):
        while True:
            if child.poll() is not None:
                pytest.fail(f"Allocation server exited with status {child.returncode}.")
            try:
                async with session(port):
                    return
            except* httpx2.ConnectError:
                pass
            await anyio.sleep(POLL)


@asynccontextmanager
async def session(port):
    async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as streams:
        async with ClientSession(
            *streams[:2],
            read_timeout_seconds=3,
            extensions=CAPABILITIES,
            result_claims=CLAIMS,
            elicitation_callback=form_capability,
        ) as client:
            await client.discover()
            yield client


async def request(client, method, **params):
    spec = TaskRequest if method.startswith("tasks/") else ExtensionRequest
    result = await client.send_request(spec(method=method, params=params), ExtensionResult)
    return result.model_dump(by_alias=True, exclude_none=True)


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLE_DIR.parents[1]))
    from examples.docs.backend import AllocationBackend

    return AllocationBackend


def test_allocation_backend_reopens_and_issues_once(backend, tmp_path):
    ledger_path = tmp_path / "docs.sqlite3"
    ledger = backend(tmp_path)
    document_id, row_count = ledger.import_allocation((EXAMPLE_DIR / "fixtures/allocation.csv").read_bytes())
    assert row_count == 2
    assert ledger.read_allocation(document_id) == [("H-01", 40), ("H-02", 60)]

    with closing(sqlite3.connect(ledger_path.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT COUNT(*) FROM statements").fetchone() == (0,)
        reopened = backend(tmp_path)
        assert reopened.read_allocation(document_id) == ledger.read_allocation(document_id)
        with ThreadPoolExecutor(max_workers=2) as pool:
            statement_id, retry_id = pool.map(reopened.issue_allocation, [document_id, document_id])
        assert retry_id == statement_id
        assert reader.execute(
            "SELECT COUNT(*) FROM statements WHERE document_id = ?", (document_id,)
        ).fetchone() == (1,)
        assert reader.execute(
            "SELECT COUNT(*), SUM(issued_units) FROM allocations WHERE statement_id = ?", (statement_id,)
        ).fetchone() == (2, 100)

    assert reopened.export_statement(statement_id).splitlines() == [
        b"holder_id,issued_units",
        b"H-01,40",
        b"H-02,60",
    ]
    with pytest.raises(ValueError, match="Unknown statement"):
        reopened.export_statement("missing")


def test_issuance_rolls_back_and_can_be_retried(backend, tmp_path):
    ledger = backend(tmp_path)
    document_id, _ = ledger.import_allocation((EXAMPLE_DIR / "fixtures/allocation.csv").read_bytes())
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("""
            CREATE TRIGGER reject_second_allocation BEFORE INSERT ON allocations
            WHEN NEW.holder_id = 'H-02'
            BEGIN SELECT RAISE(ABORT, 'test failure'); END
            """)
        with pytest.raises(sqlite3.IntegrityError, match="test failure"):
            ledger.issue_allocation(document_id)
        assert db.execute("SELECT COUNT(*) FROM statements").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM allocations").fetchone() == (0,)
        db.execute("DROP TRIGGER reject_second_allocation")

    statement_id = ledger.issue_allocation(document_id)
    assert ledger.export_statement(statement_id).splitlines()[1:] == [b"H-01,40", b"H-02,60"]


@pytest.mark.parametrize(
    "payload",
    [
        b"units,holder_id\n40,H-01\n",
        b"holder_id,units\n",
        b"holder_id,units\nH-01,40,extra\n",
        b"holder_id,units\n,40\n",
        b"holder_id,units\nH-01,40\nH-01,60\n",
        b"holder_id,units\nH-01,0\n",
        b"holder_id,units\nH-01,-1\n",
        b"holder_id,units\nH-01,1.5\n",
        b"holder_id,units\nH-01,9223372036854775808\n",
        b"holder_id,units\nH-01,9223372036854775807\nH-02,1\n",
        b'holder_id,units\n"H-01,40\n',
        b"\xff",
    ],
)
def test_invalid_allocation_is_not_persisted(backend, tmp_path, payload):
    ledger = backend(tmp_path)
    with pytest.raises(ValueError, match="Invalid allocation"):
        ledger.import_allocation(payload)

    with closing(sqlite3.connect((tmp_path / "docs.sqlite3").as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT COUNT(*) FROM documents").fetchone() == (0,)
        assert reader.execute("SELECT COUNT(*) FROM statements").fetchone() == (0,)


async def check_skill(client):
    listing = await request(client, "skills/list")
    skill = next(entry for entry in listing["skills"] if entry["frontmatter"]["name"] == "review-allocation")
    resource = next(item for item in skill["resources"] if item["uri"].endswith("/SKILL.md"))
    contents = (await client.read_resource(resource["uri"])).contents[0]
    data = contents.text.encode() if isinstance(contents, types.TextResourceContents) else (
        base64.b64decode(contents.blob)
    )
    assert len(data) == resource["size"]
    assert "sha256:" + hashlib.sha256(data).hexdigest() == resource["digest"]
    assert all(term in data for term in (b"holder_id,units", b"holder_id,issued_units"))


async def upload(client, http):
    data = (EXAMPLE_DIR / "fixtures/allocation.csv").read_bytes()
    args = {"file": {"id": "allocation", "name": "allocation.csv", "mimeType": "text/csv", "size": len(data)}}
    pending = await client.call_tool("import_allocation", args, allow_claimed=True)
    assert isinstance(pending, UploadRequired)
    target = pending.uploads[0]
    response = await http.put(target["url"], content=data, headers=target["headers"])
    assert response.status_code in (200, 201, 204)
    state = pending.model_extra.get("requestState")
    assert isinstance(state, str)
    result = await client.call_tool("import_allocation", args, request_state=state)
    assert isinstance(result, types.CallToolResult) and result.result_type == "complete"
    assert result.structured_content["count"] == 2
    return result.structured_content["document_id"]


async def wait_status(client, task_id, wanted):
    with anyio.fail_after(5):
        while True:
            status = await request(client, "tasks/get", taskId=task_id)
            if status["status"] == wanted:
                return status
            assert status["status"] in ("working", "input_required")
            await anyio.sleep(POLL)


async def start(client, document_id):
    result = await client.call_tool("issue_allocation", {"document_id": document_id}, allow_claimed=True)
    assert isinstance(result, TaskStarted) and result.status == "working"
    return result.task_id


def check_question(waiting):
    question, form = next(iter(waiting["inputRequests"].items()))
    assert form["params"]["message"] == QUESTION
    assert form["params"]["requestedSchema"]["properties"]["issue"]["type"] == "boolean"
    return question


async def answer(client, task_id, question, response):
    ack = await request(client, "tasks/update", taskId=task_id, inputResponses={question: response})
    assert ack["resultType"] == "complete"
    return (await wait_status(client, task_id, "completed"))["result"]


async def check_export(client, http, statement_id):
    export = await client.call_tool("export_statement", {"statement_id": statement_id})
    assert export.result_type == "complete"
    download = export.meta[FILES]["downloads"][0]
    assert download["name"] == "statement.csv"
    response = await http.get(download["url"])
    assert response.status_code == 200
    content = response.content
    digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
    assert len(content) == download["size"]
    assert digest == download["digest"]["value"]
    assert content.splitlines() == [b"holder_id,issued_units", b"H-01,40", b"H-02,60"]


def ledger_counts(data_dir, document_id, statement_id=None):
    uri = (data_dir / "docs.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        statements = db.execute(
            "SELECT COUNT(*) FROM statements WHERE document_id = ?", (document_id,)
        ).fetchone()[0]
        if statement_id is None:
            allocations = db.execute("SELECT COUNT(*), SUM(issued_units) FROM allocations").fetchone()
        else:
            allocations = db.execute(
                "SELECT COUNT(*), SUM(issued_units) FROM allocations WHERE statement_id = ?", (statement_id,)
            ).fetchone()
    return statements, allocations


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_docs_example_sdk_workflow(tmp_path):
    port = free_port()
    key = secrets.token_hex(32)
    approval = {"action": "accept", "content": {"issue": True}}

    async def run():
        with anyio.fail_after(42):
            async with httpx.AsyncClient(timeout=3) as http:
                with running_server(tmp_path, key, port) as child:
                    await ready(port, child)
                    async with session(port) as client:
                        await check_skill(client)
                        document_id = await upload(client, http)
                        for identifier in ("missing", document_id):
                            missing = await client.call_tool("export_statement", {"statement_id": identifier})
                            assert missing.is_error and FILES not in (missing.meta or {})
                        refusals = ({"action": "decline"}, {"action": "accept", "content": {"issue": False}})
                        for response in refusals:
                            task_id = await start(client, document_id)
                            question = check_question(await wait_status(client, task_id, "input_required"))
                            result = await answer(client, task_id, question, response)
                            assert result["structuredContent"] == {"outcome": "declined"}
                            assert ledger_counts(tmp_path, document_id) == (0, (0, None))

                        task_id = await start(client, document_id)
                        check_question(await wait_status(client, task_id, "input_required"))
                        ack = await request(client, "tasks/cancel", taskId=task_id)
                        assert ack["resultType"] == "complete"
                        await wait_status(client, task_id, "cancelled")
                        assert ledger_counts(tmp_path, document_id) == (0, (0, None))

                        task_id = await start(client, document_id)
                        waiting = await wait_status(client, task_id, "input_required")
                        question = check_question(waiting)
                        assert ledger_counts(tmp_path, document_id) == (0, (0, None))

                with running_server(tmp_path, key, port) as child:
                    await ready(port, child)
                    async with session(port) as client:
                        resumed = await wait_status(client, task_id, "input_required")
                        assert resumed["inputRequests"] == waiting["inputRequests"]
                        result = await answer(client, task_id, question, approval)
                        statement_id = result["structuredContent"]["statement_id"]
                        assert result["structuredContent"] == {
                            "outcome": "issued",
                            "statement_id": statement_id,
                        }
                        assert result["content"] == [
                            {"type": "text", "text": f"Mock issuance recorded. {EXPLANATION}"}
                        ]
                        await check_export(client, http, statement_id)
                        assert ledger_counts(tmp_path, document_id, statement_id) == (1, (2, 100))

                        retry = await start(client, document_id)
                        question = check_question(await wait_status(client, retry, "input_required"))
                        repeated = await answer(client, retry, question, approval)
                        assert repeated == result
                        assert ledger_counts(tmp_path, document_id, statement_id) == (1, (2, 100))

    anyio.run(run)


def run_comparison_server():
    import uvicorn
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool
    from langgraph.graph import END, START, MessagesState, StateGraph

    from examples.docs.server import ISSUE_SCHEMA, create_server
    from mcp_extensions_kit import FormRequest, ask_user

    class ComparisonState(MessagesState):
        comparison: dict

    port = int(os.environ["DOCS_PORT"])
    server = create_server(
        keys=[bytes.fromhex(os.environ["DOCS_KEY"])],
        data_dir=Path(os.environ["DOCS_DATA_DIR"]),
        port=port,
    )

    def register(name, *, ask_inside):
        reads = 0
        messages_seen = []
        question = QUESTION

        @tool
        def read_holder() -> str:
            """Read a synthetic holder ID."""
            nonlocal reads
            reads += 1
            if ask_inside:
                ask_user(FormRequest(question, ISSUE_SCHEMA))
            return "H-01"

        def review(state: ComparisonState) -> dict:
            messages_seen.append([[type(msg).__name__, msg.content] for msg in state["messages"]])
            holder_id = read_holder.invoke({})
            if not ask_inside:
                ask_user(FormRequest(question, ISSUE_SCHEMA))
            return {
                "messages": [AIMessage(content=holder_id)],
                "comparison": {"reads": reads, "messages_seen": messages_seen},
            }

        graph = StateGraph(ComparisonState)
        graph.add_node("review", review)
        graph.add_edge(START, "review")
        graph.add_edge("review", END)
        server.graph_tool(
            name,
            graph,
            description="Measure replay through a read-only LangChain tool.",
            input_schema={"type": "object"},
            task=True,
            graph_version="comparison-v1",
            to_input=lambda _: {"messages": [HumanMessage(content="Compare H-01.")]},
            to_result=lambda state: {
                "content": [{"type": "text", "text": state["messages"][-1].text}],
                "structuredContent": {**state["comparison"], "message_count": len(state["messages"])},
            },
        )

    register("ask_after_tool", ask_inside=False)
    register("ask_inside_tool", ask_inside=True)
    uvicorn.run(server.asgi_app(), host="127.0.0.1", port=port, access_log=False)


def test_question_replay_through_langchain_tool(tmp_path):
    port = free_port()
    key = secrets.token_hex(32)

    async def run():
        with anyio.fail_after(15), running_server(tmp_path, key, port, compare_replay=True) as child:
            await ready(port, child)
            async with session(port) as client:
                for tool_name in ("ask_after_tool", "ask_inside_tool"):
                    task = await client.call_tool(tool_name, {}, allow_claimed=True)
                    assert isinstance(task, TaskStarted)
                    waiting = await wait_status(client, task.task_id, "input_required")
                    question, form = next(iter(waiting["inputRequests"].items()))
                    assert form["params"]["message"] == QUESTION
                    result = await answer(
                        client, task.task_id, question, {"action": "accept", "content": {"issue": True}}
                    )
                    assert result["content"] == [{"type": "text", "text": "H-01"}]
                    assert result["structuredContent"] == {
                        "reads": 2,
                        "messages_seen": [[["HumanMessage", "Compare H-01."]]] * 2,
                        "message_count": 2,
                    }

    anyio.run(run)
