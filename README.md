# mcp-extensions-kit

[![CI](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lsmman/mcp-extensions-kit/actions/workflows/ci.yml?query=branch%3Amain)

**English** | [한국어](README.ko.md)

A **Python library and framework for building MCP servers** that support four features of the MCP `2026-07-28` specification and its extensions. A server built with it can offer all four together. The library handles the shared work, such as questions and retried requests, file checks and server restarts, so you only write your tools' business logic. Questions in graph tools and long-running tasks run on [LangGraph](https://github.com/langchain-ai/langgraph).

Servers built with this library can use:

| Feature | What it does |
|---|---|
| **Skills over MCP** | Serves `SKILL.md` and its supporting files from a folder. Clients can check each file's size and SHA-256 hash. |
| **Elicitation** | Asks the user before a risky action, such as a payment or deletion. An approved action runs **only once**. |
| **Tasks** | Runs LangGraph work in the background. Users can answer questions along the way, and the work resumes even after the server crashes. |
| **File Uploads** | Transfers files through separate URLs instead of putting them in the model's conversation. A tool runs only after its uploaded files have been checked. |

> **Status:** this is v0.1, designed to run on a single server. See [Limitations](#limitations) below and the [design document](docs/design.md) (Korean) for what is supported and the known limitations.

## Why we built it

After [Anthropic's announcement](https://claude.com/resources/articles/skills-over-mcp-tasks-and-more) in November 2026, MCP servers could offer skills, long-running tasks, approvals partway through a task and file transfers. But adding these features to a real server revealed some gaps.

- **The official Python SDK (`mcp` 2.3.0)** includes the new MCP core and support for asking a question and retrying the request (MRTR). It doesn't include server implementations of Tasks, Skills or Files.
- **Existing implementations each covered only some of the features.** We didn't find a Python library that offered all four on one server and made them work together ([our findings](docs/reference-implementations.md), in Korean).
- **Handling failures was harder than implementing the protocol.** We had to stop one approval from being used twice, tools from running before their files arrived, work from being lost or run twice after a restart, and users from accessing each other's tasks.

We made this a **framework** so that each server doesn't have to solve these problems again. You write your tools' business logic, and the library handles the problems above. The roadmap is in [Issues](https://github.com/lsmman/mcp-extensions-kit/issues) and [Milestones](https://github.com/lsmman/mcp-extensions-kit/milestones).

## Quick start

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/). macOS and Linux are supported. On Windows, use WSL.

```bash
git clone https://github.com/lsmman/mcp-extensions-kit.git
cd mcp-extensions-kit
uv sync

uv run python examples/demo_server.py   # terminal 1
uv run python examples/demo_client.py   # terminal 2
```

The demo is an example server built with this library. Its client sends MCP requests directly and tries each of the four features in turn.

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
    skills_dir=Path("skills"),      # optional: the folder of skills to serve
)
```

`keys` are used to encrypt `requestState` and file URLs. **If you replace a key, any state and URLs issued with it stop working.** To rotate keys, put the new key first and keep the old ones in the list too.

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

If `call.ask()` has no saved answer, it stops the tool and sends the question to the client. Once the user answers, **the tool function runs again from the beginning**, and this time `call.ask()` returns the saved answer. If the question has changed on that run, the library asks again instead of using the old answer.

`await call.once()` makes sure each approval is used only once. If the same request is sent again, it is rejected with `-32602`, so **the deletion doesn't run twice**. Don't use forms to collect passwords, API keys, payment details or other sensitive information. Use `UrlRequest` to send the user to an external page instead.

### 3. Run long LangGraph work (Tasks)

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

- **Clients that support Tasks** get a `taskId` right away. They check progress with `tasks/get` and answer questions with `tasks/update`.
- **Clients that don't support Tasks** run the same graph within the request. If the graph asks a question, it continues **from where it stopped** after the user answers.
- **If the server stops,** it picks the task up again after restarting. Completed nodes don't run again, but **a node that was running might**. If a node affects anything outside the graph, make it safe to run more than once.

### 4. Receive and return files (File Uploads)

```python
from mcp_extensions_kit import FileSpec, OutputFile


@server.tool(
    "summarize_csv",
    description="Count the rows of a CSV file.",
    input_schema={"type": "object", "properties": {}, "required": ["file"]},
    files={"file": FileSpec(("text/csv",), max_size=10_000_000)},
)
async def summarize_csv(call: ToolCall) -> ToolOutput:
    data = call.files["file"].data          # contents whose size and hash have been checked
    rows = len(data.splitlines()) - 1
    summary = OutputFile("summary.csv", "text/csv", f"rows,{rows}\n".encode())
    return ToolOutput(f"{rows} rows.", files=[summary])
```

The first call returns an upload URL without running the tool. After uploading the file, the client sends the same request again. The library then **checks the stored file's size and SHA-256 hash, and runs the tool only once**. Files returned by the tool are available through download URLs. `accept` checks only the declared file type, so **your tool must check that the contents are valid**.

### 5. Run the server

```python
import uvicorn

app = server.asgi_app()
uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
```

**Keep `access_log=False`.** File URLs grant access to the files, and access logs would record them.

Without authentication, every request is treated as coming from the same user (`anonymous`), so the server can run only on a local address. To make it public, set up OAuth with `asgi_app(auth=..., token_verifier=...)`. **Each token must include a user ID (`subject`)** to keep each user's tasks and state separate.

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

Types shared between modules are in [`contracts.py`](src/mcp_extensions_kit/contracts.py). These documents, in Korean, have more detail:

- [Architecture](docs/architecture.md): structure, where data is stored and trust boundaries
- [Feature flows](docs/flows.md): request order and failure recovery diagrams for each feature
- [Implementation basis](docs/implementation-basis.md): the specifications and SDK code behind the implementation
- [Design and completion criteria](docs/design.md): module interfaces and features left out

## Testing and verification

- **Tests:** all 1,461 tests and the `ruff` checks pass. The tests also cover rejected requests, concurrent requests, server restarts and processes stopped with `SIGKILL`.
- **Real server:** we checked all four features using the demo client and a server running on uvicorn.
- **Independent review:** an agent that didn't work on the implementation reviewed its security and how well it follows the specifications. It found no critical or high-severity issues. We fixed the medium-severity issues and the specification violation it found. Details are in [HISTORY.md](HISTORY.md) (Korean).
- **Not yet tested:** connections with real MCP clients such as Claude. To use file transfers in Claude, the server must also be listed in the Claude Directory and its file host must be approved.

```bash
uv run pytest
uv run ruff check .
```

## Limitations

- **Single server only:** it uses SQLite, local files and LangGraph's SQLite checkpointer.
- **File transfers are experimental:** File Uploads is an experimental MCP draft, so the specification may change.
- **Unsupported features:** inline files, arrays of files, task status notifications and `dynamic` skills.
- **No usage or retry limits:** there are no usage limits for each user. A task that keeps crashing the server may keep running again until it expires.
- **Take care when updating dependencies:** `mcp` is pinned to 2.3.0. LangGraph can be any version from 1.2.24 up to, but not including, 2. The library relies on some LangGraph internals, so run the related tests again whenever you update LangGraph.

## Contributing

New here? Start with a [`good first issue`](https://github.com/lsmman/mcp-extensions-kit/labels/good%20first%20issue). **You can start on an unassigned [`status:ready`](https://github.com/lsmman/mcp-extensions-kit/labels/status%3Aready) issue without waiting for permission.** First, check for linked PRs, then leave a comment with a short plan. Issues and PRs in English or Korean are welcome.

- [Contributing guide](CONTRIBUTING.md#english-summary): choosing an issue, PRs, reviews and AI use. It starts with an English summary, and the full guide is in Korean.
- In Korean: [Governance](GOVERNANCE.md) · [Maintainer guide](docs/maintainer-guide.md) · [Security reporting](SECURITY.md)
- [Report a bug or something that was hard to use](https://github.com/lsmman/mcp-extensions-kit/issues/new/choose) · [Report a vulnerability privately](https://github.com/lsmman/mcp-extensions-kit/security/advisories/new)
- In Korean: [Design principles](docs/principles.md) · [How we keep the project reliable](docs/sustainability.md)
- [Questions and ideas](https://github.com/lsmman/mcp-extensions-kit/discussions)

## More information

These documents are in Korean.

- [Implementation notes](docs/mcp-extensions-implementation-note.md): the notes this project started from. We later found some mistakes in them, so check the architecture and design documents first.
- [Reference implementations](docs/reference-implementations.md)
- [Code, testing and safety rules](AGENTS.md)
- [v0.1 development history](HISTORY.md)

## License

You can use, modify and distribute this project under the [Apache License 2.0](LICENSE). The [same terms](CONTRIBUTING.md#english-summary) apply to contributions unless you say otherwise.
