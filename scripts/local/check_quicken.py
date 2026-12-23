"""First real read of a Quicken file: prints counts only (no path, names, amounts or numbers).

Run it with ``uv run python scripts/local/check_quicken.py <name>.quicken``. The database is a
temporary folder that is removed afterwards; the denylist comes from DUCKETS_DENYLIST or the
default, as for any read.
"""

import base64
import os
import sys
import tempfile
from pathlib import Path

from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_quicken_path
from duckets.importers.pipeline import read_quicken_now, summary_lines
from duckets.settings import Settings


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("Usage: check_quicken.py <bundle>", file=sys.stderr)
        return 2
    try:
        return _check(Path(argv[0]).expanduser().resolve())
    except Exception as error:
        print(f"Unexpected error: {type(error).__name__}", file=sys.stderr)
        return 1


def _check(bundle: Path) -> int:
    with tempfile.TemporaryDirectory() as data_dir, tempfile.TemporaryDirectory() as key_dir:
        key_file = Path(key_dir) / "server.key"  # Throwaway: never the install's own key.
        key_file.write_bytes(base64.b64encode(os.urandom(32)))
        settings = Settings(data_dir=Path(data_dir), key_file=key_file, prices_enabled=False)
        registry = HouseholdRegistry(settings)
        try:
            household = registry.open(registry.create("Local Quicken check"))
            with household.writing(), household.factory() as session:
                set_quicken_path(session, bundle)
                session.commit()
            result = read_quicken_now(household, settings)
            for line in summary_lines(household, result):
                print(line)
        finally:
            registry.close()
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
