from typing import TYPE_CHECKING, Any
from unittest.mock import call, patch

import pytest
import requests
from eth_abi import encode

from rotkehlchen.assets.asset import EvmToken
from rotkehlchen.chain.ethereum.oracles.constants import A_BASE_USDC
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V2, CPT_UNISWAP_V3
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from rotkehlchen.chain.evm.decoding.velodrome.constants import (
    CPT_AERODROME,
    SLIPSTREAM_NFPM_ADDRESSES,
)
from rotkehlchen.constants import DAY_IN_SECONDS, ONE
from rotkehlchen.constants.assets import A_ETH, A_EUR, A_USDC
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.errors.misc import ContractReverted
from rotkehlchen.fval import FVal
from rotkehlchen.history.positions import CURRENT_POSITION_TTL
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.tests.utils.api import api_url_for, assert_proper_sync_response_with_result
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import ChainID, Price, Timestamp, TokenKind

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.globaldb.handler import GlobalDBHandler


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize(('chain', 'liquidity'), [
    pytest.param(ChainID.ETHEREUM, 0, id='uniswap-v3'),
    pytest.param(ChainID.BASE, 0, id='slipstream-withdrawn'),
    pytest.param(ChainID.BASE, 10**18, id='slipstream-active'),
])
def test_daily_position_prices(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        chain: ChainID,
        liquidity: int,
) -> None:
    """The closing balance includes both owed tokens even after all liquidity is withdrawn."""
    ts = Timestamp(1704153600)
    close = ts + DAY_IN_SECONDS - 1
    uniswap = chain == ChainID.ETHEREUM
    token = EvmToken.initialize(
        address=UNISWAP_V3_NFT_MANAGER_ADDRESSES[chain] if uniswap else SLIPSTREAM_NFPM_ADDRESSES[chain],  # noqa: E501
        chain_id=chain,
        token_kind=TokenKind.ERC721,
        protocol=CPT_UNISWAP_V3 if uniswap else CPT_AERODROME,
        collectible_id='9999900',
    )
    globaldb.add_asset(token)
    native = HistoricalPrice(A_ETH, A_EUR, HistoricalPriceOracle.MANUAL, ts, Price(FVal(100)))
    globaldb.add_historical_prices([
        native,
        HistoricalPrice(A_USDC, A_EUR, HistoricalPriceOracle.MANUAL, ts, Price(ONE)),
    ])
    node = Inquirer.get_evm_manager(chain).node_inquirer

    def contract(method_name: str, block_identifier: int, **_kwargs: Any) -> Any:
        if block_identifier < ts + DAY_IN_SECONDS // 2 or block_identifier > close:
            raise ContractReverted('Invalid token ID')

        return {
            'positions': (
                0, ZERO_ADDRESS, node.wrapped_native_token.evm_address,
                (A_USDC if uniswap else A_BASE_USDC).resolve_to_evm_token().evm_address,
                500, -10, 10, liquidity, 0, 0, 2 * 10**18, 3 * 10**6,
            ),
            'getPool': token.evm_address,
            'slot0': (1 << 96, -10),
        }[method_name]

    def prices(**options: Any) -> dict[str, str]:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalpricesperassetresource'),
            json={
                'asset': token.identifier,
                'same_day': True,
                'interval': DAY_IN_SECONDS,
                'from_timestamp': ts,
                'to_timestamp': close,
            } | options,
        )
        return assert_proper_sync_response_with_result(response)['prices']

    def cached() -> dict[str, str]:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
            json={
                'assets_timestamp': [[token.identifier, day] for day in (ts, ts + DAY_IN_SECONDS)],
                'target_asset': 'EUR',
                'only_cache_period': DAY_IN_SECONDS,
                'same_day': True,
            },
        )
        assets = assert_proper_sync_response_with_result(response)['assets']
        return assets.get(token.identifier, {})

    cutoff = ts + 100
    with (
        patch.object(node, 'get_blocknumber_by_time', side_effect=lambda t: t) as block,
        patch.object(node, 'call_contract', side_effect=contract),
    ):
        with patch('rotkehlchen.api.rest.ts_now', return_value=cutoff):
            assert prices() == {str(ts): '0'}
        assert cached() == {}
        assert prices(to_timestamp=cutoff + 1) == {str(ts): '0'}
        assert cached() == {}
        with patch.object(node, 'call_contract', side_effect=ValueError('bad position')):
            assert prices() == {}
            assert cached() == {}
        assert globaldb.edit_manual_price(native._replace(price=ZERO_PRICE))
        assert prices(to_timestamp=close - 1) == {str(ts): '3'}
        assert globaldb.edit_manual_price(native)
        closing = prices(to_timestamp=close + DAY_IN_SECONDS)
        assert block.call_args_list == [
            call(cutoff), call(cutoff + 1), call(close), call(close - 1),
            call(close), call(close + DAY_IN_SECONDS),
        ]
        if liquidity == 0:
            assert closing[str(ts)] == '203'
        else:
            assert 203 < FVal(closing[str(ts)]) < 204
        assert closing[str(ts + DAY_IN_SECONDS)] == '0'
        assert cached() == closing
        assert prices(to_timestamp=cutoff, only_cache_period=DAY_IN_SECONDS) == {}
        assert prices(to_timestamp=close + DAY_IN_SECONDS) == closing
        assert block.call_count == 6

        assert prices(
            same_day=False,
            to_timestamp=ts + DAY_IN_SECONDS,
            exclude_timestamps=[ts + DAY_IN_SECONDS],
        ) == {str(ts): '0'}
        block.assert_called_with(ts)
        assert prices(same_day=False, only_cache_period=DAY_IN_SECONDS) == {}

        assert globaldb.edit_manual_price(native._replace(price=Price(FVal(200))))
        assert FVal(cached()[str(ts)]) == 2 * FVal(closing[str(ts)]) - 3
        assert globaldb.delete_historical_price(A_ETH, A_EUR, ts, HistoricalPriceOracle.MANUAL)
        assert cached() == {str(ts + DAY_IN_SECONDS): '0'}
        globaldb.add_historical_prices([
            native,
            HistoricalPrice(token, A_EUR, HistoricalPriceOracle.MANUAL, ts, ZERO_PRICE),
        ])
        assert cached()[str(ts)] == '0'
        assert prices() == {str(ts): '0'}
        assert block.call_count == 7


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_daily_pool_current_snapshot(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Current V2 reserves are reusable briefly and can never stand in for closing reserves."""
    ts = Timestamp(1704153600)
    close = ts + DAY_IN_SECONDS - 1
    token = EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        protocol=CPT_UNISWAP_V2,
        decimals=18,
    )
    globaldb.add_asset(token)
    native = HistoricalPrice(A_ETH, A_EUR, HistoricalPriceOracle.MANUAL, ts, Price(FVal(100)))
    globaldb.add_historical_prices([
        native,
        HistoricalPrice(A_USDC, A_EUR, HistoricalPriceOracle.MANUAL, ts, Price(ONE)),
    ])
    node = Inquirer.get_evm_manager(ChainID.ETHEREUM).node_inquirer

    def prices(**options: Any) -> dict[str, str]:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalpricesperassetresource'),
            json={
                'asset': token.identifier,
                'same_day': True,
                'interval': DAY_IN_SECONDS,
                'from_timestamp': ts,
                'to_timestamp': close,
            } | options,
        )
        return assert_proper_sync_response_with_result(response)['prices']

    reserves = [
        encode(['address'], [node.wrapped_native_token.evm_address]),
        encode(['address'], [A_USDC.resolve_to_evm_token().evm_address]),
        encode(['uint256'], [2 * 10**18]),
        encode(['uint112', 'uint112', 'uint32'], [4 * 10**18, 8 * 10**6, ts]),
        encode(['uint8'], [18]),
    ]
    now = close - 2 * CURRENT_POSITION_TTL
    override = HistoricalPrice(
        node.wrapped_native_token, A_EUR, HistoricalPriceOracle.MANUAL, ts, ZERO_PRICE,
    )
    globaldb.add_historical_prices([override])
    with (
        patch('rotkehlchen.history.positions.ts_now', return_value=now) as clock,
        patch('rotkehlchen.api.rest.ts_now', return_value=now),
        patch.object(node, 'get_blocknumber_by_time', return_value=20_000_000) as block,
        patch.object(node, 'multicall', return_value=reserves),
    ):
        assert prices() == {str(ts): '4'}
        assert prices(only_cache_period=DAY_IN_SECONDS) == {str(ts): '4'}
        assert prices(only_cache_period=DAY_IN_SECONDS, to_timestamp=now - 1) == {}
        clock.return_value = now + CURRENT_POSITION_TTL + 1
        assert prices(only_cache_period=DAY_IN_SECONDS) == {}
        clock.return_value = close + 1
        assert prices(only_cache_period=DAY_IN_SECONDS) == {}
        block.assert_called_once_with(now)

    assert globaldb.delete_historical_price(override.from_asset, A_EUR, ts, override.source)
    with (
        patch.object(node, 'get_blocknumber_by_time', return_value=20_000_100),
        patch.object(node, 'multicall', return_value=reserves),
    ):
        assert prices() == {str(ts): '204'}
    assert globaldb.edit_manual_price(native._replace(price=Price(FVal(90))))
    assert prices(only_cache_period=DAY_IN_SECONDS) == {str(ts): '184'}
