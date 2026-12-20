# DUCKETS-SYNTHETIC-DATA (made-up facts)
"""Seed the made-up household used to develop and test Where You Stand."""

import sys
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from duckets.auth.directory import UserDirectory
from duckets.households.errors import HouseholdNameTaken, HouseholdUnavailable
from duckets.households.owner import DataFolderBusy
from duckets.households.registry import HouseholdRegistry
from duckets.households.store import HouseholdListError
from duckets.models import (
    Account,
    AccountOwner,
    AccountSource,
    AwardTranche,
    Bucket,
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    HoldingSnapshot,
    IncomeStream,
    Person,
    Price,
    RealEstate,
    Security,
)
from duckets.portfolio.runner import run_engine
from duckets.settings import Settings

DEMO_TODAY = date(2026, 6, 15)
DEMO_NAME = "Demo household"
DATA_FOLDER_BUSY = "Duckets is already running on this data folder. Stop it, then try again."


@dataclass(frozen=True)
class DemoIds:
    alex: int
    sam: int
    acme: int
    joint_brokerage: int
    checking: int
    alex_401k: int
    sam_roth: int
    alex_brokerage: int
    credit_card: int
    mortgage: int
    home: int
    rsu: int
    sar: int
    deferred_comp: int


def seed_demo(session: Session, today: date = DEMO_TODAY) -> DemoIds:
    """Add the demo to a migrated database. The caller owns the transaction."""
    with session.no_autoflush:
        if (
            any(isinstance(row, Account) for row in session.new)
            or session.scalar(select(Account.id).limit(1)) is not None
        ):
            raise ValueError("the database already holds accounts")

    provenance = {"source": "manual", "source_ref": None, "source_note": "demo", "as_of": today}
    buckets = {bucket.key: bucket.id for bucket in session.scalars(select(Bucket))}
    alex = Person(
        household_id=1,
        name="Alex",
        birth_date=date(1970, 3, 15),
        planned_retirement=date(2030, 6, 30),
    )
    sam = Person(household_id=1, name="Sam", birth_date=date(1972, 8, 1))
    securities = [
        Security(symbol=symbol, name=name, security_type=kind, currency="USD", **provenance)
        for symbol, name, kind in (
            ("VTI", "Total Market Fund", "etf"),
            ("FUND", "Plan Fund", "mutual_fund"),
            ("ABC", "ABC Co", "stock"),
            ("ACME", "Acme Corp", "stock"),
        )
    ]
    vti, fund, abc, acme_stock = securities
    session.add_all((alex, sam, *securities))
    session.flush()
    for security, close in zip(securities, ("250", "50", "100", "80"), strict=True):
        session.add(
            Price(security_id=security.id, date=today, provider="manual", close=Decimal(close))
        )
    acme = Employer(name="Acme Corp", security_id=acme_stock.id)
    session.add(acme)

    def source(
        kind: str, bucket: str, balance: Decimal | None = None, *, as_of: date = today
    ) -> AccountSource:
        return AccountSource(
            kind=kind, bucket_id=buckets[bucket], balance=balance, **(provenance | {"as_of": as_of})
        )

    def add_account(
        name: str,
        account_type: str,
        owners: tuple[tuple[Person, Decimal], ...],
        sources: list[AccountSource],
        cash: Decimal,
        holding: tuple[Security, Decimal, Decimal] | None = None,
    ) -> Account:
        account = Account(
            name=name,
            account_type=account_type,
            tracking_mode="holdings",
            mapping_confirmed=True,
            is_included=True,
            owners=[AccountOwner(person=person, share=share) for person, share in owners],
            sources=sources,
            **provenance,
        )
        session.add(account)
        session.flush()
        session.add(
            HoldingSnapshot(account_id=account.id, date=today, origin="snapshot", quantity=cash)
        )
        if holding is not None:
            security, units, basis = holding
            session.add(
                HoldingSnapshot(
                    account_id=account.id,
                    security_id=security.id,
                    date=today,
                    origin="snapshot",
                    quantity=units,
                    cost_basis=basis,
                )
            )
        return account

    joint = ((alex, Decimal("0.5")), (sam, Decimal("0.5")))
    alex_only = ((alex, Decimal("1")),)
    sam_only = ((sam, Decimal("1")),)
    balance_date = today - timedelta(days=30)
    joint_brokerage = add_account(
        "Joint brokerage",
        "BROKERAGENORMAL",
        joint,
        [source("whole", "taxable")],
        Decimal("5000"),
        (vti, Decimal("100"), Decimal("20000")),
    )
    checking = add_account(
        "Checking", "CHECKING", joint, [source("whole", "taxable")], Decimal("10000")
    )
    alex_401k = add_account(
        "Alex 401(k)",
        "DEFERREDCOMPRETIREMENT401K",
        alex_only,
        [
            source("pre_tax", "tax_deferred", Decimal("70000"), as_of=balance_date),
            source("roth", "tax_free", Decimal("30000"), as_of=balance_date),
        ],
        Decimal("0"),
        (fund, Decimal("1000"), Decimal("40000")),
    )
    sam_roth = add_account(
        "Sam Roth IRA",
        "RETIREMENTROTHIRA",
        sam_only,
        [source("roth", "tax_free")],
        Decimal("0"),
        (abc, Decimal("200"), Decimal("10000")),
    )
    alex_brokerage = add_account(
        "Alex brokerage",
        "BROKERAGENORMAL",
        alex_only,
        [source("whole", "taxable")],
        Decimal("0"),
        (acme_stock, Decimal("100"), Decimal("5000")),
    )
    credit_card = add_account(
        "Credit card", "CREDITCARD", joint, [source("whole", "liabilities")], Decimal("-2000")
    )
    mortgage = add_account(
        "Mortgage", "MORTGAGE", (), [source("whole", "liabilities")], Decimal("-300000")
    )
    home = RealEstate(
        name="Home",
        value=Decimal("500000"),
        cost_basis=Decimal("300000"),
        mortgage_account_id=mortgage.id,
        **provenance,
    )
    rsu = EquityAward(
        person_id=alex.id,
        employer_id=acme.id,
        award_type="rsu",
        units=Decimal("400"),
        grant_date=date(2024, 3, 1),
        tranches=[
            AwardTranche(units=Decimal("100"), status="released", vest_date=date(2025, 3, 1)),
            AwardTranche(units=Decimal("100"), status="vested", vest_date=date(2026, 3, 1)),
            AwardTranche(units=Decimal("200"), status="unvested", vest_date=date(2027, 3, 1)),
        ],
        **provenance,
    )
    sar = EquityAward(
        person_id=alex.id,
        employer_id=acme.id,
        award_type="sar",
        units=Decimal("1000"),
        strike=Decimal("50"),
        grant_date=date(2023, 1, 15),
        expires=date(2033, 1, 15),
        tranches=[
            AwardTranche(units=Decimal("500"), status="vested", vest_date=date(2025, 1, 15)),
            AwardTranche(units=Decimal("500"), status="unvested", vest_date=date(2027, 1, 15)),
        ],
        **provenance,
    )
    deferred_comp = DeferredCompPlan(
        person_id=alex.id,
        employer_id=acme.id,
        name="Acme deferred comp",
        balance=Decimal("100000"),
        payout_trigger="separation",
        payouts=[
            DeferredCompPayout(year=2031, amount=Decimal("50000")),
            DeferredCompPayout(year=2032, amount=Decimal("50000")),
        ],
        **provenance,
    )
    social_security = IncomeStream(
        person_id=alex.id,
        kind="social_security",
        monthly_amount=Decimal("3000"),
        start_age=Decimal("67"),
        cola=True,
        survivor_fraction=Decimal("1"),
        dollars="today",
        **provenance,
    )
    pension = IncomeStream(
        person_id=sam.id,
        kind="pension",
        monthly_amount=Decimal("1000"),
        start_date=date(2035, 1, 1),
        cola=False,
        survivor_fraction=Decimal("0.5"),
        dollars="nominal",
        **provenance,
    )
    session.add_all((home, rsu, sar, deferred_comp, social_security, pension))
    result = run_engine(session, today, "America/New_York")
    if result.status != "ok":
        raise RuntimeError(f"demo engine run failed: {result.summary}")
    session.flush()

    return DemoIds(
        alex=alex.id,
        sam=sam.id,
        acme=acme.id,
        joint_brokerage=joint_brokerage.id,
        checking=checking.id,
        alex_401k=alex_401k.id,
        sam_roth=sam_roth.id,
        alex_brokerage=alex_brokerage.id,
        credit_card=credit_card.id,
        mortgage=mortgage.id,
        home=home.id,
        rsu=rsu.id,
        sar=sar.id,
        deferred_comp=deferred_comp.id,
    )


def _run_demo() -> int:
    registry = None
    directory = None
    try:
        settings = Settings()
        registry = HouseholdRegistry(settings)
        directory = UserDirectory(settings)
        try:
            admin_ids = [user.id for user in directory.list_users() if user.is_admin]
            if admin_ids:
                household_id = registry.create(
                    DEMO_NAME,
                    creator=admin_ids[0],
                    admins=admin_ids,
                )
            else:
                household_id = registry.create(DEMO_NAME)
        except HouseholdNameTaken:
            print(
                'A household named "Demo household" already exists. Remove it first '
                "(duckets households remove ID --yes).",
                file=sys.stderr,
            )
            return 1
        except HouseholdUnavailable:
            print("The household couldn't be created.", file=sys.stderr)
            return 1
        try:
            household = registry.open(household_id)
            with household.writing(), household.factory() as session:
                seed_demo(session)
                session.commit()
        except KeyboardInterrupt:
            try:
                registry.remove(household_id)
            except Exception as cleanup:
                print(f"Unexpected error: {type(cleanup).__name__}", file=sys.stderr)
                return 1
            raise
        except Exception as error:
            try:
                registry.remove(household_id)
            except Exception as cleanup:
                print(f"Unexpected error: {type(cleanup).__name__}", file=sys.stderr)
                return 1
            print(f"Unexpected error: {type(error).__name__}", file=sys.stderr)
            return 1
        print(f"Demo household seeded: {household_id}")
        return 0
    except DataFolderBusy:
        print(DATA_FOLDER_BUSY, file=sys.stderr)
        return 2
    except HouseholdListError:
        print("The household list can't be read.", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Unexpected error: {type(error).__name__}", file=sys.stderr)
        return 1
    finally:
        if directory is not None:
            directory.close()
        if registry is not None:
            registry.close()


def _main() -> int:
    try:
        return _run_demo()
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(_main())
