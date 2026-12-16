from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import or_, select

from duckets.models.portfolio import Activity, ActivityLine, ActivityTag, LotAssignment, Tag
from duckets.services.transactions import (
    InvalidReference,
    NoSourceRecord,
    TransactionNotFound,
    UnknownField,
    delete_transaction,
    revert_transaction,
    update_transaction,
)
from tests.importers.test_resolve_commit_undo import _dump
from tests.quicken.synth import split_purchase
from tests.quicken.test_importer import _by_ref, _import


@pytest.fixture
def purchase(session, tmp_path):
    assert _import(session, tmp_path, split_purchase()).status == "ok"
    return _by_ref(session, Activity)["purchase"]


def test_update_transaction(session, purchase):
    tag = Tag(name="Local Label")
    session.add(tag)
    session.flush()
    row = update_transaction(
        session,
        purchase.id,
        {
            "date": date(2025, 1, 3),
            "amount": Decimal(80),
            "lines": [{"category_id": None, "amount": Decimal("-80"), "is_transfer": True}],
            "tags": [tag.id, tag.id],
        },
    )
    assert (row.date, row.amount, row.source) == (date(2025, 1, 3), Decimal(80), "quicken")
    assert row.edited_fields == ("amount", "date", "lines", "tags")
    assert row.tags == ("Local Label",)
    (line,) = row.lines
    assert (line.sequence, line.category_id, line.amount, line.is_transfer) == (
        0,
        None,
        Decimal("-80"),
        True,
    )
    assert [link.tag_id for link in session.scalars(select(ActivityTag))] == [tag.id]


def test_update_rejects_unknown_field_without_partial_write(session, purchase):
    before = _dump(session)
    with pytest.raises(UnknownField, match="account_id"):
        update_transaction(session, purchase.id, {"amount": Decimal(80), "account_id": 1})
    assert _dump(session) == before


@pytest.mark.parametrize(
    "changes",
    [
        {"security_id": 999},
        {"tags": [999]},
        {"lines": [{"category_id": 999, "amount": Decimal(10), "is_transfer": False}]},
    ],
)
def test_update_rejects_missing_references(session, purchase, changes):
    before = _dump(session)
    with pytest.raises(InvalidReference):
        update_transaction(session, purchase.id, {"payee": "Local Market", **changes})
    assert _dump(session) == before


def test_revert_restores_source_values(session, purchase):
    original = update_transaction(session, purchase.id, {})
    tag = Tag(name="Local Label")
    session.add(tag)
    session.flush()
    update_transaction(
        session,
        purchase.id,
        {
            "payee": "Local Market",
            "memo": "Local note",
            "amount": Decimal(42),
            "lines": [],
            "tags": [tag.id],
        },
    )
    assert revert_transaction(session, purchase.id) == original
    assert set(
        session.scalars(select(Tag.name).join(ActivityTag, ActivityTag.tag_id == Tag.id))
    ) == {
        "Vacation",
        "Reimbursable",
    }


def _manual(session, purchase):
    row = Activity(
        account_id=purchase.account_id, date=purchase.date, activity_type="deposit", source="manual"
    )
    session.add(row)
    session.flush()
    return row


def test_revert_without_source_record(session, purchase):
    with pytest.raises(NoSourceRecord):
        revert_transaction(session, _manual(session, purchase).id)


def test_delete_clears_dependents_and_transfer_partner(session, purchase):
    partner = _manual(session, purchase)
    partner.transfer_pair_id = purchase.id
    purchase.transfer_pair_id = partner.id
    session.add_all(
        [
            LotAssignment(activity_id=purchase.id, lot_activity_id=partner.id, quantity=Decimal(1)),
            LotAssignment(activity_id=partner.id, lot_activity_id=purchase.id, quantity=Decimal(1)),
        ]
    )
    session.flush()
    assert delete_transaction(session, purchase.id) is None
    assert partner.transfer_pair_id is None
    assert session.get(Activity, purchase.id) is None
    for model in (ActivityLine, ActivityTag):
        assert session.scalar(select(model).filter_by(activity_id=purchase.id)) is None
    assert (
        session.scalar(
            select(LotAssignment).where(
                or_(
                    LotAssignment.activity_id == purchase.id,
                    LotAssignment.lot_activity_id == purchase.id,
                )
            )
        )
        is None
    )


def test_delete_hand_entered_activity(session, purchase):
    row = _manual(session, purchase)
    delete_transaction(session, row.id)
    assert session.get(Activity, row.id) is None


def test_missing_transaction(session):
    for edit in (
        lambda: update_transaction(session, 999, {}),
        lambda: revert_transaction(session, 999),
        lambda: delete_transaction(session, 999),
    ):
        with pytest.raises(TransactionNotFound):
            edit()


@pytest.mark.parametrize("field", ["amount", "fee", "quantity", "unit_price"])
@pytest.mark.parametrize("value", ["100000000000000000001", "-100000000000000000001"])
def test_update_refuses_out_of_range_amount(session, purchase, field, value):
    before = _dump(session)
    with pytest.raises(Exception, match=rf"^{field}$") as failure:
        update_transaction(session, purchase.id, {"payee": "Not saved", field: Decimal(value)})

    from duckets.services.transactions import InvalidValue

    assert isinstance(failure.value, InvalidValue)
    assert failure.value.field == field
    assert not isinstance(failure.value, ValueError)
    assert _dump(session) == before


def test_update_accepts_range_boundary_and_does_not_check_lines(session, purchase):
    amount = Decimal("-100000000000000000000")
    line_amount = Decimal("100000000000000000001")
    row = update_transaction(
        session,
        purchase.id,
        {
            "amount": amount,
            "lines": [{"category_id": None, "amount": line_amount, "is_transfer": False}],
        },
    )
    assert row.amount == amount
    assert row.lines[0].amount == line_amount


@pytest.mark.parametrize("field", ["amount", "fee", "quantity", "unit_price"])
@pytest.mark.parametrize("value", [10**21, -(10**21)])
def test_update_refuses_out_of_range_integer(session, purchase, field, value):
    from duckets.services.transactions import InvalidValue

    before = _dump(session)
    with pytest.raises(InvalidValue) as failure:
        update_transaction(session, purchase.id, {"payee": "Not saved", field: value})
    assert failure.value.field == field
    assert _dump(session) == before


@pytest.mark.parametrize(
    "value",
    [True, 1.5, "12", Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity")],
    ids=["bool", "float", "str", "nan", "signaling-nan", "infinity"],
)
def test_update_refuses_bool_float_and_nan(session, purchase, value):
    from duckets.services.transactions import InvalidValue

    before = _dump(session)
    with pytest.raises(InvalidValue) as failure:
        update_transaction(session, purchase.id, {"payee": "Not saved", "amount": value})
    assert failure.value.field == "amount"
    assert _dump(session) == before


def test_update_stores_int_as_decimal(session, purchase):
    row = update_transaction(session, purchase.id, {"amount": 10**20})
    assert isinstance(row.amount, Decimal) and row.amount == Decimal("100000000000000000000")
    assert isinstance(purchase.amount, Decimal) and purchase.amount == row.amount
    session.refresh(purchase)
    assert isinstance(purchase.amount, Decimal) and purchase.amount == row.amount
