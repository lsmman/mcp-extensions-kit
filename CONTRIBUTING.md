# 기여 안내

참여해 주셔서 감사합니다. 코드뿐 아니라 **재현 가능한 버그 신고, 실제 사용 사례, 설계 의견, 리뷰**도 중요한 기여입니다.

### English summary

- **To start:** pick an unassigned [`status:ready`](https://github.com/lsmman/mcp-extensions-kit/labels/status%3Aready) issue, check for linked PRs, comment with a short plan, and start. Work on one issue at a time and write `Closes #123` in your PR.
- **Other statuses aren't ready for PRs:** `needs-triage` (not reviewed yet), `needs-decision` (a maintainer must decide), `needs-design` (agree on a design first), `blocked` (another issue comes first), `later` (after the current roadmap) and `tracking` (ongoing tracking or a guide).
- **To merge:** a PR needs approval from a maintainer other than its author, and CI must pass. [GOVERNANCE.md](GOVERNANCE.md) covers the owner's exception and AI reviews. If behavior changes, add a test that fails without your change and passes with it.
- **Security rules:** never put tokens, signed URLs, `requestState`, file contents or exception messages in responses or logs. Finish all checks and approvals before causing side effects, and never mix users' data.
- **AI use:** you can use AI, and you don't need to disclose it. Make sure you understand the change, and report only checks you actually ran. A person must review AI-written issues, PRs and comments before they're posted, except for work the owner has delegated.
- **Language:** issues, PRs, code and code comments can be in English. `README.md` is in English and `README.ko.md` is in Korean, so update both when you change the content. The other docs are mainly in Korean; if you can't write Korean, describe the change in English in your PR and a maintainer will update the docs.
- **License:** this project uses the [Apache License 2.0](LICENSE). Unless you say otherwise, contributions you intentionally submit are under the same license (section 5). Only submit work you have the right to contribute. If it includes code from elsewhere, give its source and license in the PR.
- **Vulnerabilities:** [report them privately](SECURITY.md), never in a public issue.

## 어떻게 참여할까요?

| 하고 싶은 일 | 방법 |
|---|---|
| 버그를 알리고 싶어요 | [버그 신고](https://github.com/lsmman/mcp-extensions-kit/issues/new?template=bug.yml) |
| 쓰기 불편하거나 헷갈려요 | [불편한 점 알리기](https://github.com/lsmman/mcp-extensions-kit/issues/new?template=friction.yml). 해결 방법은 몰라도 됩니다 |
| 필요한 기능이 있어요 | [기능 제안](https://github.com/lsmman/mcp-extensions-kit/issues/new?template=feature.yml) |
| 사용 방법이 궁금해요 | [Discussions](https://github.com/lsmman/mcp-extensions-kit/discussions) |
| 코드나 문서를 고치고 싶어요 | 아래의 [이슈 고르기](#이슈-고르기) |
| 취약점을 찾았어요 | [비공개로 신고](SECURITY.md) |

**코드를 쓰지 않아도 도울 수 있습니다.** 다른 사람의 버그를 재현하거나, 실제 MCP 클라이언트로 시험하거나, 문서대로 따라 하다 막힌 곳을 알려 주세요. 시험한 환경과 결과를 함께 적어 주시면 큰 도움이 됩니다.

### 좋은 버그 신고

1. 열린 이슈와 닫힌 이슈에서 같은 문제가 있는지 찾아봅니다. 있다면 새로 알게 된 환경이나 재현 방법을 댓글로 남깁니다.
2. 가능하면 최신 `main`에서도 문제가 생기는지 확인합니다.
3. 문제와 관련 없는 코드를 빼고 **가장 작은 재현 코드**를 만듭니다.
4. **실제 결과와 기대한 결과**, 버전과 환경을 적습니다.
5. 토큰, 키, `requestState`, 파일 주소, 사용자 데이터를 지웁니다.

재현 코드를 만들지 못했다면 시도한 과정을 알려 주세요. 신고한 뒤의 과정은 [버그 해결하기](docs/sustainability.md#버그-해결하기)에서 볼 수 있습니다.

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

이슈가 없는 변경은 먼저 이슈를 만들어 주세요. 오타나 깨진 링크처럼 이슈가 필요 없는 수정은 바로 PR을 올려도 됩니다. 아직 정리되지 않은 질문이나 아이디어는 [Discussions](https://github.com/lsmman/mcp-extensions-kit/discussions)에 남겨 주세요.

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
- 공개 API나 동작이 바뀌면 문서도 함께 고칩니다. README를 바꿀 때는 `README.md`(영어)와 `README.ko.md`(한국어)를 모두 고칩니다. 설계와 다르게 구현해야 하면 코드를 쓰기 전에 이슈에서 논의합니다.
- 방향을 먼저 확인받고 싶으면 **Draft PR**을 올리세요.
- PR은 하나의 커밋으로 합쳐(squash) 병합합니다. 제목은 `fix: ...`, `feat: ...`, `docs: ...`처럼 무엇이 바뀌는지 알 수 있게 영어로 씁니다.

### 오래 유지할 수 있는 변경인지 확인하기

해당하는 항목을 확인하고, 사용자에게 영향이 있으면 PR에 적어 주세요.

- **다른 실행 경로:** 일반 도구, 파일 도구, 그래프 도구, Task에도 같은 문제가 있나요?
- **기존 데이터:** 이전 버전에서 만든 DB, 진행 중인 Task, 답을 기다리는 질문에 영향이 있나요?
- **기존 코드:** 사용자가 자기 코드를 고쳐야 하나요? 그렇다면 고치는 방법도 적습니다.
- **의존성:** 다른 라이브러리의 비공개 함수나 내부 데이터 형식을 새로 사용하나요? 그렇다면 먼저 이슈에서 논의합니다.
- **오류:** 사용자가 원인과 해결 방법을 알 수 있나요? 개인정보나 비밀값이 나오지는 않나요?

판단 기준은 [라이브러리 설계 원칙](docs/principles.md)에, 프로젝트의 위험과 대비 방법은 [오래 쓰는 라이브러리로 유지하기](docs/sustainability.md)에 있습니다.

### 리뷰와 병합

작성자가 아닌 유지관리자 1명의 승인과 CI 통과가 필요합니다. 소유자의 예외와 AI 리뷰는 [병합 규칙](GOVERNANCE.md#병합-규칙)에 있습니다. 리뷰에서는 [AGENTS.md의 안전 규칙](AGENTS.md#반드시-지킬-안전-규칙)을 가장 먼저 확인합니다.

유지관리자는 **7일 안에 첫 답변을 하려고 노력합니다.** 보장된 기한은 아니므로, 7일이 지나도 답이 없으면 댓글로 알려 주세요.

### `server.py`를 고칠 때

여러 작업이 `server.py`를 함께 고쳐 충돌하기 쉽습니다. 시작하기 전에 이 파일을 고치는 [열린 PR](https://github.com/lsmman/mcp-extensions-kit/pulls)이 있는지 확인하고, 겹치면 이슈에서 순서를 정해 주세요.

## AI 사용

이 프로젝트의 v0.1도 AI와 함께 만들었습니다. AI를 사용해도 되고, **사용했다고 밝히지 않아도 됩니다.** 대신 다음을 지켜 주세요.

- 변경 내용을 **직접 이해하고 설명할 수 있어야 합니다.** 리뷰 질문에도 직접 답합니다.
- **실제로 실행한 결과만** 적습니다.
- 사람이 확인하지 않은 이슈, PR, 댓글을 AI가 자동으로 올리게 하지 마세요. 이런 글은 닫을 수 있습니다. **소유자가 AI에게 맡긴 일은 예외입니다.**

## 기여의 라이선스

이 프로젝트는 [Apache License 2.0](LICENSE)을 사용합니다. 따로 밝히지 않으면 기여한 내용에도 **같은 라이선스가 적용됩니다**(제5조).

- 직접 만들었거나 **기여할 권리가 있는 내용만** 제출해 주세요. 회사 업무나 계약과 관련이 있다면 먼저 허락을 확인합니다.
- 다른 곳의 코드를 사용했다면 PR에 **출처와 라이선스**를 적습니다. AI로 만든 코드도 마찬가지입니다.

## 보안 문제

취약점은 공개 이슈에 올리지 말고 [SECURITY.md](SECURITY.md)에 있는 방법으로 알려 주세요.

## 유지관리자로 참여하기

역할과 결정 방법은 [GOVERNANCE.md](GOVERNANCE.md)에 있습니다.
