"""Copy Wealthfolio's in-scope engine scenarios and kernel goldens into Duckets' tests.

Usage: uv run python scripts/engine/import_wealthfolio_fixtures.py <wealthfolio-clone>

The clone must be checked out at COMMIT. Scenarios outside Phase 1's scope are not copied;
SCOPE.yaml records every scenario as run (by the task that makes it pass) or skipped (with
the reason). Rerun after moving to a new Wealthfolio commit, then review the diff.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

COMMIT = "b756a987c23852221c9af1f385296a2ee92d8d90"
SOURCE = "crates/portfolio-engine/tests/fixtures"
DEST = Path(__file__).resolve().parents[2] / "tests" / "engine" / "fixtures" / "wealthfolio"
HEADER = (
    "# Copied from Wealthfolio (https://github.com/afadil/wealthfolio), {path} at commit "
    "b756a98, AGPL-3.0. Copyright the Wealthfolio contributors.{note}\n"
)
# Asset ids or symbols that collide with the private denylist, renamed consistently in a
# scenario and its golden (see the plan's "If the data guard refuses a copied fixture").
RENAMES: dict[str, str] = {}
# Scenarios skipped because a non-renamable value collides with the private denylist.
DENYLIST_SKIPS: set[str] = set()
TASK_ORDER = ("core", "splits", "transfers", "adjustments", "holdings")


def skip_reason(s: dict, golden: Path) -> str | None:
    acts = s.get("activities") or []
    ccys = {s.get("policy", {}).get("base_currency", "USD")}
    ccys |= {a.get("currency", "USD") for a in s.get("accounts", [])}
    ccys |= {a.get("quote_ccy", "USD") for a in s.get("assets", [])}
    ccys |= {a["currency"] for a in acts if a.get("currency")}
    itypes = {a.get("instrument_type", "EQUITY") for a in s.get("assets", [])}
    atypes = {a.get("account_type", "SECURITIES") for a in s.get("accounts", [])}
    methods = {str(a.get("cost_basis_method", "FIFO")).upper() for a in s.get("accounts", [])}
    subtypes = {str(a.get("subtype", "")).upper() for a in acts}
    if s["id"] in DENYLIST_SKIPS:
        return "collides with the private denylist"
    if not golden.exists():
        return "no kernel golden (shell-level scenario)"
    if (ccys - {"USD", ""}) or s.get("fx_rates"):
        return "foreign currency (Phase 1 is USD only)"
    if methods & {"LIFO", "HIFO"}:
        return "LIFO/HIFO (not a Quicken method in Phase 1)"
    if "OPTION" in itypes:
        return "options"
    if "CRYPTO" in itypes or "CRYPTOCURRENCY" in atypes:
        return "crypto"
    if "CREDIT_CARD" in atypes:
        return "credit card accounts"
    if subtypes & {"CONVERSION_IN", "CONVERSION_OUT"}:
        return "conversions (R7.5, deferred to Plan 3's corporate actions)"
    if re.search(r'quantity: "-', golden.read_text()):
        return "short positions (Phase 1 relieves only what is held)"
    return None


def task_for(s: dict) -> str:
    """The latest task whose behaviour the scenario needs."""
    acts = s.get("activities") or []
    types = {a.get("type") for a in acts}
    subtypes = {str(a.get("subtype", "")).upper() for a in acts}
    modes = {a.get("tracking_mode", "TRANSACTIONS") for a in s.get("accounts", [])}
    if "HOLDINGS" in modes or s.get("observed_snapshots"):
        return "holdings"
    if subtypes & {"RETURN_OF_CAPITAL", "NOTIONAL_DISTRIBUTION"}:
        return "adjustments"
    if types & {"TRANSFER_IN", "TRANSFER_OUT"}:
        return "transfers"
    if "SPLIT" in types:
        return "splits"
    return "core"


def _rename(text: str) -> tuple[str, bool]:
    changed = False
    for old, new in RENAMES.items():
        text, n = re.subn(rf"\b{re.escape(old)}\b", new, text)
        changed |= n > 0
    return text, changed


def _copy(src: Path, dest: Path, rel: str) -> None:
    text, renamed = _rename(src.read_text())
    note = " Modified for Duckets: asset ids renamed." if renamed else ""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(HEADER.format(path=rel, note=note) + text)


def main(clone: Path) -> int:
    head = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    if head != COMMIT:
        print(f"the clone is at {head or '?'}, not {COMMIT}", file=sys.stderr)
        return 2
    fixtures = clone / SOURCE
    if (DEST / "scenarios").exists():
        shutil.rmtree(DEST / "scenarios")
    if (DEST / "goldens").exists():
        shutil.rmtree(DEST / "goldens")
    run: dict[str, list[str]] = {task: [] for task in TASK_ORDER}
    skipped: dict[str, str] = {}
    for path in sorted(fixtures.glob("scenarios/*/*.yaml")):
        scenario = yaml.safe_load(path.read_text())
        sid = scenario["id"]
        golden = fixtures / "goldens" / "kernel" / f"{sid}.snap"
        reason = skip_reason(scenario, golden)
        if reason:
            skipped[sid] = reason
            continue
        run[task_for(scenario)].append(sid)
        family = path.parent.name
        _copy(path, DEST / "scenarios" / family / path.name, f"{SOURCE}/scenarios/{family}")
        _copy(golden, DEST / "goldens" / golden.name, f"{SOURCE}/goldens/kernel")
    scope = {"commit": COMMIT, "run": run, "skipped": dict(sorted(skipped.items()))}
    (DEST / "SCOPE.yaml").write_text(
        "# Which Wealthfolio scenarios Duckets runs, and why the others are skipped.\n"
        + yaml.safe_dump(scope, sort_keys=False, width=100)
    )
    total = sum(len(v) for v in run.values())
    print(
        f"run {total} ({', '.join(f'{k} {len(v)}' for k, v in run.items())}), "
        f"skipped {len(skipped)}"
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(Path(sys.argv[1]).expanduser()))
