import logging
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.oneinch.constants import CPT_ONEINCH_V5
from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BALANCER_V2
from rotkehlchen.chain.evm.decoding.balancer.v2.constants import V2_SWAP, VAULT_ADDRESS as V2_VAULT
from rotkehlchen.chain.evm.decoding.balancer.v3.constants import (
    CPT_BALANCER_SWAP_V3,
    SWAP_TOPIC,
    VAULT_ADDRESS as V3_VAULT,
)
from rotkehlchen.chain.evm.decoding.oneinch.constants import CPT_ONEINCH_V6
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import NodeName, WeightedNode
from rotkehlchen.constants.assets import A_DAI, A_USDC
from rotkehlchen.constants.misc import ONE
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import (
    make_ethereum_event,
    make_ethereum_transaction,
    make_evm_tx_hash,
)
from rotkehlchen.types import SupportedBlockchain, deserialize_evm_tx_hash
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.node_inquirer import ArbitrumOneInquirer


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_manager_connect_at_start', [(
    WeightedNode(
        node_info=NodeName(
            name='arbitrum-rpc',
            endpoint='https://arb1.arbitrum.io/rpc',
            owned=False,
            blockchain=SupportedBlockchain.ARBITRUM_ONE,
        ),
        active=True,
        weight=ONE,
    ),
)])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
@pytest.mark.parametrize(('tx_hash', 'router', 'asset_in', 'spent', 'received'), [(
    '0x272b5123cae24af51c18e96d0a7066e7011c1a469176f65febc0cb42ff827b7a',
    CPT_ONEINCH_V5,
    Asset('eip155:42161/erc20:0x1509706a6c66CA549ff0cB464de88231DDBe213B'),
    FVal('4.375194740251858832'),
    FVal('1.299414'),
), (
    '0xd67fee4b8879f089aaa882e820e4f58386106376b5e93b7b8f464935ce592278',
    CPT_ONEINCH_V6,
    Asset('eip155:42161/erc20:0x0c06cCF38114ddfc35e07427B9424adcca9F44F8'),
    FVal('500'),
    FVal('578.480942'),
)], ids=['v2', 'v3'])
def test_balancer_routed_swap(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        tx_hash: str,
        router: str,
        asset_in: Asset,
        spent: FVal,
        received: FVal,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Only 1inch trades with the user. The Balancer swap is internal to the route."""
    with patch(
        'rotkehlchen.chain.evm.transactions.'
        'EvmTransactions._query_and_save_internal_transactions_for_parent_hash',
        return_value=[],
    ):
        events, _ = get_decoded_events_of_transaction(
            evm_inquirer=arbitrum_one_inquirer,
            tx_hash=deserialize_evm_tx_hash(tx_hash),
        )
    assert [
        (event.counterparty, event.event_subtype, event.asset, event.amount)
        for event in events if isinstance(event, EvmSwapEvent)
    ] == [
        (router, HistoryEventSubType.SPEND, asset_in, spent),
        (router, HistoryEventSubType.RECEIVE, Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'), received),  # noqa: E501
    ]
    assert not [
        record.message for record in caplog.records
        if record.levelno >= logging.ERROR and '.decoding.balancer.' in record.name
    ]


@pytest.mark.parametrize('version', [2, 3])
@pytest.mark.parametrize('side', [HistoryEventType.SPEND, HistoryEventType.RECEIVE])
def test_incomplete_balancer_vault_swap(
        ethereum_transaction_decoder,
        version: int,
        side: HistoryEventType,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """A direct Vault swap with only one tracked transfer must still report the missing leg."""
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    if version == 2:
        vault, topic, counterparty = V2_VAULT, V2_SWAP, CPT_BALANCER_V2
        error = f'Failed to find both in and out events for a Balancer v2 swap in {tx}'
    else:
        vault, topic, counterparty = V3_VAULT, SWAP_TOPIC, CPT_BALANCER_SWAP_V3
        error = f'Failed to find in/out event for balancer v3 swap in transaction {tx}'

    dai, usdc = A_DAI.resolve_to_evm_token(), A_USDC.resolve_to_evm_token()
    transfer = make_ethereum_event(
        index=1,
        tx_ref=tx.tx_hash,
        address=vault,
        event_type=side,
        asset=dai if side == HistoryEventType.SPEND else usdc,
    )
    decoder = ethereum_transaction_decoder.decoders[f'Balancerv{version}']
    [(_, decode_swap)] = decoder.post_decoding_rules()[counterparty]
    decode_swap(
        transaction=tx,
        decoded_events=[transfer],
        all_logs=[EvmTxReceiptLog(
            log_index=2,
            address=vault,
            topics=[
                topic,
                bytes(32),
                address_to_bytes32(dai.evm_address),
                address_to_bytes32(usdc.evm_address),
            ],
            data=(10**18).to_bytes(32) + (10**6).to_bytes(32) + (bytes(64) if version == 3 else b''),  # noqa: E501
        )],
    )
    assert any(
        record.levelno == logging.ERROR and error in record.message
        for record in caplog.records
    )
    assert transfer.event_type == side
    assert transfer.event_subtype == HistoryEventSubType.NONE
