# 기능별 흐름

> v0.1 구현 기준입니다. 여기 적은 흐름은 모두 구현됐고, 진행 기록은 [HISTORY.md](../HISTORY.md)에서 확인할 수 있습니다.
>
> 구조는 [아키텍처](architecture.md), 이렇게 구현하는 이유는 [구현 근거](implementation-basis.md)를 참고하세요.

## 1. 도구 호출의 공통 흐름

새 MCP에는 연결 상태를 기억하는 세션이 없습니다. 그래서 클라이언트가 지원하는 기능을 **요청할 때마다** 확인합니다.

```mermaid
flowchart TD
    A["tools/call 요청"] --> B["SDK: 버전, 헤더,<br/>인증 확인"]
    B --> C["CallInfo 생성<br/>사용자, 인자, 지원 기능"]
    C --> D{"등록된 도구인가?"}
    D -->|"아니요"| E1["-32602"]
    D -->|"예"| F{"인자가 스키마와<br/>맞는가?"}
    F -->|"아니요"| E2["isError: true"]
    F -->|"예"| G{"도구 종류"}

    G -->|"일반 도구"| H["도구 함수 실행"]
    H --> H2{"답이 없는<br/>질문이 있는가?"}
    H2 -->|"예"| R1["input_required"]
    H2 -->|"아니요"| R0["complete"]

    G -->|"파일 도구"| I{"업로드가 필요한<br/>첫 호출인가?"}
    I -->|"예"| R2["upload_required"]
    I -->|"아니요"| I2["파일과 상태 확인"]
    I2 -->|"통과"| I3["도구 함수 실행"]
    I3 --> R0

    G -->|"그래프 도구"| J{"Task를 사용할 수<br/>있는가?"}
    J -->|"예"| R3["task"]
    J -->|"아니요"| K["요청 안에서<br/>그래프 실행"]
    K --> K2{"질문에서<br/>멈췄는가?"}
    K2 -->|"예"| R1
    K2 -->|"아니요"| R0
```

Task를 사용하려면 도구에 `task=True`가 설정돼 있고, **이번 요청에서** 클라이언트가 Tasks를 선언해야 합니다. 질문이나 업로드가 필요한데 클라이언트가 지원하지 않으면 `-32021`을 보냅니다.

| `resultType` | 의미 | 클라이언트가 다음에 할 일 |
|---|---|---|
| `complete` | 호출이 끝남 | 결과 사용 |
| `input_required` | 사용자의 답이 필요함 | 같은 호출에 답과 `requestState`를 넣어 다시 요청 |
| `upload_required` | 파일이 필요함 | 파일을 올린 뒤 `requestState`를 넣어 다시 요청 |
| `task` | 백그라운드에서 실행함 | `taskId`로 상태 조회 |

`complete`여도 `isError: true`이면 도구가 실패한 것입니다.

## 2. Skills

목록을 조회할 때는 스킬 정보와 파일별 해시만 보냅니다. **파일 내용은 클라이언트가 필요할 때 하나씩 읽습니다.**

```mermaid
sequenceDiagram
    autonumber
    participant D as 스킬 폴더
    participant S as skills.py
    participant C as 클라이언트

    Note over D,S: 서버를 시작할 때
    D->>S: 모든 파일을 한 번씩 읽음
    S->>S: 형식과 크기를 확인하고 SHA-256 계산
    Note over S: 같은 바이트로 파일 목록과 내용을 만듦

    Note over S,C: 사용할 때
    C->>S: skills/list
    S-->>C: frontmatter, 파일 URI, 크기, SHA-256
    C->>S: resources/read (SKILL.md)
    S-->>C: 파일 내용
    C->>C: 크기, SHA-256, frontmatter 확인

    opt 다른 파일이 필요할 때
        C->>S: resources/read (참고 파일)
        S-->>C: text 또는 blob
        C->>C: 크기와 SHA-256 확인
    end
```

목록에 없는 스킬도 URI를 알면 `skills/get`으로 조회할 수 있습니다. 파일을 바꾸면 서버를 다시 시작해야 합니다. SHA-256은 파일이 목록과 같은지만 확인하며, **파일을 만든 사람이나 내용이 안전한지는 확인하지 못합니다.**

## 3. Elicitation

### 일반 도구: 처음부터 다시 실행

```mermaid
sequenceDiagram
    autonumber
    participant U as 사용자
    participant C as 클라이언트
    participant S as ExtensionServer
    participant F as 도구 함수
    participant DB as Store

    C->>S: tools/call
    S->>F: 실행
    F->>S: call.ask("confirm", 질문)
    Note over S,F: 답이 없어 실행을 멈춤
    S->>S: 흐름 ID, 질문, 질문의 해시를 암호화
    S-->>C: input_required + requestState
    C->>U: 질문 표시
    U-->>C: accept, decline, cancel 중 하나
    C->>S: 같은 tools/call + 답변 + requestState
    S->>S: requestState와 답변 확인
    S->>F: 처음부터 다시 실행
    F->>S: call.ask("confirm", 같은 질문)
    S-->>F: 저장된 답

    alt 사용자가 승인함
        F->>S: await call.once()
        S->>DB: 흐름 ID를 처음 사용하는지 확인
        alt 처음 사용함
            DB-->>S: 성공
            S-->>F: 계속 실행
            F->>F: 결제, 삭제 등 실행
            F-->>S: 실행 결과
            S-->>C: complete
        else 이미 사용함
            DB-->>S: 실패
            S-->>C: -32602
        end
    else 거절하거나 취소함
        F-->>S: 실행하지 않았다는 결과
        S-->>C: complete
    end
```

도구를 작성할 때는 **① 모든 질문하기 → ② 승인 여부 확인 → ③ `await call.once()` → ④ 외부 작업** 순서를 지켜야 합니다.

### 이전 답을 다시 사용하는 조건

도구를 다시 실행했을 때 질문이 바뀌었을 수 있습니다. 바뀐 질문에 이전 승인을 사용하지 않도록 질문의 해시를 비교합니다.

```mermaid
flowchart TD
    A["call.ask(key, 질문)"] --> B{"requestState를<br/>통과했는가?"}
    B -->|"상태가 없음"| ASK["새로 질문"]
    B -->|"변조 또는 만료"| ERR["-32602<br/>도구를 실행하지 않음"]
    B -->|"통과"| C{"이 key의<br/>답이 있는가?"}
    C -->|"아니요"| ASK
    C -->|"예"| D{"질문의 해시가<br/>같은가?"}
    D -->|"아니요: 질문이 바뀜"| ASK
    D -->|"예"| USE["저장된 답 사용"]
```

`requestState`와 답변은 도구를 실행하기 전에 확인합니다. **첫 호출에 답이 함께 와도, `requestState`가 없으면 무시합니다.**

### 요청 안에서 실행하는 그래프: 멈춘 곳부터 실행

```mermaid
sequenceDiagram
    autonumber
    participant C as 클라이언트
    participant S as ExtensionServer
    participant DB as Store
    participant G as GraphRunner
    participant CP as 체크포인트

    C->>S: tools/call
    S->>G: advance(run_id, 인자, 답변 없음)
    G->>CP: 각 단계의 상태 저장
    G-->>S: NeedsInput (interrupt ID, 질문)
    S-->>C: input_required + requestState
    C->>S: 같은 호출 + 답변 + requestState
    S->>S: 상태와 답변 확인
    S->>DB: 이번 상태를 처음 사용하는지 확인
    alt 처음 사용함
        S->>G: advance(같은 run_id, 인자, 답변)
        G->>CP: 저장된 상태 읽기
        Note over G: 질문한 노드는 처음부터 다시 실행<br/>저장된 이전 단계는 건너뜀
        G-->>S: Completed 또는 NeedsInput
        S-->>C: complete 또는 input_required
    else 이미 사용함
        S-->>C: -32602
    end
```

**LangGraph는 재개할 때 질문한 노드의 첫 줄부터 다시 실행합니다.** 질문하기 전에 외부 작업을 하지 마세요. 외부 작업은 질문 뒤나 다음 노드에 두고, 여러 번 실행해도 안전하게 만들어야 합니다.

### 폼과 URL의 차이

| 방식 | 용도 | `accept`의 의미 |
|---|---|---|
| 폼 | 승인 여부, 이름, 선택 항목 | 폼을 제출함. 실제 승인 여부는 `content`에서도 확인 |
| URL | 비밀번호, API 키, 결제, 외부 서비스 인증 | **URL을 여는 데 동의함. 처리가 끝났다는 뜻은 아님** |

URL에서 인증이나 결제가 끝났는지는 서버에서 따로 확인해야 합니다. URL을 연 사용자와 질문을 받은 사용자가 같은지도 확인해야 합니다. 이 두 가지는 v0.1이 자동으로 처리하지 않습니다.

## 4. Tasks

### 작업 생성부터 완료까지

```mermaid
sequenceDiagram
    autonumber
    participant C as 클라이언트
    participant S as ExtensionServer
    participant T as TaskManager
    participant DB as Store
    participant G as GraphRunner

    C->>S: tools/call (Tasks 선언)
    S->>T: create()
    T->>DB: Task 저장
    DB-->>T: 저장 완료
    T-->>S: taskId, working
    S-->>C: resultType: task
    Note over T,DB: 저장이 끝난 뒤에만 taskId를 보냄

    T->>DB: 실행 권한(lease) 얻기
    T->>G: advance(taskId, 인자, 답변 없음)
    G-->>T: NeedsInput
    T->>DB: 질문 저장, input_required로 변경

    C->>S: tasks/get
    S->>T: get()
    T-->>C: input_required + inputRequests
    C->>S: tasks/update + 답변
    S->>T: update()
    T->>T: 답변 확인
    T->>DB: 답변 저장, working으로 변경
    T-->>C: 접수 완료

    T->>DB: 새로운 실행 권한 얻기
    T->>G: advance(taskId, 인자, 답변)
    G-->>T: Completed
    T->>DB: 결과 저장, completed로 변경
    C->>S: tasks/get
    S->>T: get()
    T-->>C: completed + result
```

클라이언트에 보내는 응답은 모두 `ExtensionServer`를 거칩니다. 그림에서는 간단히 표시하려고 일부를 생략했습니다.

### Task 상태

```mermaid
stateDiagram-v2
    [*] --> working: Task 저장
    working --> input_required: 질문 저장
    input_required --> input_required: 일부 답변 저장
    input_required --> working: 모든 답변 저장
    working --> completed: 결과 저장
    working --> failed: 실행 오류
    working --> cancelled: 취소
    input_required --> cancelled: 취소
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

- **끝난 Task의 상태는 바뀌지 않습니다.** `ttlMs`가 지나면 조회할 수 없고, 나중에 삭제됩니다.
- **도구가 `isError: true`를 반환해도 Task는 `completed`입니다.** `failed`는 실행하다 예외가 발생했거나, 필요한 질문 방식을 클라이언트가 지원하지 않을 때 사용합니다.
- **취소해도 이미 실행한 외부 작업은 되돌리지 못합니다.**

### 서버가 종료된 뒤 복구

```mermaid
flowchart TD
    A["서버가 작업 중 종료됨"] --> B["Task는 working 상태로 남음"]
    B --> C{"이전 서버의<br/>실행 권한이 끝났는가?"}
    C -->|"아니요"| W["기다림"]
    W --> C
    C -->|"예"| D["새 서버가 새로운<br/>실행 권한을 얻음"]
    D --> E["같은 run_id와 저장된 답변으로<br/>advance() 호출"]
    E --> F{"체크포인트 상태"}
    F -->|"없음"| G["처음부터 실행"]
    F -->|"실행하던 중"| H["저장되지 않은<br/>노드부터 실행"]
    F -->|"답변한 질문에서 멈춤"| I["저장된 답변으로 재개"]
    F -->|"다음 질문에서 멈춤"| K["새 질문 저장"]
    F -->|"이미 완료됨"| J["저장된 결과 사용"]
    G & H & I --> L{"실행 결과"}
    L -->|"질문 있음"| K
    L -->|"완료"| M["결과 저장"]
    J --> M
```

서버가 정상적으로 종료되면 실행 권한이 더 빨리 풀릴 수 있습니다. 갑자기 종료되면 실행 권한의 만료 시각까지 기다립니다. 이전 서버가 나중에 다시 동작해도 **만료된 실행 권한으로는 결과를 저장할 수 없습니다.** 하지만 실행 중이던 외부 작업까지 막을 수는 없으므로, 외부 작업은 여러 번 실행해도 안전해야 합니다.

`tools/call` 응답을 받지 못해 클라이언트가 `taskId`를 모르면 기존 Task를 찾을 수 없습니다. 같은 호출을 다시 보내면 **새 Task가 만들어질 수 있습니다.**

## 5. Files

### 업로드: 도구를 두 번 호출하지만 실행은 한 번

```mermaid
sequenceDiagram
    autonumber
    participant C as 클라이언트
    participant S as ExtensionServer
    participant F as FileManager
    participant FS as 파일 저장소
    participant DB as Store
    participant H as 도구 함수

    C->>S: 1차 tools/call + 파일 정보
    S->>F: receive(requestState 없음)
    F->>F: 이름, 종류, 크기, 업로드 지원 확인
    F->>FS: 한 번만 쓸 수 있는 업로드 주소 요청
    FS-->>F: 서명된 주소
    F->>F: 파일 키와 업로드 ID를 암호화
    F-->>S: upload_required
    S-->>C: 업로드 주소 + requestState
    Note over H: 아직 실행하지 않음

    C->>FS: PUT 파일
    FS->>FS: 크기와 Content-Type 확인, 안전하게 저장
    FS-->>C: 201 또는 다른 2xx

    C->>S: 2차 tools/call + 같은 인자 + requestState
    S->>F: receive(requestState)
    F->>F: 상태, 사용자, 도구, 인자 확인
    F->>FS: 저장된 파일을 읽고 해시 계산
    FS-->>F: 실제 크기와 SHA-256

    alt 파일이 없거나 정보가 다름
        F->>DB: 이미 사용한 업로드 ID인지 확인
        alt 사용하지 않음
            F-->>S: FileInputError
            S-->>C: isError: true (도구를 실행하지 않음)
        else 이미 사용함
            F-->>S: 거부
            S-->>C: -32602 (이전 실행 결과를 알 수 없음)
        end
    else 파일이 맞음
        F->>DB: 업로드 ID를 처음 사용하는지 확인
        alt 처음 사용함
            F->>FS: 파일을 읽고 다시 확인
            F-->>S: ReceivedFile
            S->>H: 도구 실행
            H-->>S: 결과
            S-->>C: complete
        else 이미 사용함
            F-->>S: 거부
            S-->>C: -32602
        end
    end
```

**2차 호출을 받았다고 파일이 도착한 것은 아닙니다.** 저장된 파일을 직접 확인한 뒤에만 업로드 ID를 사용하고 도구를 실행합니다. 도구가 실행된 뒤에는 임시 파일이 삭제됩니다. 그래서 파일이 없을 때는 **아직 올리지 않은 것인지, 이미 사용한 것인지** 구분합니다. 0바이트 파일에는 업로드 주소를 만들지 않으며, 올릴 파일이 없으면 첫 호출에서 바로 도구를 실행합니다.

### 다운로드

```mermaid
sequenceDiagram
    autonumber
    participant C as 클라이언트
    participant S as ExtensionServer
    participant F as FileManager
    participant FS as 파일 저장소

    C->>S: tools/call
    S->>S: 도구를 실행해 파일 생성
    S->>F: downloads(파일)
    alt 클라이언트가 download를 선언함
        F->>FS: 파일 저장
        F->>FS: 서명된 다운로드 주소 요청
        F-->>S: 이름, 크기, SHA-256, 주소
        S-->>C: 결과 설명 + _meta의 다운로드 정보
        C->>FS: GET (전체 또는 일부)
        FS-->>C: 200 또는 206 + ETag
        C->>C: 크기와 SHA-256 확인
    else 선언하지 않음
        F-->>S: 빈 목록
        S-->>C: 다운로드 주소 없이 결과만 전송
    end
```

파일 주소에는 접근 권한이 들어 있습니다. **로그나 다른 결과에 주소를 남기지 마세요.** 접근 로그에도 주소가 기록될 수 있으므로 Uvicorn은 `access_log=False`로 실행해야 합니다.

> Claude에서 파일 전송을 사용하려면 디렉터리 등록과 파일 호스트 승인이 필요합니다. 데모와 테스트에서는 별도의 HTTP 클라이언트를 사용합니다.
