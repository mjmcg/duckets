"""Translate Quicken records into activities and account proposals without storing them."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, localcontext

from .reader import QAccount, QEntry, QLotAssignment, QTransaction, QuickenData, qdec

COST_BASIS_CODES = {0: "FIFO", 1: "FIFO"}
SECURITY_TYPES = {3: "other", 4: "mutual_fund", 6: "other", 7: "stock"}
ASSET_CLASS = {7: "STOCK", 4: "MUTUALFUND", 3: "OTHER", 6: "OTHER"}

_INCOME = {
    8: "capital_gain",
    9: "capital_gain",
    10: "dividend",
    11: "interest",
    18: "return_of_capital",
}
_BUYS = {3: "buy", 4: "buy", 5: "buy_to_cover"}
_SALES = {19: "sell", 20: "sell", 21: "short_sell"}
_REINVEST = {13, 14, 15, 16}
_BASIS_REQUIRED = {2, *_REINVEST}
_UNITS_REQUIRED = {17, *_BASIS_REQUIRED, *_BUYS, *_SALES}
_AMOUNT_REQUIRED = {1, 6, 7, *_INCOME, *_BUYS, *_SALES}

_TAX_DEFERRED = {
    "RETIREMENTIRA",
    "RETIREMENTSEP",
    "RETIREMENTKEOGH",
    "DEFERREDCOMPRETIREMENT401K",
    "DEFERREDCOMPRETIREMENT403B",
}
_ROTH = {"RETIREMENTROTHIRA", "DEFERREDCOMPRETIREMENTROTH401K"}
_LIABILITIES = {"CREDITCARD", "LIABILITY", "LOAN", "MORTGAGE", "HOMEEQUITY"}
_HSA = re.compile(r"\bhsa\b", re.IGNORECASE)


def _warning_code(code: object) -> str:
    return str(code) if type(code) is int and 0 <= code <= 999 else "unknown"


@dataclass(frozen=True)
class LineDraft:
    sequence: int
    category_guid: str | None = field(repr=False)
    amount: Decimal | None = field(repr=False)
    is_transfer: bool


@dataclass(frozen=True)
class ActivityDraft:
    guid: str = field(repr=False)
    account_guid: str = field(repr=False)
    security_guid: str | None = field(repr=False)
    date: date
    activity_type: str
    subtype: str | None
    quantity: Decimal | None = field(repr=False)
    unit_price: Decimal | None = field(repr=False)
    amount: Decimal | None = field(repr=False)
    fee: Decimal | None = field(repr=False)
    acquired: date | None = field(repr=False)
    transfer_partner: str | None = field(repr=False)
    is_placeholder: bool = field(repr=False)
    lot_assignments: tuple[tuple[str, Decimal], ...] = field(repr=False)
    payee: str | None = field(default=None, repr=False)
    lines: tuple[LineDraft, ...] = ()
    tags: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class AccountProposal:
    guid: str = field(repr=False)
    name: str = field(repr=False)
    account_type: str
    bucket_key: str
    source_kind: str
    tracking_mode: str
    cost_basis_method: str
    position_methods: dict[str, str] = field(repr=False)
    is_included: bool


def _unit_price(amount: Decimal, quantity: Decimal, adjustment: Decimal = Decimal(0)) -> Decimal:
    with localcontext() as ctx:
        # Reader values have at most nine fractional places. Keep guard digits so division
        # cannot round a value onto a false half-even tie before qdec rounds to nine places.
        ctx.prec = (
            max(amount.adjusted(), adjustment.adjusted(), 0) + len(quantity.as_tuple().digits) + 24
        )
        price = qdec((amount + adjustment) / quantity)
    assert price is not None
    return price


def _map_activity(
    draft: ActivityDraft,
    txn: QTransaction,
    ratio: Decimal | None,
    txn_guids: dict[int, str],
    assignments: list[QLotAssignment] | None,
    warnings: Counter[str],
) -> ActivityDraft:
    code = txn.ztype
    warning_code = _warning_code(code)
    units, amount, basis = txn.units, txn.amount, txn.cost_basis
    invalid = False
    if code in _UNITS_REQUIRED and not units:
        warnings[f"ztype {warning_code}: missing units mapped to other"] += 1
        invalid = True
    if code in _BASIS_REQUIRED and basis is None:
        warnings[f"ztype {warning_code}: missing cost basis mapped to other"] += 1
        invalid = True
    if code in _AMOUNT_REQUIRED and amount is None:
        warnings[f"ztype {warning_code}: missing amount mapped to other"] += 1
        invalid = True
    if code in _INCOME and amount is not None and amount < 0:
        warnings[f"ztype {warning_code}: negative income mapped to other"] += 1
        invalid = True
    if invalid:
        return draft

    if code == 1:
        assert amount is not None
        partner = None
        if txn.transfer_partner_pk is not None:
            partner = txn_guids.get(txn.transfer_partner_pk)
            if partner is None:
                warnings["transfers without a partner kept as deposits or withdrawals"] += 1
        if partner is not None:
            activity_type = "transfer_in" if amount >= 0 else "transfer_out"
        else:
            activity_type = "deposit" if amount >= 0 else "withdrawal"
        return replace(
            draft, activity_type=activity_type, amount=amount.copy_abs(), transfer_partner=partner
        )
    if code in _INCOME or code in (6, 7):
        assert amount is not None
        return replace(draft, activity_type=_INCOME.get(code, "fee"), amount=amount.copy_abs())
    if code == 23:
        if ratio is None:
            warnings["split without a ratio mapped to other"] += 1
            return draft
        return replace(draft, activity_type="split", amount=ratio)
    if code not in _UNITS_REQUIRED:
        warnings[f"ztype {warning_code}: mapped to other"] += 1
        return draft

    assert units is not None
    quantity = units.copy_abs()
    if code == 17:
        return replace(draft, activity_type="remove_shares", quantity=quantity)
    if code in _BASIS_REQUIRED:
        assert basis is not None
        cost = basis.copy_abs()
        price = _unit_price(cost, quantity)
        if code == 2:
            return replace(
                draft,
                activity_type="add_shares",
                quantity=quantity,
                unit_price=price,
                acquired=txn.acquired,
            )
        return replace(
            draft,
            activity_type="reinvest",
            subtype="DRIP",
            quantity=quantity,
            unit_price=price,
            amount=cost,
        )

    assert amount is not None
    amount = amount.copy_abs()
    fee = txn.commission if txn.commission is not None else Decimal(0)
    if code in _BUYS:
        return replace(
            draft,
            activity_type=_BUYS[code],
            quantity=quantity,
            unit_price=_unit_price(amount, quantity, fee.copy_negate()),
            amount=amount,
            fee=fee,
        )

    activity_type = _SALES[code]
    lots = []
    if activity_type == "sell" and assignments:
        for assignment in assignments:
            if assignment.units is None:
                warnings["lot assignments without units dropped"] += 1
            else:
                lots.append((txn_guids[assignment.source_txn_pk], assignment.units))
    return replace(
        draft,
        activity_type=activity_type,
        quantity=quantity,
        unit_price=_unit_price(amount, quantity, fee),
        amount=amount,
        fee=fee,
        lot_assignments=tuple(lots),
    )


def map_transactions(data: QuickenData) -> tuple[list[ActivityDraft], list[str]]:
    """Map reader-order transactions and return privacy-safe, counted warnings."""
    accounts = {account.pk: account.guid for account in data.accounts}
    securities = {security.pk: security.guid for security in data.securities}
    positions = {position.pk: position.security_pk for position in data.positions}
    txn_guids = {txn.pk: txn.guid for txn in data.transactions}
    split_ratios = {
        (split.security_pk, split.day): split.ratio
        for split in data.splits
        if split.ratio is not None
    }
    assignments: dict[int, list[QLotAssignment]] = defaultdict(list)
    for assignment in data.lot_assignments:
        assignments[assignment.dest_txn_pk].append(assignment)
    entries: dict[int, list[QEntry]] = defaultdict(list)
    for entry in data.entries:
        entries[entry.txn_pk].append(entry)
    category_guids = {category.pk: category.guid for category in data.categories}
    tag_names = {tag.pk: tag.name for tag in data.tags}

    drafts = []
    warnings: Counter[str] = Counter(dict(data.metadata_warnings))
    for txn in data.transactions:
        if txn.day is None:
            warnings["transactions without a date skipped"] += 1
            continue
        security_pk = positions.get(txn.position_pk) if txn.position_pk is not None else None
        lines = []
        tags: dict[str, str] = {}
        for sequence, entry in enumerate(entries.get(txn.pk, ())):
            category_guid = (
                category_guids[entry.category_pk] if entry.category_pk is not None else None
            )
            lines.append(LineDraft(sequence, category_guid, entry.amount, entry.is_transfer))
            for tag_pk in entry.tag_pks:
                name = tag_names[tag_pk]
                tags.setdefault(name.casefold(), name)
        draft = ActivityDraft(
            guid=txn.guid,
            account_guid=accounts[txn.account_pk],
            security_guid=securities[security_pk] if security_pk is not None else None,
            date=txn.day,
            activity_type="other",
            subtype=None,
            quantity=None,
            unit_price=None,
            amount=None,
            fee=None,
            acquired=None,
            transfer_partner=None,
            is_placeholder="laceholder" in (txn.note or "").lower(),
            lot_assignments=(),
            payee=txn.payee if txn.payee and txn.payee.strip() else None,
            lines=tuple(lines),
            tags=tuple(tags[key] for key in sorted(tags)),
        )
        ratio = txn.ratio
        if txn.ztype == 23 and ratio is None and security_pk is not None:
            ratio = split_ratios.get((security_pk, txn.day))
        drafts.append(
            _map_activity(draft, txn, ratio, txn_guids, assignments.get(txn.pk), warnings)
        )

    for security in data.securities:
        if security.type_code not in SECURITY_TYPES:
            warnings[f"security type {_warning_code(security.type_code)} mapped to other"] += 1
    return drafts, [f"{message} ({count})" for message, count in warnings.items()]


def _account_classification(account: QAccount) -> tuple[str, str]:
    kind = account.type_name
    if _HSA.search(account.name):
        return "tax_free", "whole"
    if kind in {"CHECKING", "SAVINGS", "CASH"} or kind.startswith("BROKERAGE"):
        return "taxable", "whole"
    if kind in _TAX_DEFERRED:
        return "tax_deferred", "pre_tax"
    if kind in _ROTH:
        return "tax_free", "roth"
    if kind in _LIABILITIES:
        return "liabilities", "whole"
    return "real_estate", "whole"


def propose_account(account: QAccount, data: QuickenData) -> AccountProposal:
    """Propose the account's classification and majority cost-basis method."""
    bucket, source = _account_classification(account)
    securities = {security.pk: security for security in data.securities}
    methods = []
    for position in data.positions:
        if position.account_pk != account.pk:
            continue
        security = securities[position.security_pk]
        code = position.cost_basis or account.cost_basis.get(
            ASSET_CLASS.get(security.type_code, "OTHER"), 0
        )
        methods.append((security.guid, COST_BASIS_CODES.get(code, f"UNSUPPORTED:{code}")))
    counts = Counter(method for _, method in methods)
    majority = min(
        counts, key=lambda method: (-counts[method], method != "FIFO", method), default="FIFO"
    )
    return AccountProposal(
        guid=account.guid,
        name=account.name,
        account_type=account.type_name,
        bucket_key=bucket,
        source_kind=source,
        tracking_mode="transactions",
        cost_basis_method=majority,
        position_methods={guid: method for guid, method in methods if method != majority},
        is_included=not account.closed,
    )
