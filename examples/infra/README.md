# Mock infrastructure change

Run this example from the repository root on Linux or macOS. It applies a fixed change plan to a local SQLite ledger and serves MCP on loopback. The ledger starts with `cache-old`; the uploaded plan creates `sandbox-plus` for 12 credits per month and removes `cache-old`.

```sh
uv sync --locked
export INFRA_DATA_DIR="$(mktemp -d)"
export INFRA_KEY="$(uv run --locked python -c 'import secrets; print(secrets.token_hex(32))')"
uv run --locked python -m examples.infra.server
```

Connect an MCP client that supports Skills, Files, Tasks, and form elicitation to `http://127.0.0.1:8765/mcp`. Set `INFRA_PORT` before starting the server to use a different port. Keep the key and data directory the same when restarting a pending task.

1. Find `review-infra-change` in the Skills list, read its `SKILL.md` resource, and compare its size and SHA-256 with the listing.
2. Upload [the example plan](fixtures/change-plan.json) as `application/json` to `import_plan`. Upon `upload_required`, use the returned URL and headers to PUT the file and repeat the call with the returned `requestState`. The completed response contains a `plan_id` and both planned operations.
3. Call `apply_plan` with the `plan_id`. Use the Task ID to retrieve each pending form. The cost form shows the model summary and the removal target as read from the mock ledger. Review them and submit `{"approve_cost": true}` with action `accept` to approve 12 credits per month.
4. Type `cache-old` in the next form using `{"service_name": "cache-old"}`. The task offers one retry for an incorrect name. A second mismatch returns `name_mismatch`. Declining either form or cancelling the task at the name prompt leaves the original service in place.
5. After both approvals, the completed task returns a `receipt_id`. Call `export_receipt`, download `receipt.csv`, and compare the bytes and SHA-256 with the download metadata.

```csv
kind,service,credits
create,sandbox-plus,12
remove,cache-old,0
```

`infra-v1` lets saved tasks resume with the same graph. Change the version when a graph change is incompatible with tasks already in progress.

The example uses an in-process fake chat model. To supply a real model, pass an existing `BaseChatModel` instance as `create_server(keys=keys, data_dir=data_dir, port=8765, model=model)`.

```sh
uv run --locked pytest tests/test_infra_example.py
```
