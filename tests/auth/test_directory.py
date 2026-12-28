import os
import stat
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

import pytest

from duckets.auth.passkeys import Passkey
from tests.households.test_store import HIDDEN, MARKED_NAMES, ONLY_MARKS, VARIATION_MARKS


def _directory(settings):
    from duckets.auth.directory import UserDirectory

    return UserDirectory(settings)


def test_install_db_mode_0600(settings):
    directory = _directory(settings)
    try:
        assert settings.install_db_path.is_file()
        assert stat.S_IMODE(settings.install_db_path.stat().st_mode) == 0o600
    finally:
        directory.close()


def test_install_db_requests_0600_at_creation(settings, monkeypatch):
    from duckets.auth import directory as directory_module

    original_open = os.open
    modes = []

    def recording_open(path, flags, mode=0o777, *args, **kwargs):
        if Path(path) == settings.install_db_path and flags & os.O_CREAT:
            modes.append(mode)
        return original_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(directory_module.os, "open", recording_open)
    directory = _directory(settings)
    try:
        assert modes
        assert set(modes) == {0o600}
    finally:
        directory.close()


def test_first_user_is_admin(settings):
    from duckets.auth.directory import LastAdmin

    directory = _directory(settings)
    try:
        first_id = directory.create_user(" First@Example.test ", "First User")
        second_id = directory.create_user("second@example.test", "Second User")

        first = directory.get(first_id)
        second = directory.get(second_id)
        assert first is not None
        assert second is not None
        assert first.email == "first@example.test"
        assert first.is_admin is True
        assert second.is_admin is False
        assert directory.find("FIRST@example.test") == first

        with pytest.raises(LastAdmin):
            directory.set_admin(first_id, False)
    finally:
        directory.close()


def test_user_and_household_directory_validation(settings):
    from duckets.auth.directory import EmailTaken, InvalidDisplayName, InvalidEmail

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        with pytest.raises(EmailTaken):
            directory.create_user("PERSON@example.test", "Another name")
        with pytest.raises(InvalidEmail):
            directory.create_user("two@example.test@outside", "Bad email")
        with pytest.raises(InvalidDisplayName):
            directory.create_user("valid@example.test", " hidden\u200bname ")

        directory.add_household(user_id, "0123456789abcdef")
        directory.add_household(user_id, "0123456789abcdef")
        assert directory.household_ids(user_id) == ["0123456789abcdef"]

        directory.remove_household(user_id, "0123456789abcdef")
        assert directory.household_ids(user_id) == []
    finally:
        directory.close()


def _passkey(name, user_id, passkey_id=b"passkey"):
    return Passkey(
        id=passkey_id,
        user_id=user_id,
        rp_id="localhost",
        user_handle=b"handle",
        public_key=b"key",
        sign_count=0,
        name=name,
        created_at=datetime.now(UTC),
    )


def test_sign_in_and_passkey_names_hold_nothing_hidden(settings):
    from duckets.auth.directory import InvalidDisplayName, InvalidPasskeyName

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        directory.add_passkey(user_id, _passkey("Laptop", user_id))
        for name in (*(f"Sam{char}ple" for char in HIDDEN), *ONLY_MARKS):
            with pytest.raises(InvalidDisplayName):
                directory.create_user("new@example.test", name)
            with pytest.raises(InvalidPasskeyName):
                directory.add_passkey(user_id, _passkey(name, user_id, b"another"))
            with pytest.raises(InvalidPasskeyName):
                directory.rename_passkey(user_id, b"passkey", name)
        assert [user.id for user in directory.list_users()] == [user_id]
        assert [passkey.name for passkey in directory.list_passkeys(user_id)] == ["Laptop"]

        for number, name in enumerate(MARKED_NAMES):
            new_id = directory.create_user(f"new-{number}@example.test", name)
            assert directory.get(new_id).display_name == name
            assert directory.rename_passkey(user_id, b"passkey", name)
    finally:
        directory.close()


def test_a_new_invites_email_holds_nothing_hidden(settings):
    from duckets.auth.directory import InvalidEmail, validated_email_key

    assert validated_email_key(" Müller@Example.test ") == "müller@example.test"
    directory = _directory(settings)
    try:
        spaces = (" ", "\t", "\u00a0", "\u2003", "\u3000")
        for number, char in enumerate((*HIDDEN, *VARIATION_MARKS, *spaces)):
            for email in (f"sam{char}@example{number}.test", f"sam@exam{char}ple{number}.test"):
                with pytest.raises(InvalidEmail):
                    validated_email_key(email)
                if char != "\t":  # A control character was never allowed.
                    saved_id = directory.create_user(email, "Saved before")
                    assert directory.find(email).id == saved_id
    finally:
        directory.close()


def test_email_keys_are_stripped_casefolded_and_capped(settings):
    from duckets.auth.directory import InvalidEmail, UserDirectory

    directory = UserDirectory(settings)
    try:
        composed = "café@example.test"
        user_id = directory.create_user(composed, "A person")
        decomposed = unicodedata.normalize("NFD", composed)
        assert directory.find(" CAFÉ@EXAMPLE.TEST ").id == user_id
        assert directory.find(decomposed) is None

        accepted = "a" * 252 + "@b"
        assert len(accepted) == 254
        directory.create_user(accepted, "Longest email")
        with pytest.raises(InvalidEmail):
            directory.create_user("a" * 253 + "@b", "Too long")
    finally:
        directory.close()
