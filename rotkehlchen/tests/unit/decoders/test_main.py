import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.utils import get_evm_token
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.ethereum.constants import CPT_KRAKEN
from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
from rotkehlchen.chain.ethereum.transactions import EthereumTransactions
from rotkehlchen.chain.evm.constants import GENESIS_HASH, SYSTEM_ADDRESS, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_APPROVE,
    ERC20_OR_ERC721_TRANSFER,
)
from rotkehlchen.chain.evm.decoding.zora.constants import CPT_ZORA
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_USDT
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.l2withl1feestx import DBL2WithL1FeesTx
from rotkehlchen.errors.misc import InputError, NotERC20Conformant
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.history.data_issues.transaction_diagnostics import inspect_transaction
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.tasks.assets import MULTISEND_SPAM_THRESHOLD
from rotkehlchen.tests.utils.constants import A_OPTIMISM_USDT
from rotkehlchen.tests.utils.ethereum import (
    INFURA_ETH_NODE,
    get_decoded_events_of_transaction,
    txreceipt_to_data,
)
from rotkehlchen.tests.utils.factories import (
    make_ethereum_event,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.tests.utils.messages import consume_errors, consume_warnings
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    CacheType,
    ChainID,
    EvmTransaction,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes
from rotkehlchen.utils.misc import address_to_bytes32, ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.gnosis.manager import GnosisManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.types import ChecksumEvmAddress

# Have to use a constant instead of make_evm_address() because vcr doesn't work otherwise.
ADDRESS_WITHOUT_GENESIS_TX = '0x4bBa290826C253BD854121346c370a9886d1bC26'


def test_decoders_initialization(ethereum_transaction_decoder: EthereumTransactionDecoder):
    """Make sure that all decoders we have created for ethereum are detected and initialized"""
    assert set(ethereum_transaction_decoder.decoders.keys()) == {
        'Aave',
        'Aavegho',
        'Aavev1',
        'Aavev2',
        'Aavev3',
        'Across',
        'Airdrops',
        'AuraFinance',
        'Aztec',
        'Balancerv1',
        'Balancerv2',
        'Balancerv3',
        'BaseBridge',
        'BeefyFinance',
        'Blur',
        'Cctp',
        'CctpV2',
        'Clipper',
        'Compoundv2',
        'Compoundv3',
        'Connext',
        'Cowswap',
        'Crosscurve',
        'Curve',
        'Curvelend',
        'Curvecrvusd',
        'Diva',
        'Defisaver',
        'Dripsv1',
        'Dxdaomesa',
        'Digixdao',
        'Eas',
        'Efp',
        'Eigenlayer',
        'Ens',
        'Erc4337',
        'Eth2',
        'Ethena',
        'FirebirdFinance',
        'Fluence',
        'Fluid',
        'FlyingTulipFtusd',
        'FlyingTulipLend',
        'FlyingTulipPut',
        'FrankencoinSavings',
        'Gearbox',
        'Gitcoin',
        'Gitcoinv2',
        'Giveth',
        'Golem',
        'GweiNames',
        'HarvestFinance',
        'Hedgey',
        'Juicebox',
        'Kiln',
        'KilnDefi',
        'Kyber',
        'Lido',
        'LidoCsm',
        'Lifi',
        'Liquity',
        'Lockedgno',
        'Makerdao',
        'Magpie',
        'Makerdaosai',
        'Merkl',
        'Metamask',
        'Monerium',
        'Morpho',
        'MorphoBlue',
        'Polygon',
        'Pendle',
        'Safe',
        'Octant',
        'Odosv1',
        'Odosv2',
        'Omni',
        'Omnibridge',
        'Oneinchv1',
        'Oneinchv2',
        'Oneinchv3',
        'Oneinchv4',
        'Oneinchv5',
        'Oneinchv6',
        'OpenOcean',
        'SuperchainBridgebase',
        'SuperchainBridgeop',
        'Paraswapv5',
        'Paraswapv6',
        'Paladin',
        'PickleFinance',
        'PolygonPosBridge',
        'PrivacyPools',
        'Puffer',
        'RainbowDecoder',
        'Relay',
        'Rotki',
        'Safemultisig',
        'ScrollBridge',
        'Sparklend',
        'Sparksavings',
        'Shutter',
        'Sky',
        'SocketBridgeDecoder',
        'Stakedao',
        'Stakedaov2',
        'SummerFi',
        'Superfluid',
        'Sushiswap',
        'Symbiosis',
        'Synthetix',
        'Thegraph',
        'Uniswapv1',
        'Uniswapv2',
        'Uniswapv3',
        'Uniswapv4',
        'Votium',
        'Zksync',
        'Zora',
        'Hop',
        'Convex',
        'Weth',
        'Yearn',
        'Yearnvesting',
        'Yearnygov',
        'ArbitrumOneBridge',
        'XdaiBridge',
        'Zerox',
        'WooFi',
        'Zapper',
        'Zerion',
        'Oneinchliquidity',
    }

    counterparty_ids = {counterparty.identifier for counterparty in ethereum_transaction_decoder.rules.all_counterparties}  # noqa: E501
    assert counterparty_ids == {
        '0x',
        'across',
        'aura-finance',
        'aztec',
        'kyber',
        'kyber legacy',
        'element-finance',
        'badger',
        'makerdao vault',
        '1inch-v2',
        'uniswap',
        'curve',
        'drips',
        'digixdao',
        'gnosis-chain',
        'ens',
        'eas',
        'efp',
        'firebird-finance',
        'fluence',
        'fluid',
        'flying-tulip',
        'frankencoin',
        'liquity',
        'Locked GNO',
        'shapeshift',
        'hop',
        '1inch',
        'gitcoin',
        'gns',
        'golem',
        'gho',
        'polygon',
        'kraken',
        'makerdao migration',
        'uniswap-v1',
        'uniswap-v2',
        'uniswap-v3',
        'uniswap-v4',
        'zksync',
        'frax',
        'hedgey',
        'makerdao dsr',
        'makerdao sai',
        'pickle finance',
        'harvest finance',
        'stakedao',
        'stakedao-v2',
        'convex',
        'votium',
        'aave',
        'aave-v1',
        'aave-v2',
        'aave-v3',
        'account delegation',
        'compound',
        'compound-v3',
        'connext',
        'dxdaomesa',
        '1inch-v1',
        'sushiswap',
        'sushiswap-v2',
        'weth',
        'yearn-v1',
        'yearn-v2',
        'yearn-v3',
        'yearn-vesting',
        'yearn_staking',
        'balancer-v1',
        'balancer-v2',
        'balancer-v3',
        'optimism',
        'eth2',
        'ethena',
        'cowswap',
        '1inch-v3',
        '1inch-v4',
        '1inch-v5',
        '1inch-v6',
        'safe-multisig',
        'safe',
        'scroll',
        'spark',
        'diva',
        'arbitrum_one',
        'base',
        'beefy_finance',
        'thegraph',
        'octant',
        'monerium',
        'morpho',
        'metamask_swaps',
        'paraswap',
        'pendle',
        'ygov',
        'socket',
        'juicebox',
        'kiln',
        'shutter',
        'eigenlayer',
        'omni',
        'blur',
        'lido',
        'lido-csm',
        'lifi',
        'cctp',
        'gearbox',
        'paladin',
        'defisaver',
        'odos-v1',
        'odos-v2',
        'sky',
        'privacy-pools',
        'puffer',
        'openocean',
        'rainbow_swaps',
        'relay',
        'poloniex',
        'uphold',
        'magpie',
        'merkl',
        'summer-fi',
        'rotki',
        'superfluid',
        'symbiosis',
        'synthetix',
        'woo-fi',
        'crosscurve',
        'giveth',
        'morpho_blue',
        'clipper',
        'zerion',
        'zapper',
        '1inch-liquidity',
        CPT_ZORA,
    }


@pytest.mark.parametrize('ethereum_accounts', [['0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045']])
def test_no_logs_and_zero_eth(
        database,
        ethereum_accounts,
        ethereum_transaction_decoder,
):
    """
    Data taken from
    https://etherscan.io/tx/0x9a95424c48d36bb2f60fb7684a1068c08ec643c64144e7cdfbe5fb3fc820aa7f
    """
    user_address = ethereum_accounts[0]
    sender = '0xF99973C9F33793cb83a4590daF15b36F0ab62228'
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x9a95424c48d36bb2f60fb7684a1068c08ec643c64144e7cdfbe5fb3fc820aa7f')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=0,
        block_number=0,
        from_address=sender,
        to_address=user_address,
        value=0,
        gas=0,
        gas_price=0,
        gas_used=0,
        input_data=b'',
        nonce=0,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[],
    )
    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=0,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Receive 0 ETH from {sender}',
            address=sender,
            identifier=None,
            extra_data=None,
        ),
    ]


@pytest.mark.parametrize(('ethereum_accounts', 'optimism_accounts', 'tether_address', 'chain'), [
    (['0x4bBa290826C253BD854121346c370a9886d1bC26', '0xED2f12B896d0C7BFf4050d3D8c4f95Bd61aAa12d'], [], '0xdAC17F958D2ee523a2206206994597C13D831ec7', ChainID.ETHEREUM),  # noqa: E501
    ([], ['0x4bBa290826C253BD854121346c370a9886d1bC26', '0xED2f12B896d0C7BFf4050d3D8c4f95Bd61aAa12d'], '0x94b008aA00579c1307B0EF2c499aD98a8ce58e58', ChainID.OPTIMISM),  # noqa: E501
])
def test_simple_erc20_transfer(
        database,
        ethereum_accounts,
        optimism_accounts,
        ethereum_transaction_decoder,
        optimism_transaction_decoder,
        tether_address,
        chain,
):
    """
    Data taken from
    https://etherscan.io/tx/0xbb58b36ddc027a1070131e68b915e5f0dca37767b020ed164eda681725b5ca4e
    """
    accounts = ethereum_accounts if chain == ChainID.ETHEREUM else optimism_accounts
    from_address = accounts[0]
    to_address = accounts[1]
    transaction = L2WithL1FeesTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xbb58b36ddc027a1070131e68b915e5f0dca37767b020ed164eda681725b5ca4e')),  # noqa: E501
        chain_id=chain,
        timestamp=0,
        block_number=0,
        from_address=from_address,
        to_address=tether_address,
        value=0,
        gas=45000,
        gas_price=10000000000,
        gas_used=45000,
        input_data=b'',
        nonce=0,
        l1_fee=100000000000000,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=chain,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=73,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000000000000000000243de35'),
                address=tether_address,
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x0000000000000000000000004bba290826c253bd854121346c370a9886d1bc26'),
                    hexstring_to_bytes('0x000000000000000000000000ed2f12b896d0c7bff4050d3d8c4f95bd61aaa12d'),
                ],
            ),
        ],
    )
    dbevmtx = DBEvmTx(database) if chain == ChainID.ETHEREUM else DBL2WithL1FeesTx(database)
    tx_decoder = ethereum_transaction_decoder if chain is ChainID.ETHEREUM else optimism_transaction_decoder  # noqa: E501
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
    events, _, _ = tx_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=Timestamp(0),
            location=location_from_chain_id(chain),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00045') if chain is ChainID.ETHEREUM else FVal('0.00055'),
            location_label=from_address,
            counterparty=CPT_GAS,
            identifier=None,
            extra_data=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=74,
            timestamp=Timestamp(0),
            location=location_from_chain_id(chain),
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDT if chain is ChainID.ETHEREUM else A_OPTIMISM_USDT,
            amount=FVal('38.002229'),
            location_label=from_address,
            notes=f'Transfer 38.002229 USDT from {from_address} to {to_address}',
            address=to_address,
            identifier=None,
            extra_data=None,
        ),
    ]


@pytest.mark.parametrize('ethereum_accounts', [['0x4bBa290826C253BD854121346c370a9886d1bC26']])
def test_decode_skips_db_query_for_known_tx_id(
        database,
        ethereum_accounts,
        ethereum_transaction_decoder,
):
    """When the transaction's db_id is already resolved (the normal path, since the caller
    resolves it before decoding), _decode_transaction must not open a read transaction to
    re-query it. Regression test for the db_id==-1 guard.
    """
    user_address = ethereum_accounts[0]
    tether_address = string_to_evm_address('0xdAC17F958D2ee523a2206206994597C13D831ec7')
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xbb58b36ddc027a1070131e68b915e5f0dca37767b020ed164eda681725b5ca4e')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=0,
        from_address=user_address,
        to_address=tether_address,
        value=0,
        gas=45000,
        gas_price=10000000000,
        gas_used=45000,
        input_data=b'',
        nonce=0,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=73,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000000000000000000243de35'),
                address=tether_address,
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000d8da6bf26964af9d7eed9e03e53415d37aa96045'),
                    hexstring_to_bytes('0x000000000000000000000000' + user_address[2:].lower()),
                ],
            ),
        ],
    )
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [transaction], relevant_address=None)

    with database.conn.read_ctx() as cursor:  # resolve & cache db_id, as the real caller does
        transaction.get_or_query_db_id(cursor)

    with patch.object(
        EvmTransaction,
        'get_or_query_db_id',
        autospec=True,
        side_effect=lambda self, cursor: self.db_id,
    ) as db_id_mock:
        ethereum_transaction_decoder._decode_transaction(
            transaction=transaction,
            tx_receipt=receipt,
        )

    db_id_mock.assert_not_called()  # db_id was already known, so no re-query happens


@pytest.mark.parametrize('gnosis_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('event_type', [HistoryEventType.RECEIVE, HistoryEventType.SPEND])
@pytest.mark.parametrize('with_approvals', [False, True])
def test_erc721_batch_only_detects_tracked_transfers(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        gnosis_manager: GnosisManager,
        event_type: HistoryEventType,
        with_approvals: bool,
) -> None:
    """A distributor's batch should only create the collectible sent to or from our account.

    Many ERC721 contracts also log an Approval for each id they mint, as the smartdiving.game mints
    to 150 accounts at once on Polygon do. Those of untracked owners must not create tokens either.
    The batch goes to 3000 wallets in a transaction the user did not send, so it is spam.
    """
    user = gnosis_accounts[0]
    decoder = gnosis_manager.transactions_decoder
    transaction = EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.GNOSIS,
        timestamp=Timestamp(1700000000),
        block_number=31000000,
        from_address=make_evm_address(),
        to_address=(collection := make_evm_address()),
        value=0,
        gas=10000000,
        gas_price=1,
        gas_used=9000000,
        input_data=b'',
        nonce=0,
    )
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [transaction], relevant_address=user)

    sender = address_to_bytes32(transaction.from_address)
    receipt = EvmTxReceipt(
        tx_hash=transaction.tx_hash,
        chain_id=ChainID.GNOSIS,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=i,
                data=b'',
                address=collection,
                topics=[ERC20_OR_ERC721_TRANSFER, sender, (i + 1).to_bytes(32), i.to_bytes(32)],
            ) for i in range(3000)
        ],
    )
    tracked_id = 2876
    user_topic = 2 if event_type == HistoryEventType.RECEIVE else 1
    receipt.logs[tracked_id].topics[user_topic] = address_to_bytes32(user)
    if with_approvals:
        operator = address_to_bytes32(make_evm_address())
        receipt.logs.extend(
            EvmTxReceiptLog(
                log_index=3000 + i,
                data=b'',
                address=collection,
                topics=[ERC20_OR_ERC721_APPROVE, (i + 1).to_bytes(32), operator, i.to_bytes(32)],
            ) for i in range(3000) if i != tracked_id
        )
    identifier = f'eip155:100/erc721:{collection}/{tracked_id}'
    database.msg_aggregator.add_message(WSMessageType.DATA_ISSUES_REMOVED, {'assets': ['ETH']})
    with patch.object(
        decoder.evm_inquirer,
        'get_erc721_contract_info',
        return_value={'name': 'Test', 'symbol': 'T'},
    ) as query:
        events = decoder.decode_transaction_without_persistence(transaction, receipt, reload=False)
        assert [(e.event_type, e.location_label, e.asset.identifier) for e in events] == [
            (event_type, user, identifier),
        ]
        messages, dropped = database.msg_aggregator.consume_held()
        assert dropped == 0
        assert [(m['type'], m['data']) for m in messages] == [
            (WSMessageType.DATA_ISSUES_REMOVED, {'assets': ['ETH']}),
            (WSMessageType.NEW_TOKEN_DETECTED, {
                'token_identifier': identifier,
                'token_kind': 'evm',
                'is_ignored': True,
                'seen_tx_reference': str(transaction.tx_hash),
            }),
        ]
        assert decoder.decode_transaction_without_persistence(
            transaction, receipt, reload=False,
        ) == events
        assert database.msg_aggregator.consume_held() == ([], 0)
        query.assert_called_once_with(collection)


def _erc721_log(
        topic: bytes,
        collection: ChecksumEvmAddress,
        first: ChecksumEvmAddress,
        second: ChecksumEvmAddress,
        token_id: int,
) -> EvmTxReceiptLog:
    """Create a Transfer (from, to) or Approval (owner, approved) log of an ERC721 id. The log
    index is set by _decode_erc721_logs."""
    return EvmTxReceiptLog(
        log_index=0,
        data=b'',
        address=collection,
        topics=[
            topic,
            address_to_bytes32(first),
            address_to_bytes32(second),
            token_id.to_bytes(32),
        ],
    )


def _mint_logs(collection: ChecksumEvmAddress, recipients: int) -> list[EvmTxReceiptLog]:
    """Create the logs of a mint of ids 100 onwards to as many untracked wallets"""
    return [_erc721_log(
        ERC20_OR_ERC721_TRANSFER, collection, ZERO_ADDRESS, make_evm_address(), 100 + i,
    ) for i in range(recipients)]


def _decode_erc721_logs(
        database: DBHandler,
        gnosis_manager: GnosisManager,
        logs: list[EvmTxReceiptLog],
        from_address: ChecksumEvmAddress | None = None,
        store_receipt: bool = False,
) -> None:
    """Decode a transaction with the given logs, sent by an untracked address by default. With
    store_receipt its logs are saved too, as for a transaction decoded earlier."""
    logs = [dataclasses.replace(log, log_index=index) for index, log in enumerate(logs)]
    transaction = EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.GNOSIS,
        timestamp=Timestamp(1700000000),
        block_number=31000000,
        from_address=from_address or make_evm_address(),
        to_address=logs[0].address,
        value=0,
        gas=20000000,
        gas_price=1,
        gas_used=15000000,
        input_data=b'',
        nonce=0,
    )
    receipt = EvmTxReceipt(
        tx_hash=transaction.tx_hash,
        chain_id=ChainID.GNOSIS,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=logs,
    )
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(write_cursor, [transaction], relevant_address=None)
        if store_receipt:
            tx_id = transaction.get_or_query_db_id(write_cursor)
            write_cursor.execute(
                'INSERT INTO evmtx_receipts(tx_id, contract_address, status, type) '
                'VALUES(?, ?, ?, ?)',
                (tx_id, None, 1, 0),
            )
            for entry in logs:
                log_id = write_cursor.execute(
                    'INSERT INTO evmtx_receipt_logs(tx_id, log_index, data, address) '
                    'VALUES(?, ?, ?, ?) RETURNING identifier',
                    (tx_id, entry.log_index, entry.data, entry.address),
                ).fetchone()[0]
                write_cursor.executemany(
                    'INSERT INTO evmtx_receipt_log_topics(log, topic, topic_index) '
                    'VALUES(?, ?, ?)',
                    [(log_id, topic, index) for index, topic in enumerate(entry.topics)],
                )

    with patch.object(
        gnosis_manager.transactions_decoder.evm_inquirer,
        'get_erc721_contract_info',
        return_value={'name': 'NFT Mining', 'symbol': 'NFTM'},
    ):
        gnosis_manager.transactions_decoder.decode_transaction_without_persistence(
            transaction, receipt, reload=False,
        )


def _is_hidden_erc721(database: DBHandler, collection: ChecksumEvmAddress, token_id: int) -> bool:
    """Check if the ERC721 token is marked as spam and ignored. Fails if only one of them is."""
    token = get_evm_token(
        evm_address=collection,
        chain_id=ChainID.GNOSIS,
        token_kind=TokenKind.ERC721,
        collectible_id=str(token_id),
    )
    assert token is not None
    with database.conn.read_ctx() as cursor:
        is_ignored = token.identifier in database.get_ignored_asset_ids(cursor)

    assert is_ignored is (token.protocol == SPAM_PROTOCOL)
    return is_ignored


@pytest.mark.parametrize('gnosis_accounts', [[make_evm_address(), make_evm_address()]])
@pytest.mark.parametrize(('recipients', 'sent_by_user', 'expected_hidden'), [
    (MULTISEND_SPAM_THRESHOLD, False, True),  # the user is one more recipient
    (MULTISEND_SPAM_THRESHOLD - 1, False, False),
    (MULTISEND_SPAM_THRESHOLD, True, False),
])
def test_erc721_mass_mint_is_hidden(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        gnosis_manager: GnosisManager,
        recipients: int,
        sent_by_user: bool,
        expected_hidden: bool,
) -> None:
    """An ERC721 collection minted to many wallets starts hidden, unless the user sent the
    transaction. Seen on Polygon with `NFT Mining`, minted to 300 wallets in one transaction."""
    collection, user = make_evm_address(), gnosis_accounts[0]
    _decode_erc721_logs(
        database=database,
        gnosis_manager=gnosis_manager,
        logs=[
            _erc721_log(ERC20_OR_ERC721_TRANSFER, collection, ZERO_ADDRESS, user, 3),
            *_mint_logs(collection, recipients),
        ],
        from_address=gnosis_accounts[1] if sent_by_user else None,
    )
    assert _is_hidden_erc721(database, collection, token_id=3) is expected_hidden


@pytest.mark.parametrize('gnosis_accounts', [[make_evm_address()]])
def test_erc721_burn_and_one_wallet_are_not_recipients(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        gnosis_manager: GnosisManager,
) -> None:
    """Only distinct wallets count: a burn to the zero address does not, and neither do many
    ids sent to the same wallet."""
    burned, repeated, user = make_evm_address(), make_evm_address(), gnosis_accounts[0]
    _decode_erc721_logs(
        database=database,
        gnosis_manager=gnosis_manager,
        logs=[
            _erc721_log(ERC20_OR_ERC721_TRANSFER, burned, ZERO_ADDRESS, user, 3),
            *_mint_logs(burned, MULTISEND_SPAM_THRESHOLD - 1),
            _erc721_log(ERC20_OR_ERC721_TRANSFER, burned, make_evm_address(), ZERO_ADDRESS, 1),
        ],
    )
    assert _is_hidden_erc721(database, burned, token_id=3) is False

    other = make_evm_address()
    _decode_erc721_logs(
        database=database,
        gnosis_manager=gnosis_manager,
        logs=[
            _erc721_log(ERC20_OR_ERC721_TRANSFER, repeated, ZERO_ADDRESS, user, 3),
            *(_erc721_log(ERC20_OR_ERC721_TRANSFER, repeated, ZERO_ADDRESS, other, 100 + i)
              for i in range(MULTISEND_SPAM_THRESHOLD + 10)),
        ],
    )
    assert _is_hidden_erc721(database, repeated, token_id=3) is False


@pytest.mark.parametrize('gnosis_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('kept_by', ['used_collection', 'not_spam_mark'])
def test_erc721_mass_mint_of_a_kept_collection(
        database: DBHandler,
        globaldb: GlobalDBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        gnosis_manager: GnosisManager,
        kept_by: str,
) -> None:
    """A mass mint is kept if the user used the collection in an own transaction, or marked one
    of its tokens as not being spam"""
    collection, user = make_evm_address(), gnosis_accounts[0]
    if kept_by == 'used_collection':
        _decode_erc721_logs(
            database=database,
            gnosis_manager=gnosis_manager,
            logs=[_erc721_log(ERC20_OR_ERC721_TRANSFER, collection, ZERO_ADDRESS, user, 1000)],
            from_address=user,
            store_receipt=True,
        )
    else:
        with globaldb.conn.write_ctx() as write_cursor:
            globaldb_set_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
                values=(f'eip155:100/erc721:{collection}/1000',),
            )

    _decode_erc721_logs(
        database=database,
        gnosis_manager=gnosis_manager,
        logs=[
            _erc721_log(ERC20_OR_ERC721_TRANSFER, collection, ZERO_ADDRESS, user, 3),
            *_mint_logs(collection, MULTISEND_SPAM_THRESHOLD),
        ],
    )
    assert _is_hidden_erc721(database, collection, token_id=3) is False


@pytest.mark.parametrize('gnosis_accounts', [[make_evm_address()]])
def test_erc721_known_token_is_left_alone_by_a_mass_transfer(
        database: DBHandler,
        globaldb: GlobalDBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        gnosis_manager: GnosisManager,
) -> None:
    """A token the user already has is not marked as spam when it leaves in someone else's
    transaction that sends the collection to many wallets"""
    collection, user = make_evm_address(), gnosis_accounts[0]
    _decode_erc721_logs(
        database=database,
        gnosis_manager=gnosis_manager,
        logs=[_erc721_log(ERC20_OR_ERC721_TRANSFER, collection, ZERO_ADDRESS, user, 3)],
    )
    identifier = f'eip155:100/erc721:{collection}/3'
    with globaldb.conn.read_ctx() as cursor:
        before = cursor.execute('SELECT * FROM evm_tokens WHERE identifier=?', (identifier,)).fetchall()  # noqa: E501
    database.msg_aggregator.consume_held()

    _decode_erc721_logs(
        database=database,
        gnosis_manager=gnosis_manager,
        logs=[
            _erc721_log(ERC20_OR_ERC721_TRANSFER, collection, user, make_evm_address(), 3),
            *_mint_logs(collection, MULTISEND_SPAM_THRESHOLD + 1),
        ],
    )
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT * FROM evm_tokens WHERE identifier=?', (identifier,)).fetchall() == before  # noqa: E501
    assert _is_hidden_erc721(database, collection, token_id=3) is False
    assert database.msg_aggregator.consume_held() == ([], 0)


@pytest.mark.parametrize('gnosis_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('approval_first', [True, False])
def test_erc721_approval_and_transfer_agree_on_spam(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        gnosis_manager: GnosisManager,
        approval_first: bool,
) -> None:
    """A new id that a tracked owner's Approval and Transfer both log in a mass transfer is
    created once, hidden, whichever of the two logs comes first"""
    collection, user = make_evm_address(), gnosis_accounts[0]
    approval = _erc721_log(ERC20_OR_ERC721_APPROVE, collection, user, ZERO_ADDRESS, 3)
    transfer = _erc721_log(ERC20_OR_ERC721_TRANSFER, collection, user, make_evm_address(), 3)
    database.msg_aggregator.consume_held()
    _decode_erc721_logs(
        database=database,
        gnosis_manager=gnosis_manager,
        logs=[
            *([approval, transfer] if approval_first else [transfer, approval]),
            *_mint_logs(collection, MULTISEND_SPAM_THRESHOLD + 1),
        ],
    )
    assert _is_hidden_erc721(database, collection, token_id=3) is True
    messages, _ = database.msg_aggregator.consume_held()
    assert [
        (m['data']['token_identifier'], m['data'].get('is_ignored')) for m in messages
        if m['type'] == WSMessageType.NEW_TOKEN_DETECTED
    ] == [(f'eip155:100/erc721:{collection}/3', True)]


@pytest.mark.parametrize('ethereum_accounts', [['0x4bBa290826C253BD854121346c370a9886d1bC26']])
def test_token_resolved_only_for_transfer_logs(
        database,
        ethereum_accounts,
        ethereum_transaction_decoder,
):
    """Only transfer/approval logs should trigger the per-log token resolution (get_evm_token).
    Other logs (e.g. a pool Swap event) must not, since their decoding rules never use the token
    and the lookup would be a wasted uncached global-DB miss for the non-token emitter.

    Regression test for the topic-gate on the get_evm_token call in the per-log decoding loop.
    """
    user_address = ethereum_accounts[0]
    tether_address = string_to_evm_address('0xdAC17F958D2ee523a2206206994597C13D831ec7')
    # a non-token emitter (stands in for a pool/router emitting a Swap/Sync/etc. event)
    non_token_emitter = string_to_evm_address('0xED2f12B896d0C7BFf4050d3D8c4f95Bd61aAa12d')
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xbb58b36ddc027a1070131e68b915e5f0dca37767b020ed164eda681725b5ca4e')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=0,
        from_address=user_address,
        to_address=non_token_emitter,
        value=0,
        gas=45000,
        gas_price=10000000000,
        gas_used=45000,
        input_data=b'',
        nonce=0,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(  # a non-transfer log (e.g. a Swap event) -> must not resolve a token
                log_index=72,
                data=b'',
                address=non_token_emitter,
                topics=[hexstring_to_bytes('0x' + 'ab' * 32)],
            ),
            EvmTxReceiptLog(  # an internal ETH transfer using the same topic as the token
                log_index=73,
                data=(10**18).to_bytes(32),
                address=SYSTEM_ADDRESS,
                topics=[
                    ERC20_OR_ERC721_TRANSFER,
                    address_to_bytes32(non_token_emitter),
                    address_to_bytes32(user_address),
                ],
            ),
            EvmTxReceiptLog(  # a transfer to the tracked user -> must resolve its token
                log_index=74,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000000000000000000243de35'),
                address=tether_address,
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000d8da6bf26964af9d7eed9e03e53415d37aa96045'),
                    hexstring_to_bytes('0x000000000000000000000000' + user_address[2:].lower()),
                ],
            ),
        ],
    )
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [transaction], relevant_address=None)

    with patch(
        'rotkehlchen.chain.evm.decoding.decoder.get_evm_token',
        wraps=get_evm_token,
    ) as get_token_mock:
        ethereum_transaction_decoder._decode_transaction(
            transaction=transaction,
            tx_receipt=receipt,
        )

    resolved_addresses = {call.kwargs['evm_address'] for call in get_token_mock.call_args_list}
    assert resolved_addresses == {tether_address}


@pytest.mark.parametrize('ethereum_accounts', [['0xC6392aD8A14794eA57D237D12017E7295bea2363']])
def test_eip7708_eth_transfer(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Replay a Sepolia transfer through the Ethereum decoder. Its ETH log looks like ERC20."""
    tx = EvmTransaction(
        tx_hash=deserialize_evm_tx_hash('0xe1ce880a74ac6dd5dc917d7acffdcfd1ae17c1b92ef082d2ef1a0816c2137f1f'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1798213164),
        block_number=12410564,
        from_address=ethereum_accounts[0],
        to_address=(recipient := string_to_evm_address('0xC761C33005065Bc42FFC0cf152D2F3E07263e7Ec')),  # noqa: E501
        value=25000000000000000,
        gas=25200,
        gas_price=30000000000,
        gas_used=21000,
        input_data=b'',
        nonce=2437511,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx.tx_hash,
        chain_id=tx.chain_id,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[EvmTxReceiptLog(
            log_index=0,
            data=tx.value.to_bytes(32),
            address=string_to_evm_address('0xffffFFFfFFffffffffffffffFfFFFfffFFFfFFfE'),
            topics=[
                ERC20_OR_ERC721_TRANSFER,
                address_to_bytes32(tx.from_address),
                address_to_bytes32(recipient),
            ],
        )],
    )
    with database.user_write() as cursor:
        db = DBEvmTx(database)
        db.add_transactions(cursor, [tx], relevant_address=tx.from_address)
        db.add_or_ignore_receipt_data(cursor, tx.chain_id, txreceipt_to_data(receipt))

    with patch.object(
        ethereum_transaction_decoder.evm_inquirer, 'multicall_2', return_value=[(True, b'')] * 3,
    ) as multicall:
        events = ethereum_transaction_decoder.decode_and_get_transaction_hashes(
            ignore_cache=False, tx_hashes=[tx.tx_hash],
        )

    multicall.assert_not_called()
    assert [(e.event_type, e.event_subtype, e.asset, e.amount) for e in events] == [
        (HistoryEventType.SPEND, HistoryEventSubType.FEE, A_ETH, FVal('0.00063')),
        (HistoryEventType.SPEND, HistoryEventSubType.NONE, A_ETH, FVal('0.025')),
    ]
    result = inspect_transaction(database, events[0].group_identifier)
    assert result is not None
    assert result['transaction_metadata']['logs'][0]['address'] == SYSTEM_ADDRESS
    assert result['receipt_comparison']['unvalued_token_transfers'] == []
    assert result['receipt_comparison']['discrepancies'] == []


@pytest.mark.parametrize(('ethereum_accounts', 'optimism_accounts', 'chain'), [
    (['0x4bBa290826C253BD854121346c370a9886d1bC26', '0x38C3f1Ab36BdCa29133d8AF7A19811D10B6CA3FC'], [], ChainID.ETHEREUM),  # noqa: E501
    ([], ['0x4bBa290826C253BD854121346c370a9886d1bC26', '0x38C3f1Ab36BdCa29133d8AF7A19811D10B6CA3FC'], ChainID.OPTIMISM),  # noqa: E501
])
def test_eth_transfer(
        database,
        ethereum_accounts,
        optimism_accounts,
        ethereum_transaction_decoder,
        optimism_transaction_decoder,
        chain,
):
    """
    Data taken from
    https://etherscan.io/tx/0x8caa7df2ebebfceb98207605e64691202b9e7498c3cccdbccb41c1600cf16e65
    """
    accounts = ethereum_accounts if chain is ChainID.ETHEREUM else optimism_accounts
    from_address = accounts[0]
    to_address = accounts[1]
    transaction = L2WithL1FeesTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x8caa7df2ebebfceb98207605e64691202b9e7498c3cccdbccb41c1600cf16e65')),  # noqa: E501
        chain_id=chain,
        timestamp=0,
        block_number=0,
        from_address=from_address,
        to_address=to_address,
        value=500000000000000000,
        gas=2e5,
        gas_price=10 * 1e9,  # 10 gwei
        gas_used=1e5,
        input_data=b'',
        nonce=0,
        l1_fee=100000000000000,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=chain,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[],
    )
    dbevmtx = DBEvmTx(database) if chain == ChainID.ETHEREUM else DBL2WithL1FeesTx(database)
    tx_decoder = ethereum_transaction_decoder if chain is ChainID.ETHEREUM else optimism_transaction_decoder  # noqa: E501
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
    events, _, _ = tx_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=Timestamp(0),
            location=location_from_chain_id(chain),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.001') if chain is ChainID.ETHEREUM else FVal('0.0011'),
            location_label=from_address,
            counterparty=CPT_GAS,
            identifier=None,
            extra_data=None,
        ),
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=0,
            location=location_from_chain_id(chain),
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal(0.5),
            location_label=from_address,
            notes=f'Transfer 0.5 ETH to {to_address}',
            address=to_address,
            identifier=None,
            extra_data=None,
        ),
    ]


@pytest.mark.parametrize(('ethereum_accounts', 'optimism_accounts', 'chain'), [
    (['0x4bBa290826C253BD854121346c370a9886d1bC26'], [], ChainID.ETHEREUM),
    ([], ['0x4bBa290826C253BD854121346c370a9886d1bC26'], ChainID.OPTIMISM),
])
def test_eth_spend(
        database,
        ethereum_accounts,
        optimism_accounts,
        ethereum_transaction_decoder,
        optimism_transaction_decoder,
        chain,
):
    """
    Data taken from
    https://etherscan.io/tx/0x8caa7df2ebebfceb98207605e64691202b9e7498c3cccdbccb41c1600cf16e65
    """
    from_address = ethereum_accounts[0] if chain is ChainID.ETHEREUM else optimism_accounts[0]
    to_address = string_to_evm_address('0x38C3f1Ab36BdCa29133d8AF7A19811D10B6CA3FC')
    transaction = L2WithL1FeesTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x8caa7df2ebebfceb98207605e64691202b9e7498c3cccdbccb41c1600cf16e65')),  # noqa: E501
        chain_id=chain,
        timestamp=0,
        block_number=0,
        from_address=from_address,
        to_address=to_address,
        value=500000000000000000,
        gas=2e5,
        gas_price=10 * 1e9,  # 10 gwei
        gas_used=1e5,
        input_data=b'',
        nonce=0,
        l1_fee=100000000000000,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=chain,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[],
    )
    dbevmtx = DBEvmTx(database) if chain == ChainID.ETHEREUM else DBL2WithL1FeesTx(database)
    tx_decoder = ethereum_transaction_decoder if chain is ChainID.ETHEREUM else optimism_transaction_decoder  # noqa: E501
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
    events, _, _ = tx_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=Timestamp(0),
            location=location_from_chain_id(chain),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.001') if chain is ChainID.ETHEREUM else FVal('0.0011'),
            location_label=from_address,
            counterparty=CPT_GAS,
            identifier=None,
            extra_data=None,
        ),
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=0,
            location=location_from_chain_id(chain),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal(0.5),
            location_label=from_address,
            notes=f'Send 0.5 ETH to {to_address}',
            address=to_address,
            identifier=None,
            extra_data=None,
        ),
    ]


@pytest.mark.parametrize('ethereum_accounts', [['0xa4A6A282A7fC7F939e01D62D884355d79f5046C1']])
def test_eth_deposit(
        database,
        ethereum_accounts,
        ethereum_transaction_decoder,
):
    """
    Data taken from
    https://etherscan.io/tx/0x8f91a9b98a856282cdad74d9b8a683504c13e3c9d810e4e22bd0ca2eb9d71800
    """
    from_address = ethereum_accounts[0]
    to_address = '0xAe2D4617c862309A3d75A0fFB358c7a5009c673F'  # Kraken 10
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x8f91a9b98a856282cdad74d9b8a683504c13e3c9d810e4e22bd0ca2eb9d71800')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=0,
        block_number=0,
        from_address=from_address,
        to_address=to_address,
        value=100000000000000000000,
        gas=2e5,
        gas_price=10 * 1e9,  # 10 gwei
        gas_used=1e5,
        input_data=b'',
        nonce=0,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[],
    )
    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=Timestamp(0),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(0.001),
            location_label=from_address,
            counterparty=CPT_GAS,
            identifier=None,
            extra_data=None,
        ),
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=0,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            asset=A_ETH,
            amount=FVal(100),
            location_label=from_address,
            notes='Deposit 100 ETH to kraken',
            counterparty=CPT_KRAKEN,
            identifier=None,
            extra_data=None,
            address=string_to_evm_address('0xAe2D4617c862309A3d75A0fFB358c7a5009c673F'),
        ),
    ]


def test_maybe_reshuffle_events():
    """
    Tests that `maybe_reshuffle_events` works correctly.
    Especially tests that there are no duplicated indices produced.
    """
    event_a = make_ethereum_event(99, location_label='a')
    event_b = make_ethereum_event(23, location_label='b')
    event_c = make_ethereum_event(5, location_label='c')
    event_seq1 = make_ethereum_event(1, location_label='seq1')
    event_seq4 = make_ethereum_event(4, location_label='seq4')
    event_seq6 = make_ethereum_event(6, location_label='seq6')
    event_seq12 = make_ethereum_event(12, location_label='seq12')
    event_seq35 = make_ethereum_event(35, location_label='seq35')

    event_8 = make_ethereum_event(8, location_label='8')
    event_37 = make_ethereum_event(37, location_label='37')
    event_seq9 = make_ethereum_event(9, location_label='seq9')
    event_seq10 = make_ethereum_event(10, location_label='seq10')
    event_seq2 = make_ethereum_event(2, location_label='seq2')
    event_seq0 = make_ethereum_event(0, location_label='seq0')

    def reset_events():
        nonlocal event_a, event_b, event_c, event_seq1, event_seq4, event_seq6, event_seq12, event_seq35  # noqa: E501
        event_a = make_ethereum_event(99, location_label='a')
        event_b = make_ethereum_event(23, location_label='b')
        event_c = make_ethereum_event(5, location_label='c')
        event_seq1 = make_ethereum_event(1, location_label='seq1')
        event_seq4 = make_ethereum_event(4, location_label='seq4')
        event_seq6 = make_ethereum_event(6, location_label='seq6')
        event_seq12 = make_ethereum_event(15, location_label='seq12')
        event_seq35 = make_ethereum_event(35, location_label='seq35')

    def test_reshuffle(ordered_events, events_list, result_list, msg='events_should_be_swapped'):
        reset_events()  # needed to reset all modified sequence indices
        maybe_reshuffle_events(ordered_events, events_list)
        events_list.sort(key=lambda event: event.sequence_index)
        sequence_indices = set()
        for idx, entry in enumerate(result_list):  # use location_label to determine original event
            assert entry.sequence_index not in sequence_indices, 'duplicated sequence index'
            assert entry.location_label == events_list[idx].location_label, msg
            sequence_indices.add(entry.sequence_index)

    # simple cases where nothing happens
    test_reshuffle(
        ordered_events=[None, event_a],
        events_list=[event_b, event_a],
        result_list=[event_b, event_a],
        msg='only 1 event. Nothing should happen',
    )
    test_reshuffle(
        ordered_events=[event_b, None],
        events_list=[event_b, event_a],
        result_list=[event_b, event_a],
        msg='only 1 event. Nothing should happen',
    )
    test_reshuffle(
        ordered_events=[None, None],
        events_list=[event_b, event_a],
        result_list=[event_b, event_a],
        msg='no event. Nothing should happen',
    )

    # cases with two simple events to swap
    test_reshuffle(
        ordered_events=[event_a, event_b],
        events_list=[event_b, event_a],
        result_list=[event_a, event_b],
    )
    test_reshuffle(
        ordered_events=[event_b, event_a],
        events_list=[event_a, event_b],
        result_list=[event_b, event_a],
    )

    # cases with 1 more event (b, a)
    test_reshuffle(
        ordered_events=[event_b, event_a],
        events_list=[event_seq1, event_a, event_b],
        result_list=[event_seq1, event_b, event_a],
    )
    test_reshuffle(
        ordered_events=[event_b, event_a],
        events_list=[event_a, event_seq1, event_b],
        result_list=[event_seq1, event_b, event_a],
    )
    test_reshuffle(
        ordered_events=[event_b, event_a],
        events_list=[event_a, event_b, event_seq1],
        result_list=[event_seq1, event_b, event_a],
    )

    # cases with 1 more event (a, b)
    test_reshuffle(
        ordered_events=[event_a, event_b],
        events_list=[event_seq1, event_b, event_a],
        result_list=[event_seq1, event_a, event_b],
    )
    test_reshuffle(
        ordered_events=[event_a, event_b],
        events_list=[event_b, event_seq1, event_a],
        result_list=[event_seq1, event_a, event_b],
    )
    test_reshuffle(
        ordered_events=[event_a, event_b],
        events_list=[event_b, event_a, event_seq1],
        result_list=[event_seq1, event_a, event_b],
    )

    # cases with 2 more events (b, a)
    test_reshuffle(
        ordered_events=[event_b, event_a],
        events_list=[event_seq35, event_a, event_seq1, event_b],
        result_list=[event_seq1, event_seq35, event_b, event_a],
    )
    test_reshuffle(
        ordered_events=[event_a, event_b],
        events_list=[event_seq1, event_b, event_seq35, event_a],
        result_list=[event_seq1, event_seq35, event_a, event_b],
    )
    test_reshuffle(
        ordered_events=[event_a, event_b],
        events_list=[event_seq12, event_b, event_seq35, event_a],
        result_list=[event_seq12, event_seq35, event_a, event_b],
    )
    test_reshuffle(
        ordered_events=[event_b, event_a],
        events_list=[event_seq12, event_b, event_seq35, event_a],
        result_list=[event_seq12, event_seq35, event_b, event_a],
    )

    # 3 ordered events cases
    test_reshuffle(
        ordered_events=[event_b, event_c, event_a],
        events_list=[event_a, event_b, event_c],
        result_list=[event_b, event_c, event_a],
    )
    test_reshuffle(
        ordered_events=[event_a, event_b, event_c],
        events_list=[event_c, event_b, event_a],
        result_list=[event_a, event_b, event_c],
    )
    test_reshuffle(
        ordered_events=[event_c, event_a, event_b],
        events_list=[event_c, event_b, event_a],
        result_list=[event_c, event_a, event_b],
    )
    test_reshuffle(
        ordered_events=[event_c, event_a, event_b],
        events_list=[event_b, event_a, event_c],
        result_list=[event_c, event_a, event_b],
    )

    # 3 ordered events cases, with more events
    test_reshuffle(
        ordered_events=[event_a, event_b, event_c],
        events_list=[event_a, event_seq35, event_seq12, event_b, event_seq1, event_c],
        result_list=[event_seq1, event_seq12, event_seq35, event_a, event_b, event_c],
    )
    test_reshuffle(
        ordered_events=[event_a, event_c, event_b],
        events_list=[event_a, event_seq35, event_seq12, event_b, event_seq1, event_c],
        result_list=[event_seq1, event_seq12, event_seq35, event_a, event_c, event_b],
    )
    test_reshuffle(
        ordered_events=[event_b, event_a, event_c],
        events_list=[event_a, event_seq35, event_seq12, event_b, event_seq1, event_c],
        result_list=[event_seq1, event_seq12, event_seq35, event_b, event_a, event_c],
    )
    test_reshuffle(
        ordered_events=[event_b, event_c, event_a],
        events_list=[event_a, event_seq35, event_seq12, event_b, event_seq1, event_c],
        result_list=[event_seq1, event_seq12, event_seq35, event_b, event_c, event_a],
    )
    test_reshuffle(
        ordered_events=[event_c, event_a, event_b],
        events_list=[event_a, event_seq35, event_seq12, event_b, event_seq1, event_c],
        result_list=[event_seq1, event_seq12, event_seq35, event_c, event_a, event_b],
    )
    test_reshuffle(
        ordered_events=[event_c, event_b, event_a],
        events_list=[event_a, event_seq35, event_seq12, event_b, event_seq1, event_c],
        result_list=[event_seq1, event_seq12, event_seq35, event_c, event_b, event_a],
    )

    # test that a sequence index is not reused (this scenario used to re-use one and break)
    test_reshuffle(
        ordered_events=[event_8, event_seq1, event_37],
        events_list=[event_seq0, event_8, event_seq9, event_seq10, event_37, event_seq1, event_seq2],  # noqa: E501
        result_list=[event_seq0, event_seq2, event_seq9, event_seq10, event_8, event_seq1, event_37],  # noqa: E501
    )


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[
    '0xA1E4380A3B1f749673E270229993eE55F35663b4',
    '0x756F45E3FA69347A9A973A725E3C98bC4db0b5a0',
]])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(INFURA_ETH_NODE,)])
def test_genesis_transaction(database, ethereum_inquirer, ethereum_accounts):
    """Test that decoding a genesis transaction is handled correctly"""
    transactions = EthereumTransactions(ethereum_inquirer=ethereum_inquirer, database=database)
    user_address_1, user_address_2 = ethereum_accounts
    transactions._get_transactions_for_range(
        address=user_address_1,
        start_ts=Timestamp(0),
        end_ts=Timestamp(1676653545),
    )

    query_patch = patch.object(
        transactions,
        '_query_and_save_transactions_for_range',
        wraps=transactions._query_and_save_transactions_for_range,
    )

    with query_patch as query_mock:
        events, _ = get_decoded_events_of_transaction(
            evm_inquirer=ethereum_inquirer,
            tx_hash=(tx_hash := deserialize_evm_tx_hash(GENESIS_HASH)),
            transactions=transactions,
        )
        assert query_mock.call_count == 1, 'Should have been called only once since one of the addresses already had transactions queried'  # noqa: E501

    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1438269973000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('200'),
            location_label=user_address_2,
            notes=f'Receive 200 ETH from {ZERO_ADDRESS}',
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1438269973000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('2000'),
            location_label=user_address_1,
            notes=f'Receive 2000 ETH from {ZERO_ADDRESS}',
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(INFURA_ETH_NODE,)])
@pytest.mark.parametrize('ethereum_accounts', [[ADDRESS_WITHOUT_GENESIS_TX]])
def test_genesis_transaction_no_address(ethereum_inquirer):
    """
    Test that decoding a genesis transaction is handled correctly when there is no address tracked
    with a genesis transaction.
    """
    with pytest.raises(InputError):
        get_decoded_events_of_transaction(
            evm_inquirer=ethereum_inquirer,
            tx_hash=deserialize_evm_tx_hash(GENESIS_HASH),
        )


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306']])
def test_phishing_zero_transfers(database, ethereum_inquirer):
    """Checks that zero transfer phishing transactions are marked as ignored."""
    tx_hex = '0xb45ef1a202a8d9e983cf59129d28f79057969bb822f62e4b7d9f1ac8853d23ed'
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash(tx_hex)),
    )
    assert events == []

    with database.conn.read_ctx() as cursor:
        ignored_actions = database.get_ignored_action_ids(cursor=cursor)

    assert ignored_actions == {f'{ChainID.ETHEREUM.value}{tx_hex}'}, 'Transaction with only zero transfers should have been marked as ignored'  # noqa: E501

    # Repeat the same process to see that redecoding doesnt break anything
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == []

    with database.conn.read_ctx() as cursor:
        ignored_actions = database.get_ignored_action_ids(cursor=cursor)

    assert ignored_actions == {f'{ChainID.ETHEREUM.value}{tx_hex}'}, 'Transaction with only zero transfers should have been marked as ignored'  # noqa: E501


def test_error_at_decoder_initialization(database, ethereum_inquirer, eth_transactions):
    """Regression test for https://github.com/rotki/rotki/issues/7039"""
    faulty_get_or_create_evm_token = patch(
        'rotkehlchen.chain.ethereum.modules.lockedgno.decoder.get_or_create_evm_token',
        side_effect=NotERC20Conformant,
    )
    with faulty_get_or_create_evm_token:
        decoder = EthereumTransactionDecoder(database=database, ethereum_inquirer=ethereum_inquirer, transactions=eth_transactions)  # noqa: E501
        assert decoder is not None

    errors = consume_errors(database.msg_aggregator)
    warnings = consume_warnings(database.msg_aggregator)

    assert len(warnings) == 0
    assert errors == ['Failed at initialization of ethereum Lockedgno decoder due to non conformant token']  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12']])
def test_failed_transaction(ethereum_inquirer, ethereum_accounts):
    """Checks that a failed transaction is understood as failed"""
    tx_hash = deserialize_evm_tx_hash('0xfbfd35db096d0acb26a988895841d786baafe08f6cf55265338e0b5db58350ee')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(1659633427000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.FAIL,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00056954114283532'),
        location_label=ethereum_accounts[0],
        counterparty=CPT_GAS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_transaction_to_self_event(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xe950eb35f96ff99ba56504783c0b6f5e66f6b651c847e5cf7e8032b60cbb88d1')  # noqa: E501
    transaction, _ = ethereum_inquirer.get_transaction_by_hash(tx_hash=tx_hash)
    assert transaction.to_address == transaction.from_address
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := ts_sec_to_ms(transaction.timestamp)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.0003423')),
        location_label=ethereum_accounts[0],
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.TRANSACTION_TO_SELF,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ZERO,
        location_label=ethereum_accounts[0],
        address=transaction.to_address,
    ),
    ]
    assert events == expected_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x9fC3dc011b461664c835F2527fffb1169b3C213e']])
def test_onchain_message(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that onchain messages are decoded correctly."""
    tx_hash = deserialize_evm_tx_hash('0x7b6494743e99a8638d579b7725b0061eca590df20e023df483404f353dcd8bad')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(1748037467000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.MESSAGE,
        asset=A_ETH,
        amount=ZERO,
        location_label=ethereum_accounts[0],
        notes='Message: https://www.tradingview.com/chart/?symbol=HYPEUSD%2FETHUSD ---------- https://x.com/HyperliquidX ---------- https://x.com/deBridgeFinance',  # noqa: E501
        address=string_to_evm_address('0x290ca4DA2c963deA5AE736469a5B8a53d64d4E6A'),
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12']])
def test_onchain_message_failed_call(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that a transaction that fails calling a contract (not a Safe)
    doesn't decode as a message,
    """
    tx_hash = deserialize_evm_tx_hash('0xb99780c710aa50fa75ae8109cc11ff13da6c06bc496e0a446625ff67908b006c')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(1638838415000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.FAIL,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.006802987722724792'),
        location_label=ethereum_accounts[0],
        counterparty=CPT_GAS,
    )]


@pytest.mark.parametrize('ethereum_accounts', [['0x4bBa290826C253BD854121346c370a9886d1bC26']])
def test_post_decoding_rules_break_on_new_event(
        ethereum_accounts,
        ethereum_transaction_decoder,
):
    """Regression test for https://github.com/rotki/rotki/pull/10982"""
    user_address = ethereum_accounts[0]
    transaction = EvmTransaction(
        tx_hash=deserialize_evm_tx_hash('0x1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1000000),
        block_number=1,
        from_address=user_address,
        to_address=user_address,
        value=0,
        gas=21000,
        gas_price=1000000000,
        gas_used=21000,
        input_data=b'',
        nonce=0,
    )
    initial_events = [
        make_ethereum_event(index=0, location_label=user_address),
    ]

    def rule_that_adds_event(transaction, decoded_events, all_logs):
        """Post-decoding rule that adds a new event to the list."""
        new_event = make_ethereum_event(index=99, location_label='added_by_rule_1')
        decoded_events.append(new_event)
        return decoded_events

    def rule_that_does_nothing(transaction, decoded_events, all_logs):
        """Post-decoding rule that should NOT be called if break works correctly."""
        return decoded_events

    # Create mock wrappers to track call counts
    mock_rule_1 = MagicMock(side_effect=rule_that_adds_event)
    mock_rule_2 = MagicMock(side_effect=rule_that_does_nothing)

    # Use a unique counterparty that doesn't exist to avoid conflicts
    test_counterparty = '_test_regression_10982_'

    # Add test rules to the existing dict (modify in-place, don't reassign)
    ethereum_transaction_decoder.rules.post_decoding_rules[test_counterparty] = [
        (0, mock_rule_1),
        (1, mock_rule_2),
    ]

    result_events, maybe_modified = ethereum_transaction_decoder.run_all_post_decoding_rules(
        transaction=transaction,
        decoded_events=initial_events.copy(),
        all_logs=[],
        counterparties={test_counterparty},
    )

    # Rule 1 should have been called exactly once
    assert mock_rule_1.call_count == 1, 'First rule should be called once'
    # Rule 2 should NOT have been called because rule 1 added an event and break triggered
    assert mock_rule_2.call_count == 0, (
        'Second rule should not be called after first rule added an event. '
        'This indicates the break logic in run_all_post_decoding_rules is broken.'
    )
    # Verify that an event was added
    assert len(result_events) == 2, 'Should have 2 events (original + added by rule 1)'
    assert maybe_modified is True, 'maybe_modified should be True'
