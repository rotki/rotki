import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from rotkehlchen.assets.utils import get_or_create_evm_token, get_or_create_solana_token
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import (
    A_ARB,
    A_DAI,
    A_ETH,
    A_ETH_POL,
    A_EUR,
    A_LINK,
    A_USD,
    A_USDC,
    A_USDT,
)
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.externalapis.defillama import (
    DEFILLAMA_UNTRACKED_HISTORY_CACHE_SECS,
    Defillama,
)
from rotkehlchen.fval import FVal
from rotkehlchen.types import (
    ApiKey,
    ChainID,
    ExternalService,
    ExternalServiceApiCredentials,
    Price,
    SolanaAddress,
    Timestamp,
    TokenKind,
)

if TYPE_CHECKING:
    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
    from rotkehlchen.db.dbhandler import DBHandler


@pytest.fixture(name='current_price_oracles_order')
def fixture_current_price_oracles_order(
        cryptocompare_current_price_oracles_order: tuple,
) -> tuple:
    """Override to use CryptoCompare-first order for VCR cassette compatibility."""
    return cryptocompare_current_price_oracles_order


defillama_mocked_historical_prices = {
    'USD': {
        'EUR': {
            1597024800: FVal('1.007'),
        },
    },
}


@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('ignore_mocked_prices_for', ['ETH'])
@pytest.mark.parametrize('mocked_price_queries', [defillama_mocked_historical_prices])
def test_defillama_historical_price(price_historian, session_defillama):  # pylint: disable=unused-argument
    eth = A_ETH.resolve()
    usd = A_USD.resolve()
    dai = A_DAI.resolve()
    eur = A_EUR.resolve()

    # First query usd price
    price = session_defillama.query_historical_price(
        from_asset=eth,
        to_asset=usd,
        timestamp=1597024800,
    )
    assert price == Price(FVal('394.35727832860067'))

    # Query EUR price
    price = session_defillama.query_historical_price(
        from_asset=eth,
        to_asset=eur,
        timestamp=1597024800,
    )
    assert price == Price(FVal('394.35727832860067') * FVal('1.007'))

    # Query an evm token
    price = session_defillama.query_historical_price(
        from_asset=dai,
        to_asset=usd,
        timestamp=1597024800,
    )
    assert price == Price(FVal('1.0182482830027697'))


@pytest.mark.vcr
@pytest.mark.freeze_time('2024-10-10 12:00:00 GMT')
def test_defillama_with_api_key(price_historian, database):  # pylint: disable=unused-argument
    with database.user_write() as write_cursor:  # add the api key to the DB
        database.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.DEFILLAMA,
                api_key=(api_key := ApiKey('123totallyrealapikey123')),
            )],
        )

    # assure initialization with the database argument work
    llama = Defillama(database=database)
    assert llama._get_api_key() == api_key

    eth = A_ETH.resolve()
    usd = A_USD.resolve()
    dai = A_DAI.resolve()
    eur = A_EUR.resolve()

    # Check to see query is formulated correctly for current price in pro
    result = llama.query_current_price(
        from_asset=eth,
        to_asset=eur,
    )
    assert result == FVal('3598.5')
    # similar for historical
    result = llama.query_historical_price(
        from_asset=dai,
        to_asset=usd,
        timestamp=1597024800,
    )
    assert result == FVal('1.0182482830027697')


@pytest.mark.vcr
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_query_multiple_current_prices(session_defillama: Defillama, inquirer):
    assert session_defillama.query_multiple_current_prices(
        from_assets=[
            A_ARB.resolve_to_asset_with_oracles(),
            A_DAI.resolve_to_asset_with_oracles(),
            A_LINK.resolve_to_asset_with_oracles(),
        ],
        to_asset=A_ETH.resolve_to_asset_with_oracles(),
    ) == {A_ARB: FVal(0.0001843520256), A_DAI: FVal(0.000443575764), A_LINK: FVal(0.007640514)}


@pytest.mark.vcr
def test_query_multiple_current_prices_handles_exceptions_and_chunking(session_defillama: Defillama):  # noqa: E501
    """Regression test for query_multiple_current_prices to ensure it properly handles
    exceptions and chunking without failing the entire batch. This prevents the issue where
    large requests cause "413 content too large" errors or individual problematic chunks
    cause all price queries to fail.
    """
    # Test with 6 assets and chunk size of 2 to trigger chunking
    test_assets = [
        A_ETH.resolve_to_asset_with_oracles(),
        A_DAI.resolve_to_asset_with_oracles(),
        A_ARB.resolve_to_asset_with_oracles(),
        A_LINK.resolve_to_asset_with_oracles(),
        A_USDC.resolve_to_asset_with_oracles(),
        A_USDT.resolve_to_asset_with_oracles(),
    ]

    # Mock _query to fail for the first chunk but succeed for others
    original_query, call_count = session_defillama._query, 0

    def mock_query(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:  # Fail the first chunk to simulate "413 content too large"
            raise RemoteError('413 content too large', cause=FailureCause.NETWORK)

        # Succeed for subsequent chunks
        return original_query(*args, **kwargs)

    with (
        patch('rotkehlchen.externalapis.defillama.DEFILLAMA_CHUNK_SIZE', 2),
        patch.object(session_defillama, '_query', side_effect=mock_query),
    ):
        # This should not raise an exception despite the first chunk failing
        # Instead, it should skip the failed chunk and return prices from successful chunks
        prices = session_defillama.query_multiple_current_prices(
            from_assets=test_assets,
            to_asset=A_USD.resolve_to_asset_with_oracles(),
        )

        # Should have 4 prices from the 2 successful chunks (chunks 2 and 3)
        assert len(prices) == 4


@pytest.mark.vcr
def test_query_solana_token_price_using_address(
        session_defillama: Defillama,
        solana_inquirer: SolanaInquirer,
) -> None:
    """Test that current price queries work correctly for Solana tokens."""
    solana_token = get_or_create_solana_token(  # aura token.
        userdb=solana_inquirer.database,
        solana_inquirer=solana_inquirer,
        address=SolanaAddress('DtR4D9FtVoTX2569gaL837ZgrB6wNjj6tkmnX9Rdk9B2'),
    )

    # Test querying current price for the Solana token
    price = session_defillama.query_current_price(
        from_asset=solana_token.resolve_to_asset_with_oracles(),
        to_asset=A_USD.resolve_to_asset_with_oracles(),
    )
    assert price == FVal('0.0827225214838227')


def test_query_multiple_current_prices_stops_chunking_once_penalized(defillama: Defillama):
    """A timeout penalizes defillama at once and the remaining chunks are not attempted,
    since each of them would stall for the full read timeout the same way"""
    test_assets = [
        A_ETH.resolve_to_asset_with_oracles(),
        A_DAI.resolve_to_asset_with_oracles(),
        A_ARB.resolve_to_asset_with_oracles(),
        A_LINK.resolve_to_asset_with_oracles(),
    ]
    with (
        patch('rotkehlchen.externalapis.defillama.DEFILLAMA_CHUNK_SIZE', 1),
        patch.object(defillama.session, 'get', side_effect=requests.exceptions.ReadTimeout('Read timed out.')) as get_mock,  # noqa: E501
    ):
        assert defillama.query_multiple_current_prices(
            from_assets=test_assets,
            to_asset=A_USD.resolve_to_asset_with_oracles(),
        ) == {}

    assert get_mock.call_count == 1
    assert defillama.is_penalized() is True


def test_missing_current_price_is_cached(defillama: Defillama) -> None:
    eth = A_ETH.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    with patch.object(defillama, '_query', return_value={'coins': {}}) as query:
        assert defillama.query_multiple_current_prices([eth], usd) == {}
        assert defillama.query_multiple_current_prices([eth], usd) == {}

    assert query.call_count == 1


def test_cached_missing_current_price_is_removed_from_batch(defillama: Defillama) -> None:
    eth = A_ETH.resolve_to_asset_with_oracles()
    dai = A_DAI.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    with patch.object(defillama, '_query', side_effect=[
        {'coins': {}},
        {'coins': {'coingecko:dai': {'price': 1, 'confidence': 0.99}}},
    ]) as query:
        assert defillama.query_multiple_current_prices([eth], usd) == {}
        assert defillama.query_multiple_current_prices([eth, dai], usd) == {dai: Price(FVal(1))}

    assert query.call_args_list[1].kwargs['subpath'] == 'current/coingecko:dai'


def test_missing_current_price_cache_expires(defillama: Defillama) -> None:
    eth = A_ETH.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    with (
        patch('rotkehlchen.externalapis.defillama.ts_now', side_effect=[
            Timestamp(1000),
            Timestamp(1301),
        ]),
        patch.object(defillama, '_query', return_value={'coins': {}}) as query,
    ):
        assert defillama.query_multiple_current_prices([eth], usd) == {}
        assert defillama.query_multiple_current_prices([eth], usd) == {}

    assert query.call_count == 2


def test_uncached_query_refreshes_missing_current_price(defillama: Defillama) -> None:
    eth = A_ETH.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    with patch.object(defillama, '_query', side_effect=[
        {'coins': {}},
        {'coins': {'coingecko:ethereum': {'price': 1, 'confidence': 0.99}}},
        {'coins': {}},
    ]) as query:
        assert defillama.query_multiple_current_prices([eth], usd) == {}
        assert defillama.query_multiple_current_prices([eth], usd) == {}
        assert defillama.query_multiple_current_prices_uncached(
            [eth],
            usd,
        ) == {eth: Price(FVal(1))}
        assert defillama.query_multiple_current_prices([eth], usd) == {}

    assert query.call_count == 3


@pytest.mark.parametrize('result', [
    [],
    {},
    {'coins': {'coingecko:ethereum': {'confidence': 0.1, 'price': 1}}},
    {'coins': {'coingecko:ethereum': {'confidence': 0.99}}},
])
def test_unconfirmed_missing_current_price_is_not_cached(
        defillama: Defillama,
        result: Any,
) -> None:
    eth = A_ETH.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    with patch.object(defillama, '_query', return_value=result) as query:
        assert defillama.query_multiple_current_prices([eth], usd) == {}
        assert defillama.query_multiple_current_prices([eth], usd) == {}

    assert query.call_count == 2


def test_current_price_transport_error_is_not_cached(defillama: Defillama) -> None:
    eth = A_ETH.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    with patch.object(
        defillama,
        '_query',
        side_effect=[
            RemoteError('first failure', cause=FailureCause.NETWORK),
            RemoteError('second failure', cause=FailureCause.NETWORK),
        ],
    ) as query:
        assert defillama.query_multiple_current_prices([eth], usd) == {}
        assert defillama.query_multiple_current_prices([eth], usd) == {}

    assert query.call_count == 2


def test_api_key_is_not_read_after_logout():
    """A task woken from a long remote wait after the user logged out must not touch the DB"""
    db = MagicMock(conn=None)
    assert Defillama(database=db)._get_api_key() is None
    assert db.get_external_service_credentials.called is False


def test_missing_current_price_is_not_a_warning(
        defillama: Defillama,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Defillama leaves out the coins it has no price for, which is common for small tokens.
    It is no problem, so it must not fill the logs with a warning per token and refresh."""
    eth = A_ETH.resolve_to_asset_with_oracles()
    dai = A_DAI.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    caplog.set_level(logging.DEBUG)
    with patch.object(defillama, '_query', side_effect=[
        {'coins': {'coingecko:dai': {'price': 1, 'confidence': 0.99}}},
        {'coins': {}},
    ]):
        assert defillama.query_multiple_current_prices([eth, dai], usd) == {dai: Price(FVal(1))}
        assert defillama.query_multiple_current_prices_uncached([eth], usd) == {}

    assert 'Defillama has no current price for asset' in caplog.text
    assert [x for x in caplog.records if x.levelno >= logging.WARNING] == []


def test_nft_is_not_queried(defillama: Defillama, database: DBHandler) -> None:
    """Defillama prices fungible tokens by contract address, so it has no price for an
    NFT, such as a liquidity position. Asking it is a wasted query."""
    nft = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='1',
    ).resolve_to_asset_with_oracles()
    with patch.object(defillama, '_query') as query:
        assert defillama.query_multiple_current_prices(
            [nft],
            A_USD.resolve_to_asset_with_oracles(),
        ) == {}

    assert query.call_count == 0


@pytest.mark.vcr
def test_historical_price_caches_earliest_timestamp_and_skips_earlier_queries(
        defillama: Defillama,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """After a confirmed historical miss, Defillama queries /prices/first once and skips
    subsequent queries before that earliest timestamp without hitting the API."""
    pre_launch_ts_1 = Timestamp(1619678475)
    pre_launch_ts_2 = Timestamp(1650000000)
    post_launch_ts = Timestamp(1700823618)
    coin_id = 'coingecko:polygon-ecosystem-token'
    caplog.set_level(logging.DEBUG)

    with patch.object(defillama, '_query', wraps=defillama._query) as query:
        with pytest.raises(NoPriceForGivenTimestamp) as first_miss:
            defillama.query_historical_price(A_ETH_POL, A_USD, pre_launch_ts_1)
        assert first_miss.value.cacheable_miss is True
        assert first_miss.value.rate_limited is False
        assert first_miss.value.remote_error is False

        # Second pre-launch timestamp is short-circuited without calling _query
        with pytest.raises(NoPriceForGivenTimestamp) as second_miss:
            defillama.query_historical_price(A_ETH_POL, A_USD, pre_launch_ts_2)
        assert second_miss.value.cacheable_miss is True

        # Post-launch timestamp still queries Defillama normally
        post_price = defillama.query_historical_price(A_ETH_POL, A_USD, post_launch_ts)
        assert post_price > 0

    assert [call.kwargs['subpath'] for call in query.call_args_list] == [
        f'historical/{pre_launch_ts_1}/{coin_id}',
        f'first/{coin_id}',
        f'historical/{post_launch_ts}/{coin_id}',
    ]
    assert 'Defillama has no historical price for asset' in caplog.text
    assert 'Defillama has no current price for asset' not in caplog.text


@pytest.mark.parametrize('seconds_before', [1, 21600, 21601])
def test_historical_price_near_first_quote(defillama: Defillama, seconds_before: int) -> None:
    """A miss years earlier must not hide a nearby quote that the historical API returns."""
    coin_id = 'coingecko:polygon-ecosystem-token'
    first = {'symbol': 'POL', 'price': 0.663592, 'timestamp': 1698245978}
    with patch.object(defillama, '_query', side_effect=[
        {'coins': {}},
        {'coins': {coin_id: first}},
        {'coins': {coin_id: first | {'confidence': 0.99}}},
    ]) as query:
        with pytest.raises(NoPriceForGivenTimestamp):
            defillama.query_historical_price(A_ETH_POL, A_USD, Timestamp(1619678475))

        timestamp = Timestamp(1698245978 - seconds_before)
        if seconds_before == 21601:
            with pytest.raises(NoPriceForGivenTimestamp):
                defillama.query_historical_price(A_ETH_POL, A_USD, timestamp)
            assert query.call_count == 2
        else:
            assert defillama.query_historical_price(
                A_ETH_POL, A_USD, timestamp,
            ) == Price(FVal('0.663592'))
            assert query.call_args.kwargs['subpath'] == f'historical/{timestamp}/{coin_id}'


def test_historical_price_caches_untracked_coin_and_expires(defillama: Defillama) -> None:
    """When /prices/first confirms Defillama does not track a coin at all, subsequent
    historical queries are skipped until the untracked-history TTL expires."""
    coin_id = 'coingecko:polygon-ecosystem-token'
    ts1 = Timestamp(1619678475)
    ts2 = Timestamp(1650000000)
    ts3 = Timestamp(1700823618)

    with (
        patch('rotkehlchen.externalapis.defillama.ts_now', side_effect=[
            Timestamp(1000),  # cached_at when recording untracked coin
            Timestamp(1000 + DEFILLAMA_UNTRACKED_HISTORY_CACHE_SECS),  # still within TTL
            Timestamp(1000 + DEFILLAMA_UNTRACKED_HISTORY_CACHE_SECS + 1),  # expired
        ]),
        patch.object(defillama, '_query', side_effect=[
            {'coins': {}},
            {'coins': {}},
            {'coins': {coin_id: {'price': 0.9, 'confidence': 0.99}}},
        ]) as query,
    ):
        with pytest.raises(NoPriceForGivenTimestamp) as first_miss:
            defillama.query_historical_price(A_ETH_POL, A_USD, ts1)
        assert first_miss.value.cacheable_miss is True

        with pytest.raises(NoPriceForGivenTimestamp) as second_miss:
            defillama.query_historical_price(A_ETH_POL, A_USD, ts2)
        assert second_miss.value.cacheable_miss is True

        assert defillama.query_historical_price(A_ETH_POL, A_USD, ts3) == Price(FVal('0.9'))

    assert [call.kwargs['subpath'] for call in query.call_args_list] == [
        f'historical/{ts1}/{coin_id}',
        f'first/{coin_id}',
        f'historical/{ts3}/{coin_id}',
    ]


@pytest.mark.parametrize('first_response', [
    RemoteError('Rate limited', cause=FailureCause.RATE_LIMITED),
    {'coins': {'coingecko:polygon-ecosystem-token': None}},
    {'coins': {'coingecko:polygon-ecosystem-token': {'timestamp': 1698245978000}}},
])
def test_historical_price_invalid_first_response_is_not_cached(
        defillama: Defillama,
        first_response: RemoteError | dict[str, Any],
) -> None:
    """A failed or malformed /prices/first response cannot establish a history bound."""
    coin_id = 'coingecko:polygon-ecosystem-token'
    ts1 = Timestamp(1619678475)
    ts2 = Timestamp(1700823618)

    with patch.object(defillama, '_query', side_effect=[
        {'coins': {}},
        first_response,
        {'coins': {coin_id: {'price': 0.5, 'confidence': 0.99}}},
    ]) as query:
        with pytest.raises(NoPriceForGivenTimestamp) as first_miss:
            defillama.query_historical_price(A_ETH_POL, A_USD, ts1)
        assert first_miss.value.cacheable_miss is True

        assert defillama.query_historical_price(A_ETH_POL, A_USD, ts2) == Price(FVal('0.5'))

    assert [call.kwargs['subpath'] for call in query.call_args_list] == [
        f'historical/{ts1}/{coin_id}',
        f'first/{coin_id}',
        f'historical/{ts2}/{coin_id}',
    ]
