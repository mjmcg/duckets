"""Tests for the Claude Code hook that refuses to skip the data guard."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "guard" / "claude_no_verify.py"


def run(command: str) -> int:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    r = subprocess.run(
        [sys.executable, str(SCRIPT)], input=json.dumps(payload), capture_output=True, text=True
    )
    return r.returncode


@pytest.mark.parametrize(
    "command",
    [
        "git commit --no-verify -m x",
        "git commit -n -m x",
        "git commit -qn -m x",
        "git push --no-verify",
        "git -C repo push --no-verify origin main",
        "git config core.hooksPath /tmp",
        "cd x && git commit --no-verify -m y",
    ],
)
def test_refused(command):
    assert run(command) == 2


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "no-verify docs"',
        "ls -n",
        "git push origin main",
        "git log -n 5",
    ],
)
def test_allowed(command):
    assert run(command) == 0
