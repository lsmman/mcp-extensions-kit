# 배정표 모의 발행

루프백 서버에서 가상 배정표를 검토하고 모의 발행 명세를 로컬 SQLite 대장에 기록하는 예제입니다.
기본 모델은 오프라인에서 실행되며 외부 자격 증명이 필요하지 않습니다.

```bash
uv sync --locked
export DOCS_DATA_DIR="$(mktemp -d)"
export DOCS_KEY="$(uv run --locked python -c 'import secrets; print(secrets.token_hex(32))')"
export DOCS_PORT=8765
uv run --locked python -m examples.docs.server
```

MCP HTTP 클라이언트로 `http://127.0.0.1:8765/mcp`에 연결하고 Skills, Tasks,
파일 업로드와 다운로드, 폼을 선언합니다. 응답 모델 등록과 호출 방법은
[SDK 테스트](../../tests/test_docs_example.py)를 참고하세요.

1. `skills/list`와 `resources/read`로 `review-allocation` 스킬을 읽습니다.
   `import_allocation`으로 [allocation.csv](fixtures/allocation.csv)를 올립니다.
   CSV 열은 `holder_id,units`이며 행은 `H-01,40`과 `H-02,60`입니다.
2. 받은 `document_id`로 `issue_allocation` 작업을 시작합니다.
   설명 `The total is 40 + 60 = 100 units.`와
   “H-01에 40단위, H-02에 60단위, 총 100단위를 모의 발행할까요?”라는 질문을 확인합니다.
3. 원본과 수량을 대조하고 발행하려면 `issue: true`를 제출합니다.
   거절하거나 `false`를 제출하거나 대기 중에 취소하면 대장에 기록되지 않습니다.
   승인 후 완료된 작업에서 받은 `statement_id`를 `export_statement`에 보냅니다.
   `statement.csv`를 내려받아 다이제스트를 대조합니다. 열은 `holder_id,issued_units`이며
   행은 `H-01,40`과 `H-02,60`입니다.

대장은 문서 ID마다 한 번만 발행합니다. 대기 중인 작업을 재개할 때는 재시작 전과 동일한 키와 데이터
디렉터리를 사용합니다. `docs-v1`은 저장된 작업을 같은 그래프로 재개하기 위한 버전이며, 진행 중인
작업과 호환되지 않는 변경을 하면 이 값을 바꿉니다.

애플리케이션에서 모델을 바꾸려면 설정한 `BaseChatModel` 구현을
`create_server(keys=keys, data_dir=data_dir, port=8765, model=chat_model)`에 넘깁니다.
모델에 필요한 설정과 자격 증명은 호출하는 애플리케이션에서 관리합니다.

```bash
uv run --locked pytest tests/test_docs_example.py
uv run --locked ruff check examples/docs tests/test_docs_example.py
```

[English](README.md) · [연동 기록](FRICTION.md)
