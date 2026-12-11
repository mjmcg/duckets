# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/compile.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: USD only (no FX booking), no contribution, flow or
# attribution (Phase 2), conversions refused, lot assignments carried.
"""Stage 2: the single economics authority. Every posted activity maps to one or two events
(composites expand) or to a diagnostic. The stored final `amount` is authoritative for cash."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from duckets.engine import arith
from duckets.engine.canonical import (
    AccountFacts,
    AccountKind,
    Activity,
    ActivityKind,
    CanonicalFacts,
    Subtype,
)
from duckets.engine.diagnostics import Code, Diagnostic
from duckets.engine.events import (
    Action,
    CashEffect,
    Charges,
    Contribution,
    Direction,
    EconomicEvent,
    Intent,
    NotionalDistribution,
    OptionExpiry,
    ReturnOfCapital,
    SecurityTransfer,
    Side,
    Split,
    Trade,
)

ZERO = Decimal(0)
K = ActivityKind


@dataclass
class CompiledLedger:
    events: list[EconomicEvent]
    diagnostics: list[Diagnostic]

    def events_by_account(self) -> dict[str, list[EconomicEvent]]:
        out: dict[str, list[EconomicEvent]] = {}
        for event in self.events:
            out.setdefault(event.account, []).append(event)
        return out


def compile_ledger(facts: CanonicalFacts) -> CompiledLedger:
    events: list[EconomicEvent] = []
    diagnostics: list[Diagnostic] = []
    for activity in facts.activities:
        account = facts.accounts.get(activity.account)
        if account is None:
            diagnostics.append(
                Diagnostic(
                    Code.UNKNOWN_ACCOUNT,
                    f"activity references unknown account {activity.account}",
                    activity_id=activity.id,
                )
            )
            continue
        for event_id, leg in _expand(activity):
            event = _compile_leg(event_id, leg, account, facts)
            event.sequence = len(events)
            diagnostics.extend(event.diagnostics)
            events.append(event)
    return CompiledLedger(events, diagnostics)


def _expand(activity: Activity) -> list[tuple[str, Activity]]:
    """DRIP / DIVIDEND_IN_KIND / STAKING_REWARD become an income leg then a cash-neutral BUY."""
    if activity.kind is K.DIVIDEND and activity.subtype in (Subtype.DRIP, Subtype.DIVIDEND_IN_KIND):
        income_kind, suffix = K.DIVIDEND, "dividend"
    elif activity.kind is K.INTEREST and activity.subtype is Subtype.STAKING_REWARD:
        income_kind, suffix = K.INTEREST, "interest"
    else:
        return [(activity.id, activity)]
    amount = activity.amount
    # A non-positive unit price stands only when no price derives from the income amount.
    price = activity.unit_price
    if price <= 0 and amount is not None and amount > 0:
        price = arith.div(amount, activity.quantity) or activity.unit_price
    income = replace(activity, kind=income_kind, subtype=None, quantity=ZERO, unit_price=ZERO)
    buy = replace(activity, kind=K.BUY, subtype=None, unit_price=price, amount=amount, fee=ZERO,
                  tax=ZERO)  # fmt: skip
    return [(f"{activity.id}:{suffix}", income), (f"{activity.id}:buy", buy)]


def _compile_leg(
    event_id: str, activity: Activity, account: AccountFacts, facts: CanonicalFacts
) -> EconomicEvent:
    asset = facts.assets.get(activity.asset) if activity.asset else None
    multiplier = asset.contract_multiplier if asset else Decimal(1)
    diagnostics: list[Diagnostic] = []
    rejection = None
    if activity.subtype in (Subtype.CONVERSION_IN, Subtype.CONVERSION_OUT):
        cash, action = None, None  # refused at normalize; the projection rejects it
        rejection = "conversions are not supported in Phase 1"
    else:
        cash = _resolve_cash(activity, account, multiplier, diagnostics)
        action = _action_for(activity, diagnostics)
    return EconomicEvent(
        id=event_id,
        source=activity.id,
        kind=activity.kind,
        account=activity.account,
        date=activity.date,
        timestamp=activity.timestamp,
        sequence=0,
        currency=activity.currency,
        cash=cash,
        charges=Charges(activity.fee, activity.tax),
        action=action,
        contribution=_contribution_for(activity),
        external_transfer=activity.external_transfer,
        rejection=rejection,
        diagnostics=diagnostics,
        lot_assignments=activity.lot_assignments,
    )


def _credit_is_external(activity: Activity) -> bool:
    """A CREDIT crosses the boundary when its row says so; unmarked, only BONUS is new money."""
    if activity.external_transfer is not None:
        return activity.external_transfer
    return activity.subtype is Subtype.BONUS


def _contribution_for(activity: Activity) -> Contribution:
    kind = activity.kind
    if kind in (K.DEPOSIT, K.WITHDRAWAL):
        return Contribution.CASH_GROSS
    if kind is K.CREDIT and _credit_is_external(activity):
        return Contribution.CASH_GROSS
    if kind is K.TRANSFER_IN and activity.is_security_transfer:
        return Contribution.SECURITY_IN
    if kind is K.TRANSFER_OUT and activity.is_security_transfer:
        return Contribution.SECURITY_OUT
    if kind.is_transfer:
        return Contribution.CASH_GROSS
    return Contribution.NONE


def _resolve_cash(
    activity: Activity, account: AccountFacts, multiplier: Decimal, diagnostics: list[Diagnostic]
) -> CashEffect | None:
    kind = activity.kind
    if kind in (K.SPLIT, K.ADJUSTMENT, K.UNKNOWN):
        return None
    if activity.is_security_transfer:
        # Security transfers book only their fee as cash.
        return CashEffect(-activity.fee, -activity.fee) if activity.fee > 0 else None
    final = activity.amount
    if final is None:
        diagnostics.append(
            Diagnostic(
                Code.MISSING_FINAL_CASH,
                "posted activity stores no final cash amount; zero cash booked",
                activity_id=activity.id,
            )
        )
        return None
    charges = activity.fee + activity.tax
    if final.is_zero():
        signed = ZERO
    elif kind is K.SELL and _sell_is_proven_negative(activity, multiplier, final):
        signed = -final
    else:
        signed = _type_directed(kind, final)
    if kind is K.BUY:
        gross = -signed - charges
    elif kind in (K.SELL, K.DEPOSIT, K.DIVIDEND, K.INTEREST, K.CREDIT, K.TRANSFER_IN):
        gross = signed + charges
    elif kind in (K.WITHDRAWAL, K.TRANSFER_OUT):
        gross = -signed - charges
    elif kind in (K.FEE, K.TAX):
        gross = final
    else:
        gross = None
    gross = _type_directed(kind, gross) if gross is not None and gross >= 0 else None
    # Investment-account interest is income; credit-card interest is a charge.
    if account.kind is AccountKind.CREDIT_CARD and kind is K.INTEREST:
        signed = -abs(final)
        gross = None if gross is None else -abs(gross)
    return CashEffect(signed, gross)


def _sell_is_proven_negative(activity: Activity, multiplier: Decimal, final: Decimal) -> bool:
    """A SELL whose charges exceed proceeds books as an outflow, but only when the quantity/price
    economics reproduce the stored magnitude within one minor unit (or 1e-8 relative)."""
    gross = arith.product([activity.quantity, activity.unit_price, multiplier])
    if gross is None or gross <= 0:
        return False
    expected = gross - activity.fee - activity.tax
    if expected >= 0:
        return False
    tolerance = max(final * Decimal("0.00000001"), Decimal("0.01"))  # USD minor unit
    return abs(abs(expected) - final) <= tolerance


def _type_directed(kind: ActivityKind, amount: Decimal) -> Decimal:
    if kind in (K.SELL, K.DEPOSIT, K.DIVIDEND, K.INTEREST, K.CREDIT, K.TRANSFER_IN):
        return abs(amount)
    if kind in (K.BUY, K.WITHDRAWAL, K.FEE, K.TAX, K.TRANSFER_OUT):
        return -abs(amount)
    return ZERO


def _action_for(activity: Activity, diagnostics: list[Diagnostic]) -> Action | None:
    kind, asset, subtype = activity.kind, activity.asset, activity.subtype
    intent = (
        Intent.OPEN
        if subtype is Subtype.POSITION_OPEN
        else Intent.CLOSE
        if subtype is Subtype.POSITION_CLOSE
        else None
    )

    def diagnose(code: str, message: str) -> None:
        diagnostics.append(Diagnostic(code, message, activity_id=activity.id))

    if kind in (K.BUY, K.SELL):
        if asset is None:
            diagnose(Code.UNKNOWN_ASSET, "trade without an asset; cash effect only")
            return None
        side = Side.BUY if kind is K.BUY else Side.SELL
        return Trade(asset, side, activity.quantity, activity.unit_price, intent)
    if kind.is_transfer and asset is not None:
        direction = Direction.IN if kind is K.TRANSFER_IN else Direction.OUT
        legacy = activity.amount if activity.amount and not activity.amount.is_zero() else None
        return SecurityTransfer(
            asset, direction, activity.quantity, activity.unit_price, legacy,
            activity.source_group_id,
        )  # fmt: skip
    if kind is K.SPLIT:
        if asset is None:
            diagnose(Code.UNKNOWN_ASSET, "SPLIT without an asset; ignored")
            return None
        amount = activity.amount
        ratio = amount if amount is not None and amount > 0 else activity.quantity
        if ratio <= 0:
            diagnose(Code.INVALID_SPLIT_RATIO, "SPLIT without a positive ratio; ignored")
            return None
        return Split(asset, ratio)
    amount = abs(activity.amount) if activity.amount is not None else ZERO
    if kind is K.ADJUSTMENT:
        if asset is None:
            if subtype in (Subtype.RETURN_OF_CAPITAL, Subtype.NOTIONAL_DISTRIBUTION):
                diagnose(Code.UNKNOWN_ASSET, "cost basis adjustment requires an asset")
            return None
        if subtype is Subtype.OPTION_EXPIRY:
            return OptionExpiry(asset, activity.quantity)
        if subtype is Subtype.RETURN_OF_CAPITAL:
            return ReturnOfCapital(asset, amount)
        if subtype is Subtype.NOTIONAL_DISTRIBUTION:
            return NotionalDistribution(asset, amount)
        return None
    if kind is K.DIVIDEND and asset is not None and subtype is Subtype.RETURN_OF_CAPITAL:
        # A distribution of capital: its gross amount (cash plus withheld) is cost recovered.
        return ReturnOfCapital(asset, amount + activity.fee + activity.tax)
    return None
