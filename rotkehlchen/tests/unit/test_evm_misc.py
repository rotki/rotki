import json
import typing
from io import BytesIO
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import requests
from eth_abi import encode as encode_abi
from web3 import HTTPProvider, Web3

from rotkehlchen.assets.asset import EvmToken
from rotkehlchen.chain.evm.constants import (
    EVM_ADDRESS_REGEX,
    LAST_SPAM_TXS_CACHE,
    SYSTEM_ADDRESS,
    ZERO_ADDRESS,
)
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_TRANSFER,
    ERC1155_TRANSFER_BATCH,
    ERC1155_TRANSFER_SINGLE,
)
from rotkehlchen.chain.evm.decoding.weth.constants import (
    CHAIN_ID_TO_WETH_MAPPING,
    CHAINS_WITHOUT_NATIVE_ETH,
)
from rotkehlchen.chain.evm.node_inquirer import SYNC_BATCH_LIMITS, TransactionBatchLimits
from rotkehlchen.chain.evm.transactions import RECEIPTS_QUERY_BATCH_SIZE, _has_indexed_transfer
from rotkehlchen.chain.evm.types import (
    EvmIndexer,
    NodeName,
    ReceiptScan,
    WeightedNode,
    asset_id_is_evm_token,
    string_to_evm_address,
)
from rotkehlchen.chain.mixins.rpc_nodes import RPCNode
from rotkehlchen.constants import ONE
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    RecoverableRemoteError,
    RemoteError,
    RequestTooLargeError,
)
from rotkehlchen.externalapis.etherscan_like import HasChainActivity
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.serialization.deserialize import deserialize_evm_transaction
from rotkehlchen.tasks.assets import MULTISEND_SPAM_THRESHOLD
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
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.gnosis.node_inquirer import GnosisInquirer
    from rotkehlchen.externalapis.etherscan_like import TokenTransferAction
    from rotkehlchen.types import ChecksumEvmAddress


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
    hashes = [make_evm_tx_hash() for _ in range(19)]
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
        (0, make_evm_address(), spam_name, 'USDT'),  # same transaction as a real NFT
        (1, make_evm_address(), spam_name, 'USDT'),
        (2, make_evm_address(), '', 'visit x.com'),
        (3, marked, 'Meebits', 'MEEBIT'),
        (4, partly_marked, 'Meebits', 'MEEBIT'),
        (5, whitelisted, spam_name, 'USDT'),
        (6, make_evm_address(), 'Guild.xyz Pins', 'GUILD'),  # a domain without a lure
        (7, make_evm_address(), 'OG Claim Pass', 'CLAIM'),  # a lure without a domain
        (8, make_evm_address(), '$5000 in BRETT', 'https://t.me/s/brett'),
        (9, make_evm_address(), 'Acclaimed Art by J.K. Reclaim', 'ART'),  # initials, not a domain
        (10, make_evm_address(), 'ETHGlobal Visitor (ethglobal.com)', 'ETHG'),  # no lure word
        (11, make_evm_address(), 'Claim reward\nscam.xyz', 'SCAM'),
        (12, make_evm_address(), 'You are invited!\nvisit scam.io\n', 'SCAM'),
        (13, make_evm_address(), 'Claiming now', 'scam.xyz'),
        (14, make_evm_address(), 'Visit NFT website to claim USDT', ''),
        (15, make_evm_address(), 'You are eligible for $20,000 USDC', ''),
        (16, make_evm_address(), 'CLAIM 500M SHIB', ''),
        (17, whitelisted, 'Visit website to claim USDT', ''),
        (18, legit, 'Claim 500 points', 'GAME'),
    )]
    with patch.object(ethereum_inquirer.etherscan, '_query', return_value=entries):
        def query(action: TokenTransferAction) -> list[EVMTxHash]:
            return [tx_hash for batch in ethereum_inquirer.get_token_transaction_hashes(
                account=make_evm_address(),
                action=action,
            ) for tx_hash in batch]

        assert query('tokennfttx') == [hashes[0], *hashes[4:8], *hashes[9:11], *hashes[17:]]
        assert query('tokentx') == hashes  # ERC20 transfers are not filtered


def test_spam_erc1155_transfers_are_not_returned(ethereum_inquirer: EthereumInquirer) -> None:
    """ERC1155 transfers are also spam if their amount is zero, or if their name has a domain
    and their transaction minted to many, unless the user made that transaction.

    The sample of Optimism, Base and Polygon airdrops showed spam written as `site . com` or
    `site dot com`, and legit collections with a domain in the name minted one at a time.
    """
    marked, whitelisted = make_evm_address(), make_evm_address()
    GlobalDBHandler.add_asset(EvmToken.initialize(
        address=marked,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id='1',
        name='NFT',
        symbol='NFT',
        decimals=0,
        protocol=SPAM_PROTOCOL,
    ))
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
            values=(f'eip155:1/erc1155:{whitelisted}/7',),
        )

    big, small = '2000000', '200000'
    hashes = [make_evm_tx_hash() for _ in range(13)]
    own_hashes = {str(hashes[9])}
    entries = [{
        'hash': str(hashes[idx]),
        'timeStamp': str(1700000000 + idx),
        'blockNumber': str(18000000 + idx),
        'contractAddress': str(address).lower(),
        'tokenName': name,
        'tokenSymbol': 'NFT',
        'tokenID': '99',
        'tokenValue': value,
        **({} if gas is None else {'gasUsed': gas}),
    } for idx, address, name, value, gas in (
        (0, make_evm_address(), 'Game items', '3', big),
        (1, make_evm_address(), 'Game items', '0', small),  # a zero amount
        (2, make_evm_address(), 'Claim at https://t.ly/x', '1', small),  # a lure
        (3, marked, 'Game items', '1', small),
        (4, make_evm_address(), 'YOUR GIFT site . com', '1', big),
        (5, make_evm_address(), 'Visit scam dot io', '1', big),
        (6, make_evm_address(), 'Guild.xyz Pins', '1', small),  # a domain, minted alone
        (7, make_evm_address(), 'airdrop.site', '1', None),  # unknown gas
        (8, whitelisted, 'airdrop.site', '1', big),
        (9, make_evm_address(), 'airdrop.site', '1', big),  # the user made the transaction
        (10, make_evm_address(), 'My Savings', '1', '10700000'),  # no domain
        (11, make_evm_address(), 'Acclaimed Art by J.K. Reclaim', '1', big),  # initials
        (12, make_evm_address(), 'Visit link to claim USDT', '1', small),
    )]
    with (
        patch.object(ethereum_inquirer.etherscan, '_query', return_value=entries),
        patch.object(ethereum_inquirer, '_is_own_transaction', side_effect=lambda tx_hash: tx_hash in own_hashes) as is_own,  # noqa: E501
    ):
        assert [hashes.index(tx_hash) for batch in ethereum_inquirer.get_token_transaction_hashes(
            account=make_evm_address(),
            action='token1155tx',
        ) for tx_hash in batch] == [0, 6, 7, 8, 9, 10, 11]

    # only transfers that would be skipped by their name and gas look up the transaction
    assert sorted(x.args[0] for x in is_own.call_args_list) == sorted(str(hashes[idx]) for idx in (4, 5, 9))  # noqa: E501


@pytest.mark.parametrize('indexer_name', ['etherscan', 'blockscout'])
@pytest.mark.parametrize(('nft_action', 'queried_nft_actions'), [
    ('tokennfttx', ['tokennfttx']),
    ('token1155tx', ['tokennfttx', 'token1155tx']),
])
def test_has_activity_checks_nfts_last(
        ethereum_inquirer: EthereumInquirer,
        indexer_name: str,
        nft_action: str,
        queried_nft_actions: list[str],
) -> None:
    """An address that only received NFTs has token activity, but a balance counts first."""
    indexer = getattr(ethereum_inquirer, indexer_name)
    actions: list[str] = []
    balance = 0

    def query(action: str, **kwargs: Any) -> list[dict[str, str]] | int:
        actions.append(action)
        if action == 'balance':
            return balance
        return [{'hash': '0x1'}] if action == nft_action else []

    with patch.object(indexer, '_query', side_effect=query):
        assert indexer.has_activity(ChainID.ETHEREUM, address := make_evm_address()) == HasChainActivity.TOKENS  # noqa: E501
        assert actions == ['txlist', 'txlistinternal', 'tokentx', 'balance', *queried_nft_actions]
        balance = 1
        assert indexer.has_activity(ChainID.ETHEREUM, address) == HasChainActivity.BALANCE


def _erc20_transfer_log(address: ChecksumEvmAddress) -> dict[str, Any]:
    return {
        'topics': [
            '0x' + ERC20_OR_ERC721_TRANSFER.hex(),
            '0x' + '00' * 32,
            '0x' + address_to_bytes32(address).hex(),
        ],
        'address': make_evm_address(),
        'data': '0x',
    }


@pytest.mark.parametrize(('active_at', 'can_batch', 'single_indices'), [
    (0, True, [0]),  # the first receipt is enough
    (2, True, [0]),  # stop before requesting the next chunk
    (2, False, [0, 1, 2]),  # stop early during individual fallback
    (None, True, [0, -1]),  # scan the whole page, including a final singleton
])
def test_spam_receipt_batching(
        ethereum_manager: EthereumManager,
        active_at: int | None,
        can_batch: bool,
        single_indices: list[int],
) -> None:
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    hashes = [make_evm_tx_hash() for _ in range(RECEIPTS_QUERY_BATCH_SIZE + 2)]
    transfer = _erc20_transfer_log(address)
    receipts = {
        tx_hash: {'logs': [transfer] * (1 if idx == active_at else MULTISEND_SPAM_THRESHOLD + 1)}
        for idx, tx_hash in enumerate(hashes)
    }
    with (
        patch.object(inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(inquirer, 'get_token_transaction_hashes', return_value=[[], hashes]),
        patch.object(
            inquirer, 'get_transaction_receipt',
            side_effect=lambda tx_hash, **_: receipts[tx_hash],
        ) as single,
        patch.object(inquirer, 'get_transaction_receipts', return_value=(
            [receipts[tx_hash] for tx_hash in hashes[1:-1]] if can_batch else None
        )) as batch,
    ):
        assert ethereum_manager.transactions._has_only_spam_transfers(
            address=address,
            action='tokentx',
            end_ts=Timestamp(1700000000),
        ) is (active_at is None)

    if active_at == 0:
        batch.assert_not_called()
    else:
        batch.assert_called_once_with(tx_hashes=hashes[1:-1], scan=ReceiptScan())

    assert [call.args[0] for call in single.call_args_list] == [hashes[i] for i in single_indices]


def _is_spammed_by_erc20(
        manager: EthereumManager,
        address: ChecksumEvmAddress,
        logs: Iterable[dict[str, Any]],
) -> bool:
    inquirer = manager.node_inquirer
    tx_hash = make_evm_tx_hash()
    with (
        patch.object(inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(inquirer, 'get_token_transaction_hashes', return_value=[[tx_hash]]),
        patch.object(inquirer, 'get_transaction_receipt', return_value={'logs': logs}),
    ):
        return manager.transactions._has_only_spam_transfers(
            address=address,
            action='tokentx',
            end_ts=Timestamp(1700000000),
        )


@pytest.mark.parametrize(('token_transfers', 'only_spam'), [
    (0, True),
    (MULTISEND_SPAM_THRESHOLD, False),
    (MULTISEND_SPAM_THRESHOLD + 1, True),
])
def test_spam_check_ignores_eip7708_logs(
        ethereum_manager: EthereumManager,
        token_transfers: int,
        only_spam: bool,
) -> None:
    """ETH logs neither establish token activity nor count towards the multisend threshold."""
    transfer = _erc20_transfer_log(address := make_evm_address())
    system_log = dict(transfer, address=str(SYSTEM_ADDRESS).lower())
    logs = iter([transfer] * token_transfers + [system_log])
    assert _is_spammed_by_erc20(ethereum_manager, address, logs) is only_spam

    # Once the threshold is exceeded the rest of the receipt should stay unread.
    assert list(logs) == ([system_log] if token_transfers > MULTISEND_SPAM_THRESHOLD else [])


@pytest.mark.parametrize('nft', [False, True])
def test_spam_check_ignores_other_wallets(ethereum_manager: EthereumManager, nft: bool) -> None:
    """An ignored ERC20 and another wallet's transfer do not establish activity."""
    inquirer = ethereum_manager.node_inquirer
    ignored = _erc20_transfer_log(account := make_evm_address())
    other = _erc20_transfer_log(make_evm_address())
    if nft:
        other['topics'].append('0x' + address_to_bytes32(account).hex())

    with inquirer.database.user_write() as cursor:
        inquirer.database.ignore_multiple_assets(cursor, [f'eip155:1/erc20:{ignored["address"]}'])

    assert _is_spammed_by_erc20(ethereum_manager, account, [ignored, other]) is True


@pytest.mark.parametrize(('count', 'spam'), [
    (MULTISEND_SPAM_THRESHOLD, False),
    (MULTISEND_SPAM_THRESHOLD + 1, True),
])
def test_spam_check_mixed_transfers(
        ethereum_manager: EthereumManager,
        count: int,
        spam: bool,
) -> None:
    """Only ERC20 transfers count towards the ERC20 threshold, even if ours is last."""
    transfer = _erc20_transfer_log(account := make_evm_address())
    other = _erc20_transfer_log(make_evm_address())
    other['address'] = transfer['address']
    nft = _erc20_transfer_log(make_evm_address())
    nft['topics'].append('0x' + '00' * 32)
    logs = [nft, *([other] * (count - 1)), transfer, nft]
    assert _is_spammed_by_erc20(ethereum_manager, account, logs) is spam


def test_spam_check_invalid_single_topic(ethereum_inquirer: EthereumInquirer) -> None:
    """A malformed individual receipt must be retried before recording the scan."""
    transfer = _erc20_transfer_log(make_evm_address())
    transfer['topics'][2] = None
    with (
        patch.object(
            ethereum_inquirer, '_get_transaction_receipt', return_value={'logs': [transfer]},
        ),
        pytest.raises(RemoteError, match='Invalid or removed log'),
    ):
        ethereum_inquirer._get_spam_check_receipt(None, make_evm_tx_hash(), True)


def test_spam_receipt_batch_nft_topics() -> None:
    """The indexed account must be the sender or recipient, not the operator or token id."""
    account = '0x' + address_to_bytes32(make_evm_address()).hex()
    other = '0x' + '00' * 32

    def matches(action: TokenTransferAction, topics: list[str]) -> bool:
        return _has_indexed_transfer([{'topics': topics}], action, account)

    transfer = '0x' + ERC20_OR_ERC721_TRANSFER.hex()
    assert matches('tokennfttx', [transfer, account, other, other])
    assert not matches('tokennfttx', [transfer, other, other, account])
    assert not matches('tokennfttx', [transfer, account, other])
    for signature in (ERC1155_TRANSFER_SINGLE, ERC1155_TRANSFER_BATCH):
        transfer = '0x' + signature.hex()
        assert matches('token1155tx', [transfer, other, other, account])
        assert not matches('token1155tx', [transfer, account, other, other])


@pytest.mark.parametrize('failure', [
    'duplicate', 'missing_logs', 'invalid_log', 'short_topic', 'short_sender', 'empty_logs',
    'unrelated_log', 'other_account', 'timeout', 'missing_receipt', 'rejected', 'rpc_rejected',
    'invalid_request', 'invalid_size', 'size_limit', 'bare_rejection', 'forbidden_batch',
    'bad_address', 'bad_topic', 'wrong_log_hash', 'duplicate_log_index', 'batch_not_found',
    'forbidden_message', 'forbidden_error', 'forbidden_list', 'forbidden_size', 'echoed_hash',
    'connect_timeout', 'batch_reset', 'removed_log', 'removed_single', 'removed_recovered',
    'system_log', 'not_allowed', None,
])
def test_spam_receipt_batch_fallback(
        ethereum_manager: EthereumManager,
        failure: str | None,
) -> None:
    """Only the last receipt establishes activity. A reset or explicit batch rejection
    prevents another batch on the next page.
    """
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    node = NodeName('test', 'http://node.invalid', True, SupportedBlockchain.ETHEREUM)
    nodes = [WeightedNode(node, True, ONE)]
    provider = HTTPProvider(node.endpoint)
    inquirer.rpc_mapping[node] = RPCNode(Web3(provider), is_pruned=False, is_archive=True)
    # A hash containing '429' must not turn a malformed batch into a rate limit.
    hashes = [deserialize_evm_tx_hash(f'0x429{idx:061x}') for idx in range(7)]
    pages = [hashes[:4], hashes[4:]]
    transfer = _erc20_transfer_log(address)

    removed_single = failure in ('removed_single', 'removed_recovered')
    removed_batch = failure == 'removed_log' or removed_single

    def receipt(tx_hash: str) -> dict[str, Any]:
        count = MULTISEND_SPAM_THRESHOLD + 1
        if tx_hash == hashes[-1].hex():
            count = MULTISEND_SPAM_THRESHOLD if removed_batch else 1
        return {
            'transactionHash': tx_hash,
            'logs': [
                dict(transfer, transactionHash=tx_hash, logIndex=hex(i)) for i in range(count)
            ],
        }

    def single_request(method: str, params: list[str]) -> dict[str, Any]:
        assert method == 'eth_getTransactionReceipt'
        result = receipt(params[0])
        if failure == 'system_log':
            logs = result['logs']
            logs.append(dict(logs[-1], address=SYSTEM_ADDRESS, logIndex=hex(len(logs))))
        if removed_single and params[0] == hashes[-1].hex():
            logs = result['logs']
            logs.append(dict(logs[-1], removed=True, logIndex=hex(len(logs))))
        return {'jsonrpc': '2.0', 'id': 1, 'result': result}

    def batch_request(
            calls: list[tuple[str, list[str]]],
    ) -> list[dict[str, Any]] | dict[str, Any]:
        if failure == 'timeout':
            raise requests.ReadTimeout
        if failure == 'batch_reset':
            raise requests.ConnectionError('Connection reset by peer')
        if failure == 'connect_timeout':
            raise requests.ConnectTimeout
        if failure is not None and (body := {
            'rejected': b'',
            'not_allowed': (
                b'{"error":{"code":-32600,"message":"Batch requests are not allowed"}}'
            ),
            'forbidden_batch': b'{"error":{"message":"Batching disabled"}}',
            'forbidden_message': b'{"message":"Batch requests not supported"}',
            'forbidden_error': b'{"error":"Batch requests not supported"}',
            'forbidden_list': b'[{"error":{"message":"Batch requests not supported"}}]',
            'forbidden_size': (
                b'{"error":{"message":"Batch size limit exceeded"}}' if len(calls) > 2 else None
            ),
        }.get(failure)) is not None:
            response = requests.Response()
            response.status_code = 400 if failure == 'rejected' else 403
            response.raw = BytesIO(body)
            raise requests.HTTPError(response=response)
        if failure is not None and (message := {
            'batch_not_found': 'transaction not found',
            'echoed_hash': f'Invalid params for eth_getTransactionReceipt: {calls[0][1][0]}',
            'rpc_rejected': 'Batch requests not supported',
            'bare_rejection': 'This endpoint does not support batch',
            'invalid_request': 'Invalid request',
            'invalid_size': 'Unsupported batch size',
            'size_limit': (
                'Batching is not supported for more than 2 calls' if len(calls) > 2 else None
            ),
        }.get(failure)) is not None:
            return {
                'jsonrpc': '2.0', 'id': None,
                'error': {'code': -32600, 'message': message, 'data': calls},
            }

        results = [receipt(params[0]) for _, params in calls]
        if failure == 'duplicate':
            results[-1] = results[0]
        elif removed_batch:
            logs = results[-1]['logs']
            logs.append(dict(logs[-1], removed=True, logIndex=hex(len(logs))))
        elif failure == 'wrong_log_hash':
            results[-1]['logs'] = results[0]['logs']
        elif failure == 'duplicate_log_index':
            results[-1]['logs'] = [results[-1]['logs'][0]] * (MULTISEND_SPAM_THRESHOLD + 1)
        elif failure == 'missing_logs':
            del results[-1]['logs']
        elif failure == 'invalid_log':
            results[-1]['logs'] = [{'address': transfer['address']}]
        elif failure in ('bad_address', 'bad_topic'):
            entry = dict(transfer, transactionHash=results[-1]['transactionHash'])
            if failure == 'bad_address':
                entry['address'] = '0x01'
            else:
                entry['topics'] = ['0xzz', *transfer['topics'][1:]]
            results[-1]['logs'] = [entry]
        elif failure == 'empty_logs':
            results[-1]['logs'] = []
        elif failure == 'system_log':
            results[-1]['logs'] = [dict(results[-1]['logs'][0], address=SYSTEM_ADDRESS)]
        elif failure is not None and (replacement := {
            'short_topic': (0, '0x01'),
            'short_sender': (1, '0x01'),
            'unrelated_log': (0, '0x' + '00' * 32),
            'other_account': (2, '0x' + '00' * 32),
        }.get(failure)) is not None:
            topics = list(transfer['topics'])
            idx, topic = replacement
            topics[idx] = topic
            results[-1]['logs'] = [dict(transfer, topics=topics)]
        responses = [
            {'jsonrpc': '2.0', 'id': idx, 'result': result} for idx, result in enumerate(results)
        ]
        if failure == 'missing_receipt':
            responses[-1]['result'] = None
        return responses

    with (
        patch.object(inquirer, '_get_configured_nodes', return_value=nodes),
        patch.object(inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(inquirer, 'get_token_transaction_hashes', return_value=pages),
        patch.object(provider, 'make_request', side_effect=single_request) as single,
        patch.object(provider, 'make_batch_request', side_effect=batch_request) as batch,
        patch.object(inquirer, '_try_indexers') as indexer,
    ):
        if failure == 'removed_single':
            indexer.side_effect = RemoteError('offline', cause=FailureCause.NETWORK)
            with pytest.raises(RemoteError):
                ethereum_manager.transactions.address_has_been_spammed(address)
        else:
            if failure == 'removed_recovered':
                indexer.return_value = {
                    **receipt(hashes[-1].hex()),
                    'blockNumber': '0x1', 'cumulativeGasUsed': '0x1', 'gasUsed': '0x1',
                    'transactionIndex': '0x0',
                }
            assert ethereum_manager.transactions.address_has_been_spammed(address) is False
        assert indexer.call_count == int(removed_single)

    with inquirer.database.conn.read_ctx() as cursor:
        assert inquirer.database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_QUERY_TS,
            location=inquirer.chain_name,
            location_name=LAST_SPAM_TXS_CACHE,
            account_id=address,
        ) is None

    if failure is None:
        expected = [page[0] for page in pages]
    elif failure in ('size_limit', 'forbidden_size'):
        expected = [*pages[0], pages[1][0]]
    elif failure in ('empty_logs', 'system_log', 'unrelated_log', 'other_account'):
        expected = [tx_hash for page in pages for tx_hash in (page[0], page[-1])]
    else:
        expected = hashes
    assert [call.args[1][0] for call in single.call_args_list] == [h.hex() for h in expected]
    rejected = failure in (
        'rejected', 'rpc_rejected', 'bare_rejection', 'forbidden_batch',
        'forbidden_message', 'forbidden_error', 'forbidden_list', 'not_allowed', 'batch_reset',
    )
    assert batch.call_count == (1 if rejected else 2)


@pytest.mark.parametrize('status', [200, 400, 403])
def test_spam_receipt_batch_size(ethereum_manager: EthereumManager, status: int) -> None:
    """The indexer yields groups of 10, 10, 10 and 3. Only retry the smaller batch."""
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    node = NodeName('test', 'http://node.invalid', True, SupportedBlockchain.ETHEREUM)
    provider = HTTPProvider(node.endpoint)
    inquirer.rpc_mapping[node] = RPCNode(Web3(provider), is_pruned=False, is_archive=True)
    entries = [{
        'hash': str(make_evm_tx_hash()),
        'timeStamp': str(1700000000 + idx),
        'blockNumber': str(18000000 + idx),
    } for idx in range(33)]
    transfer = _erc20_transfer_log(address)

    def receipt(tx_hash: str) -> dict[str, Any]:
        count = 1 if tx_hash == entries[-1]['hash'] else MULTISEND_SPAM_THRESHOLD + 1
        return {'transactionHash': tx_hash, 'logs': [transfer] * count}

    def batch_request(
            calls: list[tuple[str, list[str]]],
    ) -> list[dict[str, Any]] | dict[str, Any]:
        if len(calls) <= 2:
            return [
                {'jsonrpc': '2.0', 'id': idx, 'result': receipt(params[0])}
                for idx, (_, params) in enumerate(calls)
            ]

        if status == 200:
            return {
                'jsonrpc': '2.0', 'id': None,
                'error': {'code': -32600, 'message': 'Batch size limit exceeded'},
            }
        response = requests.Response()
        response.status_code = status
        response.raw = BytesIO(b'{"error":{"message":"Batch size limit exceeded"}}')
        raise requests.HTTPError(response=response)

    with (
        patch.object(
            inquirer, '_get_configured_nodes', return_value=[WeightedNode(node, True, ONE)],
        ),
        patch.object(inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(inquirer.etherscan, '_query', return_value=entries),
        patch.object(provider, 'make_request', side_effect=lambda method, params: {
            'jsonrpc': '2.0', 'id': 1, 'result': receipt(params[0]),
        }) as single,
        patch.object(provider, 'make_batch_request', side_effect=batch_request) as batch,
    ):
        assert ethereum_manager.transactions.address_has_been_spammed(address) is False

    assert [len(call.args[0]) for call in batch.call_args_list] == [9, 2]
    assert single.call_count == 31
    assert inquirer.get_runtime_state(node) is None


@pytest.mark.parametrize('failure', [
    'connection', 'disconnected', 'timeout', 'rate_limit', 'batch_rate_limit',
    'batch_400_rate_limit', 'batch_disconnected',
])
def test_spam_check_preserves_node_health(
        ethereum_manager: EthereumManager,
        failure: str,
) -> None:
    """A failed node is skipped for this scan only. A subsequent receipt query can use it."""
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    node = NodeName('test', 'http://node.invalid', True, SupportedBlockchain.ETHEREUM)
    nodes = [WeightedNode(node, True, ONE)]
    provider = HTTPProvider(node.endpoint)
    rpc_node = RPCNode(Web3(provider), is_pruned=False, is_archive=True)
    if failure != 'connection':
        inquirer.rpc_mapping[node] = rpc_node

    hashes = [make_evm_tx_hash() for _ in range(4)]
    spam = {'logs': [_erc20_transfer_log(address)] * (MULTISEND_SPAM_THRESHOLD + 1)}
    active = {'logs': [_erc20_transfer_log(address)]}

    def indexer_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            'blockNumber': '0x1', 'cumulativeGasUsed': '0x1', 'gasUsed': '0x1',
            'transactionIndex': '0x0',
            'logs': [dict(entry, logIndex=hex(i)) for i, entry in enumerate(receipt['logs'])],
        }

    response = requests.Response()
    if failure == 'batch_400_rate_limit':
        response.status_code = 400
        response.raw = BytesIO(b'{"error":{"code":429,"message":"Quota exceeded"}}')
    else:
        response.status_code = 429
    throttled = requests.HTTPError(response=response)
    batch_failure = failure.startswith('batch_')
    single_responses: list[dict[str, Any] | Exception] = []
    if batch_failure:
        single_responses.append({'jsonrpc': '2.0', 'id': 1, 'result': spam})
    if failure in ('disconnected', 'batch_disconnected'):
        single_responses.append(requests.ConnectionError())
    elif failure == 'timeout':
        single_responses.append(requests.ReadTimeout())
    elif failure == 'rate_limit':
        single_responses.append(throttled)
    with (
        patch.object(inquirer, '_get_configured_nodes', return_value=nodes),
        patch.object(inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(inquirer, 'get_token_transaction_hashes', return_value=[hashes]),
        patch.object(inquirer, 'attempt_connect', return_value=(False, 'offline')) as connect,
        patch.object(provider, 'make_request', side_effect=single_responses) as single,
        patch.object(provider, 'make_batch_request', side_effect=(
            requests.ConnectionError() if failure == 'batch_disconnected' else throttled
        )) as batch,
        patch.object(inquirer, '_try_indexers', side_effect=[
            indexer_receipt(active if tx_hash == hashes[-1] else spam)
            for tx_hash in hashes[int(batch_failure):]
        ]),
    ):
        assert ethereum_manager.transactions.address_has_been_spammed(address) is False
        assert connect.call_count == int(failure == 'connection')
        assert single.call_count == len(single_responses)
        assert batch.call_count == int(batch_failure)
        assert node.name not in inquirer.failed_to_connect_nodes
        assert inquirer.get_runtime_state(node) is None
        if failure == 'connection':
            inquirer.rpc_mapping[node] = rpc_node
        assert inquirer.rpc_mapping[node] is rpc_node
        single.side_effect = None
        single.return_value = {'jsonrpc': '2.0', 'id': 2, 'result': active}
        assert inquirer.get_transaction_receipt(hashes[-1]) == active
        assert inquirer.get_runtime_state(node) is not None


@pytest.mark.parametrize(('status', 'body'), [
    (403, None),
    (429, None),
    (200, {'error': {'code': 429, 'message': 'Quota exceeded'}}),
    (200, {'error': {'code': -32000, 'message': 'Rate limit exceeded'}}),
    (400, {'error': {'code': 429, 'message': 'Quota exceeded'}}),
    (400, {'error': {'code': -32000, 'message': 'Rate limit exceeded'}}),
    (400, [
        {'error': {'message': 'Batch size limit exceeded'}},
        {'error': {'code': 429, 'message': 'Quota exceeded'}},
    ]),
])
def test_receipt_batch_rate_limit(
        ethereum_inquirer: EthereumInquirer,
        status: int,
        body: dict[str, Any] | list[dict[str, Any]] | None,
) -> None:
    """Outside spam scans, genuine throttling must still cool down the node."""
    node = NodeName('test', 'http://node.invalid', True, SupportedBlockchain.ETHEREUM)
    provider = HTTPProvider(node.endpoint)
    ethereum_inquirer.rpc_mapping[node] = RPCNode(Web3(provider), is_pruned=False, is_archive=True)

    def batch_request(_calls: Any) -> dict[str, Any]:
        if status == 200:
            assert isinstance(body, dict)
            return {'jsonrpc': '2.0', 'id': None, **body}

        response = requests.Response()
        response.status_code = status
        response.raw = BytesIO(b'Forbidden' if body is None else json.dumps(body).encode())
        raise requests.HTTPError(response=response)

    with patch.object(provider, 'make_batch_request', side_effect=batch_request):
        assert ethereum_inquirer.get_transaction_receipts(
            tx_hashes=[make_evm_tx_hash(), make_evm_tx_hash()],
            call_order=[WeightedNode(node, True, ONE)],
        ) is None

    assert ethereum_inquirer.is_node_in_cooldown(node)


def _is_spammed_by_nft(
        manager: EthereumManager,
        nft_address: ChecksumEvmAddress,
        collectible_id: int = 1,
        transfers_num: int = 1,
        other_transfer: bool = False,
        same_recipient: bool = False,
) -> bool:
    """Check an address whose only activity is a transaction with the given NFT transfers"""
    account = make_evm_address()
    receipt = {'logs': [{
        'topics': [
            '0x' + ERC20_OR_ERC721_TRANSFER.hex(),
            '0x' + '00' * 32,
            '0x' + address_to_bytes32(account if same_recipient or i == 0 else make_evm_address()).hex(),  # noqa: E501
            f'0x{collectible_id + i:064x}',
        ],
        'address': nft_address,
    } for i in reversed(range(transfers_num))]}
    if other_transfer:
        receipt['logs'].append(_erc20_transfer_log(make_evm_address()))
    with (
        patch.object(manager.node_inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(manager.node_inquirer, 'get_transaction_receipt', return_value=receipt),
        patch.object(manager.node_inquirer, 'get_token_transaction_hashes', side_effect=lambda action, **kwargs: iter([[make_evm_tx_hash()] if action == 'tokennfttx' else []])),  # noqa: E501
    ):
        return manager.transactions.address_has_been_spammed(account)


def _is_spammed_by_erc1155(
        manager: EthereumManager,
        contract: ChecksumEvmAddress,
        recipients: int | Sequence[int] = 1,
        other_contract_recipients: int = 0,
        token_id: int = 1,
        burn: bool = False,
) -> bool:
    """Check an address whose only activity is transactions sending ERC1155 tokens of the
    contract to the given number of recipients, one transaction per number, and of another
    contract to others"""
    account = make_evm_address()

    def make_log(address: ChecksumEvmAddress, recipient: ChecksumEvmAddress) -> dict[str, Any]:
        return {
            'data': '0x' + encode_abi(['uint256', 'uint256'], [token_id, 1]).hex(),
            'topics': [
                '0x' + ERC1155_TRANSFER_SINGLE.hex(),
                '0x' + '00' * 32,
                '0x' + '00' * 32,
                '0x' + address_to_bytes32(recipient).hex(),
            ],
            'address': address.lower(),  # nodes return lowercase addresses
        }

    receipts = {make_evm_tx_hash(): {'logs': [
        make_log(contract, account if i == 0 else make_evm_address()) for i in range(count)
    ] + ([make_log(contract, ZERO_ADDRESS)] if burn else []) + [
        make_log(make_evm_address(), make_evm_address()) for _ in range(other_contract_recipients)
    ]} for count in (
        [recipients] if isinstance(recipients, int) else recipients
    )}
    with (
        patch.object(manager.node_inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(manager.node_inquirer, 'get_transaction_receipt', side_effect=lambda tx_hash, **_: receipts[tx_hash]),  # noqa: E501
        patch.object(manager.node_inquirer, 'get_token_transaction_hashes', side_effect=lambda action, **kwargs: iter([list(receipts) if action == 'token1155tx' else []])),  # noqa: E501
    ):
        return manager.transactions.address_has_been_spammed(account)


def test_nft_activity_counts_distinct_recipients(ethereum_manager: EthereumManager) -> None:
    """A repeated recipient, a transfer of another asset and a burn do not make a mass airdrop."""
    assert _is_spammed_by_nft(
        ethereum_manager, make_evm_address(), transfers_num=MULTISEND_SPAM_THRESHOLD + 1,
        same_recipient=True,
    ) is False
    assert _is_spammed_by_nft(
        ethereum_manager, make_evm_address(), transfers_num=MULTISEND_SPAM_THRESHOLD,
        other_transfer=True,
    ) is False


def test_erc1155_activity_excludes_burns(ethereum_manager: EthereumManager) -> None:
    assert _is_spammed_by_erc1155(
        ethereum_manager, make_evm_address(), recipients=MULTISEND_SPAM_THRESHOLD, burn=True,
    ) is False


def test_erc1155_tokens_make_an_address_active(ethereum_manager: EthereumManager) -> None:
    """ERC1155 tokens make an address active unless they are ignored, all known tokens of
    their contract are spam, or they were sent to many at once. A token the user marked as not
    spam always does.
    """
    contract, database = make_evm_address(), ethereum_manager.transactions.database
    assert _is_spammed_by_erc1155(ethereum_manager, contract) is False
    with database.user_write() as write_cursor:
        database.ignore_multiple_assets(write_cursor, [f'eip155:1/erc1155:{contract}/7'])
    assert _is_spammed_by_erc1155(ethereum_manager, contract, token_id=7) is True
    assert _is_spammed_by_erc1155(
        ethereum_manager, contract, token_id=7, other_contract_recipients=1,
    ) is True
    assert _is_spammed_by_erc1155(ethereum_manager, contract, recipients=MULTISEND_SPAM_THRESHOLD) is False  # noqa: E501
    assert _is_spammed_by_erc1155(ethereum_manager, contract, recipients=MULTISEND_SPAM_THRESHOLD + 1) is True  # noqa: E501
    assert _is_spammed_by_erc1155(  # recipients of other contracts don't count
        ethereum_manager,
        contract,
        other_contract_recipients=MULTISEND_SPAM_THRESHOLD + 1,
    ) is False
    assert _is_spammed_by_erc1155(  # a multisend doesn't make the contract's later transfers spam
        ethereum_manager,
        contract,
        recipients=[MULTISEND_SPAM_THRESHOLD + 1, 1],
    ) is False

    GlobalDBHandler.add_asset(EvmToken.initialize(
        address=contract,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id='1',
        name='NFT',
        symbol='NFT',
        decimals=0,
        protocol=SPAM_PROTOCOL,
    ))
    assert _is_spammed_by_erc1155(ethereum_manager, contract) is True

    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
            values=(f'eip155:1/erc1155:{contract}/2',),
        )
    assert _is_spammed_by_erc1155(ethereum_manager, contract, recipients=MULTISEND_SPAM_THRESHOLD + 1) is False  # noqa: E501


def test_nfts_make_an_address_active(ethereum_manager: EthereumManager) -> None:
    """NFTs make an address active unless they are ignored, marked as spam, or unknown and
    airdropped to many at once.
    """
    nft_address, database = make_evm_address(), ethereum_manager.transactions.database
    with database.user_write() as write_cursor:
        database.ignore_multiple_assets(write_cursor, [f'eip155:1/erc721:{nft_address}/7'])

    assert _is_spammed_by_nft(ethereum_manager, nft_address, collectible_id=7) is True
    assert _is_spammed_by_nft(
        ethereum_manager, nft_address, collectible_id=7, other_transfer=True,
    ) is True
    assert _is_spammed_by_nft(ethereum_manager, nft_address, collectible_id=8) is False
    assert _is_spammed_by_nft(ethereum_manager, nft_address, transfers_num=50) is False
    assert _is_spammed_by_nft(ethereum_manager, nft_address, transfers_num=51) is True

    for collectible_id, protocol in (('20', None), ('21', SPAM_PROTOCOL)):
        GlobalDBHandler.add_asset(EvmToken.initialize(
            address=nft_address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC721,
            collectible_id=collectible_id,
            name='NFT',
            symbol='NFT',
            decimals=0,
            protocol=protocol,
        ))
    assert _is_spammed_by_nft(ethereum_manager, nft_address, collectible_id=20, transfers_num=51) is False  # noqa: E501
    assert _is_spammed_by_nft(ethereum_manager, nft_address, collectible_id=21) is True


@pytest.mark.parametrize('failing_action', ['tokentx', 'tokennfttx', 'token1155tx'])
def test_failed_spam_check_is_retried(
        blockchain: ChainsAggregator,
        failing_action: str,
) -> None:
    """If the spam check fails the chain is neither active nor inactive, and is checked again."""
    inquirer = blockchain.ethereum.node_inquirer

    def get_hashes(action: str, **kwargs: Any) -> Iterator[list[EVMTxHash]]:
        if action == failing_action:
            raise RecoverableRemoteError('rate limited', cause=FailureCause.RATE_LIMITED)
        return iter([[]])

    with (
        patch.object(inquirer, 'has_activity', return_value=HasChainActivity.TOKENS),
        patch.object(inquirer, 'get_blocknumber_by_time', return_value=1),
        patch.object(inquirer, 'get_token_transaction_hashes', side_effect=get_hashes),
    ):
        assert blockchain.check_single_address_activity(
            address=(address := make_evm_address()),
            chains=[SupportedBlockchain.ETHEREUM],
            started_at=None,
        ) == ([], [SupportedBlockchain.ETHEREUM])

    with blockchain._activity_retries.rechecking() as pending:
        assert (address, SupportedBlockchain.ETHEREUM) in pending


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


def test_sync_remembers_rejected_rpc_batches(ethereum_inquirer: EthereumInquirer) -> None:
    """A rejected transaction batch still permits smaller batches and standalone receipts."""
    node = NodeName('test', 'http://node.invalid', True, SupportedBlockchain.ETHEREUM)
    nodes = [WeightedNode(node, True, ONE)]
    provider = HTTPProvider(node.endpoint)
    ethereum_inquirer.rpc_mapping[node] = RPCNode(Web3(provider), is_pruned=False, is_archive=True)
    hashes = [make_evm_tx_hash() for _ in range(3)]

    def reject_batch(calls: list[tuple[str, list[str]]]) -> None:
        response = requests.Response()
        response.status_code = 400
        response.raw = BytesIO(b'{"message":"Batch size limit exceeded"}')
        raise requests.HTTPError(response=response)

    with patch.object(provider, 'make_batch_request', side_effect=reject_batch) as batch:
        with SYNC_BATCH_LIMITS.set(TransactionBatchLimits()):
            for _ in range(2):
                assert ethereum_inquirer.get_transactions_by_hash(hashes, nodes) is None
            assert batch.call_count == 1
            assert ethereum_inquirer.get_transactions_by_hash(hashes[:2], nodes) is None
            assert batch.call_count == 2
            for _ in range(2):
                assert ethereum_inquirer.get_transaction_receipts(hashes, nodes) is None
            assert batch.call_count == 3

        assert ethereum_inquirer.get_transactions_by_hash(hashes, nodes) is None
        assert batch.call_count == 4


def test_sync_receipt_rejection_skips_combined_batch(ethereum_inquirer: EthereumInquirer) -> None:
    """A failed receipt leg should not cause the parent transactions to be fetched again."""
    node = NodeName('test', 'http://node.invalid', True, SupportedBlockchain.ETHEREUM)
    nodes = [WeightedNode(node, True, ONE)]
    provider = HTTPProvider(node.endpoint)
    ethereum_inquirer.rpc_mapping[node] = RPCNode(Web3(provider), is_pruned=False, is_archive=True)
    hashes = [make_evm_tx_hash() for _ in range(2)]
    methods = []

    def batch_request(calls: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
        methods.append(calls[0][0])
        if calls[0][0] == 'eth_getTransactionByHash':
            return [
                {'jsonrpc': '2.0', 'id': idx, 'result': {'hash': params[0], 'blockNumber': '0x1'}}
                for idx, (_, params) in enumerate(calls)
            ]
        response = requests.Response()
        response.status_code = 400
        response.raw = BytesIO(b'{"message":"Batch requests not supported"}')
        raise requests.HTTPError(response=response)

    with (
        SYNC_BATCH_LIMITS.set(TransactionBatchLimits()),
        patch.object(provider, 'make_batch_request', side_effect=batch_request),
    ):
        for _ in range(2):
            assert ethereum_inquirer.get_transactions_by_hash(hashes, nodes) is None
        assert ethereum_inquirer.get_transaction_receipts(hashes, nodes) is None

    assert methods == ['eth_getTransactionByHash', 'eth_getTransactionReceipt']


def test_transaction_batch_rate_limit_in_http_error(ethereum_inquirer: EthereumInquirer) -> None:
    """An RPC throttle inside HTTP 400 must cool down the node for all requests."""
    node = NodeName('test', 'http://node.invalid', True, SupportedBlockchain.ETHEREUM)
    provider = HTTPProvider(node.endpoint)
    ethereum_inquirer.rpc_mapping[node] = RPCNode(Web3(provider), is_pruned=False, is_archive=True)
    response = requests.Response()
    response.status_code = 400
    response.raw = BytesIO(b'[{"error":{"code":429,"message":"Quota exceeded"}}]')
    limits = TransactionBatchLimits()
    with (
        SYNC_BATCH_LIMITS.set(limits),
        patch.object(
            provider, 'make_batch_request', side_effect=requests.HTTPError(response=response),
        ),
    ):
        assert ethereum_inquirer.get_transactions_by_hash(
            tx_hashes=[make_evm_tx_hash(), make_evm_tx_hash()],
            call_order=[WeightedNode(node, True, ONE)],
        ) is None

    assert ethereum_inquirer.is_node_in_cooldown(node)
    assert limits.transactions == {}
