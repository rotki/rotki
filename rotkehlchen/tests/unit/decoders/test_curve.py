from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Final, cast
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.liquidity_pools import group_liquidity_pool_operations
from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.utils import TokenEncounterInfo, get_or_create_evm_token
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.binance_sc.modules.curve.constants import (
    CURVE_SWAP_ROUTER_NG as CURVE_SWAP_ROUTER_NG_BSC,
)
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.curve.constants import (
    CURVE_MINTER,
    DEPOSIT_AND_STAKE_ZAP as ETHEREUM_DEPOSIT_AND_STAKE_ZAP,
    FEE_DISTRIBUTOR_3CRV,
    FEE_DISTRIBUTOR_CRVUSD,
    GAUGE_BRIBE_V2,
    VOTING_ESCROW,
)
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC_V2, WITHDRAW_TOPIC_V2, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.curve.constants import (
    ADD_LIQUIDITY_2_ASSETS,
    ADD_LIQUIDITY_2_ASSETS_OPTIMIZED,
    ADD_LIQUIDITY_3_ASSETS,
    ADD_LIQUIDITY_EVENTS,
    ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE,
    CHILD_LIQUIDITY_GAUGE_FACTORY,
    CPT_CURVE,
    DEPOSIT_AND_STAKE_ZAP,
    REMOVE_LIQUIDITY_3_ASSETS,
    REMOVE_LIQUIDITY_EVENTS,
    REMOVE_LIQUIDITY_IMBALANCE,
)
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.node_inquirer import WeightedNode
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import NodeName, string_to_evm_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import (
    A_BSC_BNB,
    A_CRV,
    A_CRV_3CRV,
    A_CVX,
    A_DAI,
    A_ETH,
    A_LINK,
    A_POL,
    A_STETH,
    A_USDC,
    A_USDT,
    A_WETH,
    A_XDAI,
)
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import compute_cache_key
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BASE,
    LOCATION_BINANCE_SC,
    LOCATION_ETHEREUM,
    LOCATION_GNOSIS,
    LOCATION_OPTIMISM,
    LOCATION_POLYGON_POS,
)
from rotkehlchen.tests.fixtures.messages import MockedWsMessage
from rotkehlchen.tests.unit.decoders.test_zerox import A_POLYGON_POS_USDT
from rotkehlchen.tests.unit.test_types import LEGACY_TESTS_INDEXER_ORDER
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import (
    make_ethereum_event,
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    CacheType,
    ChainID,
    EvmInternalTransaction,
    EvmTransaction,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes
from rotkehlchen.utils.misc import address_to_bytes32, timestamp_to_date, ts_now

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.node_inquirer import ArbitrumOneInquirer
    from rotkehlchen.chain.base.node_inquirer import BaseInquirer
    from rotkehlchen.chain.binance_sc.node_inquirer import BinanceSCInquirer
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.types import ChecksumEvmAddress

EXP18: Final = FVal(1e18)
CURVE_SWAP_ROUTER_NG: Final = string_to_evm_address('0xd6681e74eEA20d196c15038C580f721EF2aB6320')


@pytest.fixture(name='populate_curve_pool_cache')
def _populate_curve_pool_cache(globaldb: GlobalDBHandler) -> None:
    """Function to add into the cache the information for:
        - EURe pool in arbitrum
        - ZCHF/CRVUSD in ethereum
    """
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO general_cache ("key", "value", "last_queried_ts") VALUES (?, ?, ?);',
            [
                # ARB eure pool
                ('CURVE_LP_TOKENS42161', '0x590f7e2b211Fa5Ff7840Dd3c425B543363797701', 1742925941),
                ('CURVE_POOL_TOKENS421610x590f7e2b211Fa5Ff7840Dd3c425B5433637977010', '0xaf88d065e77c8cC2239327C5EDb3A432268e5831', 1742925941),  # noqa: E501
                ('CURVE_POOL_TOKENS421610x590f7e2b211Fa5Ff7840Dd3c425B5433637977011', '0x0c06cCF38114ddfc35e07427B9424adcca9F44F8', 1742925941),  # noqa: E501
                # ethereum ZCHF/CRVUSD
                ('CURVE_LP_TOKENS1', '0x027B40F5917FCd0eac57d7015e120096A5F92ca9', 1742925941),
                ('CURVE_POOL_TOKENS10x027B40F5917FCd0eac57d7015e120096A5F92ca90', '0xf939E0A03FB07F59A73314E73794Be0E57ac1b4E', 1742925941),  # noqa: E501
                ('CURVE_POOL_TOKENS10x027B40F5917FCd0eac57d7015e120096A5F92ca91', '0xB58E61C3098d85632Df34EecfB899A1Ed80921cB', 1742925941),  # noqa: E501
            ],
        )
        write_cursor.executemany(
            'INSERT INTO unique_cache ("key", "value", "last_queried_ts") VALUES (?, ?, ?)',
            [
                ('CURVE_POOL_ADDRESS421610x590f7e2b211Fa5Ff7840Dd3c425B543363797701', '0x590f7e2b211Fa5Ff7840Dd3c425B543363797701', 1742925941),  # noqa: E501
                ('CURVE_GAUGE_ADDRESS421610x590f7e2b211Fa5Ff7840Dd3c425B543363797701', '0x576673a39CCa0F0E4333aC0617638acEbF15536E', 1742925941),  # noqa: E501
                ('CURVE_POOL_ADDRESS10x027B40F5917FCd0eac57d7015e120096A5F92ca9', '0x027B40F5917FCd0eac57d7015e120096A5F92ca9', 1742925941),  # noqa: E501
                ('CURVE_GAUGE_ADDRESS10x027B40F5917FCd0eac57d7015e120096A5F92ca9', '0xFB496973ac782813A0885761295B13ae4a292A2f', 1742925941),  # noqa: E501
            ],
        )


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x57bF3B0f29E37619623994071C9e12091919675c']])
def test_curve_deposit(database, ethereum_transaction_decoder):
    """Data for deposit taken from
    https://etherscan.io/tx/0x523b7df8e168315e97a836a3d516d639908814785d7df1ef1745de3e55501982
    tests that a deposit for the aave pool in curve works correctly
    """
    location_label = '0x57bF3B0f29E37619623994071C9e12091919675c'
    transaction = EvmTransaction(
        chain_id=ChainID.ETHEREUM,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x523b7df8e168315e97a836a3d516d639908814785d7df1ef1745de3e55501982')),  # noqa: E501
        timestamp=1650276061,
        block_number=14608535,
        from_address=string_to_evm_address('0x57bF3B0f29E37619623994071C9e12091919675c'),
        to_address=string_to_evm_address('0xDeBF20617708857ebe4F679508E7b7863a8A8EeE'),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0x2b6e993a000000000000000000000000000000000000000000005512b9a6a672640100000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000060c5f3590000000000000000000000000000000000000000000005255abbd43baa53603f90000000000000000000000000000000000000000000000000000000000000001'),
        nonce=599,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=370,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000005512b9a6a67264010000'),
                address=string_to_evm_address('0x6B175474E89094C44Da98b954EedeAC495271d0F'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x00000000000000000000000057bf3b0f29e37619623994071c9e12091919675c'),
                    hexstring_to_bytes('0x000000000000000000000000debf20617708857ebe4f679508e7b7863a8a8eee'),
                ],
            ), EvmTxReceiptLog(
                log_index=383,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000000000000000060c5f3590'),
                address=string_to_evm_address('0xdAC17F958D2ee523a2206206994597C13D831ec7'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x00000000000000000000000057bf3b0f29e37619623994071c9e12091919675c'),
                    hexstring_to_bytes('0x000000000000000000000000debf20617708857ebe4f679508e7b7863a8a8eee'),
                ],
            ), EvmTxReceiptLog(
                log_index=396,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000005328394d50efea7abaf4'),
                address=string_to_evm_address('0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                    hexstring_to_bytes('0x00000000000000000000000057bf3b0f29e37619623994071c9e12091919675c'),
                ],
            ), EvmTxReceiptLog(
                log_index=397,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000005512b9a6a672640100000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000060c5f3590000000000000000000000000000000000000000000000002038eb27e79fe96ef0000000000000000000000000000000000000000000000000000000002e973710000000000000000000000000000000000000000000000000000000001832b050000000000000000000000000000000000000000002a38dd00eecdefe02a2fcf00000000000000000000000000000000000000000026c6b056a9a8e3b89d5717'),
                address=string_to_evm_address('0xDeBF20617708857ebe4F679508E7b7863a8A8EeE'),
                topics=[
                    hexstring_to_bytes('0x423f6495a08fc652425cf4ed0d1f9e37e571d9b9529b1c1c23cce780b2e7df0d'),
                    hexstring_to_bytes('0x00000000000000000000000057bf3b0f29e37619623994071c9e12091919675c'),
                ],
            ),
        ],
    )

    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
        ethereum_transaction_decoder.reload_data(cursor)
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    expected_events = [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1650276061000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(0.00393701451),
            location_label=location_label,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xDeBF20617708857ebe4F679508E7b7863a8A8EeE',
                'lp_token': 'eip155:1/erc20:0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900',
                'operation_id': 'log:397',
                'operation_type': 'join',
            }}),
            asset=A_DAI,
            amount=FVal('401746.57'),
            location_label=location_label,
            notes='Deposit 401746.57 DAI in curve pool 0xDeBF20617708857ebe4F679508E7b7863a8A8EeE',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xDeBF20617708857ebe4F679508E7b7863a8A8EeE'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=lp_data,
            asset=A_USDT,
            amount=FVal('25977.37'),
            location_label=location_label,
            notes='Deposit 25977.37 USDT in curve pool 0xDeBF20617708857ebe4F679508E7b7863a8A8EeE',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xDeBF20617708857ebe4F679508E7b7863a8A8EeE'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=EvmToken('eip155:1/erc20:0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900'),
            amount=FVal('392698.416886553664731892'),
            location_label=location_label,
            notes='Receive 392698.416886553664731892 a3CRV after depositing in curve pool 0xDeBF20617708857ebe4F679508E7b7863a8A8EeE',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        )]
    assert len(events) == 4
    assert events == expected_events


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x767B35b9F06F6e28e5ed05eE7C27bDf992eba5d2']])
def test_curve_deposit_eth(database, ethereum_transaction_decoder):
    """Data for deposit taken from
    https://etherscan.io/tx/0x51c052c8fb60f092f98ffc3cab6340c7c5348ee3b339582feba1c17cbd97ea56
    This tests uses the steth/eth pool to verify that deposits including transfer of ETH work
    properly
    """
    location_label = '0x767B35b9F06F6e28e5ed05eE7C27bDf992eba5d2'
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x51c052c8fb60f092f98ffc3cab6340c7c5348ee3b339582feba1c17cbd97ea56')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=1650276061,
        block_number=14608535,
        from_address=location_label,
        to_address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
        value=FVal(0.2) * EXP18,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0x0b4c7e4d00000000000000000000000000000000000000000000000002c68af0bb14000000000000000000000000000000000000000000000000000002c6526ca273a800000000000000000000000000000000000000000000000000054aaa619fda0c01'),
        nonce=5,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=412,
                data=hexstring_to_bytes('0x00000000000000000000000000000000000000000000000002c6526ca273a800'),
                address=string_to_evm_address('0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000767b35b9f06f6e28e5ed05ee7c27bdf992eba5d2'),
                    hexstring_to_bytes('0x000000000000000000000000dc24316b9ae028f1497c275eb9192a3ea0f67022'),
                ],
            ), EvmTxReceiptLog(
                log_index=413,
                data=hexstring_to_bytes('0xfffffffffffffffffffffffffffffffffffffffffffffffffd39ad935d8c57ff'),
                address=string_to_evm_address('0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84'),
                topics=[
                    hexstring_to_bytes('0x8c5be1e5ebec7d5bd14f71427d1e84f3dd0314c0f7b2291e5b200ac8c7c3b925'),
                    hexstring_to_bytes('0x000000000000000000000000767b35b9f06f6e28e5ed05ee7c27bdf992eba5d2'),
                    hexstring_to_bytes('0x000000000000000000000000dc24316b9ae028f1497c275eb9192a3ea0f67022'),
                ],
            ), EvmTxReceiptLog(
                log_index=414,
                data=hexstring_to_bytes('0x00000000000000000000000000000000000000000000000005589f42020a37df'),
                address=string_to_evm_address('0x06325440D014e39736583c165C2963BA99fAf14E'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                    hexstring_to_bytes('0x000000000000000000000000767b35b9f06f6e28e5ed05ee7c27bdf992eba5d2'),
                ],
            ), EvmTxReceiptLog(
                log_index=415,
                data=hexstring_to_bytes('0x00000000000000000000000000000000000000000000000002c68af0bb14000000000000000000000000000000000000000000000000000002c6526ca273a80000000000000000000000000000000000000000000000000000000016a92ed4ce00000000000000000000000000000000000000000000000000000016a9b386830000000000000000000000000000000000000000000156e4db21d9cf6a6d4f3f000000000000000000000000000000000000000000014a4959a6fb2bf53a7108'),
                address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
                topics=[
                    hexstring_to_bytes('0x26f55a85081d24974e85c6c00045d0f0453991e95873f52bff0d21af4079a768'),
                    hexstring_to_bytes('0x000000000000000000000000767b35b9f06f6e28e5ed05ee7c27bdf992eba5d2'),
                ],
            ),
        ],
    )

    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
        ethereum_transaction_decoder.reload_data(cursor)
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    expected_events = [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1650276061000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(0.00393701451),
            location_label=location_label,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=415,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=EvmToken('eip155:1/erc20:0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84'),
            amount=FVal('115792089237316195423570985008687907853269984665640564039457.384070053129639935'),
            location_label=location_label,
            address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=416,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xDC24316b9AE028F1497c275EB9192a3Ea0f67022',
                'lp_token': 'eip155:1/erc20:0x06325440D014e39736583c165C2963BA99fAf14E',
                'operation_id': 'log:415',
                'operation_type': 'join',
            }}),
            asset=A_ETH,
            amount=FVal('0.2'),
            location_label=location_label,
            notes='Deposit 0.2 ETH in curve pool',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=417,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=lp_data,
            asset=EvmToken('eip155:1/erc20:0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84'),
            amount=FVal('0.19993786'),
            location_label=location_label,
            notes='Deposit 0.19993786 stETH in curve pool 0xDC24316b9AE028F1497c275EB9192a3Ea0f67022',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=418,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=EvmToken('eip155:1/erc20:0x06325440D014e39736583c165C2963BA99fAf14E'),
            amount=FVal('0.385232873991059423'),
            location_label=location_label,
            notes='Receive 0.385232873991059423 steCRV after depositing in curve pool 0xDC24316b9AE028F1497c275EB9192a3Ea0f67022',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        )]
    assert len(events) == 5
    assert events == expected_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xFa4Ebcb83902Bb1106b85Bb3D4916Dfd72E06721']])
def test_curve_deposit_add_liquidity_in_deposit_and_stake_topic(
        ethereum_inquirer,
        ethereum_accounts,
        load_global_caches,
) -> None:
    """Ensure deposits are decoded when pool AddLiquidityInDepositAndStake is emitted."""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xa3827c755b488fb35bed20626c64fd2869d82af33cfb5b7b6d5ab93afda9e253')),  # noqa: E501,
        relevant_address=(user_address := ethereum_accounts[0]),
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1724092043000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000412610201819214'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=506,
            timestamp=TimestampMS(1724092043000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:1/erc20:0x0bc529c00C6401aEF6D220BE8C6Ea1667F6Ad93e'),
            amount=FVal('115792089237316195423570985008687907853269984665640564039442.554988771473564531'),
            location_label=user_address,
            address=(pool_address := string_to_evm_address('0xC26b89A667578ec7b3f11b2F98d6Fd15C07C54ba')),  # noqa: E501
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=507,
            timestamp=TimestampMS(1724092043000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xC26b89A667578ec7b3f11b2F98d6Fd15C07C54ba',
                'lp_token': 'eip155:1/erc20:0x29059568bB40344487d62f7450E78b8E6C74e0e5',
                'operation_id': 'log:508',
                'operation_type': 'join',
            }}),
            asset=A_ETH,
            amount=FVal('14.810410938822695976'),
            location_label=user_address,
            notes='Deposit 14.810410938822695976 ETH in curve pool',
            counterparty=CPT_CURVE,
            address=pool_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=508,
            timestamp=TimestampMS(1724092043000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0x0bc529c00C6401aEF6D220BE8C6Ea1667F6Ad93e'),
            amount=FVal('7.529019141656075404'),
            location_label=user_address,
            notes='Deposit 7.529019141656075404 YFI in curve pool 0xC26b89A667578ec7b3f11b2F98d6Fd15C07C54ba',  # noqa: E501
            counterparty=CPT_CURVE,
            address=pool_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=509,
            timestamp=TimestampMS(1724092043000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0x29059568bB40344487d62f7450E78b8E6C74e0e5'),
            amount=FVal('10.268498108556229775'),
            location_label=user_address,
            notes='Receive 10.268498108556229775 YFIETH-f after depositing in curve pool 0xC26b89A667578ec7b3f11b2F98d6Fd15C07C54ba',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xDf9f0AE722A3919fE7f9cC8805773ef142007Ca6']])
def test_curve_remove_liquidity(
        database,
        ethereum_transaction_decoder,
) -> None:
    """Data for deposit taken from
    https://etherscan.io/tx/0xd63dccdbebeede3a1f50b97c0a8592255203a0559880b80377daa39f915741b0
    This tests uses the link pool to verify that withdrawals are correctly decoded
    """
    location_label = string_to_evm_address('0xDf9f0AE722A3919fE7f9cC8805773ef142007Ca6')
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xd63dccdbebeede3a1f50b97c0a8592255203a0559880b80377daa39f915741b0')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1650276061),
        block_number=14608535,
        from_address=location_label,
        to_address=string_to_evm_address('0xF178C0b5Bb7e7aBF4e12A4838C7b7c5bA2C623c0'),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0x1a4d01d20000000000000000000000000000000000000000000000a8815561fefbe56aa300000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000a8d15fc942541fea7f'),
        nonce=5,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=506,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000a8815561fefbe56aa3'),
                address=string_to_evm_address('0xcee60cFa923170e4f8204AE08B4fA6A3F5656F3a'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000df9f0ae722a3919fe7f9cc8805773ef142007ca6'),
                    hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                ],
            ), EvmTxReceiptLog(
                log_index=507,
                data=hexstring_to_bytes('0000000000000000000000000000000000000000000000a93078ae269dbeca10'),
                address=string_to_evm_address('0x514910771AF9Ca656af840dff83E8264EcF986CA'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000f178c0b5bb7e7abf4e12a4838c7b7c5ba2c623c0'),
                    hexstring_to_bytes('0x000000000000000000000000df9f0ae722a3919fe7f9cc8805773ef142007ca6'),
                ],
            ), EvmTxReceiptLog(
                log_index=508,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000a8815561fefbe56aa30000000000000000000000000000000000000000000000a93078ae269dbeca100000000000000000000000000000000000000000000092c009040e68c381c519'),
                address=string_to_evm_address('0xF178C0b5Bb7e7aBF4e12A4838C7b7c5bA2C623c0'),
                topics=[
                    hexstring_to_bytes('0x5ad056f2e28a8cec232015406b843668c1e36cda598127ec3b8c59b8c72773a0'),
                    hexstring_to_bytes('0x000000000000000000000000df9f0ae722a3919fe7f9cc8805773ef142007ca6'),
                ],
            ), EvmTxReceiptLog(
                log_index=415,
                data=hexstring_to_bytes('0x00000000000000000000000000000000000000000000000002c68af0bb14000000000000000000000000000000000000000000000000000002c6526ca273a80000000000000000000000000000000000000000000000000000000016a92ed4ce00000000000000000000000000000000000000000000000000000016a9b386830000000000000000000000000000000000000000000156e4db21d9cf6a6d4f3f000000000000000000000000000000000000000000014a4959a6fb2bf53a7108'),
                address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
                topics=[
                    hexstring_to_bytes('0x26f55a85081d24974e85c6c00045d0f0453991e95873f52bff0d21af4079a768'),
                    hexstring_to_bytes('0x000000000000000000000000767b35b9f06f6e28e5ed05ee7c27bdf992eba5d2'),
                ],
            ),
        ],
    )

    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
        ethereum_transaction_decoder.reload_data(cursor)
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    mocked_notifier = database.msg_aggregator.rotki_notifier
    assert len(mocked_notifier.messages) == 0, 'There is no gauge action, so there should be no message to refresh balances'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1650276061000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(0.00393701451),
            location_label=location_label,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xF178C0b5Bb7e7aBF4e12A4838C7b7c5bA2C623c0',
                'lp_token': 'eip155:1/erc20:0xcee60cFa923170e4f8204AE08B4fA6A3F5656F3a',
                'operation_id': 'log:508',
                'operation_type': 'exit',
            }}),
            asset=EvmToken('eip155:1/erc20:0xcee60cFa923170e4f8204AE08B4fA6A3F5656F3a'),
            amount=FVal('3108.372467134893484707'),
            location_label=location_label,
            notes='Return 3108.372467134893484707 linkCRV',
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_LINK,
            amount=FVal('3120.992481448818559504'),
            location_label=location_label,
            notes='Remove 3120.992481448818559504 LINK from 0xF178C0b5Bb7e7aBF4e12A4838C7b7c5bA2C623c0 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xF178C0b5Bb7e7aBF4e12A4838C7b7c5bA2C623c0'),
        )]


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xa8005630caE7b7d2AFADD38FD3B3040d13cbE2BC']])
def test_curve_remove_liquidity_with_internal(database, ethereum_transaction_decoder):
    """Data for deposit taken from
    https://etherscan.io/tx/0x30bb99f3e34fb1fbcf009320af7e290caf18b04b207319e15aa8ffbf645f4ad9
    This tests uses the steth pool to verify that withdrawals are correctly decoded when an
    internal transaction is made for eth transfers
    """
    location_label = '0xa8005630caE7b7d2AFADD38FD3B3040d13cbE2BC'
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x30bb99f3e34fb1fbcf009320af7e290caf18b04b207319e15aa8ffbf645f4ad9')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=1650276061,
        block_number=14647221,
        from_address=location_label,
        to_address=string_to_evm_address('0xF178C0b5Bb7e7aBF4e12A4838C7b7c5bA2C623c0'),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0x1a4d01d20000000000000000000000000000000000000000000000a8815561fefbe56aa300000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000a8d15fc942541fea7f'),
        nonce=5,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=191,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000dc335d474901e08'),
                address=string_to_evm_address('0x06325440D014e39736583c165C2963BA99fAf14E'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000a8005630cae7b7d2afadd38fd3b3040d13cbe2bc'),
                    hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                ],
            ), EvmTxReceiptLog(
                log_index=192,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000dc335d474901e080000000000000000000000000000000000000000000000000e48d018621788fa'),
                address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
                topics=[
                    hexstring_to_bytes('0x9e96dd3b997a2a257eec4df9bb6eaf626e206df5f543bd963682d143300be310'),
                    hexstring_to_bytes('0x000000000000000000000000a8005630cae7b7d2afadd38fd3b3040d13cbe2bc'),
                ],
            ),
        ],
    )
    internal_tx = EvmInternalTransaction(
        parent_tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        trace_id=27,
        from_address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
        to_address=string_to_evm_address('0xa8005630caE7b7d2AFADD38FD3B3040d13cbE2BC'),
        value=FVal('1.02930131799766041') * EXP18,
        gas=0,
        gas_used=0,
    )
    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
        dbevmtx.add_evm_internal_transactions(cursor, [internal_tx], relevant_address=location_label)  # noqa: E501
        ethereum_transaction_decoder.reload_data(cursor)
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1650276061000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(0.00393701451),
            location_label=location_label,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xDC24316b9AE028F1497c275EB9192a3Ea0f67022',
                'lp_token': 'eip155:1/erc20:0x06325440D014e39736583c165C2963BA99fAf14E',
                'operation_id': 'log:192',
                'operation_type': 'exit',
            }}),
            asset=EvmToken('eip155:1/erc20:0x06325440D014e39736583c165C2963BA99fAf14E'),
            amount=FVal('0.991695529556581896'),
            location_label=location_label,
            notes='Return 0.991695529556581896 steCRV',
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_ETH,
            amount=FVal('1.02930131799766041'),
            location_label=location_label,
            notes='Remove 1.02930131799766041 ETH from 0xDC24316b9AE028F1497c275EB9192a3Ea0f67022 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022'),
        )]


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x2fac74A3a04B031F240923621a578724C40678af']])
def test_curve_remove_imbalanced(database, ethereum_transaction_decoder):
    """Data for deposit taken from
    https://etherscan.io/tx/0xd8832abcf4773abe24d8cda5581fb53bfb3850c535c1956d1d120a72a4ebcbd8
    This tests uses the steth pool to verify that withdrawals are correctly decoded when an
    internal transaction is made for eth transfers
    """
    location_label = '0x2fac74A3a04B031F240923621a578724C40678af'
    transaction = EvmTransaction(
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xd8832abcf4773abe24d8cda5581fb53bfb3850c535c1956d1d120a72a4ebcbd8')),  # noqa: E501
        chain_id=ChainID.ETHEREUM,
        timestamp=1650276061,
        block_number=14647221,
        from_address=location_label,
        to_address=string_to_evm_address('0xbBC81d23Ea2c3ec7e56D39296F0cbB648873a5d3'),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0x517a55a300000000000000000000000000000000000000000000001fa9ee7266a543831f00000000000000000000000000000000000000000000000000000000000000010000000000000000000000000000000000000000000000000000000003f487c50000000000000000000000000000000000000000000000000000000000000001'),
        nonce=5,
    )
    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[
            EvmTxReceiptLog(
                log_index=2183,
                data=hexstring_to_bytes('0x00000000000000000000000000000000000000000000001fa9ee7266a543831f'),
                address=string_to_evm_address('0xdF5e0e81Dff6FAF3A7e52BA697820c5e32D806A8'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x0000000000000000000000002fac74a3a04b031f240923621a578724c40678af'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                ],
            ), EvmTxReceiptLog(
                log_index=2184,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                address=string_to_evm_address('0x16de59092dAE5CcF4A1E6439D611fd0653f0Bd01'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x00000000000000000000000045f783cce6b7ff23b2ab2d70e416cdb7d6055f51'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                ],
            ), EvmTxReceiptLog(
                log_index=2185,
                data=hexstring_to_bytes('0x000000000000000000000000000000000000000000000000000000001fdb750a'),
                address=string_to_evm_address('0xd6aD7a6750A7593E092a9B218d66C0A814a3436e'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x00000000000000000000000045f783cce6b7ff23b2ab2d70e416cdb7d6055f51'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                ],
            ), EvmTxReceiptLog(
                log_index=2186,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                address=string_to_evm_address('0x83f798e925BcD4017Eb265844FDDAbb448f1707D'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x00000000000000000000000045f783cce6b7ff23b2ab2d70e416cdb7d6055f51'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                ],
            ), EvmTxReceiptLog(
                log_index=2187,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                address=string_to_evm_address('0x73a052500105205d34Daf004eAb301916DA8190f'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x00000000000000000000000045f783cce6b7ff23b2ab2d70e416cdb7d6055f51'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                ],
            ), EvmTxReceiptLog(
                log_index=2188,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                address=string_to_evm_address('0xdF5e0e81Dff6FAF3A7e52BA697820c5e32D806A8'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                    hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
                ],
            ), EvmTxReceiptLog(
                log_index=2189,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000001fdb750a000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000045cf4bec2e53f0000000000000000000000000000000000000000000000000000000000000e07e000000000000000000000000000000000000000000000000000000000000570d0000000000000000000000000000000000000000000000000051077d9dc293100000000000000000000000000000000000000000000c740195f187122987a9ef0000000000000000000000000000000000000000000aeddccb3976328f7d90bd'),
                address=string_to_evm_address('0x45F783CCE6B7FF23B2ab2D70e416cdb7D6055f51'),
                topics=[
                    hexstring_to_bytes('0xb964b72f73f5ef5bf0fdc559b2fab9a7b12a39e47817a547f1f0aee47febd602'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                ],
            ), EvmTxReceiptLog(
                log_index=2189,
                data=hexstring_to_bytes('0x0000000000000000000000000000000000000000000000000000000027a72df9'),
                address=string_to_evm_address('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
                topics=[
                    hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                    hexstring_to_bytes('0x000000000000000000000000bbc81d23ea2c3ec7e56d39296f0cbb648873a5d3'),
                    hexstring_to_bytes('0x0000000000000000000000002fac74a3a04b031f240923621a578724c40678af'),
                ],
            ),
        ],
    )
    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [transaction], relevant_address=None)
        ethereum_transaction_decoder.reload_data(cursor)
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1650276061000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(0.00393701451),
            location_label=location_label,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x45F783CCE6B7FF23B2ab2D70e416cdb7D6055f51',
                'lp_token': 'eip155:1/erc20:0xdF5e0e81Dff6FAF3A7e52BA697820c5e32D806A8',
                'operation_id': 'log:2189',
                'operation_type': 'exit',
            }}),
            asset=EvmToken('eip155:1/erc20:0xdF5e0e81Dff6FAF3A7e52BA697820c5e32D806A8'),
            amount=FVal('584.093916507047953183'),
            location_label=location_label,
            notes='Return 584.093916507047953183 yDAI+yUSDC+yUSDT+yTUSD',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xbBC81d23Ea2c3ec7e56D39296F0cbB648873a5d3'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_USDC,
            amount=FVal('665.267705'),
            location_label=location_label,
            notes='Remove 665.267705 USDC from 0x45F783CCE6B7FF23B2ab2D70e416cdb7D6055f51 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xbBC81d23Ea2c3ec7e56D39296F0cbB648873a5d3'),
        )]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x6Bb553FFC5716782051f51b564Bb149D9946f0d2']])
def test_deposit_multiple_tokens(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """Check the case for a pool where multiple deposit events appear in the transaction"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xe954a396a02ebbea45a1d206c9918f717c55509c8138fccc63155d0262ef4dc4 ')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1675186487000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.011180845456491718'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1675186487000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xA5407eAE9Ba41422680e2e00537571bcC53efBfD',
                'lp_token': 'eip155:1/erc20:0xC25a3A3b969415c80451098fa907EC722572917F',
                'operation_id': 'log:80',
                'operation_type': 'join',
            }}),
            asset=A_DAI,
            amount=FVal('10'),
            location_label=user_address,
            notes='Deposit 10 DAI in curve pool 0xA5407eAE9Ba41422680e2e00537571bcC53efBfD',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA5407eAE9Ba41422680e2e00537571bcC53efBfD'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1675186487000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0xC25a3A3b969415c80451098fa907EC722572917F'),
            amount=FVal('9.423568821947938716'),
            location_label=user_address,
            notes='Receive 9.423568821947938716 crvPlain3andSUSD after depositing in curve pool 0xA5407eAE9Ba41422680e2e00537571bcC53efBfD',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x66215D23B8A247C80c2D1B7beF4BefC2AB384bCE']])
def test_gauge_vote(ethereum_accounts, ethereum_transaction_decoder) -> None:
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=cast('EthereumInquirer', ethereum_transaction_decoder.evm_inquirer),
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xf67308b01613b3f75a71f2a3cea198acc063c987f17be4aaf5505a1ad70751ef')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1685562071000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.01847747115186684'),
            location_label=user_address,
            counterparty='gas',
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=191,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.GOVERNANCE,
            asset=Asset('ETH'),
            amount=ZERO,
            location_label=user_address,
            notes='Reset vote for 0x740BA8aa0052E07b925908B380248cb03f3DE5cB curve gauge',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x740BA8aa0052E07b925908B380248cb03f3DE5cB'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xd289986c25Ae3f4644949e25bC369e9d8e0caeaD']])
def test_gauge_deposit(
        ethereum_accounts,
        database,
        ethereum_transaction_decoder,
        load_global_caches,
) -> None:
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=cast('EthereumInquirer', ethereum_transaction_decoder.evm_inquirer),
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x5ae70d68241d85feac65c90e4546154e232dba9fecad9036bcec10082acc9d46')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    mocked_notifier = database.msg_aggregator.rotki_notifier
    message = mocked_notifier.pop_message()
    if message is not None and message.message_type == WSMessageType.NEW_TOKEN_DETECTED:
        message = mocked_notifier.pop_message()
    assert message == MockedWsMessage(
        message_type=WSMessageType.REFRESH_BALANCES,
        data={
            'type': 'blockchain_balances',
            'blockchain': 'eth',
        },
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1679313731000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.007333038632457846'),
            location_label=user_address,
            counterparty='gas',
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=200,
            timestamp=TimestampMS(1679313731000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:1/erc20:0xC25a3A3b969415c80451098fa907EC722572917F'),
            amount=FVal('7985.261401730774426743'),
            location_label=user_address,
            notes='Deposit 7985.261401730774426743 crvPlain3andSUSD into 0xA90996896660DEcC6E997655E065b23788857849 curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA90996896660DEcC6E997655E065b23788857849'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xd80DF837766C8Edb6f11Bf7fD35703f87F2a31fB']])
def test_gauge_withdraw(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x055fc6cafcdae6b367d934e9385816f89153314c5abc5d3659a65778c90342d2')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1679346575000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.01157725763881742'),
            location_label=user_address,
            counterparty='gas',
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=43,
            timestamp=TimestampMS(1679346575000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            asset=Asset('eip155:1/erc20:0xC25a3A3b969415c80451098fa907EC722572917F'),
            amount=FVal('37939.72737243936267785'),
            location_label=user_address,
            notes='Withdraw 37939.72737243936267785 crvPlain3andSUSD from 0xA90996896660DEcC6E997655E065b23788857849 curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA90996896660DEcC6E997655E065b23788857849'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x0E9Fed33f6a202146a615De0FA1985adFb461467']])
def test_gauge_claim_rewards(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xe01bc48ddb3df6eb721c122c5ddaea705b771bfb8db407e3a96ae9bab6584453')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1679342423000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.004486722780852585'),
            location_label=user_address,
            counterparty='gas',
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=112,
            timestamp=TimestampMS(1679342423000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=Asset('eip155:1/erc20:0xC011a73ee8576Fb46F5E1c5751cA3B9Fe0af2a6F'),
            amount=FVal('0.451753537525671486'),
            location_label=user_address,
            notes='Receive 0.451753537525671486 SNX rewards from 0xA90996896660DEcC6E997655E065b23788857849 curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA90996896660DEcC6E997655E065b23788857849'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xA8d7Fb04877C3FBf175DE76FA3D2fa66c770537F']])
def test_curve_trade_token_to_token(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """Test that trading token to token in curve is decoded correctly"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xaa176ce742d62b663656572f8cc53d63d6c00cd2c3adde32293e4028a5e0693c ')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1679546783000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.002265287178848788'),
            location_label=user_address,
            counterparty='gas',
            address=None,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1679546783000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
            amount=FVal('500000'),
            location_label=user_address,
            notes='Swap 500000 USDC in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7'),
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1679546783000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0xdAC17F958D2ee523a2206206994597C13D831ec7'),
            amount=FVal('498538.169982'),
            location_label=user_address,
            notes='Receive 498538.169982 USDT as the result of a swap in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x8a1B73A88E1854Dd3EeBEe4354Bd4DbA23861E3A']])
def test_curve_trade_eth_to_token(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """Test that trading eth to token in curve is decoded correctly"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x34d6674d8d46b8a6c546b04b4c748b82d42a688f562fe80a8d02e9180a684d09')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1679225231000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.001727872677935233'),
            location_label=user_address,
            counterparty='gas',
            address=None,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1679225231000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('ETH'),
            amount=FVal('0.00008'),
            location_label=user_address,
            notes='Swap 0.00008 ETH in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA96A65c051bF88B4095Ee1f2451C2A9d43F53Ae2'),
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1679225231000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0xE95A203B1a91a908F9B9CE46459d101078c2c3cb'),
            amount=FVal('0.000073629326233652'),
            location_label=user_address,
            notes='Receive 0.000073629326233652 ankrETH as the result of a swap in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA96A65c051bF88B4095Ee1f2451C2A9d43F53Ae2'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x38abab9766e0b27d2912718a884292b8E7eb2803']])
def test_curve_trade_exchange_underlying(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """Test that if exchange_underlying is happening the trade is decoded correctly"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xed73e8717c9b2571a9cd7c0563e013c569e757920a050b1120ff1e6f5f3d3b8f ')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1679482763000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.003678824742134973'),
            location_label=user_address,
            counterparty='gas',
            address=None,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1679482763000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F'),
            amount=FVal('9411.299859703624772744'),
            location_label=user_address,
            notes='Swap 9411.299859703624772744 DAI in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x8038C01A0390a8c547446a0b2c18fc9aEFEcc10c'),
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1679482763000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0x5BC25f649fc4e26069dDF4cF4010F9f706c23831'),
            amount=FVal('9495.240278199771455578'),
            location_label=user_address,
            notes='Receive 9495.240278199771455578 DUSD as the result of a swap in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x8038C01A0390a8c547446a0b2c18fc9aEFEcc10c'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x3Da232a0c0A5C59918D7B5fF77bf1c8Fc93aeE1B']])
def test_curve_swap_router(ethereum_transaction_decoder, ethereum_accounts):
    """Test that transactions made via curve swap router are decoded correctly"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xd561728d989c4d8a25ca6708051cdb265dbc455927bb8c355083b790101487e9 ')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1679550275000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.003261945529483024'),
            location_label=user_address,
            counterparty='gas',
            address=None,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1679550275000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('ETH'),
            amount=FVal('40'),
            location_label=user_address,
            notes='Swap 40 ETH in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x99a58482BD75cbab83b27EC03CA68fF489b5788f'),
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1679550275000),
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0xD533a949740bb3306d119CC777fa900bA034cd52'),
            amount=FVal('73317.327157158562433931'),
            location_label=user_address,
            notes='Receive 73317.327157158562433931 CRV as the result of a swap in curve',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x99a58482BD75cbab83b27EC03CA68fF489b5788f'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xdE206bC0Fde2eF5C8BB6A1d552a64F82A2407Be4']])
def test_curve_usdn_add_liquidity(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """Check that adding liquidity to a curve pool using the USDN contract is properly decoded."""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x6c28df56ae4a7f784577273f72402a9b6640024327ee952fdde72c9cfdf08da5')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    timestamp = TimestampMS(Timestamp(1674470159000))
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.005672980418415474'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x0f9cb53Ebe405d49A0bbdBD291A65Ff571bC83e1',
                'lp_token': 'eip155:1/erc20:0x4f3E8F405CF5aFC05D68142F3783bDfE13811522',
                'operation_id': 'log:83',
                'operation_type': 'join',
            }}),
            asset=A_USDC,
            amount=FVal('761.396655'),
            location_label=user_address,
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x094d12e5b541784701FD8d65F11fc0598FBC6332'),
            notes='Deposit 761.396655 USDC in curve pool 0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7',  # noqa: E501
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0x4f3E8F405CF5aFC05D68142F3783bDfE13811522'),
            amount=FVal('2676.003172633078929284'),
            location_label=user_address,
            counterparty=CPT_CURVE,
            notes='Receive 2676.003172633078929284 usdn3CRV after depositing in a curve pool',
            address=string_to_evm_address('0x094d12e5b541784701FD8d65F11fc0598FBC6332'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x6d84264A7bD2Cffa4A117BA2350403b3A9866949']])
def test_curve_usdn_remove_liquidity(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """Check that removing liquidity from a curve pool using the USDN contract is properly decoded."""  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x4d77fba437b9dee6679dbb0f238b123f01b7b1bdd41bf46e35b00ce016cf8ab2')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    timestamp = TimestampMS(Timestamp(1676708639000))
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.009847222'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x0f9cb53Ebe405d49A0bbdBD291A65Ff571bC83e1',
                'lp_token': 'eip155:1/erc20:0x4f3E8F405CF5aFC05D68142F3783bDfE13811522',
                'operation_id': 'log:227',
                'operation_type': 'exit',
                'payout_count': 4,
            }}),
            asset=Asset('eip155:1/erc20:0x4f3E8F405CF5aFC05D68142F3783bDfE13811522'),
            amount=FVal('22876.332126821513165437'),
            location_label=user_address,
            notes='Return 22876.332126821513165437 usdn3CRV',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x094d12e5b541784701FD8d65F11fc0598FBC6332'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0x674C6Ad92Fd080e4004b2312b45f796a192D27a0'),
            amount=FVal('25186.906071469663867559'),
            location_label=user_address,
            notes='Remove 25186.906071469663867559 USDN from 0x0f9cb53Ebe405d49A0bbdBD291A65Ff571bC83e1 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x094d12e5b541784701FD8d65F11fc0598FBC6332'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=235,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_DAI,
            amount=FVal('93.260120972251887648'),
            location_label=user_address,
            notes='Remove 93.260120972251887648 DAI from 0x0f9cb53Ebe405d49A0bbdBD291A65Ff571bC83e1 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x094d12e5b541784701FD8d65F11fc0598FBC6332'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=236,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_USDC,
            amount=FVal('96.486847'),
            location_label=user_address,
            notes='Remove 96.486847 USDC from 0x0f9cb53Ebe405d49A0bbdBD291A65Ff571bC83e1 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x094d12e5b541784701FD8d65F11fc0598FBC6332'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=237,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_USDT,
            amount=FVal('70.225535'),
            location_label=user_address,
            notes='Remove 70.225535 USDT from 0x0f9cb53Ebe405d49A0bbdBD291A65Ff571bC83e1 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x094d12e5b541784701FD8d65F11fc0598FBC6332'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xcbE942516AE7687d80a5fF94F8f9A203Be800713']])
def test_3pool_add_liquidity(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):
    """Check that adding liquidity to a curve pool using the 3Pool zap contract is properly decoded."""  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xf7c6764b832069785eeee22a078f4cb3c92149c25eb0bdc6bba36ebd1598c255')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1680503171000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.006158572854866488'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xc270b3B858c335B6BA5D5b10e2Da8a09976005ad',
                'lp_token': 'eip155:1/erc20:0xc270b3B858c335B6BA5D5b10e2Da8a09976005ad',
                'operation_id': 'log:71',
                'operation_type': 'join',
            }}),
            asset=A_USDT,
            amount=FVal('200000'),
            location_label=user_address,
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
            notes='Deposit 200000 USDT in curve pool 0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7',
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0xc270b3B858c335B6BA5D5b10e2Da8a09976005ad'),
            amount=FVal('195463.032550265720355345'),
            location_label=user_address,
            counterparty=CPT_CURVE,
            notes='Receive 195463.032550265720355345 pax-usdp3CRV-f after depositing in a curve pool',  # noqa: E501
            address=string_to_evm_address('0x0000000000000000000000000000000000000000'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xC7BFb2ED20D14407C78cc1FC4a4Abe39f1964964']])
def test_3pool_remove_liquidity(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """Check that removing liquidity from a curve pool using the 3Pool zap contract is properly decoded."""  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xbf4a445d0452e2f1e046c3ab3d10018c801e2acae89051c98332e9264f36d7f7')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1680390095000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.007508781310937599'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xe9123CBC5d1EA65301D417193c40A72Ac8D53501',
                'lp_token': 'eip155:1/erc20:0xe9123CBC5d1EA65301D417193c40A72Ac8D53501',
                'operation_id': 'log:42',
                'operation_type': 'exit',
                'payout_count': 4,
            }}),
            asset=Asset('eip155:1/erc20:0xe9123CBC5d1EA65301D417193c40A72Ac8D53501'),
            amount=FVal('95093.489007941270920107'),
            location_label=user_address,
            notes='Return 95093.489007941270920107 3CRVlvUSD3CRV-f',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0x94A18d9FE00bab617fAD8B49b11e9F1f64Db6b36'),
            amount=FVal('56718.010997734097866656'),
            location_label=user_address,
            notes='Remove 56718.010997734097866656 lvUSD from 0xe9123CBC5d1EA65301D417193c40A72Ac8D53501 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=50,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_DAI,
            amount=FVal('14119.166521016875857287'),
            location_label=user_address,
            notes='Remove 14119.166521016875857287 DAI from 0xe9123CBC5d1EA65301D417193c40A72Ac8D53501 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=51,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_USDC,
            amount=FVal('16072.772093'),
            location_label=user_address,
            notes='Remove 16072.772093 USDC from 0xe9123CBC5d1EA65301D417193c40A72Ac8D53501 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=52,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=A_USDT,
            amount=FVal('8326.299501'),
            location_label=user_address,
            notes='Remove 8326.299501 USDT from 0xe9123CBC5d1EA65301D417193c40A72Ac8D53501 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x60b0f1919cf4ee46d1A8D63428276512814de570']])
def test_remove_from_aave_pool(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """
    Test that if liquidity is removed from a pool with a(aave) tokens,
    the events are decoded correctly.
    """
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xb0a45bc41a83b2bdf2e06b9913a2e4c8b0d7f3080030807a0a06f301287424e9')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1682041175000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.01441418456991474'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1682041175000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xDeBF20617708857ebe4F679508E7b7863a8A8EeE',
                'lp_token': 'eip155:1/erc20:0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900',
                'operation_id': 'log:186',
                'operation_type': 'exit',
            }}),
            asset=Asset('eip155:1/erc20:0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900'),
            amount=FVal('2619.297635390037009904'),
            location_label=user_address,
            notes='Return 2619.297635390037009904 a3CRV',
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1682041175000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F'),
            amount=FVal('2904.458947543711333839'),
            location_label=user_address,
            notes='Remove 2904.458947543711333839 DAI from 0xDeBF20617708857ebe4F679508E7b7863a8A8EeE curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x028171bCA77440897B824Ca71D1c56caC55b68A3'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0x0550bED1C94AFBd468aa739852632D7e9b4c2F86']])
def test_deposit_via_zap_in_metapool(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):  # noqa: E501
    """
    Test that deposits via a zap to a metapool (when there are 2 AddLiquidity events emitted)
    are decoded correctly.
    """
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x3e39ef142826b80da629023bdbdbee77fcc7402d5845f92507c60c404f4441b8')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1683177731000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('ETH'),
            amount=FVal('0.01900328031277868'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(1683177731000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0xe9123CBC5d1EA65301D417193c40A72Ac8D53501',
                'lp_token': 'eip155:1/erc20:0xe9123CBC5d1EA65301D417193c40A72Ac8D53501',
                'operation_id': 'log:270',
                'operation_type': 'join',
            }}),
            asset=Asset('eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F'),
            amount=FVal('0.000116887772996936'),
            location_label=user_address,
            notes='Deposit 0.000116887772996936 DAI in curve pool 0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1683177731000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
            amount=FVal('960'),
            location_label=user_address,
            notes='Deposit 960 USDC in curve pool 0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=TimestampMS(1683177731000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0xe9123CBC5d1EA65301D417193c40A72Ac8D53501'),
            amount=FVal('958.206985908299016385'),
            location_label=user_address,
            notes='Receive 958.206985908299016385 3CRVlvUSD3CRV-f after depositing in a curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x0000000000000000000000000000000000000000'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('ethereum_accounts', [['0xd381e358d6b4E176559D3D76109985ED83259aEC']])
def test_no_zap_event(ethereum_transaction_decoder, ethereum_accounts, load_global_caches):
    """
    Checks that if a curve zap is used, but there is no zap-specific event emitted (only event from
    the used pool is emitted), transaction is still decoded correctly.
    """
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xc8617f0adcd6273c522359a244bb6908f8ea9232879884d572fd64d5b33e5e83 ')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1683629339000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.010742095846323672'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=112,
            timestamp=TimestampMS(1683629339000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x5a6A4D54456819380173272A5E8E9B9904BdF41B',
                'lp_token': 'eip155:1/erc20:0x5a6A4D54456819380173272A5E8E9B9904BdF41B',
                'operation_id': 'log:114',
                'operation_type': 'exit',
            }}),
            asset=Asset('eip155:1/erc20:0x5a6A4D54456819380173272A5E8E9B9904BdF41B'),
            amount=FVal('44107.783344489319243346'),
            location_label=user_address,
            notes='Return 44107.783344489319243346 MIM-3LP3CRV-f',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=114,
            timestamp=TimestampMS(1683629339000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0x99D8a9C45b2ecA8864373A26D1459e3Dff1e17F3'),
            amount=FVal('44587.625561888235283247'),
            location_label=user_address,
            notes='Remove 44587.625561888235283247 MIM from 0x5a6A4D54456819380173272A5E8E9B9904BdF41B curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x5a6A4D54456819380173272A5E8E9B9904BdF41B'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x1d5E65a087eBc3d03a294412E46CE5D6882969f4']])
def test_gauge_bribe_v2(ethereum_transaction_decoder, ethereum_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x5ac0cf3073b0c6c722b17d08d56cc1d9064717405d7e23b1f92e5a8c88e647e1')),  # noqa: E501
    )
    user_address, timestamp, gas, amount = ethereum_accounts[0], TimestampMS(1680736307000), '0.007331605001682333', '14.752122471808652238'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=288,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_CRV,
            amount=FVal(amount),
            location_label=user_address,
            notes=f'Claim {amount} CRV as veCRV voting bribe',
            counterparty=CPT_CURVE,
            address=GAUGE_BRIBE_V2,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('polygon_pos_accounts', [['0x1c362DFE864a4c4b3311eC97bf0b8320CB0a4952']])
def test_curve_deposit_polygon(polygon_pos_inquirer, polygon_pos_accounts, load_global_caches):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=polygon_pos_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x6cb9d7ceb55a1063c17b58cb643e699525ca6037e711c34283cf0f3d6e81716e')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    pool_address = string_to_evm_address('0x445FE580eF8d70FF569aB36e80c647af338db351')
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1718015936000)),
            location=LOCATION_POLYGON_POS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_POL,
            amount=FVal('0.0127938000149261'),
            location_label=polygon_pos_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2482,
            timestamp=timestamp,
            location=LOCATION_POLYGON_POS,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=A_POLYGON_POS_USDT,
            amount=FVal('0.88'),
            location_label=polygon_pos_accounts[0],
            address=pool_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2483,
            timestamp=timestamp,
            location=LOCATION_POLYGON_POS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x445FE580eF8d70FF569aB36e80c647af338db351',
                'lp_token': 'eip155:137/erc20:0xE7a24EF0C5e95Ffb0f6684b813A78F2a3AD7D171',
                'operation_id': 'log:2491',
                'operation_type': 'join',
            }}),
            asset=A_POLYGON_POS_USDT,
            amount=FVal(deposit_amount := '2.12'),
            location_label=polygon_pos_accounts[0],
            notes=f'Deposit {deposit_amount} USDT0 in curve pool {pool_address}',
            counterparty=CPT_CURVE,
            address=string_to_evm_address(pool_address),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2484,
            timestamp=timestamp,
            location=LOCATION_POLYGON_POS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=EvmToken('eip155:137/erc20:0xE7a24EF0C5e95Ffb0f6684b813A78F2a3AD7D171'),
            amount=FVal(received_amount := '1.87538744644899407'),
            location_label=polygon_pos_accounts[0],
            notes=f'Receive {received_amount} am3CRV after depositing in curve pool {pool_address}',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('optimism_accounts', [['0x1CD90D091C5c13Bb7e7612a90485C6F38B826Fdd']])
def test_gauge_deposit_optimism(database, optimism_inquirer, optimism_accounts, load_global_caches):  # noqa: E501
    gauge_address = string_to_evm_address('0xB280fab4817C54796F9E6147aa1ad0198CFEfb41')
    get_or_create_evm_token(  # gauge token should already exist in db by reloading cache tokens
        userdb=database,
        evm_address=gauge_address,
        chain_id=optimism_inquirer.chain_id,
        token_kind=TokenKind.ERC20,
        evm_inquirer=optimism_inquirer,
        protocol=CPT_CURVE,
    )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x271f5ee9fddc8e2a2df4187f70b6192acb42661a7d35e934fa68d8778b196c71')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1718022201000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000020026564634882'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:10/erc20:0xd8dD9a8b2AcA88E68c46aF9008259d0EC04b7751'),
            amount=FVal(deposit_amount := '218.705051991330164886'),
            location_label=optimism_accounts[0],
            notes=f'Deposit {deposit_amount} 3CRV-OP into {gauge_address} curve gauge',
            counterparty=CPT_CURVE,
            address=string_to_evm_address(gauge_address),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset(f'eip155:10/erc20:{gauge_address}'),
            amount=FVal(deposit_amount),
            location_label=optimism_accounts[0],
            notes=f'Receive {deposit_amount} 3CRV-OP-gauge after depositing in {gauge_address} curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_accounts', [['0xD4f9FE0039Da59e6DDb21bbb6E84e0C9e83D73eD']])
def test_gauge_withdraw_gnosis(
        database,
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        allow_gnosis_etherscan,
):
    gauge_address = string_to_evm_address('0x05cd911eE9B60C28FCEE4ea03Cc5670637D955B1')
    get_or_create_evm_token(  # gauge token should already exist in db by reloading cache tokens
        userdb=database,
        evm_address=gauge_address,
        chain_id=gnosis_inquirer.chain_id,
        token_kind=TokenKind.ERC20,
        evm_inquirer=gnosis_inquirer,
        protocol=CPT_CURVE,
    )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x29d1b4a219dfb19562a3915191e6bcc64652ff072daf56216e40267408860474')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717896445000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.000196106001764954'),
            location_label=gnosis_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset(f'eip155:100/erc20:{gauge_address}'),
            amount=FVal(withdraw_amount := '19576.247352101772081083'),
            location_label=gnosis_accounts[0],
            notes=f'Return {withdraw_amount} crvUSDsDAI-gauge to withdraw from {gauge_address} curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset('eip155:100/erc20:0x0c8FA74c7b2De5a92B39217DC98D2D609439a2e5'),
            amount=FVal(withdraw_amount),
            location_label=gnosis_accounts[0],
            notes=f'Withdraw {withdraw_amount} crvUSDsDAI from {gauge_address} curve gauge',
            counterparty=CPT_CURVE,
            address=string_to_evm_address(gauge_address),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0x4113a3CB9004E193E9906131B632e280F5f9B61e']])
def test_curve_swap_router_base(base_inquirer, base_accounts):
    """Test that transactions made via the new curve swap router are decoded correctly"""
    tx_hash = deserialize_evm_tx_hash('0x6fee2438337aefe297a69d4361ff4d743865ef7fce6637e9e3e544af0c19184f')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1718096041000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000001665983350053'),
            location_label=base_accounts[0],
            counterparty=CPT_GAS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal(swap_amount := '0.01702'),
            location_label=base_accounts[0],
            notes=f'Swap {swap_amount} ETH in curve',
            counterparty=CPT_CURVE,
            address=CURVE_SWAP_ROUTER_NG,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
            amount=FVal(receive_amount := '59.996794'),
            location_label=base_accounts[0],
            notes=f'Receive {receive_amount} USDC as the result of a swap in curve',
            counterparty=CPT_CURVE,
            address=CURVE_SWAP_ROUTER_NG,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x8800AcEDF5571F35675CF8Aa1E3C16C7A8da0088']])
def test_deposit_via_zap_arbitrum(arbitrum_one_inquirer, arbitrum_one_accounts, load_global_caches):  # noqa: E501
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x5a72b9be1302cc4b9e1d79e61134b0b7f225b3a4aa723c27c557a672c29791ce')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    pool_address = string_to_evm_address('0x73aF1150F265419Ef8a5DB41908B700C32D49135')
    arbitrum_usdt = Asset('eip155:42161/erc20:0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9')
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1718104329000)),
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0000058597'),
            location_label=arbitrum_one_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=8,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=arbitrum_usdt,
            amount=FVal('115792089237316195423570985008687907853269984665640564039457584007877854.731259'),
            location_label=arbitrum_one_accounts[0],
            address=DEPOSIT_AND_STAKE_ZAP,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=9,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x73aF1150F265419Ef8a5DB41908B700C32D49135',
                'lp_token': 'eip155:42161/erc20:0x030786336Bc7833D4325404A25FE451e4fde9807',
                'operation_id': 'log:11',
                'operation_type': 'join',
            }}),
            asset=arbitrum_usdt,
            amount=FVal(deposit_amount := '10000'),
            location_label=arbitrum_one_accounts[0],
            notes=f'Deposit {deposit_amount} USDT0 in curve pool {pool_address}',
            counterparty=CPT_CURVE,
            address=string_to_evm_address(DEPOSIT_AND_STAKE_ZAP),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=10,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:42161/erc20:0x030786336Bc7833D4325404A25FE451e4fde9807'),
            amount=FVal(receive_amount := '10003.6614101799549838'),
            location_label=arbitrum_one_accounts[0],
            notes=f'Receive {receive_amount} crvUSDT-gauge after depositing in a curve pool',
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x5e216ceCB65E1E1B86fE8C46c730af287c4492Dc']])
def test_fee_distributor_3crv(ethereum_transaction_decoder, ethereum_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xae8a3781fc8f8b032f4e14db7745f9e4297f61e58a3deebc93d55ef4ed99d728')),  # noqa: E501
    )
    user_address, timestamp, gas, amount = ethereum_accounts[0], TimestampMS(1697289611000), '0.002010414684866136', '112.875618618497828084'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=123,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_CRV_3CRV,
            amount=FVal(amount),
            location_label=user_address,
            notes=f'Claim {amount} 3CRV as part of curve fees distribution',
            counterparty=CPT_CURVE,
            address=FEE_DISTRIBUTOR_3CRV,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x6544df975cF58A0b2C9a361a8db2e00D338e10c1']])
def test_fee_distributor_crvusd(ethereum_transaction_decoder, ethereum_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x200c154d4206ece5b7c4075064991d10afdcc488da29c88b366409b0d7e348c1')),  # noqa: E501
    )
    user_address, timestamp, gas, amount = ethereum_accounts[0], TimestampMS(1746466763000), '0.000382962892805733', '13.357652880447616117'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=139,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=Asset('eip155:1/erc20:0xf939E0A03FB07F59A73314E73794Be0E57ac1b4E'),  # crvUSD
            amount=FVal(amount),
            location_label=user_address,
            notes=f'Claim {amount} crvUSD as part of curve fees distribution',
            counterparty=CPT_CURVE,
            address=FEE_DISTRIBUTOR_CRVUSD,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x510B0068C0756bBEFCBaffB6567e467d661291FE']])
def test_vote_escrow_deposit(ethereum_transaction_decoder, ethereum_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x2675807cf1950b8a8fbd64e1a0fe0ec3b894ba88fbb8e544ddf279aff12c6d55')),  # noqa: E501
    )
    user_address, timestamp, gas, amount, locktime = ethereum_accounts[0], TimestampMS(1671946199000), '0.002774219663106188', '128.808146476393839874', Timestamp(1778112000)  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=150,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=A_CRV,
            amount=FVal(amount),
            location_label=user_address,
            notes=f'Lock {amount} CRV in vote escrow until {timestamp_to_date(locktime, formatstr="%d/%m/%Y %H:%M:%S")}',  # noqa: E501
            counterparty=CPT_CURVE,
            address=VOTING_ESCROW,
            extra_data={'locktime': locktime},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x3142A7Cb03dB13419884b275f61f8542C8850174']])
def test_vote_escrow_withdraw(ethereum_transaction_decoder, ethereum_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x5bae0df2aeedc70f82488e8b19030c39d782cd5f58ca66155a5347320c4349a5')),  # noqa: E501
    )
    user_address, timestamp, gas, amount = ethereum_accounts[0], TimestampMS(1671887987000), '0.002702199385335098', '1.872144205854855426'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=220,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            asset=A_CRV,
            amount=FVal(amount),
            location_label=user_address,
            notes=f'Withdraw {amount} CRV from vote escrow',
            counterparty=CPT_CURVE,
            address=VOTING_ESCROW,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x5bfF1A68663ff91b0650327D83D4230Cd00023Ad']])
def test_vote_escrow_extend(ethereum_transaction_decoder, ethereum_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xa5e0ac08412a932f9f8547834bc8c0bce26eff1b78442367716e4a2ea8951c87')),  # noqa: E501
    )
    user_address, timestamp, gas, locktime = ethereum_accounts[0], TimestampMS(1764169943000), '0.000019398914753065', Timestamp(1879718400)  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=663,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.UPDATE,
            asset=A_CRV,
            amount=ZERO,
            location_label=user_address,
            notes=f'Extend CRV vote escrow lock until {timestamp_to_date(locktime, formatstr="%d/%m/%Y %H:%M:%S")}',  # noqa: E501
            counterparty=CPT_CURVE,
            address=VOTING_ESCROW,
            extra_data={'locktime': locktime},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x98C5adD2e63C02beB8CCAA0156E4FefD480C3267']])
def test_crv_minter(ethereum_transaction_decoder, ethereum_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x05b5da4f6f0def6075c2cb51b8c46553144424368c69b9ad9f986cf925ac0fae')),  # noqa: E501
    )
    user_address, timestamp, gas, amount = ethereum_accounts[0], TimestampMS(1746419195000), '0.000161308740471675', '86.51016103664373998'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=161,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_CRV,
            amount=FVal(amount),
            location_label=user_address,
            notes=f'Claim {amount} CRV rewards from curve gauge 0x156527deF9a2AB4F54C849575f23dC4BB439d9d9',  # noqa: E501
            counterparty=CPT_CURVE,
            address=CURVE_MINTER,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_gauge_deposit_and_stake(
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        allow_gnosis_etherscan,
):
    gauge_address = string_to_evm_address('0xd91770E868c7471a9585d1819143063A40c54D00')
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x52141e28c55744cdfddaa1ab5614642f61459d7624a51981e21ec06176c8f65c')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717744880000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.0023483922'),
            location_label=gnosis_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:100/erc20:0xcB444e90D8198415266c6a2724b7900fb12FC56E'),
            amount=FVal(deposited_amount := '834.517942394847767492'),
            location_label=gnosis_accounts[0],
            notes=f'Deposit {deposited_amount} EURe into {gauge_address} curve gauge',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x37c5ab57AF7100Bdc9B668d766e193CCbF6614FD'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset(f'eip155:100/erc20:{gauge_address}'),
            amount=FVal(received_amount := '431.905365995549947348'),
            location_label=gnosis_accounts[0],
            notes=f'Receive {received_amount} crvEUReUSD-gauge after depositing in {gauge_address} curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_gauge_deposit_and_stake_multiple(
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        allow_gnosis_etherscan,
):
    gauge_address = string_to_evm_address('0xd91770E868c7471a9585d1819143063A40c54D00')
    deposited_eur, deposited_usdc = '0.551864219634212696', '0.593161'
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xcbeaaee59405d5f7fd456dc510f1b841cc1329cd9624255ce64c894ac6643bd7')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1719684750000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.0023626991'),
            location_label=gnosis_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:100/erc20:0xcB444e90D8198415266c6a2724b7900fb12FC56E'),
            amount=FVal(deposited_eur),
            location_label=gnosis_accounts[0],
            notes=f'Deposit {deposited_eur} EURe into {gauge_address} curve gauge',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x37c5ab57AF7100Bdc9B668d766e193CCbF6614FD'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:100/erc20:0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83'),
            amount=FVal(deposited_usdc),
            location_label=gnosis_accounts[0],
            notes=f'Deposit {deposited_usdc} USDC into {gauge_address} curve gauge',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0x37c5ab57AF7100Bdc9B668d766e193CCbF6614FD'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset(f'eip155:100/erc20:{gauge_address}'),
            amount=FVal(received_amount := '0.567442277824060065'),
            location_label=gnosis_accounts[0],
            notes=f'Receive {received_amount} crvEUReUSD-gauge after depositing in {gauge_address} curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_liquidity_withdrawal(
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        allow_gnosis_etherscan,
):
    """Test that a withdrawal in the case of pools that have underlying pools
    is correctly decoded"""
    pool_address = string_to_evm_address('0x0CA1C1eC4EBf3CC67a9f545fF90a3795b318cA4a')
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x7645bfeb43a1ccacd3f8eb29c496823bd73586498ff7b79be5a3a48145f1c4b4')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1719046465000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.000813878'),
            location_label=gnosis_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x056C6C5e684CeC248635eD86033378Cc444459B0',
                'lp_token': 'eip155:100/erc20:0x0CA1C1eC4EBf3CC67a9f545fF90a3795b318cA4a',
                'operation_id': 'log:6',
                'operation_type': 'exit',
            }}),
            asset=Asset(f'eip155:100/erc20:{pool_address}'),
            amount=FVal(returned_amount := '850'),
            location_label=gnosis_accounts[0],
            notes=f'Return {returned_amount} crvEUReUSD',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xE3FFF29d4DC930EBb787FeCd49Ee5963DADf60b6'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:100/erc20:0xcB444e90D8198415266c6a2724b7900fb12FC56E'),
            amount=FVal(removed_amount := '1656.600276747801451581'),
            location_label=gnosis_accounts[0],
            notes=f'Remove {removed_amount} EURe from 0x056C6C5e684CeC248635eD86033378Cc444459B0 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xE3FFF29d4DC930EBb787FeCd49Ee5963DADf60b6'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_monerium_eure_v2(
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        allow_gnosis_etherscan,
):
    """Regression test for https://github.com/rotki/rotki/issues/8452
    This test pulls a transaction after the deployment of the monerium v2 contracts
    and checks that we ignore correctly the log events emitted by the v1 contract.
    """
    pool_address = string_to_evm_address('0x0CA1C1eC4EBf3CC67a9f545fF90a3795b318cA4a')
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x1a2f03a1d89bb9ac019e6445c6d30ab32d85ca8e45ecbdf33d026700de5f7103')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1724679110000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.0004379778'),
            location_label=gnosis_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x056C6C5e684CeC248635eD86033378Cc444459B0',
                'lp_token': 'eip155:100/erc20:0x0CA1C1eC4EBf3CC67a9f545fF90a3795b318cA4a',
                'operation_id': 'log:7',
                'operation_type': 'exit',
            }}),
            asset=Asset(f'eip155:100/erc20:{pool_address}'),
            amount=FVal(returned_amount := '0.01'),
            location_label=gnosis_accounts[0],
            notes=f'Return {returned_amount} crvEUReUSD',
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xE3FFF29d4DC930EBb787FeCd49Ee5963DADf60b6'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=11,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:100/erc20:0x420CA0f9B9b604cE0fd9C18EF134C705e5Fa3430'),
            amount=FVal(removed_amount := '0.019043275513941527'),
            location_label=gnosis_accounts[0],
            notes=f'Remove {removed_amount} EURe from 0x056C6C5e684CeC248635eD86033378Cc444459B0 curve pool',  # noqa: E501
            counterparty=CPT_CURVE,
            address=string_to_evm_address('0xE3FFF29d4DC930EBb787FeCd49Ee5963DADf60b6'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_accounts', [['0xc8D375386EC576a02eca0fe5d47800b768895B7B']])
def test_deposit_wxdai_and_eure_zap_with_intermediate_provider(
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        allow_gnosis_etherscan: None,
) -> None:
    """Regression test for deposits where AddLiquidity is emitted with an intermediate provider."""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x05fcbbf7949ed36cf265c0fc25207869e509f8c8691af2ecfb099b6a85ba8e01')),  # noqa: E501
        load_global_caches=load_global_caches,
    )

    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1711670225000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.003267966'),
            location_label=(user_address := gnosis_accounts[0]),
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3006,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x056C6C5e684CeC248635eD86033378Cc444459B0',
                'lp_token': 'eip155:100/erc20:0x0CA1C1eC4EBf3CC67a9f545fF90a3795b318cA4a',
                'operation_id': 'log:3012',
                'operation_type': 'join',
            }}),
            asset=Asset('eip155:100/erc20:0xcB444e90D8198415266c6a2724b7900fb12FC56E'),
            amount=FVal('1.029409850972877421'),
            location_label=user_address,
            notes='Deposit 1.029409850972877421 EURe in curve pool 0x056C6C5e684CeC248635eD86033378Cc444459B0',  # noqa: E501
            counterparty=CPT_CURVE,
            address=(zap_address := string_to_evm_address('0xE3FFF29d4DC930EBb787FeCd49Ee5963DADf60b6')),  # noqa: E501
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3007,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:100/erc20:0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d'),
            amount=FVal('1'),
            location_label=user_address,
            notes='Deposit 1 WXDAI in curve pool 0x056C6C5e684CeC248635eD86033378Cc444459B0',
            counterparty=CPT_CURVE,
            address=zap_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3008,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:100/erc20:0x0CA1C1eC4EBf3CC67a9f545fF90a3795b318cA4a'),
            amount=FVal('1.00821844186401932'),
            location_label=user_address,
            notes='Receive 1.00821844186401932 crvEUReUSD after depositing in a curve pool',
            counterparty=CPT_CURVE,
            address=zap_address,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_accounts', [['0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF']])
def test_deposit_order(
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        allow_gnosis_etherscan,
):
    """Ensure that multiple deposits when depositing and staking keep the correct order.
    This is a regression test for an issue where the approval was in between the other deposits.
    """
    contract = string_to_evm_address('0x37c5ab57AF7100Bdc9B668d766e193CCbF6614FD')
    gauge_address = string_to_evm_address('0xd91770E868c7471a9585d1819143063A40c54D00')
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x2b2999cee4447d27e27abe7ad926c12a875e296ddc4ad7af77ff52b13e74d39f')),  # noqa: E501
        load_global_caches=load_global_caches,
    )

    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1735459260000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.0011870912'),
            location_label=gnosis_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=9,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=EvmToken('eip155:100/erc20:0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83'),
            amount=FVal('8.419384'),
            location_label=gnosis_accounts[0],
            address=contract,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=11,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:100/erc20:0x420CA0f9B9b604cE0fd9C18EF134C705e5Fa3430'),
            amount=FVal(deposited_eure := '2.234019807771402726'),
            location_label=gnosis_accounts[0],
            notes=f'Deposit {deposited_eure} EURe into {gauge_address} curve gauge',
            counterparty=CPT_CURVE,
            address=contract,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=12,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:100/erc20:0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83'),
            amount=FVal(deposited_usdc := '1.580616'),
            location_label=gnosis_accounts[0],
            notes=f'Deposit {deposited_usdc} USDC into {gauge_address} curve gauge',
            counterparty=CPT_CURVE,
            address=contract,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=13,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset(f'eip155:100/erc20:{gauge_address}'),
            amount=FVal(received_amount := '1.902024272971248158'),
            location_label=gnosis_accounts[0],
            notes=f'Receive {received_amount} crvEUReUSD-gauge after depositing in {gauge_address} curve gauge',  # noqa: E501
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('binance_sc_accounts', [['0x1b414E1977EAA94FA57c3e669683769aD19E88D5']])
def test_curve_swap_router_binance_sc(
        binance_sc_inquirer: BinanceSCInquirer,
        binance_sc_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0x79bda33cfae80c8d7b26def223f409e54cfddc33ec7e009523fb5bc708e85042')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=binance_sc_inquirer, tx_hash=tx_hash)  # noqa: E501
    user_address, timestamp, gas_amount, swap_amount, receive_amount = binance_sc_accounts[0], TimestampMS(1735287841000), '0.000226961', '50.400357174206099256', '50.337143372227800304'  # noqa: E501
    a_bsc_usd = Asset('eip155:56/erc20:0x55d398326f99059fF775485246999027B3197955')
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=timestamp,
        location=LOCATION_BINANCE_SC,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BSC_BNB,
        amount=FVal(gas_amount),
        location_label=user_address,
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=77,
        timestamp=timestamp,
        location=LOCATION_BINANCE_SC,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=a_bsc_usd,
        amount=ZERO,
        location_label=user_address,
        address=CURVE_SWAP_ROUTER_NG_BSC,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=78,
        timestamp=timestamp,
        location=LOCATION_BINANCE_SC,
        event_subtype=HistoryEventSubType.SPEND,
        asset=a_bsc_usd,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} BSC-USD in curve',
        counterparty=CPT_CURVE,
        address=CURVE_SWAP_ROUTER_NG_BSC,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=79,
        timestamp=timestamp,
        location=LOCATION_BINANCE_SC,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=Asset('eip155:56/erc20:0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d'),
        amount=FVal(receive_amount),
        location_label=user_address,
        notes=f'Receive {receive_amount} USDC as the result of a swap in curve',
        counterparty=CPT_CURVE,
        address=CURVE_SWAP_ROUTER_NG_BSC,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x831A1015d97FD6010EEDBC6C35929473cEE7c6BC']])
def test_deposit_eure_arb(
        arbitrum_one_inquirer,
        arbitrum_one_accounts,
        load_global_caches,
        database,
        populate_curve_pool_cache,
):
    """This test checks that we decode properly the optimized curve pools for deposits"""
    pool_addr = string_to_evm_address('0x590f7e2b211Fa5Ff7840Dd3c425B543363797701')
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x2f45f0308d2df41155d59bc40564b11cebc661794485727e50f9a99861159512')),  # noqa: E501
        load_global_caches=load_global_caches,
    )

    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1745307832000)),
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00001019049207'),
            location_label=(user_address := arbitrum_one_accounts[0]),
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x590f7e2b211Fa5Ff7840Dd3c425B543363797701',
                'lp_token': 'eip155:42161/erc20:0x590f7e2b211Fa5Ff7840Dd3c425B543363797701',
                'operation_id': 'log:4',
                'operation_type': 'join',
            }}),
            asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
            amount=FVal(450),
            location_label=user_address,
            notes=f'Deposit 450 USDC in curve pool {pool_addr}',
            counterparty=CPT_CURVE,
            address=pool_addr,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:42161/erc20:0x0c06cCF38114ddfc35e07427B9424adcca9F44F8'),
            amount=FVal(spend_amount := '434.893196273763834514'),
            location_label=user_address,
            notes=f'Deposit {spend_amount} EURe in curve pool {pool_addr}',
            counterparty=CPT_CURVE,
            address=pool_addr,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:42161/erc20:0x590f7e2b211Fa5Ff7840Dd3c425B543363797701'),
            amount=FVal(receive_amount := '441.715909134954896803'),
            location_label=user_address,
            notes=f'Receive {receive_amount} EUReUSDC after depositing in curve pool {pool_addr}',
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x4bF3951Ce0F09dBF73c41beeEac7FdD5bD291b84']])
def test_withdraw_eure_arb(
        arbitrum_one_inquirer,
        arbitrum_one_accounts,
        load_global_caches,
        database,
        populate_curve_pool_cache,
):
    """This test checks that we decode properly the optimized curve pools for withdrawals"""
    pool_addr = string_to_evm_address('0x590f7e2b211Fa5Ff7840Dd3c425B543363797701')
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x601dddf2b0b7557f62ad449e14c06367a501cb2133ed947ea11c0b6cdf8286d2')),  # noqa: E501
        load_global_caches=load_global_caches,
    )

    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1744700948000)),
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00000114612'),
            location_label=(user_address := arbitrum_one_accounts[0]),
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x590f7e2b211Fa5Ff7840Dd3c425B543363797701',
                'lp_token': 'eip155:42161/erc20:0x590f7e2b211Fa5Ff7840Dd3c425B543363797701',
                'operation_id': 'log:34',
                'operation_type': 'exit',
            }}),
            asset=Asset('eip155:42161/erc20:0x590f7e2b211Fa5Ff7840Dd3c425B543363797701'),
            amount=FVal(returned_amount := '0.922876226485588454'),
            location_label=user_address,
            notes=f'Return {returned_amount} EUReUSDC',
            counterparty=CPT_CURVE,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
            amount=FVal(usd_amount := '0.936957'),
            location_label=user_address,
            notes=f'Remove {usd_amount} USDC from {pool_addr} curve pool',
            counterparty=CPT_CURVE,
            address=pool_addr,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:42161/erc20:0x0c06cCF38114ddfc35e07427B9424adcca9F44F8'),
            amount=FVal(eure_amount := '0.911449082134631299'),
            location_label=user_address,
            notes=f'Remove {eure_amount} EURe from {pool_addr} curve pool',
            counterparty=CPT_CURVE,
            address=pool_addr,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF']])
def test_remove_liquidity_single_token(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
) -> None:
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x047c4283007fb778632f75c01984cd9f8a9847b03d9753cb37eb7530bd16615c')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1744886719000)),
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00000229125'),
        location_label=(user_address := arbitrum_one_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        extra_data=(lp_data := {'lp_operation': {
            'pool_address': '0xec090cf6DD891D2d014beA6edAda6e05E025D93d',
            'lp_token': 'eip155:42161/erc20:0xec090cf6DD891D2d014beA6edAda6e05E025D93d',
            'operation_id': 'log:16',
            'operation_type': 'exit',
        }}),
        asset=Asset('eip155:42161/erc20:0xec090cf6DD891D2d014beA6edAda6e05E025D93d'),
        amount=FVal(returned_amount := '870.17551855514354715'),
        location_label=user_address,
        notes=f'Return {returned_amount} crvUSDC',
        counterparty=CPT_CURVE,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        extra_data=lp_data,
        asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
        amount=FVal(withdraw_amount := '886.525625'),
        location_label=user_address,
        address=(pool_addr := string_to_evm_address('0xec090cf6DD891D2d014beA6edAda6e05E025D93d')),
        notes=f'Remove {withdraw_amount} USDC from {pool_addr} curve pool',
        counterparty=CPT_CURVE,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF']])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_remove_liquidity_single_token_2(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
        database,
        populate_curve_pool_cache,
) -> None:
    """This test differs from test_remove_liquidity_single_token in that the tx uses a slightly
    different RemoveLiquidityOne method with a different topic0.
    """
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xb0bb3e348d87978d26c5b790f3417d4212e8b553feb253d097c11f20f3a36e26')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1753094413000)),
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00000189220964'),
        location_label=(user_address := arbitrum_one_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        extra_data=(lp_data := {'lp_operation': {
            'pool_address': '0x590f7e2b211Fa5Ff7840Dd3c425B543363797701',
            'lp_token': 'eip155:42161/erc20:0x590f7e2b211Fa5Ff7840Dd3c425B543363797701',
            'operation_id': 'log:47',
            'operation_type': 'exit',
        }}),
        asset=Asset('eip155:42161/erc20:0x590f7e2b211Fa5Ff7840Dd3c425B543363797701'),
        amount=FVal(returned_amount := '1350.969635299814283615'),
        location_label=user_address,
        notes=f'Return {returned_amount} EUReUSDC',
        counterparty=CPT_CURVE,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        extra_data=lp_data,
        asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
        amount=FVal(withdraw_amount := '2920.389868'),
        location_label=user_address,
        notes=f'Remove {withdraw_amount} USDC from 0x590f7e2b211Fa5Ff7840Dd3c425B543363797701 curve pool',  # noqa: E501
        counterparty=CPT_CURVE,
        address=string_to_evm_address('0x590f7e2b211Fa5Ff7840Dd3c425B543363797701'),
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF']])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_remove_liquidity_two_assets(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
) -> None:
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x48334f00f1c4b34bc3be3a661c4e7f6efcd4d4046aaed5ecdaa99ab57ce3bbbe')),  # noqa: E501
        relevant_address=arbitrum_one_accounts[0],
        load_global_caches=load_global_caches,
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1742053242000)),
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00000221292'),
        location_label=(user_address := arbitrum_one_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        extra_data=(lp_data := {'lp_operation': {
            'pool_address': '0xec090cf6DD891D2d014beA6edAda6e05E025D93d',
            'lp_token': 'eip155:42161/erc20:0xec090cf6DD891D2d014beA6edAda6e05E025D93d',
            'operation_id': 'log:3',
            'operation_type': 'exit',
        }}),
        asset=Asset('eip155:42161/erc20:0xec090cf6DD891D2d014beA6edAda6e05E025D93d'),
        amount=FVal(returned_amount := '419.974883941064112722'),
        location_label=user_address,
        notes=f'Return {returned_amount} crvUSDC',
        counterparty=CPT_CURVE,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        extra_data=lp_data,
        asset=Asset('eip155:42161/erc20:0x498Bf2B1e120FeD3ad3D42EA2165E9b73f99C1e5'),
        amount=FVal(crvusd_amount := '337.171267571218817998'),
        location_label=user_address,
        notes=f'Remove {crvusd_amount} crvUSD from {(pool_addr := string_to_evm_address("0xec090cf6DD891D2d014beA6edAda6e05E025D93d"))} curve pool',  # noqa: E501
        counterparty=CPT_CURVE,
        address=pool_addr,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        extra_data=lp_data,
        asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
        amount=FVal(usdc_amount := '90.372027'),
        location_label=user_address,
        notes=f'Remove {usdc_amount} USDC from {pool_addr} curve pool',
        counterparty=CPT_CURVE,
        address=pool_addr,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xfA0Bd4E927a5C2F04f387633E108A2A104C993c1']])
def test_mint_crv_arb(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
) -> None:
    """Check that minting CRV happens correctly in L2s.
    This happens when claiming from gauges since CRV gets minted in the
    ChildLiquidityGaugeFactory contract.
    """
    gauge_addr = string_to_evm_address('0xae0f794Bc4Cad74739354223b167dbD04A3Ac6A5')
    user_address = arbitrum_one_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xe2a426f58da4ec5221fcdd797377d4d384954dbdeadf28a0fdb840db4357c7d7')),  # noqa: E501
    )
    assert events == [EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1745598811000)),
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00000377319'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=Asset('eip155:42161/erc20:0x11cDb42B0EB46D95f990BeDD4695A6e3fA034978'),
            amount=FVal(amount := '91.242298892444813033'),
            location_label=user_address,
            notes=f'Claim {amount} CRV rewards from curve gauge {gauge_addr}',
            counterparty=CPT_CURVE,
            address=CHILD_LIQUIDITY_GAUGE_FACTORY,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0x77BDF564A1f9cE5A5785a36Fc77cC4fFbEcD3a19']])
def test_curve_router_v1_2(base_inquirer: BaseInquirer, base_accounts: list[ChecksumEvmAddress]) -> None:  # noqa: E501
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=base_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x72e4c09bd07884df800dea65063b5a2cff22ec697f5644bb17dea14db5cb99e1')),  # noqa: E501
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1755723805000)),
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.000006112533736574')),
        location_label=(user_address := base_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=Asset('eip155:8453/erc20:0xDBFeFD2e8460a6Ee4955A68582F85708BAEA60A3'),
        amount=(swap_amount := FVal('0.000045')),
        location_label=user_address,
        notes=f'Swap {swap_amount} superOETHb in curve',
        counterparty=CPT_CURVE,
        address=string_to_evm_address('0x4f37A9d177470499A2dD084621020b023fcffc1F'),
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=Asset('eip155:8453/erc20:0x4200000000000000000000000000000000000006'),
        amount=(receive_amount := FVal('0.000044989534642181')),
        location_label=user_address,
        notes=f'Receive {receive_amount} WETH as the result of a swap in curve',
        counterparty=CPT_CURVE,
        address=string_to_evm_address('0x4f37A9d177470499A2dD084621020b023fcffc1F'),
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x40015DACbD3873521BFAD5e4f33434fD68963C43']])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_twocrypto_deposit(
        ethereum_transaction_decoder,
        ethereum_accounts,
        load_global_caches,
        populate_curve_pool_cache,
):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x146c01752d19e2b109c36575264150bc39628cfaa1bf8e778ec43938a3282b2b')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1766009591000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00002088586348718'),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=303,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=(zchf_asset := Asset('eip155:1/erc20:0xB58E61C3098d85632Df34EecfB899A1Ed80921cB')),
        amount=ZERO,
        location_label=user_address,
        address=(pool_address := string_to_evm_address('0x027B40F5917FCd0eac57d7015e120096A5F92ca9')),  # noqa: E501
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=304,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        extra_data=(lp_data := {'lp_operation': {
            'pool_address': '0x027B40F5917FCd0eac57d7015e120096A5F92ca9',
            'lp_token': 'eip155:1/erc20:0x027B40F5917FCd0eac57d7015e120096A5F92ca9',
            'operation_id': 'log:304',
            'operation_type': 'join',
        }}),
        asset=zchf_asset,
        amount=FVal(deposit_amount := '953.855328974744584417'),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} ZCHF in curve pool {pool_address}',
        counterparty=CPT_CURVE,
        address=pool_address,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=305,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        extra_data=lp_data,
        asset=Asset('eip155:1/erc20:0x027B40F5917FCd0eac57d7015e120096A5F92ca9'),
        amount=FVal(receive_amount := '533.862999780688452678'),
        location_label=user_address,
        notes=f'Receive {receive_amount} ZCHF/CRVUSD after depositing in curve pool {pool_address}',  # noqa: E501
        counterparty=CPT_CURVE,
        address=ZERO_ADDRESS,
    )]
    assert events == expected_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xA8fC3E362F3E5d3B03A0f670703A00518F950A7e']])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_twocrypto_removal(
        ethereum_transaction_decoder,
        ethereum_accounts,
        load_global_caches,
        populate_curve_pool_cache,
):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x31e83874ca81405c66564011963f43e29dabcfe1e7972b8fb70e17e95dfd5773')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1766342027000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000006210240319768'),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        extra_data=(lp_data := {'lp_operation': {
            'pool_address': '0x027B40F5917FCd0eac57d7015e120096A5F92ca9',
            'lp_token': 'eip155:1/erc20:0x027B40F5917FCd0eac57d7015e120096A5F92ca9',
            'operation_id': 'log:357',
            'operation_type': 'exit',
        }}),
        asset=Asset('eip155:1/erc20:0x027B40F5917FCd0eac57d7015e120096A5F92ca9'),
        amount=FVal(returned_amount := '432.539002351991550616'),
        location_label=user_address,
        notes=f'Return {returned_amount} ZCHF/CRVUSD',
        counterparty=CPT_CURVE,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        extra_data=lp_data,
        asset=Asset('eip155:1/erc20:0xf939E0A03FB07F59A73314E73794Be0E57ac1b4E'),  # crvUSD
        amount=FVal(withdraw_amount := '970.408206249179642535'),
        location_label=user_address,
        notes=f'Remove {withdraw_amount} crvUSD from 0x027B40F5917FCd0eac57d7015e120096A5F92ca9 curve pool',  # noqa: E501
        counterparty=CPT_CURVE,
        address=string_to_evm_address('0x027B40F5917FCd0eac57d7015e120096A5F92ca9'),
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x326962d3996e65d2E5D2fc39994937825735Ac9b']])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_tricrypto_deposit(
        ethereum_transaction_decoder,
        ethereum_accounts,
        load_global_caches,
):
    """We have this pool in the packaged globaldb cache so there is no need to add it."""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xa221cd73fe9adbda515338b8642bc5d93c19c6f65acf0f22672cc00b05d6b0e8')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    pool_address = string_to_evm_address('0x7F86Bf177Dd4F3494b841a37e810A34dD56c829B')
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1766469671000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00011523890061032'),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        extra_data=(lp_data := {'lp_operation': {
            'pool_address': '0x7F86Bf177Dd4F3494b841a37e810A34dD56c829B',
            'lp_token': 'eip155:1/erc20:0x7F86Bf177Dd4F3494b841a37e810A34dD56c829B',
            'operation_id': 'log:165',
            'operation_type': 'join',
        }}),
        asset=Asset('eip155:1/erc20:0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599'),
        amount=FVal(deposit_amount := '0.00056854'),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} WBTC in curve pool {pool_address}',
        counterparty=CPT_CURVE,
        address=pool_address,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        extra_data=lp_data,
        asset=Asset('eip155:1/erc20:0x7F86Bf177Dd4F3494b841a37e810A34dD56c829B'),
        amount=FVal(receive_amount := '0.02528250834719302'),
        location_label=user_address,
        notes=f'Receive {receive_amount} crvUSDCWBTCWETH after depositing in curve pool {pool_address}',  # noqa: E501
        counterparty=CPT_CURVE,
        address=ZERO_ADDRESS,
    )]
    assert events == expected_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_ensure_curve_pool_and_gauge_tokens(globaldb, ethereum_transaction_decoder) -> None:
    """Test the logic to add pools and gauges automatically"""
    curve_decoder = ethereum_transaction_decoder.decoders['Curve']
    lp_token_address = pool_address = string_to_evm_address('0x027B40F5917FCd0eac57d7015e120096A5F92ca9')  # noqa: E501
    gauge_address = string_to_evm_address('0xFB496973ac782813A0885761295B13ae4a292A2f')
    token_addresses = [
        string_to_evm_address('0xf939E0A03FB07F59A73314E73794Be0E57ac1b4E'),  # crvusd
        string_to_evm_address('0xB58E61C3098d85632Df34EecfB899A1Ed80921cB'),  # frankencoin
        lp_token_address,
        gauge_address,
    ]

    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'INSERT OR IGNORE INTO general_cache ("key", "value", "last_queried_ts") VALUES (?, ?, ?);',  # noqa: E501
            [
                (compute_cache_key((CacheType.CURVE_LP_TOKENS, '1')), pool_address, (now := ts_now())),  # noqa: E501
                (compute_cache_key((CacheType.CURVE_POOL_TOKENS, '1', pool_address, '0')), token_addresses[0], now),  # noqa: E501
                (compute_cache_key((CacheType.CURVE_POOL_TOKENS, '1', pool_address, '1')), token_addresses[1], now),  # noqa: E501
            ],
        )
        write_cursor.executemany(
            'INSERT OR IGNORE INTO unique_cache ("key", "value", "last_queried_ts") VALUES (?, ?, ?);',  # noqa: E501
            [
                (compute_cache_key((CacheType.CURVE_POOL_ADDRESS, '1', lp_token_address)), pool_address, now),  # noqa: E501
                (compute_cache_key((CacheType.CURVE_GAUGE_ADDRESS, '1', pool_address)), gauge_address, now),  # noqa: E501
            ],
        )

    # ensure that no token is present in the db
    for address in token_addresses:
        token_id = evm_address_to_identifier(address=address, chain_id=ChainID.ETHEREUM)
        with suppress(InputError):
            GlobalDBHandler.delete_asset_by_identifier(token_id)
        assert GlobalDBHandler.get_evm_token(address, ChainID.ETHEREUM) is None
        AssetResolver.clean_memory_cache(token_id)

    curve_decoder.reload_data()  # reload the cache to have the pools in the decoder
    curve_decoder._ensure_curve_pool_tokens_exists(  # trigger the logic to create the tokens
        pool_address=pool_address,
        encounter=TokenEncounterInfo(description='test pool token', should_notify=False),
    )
    curve_decoder._ensure_curve_gauge_token_exist(
        gauge_address=gauge_address,
        encounter=TokenEncounterInfo(tx_ref=make_evm_tx_hash()),
    )

    for address in token_addresses:  # ensure that the tokens were created
        assert (token := GlobalDBHandler.get_evm_token(
            address=address,
            chain_id=ChainID.ETHEREUM,
        )) is not None
        if address == gauge_address:
            assert len(token.underlying_tokens) != 0
            assert token.underlying_tokens[0].address == lp_token_address


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_deposit_tricrypto_via_zap_arbitrum(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
) -> None:
    """Test depositing ETH into Curve Tricrypto v1 pool via Tricrypto Zap on Arbitrum."""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x8afaba28c850d9e6b835ce7f596a45e851df9c045ff37d4f196eaf5c44ce2131')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    pool_address = string_to_evm_address('0x960ea3e3C7FB317332d990873d354E18d7645590')
    zap_address = string_to_evm_address('0xF97c707024ef0DD3E77a0824555a46B622bfB500')
    user_address = arbitrum_one_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1644677727000)),
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00042372169629174'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ),
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_address': '0x960ea3e3C7FB317332d990873d354E18d7645590',
                'lp_token': 'eip155:42161/erc20:0x8e0B8c8BB9db49a46697F3a5Bb8A308e744821D2',
                'operation_id': 'log:4',
                'operation_type': 'join',
            }}),
            asset=A_ETH,
            amount=FVal(deposit_amount := '0.01'),
            location_label=user_address,
            notes=f'Deposit {deposit_amount} ETH in curve pool {pool_address}',
            counterparty=CPT_CURVE,
            address=zap_address,
        ),
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:42161/erc20:0x8e0B8c8BB9db49a46697F3a5Bb8A308e744821D2'),
            amount=FVal(receive_amount := '0.019159370812422884'),
            location_label=user_address,
            notes=f'Receive {receive_amount} crv3crypto after depositing in a curve pool',
            counterparty=CPT_CURVE,
            address=zap_address,
        ),
    ]


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_curve_multiple_operations(ethereum_transaction_decoder, ethereum_accounts) -> None:
    """Repeated joins and exits share a wallet and coins, but never a share transfer."""
    decoder = ethereum_transaction_decoder.decoders['Curve']
    decoder.reload_data()
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    owner = ethereum_accounts[0]
    provider = bytes.fromhex(owner[2:]).rjust(32, b'\x00')
    three_pool = string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7')
    aave_pool = string_to_evm_address('0xDeBF20617708857ebe4F679508E7b7863a8A8EeE')
    aave_lp = Asset('eip155:1/erc20:0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900')
    events: list[EvmEvent] = []
    logs: list[EvmTxReceiptLog] = []
    expected = []
    for is_exit in (False, True):
        for pool, lp in ((three_pool, A_CRV_3CRV), (aave_pool, aave_lp), (three_pool, A_CRV_3CRV)):
            log = EvmTxReceiptLog(
                log_index=len(logs) * 4 + 3,
                address=pool,
                topics=[
                    REMOVE_LIQUIDITY_3_ASSETS if is_exit else ADD_LIQUIDITY_3_ASSETS, provider,
                ],
                data=(10**18).to_bytes(32) + (10**6).to_bytes(32) + bytes(32),
            )
            logs.append(log)
            coins = [make_ethereum_event(
                index=len(events) + idx, tx_ref=tx.tx_hash, location_label=owner, asset=asset,
                event_type=HistoryEventType.RECEIVE if is_exit else HistoryEventType.SPEND,
                address=pool,
            ) for idx, asset in enumerate((A_DAI, A_USDC))]
            shares = make_ethereum_event(
                index=len(events) + 2, tx_ref=tx.tx_hash, location_label=owner, asset=lp,
                event_type=HistoryEventType.SPEND if is_exit else HistoryEventType.RECEIVE,
                address=ZERO_ADDRESS,
            )
            shares.extra_data = {'preserved': True}
            events.extend([*coins, shares])
            decode = decoder._decode_curve_remove_events if is_exit else decoder._decode_curve_deposit_events  # noqa: E501
            decode(
                transaction=tx, tx_log=log, all_logs=logs, decoded_events=events,
                user_or_contract_address=owner,
            )
            expected.append((coins, shares, {
                'pool_address': pool,
                'lp_token': lp.identifier,
                'operation_id': f'log:{log.log_index}',
                'operation_type': 'exit' if is_exit else 'join',
            }))

    for coins, shares, operation in expected:
        assert shares.extra_data == {'preserved': True, 'lp_operation': operation}
        assert all(event.extra_data == {'lp_operation': operation} for event in coins)
        is_exit = operation['operation_type'] == 'exit'
        assert shares.event_subtype == (
            HistoryEventSubType.RETURN_WRAPPED if is_exit else HistoryEventSubType.RECEIVE_WRAPPED
        )
        assert [coin.event_subtype for coin in coins] == [
            HistoryEventSubType.REDEEM_WRAPPED if is_exit else HistoryEventSubType.DEPOSIT_FOR_WRAPPED,  # noqa: E501
        ] * 2
        ordered = [shares, *coins] if is_exit else [*coins, shares]
        assert [event.sequence_index for event in ordered] == list(range(
            ordered[0].sequence_index, ordered[0].sequence_index + 3,
        ))

    gauge = string_to_evm_address('0xBFcf63294AE7fEd88C6BD1F41a9e46d88D8C8A87')
    with patch.object(decoder, '_read_curve_asset', return_value=None):
        for topic, event_type, subtype in (
            (DEPOSIT_TOPIC_V2, HistoryEventType.SPEND, HistoryEventSubType.DEPOSIT_TO_PROTOCOL),
            (WITHDRAW_TOPIC_V2, HistoryEventType.RECEIVE, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL),  # noqa: E501
        ):
            events.append(gauge_event := make_ethereum_event(
                index=len(events), tx_ref=tx.tx_hash, location_label=owner, asset=A_CRV_3CRV,
                event_type=event_type, address=gauge,
            ))
            logs.append(EvmTxReceiptLog(
                log_index=len(logs) * 4, address=gauge, topics=[topic, provider],
                data=(10**18).to_bytes(32),
            ))
            decoder._decode_gauge_events(DecoderContext(
                tx_log=logs[-1], transaction=tx, action_items=[],
                all_logs=logs, decoded_events=events,
            ))
            assert gauge_event.event_subtype == subtype
            assert gauge_event.extra_data is None


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('deferred_amount', [None, 10**6, 2 * 10**6])
def test_curve_missing_payout(ethereum_transaction_decoder, ethereum_accounts, deferred_amount):
    """Only the declared nonzero USDC payout can complete the DAI withdrawal."""
    decoder = ethereum_transaction_decoder.decoders['Curve']
    decoder.reload_data()
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    pool = string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7')
    zap = string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359')
    owner = ethereum_accounts[0] if deferred_amount is None else tx.from_address
    provider = owner if deferred_amount is None else zap
    removal = EvmTxReceiptLog(
        log_index=3, address=pool,
        topics=[REMOVE_LIQUIDITY_3_ASSETS, bytes.fromhex(provider[2:]).rjust(32, bytes(1))],
        data=(10**18).to_bytes(32) + (10**6).to_bytes(32) + bytes(32),
    )
    logs = [removal]
    if deferred_amount is not None:
        logs.append(EvmTxReceiptLog(
            log_index=4, address=A_USDC.resolve_to_evm_token().evm_address,
            topics=[ERC20_OR_ERC721_TRANSFER, removal.topics[1], bytes.fromhex(owner[2:]).rjust(32, bytes(1))],  # noqa: E501
            data=deferred_amount.to_bytes(32),
        ))
    events = [make_ethereum_event(
        index=0, tx_ref=tx.tx_hash, location_label=owner, asset=A_CRV_3CRV,
        event_type=HistoryEventType.SPEND,
        address=ZERO_ADDRESS if deferred_amount is None else zap,
    ), make_ethereum_event(
        index=1, tx_ref=tx.tx_hash, location_label=owner, asset=A_DAI,
        event_type=HistoryEventType.RECEIVE, address=pool,
    )]
    output = decoder._decode_curve_remove_events(
        transaction=tx, tx_log=removal, all_logs=logs, decoded_events=events,
        user_or_contract_address=provider,
    )
    if deferred_amount == 10**6:
        payout, = output.action_items
        assert payout.asset == A_USDC and payout.amount == ONE
        assert payout.extra_data == events[0].extra_data
        assert not group_liquidity_pool_operations(events, set())[0].is_complete
        events.append(make_ethereum_event(
            index=2, tx_ref=tx.tx_hash, location_label=owner, asset=A_USDC,
            event_type=HistoryEventType.WITHDRAWAL, address=zap, counterparty=CPT_CURVE,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        ))
        events[-1].extra_data = payout.extra_data

    operation = group_liquidity_pool_operations(events, set())[0]
    assert operation.is_complete == (deferred_amount == 10**6)
    assert operation.missing_reason == (
        None if deferred_amount == 10**6 else 'missing_counterpart_leg'
    )


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_curve_repeated_zap_exits(ethereum_transaction_decoder) -> None:
    """A second identical burn must not leave the first zap waiting for its payouts."""
    decoder = ethereum_transaction_decoder.decoders['Curve']
    decoder.reload_data()
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    zap = string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359')
    pool = string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7')
    owner_topic = bytes.fromhex(tx.from_address[2:]).rjust(32, b'\x00')
    zap_topic = bytes.fromhex(zap[2:]).rjust(32, b'\x00')
    logs: list[EvmTxReceiptLog] = []
    for index in (0, 3):
        logs.extend([
            EvmTxReceiptLog(
                log_index=index, address=A_CRV_3CRV.resolve_to_evm_token().evm_address,
                topics=[ERC20_OR_ERC721_TRANSFER, owner_topic, zap_topic],
                data=(10**18).to_bytes(32),
            ), EvmTxReceiptLog(
                log_index=index + 1, address=pool,
                topics=[REMOVE_LIQUIDITY_3_ASSETS, zap_topic],
                data=(10**18).to_bytes(32) + bytes(64),
            ), EvmTxReceiptLog(
                log_index=index + 2, address=A_DAI.resolve_to_evm_token().evm_address,
                topics=[ERC20_OR_ERC721_TRANSFER, zap_topic, owner_topic],
                data=(10**18).to_bytes(32),
            ),
        ])

    events: list[EvmEvent] = []
    for index in (0, 3):
        events.append(burn := make_ethereum_event(
            index=index, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_CRV_3CRV,
            event_type=HistoryEventType.SPEND, address=zap,
        ))
        output = decoder._decode_curve_remove_events(
            transaction=tx, tx_log=logs[index + 1], all_logs=logs, decoded_events=events,
            user_or_contract_address=zap,
        )
        payout, = output.action_items
        assert payout.asset == A_DAI
        assert payout.amount == FVal(1)
        assert payout.location_label == tx.from_address
        assert payout.paired_events_data == ((burn,), True)
        assert payout.extra_data == burn.extra_data == {'lp_operation': {
            'pool_address': pool,
            'lp_token': A_CRV_3CRV.identifier,
            'operation_id': f'log:{index + 1}',
            'operation_type': 'exit',
        }}


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize('gnosis_manager_connect_at_start', [(WeightedNode(
    node_info=NodeName(
        name='gnosis public node',
        endpoint='https://gnosis.publicnode.com',
        owned=False,
        blockchain=SupportedBlockchain.GNOSIS,
    ),
    active=True,
    weight=ONE,
),)])
def test_curve_three_pool_round_trip_gnosis(
        database,
        globaldb,
        gnosis_inquirer,
        gnosis_transactions,
        load_global_caches,
) -> None:
    """Both mints, including the December deposit, are consumed by the April burn."""
    from unittest.mock import Mock

    from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
    from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
    from rotkehlchen.constants.assets import A_EUR
    from rotkehlchen.db.filtering import HistoryEventFilterQuery
    from rotkehlchen.db.settings import ModifiableDBSettings
    from rotkehlchen.history.price import PriceHistorian
    from rotkehlchen.tasks.historical_balances import Bucket
    from rotkehlchen.tasks.liquidity_pool_profit import process_liquidity_pool_profits
    from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, run_cost_basis
    from rotkehlchen.types import CostBasisMethod, LiquidityPoolProfitCalculationMethod, Price

    pool = string_to_evm_address('0x14875ba4DD25d985876074C5ca6F9DcbCa20C80e')
    lp_token = f'eip155:100/erc20:{pool}'
    coins = (
        '0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d',
        '0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83',
        '0xaBEf652195F98A91E490f047A5006B71c85f058d',
    )
    with globaldb.conn.write_ctx() as cursor:
        cursor.executemany(
            'INSERT OR REPLACE INTO general_cache(key, value, last_queried_ts) VALUES (?, ?, ?)',
            [('CURVE_LP_TOKENS100', pool, now := ts_now()), *[
                (f'CURVE_POOL_TOKENS100{pool}{idx}', coin, now) for idx, coin in enumerate(coins)
            ]],
        )
        cursor.execute(
            'INSERT OR REPLACE INTO unique_cache(key, value, last_queried_ts) VALUES (?, ?, ?)',
            (f'CURVE_POOL_ADDRESS100{pool}', pool, now),
        )

    shares: list[FVal] = []
    decoded_lp_legs: list[EvmEvent] = []
    owner = None
    first_ts: Timestamp | None = None
    for tx_hex, amounts, lp_amount, is_exit in (
        ('0x330dd5c21dea6dafa2a68c8762f1d1ecc3832c55bf9fa2f1fa7b31f0aaef8c22',
         ('100', '100', '100'), '300', False),
        ('0xdcb86f45657a270b6241f13f46d88356b2858ad03cc349bfb31791a878826d43',
         (None, '0.026235', None), '0.026346456492463417', False),
        ('0x1922940434f202b9eb9921ef6456d158798cbbfe6bd29ab52b9f758777b46c37',
         ('60.465287202498825578', '59.795436', '179.965609014044623103'),
         '300.026346456492463417', True),
    ):
        tx_hash = deserialize_evm_tx_hash(tx_hex)
        with database.conn.read_ctx() as cursor:
            tx, receipt = gnosis_transactions.get_or_create_transaction(
                cursor=cursor, tx_hash=tx_hash, relevant_address=None,
            )
        if owner is None:
            owner = tx.from_address
            first_ts = Timestamp(tx.timestamp)
            with database.user_write() as cursor:
                database.add_blockchain_accounts(cursor, [
                    BlockchainAccountData(SupportedBlockchain.GNOSIS, owner),
                ])
        assert tx.from_address == owner
        with patch.object(
            gnosis_transactions,
            '_query_and_save_internal_transactions_for_parent_hash',
            return_value=[],
        ):
            events, _ = get_decoded_events_of_transaction(
                evm_inquirer=gnosis_inquirer, tx_hash=tx_hash, transactions=gnosis_transactions,
                load_global_caches=load_global_caches,
            )
        topics = REMOVE_LIQUIDITY_EVENTS if is_exit else ADD_LIQUIDITY_EVENTS
        pool_log, = [
            log for log in receipt.logs if log.address == pool and log.topics[0] in topics
        ]
        lp_data = {'lp_operation': {
            'pool_address': pool,
            'lp_token': lp_token,
            'operation_id': f'log:{pool_log.log_index}',
            'operation_type': 'exit' if is_exit else 'join',
        }}
        gas, *legs = [
            event for event in events if event.event_subtype != HistoryEventSubType.APPROVE
        ]
        assert all(
            'lp_operation' not in (event.extra_data or {}) for event in events
            if event.event_subtype == HistoryEventSubType.APPROVE
        )
        assert (gas.event_type, gas.event_subtype, gas.counterparty, gas.asset) == (
            HistoryEventType.SPEND, HistoryEventSubType.FEE, CPT_GAS, A_XDAI,
        )
        assert gas.extra_data is None
        assert all(
            leg.tx_ref == tx_hash and leg.location == LOCATION_GNOSIS and
            leg.location_label == owner and leg.counterparty == CPT_CURVE and
            leg.extra_data == lp_data for leg in legs
        )
        decoded_lp_legs.extend(legs)
        share = legs.pop(0 if is_exit else -1)
        assert (share.asset.identifier, share.amount, share.address) == (
            lp_token, FVal(lp_amount), ZERO_ADDRESS,
        )
        assert (share.event_type, share.event_subtype) == (
            (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED) if is_exit else
            (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED)
        )
        shares.append(share.amount)
        assert [(leg.asset.identifier, leg.amount, leg.event_type, leg.event_subtype, leg.address)
                for leg in legs] == [
            (
                f'eip155:100/erc20:{coin}', FVal(amount),
                HistoryEventType.WITHDRAWAL if is_exit else HistoryEventType.DEPOSIT,
                HistoryEventSubType.REDEEM_WRAPPED if is_exit else HistoryEventSubType.DEPOSIT_FOR_WRAPPED,  # noqa: E501
                pool,
            ) for coin, amount in zip(coins, amounts, strict=True) if amount is not None
        ]

    assert shares[0] + shares[1] == shares[2]
    assert first_ts is not None and owner is not None

    # Pass decoded Curve legs (already persisted by get_decoded_events_of_transaction) through
    # LP profit processing and cost basis at fixed EUR 1/unit, excluding gas.
    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM history_events WHERE identifier IN ('
            'SELECT identifier FROM chain_events_info WHERE counterparty=?)',
            (CPT_GAS,),
        )
    for event_type, event_subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database=database,
            event_type=event_type,
            event_subtype=event_subtype,
            counterparty=CPT_CURVE,
            accounting_treatment=TxAccountingTreatment.SWAP,
        )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        taxable=True,
    )
    seed_ts = Timestamp(first_ts - 60)
    seed_events = [
        EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(seed_ts * 1000),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=Asset(f'eip155:100/erc20:{coin}'),
            amount=FVal(qty),
            location_label=owner,
        ) for coin, qty in zip(coins, ('100', '100.026235', '100'), strict=True)
    ]
    coin_assets = {Asset(f'eip155:100/erc20:{coin}') for coin in coins}
    timestamps = {seed_ts, *(Timestamp(ev.timestamp // 1000) for ev in decoded_lp_legs)}
    price_map = {(asset, ts): FVal(1) for asset in coin_assets for ts in timestamps}
    run_cost_basis(
        database=database,
        events=seed_events,
        method=CostBasisMethod.FIFO,
        main_currency=A_EUR,
        include_crypto2crypto=True,
        include_gas_costs=False,
        taxfree_after_period=-1,
        price_map=price_map,
    )

    historian = Mock(spec=PriceHistorian)
    historian.query_historical_price.return_value = Price(ONE)
    for lp_method in (
        LiquidityPoolProfitCalculationMethod.VALUE,
        LiquidityPoolProfitCalculationMethod.HYBRID,
    ):
        with database.user_write() as cursor:
            database.set_settings(
                cursor, ModifiableDBSettings(lp_profit_calculation_method=lp_method),
            )
        profit_result = process_liquidity_pool_profits(database, historian)
        assert profit_result.gaps == []
        profit_event, = profit_result.generated_events
        assert (profit_event.asset, profit_event.amount) == (
            A_EUR, FVal('0.200097216543448681'),
        )
        assert Bucket.from_event(profit_event) == []

    # Re-run cost basis with the generated LP profit event present: must NOT double-count!
    run_cost_basis(
        database=database,
        method=CostBasisMethod.FIFO,
        main_currency=A_EUR,
        include_crypto2crypto=True,
        taxfree_after_period=-1,
        price_map=price_map,
    )
    summary_2025 = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=Timestamp(1735689600)),
    )
    assert summary_2025['totals']['total_pnl'] == '0.200097216543448681'


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_curve_zap_payouts_survive_virtual_gauge(ethereum_transaction_decoder) -> None:
    decoder = ethereum_transaction_decoder.decoders['Curve']
    decoder.reload_data()
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    zap = string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359')
    pool = string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7')
    owner = bytes.fromhex(tx.from_address[2:]).rjust(32, bytes(1))
    unit = (10**18).to_bytes(32)
    removal = EvmTxReceiptLog(
        log_index=4, address=pool, data=unit * 2 + bytes(32),
        topics=[REMOVE_LIQUIDITY_3_ASSETS, bytes.fromhex(zap[2:]).rjust(32, bytes(1))],
    )
    burn = make_ethereum_event(
        index=0, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_CRV_3CRV,
        event_type=HistoryEventType.SPEND, address=zap,
    )
    payouts = [make_ethereum_event(
        index=i, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_DAI,
        event_type=HistoryEventType.RECEIVE, address=zap,
    ) for i in (1, 2, 3)]
    events = [burn, *payouts]
    decoder._decode_curve_remove_events(
        transaction=tx, tx_log=removal, all_logs=[removal], decoded_events=events,
        user_or_contract_address=zap,
    )
    assert payouts[2].extra_data is None
    assert burn.extra_data is not None and 'lp_operation' in burn.extra_data
    for payout in payouts[:2]:
        assert payout.extra_data == burn.extra_data
        assert payout.event_subtype == HistoryEventSubType.REDEEM_WRAPPED

    gauge = EvmTxReceiptLog(
        log_index=5, address=pool, topics=[WITHDRAW_TOPIC_V2, owner], data=unit,
    )
    wrong_direction = make_ethereum_event(
        index=6, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_DAI,
        event_type=HistoryEventType.SPEND, address=zap,
    )
    tagged_receive = payouts[2]
    tagged_receive.extra_data = burn.extra_data.copy()
    events = [burn, *payouts, wrong_direction]
    before = [event.serialize() for event in events]
    with patch.object(decoder, '_read_curve_asset', return_value=None):
        decoder._decode_gauge_events(DecoderContext(
            tx_log=gauge, transaction=tx, action_items=[],
            all_logs=[removal, gauge], decoded_events=events,
        ))
    assert [event.serialize() for event in events] == before


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
def test_curve_lending_zap_imbalance_removal_sets_payout_count(ethereum_transaction_decoder) -> None:  # noqa: E501
    """Multi-payout lending zap RemoveLiquidityImbalance tags payout_count so a missed transform is incomplete."""  # noqa: E501
    decoder = ethereum_transaction_decoder.decoders['Curve']
    decoder.reload_data()
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    zap = string_to_evm_address('0xA79828DF1850E8a3A3064576f380D90aECDD3359')
    pool = string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7')
    topic_imbalance_3 = next(topic for topic, count in REMOVE_LIQUIDITY_IMBALANCE.items() if count == 3)  # noqa: E501
    unit = (10**18).to_bytes(32)
    zap_topic = bytes.fromhex(zap[2:]).rjust(32, bytes(1))
    owner_topic = bytes.fromhex(tx.from_address[2:]).rjust(32, bytes(1))
    removal = EvmTxReceiptLog(
        log_index=4,
        address=pool,
        data=unit + unit + bytes(32) + bytes(32) * 3 + unit,
        topics=[topic_imbalance_3, zap_topic],
    )
    transfer_dai = EvmTxReceiptLog(
        log_index=5,
        address=A_DAI.resolve_to_evm_token().evm_address,
        data=(2 * 10**18).to_bytes(32),
        topics=[ERC20_OR_ERC721_TRANSFER, zap_topic, owner_topic],
    )
    transfer_usdc = EvmTxReceiptLog(
        log_index=6,
        address=A_USDC.resolve_to_evm_token().evm_address,
        data=(2 * 10**6).to_bytes(32),
        topics=[ERC20_OR_ERC721_TRANSFER, zap_topic, owner_topic],
    )
    burn = make_ethereum_event(
        index=0, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_CRV_3CRV,
        event_type=HistoryEventType.SPEND, address=zap,
    )
    output = decoder._decode_curve_remove_events(
        transaction=tx,
        tx_log=removal,
        all_logs=[removal, transfer_dai, transfer_usdc],
        decoded_events=[burn],
        user_or_contract_address=zap,
    )
    assert len(output.action_items) == 2
    assert burn.extra_data is not None
    assert burn.extra_data['lp_operation']['payout_count'] == 2

    # If only one of the two scheduled payout transforms produces a wallet event,
    # shared grouping must reject the partial exit as incomplete.
    single_payout = make_ethereum_event(
        index=1, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_DAI,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        address=zap,
        counterparty=CPT_CURVE,
    )
    single_payout.extra_data = burn.extra_data.copy()
    grouped = group_liquidity_pool_operations([burn, single_payout], set())
    assert grouped[0].is_complete is False
    assert grouped[0].missing_reason == 'missing_counterpart_leg'


@pytest.mark.parametrize('mismatch', [
    None, 'owner', 'amount', 'mint', 'pool', 'zap', 'next',
    'earlier_join', 'later_forward', 'payer', 'duplicate',
])
def test_relayed_curve_gauge_deposit(
        database,
        ethereum_transaction_decoder,
        ethereum_accounts,
        mismatch,
) -> None:
    """A relayer calls a wallet that deposits through the zap and receives the gauge tokens."""
    decoder = ethereum_transaction_decoder.decoders['Curve']
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    owner = ethereum_accounts[0]
    zap = ETHEREUM_DEPOSIT_AND_STAKE_ZAP
    pool = make_evm_address()
    gauge = get_or_create_evm_token(
        userdb=database, evm_address=make_evm_address(), chain_id=ChainID.ETHEREUM,
        symbol='gLP', name='Test gauge', decimals=18,
    )
    beneficiary = make_evm_address() if mismatch == 'owner' else owner
    events = [make_ethereum_event(
        index=i, tx_ref=tx.tx_hash, location_label=owner, asset=asset,
        event_type=HistoryEventType.SPEND, address=zap,
    ) for i, asset in enumerate((A_DAI, A_USDC))]
    logs: list[EvmTxReceiptLog] = []

    def emit(
            address: ChecksumEvmAddress,
            topic: bytes,
            accounts: tuple[ChecksumEvmAddress, ...],
            *amounts: int,
    ) -> EvmTxReceiptLog:
        logs.append(EvmTxReceiptLog(
            log_index=len(logs), address=address,
            topics=[topic, *(bytes.fromhex(a[2:]).rjust(32, b'\x00') for a in accounts)],
            data=b''.join(amount.to_bytes(32) for amount in amounts),
        ))
        return logs[-1]

    if mismatch in ('payer', 'duplicate'):
        for event, units in zip(events, (10**18, 10**6), strict=True):
            token = event.asset.resolve_to_evm_token().evm_address
            emit(token, ERC20_OR_ERC721_TRANSFER, (owner, zap), units)
        emit(pool, ADD_LIQUIDITY_2_ASSETS_OPTIMIZED, (zap,), 10**18, 10**6, 0, 10**18, 10**18)

    payer = make_evm_address() if mismatch == 'payer' else owner
    for event, units in zip(events, (10**18, 10**6), strict=True):
        token = event.asset.resolve_to_evm_token().evm_address
        emit(token, ERC20_OR_ERC721_TRANSFER, (payer, zap), units)
        if mismatch != 'later_forward':
            emit(token, ERC20_OR_ERC721_TRANSFER, (zap, pool), units)
    if mismatch == 'duplicate':
        events.extend(make_ethereum_event(
            index=i, tx_ref=tx.tx_hash, location_label=owner, asset=asset,
            event_type=HistoryEventType.SPEND, address=zap,
        ) for i, asset in enumerate((A_DAI, A_USDC), start=3))
    if mismatch == 'earlier_join':
        emit(pool, ADD_LIQUIDITY_2_ASSETS_OPTIMIZED, (zap,), 10**18, 10**6, 0, 10**18, 10**18)
    emit(pool, ERC20_OR_ERC721_TRANSFER, (ZERO_ADDRESS, zap), shares := 2 * 10**18)
    join = emit(pool, ADD_LIQUIDITY_2_ASSETS_OPTIMIZED, (zap,), 10**18, 10**6, 0, shares, 10**18)
    if mismatch == 'next':
        emit(pool, ADD_LIQUIDITY_2_ASSETS_OPTIMIZED, (zap,), 10**18, 10**6, 0, shares * 2, 10**18)
    emit(
        make_evm_address() if mismatch == 'pool' else pool, ERC20_OR_ERC721_TRANSFER,
        (make_evm_address() if mismatch == 'zap' else zap, gauge.evm_address), shares,
    )
    emit(gauge.evm_address, DEPOSIT_TOPIC_V2, (beneficiary,), shares + int(mismatch == 'amount'))
    emit(
        gauge.evm_address, ERC20_OR_ERC721_TRANSFER, (ZERO_ADDRESS, beneficiary),
        shares + int(mismatch == 'mint'),
    )
    if mismatch == 'later_forward':
        for event, units in zip(events, (10**18, 10**6), strict=True):
            token = event.asset.resolve_to_evm_token().evm_address
            emit(token, ERC20_OR_ERC721_TRANSFER, (zap, pool), units)
    with (
        patch.object(decoder, '_pool_lp_address', return_value=pool),
        patch(
            'rotkehlchen.chain.evm.decoding.curve.decoder.get_lp_and_gauge_token_addresses',
            return_value={pool, gauge.evm_address},
        ),
    ):
        result = decoder._decode_curve_deposit_events(
            transaction=tx, tx_log=join, all_logs=logs, decoded_events=events,
            user_or_contract_address=zap,
        )

    if mismatch is not None:
        assert result.action_items == []
        assert all(event.event_type == HistoryEventType.SPEND and event.extra_data is None for event in events)  # noqa: E501
        return

    action, = result.action_items
    assert (action.location_label, action.amount, action.asset) == (owner, FVal(2), gauge)
    assert action.to_event_subtype == HistoryEventSubType.RECEIVE_WRAPPED
    assert action.paired_events_data == (events, True)
    assert action.extra_data == {'lp_operation': {
        'pool_address': pool,
        'lp_token': gauge.identifier,
        'operation_type': 'join',
        'operation_id': f'log:{join.log_index}',
    }}
    for event in events:
        assert event.event_type == HistoryEventType.DEPOSIT
        assert event.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
        assert event.counterparty == CPT_CURVE
        assert event.extra_data == action.extra_data


@pytest.mark.parametrize('load_global_caches', [[CPT_CURVE]])
@pytest.mark.parametrize(('token', 'case', 'complete', 'deposits'), [
    (A_STETH, 'mixed', True, {A_ETH: FVal(2), A_STETH: ONE}),
    (A_STETH, 'eth_only', True, {A_ETH: FVal(2)}),
    (A_STETH, 'no_trace', False, {A_STETH: ONE}),
    (A_STETH, 'wrong_amount', False, {A_STETH: ONE}),
    (A_STETH, 'other_payer', False, {A_ETH: FVal(2)}),
    (A_CVX, 'mixed', True, {A_ETH: FVal(2), A_CVX: ONE}),
    (A_CVX, 'no_trace', False, {A_CVX: ONE}),
    (A_CVX, 'weth', True, {A_WETH: FVal(2), A_CVX: ONE}),
])
def test_relayed_curve_native_deposit(
        database,
        ethereum_transaction_decoder,
        ethereum_accounts,
        token,
        case,
        complete,
        deposits,
) -> None:
    """The CVX pool accepts ETH or WETH for the same slot. A real WETH transfer
    must win over an unrelated ETH spend of the same size.
    """
    zap = ETHEREUM_DEPOSIT_AND_STAKE_ZAP
    if token == A_CVX:
        pool = string_to_evm_address('0xB576491F1E6e5E62f1d8F26062Ee822B40B0E0d4')
        gauge = string_to_evm_address('0x7E1444BA99dcdFfE8fBdb42C02F0005D14f13BE1')
        lp = string_to_evm_address('0x3A283D9c08E8b55966afb64C515f5143cf907611')
    else:
        pool = string_to_evm_address('0xDC24316b9AE028F1497c275EB9192a3Ea0f67022')
        gauge = string_to_evm_address('0x182B723a58739a9c974cFDB385ceaDb237453c28')
        lp = string_to_evm_address('0x06325440D014e39736583c165C2963BA99fAf14E')
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        to_address=(owner := ethereum_accounts[0]), value=0,
    )
    with database.user_write() as cursor:
        (db := DBEvmTx(database)).add_transactions(cursor, [tx], relevant_address=owner)
        if case != 'no_trace':
            db.add_evm_internal_transactions(cursor, [EvmInternalTransaction(
                parent_tx_hash=tx.tx_hash, chain_id=ChainID.ETHEREUM, trace_id=0,
                from_address=owner, to_address=zap, gas=500000, gas_used=200000,
                value=(1 if case == 'wrong_amount' else 2) * 10**18,
            )], relevant_address=owner)

    logs: list[EvmTxReceiptLog] = []

    def emit(
            address: ChecksumEvmAddress,
            topic: bytes,
            accounts: tuple[ChecksumEvmAddress, ...],
            *amounts: int,
    ) -> None:
        logs.append(EvmTxReceiptLog(
            log_index=len(logs), address=address,
            topics=[topic, *(address_to_bytes32(a) for a in accounts)],
            data=b''.join((amount * 10**18).to_bytes(32) for amount in amounts),
        ))

    if case == 'weth':
        weth = A_WETH.resolve_to_evm_token().evm_address
        emit(weth, ERC20_OR_ERC721_TRANSFER, (owner, zap), 2)
        emit(weth, ERC20_OR_ERC721_TRANSFER, (zap, pool), 2)
    if (amount := int(case != 'eth_only')):
        address = token.resolve_to_evm_token().evm_address
        payer = make_evm_address() if case == 'other_payer' else owner
        emit(address, ERC20_OR_ERC721_TRANSFER, (payer, zap), amount)
        emit(address, ERC20_OR_ERC721_TRANSFER, (zap, pool), amount)
    emit(lp, ERC20_OR_ERC721_TRANSFER, (ZERO_ADDRESS, zap), shares := 2 + amount)
    if token == A_CVX:
        emit(pool, ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE, (zap,), 2, amount, 0, shares + 100)
    else:
        emit(pool, ADD_LIQUIDITY_2_ASSETS, (zap,), 2, amount, 0, 0, shares + 100, shares + 100)
    emit(lp, ERC20_OR_ERC721_TRANSFER, (zap, gauge), shares)
    emit(gauge, DEPOSIT_TOPIC_V2, (owner,), shares)
    emit(gauge, ERC20_OR_ERC721_TRANSFER, (ZERO_ADDRESS, owner), shares)
    events = ethereum_transaction_decoder.decode_transaction_without_persistence(
        transaction=tx, tx_receipt=EvmTxReceipt(
            tx_hash=tx.tx_hash, chain_id=tx.chain_id, contract_address=None,
            status=True, tx_type=2, logs=logs,
        ),
    )
    operation = group_liquidity_pool_operations(events, set())[len(events) - 1]
    assert operation.is_complete is complete
    assert operation.in_events == (events[-1],)
    assert events[-1].amount == shares
    assert len(operation.out_events) == len(deposits)
    assert {event.asset: event.amount for event in operation.out_events} == deposits
    if case == 'weth':
        assert events[0].asset == A_ETH
        assert events[0].event_type == HistoryEventType.SPEND
        assert events[0].event_subtype == HistoryEventSubType.NONE
