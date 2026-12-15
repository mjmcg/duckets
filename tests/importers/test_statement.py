from datetime import date
from decimal import Decimal

from duckets.importers.statement import (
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


def test_reprs_hide_private_values():
    name = "Corner Market 123456789"
    ref = "guid-secret"
    amount = Decimal("1234.56")
    day = date(2025, 1, 2)
    line = StatementLine(1, ref, amount, False)
    statement = Statement(
        "quicken",
        Coverage("full"),
        accounts=(
            StatementAccount(
                ref, name, "CHECKING", "USD", False, name, name, "6789", balance=amount
            ),
        ),
        securities=(StatementSecurity(ref, name, name, name, name, "stock", "USD"),),
        prices=(StatementPrice(ref, day, amount),),
        transactions=(
            StatementTransaction(
                ref,
                ref,
                day,
                "BUY",
                None,
                amount,
                amount,
                name,
                ref,
                amount,
                amount,
                day,
                ref,
                False,
                ((ref, amount),),
                (line,),
                (name,),
            ),
        ),
        categories=(StatementCategory(ref, name, ref),),
        lots=(StatementLot(ref, ref, ref, day, amount, amount, amount),),
        positions=(StatementPosition(ref, ref, day, amount, amount),),
        position_methods=(StatementPositionMethod(ref, ref, "fifo"),),
        problems=(Problem("missing date", 1),),
    )
    for value in (
        statement,
        statement.coverage,
        line,
        *statement.accounts,
        *statement.securities,
        *statement.prices,
        *statement.transactions,
        *statement.categories,
        *statement.lots,
        *statement.positions,
        *statement.position_methods,
        *statement.problems,
    ):
        for private in (name, ref, str(amount), "6789"):
            assert private not in repr(value)
