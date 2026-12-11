#!/usr/bin/env python3
"""Claude Code PreToolUse hook: refuse commands that would skip the Duckets data guard.

Refuses, in any command segment (after ;, &&, ||, |, &, a newline or a parenthesis, behind
VAR=value, env, command and the like, and inside sh -c / eval):
  - git commit / push / merge / am with --no-verify (or any abbreviation git accepts), and
    git commit -n;
  - setting core.hooksPath (git -c, git config, or GIT_CONFIG_* variables);
  - git commit / push in this project's clone while the guard's hooks aren't installed there.

Reads the hook payload (JSON) on stdin. Exits 2 with a reason on stderr to block the command.
The guard targets accidents; it is not a sandbox.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

PUNCTUATION = "();<>|&\n"
WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo", "nice", "xargs"}
KEYWORDS = {"!", "{", "}", "then", "do", "else", "elif", "if", "while", "until"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
VERIFY_SUBCOMMANDS = {"commit", "push", "merge", "am"}
HOOKS_DIR = "scripts/guard/hooks"
CONFIG_READ_OPTS = {"--get", "--get-all", "--get-regexp", "--list", "-l"}
CONFIG_WRITE_OPTS = {
    "--unset", "--unset-all", "--add", "--replace-all", "--rename-section", "--remove-section",
    "--edit", "-e",
}  # fmt: skip


def _tokens(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return command.replace("\n", " ; ").split()


def _is_separator(tok: str) -> bool:
    return bool(tok) and all(c in PUNCTUATION for c in tok) and not set(tok) & set("<>")


def _segments(command: str) -> list[list[str]]:
    segments, current = [], []
    for tok in _tokens(command):
        if _is_separator(tok):
            segments.append(current)
            current = []
        else:
            current.append(tok)
    segments.append(current)
    return [s for s in segments if s]


def _command(tokens: list[str]) -> tuple[list[str], list[str]]:
    """(assignments, the command itself), skipping VAR=value, wrappers and shell keywords."""
    assigns, i, wrapped = [], 0, False
    while i < len(tokens):
        tok = tokens[i]
        if ASSIGN.match(tok):
            assigns.append(tok)
        elif tok in WRAPPERS:
            wrapped = True
        elif tok in KEYWORDS or (wrapped and tok.startswith("-")):
            pass
        else:
            break
        i += 1
    return assigns, tokens[i:]


def _git(tokens: list[str]) -> tuple[list[str], str | None, list[str]] | None:
    """(global options, subcommand, its args) if tokens run git, else None."""
    if not tokens or os.path.basename(tokens[0]) != "git":
        return None
    i, globals_ = 1, []
    while i < len(tokens) and tokens[i].startswith("-"):
        takes_value = tokens[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace")
        globals_.extend(tokens[i : i + (2 if takes_value else 1)])
        i += 2 if takes_value else 1
    if i >= len(tokens):
        return globals_, None, []
    return globals_, tokens[i], tokens[i + 1 :]


def _config_writes_hooks_path(args: list[str]) -> bool:
    if not any("core.hookspath" in a.lower() for a in args):
        return False
    if args and args[0] in ("get", "list"):
        return False
    if args and args[0] in ("set", "unset"):
        return True
    if set(args) & CONFIG_WRITE_OPTS:
        return True
    if set(args) & CONFIG_READ_OPTS:
        return False
    return len([a for a in args if not a.startswith("-")]) != 1


def _skips_verify(sub: str | None, args: list[str]) -> bool:
    if sub not in VERIFY_SUBCOMMANDS:
        return False
    if any(a.startswith("--no-v") and "--no-verify".startswith(a) for a in args):
        return True
    return sub == "commit" and any(re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", a) for a in args)


def _toplevel(path: str) -> str | None:
    r = subprocess.run(
        ["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True
    )
    return os.path.realpath(r.stdout.strip()) if r.returncode == 0 else None


def _hooks_missing(globals_: list[str], cwd: str) -> bool:
    """True if this command commits or pushes in the project's own clone without the guard."""
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if not project:
        return False
    where = cwd
    for i, tok in enumerate(globals_):
        if tok == "-C" and i + 1 < len(globals_):
            where = os.path.join(where, globals_[i + 1])
    top, project_top = _toplevel(where), _toplevel(project)
    if top is None or top != project_top:
        return False
    r = subprocess.run(
        ["git", "-C", top, "config", "--get", "core.hooksPath"], capture_output=True, text=True
    )
    configured = r.stdout.strip()
    if not configured:
        return True
    return os.path.realpath(os.path.join(top, configured)) != os.path.join(top, HOOKS_DIR)


def reason(command: str, cwd: str | None = None, depth: int = 0) -> str | None:
    cwd = cwd or os.getcwd()
    for segment in _segments(command):
        assigns, tokens = _command(segment)
        text = " ".join(segment).lower()
        if "core.hookspath" in text and any(t.upper().startswith("GIT_CONFIG") for t in segment):
            return "setting core.hooksPath through GIT_CONFIG_* would bypass the data guard"
        if not tokens:
            continue
        name = os.path.basename(tokens[0])
        if depth < 3 and name in SHELLS and "-c" in tokens[1:-1]:
            why = reason(tokens[tokens.index("-c") + 1], cwd, depth + 1)
            if why:
                return why
        if depth < 3 and name == "eval":
            why = reason(" ".join(tokens[1:]), cwd, depth + 1)
            if why:
                return why
        parsed = _git(tokens)
        if parsed is None:
            continue
        globals_, sub, args = parsed
        if any("core.hookspath" in g.lower() for g in globals_):
            return "git -c core.hooksPath would bypass the data guard"
        if sub == "config" and _config_writes_hooks_path(args):
            return "changing core.hooksPath would bypass the data guard"
        if _skips_verify(sub, args):
            return f"git {sub} --no-verify would skip the data guard"
        if sub in ("commit", "push") and _hooks_missing(globals_, cwd):
            return (
                "the data guard isn't installed in this clone; run scripts/install-hooks.sh first"
            )
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    command = (payload.get("tool_input") or {}).get("command") or ""
    why = reason(command, payload.get("cwd"))
    if why:
        print(f"Blocked: {why}. Fix the finding instead.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
