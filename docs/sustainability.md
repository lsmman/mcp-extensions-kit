# 오래 쓰는 라이브러리로 유지하기

이 문서는 **무엇이 프로젝트를 깨뜨릴 수 있는지, 어떻게 빨리 알아챌지, 버그와 불편을 어떻게 해결할지** 설명합니다. 참여 방법은 [기여 안내](../CONTRIBUTING.md)를, 이슈와 PR 관리 방법은 [유지관리자 안내](maintainer-guide.md)를 참고하세요.

아래의 "현재"는 2026-12-01 기준입니다. 이슈 번호가 붙은 작업은 **아직 끝나지 않았습니다.**

## 사용자에게 지킬 것

1. **같은 작업을 두 번 실행하지 않고, 사용자 데이터를 섞지 않습니다.** 확실하지 않으면 실행하지 않고 오류를 냅니다.
2. **업데이트 때문에 데이터나 코드가 예고 없이 깨지지 않게 합니다.** 호환되지 않으면 이유와 해결 방법을 알려 줍니다.
3. **문제가 생기면 사용자가 원인과 다음에 할 일을 알 수 있게 합니다.** 이때 개인정보와 비밀값은 남기지 않습니다.
4. **실제로 시험한 것만 지원한다고 적습니다.**

새 기능보다 이 네 가지를 먼저 해결합니다.

## 무엇이 깨질 수 있나

| 위험 | 현재 확인한 것 | 대비 |
|---|---|---|
| **LangGraph 업데이트** | 비공개 함수 `_interrupt_id`를 사용하고, 내부 `__resume__` 기록을 직접 읽음. 허용 범위는 `<2`이며 지금 최신인 1.2.24에서는 동작함 | 비공개 동작에 의존하는 부분 줄이기 [#69](https://github.com/lsmman/mcp-extensions-kit/issues/69) |
| **사용자가 설치하는 버전** | 사용자는 이 저장소의 `uv.lock`을 쓰지 않음. 최신 버전은 Python 3.13에서, 최저 버전은 3.11에서 테스트를 통과함. **최저 버전은 Python 3.13에서 설치되지 않음** | `pyyaml` 수정 [#67](https://github.com/lsmman/mcp-extensions-kit/issues/67), 정기 테스트 [#68](https://github.com/lsmman/mcp-extensions-kit/issues/68), 직접 쓰는 패키지 [#72](https://github.com/lsmman/mcp-extensions-kit/issues/72) |
| **저장 형식 변경** | DB에 형식 버전이 없음. 구조가 달라도 열리고, 나중에 사용할 때 오류가 남 | 첫 배포 전에 버전 확인 [#70](https://github.com/lsmman/mcp-extensions-kit/issues/70), 이후 데이터 변환 [#30](https://github.com/lsmman/mcp-extensions-kit/issues/30) |
| **MCP SDK와 스펙 변경** | `mcp==2.3.0`으로 고정. SDK에 없는 Tasks, Skills, Files 처리를 직접 구현함 | 변화 추적 [#26](https://github.com/lsmman/mcp-extensions-kit/issues/26), 공식 검사 [#10](https://github.com/lsmman/mcp-extensions-kit/issues/10), 다음 스펙 [#29](https://github.com/lsmman/mcp-extensions-kit/issues/29) |
| **클라이언트마다 다른 동작** | 직접 만든 클라이언트로만 확인함 | 실제 클라이언트 검증 [#9](https://github.com/lsmman/mcp-extensions-kit/issues/9) |
| **공개 API 변경** | 버전 정책과 호환성 검사가 없음 | 버전 정책 [#4](https://github.com/lsmman/mcp-extensions-kit/issues/4), 자동 검사 [#33](https://github.com/lsmman/mcp-extensions-kit/issues/33) |
| **코드가 한 파일에 몰림** | `server.py`가 1,243줄이며 여러 기능이 함께 들어 있음 | 파일 나누기 [#61](https://github.com/lsmman/mcp-extensions-kit/issues/61) |
| **관리할 사람이 부족함** | 저장소 관리자가 한 명뿐임. 그 계정을 쓸 수 없으면 저장소 설정과 배포 권한을 관리하기 어려움 | 두 번째 관리자와 권한 인계 방법 정하기 [#32](https://github.com/lsmman/mcp-extensions-kit/issues/32) |

## 문제를 빨리 알아채기

| 언제 | 확인할 것 | 현재 |
|---|---|---|
| PR마다 | `uv.lock`에 고정한 버전으로 테스트와 ruff | [#59](https://github.com/lsmman/mcp-extensions-kit/pull/59)에서 검토 중 |
| 매주 | `uv.lock` 없이 최저·최신 버전으로 설치하고 테스트 | [#68](https://github.com/lsmman/mcp-extensions-kit/issues/68) |
| SDK·LangGraph 업데이트 | CI와 [버전 업데이트 확인 목록](implementation-basis.md#8-버전을-올릴-때-다시-확인할-것) | 확인 목록 있음. 사람이 직접 확인해야 함 |
| 새 MCP 스펙 초안 | 바뀐 부분과 영향을 받는 코드 | [#26](https://github.com/lsmman/mcp-extensions-kit/issues/26)에서 추적 |
| 배포 전 | 아래의 배포 전 확인 목록 | 배포 준비 중 [#3](https://github.com/lsmman/mcp-extensions-kit/issues/3) |

이 라이브러리는 **사용 정보를 자동으로 수집하지 않습니다.** 사용자가 겪은 문제는 이슈와 Discussions에서 확인합니다.

## 버그 해결하기

```mermaid
flowchart LR
    A[신고] --> B[재현]
    B --> C[실패하는 테스트]
    C --> D[수정과 리뷰]
    D --> E[배포]
    E --> F[신고자에게 안내]
    D --> G[비슷한 문제 확인]
```

1. **영향 줄이기:** 중복 실행, 데이터 노출, 데이터 손상이 의심되면 다른 일보다 먼저 확인합니다. 보안 문제는 [비공개로 신고](../SECURITY.md)받습니다.
2. **재현하기:** 버전과 환경을 확인하고 가장 작은 코드로 재현합니다. 재현하지 못했다고 바로 닫지 않고, 시도한 방법과 더 필요한 정보를 남깁니다.
3. **실패하는 테스트 만들기:** 고치기 전에는 실패하고, 고친 뒤에는 통과해야 합니다.
4. **원인 고치기:** 같은 원인이 다른 기능에도 있는지 확인합니다. 일반 도구, 파일 도구, 그래프 도구, Task는 실행 경로가 다르므로 각각 확인합니다.
5. **알리기:** 고친 버전과, 업데이트할 수 없을 때 쓸 수 있는 임시 방법을 신고자에게 알려 줍니다. 배포 전이라면 고친 커밋을 알려 줍니다.
6. **다시 생기지 않게 하기:** 테스트, 문서, 오류 문구, 설계 중 무엇을 바꿔야 같은 문제를 막을 수 있는지 확인합니다.

### 우선순위

| 우선순위 | 예시 | 대응 |
|---|---|---|
| **가장 먼저** | 중복 실행, 다른 사용자의 데이터 접근, 데이터 손상, 비밀값 노출 | 다른 작업을 멈추고 확인합니다. 필요하면 배포도 멈춥니다 |
| **높음** | 설치나 서버 시작 실패, 주요 기능이 동작하지 않고 피할 방법도 없음 | 다음 배포 전에 고칩니다 |
| **중간** | 일부 상황에서만 실패하거나 피할 방법이 있음 | 우선순위를 정해 고칩니다 |
| **낮음** | 사용에는 문제없는 표시 오류나 작은 개선 | `good first issue`로 만들 수 있는지 확인합니다 |

"가장 먼저"와 "높음"에는 `priority:high`를 붙입니다. "가장 먼저"에 해당하는 이유는 이슈에 적되, 보안 문제는 공개하지 않습니다.

## 불편한 점 해결하기

**오류가 없어도 사용하기 어렵다면 해결할 문제입니다.** [불편한 점 알리기](https://github.com/lsmman/mcp-extensions-kit/issues/new?template=friction.yml)에는 해결 방법을 적지 않아도 됩니다.

1. **무엇을 하려다 어디서 막혔는지** 확인하고 `usability` 라벨을 붙입니다.
2. 비슷한 신고를 한 이슈에 모읍니다. 신고 수만 보지 않고, **얼마나 오래 막혔는지와 피할 방법이 있는지**도 봅니다.
3. 아래 순서대로 해결 방법을 찾습니다. 앞의 방법으로 해결되면 새 옵션을 추가하지 않습니다.
   1. 기본 동작을 더 쉽게 만들기
   2. 오류 문구에 원인과 해결 방법 넣기
   3. 실행할 수 있는 예제나 문서 추가하기
   4. 새 API나 옵션 만들기
4. 가능하면 신고자에게 바꾼 방법을 써 보게 하고, 실제로 해결됐는지 확인합니다.

같은 질문이 두 번 나오면 답변만 하지 말고 **문서나 오류 문구를 고칠 이슈**를 만듭니다.

이미 확인한 불편은 다음과 같습니다.
- **도구 오류의 위치를 찾기 어렵습니다.** 개인정보를 남기지 않으려고 로그에 예외 종류만 남기기 때문입니다([#71](https://github.com/lsmman/mcp-extensions-kit/issues/71)).
- **서버 개발자가 자기 도구를 테스트하려면 HTTP 요청을 직접 만들어야 합니다**([#51](https://github.com/lsmman/mcp-extensions-kit/issues/51)).
- **입력 스키마를 직접 작성해야 합니다**([#52](https://github.com/lsmman/mcp-extensions-kit/issues/52)).

## 안전하게 배포하기

아래 항목을 확인하지 못하면 배포를 미룹니다. 해당하지 않는 항목에는 이유를 적습니다.

- [ ] 지원하는 Python과 OS에서 CI가 통과함
- [ ] 의존성의 최저 버전과 최신 버전에서 테스트가 통과함
- [ ] 빌드한 wheel을 새 환경에 설치해 데모를 실행함
- [ ] 이전 버전의 DB를 열거나, 명확한 이유를 알리며 안전하게 거부함
- [ ] 진행 중인 Task, 질문, 업로드가 있을 때 업데이트하는 방법을 확인함
- [ ] 이전 버전으로 되돌릴 수 있는지 확인함. 되돌릴 수 없다면 업데이트 전에 백업하라고 안내함
- [ ] 공개 API의 변경과 코드를 고치는 방법을 릴리스 노트에 적음
- [ ] 이번 배포를 막는 심각한 문제가 남아 있지 않음

**배포한 버전에 심각한 문제가 있으면** PyPI에서 그 버전을 yank하고, 영향을 받는 버전과 대처 방법을 알린 뒤 고친 새 버전을 배포합니다. yank하면 보통 새로 설치되지 않지만, 정확히 그 버전을 지정한 설치는 막지 못하고 이미 설치한 사용자에게도 영향을 주지 않습니다. 같은 버전 번호는 다시 사용하지 않습니다.

## 매달 돌아보기

매달 한 번, 아래 질문의 답과 다음에 할 일을 [로드맵 이슈](https://github.com/lsmman/mcp-extensions-kit/issues/66)에 짧게 남깁니다. 보안 문제의 자세한 내용은 적지 않습니다.

- 사용자가 가장 오래 막힌 문제는 무엇인가요?
- 고친 문제가 다시 생겼나요? 왜 테스트로 막지 못했나요?
- 첫 답변을 7일 넘게 기다린 이슈나 PR이 있나요?
- 의존성 테스트가 실패한 채로 남아 있나요?
- 한 사람만 할 수 있는 일이 있나요?
- 새 기능보다 먼저 줄여야 할 위험은 무엇인가요?

이슈나 PR의 개수는 목표로 삼지 않습니다. **사용자가 문제없이 설치하고, 사용하고, 업데이트하는지**를 기준으로 판단합니다.

## 지금 먼저 할 일

1. **기본 준비:** 라이선스([#1](https://github.com/lsmman/mcp-extensions-kit/issues/1))와 CI([#2](https://github.com/lsmman/mcp-extensions-kit/issues/2))
2. **첫 배포를 막는 문제:** Python 3.13 설치([#67](https://github.com/lsmman/mcp-extensions-kit/issues/67)), LangGraph 비공개 동작([#69](https://github.com/lsmman/mcp-extensions-kit/issues/69)), DB 형식 버전([#70](https://github.com/lsmman/mcp-extensions-kit/issues/70)), 버전 정책([#4](https://github.com/lsmman/mcp-extensions-kit/issues/4))
3. **실제 사용 확인:** 의존성 정기 테스트([#68](https://github.com/lsmman/mcp-extensions-kit/issues/68)), 실제 클라이언트 검증([#9](https://github.com/lsmman/mcp-extensions-kit/issues/9))
4. **개발자의 불편 줄이기:** 도구 오류 원인 찾기([#71](https://github.com/lsmman/mcp-extensions-kit/issues/71)), 테스트 도구([#51](https://github.com/lsmman/mcp-extensions-kit/issues/51))
