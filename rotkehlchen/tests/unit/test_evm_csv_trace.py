from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.chain.evm.decoding.rainbow.constants import RAINBOW_ROUTER_CONTRACT
from rotkehlchen.chain.evm.transactions import EvmTransactions
from rotkehlchen.chain.evm.types import EvmIndexer
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.constants import TX_DECODED, TX_INTERNALS_QUERIED, InternalTxSource
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.unit.test_evm_csv_accounting import import_rainbow_swap
from rotkehlchen.tests.unit.test_evm_csv_import import ACCOUNT, HASH, OTHER, _events
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.types import ChainID, EvmInternalTransaction

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.manager import EthereumManager


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
@pytest.mark.parametrize('preview', [True, False])
def test_csv_router_trace_during_decode(ethereum_manager: EthereumManager, preview: bool) -> None:
    """A router fee lookup can reveal another payment after the native events were built."""
    manager = ethereum_manager
    import_rainbow_swap(manager)
    payout = EvmInternalTransaction(
        parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=6,
        from_address=RAINBOW_ROUTER_CONTRACT, to_address=ACCOUNT,
        value=5 * 10**17, gas=3051, gas_used=0,
    )
    saved = _events(manager)
    assert saved
    db = manager.transactions.database
    with db.conn.read_ctx() as cursor:
        context = manager.transactions.dbevmtx.get_transactions_with_receipts(
            cursor, ChainID.ETHEREUM, [HASH],
        )[HASH]

    trace = [
        payout._replace(
            trace_id=5, from_address=OTHER, to_address=RAINBOW_ROUTER_CONTRACT, value=501 * 10**15,
        ),
        payout,
        payout._replace(trace_id=7, from_address=OTHER, value=10**17),
    ]
    decoder = manager.transactions_decoder
    with (
        patch_decoder_reload_data(),
        patch.object(
            EvmTransactions, '_query_internal_transactions_for_parent_hash',
            return_value=(trace, None, EvmIndexer.BLOCKSCOUT),
        ) as query,
    ):
        if preview:
            events = decoder.decode_transaction_without_persistence(*context)
            assert _events(manager) == saved
        else:
            decoder.decode_transaction_hashes(ignore_cache=True, tx_hashes=[HASH])
            events = _events(manager)
        query.assert_called_once()

    with db.conn.read_ctx() as cursor:
        assert {row[0] for row in cursor.execute('SELECT value FROM evm_tx_mappings')} == (
            {TX_DECODED} if preview else {TX_DECODED, TX_INTERNALS_QUERIED}
        )
        assert cursor.execute('SELECT source FROM evm_internal_transactions').fetchall() == (
            [(InternalTxSource.CSV.serialize_for_db(),)] if preview else
            [(InternalTxSource.BLOCKSCOUT.serialize_for_db(),)] * len(trace)
        )
    assert [(e.asset, e.amount) for e in events if e.event_type == HistoryEventType.RECEIVE] == [
        (A_ETH, FVal('0.1')),
    ]
    receive, fee = [
        e for e in events if e.event_type == HistoryEventType.TRADE and e.asset == A_ETH
    ]
    assert (receive.event_subtype, receive.amount) == (HistoryEventSubType.RECEIVE, FVal('0.501'))
    assert (fee.event_subtype, fee.amount) == (HistoryEventSubType.FEE, FVal('0.001'))
    assert receive.amount - fee.amount == FVal('0.5')
