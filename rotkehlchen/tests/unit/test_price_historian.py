import logging
import threading
from contextlib import ExitStack, contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple
from unittest.mock import MagicMock, patch

import pytest
import requests

from rotkehlchen.api.result import OkResult
from rotkehlchen.api.services.assets import AssetsService
from rotkehlchen.assets.asset import Asset, EvmToken, UnderlyingToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.ethereum.modules.yearn.constants import (
    CPT_YEARN_V1,
    CPT_YEARN_V2,
    CPT_YEARN_V3,
)
from rotkehlchen.chain.ethereum.oracles.onchain import OnchainPriceOracle
from rotkehlchen.chain.evm.decoding.balancer.constants import BALANCER_CACHE_TYPE_MAPPING
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V2, CPT_UNISWAP_V3
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from rotkehlchen.chain.evm.decoding.velodrome.constants import (
    CPT_AERODROME,
    SLIPSTREAM_NFPM_ADDRESSES,
)
from rotkehlchen.chain.evm.types import NodeName, WeightedNode, string_to_evm_address
from rotkehlchen.chain.polygon_pos.constants import POLYGON_POS_POL_HARDFORK
from rotkehlchen.constants import HOUR_IN_SECONDS
from rotkehlchen.constants.assets import (
    A_AAVE,
    A_BTC,
    A_CDAI,
    A_CRV,
    A_DAI,
    A_ETH,
    A_ETH_MATIC,
    A_ETH_POL,
    A_EUR,
    A_LINK,
    A_POL,
    A_USD,
    A_WETH_ARB,
)
from rotkehlchen.constants.misc import NFT_DIRECTIVE, ONE, ZERO
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.resolver import strethaddress_to_identifier
from rotkehlchen.constants.timing import DAY_IN_SECONDS, YEAR_IN_SECONDS
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import ContractReverted, RemoteError, is_json_rpc_revert
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.externalapis.alchemy import Alchemy
from rotkehlchen.externalapis.birdeye import Birdeye
from rotkehlchen.externalapis.coingecko import Coingecko
from rotkehlchen.externalapis.cryptocompare import Cryptocompare
from rotkehlchen.externalapis.defillama import Defillama
from rotkehlchen.externalapis.ecb import ECBRates
from rotkehlchen.externalapis.moralis import Moralis
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import (
    HISTORICAL_PRICE_MISS_PRUNE_INTERVAL_SECONDS,
    HISTORICAL_PRICE_MISS_TTL_SECONDS,
    _prioritize_manual_balances_query,
)
from rotkehlchen.globaldb.utils import set_token_spam_protocol
from rotkehlchen.history.price import HISTORICAL_PRICE_BATCH, HistoricalPriceBatch, PriceHistorian
from rotkehlchen.history.types import (
    DEFAULT_HISTORICAL_PRICE_ORACLES_ORDER,
    HistoricalPrice,
    HistoricalPriceOracle,
)
from rotkehlchen.inquirer import CachedPriceEntry, CurrentPriceOracle, Inquirer
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.tests.utils.ethereum import INFURA_ETH_NODE
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import (
    EVM_TOKEN_KINDS_TYPE,
    ChainID,
    Price,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import timestamp_to_date, timestamp_to_daystart_timestamp, ts_now
from rotkehlchen.utils.mixins.penalizable_oracle import PenalizablePriceOracleMixin
from tools.pnl_diff.prices import FrozenPrices

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.assets.asset import FiatAsset
    from rotkehlchen.globaldb.handler import GlobalDBHandler


mocked_prices = {
    strethaddress_to_identifier('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'): {
        'USD': {
            1742814047: ONE,
            1742829743: ONE,
        },
    },
    strethaddress_to_identifier('0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2'): {
        'USD': {
            1742814047: FVal('2080'),
            1742829743: FVal('2085.21'),
        },
    },
}


@pytest.fixture(name='fake_price_historian')
def fixture_fake_price_historian(
        historical_price_oracles_order,
        inquirer: Inquirer,  # pylint: disable=unused-argument  # initializes pegged assets
):
    # NB: custom fixture for quick unit testing. Do not export.
    # Since this is a singleton and we want it initialized everytime the fixture
    # is called make sure its instance is always starting from scratch
    PriceHistorian._PriceHistorian__instance = None  # type: ignore[attr-defined]
    price_historian = PriceHistorian(
        data_directory=MagicMock(spec=Path),
        cryptocompare=MagicMock(spec=Cryptocompare),
        coingecko=MagicMock(spec=Coingecko),
        defillama=MagicMock(spec=Defillama),
        alchemy=MagicMock(spec=Alchemy),
        moralis=MagicMock(spec=Moralis),
        birdeye=MagicMock(spec=Birdeye),
        onchain=MagicMock(spec=OnchainPriceOracle),
    )
    price_historian.set_oracles_order(historical_price_oracles_order)
    yield price_historian
    PriceHistorian._PriceHistorian__instance = None  # type: ignore[attr-defined]


def test_all_common_methods_implemented():
    """Test all historical price oracles implement the expected methods.
    """
    for oracle in DEFAULT_HISTORICAL_PRICE_ORACLES_ORDER:
        if oracle == HistoricalPriceOracle.COINGECKO:
            instance = Coingecko
        elif oracle == HistoricalPriceOracle.CRYPTOCOMPARE:
            instance = Cryptocompare
        elif oracle == HistoricalPriceOracle.DEFILLAMA:
            instance = Defillama
        elif oracle == HistoricalPriceOracle.ONCHAIN:
            instance = OnchainPriceOracle
        elif oracle == HistoricalPriceOracle.ALCHEMY:
            instance = Alchemy
        else:
            raise AssertionError(
                f'Unexpected historical price oracle: {oracle}. Update this test',
            )

        # Check 'can_query_history' method exists
        assert hasattr(instance, 'can_query_history')
        assert callable(instance.can_query_history)
        # Check 'query_historical_price' method exists
        assert hasattr(instance, 'query_historical_price')
        assert callable(instance.query_historical_price)


def test_set_oracles_custom_order(fake_price_historian):
    price_historian = fake_price_historian

    price_historian.set_oracles_order([HistoricalPriceOracle.COINGECKO])

    assert price_historian._oracles == (HistoricalPriceOracle.COINGECKO,)
    assert price_historian._oracle_instances == [price_historian._coingecko]


def test_fiat_to_fiat(
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """Test the price is returned via exchangerates API when requesting the
    historical price from fiat to fiat.
    """
    price_historian = fake_price_historian
    call_count = 0
    expected_price = Price(FVal('1.25'))
    query_timestamp = Timestamp(1611595466)

    def mock_price_query(
            _cls,
            from_fiat_currency: FiatAsset,
            to_fiat_currency: FiatAsset,
            timestamp: Timestamp,
    ) -> Price | None:
        """
        Mock query for price checking that the assets are the expected and so is
        the timestamp queried.
        """
        nonlocal query_timestamp, expected_price, call_count
        call_count += 1
        assert from_fiat_currency == A_USD
        assert to_fiat_currency == A_GBP
        assert timestamp == query_timestamp
        return expected_price

    with patch('rotkehlchen.history.price.Inquirer.query_historical_fiat_exchange_rates', mock_price_query):  # noqa: E501
        price = price_historian.query_historical_price(
            from_asset=A_USD,
            to_asset=A_GBP,
            timestamp=query_timestamp,
        )

    assert price == expected_price
    assert call_count == 1


def test_token_to_fiat_all_can_query_history_no_price_found_exception(fake_price_historian):
    """Test NoPriceForGivenTimestamp is raised when all the oracles can't query
    the history.
    """
    price_historian = fake_price_historian

    for oracle_instance in price_historian._oracle_instances:
        oracle_instance.can_query_history.return_value = False

    with pytest.raises(NoPriceForGivenTimestamp):
        price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1611595466),
        )
    for oracle_instance in price_historian._oracle_instances:
        assert oracle_instance.can_query_history.call_count == 1
        assert oracle_instance.query_historical_price.call_count == 0


def _oracles_skip_without_reason(price_historian: Any) -> None:
    """Every fake oracle (a mock, hence Any) declines the query, for no reason a later retry
    would get past"""
    oracle_instance: Any
    for oracle_instance in price_historian._oracle_instances:
        oracle_instance.can_query_history.return_value = False
        if isinstance(oracle_instance, PenalizablePriceOracleMixin):
            mock: Any = oracle_instance  # isinstance narrows away the mock's attributes
            mock.skipped_for_penalty.return_value = False
            mock.skipped_for_rate_limit.return_value = False


def test_missing_historical_price_uses_utc_when_local_time_is_unavailable(
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    _oracles_skip_without_reason(fake_price_historian)

    def format_timestamp(ts: Timestamp, formatstr: str, treat_as_local: bool = False) -> str:
        if treat_as_local:
            raise OSError(22, 'Invalid argument')
        return timestamp_to_date(ts=ts, formatstr=formatstr)

    with (
        patch('rotkehlchen.errors.price.timestamp_to_date', side_effect=format_timestamp),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        fake_price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(2),
        )

    assert str(exc_info.value) == (
        'Unable to query a historical price for "BTC" to "USD" at 01/01/1970, 00:00:02 UTC'
    )


@pytest.mark.parametrize('penalized', [True, False])
def test_skipped_penalized_oracle_is_a_remote_error(fake_price_historian, inquirer, penalized):  # pylint: disable=unused-argument
    """An oracle skipped because it is penalized after failures may answer once the penalty
    ends, so the miss is reported as a remote error and not as a day without a price.
    """
    price_historian = fake_price_historian
    _oracles_skip_without_reason(price_historian)
    price_historian._coingecko.skipped_for_penalty.return_value = penalized

    with pytest.raises(NoPriceForGivenTimestamp) as e:
        price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1611595466),
        )

    assert e.value.remote_error is penalized
    assert e.value.rate_limited is False


@pytest.mark.parametrize('timestamp', [Timestamp(1611532800), Timestamp(1611595466)])
def test_penalty_skip_stays_an_outage_when_another_oracle_misses(
        fake_price_historian,
        inquirer,  # pylint: disable=unused-argument
        timestamp,
):
    """Coingecko's miss doesn't settle a penalized defillama, even for an asset defillama prices
    by its coingecko id and at midnight: coingecko reads the midnight snapshot, defillama searches
    a window around the time, so a token that starts trading that day may have a defillama price.
    """
    price_historian = fake_price_historian
    _oracles_skip_without_reason(price_historian)
    price_historian._defillama.skipped_for_penalty.return_value = True
    coingecko = price_historian._coingecko
    coingecko.can_query_history.return_value = True
    coingecko.query_historical_price.side_effect = NoPriceForGivenTimestamp(
        from_asset=A_BTC,
        to_asset=A_USD,
        time=timestamp,
        cacheable_miss=True,
    )

    with pytest.raises(NoPriceForGivenTimestamp) as e:
        price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=timestamp,
        )

    assert e.value.remote_error is True


@pytest.mark.parametrize('historical_price_oracles_order', [(
    HistoricalPriceOracle.COINGECKO,
    HistoricalPriceOracle.CRYPTOCOMPARE,
)])
def test_skipped_rate_limited_oracle_is_a_rate_limit(fake_price_historian, inquirer):  # pylint: disable=unused-argument
    """Cryptocompare skips an uncached query for a while after a rate limit, so the miss is
    reported as a rate limit and not as a day without a price."""
    price_historian = fake_price_historian
    _oracles_skip_without_reason(price_historian)
    price_historian._cryptocompare.skipped_for_rate_limit.return_value = True

    with pytest.raises(NoPriceForGivenTimestamp) as e:
        price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1611595466),
        )

    assert e.value.rate_limited is True


def test_cryptocompare_rate_limit_skip(inquirer: Inquirer) -> None:
    """Cryptocompare says it skipped for a rate limit only right after one, and only for a
    pair it could answer."""
    cryptocompare = inquirer._cryptocompare
    recent = Timestamp(ts_now() - DAY_IN_SECONDS)
    with patch.object(cryptocompare, 'has_api_key', return_value=True):
        cryptocompare.last_rate_limit = ts_now()
        assert cryptocompare.skipped_for_rate_limit(from_asset=A_BTC, to_asset=A_USD, timestamp=recent) is True  # noqa: E501
        cryptocompare.last_rate_limit = 0
        assert cryptocompare.skipped_for_rate_limit(from_asset=A_BTC, to_asset=A_USD, timestamp=recent) is False  # noqa: E501
    with patch.object(cryptocompare, 'has_api_key', return_value=False):
        cryptocompare.last_rate_limit = ts_now()
        assert cryptocompare.skipped_for_rate_limit(from_asset=A_BTC, to_asset=A_USD, timestamp=recent) is False  # noqa: E501


def test_penalty_skip_needs_an_oracle_that_could_answer(
        inquirer: Inquirer,
        globaldb: GlobalDBHandler,
) -> None:
    """A penalty is the reason a query skipped an oracle only when the oracle could otherwise
    have priced it. Otherwise the miss stays a miss and not an outage.
    """
    coingecko, defillama = inquirer._coingecko, inquirer._defillama
    coingecko.penalty_info.penalize()
    defillama.penalty_info.penalize()
    recent = Timestamp(ts_now() - DAY_IN_SECONDS)

    assert coingecko.api_key is None
    assert coingecko.skipped_for_penalty(from_asset=A_BTC, to_asset=A_USD, timestamp=recent) is True  # noqa: E501
    # without an API key coingecko could never answer for a day older than a year
    assert coingecko.skipped_for_penalty(
        from_asset=A_BTC,
        to_asset=A_USD,
        timestamp=Timestamp(ts_now() - 2 * YEAR_IN_SECONDS),
    ) is False

    assert defillama.skipped_for_penalty(from_asset=A_BTC, to_asset=A_USD, timestamp=recent) is True  # noqa: E501
    # an asset no oracle knows has no price to wait for
    assert defillama.skipped_for_penalty(
        from_asset=Asset('NOT-AN-ASSET-ANYWHERE'),
        to_asset=A_USD,
        timestamp=recent,
    ) is False

    # a real token no price list knows: an address-based oracle can't tell whether it has a price
    unlisted = EvmToken.initialize(
        address=string_to_evm_address('0x8A2C5B1f6DE5af2bC7Ba3E0f3a1D7C4e9B6F0A11'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Unlisted receipt',
        symbol='URCPT',
    )
    globaldb.add_asset(unlisted)
    assert defillama.skipped_for_penalty(from_asset=unlisted, to_asset=A_USD, timestamp=recent) is False  # noqa: E501

    # address-based oracles price tokens coingecko does not list, like the packaged Solcex. Once
    # the oracle itself priced one, a penalty skip for it is an outage; another oracle's price
    # says nothing about it
    solcex = Asset('solana/token:AMjzRn1TBQwQfNAjHFeBb7uGbbqbJB7FzXAnGgdFPk6K')
    assert solcex.resolve_to_asset_with_oracles().has_coingecko() is False
    oracles: list[tuple[PenalizablePriceOracleMixin, HistoricalPriceOracle, Asset]] = [
        (defillama, HistoricalPriceOracle.DEFILLAMA, solcex),
        (inquirer._birdeye, HistoricalPriceOracle.BIRDEYE, solcex),
        (inquirer._moralis, HistoricalPriceOracle.MORALIS, unlisted),
        (inquirer._alchemy, HistoricalPriceOracle.ALCHEMY, unlisted),
    ]
    for oracle, _, token in oracles:
        oracle.penalty_info.penalize()
        assert oracle.skipped_for_penalty(from_asset=token, to_asset=A_USD, timestamp=recent) is False  # noqa: E501
    globaldb.add_historical_prices([HistoricalPrice(
        from_asset=token,
        to_asset=A_USD,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1751328000),
        price=Price(FVal('0.01')),
    ) for token in (solcex, unlisted)])
    for oracle, source, token in oracles:
        assert oracle.skipped_for_penalty(from_asset=token, to_asset=A_USD, timestamp=recent) is False  # noqa: E501
        globaldb.add_historical_prices([HistoricalPrice(
            from_asset=token,
            to_asset=A_USD,
            source=source,
            timestamp=Timestamp(1751328000),
            price=Price(FVal('0.01')),
        )])
        assert oracle.skipped_for_penalty(from_asset=token, to_asset=A_USD, timestamp=recent) is True, oracle.name  # noqa: E501
    globaldb.delete_historical_prices(from_asset=unlisted, to_asset=A_USD, source=HistoricalPriceOracle.ALCHEMY)  # noqa: E501

    alchemy = inquirer._alchemy
    alchemy.penalty_info.penalize()
    assert alchemy.skipped_for_penalty(from_asset=A_AAVE, to_asset=A_USD, timestamp=recent) is True
    assert alchemy.skipped_for_penalty(from_asset=unlisted, to_asset=A_USD, timestamp=recent) is False  # noqa: E501
    # alchemy looks up anything that is not an EVM token by symbol, so it claims only the native
    # coins of the chains it covers
    assert alchemy.skipped_for_penalty(from_asset=A_ETH, to_asset=A_USD, timestamp=recent) is True
    assert alchemy.skipped_for_penalty(from_asset=A_BTC, to_asset=A_USD, timestamp=recent) is False


def test_penalty_skip_reads_the_penalty_without_side_effects(inquirer: Inquirer) -> None:
    """Asking whether a skip was due to the penalty must not run the post-penalty probe or
    send a notification, since the query made no request to the oracle."""
    coingecko = inquirer._coingecko
    coingecko.penalty_info.penalize()
    coingecko.penalty_info.last_penalized_ts = Timestamp(0)  # expired, probe still pending
    coingecko.msg_aggregator = MagicMock()
    with patch.object(coingecko, 'probe_availability') as probe:
        assert coingecko.skipped_for_penalty(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(ts_now() - DAY_IN_SECONDS),
        ) is False

    assert probe.call_count == 0
    assert coingecko.msg_aggregator.add_message.call_count == 0
    assert coingecko.penalty_info.probe_pending is True


def test_token_to_fiat_no_price_found_exception(fake_price_historian):
    """Test NoPriceForGivenTimestamp is raised when the all the oracles fail
    requesting the historical price from token to fiat.
    """
    price_historian = fake_price_historian

    for oracle_instance in price_historian._oracle_instances:
        oracle_instance.query_historical_price.side_effect = NoPriceForGivenTimestamp(from_asset=A_BTC, to_asset=A_USD, time=1614556800)  # noqa: E501  # make sure they all fail

    with pytest.raises(NoPriceForGivenTimestamp):
        price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1611595466),
        )
    for oracle_instance in price_historian._oracle_instances:
        assert oracle_instance.query_historical_price.call_count == 1


def test_token_to_fiat_via_second_oracle(fake_price_historian, inquirer):  # pylint: disable=unused-argument
    """Test price is returned via the second oracle when the first oracle fails
    requesting the historical price from token to fiat.
    """
    price_historian = fake_price_historian

    expected_price = Price(FVal('30000'))
    oracle_instances = price_historian._oracle_instances
    oracle_instances[0].query_historical_price.side_effect = PriceQueryUnsupportedAsset('bitcoin')
    oracle_instances[1].query_historical_price.return_value = expected_price

    price = price_historian.query_historical_price(
        from_asset=A_BTC,
        to_asset=A_USD,
        timestamp=Timestamp(1611595466),
    )
    assert price == expected_price
    for oracle_instance in price_historian._oracle_instances[0:2]:
        assert oracle_instance.query_historical_price.call_count == 1


def _oracles_only_price_eth_in_usd(price_historian, eth_usd):
    """Make every oracle answer ETH in USD with `eth_usd` (a price, or an exception to raise)
    and find no price for anything else."""
    def query_historical_price(from_asset, to_asset, timestamp):
        if (from_asset, to_asset) != (A_ETH, A_USD):
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        if isinstance(eth_usd, Exception):
            raise eth_usd
        return eth_usd

    for oracle_instance in price_historian._oracle_instances:
        oracle_instance.query_historical_price.side_effect = query_historical_price


def test_fiat_to_crypto_inverts_crypto_to_fiat_price(fake_price_historian, inquirer):  # pylint: disable=unused-argument
    """Oracles price crypto in fiat but not fiat in crypto, so the price of USD in ETH
    is the inverse of the price of ETH in USD."""
    _oracles_only_price_eth_in_usd(fake_price_historian, Price(FVal('2000')))
    assert fake_price_historian.query_historical_price(
        from_asset=A_USD,
        to_asset=A_ETH,
        timestamp=Timestamp(1611595466),
    ) == Price(FVal('0.0005'))


def test_fiat_to_crypto_without_inverse_price_keeps_rate_limit(fake_price_historian, inquirer):  # pylint: disable=unused-argument
    """When the inverse price can't be found either, the missing price is raised and
    keeps the rate limit hit on the inverse query, so the user is asked to retry."""
    _oracles_only_price_eth_in_usd(fake_price_historian, RemoteError(
        'rate limited',
        cause=FailureCause.NETWORK,
        error_code=HTTPStatus.TOO_MANY_REQUESTS,
    ))
    with pytest.raises(NoPriceForGivenTimestamp) as error:
        fake_price_historian.query_historical_price(
            from_asset=A_USD,
            to_asset=A_ETH,
            timestamp=Timestamp(1611595466),
        )
    assert error.value.rate_limited is True


def test_cached_price_returns_without_oracle_calls(globaldb, fake_price_historian):
    price_historian = fake_price_historian
    globaldb.add_single_historical_price(  # store a manual price in the DB.
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            price=(expected_price := Price(FVal('30000'))),
            timestamp=Timestamp(1611595470),
            source=HistoricalPriceOracle.MANUAL,
        ),
    )
    assert price_historian.query_historical_price(  # query price, should return the manual price
        from_asset=A_BTC,
        to_asset=A_USD,
        timestamp=Timestamp(1611595466),
    ) == expected_price
    for oracle_instance in price_historian._oracle_instances:  # assert no oracles were queried.
        assert oracle_instance.query_historical_price.call_count == 0

    # simulate failure for all external oracles and assert no cached price is returned
    for oracle in price_historian._oracle_instances:
        oracle.query_historical_price.side_effect = PriceQueryUnsupportedAsset('bitcoin')

    with pytest.raises(NoPriceForGivenTimestamp):
        price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1610595466),
        )


def test_disabled_historical_oracle_cache_is_ignored(
        globaldb,
        fake_price_historian,
        inquirer,  # pylint: disable=unused-argument
):
    """Cached values from disabled historical oracles should not be used."""
    price_historian = fake_price_historian
    query_timestamp = Timestamp(1611595466)
    globaldb.add_single_historical_price(
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            price=Price(FVal('30000')),
            timestamp=query_timestamp,
            source=HistoricalPriceOracle.ALCHEMY,
        ),
    )

    # In runtime the oracle order is synced from settings via set_oracles_order.
    # Simulate that by switching active historical oracles to COINGECKO only.
    price_historian.set_oracles_order([HistoricalPriceOracle.COINGECKO])

    for oracle_instance in price_historian._oracle_instances:
        oracle_instance.can_query_history.return_value = False

    with pytest.raises(NoPriceForGivenTimestamp):
        price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=query_timestamp,
        )


def test_daily_oracle_price_reused_for_whole_day(
        globaldb,
        fake_price_historian,
        inquirer,  # pylint: disable=unused-argument
):
    """Prices from daily-granularity oracles (coingecko) are cached at the UTC
    day-start timestamp and reused by any other query in the same UTC day,
    instead of re-querying the remote oracle for every distinct timestamp.
    """
    price_historian = fake_price_historian
    price_historian.set_oracles_order([HistoricalPriceOracle.COINGECKO])
    coingecko = price_historian._oracle_instances[0]
    coingecko.can_query_history.return_value = True
    coingecko.query_historical_price.return_value = (expected_price := Price(FVal('2080')))

    morning_ts = Timestamp(1611567600)  # 25/01/2021 09:00 UTC
    assert price_historian.query_historical_price(
        from_asset=A_BTC,
        to_asset=A_USD,
        timestamp=morning_ts,
    ) == expected_price
    assert coingecko.query_historical_price.call_count == 1
    assert globaldb.get_historical_price(  # the price got stored at the day start
        from_asset=A_BTC,
        to_asset=A_USD,
        timestamp=timestamp_to_daystart_timestamp(morning_ts),
        max_seconds_distance=0,
    ).price == expected_price

    # queries at other times of the same UTC day are served from the cache
    for hours_later in (4, 13):
        assert price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(morning_ts + hours_later * HOUR_IN_SECONDS),
        ) == expected_price
    assert coingecko.query_historical_price.call_count == 1

    # while a query on the next day hits the remote oracle again
    assert price_historian.query_historical_price(
        from_asset=A_BTC,
        to_asset=A_USD,
        timestamp=Timestamp(morning_ts + DAY_IN_SECONDS),
    ) == expected_price
    assert coingecko.query_historical_price.call_count == 2


def test_get_historical_prices(globaldb: GlobalDBHandler) -> None:
    ts1 = Timestamp(1611595470)
    price1, price2, price3, price4 = Price(FVal(30000)), Price(FVal(35000)), Price(FVal(45000)), Price(FVal(77000))  # noqa: E501
    # Add price at timestamp
    globaldb.add_single_historical_price(
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            price=price1,
            timestamp=Timestamp(ts1),
            source=HistoricalPriceOracle.MANUAL,
        ),
    )
    globaldb.add_single_historical_price(
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            price=price2,
            timestamp=Timestamp(ts1 + 3600 * 4),
            source=HistoricalPriceOracle.MANUAL,
        ),
    )
    globaldb.add_single_historical_price(
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            price=price3,
            timestamp=Timestamp(ts1 + DAY_IN_SECONDS + 3600),
            source=HistoricalPriceOracle.MANUAL,
        ),
    )
    globaldb.add_single_historical_price(
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            price=price4,
            timestamp=Timestamp(ts1 + 4 * DAY_IN_SECONDS + 3600),
            source=HistoricalPriceOracle.MANUAL,
        ),
    )

    result = globaldb.get_historical_prices(
        query_data=[
            (A_BTC, A_USD, Timestamp(ts1 - 3600)),
            (A_BTC, A_USD, Timestamp(ts1 + 3600 * 6)),
            (A_BTC, A_USD, Timestamp(ts1 + DAY_IN_SECONDS - 3600 * 2)),
            (A_BTC, A_USD, Timestamp(ts1 + 2 * DAY_IN_SECONDS + 3600 * 4)),
            (A_BTC, A_USD, Timestamp(ts1 + 4 * DAY_IN_SECONDS - 3600)),
        ],
        max_seconds_distance=DAY_IN_SECONDS,
    )
    assert [price1, price2, price3, None, price4] == [x.price if x is not None else None for x in result]  # noqa: E501

    # check that we prioritize the manual price
    globaldb.add_single_historical_price(
        HistoricalPrice(
            from_asset=A_AAVE,
            to_asset=A_USD,
            price=Price(ONE),
            timestamp=Timestamp(ts1),
            source=HistoricalPriceOracle.COINGECKO,
        ),
    )
    globaldb.add_single_historical_price(
        HistoricalPrice(
            from_asset=A_AAVE,
            to_asset=A_USD,
            price=Price(FVal(3)),
            timestamp=Timestamp(ts1),
            source=HistoricalPriceOracle.MANUAL,
        ),
    )
    single_price = globaldb.get_historical_price(
        from_asset=A_AAVE,
        to_asset=A_USD,
        timestamp=Timestamp(ts1),
        max_seconds_distance=DAY_IN_SECONDS,
    )
    batch_result = globaldb.get_historical_prices(
        query_data=[(A_AAVE, A_USD, Timestamp(ts1))],
        max_seconds_distance=DAY_IN_SECONDS,
    )
    assert single_price is not None
    assert batch_result[0] is not None
    assert single_price.price == batch_result[0].price == FVal(3)
    assert batch_result[0].source == HistoricalPriceOracle.MANUAL

    # check that source filtering in batch lookup returns only the requested source
    source_filtered_result = globaldb.get_historical_prices(
        query_data=[(A_AAVE, A_USD, Timestamp(ts1))],
        max_seconds_distance=DAY_IN_SECONDS,
        source=HistoricalPriceOracle.COINGECKO,
    )
    assert source_filtered_result[0] is not None
    assert source_filtered_result[0].price == ONE
    assert source_filtered_result[0].source == HistoricalPriceOracle.COINGECKO

    missing_source_result = globaldb.get_historical_prices(
        query_data=[(A_AAVE, A_USD, Timestamp(ts1))],
        max_seconds_distance=DAY_IN_SECONDS,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
    )
    assert missing_source_result == [None]


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_oracle_instance_caches_price(price_historian):
    """Test that an oracle saves the historical price after a successful price query"""
    expected_price, expected_timestamp = Price(FVal('100')), Timestamp(1611595466)
    for oracle_instance in price_historian._oracle_instances:
        oracle_instance.query_historical_price = MagicMock(return_value=expected_price)

    with (
        patch('rotkehlchen.history.price.GlobalDBHandler.get_historical_price', return_value=None),
        patch('rotkehlchen.history.price.GlobalDBHandler.add_historical_prices') as mock_add,
    ):
        result = price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=expected_timestamp,
        )
        assert result == expected_price
        mock_add.assert_called_with([HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            source=HistoricalPriceOracle.DEFILLAMA,
            timestamp=expected_timestamp,
            price=expected_price,
        )])


def test_price_priority_order():
    """Test to ensure that we detect changes on the constant value returned"""
    order_clause, order_bindings = _prioritize_manual_balances_query()
    assert order_clause.startswith(' ORDER BY ABS(timestamp - ?),')
    assert order_bindings == []

    # With explicit sources, closeness is still first and source order is tie-breaker
    sources = (
        HistoricalPriceOracle.CRYPTOCOMPARE,
        HistoricalPriceOracle.COINGECKO,
        HistoricalPriceOracle.DEFILLAMA,
    )
    order_clause, order_bindings = _prioritize_manual_balances_query(sources=sources)
    assert order_clause.startswith(' ORDER BY ABS(timestamp - ?),')
    assert order_bindings[0] == HistoricalPriceOracle.MANUAL.serialize_for_db()
    assert HistoricalPriceOracle.CRYPTOCOMPARE.serialize_for_db() in order_bindings
    assert HistoricalPriceOracle.COINGECKO.serialize_for_db() in order_bindings
    assert HistoricalPriceOracle.DEFILLAMA.serialize_for_db() in order_bindings


def test_price_priority_distance_then_source(globaldb: GlobalDBHandler) -> None:
    """Prefer closest timestamp across oracles (cryptocompare over manual/defillama),
    then use source priority as tie-breaker (manual over cryptocompare)."""
    query_timestamp = Timestamp(100)
    max_seconds_distance = 20
    sources = (
        HistoricalPriceOracle.MANUAL,
        HistoricalPriceOracle.CRYPTOCOMPARE,
        HistoricalPriceOracle.DEFILLAMA,
    )

    # Closest timestamp wins even if another source has higher source priority.
    # Here cryptocompare is preferred over manual and defillama because it is closer.
    globaldb.add_historical_prices([
        HistoricalPrice(
            from_asset=A_LINK,
            to_asset=A_GBP,
            source=HistoricalPriceOracle.MANUAL,
            timestamp=Timestamp(90),
            price=Price(ONE),
        ),
        HistoricalPrice(
            from_asset=A_LINK,
            to_asset=A_GBP,
            source=HistoricalPriceOracle.CRYPTOCOMPARE,
            timestamp=Timestamp(99),
            price=Price(FVal('2')),
        ),
        HistoricalPrice(
            from_asset=A_LINK,
            to_asset=A_GBP,
            source=HistoricalPriceOracle.DEFILLAMA,
            timestamp=Timestamp(110),
            price=Price(FVal('5')),
        ),
    ])
    result = globaldb.get_historical_price(
        from_asset=A_LINK,
        to_asset=A_GBP,
        timestamp=query_timestamp,
        max_seconds_distance=max_seconds_distance,
        sources=sources,
    )
    assert result is not None
    assert result.source == HistoricalPriceOracle.CRYPTOCOMPARE
    assert result.timestamp == Timestamp(99)

    # If distance is tied, source priority picks manual first.
    globaldb.add_historical_prices([
        HistoricalPrice(
            from_asset=A_AAVE,
            to_asset=A_GBP,
            source=HistoricalPriceOracle.MANUAL,
            timestamp=Timestamp(101),
            price=Price(FVal('3')),
        ),
        HistoricalPrice(
            from_asset=A_AAVE,
            to_asset=A_GBP,
            source=HistoricalPriceOracle.CRYPTOCOMPARE,
            timestamp=Timestamp(99),
            price=Price(FVal('4')),
        ),
    ])
    result = globaldb.get_historical_price(
        from_asset=A_AAVE,
        to_asset=A_GBP,
        timestamp=query_timestamp,
        max_seconds_distance=max_seconds_distance,
        sources=sources,
    )
    assert result is not None
    assert result.source == HistoricalPriceOracle.MANUAL
    assert result.timestamp == Timestamp(101)


@pytest.mark.vcr(filter_query_parameters=['apikey', 'api_key'])
@pytest.mark.parametrize('mocked_price_queries', [mocked_prices])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(INFURA_ETH_NODE,)])
def test_uniswap_v2_position_price_query(price_historian: PriceHistorian):
    price = price_historian.query_uniswap_position_price(
        pool_token=EvmToken.initialize(
            address=string_to_evm_address('0xB4e16d0168e52d35CaCD2c6185b44281Ec28C9Dc'),
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC20,
            protocol=CPT_UNISWAP_V2,
            decimals=18,
        ),
        pool_token_amount=FVal('0.015374510179577256'),
        to_asset=A_USD,
        timestamp=Timestamp(1742814047),
    )

    assert price is not None
    assert price.is_close('3606838.214124')


@pytest.mark.vcr(match_on=['etherscan_matcher', 'rpc_body_matcher'])
@pytest.mark.parametrize('mocked_price_queries', [mocked_prices])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(WeightedNode(
    node_info=NodeName(
        name='dRPC',
        endpoint='https://eth.drpc.org',
        owned=True,
        blockchain=SupportedBlockchain.ETHEREUM,
    ),
    active=True,
    weight=ONE,
),)])
def test_uniswap_v3_position_price_query(price_historian: PriceHistorian):
    price = price_historian.query_uniswap_position_price(
        pool_token=EvmToken.initialize(
            address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC721,
            protocol=CPT_UNISWAP_V3,
            collectible_id='953465',
        ),
        pool_token_amount=ZERO,
        to_asset=A_USD,
        timestamp=Timestamp(1742829743),
    )

    assert price is not None
    assert price.is_close('91.901195')


@pytest.mark.vcr(filter_query_parameters=['apikey', 'api_key'])
@pytest.mark.parametrize('mocked_price_queries', [mocked_prices])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [
    (INFURA_ETH_NODE,),  # an archive node, whose revert Blockscout confirms
    (),  # no archive node, so only Blockscout can execute the call at a past block
])
def test_uniswap_v3_burned_position_price_query(price_historian: PriceHistorian) -> None:
    """The NFT manager reverts with "Invalid token ID" on a burned position. The revert,
    as a node or Blockscout reports it, must be read as one, so the position is worth zero
    instead of being retried or left unpriced."""
    blockscout_reverts: list[bool] = []

    def record_revert_check(error: Any) -> bool:
        blockscout_reverts.append(result := is_json_rpc_revert(error))
        return result

    with patch('rotkehlchen.externalapis.blockscout.is_json_rpc_revert', side_effect=record_revert_check):  # noqa: E501
        assert price_historian.query_uniswap_position_price(
            pool_token=EvmToken.initialize(
                address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
                chain_id=ChainID.ETHEREUM,
                token_kind=TokenKind.ERC721,
                protocol=CPT_UNISWAP_V3,
                collectible_id='400035',  # burned before this timestamp
            ),
            pool_token_amount=ONE,
            to_asset=A_USD,
            timestamp=Timestamp(1742829743),
        ) == ZERO_PRICE

    assert blockscout_reverts == [True]


@pytest.mark.vcr(filter_query_parameters=['api_key'])
@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_matic_pol_hardforked_price(price_historian: PriceHistorian) -> None:
    """Test that pol/matic tokens all get proper prices before/after the hardfork."""
    for timestamp, expected_price in (
            (Timestamp(POLYGON_POS_POL_HARDFORK - 1000000), '0.543'),
            (Timestamp(POLYGON_POS_POL_HARDFORK + 1000000), '0.381'),
    ):
        for asset in (A_POL, A_ETH_POL, A_ETH_MATIC):
            assert price_historian.query_historical_price(
                from_asset=asset,
                to_asset=A_USD,
                timestamp=timestamp,
            ).is_close(expected_price, max_diff='0.003')


def test_historical_price_underlying_tokens(
        globaldb: GlobalDBHandler,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """Test that querying a historical price for a token with underlying tokens
    resolves the price from the underlying tokens weighted by their proportions."""
    aave_weight, link_weight, crv_weight = FVal('0.6'), FVal('0.2'), FVal('0.2')
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    token = EvmToken.initialize(
        address=address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Test',
        symbol='YAB',
        underlying_tokens=[
            UnderlyingToken(address=A_AAVE.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=aave_weight),  # noqa: E501
            UnderlyingToken(address=A_LINK.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=link_weight),  # noqa: E501
            UnderlyingToken(address=A_CRV.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=crv_weight),  # noqa: E501
        ],
    )
    globaldb.add_asset(token)

    query_timestamp = Timestamp(1710719119)
    # Add manual historical prices for each underlying token
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_AAVE, to_asset=A_USD, price=Price(FVal('100')),
        timestamp=query_timestamp, source=HistoricalPriceOracle.MANUAL,
    ))
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_LINK, to_asset=A_USD, price=Price(FVal('25')),
        timestamp=query_timestamp, source=HistoricalPriceOracle.MANUAL,
    ))
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_CRV, to_asset=A_USD, price=Price(FVal('10')),
        timestamp=query_timestamp, source=HistoricalPriceOracle.MANUAL,
    ))

    # expected = 100*0.6 + 25*0.2 + 10*0.2 = 60 + 5 + 2 = 67
    price = PriceHistorian.get_price_for_special_asset(
        from_asset=token,
        to_asset=A_USD,
        timestamp=query_timestamp,
        max_seconds_distance=3600,
    )
    assert price == Price(FVal('67'))

    # The next day is missing LINK. Its previous price is in range but must not be used.
    day = timestamp_to_daystart_timestamp(query_timestamp)
    next_day = Timestamp(day + DAY_IN_SECONDS)
    globaldb.add_historical_prices([
        HistoricalPrice(asset, A_USD, HistoricalPriceOracle.MANUAL, next_day, Price(ONE))
        for asset in (A_AAVE, A_CRV)
    ])
    assert PriceHistorian.get_cached_daily_prices(
        assets_timestamp=[(token, day), (token, next_day)],
        target_asset=A_USD,
        max_seconds_distance=DAY_IN_SECONDS,
    ) == {(token, day): Price(FVal('67'))}


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('unflag', [False, True])
@pytest.mark.parametrize('direct_quote', [False, True])
def test_compound_latest_then_historical_price(
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        tmp_path: Path,
        unflag: bool,
        direct_quote: bool,
) -> None:
    """A price refresh must never store the underlying unit price as the share price."""
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT OR REPLACE INTO underlying_tokens_list'
            '(identifier, weight, parent_token_entry) VALUES(?, ?, ?)',
            (A_DAI.identifier, '1', A_CDAI.identifier),
        )
        if unflag:
            set_token_spam_protocol(cursor, A_CDAI.resolve_to_evm_token(), True)
            set_token_spam_protocol(cursor, A_CDAI.resolve_to_evm_token(), False)

    AssetResolver.clean_memory_cache(identifier=A_CDAI.identifier)
    token = A_CDAI.resolve_to_evm_token()
    assert token.protocol == (None if unflag else CPT_COMPOUND)
    globaldb.add_single_historical_price(HistoricalPrice(
        token, A_USD, HistoricalPriceOracle.MANUAL, Timestamp((now := ts_now()) - 60),
        (previous := Price(FVal('0.02'))),
    ))
    globaldb.add_single_historical_price(HistoricalPrice(
        A_DAI, A_USD, HistoricalPriceOracle.MANUAL, now, Price(ONE),
    ))
    Inquirer.set_cached_price(
        cache_key=(A_DAI, A_USD),
        cached_price=CachedPriceEntry(Price(ONE), now, CurrentPriceOracle.COINGECKO),
    )
    assert fake_price_historian.query_historical_price(token, A_USD, now) == previous
    latest = Price(FVal('0.021')) if direct_quote else ZERO_PRICE
    with (
        patch('rotkehlchen.api.services.assets.ts_now', return_value=now),
        patch.object(Inquirer, '_query_oracle_instances', return_value={
            token: (latest, CurrentPriceOracle.COINGECKO),
        }) as query,
    ):
        result = AssetsService(MagicMock()).get_current_assets_price(
            assets=[token], target_asset=A_USD, ignore_cache=False,
        )
        assert isinstance(result, OkResult)
        assert result.result['assets'][token][0] == latest
        query.assert_called_once()

    expected = latest if direct_quote else previous
    assert fake_price_historian.query_historical_price(token, A_USD, now) == expected
    assert FrozenPrices(tmp_path / 'prices.json').query_historical_price(
        token, A_USD, now,
    ) == expected


@pytest.mark.parametrize('protocol', [
    *BALANCER_CACHE_TYPE_MAPPING, CPT_COMPOUND, CPT_YEARN_V1, CPT_YEARN_V2, CPT_YEARN_V3,
])
def test_historical_share_price_ignores_underlying_weights(
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        protocol: str,
) -> None:
    token = EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='LP',
        symbol='BPT',
        protocol=protocol,
        underlying_tokens=[UnderlyingToken(
            address=A_AAVE.resolve_to_evm_token().evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    globaldb.add_asset(token)
    for asset, price in ((A_AAVE, Price(FVal(100))), (token, Price(FVal(10)))):
        globaldb.add_single_historical_price(HistoricalPrice(
            from_asset=asset,
            to_asset=A_USD,
            price=price,
            timestamp=(timestamp := Timestamp(1710719119)),
            source=HistoricalPriceOracle.DEFILLAMA,
        ))
    assert fake_price_historian.query_historical_price(token, A_USD, timestamp) == FVal(10)

    _oracles_skip_without_reason(fake_price_historian)
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_AAVE, to_asset=A_USD, price=Price(FVal(100)),
        timestamp=(later := Timestamp(timestamp + DAY_IN_SECONDS)),
        source=HistoricalPriceOracle.MANUAL,
    ))
    assert PriceHistorian.get_cached_daily_prices(
        assets_timestamp=[(token, timestamp), (token, later)],
        target_asset=A_USD,
        max_seconds_distance=DAY_IN_SECONDS,
    ) == {(token, timestamp): Price(FVal(10))}
    with pytest.raises(NoPriceForGivenTimestamp):
        fake_price_historian.query_historical_price(token, A_USD, later)

    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=token, to_asset=A_USD, price=Price(FVal(12)), timestamp=later,
        source=HistoricalPriceOracle.MANUAL,
    ))
    assert fake_price_historian.query_historical_price(token, A_USD, later) == FVal(12)


def test_historical_price_underlying_tokens_unpriced_when_a_leg_is_missing(
        globaldb: GlobalDBHandler,
) -> None:
    """Regression test: a token valued from its underlying tokens must be reported as
    unpriced when any underlying leg has no historical price, instead of returning a
    too-low partial sum that the user would mistake for the real value."""
    aave_weight, link_weight, crv_weight = FVal('0.6'), FVal('0.2'), FVal('0.2')
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    token = EvmToken.initialize(
        address=address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Test',
        symbol='YAB',
        underlying_tokens=[
            UnderlyingToken(address=A_AAVE.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=aave_weight),  # noqa: E501
            UnderlyingToken(address=A_LINK.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=link_weight),  # noqa: E501
            UnderlyingToken(address=A_CRV.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=crv_weight),  # noqa: E501
        ],
    )
    globaldb.add_asset(token)

    # add historical prices for every underlying token except A_LINK, which stays unpriced
    query_timestamp = Timestamp(1710719119)
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_AAVE, to_asset=A_USD, price=Price(FVal('100')),
        timestamp=query_timestamp, source=HistoricalPriceOracle.MANUAL,
    ))
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_CRV, to_asset=A_USD, price=Price(FVal('10')),
        timestamp=query_timestamp, source=HistoricalPriceOracle.MANUAL,
    ))

    # before the fix this returned the partial sum 100*0.6 + 10*0.2 = 62
    price = PriceHistorian.get_price_for_special_asset(
        from_asset=token,
        to_asset=A_USD,
        timestamp=query_timestamp,
        max_seconds_distance=3600,
    )
    assert price is None


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize(('source', 'quote', 'daily', 'batch_dai'), [
    (HistoricalPriceOracle.COINGECKO, A_EUR, True, False),
    (HistoricalPriceOracle.ONCHAIN, A_EUR, False, True),  # disabled source
    (HistoricalPriceOracle.COINGECKO, A_USD, False, True),
    (HistoricalPriceOracle.DEFILLAMA, A_USD, False, False),
])
def test_defillama_batch_cache_selection(
        price_historian: PriceHistorian,
        globaldb: GlobalDBHandler,
        source: HistoricalPriceOracle,
        quote: Asset,
        daily: bool,
        batch_dai: bool,
) -> None:
    """Only omit a quote when the historian can actually reuse it for the target currency."""
    price_historian.set_oracles_order([
        HistoricalPriceOracle.DEFILLAMA, HistoricalPriceOracle.COINGECKO,
    ])
    ts = Timestamp(1700823618)
    globaldb.add_historical_prices([
        HistoricalPrice(
            from_asset=A_DAI, to_asset=quote, price=Price(FVal(2)), source=source,
            timestamp=timestamp_to_daystart_timestamp(ts) if daily else ts,
        ),
        HistoricalPrice(
            from_asset=A_USD, to_asset=A_EUR, price=Price(FVal('0.8')),
            timestamp=ts, source=HistoricalPriceOracle.MANUAL,
        ),
    ])
    with (
        HISTORICAL_PRICE_BATCH.set(HistoricalPriceBatch(ts, A_EUR, {A_ETH, A_DAI})),
        patch.object(price_historian._defillama, '_query', return_value={'coins': {
            'coingecko:ethereum': {'price': '2000'},
            'coingecko:dai': {'price': '1'},
        }}) as query,
    ):
        assert price_historian.query_historical_price(A_ETH, A_EUR, ts) == 1600
        expected = FVal('0.8') if batch_dai else FVal('1.6') if quote == A_USD else FVal(2)
        assert price_historian.query_historical_price(A_DAI, A_EUR, ts) == expected

    coins = 'coingecko:ethereum,coingecko:dai' if batch_dai else 'coingecko:ethereum'
    query.assert_called_once_with(module='prices', subpath=f'historical/{ts}/{coins}')


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_defillama_batch_chunking_and_timestamps(price_historian: PriceHistorian) -> None:
    """Only request another chunk on demand, and never reuse it for another second."""
    price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    ts = Timestamp(1700823618)
    later = Timestamp(ts + HOUR_IN_SECONDS + 1)
    batch = HistoricalPriceBatch(ts, A_USD, {A_ETH, A_BTC, A_DAI, A_LINK})
    with (
        HISTORICAL_PRICE_BATCH.set(batch),
        patch('rotkehlchen.externalapis.defillama.DEFILLAMA_CHUNK_SIZE', 2),
        patch.object(price_historian._defillama, '_query', side_effect=[
            {'coins': {'coingecko:ethereum': {'price': '2000'}, 'coingecko:bitcoin': {'price': '40000'}}},  # noqa: E501
            {'coins': {'coingecko:dai': {'price': '1'}, 'coingecko:chainlink': {'price': '14'}}},
            {'coins': {'coingecko:chainlink': {'price': '15'}}},
        ]) as query,
    ):
        assert price_historian.query_historical_price(A_ETH, A_USD, ts) == 2000
        assert price_historian.query_historical_price(A_BTC, A_USD, ts) == 40000
        assert query.call_count == 1
        assert price_historian.query_historical_price(A_DAI, A_USD, ts) == 1
        assert price_historian.query_historical_price(A_LINK, A_USD, later) == 15
        assert price_historian.query_historical_price(A_LINK, A_USD, ts) == 14

    assert [call.kwargs['subpath'] for call in query.call_args_list] == [
        f'historical/{ts}/coingecko:ethereum,coingecko:bitcoin',
        f'historical/{ts}/coingecko:dai,coingecko:chainlink',
        f'historical/{later}/coingecko:chainlink',
    ]


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_defillama_batch_fallback_per_coin(
        price_historian: PriceHistorian,
        globaldb: GlobalDBHandler,
) -> None:
    """A missing coin falls back individually. Collection aliases share their main quote
    and a speculative response must not be persisted before the asset is requested.
    """
    price_historian.set_oracles_order([
        HistoricalPriceOracle.DEFILLAMA, HistoricalPriceOracle.COINGECKO,
    ])
    ts = Timestamp(1700823618)
    globaldb.add_historical_price_misses(
        from_asset=A_BTC, misses=[(HistoricalPriceOracle.DEFILLAMA, ts)],
    )
    batch = HistoricalPriceBatch(ts, A_USD, {A_WETH_ARB, A_ETH, A_DAI, A_BTC})
    with (
        HISTORICAL_PRICE_BATCH.set(batch),
        patch.object(price_historian._defillama, '_query', side_effect=[
            {'coins': {'coingecko:ethereum': {'price': '2000'}}},
            {'coins': {'coingecko:dai': {'timestamp': int(ts) - 1}}},
        ]) as query,
        patch.object(price_historian._coingecko, 'can_query_history', return_value=True),
        patch.object(
            price_historian._coingecko, 'query_historical_price', return_value=Price(ONE),
        ) as fallback,
    ):
        assert price_historian.query_historical_price(A_DAI, A_USD, ts) == ONE
        assert globaldb.get_historical_price(A_ETH, A_USD, ts, 0) is None
        assert price_historian.query_historical_price(A_WETH_ARB, A_USD, ts) == 2000

    assert [call.kwargs['subpath'] for call in query.call_args_list] == [
        f'historical/{ts}/coingecko:dai,coingecko:ethereum', 'first/coingecko:dai',
    ]
    fallback.assert_called_once_with(from_asset=A_DAI, to_asset=A_USD, timestamp=ts)


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('cause', [FailureCause.REMOTE_REJECTED, FailureCause.RATE_LIMITED])
def test_defillama_batch_failure(price_historian: PriceHistorian, cause: FailureCause) -> None:
    """Retry a rejected batch individually, but preserve rate limits for the caller."""
    price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    ts = Timestamp(1700823618)
    with (
        HISTORICAL_PRICE_BATCH.set(HistoricalPriceBatch(ts, A_USD, {A_ETH, A_DAI})),
        patch.object(price_historian._defillama, '_query', side_effect=[
            RemoteError('Batch failed', cause=cause),
            {'coins': {'coingecko:ethereum': {'price': '2000'}}},
        ]) as query,
    ):
        if cause == FailureCause.RATE_LIMITED:
            with pytest.raises(NoPriceForGivenTimestamp) as exc_info:
                price_historian.query_historical_price(A_ETH, A_USD, ts)
            assert exc_info.value.rate_limited is True
            assert query.call_count == 1
        else:
            assert price_historian.query_historical_price(A_ETH, A_USD, ts) == 2000
            assert query.call_count == 2
            assert query.call_args.kwargs['subpath'] == f'historical/{ts}/coingecko:ethereum'

    assert query.call_args_list[0].kwargs['subpath'] == (
        f'historical/{ts}/coingecko:ethereum,coingecko:dai'
    )


def test_historical_price_collection_member_uses_main_asset(
        globaldb: GlobalDBHandler,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """Test that a non-main collection member is priced as the collection's main asset.

    WETH on arbitrum is in the same collection as ETH, but its own cryptocompare mapping
    points at the thin WETH ticker instead of ETH, so prices cached against the token
    itself can be wildly off. Regression test: the main asset's price must win.
    """
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_ETH, to_asset=A_USD, price=Price(FVal('2561.88')),
        timestamp=(query_timestamp := Timestamp(1726869600)),
        source=HistoricalPriceOracle.MANUAL,
    ))
    globaldb.add_single_historical_price(HistoricalPrice(  # the bad price seen in the wild
        from_asset=A_WETH_ARB, to_asset=A_USD, price=Price(FVal('1013.49')),
        timestamp=query_timestamp, source=HistoricalPriceOracle.CRYPTOCOMPARE,
    ))

    assert PriceHistorian.get_price_for_special_asset(
        from_asset=A_WETH_ARB,
        to_asset=A_USD,
        timestamp=query_timestamp,
        max_seconds_distance=HOUR_IN_SECONDS,
    ) == Price(FVal('2561.88'))


def test_historical_price_collection_main_asset_is_not_redirected_to_itself(
        globaldb: GlobalDBHandler,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """Test that the main asset of a collection is not redirected to itself.

    get_collection_main_asset returns the main asset for every member, the main asset
    included, so an unguarded redirect would make ETH query its own price through here
    and recurse endlessly once a cache miss escalates to a remote query.
    """
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_ETH, to_asset=A_USD, price=Price(FVal('2561.88')),
        timestamp=(query_timestamp := Timestamp(1726869600)),
        source=HistoricalPriceOracle.MANUAL,
    ))
    assert PriceHistorian.get_price_for_special_asset(  # ETH needs no special handling,
        from_asset=A_ETH,  # so this must decline instead of resolving its own price
        to_asset=A_USD,
        timestamp=query_timestamp,
        max_seconds_distance=HOUR_IN_SECONDS,
    ) is None


def _make_miss(
        from_asset: Asset,
        timestamp: Timestamp,
        to_asset: Asset = A_USD,
        *,
        cacheable_miss: bool = True,
        rate_limited: bool = False,
) -> NoPriceForGivenTimestamp:
    return NoPriceForGivenTimestamp(
        from_asset=from_asset,
        to_asset=to_asset,
        time=timestamp,
        rate_limited=rate_limited,
        cacheable_miss=cacheable_miss,
    )


def test_historical_price_misses_caching_granularity_and_flushing(
        globaldb: GlobalDBHandler,
        fake_price_historian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
):
    """Confirmed misses are cached at the exact timestamp (point-in-time) and UTC-day (daily)
    granularity, so a later timestamp within the same hour retries point-in-time oracles, and
    flushed selectively when a later oracle succeeds (point-in-time misses skipped; daily
    misses persisted).
    """
    fake_price_historian.set_oracles_order([
        HistoricalPriceOracle.DEFILLAMA,
        HistoricalPriceOracle.COINGECKO,
    ])
    defillama, coingecko = fake_price_historian._oracle_instances
    defillama.can_query_history.return_value = True
    coingecko.can_query_history.return_value = True

    morning_ts = Timestamp(1611565242)  # 25/01/2021 09:00:42 UTC
    daystart_ts = timestamp_to_daystart_timestamp(morning_ts)
    defillama.query_historical_price.side_effect = _make_miss(A_BTC, morning_ts)
    coingecko.query_historical_price.side_effect = _make_miss(A_BTC, morning_ts)

    with pytest.raises(NoPriceForGivenTimestamp) as exc_info:
        fake_price_historian.query_historical_price(A_BTC, A_USD, morning_ts)
    assert exc_info.value.rate_limited is False
    assert defillama.query_historical_price.call_count == 1
    assert coingecko.query_historical_price.call_count == 1
    assert globaldb.get_historical_price_misses(A_BTC, (morning_ts, daystart_ts)) == {
        (HistoricalPriceOracle.DEFILLAMA, morning_ts),
        (HistoricalPriceOracle.COINGECKO, daystart_ts),
    }

    # The exact same timestamp reuses both misses
    with pytest.raises(NoPriceForGivenTimestamp):
        fake_price_historian.query_historical_price(A_BTC, A_USD, morning_ts)
    assert defillama.query_historical_price.call_count == 1
    assert coingecko.query_historical_price.call_count == 1

    # A later timestamp in the same UTC hour retries DefiLlama (the token may have started
    # trading since) while still skipping the daily CoinGecko miss
    defillama.query_historical_price.side_effect = None
    defillama.query_historical_price.return_value = (btc_price := Price(FVal('32000')))
    assert fake_price_historian.query_historical_price(
        A_BTC, A_USD, Timestamp(morning_ts + 600),
    ) == btc_price
    assert defillama.query_historical_price.call_count == 2
    assert coingecko.query_historical_price.call_count == 1

    # Point-in-time miss is NOT flushed when a later oracle succeeds
    defillama.query_historical_price.side_effect = _make_miss(A_LINK, morning_ts)
    coingecko.query_historical_price.side_effect = None
    coingecko.query_historical_price.return_value = (link_price := Price(FVal('25')))
    assert fake_price_historian.query_historical_price(A_LINK, A_USD, morning_ts) == link_price
    assert globaldb.get_historical_price_misses(A_LINK, (morning_ts, daystart_ts)) == set()

    # Daily-granularity miss IS flushed when a later point-in-time oracle succeeds, so a
    # later query on the same UTC day skips the daily oracle
    fake_price_historian.set_oracles_order([
        HistoricalPriceOracle.COINGECKO,
        HistoricalPriceOracle.DEFILLAMA,
    ])
    coingecko, defillama = fake_price_historian._oracle_instances
    coingecko.query_historical_price.reset_mock()
    defillama.query_historical_price.reset_mock()
    coingecko.query_historical_price.side_effect = _make_miss(A_ETH, morning_ts)
    defillama.query_historical_price.side_effect = None
    defillama.query_historical_price.return_value = (eth_price := Price(FVal('1400')))

    assert fake_price_historian.query_historical_price(A_ETH, A_USD, morning_ts) == eth_price
    assert globaldb.get_historical_price_misses(A_ETH, (morning_ts, daystart_ts)) == {
        (HistoricalPriceOracle.COINGECKO, daystart_ts),
    }
    later_ts = Timestamp(morning_ts + 3 * HOUR_IN_SECONDS)
    assert fake_price_historian.query_historical_price(A_ETH, A_USD, later_ts) == eth_price
    assert coingecko.query_historical_price.call_count == 1
    assert defillama.query_historical_price.call_count == 2


def test_historical_price_misses_selective_recording_recency_and_ttl(
        globaldb: GlobalDBHandler,
        fake_price_historian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
):
    """Only definitive remote misses for old-enough timestamps are recorded; rate limits,
    can_query_history skips, local unsupported-asset errors, intermediate conversion misses,
    and recent/current-day timestamps are not cached, and expired misses are retried/refreshed.
    """
    fake_price_historian.set_oracles_order([
        HistoricalPriceOracle.DEFILLAMA,
        HistoricalPriceOracle.COINGECKO,
        HistoricalPriceOracle.ONCHAIN,
        HistoricalPriceOracle.ALCHEMY,
        HistoricalPriceOracle.MORALIS,
    ])
    defillama, coingecko, onchain, alchemy, moralis = (
        fake_price_historian._oracle_instances
    )
    ts = Timestamp(1611595466)
    daystart_ts = timestamp_to_daystart_timestamp(ts)

    for oracle in (defillama, onchain, alchemy, moralis):
        oracle.can_query_history.return_value = True
    coingecko.can_query_history.return_value = False

    defillama.query_historical_price.side_effect = _make_miss(A_BTC, ts, A_GBP)
    onchain.query_historical_price.side_effect = _make_miss(A_USD, ts, A_GBP)
    alchemy.query_historical_price.side_effect = _make_miss(A_BTC, ts, A_GBP, rate_limited=True)
    moralis.query_historical_price.side_effect = PriceQueryUnsupportedAsset(A_BTC.identifier)

    with pytest.raises(NoPriceForGivenTimestamp) as exc_info:
        fake_price_historian.query_historical_price(A_BTC, A_GBP, ts)
    assert exc_info.value.rate_limited is True
    assert globaldb.get_historical_price_misses(A_BTC, (ts, daystart_ts)) == {
        (HistoricalPriceOracle.DEFILLAMA, ts),
    }

    # On retry, DefiLlama is skipped while previously uncached oracles are tried
    coingecko.can_query_history.return_value = True
    coingecko.query_historical_price.return_value = (gbp_price := Price(FVal('22000')))
    assert fake_price_historian.query_historical_price(A_BTC, A_GBP, ts) == gbp_price
    assert defillama.query_historical_price.call_count == 1
    assert coingecko.query_historical_price.call_count == 1

    # Recent / today's UTC day misses are never cached
    fake_price_historian.set_oracles_order([
        HistoricalPriceOracle.DEFILLAMA,
        HistoricalPriceOracle.COINGECKO,
    ])
    defillama, coingecko = fake_price_historian._oracle_instances
    now = ts_now()
    recent_ts = Timestamp(now - 600)
    recent_day = timestamp_to_daystart_timestamp(recent_ts)
    defillama.query_historical_price.side_effect = _make_miss(A_BTC, recent_ts)
    coingecko.query_historical_price.side_effect = _make_miss(A_BTC, recent_ts)
    with pytest.raises(NoPriceForGivenTimestamp):
        fake_price_historian.query_historical_price(A_BTC, A_USD, recent_ts)
    assert globaldb.get_historical_price_misses(A_BTC, (recent_ts, recent_day)) == set()

    # Expired misses (checked_at older than TTL) are ignored on read and refreshed on re-miss
    old_ts = Timestamp(1611565200)
    old_day = timestamp_to_daystart_timestamp(old_ts)
    globaldb.add_historical_price_misses(
        from_asset=A_BTC,
        misses=[(HistoricalPriceOracle.DEFILLAMA, old_ts)],
        checked_at=Timestamp(now - HISTORICAL_PRICE_MISS_TTL_SECONDS - 60),
    )
    assert globaldb.get_historical_price_misses(A_BTC, (old_ts,)) == set()

    defillama.query_historical_price.reset_mock()
    coingecko.query_historical_price.reset_mock()
    defillama.query_historical_price.side_effect = _make_miss(A_BTC, old_ts)
    coingecko.query_historical_price.side_effect = _make_miss(A_BTC, old_ts)
    with pytest.raises(NoPriceForGivenTimestamp):
        fake_price_historian.query_historical_price(A_BTC, A_USD, old_ts)
    assert defillama.query_historical_price.call_count == 1
    assert coingecko.query_historical_price.call_count == 1
    assert globaldb.get_historical_price_misses(A_BTC, (old_ts, old_day)) == {
        (HistoricalPriceOracle.DEFILLAMA, old_ts),
        (HistoricalPriceOracle.COINGECKO, old_day),
    }


def test_historical_price_misses_prune_expired(globaldb: GlobalDBHandler) -> None:
    """Writing misses deletes the expired ones, at most once per prune interval."""
    expired_checked_at = (now := ts_now()) - HISTORICAL_PRICE_MISS_TTL_SECONDS - 60
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO historical_price_misses(from_asset, source_type, timestamp, checked_at) '
            'VALUES (?, ?, ?, ?)',
            [
                (A_BTC.identifier, HistoricalPriceOracle.DEFILLAMA.serialize_for_db(), ts, expired_checked_at)  # noqa: E501
                for ts in (1611565200, 1611568800)
            ],
        )

    def stored_misses() -> list[tuple[str, int]]:
        with globaldb.conn.read_ctx() as cursor:
            return cursor.execute(
                'SELECT from_asset, timestamp FROM historical_price_misses ORDER BY timestamp',
            ).fetchall()

    globaldb._price_misses_last_prune_ts = now  # pruned recently, so this write keeps them
    globaldb.add_historical_price_misses(
        from_asset=A_ETH,
        misses=[(HistoricalPriceOracle.DEFILLAMA, Timestamp(1611572400))],
    )
    assert stored_misses() == [
        (A_BTC.identifier, 1611565200),
        (A_BTC.identifier, 1611568800),
        (A_ETH.identifier, 1611572400),
    ]

    globaldb._price_misses_last_prune_ts = now - HISTORICAL_PRICE_MISS_PRUNE_INTERVAL_SECONDS
    globaldb.add_historical_price_misses(
        from_asset=A_ETH,
        misses=[(HistoricalPriceOracle.DEFILLAMA, Timestamp(1611576000))],
    )
    assert stored_misses() == [
        (A_ETH.identifier, 1611572400),
        (A_ETH.identifier, 1611576000),
    ]
    assert globaldb._price_misses_last_prune_ts >= now


def test_historical_price_misses_invalidation_and_fk_safety(
        globaldb: GlobalDBHandler,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Cached misses are cleared on asset/protocol/price edits and deletions (scoped for
    price deletions), cascade on asset deletion, and ignore non-existent assets without FK errors.
    """
    ts = Timestamp(1611595200)
    other_ts = Timestamp(ts + 2 * DAY_IN_SECONDS)
    token = EvmToken.initialize(
        address=string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Test Token',
        symbol='TST',
        coingecko='test-token',
    )
    globaldb.add_asset(token)

    def assert_clears_miss(asset: Asset, action) -> None:
        globaldb.add_historical_price_misses(asset, [(HistoricalPriceOracle.DEFILLAMA, ts)])
        assert globaldb.get_historical_price_misses(asset, (ts,)) == {
            (HistoricalPriceOracle.DEFILLAMA, ts),
        }
        action()
        assert globaldb.get_historical_price_misses(asset, (ts,)) == set()

    assert_clears_miss(A_BTC, lambda: globaldb.edit_user_asset(A_BTC.resolve_to_crypto_asset()))
    assert_clears_miss(token, lambda: globaldb.edit_evm_token(token))
    assert_clears_miss(token, lambda: globaldb.edit_token_fields(token, {'coingecko'}))
    assert_clears_miss(token, lambda: globaldb.set_tokens_protocol_if_missing([token], CPT_UNISWAP_V2))  # noqa: E501

    # delete_historical_price clears only the affected timestamp/day misses
    globaldb.add_historical_price_misses(
        token,
        [(HistoricalPriceOracle.DEFILLAMA, ts), (HistoricalPriceOracle.DEFILLAMA, other_ts)],
    )
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=token,
        to_asset=A_USD,
        source=HistoricalPriceOracle.MANUAL,
        timestamp=ts,
        price=Price(ONE),
    ))
    assert globaldb.delete_historical_price(token, A_USD, ts, HistoricalPriceOracle.MANUAL) is True
    assert globaldb.get_historical_price_misses(token, (ts, other_ts)) == {
        (HistoricalPriceOracle.DEFILLAMA, other_ts),
    }

    # delete_historical_prices scoped by source only clears that source; source=None clears all
    globaldb.add_historical_price_misses(
        token,
        [(HistoricalPriceOracle.DEFILLAMA, ts), (HistoricalPriceOracle.COINGECKO, ts)],
    )
    globaldb.delete_historical_prices(token, A_USD, source=HistoricalPriceOracle.DEFILLAMA)
    assert globaldb.get_historical_price_misses(token, (ts,)) == {
        (HistoricalPriceOracle.COINGECKO, ts),
    }
    globaldb.delete_historical_prices(token, A_USD)
    assert globaldb.get_historical_price_misses(token, (ts, other_ts)) == set()

    # Deleting the asset cascades to historical_price_misses
    assert_clears_miss(token, lambda: globaldb.delete_asset_by_identifier(token.identifier))

    # Assets absent from globaldb.assets (e.g. NFTs) must not log FK IntegrityError
    nft_asset = Asset(f'{NFT_DIRECTIVE}0x0000000000000000000000000000000000000001_1')
    with caplog.at_level(logging.ERROR):
        globaldb.add_historical_price_misses(nft_asset, [(HistoricalPriceOracle.DEFILLAMA, ts)])
    assert not any(
        'Failed to add historical price misses' in rec.message for rec in caplog.records
    )


def test_in_flight_miss_not_written_after_concurrent_invalidation(
        globaldb: GlobalDBHandler,
        fake_price_historian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
):
    """When an asset edit or case-insensitive miss invalidation commits while an oracle query
    is in flight, the stale in-flight response must not write a new miss.
    """
    ts = Timestamp(1611565200)
    daystart_ts = timestamp_to_daystart_timestamp(ts)
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    token = EvmToken.initialize(
        address=address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Test Token',
        symbol='TST',
        coingecko='wrong-coingecko-id',
    )
    globaldb.add_asset(token)
    globaldb.add_historical_price_misses(token, [(HistoricalPriceOracle.DEFILLAMA, ts)])

    fake_price_historian.set_oracles_order([HistoricalPriceOracle.COINGECKO])
    coingecko = fake_price_historian._oracle_instances[0]
    coingecko.can_query_history.return_value = True

    def edit_during_query(from_asset, to_asset, timestamp):
        globaldb.edit_evm_token(EvmToken.initialize(
            address=address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC20,
            decimals=18,
            name='Test Token',
            symbol='TST',
            coingecko='corrected-coingecko-id',
        ))
        raise _make_miss(from_asset, timestamp, to_asset)

    coingecko.query_historical_price.side_effect = edit_during_query
    with pytest.raises(NoPriceForGivenTimestamp):
        fake_price_historian.query_historical_price(token, A_USD, ts)
    assert globaldb.get_historical_price_misses(token, (ts, daystart_ts)) == set()

    coingecko.query_historical_price.side_effect = None
    coingecko.query_historical_price.return_value = (expected_price := Price(FVal('42')))
    assert fake_price_historian.query_historical_price(
        Asset(token.identifier),
        A_USD,
        ts,
    ) == expected_price
    assert coingecko.query_historical_price.call_count == 2

    # Case-insensitive invalidation (Asset('eth') query vs A_ETH delete) also drops stale miss
    def invalidate_uppercase_eth(from_asset, to_asset, timestamp):
        globaldb.delete_historical_price_misses(A_ETH)
        raise _make_miss(from_asset, timestamp, to_asset)

    coingecko.query_historical_price.side_effect = invalidate_uppercase_eth
    with pytest.raises(NoPriceForGivenTimestamp):
        fake_price_historian.query_historical_price(Asset('eth'), A_USD, ts)
    assert globaldb.get_historical_price_misses(A_ETH, (ts, daystart_ts)) == set()


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_unsupported_quote_and_pair_specific_misses_do_not_poison_base_asset_cache(
        globaldb: GlobalDBHandler,
        price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """Unsupported quote currencies (BTC/AAVE) and quote-specific misses (BTC/GBP when USD is
    present) must not record a base-asset miss for BTC that would suppress BTC/USD on the same day.
    """
    price_historian.set_oracles_order([HistoricalPriceOracle.COINGECKO])
    coingecko = price_historian._coingecko
    ts = Timestamp(1611565200)
    daystart_ts = timestamp_to_daystart_timestamp(ts)

    with (
        patch.object(coingecko, 'can_query_history', return_value=True),
        patch.object(
            coingecko,
            '_query',
            return_value={'id': 'bitcoin', 'market_data': {'current_price': {'usd': 32500.0}}},
        ) as mock_cg_query,
    ):
        with pytest.raises(NoPriceForGivenTimestamp) as exc_info:
            price_historian.query_historical_price(A_BTC, A_AAVE, ts)
        assert exc_info.value.cacheable_miss is False
        assert mock_cg_query.call_count == 0
        assert globaldb.get_historical_price_misses(A_BTC, (ts, daystart_ts)) == set()

        with pytest.raises(NoPriceForGivenTimestamp):
            price_historian.query_historical_price(A_BTC, A_GBP, ts)
        assert mock_cg_query.call_count == 1
        assert globaldb.get_historical_price_misses(A_BTC, (ts, daystart_ts)) == set()

        assert price_historian.query_historical_price(A_BTC, A_USD, ts) == Price(FVal('32500.0'))
        assert mock_cg_query.call_count == 2


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize(
    ('oracle', 'from_asset', 'payload', 'expect_cached'),
    [
        # DefiLlama
        pytest.param(HistoricalPriceOracle.DEFILLAMA, A_BTC, {}, False, id='defillama-no-coins'),
        pytest.param(HistoricalPriceOracle.DEFILLAMA, A_BTC, {'coins': {'coingecko:bitcoin': {}}}, False, id='defillama-no-price'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.DEFILLAMA, A_BTC, {'coins': {'coingecko:bitcoin': {'price': 'bad'}}}, False, id='defillama-bad-price'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.DEFILLAMA, A_BTC, {'coins': {}}, True, id='defillama-empty'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.DEFILLAMA, A_BTC, {'coins': {'coingecko:bitcoin': {'price': 1.5, 'confidence': 0.1}}}, True, id='defillama-low-confidence'),  # noqa: E501
        # CoinGecko
        pytest.param(HistoricalPriceOracle.COINGECKO, A_BTC, {}, False, id='coingecko-no-id'),
        pytest.param(HistoricalPriceOracle.COINGECKO, A_BTC, {'id': 'other-coin'}, False, id='coingecko-wrong-id'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.COINGECKO, A_BTC, {'id': 'bitcoin', 'market_data': {}}, False, id='coingecko-missing-current-price'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.COINGECKO, A_BTC, {'id': 'bitcoin', 'market_data': {'current_price': {'usd': 'bad'}}}, False, id='coingecko-bad-price'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.COINGECKO, A_BTC, {'id': 'bitcoin', 'symbol': 'btc'}, True, id='coingecko-no-market-data'),  # noqa: E501
        # Alchemy
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_BTC, {'symbol': 'WRONG', 'currency': 'usd', 'data': []}, False, id='alchemy-wrong-symbol'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_BTC, {'symbol': 'BTC', 'currency': 'eur', 'data': []}, False, id='alchemy-non-usd'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_BTC, {'symbol': 'BTC', 'currency': 'usd'}, False, id='alchemy-no-data-key'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_BTC, {'symbol': 'BTC', 'currency': 'usd', 'data': [{'timestamp': 'bad', 'value': '1'}]}, False, id='alchemy-bad-ts'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_BTC, {'address': '0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9', 'currency': 'usd', 'data': []}, False, id='alchemy-address-for-symbol'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_AAVE, {'address': '0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9', 'currency': 'usd', 'data': []}, False, id='alchemy-missing-network'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_BTC, {'symbol': 'BTC', 'currency': 'usd', 'data': []}, True, id='alchemy-empty-data'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.ALCHEMY, A_BTC, {'symbol': 'BTC', 'currency': 'usd', 'data': [{'timestamp': '2021-01-25T09:00:00Z', 'value': '0'}]}, True, id='alchemy-zero-price'),  # noqa: E501
        # Moralis
        pytest.param(HistoricalPriceOracle.MORALIS, A_AAVE, {}, False, id='moralis-missing-price'),
        pytest.param(HistoricalPriceOracle.MORALIS, A_AAVE, {'usdPrice': 'bad'}, False, id='moralis-bad-price'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.MORALIS, A_BTC, None, False, id='moralis-local-unsupported'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.MORALIS, A_AAVE, {'usdPrice': 0}, True, id='moralis-zero-price'),  # noqa: E501
        # Birdeye
        pytest.param(HistoricalPriceOracle.BIRDEYE, A_AAVE, {}, False, id='birdeye-no-items'),
        pytest.param(HistoricalPriceOracle.BIRDEYE, A_AAVE, {'items': [{'unixTime': 'bad', 'value': 100}]}, False, id='birdeye-bad-ts'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.BIRDEYE, A_AAVE, {'items': [{'unixTime': 1611565200}]}, False, id='birdeye-no-value'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.BIRDEYE, A_AAVE, {'items': [{'unixTime': 1611565200, 'value': 'bad'}]}, False, id='birdeye-bad-value'),  # noqa: E501
        pytest.param(HistoricalPriceOracle.BIRDEYE, A_AAVE, {'items': []}, True, id='birdeye-empty-items'),  # noqa: E501
    ],
)
def test_oracle_response_miss_classification(
        globaldb: GlobalDBHandler,
        price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
        oracle: HistoricalPriceOracle,
        from_asset: Asset,
        payload: dict[str, Any] | None,
        expect_cached: bool,
) -> None:
    """Malformed oracle payloads and local UnsupportedAsset rejections must not be cached,
    whereas confirmed no-data / zero / low-confidence responses are cached as misses.
    """
    ts = Timestamp(1611565200)  # 25/01/2021 09:00:00 UTC
    daystart_ts = timestamp_to_daystart_timestamp(ts)
    price_historian.set_oracles_order([oracle])
    assert price_historian._oracle_instances is not None
    oracle_instance = price_historian._oracle_instances[0]

    with ExitStack() as stack:
        stack.enter_context(patch.object(oracle_instance, 'can_query_history', return_value=True))
        if oracle == HistoricalPriceOracle.MORALIS:
            stack.enter_context(patch.object(oracle_instance, '_timestamp_to_block', return_value=123456))  # noqa: E501
        if payload is not None:
            stack.enter_context(patch.object(oracle_instance, '_query', return_value=payload))
        with pytest.raises(NoPriceForGivenTimestamp):
            price_historian.query_historical_price(from_asset, A_USD, ts)

    expected_ts = daystart_ts if oracle == HistoricalPriceOracle.COINGECKO else ts
    expected = {(oracle, expected_ts)} if expect_cached else set()
    assert globaldb.get_historical_price_misses(from_asset, (ts, daystart_ts)) == expected


@pytest.mark.parametrize('cached', [True, False], ids=['cache', 'oracle'])
def test_historical_price_collection_member_falls_back_to_own_price(
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
        cached: bool,
) -> None:
    """A missing main-asset price must not hide the member's cached or oracle price."""
    query_timestamp = Timestamp(1660584108)
    expected_price = Price(FVal('0.9659'))
    if cached:
        globaldb.add_single_historical_price(HistoricalPrice(
            from_asset=A_ETH_MATIC, to_asset=A_USD, price=expected_price,
            timestamp=query_timestamp, source=HistoricalPriceOracle.CRYPTOCOMPARE,
        ))

    fake_price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    with patch.object(fake_price_historian._defillama, 'query_historical_price', side_effect=[
        NoPriceForGivenTimestamp(
            from_asset=A_ETH_POL, to_asset=A_USD, time=query_timestamp,
        ),
        expected_price,
    ]) as query_price:
        assert fake_price_historian.query_historical_price(
            from_asset=A_ETH_MATIC,
            to_asset=A_USD,
            timestamp=query_timestamp,
        ) == expected_price
        assert query_price.call_args_list == [
            ((), {'from_asset': asset, 'to_asset': A_USD, 'timestamp': query_timestamp})
            for asset in ((A_ETH_POL,) if cached else (A_ETH_POL, A_ETH_MATIC))
        ]


def test_historical_price_collection_member_preserves_main_asset_rate_limit(
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """A rate-limited main asset must still raise even when the member has a price."""
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_ETH_MATIC, to_asset=A_USD, price=Price(FVal('0.9659')),
        timestamp=(query_timestamp := Timestamp(1660584108)),
        source=HistoricalPriceOracle.MANUAL,
    ))
    fake_price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    with (
        patch.object(
            fake_price_historian._defillama,
            'query_historical_price',
            side_effect=RemoteError(
                'Rate limited',
                cause=FailureCause.RATE_LIMITED,
                error_code=HTTPStatus.TOO_MANY_REQUESTS,
            ),
        ),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        fake_price_historian.query_historical_price(
            from_asset=A_ETH_MATIC,
            to_asset=A_USD,
            timestamp=query_timestamp,
        )

    assert exc_info.value.rate_limited is True
    assert exc_info.value.from_asset == A_ETH_POL


def test_historical_price_collection_member_preserves_main_asset_outage(
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """An unreachable main asset must raise, not fall through to the member's own price,
    which may be the wrong one that pricing it as the main asset avoids."""
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_ETH_MATIC, to_asset=A_USD, price=Price(FVal('0.9659')),
        timestamp=(query_timestamp := Timestamp(1660584108)),
        source=HistoricalPriceOracle.MANUAL,
    ))
    fake_price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    with (
        patch.object(
            fake_price_historian._defillama,
            'query_historical_price',
            side_effect=RemoteError('Unreachable', cause=FailureCause.NETWORK),
        ),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        fake_price_historian.query_historical_price(
            from_asset=A_ETH_MATIC,
            to_asset=A_USD,
            timestamp=query_timestamp,
        )

    assert exc_info.value.remote_error is True
    assert exc_info.value.rate_limited is False
    assert exc_info.value.from_asset == A_ETH_POL


@pytest.mark.vcr
@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_historical_price_collection_member_skips_repeated_prelaunch_defillama_queries(
        globaldb: GlobalDBHandler,
        price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """Multiple pre-launch queries for a collection member like A_POL must not repeatedly
    hit Defillama for its main asset A_ETH_POL once /prices/first bounds its history."""
    ts1 = Timestamp(1619678475)
    ts2 = Timestamp(1650000000)
    post_launch_ts = Timestamp(1700823618)
    price1 = Price(FVal('0.75'))
    price2 = Price(FVal('1.25'))
    coin_id = 'coingecko:polygon-ecosystem-token'

    globaldb.add_historical_prices([
        HistoricalPrice(
            from_asset=A_POL, to_asset=A_USD, price=price1,
            timestamp=ts1, source=HistoricalPriceOracle.CRYPTOCOMPARE,
        ),
        HistoricalPrice(
            from_asset=A_POL, to_asset=A_USD, price=price2,
            timestamp=ts2, source=HistoricalPriceOracle.CRYPTOCOMPARE,
        ),
    ])
    price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])

    with patch.object(
        price_historian._defillama,
        '_query',
        wraps=price_historian._defillama._query,
    ) as query:
        assert price_historian.query_historical_price(A_POL, A_USD, ts1) == price1
        assert price_historian.query_historical_price(A_POL, A_USD, ts2) == price2
        post_price = price_historian.query_historical_price(A_POL, A_USD, post_launch_ts)
        assert post_price > 0

    assert [call.kwargs['subpath'] for call in query.call_args_list] == [
        f'historical/{ts1}/{coin_id}',
        f'first/{coin_id}',
        f'historical/{post_launch_ts}/{coin_id}',
    ]


@pytest.mark.parametrize(('error_code', 'cause'), [
    (HTTPStatus.TOO_MANY_REQUESTS, FailureCause.RATE_LIMITED),
    (0, FailureCause.RATE_LIMITED),  # sources like the indexers report no status code
])
def test_oracle_rate_limit_known_by_cause(
        globaldb: GlobalDBHandler,  # pylint: disable=unused-argument
        fake_price_historian: PriceHistorian,
        error_code: int,
        cause: FailureCause,
) -> None:
    """An oracle's rate limit is reported as one whether or not it came with a 429."""
    fake_price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    with (
        patch.object(
            fake_price_historian._defillama,
            'query_historical_price',
            side_effect=RemoteError('Slow down', cause=cause, error_code=error_code),
        ),
        patch('rotkehlchen.history.price.GlobalDBHandler.get_historical_price', return_value=None),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        fake_price_historian.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1660584108),
        )

    assert exc_info.value.rate_limited is True
    assert exc_info.value.remote_error is True


OUTAGE_CASES: Final = [
    # A source that can't be reached now may answer later, so the day is flagged for retry.
    pytest.param(RemoteError('down', cause=FailureCause.NETWORK), False, True, id='network'),
    pytest.param(RemoteError('slow down', cause=FailureCause.RATE_LIMITED), True, True, id='rate-limited'),  # noqa: E501
    # No configured provider can serve this, such as a past block with no archive node:
    # retrying would fail the same way, so it is a plain miss, not a price of zero.
    pytest.param(RemoteError('no archive node', cause=FailureCause.UNSUPPORTED), False, False, id='unsupported'),  # noqa: E501
]


def _query_unpriced(
        price_historian: PriceHistorian,
        asset: Asset,
        timestamp: Timestamp,
) -> NoPriceForGivenTimestamp:
    """Query a price that no oracle has and return the error it fails with."""
    price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    with (
        patch.object(
            price_historian._defillama,
            'query_historical_price',
            side_effect=NoPriceForGivenTimestamp(from_asset=asset, to_asset=A_USD, time=timestamp),
        ),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        price_historian.query_historical_price(
            from_asset=asset,
            to_asset=A_USD,
            timestamp=timestamp,
        )

    return exc_info.value


class PoolTokenCase(NamedTuple):
    """A pool token or position, the inquirer fixture of its chain and the contract read
    that queries it."""
    chain_id: ChainID
    token_kind: EVM_TOKEN_KINDS_TYPE
    protocol: str
    address: str | None  # None for a new random pool address
    inquirer_fixture: str
    read_method: str

    def add_token(self, globaldb: GlobalDBHandler, collectible_id: str) -> EvmToken:
        token = EvmToken.initialize(
            address=string_to_evm_address(self.address) if self.address is not None else make_evm_address(),  # noqa: E501
            chain_id=self.chain_id,
            token_kind=self.token_kind,
            protocol=self.protocol,
            decimals=18 if self.token_kind == TokenKind.ERC20 else None,
            collectible_id=collectible_id if self.token_kind == TokenKind.ERC721 else None,
        )
        globaldb.add_asset(token)
        return token


UNISWAP_V2_POOL: Final = PoolTokenCase(
    ChainID.ETHEREUM, TokenKind.ERC20, CPT_UNISWAP_V2, None, 'ethereum_inquirer', 'multicall',
)
UNISWAP_V3_POSITION: Final = PoolTokenCase(
    ChainID.ETHEREUM, TokenKind.ERC721, CPT_UNISWAP_V3,
    UNISWAP_V3_NFT_MANAGER_ADDRESSES[ChainID.ETHEREUM], 'ethereum_inquirer', 'call_contract',
)
SLIPSTREAM_POSITION: Final = PoolTokenCase(
    ChainID.BASE, TokenKind.ERC721, CPT_AERODROME,
    SLIPSTREAM_NFPM_ADDRESSES[ChainID.BASE], 'base_inquirer', 'call_contract',
)


def _query_pool_token_price(
        request: pytest.FixtureRequest,
        case: PoolTokenCase,
        read_error: Exception,
        query: Callable[[], Any],
) -> Any:
    """Run `query` with the contract read of `case` failing with `read_error`, and check
    that it was the read that failed."""
    node_inquirer = request.getfixturevalue(case.inquirer_fixture)
    with (
        patch(
            'rotkehlchen.history.price.Inquirer.get_evm_manager',
            return_value=MagicMock(node_inquirer=node_inquirer),
        ),
        patch.object(node_inquirer, 'get_blocknumber_by_time', return_value=20_000_000),
        patch.object(node_inquirer, case.read_method, side_effect=read_error) as read,
    ):
        result = query()

    assert read.call_count == 1
    return result


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('base_manager_connect_at_start', [()])
@pytest.mark.parametrize('case', [
    pytest.param(UNISWAP_V2_POOL, id='uniswap-v2'),
    pytest.param(UNISWAP_V3_POSITION, id='uniswap-v3'),
    pytest.param(SLIPSTREAM_POSITION, id='slipstream'),
])
@pytest.mark.parametrize(('error', 'rate_limited', 'remote_error'), OUTAGE_CASES)
def test_pool_token_read_failure_is_not_zero(
        request: pytest.FixtureRequest,
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
        ethereum_manager_connect_at_start: tuple,  # pylint: disable=unused-argument
        base_manager_connect_at_start: tuple,  # pylint: disable=unused-argument
        case: PoolTokenCase,
        error: RemoteError,
        rate_limited: bool,
        remote_error: bool,
) -> None:
    """A pool or position whose contract read failed has no price at that time, not a
    price of zero, and the error says whether a later retry may find it."""
    token = case.add_token(globaldb, collectible_id='9999999')
    exception = _query_pool_token_price(
        request=request,
        case=case,
        read_error=error,
        query=lambda: _query_unpriced(
            price_historian=fake_price_historian,
            asset=token,
            timestamp=Timestamp(1720000000),
        ),
    )

    assert exception.rate_limited is rate_limited
    assert exception.remote_error is remote_error


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('base_manager_connect_at_start', [()])
@pytest.mark.parametrize('case', [
    pytest.param(UNISWAP_V3_POSITION, id='uniswap-v3'),
    pytest.param(SLIPSTREAM_POSITION, id='slipstream'),
])
def test_reverted_position_is_worth_zero(
        request: pytest.FixtureRequest,
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
        ethereum_manager_connect_at_start: tuple,  # pylint: disable=unused-argument
        base_manager_connect_at_start: tuple,  # pylint: disable=unused-argument
        case: PoolTokenCase,
) -> None:
    """A position the position manager reverts on, such as a burned one, holds nothing,
    so it is priced at zero instead of being retried or left unpriced."""
    token = case.add_token(globaldb, collectible_id='9999998')
    assert _query_pool_token_price(
        request=request,
        case=case,
        read_error=ContractReverted('Invalid token ID'),
        query=lambda: fake_price_historian.query_historical_price(
            from_asset=token,
            to_asset=A_USD,
            timestamp=Timestamp(1720000000),
        ),
    ) == ZERO_PRICE


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('base_manager_connect_at_start', [()])
@pytest.mark.parametrize('case', [
    pytest.param(UNISWAP_V3_POSITION, id='uniswap-v3'),
    pytest.param(SLIPSTREAM_POSITION, id='slipstream'),
])
def test_unreadable_position_is_a_miss_without_oracles(
        request: pytest.FixtureRequest,
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
        ethereum_manager_connect_at_start: tuple,  # pylint: disable=unused-argument
        base_manager_connect_at_start: tuple,  # pylint: disable=unused-argument
        case: PoolTokenCase,
) -> None:
    """A position that can't be read has no price, not a price of zero, and the oracles,
    which don't price positions, are not asked for it on every query."""
    token = case.add_token(globaldb, collectible_id='9999997')
    fake_price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    with (
        patch.object(fake_price_historian._defillama, 'query_historical_price') as oracle,
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        _query_pool_token_price(
            request=request,
            case=case,
            read_error=ValueError('unreadable position'),
            query=lambda: fake_price_historian.query_historical_price(
                from_asset=token,
                to_asset=A_USD,
                timestamp=Timestamp(1720000000),
            ),
        )

    assert oracle.call_count == 0
    assert exc_info.value.rate_limited is False
    assert exc_info.value.remote_error is False


@pytest.mark.parametrize(('error', 'rate_limited', 'remote_error'), [
    *OUTAGE_CASES[:2],  # Frankfurter reports a rate limit by its cause, with no status code
    pytest.param(RemoteError('no such currency', cause=FailureCause.REMOTE_REJECTED), False, False, id='rejected'),  # noqa: E501
])
def test_fiat_rate_sources_outage_is_flagged(
        globaldb: GlobalDBHandler,  # pylint: disable=unused-argument
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
        error: RemoteError,
        rate_limited: bool,
        remote_error: bool,
) -> None:
    """If every fiat rates source fails and no oracle has the rate, the error says whether
    a later retry may find it, instead of filing the day as having no rate."""
    eur = A_EUR.resolve_to_fiat_asset()
    with (
        patch('rotkehlchen.inquirer.get_historical_xratescom_exchange_rates', side_effect=error) as xratescom,  # noqa: E501
        patch('rotkehlchen.inquirer.get_historical_frankfurter_exchange_rates', side_effect=error) as frankfurter,  # noqa: E501
        # no rate cached by an earlier test, so that the sources are queried
        patch('rotkehlchen.history.price.GlobalDBHandler.get_historical_price', return_value=None),
    ):
        exception = _query_unpriced(
            price_historian=fake_price_historian,
            asset=eur,
            timestamp=Timestamp(1720000000),
        )

    assert xratescom.call_count == frankfurter.call_count == 1
    assert exception.rate_limited is rate_limited
    assert exception.remote_error is remote_error


@pytest.mark.parametrize('failing_source', ['xratescom', 'frankfurter'])
@pytest.mark.parametrize(('error', 'rate_limited', 'remote_error'), [
    *OUTAGE_CASES[:2],
    pytest.param(RemoteError('no such currency', cause=FailureCause.REMOTE_REJECTED), False, False, id='rejected'),  # noqa: E501
])
def test_fiat_rate_source_outage_is_flagged_when_other_lacks_rate(
        globaldb: GlobalDBHandler,  # pylint: disable=unused-argument
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
        failing_source: Literal['xratescom', 'frankfurter'],
        error: RemoteError,
        rate_limited: bool,
        remote_error: bool,
) -> None:
    """The fiat rates sources cover different currencies, so one that answers without the
    rate says nothing about the rate the unreachable one may have. Only a source that
    refused for good leaves a plain miss."""
    eur = A_EUR.resolve_to_fiat_asset()
    with (
        patch(
            'rotkehlchen.inquirer.get_historical_xratescom_exchange_rates',
            side_effect=error if failing_source == 'xratescom' else None,
            return_value={},
        ) as xratescom,
        patch(
            'rotkehlchen.inquirer.get_historical_frankfurter_exchange_rates',
            side_effect=error if failing_source == 'frankfurter' else None,
            return_value={},
        ) as frankfurter,
        patch('rotkehlchen.history.price.GlobalDBHandler.get_historical_price', return_value=None),
    ):
        exception = _query_unpriced(
            price_historian=fake_price_historian,
            asset=eur,
            timestamp=Timestamp(1720000000),
        )

    assert xratescom.call_count == frankfurter.call_count == 1
    assert exception.rate_limited is rate_limited
    assert exception.remote_error is remote_error


class TestECBOutage:
    @pytest.fixture(autouse=True)
    def _disable_ecb_rates(self) -> None:
        """Use the real reader to exercise its retry cooldown."""
        return

    @pytest.mark.parametrize('use_clean_caching_directory', [True])
    @pytest.mark.parametrize('rate_limited', [False, True])
    def test_ecb_outage_survives_secondary_lookup(
            self,
            globaldb: GlobalDBHandler,
            fake_price_historian: PriceHistorian,
            inquirer: Inquirer,
            tmp_path: Path,
            rate_limited: bool,
    ) -> None:
        monday = Timestamp(1704672000)
        globaldb.add_single_historical_price(HistoricalPrice(
            A_EUR, A_USD, HistoricalPriceOracle.XRATESCOM, monday, Price(FVal('1.0946')),
        ))
        response = requests.Response()
        response.status_code = HTTPStatus.TOO_MANY_REQUESTS
        with (
            patch.object(inquirer, '_ecb', ECBRates(tmp_path, persist=True)),
            patch(
                'rotkehlchen.externalapis.ecb._download',
                side_effect=requests.HTTPError(response=response) if rate_limited else requests.Timeout(),  # noqa: E501
            ) as download,
            patch('rotkehlchen.inquirer.get_historical_xratescom_exchange_rates', return_value={}),
            patch('rotkehlchen.inquirer.get_historical_frankfurter_exchange_rates', return_value={}),  # noqa: E501
        ):
            for _ in range(2):
                error = _query_unpriced(fake_price_historian, A_EUR, Timestamp(monday - 1800))
                assert error.remote_error
                assert error.rate_limited is rate_limited
            download.assert_called_once()


@pytest.mark.parametrize('source', [HistoricalPriceOracle.XRATESCOM, HistoricalPriceOracle.ECB])
def test_batch_daily_fiat_prices_respect_utc_day(
        globaldb: GlobalDBHandler,
        source: HistoricalPriceOracle,
) -> None:
    monday = Timestamp(1704672000)
    sunday = Timestamp(monday - DAY_IN_SECONDS)
    query = [(A_EUR, A_USD, Timestamp(monday - 1800))]
    globaldb.add_historical_prices([
        HistoricalPrice(A_EUR, A_USD, source, sunday, Price(FVal('1.0921'))),
        HistoricalPrice(A_EUR, A_USD, source, monday, Price(FVal('1.0946'))),
    ])
    for selected in (None, source):
        assert globaldb.get_historical_prices(query, HOUR_IN_SECONDS, selected) == [None]
        assert globaldb.get_historical_prices(query, DAY_IN_SECONDS, selected) == [
            HistoricalPrice(A_EUR, A_USD, source, query[0][2], Price(FVal('1.0921'))),
        ]

    globaldb.add_single_historical_price(HistoricalPrice(
        A_EUR, A_USD, HistoricalPriceOracle.MANUAL, Timestamp(monday + 60), Price(FVal('1.1')),
    ))
    assert globaldb.get_historical_prices(query, HOUR_IN_SECONDS) == [
        HistoricalPrice(A_EUR, A_USD, HistoricalPriceOracle.MANUAL, query[0][2], Price(FVal('1.1'))),  # noqa: E501
    ]


def test_price_historian_skips_fiat_resolve_for_crypto_and_resolves_evm_token_once(
        globaldb: GlobalDBHandler,
        fake_price_historian: PriceHistorian,
        inquirer: Inquirer,  # pylint: disable=unused-argument
) -> None:
    """Crypto lookups must not raise WrongAssetType via resolve_to_fiat_asset,
    and get_price_for_special_asset must resolve an EVM token at most once."""
    ts = Timestamp(1720000000)
    expected = Price(FVal('2500'))
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_USD,
        price=expected,
        timestamp=ts,
        source=HistoricalPriceOracle.MANUAL,
    ))
    with patch.object(
        Asset,
        'resolve_to_fiat_asset',
        side_effect=AssertionError('should not call resolve_to_fiat_asset for crypto'),
    ):
        assert fake_price_historian.query_historical_price(A_ETH, A_USD, ts) == expected

    # Regular ERC20 token (A_AAVE) should resolve_to_evm_token only once in special-asset check
    aave_asset = Asset(A_AAVE.identifier)
    with patch.object(
        Asset,
        'resolve_to_evm_token',
        wraps=Asset.resolve_to_evm_token,
        autospec=True,
    ) as resolve_spy:
        fake_price_historian.get_price_for_special_asset(
            from_asset=aave_asset,
            to_asset=A_USD,
            timestamp=ts,
        )
        assert resolve_spy.call_count == 1


def test_get_historical_prices_batched_tie_breaking_and_edge_cases(
        globaldb: GlobalDBHandler,
) -> None:
    """get_historical_prices preserves exact distance bounds, equidistant MANUAL priority,
    case-insensitivity, duplicate deduplication, and ordering via indexed neighbor lookups."""
    assert globaldb.get_historical_prices([], max_seconds_distance=DAY_IN_SECONDS) == []
    assert globaldb.get_historical_prices(
        [(A_BTC, A_USD, Timestamp(1000))],
        max_seconds_distance=-1,
    ) == [None]

    base_ts = Timestamp(1700000000)
    # Seed equidistant points:
    # - base_ts - 100: COINGECKO (100)
    # - base_ts + 100: MANUAL (200) -> must beat equidistant COINGECKO at base_ts!
    # - base_ts + 500: MANUAL (300) and COINGECKO (301) -> MANUAL must win at base_ts + 500
    # - base_ts + 700: COINGECKO (400) -> equidistant MANUAL(500) must beat CG(700) at +600
    # - base_ts + 760: COINGECKO (450) -> closer non-manual beats farther MANUAL
    entries = [
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.COINGECKO, Timestamp(base_ts - 100), Price(FVal(100))),  # noqa: E501
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.MANUAL, Timestamp(base_ts + 100), Price(FVal(200))),  # noqa: E501
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.COINGECKO, Timestamp(base_ts + 500), Price(FVal(301))),  # noqa: E501
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.MANUAL, Timestamp(base_ts + 500), Price(FVal(300))),  # noqa: E501
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.COINGECKO, Timestamp(base_ts + 700), Price(FVal(400))),  # noqa: E501
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.COINGECKO, Timestamp(base_ts + 760), Price(FVal(450))),  # noqa: E501
        # Far-apart point (30 days later)
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.COINGECKO, Timestamp(base_ts + 30 * DAY_IN_SECONDS), Price(FVal(999))),  # noqa: E501
    ]
    globaldb.add_historical_prices(entries)

    # Unsorted + mixed-case + duplicate queries
    contiguous_queries = [
        (Asset('btc'), Asset('usd'), Timestamp(base_ts + 600)),  # equidistant 500(MANUAL) vs 700
        (A_BTC, A_USD, Timestamp(base_ts)),                      # equidistant -100 vs +100(MANUAL)
        (A_BTC, A_USD, Timestamp(base_ts + 500)),                # exact match: MANUAL beats CG
        (A_BTC, A_USD, Timestamp(base_ts + 720)),                # closer CG(700) vs CG(760)
        (Asset('btc'), Asset('usd'), Timestamp(base_ts + 500)),  # duplicate (case-insensitive)
    ]
    orig_read_snapshot_ctx = globaldb.conn.read_snapshot_ctx
    execute_count = 0

    class _CountingCursor:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal execute_count
            if 'price_history' in sql:
                execute_count += 1
            return self._inner.execute(sql, *args, **kwargs)

    @contextmanager
    def _counting_read_snapshot_ctx():
        with orig_read_snapshot_ctx() as cursor:
            yield _CountingCursor(cursor)

    with patch.object(globaldb.conn, 'read_snapshot_ctx', side_effect=_counting_read_snapshot_ctx):
        res = globaldb.get_historical_prices(contiguous_queries, max_seconds_distance=200)

    # Exact hit at +500 uses 1 lookup (skips left), its duplicate uses 0 lookups, and the
    # 3 non-exact queries each use 2 bounded neighbor lookups -> 7 executes total.
    assert execute_count == 7
    assert [(r.price, r.source, r.timestamp) if r else None for r in res] == [
        (Price(FVal(300)), HistoricalPriceOracle.MANUAL, Timestamp(base_ts + 600)),
        (Price(FVal(200)), HistoricalPriceOracle.MANUAL, Timestamp(base_ts)),
        (Price(FVal(300)), HistoricalPriceOracle.MANUAL, Timestamp(base_ts + 500)),
        (Price(FVal(400)), HistoricalPriceOracle.COINGECKO, Timestamp(base_ts + 720)),
        (Price(FVal(300)), HistoricalPriceOracle.MANUAL, Timestamp(base_ts + 500)),
    ]

    # Far-apart timestamps (30 days apart with max_distance=200)
    far_res = globaldb.get_historical_prices(
        [
            (A_BTC, A_USD, Timestamp(base_ts + 30 * DAY_IN_SECONDS)),
            (A_BTC, A_USD, Timestamp(base_ts)),
            (A_BTC, A_USD, Timestamp(base_ts + 15 * DAY_IN_SECONDS)),
        ],
        max_seconds_distance=200,
    )
    assert [r.price if r else None for r in far_res] == [Price(FVal(999)), Price(FVal(200)), None]


def test_get_historical_prices_bounds_rows_on_dense_and_sparse_windows(
        globaldb: GlobalDBHandler,
) -> None:
    """Both narrow and wide (±24h) daily queries over a dense minute-level cache must fetch
    only bounded nearest-neighbor rows instead of materializing whole intervals."""
    base_ts = Timestamp(1700000000)
    days = 5
    coingecko = HistoricalPriceOracle.COINGECKO.serialize_for_db()
    # Populate 1 price per minute across 5 days (~7,200 rows)
    with globaldb.conn.write_ctx() as cursor:
        cursor.executemany(
            'INSERT OR IGNORE INTO price_history('
            'from_asset, to_asset, source_type, timestamp, price'
            ') VALUES (?, ?, ?, ?, ?)',
            [
                ('BTC', 'USD', coingecko, base_ts + offset, str(10000 + offset // 60))
                for offset in range(-60, days * DAY_IN_SECONDS + 120, 60)
            ],
        )

    exact_daily_queries = [
        (A_BTC, A_USD, Timestamp(base_ts + day * DAY_IN_SECONDS))
        for day in range(days)
    ]
    offset_daily_queries = [
        (A_BTC, A_USD, Timestamp(base_ts + day * DAY_IN_SECONDS + 20))
        for day in range(days)
    ]

    orig_read_snapshot_ctx = globaldb.conn.read_snapshot_ctx
    rows_fetched = 0

    class _CountingResult:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def fetchone(self) -> Any:
            nonlocal rows_fetched
            row = self._inner.fetchone()
            if row is not None:
                rows_fetched += 1
            return row

    class _CountingCursor:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            result = self._inner.execute(sql, *args, **kwargs)
            if 'price_history' not in sql:
                return result
            return _CountingResult(result)

    @contextmanager
    def _counting_read_snapshot_ctx():
        with orig_read_snapshot_ctx() as cursor:
            yield _CountingCursor(cursor)

    expected_prices = [
        Price(FVal(10000 + (day * DAY_IN_SECONDS) // 60))
        for day in range(days)
    ]

    for tolerance in (60, DAY_IN_SECONDS):
        for source in (None, HistoricalPriceOracle.COINGECKO):
            # Exact hits fetch 1 row per query (skips left lookup)
            rows_fetched = 0
            with patch.object(
                globaldb.conn,
                'read_snapshot_ctx',
                side_effect=_counting_read_snapshot_ctx,
            ):
                exact_res = globaldb.get_historical_prices(
                    exact_daily_queries,
                    max_seconds_distance=tolerance,
                    source=source,
                )
            assert rows_fetched == days
            assert [r.price if r else None for r in exact_res] == expected_prices

            # Non-exact hits (+20s) fetch at most 2 rows per query (right + left)
            rows_fetched = 0
            with patch.object(
                globaldb.conn,
                'read_snapshot_ctx',
                side_effect=_counting_read_snapshot_ctx,
            ):
                offset_res = globaldb.get_historical_prices(
                    offset_daily_queries,
                    max_seconds_distance=tolerance,
                    source=source,
                )
            assert rows_fetched == days * 2
            assert [r.price if r else None for r in offset_res] == expected_prices


def test_get_historical_prices_reads_both_neighbors_from_same_snapshot(
        globaldb: GlobalDBHandler,
) -> None:
    """Deleting cached prices between the right and left neighbor lookups must not
    return a farther right-side price that was never nearest in either DB state."""
    target_ts = Timestamp(1700000000)
    globaldb.add_historical_prices([
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.COINGECKO, Timestamp(target_ts - 10), Price(FVal(100))),  # noqa: E501
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.COINGECKO, Timestamp(target_ts + 30), Price(FVal(300))),  # noqa: E501
    ])

    orig_read_snapshot_ctx = globaldb.conn.read_snapshot_ctx
    delete_done = threading.Event()
    delete_errors: list[BaseException] = []

    def _delete_prices() -> None:
        try:
            globaldb.delete_historical_prices(from_asset=A_BTC, to_asset=A_USD)
        except BaseException as exc:
            delete_errors.append(exc)
        finally:
            delete_done.set()

    deleter = threading.Thread(target=_delete_prices)

    class _ConcurrentDeleteCursor:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self._selects = 0

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            result = self._inner.execute(sql, *args, **kwargs)
            self._selects += 1
            if self._selects == 1:
                # Attempt a concurrent deletion between the right and left neighbor lookups.
                deleter.start()
                delete_done.wait(timeout=0.05)
            return result

    @contextmanager
    def _intercepting_snapshot_ctx():
        with orig_read_snapshot_ctx() as cursor:
            yield _ConcurrentDeleteCursor(cursor)

    with patch.object(globaldb.conn, 'read_snapshot_ctx', side_effect=_intercepting_snapshot_ctx):
        res = globaldb.get_historical_prices(
            [(A_BTC, A_USD, target_ts)],
            max_seconds_distance=60,
        )

    deleter.join(timeout=5)
    assert delete_done.is_set()
    assert delete_errors == []
    assert res[0] is not None
    assert res[0].price == Price(FVal(100))
    # Subsequent lookup observes the committed deletion
    assert globaldb.get_historical_prices([(A_BTC, A_USD, target_ts)], max_seconds_distance=60) == [None]  # noqa: E501
