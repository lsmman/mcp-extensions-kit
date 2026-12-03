# 모의 인프라 변경

Linux 또는 macOS에서 저장소 루트에서 실행하세요. 이 예제는 고정된 변경 계획을 로컬 SQLite 장부에 적용하고 루프백에서 MCP 서버를 실행합니다. 초기 서비스는 `cache-old`입니다. 업로드할 계획에는 월 12크레딧에 `sandbox-plus`를 생성하고 `cache-old`를 제거하는 두 작업이 있습니다.

```sh
uv sync --locked
export INFRA_DATA_DIR="$(mktemp -d)"
export INFRA_KEY="$(uv run --locked python -c 'import secrets; print(secrets.token_hex(32))')"
uv run --locked python -m examples.infra.server
```

Skills, Files, Tasks, 폼 질문을 지원하는 MCP 클라이언트를 `http://127.0.0.1:8765/mcp`에 연결하세요. 다른 포트를 사용하려면 실행 전에 `INFRA_PORT`를 설정하세요. 진행 중인 작업을 재시작할 때는 같은 키와 데이터 디렉터리를 사용하세요.

1. Skills 목록에서 `review-infra-change`를 찾아 `SKILL.md` 리소스를 읽고, 크기와 SHA-256을 목록의 값과 대조하세요.
2. [예제 계획](fixtures/change-plan.json)을 `application/json` 파일로 `import_plan`에 전달하세요. `upload_required` 응답의 주소와 헤더로 파일을 PUT한 뒤, 받은 `requestState`를 넣어 다시 호출하세요. 완료 응답에서 `plan_id`와 두 작업의 내용을 확인하세요.
3. `plan_id`로 `apply_plan`을 호출하세요. Task ID로 조회하여 대기 중인 폼을 읽으세요. 비용 확인 폼에는 모델 요약과 저장된 계획의 생성·제거 대상 이름이 표시됩니다. 내용을 확인한 뒤 월 12크레딧에 동의하면 `accept`와 함께 `{"approve_cost": true}`를 보내세요.
4. 다음 폼에서 `{"service_name": "cache-old"}`를 입력하세요. 이름이 다르면 한 번 더 입력할 수 있습니다. 두 번 틀리면 `name_mismatch`가 반환됩니다. 어느 폼에서든 거절하거나 이름 질문에서 작업을 취소하면 원래 서비스가 유지됩니다.
5. 두 확인을 마치면 완료된 작업에서 `receipt_id`를 반환합니다. `export_receipt`를 호출하여 `receipt.csv`를 받고, 파일의 크기와 SHA-256을 다운로드 정보와 대조하세요.

```csv
kind,service,credits
create,sandbox-plus,12
remove,cache-old,0
```

`infra-v1`은 저장된 작업을 같은 그래프로 재개하기 위한 버전입니다. 진행 중인 작업과 호환되지 않는 변경을 하면 이 값을 바꾸세요.

예제는 프로세스 내부의 모의 채팅 모델을 사용합니다. 실제 모델을 전달하려면 구성한 `BaseChatModel` 인스턴스를 `create_server(keys=keys, data_dir=data_dir, port=8765, model=model)`에 넘기세요.

```sh
uv run --locked pytest tests/test_infra_example.py
```
