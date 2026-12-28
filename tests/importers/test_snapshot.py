from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event, select

from duckets.models.household import Account, AccountSource, Bucket
from duckets.models.portfolio import HoldingSnapshot, ImportRun, Lot, Price, Security

FIXTURES = Path(__file__).parents[1] / "fixtures" / "synthetic"
AS_OF = date(2026, 6, 30)


@pytest.fixture
def basic_text():
    return (FIXTURES / "snapshot-basic.csv").read_text(encoding="utf-8")


def test_template_parses_clean():
    from duckets.importers.snapshot import parse_snapshot, template_csv

    text = template_csv()
    file, errors = parse_snapshot(text)
    assert not errors
    assert file.rows == ()
    assert len(text.splitlines()) == 3
    assert all(line.startswith("#") for line in text.splitlines()[1:])
    assert text.endswith("\n")


def test_parse_basic_fixture(basic_text):
    from duckets.importers.snapshot import SnapshotLot, SnapshotRow, parse_snapshot

    file, errors = parse_snapshot(basic_text)
    assert not errors
    assert file.rows == (
        SnapshotRow(
            3,
            "Example Workplace Plan",
            "abc",
            Decimal("10"),
            Decimal("100"),
            Decimal("12.5"),
            AS_OF,
            (
                SnapshotLot(date(2025, 1, 2), Decimal("4"), Decimal("40")),
                SnapshotLot(date(2025, 4, 3), Decimal("6"), Decimal("60")),
            ),
        ),
        SnapshotRow(8, "Example Workplace Plan", "CASH", Decimal("25"), None, None, AS_OF, ()),
        SnapshotRow(
            9, "Example Annuity", "Example Target 2045 Fund", Decimal("20"), None, None, AS_OF, ()
        ),
    )


def test_each_error_reported_with_line():
    from duckets.importers.snapshot import SnapshotError, SnapshotLot, SnapshotRow, parse_snapshot

    text = (FIXTURES / "snapshot-errors.csv").read_text(encoding="utf-8")
    file, errors = parse_snapshot(text)
    assert errors == [
        SnapshotError(3, "Units is missing."),
        SnapshotError(4, "Cost basis isn't a plain number."),
        SnapshotError(5, "The date isn't one Duckets can read. Write it as YYYY-MM-DD."),
        SnapshotError(6, "This tax lot has no holding above it."),
        SnapshotError(7, "The tax lots don't add up to this line's units."),
        SnapshotError(10, "This holding is already in the file."),
        SnapshotError(13, "Lot cost basis isn't a plain number."),
    ]
    assert file.rows == (
        SnapshotRow(9, "Example Plan", "CASH", Decimal("25"), None, None, AS_OF, ()),
        SnapshotRow(
            11,
            "Example Plan",
            "def",
            Decimal("10"),
            None,
            None,
            AS_OF,
            (SnapshotLot(date(2025, 1, 2), Decimal("4"), Decimal("40")),),
        ),
    )


def test_header_mismatch_stops_parsing(basic_text):
    from duckets.importers.snapshot import SnapshotError, parse_snapshot

    file, errors = parse_snapshot(basic_text.replace("account,security,", "name,security,", 1))
    message = "The first line isn't the template's. Start from Duckets' template."
    assert errors == [SnapshotError(2, message)]
    assert file.rows == ()


_LOT = "Example Plan,abc,,,,2026-06-30,2025-01-02,1,10"


@pytest.mark.parametrize(
    ("line", "messages"),
    [
        ("Example Plan,def,,,,2026-06-30,,,", ["Units is missing."]),
        ("Example Plan,def,ten,,,2026-06-30,,,", ["Units isn't a plain number."]),
        ("Example Plan,def,1,ten,,2026-06-30,,,", ["Cost basis isn't a plain number."]),
        ("Example Plan,def,1,,ten,2026-06-30,,,", ["Price isn't a plain number."]),
        ("Example Plan,def,1,,,,,,", ["The date is missing. Write it as YYYY-MM-DD."]),
        (
            "Example Plan,def,1,,,2026-02-30,,,",
            ["The date isn't one Duckets can read. Write it as YYYY-MM-DD."],
        ),
        (",abc,1,,,2026-06-30,,,", ["The account is missing."]),
        ("Example Plan,,1,,,2026-06-30,,,", ["The security is missing."]),
        (
            "Example Plan,abc,1,2,3,2026-06-30,2025-01-02,1,10",
            [
                "Units must be empty on a tax lot's line.",
                "Cost basis must be empty on a tax lot's line.",
                "Price must be empty on a tax lot's line.",
            ],
        ),
        (
            "Example Plan,abc,,,,2026-06-30,,1,10",
            ["The lot date is missing. Write it as YYYY-MM-DD."],
        ),
        (
            "Example Plan,abc,,,,2026-06-30,1/2/2025,1,10",
            ["The lot date isn't one Duckets can read. Write it as YYYY-MM-DD."],
        ),
        (
            "Example Plan,abc,,,,2026-06-30,2025-01-02,,",
            ["Lot units is missing.", "Lot cost basis is missing."],
        ),
        (
            "Example Plan,abc,,,,2026-06-30,2025-01-02,ten,ten",
            ["Lot units isn't a plain number.", "Lot cost basis isn't a plain number."],
        ),
        (
            'Example Plan,"abc,1,,,2026-06-30,,,',
            ["Duckets can't read this line. Check its quotation marks."],
        ),
        ("Example Plan,abc,1", ["This line doesn't have 9 columns."]),
        ("Other Plan,cash,1,,2,2026-06-30,,,", ["Cash can't have a price."]),
        ("Example Plan,cash,,,,2026-06-30,2025-01-02,1,10", ["Cash can't have tax lots."]),
        (_LOT.replace("abc", "def"), ["This tax lot has no holding above it."]),
        ("Example Plan,ABC,1,,,2026-06-30,,,", ["This holding is already in the file."]),
        (_LOT, ["The tax lots don't add up to this line's units."]),
    ],
)
def test_file_mistakes_in_plain_words(line, messages):
    from duckets.importers.snapshot import TEMPLATE_HEADER, SnapshotError, parse_snapshot

    above = "Example Plan,abc,5,,,2026-06-30,,,\nExample Plan,CASH,1,,,2026-06-30,,,\n"
    _file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\n{above}{line}\n")
    # Lots that don't add up are said on their holding's line.
    where = 2 if line == _LOT else 4
    assert errors == [SnapshotError(where, message) for message in messages]


def test_parse_reports_each_invalid_field_and_rejects_non_plain_numbers():
    from duckets.importers.snapshot import TEMPLATE_HEADER, SnapshotError, parse_snapshot

    text = (
        f"  {TEMPLATE_HEADER}  \n"
        ",,1e2,NaN,Infinity,20260630,,,\n"
        'Example Plan,"Example, Fund",.5,,0,2026-06-30,,,\n'
    )
    file, errors = parse_snapshot(text)
    assert Counter(errors) == Counter(
        [
            SnapshotError(2, "The account is missing."),
            SnapshotError(2, "The security is missing."),
            SnapshotError(2, "Units isn't a plain number."),
            SnapshotError(2, "Cost basis isn't a plain number."),
            SnapshotError(2, "Price isn't a plain number."),
            SnapshotError(2, "The date isn't one Duckets can read. Write it as YYYY-MM-DD."),
        ]
    )
    assert [(row.security, row.units, row.price) for row in file.rows] == [
        ("Example, Fund", Decimal("0.5"), Decimal("0")),
    ]


def test_parse_lot_units_tolerance_is_inclusive():
    from duckets.importers.snapshot import TEMPLATE_HEADER, SnapshotError, parse_snapshot

    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        "Example Plan,abc,1,,,2026-06-30,,,\n"
        "Example Plan,abc,,,,2026-06-30,2025-01-02,0.99999999,10\n"
        "Example Plan,def,1,,,2026-06-30,,,\n"
        "Example Plan,def,,,,2026-06-30,2025-01-02,0.99999998,10\n"
    )
    assert errors == [SnapshotError(4, "The tax lots don't add up to this line's units.")]
    assert [row.security for row in file.rows] == ["abc"]


def test_parse_snapshot_capped_keeps_lowest_lines_and_exact_total():
    from duckets.importers import snapshot

    assert hasattr(snapshot, "parse_snapshot_capped")
    text = f"{snapshot.TEMPLATE_HEADER}\n" + "\n".join(
        "Example Plan,abc,invalid,,,2026-06-30,,," for _ in range(10_000)
    )

    file, errors, total = snapshot.parse_snapshot_capped(text, 100)

    assert file.rows == ()
    assert [error.line for error in errors] == list(range(2, 102))
    assert total == 10_000


def test_parse_snapshot_capped_keeps_late_low_line_errors():
    from duckets.importers import snapshot

    assert hasattr(snapshot, "parse_snapshot_capped")
    text = (
        f"{snapshot.TEMPLATE_HEADER}\n"
        "Example Plan,abc,2,,,2026-06-30,,,\n"
        "Example Plan,abc,,,,2026-06-30,2025-01-02,1,10\n"
        + "\n".join(f"Other Plan,fund{index},invalid,,,2026-06-30,,," for index in range(150))
    )
    _uncapped_file, uncapped_errors = snapshot.parse_snapshot(text)

    file, errors, total = snapshot.parse_snapshot_capped(text, 100)

    assert file.rows == ()
    assert errors == uncapped_errors[:100]
    assert total == len(uncapped_errors)


def test_ticker_case_folds_duplicate_holdings_and_attaches_lots():
    from duckets.importers.snapshot import (
        TEMPLATE_HEADER,
        SnapshotError,
        SnapshotLot,
        parse_snapshot,
    )

    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        "Example Plan,abc,1,,,2026-06-30,,,\n"
        "Example Plan,ABC,2,,,2026-06-30,,,\n"
        "Example Plan,ABC,,,,2026-06-30,2025-01-02,1,10\n"
    )
    assert errors == [SnapshotError(3, "This holding is already in the file.")]
    (row,) = file.rows
    assert (row.line, row.security, row.units) == (2, "abc", Decimal("1"))
    assert row.lots == (SnapshotLot(date(2025, 1, 2), Decimal("1"), Decimal("10")),)


def test_parse_rejects_price_and_lots_for_cash():
    from duckets.importers.snapshot import TEMPLATE_HEADER, SnapshotError, parse_snapshot

    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        "Example Plan,CASH,1,,1,2026-06-30,,,\n"
        "Example Plan,CASH,1,,,2026-06-30,,,\n"
        "Example Plan,CASH,,,,2026-06-30,2025-01-02,1,1\n"
    )
    assert errors == [
        SnapshotError(2, "Cash can't have a price."),
        SnapshotError(4, "Cash can't have tax lots."),
    ]
    assert [(row.line, row.security, row.lots) for row in file.rows] == [(3, "CASH", ())]


@pytest.mark.parametrize("operation", ["preview", "commit"])
def test_a_future_dated_snapshot_row_is_refused(session, operation):
    from duckets.households.settings import household_today
    from duckets.importers.snapshot import (
        TEMPLATE_HEADER,
        SnapshotRefused,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    future = household_today(session) + timedelta(days=1)
    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\nExample Plan,VTI,1,10,,{future.isoformat()},,,\n"
    )
    assert not errors

    with pytest.raises(SnapshotRefused, match=r"^Line 2: The date is after today\.$"):
        if operation == "preview":
            preview_snapshot(session, file)
        else:
            commit_snapshot(session, file, file_label="future.csv")


@pytest.mark.parametrize("operation", ["preview", "commit"])
@pytest.mark.parametrize("problem", ["price", "lots", "same-holding"])
def test_refused_files_say_why_in_plain_words(session, problem, operation):
    from duckets.importers.snapshot import (
        SnapshotFile,
        SnapshotLot,
        SnapshotRefused,
        SnapshotRow,
        commit_snapshot,
        preview_snapshot,
    )

    session.add(Security(symbol="VTI", name="Example Fund", security_type="etf", source="manual"))
    session.flush()
    one = Decimal("1")
    row = SnapshotRow(2, "Example Plan", "CASH", one, None, None, AS_OF, ())
    # The parser refuses cash like this first; this is the check behind it.
    rows, message = {
        "price": ((replace(row, price=one),), "Line 2: Cash can't have a price or tax lots."),
        "lots": (
            (replace(row, lots=(SnapshotLot(AS_OF, one, one),)),),
            "Line 2: Cash can't have a price or tax lots.",
        ),
        "same-holding": (
            (replace(row, security="VTI"), replace(row, line=3, security="Example Fund")),
            "Line 3: This holding is already in the file under another name.",
        ),
    }[problem]

    with pytest.raises(SnapshotRefused) as refused:
        if operation == "preview":
            preview_snapshot(session, SnapshotFile(rows))
        else:
            commit_snapshot(session, SnapshotFile(rows), file_label="refused.csv")
    assert str(refused.value) == message
    assert session.scalars(select(Account)).first() is None


def test_preview_writes_nothing(session, basic_text):
    from duckets.importers.snapshot import SnapshotPreview, parse_snapshot, preview_snapshot

    file, _ = parse_snapshot(basic_text)
    expected = SnapshotPreview(
        [("Example Workplace Plan", "new"), ("Example Annuity", "new")], 3, 0, 0
    )
    assert preview_snapshot(session, file) == expected
    assert not session.new
    assert not session.dirty
    for model in (Account, AccountSource, Security, HoldingSnapshot, Lot, Price, ImportRun):
        assert session.scalars(select(model)).first() is None

    pending = Account(
        name="Pending Plan", source="manual", tracking_mode="holdings", account_type="BROKERAGE"
    )
    session.add(pending)
    assert preview_snapshot(session, file) == expected
    assert list(session.new) == [pending]
    assert pending.id is None


def test_commit_creates_holdings_account_and_security(session, basic_text):
    from duckets.importers.snapshot import commit_snapshot, parse_snapshot

    file, _ = parse_snapshot(basic_text)
    run = commit_snapshot(session, file, file_label="snapshot-basic.csv")
    assert run.id is not None
    assert (run.source, run.file_label, run.status) == ("snapshot", "snapshot-basic.csv", "ok")
    assert (run.added, run.changed, run.removed) == (3, 0, 0)
    assert run.started_at <= run.finished_at

    account = session.scalars(select(Account).where(Account.name == "Example Workplace Plan")).one()
    assert account.account_type == "BROKERAGE"
    assert account.tracking_mode == "holdings"
    assert not account.mapping_confirmed
    assert (account.source, account.source_ref) == ("snapshot", "name:Example Workplace Plan")
    (source,) = account.sources
    assert isinstance(source.bucket, Bucket)
    assert source.bucket.key == "taxable"
    assert (source.kind, source.source, source.source_ref) == (
        "whole",
        "snapshot",
        "name:Example Workplace Plan",
    )
    security = session.scalars(select(Security).where(Security.symbol == "ABC")).one()
    assert (security.source, security.source_ref, security.security_type, security.currency) == (
        "snapshot",
        "ticker:ABC",
        "other",
        "USD",
    )

    holdings = session.scalars(
        select(HoldingSnapshot).where(HoldingSnapshot.account_id == account.id)
    ).all()
    assert {
        row.security_id: (row.quantity, row.cost_basis, row.market_value, row.date, row.origin)
        for row in holdings
    } == {
        security.id: (Decimal("10"), Decimal("100"), None, AS_OF, "snapshot"),
        None: (Decimal("25"), None, None, AS_OF, "snapshot"),
    }

    lots = session.scalars(select(Lot).order_by(Lot.source_ref)).all()
    assert [
        (lot.source_ref, lot.acquired, lot.quantity, lot.open_quantity, lot.cost_basis)
        for lot in lots
    ] == [
        (
            "Example Workplace Plan|abc|2026-06-30|1",
            date(2025, 1, 2),
            Decimal("4"),
            Decimal("4"),
            Decimal("40"),
        ),
        (
            "Example Workplace Plan|abc|2026-06-30|2",
            date(2025, 4, 3),
            Decimal("6"),
            Decimal("6"),
            Decimal("60"),
        ),
    ]
    assert {(lot.account_id, lot.security_id, lot.origin, lot.source) for lot in lots} == {
        (account.id, security.id, "snapshot", "snapshot")
    }
    price = session.scalars(select(Price)).one()
    assert (price.security_id, price.date, price.provider, price.close) == (
        security.id,
        AS_OF,
        "snapshot",
        Decimal("12.5"),
    )
    session.rollback()
    assert session.scalars(select(ImportRun)).first() is None
    assert session.scalars(select(HoldingSnapshot)).first() is None


def test_commit_is_idempotent(session, basic_text):
    from duckets.importers.snapshot import (
        SnapshotPreview,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    file, _ = parse_snapshot(basic_text)
    commit_snapshot(session, file, file_label="first.csv")
    models = (Account, AccountSource, Security, HoldingSnapshot, Lot, Price)
    before = {model: set(session.scalars(select(model.id))) for model in models}
    assert preview_snapshot(session, file) == SnapshotPreview(
        [("Example Workplace Plan", "existing"), ("Example Annuity", "existing")], 0, 0, 0
    )
    run = commit_snapshot(session, file, file_label="second.csv")
    assert (run.added, run.changed) == (0, 0)
    assert {model: set(session.scalars(select(model.id))) for model in models} == before


def test_a_correction_that_only_removes_lots_previews_its_removals(session, basic_text):
    from duckets.importers.snapshot import (
        SnapshotPreview,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    first, errors = parse_snapshot(basic_text)
    assert not errors
    commit_snapshot(session, first, file_label="first.csv")
    corrected, errors = parse_snapshot(
        basic_text.replace(
            "Example Workplace Plan,abc,,,,2026-06-30,2025-01-02,4,40",
            "Example Workplace Plan,abc,,,,2026-06-30,2025-01-02,10,100",
        ).replace(
            "Example Workplace Plan,abc,,,,2026-06-30,2025-04-03,6,60\n",
            "",
        )
    )
    assert not errors

    assert preview_snapshot(session, corrected) == SnapshotPreview(
        [
            ("Example Workplace Plan", "existing"),
            ("Example Annuity", "existing"),
        ],
        0,
        1,
        1,
    )
    run = commit_snapshot(session, corrected, file_label="corrected.csv")

    lots = session.scalars(select(Lot).order_by(Lot.id)).all()
    assert run.removed == 1
    assert [(lot.source_ref, lot.quantity, lot.cost_basis) for lot in lots] == [
        (
            "Example Workplace Plan|abc|2026-06-30|1",
            Decimal("10"),
            Decimal("100"),
        )
    ]


def test_remove_snapshot_leaves_quicken_rows_and_other_days_alone(session, basic_text):
    from duckets.importers.snapshot import commit_snapshot, parse_snapshot, remove_snapshot

    file, errors = parse_snapshot(basic_text)
    assert not errors
    commit_snapshot(session, file, file_label="first.csv")
    account = session.scalars(select(Account).where(Account.name == "Example Workplace Plan")).one()
    security = session.scalars(select(Security).where(Security.symbol == "ABC")).one()
    other_day = AS_OF - timedelta(days=1)
    manual_price = Price(
        security_id=security.id,
        date=AS_OF,
        provider="manual",
        close=Decimal("13"),
    )
    session.add_all(
        (
            manual_price,
            HoldingSnapshot(
                account_id=account.id,
                security_id=security.id,
                date=AS_OF,
                quantity=Decimal("11"),
                origin="quicken",
            ),
            HoldingSnapshot(
                account_id=account.id,
                security_id=security.id,
                date=other_day,
                quantity=Decimal("9"),
                origin="snapshot",
            ),
            Lot(
                account_id=account.id,
                security_id=security.id,
                acquired=date(2025, 1, 2),
                quantity=Decimal("9"),
                open_quantity=Decimal("9"),
                cost_basis=Decimal("90"),
                origin="snapshot",
                source="snapshot",
                source_ref=(f"Example Workplace Plan|abc|{other_day.isoformat()}|1"),
            ),
            Lot(
                account_id=account.id,
                security_id=security.id,
                acquired=date(2025, 1, 2),
                quantity=Decimal("11"),
                open_quantity=Decimal("11"),
                cost_basis=Decimal("110"),
                origin="quicken",
                source="quicken",
                source_ref=f"Example Workplace Plan|abc|{AS_OF.isoformat()}|99",
            ),
        )
    )
    session.flush()

    assert remove_snapshot(session, account.id, AS_OF) == 2

    assert set(
        session.execute(
            select(HoldingSnapshot.origin, HoldingSnapshot.date).where(
                HoldingSnapshot.account_id == account.id,
                HoldingSnapshot.security_id == security.id,
            )
        )
    ) == {("quicken", AS_OF), ("snapshot", other_day)}
    assert set(session.scalars(select(Lot.source))) == {"snapshot", "quicken"}
    assert (
        session.scalars(select(Lot.source_ref).where(Lot.source == "snapshot")).one()
        == f"Example Workplace Plan|abc|{other_day.isoformat()}|1"
    )
    assert session.scalars(
        select(Price.provider).where(Price.security_id == security.id, Price.date == AS_OF)
    ).all() == ["manual"]


def test_remove_snapshot_keeps_a_price_used_by_another_snapshot(session, basic_text):
    from duckets.importers.snapshot import commit_snapshot, parse_snapshot, remove_snapshot

    file, errors = parse_snapshot(basic_text + "Other Snapshot,abc,5,50,12.5,2026-06-30,,,\n")
    assert not errors
    commit_snapshot(session, file, file_label="first.csv")
    account = session.scalars(select(Account).where(Account.name == "Example Workplace Plan")).one()
    security = session.scalars(select(Security).where(Security.symbol == "ABC")).one()

    remove_snapshot(session, account.id, AS_OF)

    assert session.scalars(
        select(Price).where(
            Price.security_id == security.id,
            Price.date == AS_OF,
            Price.provider == "snapshot",
        )
    ).one().close == Decimal("12.5")


def test_a_row_now_without_lots_removes_its_lots(session, basic_text):
    from duckets.importers.snapshot import commit_snapshot, parse_snapshot

    first, errors = parse_snapshot(basic_text)
    assert not errors
    commit_snapshot(session, first, file_label="first.csv")
    corrected, errors = parse_snapshot(
        "\n".join(
            line
            for line in basic_text.splitlines()
            if not line.startswith("Example Workplace Plan,abc,,,,")
        )
    )
    assert not errors

    run = commit_snapshot(session, corrected, file_label="corrected.csv")

    assert run.removed == 2
    assert session.scalars(select(Lot).where(Lot.source == "snapshot")).first() is None


def test_a_holding_not_in_the_file_keeps_its_lots(session, basic_text):
    from duckets.importers.snapshot import commit_snapshot, parse_snapshot

    initial, errors = parse_snapshot(
        basic_text
        + "Example Workplace Plan,def,5,50,,2026-06-30,,,\n"
        + "Example Workplace Plan,def,,,,2026-06-30,2025-05-04,5,50\n"
    )
    assert not errors
    commit_snapshot(session, initial, file_label="first.csv")
    corrected, errors = parse_snapshot(
        "\n".join(
            line
            for line in basic_text.splitlines()
            if not line.startswith("Example Workplace Plan,abc,,,,")
        )
    )
    assert not errors

    run = commit_snapshot(session, corrected, file_label="corrected.csv")

    assert run.removed == 2
    lots = session.scalars(select(Lot).where(Lot.source == "snapshot")).all()
    assert [(lot.source_ref, lot.quantity) for lot in lots] == [
        ("Example Workplace Plan|def|2026-06-30|1", Decimal("5"))
    ]


def test_a_security_name_with_percent_or_underscore_removes_only_its_own_lots(session):
    from duckets.importers.snapshot import (
        TEMPLATE_HEADER,
        commit_snapshot,
        parse_snapshot,
    )

    first, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        "Example Plan,Fund%_A,10,100,,2026-06-30,,,\n"
        "Example Plan,Fund%_A,,,,2026-06-30,2025-01-02,4,40\n"
        "Example Plan,Fund%_A,,,,2026-06-30,2025-04-03,6,60\n"
    )
    assert not errors
    commit_snapshot(session, first, file_label="first.csv")
    account = session.scalars(select(Account).where(Account.name == "Example Plan")).one()
    unrelated_account = Account(
        name="Other Plan",
        account_type="BROKERAGE",
        tracking_mode="holdings",
        source="manual",
    )
    unrelated_security = Security(
        name="Fund%_A",
        security_type="collective_fund",
        source="manual",
    )
    session.add_all((unrelated_account, unrelated_security))
    session.flush()
    session.add_all(
        (
            Lot(
                account_id=account.id,
                security_id=unrelated_security.id,
                acquired=date(2025, 6, 1),
                quantity=Decimal("1"),
                open_quantity=Decimal("1"),
                cost_basis=Decimal("10"),
                origin="snapshot",
                source="snapshot",
                source_ref="Example Plan|Fund123A|2026-06-30|1",
            ),
            Lot(
                account_id=unrelated_account.id,
                security_id=unrelated_security.id,
                acquired=date(2025, 6, 1),
                quantity=Decimal("1"),
                open_quantity=Decimal("1"),
                cost_basis=Decimal("10"),
                origin="snapshot",
                source="snapshot",
                source_ref="Example Plan|Fund%_A|2026-06-30|99",
            ),
        )
    )
    session.flush()
    corrected, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\nExample Plan,Fund%_A,10,100,,2026-06-30,,,\n"
    )
    assert not errors

    run = commit_snapshot(session, corrected, file_label="corrected.csv")

    assert run.removed == 2
    assert sorted(session.scalars(select(Lot.source_ref).where(Lot.source == "snapshot"))) == [
        "Example Plan|Fund%_A|2026-06-30|99",
        "Example Plan|Fund123A|2026-06-30|1",
    ]


def test_retyping_a_ticker_in_a_different_case_replaces_its_lots(session):
    from duckets.importers.snapshot import TEMPLATE_HEADER, commit_snapshot, parse_snapshot

    first, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        "Example Plan,VTI,10,100,,2026-06-30,,,\n"
        "Example Plan,VTI,,,,2026-06-30,2025-01-02,10,100\n"
    )
    assert not errors
    commit_snapshot(session, first, file_label="first.csv")
    corrected, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\nExample Plan,vti,10,100,,2026-06-30,,,\n"
    )
    assert not errors

    run = commit_snapshot(session, corrected, file_label="corrected.csv")

    assert run.removed == 1
    assert session.scalars(select(Lot).where(Lot.source == "snapshot")).first() is None


def test_snapshot_lot_candidates_are_loaded_once_per_account_and_security(session):
    from duckets.importers.snapshot import TEMPLATE_HEADER, commit_snapshot, parse_snapshot

    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        "Example Plan,VTI,1,10,,2026-06-01,,,\n"
        "Example Plan,VTI,1,10,,2026-06-02,,,\n"
    )
    assert not errors
    candidate_queries = []

    def count_candidate_queries(_connection, _cursor, statement, _parameters, *_args):
        if (
            "FROM lot" in statement
            and "lot.account_id =" in statement
            and "lot.security_id =" in statement
            and "lot.source_ref =" not in statement
        ):
            candidate_queries.append(statement)

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", count_candidate_queries)
    try:
        commit_snapshot(session, file, file_label="multiple-dates.csv")
    finally:
        event.remove(bind, "before_cursor_execute", count_candidate_queries)

    assert len(candidate_queries) == 1


def test_preview_and_commit_agree_on_changed_holdings(session, basic_text):
    from duckets.importers.snapshot import (
        SnapshotPreview,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    file, _ = parse_snapshot(basic_text)
    commit_snapshot(session, file, file_label="first.csv")
    revised, errors = parse_snapshot(
        basic_text.replace("10,100,12.5", "10,110,13")
        .replace("01-02,4,40", "01-02,4,50")
        .replace("Example Annuity,Example Target 2045 Fund,20,,,2026-06-30,,,\n", "")
    )
    assert not errors
    assert preview_snapshot(session, revised) == SnapshotPreview(
        [("Example Workplace Plan", "existing")], 0, 1, 0
    )
    run = commit_snapshot(session, revised, file_label="second.csv")
    assert (run.added, run.changed, run.removed) == (0, 1, 0)
    assert len(session.scalars(select(HoldingSnapshot.id)).all()) == 3
    security = session.scalars(select(Security).where(Security.symbol == "ABC")).one()
    holding = session.scalars(
        select(HoldingSnapshot).where(HoldingSnapshot.security_id == security.id)
    ).one()
    assert holding.cost_basis == Decimal("110")
    assert session.scalars(select(Price)).one().close == Decimal("13")
    lot = session.scalars(
        select(Lot).where(Lot.source_ref == "Example Workplace Plan|abc|2026-06-30|1")
    ).one()
    assert lot.cost_basis == Decimal("50")


_HOLDING = "Example Plan,abc,10,100,12.5,2026-06-30,,,\n"
_LOTS = (
    "Example Plan,abc,,,,2026-06-30,2025-01-02,4,40\n"
    "Example Plan,abc,,,,2026-06-30,2025-04-03,6,60\n"
)


def _look_and_import(session, lines):
    """The counts the look shows for this file, once the import is seen to give the same."""
    from duckets.importers.snapshot import (
        TEMPLATE_HEADER,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\n{lines}")
    assert not errors
    look = preview_snapshot(session, file)
    run = commit_snapshot(session, file, file_label="example.csv")
    assert (run.added, run.changed, run.removed) == (look.added, look.changed, look.removed)
    return look.added, look.changed, look.removed


@pytest.mark.parametrize(
    ("first", "second", "changed"),
    [
        (_HOLDING + _LOTS, _HOLDING.replace("12.5", "13") + _LOTS, 1),
        (_HOLDING.replace("12.5", ""), _HOLDING, 1),
        (_HOLDING + _LOTS, _HOLDING + _LOTS.replace("4,40", "4,41"), 1),
        (_HOLDING + _LOTS, _HOLDING + _LOTS.replace("2025-01-02", "2025-01-03"), 1),
        (_HOLDING + _LOTS, _HOLDING + _LOTS.replace("4,40", "5,40").replace("6,60", "5,60"), 1),
        (_HOLDING, _HOLDING + _LOTS, 1),
        (_HOLDING + _LOTS, _HOLDING.replace("100,12.5", "110,13") + _LOTS.replace("40", "41"), 1),
        (_HOLDING + _LOTS, _HOLDING + _LOTS, 0),
        (_HOLDING + _LOTS, _HOLDING.replace("12.5", "") + _LOTS, 0),
        (_HOLDING + _LOTS, _HOLDING.replace("12.5", "12.50") + _LOTS, 0),
    ],
    ids=[
        *("price", "first price", "lot cost", "lot date", "lot units", "lots added"),
        *("everything", "nothing", "price left out", "price written another way"),
    ],
)
def test_a_correction_counts_as_one_changed_holding(session, first, second, changed):
    assert _look_and_import(session, first) == (1, 0, 0)
    assert _look_and_import(session, second) == (0, changed, 0)
    assert _look_and_import(session, second) == (0, 0, 0)


def test_two_prices_for_one_security_and_day_settle(session):
    # One price is saved for a security and day: the file's last.
    lines = (
        "Example Plan,abc,10,100,12.5,2026-06-30,,,\n"
        "Example Annuity,abc,10,100,13,2026-06-30,,,\n"
        "Example Fund Plan,abc,10,100,,2026-06-30,,,\n"
    )
    assert _look_and_import(session, lines) == (3, 0, 0)
    assert _look_and_import(session, lines) == (0, 0, 0)
    assert session.scalars(select(Price.close)).all() == [Decimal("13")]

    # The line without a price never counts because of the others'.
    assert _look_and_import(session, lines.replace(",13,", ",14,")) == (0, 2, 0)


def test_another_provider_s_price_is_not_the_file_s(session):
    assert _look_and_import(session, _HOLDING) == (1, 0, 0)
    saved = session.scalars(select(Price)).one()
    session.add(
        Price(security_id=saved.security_id, date=AS_OF, provider="manual", close=Decimal("99"))
    )
    session.flush()

    assert _look_and_import(session, _HOLDING) == (0, 0, 0)


@pytest.mark.parametrize("operation", ["preview", "commit"])
def test_quicken_account_refused(session, basic_text, operation):
    from duckets.importers.snapshot import (
        SnapshotRefused,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    account = Account(
        name="Example Annuity",
        account_type="BROKERAGE",
        tracking_mode="transactions",
        source="quicken",
    )
    session.add(account)
    session.flush()
    account.notes = "Pending edit"
    pending = Account(
        name="Pending Plan", source="manual", tracking_mode="holdings", account_type="BROKERAGE"
    )
    session.add(pending)
    file, _ = parse_snapshot(basic_text)
    with pytest.raises(SnapshotRefused) as refused:
        if operation == "preview":
            preview_snapshot(session, file)
        else:
            commit_snapshot(session, file, file_label="refused.csv")
    assert str(refused.value) == (
        "Example Annuity comes from Quicken. "
        "A file can only bring in accounts Quicken doesn't have."
    )
    assert list(session.new) == [pending]
    assert list(session.dirty) == [account]
    with session.no_autoflush:
        assert session.scalars(select(Account)).all() == [account]
        assert session.scalars(select(Account.notes)).one() is None
        for model in (AccountSource, Security, HoldingSnapshot, Lot, Price, ImportRun):
            assert session.scalars(select(model)).first() is None


def test_unlisted_fund_is_collective_fund(session, basic_text):
    from duckets.importers.snapshot import commit_snapshot, parse_snapshot

    file, _ = parse_snapshot(basic_text)
    commit_snapshot(session, file, file_label="snapshot-basic.csv")
    fund = session.scalars(
        select(Security).where(Security.name == "Example Target 2045 Fund")
    ).one()
    assert fund.symbol is None
    assert (fund.security_type, fund.currency, fund.source, fund.source_ref) == (
        "collective_fund",
        "USD",
        "snapshot",
        "name:Example Target 2045 Fund",
    )
    holding = session.scalars(
        select(HoldingSnapshot).where(HoldingSnapshot.security_id == fund.id)
    ).one()
    assert holding.quantity == Decimal("20")


def test_matches_existing_security_by_symbol_case_insensitive(session, basic_text):
    from duckets.importers.snapshot import commit_snapshot, parse_snapshot

    security = Security(symbol="AbC", name="Example Stock", security_type="stock", source="manual")
    name_match = Security(name="abc", security_type="collective_fund", source="manual")
    session.add_all([name_match, security])
    session.flush()
    file, _ = parse_snapshot(basic_text)
    commit_snapshot(session, file, file_label="snapshot-basic.csv")
    assert session.scalars(select(Security).where(Security.source_ref == "ticker:ABC")).first() is (
        None
    )
    holding = session.scalars(
        select(HoldingSnapshot).where(HoldingSnapshot.security_id == security.id)
    ).one()
    assert holding.quantity == Decimal("10")


def test_padded_account_and_security_match_existing_records(session):
    from duckets.importers.snapshot import (
        TEMPLATE_HEADER,
        SnapshotPreview,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    account = Account(
        name="Example Plan", account_type="BROKERAGE", tracking_mode="holdings", source="manual"
    )
    security = Security(symbol="VTI", name="Example Fund", security_type="etf", source="manual")
    session.add_all((account, security))
    session.flush()

    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\n Example Plan ,  VTI ,1,,,2026-06-30,,,\n")
    assert not errors
    assert preview_snapshot(session, file) == SnapshotPreview(
        [("Example Plan", "existing")], 1, 0, 0
    )
    commit_snapshot(session, file, file_label="padded.csv")
    holding = session.scalars(select(HoldingSnapshot)).one()
    assert (holding.account_id, holding.security_id) == (account.id, security.id)
    assert session.scalars(select(Account.id)).all() == [account.id]
    assert session.scalars(select(Security.id)).all() == [security.id]


def test_refuses_a_ticker_creation_that_would_shadow_a_name_match(session):
    from duckets.importers.snapshot import (
        TEMPLATE_HEADER,
        SnapshotRefused,
        commit_snapshot,
        parse_snapshot,
    )

    session.add(Security(symbol="DEF", name="abc", security_type="stock", source="manual"))
    session.flush()
    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        "Example Plan,abc,1,,,2026-06-30,,,\n"
        "Example Annuity,ABC,2,,,2026-06-30,,,\n"
    )
    assert not errors
    with pytest.raises(SnapshotRefused) as refused:
        commit_snapshot(session, file, file_label="ambiguous.csv")
    assert str(refused.value) == "Line 2: This ticker is already the name of another security."
    assert session.scalars(select(Account)).first() is None


def test_refuses_quicken_account_renamed_in_the_session(session, basic_text):
    from duckets.importers.snapshot import SnapshotRefused, commit_snapshot, parse_snapshot

    account = Account(
        name="Old Example Annuity",
        account_type="BROKERAGE",
        tracking_mode="transactions",
        source="quicken",
    )
    session.add(account)
    session.flush()
    account.imported_name = "Example Annuity"
    file, _ = parse_snapshot(basic_text)
    with pytest.raises(SnapshotRefused, match=r"^Example Annuity comes from Quicken\. "):
        commit_snapshot(session, file, file_label="refused.csv")
    assert not session.new
    assert list(session.dirty) == [account]
    with session.no_autoflush:
        assert session.scalars(select(Account.imported_name)).one() == "Old Example Annuity"


@pytest.mark.parametrize("operation", ["preview", "commit"])
@pytest.mark.parametrize("separate_imports", [False, True])
def test_refuses_colliding_lot_references(session, separate_imports, operation):
    from duckets.importers.snapshot import (
        TEMPLATE_HEADER,
        SnapshotRefused,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    first = (
        "Example Plan|Fund,Class A,1,,,2026-06-30,,,\n"
        "Example Plan|Fund,Class A,,,,2026-06-30,2025-01-02,1,10\n"
    )
    second = (
        "Example Plan,Fund|Class A,1,,,2026-06-30,,,\n"
        "Example Plan,Fund|Class A,,,,2026-06-30,2025-01-02,1,20\n"
    )
    if separate_imports:
        original, errors = parse_snapshot(f"{TEMPLATE_HEADER}\n{first}")
        assert not errors
        commit_snapshot(session, original, file_label="first.csv")
        text = second
    else:
        text = first + second

    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\n{text}")
    assert not errors
    models = (Account, AccountSource, Security, HoldingSnapshot, Lot, Price, ImportRun)
    before = {model: set(session.scalars(select(model.id))) for model in models}
    with pytest.raises(SnapshotRefused) as refused:
        if operation == "preview":
            preview_snapshot(session, file)
        else:
            commit_snapshot(session, file, file_label="collision.csv")
    line = 2 if separate_imports else 4
    assert str(refused.value) == (
        f"Line {line}: These tax lots can't be told apart from another holding's."
    )
    assert not session.new
    assert not session.dirty
    assert {model: set(session.scalars(select(model.id))) for model in models} == before
    assert session.scalars(select(Account.name)).all() == (
        ["Example Plan|Fund"] if separate_imports else []
    )
    assert [lot.cost_basis for lot in session.scalars(select(Lot))] == (
        [Decimal("10")] if separate_imports else []
    )


def _commit_named_holding(session, account, security, quantity):
    from duckets.importers.snapshot import TEMPLATE_HEADER, commit_snapshot, parse_snapshot

    text = f"{TEMPLATE_HEADER}\n{account},{security},{quantity},,,2026-06-30,,,\n"
    file, errors = parse_snapshot(text)
    assert not errors
    commit_snapshot(session, file, file_label="names.csv")


def _kind_and_parts(session):
    session.flush()
    session.expire_all()
    return {
        account.imported_name: (
            account.kind,
            account.plan_type,
            [(part.bucket.key, part.kind, part.source) for part in account.sources],
        )
        for account in session.scalars(select(Account))
    }


def test_new_account_gets_kind(session):
    expected = {
        "Example Plan": ("brokerage", None, [("taxable", "whole", "snapshot")]),
        "Example Roth 401(k)": ("retirement", "401k", [("tax_free", "roth", "snapshot")]),
        "Example HSA": ("hsa", None, [("tax_free", "whole", "snapshot")]),
        # An FSA can't hold securities.
        "Example FSA": ("brokerage", None, [("taxable", "whole", "snapshot")]),
    }
    for name in expected:
        _commit_named_holding(session, name, "abc", 1)
    assert _kind_and_parts(session) == expected


@pytest.mark.parametrize(
    ("lines", "kind"),
    [
        (["CASH,1"], "fsa"),
        # The last line of each is a second holding: another day's cash, or a security.
        (["CASH,1", "CASH,2"], "fsa"),
        (["CASH,1", "abc,2"], "brokerage"),
        (["abc,1", "CASH,2"], "brokerage"),
    ],
)
def test_cash_only_fsa_is_guessed_as_an_fsa(session, lines, kind):
    from duckets.importers.snapshot import TEMPLATE_HEADER, commit_snapshot, parse_snapshot
    from duckets.services.accounts import list_accounts

    text = "\n".join(
        f"Example FSA,{line},,,2026-06-{day},,," for day, line in enumerate(lines, start=10)
    )
    # Another account's security doesn't count against this one.
    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\nExample Plan,abc,1,,,2026-06-30,,,\n{text}")
    assert not errors
    commit_snapshot(session, file, file_label="fsa.csv")

    part = ("tax_free" if kind == "fsa" else "taxable", "whole", "snapshot")
    before = _kind_and_parts(session)
    assert before == {
        "Example Plan": ("brokerage", None, [("taxable", "whole", "snapshot")]),
        "Example FSA": (kind, None, [part]),
    }
    assert all(row.to_check for row in list_accounts(session, AS_OF))

    # It's a guess for a new account only: a later file with a security doesn't change it.
    _commit_named_holding(session, "Example FSA", "def", 1)
    assert _kind_and_parts(session) == before


def test_reread_keeps_what_the_user_set(session):
    from duckets.models import Person
    from duckets.services.accounts import update_account

    _commit_named_holding(session, "Example Plan", "abc", 1)
    account = session.scalars(select(Account)).one()
    alex = Person(household_id=1, name="Alex", birth_date=date(1970, 1, 1))
    kit = Person(household_id=1, name="Kit", birth_date=date(2015, 1, 1), is_dependent=True)
    session.add_all((alex, kit))
    session.flush()
    alex_id, kit_id = alex.id, kit.id
    for changes in (
        {"kind": "education_529", "beneficiary_id": kit_id},
        {"kind": "retirement", "plan_type": "401k", "tax_part": "roth"},
    ):
        changes |= {"owners": [(alex_id, Decimal(1))], "confirmed": True}
        update_account(session, account.id, changes, AS_OF)
        before = _kind_and_parts(session)
        assert before["Example Plan"][0] == changes["kind"]
        _commit_named_holding(session, "Example Plan", "abc", 1)
        assert _kind_and_parts(session) == before
        assert account.beneficiary_id == changes.get("beneficiary_id")
        assert [owner.person_id for owner in account.owners] == [alex_id]
        assert account.mapping_confirmed is True


def test_second_file_that_adds_a_security_to_a_bank_account(session):
    from duckets.models import Person
    from duckets.services.accounts import list_accounts, update_account

    _commit_named_holding(session, "Example Plan", "CASH", 1)
    account = session.scalars(select(Account)).one()
    alex = Person(household_id=1, name="Alex", birth_date=date(1970, 1, 1))
    session.add(alex)
    session.flush()
    changes = {"kind": "bank", "owners": [(alex.id, Decimal(1))], "confirmed": True}
    assert update_account(session, account.id, changes, AS_OF).to_check is False
    before = _kind_and_parts(session)

    # The file is read and the person's choices stay, but the account needs a look.
    _commit_named_holding(session, "Example Plan", "abc", 1)
    assert _kind_and_parts(session) == before
    (row,) = list_accounts(session, AS_OF)
    assert (row.kind, row.mapping_confirmed, row.to_check) == ("bank", True, True)
    with pytest.raises(ValueError, match=r"^This account holds investments, so"):
        update_account(session, account.id, {"confirmed": True}, AS_OF)


def test_snapshot_matches_imported_name(session):
    _commit_named_holding(session, "Old Name", "CASH", 1)
    account = session.scalars(select(Account)).one()
    account.name = "Brokerage"
    account.name_set_by_user = True
    session.flush()

    _commit_named_holding(session, "Old Name", "CASH", 2)
    holding = session.scalars(select(HoldingSnapshot)).one()
    assert session.scalars(select(Account)).all() == [account]
    assert (holding.account_id, holding.quantity) == (account.id, Decimal("2"))


def test_snapshot_ignores_chosen_name(session):
    _commit_named_holding(session, "Old Name", "CASH", 1)
    account = session.scalars(select(Account)).one()
    account.name = "Brokerage"
    account.name_set_by_user = True
    session.flush()

    _commit_named_holding(session, "Brokerage", "CASH", 2)
    other = session.scalars(select(Account).where(Account.id != account.id)).one()
    assert other.imported_name == "Brokerage"
    holdings = session.execute(select(HoldingSnapshot.account_id, HoldingSnapshot.quantity)).all()
    assert dict(holdings) == {account.id: Decimal("1"), other.id: Decimal("2")}


def test_snapshot_security_matches_imported_name(session):
    _commit_named_holding(session, "Example Plan", "Old Fund", 1)
    security = session.scalars(select(Security)).one()
    assert security.symbol is None
    security.name = "Short Fund"
    security.name_set_by_user = True
    session.flush()

    _commit_named_holding(session, "Example Plan", "Old Fund", 2)
    holding = session.scalars(select(HoldingSnapshot)).one()
    assert session.scalars(select(Security)).all() == [security]
    assert (holding.security_id, holding.quantity) == (security.id, Decimal("2"))

    _commit_named_holding(session, "Example Plan", "Short Fund", 3)
    other = session.scalars(select(Security).where(Security.id != security.id)).one()
    holdings = session.execute(select(HoldingSnapshot.security_id, HoldingSnapshot.quantity)).all()
    assert dict(holdings) == {security.id: Decimal("2"), other.id: Decimal("3")}


@pytest.mark.parametrize("with_imported_name", [False, True])
def test_snapshot_matches_pending_names_without_flushing(session, with_imported_name):
    account = Account(
        name="Example Plan", account_type="BROKERAGE", tracking_mode="holdings", source="manual"
    )
    security = Security(name="Example Fund", security_type="collective_fund", source="manual")
    if with_imported_name:
        account.imported_name, account.name = "Example Plan", "Short Plan"
        security.imported_name, security.name = "Example Fund", "Short Fund"
        account.name_set_by_user = security.name_set_by_user = True
    session.add_all((account, security))

    _commit_named_holding(session, "Example Plan", "Example Fund", 1)
    holding = session.scalars(select(HoldingSnapshot)).one()
    assert (holding.account_id, holding.security_id) == (account.id, security.id)
    assert session.scalars(select(Account)).all() == [account]
    assert session.scalars(select(Security)).all() == [security]


def test_snapshot_uses_dirty_security_imported_name(session):
    security = Security(name="Old Fund", security_type="collective_fund", source="manual")
    session.add(security)
    session.flush()
    security.imported_name = "New Fund"

    _commit_named_holding(session, "Example Plan", "New Fund", 1)
    assert session.scalars(select(HoldingSnapshot.security_id)).one() == security.id
    assert session.scalars(select(Security)).all() == [security]
