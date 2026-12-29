from collections import defaultdict
from copy import copy
from typing import TYPE_CHECKING, Final
from unittest.mock import Mock

import pytest
from eth_abi import encode as encode_abi
from eth_utils import keccak

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.arbitrum_one.modules.compound.v3.constants import (
    COMPOUND_BULKER_ADDRESS as ARBITRUM_BULKER_ADDRESS,
)
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.compound.v3.constants import COMPOUND_REWARDS_ADDRESS
from rotkehlchen.chain.evm.constants import WITHDRAW_TOPIC, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.compound.v3.constants import (
    COMPOUND_V3_SUPPLY,
    CPT_COMPOUND_V3,
)
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.optimism.modules.compound.v3.constants import (
    COMPOUND_BULKER_ADDRESS as OPTIMISM_BULKER_ADDRESS,
)
from rotkehlchen.chain.optimism.modules.compound.v3.decoder import Compoundv3Decoder
from rotkehlchen.chain.polygon_pos.modules.wmatic.constants import CPT_WMATIC
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import (
    A_COMP,
    A_ETH,
    A_OP,
    A_POL,
    A_USDC,
    A_WBTC,
    A_WETH,
    A_WETH_OPT,
    A_WPOL,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BASE,
    LOCATION_ETHEREUM,
    LOCATION_OPTIMISM,
    LOCATION_POLYGON_POS,
    LOCATION_SCROLL,
)
from rotkehlchen.tasks.historical_balances import (
    Bucket,
    BucketEffectRule,
    process_historical_balances,
)
from rotkehlchen.tests.unit.decoders.test_paraswap import A_BRIDGED_USDC
from rotkehlchen.tests.unit.decoders.test_zerox import A_BASE_USDC
from rotkehlchen.tests.unit.test_types import LEGACY_TESTS_INDEXER_ORDER
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import (
    ChainID,
    EventMetricKey,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.polygon_pos.node_inquirer import PolygonPOSInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.types import ChecksumEvmAddress


OPTIMISM_CWETH: Final = string_to_evm_address('0xE36A30D249f7761327fd973001A32010b521b6Fd')


def _optimism_decoder() -> Compoundv3Decoder:
    return Compoundv3Decoder(
        evm_inquirer=Mock(
            chain_id=ChainID.OPTIMISM, native_token=A_ETH, wrapped_native_token=A_WETH_OPT,
        ),
        base_tools=Mock(any_tracked=Mock(return_value=True)),
        msg_aggregator=Mock(),
    )


@pytest.mark.parametrize('supply', [True, False])
@pytest.mark.parametrize(('native', 'separate_wallet'), [
    (True, False), (False, False), (True, True),
])
@pytest.mark.parametrize('following', ['shares', 'another movement', 'independent transfer'])
def test_compound_v3_underlying_update(
        globaldb: GlobalDBHandler,
        supply: bool,
        native: bool,
        separate_wallet: bool,
        following: str,
) -> None:
    """A registered decoder must pick up a repaired market without restarting the app."""
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute(
            'DELETE FROM underlying_tokens_list WHERE parent_token_entry=?',
            (identifier := f'eip155:10/erc20:{OPTIMISM_CWETH}',),
        )
    AssetResolver.clean_memory_cache(identifier)
    decoder = _optimism_decoder()
    decode, token = decoder.addresses_to_decoders()[OPTIMISM_CWETH]
    account = address_to_bytes32(user := make_evm_address())
    wallet = make_evm_address() if separate_wallet else user
    participant = address_to_bytes32(OPTIMISM_BULKER_ADDRESS) if native else account
    zero = address_to_bytes32(ZERO_ADDRESS)
    movement = EvmTxReceiptLog(
        log_index=2, address=OPTIMISM_CWETH, data=(raw := (2 * 10**18).to_bytes(32)),
        topics=(
            [COMPOUND_V3_SUPPLY, participant, account] if supply else
            [WITHDRAW_TOPIC, account, participant]
        ),
    )
    shares = EvmTxReceiptLog(
        log_index=3, address=OPTIMISM_CWETH, data=raw,
        topics=[
            ERC20_OR_ERC721_TRANSFER, zero if supply else account, account if supply else zero,
        ],
    )
    event = EvmEvent(
        tx_ref=(tx_hash := make_evm_tx_hash()), sequence_index=4, timestamp=TimestampMS(1000),
        location=LOCATION_OPTIMISM, location_label=wallet,
        event_type=HistoryEventType.SPEND if supply else HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE, asset=A_ETH if native else A_WETH_OPT,
        amount=FVal(2), address=OPTIMISM_BULKER_ADDRESS if native else OPTIMISM_CWETH,
    )
    other_asset = copy(event)
    other_asset.sequence_index, other_asset.asset = 1, A_OP
    other_amount = copy(event)
    other_amount.sequence_index, other_amount.amount = 2, FVal(1)
    other_wallet = copy(event)
    other_wallet.sequence_index = 3
    other_wallet.location_label = user if separate_wallet else make_evm_address()
    # A previous operation minted or burned shares for the same wallet. A repayment or
    # borrow can also be followed by a separate deposit or redemption in this transaction.
    previous = copy(shares)
    previous.log_index = 1
    logs = [previous, movement]
    if following != 'shares':
        later = copy(movement)
        if following == 'independent transfer':
            # transferBase emits its own burn and mint without a Supply or Withdraw.
            later.topics = [ERC20_OR_ERC721_TRANSFER, address_to_bytes32(make_evm_address()), zero]
        later.log_index, shares.log_index = 3, 4
        logs.append(later)
    logs.append(shares)
    tx = Mock(tx_hash=tx_hash, to_address=OPTIMISM_CWETH)
    if native:
        tx.to_address = OPTIMISM_BULKER_ADDRESS
        tx.from_address = wallet if supply else user
        action = b'ACTION_SUPPLY_NATIVE_TOKEN' if supply else b'ACTION_WITHDRAW_NATIVE_TOKEN'
        args = encode_abi(
            ['address', 'address', 'uint256'],
            [OPTIMISM_CWETH, user if supply else wallet, 2 * 10**18],
        )
        tx.input_data = keccak(text='invoke(bytes32[],bytes[])')[:4] + encode_abi(
            ['bytes32[]', 'bytes[]'], [[action], [args]],
        )
    context = DecoderContext(
        tx_log=movement, transaction=tx,
        decoded_events=[other_asset, other_amount, other_wallet, event], action_items=[],
        all_logs=logs,
    )
    assert not decode(context, token).action_items
    assert all(
        item.event_subtype == HistoryEventSubType.NONE for item in context.decoded_events
    )

    with globaldb.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT INTO underlying_tokens_list(identifier, weight, parent_token_entry) '
            'VALUES (?, ?, ?)', (A_WETH_OPT.identifier, '1.0', identifier),
        )
    AssetResolver.clean_memory_cache(identifier)
    result = decode(context, token)
    assert all(
        unrelated.event_subtype == HistoryEventSubType.NONE
        for unrelated in (other_asset, other_amount, other_wallet)
    )
    if following != 'shares':
        assert not result.action_items
        assert event.event_subtype == (
            HistoryEventSubType.PAYBACK_DEBT if supply else HistoryEventSubType.GENERATE_DEBT
        )
        assert event.extra_data == ({'borrower': user} if separate_wallet else None)
        return

    action, = result.action_items
    assert action.asset == token
    assert action.match_log_index == shares.log_index
    assert action.to_event_subtype == (
        HistoryEventSubType.RECEIVE_WRAPPED if supply else HistoryEventSubType.RETURN_WRAPPED
    )
    assert event.event_type == (
        HistoryEventType.DEPOSIT if supply else HistoryEventType.WITHDRAWAL
    )
    assert event.event_subtype == (
        HistoryEventSubType.DEPOSIT_FOR_WRAPPED if supply else HistoryEventSubType.REDEEM_WRAPPED
    )


def test_compound_v3_bulker_payouts(database: DBHandler) -> None:
    """A WETH withdrawal to the bulker between two ETH payouts must not claim either
    payout or an equal refund to the caller.
    """
    decode, token = _optimism_decoder().addresses_to_decoders()[OPTIMISM_CWETH]
    native_types = ['address', 'address', 'uint256']
    caller, first, second = make_evm_address(), make_evm_address(), make_evm_address()
    tx = Mock(
        tx_hash=make_evm_tx_hash(), from_address=caller, to_address=OPTIMISM_BULKER_ADDRESS,
        input_data=keccak(text='invoke(bytes32[],bytes[])')[:4] + encode_abi(
            ['bytes32[]', 'bytes[]'], [
                [
                    b'ACTION_WITHDRAW_NATIVE_TOKEN',
                    b'ACTION_WITHDRAW_ASSET',
                    b'ACTION_WITHDRAW_NATIVE_TOKEN',
                ],
                [
                    encode_abi(native_types, [OPTIMISM_CWETH, first, 10**18]),
                    encode_abi(['address', 'address', 'address', 'uint256'], [
                        OPTIMISM_CWETH, OPTIMISM_BULKER_ADDRESS,
                        A_WETH_OPT.resolve_to_evm_token().evm_address, 10**18,
                    ]),
                    encode_abi(native_types, [OPTIMISM_CWETH, second, 10**18]),
                ],
            ],
        ),
    )
    logs = [EvmTxReceiptLog(
        log_index=index, address=OPTIMISM_CWETH, data=(10**18).to_bytes(32),
        topics=[
            WITHDRAW_TOPIC,
            address_to_bytes32(caller),
            address_to_bytes32(OPTIMISM_BULKER_ADDRESS),
        ],
    ) for index in (1, 4, 6)]
    events = [make_evm_event(
        timestamp=Timestamp(1), tx_ref=tx.tx_hash, sequence_index=index,
        event_type=HistoryEventType.RECEIVE, location=LOCATION_OPTIMISM,
        location_label=wallet, address=OPTIMISM_BULKER_ADDRESS,
    ) for index, wallet in enumerate((first, second, caller))]
    for index, entry in enumerate(logs):
        decode(DecoderContext(
            tx_log=entry, transaction=tx, decoded_events=events, action_items=[], all_logs=logs,
        ), token)
        assert events[0].event_subtype == HistoryEventSubType.GENERATE_DEBT
        assert events[0].counterparty == CPT_COMPOUND_V3
        assert events[1].event_subtype == (
            HistoryEventSubType.GENERATE_DEBT if index == 2 else HistoryEventSubType.NONE
        )
        assert events[1].counterparty == (CPT_COMPOUND_V3 if index == 2 else None)
        assert events[-1].event_subtype == HistoryEventSubType.NONE

    settlement = make_evm_event(
        timestamp=Timestamp(86400), event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT, location=LOCATION_OPTIMISM,
        location_label=caller, asset=A_WETH_OPT, amount='2', counterparty=CPT_COMPOUND_V3,
    )
    settlement.extra_data = {'is_liquidation': True}
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [*events, settlement])
    assert process_historical_balances(database, database.msg_aggregator)
    history = HistoricalBalancesManager(database).get_historical_netvalue(
        Timestamp(0), Timestamp(86400), changes_only=True,
    )
    assert history.processing_stops == 0
    assert history.debts == {0: {'ETH': 2}, 86400: {'ETH': 0}}


@pytest.mark.parametrize('case', [
    'no topics', 'missing owner', 'extra topic', 'bad padding', 'short amount',
    'zero shares', 'short shares', 'bad mint', 'multiple tokens', 'partial weight',
])
def test_compound_v3_invalid_base_evidence(globaldb: GlobalDBHandler, case: str) -> None:
    """Incomplete movement or market data must not change an ordinary transfer."""
    decoder = _optimism_decoder()
    decode, token = decoder.addresses_to_decoders()[OPTIMISM_CWETH]
    if case in ('multiple tokens', 'partial weight'):
        with globaldb.conn.write_ctx() as cursor:
            cursor.execute(
                "UPDATE underlying_tokens_list SET weight='0.5' WHERE parent_token_entry=?",
                (token.identifier,),
            )
            if case == 'multiple tokens':
                cursor.execute(
                    'INSERT INTO underlying_tokens_list(identifier, weight, parent_token_entry) '
                    "VALUES (?, '0.5', ?)", (A_OP.identifier, token.identifier),
                )
        AssetResolver.clean_memory_cache(token.identifier)

    account = address_to_bytes32(user := make_evm_address())
    movement = EvmTxReceiptLog(
        log_index=1, address=OPTIMISM_CWETH, data=(raw := (2 * 10**18).to_bytes(32)),
        topics=[COMPOUND_V3_SUPPLY, account, account],
    )
    shares = EvmTxReceiptLog(
        log_index=2, address=OPTIMISM_CWETH, data=raw,
        topics=[ERC20_OR_ERC721_TRANSFER, bytes(32), account],
    )
    if case == 'no topics':
        movement.topics.clear()
    elif case == 'missing owner':
        movement.topics.pop()
    elif case == 'extra topic':
        movement.topics.append(bytes(32))
    elif case == 'bad padding':
        movement.topics[1] = b'\x01' + account[1:]
    elif case == 'short amount':
        movement.data = raw[1:]
    elif case == 'zero shares':
        shares.data = bytes(32)
    elif case == 'short shares':
        shares.data = raw[1:]
    elif case == 'bad mint':
        shares.topics[1] = b'\x01' + bytes(31)

    event = EvmEvent(
        tx_ref=(tx_hash := make_evm_tx_hash()), sequence_index=1, timestamp=TimestampMS(1000),
        location=LOCATION_OPTIMISM, location_label=user,
        event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.NONE,
        asset=A_WETH_OPT, amount=FVal(2), address=OPTIMISM_CWETH,
    )
    result = decode(DecoderContext(
        tx_log=movement, transaction=Mock(tx_hash=tx_hash), decoded_events=[event],
        action_items=[], all_logs=[movement, shares],
    ), token)
    assert not result.action_items
    assert event.event_type == HistoryEventType.SPEND
    assert event.event_subtype == HistoryEventSubType.NONE
    assert event.counterparty is None


def _bucket_balance_changes(events: list[EvmEvent]) -> dict[tuple[str | None, str], FVal]:
    """Net (protocol, asset) balance changes of the given events, skipping the gas fee."""
    bucket_balances: defaultdict[Bucket, FVal] = defaultdict(lambda: ZERO)
    for event in events:
        if event.counterparty == CPT_GAS:
            continue
        for bucket, direction in Bucket.from_event(event):
            bucket_balances[bucket] += event.amount if direction == EventDirection.IN else -event.amount  # noqa: E501

    return {(bucket.protocol, bucket.asset): amount for bucket, amount in bucket_balances.items()}


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x373aDc79FF63d5076D0685cA35031339d4E0Da82']])
def test_compound_v3_claim_comp(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts,
) -> None:
    """Test that claiming comp reward for v3 works fine"""
    tx_hash = deserialize_evm_tx_hash('0x89b189f36989aba504c77e686cb52691fdb147873f72ef9c64c31f39bf355fc8')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1700653367000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.002927949668742244'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=199,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_COMP,
            amount=FVal(amount_str := '2.368215'),
            location_label=user_address,
            notes=f'Collect {amount_str} COMP from compound',
            counterparty=CPT_COMPOUND_V3,
            address=COMPOUND_REWARDS_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xc1f8d0c485eC00B9A3A54c3B9BbeB5D7a2B4265a']])
def test_compound_v3_supply(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xcac67d0ca139b9418673f04dcc18fe7805b1242566489bf2e9c99a2fea4ee01c')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, supply_amount, position_amount = '0.003305489949685846', '15000', '14999.999998'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1712239823000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_USDC,
            amount=FVal(supply_amount),
            location_label=ethereum_accounts[0],
            notes=f'Deposit {supply_amount} USDC into Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset('eip155:1/erc20:0xc3d688B66703497DAA19211EEdff47f25384cdc3'),  # cUSDCv3
            amount=FVal(position_amount),
            location_label=ethereum_accounts[0],
            notes=f'Receive {position_amount} cUSDCv3 from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=ZERO_ADDRESS,
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xD7ca0E0238E3fDAB2a33646348207AB945d55df7']])
def test_compound_v3_withdraw(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xd8ba70d3e993cae4b89a68d5b991d0a85dd9888c0e6a07814c9ddd2ff4ba93d2')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, withdraw_amount = '0.002760840922152728', '8158.266856'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1712239703000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset('eip155:1/erc20:0xc3d688B66703497DAA19211EEdff47f25384cdc3'),  # cUSDCv3
            amount=FVal(withdraw_amount),
            location_label=ethereum_accounts[0],
            notes=f'Return {withdraw_amount} cUSDCv3 to Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_USDC,
            amount=FVal(withdraw_amount),
            location_label=ethereum_accounts[0],
            notes=f'Withdraw {withdraw_amount} USDC from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3'),
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x274B56e812b7951B737e450a22e849860C8adA11']])
def test_compound_v3_withdraw_collateral(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x70aca19e6ac5285a586ad9e6a6d38bb4e4a682386901e987c7f7a30ea8c2431c')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, collateral_amount = '0.003503372063979697', '30'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1712235011000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            asset=A_WBTC,
            amount=FVal(collateral_amount),
            location_label=ethereum_accounts[0],
            notes=f'Withdraw {collateral_amount} WBTC from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_WBTC,
            amount=ZERO,
            location_label=ethereum_accounts[0],
            notes=f'Disable {collateral_amount} WBTC as collateral on Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3'),
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x048C013be418178cBf35Fc7102d80298506e82E8']])
def test_compound_v3_deposit_collateral(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x2e362252c9c96669eb0801cd431d6b36bdea63968e5781d33ea58efc528ac205')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, collateral_amount = '0.00267689111806624', '15'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1712238731000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=A_WBTC,
            amount=FVal(collateral_amount),
            location_label=ethereum_accounts[0],
            notes=f'Deposit {collateral_amount} WBTC into Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_WBTC,
            amount=ZERO,
            location_label=ethereum_accounts[0],
            notes=f'Enable {collateral_amount} WBTC as collateral on Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3'),
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('polygon_pos_accounts', [['0xD350663eB2615FF8aDa1Db2A2c810129003142f1']])
def test_polygon_pos_withdraw(polygon_pos_inquirer, polygon_pos_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=polygon_pos_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xb747e7075a5f4d1b4b60da150da7fb0bce7759e36d2753fed47f0f6ecbda780c')),  # noqa: E501
    )
    gas_fees, withdraw_amount, return_amount = '0.025730978971038568', '417.093804', '417.093805'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1712676523000)),
            location=LOCATION_POLYGON_POS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_POL,
            amount=FVal(gas_fees),
            location_label=polygon_pos_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_POLYGON_POS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset('eip155:137/erc20:0xF25212E676D1F7F89Cd72fFEe66158f541246445'),  # cUSDCv3
            amount=FVal(return_amount),
            location_label=polygon_pos_accounts[0],
            notes=f'Return {return_amount} cUSDCv3 to Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_POLYGON_POS,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset('eip155:137/erc20:0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174'),  # USDC.e,
            amount=FVal(withdraw_amount),
            location_label=polygon_pos_accounts[0],
            notes=f'Withdraw {withdraw_amount} USDC from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xF25212E676D1F7F89Cd72fFEe66158f541246445'),
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xb453dE1360cEcf95bD9717CB9DEB6Fb961b7010D']])
def test_arbitrum_one_borrow(arbitrum_one_inquirer, arbitrum_one_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xaabe8666d515f5fa97cf31a5ac43c3f56af062ff3a077ef79dbc2480b33b7802')),  # noqa: E501
    )
    gas_fees, borrow_amount = '0.0000019956', '600'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1714561431000)),
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=arbitrum_one_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT,
            asset=A_BRIDGED_USDC,
            amount=FVal(borrow_amount),
            location_label=arbitrum_one_accounts[0],
            notes=f'Borrow {borrow_amount} USDC.e from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xA5EDBDD9646f8dFF606d7448e414884C7d905dCA'),
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0xBD1eefb658C2B80c297493A0D4298B16941eff85']])
def test_base_repay(base_inquirer, base_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=base_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x455761ce3e1076eb03a3af1a90b935b42a703336e08aacf218afe76102d8d171')),  # noqa: E501
    )
    gas_fees, repay_amount = '0.00000528542843901', '100.000919'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1714564377000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=base_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=230,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_BASE_USDC,
            amount=FVal(repay_amount),
            location_label=base_accounts[0],
            notes=f'Repay {repay_amount} USDC on Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xb125E6687d4313864e53df431d5425969c15Eb2F'),
        ),
    ]


@pytest.mark.vcr(allow_playback_repeats=True, filter_query_parameters=['apikey'])
@pytest.mark.parametrize('scroll_accounts', [['0xe53Ca0bB4E6F22514Aa1c1ABFd9634d52A808546']])
def test_scroll_withdraw(scroll_inquirer, scroll_accounts, allow_scroll_etherscan):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=scroll_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x0ec09157328bba439e276c83a2c3364c390d430b5bc0bddf3169d475b6fbfdee')),  # noqa: E501
    )
    gas_fees, withdraw_amount = '0.000179933419363529', '5001.003801'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1712739257000)),
            location=LOCATION_SCROLL,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=scroll_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_SCROLL,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset('eip155:534352/erc20:0xB2f97c1Bd3bf02f5e74d13f02E3e26F93D77CE44'),  # cUSDCv3  # noqa: E501
            amount=FVal(withdraw_amount),
            location_label=scroll_accounts[0],
            notes=f'Return {withdraw_amount} cUSDCv3 to Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_SCROLL,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset('eip155:534352/erc20:0x06eFdBFf2a14a7c8E15944D1F4A48F9F95F663A4'),  # USDC
            amount=FVal(withdraw_amount),
            location_label=scroll_accounts[0],
            notes=f'Withdraw {withdraw_amount} USDC from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=string_to_evm_address('0xB2f97c1Bd3bf02f5e74d13f02E3e26F93D77CE44'),
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0xBf02910A77281F3c279ee45dA17c3BE8163b108f']])
def test_optimism_supply_eth_with_wrapping(optimism_inquirer, optimism_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x6b4320c7965cfeb3263cdeb13469e49881ae66c2cfef68c94af1c210d7da8be7')),  # noqa: E501
    )
    user, timestamp, gas_fees, deposit_amount, withdraw_amount = optimism_accounts[0], TimestampMS(1739077677000), '0.00000002224085855', '0.025', '0.024999999999999999'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=user,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_ETH,
            amount=FVal(deposit_amount),
            location_label=user,
            notes=f'Deposit {deposit_amount} ETH into Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=OPTIMISM_BULKER_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset('eip155:10/erc20:0xE36A30D249f7761327fd973001A32010b521b6Fd'),  # cWETHv3
            amount=FVal(withdraw_amount),
            location_label=user,
            notes=f'Receive {withdraw_amount} cWETHv3 from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=ZERO_ADDRESS,
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xd3c41C883A0B04c9d4f5b6002693d436AB87F67A']])
def test_arbitrum_one_withdraw_eth_with_unwrapping(arbitrum_one_inquirer, arbitrum_one_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xd12c93b2dfc8009b345549dcf14258300d04d78850960334c816f343770ab63a')),  # noqa: E501
    )
    user, timestamp, gas_fees, amount = arbitrum_one_accounts[0], TimestampMS(1739094648000), '0.00000128289', '0.409005868637616281'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=user,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset('eip155:42161/erc20:0x6f7D514bbD4aFf3BcD1140B7344b32f063dEe486'),  # cWETHv3  # noqa: E501
            amount=FVal(amount),
            location_label=user,
            notes=f'Return {amount} cWETHv3 to Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_ETH,
            amount=FVal(amount),
            location_label=user,
            notes=f'Withdraw {amount} ETH from Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=ARBITRUM_BULKER_ADDRESS,
        )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xD413dCf1b80E10a8Ba7Cab329DA7545cCc827319']])
def test_deposit_native_eth(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Check the virtual wrap and WETH deposit preserve wallet and protocol balances."""
    tx_hash = deserialize_evm_tx_hash('0xde4dcd5588a4f2e2c3a6f24b5386cf289aad5f3b7a3f99d5411ca815dccc9fa3')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1761848615000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000082791232942678'),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_ETH,
        amount=FVal(deposit_amount := '0.01'),
        location_label=user_address,
        notes=f'Wrap {deposit_amount} ETH in WETH',
        counterparty=CPT_WETH,
        address=A_WETH.resolve_to_evm_token().evm_address,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=A_WETH,
        amount=FVal(deposit_amount),
        location_label=user_address,
        notes=f'Receive {deposit_amount} WETH',
        counterparty=CPT_WETH,
        address=A_WETH.resolve_to_evm_token().evm_address,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        asset=A_WETH,
        amount=FVal(deposit_amount),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} WETH into Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=(compound_contract := string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3')),  # noqa: E501
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_WETH,
        amount=ZERO,
        location_label=user_address,
        notes=f'Enable {deposit_amount} WETH as collateral on Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=compound_contract,
    )]
    assert _bucket_balance_changes(events) == {
        (None, A_ETH.identifier): -FVal(deposit_amount),
        (None, A_WETH.identifier): ZERO,
        (CPT_COMPOUND_V3, A_WETH.identifier): FVal(deposit_amount),
    }


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x89bE8F2DA700ce27C7e1C4D06813E76a4172e352']])
def test_withdraw_native_eth_collateral(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Check the WETH collateral withdrawal is followed by the bulker's virtual unwrap to ETH."""
    tx_hash = deserialize_evm_tx_hash('0x555cf9181d07feba55c76442755cb4ddc2ad899929261e9c3459c82653d79797')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1794357815000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000319212794180184'),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
        asset=A_WETH,
        amount=FVal(withdraw_amount := '10'),
        location_label=user_address,
        notes=f'Withdraw {withdraw_amount} WETH from Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=(compound_contract := string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3')),  # noqa: E501
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_WETH,
        amount=ZERO,
        location_label=user_address,
        notes=f'Disable {withdraw_amount} WETH as collateral on Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=compound_contract,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        asset=A_WETH,
        amount=FVal(withdraw_amount),
        location_label=user_address,
        notes=f'Unwrap {withdraw_amount} WETH',
        counterparty=CPT_WETH,
        address=(weth_address := A_WETH.resolve_to_evm_token().evm_address),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=A_ETH,
        amount=FVal(withdraw_amount),
        location_label=user_address,
        notes=f'Receive {withdraw_amount} ETH',
        counterparty=CPT_WETH,
        address=weth_address,
    )]
    assert _bucket_balance_changes(events) == {
        (None, A_ETH.identifier): FVal(withdraw_amount),
        (None, A_WETH.identifier): ZERO,
        (CPT_COMPOUND_V3, A_WETH.identifier): -FVal(withdraw_amount),
    }


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('polygon_pos_accounts', [['0xb7696dCa94A198b4E3A10Fb37C37101f02D42613']])
def test_polygon_pos_deposit_native_pol_collateral(
        polygon_pos_inquirer: PolygonPOSInquirer,
        polygon_pos_accounts: list[ChecksumEvmAddress],
) -> None:
    """Check the bulker's virtual POL wrap is attributed to WPOL, not WETH, on Polygon."""
    tx_hash = deserialize_evm_tx_hash('0x404c015cb97d517c330f659d2ab4a17fc8dc62eac62bd16e7ed667b057f3c85f')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=polygon_pos_inquirer, tx_hash=tx_hash)  # noqa: E501
    wpol_symbol = A_WPOL.resolve_to_evm_token().symbol
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1745309532000)),
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_POL,
        amount=FVal('0.003183357564408736'),
        location_label=(user_address := polygon_pos_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_POL,
        amount=FVal(deposit_amount := '5'),
        location_label=user_address,
        notes=f'Wrap {deposit_amount} POL in {wpol_symbol}',
        counterparty=CPT_WMATIC,
        address=(wpol_address := A_WPOL.resolve_to_evm_token().evm_address),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=A_WPOL,
        amount=FVal(deposit_amount),
        location_label=user_address,
        notes=f'Receive {deposit_amount} {wpol_symbol}',
        counterparty=CPT_WMATIC,
        address=wpol_address,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        asset=A_WPOL,
        amount=FVal(deposit_amount),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} {wpol_symbol} into Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=(compound_contract := string_to_evm_address('0xF25212E676D1F7F89Cd72fFEe66158f541246445')),  # noqa: E501
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_WPOL,
        amount=ZERO,
        location_label=user_address,
        notes=f'Enable {deposit_amount} {wpol_symbol} as collateral on Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=compound_contract,
    )]
    assert _bucket_balance_changes(events) == {
        (None, A_POL.identifier): -FVal(deposit_amount),
        (None, A_WPOL.identifier): ZERO,
        (CPT_COMPOUND_V3, A_WPOL.identifier): FVal(deposit_amount),
    }


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x31B44B57d6F32798B03702Dc200A96072b5Ab507']])
def test_compound_v3_liquidation(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that a liquidation of a tracked borrower triggered by a third party (absorb)
    decodes the collateral loss, the protocol-settled debt as SPEND/PAYBACK_DEBT with
    extra_data={'is_liquidation': True}, and the surplus received, while keeping wallet USDC
    balance continuity intact even when the borrowed USDC has already been spent before the
    liquidation.

    The seized 50 WETH were supplied as native ETH through the bulker. Both transactions are
    decoded in the same batch, so the deposit is not yet committed to the DB when the
    liquidation is decoded. The wallet funding, borrow, pre-liquidation spend of the borrowed
    USDC, and a post-liquidation USDC receive are seeded."""
    comet = string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3')
    liquidation_ts = TimestampMS(1744007795000)
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts,
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=asset,
                amount=FVal(amount),
                location_label=(user_address := ethereum_accounts[0]),
                counterparty=counterparty,
                address=comet,
            ) for ts, event_type, event_subtype, asset, amount, counterparty in (
                (TimestampMS(1000), HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_ETH, '51', None),  # noqa: E501
                (TimestampMS(1001), HistoryEventType.RECEIVE, HistoryEventSubType.GENERATE_DEBT, A_USDC, '66336.36794', CPT_COMPOUND_V3),  # noqa: E501
                (TimestampMS(1002), HistoryEventType.SPEND, HistoryEventSubType.NONE, A_USDC, '66336.36794', None),  # noqa: E501
                (TimestampMS(liquidation_ts + 1000), HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_USDC, '250', None),  # noqa: E501
            )],
        )

    supply_tx_hash = deserialize_evm_tx_hash('0x7e408bda46de590bf319430e1c6e5ba4c1d3724fc95e0483f6f2029214ca037a')  # noqa: E501
    tx_hash = deserialize_evm_tx_hash('0xb0d6b75fdfbbcb34426532b96b41d256f998942ff039a25152ccfdceb9fe5c2c')  # noqa: E501
    decoded_events = ethereum_transaction_decoder.decode_and_get_transaction_hashes(
        ignore_cache=True,
        tx_hashes=[supply_tx_hash, tx_hash],
    )
    assert [  # the bulker wraps the native ETH and supplies the WETH as collateral
        (event.event_type, event.event_subtype, event.asset, event.amount)
        for event in decoded_events
        if event.tx_ref == supply_tx_hash and event.event_type == HistoryEventType.DEPOSIT
    ] == [
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_ETH, FVal(50)),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL, A_WETH, FVal(50)),
    ]
    assert (liquidation_events := [event for event in decoded_events if event.tx_ref == tx_hash]) == [  # noqa: E501
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=218,
            timestamp=(timestamp := liquidation_ts),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=(c_usdc_v3 := Asset('eip155:1/erc20:0xc3d688B66703497DAA19211EEdff47f25384cdc3')),  # noqa: E501
            amount=FVal('3988.386646'),
            location_label=user_address,
            notes='Receive 3988.386646 cUSDCv3 from a Compound v3 liquidation',
            counterparty=CPT_COMPOUND_V3,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=230,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.LOSS,
            event_subtype=HistoryEventSubType.LIQUIDATE,
            asset=A_WETH,
            amount=FVal(50),
            location_label=user_address,
            notes='Lost 50 WETH in a Compound v3 forced liquidation',
            counterparty=CPT_COMPOUND_V3,
            address=comet,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=231,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_USDC,
            amount=FVal('66336.36794'),
            location_label=user_address,
            notes='Repay 66336.36794 USDC in a Compound v3 liquidation',
            counterparty=CPT_COMPOUND_V3,
            address=comet,
            extra_data={'is_liquidation': True},
        ),
    ]
    assert Bucket.effects_with_rule(liquidation_events[2]) == (
        BucketEffectRule.IGNORED_PROTOCOL_DEBT_SETTLEMENT,
        [],
    )

    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert {(row[0], row[1]): FVal(row[2]) for row in cursor.execute(
            'SELECT protocol, asset, metric_value, MAX(sort_key) FROM event_metrics '
            'WHERE metric_key = ? GROUP BY location, location_label, protocol, asset',
            (EventMetricKey.BALANCE.serialize(),),
        )} == {
            (None, A_ETH.identifier): FVal('0.99550293491099844'),  # 51 - 50 supplied - gas
            (None, A_WETH.identifier): ZERO,  # wrapped for the supply
            (None, c_usdc_v3.identifier): FVal('3988.386646'),
            (None, A_USDC.identifier): FVal('250'),  # liquidation did not debit wallet USDC
            (CPT_COMPOUND_V3, A_WETH.identifier): ZERO,
        }
        assert cursor.execute('SELECT COUNT(*) FROM data_issues').fetchone()[0] == 0


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xFF0D69776991607a34bDe5a4Ec44dD7E901E3bB9']])
def test_compound_v3_liquidation_without_surplus(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Real on-chain AbsorbDebt without a following cToken surplus mint records the full
    basePaidOut as SPEND/PAYBACK_DEBT with extra_data={'is_liquidation': True}, without debiting
    wallet USDC or creating a surplus event."""
    borrower = ethereum_accounts[0]
    comet = string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3')
    liquidation_ts = TimestampMS(1692309167000)
    tx_hash = deserialize_evm_tx_hash('0x8085e8167756c36da2e49d313b16c6013b6f6a9a6eaa918cd3b88adad9e3f578')  # noqa: E501

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts,
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=asset,
                amount=FVal(amount),
                location_label=borrower,
                counterparty=counterparty,
                address=comet,
            ) for ts, event_type, event_subtype, asset, amount, counterparty in (
                (TimestampMS(liquidation_ts - 4000), HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_WETH, '0.26', None),  # noqa: E501
                (TimestampMS(liquidation_ts - 3000), HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL, A_WETH, '0.26', CPT_COMPOUND_V3),  # noqa: E501
                (TimestampMS(liquidation_ts - 2000), HistoryEventType.RECEIVE, HistoryEventSubType.GENERATE_DEBT, A_USDC, '402.507916', CPT_COMPOUND_V3),  # noqa: E501
                (TimestampMS(liquidation_ts - 1000), HistoryEventType.SPEND, HistoryEventSubType.NONE, A_USDC, '402.507916', None),  # noqa: E501
                (TimestampMS(liquidation_ts + 1000), HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_USDC, '300', None),  # noqa: E501
            )],
        )

    events = ethereum_transaction_decoder.decode_and_get_transaction_hashes(
        ignore_cache=True,
        tx_hashes=[tx_hash],
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=16,
            timestamp=liquidation_ts,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.LOSS,
            event_subtype=HistoryEventSubType.LIQUIDATE,
            asset=A_WETH,
            amount=FVal('0.26'),
            location_label=borrower,
            notes='Lost 0.26 WETH in a Compound v3 forced liquidation',
            counterparty=CPT_COMPOUND_V3,
            address=comet,
        ),
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=17,
            timestamp=liquidation_ts,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_USDC,
            amount=FVal('402.507916'),
            location_label=borrower,
            notes='Repay 402.507916 USDC in a Compound v3 liquidation',
            counterparty=CPT_COMPOUND_V3,
            address=comet,
            extra_data={'is_liquidation': True},
        ),
    ]
    assert Bucket.effects_with_rule(events[1]) == (
        BucketEffectRule.IGNORED_PROTOCOL_DEBT_SETTLEMENT,
        [],
    )

    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert {(row[0], row[1]): FVal(row[2]) for row in cursor.execute(
            'SELECT protocol, asset, metric_value, MAX(sort_key) FROM event_metrics '
            'WHERE metric_key = ? GROUP BY location, location_label, protocol, asset',
            (EventMetricKey.BALANCE.serialize(),),
        )} == {
            (None, A_WETH.identifier): ZERO,
            (CPT_COMPOUND_V3, A_WETH.identifier): ZERO,
            (None, A_USDC.identifier): FVal('300'),
        }
        assert cursor.execute('SELECT COUNT(*) FROM data_issues').fetchone()[0] == 0


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x8853E43C94D3848Af2062D6F4b3fC237A6D8201a']])
def test_compound_v3_ordinary_repay_debits_wallet_balance(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """A real on-chain wallet-funded Compound v3 USDC repayment still decodes as
    SPEND/PAYBACK_DEBT and debits the borrower's wallet USDC bucket."""
    borrower = ethereum_accounts[0]
    comet = string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3')
    repay_ts = TimestampMS(1743823847000)
    tx_hash = deserialize_evm_tx_hash('0x01dcbf8370b8001f9cc2c9cf9c0253425347537ce7a6ef4407fa39a9263f34c0')  # noqa: E501

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=event_subtype,
                asset=asset,
                amount=FVal(amount),
                location_label=borrower,
                counterparty=counterparty,
                address=comet,
            ) for ts, event_subtype, asset, amount, counterparty in (
                (TimestampMS(repay_ts - 2000), HistoryEventSubType.NONE, A_ETH, '1', None),
                (TimestampMS(repay_ts - 1000), HistoryEventSubType.GENERATE_DEBT, A_USDC, '250', CPT_COMPOUND_V3),  # noqa: E501
            )],
        )

    events = ethereum_transaction_decoder.decode_and_get_transaction_hashes(
        ignore_cache=True,
        tx_hashes=[tx_hash],
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=repay_ts,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000089412860562624'),
            location_label=borrower,
            counterparty=CPT_GAS,
        ),
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=202,
            timestamp=repay_ts,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_USDC,
            amount=FVal('103.89'),
            location_label=borrower,
            notes='Repay 103.89 USDC on Compound v3',
            counterparty=CPT_COMPOUND_V3,
            address=comet,
        ),
    ]
    assert events[1].extra_data is None
    rule, effects = Bucket.effects_with_rule(events[1])
    assert rule == BucketEffectRule.WALLET
    assert effects == [(
        Bucket(
            location=LOCATION_ETHEREUM,
            location_label=borrower,
            protocol=None,
            asset=A_USDC.identifier,
        ),
        EventDirection.OUT,
    )]

    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert {(row[0], row[1]): FVal(row[2]) for row in cursor.execute(
            'SELECT protocol, asset, metric_value, MAX(sort_key) FROM event_metrics '
            'WHERE metric_key = ? GROUP BY location, location_label, protocol, asset',
            (EventMetricKey.BALANCE.serialize(),),
        )} == {
            (None, A_ETH.identifier): FVal('0.999910587139437376'),
            (None, A_USDC.identifier): FVal('146.11'),
        }
        assert cursor.execute('SELECT COUNT(*) FROM data_issues').fetchone()[0] == 0


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('polygon_pos_accounts', [['0xb7696dCa94A198b4E3A10Fb37C37101f02D42613']])
def test_polygon_pos_withdraw_native_pol_collateral(
        polygon_pos_inquirer: PolygonPOSInquirer,
        polygon_pos_accounts: list[ChecksumEvmAddress],
) -> None:
    """Check withdrawing the collateral deposited above unwinds the same WPOL protocol bucket."""
    tx_hash = deserialize_evm_tx_hash('0x834ec50daa31398fedaf2e8499dc0f5aa47553601902e0d1e93504efd5ae72fc')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=polygon_pos_inquirer, tx_hash=tx_hash)  # noqa: E501
    wpol_symbol = A_WPOL.resolve_to_evm_token().symbol
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1794059817000)),
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_POL,
        amount=FVal('0.043608637611648471'),
        location_label=(user_address := polygon_pos_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
        asset=A_WPOL,
        amount=FVal(withdraw_amount := '5'),
        location_label=user_address,
        notes=f'Withdraw {withdraw_amount} {wpol_symbol} from Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=(compound_contract := string_to_evm_address('0xF25212E676D1F7F89Cd72fFEe66158f541246445')),  # noqa: E501
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_WPOL,
        amount=ZERO,
        location_label=user_address,
        notes=f'Disable {withdraw_amount} {wpol_symbol} as collateral on Compound v3',
        counterparty=CPT_COMPOUND_V3,
        address=compound_contract,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        asset=A_WPOL,
        amount=FVal(withdraw_amount),
        location_label=user_address,
        notes=f'Unwrap {withdraw_amount} {wpol_symbol}',
        counterparty=CPT_WMATIC,
        address=(wpol_address := A_WPOL.resolve_to_evm_token().evm_address),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=A_POL,
        amount=FVal(withdraw_amount),
        location_label=user_address,
        notes=f'Receive {withdraw_amount} POL',
        counterparty=CPT_WMATIC,
        address=wpol_address,
    )]
    assert _bucket_balance_changes(events) == {
        (None, A_POL.identifier): FVal(withdraw_amount),
        (None, A_WPOL.identifier): ZERO,
        (CPT_COMPOUND_V3, A_WPOL.identifier): -FVal(withdraw_amount),
    }
