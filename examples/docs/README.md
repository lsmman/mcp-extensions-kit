# Mock allocation issuance

This loopback example reviews synthetic quantities and writes mock statements to a local
SQLite ledger. The demo uses an offline model and requires no external credentials.

```bash
uv sync --locked
export DOCS_DATA_DIR="$(mktemp -d)"
export DOCS_KEY="$(uv run --locked python -c 'import secrets; print(secrets.token_hex(32))')"
export DOCS_PORT=8765
uv run --locked python -m examples.docs.server
```

Connect an MCP HTTP client to `http://127.0.0.1:8765/mcp` and enable Skills, Tasks, file
uploads and downloads, and form elicitation. The [SDK test](../../tests/test_docs_example.py)
shows how to declare these capabilities and handle the claimed tool results.

1. Read `review-allocation` using `skills/list` and `resources/read`. Upload
   [allocation.csv](fixtures/allocation.csv) with `import_allocation`. It contains
   `holder_id,units` and the rows `H-01,40` and `H-02,60`.
2. Start `issue_allocation` with the returned `document_id`. Wait for the form showing the
   saved explanation `The total is 40 + 60 = 100 units.` and the question
   “H-01에 40단위, H-02에 60단위, 총 100단위를 모의 발행할까요?”
3. Compare the quantities with the input and approve by submitting `issue: true`. A refusal,
   a false value, or cancellation while waiting leaves the ledger empty. For an approval, wait
   for completion and pass the returned `statement_id` to `export_statement`.
   Download `statement.csv` and verify its digest. Its header is `holder_id,issued_units`
   and its rows are `H-01,40` and `H-02,60`.

The ledger prevents duplicate issuance for the same document ID. Keep the same key and data
directory when restarting the server to resume a pending task. `docs-v1` identifies
the graph used to resume stored tasks. Change it when making a change incompatible with tasks
already in progress.

To inject a model from an application, pass a configured `BaseChatModel` implementation to
`create_server(keys=keys, data_dir=data_dir, port=8765, model=chat_model)`. The application
provides any configuration and credentials needed by that model.

```bash
uv run --locked pytest tests/test_docs_example.py
uv run --locked ruff check examples/docs tests/test_docs_example.py
```

[한국어](README.ko.md) · [Integration notes](FRICTION.md)
