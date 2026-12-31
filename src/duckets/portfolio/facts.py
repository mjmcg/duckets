"""Translate stored portfolio records into the pure engine's raw facts."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from itertools import groupby

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from duckets.engine.facts import (
    Policy,
    RawAccount,
    RawActivity,
    RawAsset,
    RawFacts,
    RawLotAssignment,
    RawObservedPosition,
    RawObservedSnapshot,
    RawOpeningLot,
    RawOpeningState,
    RawQuote,
)
from duckets.models import (
    Account,
    Activity,
    HoldingSnapshot,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
)

_ACTIVITY_TYPES = {
    "add_shares": ("TRANSFER_IN", None),
    "remove_shares": ("TRANSFER_OUT", None),
    "reinvest": ("DIVIDEND", "DRIP"),
    "capital_gain": ("DIVIDEND", None),
    "return_of_capital": ("DIVIDEND", "RETURN_OF_CAPITAL"),
    "short_sell": ("SELL", "POSITION_OPEN"),
    "buy_to_cover": ("BUY", "POSITION_CLOSE"),
    "other": ("UNKNOWN", None),
}
_PROVIDER_RANK = {
    provider: rank
    for rank, provider in enumerate(("yahoo", "finnhub", "quicken", "snapshot", "manual"))
}
_ZERO = Decimal(0)


def _account_type(account: Account) -> str:
    if account.source != "quicken":
        return "SECURITIES"
    kind = account.account_type
    if kind in ("CHECKING", "SAVINGS", "CASH", "MONEYMRKT"):
        return "CASH"
    if kind == "CREDITCARD":
        return "CREDIT_CARD"
    if kind.startswith(("BROKERAGE", "RETIREMENT", "DEFERREDCOMP")):
        return "SECURITIES"
    return "OTHER"


def _business_date(value: date) -> date:
    # A cached ORM instance can retain the datetime passed to a database Date column.
    return value.date() if isinstance(value, datetime) else value


def _decimal(value: Decimal | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _activity(
    row: Activity, included_ids: set[int], assignments: Iterable[RawLotAssignment]
) -> RawActivity:
    kind, subtype = _ACTIVITY_TYPES.get(row.activity_type, (row.activity_type.upper(), row.subtype))
    group = None
    external = None
    if row.activity_type in ("transfer_in", "transfer_out"):
        partner = row.transfer_pair_id
        if partner is not None and partner in included_ids:
            group = f"pair{min(row.id, partner)}"
            external = False
        else:
            external = True
    elif row.activity_type in ("add_shares", "remove_shares"):
        external = True
    elif row.activity_type == "fee" and row.amount is not None and row.amount < 0:
        kind = "CREDIT"  # A refund. Not marked external: it isn't money the household put in.
    return RawActivity(
        id=f"act{row.id}",
        account_id=f"acct{row.account_id}",
        activity_type=kind,
        timestamp=_business_date(row.date),
        asset_id=None if row.security_id is None else f"sec{row.security_id}",
        subtype=subtype,
        quantity=_decimal(row.quantity),
        unit_price=_decimal(row.unit_price),
        amount=_decimal(row.amount),
        fee=_decimal(row.fee),
        currency="USD",
        source_group_id=group,
        external_transfer=external,
        lot_assignments=tuple(assignments),
    )


def _quotes(prices: Iterable[Price]) -> tuple[RawQuote, ...]:
    def priority(price: Price) -> tuple[int, str]:
        return _PROVIDER_RANK.get(price.provider, len(_PROVIDER_RANK)), price.provider

    quotes = []
    for (security_id, day), group in groupby(
        prices, key=lambda row: (row.security_id, _business_date(row.date))
    ):
        winner = min(group, key=priority)
        quotes.append(
            RawQuote(
                f"sec{security_id}", day, Decimal(winner.close), "USD", winner.provider.upper()
            )
        )
    return tuple(quotes)


def _observed_snapshot(
    account_id: int, day: date, rows: Iterable[HoldingSnapshot]
) -> RawObservedSnapshot:
    cash = {}
    positions = []
    for row in rows:
        quantity = Decimal(row.quantity)
        if row.security_id is None:
            cash["USD"] = quantity
        else:
            cost = _decimal(row.cost_basis) or _ZERO
            positions.append(
                RawObservedPosition(
                    asset_id=f"sec{row.security_id}",
                    quantity=quantity,
                    average_cost=cost / quantity if cost and quantity else _ZERO,
                    total_cost_basis=cost,
                )
            )
    return RawObservedSnapshot(f"acct{account_id}", day, tuple(positions), cash)


def build_facts(session: Session, as_of: date, timezone: str) -> RawFacts:
    """Read engine inputs for included accounts in deterministic order."""
    included = select(Account.id).where(Account.is_included.is_(True))
    accounts = list(
        session.scalars(select(Account).where(Account.id.in_(included)).order_by(Account.id))
    )
    methods = {
        account.id: None if account.cost_basis_method is None else account.cost_basis_method.upper()
        for account in accounts
    }
    mixed = {
        row.account_id
        for row in session.scalars(
            select(PositionMethod).where(PositionMethod.account_id.in_(included))
        )
        if row.method.upper() != methods[row.account_id]
    }
    raw_accounts = tuple(
        RawAccount(
            id=f"acct{account.id}",
            currency="USD",
            account_type=_account_type(account),
            tracking_mode=account.tracking_mode.upper(),
            cost_basis_method="MIXED" if account.id in mixed else methods[account.id],
        )
        for account in accounts
    )

    securities = (
        select(Activity.security_id)
        .where(Activity.account_id.in_(included))
        .union(
            select(HoldingSnapshot.security_id).where(HoldingSnapshot.account_id.in_(included)),
            select(Lot.security_id).where(Lot.account_id.in_(included)),
        )
    )
    assets = tuple(
        RawAsset(id=f"sec{row.id}", quote_currency=row.currency)
        for row in session.scalars(
            select(Security).where(Security.id.in_(securities)).order_by(Security.id)
        )
    )
    quotes = _quotes(
        session.scalars(
            select(Price)
            .where(Price.security_id.in_(securities), Price.date <= as_of)
            .order_by(Price.security_id, Price.date)
        )
    )

    activities = list(
        session.scalars(
            select(Activity)
            .where(Activity.account_id.in_(included))
            .order_by(Activity.date, Activity.id)
        )
    )
    activity_ids = {row.id for row in activities}
    lot_activity = aliased(Activity)
    assignments: dict[int, list[RawLotAssignment]] = defaultdict(list)
    for row, lot_kind in session.execute(
        select(LotAssignment, lot_activity.activity_type)
        .join(Activity, Activity.id == LotAssignment.activity_id)
        .join(lot_activity, lot_activity.id == LotAssignment.lot_activity_id)
        .where(Activity.account_id.in_(included))
        .order_by(LotAssignment.id)
    ):
        lot_id = f"act{row.lot_activity_id}"
        if lot_kind == "reinvest":
            lot_id += ":buy"
        assignments[row.activity_id].append(RawLotAssignment(lot_id, Decimal(row.quantity)))

    holding_accounts = {row.id for row in accounts if row.tracking_mode == "holdings"}
    # A closed account's past always comes from its transactions, never today's tax lots.
    opening_accounts = {
        row.id for row in accounts if row.opening_mode == "quicken_lots" and not row.is_closed
    }
    observed = []
    opening_dates: dict[int, tuple[date, dict[str, Decimal]]] = {}
    snapshots = session.scalars(
        select(HoldingSnapshot)
        .where(
            HoldingSnapshot.account_id.in_(included),
            HoldingSnapshot.origin.in_(("snapshot", "quicken")),
        )
        .order_by(
            HoldingSnapshot.account_id,
            HoldingSnapshot.date,
            HoldingSnapshot.origin,
            HoldingSnapshot.id,
        )
    )
    for (account_id, day, origin), rows in groupby(
        snapshots, key=lambda row: (row.account_id, _business_date(row.date), row.origin)
    ):
        if origin == "snapshot" and account_id in holding_accounts:
            observed.append(_observed_snapshot(account_id, day, rows))
        elif origin == "quicken" and account_id in opening_accounts:
            cash = next((Decimal(row.quantity) for row in rows if row.security_id is None), None)
            opening_dates[account_id] = day, {"USD": cash} if cash is not None else {}

    opening_lots: dict[int, list[RawOpeningLot]] = defaultdict(list)
    if opening_dates:
        for lot in session.scalars(
            select(Lot)
            .where(Lot.account_id.in_(included), Lot.origin == "quicken")
            .order_by(Lot.id)
        ):
            if lot.account_id in opening_dates and lot.open_quantity > _ZERO:
                opening_lots[lot.account_id].append(
                    RawOpeningLot(
                        f"ql{lot.id}",
                        f"sec{lot.security_id}",
                        _business_date(lot.acquired),
                        Decimal(lot.open_quantity),
                        Decimal(lot.cost_basis),
                    )
                )

    return RawFacts(
        policy=Policy(as_of=as_of, base_currency="USD", timezone=timezone),
        accounts=raw_accounts,
        assets=assets,
        activities=tuple(
            _activity(row, activity_ids, assignments.get(row.id, ())) for row in activities
        ),
        quotes=quotes,
        observed_snapshots=tuple(observed),
        opening_states=tuple(
            RawOpeningState(f"acct{account_id}", day, cash, tuple(opening_lots[account_id]))
            for account_id, (day, cash) in opening_dates.items()
        ),
    )
