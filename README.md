<p align="center">
  <a href="https://claude.com/resources/articles/skills-over-mcp-tasks-and-more"><img src="https://assets.claude.com/c801d50355ebd35519eb1d82598a4c903298e966.png" alt="Skills over MCP: a server provides skills (domain knowledge), tools (actions) and resources (context). Skills load only when needed and update with the server." width="760"></a>
  <br><sub>Image: Anthropic, <a href="https://claude.com/resources/articles/skills-over-mcp-tasks-and-more">MCP servers can now ship skills, run tasks, and more with Claude</a></sub>
</p>

# mcp-extensions-kit

[![CI](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml?query=branch%3Amain)

**English** | [한국어](README.ko.md)

A Python library and framework for building MCP servers with Skills, Tasks, Elicitation and File Uploads. You write the tool functions. The library handles retried requests, single-use approvals, upload checks and recovery after a restart. Questions in graph tools and long-running tasks run on [LangGraph](https://github.com/langchain-ai/langgraph). It targets the MCP `2026-07-28` specification.

| Feature | What your server can do |
|---|---|
| **Skills over MCP** | Serve `SKILL.md` and its supporting files from a folder. Clients can check each file against its size and SHA-256 hash. |
| **Elicitation** | Ask before a payment or deletion, and use each approval only once. |
| **Tasks** | Run LangGraph work in the background, ask questions along the way, and resume after a crash. |
| **File Uploads** | Transfer files through separate URLs, outside the model's conversation. The tool runs only after each file's size matches the declared size; its SHA-256 is compared with the client's file only when the client sends a `digest`. |

This is v0.1. It runs on a single server and isn't on PyPI yet. It has been tested with two real MCP clients, [openai/mcpfs](#tested-with-mcpfs) and the [MCP Inspector CLI](#tested-with-the-mcp-inspector), but not with Claude ([support by client](#tested-with-real-clients)). Read the [limitations](#limitations) before you use it.

## Why we built it

In November 2026, Anthropic [described](#about-this-project) how MCP servers can give Claude skills, take on long-running work, ask questions along the way and exchange files. We wanted all four features in one Python server. The official SDK (`mcp` 2.3.0) had no server implementation of Tasks, Skills or Files, and we couldn't find a Python library that combined all four ([what we found](docs/reference-implementations.md), in Korean).

The hardest part was dealing with failures:

- A client resends an approved request, and the same project is deleted twice.
- A tool starts before its file has arrived.
- After a restart, a task disappears or repeats steps it had already finished.
- One user can read another user's task.

We put the fixes in a framework so that each new server doesn't have to solve these problems again. See the [issues](https://github.com/lsmman/mcp-extensions-kit/issues) and [milestones](https://github.com/lsmman/mcp-extensions-kit/milestones) for what's next.

## Quick start

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/). macOS and Linux are supported. On Windows, use WSL.

```bash
git clone https://github.com/lsmman/mcp-extensions-kit.git
cd mcp-extensions-kit
uv sync

uv run python examples/demo_server.py   # terminal 1
uv run python examples/demo_client.py   # terminal 2
```

With the server running, try `uv run python examples/agent_client.py "MCP"`.
The client prints the server's question (the outline it asks about) and asks you to approve it.
`--decision approve` or `--decision decline` is a scripted path: the question is still printed, but the answer is sent without asking.
The outline and the decision are printed as JSON. A failure prints one line with the stage (connect, create task, poll, answer, read result) and a safe error code, not a traceback.
The demo scripts use `DEMO_PORT` (default 8765) for the server port. `agent_client.py` ignores proxy settings (`trust_env=False`) because it only talks to 127.0.0.1.
The demo server keeps its data in a new `mcp-kit-demo-*` folder under the system temporary folder (`TMPDIR`) and does not delete it.

The demo server uses all four features. The demo client sends plain MCP requests and prints what comes back:

```text
== discover: ['io.modelcontextprotocol/files', 'io.modelcontextprotocol/skills', 'io.modelcontextprotocol/tasks']
== Skills
   skill://release-notes/SKILL.md  size and digest match: True
== Elicitation
   question: Delete the project alpha?
   result: Deleted alpha.
   replay rejected: -32602
== Files
   first call: upload_required
   upload: 201
   result: The file has 2 data rows.
   download matches size and digest: True
== Tasks with LangGraph
   status: input_required | Publish this outline? ...
   status: completed | result: {"topic": "MCP", ..., "approved": true}
```

The demo client exits with status 1 if a skill resource or download fails its size or digest check.

## Usage

### 1. Create a server

```python
import os
from pathlib import Path

from mcp_extensions_kit import ExtensionServer

server = ExtensionServer(
    "my-server",
    keys=[os.urandom(32)],          # in production, load from a secret store and keep across restarts
    data_dir=Path(".data"),         # where tasks, checkpoints and files are stored
    public_url="http://127.0.0.1:8000",
)
```

`keys` are used to encrypt `requestState` and file URLs. If you remove a key, any state and URLs issued with it stop working. To rotate keys, add the new key at the front of the list and keep the old ones after it.

To serve Skills, create a directory for them and pass it as `skills_dir`. The quick start omits this optional setting so it runs in a fresh directory.

### 2. Ask the user to confirm (Elicitation)

```python
from mcp_extensions_kit import FormRequest, ToolCall, ToolOutput

CONFIRM = {"type": "object", "properties": {"confirm": {"type": "boolean"}}, "required": ["confirm"]}


@server.tool(
    "delete_project",
    description="Delete a project after the user confirms.",
    input_schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
)
async def delete_project(call: ToolCall) -> ToolOutput:
    name = call.arguments["name"]
    answer = call.ask("confirm", FormRequest(f"Delete {name}?", CONFIRM))
    if not answer.accepted or not answer.content["confirm"]:
        return ToolOutput(f"Kept {name}.")
    await call.once()               # call after all questions, right before the real action
    return ToolOutput(f"Deleted {name}.")
```

If there's no saved answer, `call.ask()` stops the tool and sends the question to the client. After the user answers, **the function runs again from the top**, and `call.ask()` returns that answer. If the question has changed in the meantime, the user is asked again.

`await call.once()` uses up the approval. If the same request arrives again, the server rejects it with `-32602`, so the project isn't deleted twice. Never ask for passwords, API keys or payment details in a form. Send the user to a web page with `UrlRequest` instead.

### 3. Run long LangGraph work (Tasks)

<p align="center">
  <a href="https://claude.com/resources/articles/skills-over-mcp-tasks-and-more"><img src="https://assets.claude.com/e53adba43ded0a4377bdd900155891633b3edbc7.png" alt="Tasks: Claude hands a long-running job to an MCP server, keeps working, and picks up the result when it's ready." width="640"></a>
  <br><sub>Image: Anthropic, from the same article</sub>
</p>

```python
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from mcp_extensions_kit import FormRequest, ask_user


class Plan(TypedDict, total=False):
    topic: str
    outline: str
    approved: bool


def draft(state: Plan) -> Plan:
    return {"outline": f"Outline about {state['topic']}"}


def review(state: Plan) -> Plan:
    answer = ask_user(FormRequest(f"Publish? {state['outline']}", CONFIRM))
    return {"approved": answer.accepted and answer.content["confirm"]}


builder = StateGraph(Plan)
builder.add_node("draft", draft)
builder.add_node("review", review)
builder.add_edge(START, "draft")
builder.add_edge("draft", "review")
builder.add_edge("review", END)

server.graph_tool(
    "plan_article",
    builder,
    description="Draft an outline and ask for approval.",
    input_schema={"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]},
)
```

Clients that support Tasks get a `taskId` right away. They check progress with `tasks/get` and answer questions with `tasks/update`. For other clients, the graph runs within the request. After each answer, it continues from where it stopped.

The node that asked a question runs again from the top, and the answer counts only for the exact question the user saw. If the question has changed, the user is asked again, and any later questions in that node may be too. If it keeps changing, the run stops with an error after asking 10 times. Build questions from saved state. Don't use the current time, random values or a new model reply in them.

If the server stops, it resumes the task after restarting. Finished nodes don't run again, but **a node that was still running might**. If a node sends email, charges a card or changes another system, make sure it's safe to run twice.

For a graph that may change between deployments, pass a non-empty version such as `graph_version="article-v1"` to `graph_tool`. Change it whenever an unfinished run would need different code, including changes inside a subgraph. An unfinished run resumes only when its recorded version exactly matches the registration. Adding or removing a version also holds the run. A held Task keeps its status and compatible Tasks can run. An in-request retry returns a retryable version error before checking the new input schema and leaves the same `requestState` usable. Restore the original registration and retry before expiry. Direct runs rebuild their results only with the same registered version (including no version), while completed Tasks return their stored results under any version. Runs started and resumed without a version keep the existing behavior. Use Unicode text encodable in UTF-8. Versions are compared without normalization.

Before you first add `graph_version` or deploy an incompatible change, finish or cancel the runs in progress under the original registration. This check does not recover runs from restored backups, handle a crash between the last graph step and saving the result, or cover custom delegation outside the documented runner path. [LangGraph deployment guidance](https://docs.langchain.com/oss/python/langgraph/backward-compatibility)

### 4. Receive and return files (File Uploads)

```python
import csv
from io import StringIO

from mcp_extensions_kit import FileSpec, OutputFile


@server.tool(
    "summarize_csv",
    description="Count the rows of a CSV file.",
    input_schema={"type": "object", "properties": {}, "required": ["file"]},
    files={"file": FileSpec(("text/csv",), max_size=10_000_000)},
)
async def summarize_csv(call: ToolCall) -> ToolOutput:
    data = call.files["file"].data          # size checked; SHA-256 checked if a digest was sent
    source = StringIO(data.decode("utf-8", "replace"), newline="")
    previous_limit = csv.field_size_limit()
    csv.field_size_limit(max(previous_limit, len(data)))
    try:
        records = csv.reader(source)
        next(records, None)  # Skip the header if present.
        rows = sum(1 for _ in records)
    finally:
        csv.field_size_limit(previous_limit)
    summary = OutputFile("summary.csv", "text/csv", f"rows,{rows}\n".encode())
    return ToolOutput(f"{rows} rows.", files=[summary])
```

The count excludes the header and treats a quoted field with embedded line breaks as part of one record.
The example temporarily raises the CSV field size limit when the upload exceeds it.
The limit is shared across threads, so coordinate access if other threads parse CSV.

If a non-empty file needs uploading, the first call returns `upload_required` with an upload URL, and the tool has not run yet. After uploading, the client calls the same tool with the original arguments and the `requestState` from the first response. The library checks that the stored file has the declared size and that the bytes it reads match the SHA-256 recorded when the file was stored, then runs the tool once. It compares the file's SHA-256 with the file the client meant to send only when the client sends a `digest` in the file metadata. To make that comparison mandatory, use `FileSpec(..., require_digest=True)`: requests without a `digest` are then rejected. If all submitted files are empty, the tool receives empty bytes and runs on the first call. Clients download returned files from separate URLs.

`accept` checks only the file type the client reports. Your tool still needs to check what's in the file.

### 5. Run the server

```python
import uvicorn

app = server.asgi_app()
uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
```

Keep `access_log=False`. Anyone with a file URL can use it until it expires, and access logs would record those URLs.

Without authentication, every request is treated as coming from the same user (`anonymous`), so the server accepts only local addresses. To make it public, set up OAuth with `asgi_app(auth=..., token_verifier=...)`. **Your `token_verifier` must set `subject` in every token it accepts.** Use an ID that never changes for that user and is never given to anyone else. For connections between services with no user, use a fixed ID for the service. The client ID, subject and the SDK’s text representation of any issuer must be valid Unicode text. Tool calls and task requests are refused unless `subject` is a string containing at least one non-whitespace character. This keeps people using the same OAuth client from sharing tasks and state. The tool list and Skills are the same for every user and do not require a subject.

If set, the issuer must have one of these exact types: `str`, `pydantic.AnyUrl`, `pydantic.AnyHttpUrl`, `pydantic.HttpUrl`, `pydantic_core.Url`, or `pydantic_core.MultiHostUrl`. If your verifier uses another URL type for an issuer it has already checked, pass `str(issuer)` instead. Existing tasks remain readable if the address text stays the same. Leave a missing issuer unset, and refuse values that are not text or URLs. In the `AccessToken`, `subject` must be a plain `str`, and `claims` must be `None` or a plain `dict`.

Finish any tasks created with tokens whose subject was missing or blank before upgrading, because they cannot be continued afterwards.

Here `settings` is the server’s `AuthSettings` with `resource_server_url` set. Convert that URL to text with `str()`. Implement `check_token` to verify the signature, issuer and expiry and return a claims `dict` with an integer `exp`, or `None` on failure. The example checks that every audience in a list is text and that the server is an audience, even when the SDK’s resource check is disabled.

```python
from mcp.server.auth.provider import AccessToken

RESOURCE_URL = str(settings.resource_server_url)


class MyTokenVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        claims = await check_token(token)
        if not isinstance(claims, dict):
            return None
        if not all(isinstance(claims.get(k), str) and claims[k].strip() for k in ("client_id", "iss", "sub")):
            return None
        scope = claims.get("scope", "")
        if not isinstance(scope, str) or type(claims.get("exp")) is not int:
            return None
        aud = claims.get("aud")
        audiences = aud if isinstance(aud, list) else [aud]
        if not all(isinstance(a, str) for a in audiences) or RESOURCE_URL not in audiences:
            return None
        return AccessToken(
            token=token,
            client_id=claims["client_id"],
            scopes=scope.split(),
            expires_at=claims["exp"],
            resource=RESOURCE_URL,
            subject=claims["sub"],
            claims=claims,
        )
```

## Architecture

```mermaid
flowchart TB
    client["MCP client"]

    subgraph kit["mcp-extensions-kit"]
        sdk["Official SDK low-level Server<br/>HTTP, versions, auth, headers"]
        server["server.py<br/>Routes requests, connects features"]
        skills["skills.py<br/>Skills"]
        elicit["elicitation.py<br/>Checks questions and answers"]
        tasks["tasks.py<br/>Runs and recovers tasks"]
        graph_runner["graph.py<br/>Runs and resumes LangGraph"]
        files["files.py<br/>Two-step uploads"]
        state["state.py<br/>Encrypted state"]
        store["store.py<br/>SQLite: tasks, usage records"]
        storage["storage.py<br/>Stores and transfers files"]
    end

    client -->|"POST /mcp"| sdk --> server
    client -->|"PUT/GET /files/..."| storage
    server --> skills & elicit & tasks & graph_runner & files
    tasks --> graph_runner & store
    files --> state & store & storage
    server --> state
```

| Module | Role |
|---|---|
| `server.py` | Registers tools, handles requests, checks which features the client supports on each request, and starts and stops the app |
| `elicitation.py` | Checks question formats, rejects form fields that appear to ask for secrets, and checks answers |
| `tasks.py` | Creates, reads, answers and cancels tasks, manages which worker may run each one (leases), and recovers tasks after the server stops |
| `graph.py` | Runs LangGraph, resumes from the question where it stopped, and tells answered questions apart |
| `files.py` | Requests uploads, checks files and creates download details |
| `skills.py` | Reads the skills folder and creates file lists and hashes |
| `state.py` | Encrypts `requestState` with AES-256-GCM and ties it to the user, tool and arguments |
| `store.py` | Uses SQLite transactions for state changes and single-use values |
| `storage.py` | Stores files without overwriting them, creates signed transfer URLs and removes old files |

Shared types are in [`contracts.py`](src/mcp_extensions_kit/contracts.py). For more detail (in Korean):

- [Architecture](docs/architecture.md): structure, where data is stored and trust boundaries
- [Feature flows](docs/flows.md): request order and failure recovery diagrams for each feature
- [Implementation basis](docs/implementation-basis.md): the specifications and SDK code behind the implementation
- [Design and completion criteria](docs/design.md): module interfaces and features left out

## Testing

CI runs the test suite and `ruff` on Linux and macOS with Python 3.11, 3.12 and 3.13. Issue [#103](https://github.com/lsmman/mcp-extensions-kit/issues/103) recorded 1,591 tests collected at commit `3f2b422`. The tests cover rejected and concurrent requests, restarts, and processes stopped with `SIGKILL`. We also ran the demo against a real uvicorn server.

Before v0.1, an agent that hadn't worked on the code reviewed its security and how closely it follows the specifications. It found no critical or high-severity problems. We fixed both medium-severity problems and three lower-severity ones, including a specification violation. The remaining findings are documented as known limitations. See the [development history](HISTORY.md) (in Korean).

```bash
uv run pytest
uv run ruff check .
```

### Tested with real clients

Two CI jobs run real clients against the demo server, the three servers under `examples/`, and a small server with two plain tools and 53 generated skills ([`tests/interop`](tests/interop)). Both run on Ubuntu only and are not part of the required `CI` check.

| Client | Skills | Tasks | Elicitation | File Uploads |
|---|---|---|---|---|
| [MCP Inspector CLI](#tested-with-the-mcp-inspector) 2.17.0 | Yes: `skills/list --verify` passes and checks every file's size and SHA-256 | Yes: task tools return a task, which the CLI polls with `tasks/get` | No: the CLI declares no support, so the call fails with `-32021` | No: the CLI cannot attach a file |
| [openai/mcpfs](#tested-with-mcpfs) `48b359f` | Yes, with the fix from [openai/mcpfs#2](https://github.com/openai/mcpfs/pull/2) | Not declared: task tools run inside the call | No: fails with `-32021` | No: mcpfs cannot attach a file |
| MCP Inspector web and TUI | Not tested | Not tested | Not tested | Not tested |
| Claude Code, Claude | Not tested | Not tested | Not tested | Not tested |

The Inspector's web and TUI clients and Claude need a person at the screen, so CI does not cover them yet.

### Tested with mcpfs

[openai/mcpfs](https://github.com/openai/mcpfs) mounts MCP servers as a read-only Linux filesystem. The `mcpfs interop` CI job builds it at commit `48b359f` and mounts the demo server, the three servers under `examples/`, and a small server with two plain tools and 53 generated skills ([`tests/interop`](tests/interop)). The job runs on Ubuntu only and is not part of the required `CI` check.

What works:

- `server/discover` over Streamable HTTP, and the listing of `skills/`, `resources/`, `tools/` and `search`.
- Skills: every skill file opens, passes mcpfs's SHA-256 and size check, and has the same bytes as the source file. This includes a binary file, a nested skill, and catalogs that `skills/list` and `resources/list` return over several pages.
- Tools: `--help` shows each schema, `search` finds tools and skills, and plain tools return the expected text or JSON with named options, a JSON argument and JSON on stdin. A tool result with `isError` exits with status 1.
- Task tools: mcpfs does not declare the Tasks extension, so these run inside the call and return their result if the graph finishes without asking a question.

What mcpfs cannot do, by design: answer questions (Elicitation) or upload files. A tool that asks the user fails with error `-32021` because mcpfs declares no elicitation support. A tool that needs a file fails with `Invalid arguments` because mcpfs cannot attach one.

mcpfs at `48b359f` stops with a panic when a server declares the Skills extension as `{}`. The extension allows this (`directoryRead` is optional), so every server with `skills_dir` hits it. The CI job therefore first checks a server without skills on mcpfs as published, then applies the one-line fix proposed in [openai/mcpfs#2](https://github.com/openai/mcpfs/pull/2) and checks every server.

### Tested with the MCP Inspector

The `Inspector interop` CI job installs the [MCP Inspector](https://modelcontextprotocol.io/docs/2026-07-28/tools/inspector) 2.17.0 from the lockfile in [`tests/interop/inspector`](tests/interop/inspector) and runs `inspector --cli --protocol-era modern` against each server ([`tests/interop/inspector_check.py`](tests/interop/inspector_check.py)). A small proxy in front of each server records the requests, so the check sees what the CLI sends and receives.

What works:

- `server/discover` with protocol `2026-07-28`. The CLI declares the Tasks, Skills and Events extensions.
- Skills: `skills/list --verify` finds no conformance errors and verifies the size and SHA-256 of every skill file, including a binary file, a nested skill and a catalog that needs several pages.
- Tools: `tools/list` lists every tool, plain tools return the expected text or `structuredContent`, and a result with `isError` exits with status 5.
- Task tools: the server returns a task, and the CLI polls it with `tasks/get` until it has the result.

What the CLI does not do: answer questions (Elicitation) or upload files. A plain tool that asks the user fails at once with error `-32021`. A task tool that asks the user is accepted as a task, and the task then fails with the same error. A tool that needs a file fails with `Invalid arguments` because the CLI cannot attach one.

## Limitations

- **One server only.** Data is stored in SQLite and local files, and you can't replace LangGraph's SQLite checkpointer yet.
- **Not tested with Claude.** The only real clients tested so far are [mcpfs](#tested-with-mcpfs) and the [MCP Inspector CLI](#tested-with-the-mcp-inspector). Neither supports Elicitation or File Uploads, so those two features have been tested only with this project's own clients. To transfer files in Claude, your server also has to be listed in the Claude Directory, and its file host has to be approved.
- **File Uploads may change.** The MCP extension is still an experimental draft.
- **No usage or retry limits.** Users can create any number of tasks and uploads. A task that keeps crashing the server can run again until it expires.
- **Not supported yet:** inline files, arrays of files, task status notifications and `dynamic` skills.
- **Update dependencies carefully.** `mcp` is pinned to 2.3.0. LangGraph can be any version from 1.2.24 up to, but not including, 2. Some code relies on LangGraph internals, so rerun the related tests after each update.

## Contributing

Start with a [`good first issue`](https://github.com/lsmman/mcp-extensions-kit/labels/good%20first%20issue). If a [`status:ready`](https://github.com/lsmman/mcp-extensions-kit/labels/status%3Aready) issue has no assignee or linked PR, comment with a short plan and start. You don't need to wait for a reply. Issues and PRs can be in English or Korean.

- [Contributing guide](CONTRIBUTING.md#english-summary) (starts with an English summary)
- [Report a bug or something that was hard to use](https://github.com/lsmman/mcp-extensions-kit/issues/new/choose)
- [Ask a question or share an idea](https://github.com/lsmman/mcp-extensions-kit/discussions)
- [Report a vulnerability privately](https://github.com/lsmman/mcp-extensions-kit/security/advisories/new)

More project documents, in Korean: [security policy](SECURITY.md), [governance](GOVERNANCE.md), [maintainer guide](docs/maintainer-guide.md), [design principles](docs/principles.md), [maintenance plan](docs/sustainability.md), [coding and safety rules](AGENTS.md), [similar projects](docs/reference-implementations.md) and the [original research notes](docs/mcp-extensions-implementation-note.md). The notes contain some mistakes we found later, so read the architecture and design documents first.

## License

[Apache License 2.0](LICENSE). Contributions use the [same license](CONTRIBUTING.md#english-summary) unless you say otherwise. The two Anthropic images load from Anthropic's site. They belong to Anthropic and aren't covered by this license.

## About this project

> [!NOTE]
> This project implements ideas from Anthropic's article [MCP servers can now ship skills, run tasks, and more with Claude](https://claude.com/resources/articles/skills-over-mcp-tasks-and-more). It's an independent project, not an official Anthropic product.
