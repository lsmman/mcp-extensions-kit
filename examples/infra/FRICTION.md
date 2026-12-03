# 모의 인프라 예제에서 확인한 인터페이스

각 항목은 시도한 작업, 파일·줄, 기대와 실제, 현재 필요한 코드(전), 제안하는 키트 API(후), 영향 순서로 적습니다. "후" 코드는 아직 키트에 없는 제안이며, 현행 API는 "전" 코드뿐입니다.

## 1. 메시지 상태 그래프의 입출력 변환

**시도한 작업.** `MessagesState`를 확장한 그래프를 `graph_tool`로 등록하고, SDK 인자를 첫 `HumanMessage`로 바꾼 뒤 결과에서는 사용자에게 필요한 텍스트와 업무 결과만 돌려주려고 했습니다.

**파일·줄.** [`server.py:95`](server.py#L95)의 요약 노드가 모의 계획과 장부를 읽고 모델의 `AIMessage`를 상태에 남깁니다. [`server.py:117`](server.py#L117)의 비용 폼은 그 메시지를 읽습니다. 질문 노드는 재개 시 처음부터 실행되므로 모델 호출은 별도 노드에 두었습니다. 변환 코드는 [`server.py:153`](server.py#L153)의 `to_input`과 [`server.py:159`](server.py#L159)의 `to_result`이고, [`server.py:201`](server.py#L201)에서 등록합니다.

**기대와 실제.** 메시지 상태 그래프를 등록하면 키트가 인자를 메시지로 바꾸고 결과 텍스트를 골라 줄 것으로 기대했습니다. 실제 기본값은 `to_input=dict`로 인자를 그대로 넘기므로 `HumanMessage`가 생기지 않습니다. 기본 결과 변환([`graph.py:377`](../../src/mcp_extensions_kit/graph.py#L377))은 메시지 목록과 내부 필드까지 포함한 상태 전체를 JSON 텍스트와 `structuredContent`로 내보냅니다. 그래서 두 함수를 직접 작성했습니다.

**현재 필요한 코드(전).**

```python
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

server.graph_tool(
    "apply_plan", graph, description=..., input_schema=_object_schema("plan_id"),
    task=True, graph_version="infra-v1", to_input=to_input, to_result=to_result,
)
```

**제안하는 키트 API(후, 미구현).**

```python
from mcp_extensions_kit.messages import message_input, message_result  # proposed module

server.graph_tool(
    "apply_plan", graph, description=..., input_schema=_object_schema("plan_id"),
    task=True, graph_version="infra-v1",
    to_input=message_input("Review my uploaded mock infrastructure plan.", keep=["plan_id"]),
    to_result=message_result(
        text=lambda state: OUTCOME_TEXT[state["outcome"]],
        structured=["outcome", "receipt_id"],  # copies only the fields present in the state
    ),
)
```

**영향.** 메시지 기반 그래프마다 같은 변환 두 개를 다시 작성합니다. 기본값을 그대로 쓰면 메시지 목록과 내부 상태가 클라이언트에 노출됩니다. 제안 도우미는 변환만 줄이며, 질문하면 노드가 처음부터 재실행되는 동작은 그대로입니다.

**재실행 비교.** [`tests/test_infra_example.py:482`](../../tests/test_infra_example.py#L482)에서는 읽기 전용 도구 호출 직후와 호출 중에 같은 폼을 요청합니다. 두 경로 모두 읽기 횟수가 2, 재개 전후 `HumanMessage` 타입과 문구가 같고, 최종 메시지 수가 2이며, SDK가 받은 텍스트와 구조화 결과가 일치합니다. 읽기 전용 도구를 질문과 같은 노드에 두면 재개할 때 다시 호출되므로, 쓰기 도구는 질문 노드에 두지 않습니다.

## 2. SDK로 보내는 Task 요청

**시도한 작업.** 공식 SDK의 `ClientSession`으로 `tasks/get`·`tasks/update`·`tasks/cancel`을 보내려고 했습니다.

**파일·줄.** [`tests/test_infra_example.py:141`](../../tests/test_infra_example.py#L141)의 요청·결과 모델과 [`tests/test_infra_example.py:222`](../../tests/test_infra_example.py#L222)의 `_request`.

**기대와 실제.** `ClientSession`에 Task 메서드가 있어 `taskId`가 `Mcp-Name` 헤더로 들어갈 것으로 기대했습니다. 실제로 `mcp==2.3.0`에는 이 확장의 Task 메서드가 없습니다. `send_request`는 요청 모델의 `name_param`을 보고서야 헤더를 붙이고, 결과 모델도 호출자가 넘겨야 합니다. 그래서 요청 모델 세 개와 공통 함수를 직접 정의했습니다. 같은 처리가 예제마다 반복됩니다. [#51](https://github.com/lsmman/mcp-extensions-kit/issues/51)

**현재 필요한 코드(전).**

```python
class ExtensionRequest(types.Request[dict, str]):
    pass

class TaskRequest(ExtensionRequest):
    name_param = "taskId"  # send_request copies params["taskId"] into Mcp-Name

class ExtensionResult(types.Result):
    model_config = ConfigDict(extra="allow")

async def _request(client, method, **params):
    spec = TaskRequest if method.startswith("tasks/") else ExtensionRequest
    result = await client.send_request(spec(method=method, params=params), ExtensionResult)
    return result.model_dump(by_alias=True, exclude_none=True)

task = await _request(client, "tasks/get", taskId=task_id)
await _request(client, "tasks/update", taskId=task_id, inputResponses={key: answer})
await _request(client, "tasks/cancel", taskId=task_id)
```

**제안하는 키트 API(후, 미구현).**

```python
from mcp_extensions_kit.client import TaskClient  # proposed shared SDK adapter

tasks = TaskClient(client)
task = await tasks.get(task_id)
await tasks.update(task_id, {key: answer})
await tasks.cancel(task_id)
```

**영향.** 예제와 클라이언트마다 같은 요청 모델과 헤더 규칙을 복사합니다. `name_param`을 빠뜨리면 `Mcp-Name` 헤더 없이 요청이 나갑니다.

## 3. LangChain 직접 import

**시도한 작업.** 노드에 `BaseChatModel`을 주입하고, `HumanMessage`·`@tool`·`FakeListChatModel`을 쓰려고 했습니다.

**파일·줄.** [`server.py:7`](server.py#L7)부터 [`server.py:10`](server.py#L10)까지의 `langchain_core` import와 [`pyproject.toml:9`](../../pyproject.toml#L9)의 `dependencies`.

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
