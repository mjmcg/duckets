# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/normalize.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: USD only (FX, minor units and conversions refused),
# per-account cost-basis refusal, business dates, lot assignments, opening states.
"""Stage 1: raw facts → canonical facts, once.

Bad data becomes diagnostics here; an unusable request becomes an EngineError. Applies the total
order (local date, timestamp, same-instant rank, created_at, id), resolves transfer pairs by
source_group_id, and keeps only POSTED activities.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from duckets.engine.arith import MAX_MAGNITUDE, MIN_RATE
from duckets.engine.canonical import (
    AccountFacts,
    AccountKind,
    Activity,
    ActivityKind,
    AssetFacts,
    CanonicalFacts,
    CostBasisMethod,
    InstrumentClass,
    ObservedPosition,
    ObservedSnapshot,
    OpeningLot,
    OpeningState,
    QuoteObservation,
    Subtype,
    TrackingMode,
    TransferPair,
    TransferPairs,
)
from duckets.engine.diagnostics import Code, Diagnostic
from duckets.engine.errors import EngineError
from duckets.engine.facts import RawActivity, RawAsset, RawFacts, RawObservedSnapshot

# Quantity tolerance for pairing the two legs of a security transfer.
TRANSFER_PAIR_TOLERANCE = Decimal("0.000001")
USD = "USD"


@dataclass
class Normalized:
    facts: CanonicalFacts
    diagnostics: list[Diagnostic]


def _require_usd(code: str, where: str) -> None:
    if code.strip() and code.strip() != USD:
        raise EngineError(f"Phase 1 computes USD only: {where} is {code.strip()}")


def normalize(raw: RawFacts) -> Normalized:
    policy = raw.policy
    _require_usd(policy.base_currency or "", "the base currency")
    try:
        zone = ZoneInfo(policy.timezone)
    except (ZoneInfoNotFoundError, ValueError) as err:
        raise EngineError(f"unknown timezone {policy.timezone!r}") from err
    diagnostics: list[Diagnostic] = []

    accounts: dict[str, AccountFacts] = {}
    for account in raw.accounts:
        currency = account.currency.strip()
        if not currency:
            raise EngineError(f"account {account.id} has no currency")
        _require_usd(currency, f"account {account.id}'s currency")
        code = account.cost_basis_method or "FIFO"
        method = CostBasisMethod.parse(code)
        if method is None:
            diagnostics.append(
                Diagnostic(
                    Code.UNSUPPORTED_COST_BASIS,
                    f"account {account.id}'s cost basis method {code.strip()!r} is not one "
                    "Phase 1 computes (FIFO, WAC, SPECIFIC); the account has no results (it is "
                    "folded first in, first out only for its transfers)",
                    account_id=account.id,
                )
            )
        if account.id in accounts:
            raise EngineError(f"duplicate account id {account.id}")
        accounts[account.id] = AccountFacts(
            id=account.id,
            currency=currency,
            kind=_account_kind(account.account_type),
            tracking=_tracking_mode(account.tracking_mode),
            archived=account.is_archived,
            cost_basis_method=method,
        )

    assets: dict[str, AssetFacts] = {}
    for asset in raw.assets:
        if asset.id in assets:
            raise EngineError(f"duplicate asset id {asset.id}")
        assets[asset.id] = _asset_facts(asset, diagnostics)

    openings = _opening_states(raw, accounts)
    seen: set[str] = set()
    activities: list[Activity] = []
    business_days: set[tuple[str, date]] = set()
    instant_days: set[tuple[str, date]] = set()
    # Transfer group -> the leg an opening state superseded, and that state's account and date.
    superseded: dict[str, tuple[str, str, date]] = {}
    for activity in raw.activities:
        if activity.id in seen:
            raise EngineError(f"duplicate activity id {activity.id}")
        seen.add(activity.id)
        if not is_posted(activity.status):
            continue
        account = accounts.get(activity.account_id)
        if account is None:
            diagnostics.append(
                Diagnostic(
                    Code.UNKNOWN_ACCOUNT,
                    f"activity references unknown account {activity.account_id}",
                    activity_id=activity.id,
                )
            )
            continue
        reason = activity_out_of_range(activity)
        if reason:
            diagnostics.append(
                Diagnostic(
                    Code.VALUE_OUT_OF_RANGE, f"{reason}; activity ignored", activity_id=activity.id
                )
            )
            continue
        canonical = _canonical_activity(activity, account, zone, diagnostics)
        opening = openings.get(account.id)
        if opening is not None and canonical.date <= opening.date:
            # The opening state already holds what this activity did. Dropping it here, before
            # pairing, unpairs a transfer partner, which then folds as an external transfer.
            diagnostics.append(
                Diagnostic(
                    Code.OPENING_STATE_SUPERSEDES,
                    f"activity on {canonical.date} is on or before {account.id}'s opening "
                    f"state of {opening.date}; ignored",
                    activity_id=activity.id,
                    account_id=account.id,
                )
            )
            if canonical.kind.is_transfer and canonical.source_group_id:
                superseded[canonical.source_group_id] = (activity.id, account.id, opening.date)
            continue
        activities.append(canonical)
        days = instant_days if isinstance(activity.timestamp, datetime) else business_days
        days.add((account.id, canonical.date))

    for account_id, local_date in sorted(business_days & instant_days):
        diagnostics.append(
            Diagnostic(
                Code.MIXED_DATE_KINDS,
                f"{account_id} on {local_date} mixes business dates (sorted at local noon) and "
                "timestamped activities; their order may not be the one intended",
                account_id=account_id,
            )
        )

    # Same-instant activities apply splits, then inflows/openings, then mid-lifecycle
    # adjustments, then outflows/closings, before falling back to created_at and id.
    activities.sort(key=lambda a: (a.date, a.timestamp, same_instant_rank(a), a.created_at, a.id))
    transfer_pairs = _resolve_transfer_pairs(activities, superseded, diagnostics)
    quotes = normalize_quotes(raw.quotes, assets, diagnostics)

    snapshots: list[ObservedSnapshot] = []
    for snapshot in raw.observed_snapshots:
        if _snapshot_out_of_range(snapshot):
            diagnostics.append(
                Diagnostic(
                    Code.VALUE_OUT_OF_RANGE,
                    f"observed snapshot of {snapshot.account_id} on {snapshot.date} holds a value "
                    "outside the kernel range; ignored",
                    account_id=snapshot.account_id,
                )
            )
            continue
        account = accounts.get(snapshot.account_id)
        if account is None:
            diagnostics.append(
                Diagnostic(
                    Code.UNKNOWN_ACCOUNT,
                    f"observed snapshot on {snapshot.date} references unknown account "
                    f"{snapshot.account_id}",
                )
            )
            continue
        positions = {}
        for p in snapshot.positions:
            _require_usd(p.currency, f"observed position {p.asset_id}'s currency")
            positions[p.asset_id] = ObservedPosition(
                currency=p.currency.strip() or None,
                quantity=p.quantity,
                average_cost=p.average_cost,
                total_cost_basis=p.total_cost_basis,
            )
        cash: dict[str, Decimal] = {}
        for currency, amount in snapshot.cash.items():
            if not currency.strip():
                diagnostics.append(
                    Diagnostic(
                        Code.MISSING_CURRENCY,
                        f"observed snapshot of {snapshot.account_id} on {snapshot.date} holds "
                        f"{amount} of cash without a currency; ignored",
                        account_id=snapshot.account_id,
                    )
                )
                continue
            _require_usd(currency, f"observed cash of {snapshot.account_id}")
            cash[currency.strip()] = amount
        snapshots.append(
            ObservedSnapshot(
                account=snapshot.account_id,
                date=snapshot.date,
                positions=positions,
                cash=cash,
                cost_basis=sum((p.total_cost_basis for p in snapshot.positions), Decimal(0)),
                cash_total_account_currency=cash.get(account.currency, Decimal(0)),
            )
        )
    snapshots.sort(key=lambda s: (s.account, s.date))

    return Normalized(
        facts=CanonicalFacts(
            policy=policy,
            zone=zone,
            accounts=accounts,
            assets=assets,
            activities=activities,
            transfer_pairs=transfer_pairs,
            quotes=quotes,
            observed_snapshots=snapshots,
            opening_states=openings,
        ),
        diagnostics=diagnostics,
    )


def _opening_states(raw: RawFacts, accounts: dict[str, AccountFacts]) -> dict[str, OpeningState]:
    """Duckets: an account's cash and lots at the end of a date, as its source knows them."""
    states: dict[str, OpeningState] = {}
    for state in raw.opening_states:
        if state.account_id not in accounts:
            raise EngineError(f"opening state for unknown account {state.account_id}")
        if state.account_id in states:
            raise EngineError(f"account {state.account_id} has more than one opening state")
        account = accounts[state.account_id]
        if account.tracking is TrackingMode.HOLDINGS:
            raise EngineError(
                f"opening state for holdings account {state.account_id}: holdings accounts "
                "start from their snapshots"
            )
        cash: dict[str, Decimal] = {}
        for code, amount in state.cash.items():
            currency = code.strip() or account.currency
            _require_usd(currency, f"opening cash of {state.account_id}")
            if currency in cash:
                raise EngineError(f"opening cash of {state.account_id} names {currency} twice")
            cash[currency] = amount
        lot_ids: set[str] = set()
        lots = []
        for lot in state.lots:
            if lot.id in lot_ids:
                raise EngineError(f"opening state of {state.account_id} repeats lot id {lot.id}")
            lot_ids.add(lot.id)
            if lot.quantity <= 0:
                raise EngineError(f"opening lot {lot.id} must have a positive quantity")
            if lot.cost_basis < 0 or lot.fee < 0:
                raise EngineError(f"opening lot {lot.id} must not have a negative cost")
            if lot.fee > lot.cost_basis:
                raise EngineError(f"opening lot {lot.id} has a fee above its cost basis")
            lots.append(
                OpeningLot(
                    lot.id, lot.asset_id, lot.acquired, lot.quantity, lot.cost_basis, lot.fee
                )
            )
        states[state.account_id] = OpeningState(
            account=state.account_id,
            date=state.date,
            cash=cash,
            lots=tuple(lots),
        )
    return states


def same_instant_rank(activity: Activity) -> int:
    return _same_instant_rank_for(activity.kind, activity.subtype)


def activity_same_instant_rank(activity_type: str, subtype: str | None) -> int:
    """Same-instant tie-breaking rank for raw activity type/subtype strings."""
    kind = ActivityKind.parse(activity_type) or ActivityKind.UNKNOWN
    raw = (subtype or "").strip()
    return _same_instant_rank_for(kind, _parse_subtype(kind, raw) if raw else None)


def _same_instant_rank_for(kind: ActivityKind, subtype: Subtype | None) -> int:
    """0 splits; 1 inflows and openings; 2 mid-lifecycle adjustments; 3 outflows and closings."""
    k = ActivityKind
    if kind is k.SPLIT:
        return 0
    if kind is k.DIVIDEND and subtype is Subtype.RETURN_OF_CAPITAL:
        return 2
    if kind in (k.DEPOSIT, k.CREDIT, k.DIVIDEND, k.INTEREST, k.TRANSFER_IN):
        return 1
    if kind is k.BUY and subtype is not Subtype.POSITION_CLOSE:
        return 1
    if kind is k.SELL and subtype is Subtype.POSITION_OPEN:
        return 1
    if kind is k.ADJUSTMENT and subtype is not Subtype.OPTION_EXPIRY:
        return 2
    return 3


def is_posted(status: str) -> bool:
    return status.strip().upper() == "POSTED"


def _account_kind(raw: str) -> AccountKind:
    try:
        return AccountKind(raw.strip().upper())
    except ValueError:
        return AccountKind.OTHER


def _tracking_mode(raw: str) -> TrackingMode:
    value = raw.strip().upper()
    if value in ("HOLDINGS", "TRANSACTIONS"):
        return TrackingMode(value)
    return TrackingMode.NOT_SET


def _source_rank(source: str) -> int:
    """Same-day quote precedence: manual override, then providers, then broker trade prices."""
    value = source.strip().upper()
    return 0 if value == "MANUAL" else 2 if value == "BROKER" else 1


def is_usable_close(close: Decimal) -> bool:
    return Decimal(0) < close <= MAX_MAGNITUDE


def normalize_quotes(
    raw_quotes, assets: dict[str, AssetFacts], diagnostics
) -> list[QuoteObservation]:
    """Quote rows as observations: one per asset and day (source rank, source name, value)."""
    quotes = []
    for quote in raw_quotes:
        currency = quote.currency.strip() or (
            assets[quote.asset_id].quote_currency if quote.asset_id in assets else None
        )
        if not currency:
            diagnostics.append(
                Diagnostic(
                    Code.MISSING_CURRENCY,
                    f"quote {quote.asset_id}@{quote.day} has no currency and its asset no quote "
                    "currency; ignored",
                )
            )
            continue
        _require_usd(currency, f"quote {quote.asset_id}@{quote.day}'s currency")
        if not is_usable_close(quote.close):
            code, problem = (
                (Code.INVALID_QUOTE, "not positive")
                if quote.close <= 0
                else (Code.VALUE_OUT_OF_RANGE, "outside the kernel range")
            )
            diagnostics.append(
                Diagnostic(
                    code,
                    f"quote {quote.asset_id}@{quote.day} close {quote.close} is {problem}; ignored",
                )
            )
            continue
        quotes.append(
            QuoteObservation(quote.asset_id, quote.day, quote.close, currency, quote.source)
        )
    quotes.sort(
        key=lambda q: (q.asset, q.day, _source_rank(q.source), q.source, q.close, q.currency)
    )
    deduped: list[QuoteObservation] = []
    for q in quotes:
        if deduped and deduped[-1].asset == q.asset and deduped[-1].day == q.day:
            continue
        deduped.append(q)
    return deduped


def _asset_facts(asset: RawAsset, diagnostics: list[Diagnostic]) -> AssetFacts:
    kind = asset.kind.strip().upper()
    instrument = asset.instrument_type.strip().upper() if asset.instrument_type else None
    is_option = instrument == "OPTION"
    equity_like = kind == "INVESTMENT" and instrument in (None, "EQUITY")
    multiplier = asset.contract_multiplier
    if multiplier is not None and multiplier > MAX_MAGNITUDE:
        diagnostics.append(
            Diagnostic(
                Code.VALUE_OUT_OF_RANGE,
                f"asset {asset.id}'s contract multiplier is outside the kernel range; the "
                "instrument default is used",
            )
        )
    if multiplier is None or not (Decimal(0) < multiplier <= MAX_MAGNITUDE):
        multiplier = Decimal(100) if is_option else Decimal(1)
    quote_currency = asset.quote_currency.strip() or None
    if quote_currency is None:
        diagnostics.append(
            Diagnostic(
                Code.MISSING_CURRENCY,
                f"asset {asset.id} has no quote currency; its positions take the currency of "
                "the activity that opens them",
            )
        )
    else:
        _require_usd(quote_currency, f"asset {asset.id}'s quote currency")
    return AssetFacts(
        id=asset.id,
        quote_currency=quote_currency,
        alternative=asset.alternative,
        contract_multiplier=multiplier,
        allows_negative_lots=is_option or equity_like,
        requires_explicit_short_intent=equity_like,
        instrument=InstrumentClass.OPTION
        if is_option
        else InstrumentClass.NOT_OPTION
        if instrument
        else InstrumentClass.UNTYPED,
    )


def activity_out_of_range(raw: RawActivity) -> str | None:
    for name in ("quantity", "unit_price", "amount", "fee", "tax"):
        value = getattr(raw, name)
        if value is not None and abs(value) > MAX_MAGNITUDE:
            return f"{name} {value} is outside the kernel range"
    rate = raw.fx_rate
    if rate is not None and rate > 0 and (rate < MIN_RATE or rate > MAX_MAGNITUDE):
        return f"fx_rate {rate} is outside the kernel range"
    return None


def _snapshot_out_of_range(snapshot: RawObservedSnapshot) -> bool:
    values = list(snapshot.cash.values())
    for p in snapshot.positions:
        values += [p.quantity, p.average_cost, p.total_cost_basis]
    return any(abs(v) > MAX_MAGNITUDE for v in values)


def effective_type(raw: RawActivity) -> str:
    """The type an activity computes as: its override when not blank, else its stored type."""
    override = (raw.activity_type_override or "").strip()
    return override or raw.activity_type


def _instant(value: datetime, what: str, activity_id: str) -> datetime:
    if value.tzinfo is None:
        raise EngineError(f"activity {activity_id}'s {what} has no time zone")
    return value.astimezone(UTC)


def _canonical_activity(
    raw: RawActivity, account: AccountFacts, zone: ZoneInfo, diagnostics: list[Diagnostic]
) -> Activity:
    kind_text = effective_type(raw)
    kind = ActivityKind.parse(kind_text)
    if kind is None:
        diagnostics.append(
            Diagnostic(
                Code.UNKNOWN_ACTIVITY_TYPE,
                f"unknown activity type {kind_text!r}; treated as UNKNOWN",
                activity_id=raw.id,
            )
        )
        kind = ActivityKind.UNKNOWN
    subtype = _canonical_subtype(kind, raw.subtype, raw.id, diagnostics)
    currency = raw.currency.strip()
    if not currency:
        diagnostics.append(
            Diagnostic(
                Code.MISSING_CURRENCY,
                f"activity has no currency; the account currency {account.currency} is assumed",
                activity_id=raw.id,
            )
        )
        currency = account.currency
    _require_usd(currency, f"activity {raw.id}'s currency")
    asset = (raw.asset_id or "").strip() or None
    if asset and kind.is_transfer and is_cash_symbol(asset):
        asset = None
    if isinstance(raw.timestamp, datetime):
        timestamp = _instant(raw.timestamp, "timestamp", raw.id)
        local = timestamp.astimezone(zone).date()
    elif isinstance(raw.timestamp, date):
        # Duckets: a business date is taken as given; it sorts as local noon on that date.
        local = raw.timestamp
        timestamp = datetime.combine(local, time(12), zone).astimezone(UTC)
    else:
        raise EngineError(f"activity {raw.id} has no timestamp")
    created = _instant(raw.created_at, "created_at", raw.id) if raw.created_at else timestamp
    updated = _instant(raw.updated_at, "updated_at", raw.id) if raw.updated_at else timestamp

    def magnitude(value: Decimal | None) -> Decimal:
        return abs(value) if value is not None else Decimal(0)

    group = (raw.source_group_id or "").strip() or None
    source_system = (raw.source_system or "").strip() or None
    return Activity(
        id=raw.id,
        account=account.id,
        asset=asset,
        kind=kind,
        subtype=subtype,
        date=local,
        timestamp=timestamp,
        created_at=created,
        quantity=magnitude(raw.quantity),
        unit_price=magnitude(raw.unit_price),
        amount=None if raw.amount is None else abs(raw.amount),
        fee=magnitude(raw.fee),
        tax=magnitude(raw.tax),
        currency=currency,
        fx_rate=raw.fx_rate if raw.fx_rate is not None and raw.fx_rate > 0 else None,
        source_group_id=group,
        external_transfer=raw.external_transfer,
        is_security_transfer=kind.is_transfer and asset is not None,
        source_system=source_system,
        is_user_modified=raw.is_user_modified,
        updated_at=updated,
        lot_assignments=raw.lot_assignments,
    )


def is_cash_symbol(symbol: str) -> bool:
    """`$CASH-USD`, `CASH_USD`, `CASH:USD` placeholders (case-insensitive)."""
    upper = symbol.strip().upper()
    stripped = upper.removeprefix("$")
    if not stripped.startswith("CASH"):
        return False
    rest = stripped[4:]
    if not rest or rest[0] not in "-_:":
        return False
    currency = rest[1:]
    return len(currency) == 3 and currency.isascii() and currency.isalpha()


_BUY_INTENT = {
    **dict.fromkeys(("BTO", "BUY_TO_OPEN", "BUY_OPEN", "OPEN_BUY"), Subtype.POSITION_OPEN),
    **dict.fromkeys(
        (
            "BTC",
            "BUY_TO_CLOSE",
            "BUY_CLOSE",
            "CLOSE_BUY",
            "BUY_TO_COVER",
            "BUY_COVER",
            "COVER_SHORT",
        ),
        Subtype.POSITION_CLOSE,
    ),
}
_SELL_INTENT = {
    **dict.fromkeys(
        (
            "STO",
            "SELL_TO_OPEN",
            "SELL_OPEN",
            "OPEN_SELL",
            "SELL_SHORT",
            "SHORT_SELL",
            "SELL_SHORT_TO_OPEN",
        ),
        Subtype.POSITION_OPEN,
    ),
    **dict.fromkeys(("STC", "SELL_TO_CLOSE", "SELL_CLOSE", "CLOSE_SELL"), Subtype.POSITION_CLOSE),
}


def _parse_subtype(kind: ActivityKind, raw: str) -> Subtype | None:
    normalized = "".join("_" if c in " -" else c.upper() for c in raw)
    if kind is ActivityKind.BUY and normalized in _BUY_INTENT:
        return _BUY_INTENT[normalized]
    if kind is ActivityKind.SELL and normalized in _SELL_INTENT:
        return _SELL_INTENT[normalized]
    return Subtype.__members__.get(normalized)


def _canonical_subtype(kind, raw, activity_id, diagnostics) -> Subtype | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    parsed = _parse_subtype(kind, raw)
    if parsed is None:
        diagnostics.append(
            Diagnostic(
                Code.UNKNOWN_SUBTYPE,
                f"subtype {raw!r} is not canonical; treated as none",
                activity_id=activity_id,
            )
        )
    elif parsed in (Subtype.CONVERSION_IN, Subtype.CONVERSION_OUT):
        # Duckets Phase 1: conversions (R7.5) are deferred to Plan 3's corporate actions.
        diagnostics.append(
            Diagnostic(
                Code.INVALID_CONVERSION,
                "conversions are not supported in Phase 1",
                activity_id=activity_id,
            )
        )
    return parsed


def _resolve_transfer_pairs(activities: list[Activity], superseded, diagnostics) -> TransferPairs:
    groups: dict[str, list[Activity]] = {}
    for activity in activities:
        if activity.kind.is_transfer and activity.source_group_id:
            groups.setdefault(activity.source_group_id, []).append(activity)
    pairs = TransferPairs()
    for group in sorted(groups):
        legs = groups[group]
        if len(legs) == 1 and group in superseded:
            # Duckets: the partner is inside an opening state, so this leg folds alone.
            partner, account, opened = superseded[group]
            diagnostics.append(
                Diagnostic(
                    Code.TRANSFER_PARTNER_SUPERSEDED,
                    f"its partner {partner} is inside {account}'s opening state of {opened}; "
                    "this leg folds as an external transfer at its own price, dated on arrival",
                    activity_id=legs[0].id,
                    account_id=legs[0].account,
                )
            )
            continue
        try:
            pairs.insert(_build_pair(group, legs))
        except ValueError as reason:
            for leg in legs:
                diagnostics.append(
                    Diagnostic(
                        Code.INVALID_TRANSFER_GROUP,
                        f"transfer group {group!r} is invalid ({reason}); leg treated as unpaired",
                        activity_id=leg.id,
                    )
                )
    return pairs


def _build_pair(group: str, legs: list[Activity]) -> TransferPair:
    if len(legs) != 2:
        raise ValueError(f"expected exactly two legs, found {len(legs)}")
    ins = [a for a in legs if a.kind is ActivityKind.TRANSFER_IN]
    outs = [a for a in legs if a.kind is ActivityKind.TRANSFER_OUT]
    if len(ins) != 1 or len(outs) != 1:
        raise ValueError(
            f"expected one TRANSFER_IN and one TRANSFER_OUT, found {len(ins)} in and "
            f"{len(outs)} out"
        )
    t_in, t_out = ins[0], outs[0]
    if t_in.account == t_out.account:
        # A same-account pair is only ever a cash FX conversion; Phase 1 has one currency.
        raise ValueError("same-account legs must be a cash FX conversion between two currencies")
    in_asset = t_in.asset.upper() if t_in.asset else None
    out_asset = t_out.asset.upper() if t_out.asset else None
    security = in_asset is not None or out_asset is not None
    if security:
        if in_asset != out_asset:
            raise ValueError("security transfer legs use different assets")
        if t_in.quantity.is_zero() or t_out.quantity.is_zero():
            raise ValueError("security transfer legs must both include a quantity")
        if abs(t_in.quantity - t_out.quantity) > TRANSFER_PAIR_TOLERANCE:
            raise ValueError("security transfer legs use different quantities")
    return TransferPair(
        group_id=group,
        transfer_out=t_out.id,
        transfer_in=t_in.id,
        out_account=t_out.account,
        in_account=t_in.account,
        security=security,
    )
