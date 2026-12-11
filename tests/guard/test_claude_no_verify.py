"""Tests for the Claude Code hook that refuses to skip the data guard."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "guard" / "claude_no_verify.py"


def run(command: str, cwd: str | None = None, project: str | None = None) -> int:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd:
        payload["cwd"] = cwd
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    if project:
        env["CLAUDE_PROJECT_DIR"] = project
    r = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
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


@pytest.mark.parametrize(
    "command",
    [
        "git add x\ngit commit --no-verify -m y",
        "git -c core.hookspath=/dev/null commit -m x",
        "git config core.HooksPath /tmp",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/x git commit -m y",
        "X=1 git push --no-verify",
        "env git commit --no-verify -m x",
        "/usr/bin/git commit --no-verify -m x",
        "( git commit --no-verify -m x )",
        'sh -c "git commit --no-verify -m x"',
        "git commit --no-veri -m x",
        "git push --no-ver",
    ],
)
def test_refused_bypasses(command):
    assert run(command) == 2


@pytest.mark.parametrize(
    "command",
    [
        "git config --get core.hooksPath",
        "git config core.hooksPath",
        "grep -n core.hooksPath scripts/install-hooks.sh",
        "git commit -F - <<'EOF'\nFix the --no-verify docs\nEOF",
    ],
)
def test_reads_allowed(command):
    assert run(command) == 0


def test_fresh_clone_without_hooks_refuses_commit_and_push(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    for command in ("git commit -m x", "git push origin main", "cd sub && git commit -m x"):
        assert run(command, cwd=str(clone), project=str(clone)) == 2
    assert run("git status", cwd=str(clone), project=str(clone)) == 0
    subprocess.run(
        ["git", "-C", str(clone), "config", "core.hooksPath", "scripts/guard/hooks"], check=True
    )
    assert run("git commit -m x", cwd=str(clone), project=str(clone)) == 0


def test_other_repos_are_not_this_hooks_business(tmp_path):
    project, other = tmp_path / "project", tmp_path / "other"
    for d in (project, other):
        d.mkdir()
        subprocess.run(["git", "init", "-q", str(d)], check=True)
    assert run(f"git -C {other} commit -m x", cwd=str(project), project=str(other / "x")) == 0
    assert run("git commit -m x", cwd=str(other), project=str(project)) == 0
