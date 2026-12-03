"""Unit tests for the per-IP rate limiter."""

from __future__ import annotations

import threading
import time

from server_lib.rate_limiter import RateLimitConfig, RateLimiter, configure_rate_limiter


def make_limiter(**overrides) -> RateLimiter:
    defaults = dict(
        requests_per_minute=1000,
        requests_per_hour=10000,
        burst_limit=5,
        burst_window=10.0,
        block_duration=0.2,
    )
    defaults.update(overrides)
    return RateLimiter(RateLimitConfig(**defaults))


class TestBurst:
    def test_requests_under_the_burst_are_allowed(self):
        limiter = make_limiter(burst_limit=3)
        assert [limiter.is_allowed("1.1.1.1")[0] for _ in range(3)] == [True, True, True]

    def test_burst_limit_blocks_the_next_request(self):
        limiter = make_limiter(burst_limit=3)
        for _ in range(3):
            limiter.is_allowed("1.1.1.1")
        allowed, reason = limiter.is_allowed("1.1.1.1")
        assert allowed is False
        assert "Burst limit exceeded" in reason

    def test_block_is_reported_with_a_countdown(self):
        limiter = make_limiter(burst_limit=1, block_duration=5.0)
        limiter.is_allowed("1.1.1.1")
        limiter.is_allowed("1.1.1.1")
        allowed, reason = limiter.is_allowed("1.1.1.1")
        assert allowed is False
        assert "Try again in" in reason

    def test_other_ips_are_unaffected(self):
        limiter = make_limiter(burst_limit=1)
        limiter.is_allowed("1.1.1.1")
        limiter.is_allowed("1.1.1.1")
        assert limiter.is_allowed("2.2.2.2")[0] is True

    def test_block_expires(self):
        limiter = make_limiter(burst_limit=1, block_duration=0.05, burst_window=0.05)
        limiter.is_allowed("1.1.1.1")
        assert limiter.is_allowed("1.1.1.1")[0] is False
        time.sleep(0.12)
        assert limiter.is_allowed("1.1.1.1")[0] is True

    def test_burst_window_slides(self):
        limiter = make_limiter(burst_limit=2, burst_window=0.05)
        limiter.is_allowed("1.1.1.1")
        limiter.is_allowed("1.1.1.1")
        time.sleep(0.1)
        assert limiter.is_allowed("1.1.1.1")[0] is True


class TestMinuteAndHourBudgets:
    def test_per_minute_budget(self):
        limiter = make_limiter(burst_limit=1000, requests_per_minute=2)
        assert limiter.is_allowed("3.3.3.3")[0] is True
        assert limiter.is_allowed("3.3.3.3")[0] is True
        allowed, reason = limiter.is_allowed("3.3.3.3")
        assert allowed is False
        assert "per minute" in reason

    def test_per_hour_budget(self):
        limiter = make_limiter(burst_limit=1000, requests_per_minute=1000, requests_per_hour=2)
        limiter.is_allowed("4.4.4.4")
        limiter.is_allowed("4.4.4.4")
        allowed, reason = limiter.is_allowed("4.4.4.4")
        assert allowed is False
        assert "per hour" in reason


class TestStateManagement:
    def test_unblock_clears_the_block(self):
        limiter = make_limiter(burst_limit=1, block_duration=60)
        limiter.is_allowed("5.5.5.5")
        limiter.is_allowed("5.5.5.5")
        assert limiter.is_allowed("5.5.5.5")[0] is False
        assert limiter.unblock_ip("5.5.5.5") is True
        assert limiter.is_allowed("5.5.5.5")[0] is True

    def test_unblock_unknown_ip_returns_false(self):
        assert make_limiter().unblock_ip("9.9.9.9") is False

    def test_stats_report_totals(self):
        limiter = make_limiter(burst_limit=1)
        limiter.is_allowed("6.6.6.6")
        limiter.is_allowed("6.6.6.6")
        stats = limiter.get_stats()
        assert stats["total_requests"] == 2
        assert stats["blocked_requests"] == 1
        assert stats["currently_blocked_ips"] == 1
        assert stats["total_tracked_ips"] == 1
        assert stats["block_rate"] == 50.0

    def test_ip_stats(self):
        limiter = make_limiter()
        limiter.is_allowed("7.7.7.7")
        stats = limiter.get_ip_stats("7.7.7.7")
        assert stats["ip"] == "7.7.7.7"
        assert stats["total_requests"] == 1
        assert stats["is_blocked"] is False
        assert limiter.get_ip_stats("8.8.8.8") == {"error": "IP not found"}

    def test_cleanup_removes_idle_ips(self):
        limiter = make_limiter(burst_window=0.01)
        limiter.is_allowed("8.8.4.4")
        time.sleep(0.02)
        removed = limiter.cleanup_old_data(max_age_hours=0)
        assert removed == 1
        assert limiter.get_stats()["total_tracked_ips"] == 0

    def test_tracking_table_is_bounded(self):
        limiter = make_limiter(max_tracked_ips=5, burst_limit=1000)
        for index in range(30):
            limiter.is_allowed(f"10.0.0.{index}")
        assert limiter.get_stats()["total_tracked_ips"] <= 5


class TestDisabledLimiter:
    def test_disabled_never_blocks(self):
        limiter = make_limiter(burst_limit=1, enabled=False)
        for _ in range(50):
            assert limiter.is_allowed("1.2.3.4")[0] is True
        assert limiter.get_stats()["blocked_requests"] == 0

    def test_configure_rate_limiter_updates_the_global_instance(self):
        limiter = configure_rate_limiter(enabled=False, burst_limit=2, requests_per_minute=3)
        try:
            assert limiter._config.burst_limit == 2
            assert limiter._config.requests_per_minute == 3
            assert limiter._config.enabled is False
        finally:
            configure_rate_limiter(enabled=True, burst_limit=30, requests_per_minute=120)


def test_concurrent_access_is_thread_safe():
    limiter = make_limiter(burst_limit=1000, requests_per_minute=10000, requests_per_hour=10000)
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        local = [limiter.is_allowed("172.16.0.1")[0] for _ in range(20)]
        with lock:
            results.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 200
    assert all(results)
    assert limiter.get_stats()["total_requests"] == 200
