"""Compare a pure read with an independent import of the same synthetic bundle."""

from collections import Counter
from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import select

from duckets.importers.quicken.reader import QuickenData
from duckets.importers.quicken.statement import quicken_statement
from duckets.importers.statement import (
    Coverage,
    Problem,
    Statement,
    StatementCategory,
    StatementLine,
    StatementLot,
    StatementPosition,
    StatementPositionMethod,
    StatementPrice,
    StatementSecurity,
    StatementTransaction,
)
from duckets.models.household import Account, AccountSource, Institution
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    ActivityTag,
    HoldingSnapshot,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
    SourceCategory,
    Tag,
)
from tests.quicken.synth import split_purchase
from tests.quicken.test_importer import _BUNDLE, _READ_AT, _by_ref, _import, _read, _summary

_EDGE = replace(
    _BUNDLE,
    accounts=(replace(_BUNDLE.accounts[0], currency="CAD"), _BUNDLE.accounts[1]),
    quotes=(*_BUNDLE.quotes, replace(_BUNDLE.quotes[0], close=30)),
    lots=(*_BUNDLE.lots, replace(_BUNDLE.lots[0], guid="second")),
    transactions=tuple(
        replace(t, ztype=999) if t.guid in {"div", "drip"} else t for t in _BUNDLE.transactions
    ),
)


def _refs(session, model):
    return {row.id: ref for ref, row in _by_ref(session, model).items()}


def _stored_transactions(session, accounts, securities, categories):
    activities = _refs(session, Activity)
    tags = {tag.id: tag.name for tag in session.scalars(select(Tag))}
    lines = session.scalars(select(ActivityLine).order_by(ActivityLine.sequence)).all()
    links = session.scalars(select(ActivityTag)).all()
    assignments = session.scalars(select(LotAssignment)).all()
    for ref, row in _by_ref(session, Activity).items():
        yield StatementTransaction(
            ref=ref,
            account_ref=accounts[row.account_id],
            date=row.date,
            activity_type=row.activity_type,
            subtype=row.subtype,
            amount=row.amount,
            fee=row.fee,
            payee=row.payee,
            security_ref=securities.get(row.security_id),
            quantity=row.quantity,
            unit_price=row.unit_price,
            acquired=row.acquired,
            transfer_ref=activities.get(row.transfer_pair_id),
            is_placeholder=row.is_placeholder,
            lot_assignments=tuple(
                (activities[a.lot_activity_id], a.quantity)
                for a in assignments
                if a.activity_id == row.id
            ),
            lines=tuple(
                StatementLine(
                    line.sequence, categories.get(line.category_id), line.amount, line.is_transfer
                )
                for line in lines
                if line.activity_id == row.id
            ),
            tags=tuple(
                sorted(
                    (tags[link.tag_id] for link in links if link.activity_id == row.id),
                    key=str.casefold,
                )
            ),
        )


@pytest.mark.parametrize(
    ("spec", "edit_sql"),
    [
        (_BUNDLE, ""),
        (split_purchase(), ""),
        (_EDGE, "UPDATE ZLOT SET ZLATESTCOSTBASIS = NULL WHERE ZGUID = 'fund-lot';"),
    ],
)
def test_statement_matches_what_the_importer_stores(session, tmp_path, spec, edit_sql):
    data = _read(tmp_path / "statement", spec, edit_sql=edit_sql)
    result = quicken_statement(data, as_of=_READ_AT.date())
    summary = _summary(_import(session, tmp_path / "import", spec, edit_sql=edit_sql))
    accounts = _refs(session, Account)
    securities = _refs(session, Security)
    category_links = _by_ref(session, SourceCategory)
    categories = {link.category_id: ref for ref, link in category_links.items()}
    institutions = {i.id: i.name for i in session.scalars(select(Institution))}
    sources = _by_ref(session, AccountSource)
    # The importer does not persist these source-only account fields.
    assert Counter(
        (a.ref, a.currency, a.balance, a.balance_date) for a in result.accounts
    ) == Counter((a.guid, a.currency, None, None) for a in data.accounts)
    assert Counter(
        (
            a.ref,
            a.name,
            a.account_type,
            a.closed,
            a.tracking_mode,
            a.cost_basis_method,
            a.is_included,
            a.bucket_key,
            a.source_kind,
            a.institution,
        )
        for a in result.accounts
    ) == Counter(
        (
            ref,
            a.imported_name,
            a.account_type,
            a.is_closed,
            a.tracking_mode,
            a.cost_basis_method,
            a.is_included,
            sources[ref].bucket.key,
            sources[ref].kind,
            institutions.get(a.institution_id),
        )
        for ref, a in _by_ref(session, Account).items()
    )
    assert Counter(result.securities) == Counter(
        StatementSecurity(
            ref, s.symbol, s.quote_symbol, s.cusip, s.imported_name, s.security_type, s.currency
        )
        for ref, s in _by_ref(session, Security).items()
    )
    assert Counter(result.prices) == Counter(
        StatementPrice(securities[p.security_id], p.date, p.close)
        for p in session.scalars(select(Price).filter_by(provider="quicken"))
    )
    assert Counter(result.transactions) == Counter(
        _stored_transactions(session, accounts, securities, categories)
    )
    assert Counter(result.categories) == Counter(
        StatementCategory(ref, link.name, link.parent_ref) for ref, link in category_links.items()
    )
    assert Counter(result.lots) == Counter(
        StatementLot(
            ref,
            accounts[lot.account_id],
            securities[lot.security_id],
            lot.acquired,
            lot.quantity,
            lot.open_quantity,
            lot.cost_basis,
        )
        for ref, lot in _by_ref(session, Lot).items()
    )
    assert Counter(result.position_methods) == Counter(
        StatementPositionMethod(accounts[m.account_id], securities[m.security_id], m.method)
        for m in session.scalars(select(PositionMethod))
    )
    assert Counter(result.positions) == Counter(
        StatementPosition(
            accounts[p.account_id], securities.get(p.security_id), p.date, p.quantity, p.cost_basis
        )
        for p in session.scalars(select(HoldingSnapshot).filter_by(origin="quicken"))
    )
    warnings = list(summary["warnings"])
    if skipped := summary["lots"]["skipped"]:
        warnings.append(f"lots missing a date, units or cost ({skipped})")
    assert Counter(f"{p.code} ({p.count})" for p in result.problems) == Counter(warnings)


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("12-3456", "3456"),
        ("1234", "1234"),
        ("12-34", "1234"),
        ("ab-12", None),
        ("123", None),
        ("", None),
        (None, None),
    ],
)
def test_quicken_last_four(tmp_path, number, expected):
    data = _read(tmp_path, _BUNDLE)
    account = replace(data.accounts[0], account_number=number)
    result = quicken_statement(
        replace(data, accounts=(account, *data.accounts[1:])), _READ_AT.date()
    )
    assert result.accounts[0].last_four == expected


def test_account_number_kept_for_denylist(tmp_path):
    spec = replace(
        _BUNDLE,
        accounts=(replace(_BUNDLE.accounts[0], account_number="12-3456"), _BUNDLE.accounts[1]),
    )
    data = _read(tmp_path, spec)
    result = quicken_statement(data, _READ_AT.date())
    assert result.accounts[0].account_number == data.accounts[0].account_number == "12-3456"
    assert "12-3456" not in repr(result)


def test_quicken_statement_is_full_coverage(tmp_path):
    result = quicken_statement(_read(tmp_path, _BUNDLE), _READ_AT.date())
    assert result.source == "quicken"
    assert result.coverage == Coverage("full")


def test_reader_needs_no_database():
    data = QuickenData((), (), (), (), (), (), (), (), metadata_warnings=(("missing tags", 1),))
    assert quicken_statement(data, date(2025, 3, 1)) == Statement(
        "quicken", Coverage("full"), problems=(Problem("missing tags", 1),)
    )


def test_quicken_empty_institution_is_none(tmp_path):
    data = _read(tmp_path, _BUNDLE)
    empty = replace(data.accounts[0], institution="")
    statement = quicken_statement(
        replace(data, accounts=(empty, *data.accounts[1:])), _READ_AT.date()
    )
    assert statement.accounts[0].institution is None


def test_quicken_last_four_ignores_non_ascii_digits(tmp_path):
    data = _read(tmp_path, _BUNDLE)
    mixed = replace(data.accounts[0], account_number="12-34\u0665")
    statement = quicken_statement(
        replace(data, accounts=(mixed, *data.accounts[1:])), _READ_AT.date()
    )
    assert statement.accounts[0].last_four == "1234"
