#!/usr/bin/env python3
"""Duckets data guard: keeps personal and financial data out of the repository.

Run by the git hooks in scripts/guard/hooks on every commit and push, and by CI.
Standard library only, and compatible with Python 3.9 so the hooks can use the system python3.

Modes:
  staged                 check what is staged for commit (pre-commit)
  msg <file>             check a commit message (commit-msg)
  range <old> <new>      check every commit being pushed (pre-push)
  all                    check the whole history (CI, and the audit before going public)
  --no-denylist          skip the private denylist (CI, which doesn't have it)

Exit codes: 0 clean, 1 findings, 2 setup error.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

BLOCKED_EXTENSIONS = frozenset(
    """.quicken .quickenbackup .qdf .qxf .qif .qfx .ofx .csv .tsv .xlsx .xlsm .xls .pdf
    .sqlite .sqlite3 .db .png .jpg .jpeg .gif .webp .heic""".split()
)
ALLOWED_PREFIXES = {
    "tests/fixtures/synthetic/": frozenset({".csv", ".tsv", ".qif", ".qfx", ".ofx", ".xlsx"}),
    "assets/brand/": frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"}),
}
SYNTHETIC_PREFIX = "tests/fixtures/synthetic/"
SYNTHETIC_MARKER = "DUCKETS-SYNTHETIC-DATA"
DEFAULT_DENYLIST = "~/.config/duckets/denylist.txt"
MIN_ENTRY = 3
ZERO_SHA = "0" * 40
NUMBER_RE = re.compile(r"^[\d,.$]+$")


@dataclass(frozen=True)
class Finding:
    check: str
    path: str
    detail: str


class DenylistError(Exception):
    pass


class SetupError(Exception):
    pass


# --- checks ----------------------------------------------------------------------------------


def _suffixes(path: str) -> list[str]:
    return [PurePosixPath(part).suffix.lower() for part in PurePosixPath(path).parts]


def check_paths(paths: Iterable[str]) -> list[Finding]:
    findings = []
    for path in paths:
        allowed = frozenset()
        for prefix, exts in ALLOWED_PREFIXES.items():
            if path.startswith(prefix):
                allowed = exts
        for suffix in _suffixes(path):
            if suffix in BLOCKED_EXTENSIONS and suffix not in allowed:
                detail = f"{suffix} files are not allowed here"
                findings.append(Finding("blocked-type", path, detail))
                break
    return findings


def check_markers(files: Mapping[str, bytes]) -> list[Finding]:
    marker = SYNTHETIC_MARKER.encode()
    return [
        Finding("no-marker", path, f"synthetic fixtures must contain {SYNTHETIC_MARKER}")
        for path, data in files.items()
        if path.startswith(SYNTHETIC_PREFIX) and marker not in data[:2048]
    ]


def load_denylist(path: Path) -> list[str]:
    path = Path(path).expanduser()
    if not path.is_file():
        raise DenylistError(f"denylist not found at {path}")
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if len(entry) < MIN_ENTRY:
            raise DenylistError(f"denylist entry shorter than {MIN_ENTRY} characters")
        entries.append(entry)
    if not entries:
        raise DenylistError(f"denylist at {path} has no entries")
    return entries


def _number_key(entry: str) -> str:
    return entry.replace("$", "").replace(",", "")


def _compile(entries: Sequence[str]) -> list[re.Pattern]:
    patterns = []
    for entry in entries:
        if NUMBER_RE.match(entry):
            key = re.escape(_number_key(entry))
            # a whole number also matches when written with cents
            pat = rf"(?<![\w.]){key}(?:\.0+)?(?![\w]|\.\d)"
        else:
            pat = rf"(?<!\w){re.escape(entry)}(?!\w)"
        patterns.append(re.compile(pat, re.IGNORECASE))
    return patterns


def check_denylist(texts: Mapping[str, str], entries: Sequence[str]) -> list[Finding]:
    patterns = _compile(entries)
    words = [p for e, p in zip(entries, patterns) if not NUMBER_RE.match(e)]
    numbers = [p for e, p in zip(entries, patterns) if NUMBER_RE.match(e)]
    findings = []
    for name, text in texts.items():
        for lineno, line in enumerate(text.splitlines(), 1):
            plain = line.replace("$", "").replace(",", "")
            if any(p.search(line) for p in words) or any(p.search(plain) for p in numbers):
                findings.append(
                    Finding("denylist", name, f"line {lineno} matches a private denylist entry")
                )
    return findings


# --- git plumbing ----------------------------------------------------------------------------


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def _is_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


def _check_files(files: Mapping[str, bytes], entries: Sequence[str] | None) -> list[Finding]:
    findings = check_paths(files) + check_markers(files)
    if entries is not None:
        texts = {
            p: d.decode("utf-8", errors="replace") for p, d in files.items() if not _is_binary(d)
        }
        texts.update({f"(file name) {p}": p for p in files})
        findings += check_denylist(texts, entries)
    return findings


def staged_files() -> dict[str, bytes]:
    names = git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR").split(b"\0")
    return {n.decode(): git("show", f":{n.decode()}") for n in names if n}


def commits_in_range(old: str, new: str) -> list[str]:
    if new == ZERO_SHA:  # branch deletion: nothing to check
        return []
    if old == ZERO_SHA:
        out = git("rev-list", new, "--not", "--remotes")
    else:
        out = git("rev-list", f"{old}..{new}")
    return out.decode().split()


def commit_files(sha: str) -> dict[str, bytes]:
    args = ["--root", "--no-commit-id", "-r", "--name-only", "-z", "--diff-filter=ACMR", sha]
    names = git("diff-tree", *args).split(b"\0")
    return {n.decode(): git("show", f"{sha}:{n.decode()}") for n in names if n}


def check_commits(shas: Sequence[str], entries: Sequence[str] | None) -> list[Finding]:
    findings = []
    for sha in shas:
        short = sha[:7]
        files = commit_files(sha)
        message = git("log", "-1", "--format=%B", sha).decode("utf-8", errors="replace")
        found = _check_files(files, entries)
        if entries is not None:
            found += check_denylist({"(commit message)": message}, entries)
        findings += [Finding(f.check, f"{short}: {f.path}", f.detail) for f in found]
    return findings


def gitleaks(*args: str) -> int:
    exe = shutil.which("gitleaks")
    if not exe:
        raise SetupError("gitleaks is not installed (brew install gitleaks)")
    return subprocess.run([exe, *args, "--redact", "--no-banner", "--log-level", "warn"]).returncode


# --- command line ----------------------------------------------------------------------------


def _report(findings: Sequence[Finding]) -> int:
    for f in findings:
        print(f"data guard: [{f.check}] {f.path}: {f.detail}", file=sys.stderr)
    if findings:
        print(
            f"data guard: refused ({len(findings)} finding(s)). Real data never goes in this repo.",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    use_denylist = "--no-denylist" not in args
    args = [a for a in args if a != "--no-denylist"]
    if not args:
        print(__doc__, file=sys.stderr)
        return 2
    mode, rest = args[0], args[1:]
    try:
        entries = None
        if use_denylist:
            entries = load_denylist(Path(os.environ.get("DUCKETS_DENYLIST", DEFAULT_DENYLIST)))
        if mode == "staged":
            code = _report(_check_files(staged_files(), entries))
            leaks = gitleaks("git", "--pre-commit", "--staged")
            return code or (1 if leaks else 0)
        if mode == "msg":
            message = Path(rest[0]).read_text(encoding="utf-8", errors="replace")
            message = "\n".join(ln for ln in message.splitlines() if not ln.startswith("#"))
            if entries is None:
                return 0
            return _report(check_denylist({"(commit message)": message}, entries))
        if mode == "range":
            old, new = rest
            shas = commits_in_range(old, new)
            if not shas:
                return 0
            code = _report(check_commits(shas, entries))
            leaks = gitleaks("git", f"--log-opts={' '.join(shas)} --no-walk")
            return code or (1 if leaks else 0)
        if mode == "all":
            shas = git("rev-list", "--all").decode().split()
            code = _report(check_commits(shas, entries))
            leaks = gitleaks("git")
            return code or (1 if leaks else 0)
        print(f"data guard: unknown mode {mode!r}", file=sys.stderr)
        return 2
    except DenylistError as e:
        print(
            f"data guard: {e}. Create it (see README) before committing or pushing.",
            file=sys.stderr,
        )
        return 2
    except SetupError as e:
        print(f"data guard: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
