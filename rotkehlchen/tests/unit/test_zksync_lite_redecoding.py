from contextlib import nullcontext
from dataclasses import replace
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.api.result import FailResult, OkResult
from rotkehlchen.api.services.transactions import TransactionsService
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.zksync_lite.structures import (
    ZKSyncLiteSwapData,
    ZKSyncLiteTransaction,
    ZKSyncLiteTXType,
)
from rotkehlchen.constants.assets import A_DAI, A_ETH
from rotkehlchen.db.constants import HistoryMappingState
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.fval import FVal
from rotkehlchen.locations.constants import LOCATION_ZKSYNC_LITE
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import SupportedBlockchain, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.chain.zksync_lite.manager import ZksyncLiteManager
    from rotkehlchen.history.events.structures.evm_event import EvmEvent


def _events(manager: ZksyncLiteManager, tx: ZKSyncLiteTransaction) -> list[EvmEvent]:
    with manager.database.conn.read_ctx() as cursor:
        return DBHistoryEvents(manager.database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(
                tx_hashes=[tx.tx_hash],
                location=LOCATION_ZKSYNC_LITE,
            ),
        )


def _save_transfer(
        manager: ZksyncLiteManager,
        state: HistoryMappingState | None,
) -> ZKSyncLiteTransaction:
    tx = ZKSyncLiteTransaction(
        tx_hash=make_evm_tx_hash(),
        tx_type=ZKSyncLiteTXType.TRANSFER,
        timestamp=Timestamp(1_660_000_000),
        block_number=123,
        from_address=(sender := make_evm_address()),
        to_address=make_evm_address(),
        asset=A_ETH,
        amount=FVal(2),
        fee=FVal('0.001'),
    )
    with manager.database.user_write() as cursor:
        manager.database.add_blockchain_accounts(
            write_cursor=cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ZKSYNC_LITE,
                address=sender,
            )],
        )
        manager._add_zksynctxs_db(write_cursor=cursor, transactions=[tx])

    manager.decode_transaction(tx, [sender])
    spend, fee = _events(manager, tx)
    with manager.database.user_write() as cursor:
        cursor.execute(
            'UPDATE history_events SET notes=? WHERE identifier=?',
            ('Saved fee', fee.identifier),
        )
        if state is not None:
            DBHistoryEvents.set_event_mapping_state(
                cursor, spend if state == HistoryMappingState.MATCHED else fee, state,
            )

    return tx


def _service(manager: ZksyncLiteManager, tx: ZKSyncLiteTransaction) -> TransactionsService:
    rotki = MagicMock()
    rotki.data.db = manager.database
    rotki.chains_aggregator.zksync_lite = manager
    rotki.chains_aggregator.accounts.zksync_lite = [tx.from_address]
    return TransactionsService(rotki)


def _regroup_payment(manager: ZksyncLiteManager, tx: ZKSyncLiteTransaction) -> None:
    """An asset movement match can move the payment away from the original fee."""
    payment = _events(manager, tx)[0]
    with manager.database.user_write() as cursor:
        cursor.execute(
            'UPDATE history_events SET group_identifier=? WHERE identifier=?',
            (f'regrouped_{payment.identifier}', payment.identifier),
        )


@pytest.mark.parametrize('regrouped', [False, True])
@pytest.mark.parametrize('state', [HistoryMappingState.CUSTOMIZED, HistoryMappingState.MATCHED])
@pytest.mark.parametrize('force', [False, True])
def test_bulk_redecode_keeps_protected_group(
        zksync_lite_manager: ZksyncLiteManager,
        state: HistoryMappingState,
        force: bool,
        regrouped: bool,
) -> None:
    manager = zksync_lite_manager
    protected = _save_transfer(manager, state)
    ordinary = _save_transfer(manager, None)
    if regrouped:
        _regroup_payment(manager, protected)
        _regroup_payment(manager, ordinary)
    if not force:  # Existing events can outlive a refetched transaction's decoded marker.
        with manager.database.user_write() as cursor:
            cursor.execute('UPDATE zksynclite_transactions SET is_decoded=0')

    before = _events(manager, protected)
    assert before[1].notes == 'Saved fee'
    count = manager.decode_undecoded_transactions(force_redecode=force)
    assert _events(manager, protected) == before
    with manager.database.conn.read_ctx() as cursor:
        assert DBHistoryEvents.get_event_mapping_states(cursor, LOCATION_ZKSYNC_LITE) == {
            before[0 if state == HistoryMappingState.MATCHED else 1].identifier: [state],
        }
    assert count == 1
    assert len(_events(manager, ordinary)) == 2
    assert _events(manager, ordinary)[1].notes == 'Transfer fee of 0.001 ETH'
    assert manager.decode_undecoded_transactions(force_redecode=False) == 0


@pytest.mark.parametrize(('state', 'delete_custom', 'found'), [
    (HistoryMappingState.CUSTOMIZED, False, True),
    (HistoryMappingState.MATCHED, False, True),
    (HistoryMappingState.MATCHED, True, True),
    (HistoryMappingState.CUSTOMIZED, True, True),
    (None, False, True),
    (None, False, False),
    (HistoryMappingState.CUSTOMIZED, True, False),
])
def test_redecode_saved_zksync_lite_transfer(
        zksync_lite_manager: ZksyncLiteManager,
        state: HistoryMappingState | None,
        delete_custom: bool,
        found: bool,
) -> None:
    manager = zksync_lite_manager
    _regroup_payment(manager, tx := _save_transfer(manager, state))
    before = _events(manager, tx)
    with (
        patch.object(manager, '_query_api', return_value={'tx': {}} if found else {}) as query,
        patch.object(manager, '_deserialize_zksync_transaction', return_value=(
            updated := replace(tx, amount=FVal(3))
        )),
    ):
        result = _service(manager, tx).decode_given_transactions(
            chain=SupportedBlockchain.ZKSYNC_LITE,
            tx_refs=[tx.tx_hash],
            delete_custom=delete_custom,
        )

    protected = state == HistoryMappingState.MATCHED or (state is not None and not delete_custom)
    assert manager.get_db_transactions() == [tx if protected or not found else updated]
    saved = _events(manager, tx)
    if protected:
        query.assert_not_called()
        assert isinstance(result, FailResult)
        assert result.status == HTTPStatus.CONFLICT
        assert result.cause == FailureCause.INVALID_INPUT
        assert ('matched' if delete_custom else 'customized or matched') in result.message
        assert saved == before
    elif not found:
        assert isinstance(result, FailResult)
        assert result.cause == FailureCause.NOT_FOUND
        assert 'Failed to fetch transaction' in result.message
        assert saved == before
    else:
        query.assert_called_once()
        assert result == OkResult(True)
        assert len(saved) == 2
        assert saved[0].amount == FVal(3)
        assert saved[1].notes == 'Transfer fee of 0.001 ETH'


def test_redecode_matched_payment_with_edited_fee(zksync_lite_manager: ZksyncLiteManager) -> None:
    manager = zksync_lite_manager
    tx = _save_transfer(manager, HistoryMappingState.MATCHED)
    before = _events(manager, tx)
    with manager.database.user_write() as cursor:
        DBHistoryEvents.set_event_mapping_state(cursor, before[1], HistoryMappingState.CUSTOMIZED)

    with patch.object(manager, '_query_api') as query:
        result = _service(manager, tx).decode_given_transactions(
            chain=SupportedBlockchain.ZKSYNC_LITE,
            tx_refs=[tx.tx_hash],
            delete_custom=True,
        )

    query.assert_not_called()
    assert isinstance(result, FailResult)
    assert result.status == HTTPStatus.CONFLICT
    assert _events(manager, tx) == before


@pytest.mark.parametrize('fail', [False, True])
def test_redecode_zksync_lite_swap(zksync_lite_manager: ZksyncLiteManager, fail: bool) -> None:
    """Keep the original swap detail on error and replace it exactly once on success."""
    manager = zksync_lite_manager
    tx = replace(
        _save_transfer(manager, None),
        tx_type=ZKSyncLiteTXType.SWAP,
        tx_hash=make_evm_tx_hash(),
        swap_data=ZKSyncLiteSwapData(A_ETH, FVal(1), A_DAI, FVal(100)),
    )
    with manager.database.user_write() as cursor:
        manager._add_zksynctxs_db(cursor, [tx])

    manager.decode_transaction(tx, [tx.from_address])
    before = _events(manager, tx)
    updated = replace(tx, swap_data=ZKSyncLiteSwapData(A_ETH, FVal(1), A_DAI, FVal(105)))
    with (
        patch.object(manager, '_query_api', return_value={'tx': {}}),
        patch.object(manager, '_deserialize_zksync_transaction', return_value=updated),
        patch.object(DBHistoryEvents, 'add_history_event', return_value=None) if fail else nullcontext(),  # noqa: E501
    ):
        result = _service(manager, tx).decode_given_transactions(
            chain=SupportedBlockchain.ZKSYNC_LITE,
            tx_refs=[tx.tx_hash],
            delete_custom=False,
        )

    with manager.database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT to_amount FROM zksynclite_swaps').fetchall() == [
            ('100' if fail else '105',),
        ]
    if fail:
        assert isinstance(result, FailResult)
        assert result.cause == FailureCause.LOCAL_DB
        assert _events(manager, tx) == before
    else:
        assert result == OkResult(True)
        assert _events(manager, tx)[1].amount == FVal(105)


@pytest.mark.parametrize('fault', ['hash', 'no_events', 'insert', 'edit'])
def test_redecode_rejects_bad_replacements(
        zksync_lite_manager: ZksyncLiteManager,
        fault: str,
) -> None:
    manager = zksync_lite_manager
    before = _events(manager, tx := _save_transfer(manager, None))

    def fetch(url: str) -> dict[str, dict]:
        assert str(tx.tx_hash) in url
        if fault == 'edit':  # Simulate an edit after the initial protection check.
            with manager.database.user_write() as cursor:
                DBHistoryEvents.set_event_mapping_state(
                    cursor, before[0], HistoryMappingState.CUSTOMIZED,
                )

        return {'tx': {}}

    with (
        patch.object(manager, '_query_api', side_effect=fetch),
        patch.object(manager, '_deserialize_zksync_transaction', return_value=replace(
            tx,
            tx_hash=make_evm_tx_hash() if fault == 'hash' else tx.tx_hash,
            amount=FVal(3),
            from_address=make_evm_address() if fault == 'no_events' else tx.from_address,
        )),
        patch.object(DBHistoryEvents, 'add_history_event', return_value=None) as add,
    ):
        result = _service(manager, tx).decode_given_transactions(
            chain=SupportedBlockchain.ZKSYNC_LITE,
            tx_refs=[tx.tx_hash],
            delete_custom=False,
        )

    assert isinstance(result, FailResult)
    assert result.cause == {
        'hash': FailureCause.NOT_FOUND,
        'no_events': FailureCause.LOCAL_DB,
        'insert': FailureCause.LOCAL_DB,
        'edit': FailureCause.INVALID_INPUT,
    }[fault]
    assert {
        'hash': 'Failed to fetch transaction',
        'no_events': 'No replacement events',
        'insert': 'Could not save events',
        'edit': 'customized or matched',
    }[fault] in result.message
    assert add.call_count == (1 if fault == 'insert' else 0)
    assert manager.get_db_transactions() == [tx]
    assert _events(manager, tx) == before


@pytest.mark.parametrize('with_address', [False, True])
def test_query_zksync_lite_full_exit(
        zksync_lite_manager: ZksyncLiteManager,
        with_address: bool,
) -> None:
    """Full exits use the L1 hash and need an account to reconstruct the sender."""
    manager = zksync_lite_manager
    manager.id_to_token[0] = manager.eth
    with patch.object(manager, '_query_api', return_value={'tx': {
        'txHash': str(make_evm_tx_hash()),
        'blockNumber': 34,
        'createdAt': '2022-01-01T00:00:00Z',
        'op': {'type': 'FullExit', 'ethHash': str(tx_hash := make_evm_tx_hash()), 'tokenId': 0},
    }}):
        account = make_evm_address() if with_address else None
        tx = manager.query_single_transaction(
            tx_hash=tx_hash,
            concerning_address=account,
        )
    if with_address:
        assert tx is not None
        assert tx.tx_hash == tx_hash
        assert tx.from_address == tx.to_address == account
        assert manager.get_db_transactions() == [tx]
    else:
        assert tx is None
        assert manager.get_db_transactions() == []


@pytest.mark.parametrize('fault', ['response', 'transaction', 'op', 'block', 'time', 'orders'])
def test_malformed_zksync_replacement(
        zksync_lite_manager: ZksyncLiteManager,
        fault: str,
) -> None:
    manager = zksync_lite_manager
    manager.id_to_token[0] = manager.eth
    before = _events(manager, tx := _save_transfer(manager, None))
    entry = {
        'txHash': str(tx.tx_hash),
        'blockNumber': 'bad' if fault == 'block' else 34,
        'createdAt': None if fault == 'time' else '2022-01-01T00:00:00Z',
        'op': None if fault == 'op' else {
            'type': 'Swap',
            'feeToken': 0,
            'fee': '100000',
            'orders': [{'tokenSell': 0, 'amount': '1'}] * (1 if fault == 'orders' else 2),
        },
    }
    with patch.object(manager, '_query_api', return_value=(
        [] if fault == 'response' else {'tx': [] if fault == 'transaction' else entry}
    )):
        result = _service(manager, tx).decode_given_transactions(
            chain=SupportedBlockchain.ZKSYNC_LITE,
            tx_refs=[tx.tx_hash],
            delete_custom=False,
        )

    assert isinstance(result, FailResult)
    assert 'Failed to fetch transaction' in result.message
    assert manager.get_db_transactions() == [tx]
    assert _events(manager, tx) == before


def test_repeated_key_change_decode(zksync_lite_manager: ZksyncLiteManager) -> None:
    """Decoding a fee more than once must preserve the original transaction."""
    manager = zksync_lite_manager
    tx = replace(
        _save_transfer(manager, None),
        tx_type=ZKSyncLiteTXType.CHANGEPUBKEY,
        asset=A_DAI,
        amount=FVal(0),
        to_address=None,
    )
    for _ in range(2):
        assert manager.decode_transaction(tx, [tx.from_address], replace_transaction=True)
        assert manager.get_db_transactions() == [tx]
        fee, = _events(manager, tx)
        assert fee.amount == tx.fee == FVal('0.001')
        assert fee.notes == 'Spend 0.001 DAI to ChangePubKey'


def test_redecode_does_not_replace_another_payment(zksync_lite_manager: ZksyncLiteManager) -> None:
    manager = zksync_lite_manager
    tx = _save_transfer(manager, None)
    other = _save_transfer(manager, None)
    group = _events(manager, tx)[0].group_identifier
    payment = _events(manager, other)[0]
    with manager.database.user_write() as cursor:
        cursor.execute(
            'UPDATE history_events SET group_identifier=?, sequence_index=8 WHERE identifier=?',
            (group, payment.identifier),
        )

    before = _events(manager, other)
    assert manager.decode_transaction(tx, [tx.from_address])
    assert _events(manager, other) == before
    assert len(_events(manager, tx)) == 2
