"""Translate a Quicken read into a statement without accessing storage."""

from collections import defaultdict
from datetime import date
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal

from ..statement import (
    Coverage,
    Problem,
    Statement,
    StatementAccount,
    StatementCategory,
    StatementLine,
    StatementLot,
    StatementPosition,
    StatementPositionMethod,
    StatementPrice,
    StatementSecurity,
    StatementTransaction,
)
from .mapping import SECURITY_TYPES, ActivityDraft, map_transactions, propose_account
from .reader import QuickenData

_NON_CASH_TYPES = {2, 13, 14, 15, 16, 17, 23}
_ZERO = Decimal(0)


def _last_four(number: str | None) -> str | None:
    digits = "".join(c for c in number or "" if c.isascii() and c.isdigit())
    return digits[-4:] if len(digits) >= 4 else None


def _securities(data: QuickenData, accounts: dict[int, str]) -> dict[int, StatementSecurity]:
    txn_positions = {txn.position_pk for txn in data.transactions}
    eligible = {
        position.security_pk
        for position in data.positions
        if position.account_pk in accounts or position.pk in txn_positions
    }
    return {
        s.pk: StatementSecurity(
            s.guid,
            s.ticker,
            s.quote_symbol or s.ticker,
            s.cusip,
            s.name,
            SECURITY_TYPES.get(s.type_code, "other"),
            "USD",
        )
        for s in data.securities
        if s.pk in eligible
    }


def _prices(
    data: QuickenData, securities: dict[int, StatementSecurity]
) -> tuple[StatementPrice, ...]:
    closes: dict[tuple[str, date], Decimal] = {}
    for quote in data.quotes:
        security = securities.get(quote.security_pk)
        if security is not None and quote.day is not None and quote.close is not None:
            closes[security.ref, quote.day] = quote.close
    return tuple(StatementPrice(ref, day, close) for (ref, day), close in closes.items())


def _transaction(draft: ActivityDraft) -> StatementTransaction:
    return StatementTransaction(
        ref=draft.guid,
        account_ref=draft.account_guid,
        date=draft.date,
        activity_type=draft.activity_type,
        subtype=draft.subtype,
        amount=draft.amount,
        fee=draft.fee,
        payee=draft.payee,
        security_ref=draft.security_guid,
        quantity=draft.quantity,
        unit_price=draft.unit_price,
        acquired=draft.acquired,
        transfer_ref=draft.transfer_partner,
        is_placeholder=draft.is_placeholder,
        lot_assignments=draft.lot_assignments,
        lines=tuple(
            StatementLine(line.sequence, line.category_guid, line.amount, line.is_transfer)
            for line in draft.lines
        ),
        tags=draft.tags,
    )


def _lots(
    data: QuickenData, accounts: dict[int, str], securities: dict[int, StatementSecurity]
) -> tuple[tuple[StatementLot, ...], int]:
    positions = {
        p.pk: (accounts[p.account_pk], securities[p.security_pk].ref)
        for p in data.positions
        if p.account_pk in accounts
    }
    lots = []
    skipped = 0
    for lot in data.lots:
        if lot.position_pk not in positions:
            continue
        if (
            lot.acquired is None
            or lot.initial_units is None
            or lot.latest_units is None
            or lot.latest_cost is None
        ):
            skipped += 1
            continue
        account, security = positions[lot.position_pk]
        lots.append(
            StatementLot(
                lot.guid,
                account,
                security,
                lot.acquired,
                lot.initial_units,
                lot.latest_units,
                lot.latest_cost,
            )
        )
    return tuple(lots), skipped


def _add_exact(left: Decimal, right: Decimal) -> Decimal:
    if not left:
        return right
    if not right:
        return left
    left_exp, right_exp = left.as_tuple().exponent, right.as_tuple().exponent
    assert isinstance(left_exp, int) and isinstance(right_exp, int)
    # Align both finite operands to the finer scale and leave one digit for a carry.
    precision = max(left.adjusted(), right.adjusted()) - min(left_exp, right_exp) + 2
    return Context(prec=precision, Emin=MIN_EMIN, Emax=MAX_EMAX).add(left, right)


def _positions(
    data: QuickenData, lots: tuple[StatementLot, ...], as_of: date
) -> tuple[StatementPosition, ...]:
    holdings: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    for lot in lots:
        key = lot.account_ref, lot.security_ref
        units, cost = holdings.get(key, (_ZERO, _ZERO))
        holdings[key] = (_add_exact(units, lot.open_quantity), _add_exact(cost, lot.cost_basis))
    rows = [
        StatementPosition(account, security, as_of, units, cost)
        for (account, security), (units, cost) in holdings.items()
        if units
    ]
    cash: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    for txn in data.transactions:
        if txn.day is not None and txn.amount is not None and txn.ztype not in _NON_CASH_TYPES:
            cash[txn.account_pk] = _add_exact(cash[txn.account_pk], txn.amount)
    rows.extend(StatementPosition(a.guid, None, as_of, cash[a.pk], None) for a in data.accounts)
    return tuple(rows)


def quicken_statement(data: QuickenData, as_of: date) -> Statement:
    """Build a full statement with positions dated by the caller."""
    refs = {a.pk: a.guid for a in data.accounts}
    securities = _securities(data, refs)
    eligible = {s.ref for s in securities.values()}
    accounts = []
    methods = []
    for record in data.accounts:
        proposal = propose_account(record, data)
        accounts.append(
            StatementAccount(
                ref=record.guid,
                name=proposal.name,
                account_type=proposal.account_type,
                currency=record.currency,
                closed=record.closed,
                institution=record.institution or None,
                account_number=record.account_number,
                last_four=_last_four(record.account_number),
                tracking_mode=proposal.tracking_mode,
                bucket_key=proposal.bucket_key,
                source_kind=proposal.source_kind,
                cost_basis_method=proposal.cost_basis_method.lower(),
                is_included=proposal.is_included,
            )
        )
        methods.extend(
            StatementPositionMethod(record.guid, ref, method.lower())
            for ref, method in proposal.position_methods.items()
            if ref in eligible
        )
    drafts, warnings = map_transactions(data)
    problems = []
    for warning in warnings:
        # map_transactions already groups warnings and appends " (count)".
        code, count = warning.removesuffix(")").rsplit(" (", 1)
        problems.append(Problem(code, int(count)))
    lots, skipped = _lots(data, refs, securities)
    if skipped:
        problems.append(Problem("lots missing a date, units or cost", skipped))
    categories = {c.pk: c.guid for c in data.categories}
    return Statement(
        source="quicken",
        coverage=Coverage("full"),
        accounts=tuple(accounts),
        securities=tuple(securities.values()),
        prices=_prices(data, securities),
        transactions=tuple(_transaction(draft) for draft in drafts),
        categories=tuple(
            StatementCategory(c.guid, c.name, categories.get(c.parent_pk)) for c in data.categories
        ),
        lots=lots,
        positions=_positions(data, lots, as_of),
        position_methods=tuple(methods),
        problems=tuple(problems),
    )
