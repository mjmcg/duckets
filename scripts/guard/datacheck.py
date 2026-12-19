#!/usr/bin/env python3
"""Duckets data guard: keeps personal and financial data out of the repository.

Run by the git hooks in scripts/guard/hooks on every commit and push, and by CI.
Standard library only, and compatible with Python 3.9 so the hooks can use the system python3.

Modes:
  staged                 check what is staged for commit (pre-commit)
  msg <file>             check a commit message (commit-msg)
  range <old> <new> [--remote <name>] [--ref <name>]
                         check every commit (and tag message) being pushed (pre-push)
  all                    check the whole history (CI, and the audit before going public)
  --no-denylist          skip the private denylist (CI, which doesn't have it)

Exit codes: 0 clean, 1 findings, 2 setup error.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

BLOCKED_EXTENSIONS = frozenset(
    """.quicken .quickenbackup .qdf .qxf .qif .qfx .qbo .ofx .csv .tsv
    .xlsx .xlsm .xlsb .xls .ods .numbers .doc .docx .odt .pages .rtf .pdf .eml .mbox
    .sqlite .sqlite3 .db .sqlite-wal .sqlite-shm .sqlite-journal .sqlite3-wal .sqlite3-shm
    .sqlite3-journal .db-wal .db-shm .db-journal
    .zip .gz .tgz .bz2 .xz .7z .rar .tar
    .png .jpg .jpeg .gif .webp .heic .heif .avif .bmp .tif .tiff .svg
    .mov .mp4 .m4v .webm""".split()
)
ALLOWED_PREFIXES = {
    "tests/fixtures/synthetic/": frozenset({".csv", ".tsv", ".qif", ".qfx", ".ofx", ".xlsx"}),
    "assets/brand/": frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}),
}
# File contents that are blocked whatever the file is called, and where each kind is allowed.
MAGIC = (
    (0, b"SQLite format 3\x00", "sqlite"),
    (0, b"%PDF", "pdf"),
    (0, b"PK\x03\x04", "zip"),
    (0, bytes.fromhex("D0CF11E0A1B11AE1"), "ole"),
    (0, b"\x89PNG\r\n\x1a\n", "png"),
    (0, b"\xff\xd8\xff", "jpeg"),
    (0, b"GIF87a", "gif"),
    (0, b"GIF89a", "gif"),
    (0, b"II*\x00", "tiff"),
    (0, b"MM\x00*", "tiff"),
    (4, b"ftyp", "media"),
    (0, b"\x1f\x8b", "gzip"),
    (0, b"7z\xbc\xaf\x27\x1c", "7z"),
    (0, b"\xfd7zXZ\x00", "xz"),
    (0, b"Rar!\x1a\x07", "rar"),
    (0, b"BM", "bmp"),
)
ALLOWED_MAGIC = {
    "tests/fixtures/synthetic/": frozenset({"zip"}),
    "assets/brand/": frozenset({"png", "jpeg", "gif", "webp"}),
}
SYNTHETIC_PREFIX = "tests/fixtures/synthetic/"
SYNTHETIC_MARKER = "DUCKETS-SYNTHETIC-DATA"
DEFAULT_DENYLIST = "~/.config/duckets/denylist.txt"
MIN_ENTRY = 3
ZERO_SHA = "0" * 40
SCISSORS = "# ------------------------ >8 ------------------------"
NUMBER_RE = re.compile(r"^[\d,.$]+$")
# An account number: digits, spaces and dashes only, with at least ACCOUNT_DIGITS digits. It
# matches however spaces or dashes separate its digits, so 9876543210 also finds 9876-543-210.
ACCOUNT_RE = re.compile(r"^\d[\d -]*\d$")
ACCOUNT_DIGITS = 6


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


def _magic_kind(data: bytes) -> str | None:
    for offset, sig, kind in MAGIC:
        if data[offset : offset + len(sig)] == sig:
            if kind == "bmp" and not (len(data) > 14 and data[6:10] == b"\0\0\0\0"):
                continue  # "BM" is a common start for text; real BMPs have reserved zeros
            return kind
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def check_magic(files: Mapping[str, bytes]) -> list[Finding]:
    """Block databases, documents, archives and images by their bytes, whatever their name."""
    findings = []
    for path, data in files.items():
        kind = _magic_kind(data)
        if kind is None:
            continue
        allowed = frozenset()
        for prefix, kinds in ALLOWED_MAGIC.items():
            if path.startswith(prefix):
                allowed = kinds
        if kind not in allowed:
            detail = f"looks like a {kind} file, which is not allowed here"
            findings.append(Finding("blocked-content", path, detail))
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
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if len(entry) < MIN_ENTRY:
            raise DenylistError(f"denylist entry shorter than {MIN_ENTRY} characters")
        entries.append(entry)
    if not entries:
        raise DenylistError(f"denylist at {path} has no entries")
    return entries


THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
LETTER = r"[^\W\d_]"


def _number_key(entry: str) -> str:
    return entry.replace("$", "").replace(",", "")


def _edge(ch: str) -> str:
    """What may not touch an entry on the side where it has character ch."""
    if ch.isdigit():
        return r"[\d]"
    if ch.isalpha():
        return LETTER  # letters only: underscores, digits and punctuation still count as edges
    return ""


def _compile(entries: Sequence[str]) -> tuple[list[re.Pattern], list[re.Pattern]]:
    """(word patterns, number patterns). Number patterns run on text with thousands separators
    removed (see _plain), so 9,876,543 and 9876543 are the same."""
    words, numbers = [], []
    for entry in entries:
        digits = re.sub(r"[ -]", "", entry)
        if ACCOUNT_RE.match(entry) and len(digits) >= ACCOUNT_DIGITS:
            key = "[ -]?".join(digits)
            numbers.append(re.compile(rf"(?<![^\W_])(?<!\.){key}(?:\.0+)?(?![^\W_]|\.\d)"))
        elif NUMBER_RE.match(entry):
            key = re.escape(_number_key(entry))
            # a whole number also matches when written with cents
            # Letters and digits may not touch it (so digits inside a hash don't match);
            # underscores and punctuation may.
            numbers.append(re.compile(rf"(?<![^\W_])(?<!\.){key}(?:\.0+)?(?![^\W_]|\.\d)"))
        else:
            body = r"\s+".join(re.escape(part) for part in entry.split())
            left, right = _edge(entry[0]), _edge(entry[-1])
            pat = (rf"(?<!{left})" if left else "") + body + (rf"(?!{right})" if right else "")
            words.append(re.compile(pat, re.IGNORECASE))
    return words, numbers


def _plain(text: str) -> str:
    return THOUSANDS_RE.sub("", text)


def _match_lines(text: str, words, numbers) -> list[int]:
    lines = set()
    for p in words:
        lines.update(text.count("\n", 0, m.start()) + 1 for m in p.finditer(text))
    plain = _plain(text)  # removing commas never removes a newline, so line numbers hold
    for p in numbers:
        lines.update(plain.count("\n", 0, m.start()) + 1 for m in p.finditer(plain))
    return sorted(lines)


def check_denylist(texts: Mapping[str, str], entries: Sequence[str]) -> list[Finding]:
    words, numbers = _compile(entries)
    findings = []
    for name, text in texts.items():
        for lineno in _match_lines(text, words, numbers):
            findings.append(
                Finding("denylist", name, f"line {lineno} matches a private denylist entry")
            )
    return findings


def mask(text: str, entries: Sequence[str]) -> str:
    """text with every denylist match replaced by asterisks, so findings never print one."""
    words, numbers = _compile(entries)
    for p in words:
        text = p.sub(lambda m: "*" * len(m.group()), text)
    if any(p.search(_plain(text)) for p in numbers):
        text = _plain(text)
        for p in numbers:
            text = p.sub(lambda m: "*" * len(m.group()), text)
    return text


# --- git plumbing ----------------------------------------------------------------------------


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def _as_text(data: bytes) -> str:
    """Text to run the denylist over. UTF-8 and UTF-16 text decode as such; anything else is
    binary and is searched raw, both as single bytes and as UTF-16 in either alignment."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    head = data[:8192]
    if b"\0" not in head:
        return data.decode("utf-8", errors="replace")
    if len(head) >= 4 and head[1::2].count(0) >= len(head[1::2]) * 0.9:
        return data.decode("utf-16-le", errors="replace")
    if len(head) >= 4 and head[0::2].count(0) >= len(head[0::2]) * 0.9:
        return data.decode("utf-16-be", errors="replace")
    return "\n".join(
        (
            data.decode("latin-1"),
            data.decode("utf-16-le", errors="replace"),
            data[1:].decode("utf-16-le", errors="replace"),
        )
    )


def _check_files(files: Mapping[str, bytes], entries: Sequence[str] | None) -> list[Finding]:
    findings = check_paths(files) + check_magic(files) + check_markers(files)
    if entries is not None:
        texts = {p: _as_text(d) for p, d in files.items()}
        texts.update({f"(file name) {p}": p for p in files})
        findings += check_denylist(texts, entries)
    return findings


# Added, copied, modified, renamed and type-changed (e.g. a symlink replaced by a file).
CHANGED = "--diff-filter=ACMRT"


def staged_files() -> dict[str, bytes]:
    names = git("diff", "--cached", "--name-only", "-z", CHANGED).split(b"\0")
    return {n.decode(): git("show", f":{n.decode()}") for n in names if n}


def _is_commit(sha: str) -> bool:
    r = subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True)
    return r.returncode == 0


def _is_remote(name: str | None) -> bool:
    return bool(name) and name in git("remote").decode().split()


def commits_in_range(old: str, new: str, remote: str | None = None) -> list[str]:
    """Commits a push of new would send. With old unknown (a new branch or tag, or a forced push
    over commits we don't have), that is everything not already on that remote; pushing to a
    URL rather than a named remote checks the whole history."""
    if new == ZERO_SHA:  # branch deletion: nothing to check
        return []
    if old != ZERO_SHA and _is_commit(old):
        out = git("rev-list", f"{old}..{new}")
    elif _is_remote(remote):
        out = git("rev-list", new, "--not", f"--remotes={remote}")
    else:
        out = git("rev-list", new)
    return out.decode().split()


def commit_files(sha: str) -> dict[str, bytes]:
    """Files a commit adds or changes. A merge is compared with each parent (-m), so content
    added while resolving it is checked too."""
    args = ["-m", "--root", "--no-commit-id", "-r", "--name-only", "-z", CHANGED, sha]
    names = git("diff-tree", *args).split(b"\0")
    return {n.decode(): git("show", f"{sha}:{n.decode()}") for n in names if n}


def tag_message(sha: str) -> str | None:
    """An annotated tag's message (not its tagger line), or None if sha is not a tag."""
    kind = git("cat-file", "-t", sha).decode().strip()
    if kind != "tag":
        return None
    raw = git("cat-file", "tag", sha).decode("utf-8", errors="replace")
    return raw.split("\n\n", 1)[1] if "\n\n" in raw else ""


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


def check_refs(refs: Mapping[str, str], entries: Sequence[str] | None) -> list[Finding]:
    """Ref names and annotated tag messages, which a push publishes as well as commits."""
    if entries is None:
        return []
    texts = {}
    for name, sha in refs.items():
        texts[f"(ref name) {name}"] = name
        message = tag_message(sha) if sha != ZERO_SHA else None
        if message is not None:
            texts[f"(tag message) {name}"] = message
    return check_denylist(texts, entries)


_TOKEN_RUN = re.compile(r"[A-Za-z0-9_+=-]{16,}")


def _hide_tokens(path: str) -> str:
    """gitleaks redacts the secret but not the path: hide any long letter-and-digit run in it."""

    def hide(m: re.Match[str]) -> str:
        run = m.group(0)
        has_letter = any(c.isalpha() for c in run)
        has_digit = any(c.isdigit() for c in run)
        return "*****" if has_letter and has_digit else run

    return _TOKEN_RUN.sub(hide, path)


def gitleaks(*args: str, entries: Sequence[str] | None = None) -> int:
    """Run gitleaks with the secret redacted, then name each finding's commit, file, line and rule.

    Only those fields are read from gitleaks' JSON report, never the matched text or its line.
    """
    exe = shutil.which("gitleaks")
    if not exe:
        raise SetupError("gitleaks is not installed (brew install gitleaks)")
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "gitleaks.json"
        code = subprocess.run(
            [exe, *args, "--redact", "--no-banner", "--log-level", "warn"]
            + ["--report-format", "json", "--report-path", str(report)]
        ).returncode
        try:
            leaks = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            leaks = []
    if not isinstance(leaks, list):
        leaks = []
    named = 0
    for leak in leaks:
        if not isinstance(leak, dict):
            continue
        commit = str(leak.get("Commit") or "")[:12]
        where = f"{commit}: " if commit else ""
        path = _hide_tokens(str(leak.get("File") or "?"))
        if entries:
            path = mask(path, entries)
        line = leak.get("StartLine", "?")
        rule = leak.get("RuleID", "?")
        print(f"data guard: [gitleaks] {where}{path}:{line}: rule {rule}", file=sys.stderr)
        named += 1
    if code != 0 and not named:
        print(f"data guard: [gitleaks] refused (exit {code}); details unavailable", file=sys.stderr)
    return code


# --- command line ----------------------------------------------------------------------------


def _report(findings: Sequence[Finding], entries: Sequence[str] | None = None) -> int:
    for f in findings:
        path = mask(f.path, entries) if entries else f.path
        print(f"data guard: [{f.check}] {path}: {f.detail}", file=sys.stderr)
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
    options = {}
    for flag in ("--remote", "--ref"):
        if flag in args:
            i = args.index(flag)
            options[flag] = args[i + 1] if i + 1 < len(args) else ""
            del args[i : i + 2]
    if not args:
        print(__doc__, file=sys.stderr)
        return 2
    mode, rest = args[0], args[1:]
    try:
        entries = None
        if use_denylist:
            entries = load_denylist(Path(os.environ.get("DUCKETS_DENYLIST", DEFAULT_DENYLIST)))
        if mode == "staged":
            code = _report(_check_files(staged_files(), entries), entries)
            leaks = gitleaks("git", "--pre-commit", "--staged", entries=entries)
            return code or (1 if leaks else 0)
        if mode == "msg":
            message = Path(rest[0]).read_text(encoding="utf-8", errors="replace")
            # Lines starting with # are kept: git keeps them with -m and -F. Only the diff that
            # `git commit -v` appends below the scissors line is dropped (pre-commit checked it).
            message = message.split(SCISSORS, 1)[0]
            if entries is None:
                return 0
            return _report(check_denylist({"(commit message)": message}, entries), entries)
        if mode == "range":
            old, new = rest
            shas = commits_in_range(old, new, options.get("--remote"))
            refs = {options["--ref"]: new} if options.get("--ref") else {}
            code = _report(check_refs(refs, entries) + check_commits(shas, entries), entries)
            if not shas:
                return code
            leaks = gitleaks("git", f"--log-opts={' '.join(shas)} --no-walk -m", entries=entries)
            return code or (1 if leaks else 0)
        if mode == "all":
            shas = git("rev-list", "--all").decode().split()
            listing = git("for-each-ref", "--format=%(objectname) %(refname)").decode()
            refs = {name: sha for sha, name in (ln.split(" ", 1) for ln in listing.splitlines())}
            code = _report(check_refs(refs, entries) + check_commits(shas, entries), entries)
            leaks = gitleaks("git", "--log-opts=--all --full-history -m", entries=entries)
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
