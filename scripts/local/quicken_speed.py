"""Time a full Quicken read using only a temporary, made-up household.

Run from the checkout with ``uv run python scripts/local/quicken_speed.py --years 20``.
The first three timings isolate the named calls; the second read is the entire unchanged sync.
"""

import argparse
import base64
import os
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import read_settings, set_quicken_path
from duckets.importers import pipeline
from duckets.importers.quicken.importer import import_quicken
from duckets.portfolio.runner import run_engine
from duckets.settings import Settings

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.quicken import synth  # noqa: E402

_LAST_YEAR = 2025


def _categories() -> tuple[synth.SCategory, ...]:
    categories = []
    for index in range(60):
        parent = None
        if index >= 12:
            parent = f"cat-{4 + (index - 12) // 6:02}"
        elif index >= 4:
            parent = f"cat-{(index - 4) // 2:02}"
        categories.append(synth.SCategory(f"cat-{index:02}", f"Category {index:02}", parent))
    return tuple(categories)


def _banking_transactions(
    year: int, accounts: tuple[synth.SAccount, ...], leaves: tuple[synth.SCategory, ...]
) -> Iterator[synth.STxn]:
    start = date(year, 1, 1)
    for index in range(3600):
        account = accounts[(index + index // len(accounts)) % len(accounts)]
        day = start + timedelta(days=index * 365 // 3600)
        parts = 1 if index % 3 else 2 + index % 2
        tags = (f"Tag {index // 10 % 10:02}",) if index % 10 == 0 else ()
        lines = tuple(
            synth.SLine(
                Decimal(-30 // parts),
                leaves[(index // 3 + part) % len(leaves)].guid,
                tags if part == 0 else (),
            )
            for part in range(parts)
        )
        yield synth.STxn(f"cash-{year}-{index:04}", account.guid, 1, day, -30, lines=lines)

    for index in range(100):
        day = start + timedelta(days=index * 365 // 100)
        left, right = f"out-{year}-{index:02}", f"in-{year}-{index:02}"
        tags = (f"Tag {index // 10:02}",) if index % 10 == 0 else ()
        for key, other, account, amount in (
            (left, right, accounts[index % len(accounts)], -100),
            (right, left, accounts[(index + 1) % len(accounts)], 100),
        ):
            yield synth.STxn(
                key,
                account.guid,
                1,
                day,
                amount,
                transfer=other,
                lines=(synth.SLine(Decimal(amount), tags=tags, transfer=True),),
            )


def _history(years: int) -> synth.SynthQuicken:
    accounts = tuple(
        synth.SAccount(f"acct-{i:02}", f"Account {i:02}", kind)
        for i, kind in enumerate(
            ["CHECKING"] * 10 + ["CREDITCARD"] * 10 + ["BROKERAGENORMAL"] * 10, 1
        )
    )
    securities = tuple(
        synth.SSecurity(f"sec-{i:02}", f"Security {i:02}", f"fund{i}", 7) for i in range(1, 6)
    )
    positions = tuple(
        synth.SPosition(f"{account.guid}-{security.guid}", account.guid, security.guid)
        for account in accounts[20:]
        for security in securities
    )
    categories = _categories()
    transactions, quotes, lots, assignments = [], [], [], []
    for year in range(_LAST_YEAR - years + 1, _LAST_YEAR + 1):
        transactions.extend(_banking_transactions(year, accounts[:20], categories[12:]))
        for month in range(1, 13):
            buy_day, sell_day = date(year, month, 5), date(year, month, 20)
            for position in positions:
                key = f"{position.guid}-{year}-{month:02}"
                buy, sell = f"buy-{key}", f"sell-{key}"
                transactions.append(
                    synth.STxn(buy, position.account, 3, buy_day, -100, 10, position.guid)
                )
                transactions.append(
                    synth.STxn(sell, position.account, 19, sell_day, 60, -5, position.guid)
                )
                lots.append(synth.SLot(f"lot-{key}", position.guid, buy_day, 10, 100, 5, 50))
                assignments.append(synth.SLotAssignment(f"link-{key}", buy, sell, 5))
            quotes.extend(
                synth.SQuote(security.guid, date(year, month, 28), 12) for security in securities
            )
    return synth.SynthQuicken(
        accounts=accounts,
        securities=securities,
        quotes=tuple(quotes),
        positions=positions,
        transactions=tuple(transactions),
        lots=tuple(lots),
        lot_assignments=tuple(assignments),
        categories=categories,
    )


def _benchmark(folder: Path, years: int) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="duckets-quicken-speed-key-") as key_dir:
        key_file = Path(key_dir) / "server.key"  # Throwaway: never the install's own key.
        key_file.write_bytes(base64.b64encode(os.urandom(32)))
        return _timings(folder, years, key_file)


def _timings(folder: Path, years: int, key_file: Path) -> list[str]:
    bundle = synth.build_quicken(folder, _history(years))
    settings = Settings(
        data_dir=folder,
        key_file=key_file,
        prices_enabled=False,
        denylist=folder / "unused-denylist.txt",
    )
    registry = HouseholdRegistry(settings)
    try:
        household = registry.open(registry.create("Quicken speed"))
        with household.writing(), household.factory() as session:
            set_quicken_path(session, bundle)
            session.commit()
        started = perf_counter()
        data = pipeline._read_bundle(bundle)
        read_seconds = perf_counter() - started

        read_at = datetime.now(UTC)
        with household.factory() as session:
            time_zone = read_settings(session).time_zone
        today = read_at.astimezone(ZoneInfo(time_zone)).date()
        with household.writing(), household.factory() as session:
            started = perf_counter()
            imported = import_quicken(
                session,
                data,
                file_label=pipeline.FILE_LABEL,
                read_at=read_at,
                denylist=None,
                today=today,
            )
            import_seconds = perf_counter() - started
            if imported.status != "ok":
                raise RuntimeError("Synthetic import failed")
            session.commit()

            started = perf_counter()
            calculated = run_engine(session, today, time_zone, imported)
            engine_seconds = perf_counter() - started
            if calculated.status != "ok":
                raise RuntimeError("Synthetic engine run failed")
            session.commit()

        started = perf_counter()
        second = pipeline.read_quicken_now(household, settings, today=today)
        second_seconds = perf_counter() - started
        if not second.ok:
            raise RuntimeError(f"Synthetic second read failed: {second.message}")
    finally:
        registry.close()

    return [
        f"read: {read_seconds:.1f} s",
        f"import: {import_seconds:.1f} s",
        f"engine: {engine_seconds:.1f} s",
        f"second read: {second_seconds:.1f} s",
        f"accounts: {len(data.accounts)}, transactions: {len(data.transactions)}, "
        f"lots: {len(data.lots)}",
    ]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--years", type=int, default=20, metavar="1-30")
    args = parser.parse_args(argv)
    if not 1 <= args.years <= 30:
        parser.error("--years must be between 1 and 30")
    with tempfile.TemporaryDirectory(prefix="duckets-quicken-speed-") as folder:
        lines = _benchmark(Path(folder), args.years)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
