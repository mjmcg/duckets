from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import NullPool
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.app import create_app
from duckets.auth.directory import INSTALL_MIGRATIONS
from duckets.auth.passkeys import ceremonies, registration_options, verify_registration
from tests.auth.software_authenticator import SoftwareAuthenticator
from tests.conftest import connect_accounts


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
                        int(migrated_passkey.prf),
                        migrated_passkey.prf_salt,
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
