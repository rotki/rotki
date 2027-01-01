from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from eth_abi import encode as abi_encode
from eth_utils import to_checksum_address

from rotkehlchen.assets.asset import Asset, AssetWithOracles, EvmToken
from rotkehlchen.chain.ethereum.oracles.constants import (
    A_BSC_USDT,
    A_OPTIMISM_USDC,
    A_OPTIMISM_USDT,
    A_POLYGON_USDC,
    POOL_PROBE_DEPLOYED_BLOCKS,
    POOL_PROBE_SENTINEL_DECIMALS,
    POOL_PROBE_TOKEN_CHUNK_SIZE,
    SINGLE_SIDE_USD_POOL_LIMIT,
    UNISWAP_FACTORY_ADDRESSES,
)
from rotkehlchen.chain.evm.node_inquirer import RPCNode
from rotkehlchen.chain.evm.types import (
    DEFAULT_EVM_INDEXER_ORDER,
    EvmIndexer,
    NodeName,
    SerializableChainIndexerOrder,
    WeightedNode,
    string_to_evm_address,
)
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import (
    A_1INCH,
    A_BTC,
    A_DAI,
    A_DOGE,
    A_ETH,
    A_ETH_EURE,
    A_ETH_POL,
    A_EUR,
    A_LINK,
    A_OP,
    A_POL,
    A_USD,
    A_USDC,
    A_WETH,
    A_WETH_ARB,
    A_WETH_BASE,
    A_WETH_OPT,
    A_WPOL,
)
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import BlockchainQueryError, RemoteError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.inquirer import CurrentPriceOracle
from rotkehlchen.tests.utils.ethereum import INFURA_ETH_NODE
from rotkehlchen.types import (
    ChainID,
    ChecksumEvmAddress,
    Price,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)

if TYPE_CHECKING:
    from rotkehlchen.history.price import PriceHistorian
    from rotkehlchen.inquirer import Inquirer


def _make_pool_address(index: int) -> ChecksumEvmAddress:
    return string_to_evm_address(f'0x{index:040x}')


def _v3_sqrt_price(raw_token1_per_token0: FVal) -> int:
    """Compute sqrtPriceX96 for a desired raw token1/token0 ratio."""
    ratio_q192 = raw_token1_per_token0 * FVal(1 << 192)
    return int(ratio_q192.num.sqrt())


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_onchain_oracle_asset_to_asset(inquirer_defi: Inquirer, socket_enabled) -> None:  # pylint: disable=unused-argument
    """Onchain oracle returns current prices close to Coingecko for tokens and Asset instances."""
    inch_price = inquirer_defi.find_usd_price(A_1INCH)
    link_price = inquirer_defi.find_usd_price(A_LINK)

    assert (oracle := inquirer_defi._onchain) is not None
    inquirer_defi.set_oracles_order(oracles=[CurrentPriceOracle.ONCHAIN])
    price = oracle.query_current_price(
        A_1INCH.resolve_to_asset_with_oracles(),
        A_LINK.resolve_to_asset_with_oracles(),
    )
    assert price != ZERO_PRICE
    assert (inch_price / link_price).is_close(price, max_diff='0.05')

    defi_price = inquirer_defi.find_usd_price(A_LINK, ignore_cache=True)
    assert abs(defi_price - link_price) / link_price < FVal('0.1'), (
        f'{defi_price=} and {link_price=} have more than 10% difference'
    )

    price_as_assets = oracle.query_current_price(
        Asset(A_1INCH.identifier).resolve_to_asset_with_oracles(),
        Asset(A_LINK.identifier).resolve_to_asset_with_oracles(),
    )
    assert price_as_assets.is_close(price, max_diff='0.01')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('base_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='base mainnet', endpoint='https://mainnet.base.org', owned=False, blockchain=SupportedBlockchain.BASE), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('binance_sc_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='bsc publicnode', endpoint='https://bsc-rpc.publicnode.com', owned=True, blockchain=SupportedBlockchain.BINANCE_SC), active=True, weight=ONE),)])  # noqa: E501
def test_onchain_oracle_multichain_batch_and_warm_cache(inquirer_defi: Inquirer) -> None:
    """Batch USD queries resolve across all 6 chains, skip unsupported assets, and warm-cache."""
    assert (oracle := inquirer_defi._onchain) is not None
    GlobalDBHandler().add_asset(nft_token := EvmToken.initialize(
        address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        chain_id=ChainID.ETHEREUM,
        name='Uniswap V3: Positions NFT',
        symbol='UNI-V3-POS',
        decimals=18,
        token_kind=TokenKind.ERC721,
    ))

    eth = A_ETH.resolve_to_asset_with_oracles()
    btc = A_BTC.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    assets: list[AssetWithOracles] = [
        A_LINK.resolve_to_evm_token(),
        A_1INCH.resolve_to_evm_token(),
        eth,
        A_OP.resolve_to_evm_token(),
        A_OPTIMISM_USDT.resolve_to_evm_token(),
        A_BSC_USDT.resolve_to_evm_token(),
        A_POL.resolve_to_evm_token(),
        A_WETH_BASE.resolve_to_evm_token(),
        A_WETH_ARB.resolve_to_evm_token(),
        btc,
        nft_token,
    ]
    prices = oracle.query_multiple_current_prices(from_assets=assets, to_asset=usd)

    assert btc not in prices
    assert nft_token not in prices
    for supported in (
        A_LINK.resolve_to_evm_token(),
        A_1INCH.resolve_to_evm_token(),
        eth,
        A_OP.resolve_to_evm_token(),
        A_BSC_USDT.resolve_to_evm_token(),
        A_POL.resolve_to_evm_token(),
        A_WETH_BASE.resolve_to_evm_token(),
        A_WETH_ARB.resolve_to_evm_token(),
    ):
        assert prices[supported] > ZERO_PRICE

    # Warm refresh should use read_pools instead of probe
    original_probe = oracle._probe_chunk
    with patch.object(oracle, '_probe_chunk', wraps=original_probe) as probe_spy:
        warm_prices = oracle.query_multiple_current_prices(
            from_assets=[
                A_LINK.resolve_to_evm_token(),
                A_WETH_BASE.resolve_to_evm_token(),
            ],
            to_asset=usd,
        )
    assert probe_spy.call_count == 0
    assert warm_prices[A_LINK.resolve_to_evm_token()] > ZERO_PRICE
    assert warm_prices[A_WETH_BASE.resolve_to_evm_token()] > ZERO_PRICE


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(INFURA_ETH_NODE,)])
def test_onchain_oracle_historic_multicall_and_cutoff(
        inquirer_defi: Inquirer,
        socket_enabled,  # pylint: disable=unused-argument
) -> None:
    """Blocks before min_historical_block fail fast; blocks in [min, PoolProbe) use Multicall2."""
    assert (oracle := inquirer_defi._onchain) is not None

    # Pre-Uniswap V3 / Multicall2 block is skipped immediately without RPC calls
    assert oracle.can_query_history(A_WETH, A_USDC, Timestamp(1601557200)) is False
    with pytest.raises(NoPriceForGivenTimestamp):
        oracle.query_historical_price(
            from_asset=A_WETH,
            to_asset=A_USDC,
            timestamp=Timestamp(1601557200),
        )

    # Between min_historical_block and PoolProbe deployment uses 2-call Multicall2
    price = oracle.query_historical_price(
        from_asset=A_1INCH,
        to_asset=A_LINK,
        timestamp=Timestamp(1653454800),
    )
    assert FVal('0.10') < price < FVal('0.20')

    with pytest.raises(PriceQueryUnsupportedAsset):
        oracle.query_historical_price(
            from_asset=A_BTC,
            to_asset=A_DOGE,
            timestamp=Timestamp(1653454800),
        )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', [{
    'evm_indexers_order': SerializableChainIndexerOrder(
        order={
            ChainID.OPTIMISM: [EvmIndexer.BLOCKSCOUT, *DEFAULT_EVM_INDEXER_ORDER],
        },
    ),
}])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('optimism_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='optimism drpc', endpoint='https://optimism.drpc.org', owned=True, blockchain=SupportedBlockchain.OPTIMISM), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('polygon_pos_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='polygon', endpoint='https://polygon.drpc.org', owned=True, blockchain=SupportedBlockchain.POLYGON_POS), active=True, weight=ONE),)])  # noqa: E501
def test_onchain_oracle_evm_historical(inquirer_defi: Inquirer) -> None:
    """Historical queries on L2s work via Multicall2 fallback and PoolProbe."""
    assert (oracle := inquirer_defi._onchain) is not None

    assert oracle.query_historical_price(
        from_asset=A_ETH,
        to_asset=A_OPTIMISM_USDC,
        timestamp=Timestamp(1725944400),
    ).is_close(FVal('2340'), max_diff='50')

    assert oracle.query_historical_price(
        from_asset=A_POL,
        to_asset=A_POLYGON_USDC,
        timestamp=Timestamp(1725944400),
    ).is_close(FVal('0.378'), max_diff='0.02')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_onchain_oracle_historic_post_poolprobe_vcr(inquirer_defi: Inquirer) -> None:
    """Post-PoolProbe historical block queries PoolProbe.probe at that block_number."""
    assert (oracle := inquirer_defi._onchain) is not None
    eth_inquirer = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    post_block = POOL_PROBE_DEPLOYED_BLOCKS[ChainID.ETHEREUM] + 150

    with (
        patch.object(eth_inquirer, 'get_blocknumber_by_time', return_value=post_block),
        patch.object(eth_inquirer, 'call_contract', wraps=eth_inquirer.call_contract) as call_spy,
    ):
        price = oracle.query_historical_price(
            from_asset=A_LINK,
            to_asset=A_USD,
            timestamp=Timestamp(1798649000),
        )

    assert price > ZERO_PRICE
    assert call_spy.call_count == 1
    assert call_spy.call_args.kwargs['method_name'] == 'probe'
    assert call_spy.call_args.kwargs['block_identifier'] == post_block


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_onchain_oracle_special_cases_and_unsupported(inquirer_defi: Inquirer) -> None:
    """A_ETH/A_WETH identity and unsupported assets behave consistently."""
    assert (oracle := inquirer_defi._onchain) is not None
    assert oracle.query_current_price(
        A_ETH.resolve_to_asset_with_oracles(),
        A_WETH.resolve_to_asset_with_oracles(),
    ) == Price(ONE)
    assert oracle.query_current_price(
        A_USDC.resolve_to_asset_with_oracles(),
        A_USD.resolve_to_asset_with_oracles(),
    ) == Price(ONE)

    with pytest.raises(PriceQueryUnsupportedAsset):
        oracle.query_current_price(
            A_BTC.resolve_to_asset_with_oracles(),
            A_DOGE.resolve_to_asset_with_oracles(),
        )

    nft_token = EvmToken.initialize(
        address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        chain_id=ChainID.ETHEREUM,
        name='Uniswap V3: Positions NFT',
        symbol='UNI-V3-POS',
        decimals=18,
        token_kind=TokenKind.ERC721,
    )
    GlobalDBHandler().add_asset(nft_token)
    with pytest.raises(PriceQueryUnsupportedAsset):
        oracle.query_current_price(nft_token, A_USDC.resolve_to_evm_token())


def test_onchain_oracle_depth_ranking_and_deduplication(inquirer_defi: Inquirer) -> None:
    """Ranks V2 and V3 by hub-side USD depth, ignores raw liquidity, and handles deduplication."""
    assert (oracle := inquirer_defi._onchain) is not None
    eth_inquirer = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    link = A_LINK.resolve_to_evm_token()
    dai = A_DAI.resolve_to_evm_token()
    usdc = A_USDC.resolve_to_evm_token()
    weth = A_WETH.resolve_to_evm_token()
    usd = A_USD.resolve_to_asset_with_oracles()
    link_addr = link.evm_address  # 0x5149...
    dai_addr = dai.evm_address  # 0x6B17... < WETH 0xC02a...
    usdc_addr = usdc.evm_address
    weth_addr = weth.evm_address

    def fake_probe(contract_address, abi, method_name, arguments=None, **kwargs):
        assert method_name == 'probe'
        tokens, hubs, _sources = arguments
        t_link = tokens.index(link_addr)
        t_dai = tokens.index(dai_addr)
        h_usdc = hubs.index(usdc_addr)
        h_weth = hubs.index(weth_addr)

        decimals_arr = [18 if addr != usdc_addr else 6 for addr in [*tokens, *hubs]]
        # PoolProbe deduplicates (WETH, DAI) into (DAI, WETH) because DAI < WETH.
        # WETH = $2000 -> 1 DAI (1e18) = 0.0005 WETH (5e14) -> raw token1/token0 = 0.0005
        dai_weth_sqrt = _v3_sqrt_price(FVal('0.0005'))
        # LINK = $10 -> in LINK/USDC (LINK < USDC): 1 LINK (1e18) = 10 USDC (10e6) -> ratio 1e-11
        link_usdc_sqrt_thin = _v3_sqrt_price(FVal('1e-11'))
        # LINK/USDC 100bps pool with deeper hub balance -> LINK = $12
        link_usdc_sqrt_100bps = _v3_sqrt_price(FVal('1.2e-11'))
        # LINK/WETH V2 pool with 100 WETH ($200k depth) -> LINK = $15 (0.0075 WETH)
        # LINK < WETH: r0 = 100 / 0.0075 * 1e18, r1 = 100 * 1e18
        r0_link = (100 * 10**18 * 10000) // 75
        r1_weth = 100 * 10**18

        hits = [
            # Deduplicated (DAI, WETH) hit: hub_balance is WETH balance = 1000 WETH ($2M depth)
            (t_dai | (h_weth << 8) | (1 << 16) | (500 << 24), _make_pool_address(1), dai_weth_sqrt, 10**18, 1000 * 10**18),  # noqa: E501
            # Thin V3 LINK/USDC pool with huge raw liquidity() but only $100 hub_balance (< $5000 limit)  # noqa: E501
            (t_link | (h_usdc << 8) | (1 << 16) | (3000 << 24), _make_pool_address(2), link_usdc_sqrt_thin, 10**30, 100 * 10**6),  # noqa: E501
            # Deeper 100bps V3 LINK/USDC pool with $10k hub_balance ($10k >= $5000)
            (t_link | (h_usdc << 8) | (1 << 16) | (100 << 24), _make_pool_address(3), link_usdc_sqrt_100bps, 10**15, 10_000 * 10**6),  # noqa: E501
            # Deepest V2 LINK/WETH pool with 100 WETH ($200k depth) -> should win!
            (t_link | (h_weth << 8) | (0 << 16), _make_pool_address(4), r0_link, r1_weth, 0),
        ]
        return (100, 26744200, False, decimals_arr, hits)

    with patch.object(eth_inquirer, 'call_contract', side_effect=fake_probe):
        prices = oracle.query_multiple_current_prices(
            from_assets=[link, dai, usdc, weth],
            to_asset=usd,
        )

    assert prices[usdc] == Price(ONE)
    assert prices[weth].is_close(FVal('2000'), max_diff='1')
    assert prices[link].is_close(FVal('15'), max_diff='0.1')


def test_onchain_oracle_filters_all_thin_pools_and_warm_fallback(inquirer_defi: Inquirer) -> None:
    """Pools below SINGLE_SIDE_USD_POOL_LIMIT are filtered; thin warm pool triggers probe."""
    assert (oracle := inquirer_defi._onchain) is not None
    eth_inquirer = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    link = A_LINK.resolve_to_evm_token()
    usd = A_USD.resolve_to_asset_with_oracles()
    link_addr = link.evm_address
    usdc_addr = A_USDC.resolve_to_evm_token().evm_address

    call_log: list[str] = []

    def fake_call(contract_address, abi, method_name, arguments=None, **kwargs):
        call_log.append(method_name)
        if method_name == 'probe':
            tokens, hubs, _ = arguments
            t_link = tokens.index(link_addr)
            h_usdc = hubs.index(usdc_addr)
            decimals_arr = [18 if addr != usdc_addr else 6 for addr in [*tokens, *hubs]]
            # Return thin LINK pool on first probe unless call_log has >1 probe
            depth_usdc = (
                (SINGLE_SIDE_USD_POOL_LIMIT - 1) * 10**6
                if call_log.count('probe') > 2
                else 20_000 * 10**6
            )
            hits = [
                (t_link | (h_usdc << 8) | (1 << 16) | (3000 << 24), _make_pool_address(10), _v3_sqrt_price(FVal('1.5e-11')), 10**18, depth_usdc),  # noqa: E501
            ]
            return (100, 26744200, False, decimals_arr, hits)

        # Warm read_pools returns a pool whose liquidity dried up (< limit)
        refs = arguments[0]
        return (100, 26744205, False, [], [
            (refs[0][4], refs[0][1], _v3_sqrt_price(FVal('1.5e-11')), 10**18, 100 * 10**6),
        ])

    with patch.object(eth_inquirer, 'call_contract', side_effect=fake_call):
        first = oracle.query_multiple_current_prices([link], usd)
        assert first[link].is_close(FVal('15'), max_diff='0.1')
        assert call_log == ['probe']

        # Warm read_pools fails depth threshold -> evicts cache and falls back to probe
        second = oracle.query_multiple_current_prices([link], usd)
        assert second[link].is_close(FVal('15'), max_diff='0.1')
        assert call_log == ['probe', 'read_pools', 'probe']

        # Uncached bypasses read_pools completely, and if probe only finds thin pool -> omitted
        third = oracle.query_multiple_current_prices_uncached([link], usd)
        assert link not in third
        assert call_log == ['probe', 'read_pools', 'probe', 'probe']


def test_onchain_oracle_chunking_truncation_and_sentinel_decimals(inquirer_defi: Inquirer) -> None:
    """Large batches chunk below MAX_TOKENS, split when truncated, and skip 255-decimal tokens."""
    assert (oracle := inquirer_defi._onchain) is not None
    eth_inquirer = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    usdc_addr = A_USDC.resolve_to_evm_token().evm_address

    tokens: list[AssetWithOracles] = []
    for idx in range(1, 30):
        tok = EvmToken.initialize(
            address=to_checksum_address(f'0x{idx + 0x1000:040x}'),
            chain_id=ChainID.ETHEREUM,
            name=f'Token {idx}',
            symbol=f'TK{idx}',
            decimals=None if idx == 1 else 18,
            token_kind=TokenKind.ERC20,
        )
        GlobalDBHandler().add_asset(tok)
        tokens.append(tok)

    probe_sizes: list[int] = []

    def fake_probe(contract_address, abi, method_name, arguments=None, **kwargs):
        probe_tokens, hubs, _ = arguments
        probe_sizes.append(len(probe_tokens))
        # Simulate truncation on the very first chunk to verify binary split
        if len(probe_tokens) > 12 and len(probe_sizes) == 1:
            return (100, 26744200, True, [], [])

        first_token_addr = tokens[0].resolve_to_evm_token().evm_address
        h_usdc = hubs.index(usdc_addr)
        decimals_arr = [
            POOL_PROBE_SENTINEL_DECIMALS if addr == first_token_addr else (6 if addr == usdc_addr else 18)  # noqa: E501
            for addr in [*probe_tokens, *hubs]
        ]
        hits = [
            (t_idx | (h_usdc << 8) | (1 << 16) | (3000 << 24), _make_pool_address(100 + t_idx), _v3_sqrt_price(FVal('2e-12')), 10**18, 20_000 * 10**6)  # noqa: E501
            for t_idx in range(len(probe_tokens))
        ]
        return (100, 26744200, False, decimals_arr, hits)

    with patch.object(eth_inquirer, 'call_contract', side_effect=fake_probe):
        prices = oracle.query_multiple_current_prices(
            tokens,
            A_USD.resolve_to_asset_with_oracles(),
        )

    assert all(size <= POOL_PROBE_TOKEN_CHUNK_SIZE for size in probe_sizes)
    assert len(probe_sizes) >= 3  # 1st truncated + 2 split halves + remaining chunk
    assert tokens[0] not in prices  # SENTINEL_DECIMALS=255 and decimals=None skipped cleanly
    assert len(prices) == 28


def test_prelaunch_pol_skips_ethereum_block_lookup(inquirer_defi: Inquirer) -> None:
    assert (oracle := inquirer_defi._onchain) is not None
    assert (started := A_ETH_POL.resolve_to_evm_token().started) is not None
    ethereum = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    polygon = inquirer_defi.get_evm_manager(ChainID.POLYGON_POS).node_inquirer
    before = Timestamp(started - 1)
    with (
        patch.object(ethereum, 'get_blocknumber_by_time', return_value=20000000) as eth_block,
        patch.object(polygon, 'get_blocknumber_by_time', return_value=50000000) as polygon_block,
    ):
        assert oracle.can_query_history(A_ETH_POL, A_USD, before) is False
        eth_block.assert_not_called()
        assert oracle.can_query_history(A_POL, A_USD, before) is True
        polygon_block.assert_called_once_with(before)
        assert oracle.can_query_history(A_ETH_POL, A_USD, started) is True
        eth_block.assert_called_once_with(started)


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_prelaunch_pol_eur_prices_native_token_and_quote(
        inquirer_defi: Inquirer,
        price_historian: PriceHistorian,
) -> None:
    """Only the EURe quote needs an Ethereum block when pricing Polygon gas before POL."""
    price_historian.set_oracles_order([HistoricalPriceOracle.ONCHAIN])
    oracle = price_historian._onchain
    ethereum = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    polygon = inquirer_defi.get_evm_manager(ChainID.POLYGON_POS).node_inquirer
    ts = Timestamp(1640356430)
    wpol = A_WPOL.resolve_to_evm_token().evm_address
    eure = A_ETH_EURE.resolve_to_evm_token().evm_address
    with (
        patch.object(ethereum, 'get_blocknumber_by_time', return_value=14000000) as eth_block,
        patch.object(polygon, 'get_blocknumber_by_time', return_value=23000000) as polygon_block,
        patch.object(oracle, '_query_historical_chain_usd', side_effect=[
            {wpol: FVal('2.4')}, {eure: FVal('1.2')},
        ]) as prices,
    ):
        assert price_historian.query_historical_price(A_POL, A_EUR, ts) == 2

    polygon_block.assert_called_once_with(ts)
    eth_block.assert_called_once_with(ts)
    assert [call.kwargs['token_addrs'] for call in prices.call_args_list] == [[wpol], [eure]]


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_onchain_oracle_historical_cutoffs_and_pruned_fail_fast(
        inquirer_defi: Inquirer,
        price_historian,
        globaldb: GlobalDBHandler,
) -> None:
    """Verify historical cutoff blocks, 2-call Multicall2 routing, PoolProbe routing, and pruned node miss caching."""  # noqa: E501
    assert (oracle := inquirer_defi._onchain) is not None
    # Arbitrum has UniV3 factory at 165 but Multicall2 at 7654707 -> cutoff is 7654707
    arb_inquirer = inquirer_defi.get_evm_manager(ChainID.ARBITRUM_ONE).node_inquirer
    arb_min = oracle._min_historical_block(ChainID.ARBITRUM_ONE, arb_inquirer)
    assert arb_min == arb_inquirer.contract_multicall.deployed_block == 7654707

    # 1) Block < min_historical_block fails immediately with zero RPC calls
    with (
        patch.object(arb_inquirer, 'get_blocknumber_by_time', return_value=arb_min - 1),
        patch.object(arb_inquirer, 'multicall_2') as mc_spy,
        patch.object(arb_inquirer, 'call_contract') as cc_spy,
    ):
        assert oracle.can_query_history(A_WETH_ARB, A_USD, Timestamp(1650000000)) is False
        with pytest.raises(NoPriceForGivenTimestamp):
            oracle.query_historical_price(A_WETH_ARB, A_USD, Timestamp(1650000000))
        mc_spy.assert_not_called()
        cc_spy.assert_not_called()

    # 2) Block in [min_historical_block, POOL_PROBE_DEPLOYED_BLOCKS[ARB]) uses 2 multicall_2 calls
    mid_block = arb_min + 1000
    assert mid_block < POOL_PROBE_DEPLOYED_BLOCKS[ChainID.ARBITRUM_ONE]
    v3_factory = UNISWAP_FACTORY_ADDRESSES[3][ChainID.ARBITRUM_ONE]
    fake_pool = _make_pool_address(999)

    def fake_multicall_2(calls, require_success=True, block_identifier='latest', **kwargs):
        assert require_success is False
        assert block_identifier == mid_block
        if len(calls) > 3:  # Call 1: discovery
            out = []
            for target, calldata in calls:
                # Return a V3 pool for the first getPool call on v3_factory
                if target == v3_factory and calldata.startswith('0x1698ee82') and all(o[0] is False for o in out):  # noqa: E501
                    out.append((True, abi_encode(['address'], [fake_pool])))
                else:
                    out.append((False, b''))
            return out
        # Call 2: state (slot0, liquidity, hub.balanceOf)
        # WETH_ARB < ARBITRUM_USDC? Compare addresses: 0x82aF... < 0xaf88... -> True (token0=WETH)
        # 1 WETH = 2500 USDC -> ratio = 2500e6 / 1e18 = 2.5e-9
        return [
            (True, abi_encode(['uint160'], [_v3_sqrt_price(FVal('2.5e-9'))])),
            (True, abi_encode(['uint128'], [10**18])),
            (True, abi_encode(['uint256'], [50_000 * 10**6])),
        ]

    with (
        patch.object(arb_inquirer, 'get_blocknumber_by_time', return_value=mid_block),
        patch.object(arb_inquirer, 'multicall_2', side_effect=fake_multicall_2) as mc_spy,
    ):
        assert oracle.can_query_history(A_WETH_ARB, A_USD, Timestamp(1700000000)) is True
        hist_price = oracle.query_historical_price(A_WETH_ARB, A_USD, Timestamp(1700000000))
    assert mc_spy.call_count == 2
    assert hist_price.is_close(FVal('2500'), max_diff='1')

    # 3) Pruned-node / missing-trie error fails fast and PriceHistorian records the miss
    pruned_node = WeightedNode(
        node_info=NodeName(
            name='pruned arb',
            endpoint='https://pruned-arb.example.com',
            owned=True,
            blockchain=SupportedBlockchain.ARBITRUM_ONE,
        ),
        active=True,
        weight=ONE,
    )
    arb_inquirer.rpc_mapping[pruned_node.node_info] = RPCNode(
        rpc_client=object(),  # type: ignore[arg-type]
        is_pruned=True,
        is_archive=False,
    )
    arb_test_token = EvmToken.initialize(
        address=to_checksum_address('0x0000000000000000000000000000000000009999'),
        chain_id=ChainID.ARBITRUM_ONE,
        name='Arbitrum Only Test',
        symbol='ARBONLY',
        decimals=18,
        token_kind=TokenKind.ERC20,
    )
    globaldb.add_asset(arb_test_token)
    price_historian._onchain = oracle
    price_historian.set_oracles_order([HistoricalPriceOracle.ONCHAIN])
    miss_ts = Timestamp(1700000100)
    with (
        patch.object(arb_inquirer, 'get_blocknumber_by_time', return_value=mid_block),
        patch.object(
            arb_inquirer,
            'multicall_2',
            side_effect=RemoteError('missing trie node', cause=FailureCause.UNSUPPORTED),
        ),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        price_historian.query_historical_price(arb_test_token, A_USD, miss_ts)

    assert exc_info.value.remote_error is False
    assert (HistoricalPriceOracle.ONCHAIN, miss_ts) in globaldb.get_historical_price_misses(
        arb_test_token,
        (miss_ts,),
    )


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize(('base', 'quote'), [
    (A_LINK, A_ETH),  # Missing quote in the same response.
    (A_LINK, A_OP),  # Pruned quote chain.
    (A_ETH, A_OPTIMISM_USDC),  # The quote selects the chain for native ETH.
    (A_LINK, A_1INCH),  # A combined request exceeds the provider's limit.
    (A_LINK, A_DAI),  # No prices in the combined response.
])
def test_onchain_quote_miss_preserves_usd_price(
        inquirer_defi: Inquirer,
        price_historian,
        globaldb: GlobalDBHandler,
        base: Asset,
        quote: Asset,
) -> None:
    """A failed base/quote request must not suppress a valid base/USD price."""
    assert (oracle := inquirer_defi._onchain) is not None
    price_historian._onchain = oracle
    price_historian.set_oracles_order([HistoricalPriceOracle.ONCHAIN])
    timestamp = Timestamp(1700000111)
    eth = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    optimism = inquirer_defi.get_evm_manager(ChainID.OPTIMISM).node_inquirer

    def query_prices(
            chain_id: ChainID,
            token_addrs: list[ChecksumEvmAddress],
            **_kwargs,
    ) -> dict[ChecksumEvmAddress, FVal]:
        if chain_id == ChainID.OPTIMISM:
            raise RemoteError('missing trie node', cause=FailureCause.UNSUPPORTED)
        if A_1INCH.resolve_to_evm_token().evm_address in token_addrs:
            raise BlockchainQueryError('batch too large')
        if A_DAI.resolve_to_evm_token().evm_address in token_addrs:
            return {}
        return {token_addrs[0]: FVal('9.5')}

    with (
        patch.object(eth, 'get_blocknumber_by_time', return_value=18000000),
        patch.object(optimism, 'get_blocknumber_by_time', return_value=110000000),
        patch.object(oracle, '_query_chain_usd_via_multicall', side_effect=query_prices),
    ):
        with pytest.raises(NoPriceForGivenTimestamp):
            price_historian.query_historical_price(base, quote, timestamp)

        assert globaldb.get_historical_price_misses(base, (timestamp,)) == set()
        assert price_historian.query_historical_price(base, A_USD, timestamp) == FVal('9.5')


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('cause', [FailureCause.NETWORK, FailureCause.RATE_LIMITED])
def test_onchain_block_lookup_outage(
        inquirer_defi: Inquirer,
        price_historian,
        globaldb: GlobalDBHandler,
        cause: FailureCause,
) -> None:
    """Failure to resolve a historical block must retain the provider's outage flags."""
    assert (oracle := inquirer_defi._onchain) is not None
    price_historian._onchain = oracle
    price_historian.set_oracles_order([HistoricalPriceOracle.ONCHAIN])
    timestamp = Timestamp(1700000111)
    eth = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    with (
        patch.object(eth, 'get_blocknumber_by_time', side_effect=RemoteError(cause=cause)),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        price_historian.query_historical_price(A_LINK, A_USD, timestamp)

    assert exc_info.value.remote_error is True
    assert exc_info.value.rate_limited == (cause == FailureCause.RATE_LIMITED)
    assert globaldb.get_historical_price_misses(A_LINK, (timestamp,)) == set()


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('truncate_discovery', [True, False])
def test_onchain_truncated_multicall(
        inquirer_defi: Inquirer,
        price_historian,
        globaldb: GlobalDBHandler,
        truncate_discovery: bool,
) -> None:
    """An incomplete discovery or pool state response cannot establish a price miss."""
    assert (oracle := inquirer_defi._onchain) is not None
    price_historian._onchain = oracle
    price_historian.set_oracles_order([HistoricalPriceOracle.ONCHAIN])
    timestamp = Timestamp(1700000111)
    eth = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer

    def multicall(calls, **_kwargs):
        if truncate_discovery or len(calls) == 1:
            return []
        return [(True, abi_encode(['address'], [_make_pool_address(999)]))] + [
            (False, b'') for _ in calls[1:]
        ]

    with (
        patch.object(eth, 'get_blocknumber_by_time', return_value=18000000),
        patch.object(eth, 'multicall_2', side_effect=multicall) as mock_multicall,
        pytest.raises(NoPriceForGivenTimestamp),
    ):
        price_historian.query_historical_price(A_LINK, A_USD, timestamp)

    assert mock_multicall.call_count == (1 if truncate_discovery else 2)
    assert globaldb.get_historical_price_misses(A_LINK, (timestamp,)) == set()


@pytest.mark.parametrize('should_mock_price_queries', [False])
def test_onchain_native_eth_miss_is_chain_specific(
        inquirer_defi: Inquirer,
        price_historian,
        globaldb: GlobalDBHandler,
) -> None:
    """An ETH/USD miss on Ethereum must not block ETH pricing on another chain."""
    assert (oracle := inquirer_defi._onchain) is not None
    price_historian._onchain = oracle
    price_historian.set_oracles_order([HistoricalPriceOracle.ONCHAIN])
    timestamp = Timestamp(1700000111)
    eth = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    optimism = inquirer_defi.get_evm_manager(ChainID.OPTIMISM).node_inquirer
    with (
        patch.object(eth, 'get_blocknumber_by_time', return_value=18000000),
        patch.object(optimism, 'get_blocknumber_by_time', return_value=110000000),
        patch.object(oracle, '_query_chain_usd_via_multicall', side_effect=[
            {},
            {A_WETH_OPT.resolve_to_evm_token().evm_address: FVal('2000')},
        ]) as query,
    ):
        with pytest.raises(NoPriceForGivenTimestamp):
            price_historian.query_historical_price(A_ETH, A_USD, timestamp)

        assert globaldb.get_historical_price_misses(A_ETH, (timestamp,)) == set()
        assert price_historian.query_historical_price(A_ETH, A_OPTIMISM_USDC, timestamp) == FVal('2000')  # noqa: E501
        assert [x.kwargs['chain_id'] for x in query.call_args_list] == [
            ChainID.ETHEREUM, ChainID.OPTIMISM,
        ]
