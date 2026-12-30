"""Exercise the Quicken mapper with synthetic bundles only."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from duckets.importers.quicken.reader import QuickenData, open_readonly, read_quicken, snapshot_copy
from tests.quicken.synth import (
    SAccount,
    SLotAssignment,
    SPosition,
    SSecurity,
    SSplit,
    STxn,
    SynthQuicken,
    build_quicken,
)

if TYPE_CHECKING:
    from duckets.importers.quicken.mapping import AccountProposal, ActivityDraft

_DAY = date(2001, 2, 1)
_EARLIER = date(2001, 1, 1)
_ACCOUNT = SAccount("acct", "Synthetic Brokerage")
_SECURITY = SSecurity("stock", "Synthetic Stock", type_code=7)


def _read(tmp_path: Path, spec: SynthQuicken) -> QuickenData:
    bundle = build_quicken(tmp_path, spec)
    with closing(open_readonly(snapshot_copy(bundle, tmp_path / "snapshot"))) as connection:
        return read_quicken(connection)


def _investments(
    tmp_path: Path,
    *transactions: STxn,
    splits: tuple[SSplit, ...] = (),
    lot_assignments: tuple[SLotAssignment, ...] = (),
) -> QuickenData:
    return _read(
        tmp_path,
        SynthQuicken(
            accounts=(_ACCOUNT,),
            securities=(_SECURITY,),
            positions=(SPosition("pos", "acct", "stock"),),
            transactions=transactions,
            splits=splits,
            lot_assignments=lot_assignments,
        ),
    )


def _map(data: QuickenData) -> tuple[list["ActivityDraft"], list[str]]:
    from duckets.importers.quicken.mapping import ActivityDraft, LineDraft, map_transactions

    pks = {txn.guid: txn.pk for txn in data.transactions}
    categories = {category.pk: category.guid for category in data.categories}

    class LegacyComparison(ActivityDraft):
        def __eq__(self, expected: object) -> bool:
            if not isinstance(expected, ActivityDraft):
                return NotImplemented
            entries = (entry for entry in data.entries if entry.txn_pk == pks.get(expected.guid))
            lines = tuple(
                LineDraft(i, categories.get(entry.category_pk), entry.amount, entry.is_transfer)
                for i, entry in enumerate(entries)
            )
            # Keep the existing expectation for all other fields and compare both full drafts.
            return ActivityDraft(**vars(self)) == replace(expected, lines=lines)

    drafts, warnings = map_transactions(data)
    return [LegacyComparison(**vars(draft)) for draft in drafts], warnings


def _draft(
    activity_type: str,
    *,
    guid: str = "txn",
    account_guid: str = "acct",
    security_guid: str | None = "stock",
    day: date = _DAY,
    subtype: str | None = None,
    quantity: str | None = None,
    unit_price: str | None = None,
    amount: str | None = None,
    fee: str | None = None,
    acquired: date | None = None,
    transfer_partner: str | None = None,
    is_placeholder: bool = False,
    lot_assignments: tuple[tuple[str, Decimal], ...] = (),
) -> "ActivityDraft":
    from duckets.importers.quicken.mapping import ActivityDraft

    return ActivityDraft(
        guid=guid,
        account_guid=account_guid,
        security_guid=security_guid,
        date=day,
        activity_type=activity_type,
        subtype=subtype,
        quantity=None if quantity is None else Decimal(quantity),
        unit_price=None if unit_price is None else Decimal(unit_price),
        amount=None if amount is None else Decimal(amount),
        fee=None if fee is None else Decimal(fee),
        acquired=acquired,
        transfer_partner=transfer_partner,
        is_placeholder=is_placeholder,
        lot_assignments=lot_assignments,
    )


@pytest.mark.parametrize(
    ("signed_amount", "kind", "amount"),
    [(0, "deposit", "0"), (30, "deposit", "30"), (-30, "withdrawal", "30")],
)
def test_ztype_1_cashflow(tmp_path: Path, signed_amount: int, kind: str, amount: str) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 1, _DAY, amount=signed_amount))
    assert _map(data) == ([_draft(kind, security_guid=None, amount=amount)], [])


def test_ztype_2_add_shares(tmp_path: Path) -> None:
    data = _investments(
        tmp_path,
        STxn(
            "txn",
            "acct",
            2,
            _DAY,
            amount=80,
            units=-4,
            position="pos",
            cost_basis=-22,
            commission=2,
            acquired=_EARLIER,
        ),
    )
    assert _map(data) == (
        [_draft("add_shares", quantity="4", unit_price="5.5", acquired=_EARLIER)],
        [],
    )


@pytest.mark.parametrize("code", [3, 4])
def test_ztype_3_buy(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, -42, -4, "pos", commission=2))
    assert _map(data) == ([_draft("buy", quantity="4", unit_price="10", amount="42", fee="2")], [])


def test_ztype_5_buy_to_cover(tmp_path: Path) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 5, _DAY, -25, 2, "pos"))
    assert _map(data) == (
        [_draft("buy_to_cover", quantity="2", unit_price="12.5", amount="25", fee="0")],
        [],
    )


def test_ztype_21_short_sell(tmp_path: Path) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 21, _DAY, -30, -4, "pos", commission=2))
    assert _map(data) == (
        [_draft("short_sell", quantity="4", unit_price="8", amount="30", fee="2")],
        [],
    )


@pytest.mark.parametrize("code", [6, 7])
def test_ztype_6_fee(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, -20, position="pos"))
    assert _map(data) == ([_draft("fee", amount="20")], [])


@pytest.mark.parametrize("code", [8, 9])
def test_ztype_8_capital_gain(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, 20, position="pos"))
    assert _map(data) == ([_draft("capital_gain", amount="20")], [])


def test_ztype_10_dividend(tmp_path: Path) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 10, _DAY, 20, position="pos"))
    assert _map(data) == ([_draft("dividend", amount="20")], [])


def test_ztype_11_interest(tmp_path: Path) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 11, _DAY, 0, position="pos"))
    assert _map(data) == ([_draft("interest", amount="0")], [])


@pytest.mark.parametrize("code", [13, 14, 15, 16])
def test_ztype_13_reinvest(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, -90, -4, "pos", cost_basis=-30))
    assert _map(data) == (
        [_draft("reinvest", subtype="DRIP", quantity="4", unit_price="7.5", amount="30")],
        [],
    )


def test_ztype_17_remove_shares(tmp_path: Path) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 17, _DAY, -36, -3, "pos", transfer="txn"))
    assert _map(data) == ([_draft("remove_shares", quantity="3")], [])


@pytest.mark.parametrize("note", [None, "Synthetic placeholder entry"])
@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (date(2001, 2, 2), date(2001, 2, 2)),
        (date(2001, 6, 1), date(2001, 6, 1)),
        (_DAY, _DAY),
        (_EARLIER, _DAY),
        (None, _DAY),
    ],
    ids=["next-day", "later", "equal", "earlier", "none"],
)
def test_removed_shares_leave_on_a_later_target_date(
    tmp_path: Path, note: str | None, target: date | None, expected: date
) -> None:
    txn = STxn("txn", "acct", 17, _DAY, units=-3, position="pos", note=note, target_day=target)
    assert _map(_investments(tmp_path, txn)) == (
        [_draft("remove_shares", day=expected, quantity="3", is_placeholder=note is not None)],
        [],
    )


def test_only_removed_shares_take_the_target_date(tmp_path: Path) -> None:
    data = _investments(
        tmp_path,
        *(
            STxn(f"type-{code}", "acct", code, _DAY, 20, 4, "pos", cost_basis=20,
                 numerator=2, denominator=1, target_day=date(2001, 6, 1))
            for code in range(1, 24)
            if code != 17
        ),
    )  # fmt: skip
    drafts, _ = _map(data)
    assert drafts[1].activity_type == "add_shares"
    assert {draft.date for draft in drafts} == {_DAY}


def test_ztype_18_return_of_capital(tmp_path: Path) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 18, _DAY, 20, position="pos"))
    assert _map(data) == ([_draft("return_of_capital", amount="20")], [])


@pytest.mark.parametrize("code", [19, 20])
def test_ztype_19_sell(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, 52, -4, "pos", commission=2))
    assert _map(data) == (
        [_draft("sell", quantity="4", unit_price="13.5", amount="52", fee="2")],
        [],
    )


@pytest.mark.parametrize("code", [19, 20])
@pytest.mark.parametrize(
    ("commission", "price", "fee"),
    [(15, "3.333333333", "15"), (None, "0", "5"), (2, "0", "5"), (5, "0", "5")],
    ids=["fee-larger", "no-fee", "fee-too-small", "fee-equal"],
)
def test_sale_that_cost_money_stays_below_zero(
    tmp_path: Path, code: int, commission: float | None, price: str, fee: str
) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, -5, -3, "pos", None, commission))
    assert _map(data) == (
        [_draft("sell", quantity="3", unit_price=price, amount="-5", fee=fee)],
        [],
    )


@pytest.mark.parametrize("code", [6, 7])
def test_refunded_fee_is_below_zero(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, 4, position="pos"))
    assert _map(data) == ([_draft("fee", amount="-4")], [])


@pytest.mark.parametrize("code", [6, 7])
def test_fee_of_nothing_has_no_sign(tmp_path: Path, code: int) -> None:
    ((draft,), _) = _map(_investments(tmp_path, STxn("txn", "acct", code, _DAY, 0)))
    assert (draft.activity_type, str(draft.amount)) == ("fee", "0")


def test_ztype_23_split(tmp_path: Path) -> None:
    data = _investments(
        tmp_path,
        STxn("txn", "acct", 23, _DAY, -20, position="pos", numerator=3, denominator=2),
        splits=(SSplit("stock", _DAY, 2, 1),),
    )
    assert _map(data) == ([_draft("split", amount="1.5")], [])


@pytest.mark.parametrize("code", [12, 22, 99])
def test_ztype_12_other(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, -20, -4, "pos"))
    assert _map(data) == (
        [_draft("other")],
        [f"Transactions kept as Other: Quicken type {code} (1)"],
    )


def test_cash_transfer_pairs_point_at_each_other(tmp_path: Path) -> None:
    data = _read(
        tmp_path,
        SynthQuicken(
            accounts=(_ACCOUNT, SAccount("cash", "Synthetic Checking", "CHECKING")),
            transactions=(
                STxn("in", "cash", 1, _DAY, 40, transfer="out"),
                STxn("out", "acct", 1, _EARLIER, -40, transfer="in"),
            ),
        ),
    )
    assert _map(data) == (
        [
            _draft(
                "transfer_in",
                guid="in",
                account_guid="cash",
                security_guid=None,
                amount="40",
                transfer_partner="out",
            ),
            _draft(
                "transfer_out",
                guid="out",
                security_guid=None,
                day=_EARLIER,
                amount="40",
                transfer_partner="in",
            ),
        ],
        [],
    )


def test_unpaired_transfer_is_a_plain_deposit(tmp_path: Path) -> None:
    data = _investments(
        tmp_path,
        STxn("dangling", "acct", 1, _DAY, 30, transfer="deleted"),
        STxn("plain", "acct", 1, _DAY, -20),
        STxn("scrubbed", "acct", 1, _DAY, 30, transfer="deleted"),
        STxn("deleted", "acct", 1, _DAY, -30, deleted=True),
    )
    dangling, plain, scrubbed = data.transactions
    data = replace(data, transactions=(replace(dangling, transfer_partner_pk=99), plain, scrubbed))
    assert _map(data) == (
        [
            _draft("deposit", guid="dangling", security_guid=None, amount="30"),
            _draft("withdrawal", guid="plain", security_guid=None, amount="20"),
            _draft("deposit", guid="scrubbed", security_guid=None, amount="30"),
        ],
        ["Transfers with no other side, kept as deposits or withdrawals (1)"],
    )


@pytest.mark.parametrize("code", [8, 9, 10, 11, 18])
def test_negative_income_is_other(tmp_path: Path, code: int) -> None:
    txn = STxn("txn", "acct", code, _DAY, -20, position="pos")
    data = _investments(tmp_path, txn, replace(txn, guid="second", amount=-10))
    assert _map(data) == (
        [_draft("other"), _draft("other", guid="second")],
        [f"Transactions kept as Other, with income below zero: Quicken type {code} (2)"],
    )


@pytest.mark.parametrize("code", [2, 3, 4, 5, 13, 14, 15, 16, 17, 19, 20, 21])
def test_missing_units_is_other(tmp_path: Path, code: int) -> None:
    txn = STxn("txn", "acct", code, _DAY, 20, position="pos", cost_basis=10)
    data = _investments(tmp_path, txn, replace(txn, guid="zero", units=0))
    assert _map(data) == (
        [_draft("other"), _draft("other", guid="zero")],
        [f"Transactions kept as Other, with no number of units: Quicken type {code} (2)"],
    )


@pytest.mark.parametrize("code", [2, 13, 14, 15, 16])
def test_missing_cost_basis_is_other(tmp_path: Path, code: int) -> None:
    txn = STxn("txn", "acct", code, _DAY, 20, units=4, position="pos")
    data = _investments(tmp_path, txn, replace(txn, guid="second"))
    assert _map(data) == (
        [_draft("other"), _draft("other", guid="second")],
        [f"Transactions kept as Other, with no cost basis: Quicken type {code} (2)"],
    )


@pytest.mark.parametrize("code", [1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 18, 19, 20, 21])
def test_missing_required_amount_is_other(tmp_path: Path, code: int) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", code, _DAY, units=4, position="pos"))
    data = replace(data, transactions=(replace(data.transactions[0], amount=None),))
    assert _map(data) == (
        [_draft("other")],
        [f"Transactions kept as Other, with no amount: Quicken type {code} (1)"],
    )


def test_transaction_without_date_skipped(tmp_path: Path) -> None:
    txn = STxn("txn", "acct", 1, _DAY, 10)
    data = _investments(tmp_path, txn, replace(txn, guid="undated"), replace(txn, guid="last"))
    first, undated, last = data.transactions
    data = replace(data, transactions=(first, replace(undated, day=None), last))
    assert _map(data) == (
        [
            _draft("deposit", security_guid=None, amount="10"),
            _draft("deposit", guid="last", security_guid=None, amount="10"),
        ],
        ["Transactions left out, with no date (1)"],
    )


def test_placeholder_flagged(tmp_path: Path) -> None:
    data = _investments(
        tmp_path,
        STxn("txn", "acct", 10, _DAY, 20, position="pos", note="Synthetic pLaCeHoLdEr note"),
    )
    assert _map(data) == ([_draft("dividend", amount="20", is_placeholder=True)], [])


def test_sell_carries_quicken_lot_assignments(tmp_path: Path) -> None:
    buy = STxn("buy-one", "acct", 3, _EARLIER, -10, 2, "pos")
    sell = STxn("txn", "acct", 20, _DAY, 30, -3, "pos")
    data = _investments(
        tmp_path,
        buy,
        replace(buy, guid="buy-two"),
        sell,
        lot_assignments=(
            SLotAssignment("a", "buy-two", "txn", 2),
            SLotAssignment("b", "buy-two", "txn", 1),
            SLotAssignment("c", "buy-one", "txn", 1),
        ),
    )
    first, missing, last = data.lot_assignments
    data = replace(data, lot_assignments=(first, replace(missing, units=None), last))
    drafts, warnings = _map(data)
    assert drafts[-1] == _draft(
        "sell",
        quantity="3",
        unit_price="10",
        amount="30",
        fee="0",
        lot_assignments=(("buy-two", Decimal(2)), ("buy-one", Decimal(1))),
    )
    assert warnings == ["Tax lot choices left out, with no number of units (1)"]


def test_split_ratio_from_security_split(tmp_path: Path) -> None:
    data = _investments(
        tmp_path,
        STxn("txn", "acct", 23, _DAY, position="pos"),
        STxn("no-ratio", "acct", 23, date(2001, 3, 1), position="pos"),
        splits=(SSplit("stock", _EARLIER, 2, 1), SSplit("stock", _DAY, 5, 2)),
    )
    assert _map(data) == (
        [_draft("split", amount="2.5"), _draft("other", guid="no-ratio", day=date(2001, 3, 1))],
        ["Stock splits kept as Other, with no ratio (1)"],
    )


@pytest.mark.parametrize(
    ("amount", "units", "price"),
    [
        (10, 3, "3.333333333"),
        (1, 1024, "0.000976562"),
        (3, 1024, "0.002929688"),
        (80, 4, "20"),
    ],
)
def test_unit_price_rounded_to_nine_places(
    tmp_path: Path, amount: int, units: int, price: str
) -> None:
    data = _investments(tmp_path, STxn("txn", "acct", 3, _DAY, -amount, units, "pos"))
    drafts, _ = _map(data)
    unit_price = drafts[0].unit_price
    assert unit_price is not None
    assert format(unit_price, "f") == price


def test_unknown_ztype_warns_once_per_code(tmp_path: Path) -> None:
    data = _read(
        tmp_path,
        SynthQuicken(
            accounts=(_ACCOUNT,),
            securities=(
                SSecurity("one", "Synthetic One", type_code=41),
                SSecurity("two", "Synthetic Two", type_code=7),
                SSecurity("three", "Synthetic Three", type_code=42),
                SSecurity("four", "Synthetic Four", type_code=41),
            ),
            transactions=(
                STxn("one", "acct", 99, _DAY),
                STxn("two", "acct", 10, _DAY, -10),
                STxn("three", "acct", 40, _DAY),
                STxn("four", "acct", 99, _DAY),
            ),
        ),
    )
    _, warnings = _map(data)
    assert warnings == [
        "Transactions kept as Other: Quicken type 99 (2)",
        "Transactions kept as Other, with income below zero: Quicken type 10 (1)",
        "Transactions kept as Other: Quicken type 40 (1)",
        "Securities kept as Other: Quicken type 41 (2)",
        "Securities kept as Other: Quicken type 42 (1)",
    ]


def test_warning_text_never_carries_file_text(tmp_path: Path) -> None:
    data = _read(
        tmp_path,
        SynthQuicken(
            accounts=(_ACCOUNT,),
            securities=(SSecurity("stock", "Synthetic Stock", type_code="Not public 1234"),),
            transactions=(
                STxn("file-text", "acct", "Not public 1234", _DAY),
                STxn("long-int", "acct", 1234567, _DAY),
                STxn("bounded-int", "acct", 99, _DAY),
            ),
        ),
    )

    _, warnings = _map(data)

    assert "Transactions kept as Other: Quicken type unknown (2)" in warnings
    assert "Securities kept as Other: Quicken type unknown (1)" in warnings
    assert "Transactions kept as Other: Quicken type 99 (1)" in warnings
    assert "Not public" not in "\n".join(warnings)
    assert "1234" not in "\n".join(warnings)
    assert "1234567" not in "\n".join(warnings)


@pytest.fixture
def identifiable_synthetic_data(tmp_path: Path) -> QuickenData:
    return _read(
        tmp_path,
        SynthQuicken(
            accounts=(SAccount("synthetic-acct-marker", "Synthetic Account Marker"),),
            securities=(
                SSecurity("synthetic-sec-marker", "Synthetic Security Marker", type_code=75),
                SSecurity("synthetic-second-sec-marker", "Synthetic Second Security", type_code=7),
            ),
            positions=(
                SPosition(
                    "synthetic-position-marker",
                    "synthetic-acct-marker",
                    "synthetic-sec-marker",
                    cost_basis=49,
                ),
                SPosition(
                    "synthetic-second-position-marker",
                    "synthetic-acct-marker",
                    "synthetic-second-sec-marker",
                ),
            ),
            transactions=(
                STxn(
                    "synthetic-txn-marker",
                    "synthetic-acct-marker",
                    3,
                    _DAY,
                    -12000,
                    30,
                    "synthetic-position-marker",
                    note="Synthetic Note Marker",
                ),
                STxn(
                    "synthetic-other-txn-marker",
                    "synthetic-acct-marker",
                    90,
                    _DAY,
                    14000,
                    position="synthetic-position-marker",
                    note="Synthetic Note Marker",
                ),
            ),
        ),
    )


def _assert_no_markers(texts: list[str]) -> None:
    for marker in (
        "synthetic-acct-marker",
        "Synthetic Account Marker",
        "synthetic-sec-marker",
        "Synthetic Security Marker",
        "synthetic-position-marker",
        "synthetic-txn-marker",
        "synthetic-other-txn-marker",
        "Synthetic Note Marker",
        "12000",
        "14000",
    ):
        assert all(marker not in text for text in texts)


def test_warnings_carry_no_household_data(identifiable_synthetic_data: QuickenData) -> None:
    _, warnings = _map(identifiable_synthetic_data)
    assert warnings == [
        "Transactions kept as Other: Quicken type 90 (1)",
        "Securities kept as Other: Quicken type 75 (1)",
    ]
    _assert_no_markers(warnings)


def test_draft_repr_carries_no_household_data(identifiable_synthetic_data: QuickenData) -> None:
    data = identifiable_synthetic_data
    drafts, _ = _map(data)
    proposal = _propose(data)
    assert proposal.position_methods == {"synthetic-sec-marker": "UNSUPPORTED:49"}
    _assert_no_markers([*(repr(draft) for draft in drafts), repr(proposal)])
    assert all("Decimal" not in repr(draft) for draft in drafts)


def _propose(data: QuickenData) -> "AccountProposal":
    from duckets.importers.quicken.mapping import propose_account

    return propose_account(data.accounts[0], data)


@pytest.fixture
def proposal_for(tmp_path: Path) -> Callable[..., "AccountProposal"]:
    def propose(type_name: str, name: str = "Synthetic Account"):
        proposal = _propose(
            _read(tmp_path, SynthQuicken(accounts=(SAccount("acct", name, type_name),)))
        )
        assert proposal.guid == "acct"
        assert proposal.name == name
        assert proposal.account_type == type_name
        assert proposal.tracking_mode == "transactions"
        assert proposal.cost_basis_method == "FIFO"
        assert proposal.position_methods == {}
        return proposal

    return propose


@pytest.mark.parametrize("type_name", ["CHECKING", "SAVINGS", "CASH", "BROKERAGEEXAMPLE"])
def test_propose_taxable(proposal_for: Callable[..., "AccountProposal"], type_name: str) -> None:
    result = proposal_for(type_name, "Synthetic xHSAnot")
    assert (result.bucket_key, result.source_kind) == ("taxable", "whole")


@pytest.mark.parametrize(
    "type_name",
    [
        "RETIREMENTIRA",
        "RETIREMENTSEP",
        "RETIREMENTKEOGH",
        "DEFERREDCOMPRETIREMENT401K",
        "DEFERREDCOMPRETIREMENT403B",
    ],
)
def test_propose_tax_deferred(
    proposal_for: Callable[..., "AccountProposal"], type_name: str
) -> None:
    result = proposal_for(type_name)
    assert (result.bucket_key, result.source_kind) == ("tax_deferred", "pre_tax")


@pytest.mark.parametrize("type_name", ["RETIREMENTROTHIRA", "DEFERREDCOMPRETIREMENTROTH401K"])
def test_propose_tax_free(proposal_for: Callable[..., "AccountProposal"], type_name: str) -> None:
    result = proposal_for(type_name)
    assert (result.bucket_key, result.source_kind) == ("tax_free", "roth")


@pytest.mark.parametrize("type_name", ["CREDITCARD", "LIABILITY", "LOAN", "MORTGAGE", "HOMEEQUITY"])
def test_propose_liabilities(
    proposal_for: Callable[..., "AccountProposal"], type_name: str
) -> None:
    result = proposal_for(type_name)
    assert (result.bucket_key, result.source_kind) == ("liabilities", "whole")


@pytest.mark.parametrize("type_name", ["ASSET", "REALESTATE", "MADEUP"])
def test_propose_real_estate(
    proposal_for: Callable[..., "AccountProposal"], type_name: str
) -> None:
    result = proposal_for(type_name)
    assert (result.bucket_key, result.source_kind) == ("real_estate", "whole")


def test_propose_hsa(proposal_for: Callable[..., "AccountProposal"]) -> None:
    result = proposal_for("RETIREMENTIRA", "Synthetic (hSa)")
    assert (result.bucket_key, result.source_kind) == ("tax_free", "whole")


@pytest.mark.parametrize(
    ("type_name", "name", "expected"),
    [
        ("BROKERAGENORMAL", "Synthetic 529", ("education_529", None, "tax_free", "whole")),
        ("RETIREMENTPLAN", "Synthetic 409(a)", ("retirement", "409a", "tax_deferred", "pre_tax")),
        ("REALESTATE", "Synthetic Account", ("asset", None, "real_estate", "whole")),
        ("MADEUP", "Synthetic Account", (None, None, "real_estate", "whole")),
    ],
)
def test_propose_kind(
    proposal_for: Callable[..., "AccountProposal"], type_name: str, name: str, expected: tuple
) -> None:
    result = proposal_for(type_name, name)
    assert (result.kind, result.plan_type, result.bucket_key, result.source_kind) == expected


def test_propose_closed_account_like_an_open_one(tmp_path: Path) -> None:
    opened, closed = (
        _propose(
            _read(
                tmp_path / str(closed),
                SynthQuicken(accounts=(SAccount("acct", "Example", "CHECKING", closed=closed),)),
            )
        )
        for closed in (False, True)
    )
    assert closed == opened


def test_position_method_override(tmp_path: Path) -> None:
    data = _read(
        tmp_path,
        SynthQuicken(
            accounts=(
                replace(_ACCOUNT, cost_basis={"STOCK": 8, "MUTUALFUND": 1, "OTHER": 9}),
                SAccount("other-acct", "Another Synthetic Account"),
            ),
            securities=(
                _SECURITY,
                SSecurity("fund", "Synthetic Fund", type_code=4),
                SSecurity("index", "Synthetic Index", type_code=3),
                SSecurity("unknown", "Synthetic Unknown", type_code=80),
                SSecurity("other-security", "Synthetic Other", type_code=6),
            ),
            positions=(
                SPosition("stock-pos", "acct", "stock", cost_basis=1),
                SPosition("fund-pos", "acct", "fund", cost_basis=0),
                SPosition("index-pos", "acct", "index", cost_basis=0),
                SPosition("unknown-pos", "acct", "unknown"),
                SPosition("other-pos", "acct", "other-security", cost_basis=1),
                SPosition("other-account-pos", "other-acct", "fund", cost_basis=3),
            ),
        ),
    )
    result = _propose(data)
    assert result.cost_basis_method == "FIFO"
    assert result.position_methods == {"index": "UNSUPPORTED:9", "unknown": "UNSUPPORTED:9"}


@pytest.mark.parametrize(
    ("security", "expected_method"),
    [
        pytest.param(_SECURITY, "UNSUPPORTED:8", id="stock"),
        pytest.param(SSecurity("fund", "Synthetic Fund", type_code=4), "UNSUPPORTED:11", id="fund"),
    ],
)
@pytest.mark.parametrize("position_code", [None, 0], ids=["unset", "zero"])
def test_position_method_falls_back_to_account_asset_class(
    tmp_path: Path, security: SSecurity, expected_method: str, position_code: int | None
) -> None:
    data = _read(
        tmp_path,
        SynthQuicken(
            accounts=(replace(_ACCOUNT, cost_basis={"STOCK": 8, "MUTUALFUND": 11, "OTHER": 9}),),
            securities=(
                security,
                SSecurity("fifo-one", "Synthetic One", type_code=7),
                SSecurity("fifo-two", "Synthetic Two", type_code=4),
            ),
            positions=(
                SPosition("fallback-pos", "acct", security.guid, cost_basis=position_code),
                SPosition("fifo-one-pos", "acct", "fifo-one", cost_basis=1),
                SPosition("fifo-two-pos", "acct", "fifo-two", cost_basis=1),
            ),
        ),
    )
    result = _propose(data)
    assert result.cost_basis_method == "FIFO"
    assert result.position_methods == {security.guid: expected_method}


@pytest.mark.parametrize(
    ("codes", "method", "overrides"),
    [
        ((0, 8, 8), "UNSUPPORTED:8", {"sec-0": "FIFO"}),
        ((8, 0), "FIFO", {"sec-0": "UNSUPPORTED:8"}),
        ((8, 11), "UNSUPPORTED:11", {"sec-0": "UNSUPPORTED:8"}),
    ],
)
def test_account_method_is_most_common(
    tmp_path: Path, codes: tuple[int, ...], method: str, overrides: dict[str, str]
) -> None:
    data = _read(
        tmp_path,
        SynthQuicken(
            accounts=(replace(_ACCOUNT, cost_basis={}),),
            securities=tuple(
                SSecurity(f"sec-{i}", "Synthetic Fund", type_code=4) for i in range(len(codes))
            ),
            positions=tuple(
                SPosition(f"pos-{i}", "acct", f"sec-{i}", cost_basis=code)
                for i, code in enumerate(codes)
            ),
        ),
    )
    result = _propose(data)
    assert (result.cost_basis_method, result.position_methods) == (method, overrides)


def test_draft_carries_payee_lines_tags(tmp_path):
    from duckets.importers.quicken.mapping import map_transactions
    from tests.quicken.synth import split_purchase

    (draft,), _ = map_transactions(_read(tmp_path, split_purchase()))
    assert draft.payee == "Corner Market"
    assert [
        (line.sequence, line.category_guid, line.amount, line.is_transfer) for line in draft.lines
    ] == [
        (0, "groceries", Decimal("-60.00"), False),
        (1, "food", Decimal("-40.00"), False),
    ]
    assert draft.tags == ("Reimbursable", "Vacation")
    for private_name in ("Corner Market", "Vacation", "Reimbursable"):
        assert private_name not in repr(draft)


def test_transfer_line_flagged(tmp_path):
    from duckets.importers.quicken.mapping import map_transactions
    from tests.quicken.synth import split_purchase

    spec = split_purchase()
    (txn,) = spec.transactions
    first, second = txn.lines
    spec = replace(
        spec, transactions=(replace(txn, lines=(first, replace(second, transfer=True))),)
    )
    (draft,), _ = map_transactions(_read(tmp_path, spec))
    assert [line.is_transfer for line in draft.lines] == [False, True]


def test_tags_pooled_case_insensitive(tmp_path):
    from duckets.importers.quicken.mapping import map_transactions
    from tests.quicken.synth import split_purchase

    spec = split_purchase()
    (txn,) = spec.transactions
    first, second = txn.lines
    txn = replace(
        txn, lines=(replace(first, tags=("vacation",)), replace(second, tags=("Vacation",)))
    )
    (draft,), _ = map_transactions(_read(tmp_path, replace(spec, transactions=(txn,))))
    assert draft.tags == ("vacation",)
