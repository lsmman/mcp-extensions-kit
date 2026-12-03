import base64
import hashlib
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing, contextmanager
from importlib import import_module
from pathlib import Path
from typing import Literal

import anyio
import httpx
import pytest
from mcp import ClientSession, types
from mcp.client.extension import ResultClaim
from mcp.client.streamable_http import streamable_http_client
from pydantic import ConfigDict, Field

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "infra" / "fixtures" / "change-plan.json"


@pytest.fixture
def plan_module(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    return import_module("examples.infra.plan")


def test_parse_infra_plan_and_format_receipt(plan_module):
    operations = plan_module.parse_plan(FIXTURE.read_bytes())
    assert operations == [
        {"kind": "create", "service": "sandbox-plus", "credits": 12},
        {"kind": "remove", "service": "cache-old", "credits": 0},
    ]
    assert plan_module.format_receipt_csv(operations) == (
        b"kind,service,credits\ncreate,sandbox-plus,12\nremove,cache-old,0\n"
    )


def test_infra_plan_returns_canonical_order(plan_module):
    raw = FIXTURE.read_bytes()
    plan = json.loads(raw)
    plan["operations"].reverse()

    assert plan_module.parse_plan(json.dumps(plan).encode()) == plan_module.parse_plan(raw)


@pytest.mark.parametrize(
    ("changes", "index"),
    [
        ({"kind": "deploy"}, 0),
        ({"service": "production"}, 0),
        ({"service": "=1+1"}, 1),
        ({"credits": True}, 1),
        ({"credits": 12.0}, 0),
        ({"credits": 13}, 0),
        ({"url": "https://example.invalid"}, 0),
    ],
)
def test_infra_plan_rejects_unapproved_operations(plan_module, changes, index):
    plan = json.loads(FIXTURE.read_bytes())
    plan["operations"][index].update(changes)

    with pytest.raises(ValueError, match="Invalid mock change plan"):
        plan_module.parse_plan(json.dumps(plan).encode())


@pytest.mark.parametrize("raw", [b"\xff", b"[", b"[]", b'{"operations": []}'])
def test_infra_plan_rejects_invalid_input(plan_module, raw):
    with pytest.raises(ValueError, match="Invalid mock change plan"):
        plan_module.parse_plan(raw)


def test_infra_plan_rejects_duplicate_operations_and_object_keys(plan_module):
    raw = FIXTURE.read_bytes()
    plan = json.loads(raw)
    plan["operations"][1] = plan["operations"][0]

    for invalid in (json.dumps(plan).encode(), raw.replace(b'"credits": 12', b'"credits": 0, "credits": 12')):
        with pytest.raises(ValueError, match="Invalid mock change plan"):
            plan_module.parse_plan(invalid)


def test_mock_ledger_applies_one_receipt_across_connections(plan_module, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    backend = import_module("examples.infra.backend")
    store = backend.InfraStore(tmp_path)
    twin = backend.InfraStore(tmp_path)
    assert store.apply_plan("unknown") is None
    assert store.export_receipt("unknown") is None
    plan_id, operations = store.import_plan(FIXTURE.read_bytes())
    assert twin.read_plan(plan_id) == operations
    uri = store.path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        assert db.execute("SELECT name FROM services").fetchall() == [("cache-old",)]
        assert db.execute("SELECT count(*) FROM entries").fetchone() == (0,)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(store.apply_plan, plan_id)
        second = executor.submit(twin.apply_plan, plan_id)
        receipt_id = first.result()
        assert receipt_id and second.result() == receipt_id

    reopened = backend.InfraStore(tmp_path)
    assert reopened.apply_plan(plan_id) == receipt_id
    assert reopened.export_receipt(receipt_id) == plan_module.format_receipt_csv(operations)
    later_plan, _ = reopened.import_plan(FIXTURE.read_bytes())
    assert reopened.apply_plan(later_plan) is None
    with closing(sqlite3.connect(uri, uri=True)) as db:
        assert db.execute("SELECT name FROM services").fetchall() == [("sandbox-plus",)]
        assert db.execute("SELECT receipt_id, plan_id FROM receipts").fetchall() == [(receipt_id, plan_id)]
        assert db.execute(
            "SELECT kind, COUNT(*), SUM(credits) FROM entries WHERE receipt_id = ? GROUP BY kind",
            (receipt_id,),
        ).fetchall() == [("charge", 1, 12), ("create", 1, 0), ("remove", 1, 0)]


FILES = "io.modelcontextprotocol/files"
SKILLS = "io.modelcontextprotocol/skills"
TASKS = "io.modelcontextprotocol/tasks"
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


async def _explicit_followup(*_):
    raise AssertionError("The test handles task forms and claimed results explicitly.")


@contextmanager
def _running_server(data_dir, key, port, *, compare=False):
    env = {**os.environ, "INFRA_DATA_DIR": str(data_dir), "INFRA_KEY": key, "INFRA_PORT": str(port)}
    command = [sys.executable, "-m", "examples.infra.server"]
    if compare:
        command = [
            sys.executable,
            "-c",
            "import runpy; runpy.run_path('tests/test_infra_example.py')['_comparison_server']()",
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
            pytest.fail("Mock infrastructure server did not exit after SIGTERM.")


@asynccontextmanager
async def _client(port, child):
    with anyio.fail_after(8):
        while True:
            if child.poll() is not None:
                pytest.fail(f"Mock infrastructure server exited with status {child.returncode}.")
            try:
                stream = await anyio.connect_tcp("127.0.0.1", port)
            except OSError:
                await anyio.sleep(POLL)
            else:
                await stream.aclose()
                break

    async with (
        streamable_http_client(f"http://127.0.0.1:{port}/mcp") as streams,
        ClientSession(
            *streams[:2],
            read_timeout_seconds=3,
            extensions={FILES: {"upload": {}, "download": {}}, SKILLS: {}, TASKS: {}},
            result_claims={
                FILES: [
                    ResultClaim(
                        result_type="upload_required", model=UploadRequired, resolve=_explicit_followup
                    )
                ],
                TASKS: [ResultClaim(result_type="task", model=TaskStarted, resolve=_explicit_followup)],
            },
            elicitation_callback=_explicit_followup,
        ) as client,
    ):
        await client.discover()
        yield client


async def _request(client, method, **params):
    spec = TaskRequest if method.startswith("tasks/") else ExtensionRequest
    result = await client.send_request(spec(method=method, params=params), ExtensionResult)
    return result.model_dump(by_alias=True, exclude_none=True)


async def _check_skill(client):
    listing = await _request(client, "skills/list")
    skill = next(
        skill for skill in listing["skills"] if skill["frontmatter"]["name"] == "review-infra-change"
    )
    resource = next(item for item in skill["resources"] if item["uri"].endswith("/SKILL.md"))
    contents = (await client.read_resource(resource["uri"])).contents[0]
    data = (
        contents.text.encode()
        if isinstance(contents, types.TextResourceContents)
        else base64.b64decode(contents.blob)
    )
    assert len(data) == resource["size"]
    assert "sha256:" + hashlib.sha256(data).hexdigest() == resource["digest"]


async def _upload(client, http):
    data = FIXTURE.read_bytes()
    args = {"file": {"id": "plan", "name": FIXTURE.name, "mimeType": "application/json", "size": len(data)}}
    pending = await client.call_tool("import_plan", args, allow_claimed=True)
    assert isinstance(pending, UploadRequired)
    target = pending.uploads[0]
    response = await http.put(target["url"], content=data, headers=target["headers"])
    assert response.status_code in (200, 201, 204)
    state = pending.model_extra.get("requestState")
    assert isinstance(state, str)
    result = await client.call_tool("import_plan", args, request_state=state)
    assert isinstance(result, types.CallToolResult) and result.result_type == "complete"
    assert result.structured_content["operations"] == json.loads(data)["operations"]
    return result.structured_content["plan_id"]


async def _status(client, task_id, expected, previous_key=None):
    with anyio.fail_after(5):
        while True:
            task = await _request(client, "tasks/get", taskId=task_id)
            if task["status"] == expected and previous_key not in task.get("inputRequests", {}):
                return task
            assert task["status"] in ("working", "input_required")
            await anyio.sleep(POLL)


async def _question(client, task_id, previous_key=None):
    task = await _status(client, task_id, "input_required", previous_key)
    [(key, request)] = task["inputRequests"].items()
    return key, request["params"]["message"]


async def _answer(client, task_id, key, action, content=None):
    response = {"action": action}
    if content is not None:
        response["content"] = content
    result = await _request(client, "tasks/update", taskId=task_id, inputResponses={key: response})
    assert result["resultType"] == "complete"


async def _reach_cost_question(client, plan_id):
    task = await client.call_tool("apply_plan", {"plan_id": plan_id}, allow_claimed=True)
    assert isinstance(task, TaskStarted) and task.status == "working"
    key, message = await _question(client, task.task_id)
    assert "Create sandbox-plus for 12 credits per month. Remove cache-old." in message
    assert "장부에서 확인한 제거 대상: cache-old" in message
    assert "sandbox-plus를 월 12크레딧에 만들까요?" in message
    return task.task_id, key


async def _reach_service_question(client, plan_id):
    task_id, key = await _reach_cost_question(client, plan_id)
    await _answer(client, task_id, key, "accept", {"approve_cost": True})
    service_key, message = await _question(client, task_id, key)
    assert message == "제거할 서비스 이름을 입력하세요."
    return task_id, service_key


def _assert_ledger(data_dir, plan_id, receipt_id=None):
    uri = (data_dir / "infra.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        receipts = db.execute("SELECT receipt_id FROM receipts WHERE plan_id = ?", (plan_id,)).fetchall()
        services = db.execute("SELECT name FROM services").fetchall()
        entries = db.execute(
            "SELECT kind, COUNT(*), SUM(credits) FROM entries WHERE receipt_id = ? GROUP BY kind",
            (receipt_id,),
        ).fetchall()
        if receipt_id:
            assert receipts == [(receipt_id,)]
            assert services == [("sandbox-plus",)]
            assert entries == [("charge", 1, 12), ("create", 1, 0), ("remove", 1, 0)]
        else:
            assert receipts == []
            assert services == [("cache-old",)]
            assert db.execute("SELECT COUNT(*) FROM entries").fetchone() == (0,)


async def _check_receipt(client, http, result):
    assert result["content"] == [{"type": "text", "text": "Mock changes applied."}]
    assert result["structuredContent"]["outcome"] == "completed"
    receipt_id = result["structuredContent"]["receipt_id"]
    export = await client.call_tool("export_receipt", {"receipt_id": receipt_id})
    assert export.result_type == "complete"
    [download] = export.meta[FILES]["downloads"]
    assert download["name"] == "receipt.csv"
    response = await http.get(download["url"])
    assert response.status_code == 200
    data = response.content
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    assert len(data) == download["size"]
    assert digest == download["digest"]["value"]
    assert data == b"kind,service,credits\ncreate,sandbox-plus,12\nremove,cache-old,0\n"
    return receipt_id


@pytest.mark.skipif(sys.platform == "win32", reason="The kit uses POSIX subprocess and file-locking APIs")
@pytest.mark.parametrize(
    "case", ["restart", "corrected", "mismatch", "declined", "cost_declined", "cancelled"]
)
def test_infra_sdk_loopback(tmp_path, case):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    key = secrets.token_hex(32)

    async def exercise():
        async with httpx.AsyncClient(timeout=3) as http:
            with _running_server(tmp_path, key, port) as child:
                async with _client(port, child) as client:
                    await _check_skill(client)
                    plan_id = await _upload(client, http)
                    missing = await client.call_tool("export_receipt", {"receipt_id": "missing"})
                    assert missing.is_error
                    if case == "cost_declined":
                        task_id, cost_key = await _reach_cost_question(client, plan_id)
                        await _answer(client, task_id, cost_key, "decline")
                        task = await _status(client, task_id, "completed", cost_key)
                        assert task["result"]["structuredContent"] == {"outcome": "declined"}
                        _assert_ledger(tmp_path, plan_id)
                        return
                    task_id, service_key = await _reach_service_question(client, plan_id)
                    _assert_ledger(tmp_path, plan_id)
                    if case == "cancelled":
                        await _request(client, "tasks/cancel", taskId=task_id)
                        await _status(client, task_id, "cancelled")
                        # A later query of the same task still sees it cancelled and the ledger unchanged.
                        again = await _request(client, "tasks/get", taskId=task_id)
                        assert again["status"] == "cancelled" and "result" not in again
                        _assert_ledger(tmp_path, plan_id)
                    elif case == "declined":
                        await _answer(client, task_id, service_key, "decline")
                        task = await _status(client, task_id, "completed")
                        assert task["result"]["structuredContent"] == {"outcome": "declined"}
                    elif case in ("mismatch", "corrected"):
                        await _answer(client, task_id, service_key, "accept", {"service_name": "wrong"})
                        retry_key, message = await _question(client, task_id, service_key)
                        assert message.startswith("이름이 일치하지 않습니다.")
                        _assert_ledger(tmp_path, plan_id)
                        name = "cache-old" if case == "corrected" else "still-wrong"
                        await _answer(client, task_id, retry_key, "accept", {"service_name": name})
                        task = await _status(client, task_id, "completed")
                        if case == "corrected":
                            receipt = await _check_receipt(client, http, task["result"])
                            _assert_ledger(tmp_path, plan_id, receipt)
                            # cache-old is gone from the ledger, so a new plan stops before any question.
                            later_plan = await _upload(client, http)
                            later = await client.call_tool(
                                "apply_plan", {"plan_id": later_plan}, allow_claimed=True
                            )
                            later = await _status(client, later.task_id, "completed")
                            assert later["result"]["structuredContent"] == {"outcome": "plan_conflict"}
                            _assert_ledger(tmp_path, plan_id, receipt)
                        else:
                            assert task["result"]["structuredContent"] == {"outcome": "name_mismatch"}

            if case in ("cancelled", "declined", "mismatch"):
                _assert_ledger(tmp_path, plan_id)
            if case == "restart":
                with _running_server(tmp_path, key, port) as child:
                    async with _client(port, child) as client:
                        assert await _question(client, task_id) == (
                            service_key,
                            "제거할 서비스 이름을 입력하세요.",
                        )
                        _assert_ledger(tmp_path, plan_id)
                        await _answer(client, task_id, service_key, "accept", {"service_name": "cache-old"})
                        task = await _status(client, task_id, "completed")
                        receipt = await _check_receipt(client, http, task["result"])
                        _assert_ledger(tmp_path, plan_id, receipt)

    anyio.run(exercise)


def _comparison_server():
    import uvicorn
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool
    from langgraph.graph import END, START, MessagesState, StateGraph

    from examples.infra.server import create_server
    from mcp_extensions_kit import FormRequest, ask_user

    class ComparisonState(MessagesState):
        observation: dict

    port = int(os.environ["INFRA_PORT"])
    server = create_server(
        keys=[bytes.fromhex(os.environ["INFRA_KEY"])],
        data_dir=Path(os.environ["INFRA_DATA_DIR"]),
        port=port,
    )

    def register(name, *, inside):
        reads = 0
        seen = []
        schema = {"type": "object", "properties": {"approved": {"type": "boolean"}}, "required": ["approved"]}
        question = FormRequest("Review the mock service cost?", schema)

        @tool
        def read_cost() -> str:
            """Read the fixed monthly cost for the mock service."""
            nonlocal reads
            reads += 1
            if inside:
                ask_user(question)
            return "12 credits"

        def review(state: ComparisonState) -> dict:
            seen.append([[type(message).__name__, message.content] for message in state["messages"]])
            cost = read_cost.invoke({})
            if not inside:
                ask_user(question)
            return {"messages": [AIMessage(content=cost)], "observation": {"reads": reads, "seen": seen}}

        graph = StateGraph(ComparisonState)
        graph.add_edge(START, "review")
        graph.add_node("review", review)
        graph.add_edge("review", END)
        server.graph_tool(
            name,
            graph,
            description="Compare question replay and read-only tool calls.",
            input_schema={"type": "object"},
            task=True,
            graph_version="comparison-v1",
            to_input=lambda _: {"messages": [HumanMessage(content="Compare the mock cost.")]},
            to_result=lambda state: {
                "content": [{"type": "text", "text": state["messages"][-1].text}],
                "structuredContent": {**state["observation"], "message_count": len(state["messages"])},
            },
        )

    register("question_after_tool", inside=False)
    register("question_inside_tool", inside=True)
    uvicorn.run(server.asgi_app(), host="127.0.0.1", port=port, access_log=False)


@pytest.mark.skipif(sys.platform == "win32", reason="The kit uses POSIX subprocess and file-locking APIs")
def test_infra_question_replay_inside_and_after_read_only_tool(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    key = secrets.token_hex(32)

    async def exercise():
        with _running_server(tmp_path, key, port, compare=True) as child:
            async with _client(port, child) as client:
                for name in ("question_after_tool", "question_inside_tool"):
                    task = await client.call_tool(name, {}, allow_claimed=True)
                    assert isinstance(task, TaskStarted)
                    question_key, message = await _question(client, task.task_id)
                    assert message == "Review the mock service cost?"
                    await _answer(client, task.task_id, question_key, "accept", {"approved": True})
                    task = await _status(client, task.task_id, "completed")
                    assert task["result"]["content"] == [{"type": "text", "text": "12 credits"}]
                    assert task["result"]["structuredContent"] == {
                        "reads": 2,
                        "seen": [[["HumanMessage", "Compare the mock cost."]]] * 2,
                        "message_count": 2,
                    }

    anyio.run(exercise)
