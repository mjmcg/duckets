"""Tests for the data guard. Only made-up words and numbers appear here."""

import importlib.util
import os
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
