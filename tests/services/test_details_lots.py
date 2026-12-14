from datetime import date
from decimal import Decimal

from sqlalchemy import select

from duckets.dev.demo import DEMO_TODAY
from duckets.models import Lot, Security
from duckets.services.details import account_detail


def test_lots_order_within_one_origin(session, demo):
    fund_id = session.scalars(select(Security.id).where(Security.symbol == "FUND")).one()
    inserted_ids = []
    for label, acquired in (
        ("a", date(2021, 1, 4)),
        ("b", date(2020, 1, 2)),
        ("c", date(2021, 1, 4)),
    ):
        lot = Lot(
            account_id=demo.alex_401k,
            security_id=fund_id,
            origin="quicken",
            acquired=acquired,
            quantity=Decimal("10"),
            open_quantity=Decimal("10"),
            cost_basis=Decimal("400"),
            source="quicken",
            source_ref=f"demo-lot-order-{label}",
        )
        session.add(lot)
        session.flush()
        inserted_ids.append(lot.id)

    a_id, b_id, c_id = inserted_ids
    detail = account_detail(session, demo.alex_401k, DEMO_TODAY)
    assert [lot.lot_id for lot in detail.lots["quicken"]] == [b_id, a_id, c_id]
