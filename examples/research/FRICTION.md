# 조사 예제에서 확인한 인터페이스

각 항목은 시도한 작업, 파일·줄, 기대와 실제, 현재 필요한 코드(전), 제안하는 키트 API(후), 영향 순서로 적습니다. "후" 코드는 아직 키트에 없는 제안이며, 현행 API는 "전" 코드뿐입니다.

## 1. 메시지 상태 그래프의 입출력 변환

**시도한 작업.** `MessagesState`를 확장한 그래프를 `graph_tool`로 등록하고, MCP 인자를 업무 ID와 첫 `HumanMessage`로 바꾼 뒤 결과에서는 계정별 보고 문장과 업무 결과만 돌려주려고 했습니다.

**파일·줄.** [`server.py:108`](server.py#L108)의 `preview`가 목록을 읽고 모델의 `AIMessage`를 상태에 남깁니다. [`server.py:120`](server.py#L120)의 `choose_scope`는 그 메시지로 범위 폼을 만듭니다. 질문 노드는 재개 시 처음부터 실행되므로 모델 호출은 앞 노드에 두었습니다. 변환 코드는 [`server.py:156`](server.py#L156)의 `to_input`과 [`server.py:162`](server.py#L162)의 `to_result`이고, [`server.py:185`](server.py#L185)에서 등록합니다.

**기대와 실제.** 메시지 상태 그래프를 등록하면 키트가 인자를 메시지로 바꾸고 결과 텍스트를 골라 줄 것으로 기대했습니다. 실제 기본값은 `to_input=dict`로 인자를 그대로 넘기므로 `HumanMessage`가 생기지 않습니다. 기본 결과 변환([`graph.py:377`](../../src/mcp_extensions_kit/graph.py#L377))은 메시지 목록과 `account_ids` 같은 내부 필드까지 포함한 상태 전체를 JSON 텍스트와 `structuredContent`로 내보냅니다. 그래서 두 함수를 직접 작성했습니다.

**현재 필요한 코드(전).**

```python
def to_input(arguments: dict) -> dict:
    return {
        "list_id": arguments["list_id"],
        "messages": [HumanMessage(content="Prepare a research report for my uploaded accounts.")],
    }

def to_result(state: ResearchState) -> dict:
    outcome = state["outcome"]
    structured = {"outcome": outcome}
    if outcome == "completed":
        structured.update(report_id=state["report_id"], scope=state["scope"])
        message = state["messages"][-1].text
    else:
        message = {"declined": "Research declined.", "list_not_found": "Account list not found."}[outcome]
    return {"content": [{"type": "text", "text": message}], "structuredContent": structured}

server.graph_tool(
    "research_accounts", graph, description=..., input_schema=object_schema("list_id"),
    task=True, graph_version="research-v1", to_input=to_input, to_result=to_result,
)
```

**제안하는 키트 API(후, 미구현).**

```python
from mcp_extensions_kit.messages import message_input, message_result  # proposed module

server.graph_tool(
    "research_accounts", graph, description=..., input_schema=object_schema("list_id"),
    task=True, graph_version="research-v1",
    to_input=message_input("Prepare a research report for my uploaded accounts.", keep=["list_id"]),
    to_result=message_result(
        text=lambda state: state["messages"][-1].text if state["outcome"] == "completed"
        else OUTCOME_TEXT[state["outcome"]],
        structured=["outcome", "report_id", "scope"],  # copies only the fields present in the state
    ),
)
```

**영향.** 메시지 기반 그래프마다 같은 변환 두 개를 다시 작성합니다. 기본값을 그대로 쓰면 메시지 목록과 내부 상태가 클라이언트에 노출됩니다. 제안 도우미는 변환만 줄이며, 질문하면 노드가 처음부터 재실행되는 동작은 그대로입니다.

**재실행 비교.** [`tests/test_research_example.py:359`](../../tests/test_research_example.py#L359)의 `test_question_replay_through_langchain_tool`은 읽기 전용 `@tool` 호출 직후와 호출 도중에 같은 폼을 요청합니다. 두 경로 모두 읽기 횟수가 2, 재개 전후 첫 `HumanMessage`의 타입과 문구가 같고, 최종 메시지 수가 2이며, SDK가 받은 텍스트와 구조화 결과가 `to_result`의 값과 일치합니다. 도구 호출 도중 질문도 막히지 않지만 도구가 다시 실행되므로, 쓰기 도구(`write_report`)는 질문 뒤의 `report` 노드에서만 호출합니다.

## 2. SDK로 보내는 Task 요청

**시도한 작업.** 공식 SDK의 `ClientSession`으로 `skills/list`와 `tasks/get`·`tasks/update`·`tasks/cancel`을 보내려고 했습니다.

**파일·줄.** [`tests/test_research_example.py:48`](../../tests/test_research_example.py#L48)의 요청·결과 모델, [`:68`](../../tests/test_research_example.py#L68)의 `CLAIMS`, [`:131`](../../tests/test_research_example.py#L131)의 `request`.

**기대와 실제.** `ClientSession`에 Task 메서드가 있어 `taskId`가 `Mcp-Name` 헤더로 들어갈 것으로 기대했습니다. 실제로 `mcp==2.3.0`에는 이 확장의 Task 메서드가 없습니다. `send_request`는 요청 모델의 `name_param`이 있어야 헤더를 붙이고, 결과 모델도 호출자가 넘겨야 합니다. 그래서 요청 모델과 공통 함수를 직접 정의했습니다. 같은 처리가 예제마다 반복됩니다. [#51](https://github.com/lsmman/mcp-extensions-kit/issues/51)

**현재 필요한 코드(전).**

```python
class ExtensionRequest(types.Request[dict, str]):
    pass

class TaskRequest(ExtensionRequest):
    name_param = "taskId"  # send_request copies params["taskId"] into Mcp-Name

class ExtensionResult(types.Result):
    model_config = ConfigDict(extra="allow")

async def request(client, method, **params):
    spec = TaskRequest if method.startswith("tasks/") else ExtensionRequest
    result = await client.send_request(spec(method=method, params=params), ExtensionResult)
    return result.model_dump(by_alias=True, exclude_none=True)

status = await request(client, "tasks/get", taskId=task_id)
await request(client, "tasks/update", taskId=task_id, inputResponses={key: answer})
await request(client, "tasks/cancel", taskId=task_id)
```

**제안하는 키트 API(후, 미구현).**

```python
from mcp_extensions_kit.client import TaskClient  # proposed shared SDK adapter

tasks = TaskClient(client)
status = await tasks.get(task_id)
await tasks.update(task_id, {key: answer})
await tasks.cancel(task_id)
```

**영향.** 예제와 클라이언트마다 같은 요청 모델과 헤더 규칙을 복사합니다. `name_param`을 빠뜨리면 `Mcp-Name` 헤더 없이 요청이 나갑니다.

## 3. LangChain 직접 import

**시도한 작업.** 노드에 `BaseChatModel`을 주입하고, `HumanMessage`·`@tool`·`FakeListChatModel`을 쓰려고 했습니다.

**파일·줄.** [`server.py:11`](server.py#L11)부터 [`server.py:14`](server.py#L14)까지의 `langchain_core` import와 [`pyproject.toml:9`](../../pyproject.toml#L9)의 `dependencies`.

**기대와 실제.** 예제가 직접 import하는 패키지는 의존성에 선언되어 있을 것으로 기대했습니다. 실제로 `pyproject.toml`에는 `langchain-core`가 없고, 잠금 파일에서 `langgraph`의 전이 의존성으로 `langchain-core==1.8.5`가 설치될 뿐입니다. `langgraph`가 의존성을 바꾸면 예제 import가 깨질 수 있습니다. 선언 여부는 [#72](https://github.com/lsmman/mcp-extensions-kit/issues/72)에서 결정합니다.

**현재 필요한 코드(전).**

```toml
# pyproject.toml: langchain-core arrives only through langgraph
dependencies = [
    "langgraph>=1.2.24,<2",
    # ...
]
```

```python
from langchain_core.language_models import BaseChatModel  # not declared anywhere
```

**제안하는 구성(후, 미적용).**

```toml
# pyproject.toml: the examples declare what they import
[project.optional-dependencies]
examples = ["langchain-core>=1.8.5,<2"]
```

```python
from langchain_core.language_models import BaseChatModel  # declared by the examples extra
```

**영향.** import 문은 같고 설치 구성만 다릅니다. 직접 선언하면 전이 의존성이 바뀌어도 예제에 필요한 패키지가 설치되고, 지원 버전 범위가 문서로 남습니다.
