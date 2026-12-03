# 모의 인프라 예제에서 확인한 인터페이스

## 메시지 변환과 질문 재실행

[`server.py:89`](server.py#L89)의 요약 노드에서 모의 계획을 조회하고 AI 메시지를 체크포인트에 남겼습니다. [`server.py:102`](server.py#L102)의 비용 폼은 그 메시지를 읽습니다. 질문 노드가 재개 시 처음부터 실행되므로 모델 호출을 별도 노드에 두었습니다. [`server.py:138`](server.py#L138)에서 SDK 입력을 `HumanMessage`로 변환하고, `to_result`에서 텍스트와 업무 결과를 각각 `content`와 `structuredContent`에 담습니다. 메시지 기반 그래프의 입출력에 이 변환이 반복됩니다.

현행 코드

```python
server.graph_tool(name, graph, to_input=to_input, to_result=to_result, **options)
```

제안 API

```python
server.graph_tool(name, graph, message_adapter=message_adapter, **options)
```

변환기를 재사용할 수 있습니다. 질문하면 노드가 재실행되는 동작은 그대로 적용됩니다.

[`tests/test_infra_example.py:457`](../../tests/test_infra_example.py#L457)에서는 읽기 전용 도구 호출 직후와 호출 중에 같은 폼을 요청합니다. 두 경로의 읽기 횟수, 재개 전후 `HumanMessage` 타입과 문구, 최종 메시지 수, SDK가 받은 텍스트와 구조화 결과를 대조합니다. 읽기 전용 도구를 질문과 같은 노드에 둘 때 재호출에 대비해야 합니다.

## SDK 확장 요청

[`tests/test_infra_example.py:222`](../../tests/test_infra_example.py#L222)의 `_request`에서 SDK를 통해 Task 상태를 조회했습니다. Task ID가 `Mcp-Name`으로 전달되어야 하므로 요청 모델에 `name_param`을 두고 결과 모델을 전달했습니다. 각 예제에서 이 처리가 반복됩니다. [#51](https://github.com/lsmman/mcp-extensions-kit/issues/51)

현행 코드

```python
await client.send_request(TaskRequest(method="tasks/get", params={"taskId": task_id}), ExtensionResult)
```

제안 API

```python
await tasks.get(client, task_id)
```

공통 SDK 어댑터가 이름 헤더와 결과 모델을 관리할 수 있습니다.

## LangChain 직접 import

[`server.py:7`](server.py#L7)에서 모델, 메시지, 도구 타입을 가져왔습니다. 잠금 파일은 전이 의존성으로 `langchain-core==1.8.5`를 설치합니다. 직접 사용하는 패키지의 선언 여부는 [#72](https://github.com/lsmman/mcp-extensions-kit/issues/72)에서 결정합니다.

현행 코드

```python
from langchain_core.language_models import BaseChatModel
```

제안 구성에서 사용하는 코드

```python
# Declared directly in the example's dependency configuration.
from langchain_core.language_models import BaseChatModel
```

import 문은 같습니다. 직접 의존성을 선언하면 전이 의존성이 바뀌어도 필요한 패키지가 설치됩니다.
