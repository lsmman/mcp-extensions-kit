# 유지관리자 안내

버그와 불편을 해결하는 순서, 배포 전 확인 목록, 매달 할 일은 [오래 쓰는 라이브러리로 유지하기](sustainability.md)에 있습니다. 기여자는 [기여 안내](../CONTRIBUTING.md)를, 결정 방법은 [운영 방식](../GOVERNANCE.md)을 참고하세요.

## 새 이슈 분류하기

1. **보안 문제라면** 공개된 곳에서 재현하거나 자세히 논의하지 않고, [비공개 신고](../SECURITY.md)로 안내합니다. 민감한 내용이 있으면 바로 가립니다.
2. 같은 이슈가 있으면 연결하고 닫습니다. 새로운 재현 정보는 기존 이슈에 옮깁니다.
3. 버그라면 직접 재현합니다. 정보가 부족하면 **필요한 내용을 구체적으로 묻고** `status:needs-triage`를 유지합니다.
4. `area:*`, `priority:*`, `size:*`와 **상태 라벨 하나**를 붙입니다. `status:later`와 `status:tracking`에는 `size:*`를 붙이지 않아도 됩니다.
5. 먼저 끝나야 하는 이슈가 있으면 GitHub의 **Blocked by**에 등록하고 `status:blocked`를 붙입니다.

### `status:ready`로 바꾸기 전에

- [ ] 배경과 완료 조건만 읽고도 작업을 시작할 수 있음
- [ ] 공개 API, 저장 형식, 보안 동작, 의존성에 대해 더 결정할 것이 없음
- [ ] 먼저 끝나야 하는 이슈가 없음
- [ ] `size:S` 또는 `size:M`임. `size:L`은 하위 이슈로 나눔

`good first issue`는 여기에 더해 **고칠 파일과 테스트 방법이 적혀 있고**, 인증·암호화·데이터 삭제·동시 실행을 다루지 않아야 합니다.

## 담당자 관리

- `status:ready`에 "시작합니다" 댓글이 달리면 먼저 남긴 사람을 담당자로 지정합니다.
- GitHub에서 담당자로 지정할 수 있도록, 기여자가 먼저 이슈에 댓글을 남겨야 합니다.
- 14일 동안 소식이 없으면 진행 상황을 묻고, 7일 더 답이 없으면 담당자를 해제합니다. 진행 중인 PR이 있으면 먼저 작성자와 상의합니다.
- 담당자와 연결된 PR을 보면 진행 중인지 알 수 있으므로, 별도의 진행 중 라벨은 사용하지 않습니다.

## PR 검토하기

1. 이슈의 완료 조건을 충족하는지 확인합니다.
2. [안전 규칙](../AGENTS.md#반드시-지킬-안전-규칙)을 확인합니다. 특히 **실행 전 검증, 중복 실행, 사용자 분리, 비밀값 노출**을 봅니다.
3. 새 테스트가 수정 전 코드에서 실패하는지 확인합니다. CI 통과만으로 판단하지 않습니다.
4. 외부 기여자의 PR이면 **CI 실행을 승인하기 전에** 워크플로와 실행 스크립트가 바뀌었는지 확인합니다.
5. AI가 리뷰한다면 [병합 규칙](../GOVERNANCE.md#병합-규칙)을 따릅니다. AI가 쓴 리뷰라는 점과 확인한 내용을 적습니다.
6. PR 제목을 정리하고 변경 종류에 맞는 라벨을 붙인 뒤 squash로 병합합니다. 이 라벨은 릴리스 노트를 분류할 때 사용합니다.

| PR 라벨 | 변경 종류 |
|---|---|
| `breaking change` | 사용자가 코드를 고쳐야 하는 변경 |
| `security` | 보안 수정 |
| `enhancement` | 새 기능 또는 개선 |
| `usability` | 사용하기 쉽게 고친 변경 |
| `bug` | 버그 수정 |
| `documentation` | 문서 |
| `dependencies` | 의존성 업데이트 |
| `ignore for release` | 릴리스 노트에 넣지 않는 변경 |

**라이선스를 정할 때까지([#1](https://github.com/lsmman/mcp-extensions-kit/issues/1)) 외부 기여 코드는 병합하지 않습니다.**

## 매주 확인할 것

- [ ] [`status:needs-triage`](https://github.com/lsmman/mcp-extensions-kit/labels/status%3Aneeds-triage)와 [상태 라벨이 없는 이슈](https://github.com/lsmman/mcp-extensions-kit/issues?q=is%3Aissue%20is%3Aopen%20-label%3Astatus%3Aready%20-label%3Astatus%3Aneeds-triage%20-label%3Astatus%3Aneeds-decision%20-label%3Astatus%3Aneeds-design%20-label%3Astatus%3Ablocked%20-label%3Astatus%3Alater%20-label%3Astatus%3Atracking)를 분류합니다.
- [ ] [리뷰를 기다리는 PR](https://github.com/lsmman/mcp-extensions-kit/pulls?q=is%3Apr%20is%3Aopen%20draft%3Afalse%20review%3Anone)에 답합니다.
- [ ] 오랫동안 진행되지 않은 이슈의 담당자에게 확인합니다.
- [ ] 선행 작업이 끝난 `status:blocked` 이슈의 상태를 바꿉니다.
- [ ] 라이선스를 정한 뒤에는 담당자가 없는 `good first issue`가 3개 이상인지 확인합니다. 부족하면 **실제로 필요한 작은 작업**을 찾아 추가합니다.
- [ ] 비공개 보안 신고와 Dependabot 알림을 확인합니다.

## 의존성 업데이트

**`mcp`와 LangGraph 업데이트는 CI만 보고 병합하지 않습니다.** `mcp`는 `task`와 `upload_required`의 HTTP 응답을, LangGraph는 질문 ID와 재개 동작을 확인합니다. 확인할 항목은 [구현 근거](implementation-basis.md#8-버전을-올릴-때-다시-확인할-것)에 있습니다.
