"""Exercise the example against the real demo server over loopback."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def test_agent_client_accepts_and_declines(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = dict(os.environ, DEMO_PORT=str(port), TMPDIR=str(tmp_path))
    with (tmp_path / "server.log").open("wb") as log:
        server = subprocess.Popen(
            [sys.executable, str(EXAMPLES / "demo_server.py")],
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and server.poll() is None:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise AssertionError(f"demo server did not start (exit code: {server.poll()})")
            for decision, expected in (("approve", True), ("decline", False)):
                result = subprocess.run(
                    [sys.executable, str(EXAMPLES / "agent_client.py"), "MCP", "--decision", decision],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=30,
                    check=True,
                )
                data = json.loads(result.stdout)
                assert data["approved"] is expected
                assert "MCP" in data["outline"]
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)
