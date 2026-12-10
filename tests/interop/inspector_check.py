"""Run the MCP Inspector CLI against kit servers and check what a real client sees.

Needs Node.js and the Inspector pinned in tests/interop/inspector (install it once):

    npm ci --ignore-scripts --prefix tests/interop/inspector
    uv run --locked python tests/interop/inspector_check.py

It starts the demo server, the three example servers and tests/interop/plain_server.py with 53
generated skills, and runs `inspector --cli` against each one with protocol 2026-07-28. It checks
skills with `skills/list --verify` (conformance, size and SHA-256 of every file), lists and calls
tools, and runs task tools as tasks. A small proxy in front of each server records the requests,
so the check can see that a task tool returned a task and the Inspector polled it with tasks/get.

The Inspector CLI declares no elicitation support and cannot upload files, so the check expects
tools that ask the user or need a file to fail, and prints how they fail. Exits 1 if any check fails.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from mcpfs_check import ROOT, Checker, free_port, make_skills, source_files, stop, wait_for_port

INSPECTOR = ROOT / "tests" / "interop" / "inspector" / "node_modules" / ".bin" / "mcp-inspector"
# The server answers a tool that asks the user this when the client declares no elicitation support.
NO_ELICITATION = -32021
# The Inspector cannot attach a file, so the required file argument is missing.
NO_FILE = "Invalid arguments at /."


@dataclass
class Server:
    name: str
    command: list[str]
    env: dict[str, str]
    port: int
    skills_dir: Path
    # Tools that finish in one call: name -> list of (arguments, expected result fields).
    plain: dict[str, list[tuple[dict, dict]]] = field(default_factory=dict)
    # Task tools: name -> (arguments, expected structuredContent).
    tasks: dict[str, tuple[dict, dict]] = field(default_factory=dict)
    # Tools that ask the user: name -> arguments.
    elicit: dict[str, dict] = field(default_factory=dict)
    # Tools that need an uploaded file.
    upload: list[str] = field(default_factory=list)


def servers(work: Path) -> list[Server]:
    result = []
    port = free_port()
    result.append(
        Server(
            "demo",
            [sys.executable, "examples/demo_server.py"],
            {"DEMO_PORT": str(port)},
            port,
            ROOT / "examples" / "skills",
            elicit={"delete_project": {"name": "alpha"}, "plan_article": {"topic": "MCP"}},
            upload=["summarize_csv"],
        )
    )
    for name, upload, export, export_field, task, task_field, outcome in [
        ("infra", "import_plan", "export_receipt", "receipt_id", "apply_plan", "plan_id", "plan_not_found"),
        (
            "docs",
            "import_allocation",
            "export_statement",
            "statement_id",
            "issue_allocation",
            "document_id",
            "document_not_found",
        ),
        (
            "research",
            "import_accounts",
            "export_report",
            "report_id",
            "research_accounts",
            "list_id",
            "list_not_found",
        ),
    ]:
        port = free_port()
        data = work / f"{name}-data"
        data.mkdir()
        prefix = name.upper()
        result.append(
            Server(
                name,
                [sys.executable, "-m", f"examples.{name}.server"],
                {
                    f"{prefix}_PORT": str(port),
                    f"{prefix}_KEY": os.urandom(32).hex(),
                    f"{prefix}_DATA_DIR": str(data),
                },
                port,
                ROOT / "examples" / name / "skills",
                # Without an earlier upload, an unknown ID is the only input these tools can get.
                plain={export: [({export_field: "missing"}, {"isError": True})]},
                tasks={task: ({task_field: "missing"}, {"outcome": outcome})},
                upload=[upload],
            )
        )
    skills_dir = work / "plain-skills"
    make_skills(skills_dir)
    port = free_port()
    result.append(
        Server(
            "plain",
            [sys.executable, "tests/interop/plain_server.py"],
            {"PLAIN_PORT": str(port), "PLAIN_SKILLS_DIR": str(skills_dir)},
            port,
            skills_dir,
            plain={
                "greet": [
                    ({"name": "Ada"}, {"content": [{"type": "text", "text": "Hello, Ada!"}]}),
                    (
                        {"name": "007", "times": 2, "loud": True},
                        {"content": [{"type": "text", "text": "HELLO, 007!\nHELLO, 007!"}]},
                    ),
                ],
                "add": [({"a": 2, "b": 3.5}, {"structuredContent": {"sum": 5.5}})],
            },
        )
    )
    return result


class Recorder:
    """Forward requests to the server and keep each JSON-RPC request with its reply."""

    def __init__(self, upstream: str) -> None:
        self.upstream = upstream
        self.exchanges: list[tuple[dict, dict]] = []
        recorder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.forward()

            def do_GET(self) -> None:
                self.forward()

            def do_DELETE(self) -> None:
                self.forward()

            def forward(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))) or None
                headers = {
                    k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")
                }
                request = urllib.request.Request(
                    recorder.upstream, data=body, method=self.command, headers=headers
                )
                try:
                    reply = urllib.request.urlopen(request, timeout=60)
                except urllib.error.HTTPError as error:
                    reply = error
                data = reply.read()
                if body:
                    recorder.record(body, data)
                self.send_response(reply.status)
                for key, value in reply.headers.items():
                    if key.lower() not in ("content-length", "transfer-encoding", "connection"):
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def record(self, body: bytes, data: bytes) -> None:
        try:
            request = json.loads(body)
        except ValueError:
            return
        replies = []
        for line in data.decode(errors="replace").splitlines() or [""]:
            text = line.removeprefix("data:").strip() if line.startswith("data:") else line
            try:
                replies.append(json.loads(text))
            except ValueError:
                pass
        if not replies:
            try:
                replies.append(json.loads(data))
            except ValueError:
                return
        for reply in replies:
            if isinstance(reply, dict) and reply.get("id") == request.get("id"):
                self.exchanges.append((request, reply))

    def calls(self, method: str) -> list[tuple[dict, dict]]:
        return [(req, reply) for req, reply in self.exchanges if req.get("method") == method]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def inspector(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    argv = [str(INSPECTOR), "--cli", url, "--protocol-era", "modern", "--format", "json", *args]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def call(url: str, tool: str, arguments: dict) -> subprocess.CompletedProcess[str]:
    return inspector(
        url, "--method", "tools/call", "--tool-name", tool, "--tool-args-json", json.dumps(arguments)
    )


def check_server(c: Checker, server: Server, proxy: Recorder) -> None:
    url = proxy.url
    check_skills(c, server, url)
    discover = proxy.calls("server/discover")
    meta = discover[0][0].get("params", {}).get("_meta", {}) if discover else {}
    print(f"  client: {json.dumps(meta.get('io.modelcontextprotocol/clientInfo'))}")
    print(f"  client capabilities: {json.dumps(meta.get('io.modelcontextprotocol/clientCapabilities'))}")
    c.check(meta.get("io.modelcontextprotocol/protocolVersion") == "2026-07-28", "speaks protocol 2026-07-28")
    check_tools(c, server, url, proxy)


def check_skills(c: Checker, server: Server, url: str) -> None:
    expected = source_files(server.skills_dir)
    skills = sum(rel.endswith("/SKILL.md") for rel in expected)
    done = inspector(url, "--method", "skills/list", "--verify")
    reports = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    ok = done.returncode == 0 and len(reports) == skills and all(r.get("ok") for r in reports)
    detail = f"exit {done.returncode}, {len(reports)} reports, stderr {done.stderr.strip()[:500]!r}"
    c.check(ok, f"skills/list --verify passes for {skills} skills", detail)
    checked = {
        f["uri"].removeprefix("skill://")
        for r in reports
        for f in r.get("files", [])
        if f["status"] == "verified"
    }
    c.check(checked == set(expected), f"--verify checks the digest of all {len(expected)} files")


def result_of(done: subprocess.CompletedProcess[str]) -> dict:
    try:
        return json.loads(done.stdout.splitlines()[0]).get("result", {})
    except (IndexError, ValueError, AttributeError):
        return {}


def check_tools(c: Checker, server: Server, url: str, proxy: Recorder) -> None:
    listed = result_of(inspector(url, "--method", "tools/list"))
    tools = sorted(tool["name"] for tool in listed.get("tools", []))
    print(f"  tools: {' '.join(tools)}")
    expected = set(server.plain) | set(server.tasks) | set(server.elicit) | set(server.upload)
    c.check(set(tools) == expected, "tools/list lists every tool", f"expected {sorted(expected)}")

    for tool, cases in server.plain.items():
        for arguments, fields in cases:
            done = call(url, tool, arguments)
            got = result_of(done)
            ok = all(got.get(key) == value for key, value in fields.items())
            c.check(
                ok, f"{tool} {json.dumps(arguments)}", f"exit {done.returncode}, {done.stdout.strip()[:300]}"
            )

    for tool, (arguments, structured) in server.tasks.items():
        before = len(proxy.exchanges)
        done = call(url, tool, arguments)
        got = result_of(done)
        c.check(
            done.returncode == 0 and got.get("structuredContent") == structured,
            f"{tool} {json.dumps(arguments)}",
            f"exit {done.returncode}, {done.stdout.strip()[:300]}",
        )
        seen = proxy.exchanges[before:]
        created = [
            reply["result"]["taskId"]
            for req, reply in seen
            if req.get("method") == "tools/call" and reply.get("result", {}).get("resultType") == "task"
        ]
        polled = [req["params"].get("taskId") for req, _ in seen if req.get("method") == "tasks/get"]
        ok = len(created) == 1 and created[0] in polled
        c.check(ok, f"{tool} runs as a task and the Inspector polls it with tasks/get", f"{created} {polled}")

    for tool, arguments in server.elicit.items():
        before = len(proxy.exchanges)
        done = call(url, tool, arguments)
        # A plain tool answers with a JSON-RPC error; a task tool fails the task with the same code.
        codes = [
            (reply.get("error") or reply.get("result", {}).get("error") or {}).get("code")
            for req, reply in proxy.exchanges[before:]
            if req.get("method") in ("tools/call", "tasks/get")
        ]
        print(
            f"  no elicitation: {tool} -> exit {done.returncode}: {(done.stdout + done.stderr).strip()[:300]}"
        )
        c.check(done.returncode != 0 and NO_ELICITATION in codes, f"{tool} fails with {NO_ELICITATION}")

    for tool in server.upload:
        done = call(url, tool, {})
        got = result_of(done)
        print(f"  no upload: {tool} -> exit {done.returncode}: {done.stdout.strip()[:300]}")
        ok = got.get("isError") is True and NO_FILE in json.dumps(got.get("content"))
        c.check(ok, f"{tool} fails with {NO_FILE!r} instead of pretending to finish")


def main() -> int:
    if not INSPECTOR.exists():
        sys.exit("install the Inspector first: npm ci --ignore-scripts --prefix tests/interop/inspector")
    version = subprocess.run([str(INSPECTOR), "--cli", "--version"], capture_output=True, text=True)
    print(f"MCP Inspector {version.stdout.strip()}")
    c = Checker()
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="inspector-check-")))
        for server in servers(work):
            print(f"== {server.name}")
            child = subprocess.Popen(
                server.command,
                cwd=ROOT,
                env={**os.environ, **server.env},
                stdout=subprocess.DEVNULL,
            )
            stack.callback(stop, child)
            proxy = Recorder(f"http://127.0.0.1:{server.port}/mcp")
            stack.callback(proxy.close)
            try:
                wait_for_port(server.port, child)
                check_server(c, server, proxy)
            except Exception as error:  # report and go on to the next server
                c.check(False, f"{server.name} starts and answers", repr(error))
    print()
    if c.failures:
        print(f"{len(c.failures)} check(s) failed:")
        for label in c.failures:
            print(f"  - {label}")
        return 1
    print("all Inspector checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
