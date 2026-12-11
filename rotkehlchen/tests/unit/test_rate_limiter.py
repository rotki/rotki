import time
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
import requests

from rotkehlchen.concurrency import spawn, wait
from rotkehlchen.externalapis.coingecko import (
    COINGECKO_MIN_RATE_LIMIT_RPS,
    COINGECKO_PUBLIC_RATE_LIMIT_BURST,
    COINGECKO_PUBLIC_RATE_LIMIT_RPS,
    COINGECKO_RATE_LIMIT_BURST,
    COINGECKO_RATE_LIMIT_RPS,
    Coingecko,
)
from rotkehlchen.types import ApiKey
from rotkehlchen.utils.rate_limiter import TokenBucket


@pytest.fixture(autouse=True)
def _bypass_rate_limiter() -> None:
    """Override the conftest-level acquire() bypass.

    These tests exercise the real token-bucket pacing, so the global no-op
    monkeypatch in tests/conftest.py would defeat them. Returning None here
    runs no monkeypatch and leaves TokenBucket.acquire intact.
    """
    return


def test_burst_then_steady_rate() -> None:
    """A fresh bucket allows a burst up to capacity, then steadies at rps.

    Upper bounds are deliberately loose: the lower bounds prove pacing
    actually happened; the upper bounds only need to catch egregious bugs
    (infinite waits, off-by-orders-of-magnitude), not normal
    scheduler drift on a loaded CI runner.
    """
    bucket = TokenBucket(rps=10, capacity=5)
    start = time.monotonic()
    for _ in range(5):  # burst should be near-instant (no sleep)
        bucket.acquire()
    burst_elapsed = time.monotonic() - start
    assert burst_elapsed < 0.5, f'burst should be instant, took {burst_elapsed:.3f}s'

    bucket.acquire()  # 6th forces a wait of ~0.1s (1 token at 10rps)
    steady_elapsed = time.monotonic() - start
    assert 0.07 < steady_elapsed < 1.0, f'expected ~0.1s wait, got {steady_elapsed:.3f}s'


def test_concurrent_greenlets_share_rate() -> None:
    """Multiple tasks sharing a bucket are gated together, not independently."""
    bucket = TokenBucket(rps=5, capacity=2)
    start = time.monotonic()
    tasks = [spawn(bucket.acquire) for _ in range(7)]
    wait(tasks)
    elapsed = time.monotonic() - start
    # 7 requests through rps=5, burst=2: first 2 instant, remaining 5 cost ~1s
    # total. Upper bound is loose to absorb scheduler drift on loaded CI; the
    # lower bound is the meaningful check that pacing happened at all.
    assert 0.95 < elapsed < 3.0, f'expected ~1s, got {elapsed:.3f}s'


def test_rejects_invalid_config() -> None:
    with pytest.raises(ValueError):
        TokenBucket(rps=0, capacity=1)
    with pytest.raises(ValueError):
        TokenBucket(rps=1, capacity=0)


def test_widen_only_grows() -> None:
    bucket = TokenBucket(rps=5, capacity=10)
    assert bucket.widen(observed_rps=20, observed_capacity=30) is True
    assert bucket.rps == 20
    assert bucket.capacity == 30

    # Same-or-lower observation must not shrink.
    assert bucket.widen(observed_rps=5, observed_capacity=5) is False
    assert bucket.rps == 20
    assert bucket.capacity == 30


def test_widen_respects_hysteresis() -> None:
    """Small observed deltas should not flap the bucket."""
    bucket = TokenBucket(rps=10, capacity=10)
    # 5% delta is below the 10% threshold — ignored.
    assert bucket.widen(observed_rps=10.5) is False
    assert bucket.rps == 10
    # 20% delta crosses the threshold — applied.
    assert bucket.widen(observed_rps=12) is True
    assert bucket.rps == 12


def test_shrink_after_429_has_floor() -> None:
    bucket = TokenBucket(rps=4, capacity=10)
    bucket.shrink_after_429()
    assert bucket.rps == 2
    bucket.shrink_after_429()
    assert bucket.rps == 1
    bucket.shrink_after_429()
    bucket.shrink_after_429()
    bucket.shrink_after_429()
    bucket.shrink_after_429()
    # Floor: never drops below 0.5.
    assert bucket.rps >= 0.5


def test_shrink_after_429_never_raises_rps_below_floor() -> None:
    bucket = TokenBucket(rps=0.2, capacity=2)  # rps starts below default minimum_rps=0.5
    bucket.shrink_after_429()
    assert bucket.rps == 0.2

    low_floor_bucket = TokenBucket(rps=0.15, capacity=2, minimum_rps=0.05)
    low_floor_bucket.shrink_after_429()
    assert low_floor_bucket.rps == pytest.approx(0.075)
    low_floor_bucket.shrink_after_429()
    assert low_floor_bucket.rps == pytest.approx(0.05)


def test_reset_can_shrink_or_grow() -> None:
    bucket = TokenBucket(rps=20, capacity=20)
    bucket.reset(rps=4, capacity=8)
    assert bucket.rps == 4
    assert bucket.capacity == 8
    # Outstanding tokens are clamped to the new capacity, never raised above it.
    assert bucket.tokens <= 8


def test_weighted_acquire() -> None:
    """A weighted acquire consumes that many tokens at once and waits for all of them. A weight
    above the capacity is capped to it so that it can't wait forever."""
    bucket = TokenBucket(rps=100, capacity=10)
    start = time.monotonic()
    bucket.acquire(weight=10)  # drains the burst instantly
    assert time.monotonic() - start < 0.5

    bucket.acquire(weight=5)  # needs 5 tokens at 100 per second
    assert 0.04 < time.monotonic() - start < 1.0

    bucket.acquire(weight=1000)  # capped to the capacity of 10, so ~0.1s and not 10s
    assert time.monotonic() - start < 2.0


def test_charge_goes_into_debt_that_the_next_acquire_waits_for() -> None:
    bucket = TokenBucket(rps=10, capacity=10)
    bucket.charge(15)  # does not wait
    assert bucket.tokens < 0
    with patch('rotkehlchen.utils.rate_limiter.cancellable_sleep') as sleep_mock:
        sleep_mock.side_effect = lambda _: setattr(bucket, 'tokens', 1)
        bucket.acquire()

    assert sleep_mock.call_args.args[0] > 0.5  # (1 - (-5)) / 10 minus a little refill


def test_note_success_recovers_rps_after_quiet_window() -> None:
    now = 1000.0
    with patch('rotkehlchen.utils.rate_limiter.time.monotonic', side_effect=lambda: now):
        bucket = TokenBucket(rps=0.15, capacity=2, minimum_rps=0.05)
        bucket.shrink_after_429()
        bucket.shrink_after_429()
        assert bucket.rps == pytest.approx(0.05)

        # Within the quiet window: no recovery yet
        now += 30.0
        bucket.note_success(recovery_interval_s=60.0)
        assert bucket.rps == pytest.approx(0.05)

        # After one quiet window: steps up by 1.5x, not straight to target
        now += 30.0
        bucket.note_success(recovery_interval_s=60.0)
        assert bucket.rps == pytest.approx(0.075)

        # Second call immediately after does not double-step
        bucket.note_success(recovery_interval_s=60.0)
        assert bucket.rps == pytest.approx(0.075)

        # Subsequent quiet windows restore target_rps and cap there
        now += 60.0
        bucket.note_success(recovery_interval_s=60.0)
        assert bucket.rps == pytest.approx(0.1125)
        now += 60.0
        bucket.note_success(recovery_interval_s=60.0)
        assert bucket.rps == pytest.approx(0.15)
        now += 60.0
        bucket.note_success(recovery_interval_s=60.0)
        assert bucket.rps == pytest.approx(0.15)


def test_coingecko_rate_limiter_public_defaults_and_shrink() -> None:
    cg = Coingecko(database=None)
    assert cg._rate_limiter.rps == COINGECKO_PUBLIC_RATE_LIMIT_RPS
    assert cg._rate_limiter.capacity == COINGECKO_PUBLIC_RATE_LIMIT_BURST
    assert cg._rate_limiter.minimum_rps == COINGECKO_MIN_RATE_LIMIT_RPS

    cg._rate_limiter.shrink_after_429()
    assert cg._rate_limiter.rps == pytest.approx(COINGECKO_PUBLIC_RATE_LIMIT_RPS / 2)
    cg._rate_limiter.shrink_after_429()
    assert cg._rate_limiter.rps == pytest.approx(COINGECKO_MIN_RATE_LIMIT_RPS)

    # Reset restores public defaults and low floor
    cg.on_api_key_changed()
    assert cg._rate_limiter.rps == COINGECKO_PUBLIC_RATE_LIMIT_RPS
    assert cg._rate_limiter.capacity == COINGECKO_PUBLIC_RATE_LIMIT_BURST
    assert cg._rate_limiter.minimum_rps == COINGECKO_MIN_RATE_LIMIT_RPS

    # Demo API key (Pro probe returns 401) widens to Demo tier
    mock_response = MagicMock(status_code=HTTPStatus.UNAUTHORIZED)
    with (
        patch.object(cg, '_get_api_key', return_value=ApiKey('demo-key')),
        patch.object(cg.session, 'get', return_value=mock_response),
    ):
        cg._maybe_probe()
    assert cg._rate_limiter.rps == COINGECKO_RATE_LIMIT_RPS
    assert cg._rate_limiter.capacity == COINGECKO_RATE_LIMIT_BURST

    # A key holder whose Pro probe fails at the network layer still gets Demo-tier pacing
    cg.on_api_key_changed()
    with (
        patch.object(cg, '_get_api_key', return_value=ApiKey('pro-or-demo-key')),
        patch.object(cg.session, 'get', side_effect=requests.exceptions.ConnectionError('down')),
    ):
        cg._maybe_probe()
    assert cg._rate_limiter.rps == COINGECKO_RATE_LIMIT_RPS
    assert cg._rate_limiter.capacity == COINGECKO_RATE_LIMIT_BURST
