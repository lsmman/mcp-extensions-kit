"""Temporary: proves that CI reports a failure. This branch must never be merged."""

import sys


def test_fails_on_one_matrix_job_only():
    assert not (sys.platform == "linux" and sys.version_info[:2] == (3, 12))
