# duckets.engine

A Python port of the part of [Wealthfolio](https://github.com/afadil/wealthfolio)'s portfolio
engine (`crates/portfolio-engine`, commit `b756a98`, AGPL-3.0) that Duckets needs in Phase 1. Facts
go in: accounts, activities, prices, holdings snapshots and opening states. Each account's
holdings, lots, disposals and daily values come out. The package imports only the standard
library: no database, no web, no Duckets models. A test enforces this.

```python
from duckets.engine import run

result = run(facts)  # facts: RawFacts; result: EngineResult
```

## Stages

Each stage is a port of Wealthfolio's module of the same name.

| Stage | Module | Does |
|---|---|---|
| normalize | `normalize.py` | Checks raw facts and turns them into canonical facts. Refuses what Phase 1 can't compute (`EngineError`), drops what it can compute around (with a diagnostic). |
| compile | `compile.py` | Turns activities into economic events: cash, buys, sells, income, splits, transfers, adjustments. |
| resolve | `resolve.py` | Builds the price and split surfaces once over the run's range. |
| project | `project.py`, `lots.py`, `transfers.py`, `adjust.py` | Folds events per account, day by day: cash, positions, lots, disposals, keyframes. |
| value | `value.py` | Values every day for every account. |

`run.py` wires them together under one decimal context (28 significant digits, banker's rounding).
Wealthfolio's `rust_decimal` keeps up to 28 decimal places instead, so results can differ far
below the 8 places compared.
Diagnostics from every stage come back with the result, except that when an activity is rejected,
the diagnostics it raised before rejection are replaced by a single `ACTIVITY_REJECTED`, as in
Wealthfolio.

## Scope

In: USD accounts; cash, buys, sells, dividends, interest, fees, taxes, DRIP; splits; transfers
between accounts and in or out of the household; returns of capital and notional distributions;
holdings-tracked accounts (valued from snapshots); FIFO, average cost (WAC) and specific lots.

Out in Phase 1:
- Any currency but USD (`EngineError`); FX is not ported.
- Short positions (rejected), options, crypto, credit cards, minor units.
- LIFO and HIFO (the account gets no results and an `UNSUPPORTED_COST_BASIS` diagnostic). It is
  still folded first in, first out, so lots it transfers to another account keep their dates and
  cost (R7.2).
- Conversions (rejected; Plan 3 handles corporate actions).
- Performance (TWR, money-weighted, attribution), flows and net contribution, and the incremental
  invalidation machinery. Duckets reruns from the start each time.

A sell beyond what is held relieves what is held, books the full cash and reports
`INSUFFICIENT_QUANTITY`. A holding with no price at all is valued at its cost, the day still counts
as complete, and `MISSING_QUOTE` says so (Wealthfolio's rule).

## Duckets' additions

**Opening state.** A transactions account can start from a known position: on its `date`, its
cash and lots are as given. Each opening lot keeps its id, acquisition date, quantity and cost
basis (the fee is part of the cost basis, as for a buy). A keyframe with source `OPENING` is
emitted on that date. Every activity of that account on or before the date is already inside the
opening state, so it is dropped with one `OPENING_STATE_SUPERSEDES` diagnostic each. A transfer
leg dropped this way leaves its partner to fold as an external transfer, at its own price and
dated on arrival, with a `TRANSFER_PARTNER_SUPERSEDED` diagnostic. To keep the original lot's
date and cost, the host gives the partner account an opening state too, on or after the
transfer. An opening state dated after `as_of` is not applied and emits
`OPENING_STATE_AFTER_AS_OF`. An opening state on a holdings account is an `EngineError`.

**Specific lots (`SPECIFIC`).** A sell or transfer out first relieves its lot assignments in
order: each takes the smallest of the units assigned, the lot's remaining units and the units
still to relieve. Whatever is left goes FIFO. An unknown or closed lot, assignments that fall
short, or assignments beyond the quantity each give one `LOT_ASSIGNMENT_UNMATCHED` per activity.
Assignments count as covering the sale when they fall short by less than the dust (1e-8), as
Quicken's floating-point quantities can; that remainder comes from the last assigned lot. A
specific-lot sale without assignments is FIFO with no diagnostic. Assignments on a FIFO or WAC
account are ignored, with `LOT_ASSIGNMENT_UNMATCHED`. Assignments name the engine's lot ids: an
opening lot's own id, or the id of the activity that opened the lot (a transferred lot takes the
incoming activity's id, with `_lotN` when it brings several).

**Business dates.** An activity's timestamp may be a date rather than an instant, because Quicken
records dates. A date is taken as given in the household's time zone and sorts as local noon on
that date. An instant is converted to the household's zone first, so a UTC time near midnight
lands on its local date. A host should supply an account's activities all as dates or all as
instants. Mixing them on the same local day gives `MIXED_DATE_KINDS`.

**A sale for nothing that cost a fee.** A sell whose fee and tax are more than it brought in books
as money out when quantity × price, less them, gives its amount. Wealthfolio needs a price above
zero for that; Duckets also accepts a price of 0. So a sell at price 0 with a fee equal to its
amount takes money out, where Wealthfolio's engine adds it.

## Tests

`tests/engine/` holds two sets of scenarios:
- `fixtures/wealthfolio/`: Wealthfolio's own engine scenarios and goldens, copied unchanged. 92
  of 183 run; `SCOPE.yaml` gives the reason for each one skipped. A run is compared with the
  golden on keyframes, lots, disposals and valuations, at 8 decimal places.
- `fixtures/duckets/`: made-up scenarios for Duckets' additions and the edge cases above. Each
  carries its own `expected:` block.

## Moving to a new Wealthfolio commit

1. In the read-only clone, check out the new commit, then set `COMMIT` in
   `scripts/engine/import_wealthfolio_fixtures.py`.
2. Run `uv run python scripts/engine/import_wealthfolio_fixtures.py ~/Code/GitHub/afadil/wealthfolio`.
   It rewrites `tests/engine/fixtures/wealthfolio/` and `SCOPE.yaml`.
3. Review the diff: new or reclassified scenarios, changed goldens. If the data guard refuses a
   copied file, rename the colliding asset in `RENAMES` or skip the scenario, as the script says.
4. Port the engine changes between the two commits, then update the commit named in each file's
   header, in `CREDITS.md` and here. Run `uv run pytest`.
