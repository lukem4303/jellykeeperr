"""Unit tests for security review fixes that need no full app: the failed-auth limiter (F-12)."""

from __future__ import annotations

from jellybot.api.app import AUTH_BLOCK_S, AUTH_FAIL_LIMIT, AUTH_FAIL_WINDOW_S, FailedAuthLimiter


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def limiter(clock: Clock, **kw) -> FailedAuthLimiter:
    return FailedAuthLimiter(clock=clock, **kw)


def test_defaults_match_the_review_policy():
    assert (AUTH_FAIL_LIMIT, AUTH_FAIL_WINDOW_S, AUTH_BLOCK_S) == (10, 60.0, 60.0)


def test_block_starts_at_the_limit_and_expires_after_a_minute():
    clock = Clock()
    lim = limiter(clock)
    for _ in range(AUTH_FAIL_LIMIT - 1):
        lim.record_failure("10.0.0.9")
    assert not lim.is_blocked("10.0.0.9")
    lim.record_failure("10.0.0.9")
    assert lim.is_blocked("10.0.0.9")
    clock.now += AUTH_BLOCK_S - 1
    assert lim.is_blocked("10.0.0.9")
    clock.now += 1
    assert not lim.is_blocked("10.0.0.9")  # a minute later the host may try again


def test_failures_outside_the_window_do_not_count():
    clock = Clock()
    lim = limiter(clock)
    for _ in range(AUTH_FAIL_LIMIT - 1):
        lim.record_failure("h")
    clock.now += AUTH_FAIL_WINDOW_S  # the earlier failures age out
    for _ in range(AUTH_FAIL_LIMIT - 1):
        lim.record_failure("h")
    assert not lim.is_blocked("h")


def test_other_hosts_are_not_affected():
    clock = Clock()
    lim = limiter(clock)
    for _ in range(AUTH_FAIL_LIMIT):
        lim.record_failure("attacker")
    assert lim.is_blocked("attacker")
    assert not lim.is_blocked("192.168.1.20")


def test_tracked_hosts_stay_bounded_under_a_flood_of_addresses():
    clock = Clock()
    lim = limiter(clock, max_hosts=50)
    for i in range(500):
        lim.record_failure(f"10.1.{i // 250}.{i % 250}")  # one failure each: all within the window
        assert len(lim._fails) + len(lim._blocked) <= 50
    assert len(lim._fails) + len(lim._blocked) == 50
