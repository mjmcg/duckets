import sqlite3

import pytest


def test_common_and_short_passwords_refused(settings):
    from duckets.auth.passwords import MAX_PASSWORD_LENGTH, WeakPassword, check_new_password

    with pytest.raises(WeakPassword) as short:
        check_new_password("shorter")
    assert short.value.code == "too_short"

    with pytest.raises(WeakPassword) as common:
        check_new_password("PASSWORD1234")
    assert common.value.code == "too_common"

    with pytest.raises(WeakPassword) as long:
        check_new_password("x" * (MAX_PASSWORD_LENGTH + 1))
    assert long.value.code == "too_long"

    check_new_password("Q7m!v2R#s9Lp")

    with pytest.raises(WeakPassword) as invalid:
        check_new_password("\ud800abcdefgh")
    assert invalid.value.code == "invalid"


def test_password_hashes_are_argon2id_and_verifiable(settings):
    from duckets.auth.directory import UserDirectory

    directory = UserDirectory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        password = "A-very-uncommon-secret-57391!"
        directory.set_password(user_id, password)

        assert directory.verify_password(user_id, password)
        assert not directory.verify_password(user_id, "not-the-password")

        with sqlite3.connect(settings.install_db_path) as database:
            stored = database.execute(
                "SELECT password_hash FROM user WHERE id = ?", (user_id,)
            ).fetchone()[0]
        assert stored.startswith("$argon2id$")
        assert password.encode() not in settings.install_db_path.read_bytes()
    finally:
        directory.close()


def test_verify_bounds_oversized_candidates(monkeypatch):
    from duckets.auth import passwords

    boundary = "x" * passwords.MAX_PASSWORD_LENGTH
    real_hasher = passwords._hasher
    stored = real_hasher.hash(boundary)
    calls = []

    class HasherSpy:
        def verify(self, candidate_hash, candidate):
            calls.append((candidate_hash, candidate))
            return real_hasher.verify(candidate_hash, candidate)

    monkeypatch.setattr(passwords, "_hasher", HasherSpy())

    assert passwords.verify_password_hash(stored, boundary) is True
    assert passwords.verify_password_hash(stored, boundary + "x") is False
    assert passwords.verify_password_hash(None, "x" * 5000) is False
    assert calls == [(stored, boundary), (stored, ""), (passwords._DUMMY_HASH, "")]
    assert all(
        len(candidate) <= passwords.MAX_PASSWORD_LENGTH for _candidate_hash, candidate in calls
    )
