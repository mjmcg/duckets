import os

from alembic import command

from duckets.db import make_engine
from duckets.db.engine import alembic_config
from duckets.households.registry import HouseholdRegistry
from duckets.keys import load_server_key

_TABLE = "SELECT sql FROM sqlite_master WHERE name = 'install_admin'"
_VERSION = "SELECT version_num FROM alembic_version"


def _move(engine, step, revision):
    config = alembic_config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        step(config, revision)


def _kept(conn):
    return [
        conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY 1").all()
        for table in ("membership", "invite")
    ]


def test_a_household_at_0010_opens_without_its_admin_list(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Older household")
    registry.close()
    key = load_server_key(settings).for_household(household_id)
    engine = make_engine(settings.households_dir / f"{household_id}.sqlite3", key)
    _move(engine, command.downgrade, "0010")
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO install_admin VALUES ('aaaaaaaaaaaaaaaa', '2026-12-20')")
        conn.exec_driver_sql(
            "INSERT INTO membership VALUES "
            "('aaaaaaaaaaaaaaaa', 'owner', NULL, '2026-12-20'), "
            "('bbbbbbbbbbbbbbbb', 'view_only', '2030-01-01', '2026-12-20')"
        )
        conn.exec_driver_sql(
            "INSERT INTO invite VALUES "
            "('cccccccccccccccc', ?, 'new@example.test', 'member', NULL, "
            "'aaaaaaaaaaaaaaaa', '2026-12-24', NULL)",
            ("d" * 64,),
        )
    engine.dispose()
    kept = [  # 0014 renames the roles.
        [
            ("aaaaaaaaaaaaaaaa", "editor", None, "2026-12-20"),
            ("bbbbbbbbbbbbbbbb", "viewer", "2030-01-01", "2026-12-20"),
        ],
        [
            ("cccccccccccccccc", "d" * 64, "new@example.test", "editor", None)
            + ("aaaaaaaaaaaaaaaa", "2026-12-24", None)
        ],
    ]

    registry = HouseholdRegistry(settings)
    try:
        with registry.open(household_id).engine.connect() as conn:
            assert conn.exec_driver_sql(_VERSION).scalar_one() == "0014"
            assert conn.exec_driver_sql(_TABLE).all() == []
            assert _kept(conn) == kept
    finally:
        registry.close()


def test_0011_down_and_up_again(settings):
    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    try:
        _move(engine, command.upgrade, "0010")
        with engine.begin() as conn:
            table = conn.exec_driver_sql(_TABLE).scalar_one()
            conn.exec_driver_sql(
                "INSERT INTO install_admin VALUES ('aaaaaaaaaaaaaaaa', '2026-12-20')"
            )

        _move(engine, command.upgrade, "0011")
        _move(engine, command.downgrade, "0010")
        with engine.connect() as conn:
            assert conn.exec_driver_sql(_TABLE).scalar_one() == table
            assert conn.exec_driver_sql("SELECT * FROM install_admin").all() == []

        _move(engine, command.upgrade, "0011")
        with engine.connect() as conn:
            assert conn.exec_driver_sql(_VERSION).scalar_one() == "0011"
            assert conn.exec_driver_sql(_TABLE).all() == []
    finally:
        engine.dispose()
