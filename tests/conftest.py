"""Shared test helpers."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

# Another process asks the kernel whether any lock is held on the whole file (F_GETLK).
_LOCK_PROBE = r"""
import fcntl, os, struct, sys
fd = os.open(sys.argv[1], os.O_RDWR)
if sys.platform == "darwin":
    fmt = "qqihh"
    out = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack(fmt, 0, 0, 0, fcntl.F_WRLCK, 0))
    typ = struct.unpack(fmt, out)[3]
else:
    fmt = "hhqqi"
    out = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack(fmt, fcntl.F_WRLCK, 0, 0, 0, 0))
    typ = struct.unpack(fmt, out)[0]
print("locked" if typ != fcntl.F_UNLCK else "unlocked")
"""


@pytest.fixture
def lock_seen_from_another_process() -> Callable[[Path], str]:
    """Returns "locked" or "unlocked": what another process sees on the whole file."""

    def probe(path: Path) -> str:
        return subprocess.run(
            [sys.executable, "-c", _LOCK_PROBE, str(path)], capture_output=True, text=True, check=True
        ).stdout.strip()

    return probe
