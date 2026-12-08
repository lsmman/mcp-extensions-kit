"""Mount kit servers with openai/mcpfs over FUSE and check what a real client sees.

Linux only. Needs /dev/fuse, fusermount3 and a built `mcpfs-fusefs` binary:

    uv run --locked python tests/interop/mcpfs_check.py --mcpfs path/to/mcpfs-fusefs

It starts the demo server, the three example servers and tests/interop/plain_server.py, mounts
each one, and checks the listing, every skill file, search, tool help and tool calls. Tools that
ask the user a question or need an uploaded file have no filesystem mapping in mcpfs; the check
expects those calls to fail and prints how they fail. mcpfs does not declare the Tasks extension,
so task tools run inside the call. Exits 1 if any check fails.

With --without-skills it runs only plain_server.py with no skills. mcpfs 48b359f stops with a panic
when a server declares the Skills extension with no settings (`{}`, which the extension allows), so
that is the only kit server the unchanged build can mount. See openai/mcpfs#2.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# More skills than one page (50), so skills/list and resources/list both return a cursor.
GENERATED_SKILLS = 53


@dataclass
class Server:
    name: str
    command: list[str]
    env: dict[str, str]
    port: int
    skills_dir: Path | None
    # Tools that run in one call: name -> list of (argv, stdin, expected exit code, expected stdout).
    plain: dict[str, list[tuple[list[str], str | None, int, str]]] = field(default_factory=dict)
    # Tools mcpfs cannot complete: name -> (arguments, text the failure must contain).
    unmapped: dict[str, tuple[dict, str]] = field(default_factory=dict)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_skills(root: Path) -> None:
    """Write a catalog that needs pagination and has a nested skill and a binary file."""
    for i in range(GENERATED_SKILLS):
        parts = ("team", f"skill-{i:02d}") if i == 0 else (f"skill-{i:02d}",)
        skill = root.joinpath(*parts)
        (skill / "references").mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {parts[-1]}\ndescription: Generated skill number {i} for the mcpfs check.\n---\n\n"
            f"# Skill {i}\n\nSee references/notes.md.\n"
        )
        (skill / "references" / "notes.md").write_text(f"Notes for skill {i}.\n")
    (root / "skill-01" / "assets").mkdir()
    (root / "skill-01" / "assets" / "logo.bin").write_bytes(bytes(range(256)) * 4)


def plain_server(work: Path, with_skills: bool) -> Server:
    env = {}
    skills_dir = None
    if with_skills:
        skills_dir = work / "plain-skills"
        make_skills(skills_dir)
        env["PLAIN_SKILLS_DIR"] = str(skills_dir)
    port = free_port()
    return Server(
        "plain",
        [sys.executable, "tests/interop/plain_server.py"],
        {**env, "PLAIN_PORT": str(port)},
        port,
        skills_dir,
        plain={
            "greet": [
                (["--name", "Ada"], None, 0, "Hello, Ada!"),
                (["--name=007", "--times", "2", "--loud", "true"], None, 0, "HELLO, 007!\nHELLO, 007!"),
                ([], '{"name": "Ada", "times": 2}', 0, "Hello, Ada!\nHello, Ada!"),
                (['{"name": "Bo"}'], None, 0, "Hello, Bo!"),
            ],
            "add": [
                (["--a", "2", "--b", "3.5"], None, 0, '{"sum":5.5}\n'),
                ([], '{"a": 1, "b": 2}', 0, '{"sum":3}\n'),
                (["--pretty", "--a", "1", "--b", "1"], None, 0, '{\n  "sum": 2\n}\n'),
            ],
        },
    )


# mcpfs declares no elicitation support, so a tool that asks the user is refused before it runs.
NO_ELICITATION = "-32021"
# mcpfs cannot attach a file, so the required file argument is missing.
NO_FILE = "Invalid arguments at /."


def compact(value: object) -> str:
    """How mcpfs prints structuredContent by default."""
    return json.dumps(value, separators=(",", ":")) + "\n"


def servers(work: Path) -> list[Server]:
    found = '"isError":true'
    result = []

    port = free_port()
    result.append(
        Server(
            "demo",
            [sys.executable, "examples/demo_server.py"],
            {"DEMO_PORT": str(port)},
            port,
            ROOT / "examples" / "skills",
            unmapped={
                "delete_project": ({"name": "alpha"}, NO_ELICITATION),
                "summarize_csv": ({}, NO_FILE),
                "plan_article": ({"topic": "MCP"}, NO_ELICITATION),
            },
        )
    )
    for name, tool, field_name, plain_tool, task_tool, task_field, outcome in [
        ("infra", "import_plan", "receipt_id", "export_receipt", "apply_plan", "plan_id", "plan_not_found"),
        (
            "docs",
            "import_allocation",
            "statement_id",
            "export_statement",
            "issue_allocation",
            "document_id",
            "document_not_found",
        ),
        (
            "research",
            "import_accounts",
            "report_id",
            "export_report",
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
                # The export tool answers with isError, which mcpfs prints as JSON with exit code 1.
                # mcpfs does not declare the Tasks extension, so the task tool runs its graph inside
                # the call and returns at once, before its first question.
                plain={
                    plain_tool: [
                        ([f"--{field_name}", "missing"], None, 1, found),
                        ([], json.dumps({field_name: "missing"}), 1, found),
                    ],
                    task_tool: [
                        ([f"--{task_field}", "missing"], None, 0, compact({"outcome": outcome})),
                        ([], json.dumps({task_field: "missing"}), 0, compact({"outcome": outcome})),
                    ],
                },
                unmapped={tool: ({}, NO_FILE)},
            )
        )
    result.append(plain_server(work, with_skills=True))
    return result


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, label: str, detail: str = "") -> None:
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f": {detail}" if detail and not ok else ""))
        if not ok:
            self.failures.append(label)


def wait_for_port(port: int, child: subprocess.Popen, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError(f"server exited with {child.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"server on port {port} did not start")


def wait_for_mount(mount: Path, child: subprocess.Popen, log: Path, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if os.path.ismount(mount):
            return
        if child.poll() is not None:
            raise RuntimeError(f"mcpfs exited with {child.returncode}: {log.read_text().strip()}")
        time.sleep(0.2)
    raise RuntimeError("mount did not become ready")


def stop(child: subprocess.Popen) -> None:
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def run(argv: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=60)


def source_files(skills_dir: Path) -> dict[str, bytes]:
    return {
        path.relative_to(skills_dir).as_posix(): path.read_bytes()
        for path in sorted(skills_dir.rglob("*"))
        if path.is_file()
    }


def mounted_files(directory: Path) -> set[str]:
    return {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file()}


def check_server(c: Checker, server: Server, mount: Path) -> None:
    root = sorted(os.listdir(mount))
    print(f"  ls: {' '.join(root)}")
    if server.skills_dir is None:
        c.check(set(root) == {"search", "tools"}, "root has search and tools")
    else:
        c.check({"search", "skills", "tools"} <= set(root), "root has search, skills and tools")
        check_skills(c, server.skills_dir, mount)
    check_tools(c, server, mount)


def check_skills(c: Checker, skills_dir: Path, mount: Path) -> None:
    # Every skill file opens through mcpfs (which checks the advertised size and digest)
    # and has the same bytes as the file on disk.
    expected = source_files(skills_dir)
    skills = mount / "skills"
    c.check(mounted_files(skills) == set(expected), f"skills/ lists the {len(expected)} source files")
    mismatched = []
    for rel, data in expected.items():
        try:
            if (skills / rel).read_bytes() != data:
                mismatched.append(rel)
            elif os.getxattr(skills / rel, "user.mcp.digest").decode() != (
                "sha256:" + hashlib.sha256(data).hexdigest()
            ):
                mismatched.append(rel + " (digest xattr)")
        except OSError as error:
            mismatched.append(f"{rel} ({error})")
    c.check(not mismatched, "every skill file opens with the source bytes and digest", ", ".join(mismatched))
    # The same files are listed as resources too, under resources/skill/.
    resources = mount / "resources" / "skill"
    c.check(mounted_files(resources) == set(expected), "resources/skill/ lists the same files")

    for rel in expected:
        if rel.endswith("/SKILL.md"):
            skill = rel.rsplit("/", 2)[-2]
            found = run([str(mount / "search"), "--skills", skill]).stdout.split()
            c.check(f"skills/{rel}" in found, f"search --skills {skill}", " ".join(found))
            break


def check_tools(c: Checker, server: Server, mount: Path) -> None:
    tools = sorted(os.listdir(mount / "tools"))
    print(f"  tools: {' '.join(tools)}")
    c.check(set(tools) == set(server.plain) | set(server.unmapped), "tools/ lists every tool")

    for tool in tools:
        found = run([str(mount / "search"), "--tools", tool]).stdout.split()
        c.check(f"tools/{tool}" in found, f"search --tools {tool}", " ".join(found))
        shown = run([str(mount / "tools" / tool), "--help"])
        schema = json.loads(os.getxattr(mount / "tools" / tool, "user.mcp.input_schema"))
        names = [tool, *schema.get("properties", {})]
        missing = [name for name in names if name not in shown.stdout]
        ok = shown.returncode == 0 and not missing
        c.check(ok, f"{tool} --help shows the schema", f"missing {missing}")

    for tool, cases in server.plain.items():
        for argv, stdin, code, output in cases:
            done = run([str(mount / "tools" / tool), *argv], stdin)
            how = "stdin " + stdin if stdin is not None else " ".join(argv) or "(no arguments)"
            if code == 0:
                ok = done.returncode == 0 and done.stdout == output
            else:
                ok = done.returncode == code and output in done.stdout.replace(" ", "")
            got = f"exit {done.returncode}, stdout {done.stdout!r}, stderr {done.stderr!r}"
            c.check(ok, f"{tool} {how}", got)

    for tool, (arguments, reason) in server.unmapped.items():
        done = run([str(mount / "tools" / tool)], json.dumps(arguments))
        print(f"  no mapping: {tool} -> exit {done.returncode}: {(done.stdout + done.stderr).strip()[:300]}")
        ok = done.returncode != 0 and reason in done.stdout + done.stderr
        c.check(ok, f"{tool} fails with {reason!r} instead of pretending to finish")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mcpfs", required=True, help="path to the mcpfs-fusefs binary")
    parser.add_argument("--without-skills", action="store_true", help="run only the plain server, no skills")
    args = parser.parse_args()
    mcpfs = str(Path(args.mcpfs).resolve())
    c = Checker()
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mcpfs-check-")))
        chosen = [plain_server(work, with_skills=False)] if args.without_skills else servers(work)
        for server in chosen:
            print(f"== {server.name}")
            child = subprocess.Popen(
                server.command,
                cwd=ROOT,
                env={**os.environ, **server.env},
                stdout=subprocess.DEVNULL,
            )
            stack.callback(stop, child)
            wait_for_port(server.port, child)
            mount = work / f"mnt-{server.name}"
            mount.mkdir()
            log = work / f"mcpfs-{server.name}.log"
            with log.open("wb") as sink:
                fs = subprocess.Popen(
                    [mcpfs, "mount", f"http://127.0.0.1:{server.port}/mcp", str(mount)],
                    stdout=sink,
                    stderr=sink,
                )
            stack.callback(stop, fs)
            stack.callback(lambda m=mount: subprocess.run(["fusermount3", "-u", "-z", "--", str(m)]))
            try:
                wait_for_mount(mount, fs, log)
                check_server(c, server, mount)
            except Exception as error:  # report and go on to the next server
                c.check(False, f"{server.name} mounts and answers", repr(error))
            if log.stat().st_size:
                print(f"  mcpfs log: {log.read_text().strip()[:2000]}")
    print()
    if c.failures:
        print(f"{len(c.failures)} check(s) failed:")
        for label in c.failures:
            print(f"  - {label}")
        return 1
    print("all mcpfs checks passed")
    return 0


if __name__ == "__main__":
    if not sys.platform.startswith("linux") or shutil.which("fusermount3") is None:
        sys.exit("this check needs Linux with fusermount3")
    sys.exit(main())
