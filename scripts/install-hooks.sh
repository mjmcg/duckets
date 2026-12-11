#!/bin/sh
# Install the Duckets data guard for this clone. Run once after cloning.
set -e
cd "$(git rev-parse --show-toplevel)"
if ! command -v gitleaks >/dev/null 2>&1; then
  echo "gitleaks is required: brew install gitleaks" >&2
  exit 1
fi
python3 - <<'PY'
import os, sys
sys.path.insert(0, "scripts/guard")
import datacheck
path = os.environ.get("DUCKETS_DENYLIST", datacheck.DEFAULT_DENYLIST)
try:
    n = len(datacheck.load_denylist(datacheck.Path(path)))
except datacheck.DenylistError as e:
    sys.exit(f"{e}\nCreate it with one private string per line (names, employers, address,\n"
             "account numbers, distinctive amounts), mode 600, outside this repo.")
print(f"denylist: {n} entries")
PY
git config core.hooksPath scripts/guard/hooks
echo "data guard installed (core.hooksPath = scripts/guard/hooks)"
