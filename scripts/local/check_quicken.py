"""First real read of a Quicken file: prints counts only (no path, names, amounts or numbers).

Run it with ``uv run python scripts/local/check_quicken.py <name>.quicken``. The database is a
temporary folder that is removed afterwards; the denylist comes from DUCKETS_DENYLIST or the
default, as for any read.
"""

import sys
import tempfile
from pathlib import Path

from duckets.db import make_engine, migrate, session_factory
from duckets.importers.pipeline import read_quicken_now, summary_lines
from duckets.settings import Settings


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("Usage: check_quicken.py <bundle>", file=sys.stderr)
        return 2
    try:
        return _check(Path(argv[0]))
    except Exception as error:
        print(f"Unexpected error: {type(error).__name__}", file=sys.stderr)
        return 1


def _check(bundle: Path) -> int:
    with tempfile.TemporaryDirectory() as data_dir:
        settings = Settings(data_dir=Path(data_dir), quicken_path=bundle, prices_enabled=False)
        engine = make_engine(settings.db_path)
        try:
            migrate(engine)
            factory = session_factory(engine)
            result = read_quicken_now(settings, factory)
            for line in summary_lines(factory, result):
                print(line)
        finally:
            engine.dispose()
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
