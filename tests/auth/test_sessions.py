import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.conftest import connect_accounts, everything_in_accounts


def _directory(settings):
    from duckets.auth.directory import UserDirectory

    return UserDirectory(settings)


def test_session_ends_after_30_days_or_12_idle_hours(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)

        absolute_token, absolute = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        next_check = absolute.started_at + timedelta(hours=11)
        while next_check < absolute.started_at + timedelta(days=30):
            assert store.lookup(absolute_token, next_check) is not None
            next_check += timedelta(hours=11)
        assert store.lookup(absolute_token, absolute.started_at + timedelta(days=30)) is None

        idle_token, idle = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Another browser"
        )
        assert store.lookup(idle_token, idle.started_at + timedelta(hours=12)) is None
    finally:
        directory.close()


def test_is_live_agrees_with_lookup_for_live_and_expired_sessions(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        store = SessionStore(directory)
        live_user = directory.create_user("live@example.test", "Live person")
        live_token, live = store.start(
            live_user, kind="browser", how="password", address="127.0.0.1", device="Live browser"
        )
        live_now = live.started_at + timedelta(seconds=1)
        assert store.lookup(live_token, live_now) is not None
        assert store.is_live(live_token, live_now)

        idle_user = directory.create_user("idle@example.test", "Idle person")
        idle_token, idle = store.start(
            idle_user, kind="browser", how="password", address="127.0.0.1", device="Idle browser"
        )
        idle_now = idle.started_at + timedelta(hours=12)
        assert store.lookup(idle_token, idle_now) is None
        assert not store.is_live(idle_token, idle_now)

        absolute_user = directory.create_user("absolute@example.test", "Absolute person")
        absolute_token, absolute = store.start(
            absolute_user,
            kind="browser",
            device="Absolute browser",
            how="password",
            address="127.0.0.1",
        )
        next_check = absolute.started_at + timedelta(hours=11)
        deadline = absolute.started_at + timedelta(days=30)
        while next_check < deadline - timedelta(seconds=30):
            assert store.lookup(absolute_token, next_check) is not None
            next_check += timedelta(hours=11)

        just_before_deadline = deadline - timedelta(seconds=1)
        assert store.lookup(absolute_token, just_before_deadline) is not None
        assert store.is_live(absolute_token, just_before_deadline)
        assert not store.is_live(absolute_token, deadline)
        assert store.lookup(absolute_token, deadline) is None
    finally:
        directory.close()


@pytest.mark.parametrize(
    ("column", "limit"), [("started_at", timedelta(days=30)), ("last_used_at", timedelta(hours=12))]
)
def test_a_change_needs_a_session_that_lookup_finds(settings, monkeypatch, column, limit):
    from duckets.auth import directory as directory_module
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        token, record = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        now = record.started_at

        def found(at):
            monkeypatch.setattr(
                directory_module, "datetime", SimpleNamespace(now=lambda _zone: now)
            )
            with directory.transaction() as connection:
                stamp = at.isoformat(timespec="microseconds")
                connection.exec_driver_sql(f"UPDATE session SET {column} = ?", (stamp,))
                try:
                    directory_module._require_session(connection, user_id, record.id)
                    required = True
                except directory_module.SignedOut:
                    required = False
            return required, store.lookup(token, now, touch=False) is not None

        assert found(now - limit + timedelta(microseconds=1)) == (True, True)
        assert found(now - limit) == (False, False)
    finally:
        directory.close()


def test_tokens_stored_hashed(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        token, record = SessionStore(directory).start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        everything = everything_in_accounts(settings)
        assert record.id in everything
        assert token not in everything
    finally:
        directory.close()


def test_using_a_session_never_confirms_it_again(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        token, started = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        assert started.confirmed_at == started.started_at
        assert store.lookup(token, started.started_at) == started

        later = started.started_at + timedelta(minutes=31)
        used = store.lookup(token, later)
        assert (used.last_used_at, used.confirmed_at) == (later, started.started_at)
        assert not store.confirmed(used, later)
    finally:
        directory.close()


def test_a_confirmation_later_than_now_does_not_count(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        token, started = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        assert store.confirmed(started, started.confirmed_at)
        assert not store.confirmed(started, started.confirmed_at - timedelta(microseconds=1))

        # The clock was set back a day. Confirming again stores the time it says now.
        set_back = started.confirmed_at - timedelta(days=1)
        assert not store.confirmed(store.lookup(token, set_back), set_back)
        store.confirm(started.id, set_back)
        assert store.confirmed(store.lookup(token, set_back), set_back)
    finally:
        directory.close()


def test_session_list_confirm_and_revocation(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        first_token, first = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="First"
        )
        second_token, second = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Second"
        )

        later = first.started_at + timedelta(minutes=30)
        assert not store.confirmed(store.lookup(first_token, later), later)
        store.confirm(first.id, later)
        assert store.confirmed(store.lookup(first_token, later), later)
        assert [record.id for record in store.list(user_id)] == [second.id, first.id]

        store.end_all(user_id, by=second.id, except_session=second.id)
        assert store.lookup(first_token, first.started_at) is None
        assert store.lookup(second_token, second.started_at) is not None

        store.end(second.id, by=second.id)
        assert store.list(user_id) == []
    finally:
        directory.close()


def test_concurrent_session_touches_do_not_lock(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        token, record = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        touch_at = record.started_at + timedelta(minutes=2)
        barrier = threading.Barrier(8)

        def lookup():
            barrier.wait()
            return store.lookup(token, touch_at)

        with ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(lambda _index: lookup(), range(8)))

        assert all(result is not None for result in records)
    finally:
        directory.close()


def test_session_lookup_does_not_wait_for_the_writer_lock(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        token, record = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        locked = threading.Event()
        release = threading.Event()

        def hold_writer():
            with connect_accounts(settings, isolation_level=None) as database:
                database.execute("BEGIN IMMEDIATE")
                locked.set()
                try:
                    assert release.wait(5)
                finally:
                    database.execute("ROLLBACK")

        with ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(hold_writer)
            assert locked.wait(5)
            reader = pool.submit(store.lookup, token, record.started_at + timedelta(seconds=1))
            try:
                looked_up = reader.result(timeout=0.75)
            finally:
                release.set()
                writer.result(timeout=5)

        assert looked_up == record
    finally:
        directory.close()


def test_aged_session_lookup_survives_a_held_writer(settings, monkeypatch):
    from duckets.auth import sessions

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = sessions.SessionStore(directory)
        token, record = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )
        revoked_token, revoked = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Revoked browser"
        )
        store.end(revoked.id, by=revoked.id)
        locked = threading.Event()
        release = threading.Event()
        calls: dict[str, int] = {}
        real_lookup = sessions._lookup_session

        def counted_lookup(connection, token_hash, **cutoffs):
            calls[token_hash] = calls.get(token_hash, 0) + 1
            return real_lookup(connection, token_hash, **cutoffs)

        monkeypatch.setattr(sessions, "_lookup_session", counted_lookup)

        def hold_writer():
            with connect_accounts(settings, isolation_level=None) as database:
                database.execute("BEGIN IMMEDIATE")
                locked.set()
                try:
                    assert release.wait(5)
                finally:
                    database.execute("ROLLBACK")

        with ThreadPoolExecutor(max_workers=3) as pool:
            writer = pool.submit(hold_writer)
            assert locked.wait(5)
            try:
                active = pool.submit(
                    store.lookup,
                    token,
                    record.started_at + timedelta(minutes=2),
                )
                missing = pool.submit(
                    store.lookup,
                    revoked_token,
                    revoked.started_at + timedelta(minutes=2),
                )
                looked_up = active.result(timeout=3)
                assert missing.result(timeout=3) is None
            finally:
                release.set()
                writer.result(timeout=5)

        assert looked_up == record
        assert looked_up.last_used_at == record.last_used_at
        assert calls[sessions._token_hash(token)] == 2
    finally:
        directory.close()


def test_session_start_does_not_lock_against_lookups(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        password = "A-very-uncommon-secret-57391!"
        directory.set_password(user_id, password)
        expected_hash = directory.verify_password_snapshot(user_id, password)[1]
        store = SessionStore(directory)
        polling_token, record = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Polling"
        )
        barrier = threading.Barrier(6)

        def poll():
            barrier.wait()
            for offset in range(8):
                assert (
                    store.lookup(
                        polling_token,
                        record.started_at + timedelta(minutes=2, microseconds=offset),
                    )
                    is not None
                )

        def start_and_end():
            barrier.wait()
            for attempt in range(8):
                token, started = store.start(
                    user_id,
                    kind="browser",
                    device=f"Signer {attempt}",
                    how="password",
                    address="127.0.0.1",
                    expected_password_hash=expected_hash,
                )
                assert token
                store.end(started.id, by=started.id)

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(poll) for _index in range(4)]
            futures.extend(pool.submit(start_and_end) for _index in range(2))
            for future in futures:
                future.result(timeout=20)
    finally:
        directory.close()


def test_session_touch_updates_at_most_once_a_minute(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        token, record = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )

        before = store.lookup(token, record.started_at + timedelta(seconds=59))
        assert before.last_used_at == record.started_at
        after = store.lookup(token, record.started_at + timedelta(seconds=60))
        assert after.last_used_at == record.started_at + timedelta(seconds=60)
    finally:
        directory.close()


def test_expired_sessions_are_purged_in_their_own_write(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        abandoned_id = directory.create_user("abandoned@example.test", "Abandoned")
        active_id = directory.create_user("active@example.test", "Active")
        store = SessionStore(directory)
        _abandoned_token, abandoned = store.start(
            abandoned_id, kind="browser", how="password", address="127.0.0.1", device="Abandoned"
        )
        active_token, active = store.start(
            active_id, kind="browser", how="password", address="127.0.0.1", device="Active"
        )
        assert store.lookup(active_token, active.started_at + timedelta(hours=6)) is not None
        assert store.lookup(active_token, active.started_at + timedelta(hours=12)) is not None
        store.purge_expired(active.started_at + timedelta(hours=12))

        with connect_accounts(settings) as database:
            abandoned_rows = database.execute(
                "SELECT COUNT(*) FROM session WHERE id = ?", (abandoned.id,)
            ).fetchone()[0]
        assert abandoned_rows == 0
    finally:
        directory.close()


def test_session_list_enforces_the_idle_boundary(settings, monkeypatch):
    from duckets.auth import sessions

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = sessions.SessionStore(directory)
        _token, record = store.start(
            user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
        )

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return record.started_at + timedelta(hours=12)

        monkeypatch.setattr(sessions, "datetime", FixedDateTime)
        assert store.list(user_id) == []
    finally:
        directory.close()
