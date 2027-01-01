import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.app import create_app
from duckets.auth.directory import INSTALL_MIGRATIONS
from duckets.auth.passkeys import ceremonies, registration_options, verify_registration
from tests.auth.software_authenticator import SoftwareAuthenticator
from tests.conftest import connect_accounts


def test_i0008_keeps_accounts(settings):
    user_id, time = "0123456789abcdef", "2026-12-20T12:00:00.000000+00:00"
    settings.install_db_path.parent.mkdir(parents=True)
    engine = create_engine(
        "sqlite+pysqlite://",
        module=sqlcipher,
        creator=lambda: connect_accounts(settings),
        poolclass=NullPool,
    )
    config = Config()
    config.set_main_option("script_location", str(INSTALL_MIGRATIONS))

    def accounts(connection):
        tables = set(inspect(connection).get_table_names()) - {"alembic_version"}
        return {
            name: connection.exec_driver_sql(f'SELECT * FROM "{name}"').all() for name in tables
        }

    insert = "INSERT INTO job VALUES (?, ?, ?, ?, ?, ?, ?)"
    good = ("quicken", "c" * 16, time, None, None, None, 0)
    try:
        with engine.connect() as connection:
            connection.connection.driver_connection.execute("PRAGMA foreign_keys=ON")
            with connection.begin():
                config.attributes["connection"] = connection
                command.upgrade(config, "i0007")
                connection.exec_driver_sql(
                    "INSERT INTO user VALUES (?, 'kept@example.test', 'Kept', 'hash', 1, ?, ?, 2)",
                    (user_id, time, time),
                )
                connection.exec_driver_sql(
                    "INSERT INTO session VALUES (?, ?, ?, 'browser', 'Kept browser', ?, ?, NULL)",
                    ("a" * 16, "b" * 64, user_id, time, time),
                )
                connection.exec_driver_sql("UPDATE backup_state SET keep_daily = 9")
                before = accounts(connection)

                command.upgrade(config, "i0008")
                assert accounts(connection) == {**before, "job": []}
                connection.exec_driver_sql(insert, good)
                connection.exec_driver_sql(insert, ("backup", "", time, time, time, "ok", 0))
                for refused in (
                    good,  # Only the latest run is kept.
                    ("mystery", *good[1:]),
                    ("prices", "short", *good[2:]),
                    ("prices", good[1], None, *good[3:]),
                    ("prices", *good[1:6], -1),
                    ("prices", *good[1:6], 0.5),
                ):
                    with pytest.raises(IntegrityError), connection.begin_nested():
                        connection.exec_driver_sql(insert, refused)
                command.downgrade(config, "i0007")
                assert accounts(connection) == before
                command.upgrade(config, "i0008")
                assert accounts(connection) == {**before, "job": []}
    finally:
        engine.dispose()


def test_i0007_keeps_accounts(settings):
    user_id, time = "0123456789abcdef", "2026-12-20T12:00:00.000000+00:00"
    settings.install_db_path.parent.mkdir(parents=True)
    engine = create_engine(
        "sqlite+pysqlite://",
        module=sqlcipher,
        creator=lambda: connect_accounts(settings),
        poolclass=NullPool,
    )
    config = Config()
    config.set_main_option("script_location", str(INSTALL_MIGRATIONS))

    def accounts(connection):
        tables = set(inspect(connection).get_table_names()) - {"alembic_version"}
        return {
            name: connection.exec_driver_sql(f'SELECT * FROM "{name}"').all() for name in tables
        }

    try:
        with engine.connect() as connection:
            connection.connection.driver_connection.execute("PRAGMA foreign_keys=ON")
            with connection.begin():
                config.attributes["connection"] = connection
                command.upgrade(config, "i0006")
                connection.exec_driver_sql(
                    "INSERT INTO user VALUES (?, 'kept@example.test', 'Kept', 'hash', 1, ?, ?, 2)",
                    (user_id, time, time),
                )
                connection.exec_driver_sql(
                    "INSERT INTO session VALUES (?, ?, ?, 'browser', 'Kept browser', ?, ?, NULL)",
                    ("a" * 16, "b" * 64, user_id, time, time),
                )
                before = accounts(connection)
                added = {"backup_state": [(1, 7, 3, None, "{}")]}

                command.upgrade(config, "i0007")
                assert accounts(connection) == {**before, **added}
                command.downgrade(config, "i0006")
                assert accounts(connection) == before
                command.upgrade(config, "i0007")
                assert accounts(connection) == {**before, **added}
    finally:
        engine.dispose()


def test_i0006_keeps_accounts(settings):
    user_id, time = "0123456789abcdef", "2026-12-20T12:00:00.000000+00:00"
    settings.install_db_path.parent.mkdir(parents=True)
    engine = create_engine(
        "sqlite+pysqlite://",
        module=sqlcipher,
        creator=lambda: connect_accounts(settings),
        poolclass=NullPool,
    )
    config = Config()
    config.set_main_option("script_location", str(INSTALL_MIGRATIONS))

    def accounts(connection):
        tables = set(inspect(connection).get_table_names()) - {"alembic_version"}
        return {
            name: connection.exec_driver_sql(f'SELECT * FROM "{name}"').all() for name in tables
        }

    try:
        with engine.connect() as connection:
            # On, as in use: rebuilding `user` would then delete the rows that point to it.
            connection.connection.driver_connection.execute("PRAGMA foreign_keys=ON")
            with connection.begin():
                config.attributes["connection"] = connection
                command.upgrade(config, "i0005")
                connection.exec_driver_sql(
                    "INSERT INTO user VALUES (?, 'kept@example.test', 'Kept', 'hash', 1, ?, ?)",
                    (user_id, time, time),
                )
                connection.exec_driver_sql(
                    "INSERT INTO session VALUES (?, ?, ?, 'browser', 'Kept browser', ?, ?, NULL)",
                    ("a" * 16, "b" * 64, user_id, time, time),
                )
                connection.exec_driver_sql(
                    "INSERT INTO user_household VALUES (?, ?)", (user_id, "c" * 16)
                )
                before = accounts(connection)
                user = before["user"][0]

                command.upgrade(config, "i0006")
                assert accounts(connection) == {**before, "user": [(*user, 0)]}
                [column] = [
                    column
                    for column in inspect(connection).get_columns("user")
                    if column["name"] == "wrong_tries"
                ]
                assert column["nullable"] is False
                for refused in ("NULL", "-1", "0.5", "'many'"):
                    with pytest.raises(IntegrityError), connection.begin_nested():
                        connection.exec_driver_sql(f"UPDATE user SET wrong_tries = {refused}")
                connection.exec_driver_sql("UPDATE user SET wrong_tries = 10")

                command.downgrade(config, "i0005")
                assert accounts(connection) == before
                command.upgrade(config, "i0006")
                assert accounts(connection) == {**before, "user": [(*user, 0)]}
    finally:
        engine.dispose()


def test_i0005_keeps_accounts(settings):
    user_id, time = "0123456789abcdef", "2026-12-20T12:00:00.000000+00:00"
    settings.install_db_path.parent.mkdir(parents=True)
    engine = create_engine(
        "sqlite+pysqlite://",
        module=sqlcipher,
        creator=lambda: connect_accounts(settings),
        poolclass=NullPool,
    )
    config = Config()
    config.set_main_option("script_location", str(INSTALL_MIGRATIONS))

    def accounts(connection):
        tables = set(inspect(connection).get_table_names()) - {"alembic_version", "security_event"}
        return {
            name: connection.exec_driver_sql(f'SELECT * FROM "{name}"').all() for name in tables
        }

    try:
        with engine.connect() as connection, connection.begin():
            config.attributes["connection"] = connection
            command.upgrade(config, "i0004")
            connection.exec_driver_sql(
                "INSERT INTO user VALUES (?, 'kept@example.test', 'Kept', 'hash', 1, ?, ?)",
                (user_id, time, time),
            )
            connection.exec_driver_sql(
                "INSERT INTO session VALUES (?, ?, ?, 'browser', 'Kept browser', ?, ?, NULL)",
                ("a" * 16, "b" * 64, user_id, time, time),
            )
            connection.exec_driver_sql(
                "INSERT INTO user_household VALUES (?, ?)", (user_id, "c" * 16)
            )
            before = accounts(connection)

            command.upgrade(config, "i0005")
            assert accounts(connection) == before
            columns = {
                column["name"]: column["nullable"]
                for column in inspect(connection).get_columns("security_event")
            }
            assert list(columns) == [
                "id",
                "at",
                "actor_kind",
                "actor_id",
                "actor_email",
                "session_id",
                "device",
                "address",
                "action",
                "outcome",
                "subject_id",
                "subject_email",
                "detail",
            ]
            assert {name for name, nullable in columns.items() if not nullable} == {
                "id",
                "at",
                "actor_kind",
                "action",
                "outcome",
            }
            assert inspect(connection).get_foreign_keys("security_event") == []
            assert [
                index["column_names"] for index in inspect(connection).get_indexes("security_event")
            ] == [["outcome", "action", "at"]]

            command.downgrade(config, "i0004")
            assert not inspect(connection).has_table("security_event")
            command.upgrade(config, "i0005")
            assert accounts(connection) == before
            assert connection.exec_driver_sql("SELECT * FROM security_event").all() == []
    finally:
        engine.dispose()


def test_i0004_keeps_passkeys(settings, tmp_path):
    user_id = "0123456789abcdef"
    options = registration_options(
        rp_id="localhost",
        origin="https://localhost",
        purpose="migration",
        user_name="passkeys@example.test",
        user_id=bytes.fromhex(user_id),
    )
    authenticator = SoftwareAuthenticator()
    credential = authenticator.register(options, origin="https://localhost")
    challenge = ceremonies.take_challenge(options["challenge_id"], purpose="migration")
    passkey = verify_registration(challenge, credential, user_id=user_id, name="Desk key")
    time = "2026-12-20T12:00:00.000000+00:00"
    kept = [
        {
            "id": passkey.id,
            "user_id": user_id,
            "rp_id": "localhost",
            "user_handle": passkey.user_handle,
            "public_key": passkey.public_key,
            "sign_count": 5,
            "name": "Desk key",
            "created_at": time,
            "last_used_at": time,
        },
        {
            "id": b"\xffnever-used",
            "user_id": user_id,
            "rp_id": "passkeys.example.test",
            "user_handle": bytes.fromhex(user_id),
            "public_key": b"synthetic-public-key",
            "sign_count": 0,
            "name": "Phone",
            "created_at": time,
            "last_used_at": None,
        },
    ]
    kept_checks = {"id", "rp_id", "user_handle", "sign_count", "name"}

    settings.install_db_path.parent.mkdir(parents=True)
    engine = create_engine(
        "sqlite+pysqlite://",
        module=sqlcipher,
        creator=lambda: connect_accounts(settings),
        poolclass=NullPool,
    )
    config = Config()
    config.set_main_option("script_location", str(INSTALL_MIGRATIONS))

    def passkeys(connection):
        rows = connection.exec_driver_sql("SELECT * FROM passkey ORDER BY name").mappings()
        return [dict(row) for row in rows]

    def checks(connection):
        return {check["name"] for check in inspect(connection).get_check_constraints("passkey")}

    with engine.connect() as connection:
        config.attributes["connection"] = connection
        connection.connection.driver_connection.execute("PRAGMA foreign_keys=OFF")
        with connection.begin():
            command.upgrade(config, "i0003")
            connection.exec_driver_sql(
                """
                INSERT INTO user
                    (id, email, display_name, password_hash, is_admin, created_at, updated_at)
                VALUES (?, 'passkeys@example.test', 'Passkeys', NULL, 1, ?, ?)
                """,
                (user_id, time, time),
            )
            for row, prf in zip(kept, (1, 0), strict=True):
                columns = {**row, "prf": prf, "prf_salt": b"s" * 32}
                connection.exec_driver_sql(
                    f"INSERT INTO passkey ({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' for _column in columns)})",
                    tuple(columns.values()),
                )

            command.upgrade(config, "i0004")
            assert passkeys(connection) == kept
            assert checks(connection) == kept_checks
            [foreign_key] = inspect(connection).get_foreign_keys("passkey")
            assert foreign_key["constrained_columns"] == ["user_id"]
            assert foreign_key["referred_table"] == "user"
            assert foreign_key["options"] == {"ondelete": "CASCADE"}
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []

            # Further down than one step: i0003's own downgrade copies the added defaults.
            command.downgrade(config, "i0002")
            command.upgrade(config, "i0003")
            assert passkeys(connection) == [
                {**row, "prf": 0, "prf_salt": bytes(32)} for row in kept
            ]
            assert checks(connection) == kept_checks | {"prf", "prf_salt"}
    engine.dispose()

    app = create_app(settings, web_dist=tmp_path / "dist")
    with TestClient(
        app,
        base_url="https://localhost",
        headers={"X-Duckets-Request": "1"},
        client=("127.0.0.1", 50000),
    ) as client:
        with app.state.directory.read() as connection:
            assert passkeys(connection) == kept
        sign_in_options = client.post("/api/auth/passkey/sign-in/options").json()
        signed_in = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": sign_in_options["challenge_id"],
                "passkey": authenticator.authenticate(
                    sign_in_options, origin="https://localhost", sign_count=6
                ),
            },
        )

        assert signed_in.status_code == 200
        assert client.get("/api/auth/me").json()["id"] == user_id


def test_i0003_removes_inactive_passkeys_and_preserves_the_credential_table(
    settings,
    tmp_path,
):
    options = registration_options(
        rp_id="localhost",
        origin="https://localhost",
        purpose="migration",
        user_name="passkeys@example.test",
        display_name="Passkeys",
        user_id=bytes.fromhex("0123456789abcdef"),
    )
    authenticator = SoftwareAuthenticator()
    credential = authenticator.register(options, origin="https://localhost")
    challenge = ceremonies.take_challenge(options["challenge_id"], purpose="migration")
    assert challenge is not None
    migrated_passkey = verify_registration(
        challenge,
        credential,
        user_id="0123456789abcdef",
        name="Migrated passkey",
    )
    settings.install_db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        "sqlite+pysqlite://",
        module=sqlcipher,
        creator=lambda: connect_accounts(settings),
        poolclass=NullPool,
    )
    try:
        config = Config()
        config.set_main_option("script_location", str(INSTALL_MIGRATIONS))
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            driver = connection.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            with connection.begin():
                command.upgrade(config, "i0002")
                connection.exec_driver_sql(
                    """
                    INSERT INTO user
                        (id, email, display_name, password_hash, is_admin, created_at, updated_at)
                    VALUES
                        ('0123456789abcdef', 'passkeys@example.test', 'Passkeys', NULL,
                         1, '2026-12-20', '2026-12-20')
                    """
                )
                values = (
                    (
                        migrated_passkey.id,
                        "0123456789abcdef",
                        migrated_passkey.rp_id,
                        migrated_passkey.user_handle,
                        migrated_passkey.public_key,
                        migrated_passkey.sign_count,
                        1,
                        b"m" * 32,
                        migrated_passkey.name,
                        migrated_passkey.created_at.isoformat(timespec="microseconds"),
                        1,
                    ),
                    (
                        b"inactive-passkey",
                        "0123456789abcdef",
                        "localhost",
                        bytes.fromhex("0123456789abcdef"),
                        b"inactive-public-key",
                        0,
                        1,
                        b"i" * 32,
                        "Inactive passkey",
                        "2026-12-20",
                        0,
                    ),
                )
                connection.exec_driver_sql(
                    """
                    INSERT INTO passkey
                        (id, user_id, rp_id, user_handle, public_key, sign_count, prf,
                         prf_salt, name, created_at, active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    list(values),
                )

                command.upgrade(config, "i0003")
                assert connection.exec_driver_sql(
                    "SELECT id, sign_count FROM passkey ORDER BY id"
                ).all() == [(migrated_passkey.id, 0)]
                columns = {column["name"] for column in inspect(connection).get_columns("passkey")}
                assert "active" not in columns
                checks = {
                    constraint["name"]
                    for constraint in inspect(connection).get_check_constraints("passkey")
                }
                assert {"id", "rp_id", "user_handle", "sign_count", "prf", "prf_salt", "name"} <= (
                    checks
                )
                assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()

                command.downgrade(config, "i0002")
                assert (
                    connection.exec_driver_sql(
                        "SELECT active FROM passkey WHERE id = ?",
                        (migrated_passkey.id,),
                    ).scalar_one()
                    == 1
                )
                columns = {
                    column["name"]: column for column in inspect(connection).get_columns("passkey")
                }
                assert columns["active"]["nullable"] is False
                assert columns["active"]["default"] in {"1", "true", "TRUE"}
                checks = {
                    constraint["name"]
                    for constraint in inspect(connection).get_check_constraints("passkey")
                }
                assert "active" in checks
                command.upgrade(config, "i0003")

            driver.execute("PRAGMA foreign_keys=ON")
            foreign_keys = inspect(connection).get_foreign_keys("passkey")
            assert any(
                foreign_key["constrained_columns"] == ["user_id"]
                and foreign_key["referred_table"] == "user"
                and foreign_key["options"].get("ondelete") == "CASCADE"
                for foreign_key in foreign_keys
            )
            connection.commit()

        app = create_app(settings, web_dist=tmp_path / "dist")
        with TestClient(
            app,
            base_url="https://localhost",
            headers={"X-Duckets-Request": "1"},
            client=("127.0.0.1", 50000),
        ) as client:
            sign_in_options = client.post("/api/auth/passkey/sign-in/options")
            signed_in = client.post(
                "/api/auth/passkey/sign-in",
                json={
                    "challenge_id": sign_in_options.json()["challenge_id"],
                    "passkey": authenticator.authenticate(
                        sign_in_options.json(),
                        origin="https://localhost",
                    ),
                },
            )

            assert signed_in.status_code == 200
            assert client.get("/api/auth/me").json()["id"] == "0123456789abcdef"

        with engine.connect() as connection:
            driver = connection.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=ON")
            with connection.begin():
                connection.exec_driver_sql("DELETE FROM user WHERE id = '0123456789abcdef'")
            assert connection.exec_driver_sql("SELECT COUNT(*) FROM passkey").scalar_one() == 0
    finally:
        engine.dispose()
