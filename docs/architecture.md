# 아키텍처

> v0.1 구현 기준입니다. 그림의 모듈은 모두 구현됐고, 진행 기록은 [HISTORY.md](../HISTORY.md)에서 확인할 수 있습니다.
>
> 세부 규칙은 [설계 문서](design.md), 기능별 처리 순서는 [기능별 흐름](flows.md), 기술적 근거는 [구현 근거](implementation-basis.md)를 참고하세요.

## 1. 전체 구조

MCP 요청은 모두 `/mcp`로 들어옵니다. **파일 내용만 별도 주소로 주고받습니다.** 모델이 처리하는 내용에 파일을 넣지 않기 위해서입니다.

```mermaid
flowchart TB
    subgraph client["MCP 클라이언트 (Claude 등)"]
        C1["도구 호출, 답변, Task 조회"]
        C2["파일 업로드와 다운로드"]
    end

    subgraph kit["MCP Extensions Kit 서버"]
        SDK["공식 SDK의 저수준 Server<br/>HTTP, 버전 확인, 인증"]
        APP["server.py<br/>ExtensionServer"]

        subgraph features["기능 모듈"]
            SK["skills.py<br/>Skills"]
            EL["elicitation.py<br/>질문과 답변"]
            TA["tasks.py<br/>Task 실행과 복구"]
            FI["files.py<br/>2단계 업로드"]
            GR["graph.py<br/>LangGraph 실행"]
        end

        subgraph shared["공용 모듈"]
            ST["state.py<br/>암호화한 상태"]
            DB["store.py<br/>Task와 사용 기록"]
            FS["storage.py<br/>파일 저장과 전송"]
        end
    end

    subgraph disk["저장 위치"]
        D1[("SQLite<br/>Task와 사용 기록")]
        D2[("SQLite<br/>LangGraph 체크포인트")]
        D3[("로컬 파일")]
        D4["스킬 폴더"]
    end

    C1 -->|"POST /mcp"| SDK
    SDK --> APP
    C2 -->|"PUT, GET /files/..."| FS
    APP --> SK & EL & TA & FI & GR
    APP --> ST
    TA --> GR
    TA --> DB
    FI --> ST & DB & FS
    FS --> ST
    DB --> D1
    GR --> D2
    FS --> D3
    SK -->|"시작할 때 한 번 읽음"| D4
```

실선 화살표는 실행 중에 요청이나 데이터가 이동하는 방향입니다. `server.py`도 중복 실행을 막을 때 `store.py`를 사용하지만, 그림을 단순하게 하려고 뺐습니다.

## 2. 코드 의존 관계

`A --> B`는 A가 B를 import한다는 뜻입니다. 점선은 코드를 직접 import하지 않고, 실행할 때 객체를 전달받는다는 뜻입니다.

```mermaid
flowchart TB
    server["server.py"]
    tasks["tasks.py"]
    graph_mod["graph.py"]
    files["files.py"]
    storage["storage.py"]
    elicitation["elicitation.py"]
    state["state.py"]
    store["store.py"]
    skills["skills.py"]
    contracts["contracts.py<br/>공용 타입과 프로토콜"]

    server --> tasks & graph_mod & files & skills & store
    server --> storage & elicitation & state
    tasks --> elicitation
    graph_mod --> elicitation
    files --> state
    storage --> state
    tasks --> graph_mod
    tasks -.->|"Store"| store
    files -.->|"Store"| store
    files -.->|"FileStorage"| storage

    elicitation & state & store & skills --> contracts
```

모든 모듈이 `contracts.py`를 사용하지만, 그림에서는 아래쪽 네 모듈의 연결만 표시했습니다.

`tasks.py`는 `graph.py`를 직접 import합니다. 실행기가 `GraphRunner`이면 공개 메서드 `advance` 대신 비공개 메서드 `_advance(..., managed=True)`를 호출하고, `TaskManager`를 만들 때 그래프 버전을 `_check_graph_version`으로 확인합니다. 다른 `Runner`는 `advance`만 호출합니다. 이 의존을 줄이는 일은 [#69](https://github.com/lsmman/mcp-extensions-kit/issues/69)와 [#54](https://github.com/lsmman/mcp-extensions-kit/issues/54)와 관련 있습니다.

**저장소와 실행 방식을 나눈 이유:** `tasks.py`는 SQLite나 LangGraph를 직접 사용하지 않고, 주로 `Store`와 `Runner`에서 정한 동작을 사용합니다. 예외는 위에 적은 `GraphRunner` 호출입니다. `files.py`도 `Store`와 `FileStorage`만 사용합니다. 따라서 저장소를 바꿔도 Task와 파일의 처리 순서는 그대로 둘 수 있습니다.

| 프로토콜 | v0.1 구현 | 맡은 일 |
|---|---|---|
| `Store` | `SQLiteStore` | Task 상태를 안전하게 변경하고, 한 번만 사용해야 하는 값을 기록 |
| `Runner` | `GraphRunner` | 작업을 시작하고, 멈춘 곳부터 다시 실행 |
| `FileStorage` | `LocalFileStorage` | 파일을 덮어쓰지 않고 저장하며, 전송 주소를 생성 |

v0.1의 `ExtensionServer`에서는 `FileStorage`만 다른 구현으로 바꿀 수 있습니다. `Store`와 체크포인터를 바꾸려면 `server.py`도 수정해야 합니다.

## 3. 데이터 저장 위치

| 데이터 | 저장 위치 | 서버를 다시 시작하면 |
|---|---|---|
| Task 상태, 질문, 답변, 결과 | Task용 SQLite | 유지 |
| 이미 사용한 흐름 ID와 업로드 ID | Task용 SQLite | 만료될 때까지 유지 |
| LangGraph 진행 상태 | 체크포인트용 SQLite | 유지 |
| 업로드한 파일과 다운로드할 파일 | 로컬 파일 | 유지 |
| Skills | 서버 메모리 | 폴더에서 다시 읽음 |
| 일반 도구의 이전 답변 | 암호화해 **클라이언트가 보관** | 암호화 키와 사용 기록이 남아 있고, 만료되지 않았으면 이어짐 |
| 암호화 키 | 서버 밖에서 관리하고 시작할 때 전달 | 같은 키를 다시 전달해야 함 |

**암호화 키를 잃어버리면 기존 `requestState`와 파일 주소를 사용할 수 없습니다.** 키를 교체할 때는 새 키를 맨 앞에 넣고, 이전 키로 만든 값이 모두 만료될 때까지 이전 키도 남겨 두세요.

## 4. 신뢰 경계

클라이언트에서 온 값은 서버가 만든 값이라도 바뀌었을 수 있다고 봅니다.

```mermaid
flowchart LR
    subgraph untrusted["믿지 않는 값"]
        U1["인자와 답변"]
        U2["requestState"]
        U3["파일과 파일 정보"]
        U4["taskId와 헤더"]
    end

    subgraph gates["서버에서 확인"]
        G1["스키마와<br/>질문 내용 확인"]
        G2["변조, 만료, 사용자,<br/>도구, 인자 확인"]
        G3["실제 크기와<br/>SHA-256 확인"]
        G4["작업 소유자와<br/>Mcp-Name 확인"]
    end

    ONCE{"처음 사용하는<br/>값인가?"}
    EFFECT["도구 실행 또는<br/>그래프 재개"]
    TASK["Task 조회, 답변, 취소"]
    REJECT["거부"]

    U1 --> G1
    U2 --> G2
    U3 --> G3
    U4 --> G4
    G1 & G2 & G3 -->|"필요한 확인을 모두 통과"| ONCE
    G4 -->|"통과"| TASK
    ONCE -->|"예"| EFFECT
    ONCE -->|"아니요"| REJECT
    G1 & G2 & G3 & G4 -->|"실패"| REJECT
```

이 그림은 상태를 다시 보내는 요청과 `tasks/*` 요청에서 확인하는 항목을 요약한 것입니다. 요청마다 해당하는 항목만 확인합니다. **일반 도구의 중복 사용 확인은 개발자가 `call.once()`를 호출해야 실행됩니다.** 파일 업로드와 요청 안에서 실행하는 그래프에서는 라이브러리가 자동으로 확인합니다.

### 라이브러리만으로 막을 수 없는 문제

- **완전히 새로운 호출로 같은 작업을 다시 요청하는 경우:** 주문 번호처럼 업무에서 쓰는 고유한 값으로 중복을 막아야 합니다.
- **LangGraph 노드가 다시 실행되는 경우:** 체크포인트를 저장하기 전에 서버가 종료되면 노드가 다시 실행될 수 있습니다. 노드의 외부 작업은 여러 번 실행해도 안전해야 합니다.
- **파일에 악성 내용이 들어 있는 경우:** 크기와 해시가 맞아도 안전한 파일이라는 뜻은 아닙니다. 도구에서 내용을 검사해야 합니다.
- **인증 없이 실행하는 경우:** 모든 사용자를 `anonymous`로 처리하므로 사용자를 구분할 수 없습니다. 로컬 개발에만 사용하세요.

## 5. 배포 범위

```mermaid
flowchart LR
    subgraph now["v0.1: 서버 한 대"]
        A1["ExtensionServer"] --> A2[("SQLite 2개")]
        A1 --> A3[("로컬 파일")]
    end

    subgraph later["이후 확장 예시: 서버 여러 대"]
        B0["로드 밸런서"] --> B1["서버 1"] & B2["서버 2"]
        B1 & B2 --> B3[("공유 Task 저장소")]
        B1 & B2 --> B4[("공유 체크포인트")]
        B1 & B2 --> B5[("공유 파일 저장소")]
        B1 & B2 --> B6["같은 암호화 키"]
    end

    now -.->|"v0.1에서는 지원하지 않음"| later
```

여러 서버에서 사용하려면 **Task 저장소, 체크포인트, 파일 저장소를 모두 공유해야 합니다.** 하나라도 공유하지 않으면 다른 서버에서 작업을 이어갈 수 없습니다. 모든 서버에서 같은 암호화 키도 사용해야 합니다.
