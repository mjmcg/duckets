#!/usr/bin/env python3
"""Claude Code PreToolUse hook: refuse commands that would skip the Duckets data guard.

Reads the hook payload (JSON) on stdin. Exits 2 with a reason on stderr to block the command.
"""

from __future__ import annotations

import json
import re
import shlex
import sys

SEPARATORS = {"&&", "||", ";", "|", "&"}


def _segments(command: str) -> list[list[str]]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    segments, current = [], []
    for tok in tokens:
        if tok in SEPARATORS:
            segments.append(current)
            current = []
        else:
            current.append(tok)
    segments.append(current)
    return segments


def _git_subcommand(tokens: list[str]) -> tuple[str | None, list[str]]:
    """Return (subcommand, its args) for a git invocation, skipping git's global options."""
    if not tokens or tokens[0] != "git":
        return None, []
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        i += 2 if tokens[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    if i >= len(tokens):
        return None, []
    return tokens[i], tokens[i + 1 :]


def reason(command: str) -> str | None:
    for tokens in _segments(command):
        if "core.hooksPath" in " ".join(tokens) and tokens[:1] == ["git"]:
            return "changing core.hooksPath would bypass the data guard"
        sub, args = _git_subcommand(tokens)
        if sub not in ("commit", "push"):
            continue
        if "--no-verify" in args:
            return f"git {sub} --no-verify would skip the data guard"
        if sub == "commit" and any(re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", a) for a in args):
            return "git commit -n would skip the data guard"
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    command = (payload.get("tool_input") or {}).get("command") or ""
    why = reason(command)
    if why:
        print(f"Blocked: {why}. Fix the finding instead.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
