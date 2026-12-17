"""OpenCode status bridge: token events must not rewrite an unchanged dot."""

import os
import shutil
import subprocess

import pytest


def test_opencode_bridge_skips_rewrite_when_state_unchanged():
    node = shutil.which('node')
    if not node:
        pytest.skip('node not installed')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(root, 'bridges', 'opencode', 'write-throttle-selftest.mjs')
    result = subprocess.run(
        [node, script], cwd=root, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
