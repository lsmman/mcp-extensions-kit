# mcp-extensions-kit

[![CI](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml?query=branch%3Amain)

MCP 스펙 `2026-07-28`의 확장 기능 네 가지를 갖춘 **MCP 서버를 만드는 Python 라이브러리이자 틀**입니다. 이 라이브러리로 서버를 만들면 네 기능을 함께 제공할 수 있고, 질문·재요청, 파일 확인, 서버 재시작 같은 공통 처리를 라이브러리가 맡습니다. 개발자는 도구의 업무 로직만 작성하면 됩니다. 사용자 질문과 장시간 작업은 [LangGraph](https://github.com/langchain-ai/langgraph)로 실행합니다.

이 라이브러리로 만든 서버는 다음 기능을 쓸 수 있습니다.

| 기능 | 하는 일 |
|---|---|
| **Skills over MCP** | 폴더의 `SKILL.md`와 참고 파일을 제공합니다. 클라이언트는 파일마다 크기와 SHA-256으로 내용을 검증할 수 있습니다. |
| **Elicitation** | 결제나 삭제처럼 위험한 작업 전에 사용자에게 묻고, 승인된 작업은 **한 번만** 실행합니다. |
| **Tasks** | LangGraph 작업을 백그라운드에서 실행합니다. 작업 중 질문에 답할 수 있고, 서버가 갑자기 종료돼도 이어서 실행합니다. |
| **File Uploads** | 파일을 모델이 읽는 대화 내용에 넣지 않고 별도 주소로 주고받습니다. 업로드한 파일을 확인한 뒤에만 도구를 실행합니다. |

> **상태:** v0.1이며, 서버 한 대에서 사용하는 것을 전제로 합니다. 지원 범위와 알려진 한계는 아래와 [설계 문서](docs/design.md)에 정리했습니다.

## 왜 만들었나

2026년 11월 [Anthropic 발표](https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more) 이후 MCP 서버도 스킬 제공, 장시간 작업, 중간 승인, 파일 전송을 다룰 수 있게 됐습니다. 하지만 이 기능들을 실제 서버에 넣으려 하니 공백이 있었습니다.

- **공식 Python SDK(`mcp` 2.3.0)에는** 새 MCP의 기본 구조와 질문·재요청(MRTR)은 있지만 Tasks, Skills, Files의 서버 구현은 없습니다.
- **기존 구현은 기능별로 흩어져 있었습니다.** 네 기능을 한 서버에 함께 제공하고 서로 맞물리게 처리하는 Python 라이브러리는 찾지 못했습니다([조사 결과](docs/reference-implementations.md)).
- **어려운 문제는 프로토콜보다 실패 처리에 있었습니다.** 같은 승인을 두 번 쓰는 문제, 파일이 도착하기 전에 도구를 실행하는 문제, 재시작 뒤 작업이 사라지거나 두 번 실행되는 문제, 다른 사용자의 작업에 접근하는 문제를 직접 막아야 했습니다.

그래서 이런 공통 처리를 서버마다 다시 구현하지 않도록 **틀로 만들었습니다.** 개발자는 도구의 업무 로직만 작성하고, 위 문제는 라이브러리가 처리합니다. 로드맵은 [Issues](https://github.com/lsmman/mcp-extensions-kit/issues)와 [마일스톤](https://github.com/lsmman/mcp-extensions-kit/milestones)에 있습니다.

## 빠른 시작

Python 3.11 이상과 [uv](https://docs.astral.sh/uv/)가 필요합니다.

```bash
git clone https://github.com/lsmman/mcp-extensions-kit.git
cd mcp-extensions-kit
uv sync

uv run python examples/demo_server.py   # 터미널 1
uv run python examples/demo_client.py   # 터미널 2
```

데모는 이 라이브러리로 만든 예제 서버입니다. 데모 클라이언트가 MCP 요청을 직접 보내 네 기능을 차례로 실행합니다.

```text
== discover: ['io.modelcontextprotocol/files', 'io.modelcontextprotocol/skills', 'io.modelcontextprotocol/tasks']
== Skills
   skill://release-notes/SKILL.md  size and digest match: True
== Elicitation
   question: Delete the project alpha?
   result: Deleted alpha.
   replay rejected: -32602
== Files
   first call: upload_required
   upload: 201
   result: The file has 2 data rows.
   download matches size and digest: True
== Tasks with LangGraph
   status: input_required | Publish this outline? ...
   status: completed | result: {"topic": "MCP", ..., "approved": true}
```

## 사용법

### 1. 서버 만들기

```python
import os
from pathlib import Path

from mcp_extensions_kit import ExtensionServer

server = ExtensionServer(
    "my-server",
    keys=[os.urandom(32)],          # 운영 환경에서는 비밀값 저장소에서 읽고 재시작 후에도 유지
    data_dir=Path(".data"),         # Task, 체크포인트, 파일 저장 위치
    public_url="http://127.0.0.1:8000",
    skills_dir=Path("skills"),      # 선택: 제공할 스킬 폴더
)
```

`keys`는 `requestState`와 파일 주소를 암호화하는 키입니다. **키가 바뀌면 이전에 발급한 상태와 주소를 사용할 수 없습니다.** 키를 교체할 때는 새 키를 맨 앞에 넣고, 이전 키도 함께 남겨 두세요.

### 2. 사용자에게 확인받는 도구 (Elicitation)

```python
from mcp_extensions_kit import FormRequest, ToolCall, ToolOutput

CONFIRM = {"type": "object", "properties": {"confirm": {"type": "boolean"}}, "required": ["confirm"]}


@server.tool(
    "delete_project",
    description="Delete a project after the user confirms.",
    input_schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
)
async def delete_project(call: ToolCall) -> ToolOutput:
    name = call.arguments["name"]
    answer = call.ask("confirm", FormRequest(f"Delete {name}?", CONFIRM))
    if not answer.accepted or not answer.content["confirm"]:
        return ToolOutput(f"Kept {name}.")
    await call.once()               # 모든 질문이 끝난 뒤, 실제 작업 직전에 호출
    return ToolOutput(f"Deleted {name}.")
```

`call.ask()`에 저장된 답이 없으면 실행을 멈추고 클라이언트에 질문을 보냅니다. 답이 오면 **도구 함수를 처음부터 다시 실행**하고, 이번에는 `call.ask()`가 저장된 답을 반환합니다. 다시 실행할 때 질문 내용이 바뀌었으면 이전 답을 쓰지 않고 다시 묻습니다.

`await call.once()`는 같은 승인을 한 번만 쓰게 합니다. 같은 요청이 다시 오면 `-32602`로 거부하므로 **삭제가 두 번 실행되지 않습니다.** 비밀번호, API 키, 결제 정보처럼 폼으로 받으면 안 되는 값은 `UrlRequest`로 외부 페이지에 보냅니다.

### 3. 오래 걸리는 LangGraph 작업 (Tasks)

```python
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from mcp_extensions_kit import FormRequest, ask_user


class Plan(TypedDict, total=False):
    topic: str
    outline: str
    approved: bool


def draft(state: Plan) -> Plan:
    return {"outline": f"Outline about {state['topic']}"}


def review(state: Plan) -> Plan:
    answer = ask_user(FormRequest(f"Publish? {state['outline']}", CONFIRM))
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
    description="Draft an outline and ask for approval.",
    input_schema={"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]},
)
```

- **Tasks를 지원하는 클라이언트:** `taskId`를 바로 받고 `tasks/get`으로 진행 상황을 확인합니다. 질문은 `tasks/update`로 답합니다.
- **지원하지 않는 클라이언트:** 같은 그래프를 요청 안에서 실행합니다. 질문이 나오면 답을 받은 뒤 **멈춘 곳부터** 이어서 실행합니다.
- **서버가 종료된 경우:** 다른 서버나 다시 시작한 서버가 작업을 이어받습니다. 완료된 노드는 다시 실행하지 않지만, **실행 중이던 노드는 다시 실행될 수 있습니다.** 외부에 영향을 주는 노드는 여러 번 실행돼도 결과가 같게 만드세요.

### 4. 파일 받고 돌려주기 (File Uploads)

```python
from mcp_extensions_kit import FileSpec, OutputFile


@server.tool(
    "summarize_csv",
    description="Count the rows of a CSV file.",
    input_schema={"type": "object", "properties": {}, "required": ["file"]},
    files={"file": FileSpec(("text/csv",), max_size=10_000_000)},
)
async def summarize_csv(call: ToolCall) -> ToolOutput:
    data = call.files["file"].data          # 크기와 해시를 확인한 파일 내용
    rows = len(data.splitlines()) - 1
    summary = OutputFile("summary.csv", "text/csv", f"rows,{rows}\n".encode())
    return ToolOutput(f"{rows} rows.", files=[summary])
```

첫 호출에서는 도구를 실행하지 않고 업로드 주소를 반환합니다. 클라이언트가 파일을 올린 뒤 같은 요청을 다시 보내면, 라이브러리는 **저장된 파일의 크기와 SHA-256을 확인한 다음 도구를 한 번만 실행합니다.** 반환한 파일은 다운로드 주소로 제공합니다. `accept`는 파일 종류만 확인하므로, **파일 내용이 올바른지는 도구에서 직접 확인하세요.**

### 5. 실행

```python
import uvicorn

app = server.asgi_app()
uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
```

**`access_log=False`가 필요합니다.** 파일 주소에 접근 권한이 들어 있어, 접근 로그가 켜져 있으면 주소가 로그에 남습니다.

인증 없이 실행하면 모든 요청을 같은 사용자(`anonymous`)로 처리하므로 로컬 주소에서만 실행할 수 있습니다. 외부에 공개하려면 `asgi_app(auth=..., token_verifier=...)`로 OAuth를 설정하세요. 이때 **토큰에 사용자 ID(`subject`)가 있어야** 사용자별로 Task와 상태가 분리됩니다.

## 전체 구조

```mermaid
flowchart TB
    client["MCP 클라이언트"]

    subgraph kit["mcp-extensions-kit"]
        sdk["공식 SDK의 저수준 Server<br/>HTTP, 버전, 인증, 헤더"]
        server["server.py<br/>요청 분배와 기능 조합"]
        skills["skills.py<br/>Skills"]
        elicit["elicitation.py<br/>질문과 답변 검증"]
        tasks["tasks.py<br/>Task 실행과 복구"]
        graph["graph.py<br/>LangGraph 실행과 재개"]
        files["files.py<br/>2단계 업로드"]
        state["state.py<br/>암호화한 상태"]
        store["store.py<br/>SQLite: Task, 사용 기록"]
        storage["storage.py<br/>파일 저장과 전송"]
    end

    client -->|"POST /mcp"| sdk --> server
    client -->|"PUT/GET /files/..."| storage
    server --> skills & elicit & tasks & graph & files
    tasks --> graph & store
    files --> state & store & storage
    server --> state
```

| 모듈 | 역할 |
|---|---|
| `server.py` | 도구 등록, 요청 처리, 요청마다 클라이언트 지원 기능 확인, 앱 시작과 종료 |
| `elicitation.py` | 질문 형식 검증, 비밀값처럼 보이는 입력란 거부, 답변 검증 |
| `tasks.py` | Task 생성·조회·답변·취소, 실행 권한(lease), 서버 종료 후 복구 |
| `graph.py` | LangGraph 실행, 질문에서 멈춘 곳부터 재개, 이미 답한 질문 구분 |
| `files.py` | 업로드 요청, 파일 확인, 다운로드 정보 생성 |
| `skills.py` | 스킬 폴더 읽기, 파일 목록과 해시 생성 |
| `state.py` | `requestState`를 AES-256-GCM으로 암호화하고 사용자·도구·인자에 묶음 |
| `store.py` | SQLite 트랜잭션으로 상태 변경과 한 번만 쓰는 값 관리 |
| `storage.py` | 파일을 덮어쓰지 않고 저장, 서명한 전송 주소, 오래된 파일 정리 |

모듈 간 공용 타입은 [`contracts.py`](src/mcp_extensions_kit/contracts.py)에 있습니다. 자세한 내용은 다음 문서를 참고하세요.

- [아키텍처](docs/architecture.md): 구조, 데이터 저장 위치, 신뢰 경계
- [기능별 흐름](docs/flows.md): 기능별 요청 순서와 장애 복구 다이어그램
- [구현 근거](docs/implementation-basis.md): 근거가 되는 스펙과 SDK 코드
- [설계와 완료 조건](docs/design.md): 모듈 인터페이스와 제외한 기능

## 검증

- **테스트:** 1,461개를 통과했고 `ruff` 검사도 통과했습니다. 거부, 동시 실행, 서버 재시작, 프로세스 강제 종료(`SIGKILL`) 상황도 테스트합니다.
- **실제 서버:** uvicorn에서 데모 클라이언트로 네 기능을 확인했습니다.
- **독립 검토:** 구현에 참여하지 않은 에이전트가 보안과 스펙 준수를 검토했습니다. 심각하거나 높은 등급의 문제는 없었고, 발견한 중간 등급 문제와 스펙 위반은 수정했습니다. 경과는 [HISTORY.md](HISTORY.md)에 기록했습니다.
- **확인하지 못한 것:** Claude 같은 실제 MCP 클라이언트와의 연결입니다. Claude에서 파일 전송을 쓰려면 Claude Directory 등록과 파일 호스트 승인도 필요합니다.

```bash
uv run pytest
uv run ruff check .
```

## 한계

- **서버 한 대 전용:** SQLite, 로컬 파일, LangGraph SQLite 체크포인터를 사용합니다.
- **파일 전송은 실험 단계:** File Uploads는 MCP의 실험용 초안이라 규격이 바뀔 수 있습니다.
- **추가 기능 제한:** inline 파일, 파일 배열, Task 상태 알림, `dynamic` 스킬은 지원하지 않습니다.
- **사용량과 재시도 제한 없음:** 사용자별 사용량 제한이 없습니다. 서버를 계속 종료시키는 작업도 만료될 때까지 다시 실행될 수 있습니다.
- **LangGraph 버전 고정:** `mcp`는 2.3.0으로 고정했습니다. LangGraph의 내부 동작에 맞춘 처리가 있어, 버전을 올리면 관련 테스트를 다시 확인해야 합니다.

## 참여하기

> **라이선스를 정하기 전([#1](https://github.com/lsmman/mcp-extensions-kit/issues/1))에는 외부 기여 코드를 병합하지 않으니, 코드 작업을 시작하지 마세요.** 이슈, 설계 의견, 리뷰는 지금도 환영합니다.
>
> **English:** There's no license yet, so we can't merge outside code. Please don't start coding until [#1](https://github.com/lsmman/mcp-extensions-kit/issues/1) is settled. Issues, design feedback and reviews are welcome now. See the [English summary](CONTRIBUTING.md#english-summary).

라이선스를 정한 뒤 처음 참여한다면 [`good first issue`](https://github.com/lsmman/mcp-extensions-kit/labels/good%20first%20issue)를 살펴보세요. **[`status:ready`](https://github.com/lsmman/mcp-extensions-kit/labels/status%3Aready) 이슈는 허락을 기다리지 않고 시작할 수 있습니다.**

- [기여 안내](CONTRIBUTING.md): 이슈 고르기, 개발 환경, PR과 리뷰, AI 사용 규칙
- [운영 방식](GOVERNANCE.md) · [유지관리자 안내](docs/maintainer-guide.md) · [보안 신고](SECURITY.md)
- [버그나 불편한 점 알리기](https://github.com/lsmman/mcp-extensions-kit/issues/new/choose) · [설계 원칙](docs/principles.md) · [프로젝트를 오래 유지하는 방법](docs/sustainability.md)
- [질문과 아이디어](https://github.com/lsmman/mcp-extensions-kit/discussions)

## 참고

- [구현 검토 노트](docs/mcp-extensions-implementation-note.md): 이 프로젝트의 출발점이 된 노트입니다. 이후 조사에서 고칠 점이 발견됐으니 아키텍처와 설계 문서를 우선 참고하세요.
- [참고 구현 모음](docs/reference-implementations.md)
- [코드·테스트·안전 규칙](AGENTS.md)
- [v0.1 개발 기록](HISTORY.md)
