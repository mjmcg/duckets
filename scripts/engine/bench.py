#!/usr/bin/env python3
"""Time the engine on a deterministic, entirely made-up household."""

import argparse
import cProfile
import hashlib
import json
import pstats
import random
from dataclasses import is_dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from time import perf_counter_ns

from duckets.engine import (
    EngineResult,
    Policy,
    RawAccount,
    RawActivity,
    RawAsset,
    RawFacts,
    RawLotAssignment,
    RawObservedPosition,
    RawObservedSnapshot,
    RawQuote,
    run,
)

START = date(2005, 1, 1)
END = date(2024, 12, 31)
TICKERS = tuple(char * 3 for char in "abcdefghijklmno")
METHODS = ("FIFO", "WAC", "SPECIFIC")
SEED = 6206
MULTIPLIERS = {TICKERS[-2]: Decimal("1.00"), TICKERS[-1]: Decimal(100)}


def trading_activities(account: RawAccount, index: int, rng: random.Random) -> list[RawActivity]:
    name = account.id
    activities = [RawActivity(f"{name}-opening", name, "DEPOSIT", START, amount=Decimal(50000))]
    for asset in TICKERS:
        quantity = Decimal(rng.randrange(6, 15))
        activities.append(
            RawActivity(
                f"{name}-seed-{asset}",
                name,
                "BUY",
                START,
                asset_id=asset,
                quantity=quantity,
                unit_price=Decimal(20),
                amount=quantity * 20 * MULTIPLIERS.get(asset, 1),
            )
        )
    for cycle in range(185):
        day = START + timedelta(days=1 + cycle * 39 + index % 12)
        asset = rng.choice(TICKERS)
        quantity = Decimal(rng.randrange(1, 5))
        price = Decimal(rng.randrange(1500, 2500)).scaleb(-2)
        sell_price = price + Decimal("0.13")
        multiplier = MULTIPLIERS.get(asset, 1)
        buy = f"{name}-buy-{cycle}"
        assignments = (
            (RawLotAssignment(buy, quantity),) if account.cost_basis_method == "SPECIFIC" else ()
        )
        activities.extend(
            (
                RawActivity(f"{name}-deposit-{cycle}", name, "DEPOSIT", day, amount=Decimal(250)),
                RawActivity(
                    buy,
                    name,
                    "BUY",
                    day,
                    asset_id=asset,
                    quantity=quantity,
                    unit_price=price,
                    amount=quantity * price * multiplier,
                ),
                RawActivity(
                    f"{name}-sell-{cycle}",
                    name,
                    "SELL",
                    day + timedelta(days=2),
                    asset_id=asset,
                    quantity=quantity,
                    unit_price=sell_price,
                    amount=quantity * sell_price * multiplier,
                    lot_assignments=assignments,
                ),
                RawActivity(
                    f"{name}-dividend-{cycle}",
                    name,
                    "DIVIDEND",
                    day + timedelta(days=10),
                    asset_id=TICKERS[0],
                    amount=Decimal(3),
                ),
            )
        )
    return activities


def household() -> RawFacts:
    rng = random.Random(SEED)
    accounts = tuple(
        RawAccount(f"account-{index:02}", cost_basis_method=METHODS[index % len(METHODS)])
        for index in range(21)
    )
    observed = RawAccount("observed", tracking_mode="HOLDINGS")
    assets = tuple(
        RawAsset(ticker, contract_multiplier=MULTIPLIERS.get(ticker)) for ticker in TICKERS
    )
    activities = [
        activity
        for index, account in enumerate(accounts)
        for activity in trading_activities(account, index, rng)
    ]
    for index, day in enumerate((date(2010, 7, 1), date(2016, 8, 1), date(2021, 5, 3))):
        activities.extend(
            RawActivity(
                f"{account.id}-split-{index}",
                account.id,
                "SPLIT",
                day,
                asset_id=TICKERS[index],
                quantity=Decimal(2),
            )
            for account in accounts
        )
        for leg, account in (("OUT", accounts[index]), ("IN", accounts[index + 1])):
            activities.append(
                RawActivity(
                    f"transfer-{index}-{leg.lower()}",
                    account.id,
                    f"TRANSFER_{leg}",
                    day,
                    amount=Decimal(120),
                    source_group_id=f"transfer-{index}",
                    external_transfer=False,
                )
            )
    quotes = []
    for index, ticker in enumerate(TICKERS):
        # Stagger the synthetic histories and leave one extended quote gap.
        first = START + timedelta(days=index * 365 if index >= 7 else 0)
        for offset in range((END - first).days + 1):
            day = first + timedelta(days=offset)
            if day.weekday() < 5 and not (index == 0 and 3200 <= offset < 3212):
                close = Decimal(2000 + index * 75 + rng.randrange(-100, 101)).scaleb(-2)
                quotes.append(RawQuote(ticker, day, close))
    snapshot = RawObservedSnapshot(
        observed.id,
        START,
        tuple(
            RawObservedPosition(ticker, Decimal(10), Decimal(20), Decimal(200))
            for ticker in TICKERS
        ),
        {"USD": Decimal(500)},
    )
    return RawFacts(
        Policy(END),
        (*accounts, observed),
        assets,
        tuple(replace(activity, currency="USD") for activity in activities),
        tuple(quotes),
        observed_snapshots=(snapshot,),
    )


def output_digest(result: EngineResult) -> str:
    def encode(value: object) -> object:
        if isinstance(value, Decimal | date):
            return str(value)
        if is_dataclass(value) and not isinstance(value, type):
            return vars(value)
        raise TypeError(f"cannot encode {type(value).__name__}")

    encoded = json.dumps(result, default=encode, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", action="store_true", help="profile one additional run")
    args = parser.parse_args()
    facts = household()
    print(
        f"{len(facts.accounts)} accounts, {len(facts.activities)} activities, "
        f"{len(facts.quotes)} quotes"
    )
    times = []
    expected = None
    for _ in range(3):
        start = perf_counter_ns()
        result = run(facts)
        times.append(perf_counter_ns() - start)
        digest = output_digest(result)
        if expected is not None and digest != expected:
            raise SystemExit(f"non-deterministic engine output: {expected} != {digest}")
        expected = digest
        del result
    print(f"Best of 3: {Decimal(min(times)).scaleb(-9):.9f} seconds")
    print(f"Output SHA-256: {expected}")
    if args.profile:
        profiler = cProfile.Profile()
        profiler.runcall(run, facts)
        pstats.Stats(profiler).strip_dirs().sort_stats("cumulative").print_stats(15)


if __name__ == "__main__":
    main()
