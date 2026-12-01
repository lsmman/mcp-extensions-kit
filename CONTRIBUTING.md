# 기여 안내

참여해 주셔서 감사합니다. 코드뿐 아니라 **재현 가능한 버그 신고, 실제 사용 사례, 설계 의견, 리뷰**도 중요한 기여입니다.

> **English:** Issues and pull requests in English are welcome. Pick an issue labeled [`status:ready`](https://github.com/lsmman/mcp-extensions-kit/labels/status%3Aready), comment that you are starting, and link it in your PR (`Closes #123`). Please don't open PRs for `needs-decision`, `needs-design`, `blocked` or `later` issues. Report vulnerabilities privately (see [SECURITY.md](SECURITY.md)).

> **라이선스를 아직 정하지 않았습니다([#1](https://github.com/lsmman/mcp-extensions-kit/issues/1)).** 정하기 전에는 **외부 기여 코드를 병합하지 않습니다.** 이슈, 재현 방법, 설계 의견, 리뷰는 지금도 환영합니다.

## 이슈 고르기

열린 이슈에는 상태 라벨이 하나씩 있습니다.

| 라벨 | 의미 | PR을 올려도 되나요? |
|---|---|---|
| `status:ready` | 범위와 완료 조건이 정해짐 | **예** |
| `status:needs-triage` | 유지관리자가 아직 확인하지 않음 | 아니요. 재현 정보와 의견은 환영합니다 |
| `status:needs-decision` | 유지관리자의 결정이 필요함 | 아니요. 선택지와 근거를 댓글로 남겨 주세요 |
| `status:needs-design` | 구현하기 전에 설계를 합의해야 함 | 아니요. 설계안을 댓글로 남겨 주세요 |
| `status:blocked` | 다른 이슈가 먼저 끝나야 함 | 아니요. 선행 이슈를 도와주세요 |
| `status:later` | 지금 진행하는 로드맵 이후의 작업 | 아니요 |
| `status:tracking` | 계속 확인하거나 안내하는 이슈 | 아니요. 나온 작업은 별도 이슈로 만듭니다 |

- [`good first issue`](https://github.com/lsmman/mcp-extensions-kit/labels/good%20first%20issue): 처음 참여하는 사람에게 맞는 작업입니다. 고칠 파일과 확인 방법이 적혀 있습니다.
- [`help wanted`](https://github.com/lsmman/mcp-extensions-kit/labels/help%20wanted): 특히 도움이 필요한 작업입니다.
- `size:S`는 하루 이내, `size:M`은 며칠, `size:L`은 일주일 이상 걸릴 것으로 예상합니다. `size:L`은 작은 이슈로 나눈 뒤 시작합니다.

## 작업 시작하기

1. 이슈의 댓글, 담당자, 연결된 PR을 확인합니다.
2. `status:ready`이고 담당자가 없으면 **"시작합니다"와 간단한 계획**을 댓글로 남기고 시작합니다. 허락을 기다리지 않아도 됩니다. 유지관리자가 확인하면 담당자로 지정합니다.
3. 여러 명이 댓글을 남겼다면 먼저 남긴 사람이 맡습니다. 함께 작업하고 싶으면 댓글에서 나눌 범위를 정해 주세요.
4. **한 번에 이슈 하나만** 맡아 주세요.
5. 14일 동안 소식이 없으면 유지관리자가 진행 상황을 묻습니다. 그 뒤 7일 동안 답이 없으면 다른 사람이 맡을 수 있습니다. 중간에 그만둬도 괜찮으니 댓글만 남겨 주세요.

이슈가 없는 변경은 먼저 이슈를 만들어 주세요. 오타나 깨진 링크처럼 설명이 필요 없는 수정은 바로 PR을 올려도 됩니다. 아직 정리되지 않은 질문이나 아이디어는 [Discussions](https://github.com/lsmman/mcp-extensions-kit/discussions)에 남겨 주세요.

## 개발 환경

Python 3.11 이상과 [uv](https://docs.astral.sh/uv/)가 필요합니다. 파일 잠금 같은 POSIX 기능을 사용하므로 **macOS와 Linux만 지원합니다.** Windows에서는 WSL을 사용하세요.

```bash
# 쓰기 권한이 없으면 먼저 GitHub에서 저장소를 fork하고, fork한 주소를 사용하세요.
git clone https://github.com/<your-account>/mcp-extensions-kit.git
cd mcp-extensions-kit
uv sync
git switch -c fix/123-short-description

uv run pytest                        # 전체 테스트
uv run pytest tests/test_files.py    # 파일 하나만
uv run ruff check .
```

코드와 테스트 규칙은 [AGENTS.md](AGENTS.md)에 있으며 **사람과 AI에게 똑같이 적용합니다.** 구조는 [아키텍처](docs/architecture.md), 모듈의 동작은 [설계 문서](docs/design.md)를 참고하세요.

## PR 올리기

- **PR 하나에는 이슈 하나만** 다루고, 본문에 `Closes #123`을 적습니다. 관련 없는 정리나 포맷 변경은 넣지 않습니다.
- 동작을 바꿨다면 **수정 전에는 실패하고 수정 후에는 통과하는 테스트**를 추가합니다.
- 공개 API나 동작이 바뀌면 문서도 함께 고칩니다. 설계와 다르게 구현해야 하면 코드를 쓰기 전에 이슈에서 논의합니다.
- 방향을 먼저 확인받고 싶으면 **Draft PR**을 올리세요.
- PR은 하나의 커밋으로 합쳐(squash) 병합합니다. 제목은 `fix: ...`, `feat: ...`, `docs: ...`처럼 무엇이 바뀌는지 알 수 있게 영어로 씁니다.

### 리뷰와 병합

작성자가 아닌 유지관리자 1명의 승인과 CI 통과가 필요합니다. 리뷰에서는 [AGENTS.md의 안전 규칙](AGENTS.md#반드시-지킬-안전-규칙)을 가장 먼저 확인합니다.

유지관리자는 **7일 안에 첫 답변을 하려고 노력합니다.** 보장된 기한은 아니므로, 7일이 지나도 답이 없으면 댓글로 알려 주세요.

### `server.py`를 고칠 때

여러 작업이 `server.py`를 함께 고쳐 충돌하기 쉽습니다. 시작하기 전에 이 파일을 고치는 [열린 PR](https://github.com/lsmman/mcp-extensions-kit/pulls)이 있는지 확인하고, 겹치면 이슈에서 순서를 정해 주세요.

## AI 사용

이 프로젝트의 v0.1도 AI와 함께 만들었으며, AI를 사용해도 됩니다. 대신 다음을 지켜 주세요.

- PR에 AI를 어떻게 사용했는지 **한 줄로 적습니다.**
- 변경 내용을 **직접 이해하고 설명할 수 있어야 합니다.** 리뷰 질문에도 직접 답합니다.
- **실제로 실행한 결과만** 적습니다.
- 사람이 확인하지 않은 이슈, PR, 댓글을 AI가 자동으로 올리게 하지 마세요. 이런 글은 닫을 수 있습니다.

## 보안 문제

취약점은 공개 이슈에 올리지 말고 [SECURITY.md](SECURITY.md)에 있는 방법으로 알려 주세요.

## 유지관리자로 참여하기

역할과 결정 방법은 [GOVERNANCE.md](GOVERNANCE.md)에 있습니다.
