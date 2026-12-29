import datetime
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import suppress
from threading import Event
from typing import TYPE_CHECKING, Any, get_args
from unittest.mock import MagicMock, call, patch

import pytest

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet, BalanceType
from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.assets.utils import _query_or_get_given_token_info, get_or_create_evm_token
from rotkehlchen.chain.ethereum.tokens import EthereumTokens
from rotkehlchen.chain.evm.constants import ERC1155_ABI, ZERO_ADDRESS
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.summer_fi.constants import CPT_SUMMER_FI
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from rotkehlchen.chain.evm.proxies_inquirer import ProxyType
from rotkehlchen.chain.evm.tokens import (
    ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT,
    TOKENS_IN_EVENTS_QUERY,
    EvmTokensWithProxies,
    generate_multicall_chunks,
    get_rpc_first_chunk_size_call_order,
    query_erc1155_balances,
    query_owned_erc721_tokens,
)
from rotkehlchen.chain.evm.types import NodeName, WeightedNode, string_to_evm_address
from rotkehlchen.chain.structures import EvmTokenDetectionData
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL, ONE, ZERO
from rotkehlchen.constants.assets import A_CRV, A_DAI, A_ETH, A_OMG, A_WETH, A_WETH_BASE
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.db.constants import EVM_ACCOUNTS_DETAILS_TOKENS
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError, RequestTooLargeError, TokenQueryFailed
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.observations import record_token_detection_observations
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.tests.utils.constants import A_GNOSIS_EURE, A_LPT
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import (
    EVM_TOKEN_KINDS_TYPE,
    SUPPORTED_CHAIN_IDS,
    ChainID,
    ChecksumEvmAddress,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.base.manager import BaseManager
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.evm.tokens import DetectedTokenBalancesType
    from rotkehlchen.chain.gnosis.manager import GnosisManager
    from rotkehlchen.db.dbhandler import DBHandler


ERC20_INFO_RESPONSE = ((True, b'\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x06'), (True, b'\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00 \x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x04USDT\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00'), (True, b'\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00 \x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\nTether USD\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00'))  # noqa: E501
ERC721_INFO_RESPONSE = ((True, b'\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00 \x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x06BLOCKS\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00'), (True, b'\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00 \x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\nArt Blocks\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00'))  # noqa: E501


@pytest.fixture(name='tokens')
def fixture_ethereumtokens(ethereum_inquirer, database, inquirer):  # pylint: disable=unused-argument
    return EthereumTokens(database, ethereum_inquirer)


def test_save_tokens_for_address_adds_missing_asset_identifier(database: DBHandler) -> None:
    address = make_evm_address()
    asset = Asset('eip155:1/erc20:0x0000000000000000000000000000000000001234')

    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[asset],
        )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?',
            (asset.identifier,),
        ).fetchone()[0] == 1


def test_add_tokens_for_address_adds_missing_asset_identifier(database: DBHandler) -> None:
    address = make_evm_address()
    asset = Asset('eip155:1/erc20:0x0000000000000000000000000000000000005678')

    with database.user_write() as write_cursor:
        database.add_tokens_for_address(
            write_cursor=write_cursor,
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[asset],
        )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?',
            (asset.identifier,),
        ).fetchone()[0] == 1


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_cached_tokens_detection_uses_cached_proxy_mapping_without_rpc(
        tokens: EthereumTokens,
        database: DBHandler,
) -> None:
    owner = make_evm_address()
    proxy = make_evm_address()
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=owner,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[A_DAI],
        )
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=proxy,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[A_WETH],
        )

    proxies_inquirer = tokens.evm_inquirer.proxies_inquirer
    with (
        patch.object(proxies_inquirer, 'get_or_query_ds_proxy', return_value={owner: {proxy}}),
        patch.object(proxies_inquirer, 'get_or_query_liquity_proxy', return_value={}),
        patch.object(proxies_inquirer, 'get_or_query_summer_fi_proxy', return_value={}),
    ):
        proxies_inquirer.query_address_for_proxies(owner)

    with patch.object(tokens.evm_inquirer, 'multicall') as multicall:
        detected_tokens = tokens.detect_tokens(only_cache=True, addresses=[owner])

    multicall.assert_not_called()
    assert (owner_tokens := detected_tokens[owner][0]) is not None
    assert set(owner_tokens) == {A_DAI, A_WETH}

    with database.user_write() as write_cursor:
        database.delete_data_for_evm_address(
            write_cursor=write_cursor,
            address=owner,
            blockchain=SupportedBlockchain.ETHEREUM,
        )
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM evm_account_proxies WHERE account=?',
            (owner,),
        ).fetchone()[0] == 0


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ignored_assets', [[A_LPT]])
@pytest.mark.parametrize('ethereum_modules', [['makerdao_vaults']])
@pytest.mark.parametrize('ethereum_accounts', [[
    '0x8d89170b92b2Be2C08d57C48a7b190a2f146720f',
    '0xB756AD52f3Bf74a7d24C67471E0887436936504C',
    '0xc32cac63823B556E6Ebf61bB74149f08Bf1AAb34',
]])
@pytest.mark.parametrize('mocked_proxies', [{
    'dsr': {
        '0xc32cac63823B556E6Ebf61bB74149f08Bf1AAb34': '0x394C1D68498DEB24AC9F5502DD5450a0353e17dc',
    },
}])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
@pytest.mark.freeze_time('2023-02-18 22:31:11 GMT')
def test_detect_tokens_for_addresses(rotkehlchen_api_server, ethereum_accounts):
    """
    Detect tokens, query balances and check that ignored assets are not queried.

    This is going to be a bit slow test since it actually queries etherscan without any mocks.
    By doing so we can test that the whole behavior with etherscan works fine and our
    chosen chunk length for it is also acceptable.

    USD price queries are mocked so we don't care about the result.
    Just check that all prices are included
    """
    addr1, addr2, addr3 = ethereum_accounts
    addr3_proxy = string_to_evm_address('0x394C1D68498DEB24AC9F5502DD5450a0353e17dc')
    addr1_proxy = string_to_evm_address('0x32C50edBF3ffEC14Fc345A399d1e52B2A9eFAAb3')
    a_aave_weth = Asset('eip155:1/erc20:0x4d5F47FA6A74757f35C14fD3a6Ef8E3C9BC514E8')
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen

    # Add a summer.fi proxy account creation event for proxy address detection
    with rotki.data.db.conn.write_ctx() as write_cursor:
        DBHistoryEvents(rotki.data.db).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.CREATE,
                asset=A_ETH,
                amount=ZERO,
                location_label=addr1,
                counterparty=CPT_SUMMER_FI,
                extra_data={'proxy_address': addr1_proxy},
            ),
        )

    tokens = rotki.chains_aggregator.ethereum.tokens
    tokens.evm_inquirer.multicall = MagicMock(side_effect=tokens.evm_inquirer.multicall)
    Inquirer.find_main_currency_prices = MagicMock(side_effect=Inquirer.find_main_currency_prices)
    with (
        patch(
            target='rotkehlchen.chain.evm.tokens.EvmTokens._query_new_tokens',
            wraps=super(EvmTokensWithProxies, tokens)._query_new_tokens,
        ) as query_new_tokens_patch,
        patch(
            target='rotkehlchen.chain.ethereum.tokens.EthereumTokens.maybe_detect_proxies_tokens',
            wraps=tokens.maybe_detect_proxies_tokens,
        ) as maybe_detect_proxies_tokens_patch,
        patch.object(tokens, '_query_accruing_token_indices_for_detected', return_value={}),
        patch(
            target='rotkehlchen.globaldb.handler.GlobalDBHandler.get_token_detection_data',
            side_effect=lambda *args, **kwargs: ([  # mock the returned list to avoid changing this test with every assets version  # noqa: E501
                EvmTokenDetectionData(
                    identifier=A_WETH.identifier,
                    address=string_to_evm_address('0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2'),
                    decimals=18,
                ), EvmTokenDetectionData(
                    identifier=A_LPT.identifier,
                    address=string_to_evm_address('0x58b6A8A3302369DAEc383334672404Ee733aB239'),
                    decimals=18,
                ), EvmTokenDetectionData(
                    identifier=A_OMG.identifier,
                    address=string_to_evm_address('0xd26114cd6EE289AccF82350c8d8487fedB8A0C07'),
                    decimals=18,
                ), EvmTokenDetectionData(
                    identifier=A_DAI.identifier,
                    address=string_to_evm_address('0x6B175474E89094C44Da98b954EedeAC495271d0F'),
                    decimals=18,
                ), EvmTokenDetectionData(
                    identifier=a_aave_weth.identifier,
                    address=string_to_evm_address('0x4d5F47FA6A74757f35C14fD3a6Ef8E3C9BC514E8'),
                    decimals=18,
                ),
            ], []),
        ),
    ):
        detection_result = tokens.detect_tokens(False, [addr1, addr2, addr3])

    assert query_new_tokens_patch.call_count == 2  # once for normal addresses, once for the proxy
    # first called for normal addresses (uses positional arg)
    assert query_new_tokens_patch.call_args_list[0] == call([addr1, addr2, addr3])
    # then called for the proxy addresses (uses kwarg, addresses may not always be in the same order)  # noqa: E501
    assert set(query_new_tokens_patch.call_args_list[1].kwargs['addresses']) == {addr1_proxy, addr3_proxy}  # noqa: E501
    assert maybe_detect_proxies_tokens_patch.call_count == 1  # ensure this isn't called again when detecting tokens for the proxy.  # noqa: E501

    assert A_WETH in detection_result[addr3][0], 'WETH is owned by the proxy, but should be returned in the proxy owner address'  # noqa: E501
    assert a_aave_weth in detection_result[addr1][0], 'aave WETH is owned by the summer fi proxy but should be returned in the proxy owner address'  # noqa: E501
    assert tokens.evm_inquirer.multicall.call_count == 0, 'multicall should not be used for tokens detection'  # noqa: E501

    with rotki.data.db.conn.write_ctx() as write_cursor:
        write_cursor.execute(  # Add a token that there are no actual balances for
            'INSERT OR REPLACE INTO evm_accounts_details '
            '(account, chain_id, key, value) VALUES (?, ?, ?, ?)',
            (addr1, ChainID.ETHEREUM.serialize_for_db(), EVM_ACCOUNTS_DETAILS_TOKENS, A_CRV.identifier),  # noqa: E501
        )

    result, token_usd_prices = tokens.query_tokens_for_addresses(
        [addr1, addr2, addr3, addr3_proxy],
    )
    assert tokens.evm_inquirer.multicall.call_count >= 1, 'multicall should have been used for balances query'  # noqa: E501
    assert len(result[addr1]) >= 1
    balance = result[addr1][A_OMG]
    assert isinstance(balance, FVal)
    assert balance == FVal('0.036108311660753218')
    assert len(result[addr2]) >= 1
    assert len(result[addr3]) >= 1
    assert len(result[addr3_proxy]) >= 1
    assert A_WETH in result[addr3_proxy], 'WETH (which is owned by the proxy) is in the result of the proxy'  # noqa: E501
    assert A_WETH not in result[addr3], 'WETH is not in the result of the proxy owner address'

    # test that ignored assets are not queried
    assert A_LPT not in result[addr1] and A_LPT not in result[addr2]
    found_tokens = set(result[addr1].keys()).union(
        set(result[addr2].keys()),
    ).union(
        set(result[addr3].keys()),
    ).union(
        set(result[addr3_proxy].keys()),
    )
    assert len(token_usd_prices) == len(found_tokens)

    # Confirm that prices were not queried for a token in evm_accounts_details that has no balance.
    assert A_CRV not in found_tokens
    assert all(asset in found_tokens for asset in Inquirer.find_main_currency_prices.call_args_list[0][0][0])  # noqa: E501


def test_generate_chunks():
    generated_chunks = generate_multicall_chunks(
        chunk_length=17,
        addresses_to_tokens={
            'acc1': ['token1'],
            'acc2': ['token2', 'token3', 'token4', 'token5', 'token6'],
            'acc3': ['token7', 'token8', 'token9', 'token10', 'token11', 'token12', 'token13', 'token14', 'token15', 'token16'],  # noqa: E501
        },
    )
    expected_chunks = [
        [
            ('acc1', ['token1']),
            ('acc2', ['token2', 'token3']),
        ],
        [
            ('acc2', ['token4', 'token5', 'token6']),
        ],
        [
            ('acc3', ['token7', 'token8', 'token9', 'token10', 'token11', 'token12', 'token13', 'token14', 'token15', 'token16']),  # noqa: E501
        ],
    ]
    assert generated_chunks == expected_chunks


def test_get_rpc_first_chunk_size_call_order_uses_rpc_order_when_disconnected() -> None:
    rpc_node_1 = MagicMock(name='rpc_node_1')
    rpc_node_2 = MagicMock(name='rpc_node_2')
    evm_inquirer = MagicMock()
    evm_inquirer.connected_to_any_node.return_value = False
    evm_inquirer.default_call_order.return_value = [rpc_node_1, rpc_node_2]
    evm_inquirer.indexers_node = MagicMock(name='indexer_node')

    chunk_size, returned_call_order = get_rpc_first_chunk_size_call_order(
        evm_inquirer=evm_inquirer,
        web3_node_chunk_size=999,
    )

    evm_inquirer.default_call_order.assert_called_once_with(skip_indexers=True)
    assert chunk_size == 999
    assert returned_call_order == [rpc_node_1, rpc_node_2, evm_inquirer.indexers_node]


def test_get_rpc_first_chunk_size_call_order_uses_indexer_when_no_rpc_nodes() -> None:
    evm_inquirer = MagicMock()
    evm_inquirer.connected_to_any_node.return_value = False
    evm_inquirer.default_call_order.return_value = []
    evm_inquirer.INDEXER_CHUNK_SIZE = 111
    evm_inquirer.chain_id = ChainID.HYPERLIQUID
    evm_inquirer.indexers_node = MagicMock()

    chunk_size, returned_call_order = get_rpc_first_chunk_size_call_order(
        evm_inquirer=evm_inquirer,
        web3_node_chunk_size=999,
    )

    evm_inquirer.default_call_order.assert_called_once_with(skip_indexers=True)
    assert chunk_size == 111
    assert returned_call_order == [evm_inquirer.indexers_node]


def test_get_token_balances_propagates_request_too_large(tokens: EthereumTokens) -> None:
    detection_data = EvmTokenDetectionData(
        identifier='eip155:1/erc20:0x0000000000000000000000000000000000000001',
        address=string_to_evm_address('0x0000000000000000000000000000000000000001'),
        decimals=18,
    )
    with patch.object(
        tokens.evm_inquirer, 'call_contract',
        side_effect=RequestTooLargeError('out of gas'),
    ), pytest.raises(RequestTooLargeError):
        tokens.get_token_balances(
            address=make_evm_address(),
            tokens=[detection_data],
            call_order=[],
        )


@pytest.mark.parametrize(('count', 'maximum', 'sizes'), [
    (0, 460, []), (1, 460, [1]), (459, 460, [459]), (460, 460, [460]),
    (461, 460, [231, 230]), (920, 460, [460, 460]), (921, 460, [307] * 3),
    (956, 920, [478, 478]), (5780, 920, [826] * 5 + [825] * 2),
    (725, 25, [25] * 29),
])
def test_balanced_detection_chunks(
        tokens: EthereumTokens,
        count: int,
        maximum: int,
        sizes: list[int],
) -> None:
    candidates = [
        EvmTokenDetectionData(identifier=str(i), address=ZERO_ADDRESS, decimals=18)
        for i in range(count)
    ]
    with patch.object(tokens, 'get_token_balances', return_value={}) as get_balances:
        result = tokens._query_chunks(make_evm_address(), candidates, maximum, [])

    assert result.had_failures is False
    chunks = [entry.kwargs['tokens'] for entry in get_balances.call_args_list]
    assert [len(chunk) for chunk in chunks] == sizes
    assert [token for chunk in chunks for token in chunk] == candidates


def test_query_chunks_retries_with_smaller_chunks(tokens: EthereumTokens) -> None:
    token_data = [
        EvmTokenDetectionData(
            identifier=f'eip155:1/erc20:0x{i:040x}',
            address=string_to_evm_address(f'0x{i:040x}'),
            decimals=18,
        ) for i in range(1, 6)
    ]
    queried_chunk_sizes: list[int] = []
    tokens.INDEXER_CHUNK_SIZE = 2

    def mocked_get_token_balances(
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            call_order: list[Any],
            **kwargs: object,
    ) -> dict[Asset, FVal]:
        queried_chunk_sizes.append(len(tokens))
        if len(tokens) > 2:
            raise RequestTooLargeError('chunk too big')

        return {}

    with patch.object(tokens, 'get_token_balances', side_effect=mocked_get_token_balances):
        result = tokens._query_chunks(
            address=make_evm_address(),
            tokens=token_data,
            chunk_size=4,
            call_order=[],
        )

    assert result.balances == {}
    assert result.had_failures is False
    assert queried_chunk_sizes == [3, 2, 2, 1]


@pytest.mark.parametrize('successful_chunks', [0, 1])
@pytest.mark.parametrize('indexer', [False, True])
def test_query_chunks_stops_on_remote_error(
        tokens: EthereumTokens,
        successful_chunks: int,
        indexer: bool,
) -> None:
    """The sole caller discards the whole address, including any earlier successes."""
    candidates = [EvmTokenDetectionData(A_DAI.identifier, ZERO_ADDRESS, 18)] * 5780
    with patch.object(tokens, 'get_token_balances', side_effect=[
        *[{A_DAI: ONE}] * successful_chunks,
        RemoteError('all nodes failed', cause=FailureCause.NETWORK),
    ]) as query:
        result = tokens._query_chunks(
            address=make_evm_address(),
            tokens=candidates,
            chunk_size=tokens.INDEXER_CHUNK_SIZE if indexer else 460,
            call_order=[tokens.evm_inquirer.indexers_node] if indexer else [],
        )

    assert result.had_failures is True
    assert result.balances == {}
    assert query.call_count == successful_chunks + 1


def _scanner_node() -> WeightedNode:
    return WeightedNode(
        NodeName('rpc', 'https://rpc.invalid', False, SupportedBlockchain.ETHEREUM),
        True,
        ONE,
    )


def test_query_chunks_retries_with_reduced_rpc_chunks(tokens: EthereumTokens) -> None:
    """Ensure oversized RPC chunks are retried with smaller RPC-sized chunks first.

    This test does not assert indexer-only fallback. It verifies the split sequence keeps the
    original RPC-first call order while reducing chunk size (150 -> 75 + 75).
    """
    token_data = [
        EvmTokenDetectionData(
            identifier=f'eip155:1/erc20:{(address := make_evm_address())}',
            address=address,
            decimals=18,
        ) for _ in range(150)
    ]
    rpc_call_order = [_scanner_node(), tokens.evm_inquirer.indexers_node]
    queried_calls: list[tuple[int, list[Any]]] = []

    def mocked_get_token_balances(
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            call_order: list[Any],
            **kwargs: object,
    ) -> dict[Asset, FVal]:
        queried_calls.append((len(tokens), call_order))
        if call_order == rpc_call_order and len(tokens) > ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT:
            raise RequestTooLargeError('chunk too big for fallback indexer')

        return {}

    with patch.object(tokens, 'get_token_balances', side_effect=mocked_get_token_balances):
        result = tokens._query_chunks(
            address=make_evm_address(),
            tokens=token_data,
            chunk_size=460,
            call_order=rpc_call_order,
        )

    assert result.balances == {}
    assert result.had_failures is False
    assert queried_calls[0] == (150, rpc_call_order)
    assert queried_calls[1] == (75, rpc_call_order)
    assert queried_calls[2] == (75, rpc_call_order)


def test_query_chunks_prefers_rpc_split(tokens: EthereumTokens) -> None:
    """Ensure RequestTooLargeError triggers RPC-path splitting before any indexer-only fallback.

    The test forces an oversize failure for RPC-sized chunks and verifies follow-up retries
    continue using the original RPC-first call order (not `[indexers_node]`).
    """
    token_data = [
        EvmTokenDetectionData(
            identifier=f'eip155:1/erc20:{(address := make_evm_address())}',
            address=address,
            decimals=18,
        ) for _ in range(150)
    ]
    rpc_node = _scanner_node()
    call_order = [rpc_node, tokens.evm_inquirer.indexers_node]
    queried_call_orders: list[list[Any]] = []

    def mocked_get_token_balances(
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            call_order: list[Any],
            **kwargs: object,
    ) -> dict[Asset, FVal]:
        queried_call_orders.append(call_order)
        if len(tokens) > ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT:
            raise RequestTooLargeError('too large on first pass')

        return {Asset(tokens[0].identifier): ONE}

    with patch.object(tokens, 'get_token_balances', side_effect=mocked_get_token_balances):
        result = tokens._query_chunks(
            address=make_evm_address(),
            tokens=token_data,
            chunk_size=460,
            call_order=call_order,
        )

    assert len(result.balances) >= 1
    assert result.had_failures is False
    assert all(x != [tokens.evm_inquirer.indexers_node] for x in queried_call_orders)


def test_query_chunks_uses_indexer_chunk_size_before_single_token_fallback(tokens: EthereumTokens) -> None:  # noqa: E501
    token_data = [
        EvmTokenDetectionData(
            identifier=f'eip155:1/erc20:{(address := make_evm_address())}',
            address=address,
            decimals=18,
        ) for _ in range(120)
    ]
    rpc_call_order = [_scanner_node()]
    queried_calls: list[tuple[int, list[Any]]] = []

    def mocked_get_token_balances(
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            call_order: list[Any],
            **kwargs: object,
    ) -> dict[Asset, FVal]:
        queried_calls.append((len(tokens), call_order))
        if call_order == rpc_call_order:
            raise RequestTooLargeError('rpc too large')

        return {}

    with patch.object(tokens, 'get_token_balances', side_effect=mocked_get_token_balances):
        result = tokens._query_chunks(
            address=make_evm_address(),
            tokens=token_data,
            chunk_size=460,
            call_order=rpc_call_order,
        )

    assert result.balances == {}
    assert result.had_failures is False
    indexer_calls = [
        size for size, used_call_order in queried_calls
        if used_call_order == [tokens.evm_inquirer.indexers_node]
    ]
    assert indexer_calls == [60, 60]
    assert all(size <= tokens.INDEXER_CHUNK_SIZE for size in indexer_calls)
    assert all(size > 1 for size in indexer_calls)


def test_query_new_tokens_keeps_cache_on_failures(tokens: EthereumTokens) -> None:
    tracked_address = make_evm_address()
    existing_token = A_DAI

    with tokens.db.user_write() as write_cursor:
        tokens.db.save_tokens_for_address(
            write_cursor=write_cursor,
            address=tracked_address,
            blockchain=tokens.evm_inquirer.blockchain,
            tokens=[existing_token],
        )

    with (
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(
            tokens,
            '_detect_tokens',
            return_value=({tracked_address: []}, {tracked_address}, {}),
        ),
        patch.object(tokens, 'maybe_detect_proxies_tokens', return_value=None),
    ):
        tokens._query_new_tokens(addresses=[tracked_address])

    with tokens.db.conn.read_ctx() as cursor:
        saved_tokens, _ = tokens.db.get_tokens_for_address(
            cursor=cursor,
            address=tracked_address,
            blockchain=tokens.evm_inquirer.blockchain,
            token_exceptions=tokens._per_chain_token_exceptions(),
        )

    assert saved_tokens is not None
    assert saved_tokens == [existing_token]


def test_query_new_tokens_skips_save_on_partial_failures(tokens: EthereumTokens) -> None:
    tracked_address = make_evm_address()
    existing_token = A_DAI
    partial_token = A_WETH

    with tokens.db.user_write() as write_cursor:
        tokens.db.save_tokens_for_address(
            write_cursor=write_cursor,
            address=tracked_address,
            blockchain=tokens.evm_inquirer.blockchain,
            tokens=[existing_token],
        )

    with (
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(
            tokens,
            '_detect_tokens',
            return_value=({tracked_address: [partial_token]}, {tracked_address}, {}),
        ),
        patch.object(tokens, 'maybe_detect_proxies_tokens', return_value=None),
    ):
        tokens._query_new_tokens(addresses=[tracked_address])

    with tokens.db.conn.read_ctx() as cursor:
        saved_tokens, _ = tokens.db.get_tokens_for_address(
            cursor=cursor,
            address=tracked_address,
            blockchain=tokens.evm_inquirer.blockchain,
            token_exceptions=tokens._per_chain_token_exceptions(),
        )

    assert saved_tokens is not None
    assert saved_tokens == [existing_token]


def test_last_queried_ts(tokens, freezer):
    """
    Checks that after detecting evm tokens last_queried_timestamp is updated and there
    are no duplicates.
    Note: It is hard to VCR because https://github.com/orgs/rotki/projects/11/views/2?pane=issue&itemId=70915550
    """
    # We don't need to query the chain here, so mock tokens list
    evm_tokens_patch = patch(
        'rotkehlchen.globaldb.handler.GlobalDBHandler.get_token_detection_data',
        new=lambda chain_id=ChainID.ETHEREUM, exceptions=None, protocol=None: ([], []),
    )
    beginning = ts_now()
    address = '0x4bBa290826C253BD854121346c370a9886d1bC26'
    with evm_tokens_patch:
        # Detect for the first time
        tokens.detect_tokens(
            only_cache=False,
            addresses=[address],
        )
        with tokens.db.conn.read_ctx() as cursor:
            after_first_query = cursor.execute(
                'SELECT key, value FROM evm_accounts_details',
            ).fetchall()
            assert len(after_first_query) == 1
            assert after_first_query[0][0] == 'last_queried_timestamp'
            assert int(after_first_query[0][1]) >= beginning

        continuation = beginning + 10
        freezer.move_to(datetime.datetime.fromtimestamp(continuation, tz=datetime.UTC))
        # Detect again
        tokens.detect_tokens(
            only_cache=False,
            addresses=['0x4bBa290826C253BD854121346c370a9886d1bC26'],
        )

        with tokens.db.conn.read_ctx() as cursor:
            # Check that last_queried_timestamp was updated and that there are no duplicates
            after_second_query = cursor.execute(
                'SELECT key, value FROM evm_accounts_details',
            ).fetchall()
            assert len(after_second_query) == 1
            assert after_second_query[0][0] == 'last_queried_timestamp'
            assert int(after_second_query[0][1]) >= continuation


@pytest.mark.parametrize('has_tokens', [False, True])
@pytest.mark.parametrize('detection_failed', [False, True])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_query_new_tokens_preserves_native_balance(
        tokens: EthereumTokens,
        has_tokens: bool,
        detection_failed: bool,
) -> None:
    """Refreshing ERC20 detection must preserve the separately queried native balance."""
    address = make_evm_address()
    blockchain = SupportedBlockchain.ETHEREUM
    native_balance = Balance(amount=FVal('2'))
    account_balances = BalanceSheet()
    account_balances.assets[A_ETH][DEFAULT_BALANCE_LABEL] = native_balance
    token_balances = {A_DAI.resolve_to_evm_token(): FVal('12')} if has_tokens else {}
    with tokens.db.user_write() as write_cursor:
        tokens.db.set_blockchain_balances_cache(
            write_cursor=write_cursor,
            blockchain=blockchain,
            balances={address: account_balances},
        )

    with (
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(tokens, '_detect_tokens', return_value=(
            {address: list(token_balances)},
            {address} if detection_failed else set(),
            {address: token_balances},
        )),
        patch.object(tokens, 'maybe_detect_proxies_tokens', return_value=None),
    ):
        tokens._query_new_tokens(addresses=[address])

    with tokens.db.conn.read_ctx() as cursor:
        balances = tokens.db.get_blockchain_balances_cache(cursor, blockchain=blockchain)

    assert balances.eth[address].assets[A_ETH][DEFAULT_BALANCE_LABEL] == native_balance


def test_query_new_tokens_caches_balances_without_duplicates(tokens: EthereumTokens) -> None:
    tracked_address = make_evm_address()
    detected_balance = FVal('12.34')
    detected_token = EvmToken(A_DAI.identifier)
    first_detected_balances = {
        tracked_address: {
            detected_token: detected_balance,
        },
    }
    second_detected_balances: dict[ChecksumEvmAddress, dict[EvmToken, FVal]] = {
        tracked_address: {},
    }
    chain = tokens.evm_inquirer.blockchain.serialize()
    category = BalanceType.ASSET.serialize_for_db()

    with tokens.db.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO blockchain_balances_cache('
            'blockchain, address, asset, label, category, amount'
            ') VALUES (?, ?, ?, ?, ?, ?)',
            (chain, tracked_address, A_WETH.identifier, 'protocol label', category, '1'),
        )

    with (
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(
            tokens,
            '_detect_tokens',
            side_effect=[
                ({tracked_address: [detected_token]}, set(), first_detected_balances),
                ({tracked_address: []}, set(), second_detected_balances),
            ],
        ),
        patch.object(tokens, 'maybe_detect_proxies_tokens', return_value=None),
    ):
        tokens._query_new_tokens(addresses=[tracked_address])
        tokens._query_new_tokens(addresses=[tracked_address])

    with tokens.db.conn.read_ctx() as cursor:
        cached_rows = cursor.execute(
            'SELECT asset, label, amount FROM blockchain_balances_cache WHERE blockchain=? '
            'AND address=? ORDER BY asset, label',
            (chain, tracked_address),
        ).fetchall()

    assert len(cached_rows) == 1
    assert cached_rows[0] == (A_WETH.identifier, 'protocol label', '1')


def test_query_new_tokens_caches_protocol_and_liability_balances(tokens: EthereumTokens) -> None:
    tracked_address = make_evm_address()
    aave_token = EvmToken('eip155:1/erc20:0x98C23E9d8f34FEFb1B7BD6a91B7FF122F4e16F5c')
    debt_token = EvmToken('eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004')
    detected_balances = {
        tracked_address: {
            aave_token: FVal('1.2'),
            debt_token: FVal('3.4'),
        },
    }
    chain = tokens.evm_inquirer.blockchain.serialize()

    with (
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(
            tokens,
            '_detect_tokens',
            return_value=({tracked_address: [aave_token, debt_token]}, set(), detected_balances),
        ),
        patch.object(tokens, '_query_accruing_token_indices_for_detected', return_value={}),
        patch.object(tokens, 'maybe_detect_proxies_tokens', return_value=None),
    ):
        tokens._query_new_tokens(addresses=[tracked_address])

    with tokens.db.conn.read_ctx() as cursor:
        cached_rows = cursor.execute(
            'SELECT asset, label, category, amount FROM blockchain_balances_cache '
            'WHERE blockchain=? AND address=? ORDER BY asset',
            (chain, tracked_address),
        ).fetchall()

    assert cached_rows == [
        (debt_token.identifier, CPT_AAVE_V3, BalanceType.LIABILITY.serialize_for_db(), '3.4'),
        (aave_token.identifier, CPT_AAVE_V3, BalanceType.ASSET.serialize_for_db(), '1.2'),
    ]


def test_cache_is_per_token_type(ethereum_inquirer):
    """This test makes sure that different info cache is used per token type."""
    address = make_evm_address()

    def query_token_info(token_kind):
        """
        Util function to request token info. Doesn't pass name, symbol or decimals because they
        should be retrieved from the chain (chain calls are mocked below).
        """
        return _query_or_get_given_token_info(
            chain_inquirer=ethereum_inquirer,
            address=address,
            name=None,
            symbol=None,
            decimals=None,
            token_kind=token_kind,
        )

    def patch_multicall_2(return_value):
        """
        This patch method together with ERC20_INFO_RESPONSE and ERC721_INFO_RESPONSE mocks
        tokens info.
        """
        return patch.object(
            ethereum_inquirer,
            'multicall_2',
            return_value=return_value,
        )

    with patch_multicall_2(ERC20_INFO_RESPONSE):
        erc20_token_data = query_token_info(TokenKind.ERC20)

    with patch_multicall_2(ERC721_INFO_RESPONSE):
        erc721_token_data = query_token_info(TokenKind.ERC721)

    with patch.object(  # disable chain calls
        ethereum_inquirer,
        'multicall_2',
        new=MagicMock(side_effect=AssertionError('Chain calls should not be made')),
    ):
        erc20_cached_data = query_token_info(TokenKind.ERC20)
        erc721_cached_data = query_token_info(TokenKind.ERC721)

    assert erc20_token_data == erc20_cached_data == ('Tether USD', 'USDT', 6, TokenKind.ERC20, frozenset())  # noqa: E501
    assert erc721_token_data == erc721_cached_data == ('Art Blocks', 'BLOCKS', 0, TokenKind.ERC721, frozenset())  # noqa: E501


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_old_curve_gauge(ethereum_inquirer: EthereumInquirer):
    """Test that querying new and old gauges get the data correctly.
    Old one should pick the default values provided and the new one should
    get the values from the chain
    """
    # old gauge
    gauge_address = string_to_evm_address('0xC2b1DF84112619D190193E48148000e3990Bf627')
    with suppress(InputError):
        GlobalDBHandler.delete_asset_by_identifier(evm_address_to_identifier(
            address=gauge_address,
            chain_id=ChainID.ETHEREUM,
        ))

    gauge_token = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_address=gauge_address,
        chain_id=ethereum_inquirer.chain_id,
        evm_inquirer=ethereum_inquirer,
        decimals=18,
        name='USDK Gauge Deposit',
        symbol='USDK curve-gauge',
    )
    assert gauge_token.name == 'USDK Gauge Deposit'
    assert gauge_token.symbol == 'USDK curve-gauge'
    assert gauge_token.decimals == 18

    # new gauge
    gauge_address = string_to_evm_address('0x182B723a58739a9c974cFDB385ceaDb237453c28')
    with suppress(InputError):
        GlobalDBHandler.delete_asset_by_identifier(evm_address_to_identifier(
            address=gauge_address,
            chain_id=ChainID.ETHEREUM,
        ))

    gauge_token = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_address=gauge_address,
        chain_id=ethereum_inquirer.chain_id,
        evm_inquirer=ethereum_inquirer,
        fallback_decimals=18,
        fallback_name='stETH Gauge Deposit',
        fallback_symbol='stETH curve-gauge',
    )
    assert gauge_token.name == 'Curve.fi steCRV Gauge Deposit'
    assert gauge_token.symbol == 'steCRV-gauge'
    assert gauge_token.decimals == 18


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_chain_is_not_queried_when_details(ethereum_inquirer: EthereumInquirer):
    """Test that if we provide the values of name, decimals and symbol we don't query
    the chain without need
    """
    lido_address = string_to_evm_address('0x5A98FcBEA516Cf06857215779Fd812CA3beF1B32')
    with suppress(InputError):
        GlobalDBHandler.delete_asset_by_identifier(evm_address_to_identifier(
            address=lido_address,
            chain_id=ChainID.ETHEREUM,
        ))

    with patch(
        'rotkehlchen.assets.utils._query_or_get_given_token_info',
        side_effect=_query_or_get_given_token_info,
    ) as patched_query:
        new_token = get_or_create_evm_token(
            userdb=ethereum_inquirer.database,
            evm_address=lido_address,
            chain_id=ethereum_inquirer.chain_id,
            evm_inquirer=ethereum_inquirer,
            decimals=17,
            name='new LDO',
            symbol='nLDO',
        )
        assert patched_query.call_count == 0

    assert new_token.name == 'new LDO'
    assert new_token.symbol == 'nLDO'
    assert new_token.decimals == 17


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0x7bF5421a72E9bcDA25A706450af95D5645C9d33f']])
def test_monerium_queries(
        gnosis_manager: GnosisManager,
        gnosis_accounts: list[ChecksumEvmAddress],
        inquirer: Inquirer,
        allow_gnosis_etherscan: None,
):
    """Test that we query balances for the new monerium eure but not the old one"""
    new_eure = get_or_create_evm_token(  # ensure that the new eure is in the db
        userdb=gnosis_manager.node_inquirer.database,
        evm_address=string_to_evm_address('0x420CA0f9B9b604cE0fd9C18EF134C705e5Fa3430'),
        chain_id=(chain_id := gnosis_manager.node_inquirer.chain_id),
        evm_inquirer=gnosis_manager.node_inquirer,
    )
    with patch(
        'rotkehlchen.globaldb.handler.GlobalDBHandler.get_token_detection_data',
        new=lambda *args, **kwargs: ([
            EvmTokenDetectionData(
                identifier=new_eure.identifier,
                address=new_eure.evm_address,
                decimals=new_eure.decimals,  # type: ignore
            ), EvmTokenDetectionData(
                identifier=A_GNOSIS_EURE.identifier,
                address=string_to_evm_address('0xcB444e90D8198415266c6a2724b7900fb12FC56E'),
                decimals=18,
            ),
        ], []),
    ):
        tokens = gnosis_manager.tokens.detect_tokens(
            only_cache=False,
            addresses=gnosis_accounts,
        )[gnosis_accounts[0]][0]
        assert new_eure in tokens  # type: ignore

    # insert the old eure and see that is not queried
    with gnosis_manager.node_inquirer.database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO evm_accounts_details '
            '(account, chain_id, key, value) VALUES (?, ?, ?, ?)',
            (
                gnosis_accounts[0],
                chain_id.serialize_for_db(),
                EVM_ACCOUNTS_DETAILS_TOKENS,
                A_GNOSIS_EURE.identifier,
            ),
        )

    tokens_second_query = gnosis_manager.tokens.query_tokens_for_addresses(
        addresses=gnosis_accounts,
    )[0][gnosis_accounts[0]]
    assert new_eure in tokens_second_query
    assert A_GNOSIS_EURE not in tokens_second_query


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xbe4f0cdf3834bD876813A1037137DcFAD79AcD99']])
def test_erc721_token_ownership_verification(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
):
    """Test that when a user has historical events for two NFTs from the same collection
    but only currently owns one, we correctly identify only the currently owned NFT.
    """
    token_7776 = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_inquirer=ethereum_inquirer,
        evm_address=(collection_address := string_to_evm_address('0xD3D9ddd0CF0A5F0BFB8f7fcEAe075DF687eAEBaB')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='7776',
    )
    token_7809 = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_inquirer=ethereum_inquirer,
        evm_address=collection_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='7809',
    )
    # regression test: broken erc721 implementations to ensure token detection
    # doesn't fail when ownerOf calls return empty or fail
    broken_erc721_token_1 = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_address=string_to_evm_address('0x0E3A2A1f2146d86A604adc220b4967A898D7Fe07'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='1',
        name='BROKEN #1',
        symbol='BROKEN',
    )
    broken_erc721_token_2 = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_address=string_to_evm_address('0xFaC7BEA255a6990f749363002136aF6556b31e04'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='2',
        name='BROKEN #2',
        symbol='BROKEN',
    )

    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='xxx',
                sequence_index=0,
                timestamp=TimestampMS(1645260370000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                location_label=(user_address := ethereum_accounts[0]),
                amount=ONE,
                asset=token_7776,
            ), HistoryEvent(
                group_identifier='xxy',
                sequence_index=0,
                timestamp=TimestampMS(1645260470000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                amount=ONE,
                location_label=user_address,
                asset=token_7776,
            ), HistoryEvent(
                group_identifier='xyx',
                sequence_index=0,
                timestamp=TimestampMS(1645260570000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=ONE,
                location_label=user_address,
                asset=token_7776,
            ), HistoryEvent(
                group_identifier='yxx',
                sequence_index=0,
                timestamp=TimestampMS(1645260670000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=ONE,
                location_label=user_address,
                asset=token_7809,
            ), HistoryEvent(
                group_identifier='yyx',
                sequence_index=0,
                timestamp=TimestampMS(1645260770000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                amount=ONE,
                location_label=user_address,
                asset=token_7809,
            ), HistoryEvent(
                group_identifier='yyy',
                sequence_index=0,
                timestamp=TimestampMS(1645260870000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=ONE,
                location_label=user_address,
                asset=token_7809,
            ), HistoryEvent(
                group_identifier='1x',
                sequence_index=0,
                timestamp=TimestampMS(1645360870000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=ONE,
                location_label=user_address,
                asset=broken_erc721_token_1,
            ), HistoryEvent(
                group_identifier='2x',
                sequence_index=0,
                timestamp=TimestampMS(1645460870000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=ONE,
                location_label=user_address,
                asset=broken_erc721_token_2,
            )],
        )

    # regression test: dai token added here to ensure detected erc20 tokens
    # aren't removed when erc721 tokens are detected
    # see https://github.com/orgs/rotki/projects/11/views/2?pane=issue&itemId=112828923
    with patch(
            'rotkehlchen.chain.ethereum.tokens.EthereumTokens._detect_tokens',
            return_value=(
                defaultdict(list, {ethereum_accounts[0]: [A_DAI]}),
                set(),
                {ethereum_accounts[0]: {A_DAI: ONE}},
            ),
    ):
        user_tokens = EthereumTokens(database, ethereum_inquirer).detect_tokens(
            only_cache=False,
            addresses=ethereum_accounts,
        )
        assert user_tokens[user_address][0] == [A_DAI, token_7776]


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_uniswap_v3_inconsistent_enumeration(
        tokens: EthereumTokens,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Transfers can change an index already read, even when the NFT count stays the same."""
    with (
        patch('rotkehlchen.chain.evm.tokens.NFT_CALLS_CHUNK_SIZE', 2),
        patch.object(tokens.evm_inquirer, 'call_contract', return_value=3) as balance,
        patch.object(tokens.evm_inquirer, 'multicall_specific') as query,
        patch.object(tokens.evm_inquirer, 'multicall') as verify,
    ):
        owner = bytes.fromhex((address := ethereum_accounts[0])[2:]).rjust(32, b'\x00')
        three = (3).to_bytes(32)
        query.side_effect = [[(1,), (2,)], [(3,)]]
        verify.side_effect = [[three, owner, owner], [three, owner]]
        assert tokens.detect_uniswap_v3_positions(address) == 3
        cached, _ = tokens.detect_tokens(True, [address])[address]
        assert cached is not None and len(cached) == 3

        for count, batches, checks in (
                (3, [[(1,)], [(2,), (4,)]], []),  # short batch followed by extra result
                (3, [[(1,), (2,)], [(4,)]], [[three, bytes(32), owner]]),
                (3, [[(1,), (2,)], [(4,)]], [[three, owner]]),
                (2, [[(1,), (2,)]], [[three, owner, owner]]),
                (2 ** 256 - 1, [], []),
        ):
            balance.return_value = count
            query.side_effect = batches
            verify.side_effect = checks
            with pytest.raises(RemoteError, match='Incomplete Uniswap V3'):
                tokens.detect_uniswap_v3_positions(address)
            assert tokens.detect_tokens(True, [address])[address][0] == cached


@pytest.mark.parametrize('base_accounts', [[make_evm_address(), make_evm_address()]])
@pytest.mark.parametrize('number_of_eth_accounts', [3])
@pytest.mark.parametrize('via_proxy', [False, True])
def test_overlapping_position_detection(
        tokens: EthereumTokens,
        ethereum_accounts: list[ChecksumEvmAddress],
        via_proxy: bool,
        base_manager: BaseManager,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    """Redetection with an older candidate list must not erase a successful position search."""
    owner, proxy, unrelated = ethereum_accounts
    proxies = {
        proxy_type: {owner: {proxy}} if proxy_type == ProxyType.DS else {}
        for proxy_type in ProxyType
    }
    detector = tokens if via_proxy else base_manager.tokens
    address, other = (proxy, unrelated) if via_proxy else base_accounts
    weth = A_WETH if via_proxy else A_WETH_BASE
    scanning, resume, searching = Event(), Event(), Event()

    def scan(addresses: list[ChecksumEvmAddress], **_kwargs: Any) -> tuple[
            dict[ChecksumEvmAddress, list[Asset]],
            set[ChecksumEvmAddress],
            DetectedTokenBalancesType,
    ]:
        if address in addresses:
            scanning.set()
            assert resume.wait(timeout=10)
        return {addresses[0]: [weth]}, set(), {addresses[0]: {weth: ONE}}

    def search() -> int:
        searching.set()
        return detector.detect_uniswap_v3_positions(address)

    with (
        patch.object(
            tokens.evm_inquirer.proxies_inquirer,
            'get_accounts_having_proxy',
            return_value=proxies,
        ),
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(detector, '_detect_tokens', side_effect=scan),
        patch.object(
            detector,
            '_query_uniswap_v3_positions',
            side_effect=lambda _, owner: [123, 456] if owner == address else [789],
        ),
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        detection = pool.submit(
            detector.detect_tokens, False, [owner if via_proxy else address],
        )
        try:
            assert scanning.wait(timeout=5)
            discovery = pool.submit(search)
            assert searching.wait(timeout=5)
            assert pool.submit(detector.detect_uniswap_v3_positions, other).result(timeout=5) == 1
            wait([discovery], timeout=0.5)  # let an unguarded scan finish before redetection
        finally:
            resume.set()
        detection.result(timeout=5)
        assert discovery.result(timeout=5) == 2

    cached, _ = detector.detect_tokens(True, [address])[address]
    assert cached is not None and weth in cached
    assert {token.symbol for token in cached if token != weth} == {
        'UNI-V3-POS-123', 'UNI-V3-POS-456',
    }


def test_erc721_detection_appends_only_missing_uniswap_positions(
        tokens: EthereumTokens,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Cached positions supplement history without changing the order of ownership checks."""
    first, shared, cached = [get_or_create_evm_token(
        userdb=tokens.db,
        evm_address=UNISWAP_V3_NFT_MANAGER_ADDRESSES[ChainID.ETHEREUM],
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id=str(position_id),
        symbol=f'UNI-V3-POS-{position_id}',
        name=f'Uniswap V3 Positions #{position_id}',
    ) for position_id in (1, 2, 3)]
    with tokens.db.user_write() as cursor:
        tokens.db.add_tokens_for_address(
            write_cursor=cursor,
            address=(address := ethereum_accounts[0]),
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[shared, cached],
        )

    with (
        patch(
            'rotkehlchen.chain.evm.tokens.HistoricalBalancesManager.get_erc721_tokens_balances',
            return_value={first: ONE, shared: ONE},
        ),
        patch.object(tokens.evm_inquirer, 'multicall_2', return_value=[
            (True, bytes.fromhex(address[2:]).rjust(32, b'\x00')),
        ] * 3) as multicall,
    ):
        detected, _ = tokens._detect_erc721_tokens(
            addresses=[address],
            tokens_to_check=[
                EvmTokenDetectionData(token.identifier, token.evm_address, 0)
                for token in (first, shared, cached)
            ],
            detected_tokens=defaultdict(list),
            extra_candidates={},
        )

    assert detected[address] == [first, shared, cached]
    multicall.assert_called_once()
    assert len(multicall.call_args.kwargs['calls']) == 3


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize(('multicall_mock_kwargs', 'keeps_cached'), [
    ({'side_effect': RemoteError('node down', cause=FailureCause.NETWORK)}, True),
    ({'return_value': []}, True),  # fewer results than calls
    # failed and empty ownerOf results, as for a burned token id
    ({'return_value': [(False, b''), (True, b'')]}, False),
])
def test_erc721_detection_keeps_cached_tokens_on_failed_ownership_check(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
        multicall_mock_kwargs: dict[str, Any],
        keeps_cached: bool,
) -> None:
    """An ownerOf check that didn't reach the chain means the ownership is unknown, not
    that the token was transferred away. The explicit detection replaces the cache, so it
    must keep the already cached nfts whose check failed instead of dropping them, while
    not adding the unverified ones that weren't cached.

    A reverted ownerOf reached the chain, which reported no valid owner for the token id,
    as for a burned one. Keeping it cached would check it again on every balance query."""
    cached_nft, new_nft = (get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='1',
        name=name,
        symbol=name,
    ) for name in ('CACHED', 'NEW'))
    tokens = EthereumTokens(database, ethereum_inquirer)
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=(user_address := ethereum_accounts[0]),
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[cached_nft],
        )

    with (
        patch.object(tokens, '_detect_tokens', return_value=({user_address: [A_DAI]}, set(), {user_address: {A_DAI: ONE}})),  # noqa: E501
        patch(
            'rotkehlchen.globaldb.handler.GlobalDBHandler.get_token_detection_data',
            return_value=([], [EvmTokenDetectionData(
                identifier=nft.identifier,
                address=nft.evm_address,
                decimals=0,
            ) for nft in (cached_nft, new_nft)]),
        ),
        patch(
            'rotkehlchen.chain.evm.tokens.HistoricalBalancesManager.get_erc721_tokens_balances',
            return_value=[cached_nft, new_nft],
        ),
        patch.object(ethereum_inquirer, 'multicall_2', **multicall_mock_kwargs),
        patch.object(
            tokens.evm_inquirer.proxies_inquirer,
            'get_accounts_having_proxy',
            return_value={proxy_type: {} for proxy_type in ProxyType},
        ),
    ):
        tokens.detect_tokens(only_cache=False, addresses=ethereum_accounts)

    with database.conn.read_ctx() as cursor:
        assert set(database.get_tokens_for_address(
            cursor=cursor,
            address=user_address,
            blockchain=SupportedBlockchain.ETHEREUM,
            token_exceptions=set(),
        )[0] or []) == ({A_DAI, cached_nft} if keeps_cached else {A_DAI})


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xbe4f0cdf3834bD876813A1037137DcFAD79AcD99']])
@pytest.mark.parametrize('knows_all_owned_nfts', [False, True])
def test_erc721_balances_count_only_owned_token_ids(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
        knows_all_owned_nfts: bool,
) -> None:
    """Regression test for https://github.com/rotki/rotki/issues/13399

    The address holds two NFTs of the collection, #7776 and #9403, while #7809 belongs to
    someone else and #99999999 doesn't exist. A positive balanceOf of the collection must
    not count every saved token of it. The collection level token counts the NFTs whose
    token id rotki doesn't know, so it only drops out once both owned token ids are saved.
    """
    collection_token, token_7776, token_7809, nonexistent_token, token_9403 = (get_or_create_evm_token(  # noqa: E501
        userdb=database,
        evm_address=string_to_evm_address('0xD3D9ddd0CF0A5F0BFB8f7fcEAe075DF687eAEBaB'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id=collectible_id,
        name='TEST NFT',
        symbol='TEST',
    ) for collectible_id in (None, '7776', '7809', '99999999', '9403'))
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=(user_address := ethereum_accounts[0]),
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[A_DAI.resolve_to_evm_token(), collection_token, token_7776, token_7809, nonexistent_token] + ([token_9403] if knows_all_owned_nfts else []),  # noqa: E501
        )

    with patch.object(Inquirer, 'find_main_currency_prices', return_value={}):
        balances, _ = EthereumTokens(database, ethereum_inquirer).query_tokens_for_addresses(
            addresses=[user_address],
        )

    assert balances == {user_address: {
        token_7776: ONE,
        token_9403 if knows_all_owned_nfts else collection_token: ONE,
    }}


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('multicall_mock_kwargs', [
    {'side_effect': RemoteError('node down', cause=FailureCause.NETWORK)},
    {'return_value': []},  # fewer results than calls
])
def test_erc721_balances_raise_on_unknown_ownership(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
        multicall_mock_kwargs: dict[str, Any],
) -> None:
    """When the ownerOf query doesn't reach the chain the ownership of the NFT is unknown,
    so the balance query fails as it does for the other tokens instead of dropping it."""
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=ethereum_accounts[0],
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[get_or_create_evm_token(
                userdb=database,
                evm_address=make_evm_address(),
                chain_id=ChainID.ETHEREUM,
                token_kind=TokenKind.ERC721,
                collectible_id='1',
                name='NFT',
                symbol='NFT',
            )],
        )

    with (
        patch.object(ethereum_inquirer, 'multicall_2', **multicall_mock_kwargs),
        pytest.raises(RemoteError, match='Could not check the ownership of 1 erc721 tokens'),
    ):
        EthereumTokens(database, ethereum_inquirer).query_tokens_for_addresses(
            addresses=ethereum_accounts,
        )


def _add_erc1155(
        database: DBHandler,
        collectible_id: str,
        address: ChecksumEvmAddress | None = None,
        decimals: int = 0,
) -> EvmToken:
    return get_or_create_evm_token(
        userdb=database,
        evm_address=address or make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id=collectible_id,
        decimals=decimals,
        name='Game items',
        symbol='ITEM',
    )


def _mock_erc1155_balances(
        balances: dict[tuple[ChecksumEvmAddress, EvmToken], int | None],
) -> Callable[..., list[tuple[bool, bytes]]]:
    """Answer the balanceOf calls of a multicall. None is for a call that reverts"""
    contract = EvmContract(address=ZERO_ADDRESS, abi=ERC1155_ABI)
    results = {
        (token.evm_address, contract.encode('balanceOf', arguments=[address, int(token.identifier.split('/')[-1])])): balance  # noqa: E501
        for (address, token), balance in balances.items()
    }

    def mock_multicall_2(calls: list[tuple[ChecksumEvmAddress, str]], **_kwargs: Any) -> list[tuple[bool, bytes]]:  # noqa: E501
        return [
            (False, b'') if (balance := results[call]) is None else (True, balance.to_bytes(32))
            for call in calls
        ]

    return mock_multicall_2


@pytest.mark.parametrize('number_of_eth_accounts', [2])
def test_erc1155_balances(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
) -> None:
    """Each token id has its own amount in each account, in the decimals of the token. Ids with
    no balance or whose contract does not answer are left out without failing the others. Wallet
    observations include zero balances and omit unanswered queries."""
    first, second = ethereum_accounts
    token_1 = _add_erc1155(database, '1')
    token_max = _add_erc1155(database, str(2 ** 256 - 1), address=token_1.evm_address)
    circles = _add_erc1155(database, '5', decimals=18)
    sold, reverting = _add_erc1155(database, '6'), _add_erc1155(database, '7')
    with database.user_write() as write_cursor:
        for address, tokens in (
            (first, [token_1, token_max, circles, sold, reverting]),
            (second, [token_1]),
        ):
            database.save_tokens_for_address(
                write_cursor=write_cursor,
                address=address,
                blockchain=SupportedBlockchain.ETHEREUM,
                tokens=tokens,
            )

    with (
        patch.object(ethereum_inquirer, 'multicall_2', side_effect=_mock_erc1155_balances({
            (first, token_1): 5,
            (first, token_max): 1,
            (first, circles): 15 * 10 ** 17,
            (first, sold): 0,
            (first, reverting): None,
            (second, token_1): 3,
        })),
        patch.object(Inquirer, 'find_main_currency_prices', return_value={}),
    ):
        balances, _ = EthereumTokens(database, ethereum_inquirer).query_tokens_for_addresses(
            addresses=ethereum_accounts,
        )

    assert balances == {
        first: {token_1: FVal(5), token_max: ONE, circles: FVal('1.5')},
        second: {token_1: FVal(3)},
    }
    with database.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            'SELECT address, asset, amount FROM wallet_balance_observations',
        )) == {
            (first, token_1.identifier, '5'),
            (first, token_max.identifier, '1'),
            (first, circles.identifier, '1.5'),
            (first, sold.identifier, '0'),
            (second, token_1.identifier, '3'),
        }


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('multicall_mock_kwargs', [
    {'side_effect': RemoteError('node down', cause=FailureCause.NETWORK)},
    {'return_value': []},  # fewer results than calls
])
def test_erc1155_with_unreachable_nodes(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
        multicall_mock_kwargs: dict[str, Any],
) -> None:
    """Not reaching the nodes does not mean that the tokens are gone. The balance query fails as
    for other tokens, and the detection keeps the detected ones without adding new ones."""
    cached, new = _add_erc1155(database, '1'), _add_erc1155(database, '2')
    _add_receives(database, address := ethereum_accounts[0], [cached, new])
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[cached],
        )

    tokens = EthereumTokens(database, ethereum_inquirer)
    with patch.object(ethereum_inquirer, 'multicall_2', **multicall_mock_kwargs):
        with pytest.raises(RemoteError, match='Could not query the balance of 1 erc1155 tokens'):
            tokens.query_tokens_for_addresses(addresses=ethereum_accounts)

        assert tokens._detect_erc1155_tokens(
            addresses=[address],
            detected_tokens=defaultdict(list),
            extra_candidates={},
        )[0] == {address: [cached]}


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('token_kind', [TokenKind.ERC721, TokenKind.ERC1155])
@pytest.mark.parametrize('node_fails_later', [False, True])
def test_nft_contract_using_all_gas(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
        token_kind: EVM_TOKEN_KINDS_TYPE,
        node_fails_later: bool,
) -> None:
    """A contract that uses all the gas only fails its own call and not the ones batched with it.
    If the nodes can't be reached for a part of the batch, only that part is unknown."""
    address, hostile_position = ethereum_accounts[0], 2
    candidates = [(address, get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        collectible_id=str(position),
        decimals=0,
    )) for position in range(7)]
    hostile, last = candidates[hostile_position], candidates[-1]

    def mock_multicall_2(calls: list[tuple[ChecksumEvmAddress, str]], **_kwargs: Any) -> list[tuple[bool, bytes]]:  # noqa: E501
        contracts = [contract for contract, _ in calls]
        if hostile[1].evm_address in contracts:
            raise RequestTooLargeError('out of gas')
        if node_fails_later and last[1].evm_address in contracts:
            raise RemoteError('node down', cause=FailureCause.NETWORK)
        # the owner, or for ERC1155 a balance that tells the tokens apart
        return [(
            True,
            bytes.fromhex(address[2:]).rjust(32, b'\0') if token_kind == TokenKind.ERC721 else
            (int(call_data[-64:], 16) + 1).to_bytes(32),
        ) for _, call_data in calls]

    with patch.object(ethereum_inquirer, 'multicall_2', side_effect=mock_multicall_2):
        if token_kind == TokenKind.ERC721:
            ownership = query_owned_erc721_tokens(ethereum_inquirer, candidates)
            found, unknown = ownership.owned, ownership.failed - ownership.reverted
            assert ownership.reverted == {hostile}
        else:
            result = query_erc1155_balances(ethereum_inquirer, candidates)
            found, unknown = set(result.balances), result.unknown
            assert all(
                balance == int(token.identifier.split('/')[-1]) + 1
                for (_, token), balance in result.balances.items()
            )

    assert hostile not in found | unknown
    assert found | unknown == set(candidates) - {hostile}
    assert (last in unknown) is node_fails_later
    assert {candidates[0], candidates[1]} <= found


def _add_receives(
        database: DBHandler,
        address: ChecksumEvmAddress,
        tokens: list[EvmToken],
) -> None:
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor, history=[EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(1700000000000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=token,
            amount=ONE,
            location_label=address,
        ) for token in tokens])


@pytest.mark.parametrize('number_of_eth_accounts', [2])
def test_erc1155_detection(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
) -> None:
    """Only tokens in the events of an address are checked for it, in its own chain. Ignored
    tokens, such as spam, are not checked. But another token of the same contract is."""
    first, second = ethereum_accounts
    held, sold, burned = (_add_erc1155(database, x) for x in ('1', '2', '3'))
    ignored = _add_erc1155(database, '4', address=held.evm_address)
    _add_erc1155(database, '5')  # has no events
    other_chain = get_or_create_evm_token(
        userdb=database,
        evm_address=held.evm_address,
        chain_id=ChainID.OPTIMISM,
        token_kind=TokenKind.ERC1155,
        collectible_id='1',
    )
    _add_receives(database, first, [held, held, sold, burned, ignored, other_chain])
    _add_receives(database, second, [sold])
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor, history=[EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(1700000001000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=token,
            amount=ONE,
            location_label=first,
            address=second,
        ) for token in (held, sold, ignored)])
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=ignored)

    tokens = EthereumTokens(database, ethereum_inquirer)
    with (
        patch.object(tokens, '_detect_tokens', return_value=(
            {first: [A_DAI], second: []}, set(), {first: {A_DAI: ONE}, second: {}},
        )),
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(
            tokens.evm_inquirer.proxies_inquirer,
            'get_accounts_having_proxy',
            return_value={proxy_type: {} for proxy_type in ProxyType},
        ),
        patch.object(ethereum_inquirer, 'multicall_2', side_effect=_mock_erc1155_balances({
            (first, held): 2,
            (first, sold): 0,
            (first, burned): None,
            (second, held): 1,
            (second, sold): 1,
        })) as multicall,
    ):
        result = tokens.detect_tokens(only_cache=False, addresses=ethereum_accounts)

    assert {address: set(found or []) for address, (found, _) in result.items()} == {
        first: {A_DAI, held},
        second: {sold, held},
    }
    assert sum(len(call.kwargs['calls']) for call in multicall.call_args_list) == 5
    with database.conn.read_ctx() as cursor:  # it must not go through all events of an address
        assert any('idx_history_events_asset' in row[3] for row in cursor.execute(
            f'EXPLAIN QUERY PLAN {TOKENS_IN_EVENTS_QUERY}', ('eip155:1/erc1155:*',),
        ))


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_erc1155_detection_updates_cached_balances(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
) -> None:
    """The detection replaces the cached balances of an address, so it has to save the ones of
    the ERC1155 tokens it queried and keep the ones it could not query."""
    address = ethereum_accounts[0]
    held, sold, unknown = detected = [_add_erc1155(database, x) for x in ('1', '2', '3')]
    _add_receives(database, address, detected)
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=detected,
        )
        write_cursor.executemany(
            'INSERT INTO blockchain_balances_cache(blockchain, address, asset, label, category, '
            'amount) VALUES (?, ?, ?, ?, ?, ?)',
            [(
                SupportedBlockchain.ETHEREUM.serialize(),
                address,
                asset.identifier,
                DEFAULT_BALANCE_LABEL,
                BalanceType.ASSET.serialize_for_db(),
                '9',
            ) for asset in (A_ETH, *detected)],
        )

    tokens = EthereumTokens(database, ethereum_inquirer)
    mock_balances = _mock_erc1155_balances({(address, held): 2, (address, sold): 0})

    def mock_multicall_2(calls: list[tuple[ChecksumEvmAddress, str]], **kwargs: Any) -> list[tuple[bool, bytes]]:  # noqa: E501
        if unknown.evm_address in {contract for contract, _ in calls}:
            if len(calls) == 1:
                raise RemoteError('node down', cause=FailureCause.NETWORK)
            raise RequestTooLargeError('out of gas')  # splits the batch
        return mock_balances(calls=calls, **kwargs)

    with (
        patch.object(tokens, '_detect_tokens', return_value=(
            {address: [A_DAI]}, set(), {address: {A_DAI: ONE}},
        )),
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch.object(ethereum_inquirer, 'multicall_2', side_effect=mock_multicall_2),
    ):
        tokens._query_new_tokens([address])

    with database.conn.read_ctx() as cursor:
        assert set(cursor.execute('SELECT asset, amount FROM blockchain_balances_cache')) == {
            (A_ETH.identifier, '9'),
            (A_DAI.identifier, '1'),
            (held.identifier, '2'),
            (unknown.identifier, '9'),
        }
        assert set(cursor.execute('SELECT asset, amount FROM wallet_balance_observations')) == {
            (A_DAI.identifier, '1'),
            (held.identifier, '2'),
            (sold.identifier, '0'),
        }


@pytest.mark.parametrize('output', [
    [(False, b''), (False, b'')],  # the contract has neither method
    [(True, b'\x01'), (True, b'\x01')],  # and one that returns something else
])
def test_create_erc1155_token_without_name(
        ethereum_inquirer: EthereumInquirer,
        database: DBHandler,
        output: list[tuple[bool, bytes]],
) -> None:
    """Name and symbol are not part of the ERC1155 standard, so a contract without them
    still has to make a token. Failing to reach the nodes must not."""
    with patch.object(
        ethereum_inquirer,
        'multicall_2',
        side_effect=[RemoteError('down', cause=FailureCause.NETWORK), output],
    ):
        with pytest.raises(TokenQueryFailed):
            get_or_create_evm_token(
                userdb=database,
                evm_address=(address := make_evm_address()),
                chain_id=ChainID.ETHEREUM,
                token_kind=TokenKind.ERC1155,
                collectible_id='7',
                evm_inquirer=ethereum_inquirer,
            )

        ethereum_inquirer.forget_token_query_failures(address)
        token = get_or_create_evm_token(
            userdb=database,
            evm_address=address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC1155,
            collectible_id='7',
            evm_inquirer=ethereum_inquirer,
        )

    assert token.identifier == f'eip155:1/erc1155:{address}/7'
    assert (token.name, token.symbol, token.decimals) == ('ERC1155 token', '', 0)


def test_superfluid_constant_flow_nfts_are_in_token_exceptions(
        blockchain: ChainsAggregator,
        globaldb: GlobalDBHandler,
) -> None:
    for chain_id in get_args(SUPPORTED_CHAIN_IDS):
        manager = getattr(blockchain, chain_id.to_name())
        for token in manager.tokens.token_exceptions:
            get_or_create_evm_token(
                userdb=blockchain.database,
                evm_address=token,
                chain_id=chain_id,
                token_kind=TokenKind.ERC721,
                symbol='xxx',
                name='yyy',
                decimals=18,
            )

        _, erc721_tokens = globaldb.get_token_detection_data(
            chain_id=chain_id,
            exceptions=(exceptions := manager.tokens._per_chain_token_exceptions()),
        )
        assert all(i.address not in exceptions for i in erc721_tokens)


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_balance_queries_observe_wallets(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
) -> None:
    """Balance queries and token detection record wallet observations."""
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=(user_address := ethereum_accounts[0]),
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[dai := A_DAI.resolve_to_evm_token()],
        )

    with (
        patch.object(blockchain.ethereum.node_inquirer, 'get_multi_balance', return_value={user_address: ONE}),  # noqa: E501
        patch.object(blockchain.ethereum.tokens, '_get_multicall_token_balances', return_value={user_address: {dai: FVal(5)}}),  # noqa: E501
        patch.object(Inquirer, 'find_main_currency_prices', return_value={A_ETH: ONE, dai: ONE}),
    ):
        blockchain.ethereum.query_evm_chain_balances(accounts=[user_address])

    with database.user_write() as write_cursor:
        record_token_detection_observations(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.ETHEREUM,
            address=user_address,
            amounts={A_OMG.identifier: ONE},
            previous_assets=(),
            queried_assets=(A_OMG.identifier,),
            observed_at=Timestamp(1),
        )

    with database.conn.read_ctx() as cursor:
        assert dict(cursor.execute(
            'SELECT asset, amount FROM wallet_balance_observations WHERE address = ?',
            (user_address,),
        )) == ({
            A_ETH.identifier: '1',
            dai.identifier: '5',
            A_OMG.identifier: '1',
        })


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_query_evm_chain_balances_batches_native_and_token_prices(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
) -> None:
    """Native token pricing is batched together with held ERC20 tokens in one price query."""
    user_address = ethereum_accounts[0]
    dai = A_DAI.resolve_to_evm_token()
    with database.user_write() as write_cursor:
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=user_address,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[dai],
        )

    with (
        patch.object(blockchain.ethereum.node_inquirer, 'get_multi_balance', return_value={user_address: FVal(2)}),  # noqa: E501
        patch.object(blockchain.ethereum.tokens, '_get_multicall_token_balances', return_value={user_address: {dai: FVal(5)}}),  # noqa: E501
        patch.object(Inquirer, 'find_holding_prices', return_value={A_ETH: Price(FVal(3000)), dai: Price(ONE)}) as mock_find_prices,  # noqa: E501
        patch.object(Inquirer, 'find_holding_price') as mock_find_price,
    ):
        balances = blockchain.ethereum.query_evm_chain_balances(accounts=[user_address])

    mock_find_price.assert_not_called()
    mock_find_prices.assert_called_once()
    assert set(mock_find_prices.call_args[0][0]) == {A_ETH, dai}
    assert balances[user_address].assets[A_ETH][DEFAULT_BALANCE_LABEL] == Balance(
        amount=FVal(2),
        value=FVal(6000),
    )
    assert balances[user_address].assets[dai][DEFAULT_BALANCE_LABEL] == Balance(
        amount=FVal(5),
        value=FVal(5),
    )
