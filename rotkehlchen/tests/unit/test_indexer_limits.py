from contextvars import Context
from typing import Final
from unittest.mock import MagicMock, call, patch

import pytest
from freezegun import freeze_time

from rotkehlchen.concurrency import CancellationToken, TaskCancelledError, run_cancellable
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RecoverableRemoteError, RemoteError
from rotkehlchen.externalapis.blockscout import Blockscout
from rotkehlchen.externalapis.etherscan import ETHERSCAN_TIER_BY_DAILY_LIMIT, Etherscan
from rotkehlchen.externalapis.indexer_limits import IndexerRateLimiter
from rotkehlchen.externalapis.routescan import Routescan
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import ChainID, Timestamp

SLEEP: Final = 'rotkehlchen.externalapis.indexer_limits.cancellable_sleep'
TOKEN_SLEEP: Final = 'rotkehlchen.utils.rate_limiter.cancellable_sleep'
OK: Final = MockResponse(200, '{"status":"1","message":"OK","result":[]}')
LIMITED: Final = MockResponse(
    200, '{"status":"0","message":"NOTOK","result":"Max rate limit reached"}',
)


@pytest.fixture(autouse=True)
def _bypass_rate_limiter() -> None:
    """Keep the real token bucket active while advancing the clock through retry delays."""
    return


def _database() -> MagicMock:
    database = MagicMock()
    database.get_external_service_credentials.return_value.api_key = 'test-key'
    return database


@pytest.fixture(name='etherscan')
def fixture_etherscan() -> Etherscan:
    with patch.object(Etherscan, 'detect_api_key_tier'):
        return Etherscan(_database(), MagicMock())


def test_cooldown_shared_by_concurrent_requests() -> None:
    """Several 429s in flight extend one window and shrink the bucket only once."""
    with freeze_time() as clock:
        limiter = IndexerRateLimiter(rps=10, capacity=20)
        limiter.pause(2, daily=False)
        limiter.pause(5, daily=False)
        limiter.pause(1, daily=False)
        assert limiter.rps == 5
        clock.tick(4)
        with pytest.raises(RecoverableRemoteError, match='cooling down'):
            limiter.acquire()
        clock.tick(1)
        limiter.acquire()
        assert limiter.tokens == 0
        clock.tick(60)
        limiter.acquire()
        limiter.note_success()
        assert limiter.tokens == 0
        assert limiter.rps == 7.5
        clock.tick(60)
        limiter.acquire()
        limiter.note_success()
        assert limiter.rps == 10
        clock.tick(3)
        limiter.acquire()
        assert limiter.tokens == 19


def test_cumulative_retry_after(etherscan: Etherscan) -> None:
    """Two individually affordable delays can exceed the remaining time budget."""
    with (
        freeze_time() as clock,
        patch(SLEEP, side_effect=clock.tick) as sleep,
        patch.object(etherscan.session, 'get', return_value=MockResponse(
            429, '', headers={'Retry-After': '3'},
        )) as request,
        pytest.raises(RecoverableRemoteError, match='rate limit reached'),
    ):
        etherscan._query(ChainID.ETHEREUM, 'account', 'txlist')
    assert request.call_count == 2
    sleep.assert_called_once_with(3)


def test_paid_tier_can_slow_down(etherscan: Etherscan) -> None:
    tier = ETHERSCAN_TIER_BY_DAILY_LIMIT[500000]
    with (
        freeze_time() as clock,
        patch.object(etherscan, '_get_cached_api_key_tier', return_value=tier),
        patch.object(CachedSettings, 'get_query_retry_limit', return_value=1),
        patch(SLEEP, side_effect=clock.tick),
        patch.object(etherscan.session, 'get', side_effect=[LIMITED, OK]),
    ):
        etherscan.detect_api_key_tier()
        assert etherscan._query(ChainID.ETHEREUM, 'account', 'txlist') == []
        assert etherscan._rate_limiter.rps == tier.rps / 2


@pytest.mark.parametrize('limit', [1, 5])
def test_retry_budget(etherscan: Etherscan, limit: int) -> None:
    """HTTP and JSON rate limits spend the same budget, without a trailing sleep."""
    with (
        freeze_time() as clock,
        patch(SLEEP, side_effect=clock.tick) as sleep,
        patch.object(CachedSettings, 'get_query_retry_limit', return_value=limit),
        patch.object(etherscan.session, 'get', side_effect=[
            MockResponse(429, '', headers={'Retry-After': 'invalid'}), LIMITED, LIMITED,
        ]) as request,
    ):
        with pytest.raises(RecoverableRemoteError, match='rate limit reached') as exc:
            etherscan._query(ChainID.ETHEREUM, 'account', 'txlist')
        assert exc.value.cause == FailureCause.RATE_LIMITED
        assert sleep.call_args_list == ([call(1)] if limit == 1 else [call(1), call(2)])
        with pytest.raises(RecoverableRemoteError, match='cooling down'):
            etherscan._query(ChainID.BASE, 'account', 'txlist')
        assert request.call_count == (2 if limit == 1 else 3)


def test_daily_limit(etherscan: Etherscan) -> None:
    with (
        freeze_time() as clock,
        patch(SLEEP) as sleep,
        patch.object(etherscan.session, 'get', side_effect=[
            MockResponse(200, '{"status":"0","message":"NOTOK","result":"Max daily rate limit"}'),
            OK,
        ]) as request,
    ):
        for message in ('max daily rate limit', 'cooling down'):
            with pytest.raises(RemoteError, match=message) as exc:
                etherscan._query(ChainID.ETHEREUM, 'account', 'txlist')
            assert not isinstance(exc.value, RecoverableRemoteError)
            assert exc.value.cause == FailureCause.RATE_LIMITED
        assert request.call_count == 1
        sleep.assert_not_called()
        clock.tick(600)
        assert etherscan._query(ChainID.ETHEREUM, 'account', 'txlist') == []


@pytest.mark.parametrize(('period', 'seconds', 'expected_msg'), [
    ('rpm', 30, 'Per minute rate limit reached for Routescan on Ethereum with 30 seconds'),
    ('rpd', 4500, 'Daily rate limit reached for Routescan on Ethereum with 4500 seconds'),
])
def test_routescan_rate_limits(
        period: str,
        seconds: int,
        expected_msg: str,
) -> None:
    routescan = Routescan(_database(), MagicMock())
    with patch.object(routescan.session, 'get', return_value=MockResponse(
        status_code=429,
        text='',
        headers={
            f'x-ratelimit-{period}-remaining': '0',
            f'x-ratelimit-{period}-reset': str(seconds),
        },
    )) as request:
        for message in (expected_msg, 'cooling down'):
            with pytest.raises(RemoteError, match=message) as exc:
                routescan.get_blocknumber_by_time(ChainID.ETHEREUM, Timestamp(1700000000))
            assert isinstance(exc.value, RecoverableRemoteError) is (period == 'rpm')

        assert request.call_count == 1


def test_routescan_daily_limit_without_reset() -> None:
    routescan = Routescan(_database(), MagicMock())
    with (
        freeze_time() as clock,
        patch(SLEEP) as sleep,
        patch.object(routescan.session, 'get', side_effect=[
            MockResponse(429, '', headers={'x-ratelimit-rpd-remaining': '0'}),
            OK,
        ]) as request,
    ):
        with pytest.raises(RemoteError, match='Daily rate limit reached'):
            routescan._query(ChainID.ETHEREUM, 'account', 'txlist')
        clock.tick(59)
        with pytest.raises(RemoteError, match='cooling down'):
            routescan._query(ChainID.ETHEREUM, 'account', 'txlist')
        sleep.assert_not_called()
        assert request.call_count == 1
        routescan.on_api_key_changed()
        assert routescan.api_key is None
        assert routescan._query(ChainID.ETHEREUM, 'account', 'txlist') == []


def test_late_throttle_after_key_change() -> None:
    blockscout = Blockscout(_database(), MagicMock())

    def replace_key(**_kwargs: object) -> MockResponse:
        blockscout.on_api_key_changed()
        return MockResponse(429, '', headers={'Retry-After': '60'})

    with (
        patch.object(blockscout.session, 'request', side_effect=replace_key),
        pytest.raises(RecoverableRemoteError, match='rate limit reached'),
    ):
        blockscout._query(ChainID.ETHEREUM, 'account', 'txlist')
    with patch.object(blockscout.session, 'request', return_value=OK):
        assert blockscout._query(ChainID.ETHEREUM, 'account', 'txlist') == []


@pytest.mark.parametrize(('remaining', 'reset'), [
    ('0', '0'), ('0', '1'), ('0', '-1'), ('0', 'invalid'), ('5', '20'),
])
def test_routescan_repeated_short_reset(remaining: str, reset: str) -> None:
    routescan = Routescan(_database(), MagicMock())
    response = MockResponse(429, '', headers={
        'x-ratelimit-rpm-remaining': remaining,
        'x-ratelimit-rpm-reset': reset,
    })
    with (
        freeze_time() as clock,
        patch(SLEEP, side_effect=clock.tick) as sleep,
        patch.object(routescan.session, 'get', side_effect=[response] * 4) as request,
        pytest.raises(RecoverableRemoteError, match='rate limit reached'),
    ):
        routescan._query(ChainID.ETHEREUM, 'account', 'txlist')
    assert request.call_count == 3
    assert sleep.call_args_list == [call(1), call(2)]


@pytest.mark.parametrize('provider', [Etherscan, Blockscout, Routescan])
def test_rate_recovers_on_success(provider: type[Etherscan | Blockscout | Routescan]) -> None:
    with patch.object(Etherscan, 'detect_api_key_tier'):
        client = provider(_database(), MagicMock())
    original = client._rate_limiter.rps
    with (
        freeze_time() as clock,
        patch(SLEEP, side_effect=clock.tick) as sleep,
        patch.object(client.session, 'request', side_effect=[
            LIMITED if provider is Etherscan else MockResponse(
                429, '', headers={'Retry-After': '3'},
            ),
            OK, MockResponse(200, 'invalid'), OK, OK,
        ]),
    ):
        assert client._query(ChainID.ETHEREUM, 'account', 'txlist') == []
        sleep.assert_called_once_with(1 if provider is Etherscan else 3)
        assert client._rate_limiter.rps == original / 2
        clock.tick(60)
        with pytest.raises(RemoteError, match='invalid JSON'):
            client._query(ChainID.ETHEREUM, 'account', 'txlist')
        assert client._rate_limiter.rps == original / 2
        clock.tick(1)
        assert client._query(ChainID.ETHEREUM, 'account', 'txlist') == []
        assert client._rate_limiter.rps == original * 0.75
        clock.tick(60)
        assert client._query(ChainID.ETHEREUM, 'account', 'txlist') == []
        assert client._rate_limiter.rps == original


def test_blockscout_long_cooldown_and_key_change() -> None:
    blockscout = Blockscout(_database(), MagicMock())
    with (
        freeze_time('2026-01-01 00:00:00') as clock,
        patch(SLEEP) as sleep,
        patch.object(blockscout.session, 'request', side_effect=[
            MockResponse(429, '', headers={'Retry-After': 'Thu, 01 Jan 2026 00:01:00 GMT'}),
            OK,
        ]) as request,
    ):
        with pytest.raises(RecoverableRemoteError, match='rate limit reached'):
            blockscout._query(ChainID.ETHEREUM, 'account', 'txlist')
        clock.tick(59)
        with pytest.raises(RecoverableRemoteError, match='cooling down'):
            blockscout._query_rpc_method(ChainID.BASE, 'eth_blockNumber')
        assert request.call_count == 1
        sleep.assert_not_called()
        blockscout.on_api_key_changed()
        assert blockscout._query(ChainID.ETHEREUM, 'account', 'txlist') == []


@pytest.mark.parametrize('cooldown', [1, 10])
def test_throttled_while_waiting_for_token(cooldown: int) -> None:
    """Another request gets a 429 while this one is waiting for its token."""
    with freeze_time() as clock:
        limiter = IndexerRateLimiter(rps=1, capacity=1)
        limiter.acquire()

        def throttle(seconds: float) -> None:
            limiter.pause(cooldown, daily=False)
            clock.tick(seconds)

        with patch(TOKEN_SLEEP, side_effect=throttle) as wait:
            if cooldown == 10:
                with pytest.raises(RecoverableRemoteError, match='cooling down'):
                    limiter.acquire()
            else:
                limiter.acquire()
                assert limiter.tokens == 0
            wait.assert_called_once_with(1)

        if cooldown == 1:
            with patch(TOKEN_SLEEP, side_effect=clock.tick) as wait:
                limiter.acquire()
                wait.assert_called_once_with(2)


@pytest.mark.parametrize(('daily_reset', 'minute_reset', 'retry_after', 'delay'), [
    ('2', '45', '1', 45), ('90', '12', '1', 90), ('2', '45', '60', 60),
])
def test_routescan_overlapping_limits(
        daily_reset: str,
        minute_reset: str,
        retry_after: str,
        delay: int,
) -> None:
    routescan = Routescan(_database(), MagicMock())
    with (
        freeze_time() as clock,
        patch(SLEEP) as sleep,
        patch.object(routescan.session, 'get', side_effect=[
            MockResponse(429, '', headers={
                'x-ratelimit-rpd-remaining': '0',
                'x-ratelimit-rpd-reset': daily_reset,
                'x-ratelimit-rpm-remaining': '0',
                'x-ratelimit-rpm-reset': minute_reset,
                'Retry-After': retry_after,
            }),
            OK,
        ]) as request,
    ):
        for message in ('Daily rate limit reached', 'cooling down'):
            with pytest.raises(RemoteError, match=message) as exc:
                routescan._query(ChainID.ETHEREUM, 'account', 'txlist')
            assert not isinstance(exc.value, RecoverableRemoteError)
            if message != 'cooling down':
                clock.tick(delay - 1)

        sleep.assert_not_called()
        assert request.call_count == 1
        clock.tick(1)
        assert routescan._query(ChainID.ETHEREUM, 'account', 'txlist') == []


@pytest.mark.parametrize(('response', 'cause'), [
    (LIMITED, FailureCause.RATE_LIMITED),
    (MockResponse(200, '{"status":"0","message":"NOTOK","result":"Invalid key"}'),
     FailureCause.REMOTE_REJECTED),
    (MockResponse(200, '{"status":"1","message":"OK","result":"unexpected"}'),
     FailureCause.BAD_DATA),
])
def test_routescan_errors_are_not_activity(response: MockResponse, cause: FailureCause) -> None:
    routescan = Routescan(_database(), MagicMock())
    with (
        freeze_time() as clock,
        patch.object(CachedSettings, 'get_query_retry_limit', return_value=0),
        patch.object(routescan.session, 'get', return_value=response) as request,
        patch(SLEEP) as sleep,
    ):
        routescan._rate_limiter.shrink_after_429()
        clock.tick(60)
        with pytest.raises(RemoteError) as exc:
            routescan.has_activity(ChainID.ETHEREUM, make_evm_address())
        assert exc.value.cause == cause
        assert routescan._rate_limiter.rps == (2.5 if cause == FailureCause.RATE_LIMITED else 5)
        request.assert_called_once()
        sleep.assert_not_called()


@pytest.mark.parametrize('endpoint', ['reward', 'fee', 'missing', 'wrong_type', 'bad_fee'])
def test_blockscout_validates_before_recovery(endpoint: str) -> None:
    blockscout = Blockscout(_database(), MagicMock())
    body = {
        'reward': '{"miner":{"hash":"0x123"},"priority_fee":"12"}',
        'fee': '{"l1_fee":"30"}',
        'missing': '{"message":"OK","result":null}',
        'wrong_type': '{"message":"OK","result":"invalid"}',
        'bad_fee': '{"l1_fee":"invalid"}',
    }[endpoint]
    with (
        freeze_time() as clock,
        patch.object(blockscout.session, 'request', return_value=MockResponse(200, body)),
    ):
        blockscout._rate_limiter.shrink_after_429()
        clock.tick(60)
        if endpoint == 'reward':
            assert blockscout.get_block_reward(ChainID.ETHEREUM, 100)['blockReward'] == '12'
        elif endpoint == 'fee':
            assert blockscout.get_l1_fee(ChainID.BASE, make_evm_address(), make_evm_tx_hash(), 1) == 30  # noqa: E501
        elif endpoint == 'bad_fee':
            with pytest.raises(RemoteError, match='Failed to get L1 fee'):
                blockscout.get_l1_fee(ChainID.BASE, make_evm_address(), make_evm_tx_hash(), 1)
        else:
            with pytest.raises(RemoteError, match=r'Missing result|Expected a list'):
                blockscout._query(ChainID.ETHEREUM, 'account', 'txlist')
        assert blockscout._rate_limiter.rps == (7.5 if endpoint in ('fee', 'reward') else 5)


def test_cancel_during_rate_limit_backoff(etherscan: Etherscan) -> None:
    token = CancellationToken()

    def cancel_request(**_kwargs: object) -> MockResponse:
        token.cancel('refresh cancelled')
        return LIMITED

    with (
        patch.object(etherscan.session, 'get', side_effect=cancel_request) as request,
        pytest.raises(TaskCancelledError, match='refresh cancelled'),
    ):
        Context().run(run_cancellable, token, etherscan._query, ChainID.BASE, 'account', 'txlist')
    request.assert_called_once()
    with pytest.raises(RecoverableRemoteError, match='cooling down'):
        etherscan._rate_limiter.acquire()


def test_late_blockscout_success_does_not_recover_new_key() -> None:
    blockscout = Blockscout(_database(), MagicMock())

    with freeze_time() as clock:
        def replace_key(**_kwargs: object) -> MockResponse:
            blockscout.on_api_key_changed()
            blockscout._rate_limiter.shrink_after_429()
            clock.tick(60)
            return OK

        with patch.object(blockscout.session, 'request', side_effect=replace_key):
            assert blockscout._query(ChainID.ETHEREUM, 'account', 'txlist') == []
        assert blockscout._rate_limiter.rps == 5


def test_routescan_rejects_error_before_allowing_null_receipt() -> None:
    routescan = Routescan(_database(), MagicMock())
    with (
        patch.object(routescan.session, 'get', return_value=MockResponse(
            200, '{"status":"0","message":"NOTOK","result":null}',
        )),
        pytest.raises(RemoteError, match='rejected eth_getTransactionReceipt'),
    ):
        routescan._query(ChainID.ETHEREUM, 'proxy', 'eth_getTransactionReceipt')
