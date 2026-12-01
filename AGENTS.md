# AGENTS.md

이 저장소에서 작업하는 사람과 AI를 위한 안내입니다.

## 먼저 읽을 파일

1. [`docs/principles.md`](docs/principles.md): 설계할 때 우선할 것
2. [`docs/design.md`](docs/design.md): 목표, 완료 조건, 모듈 인터페이스, 제외한 기능
3. [`src/mcp_extensions_kit/contracts.py`](src/mcp_extensions_kit/contracts.py): 공용 타입과 프로토콜
4. [`docs/architecture.md`](docs/architecture.md), [`docs/flows.md`](docs/flows.md), [`docs/implementation-basis.md`](docs/implementation-basis.md): 구조, 기능별 흐름, 구현 근거
5. [`HISTORY.md`](HISTORY.md): 결정한 내용과 이유, 진행 상황
6. [`docs/reference-implementations.md`](docs/reference-implementations.md): 참고 구현과 라이선스. 코드를 복사하지 마세요.

## 명령어

```bash
uv sync
uv run pytest
uv run pytest tests/test_state.py
uv run ruff check .
```

## 작업 방법

이 규칙은 사람과 AI에게 똑같이 적용합니다. 이슈를 고르고 PR을 올리는 방법은 [CONTRIBUTING.md](CONTRIBUTING.md)에 있습니다.

- **`status:ready` 이슈만 구현합니다.** 다른 상태의 이슈는 논의만 합니다.
- 이슈의 범위 밖에 있는 코드는 고치지 않습니다. 다른 문제를 찾으면 새 이슈로 알립니다. 취약점은 [비공개로 신고](SECURITY.md)합니다.
- 공개 API, `contracts.py`, 저장 형식, 보안 동작, 의존성은 **설계를 합의한 이슈에서만** 바꿉니다.
- 설계와 코드가 다르면 임의로 맞추지 말고 이슈에서 확인합니다. 동작을 바꿀 때는 같은 PR에서 관련 문서도 고칩니다.
- `HISTORY.md`는 v0.1을 만든 과정의 기록입니다. 새 변경은 이슈와 PR에 남깁니다.
- **AI 에이전트는 자신에게 작업을 맡긴 사람이 요청할 때만 커밋하고 push합니다.**
- AI 에이전트는 사람이 확인하지 않은 이슈, PR, 댓글을 올리지 않습니다. 소유자가 맡긴 일은 예외입니다.

## 코드 규칙

- 코드, 주석, 변수 이름은 영어로 쓰고, 문서는 한국어로 씁니다. README는 영어(`README.md`)와 한국어(`README.ko.md`)로 제공하며, **내용을 바꿀 때는 두 파일을 함께 고칩니다.** 한국어로 쓰기 어려우면 PR에 바뀐 내용을 영어로 적고, 유지관리자가 문서에 반영합니다.
- 필요한 기능만 단순하게 구현합니다. 요청하지 않은 옵션이나 추상화는 추가하지 않습니다.
- 주석에는 코드만으로 알기 어려운 이유를 적습니다.
- 합의 없이 의존성을 추가하지 않습니다. `mcp`는 `2.3.0`으로 고정합니다. 버전을 올리려면 `task`와 `upload_required`의 HTTP 응답을 다시 확인해야 합니다.

## 테스트 규칙

- 테스트를 먼저 작성하고, 기대한 이유로 실패하는지 확인한 뒤 구현합니다.
- 비동기 테스트는 `anyio.run(...)`으로 실행합니다. pytest 플러그인을 추가하지 않습니다.
- 외부 네트워크를 사용하지 않습니다. 파일은 `tmp_path`에 만들고, 시간은 `clock`으로 조절합니다.
- 바뀔 수 있는 기본값은 테스트에 숫자로 다시 적지 않습니다. 스펙에서 정한 값은 그대로 확인합니다.
- 정상 동작과 함께 거부, 경쟁 상태, 재시작도 테스트합니다.

## 반드시 지킬 안전 규칙

- 확장 기능은 **요청할 때마다** 확인합니다. `{}`도 선언한 것이므로 `is not None`으로 확인합니다.
- `requestState`, 파일 정보, 답변, 헤더는 모두 조작될 수 있다고 봅니다.
- 부작용은 모든 검증과 승인이 끝난 뒤 실행합니다.
- Task ID는 저장이 끝난 뒤에만 반환합니다.
- 다른 사용자의 Task와 없는 Task에는 같은 오류를 보냅니다.
- 토큰, 서명된 URL, `requestState`, 파일 내용, 예외 메시지를 응답이나 로그에 노출하지 않습니다. 서버 로그에 예외를 남길 때도 비밀값이 들어가지 않게 합니다.

## PR에 적을 내용

[PR 양식](.github/PULL_REQUEST_TEMPLATE.md)을 사용하고, **실행하지 않은 검사를 통과했다고 쓰지 않습니다.**

- 실행한 명령과 실제 결과
- 설계와 다르게 구현한 부분과 남은 문제
