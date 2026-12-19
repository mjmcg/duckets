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
