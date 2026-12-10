<p align="center">
  <a href="https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more"><img src="https://assets.claude.com/c801d50355ebd35519eb1d82598a4c903298e966.png" alt="Skills over MCP: 서버가 스킬(전문 지식), 도구(실행할 작업), 리소스(참고 자료)를 제공합니다. 스킬은 필요할 때만 불러오고 서버와 함께 업데이트됩니다." width="760"></a>
  <br><sub>이미지: Anthropic, <a href="https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more">MCP servers can now ship skills, run tasks, and more with Claude</a></sub>
</p>

# mcp-extensions-kit

[![CI](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml?query=branch%3Amain)

[English](README.md) | **한국어**

Skills, Tasks, Elicitation, File Uploads를 지원하는 MCP 서버를 만들 때 쓰는 Python 라이브러리이자 틀입니다. 도구 함수만 작성하면 재요청 처리, 승인 재사용 방지, 업로드 확인, 재시작 후 복구는 라이브러리가 맡습니다. 그래프 도구의 질문과 오래 걸리는 작업은 [LangGraph](https://github.com/langchain-ai/langgraph)로 실행합니다. MCP 스펙 `2026-07-28`을 기준으로 만들었습니다.

| 기능 | 서버에서 할 수 있는 일 |
|---|---|
| **Skills over MCP** | 폴더에 있는 `SKILL.md`와 참고 파일을 제공합니다. 클라이언트는 크기와 SHA-256으로 각 파일을 확인할 수 있습니다. |
| **Elicitation** | 결제하거나 삭제하기 전에 사용자에게 묻고, 승인 하나를 한 번만 사용합니다. |
| **Tasks** | LangGraph 작업을 백그라운드에서 실행하고, 중간에 질문하고, 서버가 갑자기 꺼져도 이어서 실행합니다. |
| **File Uploads** | 모델의 대화에 파일을 넣지 않고 별도 주소로 주고받습니다. 파일 크기가 선언한 크기와 같을 때만 도구를 실행합니다. 클라이언트가 보낸 파일과의 SHA-256 대조는 클라이언트가 `digest`를 보낼 때만 합니다. |

현재 버전은 v0.1입니다. 서버 한 대에서만 쓸 수 있고 아직 PyPI에 없습니다. 실제 MCP 클라이언트 중에서는 [openai/mcpfs](#mcpfs로-시험한-결과)와 [MCP Inspector CLI](#mcp-inspector로-시험한-결과)로 시험했고, Claude로는 시험하지 않았습니다([클라이언트별 지원](#실제-클라이언트로-시험한-결과)). 사용하기 전에 [한계](#한계)를 확인하세요.

## 왜 만들었나

2026년 11월 Anthropic은 MCP 서버가 Claude에 스킬을 제공하고, 오래 걸리는 작업을 맡고, 중간에 질문하고, 파일을 주고받는 방법을 [소개했습니다](#프로젝트-소개). 네 기능을 Python 서버 하나에 넣고 싶었지만, 공식 SDK(`mcp` 2.3.0)에는 Tasks, Skills, Files의 서버 구현이 없었습니다. 네 기능을 함께 제공하는 Python 라이브러리도 찾지 못했습니다([조사 결과](docs/reference-implementations.md)).

가장 어려운 부분은 실패했을 때의 처리였습니다.

- 클라이언트가 승인된 요청을 다시 보내 같은 프로젝트가 두 번 삭제됩니다.
- 파일이 도착하기 전에 도구가 실행됩니다.
- 서버를 다시 시작하면 작업이 사라지거나, 이미 끝난 단계가 또 실행됩니다.
- 다른 사용자의 작업을 볼 수 있습니다.

서버를 만들 때마다 이 문제를 다시 풀지 않도록 해결 방법을 틀에 담았습니다. 앞으로 할 일은 [이슈](https://github.com/lsmman/mcp-extensions-kit/issues)와 [마일스톤](https://github.com/lsmman/mcp-extensions-kit/milestones)에서 볼 수 있습니다.

## 빠른 시작

Python 3.11 이상과 [uv](https://docs.astral.sh/uv/)가 필요합니다. macOS와 Linux를 지원하며, Windows에서는 WSL을 사용하세요.

```bash
git clone https://github.com/lsmman/mcp-extensions-kit.git
cd mcp-extensions-kit
uv sync

uv run python examples/demo_server.py   # 터미널 1
uv run python examples/demo_client.py   # 터미널 2
```

서버를 실행한 상태에서 `uv run python examples/agent_client.py "MCP"`를 실행해 보세요.
클라이언트는 서버의 질문(승인을 묻는 초안)을 출력한 뒤 승인 여부를 묻습니다.
`--decision approve`나 `--decision decline`은 미리 정한 답을 보내는 경로입니다. 질문은 출력되지만 묻지 않고 바로 답을 보냅니다.
초안과 결정 결과는 JSON으로 출력됩니다. 실패하면 트레이스백 대신 단계(connect, create task, poll, answer, read result)와 안전한 오류 코드를 한 줄로 출력합니다.
데모 스크립트는 서버 포트로 `DEMO_PORT`(기본값 8765)를 씁니다. `agent_client.py`는 127.0.0.1에만 접속하므로 프록시 설정을 무시합니다(`trust_env=False`).
데모 서버는 시스템 임시 폴더(`TMPDIR`) 아래에 새 `mcp-kit-demo-*` 폴더를 만들어 데이터를 두며, 이 폴더를 지우지 않습니다.

데모 서버에는 네 기능이 모두 있습니다. 데모 클라이언트는 MCP 요청을 직접 보내고 결과를 출력합니다.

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

스킬 리소스나 다운로드 파일의 크기 또는 해시가 일치하지 않으면 데모 클라이언트는 종료 코드 1을 반환합니다.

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
)
```

`keys`는 `requestState`와 파일 주소를 암호화하는 키입니다. 키를 목록에서 빼면 그 키로 만든 상태와 주소를 쓸 수 없습니다. 키를 교체할 때는 새 키를 맨 앞에 넣고 이전 키를 뒤에 남겨 두세요.

스킬을 제공하려면 스킬 디렉터리를 만든 뒤 `skills_dir`로 전달하세요. 위 예제는 빈 디렉터리에서도 시작할 수 있도록 이 선택 설정을 생략합니다.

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

저장된 답이 없으면 `call.ask()`가 도구를 멈추고 클라이언트에 질문을 보냅니다. 사용자가 답하면 **함수를 처음부터 다시 실행하고**, 이때 `call.ask()`가 그 답을 반환합니다. 그사이에 질문이 바뀌었다면 사용자에게 다시 묻습니다.

`await call.once()`를 호출하면 승인을 사용한 것으로 처리합니다. 같은 요청이 다시 오면 서버가 `-32602`로 거부하므로 프로젝트가 두 번 삭제되지 않습니다. 비밀번호, API 키, 결제 정보는 폼으로 받지 마세요. `UrlRequest`를 사용해 웹페이지에서 입력받으세요.

### 3. 오래 걸리는 LangGraph 작업 (Tasks)

<p align="center">
  <a href="https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more"><img src="https://assets.claude.com/e53adba43ded0a4377bdd900155891633b3edbc7.png" alt="Tasks: Claude가 오래 걸리는 작업을 MCP 서버에 맡기고 다른 일을 계속하다가, 준비된 결과를 받습니다." width="640"></a>
  <br><sub>이미지: Anthropic, 같은 글</sub>
</p>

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

Tasks를 지원하는 클라이언트는 `taskId`를 바로 받습니다. 진행 상황은 `tasks/get`으로 확인하고, 질문에는 `tasks/update`로 답합니다. 다른 클라이언트에서는 요청 안에서 그래프를 실행합니다. 답을 받을 때마다 멈춘 곳부터 이어집니다.

질문한 노드는 처음부터 다시 실행하며, 답은 사용자가 본 질문에만 사용합니다. 질문이 바뀌면 사용자에게 다시 묻고, 같은 노드의 뒤쪽 질문도 다시 물을 수 있습니다. 질문이 계속 바뀌면 10번 물은 뒤 오류로 멈춥니다. 질문은 저장된 상태로 만드세요. 현재 시각, 무작위 값, 새로 받은 모델 응답은 넣지 마세요.

서버가 꺼지면 다시 시작한 뒤 작업을 이어서 실행합니다. 끝난 노드는 다시 실행하지 않지만 **실행 중이던 노드는 다시 실행될 수 있습니다.** 이메일을 보내거나, 카드로 결제하거나, 다른 시스템을 바꾸는 노드는 두 번 실행돼도 안전하게 만드세요.

배포 사이에 그래프가 바뀔 수 있다면 `graph_tool`에 `graph_version="article-v1"`처럼 비어 있지 않은 버전을 지정하세요. 서브그래프 안쪽을 포함해 진행 중인 실행에 영향을 주는 코드를 바꾸면 버전도 바꾸세요. 진행 중인 실행은 기록된 버전과 현재 등록이 정확히 일치해야 재개합니다. 버전을 추가하거나 제거해도 보류합니다. 보류한 Task는 현재 상태를 유지하고, 버전이 맞는 다른 Task는 계속 실행됩니다. 요청 안에서 재시도하면 새 입력 스키마를 검사하기 전에 재시도 가능한 버전 오류를 반환하며 같은 `requestState`를 다시 쓸 수 있습니다. 만료 전에 원래 등록을 복원하고 다시 시도하세요. 직접 실행은 무버전을 포함해 등록 버전이 같을 때만 결과를 다시 만들며, 완료한 Task는 등록 버전과 관계없이 저장된 결과를 반환합니다. 처음부터 재개할 때까지 버전을 생략한 실행은 기존 방식으로 처리합니다. 버전에는 UTF-8로 표현할 수 있는 문자열을 쓰세요. 문자열을 정규화하지 않고 비교합니다.

`graph_version`을 처음 추가하거나 호환되지 않는 변경을 배포하기 전에 원래 등록에서 진행 중인 실행을 마치거나 취소하세요. 백업 복원, 마지막 그래프 단계와 결과 저장 사이의 장애, 문서화된 실행 경로 밖에서 다른 실행기에 작업을 넘기는 경우는 이 검사의 보호 범위에서 제외됩니다. [LangGraph 배포 지침](https://docs.langchain.com/oss/python/langgraph/backward-compatibility)

### 4. 파일 받고 돌려주기 (File Uploads)

```python
import csv
from io import StringIO

from mcp_extensions_kit import FileSpec, OutputFile


@server.tool(
    "summarize_csv",
    description="Count the rows of a CSV file.",
    input_schema={"type": "object", "properties": {}, "required": ["file"]},
    files={"file": FileSpec(("text/csv",), max_size=10_000_000)},
)
async def summarize_csv(call: ToolCall) -> ToolOutput:
    data = call.files["file"].data          # 크기 확인, digest를 보냈으면 SHA-256도 확인
    source = StringIO(data.decode("utf-8", "replace"), newline="")
    previous_limit = csv.field_size_limit()
    csv.field_size_limit(max(previous_limit, len(data)))
    try:
        records = csv.reader(source)
        next(records, None)  # Skip the header if present.
        rows = sum(1 for _ in records)
    finally:
        csv.field_size_limit(previous_limit)
    summary = OutputFile("summary.csv", "text/csv", f"rows,{rows}\n".encode())
    return ToolOutput(f"{rows} rows.", files=[summary])
```

헤더는 행 수에서 빼고, 따옴표로 감싼 필드 안의 줄바꿈은 같은 레코드에 포함합니다.
업로드 크기가 CSV 필드 크기 제한보다 크면 예제는 파싱하는 동안 제한을 높입니다.
이 제한은 스레드 간에 공유되므로 다른 스레드에서도 CSV를 파싱한다면 접근을 조율해야 합니다.

비어 있지 않은 파일을 올려야 하면 첫 호출은 `upload_required`와 업로드 주소를 반환하며, 도구는 아직 실행되지 않은 상태입니다. 클라이언트는 파일을 올린 뒤 처음과 같은 인자로 도구를 다시 호출하면서 첫 응답의 `requestState`를 함께 보냅니다. 라이브러리는 저장된 파일의 크기가 선언한 크기와 같은지, 읽은 내용이 저장할 때 기록한 SHA-256과 같은지 확인하고 도구를 한 번 실행합니다. 클라이언트가 보내려던 파일과의 SHA-256 대조는 클라이언트가 파일 메타데이터에 `digest`를 넣을 때만 합니다. 이 대조를 필수로 하려면 `FileSpec(..., require_digest=True)`를 쓰세요. `digest` 없는 요청은 거부됩니다. 전달한 파일이 모두 비어 있으면 도구가 빈 바이트를 받아 첫 호출에 실행됩니다. 도구가 반환한 파일은 별도 주소에서 받습니다.

`accept`는 클라이언트가 알려 준 파일 종류만 확인합니다. 파일 내용은 도구에서 확인해야 합니다.

### 5. 실행

```python
import uvicorn

app = server.asgi_app()
uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
```

`access_log=False`를 유지하세요. 파일 주소를 아는 사람은 만료될 때까지 그 주소를 쓸 수 있는데, 접근 로그를 켜면 주소가 로그에 남습니다.

인증 없이 실행하면 모든 요청을 같은 사용자(`anonymous`)로 처리하므로 로컬 주소에서만 실행할 수 있습니다. 외부에 공개하려면 `asgi_app(auth=..., token_verifier=...)`로 OAuth를 설정하세요. **`token_verifier`는 허용하는 모든 토큰에 `subject`를 넣어야 합니다.** 사용자마다 바뀌지 않고, 다른 사람에게 다시 쓰지 않는 ID를 사용하세요. 사용자 없이 서비스끼리 연결한다면 서비스마다 고정된 ID를 사용하세요. 클라이언트 ID와 `subject`는 유효한 유니코드 문자열이어야 합니다. 발급자를 지정하면 SDK가 사용하는 문자열 표현도 같은 검사를 거칩니다. 발급자가 있으면 타입은 정확히 `str`, `pydantic.AnyUrl`, `pydantic.AnyHttpUrl`, `pydantic.HttpUrl`, `pydantic_core.Url`, `pydantic_core.MultiHostUrl` 중 하나여야 합니다. 이미 확인한 발급자를 다른 URL 타입으로 다룬다면 `str(issuer)`로 바꿔 전달하세요. 주소 문자열이 이전과 같으면 기존 Task도 계속 조회할 수 있습니다. 발급자가 없으면 값을 넣지 말고, 문자열이나 URL이 아닌 값은 거부하세요. `AccessToken`의 `subject`는 기본 `str`, `claims`는 `None`이나 기본 `dict`여야 합니다. `subject`가 문자열이고 공백 이외의 문자를 하나 이상 포함해야 도구 호출과 Task 요청을 허용합니다. 같은 OAuth 클라이언트를 쓰는 사람들이 Task와 상태를 공유하는 일을 막기 위해서입니다. 도구 목록과 Skills는 모든 사용자에게 같으므로 이 검사를 거치지 않습니다.

`subject`가 없거나 빈 문자열 또는 공백만 있는 토큰으로 만든 Task는 업그레이드한 뒤 이어갈 수 없으므로, 업그레이드하기 전에 끝내세요.

아래 예제의 `settings`는 `resource_server_url`을 지정한 서버의 `AuthSettings`입니다. 이 URL은 `str()`로 문자열로 바꿔 사용하세요. `check_token`은 서명·발급자·만료 시각을 검증한 뒤 정수형 `exp`를 포함한 클레임 `dict`를 반환하고 검증에 실패하면 `None`을 반환하도록 구현하세요. 예제는 SDK의 리소스 검사를 꺼도 목록형 발급 대상의 모든 항목이 문자열인지, 그중에 서버 주소가 있는지 확인합니다.

```python
from mcp.server.auth.provider import AccessToken

RESOURCE_URL = str(settings.resource_server_url)


class MyTokenVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        claims = await check_token(token)
        if not isinstance(claims, dict):
            return None
        if not all(isinstance(claims.get(k), str) and claims[k].strip() for k in ("client_id", "iss", "sub")):
            return None
        scope = claims.get("scope", "")
        if not isinstance(scope, str) or type(claims.get("exp")) is not int:
            return None
        aud = claims.get("aud")
        audiences = aud if isinstance(aud, list) else [aud]
        if not all(isinstance(a, str) for a in audiences) or RESOURCE_URL not in audiences:
            return None
        return AccessToken(
            token=token,
            client_id=claims["client_id"],
            scopes=scope.split(),
            expires_at=claims["exp"],
            resource=RESOURCE_URL,
            subject=claims["sub"],
            claims=claims,
        )
```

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
        graph_runner["graph.py<br/>LangGraph 실행과 재개"]
        files["files.py<br/>2단계 업로드"]
        state["state.py<br/>암호화한 상태"]
        store["store.py<br/>SQLite: Task, 사용 기록"]
        storage["storage.py<br/>파일 저장과 전송"]
    end

    client -->|"POST /mcp"| sdk --> server
    client -->|"PUT/GET /files/..."| storage
    server --> skills & elicit & tasks & graph_runner & files
    tasks --> graph_runner & store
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

공용 타입은 [`contracts.py`](src/mcp_extensions_kit/contracts.py)에 있습니다. 자세한 내용은 다음 문서에서 볼 수 있습니다.

- [아키텍처](docs/architecture.md): 구조, 데이터 저장 위치, 신뢰 경계
- [기능별 흐름](docs/flows.md): 기능별 요청 순서와 장애 복구 다이어그램
- [구현 근거](docs/implementation-basis.md): 근거가 되는 스펙과 SDK 코드
- [설계와 완료 조건](docs/design.md): 모듈 인터페이스와 제외한 기능

## 테스트

CI에서 Linux와 macOS의 Python 3.11, 3.12, 3.13으로 전체 테스트와 `ruff`를 실행합니다. 이슈 [#103](https://github.com/lsmman/mcp-extensions-kit/issues/103)에는 `3f2b422` 커밋에서 테스트 1,591개를 수집한 기록이 있습니다. 요청 거부, 동시 요청, 서버 재시작, `SIGKILL`로 종료된 프로세스도 테스트합니다. 데모는 실제 uvicorn 서버에서도 실행해 봤습니다.

v0.1을 내기 전에는 코드를 작성하지 않은 에이전트가 보안과 스펙 준수를 검토했습니다. 심각하거나 높은 등급의 문제는 없었습니다. 중간 등급 문제 2건과 스펙 위반을 포함한 낮은 등급 문제 3건을 고쳤고, 나머지는 알려진 한계로 문서에 남겼습니다. 자세한 내용은 [개발 기록](HISTORY.md)에 있습니다.

```bash
uv run pytest
uv run ruff check .
```

### 실제 클라이언트로 시험한 결과

CI 작업 두 개가 실제 클라이언트로 데모 서버, `examples/`의 서버 세 개, 일반 도구 두 개와 생성한 스킬 53개가 있는 작은 서버([`tests/interop`](tests/interop))를 확인합니다. 두 작업 모두 Ubuntu에서만 실행하며 필수 검사인 `CI`에는 포함하지 않습니다.

| 클라이언트 | Skills | Tasks | Elicitation | File Uploads |
|---|---|---|---|---|
| [MCP Inspector CLI](#mcp-inspector로-시험한-결과) 2.17.0 | 지원: `skills/list --verify`가 통과하고 모든 파일의 크기와 SHA-256을 확인함 | 지원: Task 도구가 Task를 반환하고 CLI가 `tasks/get`으로 확인함 | 미지원: CLI가 지원을 선언하지 않아 `-32021`로 실패 | 미지원: CLI가 파일을 붙일 수 없음 |
| [openai/mcpfs](#mcpfs로-시험한-결과) `48b359f` | 지원: [openai/mcpfs#2](https://github.com/openai/mcpfs/pull/2) 수정을 적용한 경우 | 선언하지 않음: Task 도구가 요청 안에서 실행됨 | 미지원: `-32021`로 실패 | 미지원: mcpfs가 파일을 붙일 수 없음 |
| MCP Inspector Web·TUI | 시험하지 않음 | 시험하지 않음 | 시험하지 않음 | 시험하지 않음 |
| Claude Code, Claude | 시험하지 않음 | 시험하지 않음 | 시험하지 않음 | 시험하지 않음 |

Inspector의 Web·TUI 클라이언트와 Claude는 사람이 화면에서 조작해야 하므로 아직 CI로 확인하지 않습니다.

### mcpfs로 시험한 결과

[openai/mcpfs](https://github.com/openai/mcpfs)는 MCP 서버를 읽기 전용 Linux 파일 시스템으로 마운트합니다. CI의 `mcpfs interop` 작업은 mcpfs를 `48b359f` 커밋으로 빌드하고 데모 서버, `examples/`의 서버 세 개, 일반 도구 두 개와 생성한 스킬 53개가 있는 작은 서버([`tests/interop`](tests/interop))를 마운트합니다. 이 작업은 Ubuntu에서만 실행하며 필수 검사인 `CI`에는 포함하지 않습니다.

동작하는 것:

- Streamable HTTP를 통한 `server/discover`, 그리고 `skills/`, `resources/`, `tools/`, `search` 목록
- Skills: 모든 스킬 파일이 열리고, mcpfs의 SHA-256·크기 검사를 통과하며, 원본 파일과 바이트가 같습니다. 바이너리 파일, 하위 폴더에 있는 스킬, `skills/list`와 `resources/list`가 여러 페이지로 나눠 반환하는 목록도 포함합니다.
- 도구: `--help`가 각 스키마를 보여 주고, `search`가 도구와 스킬을 찾습니다. 일반 도구는 이름 있는 옵션, JSON 인자, 표준 입력의 JSON 모두에서 예상한 텍스트나 JSON을 반환합니다. `isError`인 결과는 종료 코드 1로 끝납니다.
- Task 도구: mcpfs가 Tasks 확장을 선언하지 않으므로 요청 안에서 실행되고, 그래프가 질문 없이 끝나면 결과를 반환합니다.

mcpfs가 설계상 하지 못하는 것: 질문에 답하기(Elicitation)와 파일 업로드. 사용자에게 묻는 도구는 mcpfs가 Elicitation 지원을 선언하지 않으므로 오류 `-32021`로 실패합니다. 파일이 필요한 도구는 mcpfs가 파일을 붙일 수 없으므로 `Invalid arguments`로 실패합니다.

`48b359f`의 mcpfs는 서버가 Skills 확장을 `{}`로 선언하면 panic으로 멈춥니다. 확장 스펙은 이를 허용하므로(`directoryRead`는 선택 항목) `skills_dir`를 쓰는 모든 서버에서 이 문제가 생깁니다. 그래서 CI 작업은 먼저 공개된 그대로의 mcpfs로 스킬 없는 서버를 확인하고, [openai/mcpfs#2](https://github.com/openai/mcpfs/pull/2)에서 제안한 한 줄 수정을 적용한 뒤 모든 서버를 확인합니다.

### MCP Inspector로 시험한 결과

CI의 `Inspector interop` 작업은 [`tests/interop/inspector`](tests/interop/inspector)의 lockfile로 [MCP Inspector](https://modelcontextprotocol.io/docs/2026-07-28/tools/inspector) 2.17.0을 설치하고, 각 서버에 `inspector --cli --protocol-era modern`을 실행합니다([`tests/interop/inspector_check.py`](tests/interop/inspector_check.py)). 각 서버 앞에 둔 작은 프록시가 요청을 기록하므로, CLI가 실제로 주고받은 내용을 확인할 수 있습니다.

동작하는 것:

- 프로토콜 `2026-07-28`의 `server/discover`. CLI는 Tasks, Skills, Events 확장을 선언합니다.
- Skills: `skills/list --verify`가 스펙 위반을 찾지 않으며, 모든 스킬 파일의 크기와 SHA-256을 확인합니다. 바이너리 파일, 하위 폴더에 있는 스킬, 여러 페이지로 나뉘는 목록도 포함합니다.
- 도구: `tools/list`가 모든 도구를 보여 주고, 일반 도구는 예상한 텍스트나 `structuredContent`를 반환합니다. `isError`인 결과는 종료 코드 5로 끝납니다.
- Task 도구: 서버가 Task를 반환하고, CLI가 결과를 받을 때까지 `tasks/get`으로 확인합니다.

CLI가 하지 않는 것: 질문에 답하기(Elicitation)와 파일 업로드. 사용자에게 묻는 일반 도구는 바로 오류 `-32021`로 실패합니다. 사용자에게 묻는 Task 도구는 Task로 접수된 뒤 같은 오류로 실패합니다. 파일이 필요한 도구는 CLI가 파일을 붙일 수 없으므로 `Invalid arguments`로 실패합니다.

## 한계

- **서버 한 대에서만 쓸 수 있습니다.** 데이터는 SQLite와 로컬 파일에 저장하며, LangGraph의 SQLite 체크포인터는 아직 바꿀 수 없습니다.
- **Claude로 시험하지 않았습니다.** 지금까지 시험한 실제 클라이언트는 [mcpfs](#mcpfs로-시험한-결과)와 [MCP Inspector CLI](#mcp-inspector로-시험한-결과)뿐입니다. 둘 다 Elicitation과 File Uploads를 지원하지 않으므로, 이 두 기능은 이 프로젝트의 클라이언트로만 시험했습니다. Claude에서 파일을 주고받으려면 서버를 Claude Directory에 등록하고 파일 호스트도 승인받아야 합니다.
- **File Uploads는 바뀔 수 있습니다.** 이 MCP 확장은 아직 실험 단계의 초안입니다.
- **사용량과 재시도 횟수에 제한이 없습니다.** 사용자는 Task와 업로드를 계속 만들 수 있습니다. 서버를 계속 종료시키는 작업도 만료될 때까지 다시 실행될 수 있습니다.
- **아직 지원하지 않는 기능:** inline 파일, 파일 배열, Task 상태 알림, `dynamic` 스킬
- **의존성은 주의해서 업데이트하세요.** `mcp`는 2.3.0으로 고정했고, LangGraph는 1.2.24 이상 2 미만을 사용할 수 있습니다. LangGraph의 내부 동작에 의존하는 코드가 있으므로 업데이트할 때마다 관련 테스트를 다시 실행하세요.

## 참여하기

처음이라면 [`good first issue`](https://github.com/lsmman/mcp-extensions-kit/labels/good%20first%20issue)부터 살펴보세요. [`status:ready`](https://github.com/lsmman/mcp-extensions-kit/labels/status%3Aready) 이슈에 담당자나 연결된 PR이 없으면, 간단한 계획을 댓글로 남기고 시작하세요. 답을 기다리지 않아도 됩니다. 이슈와 PR은 한국어나 영어로 쓸 수 있습니다.

- [기여 안내](CONTRIBUTING.md)
- [버그나 쓰기 불편한 점 알리기](https://github.com/lsmman/mcp-extensions-kit/issues/new/choose)
- [질문하거나 아이디어 나누기](https://github.com/lsmman/mcp-extensions-kit/discussions)
- [취약점을 비공개로 신고하기](https://github.com/lsmman/mcp-extensions-kit/security/advisories/new)

다른 문서: [보안 정책](SECURITY.md), [운영 방식](GOVERNANCE.md), [유지관리자 안내](docs/maintainer-guide.md), [설계 원칙](docs/principles.md), [유지 계획](docs/sustainability.md), [코드와 안전 규칙](AGENTS.md), [비슷한 프로젝트](docs/reference-implementations.md), [처음 조사한 내용](docs/mcp-extensions-implementation-note.md). 처음 조사한 내용에는 나중에 발견한 오류가 있으니 아키텍처와 설계 문서를 먼저 읽어 주세요.

## 라이선스

[Apache License 2.0](LICENSE)을 사용합니다. 따로 밝히지 않으면 기여한 내용에도 [같은 라이선스](CONTRIBUTING.md#기여의-라이선스)가 적용됩니다. Anthropic의 이미지 두 장은 Anthropic 사이트에서 불러옵니다. 이미지의 권리는 Anthropic에 있으며 이 라이선스가 적용되지 않습니다.

## 프로젝트 소개

> [!NOTE]
> 이 프로젝트는 Anthropic의 글 [MCP servers can now ship skills, run tasks, and more with Claude](https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more)에 나온 아이디어를 구현했습니다. Anthropic의 공식 제품이 아닌 독립 프로젝트입니다.
