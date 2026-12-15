import typing
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import EvmToken
from rotkehlchen.chain.evm.constants import EVM_ADDRESS_REGEX
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.weth.constants import (
    CHAIN_ID_TO_WETH_MAPPING,
    CHAINS_WITHOUT_NATIVE_ETH,
)
from rotkehlchen.chain.evm.types import (
    EvmIndexer,
    NodeName,
    WeightedNode,
    asset_id_is_evm_token,
    string_to_evm_address,
)
from rotkehlchen.constants import ONE
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    RemoteError,
    RequestTooLargeError,
)
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.serialization.deserialize import deserialize_evm_transaction
from rotkehlchen.tests.utils.ethereum import (
    ETHEREUM_WEB3_AND_ETHERSCAN_TEST_PARAMETERS,
    wait_until_all_nodes_connected,
)
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import (
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    SPAM_PROTOCOL,
    SUPPORTED_CHAIN_IDS,
    CacheType,
    ChainID,
    EvmTransaction,
    EVMTxHash,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)

if TYPE_CHECKING:

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.gnosis.node_inquirer import GnosisInquirer
    from rotkehlchen.externalapis.etherscan_like import TokenTransferAction


def test_asset_id_is_evm_token():
    result = asset_id_is_evm_token('eip155:1/erc20:0x0F5D2fB29fb7d3CFeE444a200298f468908cC942')
    assert result == (
        ChainID.ETHEREUM,
        string_to_evm_address('0x0F5D2fB29fb7d3CFeE444a200298f468908cC942'),
    )
    result = asset_id_is_evm_token('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607')
    assert result == (
        ChainID.OPTIMISM,
        string_to_evm_address('0x7F5c764cBc14f9669B88837ca1490cCa17c31607'),
    )
    result = asset_id_is_evm_token('eip155:1/erc721:0xC36442b4a4522E871399CD717aBDD847Ab11FE88')
    assert result == (
        ChainID.ETHEREUM,
        string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
    )

    assert asset_id_is_evm_token('ETH') is None
    assert asset_id_is_evm_token('BTC') is None
    assert asset_id_is_evm_token('eip155:125/erc721:0xC36442b4a4522E871399CD717aBDD847Ab11FE88') is None  # noqa: E501


def test_address_regex() -> None:
    cases: dict[str, bool] = {
        '0x0F5D2fB29fb7d3CFeE444a200298f468908cC942': True,  # address
        '0x9b675024d8648c3b590eff411fcf75a1199d10d1a3fe2ddbe50e166ce8b87cc9': False,  # transaction hash  # noqa: E501
        'https://etherscan.io/address/0x0F5D2fB29fb7d3CFeE444a200298f468908cC942': True,  # etherscan link of an address  # noqa: E501
        'https://etherscan.io/tx/0x9b675024d8648c3b590eff411fcf75a1199d10d1a3fe2ddbe50e166ce8b87cc9': False,  # etherscan link of a transaction  # noqa: E501
        '0x0F5D2fB29fb7d3CFeE444a200298f468908cC942a': False,  # invalid address length
        '0x0F5D2fB29fb7d3CFeE444a200298f468908zC942': False,  # invalid address characters
        '0x0F5D2fB29fb7d3CFeE444a200298f468908cC942 Note with address at the start': True,
        'Note with address in the end 0x0F5D2fB29fb7d3CFeE444a200298f468908cC942': True,
        'A full stop after the address 0x0F5D2fB29fb7d3CFeE444a200298f468908cC942.': True,
    }

    for case, expected_result in cases.items():
        assert (EVM_ADDRESS_REGEX.search(case) is not None) == expected_result


def test_weth_is_supported():
    """Check that weth is supported for all the evm chains with ETH"""
    assert (
        set(CHAIN_ID_TO_WETH_MAPPING.keys()) ==
        set(typing.get_args(SUPPORTED_CHAIN_IDS)) - CHAINS_WITHOUT_NATIVE_ETH
    )


def test_evm_transaction_chain_ids_match_supported_chain_ids() -> None:
    assert set(EVM_CHAIN_IDS_WITH_TRANSACTIONS) == set(typing.get_args(SUPPORTED_CHAIN_IDS))


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('base_accounts', [[make_evm_address()]])
@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_is_safe_proxy(blockchain: ChainsAggregator):
    assert blockchain.ethereum.node_inquirer.is_safe_proxy_or_eoa(  # EOA
        address=string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65'),
    ) is True
    assert blockchain.base.node_inquirer.is_safe_proxy_or_eoa(  # safe
        address=string_to_evm_address('0x9d25AdBcffE28923E619f4Af88ECDe732c985b63'),
    ) is True
    assert blockchain.ethereum.node_inquirer.is_safe_proxy_or_eoa(  # balanceScanner contract
        address=string_to_evm_address('0x54eCF3f6f61F63fdFE7c27Ee8A86e54899600C92'),
    ) is False
    assert blockchain.ethereum.node_inquirer.is_safe_proxy_or_eoa(  # old safe
        address=string_to_evm_address('0xd12745b5CA546A408a35e8C77d81Aa0a7526DE7b'),
    ) is True


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_manager_connect_at_start', [(WeightedNode(
    node_info=NodeName(
        name='gnosischain',
        endpoint='https://rpc.gnosischain.com',
        owned=False,
        blockchain=SupportedBlockchain.GNOSIS,
    ),
    active=True,
    weight=ONE,
),)])
def test_multicall_error_retry(
        gnosis_inquirer: GnosisInquirer,
        gnosis_manager_connect_at_start: list[tuple],
        allow_gnosis_etherscan: None,
):
    """Test multicall retries with smaller chunks on errors."""
    wait_until_all_nodes_connected(gnosis_manager_connect_at_start, gnosis_inquirer)

    contract = EvmContract(
        address=(wxdai := string_to_evm_address('0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d')),
        abi=gnosis_inquirer.contracts.erc20_abi,
        deployed_block=0,
    )
    calls = [(wxdai, contract.encode(method_name='symbol')) for _ in range(4)]

    call_count = 0
    original_call_contract = gnosis_inquirer.call_contract

    def mock_call_contract(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RequestTooLargeError('Multicall failed')
        return original_call_contract(*args, **kwargs)

    with patch.object(gnosis_inquirer, 'call_contract', side_effect=mock_call_contract):
        result = gnosis_inquirer.multicall(calls=calls)

    # 1 failed (large chunk) + 2 successful (chunk_size=3, 4 calls = 2 chunks)
    assert len(result) == 4
    assert call_count == 3

    # set `_multicall_failed_length` and see that is respected.
    estimated_length = sum(len(call[1]) for call in calls)
    assert gnosis_inquirer._multicall_failed_length.get('nodes') == estimated_length

    call_count = 0

    def mock_call_contract_no_fail(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return original_call_contract(*args, **kwargs)

    with patch.object(gnosis_inquirer, 'call_contract', side_effect=mock_call_contract_no_fail):
        result = gnosis_inquirer.multicall(calls=calls)

    # proactive chunk_size=3 from start (4 calls = 2 chunks), no retry
    assert len(result) == 4
    assert call_count == 2


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize(*ETHEREUM_WEB3_AND_ETHERSCAN_TEST_PARAMETERS)
def test_query_raises_request_too_large_when_gas_limit_seen(
        ethereum_inquirer: EthereumInquirer,
        ethereum_manager_connect_at_start: list[tuple],
) -> None:
    """Test that _query raises RequestTooLargeError when any node returns gas limit error,
    even if later nodes fail with different errors."""
    wait_until_all_nodes_connected(ethereum_manager_connect_at_start, ethereum_inquirer)

    call_count = 0

    def mock_method(web3, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RemoteError('out of gas', cause=FailureCause.NETWORK)
        raise RemoteError('connection timeout', cause=FailureCause.NETWORK)

    call_order = ethereum_inquirer.default_call_order()
    with pytest.raises(RequestTooLargeError):
        ethereum_inquirer._query(method=mock_method, call_order=call_order)

    assert call_count == len(call_order)


def test_get_transactions_populates_block_timestamp_cache(
        ethereum_inquirer: EthereumInquirer,
) -> None:
    tx = EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1710000000),
        block_number=123456,
        from_address=make_evm_address(),
        to_address=make_evm_address(),
        value=0,
        gas=21000,
        gas_price=100,
        gas_used=21000,
        input_data=b'',
        nonce=1,
    )
    with patch.object(ethereum_inquirer, '_try_indexers_iterable_with_source', return_value=(iter([[tx]]), EvmIndexer.ETHERSCAN)):  # noqa: E501
        result = list(ethereum_inquirer.get_transactions(
            account=make_evm_address(),
            action='txlist',
        ))

    assert result == [[tx]]
    assert ethereum_inquirer.block_to_timestamp_cache.get(tx.block_number) == tx.timestamp


def test_get_token_transaction_hashes_populates_block_timestamp_cache(
        ethereum_inquirer: EthereumInquirer,
) -> None:
    tx_hash = make_evm_tx_hash()
    block_number = 654321
    timestamp = Timestamp(1712222222)
    with patch.object(
            ethereum_inquirer,
            '_try_indexers_iterable',
            return_value=iter([[(tx_hash, timestamp, block_number)]]),
    ):
        result = list(ethereum_inquirer.get_token_transaction_hashes(
            account=make_evm_address(),
        ))

    assert result == [[tx_hash]]
    assert ethereum_inquirer.block_to_timestamp_cache.get(block_number) == timestamp


def test_spam_nft_transfers_are_not_returned(ethereum_inquirer: EthereumInquirer) -> None:
    """Transactions that only transfer spam NFTs are left out, so they are never fetched.

    Contracts are spam if their name and symbol lure to a site, or if all their known NFTs are
    marked as spam. The user's choice that an NFT is not spam wins for its whole contract.
    """
    marked, partly_marked, whitelisted, legit = (make_evm_address() for _ in range(4))
    for address, collectible_id, protocol in (
        (marked, '1', SPAM_PROTOCOL),
        (partly_marked, '1', SPAM_PROTOCOL),
        (partly_marked, '2', None),
    ):
        GlobalDBHandler.add_asset(EvmToken.initialize(
            address=address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC721,
            collectible_id=collectible_id,
            name='NFT',
            symbol='NFT',
            decimals=0,
            protocol=protocol,
        ))
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
            values=(f'eip155:1/erc721:{whitelisted}/7',),
        )

    spam_name = '10,000 USDT (Claim at https://t.ly/claiming)'
    hashes = [make_evm_tx_hash() for _ in range(9)]
    entries = [{
        'hash': str(hashes[idx]),
        'timeStamp': str(1700000000 + idx),
        'blockNumber': str(18000000 + idx),
        'contractAddress': address.lower(),
        'tokenName': name,
        'tokenSymbol': symbol,
        'tokenID': '99',
    } for idx, address, name, symbol in (
        (0, legit, 'Meebits', 'MEEBIT'),
        (1, make_evm_address(), spam_name, 'USDT'),
        (2, make_evm_address(), '', 'visit x.com'),
        (3, marked, 'Meebits', 'MEEBIT'),
        (4, partly_marked, 'Meebits', 'MEEBIT'),
        (5, whitelisted, spam_name, 'USDT'),
        (6, make_evm_address(), 'Guild.xyz Pins', 'GUILD'),  # a domain without a lure
        (7, make_evm_address(), 'OG Claim Pass', 'CLAIM'),  # a lure without a domain
        (8, make_evm_address(), '$5000 in BRETT', 'https://t.me/s/brett'),
        (0, make_evm_address(), spam_name, 'USDT'),  # same transaction as a real NFT
    )]
    with patch.object(ethereum_inquirer.etherscan, '_query', return_value=entries):
        def query(action: TokenTransferAction) -> list[EVMTxHash]:
            return [tx_hash for batch in ethereum_inquirer.get_token_transaction_hashes(
                account=make_evm_address(),
                action=action,
            ) for tx_hash in batch]

        assert query('tokennfttx') == [hashes[0], *hashes[4:8]]
        assert query('tokentx') == hashes  # ERC20 transfers are not filtered


def test_deserialize_evm_transaction_uses_cached_block_timestamp(
        ethereum_inquirer: EthereumInquirer,
) -> None:
    block_number = 999
    expected_timestamp = Timestamp(1711111111)
    ethereum_inquirer.block_to_timestamp_cache.add(key=block_number, value=expected_timestamp)
    tx_data = {
        'hash': str(make_evm_tx_hash()),
        'blockNumber': str(block_number),
        'from': make_evm_address(),
        'to': make_evm_address(),
        'value': '0',
        'gas': '21000',
        'gasPrice': '100',
        'gasUsed': '21000',
        'input': '0x',
        'nonce': '1',
    }
    with patch.object(ethereum_inquirer, 'get_block_by_number', side_effect=AssertionError):
        tx, _ = deserialize_evm_transaction(
            data=tx_data,
            internal=False,
            chain_id=ChainID.ETHEREUM,
            evm_inquirer=ethereum_inquirer,
        )

    assert tx.timestamp == expected_timestamp
