import subprocess
import sys
from contextlib import closing
from dataclasses import fields
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select

from duckets.households.registry import HouseholdRegistry
from duckets.models import (
    Account,
    AccountSource,
    Bucket,
    DeferredCompPlan,
    Employer,
    EngineRun,
    EquityAward,
    HoldingSnapshot,
    IncomeStream,
    Person,
    Price,
    RealEstate,
    Security,
)
from tests.backups.test_update import NOT_BACKED_UP, make_older


@pytest.fixture
def demo_ids(session):
    from duckets.dev.demo import seed_demo

    return seed_demo(session)


def test_seed_demo_counts(session, demo_ids):
    for model, count in (
        (Person, 2),
        (Account, 7),
        (Security, 4),
        (EquityAward, 2),
        (DeferredCompPlan, 1),
        (IncomeStream, 2),
        (RealEstate, 1),
    ):
        assert session.scalar(select(func.count()).select_from(model)) == count
    run = session.scalars(select(EngineRun)).one()
    assert run.status == "ok", run.summary
    assert run.as_of == date(2026, 6, 15)


def test_seed_demo_refuses_when_accounts_exist(session, demo_ids):
    from duckets.dev.demo import seed_demo

    with pytest.raises(ValueError, match="^the database already holds accounts$"):
        seed_demo(session)
    assert session.scalar(select(func.count()).select_from(Person)) == 2
    assert len(session.scalars(select(EngineRun)).all()) == 1


def test_seed_demo_does_not_commit(session, demo_ids):
    session.rollback()
    assert session.get(Account, demo_ids.joint_brokerage) is None
    assert session.scalars(select(EngineRun)).first() is None


def test_seed_demo_holdings_exact(session, demo_ids):
    account = session.get(Account, demo_ids.joint_brokerage)
    assert account.name == "Joint brokerage"
    snapshots = session.execute(
        select(Security.symbol, HoldingSnapshot)
        .outerjoin(Security, Security.id == HoldingSnapshot.security_id)
        .where(
            HoldingSnapshot.account_id == account.id,
            HoldingSnapshot.origin == "snapshot",
            HoldingSnapshot.date == date(2026, 6, 15),
        )
    ).all()
    assert {(symbol, row.quantity, row.cost_basis) for symbol, row in snapshots} == {
        (None, Decimal("5000"), None),
        ("VTI", Decimal("100"), Decimal("20000")),
    }

    debt_cash = session.execute(
        select(Account.name, HoldingSnapshot)
        .join(HoldingSnapshot, HoldingSnapshot.account_id == Account.id)
        .where(
            Account.id.in_((demo_ids.credit_card, demo_ids.mortgage)),
            HoldingSnapshot.origin == "snapshot",
            HoldingSnapshot.security_id.is_(None),
        )
    ).all()
    assert {(name, row.quantity) for name, row in debt_cash} == {
        ("Credit card", Decimal("-2000")),
        ("Mortgage", Decimal("-300000")),
    }


def test_seed_demo_401k_source_balances_and_dates(session):
    from duckets.dev.demo import seed_demo

    today = date(2026, 7, 1)
    ids = seed_demo(session, today)
    rows = session.execute(
        select(Bucket.key, AccountSource)
        .join(Bucket)
        .where(AccountSource.account_id == ids.alex_401k)
    ).all()
    assert {(row.kind, key, row.balance, row.as_of) for key, row in rows} == {
        ("pre_tax", "tax_deferred", Decimal("70000"), date(2026, 6, 1)),
        ("roth", "tax_free", Decimal("30000"), date(2026, 6, 1)),
    }
    assert session.get(Account, ids.alex_401k).as_of == today
    assert set(session.scalars(select(Price.date))) == {today}
    assert session.scalars(select(EngineRun)).one().as_of == today


def test_demo_accounts_have_kinds(session, demo_ids):
    from duckets.account_kinds import KINDS
    from duckets.services.accounts import list_accounts

    rows = {row.id: row for row in list_accounts(session, date(2026, 6, 15))}
    assert {id_: (row.kind, row.plan_type) for id_, row in rows.items()} == {
        demo_ids.joint_brokerage: ("brokerage", None),
        demo_ids.checking: ("bank", None),
        demo_ids.alex_401k: ("retirement", "401k"),
        demo_ids.sam_roth: ("retirement", "roth_ira"),
        demo_ids.alex_brokerage: ("brokerage", None),
        demo_ids.credit_card: ("credit_card", None),
        demo_ids.mortgage: ("mortgage", None),
    }
    for row in rows.values():
        parts = {(source.bucket_key, source.kind) for source in row.sources}
        assert parts <= set(KINDS[row.kind].parts[row.plan_type])
    # Nobody owns the mortgage.
    assert [id_ for id_, row in rows.items() if row.to_check] == [demo_ids.mortgage]
    assert set(session.scalars(select(Person.is_dependent))) == {False}


def test_seed_demo_award_tranches(session, demo_ids):
    rsu = session.get(EquityAward, demo_ids.rsu)
    sar = session.get(EquityAward, demo_ids.sar)
    assert (rsu.award_type, rsu.units, rsu.grant_date, rsu.strike, rsu.expires) == (
        "rsu",
        Decimal("400"),
        date(2024, 3, 1),
        None,
        None,
    )
    assert (sar.award_type, sar.units, sar.grant_date, sar.strike, sar.expires) == (
        "sar",
        Decimal("1000"),
        date(2023, 1, 15),
        Decimal("50"),
        date(2033, 1, 15),
    )
    assert [(t.units, t.status, t.vest_date) for t in rsu.tranches] == [
        (Decimal("100"), "released", date(2025, 3, 1)),
        (Decimal("100"), "vested", date(2026, 3, 1)),
        (Decimal("200"), "unvested", date(2027, 3, 1)),
    ]
    assert [(t.units, t.status, t.vest_date) for t in sar.tranches] == [
        (Decimal("500"), "vested", date(2025, 1, 15)),
        (Decimal("500"), "unvested", date(2027, 1, 15)),
    ]


def test_seed_demo_ids_resolve(session, demo_ids):
    expected = {
        "alex": (Person, "Alex"),
        "sam": (Person, "Sam"),
        "acme": (Employer, "Acme Corp"),
        "joint_brokerage": (Account, "Joint brokerage"),
        "checking": (Account, "Checking"),
        "alex_401k": (Account, "Alex 401(k)"),
        "sam_roth": (Account, "Sam Roth IRA"),
        "alex_brokerage": (Account, "Alex brokerage"),
        "credit_card": (Account, "Credit card"),
        "mortgage": (Account, "Mortgage"),
        "home": (RealEstate, "Home"),
        "rsu": (EquityAward, "rsu"),
        "sar": (EquityAward, "sar"),
        "deferred_comp": (DeferredCompPlan, "Acme deferred comp"),
    }
    assert [field.name for field in fields(demo_ids)] == list(expected)
    for field, (model, name) in expected.items():
        row = session.get(model, getattr(demo_ids, field))
        assert row is not None
        assert (row.award_type if isinstance(row, EquityAward) else row.name) == name


def test_demo_marker_on_line_1():
    path = Path(__file__).resolve().parents[2] / "src/duckets/dev/demo.py"
    with path.open(encoding="utf-8") as source:
        assert source.readline().rstrip("\n") == "# DUCKETS-SYNTHETIC-DATA (made-up facts)"


def test_demo_cli_commits_and_prints_one_line(settings, monkeypatch):
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    result = subprocess.run(
        [sys.executable, "-m", "duckets.dev.demo"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        entries = registry.households()
        assert len(entries) == 1
        household = registry.open(entries[0].id)
        try:
            with household.factory() as session:
                assert session.scalar(select(func.count()).select_from(Account)) == 7
        finally:
            household.engine.dispose()
    finally:
        registry.close()
    assert result.stdout == f"Demo household seeded: {entries[0].id}\n"
    assert result.stderr == ""


def test_demo_creates_its_own_household(settings, monkeypatch, capsys):
    from duckets.dev.demo import _main

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))

    assert _main() == 0
    output = capsys.readouterr()
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        entries = registry.households()
    finally:
        registry.close()

    assert len(entries) == 1
    assert entries[0].name == "Demo household"
    assert output.out == f"Demo household seeded: {entries[0].id}\n"
    assert output.err == ""


def test_demo_twice_refuses(settings, monkeypatch):
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    command = [sys.executable, "-m", "duckets.dev.demo"]

    first = subprocess.run(command, capture_output=True, text=True, check=False)
    second = subprocess.run(command, capture_output=True, text=True, check=False)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 1
    assert second.stdout == ""
    assert second.stderr == (
        'A household named "Demo household" already exists. Remove it first '
        "(duckets households remove ID --yes).\n"
    )
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        assert [entry.name for entry in registry.households()] == ["Demo household"]
    finally:
        registry.close()


def test_demo_failure_leaves_no_list_entry_and_no_file(settings, monkeypatch, capsys):
    from duckets.dev import demo

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))

    def fail(_session):
        raise RuntimeError("Synthetic private failure")

    monkeypatch.setattr(demo, "seed_demo", fail)

    assert demo._main() == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "The household couldn't be created.\n"
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        assert registry.households() == []
    finally:
        registry.close()
    assert list((settings.data_dir / "households").iterdir()) == []


def test_demo_interruption_before_create_prints_stopped(settings, monkeypatch, capsys):
    from duckets.dev import demo
    from duckets.households.registry import HouseholdRegistry

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))

    def interrupt(_self, _name, _fill=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(HouseholdRegistry, "create", interrupt)

    assert demo._main() == 130
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Stopped.\n"


def test_demo_interruption_leaves_no_list_entry_and_no_file(settings, monkeypatch, capsys):
    from duckets.dev import demo

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))

    def interrupt(_session):
        raise KeyboardInterrupt

    monkeypatch.setattr(demo, "seed_demo", interrupt)

    assert demo._main() == 130
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "Stopped.\n"
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        assert registry.households() == []
    finally:
        registry.close()
    assert list((settings.data_dir / "households").iterdir()) == []


@pytest.mark.parametrize("moment", ["during-the-fill", "after-listing"])
def test_demo_interrupt_leaves_nothing_half_listed(settings, monkeypatch, capsys, moment):
    from duckets.dev import demo
    from duckets.households.store import HouseholdList

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    target, name = (demo, "seed_demo") if moment == "during-the-fill" else (HouseholdList, "_write")
    real = getattr(target, name)

    def interrupt(*args):
        real(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(target, name, interrupt)
        assert demo._main() == 130

    output = capsys.readouterr()
    assert (output.out, output.err) == ("", "Stopped.\n")
    files = list((settings.data_dir / "households").iterdir())
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        listed = registry.ids()
        assert [file.name for file in files] == [f"{entry}.sqlite3" for entry in listed]
        assert len(listed) == (0 if moment == "during-the-fill" else 1)
        for household_id in listed:
            household = registry.open(household_id)
            try:
                with household.factory() as session:
                    assert session.scalar(select(func.count()).select_from(Account)) == 7
            finally:
                household.engine.dispose()
    finally:
        registry.close()


def test_demo_updates_nothing_it_cannot_back_up(settings, monkeypatch, capsys):
    from duckets.dev.demo import _main

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
    path = make_older(settings, household_id)
    before = path.read_bytes()
    settings.default_backup_folder.write_bytes(b"not a folder")

    assert _main() == 2

    output = capsys.readouterr()
    assert (output.out, output.err) == ("", f"{NOT_BACKED_UP}\n")
    assert path.read_bytes() == before
    with closing(HouseholdRegistry(settings, read_only=True)) as registry:
        assert registry.ids() == [household_id]


def test_demo_needs_a_work_tree(settings, tmp_path, monkeypatch, capsys):
    from duckets.dev.demo import _main

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    monkeypatch.setattr("duckets.settings.SOURCE_ROOT", tmp_path / "installed")

    assert _main() == 2

    output = capsys.readouterr()
    assert (output.out, output.err) == ("", "The demo only runs from a git clone of Duckets.\n")
    assert not settings.data_dir.exists()
