from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.chain.bitcoin.types import BitcoinTx, BtcTxIO, BtcTxIODirection
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.constants.assets import A_BTC, A_ETH
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    TX_DECODED,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.eth2 import EthBlockEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BASE,
    LOCATION_BITCOIN,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tests.utils.factories import (
    UNIT_BTC_ADDRESS1,
    UNIT_BTC_ADDRESS2,
    make_btc_tx_id,
    make_ethereum_transaction,
    make_evm_tx_hash,
)
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.chain.bitcoin.btc.manager import BitcoinManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import EvmTransaction


def _make_payment() -> EvmTransaction:
    return replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(1_750_000_000)),
        block_number=22_500_000,
        value=2 * 10**18,
        gas=21_000,
        gas_used=21_000,
        gas_price=10**9,
    )


@pytest.mark.parametrize('path', ['new_address', 'selected', 'reset'])
@pytest.mark.parametrize('regrouped', [False, True])
@pytest.mark.parametrize('state', [HistoryMappingState.CUSTOMIZED, HistoryMappingState.MATCHED])
def test_shared_transaction_preserves_payments(
        database: DBHandler,
        path: str,
        regrouped: bool,
        state: HistoryMappingState,
) -> None:
    """An edited or matched payment must keep the original transaction and its fee together."""
    history, dbtx = DBHistoryEvents(database), DBEvmTx(database)
    protected, other = _make_payment(), _make_payment()
    timestamp = TimestampMS(protected.timestamp * 1000)
    with database.user_write() as cursor:
        for tx in (protected, other):
            dbtx.add_transactions(cursor, [tx], relevant_address=tx.from_address)
            cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
                (tx.get_or_query_db_id(cursor), TX_DECODED),
            )
            for index in (0, 1):
                history.add_history_event(
                    write_cursor=cursor,
                    event=EvmEvent(
                        tx_ref=tx.tx_hash,
                        sequence_index=index,
                        timestamp=timestamp,
                        location=LOCATION_ETHEREUM,
                        location_label=tx.from_address,
                        event_type=HistoryEventType.SPEND,
                        event_subtype=HistoryEventSubType.FEE if index == 0 else HistoryEventSubType.NONE,  # noqa: E501
                        counterparty=CPT_GAS if index == 0 else None,
                        address=None if index == 0 else tx.to_address,
                        asset=A_ETH,
                        amount=FVal(21) / 10**6 if index == 0 else FVal(2),
                        group_identifier='edited-payment' if regrouped and index == 1 and tx == protected else None,  # noqa: E501
                    ),
                    mapping_values={HISTORY_MAPPING_KEY_STATE: state} if tx == protected and index == 1 else None,  # noqa: E501
                )

        # A protected event for the other hash on a different chain must not shield this one.
        history.add_history_event(
            write_cursor=cursor,
            event=EvmEvent(
                tx_ref=other.tx_hash,
                sequence_index=0,
                timestamp=timestamp,
                location=LOCATION_BASE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal(1),
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: state},
        )
        saved = list(cursor.execute(
            'SELECT H.* FROM history_events H JOIN chain_events_info C USING(identifier) '
            'WHERE C.tx_ref=? ORDER BY H.sequence_index',
            (protected.tx_hash,),
        ))
        assert len(saved) == 2
        if state == HistoryMappingState.MATCHED:
            payment = saved[1][0]
            deposit = history.add_history_event(
                write_cursor=cursor,
                event=AssetMovement(
                    timestamp=timestamp,
                    location=LOCATION_KRAKEN,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_ETH,
                    amount=FVal(2),
                ),
            )
            history.save_history_event_backup(cursor, payment)
            cursor.execute(
                'INSERT INTO history_event_links VALUES (?, ?, ?)',
                (deposit, payment, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            )

        if path == 'new_address':
            for tx in (protected, other):
                dbtx.add_transactions(cursor, [tx], relevant_address=tx.to_address)
            assert cursor.execute(
                'SELECT COUNT(*) FROM evmtx_address_mappings WHERE tx_id=?',
                (protected.get_or_query_db_id(cursor),),
            ).fetchone() == (2,)
        elif path == 'selected':
            history.delete_events_by_tx_ref(
                write_cursor=cursor,
                tx_refs=[protected.tx_hash, other.tx_hash],
                location=LOCATION_ETHEREUM,
                customized_handling='preserve_transactions',
            )
        else:
            history.reset_events_for_redecode(cursor, LOCATION_ETHEREUM)

        assert list(cursor.execute(
            'SELECT H.* FROM history_events H JOIN chain_events_info C USING(identifier) '
            'WHERE C.tx_ref=? ORDER BY H.sequence_index',
            (protected.tx_hash,),
        )) == saved
        assert list(cursor.execute(
            'SELECT H.location FROM history_events H JOIN chain_events_info C USING(identifier) '
            'WHERE C.tx_ref=?',
            (other.tx_hash,),
        )) == [(LOCATION_BASE,)]
        if path != 'selected':
            assert list(cursor.execute(
                'SELECT tx_id FROM evm_tx_mappings WHERE value=?',
                (TX_DECODED,),
            )) == [(protected.get_or_query_db_id(cursor),)]
        if state == HistoryMappingState.MATCHED:
            assert cursor.execute(
                'SELECT right_event_id FROM history_event_links WHERE left_event_id=?',
                (deposit,),
            ).fetchone() == (payment,)
            assert cursor.execute(
                'SELECT identifier FROM history_events_backup WHERE identifier=?',
                (payment,),
            ).fetchone() == (payment,)


@pytest.mark.parametrize('btc_accounts', [[UNIT_BTC_ADDRESS2]])
@pytest.mark.parametrize('regrouped', [False, True])
@pytest.mark.parametrize('state', [HistoryMappingState.CUSTOMIZED, HistoryMappingState.MATCHED])
def test_bitcoin_redecode_preserves_receipt(
        database: DBHandler,
        bitcoin_manager: BitcoinManager,
        regrouped: bool,
        state: HistoryMappingState,
) -> None:
    """A retained Bitcoin receive must not be added again in the default group."""
    tx = BitcoinTx(
        tx_id=(tx_id := make_btc_tx_id()),
        timestamp=Timestamp(1_715_000_000),
        block_height=842_000,
        fee=FVal('0.001'),
        inputs=[BtcTxIO(FVal('2.001'), None, UNIT_BTC_ADDRESS1, BtcTxIODirection.INPUT, 0)],
        outputs=[BtcTxIO(FVal(2), None, UNIT_BTC_ADDRESS2, BtcTxIODirection.OUTPUT, 0)],
    )
    with database.user_write() as cursor:
        bitcoin_manager.dbtx.add_transactions(
            write_cursor=cursor,
            transactions=[tx],
            location=LOCATION_BITCOIN,
            relevant_addresses=[UNIT_BTC_ADDRESS2],
        )
        saved = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=BitcoinEvent(
                tx_ref=tx_id,
                sequence_index=7,
                timestamp=TimestampMS(tx.timestamp * 1000),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=FVal(2),
                location_label=UNIT_BTC_ADDRESS2,
                group_identifier='retained' if regrouped else None,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: state},
        )

    assert bitcoin_manager.decode_transactions(tx_ids=[tx_id]) == 1
    assert bitcoin_manager.decode_transactions(tx_ids=[tx_id]) == 0
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT H.identifier, H.sequence_index FROM history_events H '
            'JOIN chain_events_info C USING(identifier) WHERE C.tx_ref=?',
            (bytes.fromhex(tx_id),),
        )) == [(saved, 7)]


@pytest.mark.parametrize('path', ['selected', 'reset'])
def test_preserve_only_edited_transaction_in_group(database: DBHandler, path: str) -> None:
    """One block group can contain more than one payment transaction."""
    history = DBHistoryEvents(database)
    txs = [_make_payment(), _make_payment()]
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, txs, relevant_address=None)
        for index, tx in enumerate(txs):
            history.add_history_event(
                write_cursor=cursor,
                event=EvmEvent(
                    tx_ref=tx.tx_hash,
                    sequence_index=index + 2,
                    timestamp=TimestampMS(tx.timestamp * 1000),
                    location=LOCATION_ETHEREUM,
                    location_label=tx.to_address,
                    event_type=HistoryEventType.STAKING,
                    event_subtype=HistoryEventSubType.MEV_REWARD,
                    asset=A_ETH,
                    amount=FVal(tx.value) / 10**18,
                    group_identifier=EthBlockEvent.form_group_identifier(tx.block_number),
                ),
                mapping_values=(
                    {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
                    if index == 0 else None
                ),
            )

        if path == 'selected':
            history.delete_events_by_tx_ref(
                write_cursor=cursor,
                tx_refs=[tx.tx_hash for tx in txs],
                location=LOCATION_ETHEREUM,
                customized_handling='preserve_transactions',
            )
        else:
            history.reset_events_for_redecode(cursor, LOCATION_ETHEREUM)

        assert list(cursor.execute('SELECT tx_ref FROM chain_events_info')) == [(txs[0].tx_hash,)]
