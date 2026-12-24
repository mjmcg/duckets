from datetime import UTC, datetime, timedelta

import pytest


def test_sign_in_rate_limits():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    limiter = SignInLimiter()

    for _wait in range(2):
        for _count in range(5):
            limiter.check("person@example.test", "192.0.2.1", now)
            limiter.failed("person@example.test", "192.0.2.1", now)
        with pytest.raises(TooManyAttempts) as delayed:
            limiter.check("person@example.test", "192.0.2.1", now)
        assert delayed.value.retry_after_s == 5 * 60
        with pytest.raises(TooManyAttempts):
            limiter.check(
                "person@example.test", "192.0.2.1", now + timedelta(minutes=4, seconds=59)
            )
        now += timedelta(minutes=5)
    limiter.check("person@example.test", "192.0.2.1", now)


def test_address_limit_is_fifteen_minutes_after_twenty_failures():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    address_limiter = SignInLimiter()
    for index in range(20):
        address_limiter.check(f"unique{index}@example.test", "192.0.2.2", now)
        address_limiter.failed(f"unique{index}@example.test", "192.0.2.2", now)
    with pytest.raises(TooManyAttempts) as address_locked:
        address_limiter.check("another@example.test", "192.0.2.2", now)
    assert address_locked.value.retry_after_s == 15 * 60

    address_limiter.check(
        "another@example.test",
        "192.0.2.2",
        now + timedelta(minutes=15),
    )


def test_address_limit_counts_only_the_rolling_window():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    limiter = SignInLimiter()
    for index in range(10):
        limiter.failed(f"before{index}@example.test", "192.0.2.3", now)
    for index in range(10):
        limiter.failed(
            f"after{index}@example.test",
            "192.0.2.3",
            now + timedelta(minutes=14),
        )

    with pytest.raises(TooManyAttempts):
        limiter.check("another@example.test", "192.0.2.3", now + timedelta(minutes=14))


def test_address_limit_keeps_recent_failures_when_old_failures_expire():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    limiter = SignInLimiter()
    for index in range(10):
        limiter.failed(f"old{index}@example.test", "192.0.2.5", now)
    almost_expired = now + timedelta(minutes=14, seconds=59)
    for index in range(9):
        limiter.failed(f"recent{index}@example.test", "192.0.2.5", almost_expired)

    fifteen_minutes = now + timedelta(minutes=15)
    limiter.check("boundary@example.test", "192.0.2.5", fifteen_minutes)
    for index in range(11):
        limiter.failed(f"new{index}@example.test", "192.0.2.5", fifteen_minutes)

    with pytest.raises(TooManyAttempts):
        limiter.check("another@example.test", "192.0.2.5", fifteen_minutes)


def test_limiter_forgets_expired_email_entries():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    limiter = SignInLimiter()
    for _attempt in range(5):
        limiter.failed("person@example.test", "192.0.2.4", now)

    later = now + timedelta(minutes=15)
    limiter.check("person@example.test", "192.0.2.4", later)
    limiter.failed("person@example.test", "192.0.2.4", later)
    try:
        limiter.check("person@example.test", "192.0.2.4", later)
    except TooManyAttempts as error:
        pytest.fail(f"forgotten entry still delayed by {error.retry_after_s} seconds")


def test_no_name_counts_only_against_the_address():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    limiter = SignInLimiter()
    for _count in range(20):
        limiter.check(None, "192.0.2.6", now)
        limiter.failed(None, "192.0.2.6", now)

    assert limiter._emails == {}
    with pytest.raises(TooManyAttempts) as stopped:
        limiter.check(None, "192.0.2.6", now)
    assert stopped.value.retry_after_s == 15 * 60
    limiter.check(None, "192.0.2.7", now)


def test_oversized_email_keys_share_one_entry():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    limiter = SignInLimiter()
    oversized = [f"{index:02d}{'x' * 298}" for index in range(20)]
    for index, email_key in enumerate(oversized):
        limiter.failed(email_key, f"192.0.2.{index + 10}", now)
        if index == 4:
            with pytest.raises(TooManyAttempts) as delayed:
                limiter.check("fresh" + "x" * 295, "198.51.100.1", now)
            assert delayed.value.retry_after_s == 5 * 60

    assert len(limiter._emails) == 1
    assert all(len(key) <= 254 for key in limiter._emails)

    boundary_limiter = SignInLimiter()
    boundary_key = "x" * 254
    boundary_limiter.failed(boundary_key, "198.51.100.2", now)
    assert set(boundary_limiter._emails) == {boundary_key}

    boundary_over_limiter = SignInLimiter()
    for index in range(5):
        boundary_over_limiter.failed(
            f"{index}{'x' * 254}",
            f"203.0.113.{index}",
            now,
        )
    with pytest.raises(TooManyAttempts):
        boundary_over_limiter.check("fresh" + "x" * 250, "203.0.113.10", now)
    assert len(boundary_over_limiter._emails) == 1
    assert all(len(key) <= 254 for key in boundary_over_limiter._emails)
