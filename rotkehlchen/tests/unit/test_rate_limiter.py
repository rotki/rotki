import time
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
import requests

from rotkehlchen.concurrency import spawn, wait
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.birdeye import Birdeye
from rotkehlchen.externalapis.coingecko import (
    COINGECKO_MIN_RATE_LIMIT_RPS,
    COINGECKO_PUBLIC_RATE_LIMIT_BURST,
    COINGECKO_PUBLIC_RATE_LIMIT_RPS,
    COINGECKO_RATE_LIMIT_BURST,
    COINGECKO_RATE_LIMIT_RPS,
    Coingecko,
)
from rotkehlchen.externalapis.cryptocompare import RATE_LIMIT_MSG, CCApiUrl, Cryptocompare
from rotkehlchen.externalapis.defillama import Defillama
from rotkehlchen.tests.utils.mock import MockResponse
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


@pytest.fixture(name='clock')
def fixture_clock(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    clock = MagicMock(return_value=0.0)
    monkeypatch.setattr('rotkehlchen.utils.rate_limiter.time', MagicMock(monotonic=clock))
    return clock


@pytest.mark.parametrize(('key', 'target', 'burst'), [(None, 1.5, 10), ('pro', 10, 50)])
def test_defillama_shared_price_recovery(
        clock: MagicMock,
        key: str | None,
        target: float,
        burst: int,
) -> None:
    oracle = Defillama(database=None)
    bucket = oracle._rate_limiter
    with (
        patch.object(oracle, '_get_api_key', return_value=key),
        patch.object(oracle.session, 'get') as get,
    ):
        get.return_value = MockResponse(429, '')
        with pytest.raises(RemoteError):
            oracle._query('prices', 'historical/123/coingecko:bitcoin')
        assert bucket.rps == target / 2
        get.return_value = MockResponse(200, '{"coins": {}}')
        for now, expected in ((59, target / 2), (60, target * 0.75), (120, target), (180, target)):
            clock.return_value = now
            oracle._query('prices', 'current/coingecko:bitcoin')
            assert bucket.rps == expected
            assert bucket.capacity == burst


def test_defillama_repeated_429_and_failures(clock: MagicMock) -> None:
    oracle = Defillama(database=None)
    with patch.object(oracle.session, 'get', side_effect=[
        MockResponse(429, ''),
        MockResponse(429, ''),
        MockResponse(200, '{}'),
        MockResponse(503, ''),
        requests.ConnectionError('offline'),
        MockResponse(200, 'invalid'),
        MockResponse(200, '{}'),
    ]):
        for now in (0, 50):
            clock.return_value = now
            with pytest.raises(RemoteError):
                oracle._query('prices')
        clock.return_value = 60
        oracle._query('prices')
        assert oracle._rate_limiter.rps == 0.5
        clock.return_value = 110
        for _ in range(3):
            with pytest.raises(RemoteError):
                oracle._query('prices')
            assert oracle._rate_limiter.rps == 0.5
        oracle._query('prices')
        assert oracle._rate_limiter.rps == 0.75


def test_birdeye_paid_recovery_and_standard_floor(clock: MagicMock) -> None:
    oracle = Birdeye(database=None)
    bucket = oracle._rate_limiter
    success = MockResponse(200, '{"success": true, "data": {}}')
    limited = MockResponse(429, '', headers={'Retry-After': '60'})
    with (
        patch.object(oracle, '_get_api_key', return_value=ApiKey('key')),
        patch.object(oracle.session, 'get', side_effect=[
            limited, success, limited, MockResponse(200, '{"success": false}'), success, success,
        ]),
    ):
        with pytest.raises(RemoteError):
            oracle._query('price', 'solana', {})
        assert bucket.rps == 0.5
        clock.return_value = 10
        oracle._query_batched_prices('solana', {'mint': MagicMock()})
        assert bucket.rps == bucket.capacity == 15
        clock.return_value = 20
        with pytest.raises(RemoteError):
            oracle._query('history_price', 'solana', {})
        assert bucket.rps == 7.5
        clock.return_value = 80
        with pytest.raises(RemoteError):
            oracle._query('price', 'solana', {})
        assert bucket.rps == 7.5
        oracle._query('price', 'solana', {})
        assert bucket.rps == 11.25
        clock.return_value = 140
        oracle._query('price', 'solana', {})
        assert bucket.rps == 15


def test_cryptocompare_recovery_after_retry(clock: MagicMock) -> None:
    oracle = Cryptocompare(database=None)
    with (
        patch.object(oracle, '_get_api_key', return_value=ApiKey('key')),
        patch('rotkehlchen.externalapis.cryptocompare.cancellable_sleep') as sleep,
        patch.object(oracle.session, 'get', side_effect=[
            MockResponse(200, '{"Data": {"calls_left": {"second": 20}}}'),
            MockResponse(429, f'{{"Response": "Error", "Message": "{RATE_LIMIT_MSG}"}}'),
            MockResponse(200, '{"Data": []}'),
            MockResponse(200, '{"Response": "Error"}'),
            MockResponse(503, '{}'),
            MockResponse(200, '{}'),
            MockResponse(200, '{}'),
        ]),
    ):
        oracle._api_query(CCApiUrl.HISTORICAL_HOURS)
        sleep.assert_called_once_with(1)
        assert oracle._rate_limiter.rps == 10
        clock.return_value = 60
        with pytest.raises(RemoteError):
            oracle._api_query(CCApiUrl.PRICE)
        oracle._api_query(CCApiUrl.PRICE)
        assert oracle._rate_limiter.rps == 10
        oracle._api_query(CCApiUrl.PRICE)
        assert oracle._rate_limiter.rps == 15
        clock.return_value = 120
        oracle._api_query(CCApiUrl.PRICE)
        assert oracle._rate_limiter.rps == 20


def test_coingecko_invalid_json_does_not_recover(clock: MagicMock) -> None:
    oracle = Coingecko(database=None)
    with patch.object(oracle.session, 'get', side_effect=[
        MockResponse(429, ''), MockResponse(200, 'invalid'), MockResponse(200, '{}'),
    ]):
        with pytest.raises(RemoteError):
            oracle._query('coins')
        clock.return_value = 60
        with pytest.raises(RemoteError):
            oracle._query('simple/price')
        assert oracle._rate_limiter.rps == COINGECKO_PUBLIC_RATE_LIMIT_RPS / 2
        oracle._query('simple/price')
        assert oracle._rate_limiter.rps == COINGECKO_PUBLIC_RATE_LIMIT_RPS * 0.75


@pytest.mark.parametrize('oracle_cls', [Defillama, Birdeye, Coingecko, Cryptocompare])
def test_oracle_key_change_resets_recovery(
        clock: MagicMock,
        oracle_cls: type[Defillama | Birdeye | Coingecko | Cryptocompare],
) -> None:
    database = MagicMock()
    credentials = database.get_external_service_credentials
    credentials.return_value.api_key = ApiKey('old')
    oracle = oracle_cls(database=database)
    bucket = oracle._rate_limiter
    defaults = bucket.rps, bucket.capacity, bucket.minimum_rps
    assert oracle._get_api_key() == 'old'
    for key in (ApiKey('new'), None):
        bucket.widen(observed_rps=30, observed_capacity=100)
        bucket.shrink_after_429()
        oracle.last_rate_limit = 123
        credentials.return_value = MagicMock(api_key=key) if key else None
        oracle.on_api_key_changed()
        assert oracle._get_api_key() == key
        assert oracle.last_rate_limit == 0
        assert (bucket.rps, bucket.capacity, bucket.minimum_rps) == defaults
        assert bucket._last_429_at is None
        bucket.shrink_after_429()
        for _ in range(3):
            clock.return_value += 60
            bucket.note_success()
        assert bucket.rps == defaults[0]
