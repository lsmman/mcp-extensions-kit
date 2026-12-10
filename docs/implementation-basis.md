# 구현 근거

> 기준: MCP `2026-07-28`, `mcp==2.3.0`, LangGraph `1.2.24` · 2026-12-01
>
> **각 기능을 어떤 코드로 구현하고, 왜 그 방식으로 지원할 수 있는지** 정리했습니다. 전체 그림은 [아키텍처](architecture.md), 처리 순서는 [기능별 흐름](flows.md)을 참고하세요.

## 근거를 구분하는 방법

| 표시 | 의미 |
|---|---|
| **스펙** | MCP 스펙이나 확장 문서에 있는 규칙. Files는 아직 실험 초안 |
| **SDK** | 배포된 `mcp` 2.3.0 코드에서 확인한 동작 |
| **Claude 문서** | Claude에서 사용할 때 적용되는 안내와 제한 |
| **사전 시험** | 구현 전에 임시 코드로 확인한 결과. 완성된 라이브러리를 시험한 것은 아님 |
| **설계** | 이 프로젝트에서 정한 방식. 스펙에서 요구하는 것은 아님 |

이 문서의 SDK 코드 링크는 `v2.3.0` 태그를 가리킵니다. 링크한 파일 4개는 **PyPI에 배포된 파일과 내용이 같은 것을 확인했습니다.**

## 1. 네 기능을 한 서버에 넣을 수 있는 이유

```mermaid
flowchart LR
    subgraph need["필요한 기능"]
        N1["확장 지원을 알림"]
        N2["새 메서드를 처리"]
        N3["새 응답 형식을 전송"]
        N4["파일 전송 주소를 제공"]
        N5["사용자를 구분"]
    end

    subgraph sdk["mcp 2.3.0"]
        S1["server.extensions"]
        S2["add_request_handler()"]
        S3["_serialize()의<br/>확장 응답 처리"]
        S4["custom_starlette_routes"]
        S5["authenticated_principal()"]
    end

    subgraph result["사용할 곳"]
        R1["Tasks, Skills, Files"]
        R2["tasks/*, skills/*"]
        R3["task, upload_required"]
        R4["/files/u, /files/d"]
        R5["Task와 requestState"]
    end

    N1 --> S1 --> R1
    N2 --> S2 --> R2
    N3 --> S3 --> R3
    N4 --> S4 --> R4
    N5 --> S5 --> R5
```

| 필요한 기능 | SDK 근거 | 사전 시험 |
|---|---|---|
| 확장 지원을 알림 | [`self.extensions`](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/lowlevel/server.py#L455) | `server/discover`에 확장 3개가 모두 나옴 |
| 새 메서드를 추가 | [`add_request_handler`](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/lowlevel/server.py#L484) | `tasks/get`과 `skills/list`가 응답함 |
| `task`, `upload_required` 응답을 전송 | [`_serialize`의 `core_shape`](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/runner.py#L364-L379) | 필요한 필드가 HTTP 응답에 그대로 나옴 |
| `input_required`와 답변을 처리 | SDK의 코어 기능 | 답변이 `ElicitResult`로 전달됨 |
| 파일 전송 주소를 추가 | [`custom_starlette_routes`](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/lowlevel/server.py#L748) | 사전 시험은 하지 않음. 구현 후 `test_server.py`의 `test_upload_then_second_call_runs_exactly_once`에서 확인 |
| 사용자를 구분 | [`authenticated_principal`](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/request_state.py#L80) | 사전 시험은 하지 않음. 구현 후 `test_server.py`의 `test_real_authentication_with_two_users`에서 확인 |

핵심은 세 번째 항목입니다. SDK는 새 버전 연결에서 **SDK가 정한 기본 값이 아닌 `resultType`을 확장 응답으로 봅니다.** 이런 응답은 일반 도구 결과의 형식으로 검사하거나 필드를 제거하지 않으므로, `taskId`와 `uploads`가 그대로 남습니다.

**SDK가 클라이언트의 지원 여부까지 확인해 주는 것은 아닙니다.** 해당 SDK 코드에도 이 검사가 아직 남은 작업으로 적혀 있습니다. 따라서 이 프로젝트에서 요청마다 직접 확인합니다.

### SDK에서 부족한 부분

| 부족한 부분 | 근거 | 해결 방법 |
|---|---|---|
| Tasks, Skills, Files 서버 기능 | SDK: 전용 구현을 찾지 못함 | `tasks.py`, `skills.py`, `files.py`에서 구현 |
| `tasks/*`의 `Mcp-Name` 검사 | SDK: [검사 코드](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/shared/inbound.py#L463-L470)는 등록된 메서드만 확인. 사전 시험에서도 잘못된 값으로 조회됨 | `server.py`에서 확인하고 `-32020`으로 거부 |
| Files의 `requestState` | Claude 문서: `RequestStateBoundary`가 2차 호출을 거부함 | `state.py`에서 직접 암호화 |
| 한 번만 사용하도록 제한 | 스펙: 암호화만으로는 중복 사용을 막지 못함 | `Store.consume_once()`에 기록 |

## 2. 공용 기능

### 암호화한 상태: `state.py`

```mermaid
flowchart LR
    P["내용 + 만료 시각"] --> E["AES-256-GCM<br/>암호화"]
    A["추가 확인 값<br/>토큰 버전, 키 ID, 용도,<br/>사용자, 메서드, 도구, 인자 해시"] -.->|"함께 인증"| E
    K["첫 번째 키"] --> E
    E --> T["1.키ID.암호문"]
    T --> O["키 ID에 맞는<br/>키로 확인"]
    O -->|"모두 일치하고<br/>만료되지 않음"| OK["내용 사용"]
    O -->|"하나라도 다름"| NO["InvalidState"]
```

- **스펙:** [MRTR](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr)에서는 권한이나 처리 결과에 영향을 주는 상태를 변조할 수 없게 하도록 요구합니다. 사용자, 만료 시간, 원래 요청을 함께 확인하는 것은 권장 사항입니다.
- **설계:** 내용도 볼 수 없도록 암호화합니다. 추가 확인 값(AAD)은 암호화하지 않지만, 하나라도 달라지면 토큰을 열 수 없습니다.
- **검증:** 테스트 133개와 별도의 공격 시험을 통과했습니다. 토큰의 127자를 한 글자씩 바꾼 시험에서 모두 거부했습니다.

### 중복 사용 방지와 실행 권한: `store.py`

| 기능 | 구현 방법 | 막으려는 문제 |
|---|---|---|
| `consume_once` | 아직 사용하지 않은 값만 DB에 기록 | 같은 승인이나 업로드를 두 번 사용 |
| lease | 실행 권한의 소유자와 만료 시각을 확인하며 상태 변경 | 이전 서버가 늦게 끝나 새 결과를 덮어씀 |
| 질문 키 기록 | Task가 삭제될 때까지 사용한 키를 보관 | 이전 질문의 답을 새 질문에 사용 |
| `synchronous=FULL` | DB에서 저장을 마친 뒤 `taskId`를 전송 | 응답을 보낸 뒤 Task가 사라짐 |

모두 **설계**에서 정한 방법입니다. `taskId`를 보내기 전에 Task를 저장하고 질문 키를 다시 쓰지 않는 것은 **스펙**의 요구 사항입니다.

## 3. Skills: `skills.py`

| 동작 | 근거 | 구현 방법 |
|---|---|---|
| 스킬과 파일 목록 제공 | [스펙](https://github.com/modelcontextprotocol/ext-skills/blob/c040fe23ec084fbb540390f994a50c8c75e72f7b/specification/beta/skills.mdx) | `skills/list`, `skills/get` |
| 파일별 크기와 SHA-256 제공 | 스펙 | 서버를 시작할 때 원본 바이트로 계산 |
| 필요할 때 파일 전송 | 스펙 | SDK의 `resources/read`에 연결 |
| 파일 목록과 내용이 항상 일치 | 설계 | 같은 메모리 데이터에서 목록과 내용을 생성 |
| 원본 바이트 유지 | 설계 | 올바른 UTF-8이고 NUL이 없으면 `text`, 나머지는 `blob` |
| 폴더 밖의 파일 접근 차단 | 설계 | URI를 파일 경로로 바꾸지 않고, 미리 만든 목록에서만 찾음 |
| 파일 수와 크기 제한 | 스펙의 권장 한도를 설계에서 필수로 적용 | 스킬당 512개, 합계 16MiB를 넘으면 시작하지 않음 |

파일을 받은 클라이언트는 크기, SHA-256, frontmatter를 확인해야 합니다. 이 검사와 스킬 사용 승인은 **서버 라이브러리가 대신할 수 없습니다.**

## 4. Elicitation: `elicitation.py`, `server.py`, `graph.py`

Elicitation은 확장이 아니라 **MCP의 기본 기능**입니다. 서버가 실행을 멈추고 연결을 유지하는 대신, `input_required`를 보내고 요청을 끝냅니다. 클라이언트는 답을 담아 같은 요청을 다시 보냅니다.

```mermaid
flowchart TB
    Q["질문이 필요함"] --> T{"실행 방식"}
    T -->|"일반 도구"| A["call.ask()"]
    T -->|"요청 안의 그래프"| B["ask_user()"]
    T -->|"Task 그래프"| C["ask_user()"]

    A --> A1["답을 암호화한 상태에 저장"]
    A1 --> A2["tools/call 재요청"]
    A2 --> A3["도구를 처음부터 실행"]

    B --> B1["LangGraph가 체크포인트 저장"]
    B1 --> B2["tools/call 재요청"]
    B2 --> B3["질문한 노드부터 실행"]

    C --> C1["체크포인트와 질문 저장"]
    C1 --> C2["tasks/update로 답변"]
    C2 --> C3["질문한 노드부터 실행"]
```

| 동작 | 근거 | 구현 방법 |
|---|---|---|
| 질문한 뒤 같은 호출 다시 받기 | [스펙: MRTR](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr) | SDK의 `input_required`와 `inputResponses` 사용 |
| 폼 형식 제한, 비밀값 입력 금지 | [스펙: Elicitation](https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation) | `FormRequest`를 만들 때 확인. 비밀값은 이름으로 추정하므로 모두 찾지는 못함 |
| 지원하는 질문 방식 확인 | 스펙 | `require_modes()`에서 확인하고, 지원하지 않으면 `-32021` |
| 바뀐 질문에 이전 답 사용 금지 | 설계 | 질문의 해시를 답과 함께 저장하고 비교. 일반 도구는 `requestState`, 그래프는 LangGraph의 재개 값에 저장 |
| 먼저 보낸 승인 무시 | 설계 | `requestState`가 없으면 답변을 사용하지 않음 |
| 그래프를 멈춘 곳부터 실행 | LangGraph, 사전 시험 | `interrupt()`, `Command(resume=...)`, 체크포인트 사용 |
| 첫 번째 답을 다음 질문에 재사용하지 않음 | 리드가 재현 | LangGraph만 사용하면 노드 실패 후 첫 번째 답이 두 번째 질문에도 들어감. 저장된 답의 수를 비교해 막음 |
| 그래프 질문 구분 | 사전 시험 | interrupt ID 사용. 한 노드에서 질문 두 개의 ID가 다름 |

**사전 시험:** LangGraph의 SQLite 저장소를 닫고 다시 연 뒤 그래프를 이어서 실행했습니다. 저장된 앞 노드는 다시 실행되지 않았습니다. 이후 완성된 모듈로 프로세스를 강제 종료하는 시험도 통과했습니다. 저장된 노드는 건너뛰고, 실행 중이던 노드만 다시 실행했습니다.

## 5. Tasks: `tasks.py`, `graph.py`, `store.py`

```mermaid
flowchart LR
    subgraph protocol["MCP Tasks"]
        P1["taskId"]
        P2["inputRequests의 키"]
        P3["tasks/update의 답변"]
        P4["completed의 result"]
    end

    subgraph kit["이 프로젝트"]
        K1["run_id"]
        K2["NeedsInput"]
        K3["advance()의 answers"]
        K4["Completed"]
    end

    subgraph lg["LangGraph"]
        L1["thread_id"]
        L2["interrupt ID"]
        L3["Command(resume=...)"]
        L4["최종 상태"]
    end

    P1 --> K1 --> L1
    L2 --> K2 --> P2
    P3 --> K3 --> L3
    L4 --> K4 --> P4
```

`run_id`는 `taskId`와 같고, LangGraph의 `thread_id`는 그래프 이름과 `run_id`로 만듭니다. 이렇게 연결하면 서버를 다시 시작해도 같은 작업을 찾을 수 있습니다.

| 동작 | 근거 | 구현 방법 |
|---|---|---|
| 요청마다 Tasks 지원 확인 | [스펙](https://github.com/modelcontextprotocol/ext-tasks/blob/cc9aaac1047a9440b07486e38f37060bbebeef4c/specification/2026-07-28/tasks.md#capability-negotiation) | `CallInfo.extension(TASKS)`로 확인 |
| 저장한 뒤 `taskId` 전송 | [스펙](https://github.com/modelcontextprotocol/ext-tasks/blob/cc9aaac1047a9440b07486e38f37060bbebeef4c/specification/2026-07-28/tasks.md#task-creation) | `create_task()`가 끝난 뒤 응답 |
| 조회, 답변, 취소 | 스펙 | `tasks/get`, `tasks/update`, `tasks/cancel` 추가 |
| 추측하기 어려운 ID | 스펙. 길이는 설계에서 정함 | 256비트 난수 |
| 사용자별 접근 제한 | 스펙. 같은 오류를 보내는 방식은 설계에서 정함 | 다른 사용자의 Task와 없는 Task에 모두 `-32602` |
| 작업 중 질문 | 스펙 | 그래프가 멈추면 질문을 저장하고, 답이 모두 오면 재개 |
| 서버 종료 후 복구 | 설계 | Store의 실행 권한과 LangGraph 체크포인트 사용 |
| 다음 단계 전에 상태 저장 | 설계 | LangGraph를 `durability="sync"`로 실행 |

Task 저장소와 LangGraph 체크포인트는 서로 다른 DB라 **한 번에 함께 저장할 수 없습니다.** 그래서 어느 한쪽만 저장된 상태에서 서버가 종료돼도 다시 실행할 수 있도록 `advance()`의 규칙을 정했습니다.

| 서버가 종료된 시점 | 다시 시작했을 때의 동작 |
|---|---|
| Task는 저장했지만 그래프를 시작하지 않음 | 그래프를 처음부터 실행 |
| 그래프가 질문에서 멈췄지만 Task에는 질문이 없음 | 체크포인트에서 질문을 다시 읽어 Task에 저장 |
| Task에는 답변이 있지만 그래프에는 없음 | 저장된 답변으로 그래프를 재개 |
| 그래프가 답변을 사용한 뒤 다음 질문에서 멈춤 | 이전 답은 무시하고 새 질문을 저장 |
| 그래프는 끝났지만 Task에 결과가 없음 | 저장된 그래프 결과를 Task에 저장 |

## 6. Files: `files.py`, `storage.py`

Files는 **실험 초안**이라 규칙이 바뀔 수 있습니다. 기본 흐름은 [조사 당시의 초안](https://github.com/modelcontextprotocol/experimental-ext-file-uploads/blob/8a859b8f268926fe4beb84d78565e7cc6f9fa617/specification/draft/file-uploads.md)을, 더 엄격한 제한은 [Claude 문서](https://claude.com/docs/connectors/building/files)를 따릅니다.

| 동작 | 근거 | 구현 방법 |
|---|---|---|
| 파일 인자 표시 | 초안, Claude 문서 | 입력 스키마에 `x-mcp-file` 추가 |
| 첫 호출에서 업로드 요청 | 초안 | `upload_required`, 전송 주소, `requestState` 전송 |
| 파일이 도착한 뒤 도구 실행 | 초안 | 2차 호출에서 저장된 파일의 크기와 해시 확인 |
| 사용자, 도구, 인자 일치 확인 | 초안 | `CallInfo.binding`을 암호화한 상태와 비교 |
| 한 번만 실행 | 초안의 중복 실행 방지 규칙을 설계에서 모든 업로드에 적용 | 파일을 확인한 뒤 `consume_once()` 호출 |
| 실행한 요청을 다시 보내면 `-32602` | 초안 | 파일 확인에 실패하면 `is_consumed()`로 이미 사용했는지 확인 |
| 파일 덮어쓰기 방지 | 업로드 규칙과 설계 | 같은 파일이 있으면 저장하지 않고 409 응답 |
| 권한이 들어 있는 전송 주소 | 초안, Claude 문서 | 암호화한 토큰을 URL에 넣고 `credentials: "omit"` 사용 |
| 일부만 다운로드 | Claude 문서 | 단일 Range와 강한 `ETag` 지원 |
| 다운로드 정보 전달 | 초안 | 결과의 `_meta["io.modelcontextprotocol/files"].downloads` 사용 |

**FastMCP를 사용하지 않는 이유:** Claude 문서에 따르면 FastMCP 4.0.10은 도구가 반환한 `upload_required`를 일반 결과로 바꿔서 업로드가 시작되지 않습니다. 4.2.6에서도 Files 전용 코드는 찾지 못했지만, 같은 문제가 있는지는 시험하지 않았습니다.

이 구현의 동작을 테스트해도 **Claude와의 연동까지 확인한 것은 아닙니다.** Claude에서 사용하려면 디렉터리 등록, 파일 호스트 승인, 지원되는 계정이 필요합니다.

## 7. 검증 현황

각 모듈은 리드가 코드를 읽고 테스트를 다시 실행한 뒤에만 완료로 표시합니다.

| 대상 | 상태 | 확인한 내용 |
|---|---|---|
| 네 기능의 기본 HTTP 응답 | 사전 시험 완료 | 한 서버에서 필요한 응답이 모두 전송됨 |
| LangGraph 저장과 재개 | 사전 시험 완료 | 저장소를 다시 연 뒤에도 이어짐 |
| `state.py` | 검증 완료 | 테스트 133개, 별도 공격 시험, ruff 통과 |
| `elicitation.py` | 검증 완료 | 테스트 339개, 별도 시험, ruff 통과 |
| `store.py` | 검증 완료 | 테스트 78개, 일부 답변과 중복 사용을 별도로 시험, ruff 통과 |
| `skills.py` | 검증 완료 | 테스트 219개, 파일 해시 비교, 별도 시험, ruff 통과 |
| `files.py` | 검증 완료 | 테스트 192개, 실제 SQLite로 중복·동시 요청 시험, ruff 통과 |
| `storage.py` | 검증 완료 | 테스트 188개, `files.py`·SQLite와 함께 HTTP 업로드·다운로드 시험, ruff 통과 |
| `tasks.py` | 검증 완료 | 테스트 98개를 3회 실행, `SIGKILL` 후 복구, 관리자 2개로 작업 40개 처리, ruff 통과 |
| `graph.py` | 검증 완료 | 테스트 67개, LangGraph와 답변 재사용 비교, Tasks와 연결해 `SIGKILL` 후 복구 확인, ruff 통과 |
| `server.py` | 검증 완료 | 테스트 123개, 별도 클라이언트로 실제 uvicorn에서 네 기능 확인, 서버 로그에 요청 경로 없음, ruff 통과 |
| 네 기능의 통합 테스트, 데모, 독립 검토 | 완료 | 통합 테스트는 `tests/test_server.py`, 데모는 `examples/`. 독립 검토 결과는 [HISTORY.md](../HISTORY.md)에 기록 |

최종 완료 조건은 [설계 문서](design.md#완료-조건)에 있습니다.

## 8. 버전을 올릴 때 다시 확인할 것

- [ ] `mcp`를 올리면 `task`와 `upload_required`의 **HTTP 응답 원문**을 확인합니다.
- [ ] SDK에 Tasks, Skills, Files 기능이 추가됐는지 확인하고, 중복되는 코드를 줄입니다.
- [ ] SDK가 `tasks/*`의 `Mcp-Name`을 확인하는지 봅니다.
- [ ] LangGraph를 올리면 interrupt ID, 저장 시점, 재개 동작을 다시 시험합니다.
- [ ] Files 초안의 변경 사항과 Claude 문서의 제한을 비교합니다.
