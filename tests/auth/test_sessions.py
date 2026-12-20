import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta


def _directory(settings):
    from duckets.auth.directory import UserDirectory

    return UserDirectory(settings)


def test_session_ends_after_30_days_or_12_idle_hours(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)

        absolute_token, absolute = store.start(user_id, kind="browser", device="Test browser")
        next_check = absolute.started_at + timedelta(hours=11)
        while next_check < absolute.started_at + timedelta(days=30):
            assert store.lookup(absolute_token, next_check) is not None
            next_check += timedelta(hours=11)
        assert store.lookup(absolute_token, absolute.started_at + timedelta(days=30)) is None

        idle_token, idle = store.start(user_id, kind="browser", device="Another browser")
        assert store.lookup(idle_token, idle.started_at + timedelta(hours=12)) is None
    finally:
        directory.close()


def test_tokens_stored_hashed(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        token, _record = SessionStore(directory).start(
            user_id, kind="browser", device="Test browser"
        )
        assert token.encode() not in settings.install_db_path.read_bytes()
    finally:
        directory.close()


def test_session_list_confirm_and_revocation(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        first_token, first = store.start(user_id, kind="browser", device="First")
        second_token, second = store.start(user_id, kind="browser", device="Second")

        store.confirm(first.id, first.started_at)
        assert store.confirmed(store.lookup(first_token, first.started_at), first.started_at)
        assert [record.id for record in store.list(user_id)] == [second.id, first.id]

        store.end_all(user_id, except_session=second.id)
        assert store.lookup(first_token, first.started_at) is None
        assert store.lookup(second_token, second.started_at) is not None

        store.end(second.id)
        assert store.list(user_id) == []
    finally:
        directory.close()


def test_concurrent_session_touches_do_not_lock(settings):
    from duckets.auth.sessions import SessionStore

    directory = _directory(settings)
    try:
        user_id = directory.create_user("person@example.test", "A person")
        store = SessionStore(directory)
        token, record = store.start(user_id, kind="browser", device="Test browser")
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
