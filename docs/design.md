# MCP Extensions Kit v0.1 설계

> 2026-12-01 · 기준: MCP `2026-07-28`, Python SDK `mcp==2.3.0`
>
> 코드와 이 문서가 다르면 먼저 어느 쪽이 맞는지 정하고, 문서부터 고칩니다.

## 목표

[2026년 11월 24일 발표 글](https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more)에 나온 네 기능을 **MCP 서버 하나에서** 쓸 수 있는 Python 라이브러리를 만듭니다. 오래 걸리는 작업과 중간 질문은 LangGraph로 처리합니다.

처음에 받은 [2024년 글](https://www.anthropic.com/news/model-context-protocol)은 MCP 최초 발표라 네 기능이 나오지 않습니다.

## 완료 조건

모든 항목은 실제 HTTP 요청으로 확인합니다. Python 객체만 확인하는 테스트로는 통과로 보지 않습니다.

1. 서버 하나의 `server/discover`에 Tasks, Skills, Files 확장이 모두 나옵니다.
2. **Skills:** `skills/list` → `resources/read`로 받은 원본 바이트의 크기와 SHA-256이 목록과 같습니다.
3. **Elicitation:** 질문 → 답변 → 완료까지 동작합니다. `requestState`를 변조하거나, 만료된 뒤 쓰거나, 다른 사용자·도구·인자로 쓰면 `-32602`로 거부합니다.
4. **Tasks:** LangGraph 작업이 `working` → `input_required` → `completed`로 바뀝니다. 입력을 기다리는 동안 서버를 새로 만들어도 이어지고, 저장이 끝난 노드는 다시 실행되지 않습니다.
5. **Files:** 1차 호출에서는 도구를 실행하지 않습니다. 파일을 올리고 2차 호출을 해야 한 번만 실행합니다. 다운로드한 파일의 크기와 해시도 일치합니다.
6. 클라이언트가 해당 기능을 선언하지 않으면 Task, 파일 전송 주소, 질문을 보내지 않습니다.
7. `uv run pytest`, `uv run ruff check .`, 데모 클라이언트가 모두 통과합니다. 테스트 파일마다 테스트가 1개 이상 수집됩니다.
8. 구현에 참여하지 않은 에이전트가 보안과 스펙을 검토하고, 심각한 문제를 모두 고칩니다.

## 시험으로 확인한 사실

- SDK의 저수준 `Server`는 새 버전 연결에서 `task`와 `upload_required` 응답을 바꾸지 않고 보냅니다.
- `server.extensions`와 `add_request_handler`로 확장을 알리고 메서드를 추가할 수 있습니다.
- **SDK는 `tasks/*`의 `Mcp-Name`을 확인하지 않습니다.** 라이브러리에서 확인해야 합니다.
- 저장소를 닫았다가 다시 열어도 LangGraph는 멈춘 곳부터 이어집니다. 한 노드에서 질문을 두 번 하면 ID가 서로 다릅니다.
- Claude 문서에 따르면 Files에는 SDK의 `RequestStateBoundary`를 쓸 수 없습니다. 2차 호출을 거부하기 때문입니다.

## 구조

```text
HTTP ─ mcp.Server (저수준) ─ server.py ExtensionServer
                              ├─ skills.py       스킬 목록과 파일
                              ├─ elicitation.py  질문 생성과 답변 검증
                              ├─ tasks.py        Task 실행, 복구, tasks/*
                              ├─ files.py        2단계 업로드와 다운로드
                              └─ graph.py        LangGraph 실행과 재개 (Runner)
공용: contracts.py  state.py(암호화한 상태)  store.py(SQLite)  storage.py(파일)
```

모듈은 `contracts.py`에만 의존합니다. 예외는 다음과 같습니다.

- `files.py`와 `storage.py`는 `state.py`를 사용합니다.
- `graph.py`와 `tasks.py`는 `elicitation.py`를 사용합니다.
- `tasks.py`는 `graph.py`의 `GraphRunner`와 `_check_graph_version`을 사용하고, `GraphRunner`의 비공개 메서드 `_advance`를 호출합니다([#69](https://github.com/lsmman/mcp-extensions-kit/issues/69), [#54](https://github.com/lsmman/mcp-extensions-kit/issues/54)).
- `server.py`는 모든 모듈을 사용합니다.

## 모듈 인터페이스

공용 타입과 `Store`, `Runner`, `FileStorage`의 동작은 [`contracts.py`](../src/mcp_extensions_kit/contracts.py)가 기준입니다. 아래 이름과 인자는 다른 모듈에서도 쓰므로 바꾸지 않습니다.

### `state.py`

```python
class InvalidState(Exception): ...   # 메시지에 실패 원인이나 토큰을 넣지 않음

class StateCodec:
    def __init__(self, keys: Sequence[bytes], *, clock: Callable[[], float] = time.time): ...
    def seal(self, purpose: str, payload: JSON, *, binding: Binding, expires_at: float) -> str: ...
    def open(self, purpose: str, token: str, *, binding: Binding) -> JSON: ...
```

- AES-256-GCM을 사용합니다. 키는 32바이트이며 하나 이상 필요합니다. 첫 번째 키로 암호화하고, 모든 키로 열 수 있습니다.
- 토큰 버전, 용도, `Binding`의 모든 필드를 AAD에 넣습니다.
- 토큰은 URL에 쓸 수 있는 ASCII이며 32,000자 미만입니다. 더 길면 `seal`이 `ValueError`를 냅니다.
- 만료, 변조, 잘못된 형식은 모두 같은 `InvalidState`로 처리합니다.

### `store.py`

```python
class SQLiteStore:   # Store 구현
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time): ...
    async def close(self) -> None: ...
```

표준 라이브러리 `sqlite3`를 WAL과 `synchronous=FULL`로 사용합니다. 이벤트 루프를 막지 않도록 별도 스레드에서 실행합니다. 상태 변경은 조건을 확인하면서 한 트랜잭션으로 처리합니다. 사용한 질문 키는 Task가 삭제될 때까지 기록합니다.

### `elicitation.py`

```python
@dataclass(frozen=True, slots=True)
class FormRequest:  message: str; schema: JSON     # 생성할 때 스키마 검증
@dataclass(frozen=True, slots=True)
class UrlRequest:   message: str; url: str         # 생성할 때 URL 검증
def parse_request(wire: JSON) -> FormRequest | UrlRequest: ...            # 잘못되면 ValueError
def parse_answer(request_wire: JSON, answer: Any) -> ElicitAnswer: ...    # 잘못되면 -32602
def require_modes(capabilities: JSON, requests: Iterable[JSON]) -> None: ...  # 없으면 -32021
```

- 폼 스키마는 스펙에서 허용하는 평평한 형식만 받습니다. 비밀번호, API 키, 토큰, 결제 인증정보로 보이는 필드는 거부합니다. 이름으로 찾는 보조 장치이므로 모든 비밀값을 막지는 못합니다.
- 폼의 `uri` 문자열에는 스킴이 필요합니다. [RFC 3986](https://www.rfc-editor.org/rfc/rfc3986.html#section-3)에 따라 빈 경로와 빈 포트를 허용하며, 포트에 값이 있으면 ASCII 숫자로만 이루어져야 합니다.
- URL은 HTTPS만 받습니다. 로컬 개발용 주소(`localhost`, `127.0.0.1`, `[::1]`)만 HTTP를 허용하고, 사용자 정보가 든 URL은 거부합니다.
- 클라이언트의 `elicitation: {}`는 폼만 지원한다는 뜻입니다.
- 폼의 `accept`에는 스키마에 맞는 `content`가 필요합니다. URL 응답, `decline`, `cancel`에서는 `content`를 버립니다.
- 폼의 `email` 검증은 일반 로컬 부분과 RFC 5321의 따옴표로 감싼 로컬 부분을 허용합니다. 로컬 부분은 64자까지, 전체 주소는 254자까지이며 도메인은 두 개 이상의 DNS 레이블이어야 합니다.
- `parse_answer`는 SDK의 `ElicitResult` 객체와 dict를 모두 받습니다.

### `skills.py`

```python
class SkillCatalog:
    @classmethod
    def from_directory(cls, root: str | Path) -> SkillCatalog: ...
    def list(self, cursor: str | None = None) -> JSON: ...            # skills/list 결과
    def get(self, uri: str) -> JSON: ...                              # skills/get 결과
    def list_resources(self, cursor: str | None = None) -> JSON: ...  # resources/list 결과
    def read(self, uri: str) -> JSON: ...                             # resources/read 결과
```

- 시작할 때 모든 파일을 메모리에 읽습니다. 목록과 파일 내용을 같은 바이트에서 만들기 때문에 서로 어긋나지 않습니다. 파일을 바꾸면 서버를 다시 시작해야 합니다.
- `SKILL.md`가 있는 모든 디렉터리가 스킬입니다. 바깥 스킬의 파일 목록에는 안쪽 스킬의 파일도 넣습니다.
- `name`과 `description`은 Agent Skills 규칙대로 검증합니다. frontmatter의 모든 필드를 그대로 제공하며, 날짜처럼 보이는 값은 문자열로 유지합니다. 중복 키와 JSON으로 나타낼 수 없는 값은 거부합니다.
- 심볼릭 링크, 스킬당 512개를 넘는 파일, 합계 16MiB를 넘는 스킬은 거부합니다. `.DS_Store`만 건너뛰고, 다른 파일은 조용히 빼지 않습니다.
- NUL이 없는 올바른 UTF-8은 `text`로, 나머지는 `blob`으로 보냅니다.
- 모든 결과에 `resultType: "complete"`, `ttlMs: 0`, `cacheScope: "private"`을 넣습니다. 모르는 URI와 잘못된 cursor는 `-32602`입니다.

### `storage.py`

```python
class LocalFileStorage:   # FileStorage 구현. 개발과 단일 서버용
    def __init__(self, root: str | Path, *, public_url: str, codec: StateCodec,
                 clock: Callable[[], float] = time.time): ...
    def routes(self) -> list[Route]: ...
```

- `PUT /files/u/{token}`과 `GET /files/d/{token}`을 제공합니다. 토큰 자체가 권한이므로 `credentials`는 `"omit"`입니다. 토큰은 `StateCodec`으로 만들고, 업로드용과 다운로드용을 구분합니다.
- 업로드는 받으면서 크기를 확인합니다. SHA-256은 `stat`에서 **저장된 파일을 다시 읽어** 계산합니다. 크기가 다르거나 `Content-Type`이 다르면 저장하지 않습니다. 디스크에 모두 쓴 뒤 원자적으로 저장하고, 덮어쓰지 않습니다. 같은 키의 파일이 있으면 409입니다.
- **알려진 한계:** 2차 호출이 파일을 읽고 삭제한 뒤에도 업로드 주소가 유효하면 파일을 한 번 더 올릴 수 있습니다. 이미 사용한 상태는 거부되므로 도구는 다시 실행되지 않고, 남은 파일은 정기적으로 정리합니다. 민감한 파일을 필요 이상 보관하지 않기 위해 바로 삭제하는 방식을 택했습니다.
- 다운로드 GET은 전체 파일(200) 또는 요청한 단일 바이트 범위(206)를 보내며, 해당 범위에서 보낼 바이트가 없으면 416을 반환합니다. Range 형식이 잘못됐거나 여러 범위를 요청하면 전체 파일을 보냅니다. HEAD는 Range를 무시하고 전체 파일 크기를 `Content-Length`로 반환하며 본문은 비어 있습니다. 다운로드 응답에는 강한 `ETag`를 사용하고, 파일을 압축하거나 다른 주소로 보내지 않습니다.
- `GET`과 `HEAD` 다운로드의 `If-Match`와 `If-None-Match` 조건은 Range 처리 전에 평가합니다. `If-Match`는 강한 비교로 불일치 시 412를, `If-None-Match`는 약한 비교로 일치 시 304를 본문 없이 반환합니다. 태그 목록은 한 번 훑는 방식으로 읽고, 8,192자를 넘거나 형식이 잘못된 목록은 일치하지 않는 것으로 봅니다.
- 파일을 저장한 시각을 `clock` 기준으로 기록합니다. `delete_older_than`은 이 시각을 기준으로 오래된 파일과 중간에 끊긴 업로드를 지웁니다.
- 파일 이름 때문에 헤더가 변조되지 않게 합니다. `nosniff`와 `attachment`를 설정하고, 응답과 로그에 토큰을 남기지 않습니다.

### `files.py`

```python
@dataclass(frozen=True, slots=True)
class FileSpec:
    accept: tuple[str, ...]; max_size: int; require_digest: bool = False
    def input_schema(self) -> JSON: ...
@dataclass(frozen=True, slots=True)
class ReceivedFile: name: str | None; mime_type: str; data: bytes
@dataclass(frozen=True, slots=True)
class OutputFile: name: str; mime_type: str; data: bytes
class FileInputError(ValueError): ...   # server.py가 isError: true로 바꿈

class FileManager:
    def __init__(self, codec: StateCodec, store: Store, storage: FileStorage, *,
                 clock: Callable[[], float] = time.time): ...
    async def receive(self, call: CallInfo, specs: Mapping[str, FileSpec],
                      request_state: str | None) -> JSON | dict[str, ReceivedFile]: ...
    async def downloads(self, call: CallInfo, files: Sequence[OutputFile]) -> list[JSON]: ...
```

- `receive`가 `resultType`이 있는 dict를 반환하면 업로드 요청입니다. 그대로 응답하고 도구는 실행하지 않습니다.
- 최상위 파일 인자만 지원하고, 한 번에 최대 8개까지 받습니다. 배열과 inline `data`는 지원하지 않습니다. 호출에 없는 선택 파일 인자는 건너뜁니다.
- 1차 호출은 파일 정보를 확인하고 매번 새 주소와 상태를 만듭니다. 0바이트 파일에는 주소를 주지 않습니다. 모든 파일이 0바이트이거나 파일이 없으면 바로 도구를 실행합니다.
- 2차 호출은 **상태 확인 → 저장된 파일의 크기·해시 확인 → 한 번만 쓰도록 처리(`consume_once`) → 읽기** 순서입니다. 잘못되거나 이미 쓴 상태는 `-32602`, 파일 문제는 `FileInputError`입니다. 파일 확인에 실패하면 상태를 사용한 것으로 처리하지 않습니다.
- **파일 확인에 실패하면 오류를 보내기 전에 `is_consumed`로 이미 사용한 상태인지 확인합니다.** 이미 사용했으면 `-32602`입니다. 도구가 실행된 뒤에는 임시 파일이 삭제되므로, 파일이 없다는 이유만으로 "실행되지 않음"이라고 답하면 같은 작업이 두 번 실행될 수 있습니다. 임시 파일은 항상 `consume_once`가 성공한 뒤에 삭제합니다.
- 클라이언트가 `upload`를 선언하지 않았는데 업로드가 필요하면 `-32021`입니다. `{}`도 선언한 것으로 봅니다.
- 업로드 주소는 20분 동안 유효하며 파일이 여러 개면 75분입니다. 상태는 각각 1시간, 2시간, 다운로드 주소는 1시간 동안 유효합니다.
- `accept`는 파일 종류를 안내하고 클라이언트가 알린 종류를 확인하는 데만 씁니다. **실제 내용은 도구에서 확인해야 합니다.**
- 클라이언트가 `download`를 선언하지 않으면 `downloads`는 빈 목록을 반환하고, 파일도 저장하지 않습니다.

### `graph.py`

```python
def ask_user(request: FormRequest | UrlRequest) -> ElicitAnswer: ...   # 노드에서 호출

class GraphRunner:   # Runner 구현
    def __init__(self, builder: StateGraph, checkpointer: BaseCheckpointSaver, *, name: str,
                 to_input: Callable[[JSON], Any] = dict,
                 to_result: Callable[[Any], JSON] | None = None, graph_version: str | None = None): ...
    async def delete(self, run_id: str) -> None: ...
```

- LangGraph의 `thread_id`는 그래프 이름과 `run_id`로 만듭니다. 질문 키로 interrupt ID를 사용합니다.
- `durability="sync"`로 실행해 다음 단계로 넘어가기 전에 상태를 저장합니다.
- `to_result`를 지정하지 않으면 최종 상태를 JSON 텍스트와 `structuredContent`로 반환합니다.
- `ask_user`를 거치지 않은 interrupt는 MCP 질문으로 바꿀 수 없으므로 오류로 처리합니다.
- 답변을 저장한 직후나 그래프가 답변을 반영한 직후에 서버가 종료돼도 안전해야 합니다.
- **이미 답한 질문은 LangGraph에 저장된 답의 수로 구분합니다.** 노드가 첫 번째 답을 받은 뒤 실패하면, LangGraph 1.2.24는 그 질문을 계속 대기 중으로 표시합니다. 같은 답으로 다시 실행하면 **첫 번째 답이 다음 질문에도 들어갑니다.** 이를 막기 위해 이미 답한 질문은 다시 보내지 않고, 실패한 노드를 먼저 실행해 다음 질문을 찾습니다. 이때는 답하지 않은 질문이 남아 있어도 그래프를 실행할 수 있습니다.
- **답은 사용자가 본 질문에만 사용합니다.** 답을 저장할 때 질문의 해시도 저장하고, `ask_user`가 지금 질문의 해시와 비교합니다. 다르거나 해시가 없으면 그 답을 쓰지 않고 다시 묻습니다. 앞의 질문이 바뀌어 새 답을 받으면, 같은 노드에서 그 답보다 먼저 저장된 뒤쪽 질문의 답도 다시 받습니다. 같은 질문을 몇 번째 물었는지도 저장합니다. 질문이 계속 바뀌어 10번을 넘게 물어야 하면 오류로 멈춥니다. 뒤쪽에 질문이 많아도 이 횟수는 늘지 않습니다. 해시 없이 저장된 이전 버전의 답은 쓰지 않고 다시 묻습니다. 질문은 저장된 상태로 만들고 현재 시각, 무작위 값, 새로 받은 모델 응답은 넣지 않습니다.
- 서브그래프 안의 질문은 같은 방식으로 안전한지 확인할 수 없어 `UnsupportedInterrupt`로 거부합니다.
- 이 처리에는 LangGraph의 비공개 함수 `_interrupt_id`를 사용합니다. LangGraph 버전을 올리면 관련 테스트를 다시 확인해야 합니다.

#### 배포가 바뀐 뒤 그래프 재개

`graph_version`은 배포자가 정하는 비어 있지 않은 문자열입니다. 대기하던 노드를 삭제하거나 이름을 바꾸면 LangGraph가 남은 작업이 없는 것처럼 상태를 읽을 수 있습니다. 서브그래프 안쪽 노드가 바뀌면 해당 작업을 건너뛰고 다음 노드까지 실행할 수 있습니다. 그래서 현재 그래프로 체크포인트를 해석하기 전에 등록 버전을 비교합니다. 노드·서브그래프·엣지·`defer`·입출력 변환기를 바꿀 때 진행 중인 실행에 영향이 있으면 버전도 바꿔야 합니다. 같은 버전을 재사용하면 코드 변경은 감지할 수 없습니다. 서브그래프 안에서 묻는 질문에는 기존의 `UnsupportedInterrupt` 제한이 적용됩니다.

| 실행 경로 | 버전을 기록하는 곳 | 실행 기록과 현재 등록의 버전이 다를 때 (한쪽만 생략한 경우 포함) |
|---|---|---|
| Task | 최초 버전 지정 Task를 만들 때 nullable TEXT 컬럼 하나를 추가합니다. 컬럼 추가와 버전을 담은 행 삽입은 같은 트랜잭션입니다. | 큐에서 임대 후보 수를 제한하기 전에 버전을 비교합니다. 임대 트랜잭션과 답변 저장 전에도 버전을 확인합니다. 조회 시 현재 상태와 고정 안내 문구를 반환합니다. 완료한 Task는 기존 결과를 반환합니다. |
| 요청 안에서 실행 | 질문을 돌려줄 때 봉인하는 `requestState` | 같은 요청에 묶인 유효한 상태라면 새 입력 스키마를 검사하거나 상태를 소비하기 전에 재시도 가능한 오류를 반환합니다. 만료 전에 원래 등록으로 같은 상태와 답을 다시 보내면 이어집니다. |
| 직접 사용하는 `GraphRunner` | 체크포인트 메타데이터의 JSON 버전 문자열 | 결과를 조회할 때도 무버전을 포함해 등록 버전이 정확히 일치해야 하며, 다르면 결과를 재구성하기 전에 `GraphVersionHold`로 보류합니다. |

서버는 `graph_tool` 등록에서 버전을 읽습니다. 실행기가 교체되어도 같은 기준을 적용합니다. 기록에 버전이 없는 실행은 원래의 무버전 등록을 복원하면 이어집니다. 양쪽 모두 버전이 없으면 기존 재개·저장 방식을 사용합니다. 버전은 UTF-8로 표현 가능한 문자열이어야 하며 정규화하지 않습니다. 보류해도 Task나 요청 상태의 기존 유효 기간은 연장되지 않습니다.

직접 `TaskManager`를 구성할 때는 도구별 `graph_versions`가 등록 버전입니다. 이 인자를 생략하고 `GraphRunner`를 직접 등록하면 생성할 때 지정한 버전을 한 번 읽습니다. Task를 재개할 때는 등록과 Task 행을 비교합니다. 실행기가 별도로 버전 보류를 알리면 Task는 미완료 상태로 남습니다.

처음 버전을 지정하면 저장된 직접 실행은 모두 새 그래프로 읽기 전에 보류합니다. 이미 완료한 무버전 직접 실행의 결과는 원래 무버전 등록에서 조회할 수 있습니다. Task는 별도로 종결 상태와 결과를 보관하므로 버전 추가 후에도 저장한 결과를 그대로 반환합니다.

요청 안에서 발급한 상태는 새 등록이 Tasks를 켜더라도 버전을 먼저 검사합니다. 등록에서 버전을 제거한 경우 오류 코드는 main과 같은 `-32602`이며, `data.retryable`은 `true`입니다. 만료 전에 원래 등록으로 같은 상태와 답을 다시 보낼 수 있습니다.

`graph_version`을 처음 지정하거나 호환되지 않는 코드를 배포하기 전에 원래 등록에서 진행 중인 실행을 마치거나 취소하세요. LangGraph도 중단된 실행이 남아 있는 동안 기존 노드를 유지하도록 안내합니다. 백업 복원, 마지막 단계와 결과 저장 사이의 장애, 문서화된 경로 밖에서 다른 실행기에 작업을 넘기는 경우는 보호 범위에서 제외합니다. [LangGraph 배포 지침](https://docs.langchain.com/oss/python/langgraph/backward-compatibility)

### `tasks.py`

```python
class TaskManager:
    def __init__(self, store: Store, runners: Mapping[str, Runner], *,
                 graph_versions: Mapping[str, str] | None = None,
                 ttl_ms: int = 86_400_000, poll_interval_ms: int = 1000,
                 lease_seconds: float = 30, clock: Callable[[], float] = time.time,
                 on_expired: Callable[[str], Awaitable[None]] | None = None): ...
    def run(self) -> AbstractAsyncContextManager[None]: ...   # 작업 실행과 복구
    async def create(self, call: CallInfo) -> JSON: ...        # CreateTaskResult
    async def get(self, task_id: str, principal: str, capabilities: JSON) -> JSON: ...
    async def update(self, task_id: str, principal: str, responses: Mapping[str, Any]) -> JSON: ...
    async def cancel(self, task_id: str, principal: str) -> JSON: ...
```

- Task ID는 256비트 난수입니다. **저장이 끝난 뒤에만** 응답합니다. `run_id`에도 같은 값을 씁니다.
- `create`는 클라이언트가 Tasks를 선언했는지 다시 확인합니다.
- `run()`은 실행할 Task를 주기적으로 찾고, 새 Task나 답변이 들어오면 바로 깨어납니다. 각 작업은 **고유한 lease**를 얻고 실행 중에 갱신합니다. 서버가 종료되면 `working` 상태로 남아 다음 서버가 이어받습니다. 종료로 중단된 작업을 실패로 저장하지 않습니다.
- lease를 잃거나 Task가 취소되면 실행도 취소합니다. 이미 일어난 외부 작업은 되돌리지 못합니다.
  같은 작업 관리자가 실행 시작 전에 취소를 처리하면 lease 선점 결과가 늦게 도착해도 실행을 시작하지 않습니다.
- 질문은 Task를 만들 때 클라이언트가 알린 기능과 비교합니다. 지원하지 않는 방식이면 `-32021` 오류와 함께 Task를 실패로 끝냅니다. `get`을 호출할 때도 그 요청이 알린 기능을 확인합니다.
- 답변은 **저장하기 전에** 검증합니다. 이미 답했거나 모르는 키는 무시하고, 일부 답변만 와도 저장합니다.
- 도구 실행 중 예외가 나면 자세한 내용은 로그에만 남기고, 클라이언트에는 `-32603`과 일반적인 메시지만 보냅니다.
- 모르는 Task와 다른 사용자의 Task는 똑같이 `-32602`입니다. 모든 응답에 `resultType: "complete"`를 넣고, `create`만 `"task"`입니다.
- 주기적으로 만료된 Task를 삭제하고, 삭제한 Task마다 `on_expired`를 호출합니다.

### `server.py`

```python
@dataclass
class ToolOutput: text: str; structured: Any = None; files: list[OutputFile] = ...; is_error: bool = False

class ToolCall:   # 도구 함수의 첫 번째 인자
    info: CallInfo; arguments: JSON; files: dict[str, ReceivedFile]
    def ask(self, key: str, request: FormRequest | UrlRequest) -> ElicitAnswer: ...
    async def once(self) -> None: ...

class ExtensionServer:
    def __init__(self, name: str, *, keys: Sequence[bytes], data_dir: str | Path, public_url: str,
                 skills_dir: str | Path | None = None, version: str = "0.1.0",
                 instructions: str | None = None, storage: FileStorage | None = None,
                 clock: Callable[[], float] = time.time): ...
    def tool(self, name, *, description, input_schema, files=None, annotations=None): ...  # 데코레이터
    def graph_tool(self, name, builder, *, description, input_schema, to_input=dict,
                   to_result=None, task=True, graph_version=None, annotations=None) -> None: ...
    def asgi_app(self, *, auth=None, token_verifier=None, host="127.0.0.1",
                 transport_security=None) -> Starlette: ...
```

**일반 도구의 질문 처리**
- `call.ask`에 저장된 답이 없으면 실행을 멈추고 `input_required`를 보냅니다. 답을 받으면 **도구 함수를 처음부터 다시 실행합니다.**
- 상태에는 흐름 ID, 지금까지 받은 답, 이번 질문, **각 질문의 해시**를 저장합니다. 다시 실행했을 때 같은 키의 질문이 달라졌으면 이전 답을 쓰지 않고 다시 묻습니다.
- `requestState` 없이 온 `inputResponses`는 무시합니다. 클라이언트가 질문을 받기도 전에 승인을 보낼 수 없습니다.
- `await call.once()`는 흐름 ID를 한 번만 쓸 수 있게 합니다. **모든 `ask`가 끝난 뒤, 부작용이 생기기 직전에** 호출합니다. 같은 승인을 다시 보내면 `-32602`로 거부합니다. `once` 뒤에 새 질문을 하면 오류입니다. 질문 없이 실행한 첫 호출에는 재사용할 상태가 없어 아무 일도 하지 않습니다. 새로운 호출의 중복까지 막아 주지는 않습니다.

**그래프 도구**
- `task=True`이고 클라이언트가 Tasks를 선언했으면 Task로 실행합니다.
- 그 외에는 요청 안에서 실행합니다. 질문이 있으면 MRTR로 처리하고, 재시도하면 **그래프를 멈춘 곳부터** 이어갑니다. 각 상태는 한 번만 쓸 수 있습니다. 답변은 상태를 사용하기 전에 검증하므로, 잘못된 답을 고쳐 다시 보낼 수 있습니다.
- 응답을 받지 못했을 때 같은 요청을 다시 보내면 `-32602`입니다. 응답이 끊겨도 이어가야 하면 Task를 사용합니다.

**공통**
- 인증된 사용자는 SDK의 `authenticated_principal`로 구분합니다. 인증이 없으면 모두 `anonymous`입니다.
- `asgi_app`은 인증 없이 로컬이 아닌 `host`를 지정하면 `ValueError`를 냅니다.
- 도구의 이름, 입력 스키마, 옵션 조합은 등록할 때 검증합니다. 파일 인자가 있는 도구에서는 `ask`를 쓸 수 없고, 그래프 도구는 파일 인자를 받지 않습니다.
- 인자가 스키마와 맞지 않으면 `isError: true`, 모르는 도구는 `-32602`입니다. 예상하지 못한 예외의 내용은 클라이언트에 보내지 않습니다.
- `tasks/*`는 새 버전 연결에서만 쓸 수 있습니다. Tasks를 선언하지 않았으면 `-32021`, `Mcp-Name`이 없거나 `taskId`와 다르면 `-32020`입니다.
- 이전 버전 클라이언트도 질문이나 업로드가 필요 없는 일반 도구는 쓸 수 있습니다. 이때는 어떤 확장도 선언하지 않은 것으로 처리합니다.
- 도구 목록은 클라이언트와 관계없이 같습니다.
- 앱이 시작되면 체크포인터와 Task 실행기를 열고, 끝나면 닫습니다.
- 앱이 시작될 때와 실행 중 주기적으로, **저장한 지 3시간이 지난 파일을 삭제합니다.** 업로드 상태와 다운로드 주소의 가장 긴 유효 시간인 2시간보다 길게 잡았습니다. 삭제에 실패해도 서버는 계속 실행합니다.

## v0.1에서 제외한 것

| 항목 | 이유 |
|---|---|
| Task 상태 알림(`notifications/tasks`) | 선택 기능. `tasks/get`으로 확인할 수 있음 |
| `resources/directory/read`, `dynamic` 스킬 | 선택 기능 |
| inline 파일, 파일 배열, multipart 업로드 | 처음에는 지원 범위를 작게 유지 |
| 파일 인자가 있는 도구의 질문·그래프·Task | Claude 문서에서 추가 입력과 함께 쓰지 말라고 안내하고, Tasks 조합은 확인하지 못함 |
| PostgreSQL, Redis, S3 | `Store`와 `FileStorage`를 따로 구현해 추가할 수 있음 |
| MCP 클라이언트 라이브러리 | 데모와 테스트에서는 HTTP 요청을 직접 보냄 |
| 확장의 이전 버전 호환 | 새 버전 연결에서만 확장을 사용 |

기존 [구현 검토 노트](mcp-extensions-implementation-note.md)의 네 기능은 모두 포함합니다. 노트에 나온 Claude Directory 등록과 파일 호스트 승인은 코드로 해결할 수 없어 범위에서 제외합니다.

**사용자 구분:** 로그인을 사용하면 클라이언트, 발급자(`iss`), `subject`로 사용자를 구분합니다. 클라이언트 ID와 `subject`는 유효한 유니코드 문자열이어야 합니다. 발급자를 지정하면 SDK가 사용하는 문자열 표현도 같은 검사를 거칩니다. 발급자가 있으면 타입은 정확히 `str`, `pydantic.AnyUrl`, `pydantic.AnyHttpUrl`, `pydantic.HttpUrl`, `pydantic_core.Url`, `pydantic_core.MultiHostUrl` 중 하나여야 합니다. 이미 확인한 발급자를 다른 URL 타입으로 다룬다면 `str(issuer)`로 바꿔 전달하세요. 주소 문자열이 이전과 같으면 기존 Task도 계속 조회할 수 있습니다. 발급자가 없으면 값을 넣지 말고, 문자열이나 URL이 아닌 값은 거부하세요. `AccessToken`의 `subject`는 기본 `str`, `claims`는 `None`이나 기본 `dict`여야 합니다. 토큰에 `subject`가 없거나 비어 있으면 도구와 Task 요청을 실행하지 않고 거부합니다. 이 검사를 끄는 옵션은 없습니다. `subject`가 없거나 빈 문자열 또는 공백만 있는 토큰으로 만든 Task는 업그레이드 전에 끝내세요. 서비스끼리 연결하면 `token_verifier`가 서비스마다 고정된 ID를 `subject`에 넣습니다. 여러 발급자를 쓴다면 `claims`에 `iss`도 넣어야 합니다. 도구 목록과 Skills는 모든 사용자에게 같으므로 이 검사를 하지 않습니다. 키트가 사용자 식별을 거부하면 서버 인스턴스마다 처음 한 번만 설정 안내를 기록합니다. SDK 식별자 조회 중 예외가 발생하면 첫 안내에 예외 타입 이름만 덧붙입니다. 로그에는 토큰이나 사용자 정보를 넣지 않습니다([#15](https://github.com/lsmman/mcp-extensions-kit/issues/15)).

**v0.1의 알려진 한계 (독립 검토에서 확인)**

- **사용자별 사용량 제한이 없습니다.** 인증된 사용자는 업로드 주소와 Task를 계속 만들 수 있습니다. 파일은 3시간, Task는 24시간 뒤에 정리됩니다. 필요하면 앞단에서 요청 수를 제한하세요.
- **프로세스를 계속 종료시키는 Task에 재시도 횟수 제한이 없습니다.** 메모리 부족처럼 매번 서버를 죽이는 입력은 만료될 때까지 다시 실행될 수 있습니다.

**여러 서버에서 사용할 때:** SQLite, 로컬 파일, LangGraph의 SQLite 체크포인터는 **서버 한 대에서만** 사용하도록 만들었습니다. 여러 대에서 쓰려면 세 저장소를 모두 공유 저장소로 바꿔야 하지만, v0.1에서는 체크포인터를 바꿀 수 없습니다.

## v0.1 작업 분담 (기록)

**v0.1을 만들 때의 기록이며 지금은 따르지 않습니다.** 지금의 작업 방법은 [AGENTS.md](../AGENTS.md)에 있습니다.

당시에는 Sonnet 서브에이전트를 최대 10개 사용했고, 각 에이전트는 맡은 파일만 수정했습니다.

| 단계 | 담당 | 수정하는 파일 |
|---|---|---|
| 1 | 상태 암호화 | `state.py`, `tests/test_state.py` |
| 1 | SQLite 저장소 | `store.py`, `tests/test_store.py` |
| 1 | 사용자 질문 | `elicitation.py`, `tests/test_elicitation.py` |
| 1 | Skills | `skills.py`, `tests/test_skills.py` |
| 2 | 파일 저장소 | `storage.py`, `tests/test_storage.py` |
| 2 | 파일 전송 | `files.py`, `tests/test_files.py` |
| 2 | LangGraph | `graph.py`, `tests/test_graph.py` |
| 2 | Tasks | `tasks.py`, `tests/test_tasks.py` |
| 3 | 서버 통합 | `server.py`, `__init__.py`, `tests/test_server.py` |
| 4 | 독립 검토 | 파일 수정 없음 |

리드는 `contracts.py`, 설정, 문서, 데모와 최종 검증을 맡았습니다.
