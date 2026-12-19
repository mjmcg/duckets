"""Tests for the data guard. Only made-up words and numbers appear here."""

import hashlib
import importlib.util
import os
import string
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "guard" / "datacheck.py"
HOOKS = REPO / "scripts" / "guard" / "hooks"

_spec = importlib.util.spec_from_file_location("datacheck", SCRIPT)
datacheck = importlib.util.module_from_spec(_spec)
sys.modules["datacheck"] = datacheck
_spec.loader.exec_module(datacheck)

check_paths = datacheck.check_paths
check_markers = datacheck.check_markers
check_denylist = datacheck.check_denylist
load_denylist = datacheck.load_denylist
DenylistError = datacheck.DenylistError


# --- unit checks -----------------------------------------------------------------------------


def test_quicken_bundle_member_blocked():
    assert [f.check for f in check_paths(["x/Home.QUICKEN/data"])] == ["blocked-type"]


def test_csv_allowed_only_in_synthetic_fixtures():
    assert check_paths(["tests/fixtures/synthetic/a.csv"]) == []
    assert len(check_paths(["docs/a.csv"])) == 1


def test_images_only_in_brand():
    assert check_paths(["assets/brand/reggie.png"]) == []
    assert len(check_paths(["docs/screenshot.png"])) == 1


def test_fixture_without_marker_refused():
    files = {"tests/fixtures/synthetic/a.csv": b"a,b\n1,2\n"}
    assert [f.check for f in check_markers(files)] == ["no-marker"]
    ok = {"tests/fixtures/synthetic/a.csv": b"# DUCKETS-SYNTHETIC-DATA\na,b\n"}
    assert check_markers(ok) == []


def test_denylist_whole_words_only():
    e = ["Zelda", "Bram"]
    assert check_denylist({"f": "Zeldarian bramble"}, e) == []
    assert len(check_denylist({"f": "ZELDA's plan"}, e)) == 1


def test_denylist_numbers_ignore_commas_and_dollars():
    e = ["9,876,543"]
    assert len(check_denylist({"f": "bal=9876543"}, e)) == 1
    assert len(check_denylist({"f": "$9,876,543.00"}, e)) == 1
    assert check_denylist({"f": "19876543"}, e) == []


def test_finding_never_echoes_match():
    (f,) = check_denylist({"f": "line1\nZelda here"}, ["Zelda"])
    assert "Zelda" not in f.detail and "2" in f.detail


def test_denylist_missing_empty_or_short_entry(tmp_path):
    for content in (None, "# only a comment\n", "Al\n"):
        p = tmp_path / "d.txt"
        if p.exists():
            p.unlink()
        if content is not None:
            p.write_text(content)
        with pytest.raises(DenylistError):
            load_denylist(p)


# --- hooks, in a throwaway repo --------------------------------------------------------------


def _git(cwd, *args, check=True, env=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=check, capture_output=True, text=True
    )


@pytest.fixture
def denylist(tmp_path):
    p = tmp_path / "denylist.txt"
    p.write_text("# test denylist\nZelda\n9,876,543\n")
    return p


@pytest.fixture
def env(denylist):
    e = dict(os.environ)
    e["DUCKETS_DENYLIST"] = str(denylist)
    return e


@pytest.fixture
def repo(tmp_path, env):
    r = tmp_path / "work"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main", env=env)
    _git(r, "config", "user.email", "test@example.invalid", env=env)
    _git(r, "config", "user.name", "Test", env=env)
    _git(r, "config", "core.hooksPath", str(HOOKS), env=env)
    return r


@pytest.fixture
def bare_remote(tmp_path, repo, env):
    b = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(b), env=env)
    _git(repo, "remote", "add", "origin", str(b), env=env)
    return b


def _commit(repo, env, name, text, msg="add", verify=True):
    (repo / name).write_text(text)
    _git(repo, "add", name, env=env)
    args = ["commit", "-q", "-m", msg] + ([] if verify else ["--no-verify"])
    return _git(repo, *args, check=False, env=env)


def test_clean_commit_passes(repo, env):
    r = _commit(repo, env, "ok.txt", "nothing personal here\n")
    assert r.returncode == 0, r.stderr


def test_hook_blocks_commit_with_denylisted_word(repo, env):
    r = _commit(repo, env, "note.txt", "ask Zelda about it\n")
    assert r.returncode != 0
    assert "Zelda" not in r.stdout + r.stderr


def test_hook_blocks_commit_message(repo, env):
    r = _commit(repo, env, "ok.txt", "fine\n", msg="fix Zelda's balance")
    assert r.returncode != 0


def test_hook_blocks_renamed_csv(repo, env):
    assert _commit(repo, env, "ok.txt", "fine\n").returncode == 0
    _git(repo, "mv", "ok.txt", "ok.csv", env=env)
    r = _git(repo, "commit", "-q", "-m", "rename", check=False, env=env)
    assert r.returncode != 0
    assert "blocked-type" in r.stdout + r.stderr


def test_pre_push_new_branch_checks_all_new_commits(repo, env, bare_remote):
    assert _commit(repo, env, "a.txt", "clean\n").returncode == 0
    assert _git(repo, "push", "-q", "origin", "main", check=False, env=env).returncode == 0
    assert _commit(repo, env, "b.txt", "Zelda\n", msg="sneak", verify=False).returncode == 0
    sneak = _git(repo, "rev-parse", "--short", "HEAD", env=env).stdout.strip()
    _git(repo, "checkout", "-q", "-b", "feature", env=env)
    r = _git(repo, "push", "origin", "feature", check=False, env=env)
    assert r.returncode != 0
    assert sneak in r.stdout + r.stderr


def test_missing_denylist_stops_commit(repo, env, tmp_path):
    env = dict(env, DUCKETS_DENYLIST=str(tmp_path / "nope.txt"))
    r = _commit(repo, env, "ok.txt", "fine\n")
    assert r.returncode != 0
    assert "denylist" in (r.stdout + r.stderr).lower()


# --- final-review findings: unit checks --------------------------------------------------------

check_magic = getattr(datacheck, "check_magic", None)
mask = getattr(datacheck, "mask", None)


@pytest.mark.parametrize(
    "text", ["[100,9876543]", "2025-12-31,9876543.00,x", "US$9876543", "amt:9,876,543"]
)
def test_number_found_next_to_commas_and_symbols(text):
    assert len(check_denylist({"f": text}, ["9,876,543"])) == 1


def test_number_not_found_inside_longer_number():
    assert check_denylist({"f": "1,009,876,543"}, ["9,876,543"]) == []


@pytest.mark.parametrize("text", ["zelda_ira = 1", "Zelda_W2.txt", "Zelda2025", "x-zelda-y"])
def test_name_found_next_to_underscores_and_digits(text):
    assert len(check_denylist({"f": text}, ["Zelda"])) == 1


def test_multi_word_entry_across_whitespace_and_lines():
    e = ["Acme Widgets"]
    assert len(check_denylist({"f": "Acme  Widgets"}, e)) == 1
    (f,) = check_denylist({"f": "one\nAcme\nWidgets"}, e)
    assert "2" in f.detail


def test_denylist_with_bom(tmp_path):
    p = tmp_path / "d.txt"
    p.write_bytes("﻿Zelda\n".encode())
    assert load_denylist(p) == ["Zelda"]


def test_utf16_text_is_scanned():
    data = "notes about Zelda\n".encode("utf-16")
    findings = datacheck._check_files({"notes.txt": data}, ["Zelda"])
    assert [f.check for f in findings] == ["denylist"]


def test_binary_is_scanned_raw():
    data = b"\x00\x01\x02 header Zelda \x00\x00" + "Bram".encode("utf-16-le")
    findings = datacheck._check_files({"blob.bin": data}, ["Zelda", "Bram"])
    assert len([f for f in findings if f.check == "denylist"]) >= 1


@pytest.mark.parametrize(
    "path,data",
    [
        ("data", b"SQLite format 3\x00" + b"\x00" * 100),
        ("notes.txt", b"%PDF-1.7\n"),
        ("bundle", b"PK\x03\x04" + b"\x00" * 30),
        ("old", bytes.fromhex("D0CF11E0A1B11AE1") + b"\x00" * 8),
        ("pic", b"\x89PNG\r\n\x1a\n" + b"\x00" * 8),
        ("photo", b"\xff\xd8\xff\xe0" + b"\x00" * 8),
        ("movie", b"\x00\x00\x00\x18ftypheic" + b"\x00" * 8),
        ("archive", b"\x1f\x8b\x08\x00" + b"\x00" * 8),
    ],
)
def test_magic_bytes_blocked(path, data):
    assert [f.check for f in check_magic({path: data})] == ["blocked-content"]


def test_magic_png_allowed_in_brand():
    assert check_magic({"assets/brand/reggie.png": b"\x89PNG\r\n\x1a\n"}) == []


@pytest.mark.parametrize(
    "path",
    [
        "duckets.sqlite3-wal",
        "x.db-journal",
        "a.zip",
        "a.docx",
        "a.tiff",
        "a.numbers",
        "a.svg",
        "a.mov",
        "a.ods",
        "a.gz",
    ],
)
def test_more_blocked_extensions(path):
    assert len(check_paths([path])) == 1


def test_mask_hides_entries():
    assert mask("notes-zelda.txt", ["Zelda"]) == "notes-*****.txt"


# --- final-review findings: hooks ---------------------------------------------------------------


def test_type_change_symlink_to_file_blocked(repo, env):
    os.symlink("target", repo / "link.txt")
    _git(repo, "add", "link.txt", env=env)
    assert _git(repo, "commit", "-q", "-m", "link", check=False, env=env).returncode == 0
    (repo / "link.txt").unlink()
    (repo / "link.txt").write_text("Zelda 9,876,543\n")
    _git(repo, "add", "link.txt", env=env)
    r = _git(repo, "commit", "-q", "-m", "swap", check=False, env=env)
    assert r.returncode != 0


def test_evil_merge_blocked_at_push(repo, env, bare_remote):
    assert _commit(repo, env, "a.txt", "clean\n").returncode == 0
    _git(repo, "checkout", "-q", "-b", "side", env=env)
    assert _commit(repo, env, "b.txt", "clean b\n").returncode == 0
    _git(repo, "checkout", "-q", "main", env=env)
    assert _commit(repo, env, "c.txt", "clean c\n").returncode == 0
    _git(repo, "merge", "-q", "--no-commit", "--no-ff", "side", env=env)
    (repo / "evil.txt").write_text("Zelda\n")
    _git(repo, "add", "evil.txt", env=env)
    _git(repo, "commit", "-q", "--no-verify", "-m", "merge side", env=env)
    r = _git(repo, "push", "origin", "main", check=False, env=env)
    assert r.returncode != 0


def test_commit_message_hash_line_kept_by_git_is_checked(repo, env):
    (repo / "ok.txt").write_text("fine\n")
    _git(repo, "add", "ok.txt", env=env)
    r = _git(repo, "commit", "-q", "-m", "fix", "-m", "# Zelda notes", check=False, env=env)
    assert r.returncode != 0


def test_push_to_second_remote_checks_commits_on_other_remotes(repo, env, bare_remote, tmp_path):
    assert _commit(repo, env, "a.txt", "Zelda\n", verify=False).returncode == 0
    _git(repo, "push", "-q", "--no-verify", "origin", "main", env=env)
    public = tmp_path / "public.git"
    _git(tmp_path, "init", "-q", "--bare", str(public), env=env)
    _git(repo, "remote", "add", "public", str(public), env=env)
    r = _git(repo, "push", "public", "main", check=False, env=env)
    assert r.returncode != 0


def test_annotated_tag_message_checked_at_push(repo, env, bare_remote):
    assert _commit(repo, env, "a.txt", "clean\n").returncode == 0
    assert _git(repo, "push", "-q", "origin", "main", check=False, env=env).returncode == 0
    _git(repo, "tag", "-a", "v1", "-m", "release for Zelda", env=env)
    r = _git(repo, "push", "origin", "v1", check=False, env=env)
    assert r.returncode != 0


def test_file_name_finding_is_masked(repo, env):
    r = _commit(repo, env, "notes-zelda.txt", "clean\n")
    assert r.returncode != 0
    out = (r.stdout + r.stderr).lower()
    assert "zelda" not in out and "notes-" in out


def test_branch_name_checked_at_push(repo, env, bare_remote):
    assert _commit(repo, env, "a.txt", "clean\n").returncode == 0
    _git(repo, "checkout", "-q", "-b", "zelda-notes", env=env)
    r = _git(repo, "push", "origin", "zelda-notes", check=False, env=env)
    assert r.returncode != 0
    guard = [ln for ln in (r.stdout + r.stderr).splitlines() if ln.startswith("data guard")]
    assert any("(ref name)" in ln for ln in guard)
    assert not any("zelda" in ln.lower() for ln in guard)


def test_webp_by_content(tmp_path):
    data = b"RIFF\x00\x00\x00\x00WEBPVP8 "
    assert len(check_magic({"x": data})) == 1
    assert check_magic({"assets/brand/x": data}) == []


def test_number_not_found_inside_a_hash():
    assert check_denylist({"f": "url = /cb8c3d9876543df2f/x"}, ["9,876,543"]) == []
    assert len(check_denylist({"f": "bal_9876543"}, ["9,876,543"])) == 1


# --- account numbers written with spaces or dashes -------------------------------------------

ACCOUNT_FORMS = ["9876543210", "9876-543-210", "9876 543 210"]


@pytest.mark.parametrize("entry", ACCOUNT_FORMS)
@pytest.mark.parametrize(
    "text", ["acct 9876543210 x", "acct 9876-543-210 x", "acct 9876 543 210 x", "#98-76-54-3210"]
)
def test_account_number_found_however_it_is_separated(entry, text):
    assert len(check_denylist({"f": text}, [entry])) == 1


def test_separated_account_number_not_found_inside_longer_number():
    e = ["9876543210"]
    assert check_denylist({"f": "19876-543-210"}, e) == []
    assert check_denylist({"f": "9876 543 2101"}, e) == []
    assert check_denylist({"f": "id cb9876-543-210df"}, e) == []


def test_short_numbers_and_amounts_keep_exact_forms():
    assert check_denylist({"f": "98 765"}, ["98765"]) == []
    assert check_denylist({"f": "9 876 543"}, ["$9,876,543"]) == []


def test_mask_hides_separated_account_number():
    assert mask("acct 9876-543-210 x", ["9876543210"]) == "acct ************ x"


def _fake_token() -> str:
    """A made-up GitHub-style token, built at run time so this file holds no secret-shaped text."""
    alphabet = string.ascii_letters + string.digits
    n = int(hashlib.sha256(b"duckets-made-up").hexdigest(), 16)
    chars = ""
    while len(chars) < 36:
        n, r = divmod(n, 62)
        chars += alphabet[r]
    return "ghp" + "_" + chars


FAKE_TOKEN = _fake_token()


def test_gitleaks_finding_names_file_line_and_rule(repo, env):
    r = _commit(repo, env, "settings.txt", f"one\ntoken = {FAKE_TOKEN}\n")
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "data guard: [gitleaks] settings.txt:2: rule github-pat" in out
    assert FAKE_TOKEN not in out
    assert FAKE_TOKEN[4:] not in out


def test_gitleaks_finding_at_push_names_commit(repo, env, bare_remote):
    r = _commit(repo, env, "settings.txt", f"token = {FAKE_TOKEN}\n", verify=False)
    assert r.returncode == 0
    sha = _git(repo, "rev-parse", "HEAD", env=env).stdout.strip()
    r = _git(repo, "push", "origin", "main", check=False, env=env)
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert f"data guard: [gitleaks] {sha[:12]}: settings.txt:1: rule github-pat" in out
    assert FAKE_TOKEN[4:] not in out


def test_gitleaks_finding_path_is_masked(repo, env):
    r = _commit(repo, env, "Zelda.txt", f"token = {FAKE_TOKEN}\n")
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "Zelda" not in out
    assert "data guard: [gitleaks] " in out


def test_gitleaks_finding_path_hides_a_token_in_the_file_name(repo, env):
    r = _commit(repo, env, f"{FAKE_TOKEN}.txt", f"token = {FAKE_TOKEN}\n")
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "data guard: [gitleaks] *****.txt:1: rule github-pat" in out
    assert FAKE_TOKEN[4:] not in out


def test_gitleaks_failure_without_a_report_still_explains(tmp_path, monkeypatch, capsys):
    fake = tmp_path / "gitleaks"
    fake.write_text("#!/bin/sh\nexit 3\n")
    fake.chmod(0o755)
    monkeypatch.setattr(datacheck.shutil, "which", lambda name: str(fake))
    assert datacheck.gitleaks("git", "--pre-commit", "--staged") == 3
    assert "data guard: [gitleaks] refused (exit 3); details unavailable" in capsys.readouterr().err


def test_gitleaks_clean_run_prints_nothing(tmp_path, monkeypatch, capsys):
    fake = tmp_path / "gitleaks"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setattr(datacheck.shutil, "which", lambda name: str(fake))
    assert datacheck.gitleaks("git", "--pre-commit", "--staged") == 0
    assert capsys.readouterr().err == ""
