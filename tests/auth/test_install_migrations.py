from alembic import command
from alembic.config import Config
from sqlalchemy import URL, create_engine, inspect

from duckets.auth.directory import INSTALL_MIGRATIONS


def test_i0003_removes_inactive_passkeys_and_preserves_the_credential_table(
    settings,
):
    settings.install_db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(URL.create("sqlite+pysqlite", database=str(settings.install_db_path)))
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
                        b"active-passkey",
                        "0123456789abcdef",
                        "localhost",
                        bytes.fromhex("0123456789abcdef"),
                        b"active-public-key",
                        3,
                        1,
                        b"a" * 32,
                        "Active passkey",
                        "2026-12-20",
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
                ).all() == [(b"active-passkey", 3)]
                columns = {
                    column["name"] for column in inspect(connection).get_columns("passkey")
                }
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
                assert connection.exec_driver_sql(
                    "SELECT active FROM passkey WHERE id = ?",
                    (b"active-passkey",),
                ).scalar_one() == 1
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
            with connection.begin():
                connection.exec_driver_sql(
                    "DELETE FROM user WHERE id = '0123456789abcdef'"
                )
            assert connection.exec_driver_sql(
                "SELECT COUNT(*) FROM passkey"
            ).scalar_one() == 0
    finally:
        engine.dispose()
