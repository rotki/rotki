from typing import TYPE_CHECKING

import pytest
from eth_utils import keccak

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import (
    CPT_HARVEST_FINANCE,
    FARM_TOKEN_ID,
    HARVEST_REWARD_POOLS,
)
from rotkehlchen.chain.evm.constants import REWARD_PAID_TOPIC_V2
from rotkehlchen.chain.evm.decoding.constants import STAKED, WITHDRAWN
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.parametrize('pool', list(HARVEST_REWARD_POOLS))
def test_harvest_stake_and_exit(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        pool: ChecksumEvmAddress,
) -> None:
    """The pool pays back the staked shares and separately distributes FARM."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    owner = ethereum_accounts[0]
    share = Asset(HARVEST_REWARD_POOLS[pool]).resolve_to_evm_token()
    assert share.decimals is not None
    farm = Asset(FARM_TOKEN_ID).resolve_to_evm_token()
    for deposit in (True, False):
        tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
        principal = make_evm_event(
            tx.timestamp, HistoryEventType.SPEND if deposit else HistoryEventType.RECEIVE,
            '2', asset=share, location_label=owner, address=pool, tx_ref=tx.tx_hash,
        )
        events = [principal]
        logs = [EvmTxReceiptLog(
            log_index=2,
            address=pool,
            topics=[STAKED if deposit else WITHDRAWN, address_to_bytes32(owner)],
            data=(2 * 10**share.decimals).to_bytes(32),
        )]
        if not deposit:
            events.append(make_evm_event(
                tx.timestamp, HistoryEventType.RECEIVE, '2', asset=farm,
                location_label=owner, address=pool, sequence_index=3, tx_ref=tx.tx_hash,
            ))
            logs.append(EvmTxReceiptLog(
                log_index=4,
                address=pool,
                topics=[REWARD_PAID_TOPIC_V2, address_to_bytes32(owner)],
                data=(2 * 10**18).to_bytes(32),
            ))
        for entry in logs:
            ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
                tx_log=entry, transaction=tx, action_items=[],
                all_logs=logs, decoded_events=events,
            ), strict=True)

        assert principal.counterparty == CPT_HARVEST_FINANCE
        assert principal.event_type == HistoryEventType.STAKING
        assert principal.event_subtype == (
            HistoryEventSubType.DEPOSIT_ASSET if deposit else HistoryEventSubType.REMOVE_ASSET
        )
        if deposit:
            assert principal.notes == f'Stake 2 {share.symbol} in Harvest Finance'
        else:
            assert principal.notes == f'Unstake 2 {share.symbol} from Harvest Finance'
            assert len(events) == 2
            assert events[1].event_type == HistoryEventType.RECEIVE
            assert events[1].event_subtype == HistoryEventSubType.REWARD
            assert events[1].counterparty == CPT_HARVEST_FINANCE
            assert events[1].notes == 'Claim 2 FARM from Harvest Finance'


@pytest.mark.parametrize('case', [
    'standalone_reward', 'wrong_pool', 'unknown_contract', 'wrong_user', 'wrong_asset',
    'wrong_amount', 'wrong_direction', 'already_classified', 'reward_subtype', 'bad_padding',
    'no_indexed_user', 'short_data', 'unknown_topic', 'duplicate', 'missing', 'zero',
])
def test_harvest_reward_matching(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """Only one exact, plain transfer involving the emitting pool can be transformed."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    pool, other, *_ = HARVEST_REWARD_POOLS
    owner = ethereum_accounts[0]
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    log = EvmTxReceiptLog(
        log_index=3,
        address=make_evm_address() if case == 'unknown_contract' else pool,
        topics=[bytes(32) if case == 'unknown_topic' else REWARD_PAID_TOPIC_V2],
        data=(0 if case == 'zero' else 3 * 10**18).to_bytes(31 if case == 'short_data' else 32),
    )
    if case != 'no_indexed_user':
        log.topics.append(address_to_bytes32(owner))
        if case == 'bad_padding':
            log.topics[1] = b'\x01' + log.topics[1][1:]

    events = [
        make_evm_event(
            tx.timestamp,
            HistoryEventType.SPEND if case == 'wrong_direction' else HistoryEventType.RECEIVE,
            '0' if case == 'zero' else '1' if case == 'wrong_amount' else '3',
            HistoryEventSubType.REWARD if case == 'reward_subtype' else HistoryEventSubType.NONE,
            asset=Asset(HARVEST_REWARD_POOLS[pool] if case == 'wrong_asset' else FARM_TOKEN_ID),
            location_label=make_evm_address() if case == 'wrong_user' else owner,
            counterparty='other' if case == 'already_classified' else None,
            address=other if case == 'wrong_pool' else pool, sequence_index=i, tx_ref=tx.tx_hash,
        ) for i in range(0 if case == 'missing' else 2 if case == 'duplicate' else 1)
    ]
    before = [event.serialize() for event in events]
    ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
        tx_log=log, transaction=tx, action_items=[], all_logs=[log], decoded_events=events,
    ), strict=True)
    if case == 'standalone_reward':
        assert events[0].event_subtype == HistoryEventSubType.REWARD
        assert events[0].notes == 'Claim 3 FARM from Harvest Finance'
    else:
        assert [event.serialize() for event in events] == before


@pytest.mark.parametrize('migrating', [True, False])
def test_harvest_migrated_stake(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        migrating: bool,
) -> None:
    """A migration stakes shares already owned by the pool, even beside an equal transfer."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    pool, other, *_ = HARVEST_REWARD_POOLS
    share = Asset(HARVEST_REWARD_POOLS[pool]).resolve_to_evm_token()
    assert share.decimals is not None
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    transfer = make_evm_event(
        tx.timestamp, HistoryEventType.SPEND, '1', asset=share,
        location_label=(user := ethereum_accounts[0]), address=pool, tx_ref=tx.tx_hash,
    )
    stake = EvmTxReceiptLog(
        log_index=3, address=pool, topics=[STAKED, address_to_bytes32(user)],
        data=(10**share.decimals).to_bytes(32),
    )
    migration = EvmTxReceiptLog(
        log_index=4, address=pool if migrating else other,
        topics=[keccak(text='Migrated(address,uint256,uint256)'), address_to_bytes32(user)],
        data=(2 * 10**share.decimals).to_bytes(32) + stake.data,
    )
    before = transfer.serialize()
    ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
        tx_log=stake, transaction=tx, action_items=[],
        all_logs=[stake, migration], decoded_events=[transfer],
    ), strict=True)
    if migrating:
        assert transfer.serialize() == before
    else:
        assert transfer.event_type == HistoryEventType.STAKING
        assert transfer.event_subtype == HistoryEventSubType.DEPOSIT_ASSET
