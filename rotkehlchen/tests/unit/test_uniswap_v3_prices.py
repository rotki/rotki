from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import Mock, call, patch

import pytest
from eth_abi import encode

from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.chain.ethereum.oracles.constants import A_ARBITRUM_USDC
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3
from rotkehlchen.chain.evm.decoding.uniswap.utils import get_position_price_from_state
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from rotkehlchen.chain.evm.decoding.uniswap.v3.utils import (
    _claimable_amount,
    get_uniswap_v3_position_price,
    get_uniswap_v3_position_prices,
    query_uniswap_v3_position_price,
)
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH, A_USD, A_USDC, A_WETH, A_WETH_ARB
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    ContractReverted,
    RemoteError,
    RequestTooLargeError,
    TokenQueryFailed,
)
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.types import ChainID, Price, SupportedBlockchain, Timestamp, TokenKind

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.node_inquirer import ArbitrumOneInquirer
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.history.price import PriceHistorian
    from rotkehlchen.types import ChecksumEvmAddress

ETH_BLOCK: Final = 20_000_000
Q128: Final = 1 << 128
MANAGER: Final = UNISWAP_V3_NFT_MANAGER_ADDRESSES[ChainID.ETHEREUM]
SLOT0: Final = (1 << 96, 0, 0, 0, 0, 0, True)


def _token(token_id: int = 42, chain_id: ChainID = ChainID.ETHEREUM) -> EvmToken:
    return EvmToken.initialize(
        address=UNISWAP_V3_NFT_MANAGER_ADDRESSES[chain_id],
        chain_id=chain_id,
        token_kind=TokenKind.ERC721,
        protocol=CPT_UNISWAP_V3,
        collectible_id=str(token_id),
    )


def _position(
        liquidity: int = 10**6,
        owed0: int = 2 * 10**6,
        owed1: int = 3 * 10**18,
) -> tuple[Any, ...]:
    return (
        0, ZERO_ADDRESS, A_USDC.resolve_to_evm_token().evm_address,
        A_WETH.resolve_to_evm_token().evm_address, 500, -10, 10, liquidity,
        3 * Q128, 5 * Q128, owed0, owed1,
    )


def _encoded_position(position: tuple[Any, ...]) -> tuple[bool, bytes]:
    return True, encode([
        'uint96', 'address', 'address', 'address', 'uint24', 'int24', 'int24',
        'uint128', 'uint256', 'uint256', 'uint128', 'uint128',
    ], position)


def _pool_reads() -> list[tuple[bool, bytes]]:
    tick_types = ['uint128', 'int128', 'uint256', 'uint256', 'int56', 'uint160', 'uint32', 'bool']
    return [(True, data) for data in (
        encode(['uint160', 'int24', 'uint16', 'uint16', 'uint16', 'uint8', 'bool'], SLOT0),
        encode(['uint256'], [7 * Q128]),
        encode(['uint256'], [12 * Q128]),
        encode(tick_types, [1, 0, Q128, 2 * Q128, 0, 0, 0, True]),
        encode(tick_types, [1, 0, 2 * Q128, 3 * Q128, 0, 0, 0, True]),
    )]


def _price(asset: Asset) -> Price:
    return Price(FVal({A_USDC: 2, A_WETH: 7}[asset]))


def _liquidity_price(ethereum_inquirer: EthereumInquirer) -> Price:
    return get_position_price_from_state(
        ethereum_inquirer, _position(owed0=0, owed1=0), SLOT0, _price,
    )


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
def test_slipstream_owed_tokens(ethereum_inquirer: EthereumInquirer) -> None:
    """The manager still holds two USDC and three WETH until the owner collects them."""
    assert get_position_price_from_state(ethereum_inquirer, _position(0), SLOT0, _price) == 25
    assert get_position_price_from_state(
        ethereum_inquirer, _position(), SLOT0, _price,
    ) == _liquidity_price(ethereum_inquirer) + 25


@pytest.mark.parametrize(('tick', 'lower_growth', 'upper_growth', 'expected'), [
    (-11, 8, 2, 5),  # below
    (-10, 3, 2, 14),  # lower inclusive
    (0, 3, 2, 14),
    (10, 3, 9, 5),  # upper exclusive
    (11, 3, 9, 5),
])
def test_claimable_tick_range(
        tick: int,
        lower_growth: int,
        upper_growth: int,
        expected: int,
) -> None:
    assert _claimable_amount(
        tick, -10, 10, 3, 20 * Q128, lower_growth * Q128, upper_growth * Q128, Q128, 7,
    ) == 7 + 3 * expected


def test_claimable_wraps_and_rounds_down() -> None:
    assert _claimable_amount(0, -1, 1, 3, Q128, 0, 0, (1 << 256) - Q128 // 2, 5) == 9


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('historical', [False, True])
def test_position_price_and_rpc_count(
        ethereum_inquirer: EthereumInquirer,
        historical: bool,
) -> None:
    """The manager may have been collected between the first read and the pool multicall."""
    position = _position()
    reads = _pool_reads()
    if not historical:
        reads.append(_encoded_position(position))

    price = Mock(side_effect=_price)
    with (
        patch.object(
            ethereum_inquirer, 'call_contract',
            return_value=position if historical else _position(owed0=9 * 10**6),
        ) as manager,
        patch.object(ethereum_inquirer, 'multicall_2', return_value=reads) as pool,
    ):
        if historical:
            result = query_uniswap_v3_position_price(ethereum_inquirer, _token(), price, ETH_BLOCK)
        else:
            result = get_uniswap_v3_position_price(ethereum_inquirer, _token(), price)

    assert result == _liquidity_price(ethereum_inquirer) + FVal('27.000000000014')
    assert price.call_args_list == [call(A_USDC), call(A_WETH)]
    assert manager.call_count == pool.call_count == 1
    assert manager.call_args.kwargs['method_name'] == 'positions'
    assert manager.call_args.kwargs['arguments'] == [42]
    assert manager.call_args.kwargs['block_identifier'] == pool.call_args.kwargs['block_identifier'] == (ETH_BLOCK if historical else 'latest')  # noqa: E501
    calls = pool.call_args.kwargs['calls']
    assert len(calls) == len(reads)
    assert len({address for address, _ in calls[:5]}) == 1
    assert [int(data[-6:], 16) for _, data in calls[3:5]] == [(1 << 24) - 10, 10]
    if not historical:
        assert calls[-1][0] == MANAGER


@pytest.mark.parametrize('arbitrum_one_manager_connect_at_start', [()])
def test_position_before_multicall(arbitrum_one_inquirer: ArbitrumOneInquirer) -> None:
    """Arbitrum's manager and pools were live long before the Multicall contract."""
    block = 5_000_000
    assert 173 < block < arbitrum_one_inquirer.contract_multicall.deployed_block
    position = (
        0, ZERO_ADDRESS, A_ARBITRUM_USDC.resolve_to_evm_token().evm_address,
        A_WETH_ARB.resolve_to_evm_token().evm_address, *_position()[4:],
    )

    def price(asset: Asset) -> Price:
        return Price(FVal({A_ARBITRUM_USDC: 2, A_WETH_ARB: 7}[asset]))

    with (
        patch.object(arbitrum_one_inquirer, 'multicall_2') as multicall,
        patch.object(arbitrum_one_inquirer, 'call_contract', side_effect=[
            position, SLOT0, 7 * Q128, 12 * Q128,
            (1, 0, Q128, 2 * Q128, 0, 0, 0, True),
            (1, 0, 2 * Q128, 3 * Q128, 0, 0, 0, True),
        ]) as read,
    ):
        result = query_uniswap_v3_position_price(
            arbitrum_one_inquirer, _token(chain_id=ChainID.ARBITRUM_ONE), price, block,
        )

    multicall.assert_not_called()
    assert result == get_position_price_from_state(
        arbitrum_one_inquirer, (*position[:10], 0, 0), SLOT0, price,
    ) + FVal('27.000000000014')
    assert all(c.kwargs['block_identifier'] == block for c in read.call_args_list)
    assert [(c.kwargs['method_name'], c.kwargs['arguments']) for c in read.call_args_list] == [
        ('positions', [42]), ('slot0', None), ('feeGrowthGlobal0X128', None),
        ('feeGrowthGlobal1X128', None), ('ticks', [-10]), ('ticks', [10]),
    ]


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('slot', [None, (1, 'bad'), RemoteError('offline', cause=FailureCause.NETWORK)])  # noqa: E501
def test_missing_tick_retains_owed(ethereum_inquirer: EthereumInquirer, slot: Any) -> None:
    with (
        patch.object(
            ethereum_inquirer, 'call_contract', side_effect=[_position(), slot, _position()],
        ),
        patch.object(ethereum_inquirer, 'multicall_2', return_value=[]),
    ):
        assert get_uniswap_v3_position_price(ethereum_inquirer, _token(), _price) == 25
        assert query_uniswap_v3_position_price(
            ethereum_inquirer, _token(), _price, ETH_BLOCK,
        ) is None


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
def test_split_oversized_pool_reads(ethereum_inquirer: EthereumInquirer) -> None:
    """Keep the manager reread with each pool, even when a sibling request fails."""
    active = _encoded_position(_position())
    tokens = [_token(i) for i in range(3)]

    def multicall(
            calls: list[tuple[ChecksumEvmAddress, str]],
            **kwargs: Any,
    ) -> list[tuple[bool, bytes]]:
        if calls[0][0] == MANAGER:
            return [active] * len(calls)
        if len(calls) > 6:
            raise RequestTooLargeError('limit of six calls')

        assert len(calls) == 6 and calls[-1][0] == MANAGER
        if (token_id := int(calls[-1][1][-64:], 16)) == 1:
            raise RequestTooLargeError('single position too large')
        return [*_pool_reads(), _encoded_position(_position(owed0=token_id * 10**6))]

    with (
        patch.object(ethereum_inquirer, 'multicall_2', side_effect=multicall),
        patch.object(ethereum_inquirer, 'call_contract', return_value=SLOT0) as direct,
    ):
        prices = get_uniswap_v3_position_prices(ethereum_inquirer, tokens, _price)

    liquidity = _liquidity_price(ethereum_inquirer)
    assert prices == {
        tokens[0]: liquidity + FVal('23.000000000014'),
        tokens[1]: liquidity + 25,
        tokens[2]: liquidity + FVal('27.000000000014'),
    }
    direct.assert_called_once()


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('failure', ['network', 'revert', 'missing', 'failed', 'malformed'])
def test_partial_pool_read(ethereum_inquirer: EthereumInquirer, failure: str) -> None:
    reads = _pool_reads()
    error = None
    if failure == 'network':
        error = RemoteError('offline', cause=FailureCause.NETWORK)
    elif failure == 'revert':
        error = ContractReverted('pool reverted')
    elif failure == 'missing':
        reads.pop()
    elif failure == 'failed':
        reads[1] = False, b''
    else:
        reads[4] = True, b''

    current_reads = reads if failure == 'missing' else [*reads, _encoded_position(_position())]
    with (
        patch.object(
            ethereum_inquirer, 'multicall_2',
            side_effect=error if error is not None else [current_reads, reads],
        ),
        patch.object(ethereum_inquirer, 'call_contract', side_effect=[
            _position(), *([SLOT0] if error is not None else []), _position(),
        ]) as manager,
    ):
        active = _liquidity_price(ethereum_inquirer)
        assert get_uniswap_v3_position_price(
            ethereum_inquirer, _token(), _price,
        ) == active + 25
        assert manager.call_count == (2 if error is not None else 1)

        if error is not None:
            with pytest.raises(RemoteError) as exc_info:
                query_uniswap_v3_position_price(ethereum_inquirer, _token(), _price, ETH_BLOCK)
            assert exc_info.value.cause == error.cause
            assert not isinstance(exc_info.value, ContractReverted)
        else:
            assert query_uniswap_v3_position_price(
                ethereum_inquirer, _token(), _price, ETH_BLOCK,
            ) is None


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize(('unavailable', 'expected'), [(A_USDC, 21), (A_WETH, 4)])
def test_missing_underlying_metadata(
        ethereum_inquirer: EthereumInquirer,
        unavailable: Asset,
        expected: int,
) -> None:
    """A temporary metadata failure leaves the other side of a current quote intact."""
    tokens = {
        token.evm_address: token for token in (
            A_USDC.resolve_to_evm_token(), A_WETH.resolve_to_evm_token(),
        )
    }

    def lookup(evm_address: ChecksumEvmAddress, **kwargs: Any) -> EvmToken:
        if (token := tokens[evm_address]) == unavailable:
            raise TokenQueryFailed('metadata timed out')
        return token

    with (
        patch.object(ethereum_inquirer, 'call_contract', return_value=_position(0)),
        patch('rotkehlchen.chain.evm.decoding.uniswap.utils.get_or_create_evm_token', side_effect=lookup),  # noqa: E501
    ):
        assert get_uniswap_v3_position_price(ethereum_inquirer, _token(), _price) == expected
        assert query_uniswap_v3_position_price(
            ethereum_inquirer, _token(), _price, ETH_BLOCK,
        ) is None


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
def test_missing_underlying_price(ethereum_inquirer: EthereumInquirer) -> None:
    with (
        patch.object(ethereum_inquirer, 'call_contract', side_effect=[
            _position(0), _position(0), _position(0, owed1=0), _position(0, 0, 0),
        ]),
        patch.object(ethereum_inquirer, 'multicall_2') as pool,
    ):
        price = Mock(side_effect=lambda asset: _price(asset) if asset == A_USDC else ZERO_PRICE)
        assert query_uniswap_v3_position_price(ethereum_inquirer, _token(), price, 42) is None
        assert get_uniswap_v3_position_price(ethereum_inquirer, _token(), price) == 4
        assert query_uniswap_v3_position_price(ethereum_inquirer, _token(), price, 42) == 4
        assert query_uniswap_v3_position_price(
            ethereum_inquirer, _token(), price, 42,
        ) == ZERO_PRICE
        assert price.call_count == 5
        pool.assert_not_called()


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_batch_positions(
        ethereum_inquirer: EthereumInquirer,
        globaldb: GlobalDBHandler,
        inquirer: Inquirer,
) -> None:
    tokens = [_token(i) for i in range(3)]
    for token in tokens:
        globaldb.add_asset(token)

    active = _encoded_position(_position())
    pool = [*_pool_reads(), active]
    with (
        patch.object(
            Inquirer, 'get_evm_manager', return_value=Mock(node_inquirer=ethereum_inquirer),
        ),
        patch.object(Inquirer, 'find_usd_price', side_effect=_price) as price,
        patch.object(ethereum_inquirer, 'multicall_2', side_effect=[
            [active, _encoded_position(_position(0)), active], pool * 2,
        ]) as batch,
    ):
        prices = inquirer.find_usd_prices(list(tokens))
        assert prices[tokens[0]] == prices[tokens[2]] > 27
        assert prices[tokens[1]] == 25
        assert inquirer.find_usd_prices(list(tokens)) == prices
        assert price.call_count == 2
        assert [len(c.kwargs['calls']) for c in batch.call_args_list] == [3, 12]


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize(('concurrent', 'ignore_cache'), [
    (False, False), (True, False), (True, True),
])
def test_collection_refresh(
        concurrent: bool,
        ignore_cache: bool,
        ethereum_manager: EthereumManager,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
        inquirer: Inquirer,
) -> None:
    node = ethereum_manager.node_inquirer
    globaldb.add_asset(token := _token())
    with node.database.user_write() as cursor:
        node.database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        node.database.save_tokens_for_address(
            cursor, owner := ethereum_accounts[0], SupportedBlockchain.ETHEREUM, [token],
        )

    pricing, release = Event(), Event()

    def price(asset: Asset) -> Price:
        pricing.set()
        assert release.wait(timeout=10)
        return _price(asset)

    with (
        patch.object(Inquirer, 'get_evm_manager', return_value=ethereum_manager),
        patch.object(Inquirer, 'find_usd_price', side_effect=price),
        patch.object(node, 'multicall_2', return_value=[(True, encode(['address'], [owner]))]),
        patch.object(
            node, 'call_contract', side_effect=[_position(0), _position(0, 0, 0)],
        ) as read,
        patch.object(Inquirer, '_query_oracle_instances', return_value={
            token: (ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN),
        }),
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        old = executor.submit(inquirer.find_usd_prices, [token], ignore_cache=ignore_cache)
        try:
            assert pricing.wait(timeout=10)
            if not concurrent:
                release.set()
                assert old.result(timeout=10)[token] == 25

            with patch.object(Inquirer, '_wait_inflight_price', side_effect=AssertionError(
                'Wallet refresh joined a pre-collection price query',
            )):
                balances, prices = ethereum_manager.tokens.query_tokens_for_addresses([owner])
            assert balances[owner] == {token: ONE}
            assert prices[token] == ZERO_PRICE
        finally:
            release.set()

        assert old.result(timeout=10)[token] == 25
        assert read.call_count == 2
        assert inquirer.get_cached_current_price_entry((token, A_USD)) is None

        globaldb.add_manual_latest_price(token, A_USD, Price(FVal(17)))
        assert ethereum_manager.tokens.query_tokens_for_addresses([owner])[1][token] == 17
        with patch.object(Inquirer, 'valuation_excluded_ids', frozenset({token.identifier})):
            assert ethereum_manager.tokens.query_tokens_for_addresses([owner])[1][token] == 0
        assert read.call_count == 2


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_refresh_zero_replaces_cached_quote(
        ethereum_manager: EthereumManager,
        globaldb: GlobalDBHandler,
        inquirer: Inquirer,
) -> None:
    globaldb.add_asset(token := _token())
    with (
        patch.object(Inquirer, 'get_evm_manager', return_value=ethereum_manager),
        patch.object(Inquirer, 'find_usd_price', side_effect=_price),
        patch.object(
            ethereum_manager.node_inquirer, 'call_contract',
            side_effect=[_position(0), _position(0, 0, 0)],
        ),
        patch.object(Inquirer, '_query_oracle_instances', return_value={
            token: (ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN),
        }),
    ):
        assert inquirer.find_usd_prices([token])[token] == 25
        assert inquirer.find_usd_prices(
            [Asset(token.identifier)], ignore_cache=True,
        )[token] == ZERO_PRICE
        assert inquirer.get_cached_current_price_entry((token, A_USD)) is None


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_incomplete_historical_quote_is_retried(
        ethereum_inquirer: EthereumInquirer,
        globaldb: GlobalDBHandler,
        price_historian: PriceHistorian,
) -> None:
    globaldb.add_asset(token := _token())
    timestamp = Timestamp(1720000000)
    # Historical WETH queries consult the collection's main asset before its own cache.
    for asset in (A_USDC, A_WETH, A_ETH):
        globaldb.add_single_historical_price(HistoricalPrice(
            from_asset=asset,
            to_asset=A_USD,
            price=_price(A_WETH if asset == A_ETH else asset),
            timestamp=timestamp,
            source=HistoricalPriceOracle.MANUAL,
        ))

    with (
        patch.object(ethereum_inquirer, 'get_blocknumber_by_time', return_value=ETH_BLOCK),
        patch.object(ethereum_inquirer, 'call_contract', return_value=_position()),
        patch.object(
            ethereum_inquirer, 'multicall_2', side_effect=[_pool_reads()[:2], _pool_reads()],
        ) as pool,
    ):
        with pytest.raises(NoPriceForGivenTimestamp):
            price_historian.query_historical_price(token, A_USD, timestamp)
        assert price_historian.get_cached_prices([(token, timestamp)], A_USD, 0) == [None]
        assert price_historian.query_historical_price(token, A_USD, timestamp) > 27
        assert [c.kwargs['block_identifier'] for c in pool.call_args_list] == [ETH_BLOCK] * 2


@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('burned', [False, True])
def test_position_exited_during_read(ethereum_inquirer: EthereumInquirer, burned: bool) -> None:
    """A later removal or burn supersedes the first position even if pool reads fail."""
    with (
        patch.object(
            ethereum_inquirer, 'call_contract', side_effect=[_position(), SLOT0],
        ) as manager,
        patch.object(ethereum_inquirer, 'multicall_2', return_value=[
            *([(False, b'')] * 5),
            (False, b'') if burned else _encoded_position(_position(0, owed1=0)),
        ]),
    ):
        assert get_uniswap_v3_position_price(
            ethereum_inquirer, _token(), _price,
        ) == (0 if burned else 4)
        assert manager.call_count == 1
