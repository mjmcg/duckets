from datetime import date
from decimal import Decimal

import pytest
from alembic import command
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from duckets.db.engine import alembic_config
from duckets.models import Account, Household, Person


def test_migration_0005_round_trip(engine, session):
    account = Account(
        name="Example checking", account_type="CHECKING", source="manual", tracking_mode="holdings"
    )
    session.add(account)
    session.commit()

    columns = {
        "account": "access_rule",
        "person": "planned_retirement",
        "household": "concentration_threshold",
    }
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn

        def has_columns(expected):
            schema = inspect(conn)
            for table, name in columns.items():
                assert (
                    name in {column["name"] for column in schema.get_columns(table)}
                ) is expected

        has_columns(True)
        command.downgrade(cfg, "0004")
        has_columns(False)
        command.upgrade(cfg, "head")
        has_columns(True)
        assert conn.exec_driver_sql("SELECT name FROM account").scalar_one() == "Example checking"


def test_migration_0006_threshold_default(engine, session):
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn

        def stored():
            return conn.exec_driver_sql(
                "SELECT concentration_threshold FROM household"
            ).scalar_one()

        def server_default():
            return next(
                column["default"]
                for column in inspect(conn).get_columns("household")
                if column["name"] == "concentration_threshold"
            )

        assert (stored(), server_default()) == ("0.10", "'0.10'")
        command.downgrade(cfg, "0005")
        assert (stored(), server_default()) == ("0.15", "'0.15'")

        conn.exec_driver_sql("UPDATE household SET concentration_threshold = '0.2'")
        command.upgrade(cfg, "head")
        assert (stored(), server_default()) == ("0.2", "'0.10'")


def test_threshold_defaults_to_0_10(session):
    threshold = session.get(Household, 1).concentration_threshold
    assert isinstance(threshold, Decimal)
    assert threshold == Decimal("0.10")

    household = Household(id=2, name="Second household")
    session.add(household)
    with pytest.raises(IntegrityError):
        session.flush()


def test_access_rule_and_retirement_nullable(session):
    account = Account(
        name="Example checking", account_type="CHECKING", source="manual", tracking_mode="holdings"
    )
    person = Person(household_id=1, name="Pat", birth_date=date(1975, 1, 1))
    session.add_all((account, person))
    session.flush()
    session.expire_all()
    assert account.access_rule is None
    assert person.planned_retirement is None

    account.access_rule = "Available after retirement"
    person.planned_retirement = date(2035, 1, 1)
    session.flush()
    session.expire_all()
    assert account.access_rule == "Available after retirement"
    assert person.planned_retirement == date(2035, 1, 1)
