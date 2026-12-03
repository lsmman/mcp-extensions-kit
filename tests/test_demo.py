import hashlib
import json
import runpy
from pathlib import Path

import httpx
import pytest

DEMO_CLIENT = Path(__file__).resolve().parents[1] / "examples" / "demo_client.py"
FILES = "io.modelcontextprotocol/files"


@pytest.mark.parametrize(
    ("target", "field"),
    [
        (None, None),
        ("skill", "size"),
        ("skill", "digest"),
        ("download", "size"),
        ("download", "digest"),
    ],
)
def test_demo_exit_status(monkeypatch, capsys, target, field):
    resource_uri = "skill://example/SKILL.md"
    skill = {
        "uri": resource_uri,
        "size": len(b"example"),
        "digest": "sha256:" + hashlib.sha256(b"example").hexdigest(),
    }
    download = {
        "url": "http://demo.test/download",
        "size": len(b"hello"),
        "digest": {"value": "LPJNul-wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ"},
    }
    if target == "skill" and field == "digest":
        skill["digest"] = "sha256:" + "0" * 64
    elif target == "download" and field == "digest":
        download["digest"]["value"] = "A" * 43
    elif field == "size":
        metadata = skill if target == "skill" else download
        metadata["size"] += 1

    question = {"inputRequests": {"confirm": {"params": {"message": "Continue?"}}}}
    responses = {
        "server/discover": iter([{"capabilities": {"extensions": {}}}]),
        "skills/list": iter([{"skills": [{"resources": [skill]}]}]),
        "resources/read": iter([{"contents": [{"text": "example"}]}]),
        "tools/call": iter(
            [
                {"requestState": "elicitation", **question},
                {"content": [{"text": "Deleted alpha."}]},
                {"error": {"code": -32602}},
                {
                    "resultType": "upload_required",
                    "requestState": "upload",
                    "uploads": [
                        {"url": "http://demo.test/upload", "headers": {}},
                    ],
                },
                {
                    "content": [{"text": "The file has 2 data rows."}],
                    "_meta": {FILES: {"downloads": [download]}},
                },
                {"taskId": "task", "status": "working"},
            ]
        ),
        "tasks/get": iter(
            [
                {"status": "input_required", **question},
                {"status": "completed", "result": {"structuredContent": {"approved": True}}},
            ]
        ),
        "tasks/update": iter([{}]),
    }

    def respond(request):
        if request.method == "PUT":
            return httpx.Response(201)
        if request.method == "GET":
            return httpx.Response(200, content=b"hello")
        body = json.loads(request.content)
        payload = next(responses[body["method"]])
        return httpx.Response(200, json=payload if "error" in payload else {"result": payload})

    client_class = httpx.Client
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(transport=transport, **kwargs))
    with client_class(transport=transport) as download_client:
        monkeypatch.setattr(httpx, "get", download_client.get)
        status = 0
        try:
            runpy.run_path(str(DEMO_CLIENT), run_name="__main__")
        except SystemExit as exc:
            status = exc.code

    assert status == (0 if target is None else 1)
    output = capsys.readouterr().out
    assert f"size and digest match: {target != 'skill'}" in output
    assert f"download matches size and digest: {target != 'download'}" in output
    assert "status: completed" in output
