from datetime import UTC, datetime, timedelta

import pytest


def test_sign_in_rate_limits():
    from duckets.auth.limits import SignInLimiter, TooManyAttempts

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    limiter = SignInLimiter()

    limiter.check("person@example.test", "192.0.2.1", now)
    for _count in range(1, 6):
        limiter.failed("person@example.test", "192.0.2.1", now)
    with pytest.raises(TooManyAttempts) as delayed:
        limiter.check("person@example.test", "192.0.2.1", now)
    assert delayed.value.retry_after_s == 1

    next_check = now + timedelta(seconds=1)
    for count in range(6, 10):
        limiter.check("person@example.test", "192.0.2.1", next_check)
        limiter.failed("person@example.test", "192.0.2.1", next_check)
        next_check += timedelta(seconds=2 ** (count - 5))

    limiter.check("person@example.test", "192.0.2.1", next_check)
    limiter.failed("person@example.test", "192.0.2.1", next_check)
    with pytest.raises(TooManyAttempts) as locked:
        limiter.check("person@example.test", "192.0.2.1", next_check)
    assert locked.value.retry_after_s == 15 * 60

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
