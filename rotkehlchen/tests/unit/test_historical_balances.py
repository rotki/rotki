import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.constants import EVENT_CATEGORY_MAPPINGS
from rotkehlchen.accounting.cost_basis.pnl import query_realized_pnl
from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset, CryptoAsset
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.types import AssetFlag, AssetType
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.ethereum.constants import CPT_KRAKEN
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import CPT_EIGENLAYER
from rotkehlchen.chain.ethereum.modules.lido_csm.constants import CPT_LIDO_CSM
from rotkehlchen.chain.ethereum.modules.liquity.constants import CPT_LIQUITY
from rotkehlchen.chain.ethereum.modules.oneinch.constants import CPT_ONEINCH_V5
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V1, CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.aura_finance.constants import CPT_AURA_FINANCE
from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BALANCER_V2
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.cowswap.constants import CPT_COWSWAP
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.hop.constants import CPT_HOP
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.chain.evm.structures import EvmTxReceipt
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.concurrency import TaskCancelledError
from rotkehlchen.constants.assets import (
    A_BTC,
    A_DAI,
    A_ETH,
    A_ETH2,
    A_EUR,
    A_GRT,
    A_GRT_ARB,
    A_HYPE,
    A_STETH,
    A_USDC,
    A_WETH,
    A_WSTETH,
)
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.constants.timing import DAY_IN_MILLISECONDS, DAY_IN_SECONDS
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import (
    DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
    CachedSettings,
    ModifiableDBSettings,
)
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.bucket_state import (
    BucketStop,
    get_bucket_stops,
    invalidate_swapped_asset_identities,
)
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.diagnostics import explain_data_issue, trace_bucket
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import (
    HistoryEvent,
    is_protocol_liquidation_debt_settlement,
)
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.forks import ASSET_FORKS
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BITCOIN,
    LOCATION_BYBIT,
    LOCATION_ETHEREUM,
    LOCATION_GNOSIS,
    LOCATION_HYPERLIQUID,
    LOCATION_KRAKEN,
)
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.tasks.events import match_asset_movements
from rotkehlchen.tasks.historical_balances import (
    _WALLET_DIRECTIONS,
    HYPERCORE_BUCKET_PROTOCOL,
    Bucket,
    BucketEffectRule,
    _flush_metrics_batch,
    _get_rebasing_reconciliation_points,
    _maybe_add_profit_event,
    process_historical_balances,
    retry_rebasing_token_issue,
)
from rotkehlchen.tests.utils.cost_basis_report import run_cost_basis
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    ApiKey,
    ChainID,
    EventMetricKey,
    EvmTransaction,
    EVMTxHash,
    Timestamp,
    TimestampMS,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Generator

    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import EVM_TOKEN_KINDS_TYPE
    from rotkehlchen.user_messages import MessagesAggregator


def _make_balance_event(timestamp: int, amount: str = '10') -> EvmEvent:
    return EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(timestamp),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(amount),
        location_label=TEST_ADDR1,
    )


def test_wallet_directions_match_full_bucket_rules() -> None:
    """Compare deciding rules and ordered effects with and without precomputed directions."""
    onchain = _make_balance_event(1000)
    onchain.counterparty = CPT_COMPOUND_V3
    onchain.address = TEST_ADDR2
    onchain.extra_data = {'is_liquidation': True}
    exchange = HistoryEvent(
        group_identifier='exchange',
        sequence_index=0,
        timestamp=TimestampMS(1000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH2,
        amount=ONE,
    )
    classify = partial(
        Bucket.effects_with_rule,
        treat_eth2_as_eth=True,
        single_exchange_labels={LOCATION_KRAKEN: 'Kraken 1'},
    )
    assert _WALLET_DIRECTIONS
    for event_type, subtypes in EVENT_CATEGORY_MAPPINGS.items():
        for subtype in subtypes:
            for event in (onchain, exchange):
                event.event_type, event.event_subtype = event_type, subtype
                with patch.dict(_WALLET_DIRECTIONS, clear=True):
                    expected = classify(event)
                assert classify(event) == expected, (event_type, subtype, event.location)


def test_wallet_direction_binds_each_event() -> None:
    event = _make_balance_event(1000)
    assert Bucket.from_event(event) == [
        (Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, A_ETH.identifier), EventDirection.IN),
    ]
    event.location_label = TEST_ADDR2
    event.asset = A_WETH
    assert Bucket.from_event(event, swapped_asset_ids={A_WETH.identifier: A_STETH.identifier}) == [
        (Bucket(LOCATION_ETHEREUM, TEST_ADDR2, None, A_STETH.identifier), EventDirection.IN),
    ]
    event.event_subtype = HistoryEventSubType.APPROVE  # Invalid for RECEIVE
    assert Bucket.effects_with_rule(event) == (BucketEffectRule.NO_BALANCE_DIRECTION, [])


def test_graph_overrides_wallet_directions() -> None:
    event = _make_balance_event(1000, amount='0')
    event.counterparty = CPT_THEGRAPH
    event.asset = A_GRT
    assert Bucket.effects_with_rule(event) == (BucketEffectRule.NONE, [])

    event.amount = ONE
    event.event_type = HistoryEventType.INFORMATIONAL
    event.extra_data = {'delegator_l2': TEST_ADDR2}
    assert Bucket.effects_with_rule(event) == (BucketEffectRule.DELEGATION_MIGRATION, [
        (Bucket(LOCATION_ETHEREUM, TEST_ADDR1, CPT_THEGRAPH, A_GRT.identifier), EventDirection.OUT),  # noqa: E501
        (Bucket(LOCATION_ARBITRUM_ONE, TEST_ADDR2, CPT_THEGRAPH, A_GRT_ARB.identifier), EventDirection.IN),  # noqa: E501
    ])


@pytest.mark.parametrize('token_kind', [TokenKind.ERC20, TokenKind.ERC721])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_divergence_without_checkpoints_after_first_spend(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        token_kind: EVM_TOKEN_KINDS_TYPE,
) -> None:
    asset = get_or_create_evm_token(
        userdb=database,
        evm_address=TEST_ADDR2,
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        name='Test token',
        symbol='TEST',
        decimals=18 if token_kind == TokenKind.ERC20 else 0,
        collectible_id='182' if token_kind == TokenKind.ERC721 else None,
    )
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(1700000000123),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=asset,
            amount=ONE,
            location_label=TEST_ADDR1,
        )])
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)

    issue, = DataIssuesManager(database).list_issues()
    actions = explain_data_issue(database, issue.id)['next_actions']
    assert any(action['tool'] == 'find_balance_divergence' for action in actions) == (
        token_kind == TokenKind.ERC20
    )
    with patch.object(ethereum_manager.node_inquirer, 'query_archive_balance') as query:
        result = HistoricalBalancesManager(database).find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=asset,
            to_timestamp=Timestamp(1700000000),
        )
    assert result.status == 'no_checkpoints'
    assert result.total_events == 0
    assert result.first_diverged is None
    assert result.last_matching is None
    assert result.probes == []
    query.assert_not_called()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_divergence_never_compares_an_nft_to_its_collection(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    event = _make_balance_event(1700000000000, amount='1')
    event.asset = get_or_create_evm_token(
        userdb=database, evm_address=TEST_ADDR2, chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721, name='Test token', symbol='TEST',
        decimals=0, collectible_id='182',
    )
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [event])
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    with (
        patch.object(ethereum_manager.node_inquirer, 'query_archive_balance') as query,
        pytest.raises(InputError, match='ERC721 balanceOf counts the collection'),
    ):
        HistoricalBalancesManager(database).find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=event.asset,
        )
    query.assert_not_called()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_divergence_with_from_timestamp(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """Checks pre-period discrepancy, in-period bisection, and edge cases with from_timestamp."""
    base_ts = 1700000000
    tx_hashes = [make_evm_tx_hash() for _ in range(4)]
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[
                (tx_hash, Timestamp(base_ts + idx * 10), 100 + idx * 10)
                for idx, tx_hash in enumerate(tx_hashes)
            ],
        )
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=tx_hash,
                    sequence_index=0,
                    timestamp=TimestampMS((base_ts + idx * 10) * 1000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                    location_label=TEST_ADDR1,
                )
                for idx, tx_hash in enumerate(tx_hashes)
            ],
        )
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    manager = HistoricalBalancesManager(database)
    node = ethereum_manager.node_inquirer

    # Invalid range raises InputError before any archive queries.
    with (
        patch.object(node, 'query_archive_balance') as query_mock,
        pytest.raises(InputError, match='from_timestamp must not be after to_timestamp'),
    ):
        manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            from_timestamp=Timestamp(base_ts + 20),
            to_timestamp=Timestamp(base_ts + 10),
        )
    query_mock.assert_not_called()

    # 1. Pre-period discrepancy: tracked entering base_ts + 10 is 1 ETH, on-chain is 2 ETH.
    with (
        patch.object(node, 'get_blocknumber_by_time', return_value=109) as block_mock,
        patch.object(node, 'query_archive_balance', return_value=FVal(2)) as query_mock,
    ):
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            from_timestamp=Timestamp(base_ts + 10),
        )
    assert result.status == 'diverged_before_period'
    assert result.total_events == 3
    assert result.last_matching is None
    assert result.first_diverged is not None
    assert result.first_diverged.event_identifier is None
    assert result.first_diverged.block_number == 109
    assert result.first_diverged.timestamp == Timestamp(base_ts + 9)
    assert result.first_diverged.tracked_balance == ONE
    assert result.first_diverged.onchain_balance == FVal(2)
    assert result.first_diverged.difference == ONE
    assert len(result.probes) == 1
    assert result.probes[0].event_index == 0
    block_mock.assert_called_once_with(ts=Timestamp(base_ts + 9))
    assert query_mock.call_count == 1

    # 2. Pre-period matches and first in-period event diverges -> last_matching is start probe.
    with (
        patch.object(node, 'get_blocknumber_by_time', return_value=109),
        patch.object(
            node,
            'query_archive_balance',
            side_effect=lambda *, block_number, **_: {
                109: ONE,
                110: FVal(3),  # tracked 2, onchain 3
                120: FVal(4),  # tracked 3, onchain 4
                130: FVal(5),  # tracked 4, onchain 5
            }[block_number],
        ),
    ):
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            from_timestamp=Timestamp(base_ts + 10),
        )
    assert result.status == 'diverged'
    assert result.total_events == 3
    assert result.last_matching is not None
    assert result.last_matching.block_number == 109
    assert result.last_matching.event_identifier is None
    assert result.first_diverged is not None
    assert result.first_diverged.block_number == 110
    assert result.first_diverged.difference == ONE

    # 3. Pre-period matches and end of period matches -> no_divergence.
    with (
        patch.object(node, 'get_blocknumber_by_time', return_value=109),
        patch.object(
            node,
            'query_archive_balance',
            side_effect=lambda *, block_number, **_: {109: ONE, 120: FVal(3)}[block_number],
        ) as query_mock,
    ):
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            from_timestamp=Timestamp(base_ts + 10),
            to_timestamp=Timestamp(base_ts + 20),
        )
    assert result.status == 'no_divergence'
    assert result.total_events == 2
    assert result.last_matching is not None
    assert result.last_matching.block_number == 120
    assert query_mock.call_count == 2

    # 4. Pre-period matches, no events inside [from_timestamp, to_timestamp] -> no_checkpoints.
    with (
        patch.object(node, 'get_blocknumber_by_time', return_value=135),
        patch.object(node, 'query_archive_balance', return_value=FVal(4)),
    ):
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            from_timestamp=Timestamp(base_ts + 40),
        )
    assert result.status == 'no_checkpoints'
    assert result.total_events == 0
    assert result.first_diverged is None
    assert result.last_matching is None
    assert len(result.probes) == 1


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_divergence_checks_period_end_at_to_timestamp(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """When to_timestamp is after the last tracked checkpoint, the balance at to_timestamp
    is compared against the chain so missed movements after the last event are caught."""
    base_ts = 1700000000
    tx_hash = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[(tx_hash, Timestamp(base_ts), 100)],
        )
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=tx_hash,
                    sequence_index=0,
                    timestamp=TimestampMS(base_ts * 1000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                ),
            ],
        )
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    manager = HistoricalBalancesManager(database)
    node = ethereum_manager.node_inquirer
    end_ts = Timestamp(base_ts + 30 * 86400)

    # 1. Start after the only event, end 30 days later where an untracked receive occurred.
    with (
        patch.object(
            node,
            'get_blocknumber_by_time',
            side_effect=lambda *, ts: {Timestamp(base_ts): 100, end_ts: 200}[ts],
        ),
        patch.object(
            node,
            'query_archive_balance',
            side_effect=lambda *, block_number, **_: {100: FVal('10'), 200: FVal('12')}[block_number],  # noqa: E501
        ),
    ):
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            from_timestamp=Timestamp(base_ts + 1),
            to_timestamp=end_ts,
        )
    assert result.status == 'diverged'
    assert result.total_events == 0
    assert result.last_matching is not None
    assert result.last_matching.event_identifier is None
    assert result.last_matching.timestamp == Timestamp(base_ts)
    assert result.last_matching.block_number == 100
    assert result.first_diverged is not None
    assert result.first_diverged.event_identifier is None
    assert result.first_diverged.timestamp == end_ts
    assert result.first_diverged.block_number == 200
    assert result.first_diverged.tracked_balance == FVal('10')
    assert result.first_diverged.onchain_balance == FVal('12')
    assert result.first_diverged.difference == FVal('2')

    # 2. Same window when the chain balance still matches at to_timestamp -> no_divergence.
    with (
        patch.object(
            node,
            'get_blocknumber_by_time',
            side_effect=lambda *, ts: {Timestamp(base_ts): 100, end_ts: 200}[ts],
        ),
        patch.object(node, 'query_archive_balance', return_value=FVal('10')),
    ):
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            from_timestamp=Timestamp(base_ts + 1),
            to_timestamp=end_ts,
        )
    assert result.status == 'no_divergence'
    assert result.total_events == 0
    assert result.first_diverged is None
    assert result.last_matching is not None
    assert result.last_matching.event_identifier is None
    assert result.last_matching.timestamp == end_ts
    assert result.last_matching.block_number == 200

    # 3. Only to_timestamp set: catches divergence after the last tracked event.
    with (
        patch.object(node, 'get_blocknumber_by_time', return_value=200) as block_mock,
        patch.object(
            node,
            'query_archive_balance',
            side_effect=lambda *, block_number, **_: {100: FVal('10'), 200: FVal('12')}[block_number],  # noqa: E501
        ),
    ):
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_ETH,
            to_timestamp=end_ts,
        )
    assert result.status == 'diverged'
    assert result.total_events == 1
    assert result.last_matching is not None
    assert result.last_matching.event_identifier is not None
    assert result.last_matching.block_number == 100
    assert result.first_diverged is not None
    assert result.first_diverged.event_identifier is None
    assert result.first_diverged.timestamp == end_ts
    assert result.first_diverged.block_number == 200
    assert result.first_diverged.difference == FVal('2')
    block_mock.assert_called_once_with(ts=end_ts)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_divergence_token_without_code_at_block_counts_as_zero(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """A token contract with no bytecode at an earlier block (before deployment) counts as a
    zero on-chain balance rather than failing the search with archive_data_unavailable."""
    from web3 import Web3
    from web3.providers.base import BaseProvider

    from rotkehlchen.chain.evm.types import NodeName, WeightedNode
    from rotkehlchen.chain.mixins.rpc_nodes import RPCNode
    from rotkehlchen.types import SupportedBlockchain

    base_ts = 1700000000
    tx_hash = make_evm_tx_hash()
    token = A_STETH.resolve_to_evm_token()
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[(tx_hash, Timestamp(base_ts), 12000000)],
        )
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=tx_hash,
                    sequence_index=0,
                    timestamp=TimestampMS(base_ts * 1000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_STETH,
                    amount=ONE,
                    location_label=TEST_ADDR1,
                ),
            ],
        )
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)

    code_by_block: dict[int, str] = {9193266: '0x', 12000000: '0x6080'}
    balance_by_block: dict[int, str] = {
        9193266: '0x',
        12000000: f'0x{10**18:064x}',
    }

    class ArchiveMockProvider(BaseProvider):
        def make_request(self, method: Any, params: Any) -> Any:
            if method == 'eth_chainId':
                return {'jsonrpc': '2.0', 'id': 1, 'result': '0x1'}
            if method == 'eth_call':
                block = int(params[1], 16)
                return {'jsonrpc': '2.0', 'id': 1, 'result': balance_by_block[block]}
            if method == 'eth_getCode':
                block_param = params[1]
                block = 12000000 if block_param == 'latest' else int(block_param, 16)
                return {'jsonrpc': '2.0', 'id': 1, 'result': code_by_block[block]}
            raise AssertionError(f'Unexpected RPC method: {method}')

    node = ethereum_manager.node_inquirer
    node_info = NodeName(
        name='archive-test',
        endpoint='http://archive.test',
        owned=True,
        blockchain=SupportedBlockchain.ETHEREUM,
    )
    rpc_node = RPCNode(
        rpc_client=Web3(ArchiveMockProvider()),
        is_archive=True,
        is_pruned=False,
    )
    manager = HistoricalBalancesManager(database)
    with (
        patch.dict(node.rpc_mapping, {node_info: rpc_node}, clear=True),
        patch.object(node, 'get_archive_call_order', return_value=[WeightedNode(node_info=node_info, active=True, weight=ONE)]),  # noqa: E501
        patch.object(node, 'get_blocknumber_by_time', return_value=9193266),
        patch.object(node, 'mark_node_failure') as failure_mock,
    ):
        # 1. Start before stETH deployment: no code -> 0 balance matches tracked 0 -> succeeds.
        result = manager.find_onchain_balance_divergence(
            evm_manager=ethereum_manager,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_STETH,
            from_timestamp=Timestamp(base_ts - 86400),
        )
        assert result.status == 'no_divergence'
        assert len(result.probes) == 2
        assert result.probes[0].event.block_number == 9193266
        assert result.probes[0].event.onchain_balance == ZERO
        assert result.probes[0].matches is True
        failure_mock.assert_not_called()

        # 2. If the contract DOES have code at that block, empty output still raises RemoteError.
        code_by_block[9193266] = '0x6080'
        with pytest.raises(RemoteError, match=f'for {token.identifier} at block 9193266'):
            manager.find_onchain_balance_divergence(
                evm_manager=ethereum_manager,
                evm_chain=ChainID.ETHEREUM,
                address=TEST_ADDR1,
                asset=A_STETH,
                from_timestamp=Timestamp(base_ts - 86400),
            )


@pytest.mark.parametrize('rebasing_assets', [frozenset(), frozenset({A_DAI.identifier})])
def test_rebasing_reconciliation_skips_unrelated_events(
        database: DBHandler,
        rebasing_assets: frozenset[str],
) -> None:
    event = _make_balance_event(timestamp=1000)
    event.identifier = 1
    with patch.object(Bucket, 'from_event', wraps=Bucket.from_event) as from_event_mock:
        assert _get_rebasing_reconciliation_points(
            database=database,
            events=[event],
            rebasing_assets=rebasing_assets,
            classify=Bucket.from_event,
        ) == ({}, {})

    from_event_mock.assert_not_called()


def _add_test_evm_transactions(
        database: DBHandler,
        write_cursor: DBCursor,
        transactions: list[tuple[EVMTxHash, Timestamp, int]],
) -> None:
    DBEvmTx(database).add_transactions(
        write_cursor=write_cursor,
        evm_transactions=[EvmTransaction(
            tx_hash=tx_hash,
            chain_id=ChainID.ETHEREUM,
            timestamp=timestamp,
            block_number=block_number,
            from_address=TEST_ADDR1,
            to_address=TEST_ADDR2,
            value=0,
            gas=21000,
            gas_price=1,
            gas_used=21000,
            input_data=b'',
            nonce=idx,
        ) for idx, (tx_hash, timestamp, block_number) in enumerate(transactions)],
        relevant_address=TEST_ADDR1,
    )


def test_rebasing_reconciliation_queries_more_than_sqlite_expression_limit(
        database: DBHandler,
) -> None:
    """Transaction lookup uses chunked IN queries, not an expression-depth-limited OR chain."""
    transaction_count = 1001
    tx_hashes = [make_evm_tx_hash() for _ in range(transaction_count)]
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[
                (tx_hash, Timestamp(idx + 1), idx + 1)
                for idx, tx_hash in enumerate(tx_hashes)
            ],
        )

    events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=TimestampMS((idx + 1) * 1000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_DAI,
        amount=ONE,
        location_label=TEST_ADDR1,
        identifier=idx + 1,
    ) for idx, tx_hash in enumerate(tx_hashes)]

    points, _ = _get_rebasing_reconciliation_points(
        database=database,
        events=events,
        rebasing_assets=frozenset({A_DAI.identifier}),
        classify=Bucket.from_event,
    )

    assert len(points) == transaction_count


def test_rebasing_reconciliation_uses_highest_block_for_same_timestamp(
        database: DBHandler,
) -> None:
    """Sub-second chains can sort a higher block before a lower block at one timestamp."""
    higher_block_tx, lower_block_tx = make_evm_tx_hash(), make_evm_tx_hash()
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[
                (higher_block_tx, Timestamp(1), 101),
                (lower_block_tx, Timestamp(1), 100),
            ],
        )

    events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=sequence_index,
        timestamp=TimestampMS(1000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_DAI,
        amount=ONE,
        location_label=TEST_ADDR1,
        identifier=sequence_index + 1,
    ) for sequence_index, tx_hash in enumerate((higher_block_tx, lower_block_tx))]
    bucket = Bucket.from_event(events[-1])[0][0]

    assert _get_rebasing_reconciliation_points(
        database=database,
        events=events,
        rebasing_assets=frozenset({A_DAI.identifier}),
        classify=Bucket.from_event,
    )[0] == {(2, bucket): 101}


def _get_stale_cache_values(database: DBHandler) -> tuple[int | None, int | None]:
    """Return the stale historical balances cache markers.

    The returned tuple contains:
    - the timestamp from which historical balances need to be recalculated, or None if no
      stale marker exists.
    - the timestamp when that stale marker was last modified, or None if no modification
      marker exists.
    """
    with database.conn.read_ctx() as cursor:
        rows = dict(cursor.execute(
            'SELECT name, value FROM key_value_cache WHERE name IN (?, ?)',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,
             DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value),
        ).fetchall())
    return (
        int(value) if (value := rows.get(DBCacheStatic.STALE_BALANCES_FROM_TS.value)) else None,
        int(value) if (
            value := rows.get(DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value)
        ) else None,
    )


def _assert_resume_from_stale_timestamp(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        expected_from_ts: int,
) -> None:
    """Replaying the stale range clears its start but keeps the history revision."""
    stale_from, revision = _get_stale_cache_values(database)
    assert stale_from == expected_from_ts
    assert revision is not None
    process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=TimestampMS(expected_from_ts),
    )
    assert _get_stale_cache_values(database) == (None, revision)


def test_process_historical_balances_clears_stale_marker(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    cache_key = DBCacheStatic.STALE_BALANCES_FROM_TS.value

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                group_identifier='grp1',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ),
        )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM key_value_cache WHERE name = ?',
            (cache_key,),
        ).fetchone() is not None

    time.sleep(0.01)
    with patch.object(messages_aggregator, 'add_message') as add_message:
        process_historical_balances(database, messages_aggregator)

    add_message.assert_any_call(
        message_type=WSMessageType.HISTORICAL_BALANCE_PROCESSING_COMPLETED,
        data={},
    )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM key_value_cache WHERE name = ?',
            (cache_key,),
        ).fetchone() is None


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.parametrize('has_snapshot', [True, False])
def test_rebasing_change_in_another_profile(
        database: DBHandler,
        enabled: bool,
        has_snapshot: bool,
) -> None:
    """A global flag edit while logged out invalidates this profile's affected history."""
    database.invalidate_outdated_historical_balances()
    spend = _make_balance_event(2000)
    spend.asset = A_DAI
    spend.event_type = HistoryEventType.SPEND
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [_make_balance_event(1000), spend])

    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=not enabled)
    try:
        assert process_historical_balances(database, database.msg_aggregator) is True
        with database.conn.write_ctx() as cursor:
            if not has_snapshot:
                cursor.execute(
                    'DELETE FROM key_value_cache WHERE name = ?',
                    (DBCacheStatic.HISTORICAL_BALANCE_REBASING_ASSETS.value,),
                )
            cursor.execute(
                'DELETE FROM key_value_cache WHERE name = ?',
                (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
            )
        stale_from, previous_revision = _get_stale_cache_values(database)
        assert stale_from is None and previous_revision is not None

        assert GlobalDBHandler.set_asset_flag(
            A_DAI.identifier, AssetFlag.REBASING, enabled=enabled,
        )
        database.invalidate_outdated_historical_balances()
        with database.conn.read_ctx() as cursor:
            assert database.get_static_cache(
                cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            ) == '2000'
        _assert_resume_from_stale_timestamp(database, database.msg_aggregator, 2000)
        assert (revision := _get_stale_cache_values(database)[1]) is not None
        assert revision > previous_revision
        database.invalidate_outdated_historical_balances()
        assert _get_stale_cache_values(database) == (None, revision)
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


def test_add_history_event_marks_balances_stale(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    with database.user_write() as write_cursor:
        assert DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_make_balance_event(timestamp=2000),
        ) is not None

    assert _get_stale_cache_values(database)[1] is not None
    _assert_resume_from_stale_timestamp(database, messages_aggregator, expected_from_ts=2000)


def test_add_history_events_marks_balances_stale_from_min_timestamp(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[_make_balance_event(timestamp=3000), _make_balance_event(timestamp=1000)],
        )

    assert _get_stale_cache_values(database)[1] is not None
    _assert_resume_from_stale_timestamp(database, messages_aggregator, expected_from_ts=1000)


def test_delete_events_and_track_marks_balances_stale_from_deleted_timestamp(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[_make_balance_event(timestamp=1000), _make_balance_event(timestamp=2000)],
        )
    process_historical_balances(database, messages_aggregator)

    with database.user_write() as write_cursor:
        assert events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE timestamp=?',
            where_bindings=(TimestampMS(2000),),
        ) == 1

    assert _get_stale_cache_values(database)[1] is not None
    _assert_resume_from_stale_timestamp(database, messages_aggregator, expected_from_ts=2000)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(1000, '10')]


def test_update_events_and_track_marks_balances_stale_from_updated_timestamp(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[_make_balance_event(timestamp=1000), _make_balance_event(timestamp=2000)],
        )
    process_historical_balances(database, messages_aggregator)

    with database.user_write() as write_cursor:
        assert events_db.update_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE timestamp=?',
            where_bindings=(TimestampMS(2000),),
            set_clause='SET amount=?',
            set_bindings=('7',),
        ) == 1

    assert _get_stale_cache_values(database)[1] is not None
    _assert_resume_from_stale_timestamp(database, messages_aggregator, expected_from_ts=2000)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(1000, '10'), (2000, '17')]


def test_edit_history_event_marks_balances_stale_from_earliest_timestamp(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        assert (event_id := events_db.add_history_event(
            write_cursor=write_cursor,
            event=(event := _make_balance_event(timestamp=3000)),
        )) is not None
    process_historical_balances(database, messages_aggregator)

    event.identifier = event_id
    event.timestamp = TimestampMS(2000)
    event.amount = FVal('15')
    with database.user_write() as write_cursor:
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    assert _get_stale_cache_values(database)[1] is not None
    _assert_resume_from_stale_timestamp(database, messages_aggregator, expected_from_ts=2000)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(2000, '15')]


def test_edit_history_event_notes_only_does_not_mark_balances_stale(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        assert (event_id := events_db.add_history_event(
            write_cursor=write_cursor,
            event=(event := _make_balance_event(timestamp=1000)),
        )) is not None
    process_historical_balances(database, messages_aggregator)

    assert (revision := _get_stale_cache_values(database)[1]) is not None
    event.identifier = event_id
    event.notes = 'Only notes changed'
    with database.user_write() as write_cursor:
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    assert _get_stale_cache_values(database) == (None, revision)


def test_has_unprocessed_events(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test _has_unprocessed_events correctly uses stale marker to determine processing state.

    Conditions tested:
    - stale_value=None + last_processing exists: False (all events evaluated, including
      negative balance skips)
    - last_processing=None (with or without stale_value): query result (never processed)
    - stale_value exists + last_processing exists: filtered query (>= stale_event_ts)
    """
    manager = HistoricalBalancesManager(database)
    stale_cache_key = DBCacheStatic.STALE_BALANCES_FROM_TS.value
    modification_cache_key = DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value

    def add_event(ts: int, asset: Asset = A_ETH) -> None:
        with database.user_write() as write_cursor:
            DBHistoryEvents(database).add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    group_identifier=f'grp_{ts}',
                    sequence_index=0,
                    timestamp=TimestampMS(ts),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=asset,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                ),
            )

    def clear_stale_marker() -> None:
        with database.user_write() as write_cursor:
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name IN (?, ?)',
                (stale_cache_key, modification_cache_key),
            )

    def set_stale_marker(event_ts: int, modification_ts: int) -> None:
        with database.user_write() as write_cursor:
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.STALE_BALANCES_FROM_TS,
                value=str(event_ts),
            )
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
                value=str(modification_ts),
            )

    def set_last_processing(ts: int) -> None:
        with database.user_write() as write_cursor:
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
                value=Timestamp(ts),
            )

    # 1. No events, no stale marker -> False
    clear_stale_marker()
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is False

    # 2. All processed, no modifications (stale=None) -> False
    add_event(1000)
    time.sleep(0.01)
    process_historical_balances(database, messages_aggregator)
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is False

    # 3. All processed including negative balance skip (stale=None) -> False (the fix!)
    clear_stale_marker()
    set_last_processing(ts_now())
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is False

    # 4. Events added, never processed (stale exists, last_processing=None) -> True
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM key_value_cache')
        write_cursor.execute('DELETE FROM event_metrics')
    add_event(2000)
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is True

    # 5. Events added, never processed, no match (wrong asset) -> False
    assert manager._has_unprocessed_events('asset = ?', ['BTC']) is False

    # 5b. Events exist, never processed and no stale marker -> True
    clear_stale_marker()
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is True

    # 6. New events after processing, matches new events -> True
    time.sleep(0.01)
    process_historical_balances(database, messages_aggregator)
    add_event(5000)
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is True

    # 7. New events after processing, query only old events -> False
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(3000)]) is False

    # 8. New ETH events, query BTC -> False
    assert manager._has_unprocessed_events('asset = ?', ['BTC']) is False

    # 9. New events at ts=5000, query ts <= 3000 (before stale_event_ts) -> False
    set_stale_marker(5000, ts_now() * 1000)
    set_last_processing(ts_now() - 1)
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(3000)]) is False

    # 10. Events modified during processing -> True
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM event_metrics WHERE event_identifier IN (SELECT identifier FROM history_events WHERE timestamp >= 5000)')  # noqa: E501
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is True

    # 11. A non-balance metric must not make an event look processed
    with database.user_write() as write_cursor:
        event_identifier = write_cursor.execute(
            'SELECT identifier FROM history_events WHERE timestamp = ?',
            (TimestampMS(5000),),
        ).fetchone()[0]
        write_cursor.execute(
            'INSERT INTO event_metrics(event_identifier, location, location_label, protocol, '
            'metric_key, metric_value, asset, timestamp, sequence_index, sort_key) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                event_identifier,
                LOCATION_ETHEREUM,
                TEST_ADDR1,
                None,
                EventMetricKey.REBASE_YIELD.serialize(),
                '1',
                A_ETH.identifier,
                TimestampMS(5000),
                0,
                5000,
            ),
        )
    assert manager._has_unprocessed_events('timestamp <= ?', [TimestampMS(9999)]) is True


def test_balance_snapshot_during_replay(database: DBHandler) -> None:
    """Finishing a replay while the read pool drains must not certify a partial balance."""
    from rotkehlchen.tasks import historical_balances

    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [
            _make_balance_event(1000, '3'), _make_balance_event(2000, '5'),
        ])
    assert process_historical_balances(database, database.msg_aggregator)
    with (
        patch.object(historical_balances, 'METRICS_BATCH_SIZE', 1),
        patch.object(historical_balances, 'checkpoint', side_effect=TaskCancelledError),
        pytest.raises(TaskCancelledError),
    ):
        process_historical_balances(database, database.msg_aggregator)

    manager = HistoricalBalancesManager(database)
    check = manager._has_unprocessed_events
    query = HistoricalBalancesFilterQuery.make(timestamp=Timestamp(2))

    def finish_before_check(**kwargs: Any) -> bool:
        with ThreadPoolExecutor(max_workers=1) as executor:
            assert executor.submit(
                process_historical_balances, database, database.msg_aggregator,
            ).result(timeout=10)
        # A password change disables new borrows before the existing readers return.
        with patch.object(database.conn, '_read_pool', None):
            return check(**kwargs)

    with patch.object(manager, '_has_unprocessed_events', side_effect=finish_before_check):
        assert manager.get_balances(query) == (True, {A_ETH: FVal(3)})
    assert manager.get_balances(query) == (False, {A_ETH: FVal(8)})


def test_process_historical_balances_resumes_at_exact_millisecond(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                _make_balance_event(timestamp=1000, amount='1'),
                _make_balance_event(timestamp=1500, amount='1'),
            ],
        )

    process_historical_balances(database, messages_aggregator)
    process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=TimestampMS(1500),
    )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(1000, '1'), (1500, '2')]


def test_get_balances_with_unprocessed_events_and_timestamp_filter(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Regression test ensuring FVal timestamp scaling results are int-converted for SQL binding.

    When querying historical balances with a timestamp filter, the timestamp is multiplied by
    scaling_factor, producing an FVal that must be explicitly converted to int before passing
    to SQL to avoid type binding errors.
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                group_identifier='grp_test',
                sequence_index=0,
                timestamp=TimestampMS(1729787659000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                location_label=TEST_ADDR1,
            ),
        )

    filter_query = HistoricalBalancesFilterQuery.make(
        timestamp=Timestamp(1729787659),
        location=LOCATION_ETHEREUM,
    )
    manager = HistoricalBalancesManager(database)
    processing_required, balances = manager.get_balances(filter_query=filter_query)

    assert processing_required is True
    assert balances is None


def test_get_balances_skips_zero_amounts(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test that get_balances excludes assets with zero balance from results."""
    manager = HistoricalBalancesManager(database)

    with database.user_write() as write_cursor:
        # ETH: +10 -10 = 0 (should be excluded), BTC: +5 (should be included)
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                group_identifier='grp1',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                group_identifier='grp2',
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                group_identifier='grp3',
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
            )],
        )

    process_historical_balances(database, messages_aggregator)
    _, balances = manager.get_balances(HistoricalBalancesFilterQuery.make(timestamp=Timestamp(4)))
    assert balances == {A_BTC: FVal('5')}


def test_transfer_updates_sender_and_receiver_buckets(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test TRANSFER/NONE events create metrics for sender and receiver buckets.

    Regular token transfer uses wallet buckets:
    1. Receive 10 ETH -> wallet1 = 10
    2. Transfer 3 ETH to wallet2 -> wallet1 = 7, wallet2 = 3

    Protocol token transfer uses wallet buckets:
    3. Receive 10 Balancer LP -> wallet1 = 10
    4. Transfer 3 LP to wallet2 -> wallet1 = 7, wallet2 = 3

    Protocol tokens from untracked address use wallet bucket:
    5. Receive 5 LP via RECEIVE/NONE -> wallet1 = 12
    """
    balancer_lp_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x5c6Ee304399DBdB9C8Ef030aB642B10820DB8F56'),
        chain_id=ChainID.ETHEREUM,
        protocol=CPT_BALANCER_V2,
    )

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('3'),
                location_label=TEST_ADDR1,
                address=TEST_ADDR2,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=balancer_lp_token,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
                counterparty=CPT_BALANCER_V2,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(4000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=balancer_lp_token,
                amount=FVal('3'),
                location_label=TEST_ADDR1,
                address=TEST_ADDR2,
            ), EvmEvent(  # protocol token from untracked address uses wallet bucket
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(5000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=balancer_lp_token,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, asset, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, metric_value',
        ).fetchall() == [
            (1000, A_ETH.identifier, TEST_ADDR1, None, '10'),  # wallet1: 0 + 10 = 10
            (2000, A_ETH.identifier, TEST_ADDR2, None, '3'),  # wallet2: 0 + 3 = 3
            (2000, A_ETH.identifier, TEST_ADDR1, None, '7'),  # wallet1: 10 - 3 = 7
            (3000, balancer_lp_token.identifier, TEST_ADDR1, None, '10'),  # 0 + 10 = 10
            (4000, balancer_lp_token.identifier, TEST_ADDR2, None, '3'),  # 0 + 3 = 3
            (4000, balancer_lp_token.identifier, TEST_ADDR1, None, '7'),  # 10 - 3 = 7
            (5000, balancer_lp_token.identifier, TEST_ADDR1, None, '12'),  # 7 + 5 = 12
        ]


def test_exchange_transfer_does_not_update_bucket(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test TRANSFER/NONE events in exchange locations don't affect balance buckets."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='kraken-receive',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=FVal('10'),
                location_label='kraken',
            ), HistoryEvent(
                group_identifier='kraken-transfer',
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=FVal('3'),
                location_label='kraken',
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, asset, location_label, metric_value FROM event_metrics '
            'ORDER BY timestamp',
        ).fetchall() == [(1000, A_BTC.identifier, 'kraken', '10')]


def test_hypercore_events_are_kept_out_of_the_hyperevm_wallet_bucket(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """HyperCore and HyperEVM share a location, but only HyperEVM balances are on chain."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='hypercore-receive',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_HYPERLIQUID,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_HYPE,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_HYPERLIQUID,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_HYPE,
                amount=FVal('3'),
                location_label=TEST_ADDR1,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT protocol, metric_value FROM event_metrics WHERE metric_key = ? '
            'ORDER BY timestamp',
            (EventMetricKey.BALANCE.serialize(),),
        ).fetchall() == [(HYPERCORE_BUCKET_PROTOCOL, '10'), (None, '3')]


def test_hypercore_usdc_trade_after_arbitrum_deposit_and_internal_transfer(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """An Arbitrum->Hyperliquid deposit followed by a Perp->Spot internal transfer and a
    HyperCore USDC->HYPE spot trade must not debit bucket_hypercore on the internal transfer
    or trigger a negative balance on the trade.
    """
    arb_usdc = Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831')
    with database.user_write() as write_cursor:
        database.add_asset_identifiers(
            write_cursor=write_cursor,
            asset_identifiers=[arb_usdc.identifier, A_HYPE.identifier],
        )
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(  # Initial Arbitrum USDC balance
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1758026000000),
                    location=LOCATION_ARBITRUM_ONE,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=arb_usdc,
                    amount=FVal('200'),
                    location_label=TEST_ADDR1,
                ),
                EvmEvent(  # Arbitrum -> Hyperliquid bridge deposit
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1758026452000),
                    location=LOCATION_ARBITRUM_ONE,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.BRIDGE,
                    asset=arb_usdc,
                    amount=FVal('168.48'),
                    location_label=TEST_ADDR1,
                    counterparty='hyperliquid',
                ),
                AssetMovement(  # HyperCore deposit AssetMovement
                    location=LOCATION_HYPERLIQUID,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1758026455193),
                    asset=arb_usdc,
                    amount=FVal('168.48'),
                    unique_id='hl-deposit-1',
                    location_label=TEST_ADDR1,
                ),
                HistoryEvent(  # HyperCore accountClassTransfer (Perp -> Spot)
                    group_identifier='hl-internal-transfer-1',
                    sequence_index=0,
                    timestamp=TimestampMS(1758026500000),
                    location=LOCATION_HYPERLIQUID,
                    event_type=HistoryEventType.TRANSFER,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=arb_usdc,
                    amount=FVal('168.48'),
                    location_label=TEST_ADDR1,
                    notes='Hyperliquid internal transfer',
                ),
                SwapEvent(  # HyperCore spot trade spending USDC
                    group_identifier='hl-spot-trade-1',
                    sequence_index=0,
                    timestamp=TimestampMS(1758027310482),
                    location=LOCATION_HYPERLIQUID,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=arb_usdc,
                    amount=FVal('80.52352'),
                    location_label=TEST_ADDR1,
                ),
                SwapEvent(  # HyperCore spot trade receiving HYPE
                    group_identifier='hl-spot-trade-1',
                    sequence_index=1,
                    timestamp=TimestampMS(1758027310482),
                    location=LOCATION_HYPERLIQUID,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_HYPE,
                    amount=FVal('2'),
                    location_label=TEST_ADDR1,
                ),
            ],
        )

    match_asset_movements(database=database)
    process_historical_balances(database, messages_aggregator)

    assert DataIssuesManager(database).list_issues() == []

    with database.conn.read_ctx() as cursor:
        hl_usdc_metrics = cursor.execute(
            'SELECT protocol, metric_value FROM event_metrics '
            'WHERE metric_key = ? AND location = ? AND location_label = ? AND asset = ? '
            'ORDER BY timestamp, sequence_index',
            (
                EventMetricKey.BALANCE.serialize(),
                LOCATION_HYPERLIQUID,
                TEST_ADDR1,
                arb_usdc.identifier,
            ),
        ).fetchall()
    assert hl_usdc_metrics == [
        (HYPERCORE_BUCKET_PROTOCOL, '168.48'),
        (HYPERCORE_BUCKET_PROTOCOL, '87.95648'),
    ]


def test_single_exchange_null_location_label_merges_into_single_bucket(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Legacy exchange events with location_label=None must share the single exchange bucket
    when only one account label exists for that exchange, avoiding split-bucket negative balances.
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700000000000),
                    asset=A_USDC,
                    amount=FVal('100'),
                    unique_id='bybit-deposit-1',
                    location_label='Bybit 1',
                ),
                SwapEvent(  # Legacy trade with location_label=None
                    group_identifier='bybit-legacy-trade-1',
                    sequence_index=0,
                    timestamp=TimestampMS(1700001000000),
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_USDC,
                    amount=FVal('5.157325'),
                    location_label=None,
                ),
                SwapEvent(
                    group_identifier='bybit-legacy-trade-1',
                    sequence_index=1,
                    timestamp=TimestampMS(1700001000000),
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_ETH,
                    amount=FVal('0.0025'),
                    location_label=None,
                ),
            ],
        )

    process_historical_balances(database, messages_aggregator)

    assert DataIssuesManager(database).list_issues() == []
    with database.conn.read_ctx() as cursor:
        bybit_usdc_metrics = cursor.execute(
            'SELECT location_label, metric_value FROM event_metrics '
            'WHERE metric_key = ? AND location = ? AND asset = ? '
            'ORDER BY timestamp, sequence_index',
            (EventMetricKey.BALANCE.serialize(), LOCATION_BYBIT, A_USDC.identifier),
        ).fetchall()
    assert bybit_usdc_metrics == [
        ('Bybit 1', '100'),
        ('Bybit 1', '94.842675'),
    ]

    # Cross-surface parity: trace_bucket must include the NULL-labeled trade in 'Bybit 1'
    trace = trace_bucket(
        database=database,
        bucket=Bucket(
            location=LOCATION_BYBIT,
            location_label='Bybit 1',
            protocol=None,
            asset=A_USDC.identifier,
        ),
        offset=0,
    )
    assert trace['summary']['final_balance'] == '94.842675'
    assert trace['summary']['stored_balance_mismatches'] == 0
    assert trace['summary']['effects_total'] == 2

    # Cross-surface parity: process_cost_basis must also merge the NULL-labeled swap into 'Bybit 1'
    from rotkehlchen.tasks.cost_basis import process_cost_basis
    from rotkehlchen.types import Price
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as ph_mock:
        ph_mock.return_value.query_historical_price.return_value = Price(FVal('1'))
        process_cost_basis(database, messages_aggregator)

    missing_cb_issues = [
        issue for issue in DataIssuesManager(database).list_issues()
        if issue.kind == IssueKind.MISSING_COST_BASIS
    ]
    assert missing_cb_issues == []
    with database.conn.read_ctx() as cursor:
        cb_labels = [
            row[0] for row in cursor.execute(
                'SELECT location_label FROM event_cost_basis WHERE location = ?',
                (LOCATION_BYBIT,),
            )
        ]
    assert cb_labels == ['Bybit 1', 'Bybit 1', 'Bybit 1']


def test_exchange_credential_change_marks_stale_and_rebuilds_null_label_buckets(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Adding or removing an exchange credential marks balances and cost basis stale and
    rebuilds previously merged NULL-labeled exchange buckets without any new history events.
    """
    from rotkehlchen.types import ApiSecret
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700000000000),
                    asset=A_USDC,
                    amount=FVal('100'),
                    unique_id='bybit-cred-dep-1',
                    location_label='Bybit 1',
                ),
                SwapEvent(
                    group_identifier='bybit-cred-trade-1',
                    sequence_index=0,
                    timestamp=TimestampMS(1700001000000),
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_USDC,
                    amount=FVal('10'),
                    location_label=None,
                ),
            ],
        )

    process_historical_balances(database, messages_aggregator)
    assert DataIssuesManager(database).list_issues() == []

    # Connecting a second Bybit account changes single_exchange_labels without adding events
    conn_id = database.add_exchange(
        name='Bybit 2',
        connector=LOCATION_BYBIT,
        api_key=ApiKey('test-key'),
        api_secret=ApiSecret(b'test-secret'),
    )
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) == '0'
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == '0'

    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(1700001000000))
    issues = DataIssuesManager(database).list_issues()
    assert len(issues) == 1
    assert issues[0].kind == IssueKind.NEGATIVE_BALANCE
    assert issues[0].location == LOCATION_BYBIT
    assert issues[0].location_label == ''

    # Removing the second Bybit account marks stale and restores the merged single bucket
    with database.user_write() as write_cursor:
        database.remove_exchange(write_cursor=write_cursor, identifier=conn_id)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) == '0'
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == '0'

    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(1700001000000))
    assert [
        issue for issue in DataIssuesManager(database).list_issues()
        if issue.state != IssueState.RESOLVED
    ] == []


def test_single_exchange_null_location_label_incremental_matches_cold_rebuild(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Incremental runs must rebuild cleanly when an exchange transitions from 0 -> 1 label
    or 1 -> 2 labels, matching a cold rebuild without stale NULL buckets or double-counting.
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700000000000),
                    asset=A_USDC,
                    amount=FVal('100'),
                    unique_id='bybit-inc-legacy-1',
                    location_label=None,
                ),
            ],
        )
    process_historical_balances(database, messages_aggregator)

    # Transition 0 -> 1 label with incremental from_ts
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700001000000),
                    asset=A_USDC,
                    amount=FVal('50'),
                    unique_id='bybit-inc-labeled-1',
                    location_label='Bybit 1',
                ),
            ],
        )
    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(1700001000000))

    # Subsequent incremental run with unchanged single_exchange_labels must not double-count
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700002000000),
                    asset=A_USDC,
                    amount=FVal('10'),
                    unique_id='bybit-inc-labeled-2',
                    location_label='Bybit 1',
                ),
            ],
        )
    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(1700002000000))

    with database.conn.read_ctx() as cursor:
        after_single = cursor.execute(
            'SELECT location_label, metric_value FROM event_metrics '
            'WHERE metric_key = ? AND location = ? AND asset = ? '
            'ORDER BY timestamp',
            (EventMetricKey.BALANCE.serialize(), LOCATION_BYBIT, A_USDC.identifier),
        ).fetchall()
    assert after_single == [
        ('Bybit 1', '100'),
        ('Bybit 1', '150'),
        ('Bybit 1', '160'),
    ]

    # Transition 1 -> 2 labels with incremental from_ts must match a cold rebuild
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700003000000),
                    asset=A_USDC,
                    amount=FVal('25'),
                    unique_id='bybit-inc-labeled-acc2',
                    location_label='Bybit 2',
                ),
            ],
        )
    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(1700003000000))
    with database.conn.read_ctx() as cursor:
        after_multi_incremental = cursor.execute(
            'SELECT location_label, metric_value FROM event_metrics '
            'WHERE metric_key = ? AND location = ? AND asset = ? '
            'ORDER BY timestamp',
            (EventMetricKey.BALANCE.serialize(), LOCATION_BYBIT, A_USDC.identifier),
        ).fetchall()

    process_historical_balances(database, messages_aggregator)
    with database.conn.read_ctx() as cursor:
        after_multi_cold = cursor.execute(
            'SELECT location_label, metric_value FROM event_metrics '
            'WHERE metric_key = ? AND location = ? AND asset = ? '
            'ORDER BY timestamp',
            (EventMetricKey.BALANCE.serialize(), LOCATION_BYBIT, A_USDC.identifier),
        ).fetchall()
    assert after_multi_incremental == after_multi_cold == [
        (None, '100'),
        ('Bybit 1', '50'),
        ('Bybit 1', '60'),
        ('Bybit 2', '25'),
    ]


def test_multi_exchange_null_location_label_is_not_merged(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """When an exchange has multiple distinct labels, location_label=None must stay separate
    rather than guessing which exchange account owns it.
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700000000000),
                    asset=A_USDC,
                    amount=FVal('100'),
                    unique_id='bybit-deposit-acc1',
                    location_label='Bybit 1',
                ),
                AssetMovement(
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1700000500000),
                    asset=A_USDC,
                    amount=FVal('50'),
                    unique_id='bybit-deposit-acc2',
                    location_label='Bybit 2',
                ),
                SwapEvent(
                    group_identifier='bybit-ambiguous-trade',
                    sequence_index=0,
                    timestamp=TimestampMS(1700001000000),
                    location=LOCATION_BYBIT,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_USDC,
                    amount=FVal('10'),
                    location_label=None,
                ),
            ],
        )

    process_historical_balances(database, messages_aggregator)

    issues = DataIssuesManager(database).list_issues()
    assert len(issues) == 1
    assert issues[0].kind == IssueKind.NEGATIVE_BALANCE
    assert issues[0].location == LOCATION_BYBIT
    assert issues[0].location_label == ''


def test_deposit_to_protocol_updates_wallet_and_protocol_buckets(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test DEPOSIT/DEPOSIT_TO_PROTOCOL and WITHDRAWAL/WITHDRAW_FROM_PROTOCOL events.

    1. Receive 10 ETH -> wallet = 10
    2. Deposit 5 ETH to Aave -> wallet = 5, Aave = 5
    3. Withdraw 2 ETH from Aave -> wallet = 7, Aave = 3
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
                counterparty=CPT_AAVE_V3,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                asset=A_ETH,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
                counterparty=CPT_AAVE_V3,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, protocol NULLS FIRST',
        ).fetchall() == [
            (1000, TEST_ADDR1, None, '10'),  # wallet: 0 + 10 = 10
            (2000, TEST_ADDR1, None, '5'),  # wallet: 10 - 5 = 5
            (2000, TEST_ADDR1, CPT_AAVE_V3, '5'),  # protocol: 0 + 5 = 5
            (3000, TEST_ADDR1, None, '7'),  # wallet: 5 + 2 = 7
            (3000, TEST_ADDR1, CPT_AAVE_V3, '3'),  # protocol: 5 - 2 = 3
        ]


def test_borrowed_assets_can_be_spent_from_wallet(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Borrowed assets land in the wallet bucket, and repaying takes them back from it."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.GENERATE_DEBT,
                asset=A_USDC,
                amount=FVal('1500'),
                location_label=TEST_ADDR1,
                counterparty=CPT_CURVE,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_USDC,
                amount=FVal('1000'),
                location_label=TEST_ADDR1,
                counterparty=CPT_ONEINCH_V5,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.PAYBACK_DEBT,
                asset=A_USDC,
                amount=FVal('500'),
                location_label=TEST_ADDR1,
                counterparty=CPT_CURVE,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, protocol, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(1000, None, '1500'), (2000, None, '500'), (3000, None, '0')]
    assert DataIssuesManager(database).list_issues() == []


def test_empty_counterparty_does_not_create_protocol_bucket(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test that dual and single protocol events use the wallet without a counterparty."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH,
                amount=FVal('3'),
                location_label=TEST_ADDR1,
                counterparty='',
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.GENERATE_DEBT,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=TEST_ADDR1,
                counterparty='',
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp',
        ).fetchall() == [
            (1000, TEST_ADDR1, None, '10'),
            (2000, TEST_ADDR1, None, '7'),
            (3000, TEST_ADDR1, None, '8'),
        ]


def test_staking_deposit_and_withdraw_updates_wallet_and_protocol_buckets(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test STAKING DEPOSIT_ASSET and REMOVE_ASSET events.

    1. Receive 10 ETH -> wallet = 10
    2. Stake 4 ETH to Eigenlayer -> wallet = 6, Eigenlayer = 4
    3. Unstake 2 ETH from Eigenlayer -> wallet = 8, Eigenlayer = 2
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal('4'),
                location_label=TEST_ADDR1,
                counterparty=CPT_EIGENLAYER,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.REMOVE_ASSET,
                asset=A_ETH,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
                counterparty=CPT_EIGENLAYER,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, protocol NULLS FIRST',
        ).fetchall() == [
            (1000, TEST_ADDR1, None, '10'),  # wallet: 0 + 10 = 10
            (2000, TEST_ADDR1, None, '6'),  # wallet: 10 - 4 = 6
            (2000, TEST_ADDR1, CPT_EIGENLAYER, '4'),  # protocol: 0 + 4 = 4
            (3000, TEST_ADDR1, None, '8'),  # wallet: 6 + 2 = 8
            (3000, TEST_ADDR1, CPT_EIGENLAYER, '2'),  # protocol: 4 - 2 = 2
        ]


def test_treat_eth2_as_eth_setting_combines_balance_buckets(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test the treat_eth2_as_eth setting maps ETH2 events to the ETH balance bucket."""
    with database.user_write() as write_cursor:
        database.set_settings(write_cursor, ModifiableDBSettings(treat_eth2_as_eth=True))
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='eth_receive',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label='Kraken',
            ), HistoryEvent(
                group_identifier='eth2_spend',
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH2,
                amount=FVal('4'),
                location_label='Kraken',
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location_label, asset, metric_value FROM event_metrics '
            'ORDER BY timestamp',
        ).fetchall() == [
            (1000, 'Kraken', A_ETH.identifier, '10'),
            (2000, 'Kraken', A_ETH.identifier, '6'),
        ]


def test_kraken_staking_lock_does_not_change_balance(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test Kraken staking lock/unlock events don't affect the exchange account balance."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='kraken_receive',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label='Kraken',
            ), HistoryEvent(
                group_identifier='kraken_stake',
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal('4'),
                location_label='Kraken',
            ), HistoryEvent(
                group_identifier='kraken_unstake',
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.REMOVE_ASSET,
                asset=A_ETH,
                amount=FVal('2'),
                location_label='Kraken',
            ), HistoryEvent(
                group_identifier='kraken_staking_reward',
                sequence_index=0,
                timestamp=TimestampMS(4000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.REWARD,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label='Kraken',
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp',
        ).fetchall() == [
            (1000, 'Kraken', None, '10'),
            (4000, 'Kraken', None, '10.5'),
        ]


def test_wrapped_deposit_and_redeem_updates_wallet_bucket(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test DEPOSIT_FOR_WRAPPED and REDEEM_WRAPPED with protocol assets.

    Simulates Balancer LP token flow through Aura Finance gauge:
    1. Receive 10 LP from Balancer -> wallet bucket = 10
    2. Deposit 6 LP into Aura -> wallet bucket = 4
    3. Redeem 3 LP from Aura -> wallet bucket = 7
    """
    balancer_lp_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x5c6Ee304399DBdB9C8Ef030aB642B10820DB8F56'),
        chain_id=ChainID.ETHEREUM,
        protocol=CPT_BALANCER_V2,
    )

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=balancer_lp_token,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
                counterparty=CPT_BALANCER_V2,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=balancer_lp_token,
                amount=FVal('6'),
                location_label=TEST_ADDR1,
                counterparty=CPT_AURA_FINANCE,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
                asset=balancer_lp_token,
                amount=FVal('3'),
                location_label=TEST_ADDR1,
                counterparty=CPT_AURA_FINANCE,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, protocol',
        ).fetchall() == [
            (1000, TEST_ADDR1, None, '10'),  # 0 + 10 = 10
            (2000, TEST_ADDR1, None, '4'),  # 10 - 6 = 4
            (3000, TEST_ADDR1, None, '7'),  # 4 + 3 = 7
        ]


def test_lido_csm_bond_is_tracked_as_steth_for_all_asset_forms(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """The Lido CSM bond is always held as stETH, so deposits of ETH or wstETH and claims as
    wstETH or a withdrawal request convert in the wallet and only move stETH in the bond.

    1. Receive 10 ETH -> ETH wallet = 10
    2. Deposit 4 ETH, converted to 4 stETH -> ETH wallet = 6, bond = 4
    3. Deposit 3 wstETH, unwrapped to 3.5 stETH -> wstETH wallet = 0, bond = 7.5
    4. Claim 1 stETH -> stETH wallet = 1, bond = 6.5
    5. Claim 2.5 stETH as 2 wstETH -> stETH wallet = 1, wstETH wallet = 2, bond = 4
    6. Claim 4 stETH as a withdrawal request -> stETH wallet = 1, bond = 0
    """
    def make_event(
            tx_ref: EVMTxHash,
            sequence_index: int,
            timestamp: int,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            asset: Asset,
            amount: str,
    ) -> EvmEvent:
        return EvmEvent(
            tx_ref=tx_ref,
            sequence_index=sequence_index,
            timestamp=TimestampMS(timestamp),
            location=LOCATION_ETHEREUM,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=FVal(amount),
            location_label=TEST_ADDR1,
            counterparty=CPT_LIDO_CSM,
        )

    receive, spend = HistoryEventType.RECEIVE, HistoryEventType.SPEND
    deposit, withdrawal = HistoryEventType.DEPOSIT, HistoryEventType.WITHDRAWAL
    none, wrapped_in = HistoryEventSubType.NONE, HistoryEventSubType.RECEIVE_WRAPPED
    wrap, to_protocol = HistoryEventSubType.DEPOSIT_FOR_WRAPPED, HistoryEventSubType.DEPOSIT_TO_PROTOCOL  # noqa: E501
    unwrap, return_wrapped = HistoryEventSubType.REDEEM_WRAPPED, HistoryEventSubType.RETURN_WRAPPED
    from_protocol = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
    eth_tx, wsteth_tx, wsteth_claim_tx, request_tx = (make_evm_tx_hash() for _ in range(4))
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                make_event(make_evm_tx_hash(), 0, 1000, receive, none, A_ETH, '10'),
                # ETH deposit
                make_event(eth_tx, 0, 2000, deposit, wrap, A_ETH, '4'),
                make_event(eth_tx, 1, 2000, receive, wrapped_in, A_STETH, '4'),
                make_event(eth_tx, 2, 2000, deposit, to_protocol, A_STETH, '4'),
                # wstETH deposit
                make_event(wsteth_tx, 0, 3000, receive, none, A_WSTETH, '3'),
                make_event(wsteth_tx, 1, 3000, spend, return_wrapped, A_WSTETH, '3'),
                make_event(wsteth_tx, 2, 3000, withdrawal, unwrap, A_STETH, '3.5'),
                make_event(wsteth_tx, 3, 3000, deposit, to_protocol, A_STETH, '3.5'),
                # stETH claim
                make_event(make_evm_tx_hash(), 0, 4000, withdrawal, from_protocol, A_STETH, '1'),
                # wstETH claim
                make_event(wsteth_claim_tx, 0, 5000, withdrawal, from_protocol, A_STETH, '2.5'),
                make_event(wsteth_claim_tx, 1, 5000, deposit, wrap, A_STETH, '2.5'),
                make_event(wsteth_claim_tx, 2, 5000, receive, wrapped_in, A_WSTETH, '2'),
                # withdrawal request claim
                make_event(request_tx, 0, 6000, withdrawal, from_protocol, A_STETH, '4'),
                make_event(request_tx, 1, 6000, spend, return_wrapped, A_STETH, '4'),
            ],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        balances = {
            (asset, protocol): metric_value
            for asset, protocol, metric_value in cursor.execute(
                'SELECT asset, protocol, metric_value FROM event_metrics ORDER BY sort_key',
            )
        }

    assert balances == {
        (A_ETH.identifier, None): '6',
        (A_STETH.identifier, None): '1',
        (A_WSTETH.identifier, None): '2',
        (A_STETH.identifier, CPT_LIDO_CSM): '0',
    }


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('with_deposit', [False, True])
def test_profit_preserves_customized_withdrawal(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        with_deposit: bool,
) -> None:
    """A missing or partial deposit must not turn a user's edit into permanent yield."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        if with_deposit:
            events_db.add_history_events(write_cursor, [
                _make_balance_event(1000, '3'),
                _liquity_event(2000, '3', deposit=True),
            ])

        withdrawal = _liquity_event(3000, '4')
        withdrawal.notes = (note := 'Return 4 ETH of principal')
        withdrawal_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=withdrawal,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    for enabled in (True, False):
        if not enabled:
            with database.user_write() as write_cursor:
                database.set_settings(write_cursor, ModifiableDBSettings(
                    auto_create_profit_events=False,
                ))

        assert process_historical_balances(database, messages_aggregator)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT identifier, type, subtype, amount, notes, sequence_index, value '
                'FROM history_events LEFT JOIN history_events_mappings '
                'ON parent_identifier=identifier WHERE timestamp=?',
                (3000,),
            ).fetchall() == [(
                withdrawal_id, 'withdrawal', 'withdraw from protocol', '4', note, 0,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            )]
        issue, = DataIssuesManager(database).list_issues()
        assert issue.kind == IssueKind.NEGATIVE_BALANCE
        assert issue.payload['event_identifier'] == withdrawal_id


@pytest.mark.parametrize('db_settings', [
    {'auto_create_profit_events': True},
    {'auto_create_profit_events': False},
])
def test_synthetic_profit_event_when_protocol_withdrawal_exceeds_deposit(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        db_settings: dict,
) -> None:
    """Test synthetic profit event creation when withdrawing more than deposited.

    When WITHDRAWAL/WITHDRAW_FROM_PROTOCOL or STAKING/REMOVE_ASSET events withdraw more
    than the protocol bucket balance (due to yield earned), a synthetic RECEIVE/REWARD
    event is created for the difference (only if auto_create_profit_events is enabled).

    1. Receive 10 ETH -> wallet = 10
    2. Deposit 5 ETH to Liquity -> wallet = 5, Liquity = 5
    3. Withdraw 5.1 ETH from Liquity (earned 0.1 ETH yield):
       - If enabled: Profit event created, withdrawal amount adjusted
       - If disabled: No profit event, withdrawal unchanged
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
                counterparty=CPT_LIQUITY,
            ), EvmEvent(
                tx_ref=(tx_hash := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                asset=A_ETH,
                amount=FVal('5.1'),
                location_label=TEST_ADDR1,
                counterparty=CPT_LIQUITY,
                notes='Withdraw 5.1 ETH from Liquity',
            ), EvmEvent(
                tx_ref=tx_hash,
                sequence_index=1,  # event with sequence index immediately after the withdrawal
                # to ensure indexes are incremented for multiple sequential events without error.
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ZERO,
                location_label=TEST_ADDR1,
            )],
        )

    for _ in range(2):  # Ensure a second run gets the same result.
        process_historical_balances(database, messages_aggregator)

        with database.conn.read_ctx() as cursor:
            if db_settings['auto_create_profit_events'] is True:
                assert cursor.execute(
                    'SELECT he.amount, he.sequence_index, he.notes, hem.value '
                    'FROM history_events he '
                    'LEFT JOIN history_events_mappings hem ON he.identifier = hem.parent_identifier '  # noqa: E501
                    'ORDER BY he.timestamp, he.sequence_index',
                ).fetchall() == [
                    ('10', 0, None, None),  # receive 10 ETH
                    ('5', 0, None, None),  # deposit 5 ETH
                    ('0.1', 0, 'Profit earned from ETH in liquity', 2),  # synthetic profit event (state=2 virtual)  # noqa: E501
                    ('5', 1, 'Withdraw 5 ETH from Liquity', None),  # withdrawal adjusted
                    ('0', 2, None, None),  # informational event
                ]
            else:
                assert cursor.execute(
                    'SELECT amount, sequence_index, notes FROM history_events '
                    'ORDER BY timestamp, sequence_index',
                ).fetchall() == [
                    ('10', 0, None),  # receive 10 ETH
                    ('5', 0, None),  # deposit 5 ETH
                    ('5.1', 0, 'Withdraw 5.1 ETH from Liquity'),  # withdrawal unchanged
                    ('0', 1, None),  # informational event unchanged
                ]


@pytest.mark.parametrize('db_settings', [
    {'auto_create_profit_events': True},
    {'auto_create_profit_events': False},
])
def test_profit_event_when_protocol_withdrawal_amount_is_all_profit(
        database: DBHandler,
        db_settings: dict,
) -> None:
    """Test the profit event when withdrawing from a protocol when the full withdrawal amount
    is all profit. This can happen when the deposit event is missing, or if all the deposited
    funds have been withdrawn earlier but now the profit earned is being withdrawn.

    In these cases, the entire withdrawal amount is treated as profit/yield by converting the
    withdrawal event into a profit event (only if auto_create_profit_events is enabled).

    1. Withdraw 5 ETH from Liquity (no prior deposit tracked):
       - Interest event created: Liquity = 0 + 5 = 5
       - Withdrawal processed: wallet = 0 + 5 = 5, Liquity = 5 - 5 = 0
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                asset=A_ETH,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
                counterparty=CPT_LIQUITY,
            ),
        )

    with patch.object(database.msg_aggregator, 'add_message') as msg_mock:
        process_historical_balances(database, database.msg_aggregator)

    with database.conn.read_ctx() as cursor:
        if db_settings['auto_create_profit_events'] is True:
            assert WSMessageType.NEGATIVE_BALANCE_DETECTED not in [
                x.kwargs['message_type'] for x in msg_mock.call_args_list
            ]
            assert cursor.execute(
                'SELECT he.amount, he.sequence_index, he.notes, hem.value '
                'FROM history_events he '
                'LEFT JOIN history_events_mappings hem ON he.identifier = hem.parent_identifier '
                'ORDER BY he.timestamp, he.sequence_index',
            ).fetchall() == [
                ('5', 0, 'Profit earned from ETH in liquity', 2),  # converted to profit event
            ]
        else:
            assert WSMessageType.NEGATIVE_BALANCE_DETECTED in [
                x.kwargs['message_type'] for x in msg_mock.call_args_list
            ]  # negative balance detected since no profit event created
            assert cursor.execute(
                'SELECT amount, sequence_index, type, subtype FROM history_events',
            ).fetchall() == [
                ('5', 0, 'withdrawal', 'withdraw from protocol'),  # unchanged withdrawal
            ]


def test_weth_wrap_then_swap_updates_wallet_buckets(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test ETH wrapping followed by WETH swap updates the wallet WETH bucket.

    1. Receive 1 ETH -> ETH wallet = 1
    2. Wrap 1 ETH -> ETH wallet = 0, WETH wallet bucket = 1
    3. Swap 1 WETH for 3000 DAI -> WETH wallet bucket = 0, DAI wallet = 3000

    This guards against wrapped assets being routed to the event protocol bucket instead of
    the wallet bucket.
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=(wrap_hash := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=A_ETH,
                amount=ONE,
                location_label=TEST_ADDR1,
                counterparty=CPT_WETH,
            ), EvmEvent(
                tx_ref=wrap_hash,
                sequence_index=1,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_WETH,
                amount=ONE,
                location_label=TEST_ADDR1,
                counterparty=CPT_WETH,
            ), EvmEvent(
                tx_ref=(swap_hash := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_WETH,
                amount=ONE,
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=swap_hash,
                sequence_index=1,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                amount=FVal('3000'),
                location_label=TEST_ADDR1,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, asset, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, asset, protocol NULLS FIRST, metric_value',
        ).fetchall() == [
            (1000, A_ETH.identifier, TEST_ADDR1, None, '1'),
            (2000, A_ETH.identifier, TEST_ADDR1, None, '0'),
            (2000, A_WETH.identifier, TEST_ADDR1, None, '1'),
            (3000, A_DAI.identifier, TEST_ADDR1, None, '3000'),
            (3000, A_WETH.identifier, TEST_ADDR1, None, '0'),
        ]


def test_cowswap_native_deposit_then_swap_updates_wallet_bucket_once(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test that a CowSwap native asset order deposit does not affect its wallet bucket.

    CowSwap decodes the native asset flow as two separate transactions: first a PLACE_ORDER
    deposit, then the actual trade. The trade accounts for the full deposited amount, so applying
    the deposit too would deduct the native asset twice.
    """
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('25'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.PLACE_ORDER,
                asset=A_ETH,
                amount=FVal('24.311042505395616962'),
                location_label=TEST_ADDR1,
                counterparty=CPT_COWSWAP,
            ), EvmEvent(
                tx_ref=(swap_hash := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal('24.304521595868826446'),
                location_label=TEST_ADDR1,
                counterparty=CPT_COWSWAP,
            ), EvmEvent(
                tx_ref=swap_hash,
                sequence_index=1,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDC,
                amount=FVal('40690.637506'),
                location_label=TEST_ADDR1,
                counterparty=CPT_COWSWAP,
            ), EvmEvent(
                tx_ref=swap_hash,
                sequence_index=2,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.006520909526790516'),
                location_label=TEST_ADDR1,
                counterparty=CPT_COWSWAP,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, asset, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, sequence_index',
        ).fetchall() == [
            (1000, A_ETH.identifier, TEST_ADDR1, None, '25'),
            (3000, A_ETH.identifier, TEST_ADDR1, None, '0.695478404131173554'),
            (3000, A_USDC.identifier, TEST_ADDR1, None, '40690.637506'),
            (3000, A_ETH.identifier, TEST_ADDR1, None, '0.688957494604383038'),
        ]


@pytest.mark.parametrize('return_subtype', [
    HistoryEventSubType.REFUND,
    HistoryEventSubType.CANCEL_ORDER,
])
def test_cowswap_native_deposit_then_return_does_not_update_wallet_bucket(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        return_subtype: HistoryEventSubType,
) -> None:
    """Test that refunded or cancelled CowSwap orders leave the wallet bucket unchanged."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('25'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.PLACE_ORDER,
                asset=A_ETH,
                amount=FVal('11'),
                location_label=TEST_ADDR1,
                counterparty=CPT_COWSWAP,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=return_subtype,
                asset=A_ETH,
                amount=FVal('11'),
                location_label=TEST_ADDR1,
                counterparty=CPT_COWSWAP,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, asset, location_label, protocol, metric_value FROM event_metrics',
        ).fetchall() == [(1000, A_ETH.identifier, TEST_ADDR1, None, '25')]


def test_protocol_token_spend_from_wallet_bucket(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test non-trade OUT event deducts from the wallet bucket for protocol tokens.

    1. Receive 10 Balancer LP via RECEIVE_WRAPPED -> wallet bucket = 10
    2. Spend 3 LP via SPEND/NONE -> wallet bucket = 7
    """
    balancer_lp_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x5c6Ee304399DBdB9C8Ef030aB642B10820DB8F56'),
        chain_id=ChainID.ETHEREUM,
        protocol=CPT_BALANCER_V2,
    )

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=balancer_lp_token,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
                counterparty=CPT_BALANCER_V2,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=balancer_lp_token,
                amount=FVal('3'),
                location_label=TEST_ADDR1,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, asset, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, metric_value',
        ).fetchall() == [
            (1000, balancer_lp_token.identifier, TEST_ADDR1, None, '10'),
            (2000, balancer_lp_token.identifier, TEST_ADDR1, None, '7'),
        ]


def test_staking_protocol_lp_token_received_from_untracked_address(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test staking a protocol LP token that was received via RECEIVE/NONE from untracked address.

    When a protocol LP token (e.g., HOP LP) is received from an untracked address, it goes into
    the wallet bucket. When later staking that token, the withdrawal comes from the wallet bucket
    and the protocol bucket gets the explicit custody increase.

    1. Receive 10 HOP LP via RECEIVE/NONE -> wallet bucket = 10
    2. Stake 5 HOP LP to HOP -> wallet bucket = 5, hop bucket = 5
    """
    hop_lp_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x5C2048094bAaDe483D0b1DA85c3Da6200A88a849'),
        chain_id=ChainID.ETHEREUM,
        protocol=CPT_HOP,
    )

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=hop_lp_token,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=hop_lp_token,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
                counterparty=CPT_HOP,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location_label, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, protocol',
        ).fetchall() == [
            (1000, TEST_ADDR1, None, '10'),  # wallet bucket: 0 + 10 = 10
            (2000, TEST_ADDR1, None, '5'),  # wallet bucket: 10 - 5 = 5
            (2000, TEST_ADDR1, CPT_HOP, '5'),  # hop bucket: 0 + 5 = 5
        ]


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('later_upgrade', [False, True])
def test_successive_asset_upgrades(
        database: DBHandler,
        later_upgrade: bool,
) -> None:
    """Two replacements must share a balance and leave it valid for the next scoped pass."""
    current, middle, original = 'upgrade-v3', 'upgrade-v2', 'upgrade-v1'
    for identifier, target in (
        (current, None),
        (middle, None if later_upgrade else current),
        (original, middle),
    ):
        GlobalDBHandler.add_asset(CryptoAsset.initialize(
            identifier=identifier,
            name=identifier,
            symbol=identifier,
            asset_type=AssetType.OWN_CHAIN,
            swapped_for=CryptoAsset(target) if target is not None else None,
        ))

    with database.user_write() as write_cursor:
        database.add_asset_identifiers(write_cursor, [original, middle, current])
        events = []
        for idx, identifier in enumerate((original, middle, current), start=1):
            event = _make_balance_event(timestamp=idx * 1000)
            event.asset = Asset(identifier)
            events.append(event)

        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=events)

    if later_upgrade:
        assert process_historical_balances(database, database.msg_aggregator) is True
        assert Asset(original).resolve_swapped_for().identifier == middle
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'UPDATE common_asset_details SET swapped_for=? WHERE identifier=?',
                (current, middle),
            )
        AssetResolver.clean_memory_cache(identifier=middle)

    assert process_historical_balances(
        database=database,
        msg_aggregator=database.msg_aggregator,
        from_ts=TimestampMS(4000) if later_upgrade else None,
    ) is True
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT h.asset, m.asset, m.metric_value FROM event_metrics m '
            'JOIN history_events h ON h.identifier=m.event_identifier ORDER BY h.timestamp',
        )) == [(original, current, '10'), (middle, current, '20'), (current, current, '30')]

    with database.user_write() as write_cursor:
        assert invalidate_swapped_asset_identities(write_cursor) is False

    trace = trace_bucket(
        database=database,
        bucket=Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, current),
    )
    assert [row['balance_after'] for row in trace['rows']] == ['10', '20', '30']
    assert trace['summary']['stored_balance_mismatches'] == 0

    event_ids = [row['event_identifier'] for row in trace['rows']]
    pending, balances, stops = HistoricalBalancesManager(database).get_balances_at_events(
        event_identifiers=event_ids,
    )
    assert pending == set() and stops == {}
    assert [
        [(entry.asset.identifier, entry.amount) for entry in balances[event_id]]
        for event_id in event_ids
    ] == [[(current, FVal(10))], [(current, FVal(20))], [(current, FVal(30))]]


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('new_target', ['upgrade-v1', 'upgrade-v4', None])
def test_changed_asset_upgrade(database: DBHandler, new_target: str | None) -> None:
    """A corrected intermediate replacement must also move previously aggregated receipts."""
    original, middle, current = 'upgrade-v1', 'upgrade-v2', 'upgrade-v3'
    for identifier, target in (
        ('upgrade-v4', None), (current, None), (middle, current), (original, middle),
    ):
        GlobalDBHandler.add_asset(CryptoAsset.initialize(
            identifier=identifier,
            name=identifier,
            symbol=identifier,
            asset_type=AssetType.OWN_CHAIN,
            swapped_for=CryptoAsset(target) if target is not None else None,
        ))

    with database.user_write() as write_cursor:
        database.add_asset_identifiers(write_cursor, [original, middle, current, 'upgrade-v4'])
        event = _make_balance_event(timestamp=1000)
        event.asset = Asset(original)
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[event])

    assert process_historical_balances(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT asset FROM event_metrics').fetchone() == (current,)

    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'UPDATE common_asset_details SET swapped_for=? WHERE identifier=?',
            (new_target, middle),
        )
    AssetResolver.clean_memory_cache()
    expected = new_target or middle
    assert Asset(original).resolve_swapped_for().identifier == expected
    assert Asset(middle).resolve_swapped_for().identifier == (
        middle if new_target in (None, original) else new_target
    )
    globaldb = GlobalDBHandler()
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert Asset(original).resolve_swapped_for().identifier == expected
        read_spy.assert_not_called()
    assert process_historical_balances(
        database=database,
        msg_aggregator=database.msg_aggregator,
        from_ts=TimestampMS(4000),
    ) is True
    with database.user_write() as write_cursor:
        assert list(write_cursor.execute('SELECT asset, metric_value FROM event_metrics')) == [
            (expected, '10'),
        ]
        assert invalidate_swapped_asset_identities(write_cursor) is False

    trace = trace_bucket(
        database=database,
        bucket=Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, expected),
    )
    assert [row['balance_after'] for row in trace['rows']] == ['10']
    assert trace['summary']['stored_balance_mismatches'] == 0


def test_swapped_for_asset_tracked_under_new_identifier(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        globaldb,  # pylint: disable=unused-argument
) -> None:
    """Test that events with v1 tokens (that have swapped_for set) are tracked under v2 identifier.

    When a token upgrades (v1 -> v2) and has swapped_for set, historical balance processing should:
    1. Store the v2 identifier in em.asset (not v1)
    2. Allow querying by v2 identifier to find balances from v1 events

    Example used: GNT (v1) -> GLM (v2)
    """
    gnt = Asset('eip155:1/erc20:0xa74476443119A942dE498590Fe1f2454d7D4aC0d')
    glm = Asset('eip155:1/erc20:0x7DD9c5Cba05E151C895FDe1CF355C9A1D5DA6429')
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=gnt,
                amount=FVal('100'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=gnt,
                amount=FVal('30'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2500),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=glm,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=glm,
                amount=FVal('50'),
                location_label=TEST_ADDR1,
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        results = cursor.execute(
            'SELECT he.asset, em.asset, em.metric_value '
            'FROM event_metrics em '
            'JOIN history_events he ON em.event_identifier = he.identifier '
            'ORDER BY he.timestamp',
        ).fetchall()
        assert results == [
            (gnt.identifier, glm.identifier, '100'),  # receive 100 GNT -> 0 + 100 = 100
            (gnt.identifier, glm.identifier, '70'),  # spend 30 GNT -> 100 - 30 = 70
            (glm.identifier, glm.identifier, '60'),  # spend 10 GLM -> 70 - 10 = 60
            (glm.identifier, glm.identifier, '110'),  # receive 50 GLM -> 60 + 50 = 110
        ]

    with database.user_write() as write_cursor:
        write_cursor.execute(
            'CREATE TEMP TRIGGER prevent_metric_rebuild BEFORE INSERT ON event_metrics '
            "BEGIN SELECT RAISE(ABORT, 'Incremental pass rewrote historical metrics'); END",
        )

    for _ in range(2):
        with database.user_write() as write_cursor:
            assert invalidate_swapped_asset_identities(write_cursor) is False

        assert process_historical_balances(
            database,
            messages_aggregator,
            from_ts=TimestampMS(4000),
        ) is True


def test_rebasing_token_deficit_uses_archive_balance_and_resolves_issue(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Archive balanceOf replaces a negative event-derived balance at the block boundary."""
    events_db = DBHistoryEvents(database)
    receive_tx, spend_tx, final_receive_tx = (
        make_evm_tx_hash(),
        make_evm_tx_hash(),
        make_evm_tx_hash(),
    )
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[
                (receive_tx, Timestamp(1), 100),
                (spend_tx, Timestamp(2), 200),
                (final_receive_tx, Timestamp(2), 200),
            ],
        )
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=receive_tx,
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ),
        )
        spend_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=spend_tx,
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('11'),
                location_label=TEST_ADDR1,
            ),
        )
        final_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=final_receive_tx,
                sequence_index=1,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
            ),
        )

    process_historical_balances(database, messages_aggregator)
    issue = DataIssuesManager(database).list_issues()[0]
    assert issue.payload['event_identifier'] == spend_id
    assert issue.state == 'open'

    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        node_inquirer = MagicMock()
        node_inquirer.get_historical_token_balance.return_value = FVal('3')
        chains_aggregator = MagicMock()
        chains_aggregator.get_evm_manager.return_value.node_inquirer = node_inquirer
        get_rebasing_assets = GlobalDBHandler.get_asset_ids_with_flag
        with (
            patch.object(
                GlobalDBHandler,
                'get_asset_ids_with_flag',
                wraps=get_rebasing_assets,
            ) as get_flags_mock,
            patch.object(database.msg_aggregator, 'add_message') as msg_mock,
        ):
            process_historical_balances(
                database=database,
                msg_aggregator=messages_aggregator,
                chains_aggregator=chains_aggregator,
            )

        get_flags_mock.assert_called_once_with(AssetFlag.REBASING)
        assert [call.kwargs['block_number'] for call in (
            node_inquirer.get_historical_token_balance.call_args_list
        )] == [200]
        chains_aggregator.get_evm_manager.assert_called_once_with(ChainID.ETHEREUM)
        assert WSMessageType.NEGATIVE_BALANCE_DETECTED not in [
            call.kwargs['message_type'] for call in msg_mock.call_args_list
        ]
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT metric_key, metric_value, sort_key FROM event_metrics '
                'WHERE event_identifier = ?',
                (final_id,),
            ).fetchall() == [
                (EventMetricKey.REBASE_YIELD.serialize(), '2', 2001),
                (EventMetricKey.BALANCE.serialize(), '3', 2001),
            ]
        assert DataIssuesManager(database).list_issues()[0].state == 'resolved'
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


def test_rebasing_protocol_deficit_writes_unsupported_bucket_issue(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """A token balanceOf cannot verify a rebasing balance held in a protocol bucket."""
    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        tx_hashes = [make_evm_tx_hash() for _ in range(3)]
        with database.user_write() as write_cursor:
            _add_test_evm_transactions(
                database=database,
                write_cursor=write_cursor,
                transactions=[
                    (tx_hash, Timestamp(idx), idx * 100)
                    for idx, tx_hash in enumerate(tx_hashes, start=1)
                ],
            )
            DBHistoryEvents(database).add_history_events(
                write_cursor=write_cursor,
                history=[EvmEvent(
                    tx_ref=tx_hashes[0],
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                ), EvmEvent(
                    tx_ref=tx_hashes[1],
                    sequence_index=0,
                    timestamp=TimestampMS(2000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                    asset=A_DAI,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                    counterparty=CPT_LIQUITY,
                ), EvmEvent(
                    tx_ref=tx_hashes[2],
                    sequence_index=0,
                    timestamp=TimestampMS(3000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    asset=A_DAI,
                    amount=FVal('12'),
                    location_label=TEST_ADDR1,
                    counterparty=CPT_LIQUITY,
                )],
            )

        node_inquirer = MagicMock()
        chains_aggregator = MagicMock()
        chains_aggregator.get_evm_manager.return_value.node_inquirer = node_inquirer
        process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=chains_aggregator,
        )

        with database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 3
            assert cursor.execute(
                'SELECT protocol, metric_key, metric_value FROM event_metrics '
                'WHERE timestamp = ? ORDER BY protocol NULLS FIRST, metric_key',
                (TimestampMS(3000),),
            ).fetchall() == [
                (None, EventMetricKey.BALANCE.serialize(), '12'),
            ]
        issues = DataIssuesManager(database).list_issues()
        assert len(issues) == 1
        assert issues[0].kind == IssueKind.REBASING_TOKEN.value
        assert issues[0].payload['reason'] == 'unsupported_bucket'
        node_inquirer.get_historical_token_balance.assert_not_called()
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


def test_healthy_rebasing_token_does_not_query_archive_node(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Archive reconciliation is unnecessary while event-derived balances remain valid."""
    tx_hash = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[(tx_hash, Timestamp(1), 100)],
        )
        event_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ),
        )

    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        node_inquirer = MagicMock()
        node_inquirer.get_historical_token_balance.return_value = None
        chains_aggregator = MagicMock()
        chains_aggregator.get_evm_manager.return_value.node_inquirer = node_inquirer
        with patch.object(Bucket, 'from_event', wraps=Bucket.from_event) as classify:
            process_historical_balances(
                database=database,
                msg_aggregator=messages_aggregator,
                chains_aggregator=chains_aggregator,
            )
        classify.assert_called_once()

        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT COUNT(*) FROM event_metrics WHERE event_identifier=?',
                (event_id,),
            ).fetchone()[0] == 1
        assert DataIssuesManager(database).list_issues() == []
        node_inquirer.get_historical_token_balance.assert_not_called()
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


def test_negative_rebasing_token_without_archive_node_writes_specific_issue(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Missing archive access is a rebasing-token issue, not a negative-balance issue."""
    receive_tx, spend_tx = make_evm_tx_hash(), make_evm_tx_hash()
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[
                (receive_tx, Timestamp(1), 100),
                (spend_tx, Timestamp(2), 200),
            ],
        )
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=receive_tx,
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ),
        )
        spend_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=spend_tx,
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('11'),
                location_label=TEST_ADDR1,
            ),
        )

    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        node_inquirer = MagicMock()
        node_inquirer.get_historical_token_balance.return_value = None
        node_inquirer.has_archive_node.return_value = False
        chains_aggregator = MagicMock()
        chains_aggregator.get_evm_manager.return_value.node_inquirer = node_inquirer
        process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=chains_aggregator,
        )

        issues = DataIssuesManager(database).list_issues()
        assert len(issues) == 1
        issue = issues[0]
        assert issue.kind == IssueKind.REBASING_TOKEN.value
        assert issue.payload == {
            'event_identifier': spend_id,
            'block_number': 200,
            'reason': 'archive_node_unavailable',
        }
        node_inquirer.get_historical_token_balance.assert_called_once()
        assert spend_id is not None
        _, _, stops = HistoricalBalancesManager(database).get_balances_at_events(
            event_identifiers=[spend_id],
        )
        assert stops[spend_id].issue_id == issue.id
        assert stops[spend_id].issue_kind == IssueKind.REBASING_TOKEN

        # Comparing the previous checkpoint (10) instead of the stopped balance (-1)
        # would hide a divergence when the wallet still holds 10 at the end of the period.
        node_inquirer.query_archive_balance.return_value = FVal(10)
        divergence = HistoricalBalancesManager(database).find_onchain_balance_divergence(
            evm_manager=chains_aggregator.get_evm_manager.return_value,
            evm_chain=ChainID.ETHEREUM,
            address=TEST_ADDR1,
            asset=A_DAI,
            to_timestamp=Timestamp(2),
        )
        assert divergence.status == 'diverged'
        assert divergence.first_diverged is not None
        assert divergence.first_diverged.event_identifier == spend_id
        assert divergence.first_diverged.tracked_balance == FVal(-1)
        with database.conn.read_ctx() as cursor:
            group_identifier = cursor.execute(
                'SELECT group_identifier FROM history_events WHERE identifier = ?',
                (spend_id,),
            ).fetchone()[0]
            assert get_bucket_stops(cursor) == {(
                LOCATION_ETHEREUM, TEST_ADDR1, '', A_DAI.identifier,
            ): BucketStop(
                spend_id, TimestampMS(2000), FVal(10), FVal(-1), group_identifier,
                IssueKind.REBASING_TOKEN,
            )}

        DataIssuesManager(database).retry_auto_remediation(issue.id)
        process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=chains_aggregator,
        )
        issue = DataIssuesManager(database).get_issue(issue.id)
        assert issue.state == IssueState.UNRESOLVED
        assert issue.auto_remediation_attempts[0]['reason'] == 'archive_node_unavailable'
        assert issue.auto_remediation_attempts[0]['success'] is False

        node_inquirer.get_historical_token_balance.return_value = ZERO
        node_inquirer.has_archive_node.return_value = True
        DataIssuesManager(database).retry_auto_remediation(issue.id)
        retry_rebasing_token_issue(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=chains_aggregator,
            issue_id=issue.id,
            from_ts=TimestampMS(issue.ts_start),
        )

        issue = DataIssuesManager(database).get_issue(issue.id)
        assert issue.state == IssueState.RESOLVED
        assert issue.payload['resolution'] == {'reason': 'no_longer_reproduces'}
        assert len(issue.auto_remediation_attempts) == 2
        assert issue.auto_remediation_attempts[1]['success'] is True
        with database.conn.read_ctx() as cursor:
            assert get_bucket_stops(cursor) == {}
            assert cursor.execute(
                'SELECT metric_value FROM event_metrics '
                'WHERE event_identifier=? AND metric_key=?',
                (spend_id, EventMetricKey.BALANCE.serialize()),
            ).fetchone()[0] == '0'
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


@pytest.mark.parametrize('repair', ['deposit', 'remove_flag'])
def test_replay_resolves_obsolete_rebasing_issue(database: DBHandler, repair: str) -> None:
    """Replaying the triggering event must retire a warning that no longer applies."""
    events = DBHistoryEvents(database)
    manager = DataIssuesManager(database)
    with database.user_write() as cursor:
        events.add_history_event(cursor, HistoryEvent(
            group_identifier='withdrawal',
            sequence_index=0,
            timestamp=TimestampMS(2000),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_DAI,
            amount=ONE,
        ))
    replay = partial(process_historical_balances, database, database.msg_aggregator)
    with patch.object(
        GlobalDBHandler, 'get_asset_ids_with_flag', return_value=frozenset({A_DAI.identifier}),
    ) as flags:
        assert replay() is True
        issue, = manager.list_issues()
        assert issue.kind == IssueKind.REBASING_TOKEN
        assert replay(from_ts=TimestampMS(3000)) is True
        assert manager.get_issue(issue.id).state == IssueState.OPEN
        assert replay() is True
        assert manager.get_issue(issue.id).state == IssueState.OPEN

        if repair == 'deposit':
            with database.user_write() as cursor:
                events.add_history_event(cursor, HistoryEvent(
                    group_identifier='deposit',
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=ONE,
                ))
        else:
            flags.return_value = frozenset()

        assert replay(from_ts=TimestampMS(1000)) is True
        assert manager.get_issue(issue.id).state == IssueState.RESOLVED
        assert [row.kind for row in manager.list_issues() if row.state == IssueState.OPEN] == (
            [] if repair == 'deposit' else [IssueKind.NEGATIVE_BALANCE]
        )


def test_rebasing_reconciliation_resumes_after_transient_query_failure(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """A later timestamp can restore metrics after an earlier archive query fails."""
    tx_hashes = [make_evm_tx_hash() for _ in range(3)]
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[
                (tx_hash, Timestamp(idx), idx * 100)
                for idx, tx_hash in enumerate(tx_hashes, start=1)
            ],
        )
        events_db = DBHistoryEvents(database)
        event_ids = [events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(idx * 1000),
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal(amount),
                location_label=TEST_ADDR1,
            ),
        ) for idx, (tx_hash, event_type, amount) in enumerate(zip(
                tx_hashes,
                (HistoryEventType.RECEIVE, HistoryEventType.SPEND, HistoryEventType.RECEIVE),
                ('10', '11', '2'),
                strict=True,
            ), start=1)]

    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        node_inquirer = MagicMock()
        node_inquirer.get_historical_token_balance.side_effect = [None, FVal('2')]
        node_inquirer.has_archive_node.return_value = True
        chains_aggregator = MagicMock()
        chains_aggregator.get_evm_manager.return_value.node_inquirer = node_inquirer

        process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=chains_aggregator,
        )

        issue = DataIssuesManager(database).list_issues()[0]
        assert issue.state == IssueState.RESOLVED
        assert issue.payload['event_identifier'] == event_ids[1]
        assert node_inquirer.get_historical_token_balance.call_count == 2
        with database.conn.read_ctx() as cursor:
            assert get_bucket_stops(cursor) == {}
            assert cursor.execute(
                'SELECT metric_key, metric_value FROM event_metrics '
                'WHERE event_identifier=? ORDER BY rowid',
                (event_ids[2],),
            ).fetchall() == [
                (EventMetricKey.REBASE_YIELD.serialize(), '1'),
                (EventMetricKey.BALANCE.serialize(), '2'),
            ]
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


def test_rebasing_reconciliation_reports_only_first_failure(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Later failed checkpoints must not rewrite the issue's original event and block."""
    tx_hashes = [make_evm_tx_hash() for _ in range(3)]
    with database.user_write() as write_cursor:
        _add_test_evm_transactions(
            database=database,
            write_cursor=write_cursor,
            transactions=[
                (tx_hash, Timestamp(idx), idx * 100)
                for idx, tx_hash in enumerate(tx_hashes, start=1)
            ],
        )
        events_db = DBHistoryEvents(database)
        event_ids = [events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(idx * 1000),
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal(amount),
                location_label=TEST_ADDR1,
            ),
        ) for idx, (tx_hash, event_type, amount) in enumerate(zip(
            tx_hashes,
            (HistoryEventType.RECEIVE, HistoryEventType.SPEND, HistoryEventType.RECEIVE),
            ('10', '11', '1'),
            strict=True,
        ), start=1)]

    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        node_inquirer = MagicMock()
        node_inquirer.get_historical_token_balance.return_value = None
        node_inquirer.has_archive_node.return_value = False
        chains_aggregator = MagicMock()
        chains_aggregator.get_evm_manager.return_value.node_inquirer = node_inquirer

        process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=chains_aggregator,
        )

        issues = DataIssuesManager(database).list_issues()
        assert len(issues) == 1
        assert issues[0].payload == {
            'event_identifier': event_ids[1],
            'block_number': 200,
            'reason': 'archive_node_unavailable',
        }
        assert node_inquirer.get_historical_token_balance.call_count == 2
        assert (stop_id := event_ids[1]) is not None
        with database.conn.read_ctx() as cursor:
            group_identifier = cursor.execute(
                'SELECT group_identifier FROM history_events WHERE identifier = ?',
                (stop_id,),
            ).fetchone()[0]
            assert get_bucket_stops(cursor) == {(
                LOCATION_ETHEREUM, TEST_ADDR1, '', A_DAI.identifier,
            ): BucketStop(
                stop_id, TimestampMS(2000), FVal(10), FVal(-1), group_identifier,
                IssueKind.REBASING_TOKEN,
            )}
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


@pytest.mark.parametrize(('event_asset', 'bucket_asset'), [(A_ETH, A_DAI), (A_DAI, A_ETH)])
def test_rebasing_asset_identity_mismatch_uses_negative_balance_path(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        event_asset: Asset,
        bucket_asset: Asset,
) -> None:
    """Swapped asset identity mismatches must never leave a bucket pending without a checkpoint."""
    event = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(1000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=event_asset,
        amount=ONE,
        location_label=TEST_ADDR1,
    )
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(write_cursor=write_cursor, event=event)

    bucket = Bucket(
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=bucket_asset.identifier,
    )
    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        with patch.object(Bucket, 'from_event', return_value=[(bucket, EventDirection.OUT)]):
            process_historical_balances(database, messages_aggregator)

        issues = DataIssuesManager(database).list_issues()
        assert len(issues) == 1
        assert issues[0].kind == IssueKind.NEGATIVE_BALANCE
        assert issues[0].asset == bucket_asset.identifier
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


def test_retry_rebasing_issue_finishes_remediation_state(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        first_event_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ),
        )
        second_event_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ),
        )
    assert first_event_id is not None and second_event_id is not None
    issues_manager = DataIssuesManager(database)
    issue_id = issues_manager.write_issue(
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_DAI.identifier,
        payload={
            'event_identifier': first_event_id,
            'block_number': 100,
            'reason': 'archive_node_unavailable',
        },
        ts_start=1000,
        ts_end=1000,
    )
    issues_manager.retry_auto_remediation(issue_id)

    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
            value='500',
        )

    with patch(
        'rotkehlchen.tasks.historical_balances.process_historical_balances',
        return_value=True,
    ) as process_mock:
        retry_rebasing_token_issue(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=MagicMock(),
            issue_id=issue_id,
            from_ts=TimestampMS(1000),
        )
    assert process_mock.call_args.kwargs['from_ts'] == TimestampMS(500)

    issue = issues_manager.get_issue(issue_id)
    assert issue.state == IssueState.RESOLVED
    assert issue.payload['resolution'] == {'reason': 'no_longer_reproduces'}
    assert issue.auto_remediation_attempts[0] == {
        'attribution': 'system',
        'strategy': 'historical_balance_reprocessing',
        'success': True,
        'timestamp': issue.auto_remediation_attempts[0]['timestamp'],
    }

    second_issue_id = issues_manager.write_issue(
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_DAI.identifier,
        payload={
            'event_identifier': second_event_id,
            'block_number': 200,
            'reason': 'archive_node_unavailable',
        },
        ts_start=2000,
        ts_end=2000,
    )
    issues_manager.retry_auto_remediation(second_issue_id)
    with patch(
        'rotkehlchen.tasks.historical_balances.process_historical_balances',
        return_value=None,
    ):
        retry_rebasing_token_issue(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=MagicMock(),
            issue_id=second_issue_id,
            from_ts=TimestampMS(2000),
        )

    second_issue = issues_manager.get_issue(second_issue_id)
    assert second_issue.state == IssueState.UNRESOLVED
    assert second_issue.auto_remediation_attempts[0]['reason'] == 'processing_already_running'
    assert second_issue.auto_remediation_attempts[0]['success'] is False


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize('connected', [False, True])
def test_receive_from_kraken_address(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        connected: bool,
) -> None:
    """A known exchange sender alone cannot establish ownership of the sending account."""
    if connected:
        database.add_exchange(
            name='Kraken', connector=LOCATION_KRAKEN, api_key=ApiKey('test'), api_secret=None,
        )

    transaction = EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1700000000),
        block_number=18000000,
        from_address=string_to_evm_address('0xAe2D4617c862309A3d75A0fFB358c7a5009c673F'),
        to_address=TEST_ADDR1,
        value=10**18,
        gas=21000,
        gas_price=10**9,
        gas_used=21000,
        input_data=b'',
        nonce=0,
    )
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(
            write_cursor, [transaction], relevant_address=TEST_ADDR1,
        )
    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=EvmTxReceipt(
            tx_hash=transaction.tx_hash,
            chain_id=ChainID.ETHEREUM,
            contract_address=None,
            status=True,
            tx_type=0,
            logs=[],
        ),
    )
    assert len(events) == 1
    receipt = events[0]
    assert receipt.event_type == HistoryEventType.RECEIVE
    assert receipt.event_subtype == HistoryEventSubType.NONE
    assert receipt.counterparty == CPT_KRAKEN
    assert receipt.address == transaction.from_address
    assert receipt.location_label == TEST_ADDR1
    assert receipt.amount == ONE
    assert receipt.auto_notes() == 'Receive 1 ETH from kraken'

    process_historical_balances(database, messages_aggregator)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT location, location_label, metric_value FROM event_metrics WHERE metric_key=?',
            (EventMetricKey.BALANCE.serialize(),),
        ).fetchall() == [(LOCATION_ETHEREUM, TEST_ADDR1, '1')]

    run_cost_basis(database, price_map={(A_ETH, transaction.timestamp): 2000})
    assert DataIssuesManager(database).list_issues() == []
    assert query_realized_pnl(
        database=database, filter_query=HistoryEventFilterQuery.make(), group_by=None,
    )['report_readiness']['ready'] is True


@pytest.mark.parametrize('remedy', ['track_exchange', 'receive_payment'])
def test_untracked_kraken_withdrawal_negative_balance(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        remedy: str,
) -> None:
    """An explicit Kraken withdrawal needs exchange history or reclassification as a payment."""
    events_db = DBHistoryEvents(database)
    withdrawal = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REMOVE_ASSET,
        counterparty=CPT_KRAKEN,
        asset=A_ETH,
        amount=ONE,
    )
    with database.user_write() as write_cursor:
        withdrawal.identifier = events_db.add_history_event(write_cursor, withdrawal)

    process_historical_balances(database, messages_aggregator)
    issues_manager = DataIssuesManager(database)
    issues = issues_manager.list_issues()
    assert len(issues) == 1
    assert issues[0].kind == IssueKind.NEGATIVE_BALANCE
    assert issues[0].payload == {
        'event_identifier': withdrawal.identifier,
        'in_memory_negative_amount': '-1',
        'derived_balance_before_event': '0',
        'reason': 'untracked_exchange',
    }
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM event_metrics').fetchone()[0] == 0

    if remedy == 'track_exchange':
        database.add_exchange(
            name='Kraken', connector=LOCATION_KRAKEN, api_key=ApiKey('test'), api_secret=None,
        )
        process_historical_balances(database, messages_aggregator)
        assert 'reason' not in issues_manager.get_issue(issues[0].id).payload
        with database.user_write() as write_cursor:
            events_db.add_history_events(write_cursor, [HistoryEvent(
                group_identifier='kraken-funding',
                sequence_index=0,
                timestamp=TimestampMS(withdrawal.timestamp - 2000),
                location=LOCATION_KRAKEN,
                location_label='Kraken',
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ), AssetMovement(
                unique_id='kraken-withdrawal',
                timestamp=TimestampMS(withdrawal.timestamp - 1000),
                location=LOCATION_KRAKEN,
                location_label='Kraken',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=ONE,
                extra_data={'transaction_id': withdrawal.tx_ref.hex(), 'address': TEST_ADDR1},
            )])
        match_asset_movements(database)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT type, subtype FROM history_events WHERE identifier=?',
                (withdrawal.identifier,),
            ).fetchone() == ('exchange transfer', 'receive')
    else:
        withdrawal.event_type = HistoryEventType.RECEIVE
        withdrawal.event_subtype = HistoryEventSubType.PAYMENT
        with database.user_write() as write_cursor:
            events_db.edit_history_event(
                write_cursor, withdrawal, mapping_state=HistoryMappingState.CUSTOMIZED,
            )

    issues_manager.resolve_manually(issues[0].id)
    with patch.object(database.msg_aggregator, 'add_message') as msg_mock:
        process_historical_balances(database, messages_aggregator)
    assert WSMessageType.NEGATIVE_BALANCE_DETECTED not in [
        call.kwargs['message_type'] for call in msg_mock.call_args_list
    ]
    assert issues_manager.get_issue(issues[0].id).state == IssueState.RESOLVED
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE event_identifier=? AND metric_key=?',
            (withdrawal.identifier, EventMetricKey.BALANCE.serialize()),
        ).fetchall() == [('1',)]
        if remedy == 'track_exchange':
            assert cursor.execute(
                'SELECT metric_value FROM event_metrics WHERE location=? ORDER BY timestamp',
                (LOCATION_KRAKEN,),
            ).fetchall() == [('1',), ('0',)]


def test_legacy_onchain_protocol_deposit_asset_and_remove_asset(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Legacy on-chain DeFi DEPOSIT_ASSET/REMOVE_ASSET events update wallet and protocol buckets
    asymmetrically from account/exchange events, while GnosisDAO stays wallet-only and
    account deposits and CEX transfers keep their existing directions."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('5'),
                ),
                # Legacy Liquity deposit + new protocol withdrawal + legacy protocol withdrawal
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                    asset=A_ETH,
                    amount=FVal('5'),
                    counterparty='liquity',
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(3000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    asset=A_ETH,
                    amount=FVal('3'),
                    counterparty='liquity',
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(4000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.REMOVE_ASSET,
                    asset=A_ETH,
                    amount=FVal('2'),
                    counterparty='liquity',
                ),
                # Legacy GnosisDAO redemption deposit & claim stay wallet-only
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(5000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                    asset=A_ETH,
                    amount=FVal('1'),
                    counterparty='gnosisdao',
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(6000),
                    location=LOCATION_GNOSIS,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.REMOVE_ASSET,
                    asset=A_ETH,
                    amount=FVal('2'),
                    counterparty='gnosisdao',
                ),
                # Negative controls: account deposit & on-chain CEX transfers keep IN/OUT
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(7000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                    asset=A_ETH,
                    amount=FVal('1'),
                    counterparty=None,
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(8000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                    asset=A_ETH,
                    amount=FVal('1'),
                    counterparty=CPT_KRAKEN,
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(9000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.REMOVE_ASSET,
                    asset=A_ETH,
                    amount=FVal('1'),
                    counterparty=CPT_KRAKEN,
                ),
                # Exchange DEPOSIT_ASSET credits; REMOVE_ASSET debits
                HistoryEvent(
                    group_identifier='kraken-dep',
                    sequence_index=0,
                    timestamp=TimestampMS(10000),
                    location=LOCATION_KRAKEN,
                    location_label='Kraken',
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                    asset=A_ETH,
                    amount=FVal('3'),
                ),
                HistoryEvent(
                    group_identifier='kraken-wd',
                    sequence_index=0,
                    timestamp=TimestampMS(11000),
                    location=LOCATION_KRAKEN,
                    location_label='Kraken',
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.REMOVE_ASSET,
                    asset=A_ETH,
                    amount=FVal('1'),
                ),
            ],
        )

    process_historical_balances(database, messages_aggregator)

    assert DataIssuesManager(database).list_issues() == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, location, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, protocol',
        ).fetchall() == [
            (1000, LOCATION_ETHEREUM, None, '5'),
            (2000, LOCATION_ETHEREUM, None, '0'),
            (2000, LOCATION_ETHEREUM, 'liquity', '5'),
            (3000, LOCATION_ETHEREUM, None, '3'),
            (3000, LOCATION_ETHEREUM, 'liquity', '2'),
            (4000, LOCATION_ETHEREUM, None, '5'),
            (4000, LOCATION_ETHEREUM, 'liquity', '0'),
            (5000, LOCATION_ETHEREUM, None, '4'),
            (6000, LOCATION_GNOSIS, None, '2'),
            (7000, LOCATION_ETHEREUM, None, '5'),
            (8000, LOCATION_ETHEREUM, None, '6'),
            (9000, LOCATION_ETHEREUM, None, '5'),
            (10000, LOCATION_KRAKEN, None, '3'),
            (11000, LOCATION_KRAKEN, None, '2'),
        ]


@pytest.mark.parametrize('db_settings', [
    {'auto_create_profit_events': False},
    {'auto_create_profit_events': True},
])
def test_curve_llamalend_soft_liquidation_withdrawal_avoids_negative_balance(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Curve LlamaLend soft-liquidation crvUSD withdrawals after repaying a loan should credit
    the wallet without triggering a negative_balance or synthetic profit event on protocol='curve',
    while still debiting legitimate collateral deposits and flagging unrelated Curve shortfalls."""
    crvusd = Asset('eip155:1/erc20:0xf939E0A03FB07F59A73314E73794Be0E57ac1b4E')
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(
            write_cursor,
            [
                # Normal ETH collateral deposit + withdrawal after repaying loan
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('10'),
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                    asset=A_ETH,
                    amount=FVal('10'),
                    counterparty='curve',
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(3000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    asset=A_ETH,
                    amount=FVal('10'),
                    counterparty='curve',
                    notes='Withdraw 10 ETH from Curve after repaying loan',
                ),
                # Soft-liquidated crvUSD returned on loan repay with 0 prior crvUSD deposit
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(4000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    asset=crvusd,
                    amount=FVal('2224.88113498838606228'),
                    counterparty='curve',
                    notes='Withdraw 2224.88113498838606228 crvUSD from Curve after repaying loan',
                ),
            ],
        )

    process_historical_balances(database, messages_aggregator)

    assert DataIssuesManager(database).list_issues() == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT COUNT(*) FROM history_events WHERE type='receive' AND subtype='reward'",
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT timestamp, asset, protocol, metric_value FROM event_metrics '
            'ORDER BY timestamp, asset, protocol',
        ).fetchall() == [
            (1000, A_ETH.identifier, None, '10'),
            (2000, A_ETH.identifier, None, '0'),
            (2000, A_ETH.identifier, 'curve', '10'),
            (3000, A_ETH.identifier, None, '10'),
            (3000, A_ETH.identifier, 'curve', '0'),
            (4000, crvusd.identifier, None, '2224.88113498838606228'),
            (4000, crvusd.identifier, 'curve', '0'),
        ]

    # Negative control: an unrelated Curve withdrawal without a deposit still flags
    # negative_balance when auto_create_profit_events is disabled.
    if CachedSettings().get_entry('auto_create_profit_events') is False:
        with database.user_write() as write_cursor:
            events_db.add_history_event(
                write_cursor,
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(5000),
                    location=LOCATION_ETHEREUM,
                    location_label=TEST_ADDR1,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    asset=crvusd,
                    amount=FVal('50'),
                    counterparty='curve',
                    notes='Withdraw 50 crvUSD from Curve gauge',
                ),
            )
        process_historical_balances(database, messages_aggregator)
        issues = DataIssuesManager(database).list_issues()
        assert len(issues) == 1
        assert issues[0].kind == IssueKind.NEGATIVE_BALANCE
        assert issues[0].protocol == 'curve'


def test_negative_balance_writes_data_issue(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Negative balance detection should write a data issue without changing WS/halt behavior."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        receive_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=TEST_ADDR1,
            ),
        )
        spend_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
            ),
        )

    with patch.object(database.msg_aggregator, 'add_message') as msg_mock:
        process_historical_balances(database, messages_aggregator)
        assert WSMessageType.NEGATIVE_BALANCE_DETECTED in [
            x.kwargs['message_type'] for x in msg_mock.call_args_list
        ]

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM data_issues').fetchone()[0] == 1
        issue_row = cursor.execute(
            'SELECT kind, state, severity, payload_json FROM data_issues',
        ).fetchone()
        assert issue_row[0] == 'negative_balance'
        assert issue_row[1] == 'open'
        assert issue_row[2] == 'warning'
        payload = json.loads(issue_row[3])
        assert payload == {
            'event_identifier': spend_id,
            'in_memory_negative_amount': '-1',
            'derived_balance_before_event': '1',
        }
        assert cursor.execute(
            'SELECT COUNT(*) FROM event_metrics WHERE event_identifier = ?',
            (receive_id,),
        ).fetchone()[0] == 1
        assert cursor.execute(
            'SELECT COUNT(*) FROM event_metrics WHERE event_identifier = ?',
            (spend_id,),
        ).fetchone()[0] == 0

    process_historical_balances(database, messages_aggregator)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM data_issues').fetchone()[0] == 1

    issue_id = DataIssuesManager(database).list_issues()[0].id
    DataIssuesManager(database).dismiss(issue_id)
    process_historical_balances(database, messages_aggregator)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT state FROM data_issues WHERE id = ?',
            (issue_id,),
        ).fetchone()[0] == 'dismissed'


def test_negative_balance_manual_resolution_survives_unchanged_rescan(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """A rescan keeps a manual resolution unless the negative balance candidate changed."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=TEST_ADDR1,
            ),
        )
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
            ),
        )

    process_historical_balances(database, messages_aggregator)
    issues_manager = DataIssuesManager(database)
    issue_id = issues_manager.list_issues()[0].id
    issues_manager.resolve_manually(issue_id, note='accepted')

    process_historical_balances(database, messages_aggregator)
    issue = issues_manager.get_issue(issue_id)
    assert issue.state == IssueState.RESOLVED
    assert issue.payload['resolution'] == {'manual': True, 'note': 'accepted'}

    # A new transfer changes the derived balance before the negative event, so the
    # candidate differs and the resolved issue reopens.
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1500),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label=TEST_ADDR1,
            ),
        )

    process_historical_balances(database, messages_aggregator)
    issue = issues_manager.get_issue(issue_id)
    assert issue.state == IssueState.OPEN
    assert 'resolution' not in issue.payload


def test_unmatched_bridge_data_issues(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Unmatched bridge legs past their settlement window become data issues in the
    inbox, and get system-resolved once the legs are matched."""
    from rotkehlchen.chain.evm.decoding.across.constants import CPT_ACROSS
    from rotkehlchen.db.constants import HistoryEventLinkType
    from rotkehlchen.history.data_issues.types import DataIssueFilters

    events_db = DBHistoryEvents(database)
    old_ts = TimestampMS((ts_now() - 30 * 24 * 3600) * 1000)  # far beyond any match window
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=old_ts,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.BRIDGE,
                asset=A_ETH,
                amount=ONE,
                location_label=TEST_ADDR1,
                counterparty=CPT_ACROSS,
                extra_data={'bridge': {'from_chain': 1, 'to_chain': 42161}},
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(old_ts + 300000),
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.BRIDGE,
                asset=A_ETH,
                amount=ONE,
                location_label=TEST_ADDR1,
                counterparty=CPT_ACROSS,
            )],
        )

    process_historical_balances(database, messages_aggregator)
    issues_manager = DataIssuesManager(database=database)
    issues = issues_manager.list_issues(
        filters=DataIssueFilters(kind=IssueKind.UNMATCHED_BRIDGE.value),
    )
    assert {
        (issue.payload['direction'], LocationIdentifier(issue.location), issue.state)
        for issue in issues
    } == {
        ('deposit', LOCATION_ETHEREUM, IssueState.OPEN.value),
        ('withdrawal', LOCATION_ARBITRUM_ONE, IssueState.OPEN.value),
    }

    # linking the pair resolves both issues on the next run
    deposit_id, withdrawal_id = sorted(
        issue.payload['event_identifier'] for issue in issues
    )
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES(?, ?, ?)',
            (deposit_id, withdrawal_id, HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db()),
        )
    process_historical_balances(database, messages_aggregator)
    issues = issues_manager.list_issues(
        filters=DataIssueFilters(kind=IssueKind.UNMATCHED_BRIDGE.value),
    )
    assert {issue.state for issue in issues} == {IssueState.RESOLVED.value}

    # unlinking the pair reopens both automatically resolved issues on the next run
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute('DELETE FROM history_event_links')
    process_historical_balances(database, messages_aggregator)
    issues = issues_manager.list_issues(
        filters=DataIssueFilters(kind=IssueKind.UNMATCHED_BRIDGE.value),
    )
    assert {issue.state for issue in issues} == {IssueState.OPEN.value}


def test_bitcoin_transfer_updates_sender_and_receiver_buckets(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test bitcoin TRANSFER/NONE events credit the receiving address too.

    Bitcoin events are plain HistoryEvents with no address column, so the counterparty has to
    come from the notes. Without it a change output would only be debited from the sending
    address and never credited to the receiving one, understating the wallet by the full
    change amount on every send.
    """
    sender = 'bc1qdlt2jrplkf0v7ucvhhjhs0qf7cqr0j27k7j7p0'
    change = 'bc1qm4lpczdpkcs6j4twpzd2lgguy0sd8zzsm6puhl'
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='btc_receive',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_BITCOIN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=FVal('10'),
                location_label=sender,
                notes='Receive 10 BTC from bc1q5242kk7ut5nkyv74g765amvwqnglrya6xgj6mz',
            ), HistoryEvent(
                group_identifier='btc_change',
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_BITCOIN,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=FVal('3'),
                location_label=sender,
                notes=f'Transfer 3 BTC to {change}',
            )],
        )

    process_historical_balances(database, messages_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, asset, location_label, metric_value FROM event_metrics '
            'ORDER BY timestamp, metric_value',
        ).fetchall() == [
            (1000, A_BTC.identifier, sender, '10'),
            (2000, A_BTC.identifier, change, '3'),  # credited, not lost
            (2000, A_BTC.identifier, sender, '7'),
        ]


def test_empty_historical_balance_processing_notifies_completion(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    with patch.object(messages_aggregator, 'add_message') as add_message:
        assert process_historical_balances(database, messages_aggregator) is True

    add_message.assert_called_once_with(
        message_type=WSMessageType.HISTORICAL_BALANCE_PROCESSING_COMPLETED,
        data={},
    )


def test_processing_records_earliest_from_ts_for_pending_detection(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    def pending() -> int | None:
        with database.conn.read_ctx() as cursor:
            return database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.PENDING_DETECTION_FROM_TS,
            )

    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(9_000))
    assert pending() == 9_000
    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(4_000))
    assert pending() == 4_000
    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(7_000))
    assert pending() == 4_000
    process_historical_balances(database, messages_aggregator)
    assert pending() == 0
    process_historical_balances(database, messages_aggregator, from_ts=TimestampMS(7_000))
    assert pending() == 0


@pytest.mark.parametrize(
    'event_type',
    [
        HistoryEventType.RENEW,
        HistoryEventType.RECEIVE,
    ],
)
def test_negative_event_amount_stops_bucket_and_writes_data_issue(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        event_type: HistoryEventType,
) -> None:
    """Events with negative amounts must not be applied and must stop the affected bucket."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        receive_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=TEST_ADDR1,
            ),
        )
        invalid_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('-0.5'),
                location_label=TEST_ADDR1,
            ),
        )
        later_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.25'),
                location_label=TEST_ADDR1,
            ),
        )

    assert process_historical_balances(database, messages_aggregator) is True

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(receive_id, '1')]
        assert cursor.execute(
            'SELECT event_identifier, event_timestamp, derived_balance_before_event, '
            'negative_amount, issue_kind FROM bucket_processing_stops',
        ).fetchall() == [(invalid_id, 2000, '1', '-0.5', IssueKind.INVALID_EVENT_AMOUNT.value)]
        issue_row = cursor.execute(
            'SELECT kind, state, severity, event_identifier, payload_json FROM data_issues',
        ).fetchone()
        assert issue_row[:4] == (
            IssueKind.INVALID_EVENT_AMOUNT.value,
            IssueState.OPEN.value,
            'warning',
            invalid_id,
        )
        assert json.loads(issue_row[4]) == {
            'event_identifier': invalid_id,
            'amount': '-0.5',
        }

    # Incremental reprocessing after the stopping event must retain the stop.
    assert process_historical_balances(
        database,
        messages_aggregator,
        from_ts=TimestampMS(3000),
    ) is True
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(receive_id, '1')]
        assert cursor.execute(
            'SELECT COUNT(*) FROM event_metrics WHERE event_identifier = ?',
            (later_id,),
        ).fetchone()[0] == 0


def test_kraken_dust_negative_balance_clamped_and_resolves_preexisting_issue(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Kraken-style -2e-76 dust clamps to 0, continues processing, and resolves prior issues."""
    events_db = DBHistoryEvents(database)
    try:
        with database.user_write() as write_cursor:
            deposit_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    group_identifier='kraken_1',
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_EUR,
                    amount=FVal('1e-76'),
                    location_label='kraken',
                ),
            )
            dust_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    group_identifier='kraken_2',
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_EUR,
                    amount=FVal('3e-76'),  # shortfall = -2e-76
                    location_label='kraken',
                ),
            )
            later_deposit_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    group_identifier='kraken_3',
                    sequence_index=0,
                    timestamp=TimestampMS(3_000),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_EUR,
                    amount=FVal('50'),
                    location_label='kraken',
                ),
            )
            # First disable clamping to create a pre-existing stop and open NEGATIVE_BALANCE issue
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(negative_balance_dust_threshold=ZERO),
            )

        assert process_historical_balances(database, messages_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
            ).fetchall() == [(deposit_id, str(FVal('1e-76')))]
            assert len(get_bucket_stops(cursor)) == 1
            assert cursor.execute(
                'SELECT kind, state, event_identifier FROM data_issues',
            ).fetchall() == [(IssueKind.NEGATIVE_BALANCE.value, IssueState.OPEN.value, dust_spend_id)]  # noqa: E501

        # Re-enable default threshold and reprocess: dust clamps, later event applies, issue resolves  # noqa: E501
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(
                    negative_balance_dust_threshold=DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
                ),
            )
            assert database.get_static_cache(
                cursor=write_cursor,
                name=DBCacheStatic.STALE_BALANCES_FROM_TS,
            ) == '0'

        assert process_historical_balances(database, messages_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
            ).fetchall() == [
                (deposit_id, str(FVal('1e-76'))),
                (dust_spend_id, '0'),
                (later_deposit_id, '50'),
            ]
            assert len(get_bucket_stops(cursor)) == 0
            assert cursor.execute(
                'SELECT kind, state, event_identifier FROM data_issues',
            ).fetchall() == [
                (IssueKind.NEGATIVE_BALANCE.value, IssueState.RESOLVED.value, dust_spend_id),
            ]
    finally:
        CachedSettings().reset()


def test_negative_balance_dust_threshold_customization_and_bounds(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Shortfalls above the threshold still halt; raising the threshold clamps within bounds;
    negative event amounts are never clamped."""
    events_db = DBHistoryEvents(database)
    try:
        with database.user_write() as write_cursor:
            deposit_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('1'),
                    location_label=TEST_ADDR1,
                ),
            )
            small_over_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('1.000000001'),  # 1e-9 shortfall
                    location_label=TEST_ADDR1,
                ),
            )
            deposit2_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(3_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('2'),
                    location_label=TEST_ADDR1,
                ),
            )
            larger_over_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(4_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('2.000001'),  # 1e-6 shortfall
                    location_label=TEST_ADDR1,
                ),
            )

        # With default threshold (1e-18), 1e-9 shortfall halts at event 2
        assert process_historical_balances(database, messages_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
            ).fetchall() == [(deposit_id, '1')]
            stops = get_bucket_stops(cursor)
            assert len(stops) == 1
            assert next(iter(stops.values())).event_identifier == small_over_spend_id

        # Raising threshold to 1e-8 clamps 1e-9 shortfall, continues, then halts on 1e-6 shortfall
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(negative_balance_dust_threshold=FVal('1e-8')),
            )

        assert process_historical_balances(database, messages_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
            ).fetchall() == [
                (deposit_id, '1'),
                (small_over_spend_id, '0'),
                (deposit2_id, '2'),
            ]
            stops = get_bucket_stops(cursor)
            assert len(stops) == 1
            assert next(iter(stops.values())).event_identifier == larger_over_spend_id

        # A negative event.amount (even dust-sized) must never be clamped
        with database.user_write() as write_cursor:
            invalid_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('-2e-76'),
                    location_label=TEST_ADDR1,
                ),
            )
        assert process_historical_balances(database, messages_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT kind, state, event_identifier FROM data_issues WHERE asset = ?',
                (A_DAI.identifier,),
            ).fetchall() == [
                (IssueKind.INVALID_EVENT_AMOUNT.value, IssueState.OPEN.value, invalid_id),
            ]
    finally:
        CachedSettings().reset()


def test_dust_deficit_does_not_create_synthetic_profit_event(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Protocol withdrawal with a dust shortfall must not synthesize a RECEIVE/REWARD event."""
    events_db = DBHistoryEvents(database)
    try:
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(auto_create_profit_events=True),
            )
            events_db.add_history_events(
                write_cursor,
                [
                    EvmEvent(
                        tx_ref=make_evm_tx_hash(),
                        sequence_index=0,
                        timestamp=TimestampMS(1_000),
                        location=LOCATION_ETHEREUM,
                        event_type=HistoryEventType.RECEIVE,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=A_ETH,
                        amount=FVal('10'),
                        location_label=TEST_ADDR1,
                    ),
                    EvmEvent(
                        tx_ref=make_evm_tx_hash(),
                        sequence_index=0,
                        timestamp=TimestampMS(2_000),
                        location=LOCATION_ETHEREUM,
                        event_type=HistoryEventType.DEPOSIT,
                        event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                        asset=A_ETH,
                        amount=FVal('10'),
                        location_label=TEST_ADDR1,
                        counterparty=CPT_AAVE_V3,
                    ),
                    EvmEvent(
                        tx_ref=make_evm_tx_hash(),
                        sequence_index=0,
                        timestamp=TimestampMS(3_000),
                        location=LOCATION_ETHEREUM,
                        event_type=HistoryEventType.WITHDRAWAL,
                        event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                        asset=A_ETH,
                        amount=FVal('10.00000000000000000002'),  # 2e-20 dust shortfall
                        location_label=TEST_ADDR1,
                        counterparty=CPT_AAVE_V3,
                    ),
                ],
            )

        assert process_historical_balances(database, messages_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT COUNT(*) FROM history_events WHERE type = ? AND subtype = ?',
                (HistoryEventType.RECEIVE.serialize(), HistoryEventSubType.REWARD.serialize()),
            ).fetchone()[0] == 0
            assert len(get_bucket_stops(cursor)) == 0
            assert cursor.execute('SELECT COUNT(*) FROM data_issues').fetchone()[0] == 0
            assert cursor.execute(
                'SELECT metric_value FROM event_metrics '
                'WHERE protocol = ? ORDER BY timestamp DESC LIMIT 1',
                (CPT_AAVE_V3,),
            ).fetchone() == ('0',)
    finally:
        CachedSettings().reset()


def test_rebasing_dust_shortfall_clamped_without_archive_query_or_stop(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Dust shortfalls on rebasing tokens (on-chain and off-chain) clamp to 0 without
    triggering archive RPC queries or halting off-chain buckets."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(
            write_cursor,
            [
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_STETH,
                    amount=FVal('1'),
                    location_label=TEST_ADDR1,
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_STETH,
                    amount=FVal('1.00000000000000000002'),  # 2e-20 dust shortfall
                    location_label=TEST_ADDR1,
                ),
                HistoryEvent(
                    group_identifier='kraken_steth_in',
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_STETH,
                    amount=FVal('1'),
                    location_label='kraken',
                ),
                HistoryEvent(
                    group_identifier='kraken_steth_out',
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_STETH,
                    amount=FVal('1.00000000000000000002'),  # 2e-20 dust shortfall
                    location_label='kraken',
                ),
            ],
        )

    assert process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        chains_aggregator=None,
    ) is True
    with database.conn.read_ctx() as cursor:
        assert len(get_bucket_stops(cursor)) == 0
        assert cursor.execute('SELECT COUNT(*) FROM data_issues').fetchone()[0] == 0
        assert cursor.execute(
            'SELECT location, metric_value FROM event_metrics '
            'WHERE timestamp = 2000 ORDER BY location',
        ).fetchall() == [
            (LOCATION_ETHEREUM, '0'),
            (LOCATION_KRAKEN, '0'),
        ]


def test_legacy_historical_balances_update_clamps_dust(database: DBHandler) -> None:
    """Legacy HistoricalBalancesManager._update_balances respects the dust threshold."""
    in_event = HistoryEvent(
        identifier=1,
        group_identifier='g1',
        sequence_index=0,
        timestamp=TimestampMS(1_000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_EUR,
        amount=FVal('1e-76'),
    )
    dust_out_event = HistoryEvent(
        identifier=2,
        group_identifier='g2',
        sequence_index=0,
        timestamp=TimestampMS(2_000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_EUR,
        amount=FVal('3e-76'),  # shortfall = -2e-76
    )
    real_out_event = HistoryEvent(
        identifier=3,
        group_identifier='g3',
        sequence_index=0,
        timestamp=TimestampMS(3_000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_EUR,
        amount=FVal('0.000001'),
    )

    balances: dict[Asset, FVal] = {}
    assert HistoricalBalancesManager._update_balances(in_event, balances, FVal('1e-18')) is None
    assert HistoricalBalancesManager._update_balances(dust_out_event, balances, FVal('1e-18')) is None  # noqa: E501
    assert A_EUR not in balances  # clamped to zero and cleaned up

    # Disabled threshold (0) reports the negative balance event
    balances = {}
    assert HistoricalBalancesManager._update_balances(in_event, balances, ZERO) is None
    assert HistoricalBalancesManager._update_balances(dust_out_event, balances, ZERO) == (2, 'g2')

    # Real shortfall above threshold reports the negative balance event
    balances = {}
    assert HistoricalBalancesManager._update_balances(in_event, balances, FVal('1e-18')) is None
    assert HistoricalBalancesManager._update_balances(real_out_event, balances, FVal('1e-18')) == (3, 'g3')  # noqa: E501


def test_lowering_dust_threshold_deletes_stale_event_metrics_when_all_events_stop(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Lowering the dust threshold clears stale event_metrics even when every event stops or skips."""  # noqa: E501
    events_db = DBHistoryEvents(database)
    try:
        with database.user_write() as write_cursor:
            spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('1e-19'),
                    location_label=TEST_ADDR1,
                ),
            )
            receive_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                ),
            )

        # Run 1 with default threshold (1e-18): spend clamps to 0, receive writes 10
        assert process_historical_balances(database, messages_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
            ).fetchall() == [(spend_id, '0'), (receive_id, '10')]
            assert len(get_bucket_stops(cursor)) == 0

        # Lower threshold to 0 (marks STALE_BALANCES_FROM_TS = '0') and reprocess from_ts=0:
        # event 1 stops and event 2 is skipped, leaving metrics_batch empty; stale rows must go.
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(negative_balance_dust_threshold=ZERO),
            )
            assert database.get_static_cache(
                cursor=write_cursor,
                name=DBCacheStatic.STALE_BALANCES_FROM_TS,
            ) == '0'

        assert process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            from_ts=TimestampMS(0),
        ) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT * FROM event_metrics').fetchall() == []
            stops = get_bucket_stops(cursor)
            assert len(stops) == 1
            assert next(iter(stops.values())).event_identifier == spend_id
            assert cursor.execute(
                'SELECT kind, state, event_identifier FROM data_issues',
            ).fetchall() == [(IssueKind.NEGATIVE_BALANCE.value, IssueState.OPEN.value, spend_id)]

        # Also verify full-pass (from_ts=None) deletion when all events stop/skip
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(
                    negative_balance_dust_threshold=DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
                ),
            )
        assert process_historical_balances(database, messages_aggregator) is True
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(negative_balance_dust_threshold=ZERO),
            )
        assert process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            from_ts=None,
        ) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT * FROM event_metrics').fetchall() == []
            assert cursor.execute(
                'SELECT kind, state, event_identifier FROM data_issues',
            ).fetchall() == [(IssueKind.NEGATIVE_BALANCE.value, IssueState.OPEN.value, spend_id)]
    finally:
        CachedSettings().reset()


def test_lowering_dust_threshold_resolves_superseded_negative_balance_issue(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Lowering the dust threshold resolves superseded later NEGATIVE_BALANCE issues while
    preserving new stops, pre-from_ts issues, dismissed issues, and manual resolutions."""
    events_db = DBHistoryEvents(database)
    issues_manager = DataIssuesManager(database)
    try:
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(negative_balance_dust_threshold=FVal('0.001')),
            )
            # Bucket 1 (TEST_ADDR1, ETH): event 2 clamped at 0.001, event 3 raises NEGATIVE_BALANCE
            eth_in_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('1'),
                    location_label=TEST_ADDR1,
                ),
            )
            eth_dust_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('1.0001'),  # 0.0001 shortfall <= 0.001
                    location_label=TEST_ADDR1,
                ),
            )
            eth_large_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(3_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('5'),
                    location_label=TEST_ADDR1,
                ),
            )
            # Bucket 2 (TEST_ADDR1, DAI): same pattern, but event 3's issue is DISMISSED
            events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('1'),
                    location_label=TEST_ADDR1,
                ),
            )
            dai_dust_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('1.0001'),
                    location_label=TEST_ADDR1,
                ),
            )
            dai_large_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(3_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('5'),
                    location_label=TEST_ADDR1,
                ),
            )
            # Bucket 3 (TEST_ADDR2, ETH): manually resolved NEGATIVE_BALANCE issue
            manual_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('3'),
                    location_label=TEST_ADDR2,
                ),
            )
            # Bucket 4 (TEST_ADDR2, DAI): pre-from_ts NEGATIVE_BALANCE issue (ts=500 < 1_000)
            pre_from_ts_spend_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(500),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('4'),
                    location_label=TEST_ADDR2,
                ),
            )

        assert process_historical_balances(database, messages_aggregator) is True
        issues_by_event = {
            issue.event_identifier: issue
            for issue in issues_manager.list_issues()
        }
        assert set(issues_by_event) == {
            eth_large_spend_id,
            dai_large_spend_id,
            manual_spend_id,
            pre_from_ts_spend_id,
        }
        issues_manager.dismiss(issues_by_event[dai_large_spend_id].id)
        issues_manager.resolve_manually(issues_by_event[manual_spend_id].id, note='accepted')

        # Lower threshold to 0 and reprocess from_ts=1_000:
        # - eth_dust_spend_id now stops Bucket 1 -> OPEN; superseded eth_large_spend_id -> RESOLVED
        # - dai_dust_spend_id now stops Bucket 2 -> OPEN; dismissed dai_large_spend_id stays DISMISSED  # noqa: E501
        # - manual_spend_id stays manually RESOLVED with its note
        # - pre_from_ts_spend_id (ts=500 < from_ts) stays OPEN
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(negative_balance_dust_threshold=ZERO),
            )

        assert process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            from_ts=TimestampMS(1_000),
        ) is True
        issues_after = {
            issue.event_identifier: issue
            for issue in issues_manager.list_issues()
        }
        assert issues_after[eth_dust_spend_id].state == IssueState.OPEN
        assert issues_after[eth_large_spend_id].state == IssueState.RESOLVED
        assert issues_after[dai_dust_spend_id].state == IssueState.OPEN
        assert issues_after[dai_large_spend_id].state == IssueState.DISMISSED
        assert issues_after[manual_spend_id].state == IssueState.RESOLVED
        assert issues_after[manual_spend_id].payload['resolution'] == {
            'manual': True,
            'note': 'accepted',
        }
        assert issues_after[pre_from_ts_spend_id].state == IssueState.OPEN

        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT event_identifier, metric_value FROM event_metrics '
                'WHERE location_label = ? AND asset = ? ORDER BY timestamp',
                (TEST_ADDR1, A_ETH.identifier),
            ).fetchall() == [(eth_in_id, '1')]
    finally:
        CachedSettings().reset()


def test_reprocess_resolves_negative_balance_issue_when_no_events_remain_at_from_ts(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Deleting a stopping spend cascades its issue immediately while keeping its stop row until
    reprocessing; partial processing clears only covered stops, unaffected earlier issues remain
    open, full deletion removes all event-scoped issues, and empty-history reprocessing clears
    the remaining stops."""
    events_db = DBHistoryEvents(database)
    issues_manager = DataIssuesManager(database)
    with database.user_write() as write_cursor:
        earlier_spend_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='early_bad_spend',
                sequence_index=0,
                timestamp=TimestampMS(500),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('5'),
            ),
        )
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='eur_in',
                sequence_index=0,
                timestamp=TimestampMS(1_000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=FVal('1'),
            ),
        )
        bad_spend_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='eur_bad_spend',
                sequence_index=0,
                timestamp=TimestampMS(2_000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=FVal('2'),
            ),
        )
    assert earlier_spend_id is not None and bad_spend_id is not None

    assert process_historical_balances(database, messages_aggregator) is True
    issues_before = {
        issue.event_identifier: issue
        for issue in issues_manager.list_issues()
    }
    assert issues_before[earlier_spend_id].state == IssueState.OPEN
    assert issues_before[bad_spend_id].state == IssueState.OPEN
    with database.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            'SELECT asset, event_identifier FROM bucket_processing_stops',
        ).fetchall()) == {
            (A_DAI.identifier, earlier_spend_id),
            (A_EUR.identifier, bad_spend_id),
        }

    # Deleting the stopping event cascades its issue immediately while keeping its stop row
    # until reprocessing runs.
    events_db.delete_history_events_by_identifier([bad_spend_id])
    issues_after_delete = {
        issue.event_identifier: issue
        for issue in issues_manager.list_issues()
    }
    assert bad_spend_id not in issues_after_delete
    assert issues_after_delete[earlier_spend_id].state == IssueState.OPEN
    with database.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            'SELECT asset, event_identifier FROM bucket_processing_stops',
        ).fetchall()) == {
            (A_DAI.identifier, earlier_spend_id),
            (A_EUR.identifier, bad_spend_id),
        }

    # Partial reprocessing from ts=2_000 (where total_events == 0) clears only the covered stop
    # while leaving the earlier stop and earlier open issue untouched.
    assert process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=TimestampMS(2_000),
    ) is True
    issues_after_partial = {
        issue.event_identifier: issue
        for issue in issues_manager.list_issues()
    }
    assert list(issues_after_partial) == [earlier_spend_id]
    assert issues_after_partial[earlier_spend_id].state == IssueState.OPEN
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT asset, event_identifier FROM bucket_processing_stops',
        ).fetchall() == [(A_DAI.identifier, earlier_spend_id)]

    # Deleting all remaining events cascades all remaining event-scoped issues immediately,
    # and empty-history reprocessing clears the remaining stops.
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM history_events')
    assert issues_manager.list_issues() == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT asset, event_identifier FROM bucket_processing_stops',
        ).fetchall() == [(A_DAI.identifier, earlier_spend_id)]

    assert process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=None,
    ) is True
    assert issues_manager.list_issues() == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM bucket_processing_stops').fetchone()[0] == 0


def test_reprocess_resolves_negative_balance_issue_when_stopping_event_is_ignored(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """When a stopping event still exists in history_events (e.g. marked ignored) and no active
    events remain at from_ts, reprocessing resolves its issue instead of deleting it and clears
    only the covered stop."""
    events_db = DBHistoryEvents(database)
    issues_manager = DataIssuesManager(database)
    with database.user_write() as write_cursor:
        earlier_spend_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='early_bad_spend',
                sequence_index=0,
                timestamp=TimestampMS(500),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('5'),
            ),
        )
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='eur_in',
                sequence_index=0,
                timestamp=TimestampMS(1_000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=FVal('1'),
            ),
        )
        bad_spend_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='eur_bad_spend',
                sequence_index=0,
                timestamp=TimestampMS(2_000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=FVal('2'),
            ),
        )
    assert earlier_spend_id is not None and bad_spend_id is not None

    assert process_historical_balances(database, messages_aggregator) is True
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE history_events SET ignored = 1 WHERE identifier = ?',
            (bad_spend_id,),
        )
    # Parent event still exists, so its issue remains OPEN until reprocessing runs.
    issues_before_reprocess = {
        issue.event_identifier: issue
        for issue in issues_manager.list_issues()
    }
    assert issues_before_reprocess[bad_spend_id].state == IssueState.OPEN
    assert issues_before_reprocess[earlier_spend_id].state == IssueState.OPEN

    assert process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=TimestampMS(2_000),
    ) is True
    issues_after_partial = {
        issue.event_identifier: issue
        for issue in issues_manager.list_issues()
    }
    assert issues_after_partial[bad_spend_id].state == IssueState.RESOLVED
    assert issues_after_partial[earlier_spend_id].state == IssueState.OPEN
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT asset, event_identifier FROM bucket_processing_stops',
        ).fetchall() == [(A_DAI.identifier, earlier_spend_id)]

    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE history_events SET ignored = 1 WHERE identifier = ?',
            (earlier_spend_id,),
        )
    assert process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=None,
    ) is True
    issues_after_full = {
        issue.event_identifier: issue
        for issue in issues_manager.list_issues()
    }
    assert issues_after_full[earlier_spend_id].state == IssueState.RESOLVED
    assert issues_after_full[bad_spend_id].state == IssueState.RESOLVED
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM bucket_processing_stops').fetchone()[0] == 0


@pytest.mark.parametrize(
    ('debt_extra_data', 'notes'),
    [
        ({'is_liquidation': True}, 'Repay 66336.36794 USDC in a Compound v3 liquidation'),
        ({'is_liquidation': True}, 'Custom edited liquidation note'),
        (None, 'Repay 66336.36794 USDC in a Compound v3 liquidation'),
    ],
    ids=['compound_v3_is_liquidation', 'compound_v3_is_liquidation_custom_notes', 'legacy_compound_v3_row'],  # noqa: E501
)
def test_compound_v3_liquidation_debt_settlement_preserves_wallet_balance_continuity(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        debt_extra_data: dict[str, bool] | None,
        notes: str,
) -> None:
    """Compound v3 protocol-settled liquidation debt (SPEND/PAYBACK_DEBT with
    extra_data={'is_liquidation': True} or legacy Compound v3 liquidation rows) must not debit
    wallet USDC or halt subsequent USDC metrics, while ordinary wallet repayments continue to
    debit the wallet."""
    comet = string_to_evm_address('0xc3d688B66703497DAA19211EEdff47f25384cdc3')
    liquidation_debt = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=2,
        timestamp=TimestampMS(5_000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        asset=A_USDC,
        amount=FVal('66336.36794'),
        location_label=TEST_ADDR1,
        counterparty=CPT_COMPOUND_V3,
        address=comet,
        notes=notes,
        extra_data=debt_extra_data,
    )
    assert Bucket.effects_with_rule(liquidation_debt) == (
        BucketEffectRule.IGNORED_PROTOCOL_DEBT_SETTLEMENT,
        [],
    )
    assert HistoricalBalancesManager._update_balances(
        event=liquidation_debt,
        current_balances={},
        dust_threshold=ZERO,
    ) is None

    ordinary_repay = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(8_000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        asset=A_USDC,
        amount=FVal('100'),
        location_label=TEST_ADDR1,
        counterparty=CPT_COMPOUND_V3,
        address=comet,
        notes='Repay 100 USDC on Compound v3',
    )
    assert Bucket.effects_with_rule(ordinary_repay) == (
        BucketEffectRule.WALLET,
        [(Bucket(
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            protocol=None,
            asset=A_USDC.identifier,
        ), EventDirection.OUT)],
    )

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_WETH,
                    amount=FVal('50'),
                    location_label=TEST_ADDR1,
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                    asset=A_WETH,
                    amount=FVal('50'),
                    location_label=TEST_ADDR1,
                    counterparty=CPT_COMPOUND_V3,
                    address=comet,
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(3_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.GENERATE_DEBT,
                    asset=A_USDC,
                    amount=FVal('66336.36794'),
                    location_label=TEST_ADDR1,
                    counterparty=CPT_COMPOUND_V3,
                    address=comet,
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(4_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_USDC,
                    amount=FVal('66336.36794'),
                    location_label=TEST_ADDR1,
                ),
                EvmEvent(
                    tx_ref=liquidation_debt.tx_ref,
                    sequence_index=1,
                    timestamp=TimestampMS(5_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.LOSS,
                    event_subtype=HistoryEventSubType.LIQUIDATE,
                    asset=A_WETH,
                    amount=FVal('50'),
                    location_label=TEST_ADDR1,
                    counterparty=CPT_COMPOUND_V3,
                    address=comet,
                    notes='Lost 50 WETH in a Compound v3 forced liquidation',
                ),
                liquidation_debt,
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(6_000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_USDC,
                    amount=FVal('500'),
                    location_label=TEST_ADDR1,
                ),
                ordinary_repay,
            ],
        )

    assert process_historical_balances(database, messages_aggregator) is True
    with database.conn.read_ctx() as cursor:
        usdc_metrics = cursor.execute(
            'SELECT timestamp, protocol, metric_value FROM event_metrics '
            'WHERE asset = ? ORDER BY timestamp, sequence_index',
            (A_USDC.identifier,),
        ).fetchall()
        weth_protocol_metrics = cursor.execute(
            'SELECT timestamp, metric_value FROM event_metrics '
            'WHERE asset = ? AND protocol = ? ORDER BY timestamp',
            (A_WETH.identifier, CPT_COMPOUND_V3),
        ).fetchall()

    assert usdc_metrics == [
        (3_000, None, '66336.36794'),
        (4_000, None, '0'),
        (6_000, None, '500'),
        (8_000, None, '400'),
    ]
    assert weth_protocol_metrics == [(2_000, '50'), (5_000, '0')]
    assert DataIssuesManager(database).list_issues() == []


@pytest.mark.parametrize(
    ('counterparty', 'asset_id', 'amount', 'notes'),
    [
        (
            CPT_AAVE_V1,
            'eip155:1/erc20:0xA64BD6C70Cb9051F6A9ba1F163Fdc07E0DfB5F84',
            '38.160293005291481434',
            'Payback 38.160293005291481434 aLINK for an aave-v1 position',
        ),
        (
            CPT_AAVE_V2,
            'eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf',
            '0.910875161581518408',
            'Payback 0.910875161581518408 variableDebtWETH for an AAVE v2 position',
        ),
        (
            CPT_AAVE_V3,
            'eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004',
            '100',
            'Payback 100 variableDebtEthUSDC for an AAVE v3 position',
        ),
    ],
    ids=['aave_v1_alink', 'aave_v2_variable_debt_weth', 'aave_v3_variable_debt_usdc'],
)
def test_aave_liquidation_payback_debt_still_debits_wallet_bucket(
        counterparty: str,
        asset_id: str,
        amount: str,
        notes: str,
) -> None:
    """Aave v1/v2/v3 liquidation SPEND/PAYBACK_DEBT events mutate real on-chain ERC-20 outflows
    of wallet-held aTokens or debt tokens, so extra_data={'is_liquidation': True} must keep
    routing them to BucketEffectRule.WALLET and debiting wallet balances."""
    asset = Asset(asset_id)
    spend_amount = FVal(amount)
    evm_liquidation = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=1,
        timestamp=TimestampMS(5_000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        asset=asset,
        amount=spend_amount,
        location_label=TEST_ADDR1,
        counterparty=counterparty,
        notes=notes,
        extra_data={'is_liquidation': True},
    )
    assert is_protocol_liquidation_debt_settlement(evm_liquidation) is False
    assert Bucket.effects_with_rule(evm_liquidation) == (
        BucketEffectRule.WALLET,
        [(Bucket(
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            protocol=None,
            asset=asset.identifier,
        ), EventDirection.OUT)],
    )

    balances = {asset: spend_amount}
    assert HistoricalBalancesManager._update_balances(
        event=evm_liquidation,
        current_balances=balances,
        dust_threshold=ZERO,
    ) is None
    assert balances == {}

    plain_history_event = HistoryEvent(
        group_identifier='g-aave-liq',
        sequence_index=1,
        timestamp=TimestampMS(5_000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        asset=asset,
        amount=spend_amount,
        location_label=TEST_ADDR1,
        notes=notes,
        extra_data={'is_liquidation': True},
    )
    assert is_protocol_liquidation_debt_settlement(plain_history_event) is False
    plain_balances = {asset: spend_amount}
    assert HistoricalBalancesManager._update_balances(
        event=plain_history_event,
        current_balances=plain_balances,
        dust_threshold=ZERO,
    ) is None
    assert plain_balances == {}


def test_concurrent_event_deletion_aborts_historical_balances_cleanly(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Deleting a loaded, not-yet-flushed event mid-pass aborts historical balances cleanly as
    stale instead of crashing with IntegrityError, and resuming matches a clean run."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        ev1_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1_000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
            ),
        )
        ev2_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2_000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('3'),
                location_label=TEST_ADDR1,
            ),
        )
        ev3_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3_000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
            ),
        )
        ev4_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(4_000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=TEST_ADDR1,
            ),
        )

    from rotkehlchen.tasks.historical_balances import (
        _apply_to_buckets as real_apply_to_buckets,
    )

    deleted = False

    def delete_ev3_when_processing_ev4(*args: Any, **kwargs: Any) -> None:
        nonlocal deleted
        event = kwargs['event']
        if not deleted and event.identifier == ev4_id:
            deleted = True
            with database.user_write() as write_cursor:
                write_cursor.execute('DELETE FROM history_events WHERE identifier = ?', (ev3_id,))
        real_apply_to_buckets(*args, **kwargs)

    with (
        patch('rotkehlchen.tasks.historical_balances.METRICS_BATCH_SIZE', 2),
        patch(
            'rotkehlchen.tasks.historical_balances._apply_to_buckets',
            side_effect=delete_ev3_when_processing_ev4,
        ),
    ):
        assert process_historical_balances(database, messages_aggregator) is False

    assert deleted is True
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
        ) is None
        stale_from_ts = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        )
        mod_ts = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
        )
        assert stale_from_ts == '0'
        assert mod_ts is not None
        assert int(mod_ts) > 0

    assert process_historical_balances(database, messages_aggregator) is True
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) is None
        assert cursor.execute(
            'SELECT event_identifier, metric_value FROM event_metrics ORDER BY timestamp',
        ).fetchall() == [(ev1_id, '5'), (ev2_id, '8'), (ev4_id, '7')]


def test_non_missing_event_integrity_error_reraises_in_historical_balances(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """An IntegrityError in _write_metrics_batch when all batch events still exist re-raises."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1_000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
            ),
        )

    with (
        patch(
            'rotkehlchen.tasks.historical_balances._write_metrics_batch',
            side_effect=sqlcipher.IntegrityError('UNIQUE constraint failed'),  # pylint: disable=no-member
        ),
        pytest.raises(sqlcipher.IntegrityError, match='UNIQUE constraint failed'),  # pylint: disable=no-member
    ):
        process_historical_balances(database, messages_aggregator)


def _liquity_event(timestamp: int, amount: str, deposit: bool = False) -> EvmEvent:
    return EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(timestamp),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.DEPOSIT if deposit else HistoryEventType.WITHDRAWAL,
        event_subtype=(
            HistoryEventSubType.DEPOSIT_TO_PROTOCOL if deposit
            else HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
        ),
        asset=A_ETH,
        amount=FVal(amount),
        location_label=TEST_ADDR1,
        counterparty=CPT_LIQUITY,
    )


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('raw_delete', [False, True])
def test_profit_adjustment_rechecks_scheduled_range(database: DBHandler, raw_delete: bool) -> None:
    """A deletion before the worker starts can invalidate its opening protocol balance."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        events_db.add_history_events(cursor, [
            _make_balance_event(1000),
            _liquity_event(2000, '5', deposit=True),
        ])
        earlier = events_db.add_history_event(cursor, _liquity_event(3000, '3'))
        events_db.add_history_event(cursor, _liquity_event(4000, '2'))
    assert earlier is not None
    assert process_historical_balances(database, database.msg_aggregator) is True

    with database.user_write() as cursor:
        events_db.add_history_event(cursor, _liquity_event(5000, '2'))
    scheduled = _get_stale_cache_values(database)[0]
    assert scheduled == 5000
    if raw_delete:
        with database.user_write() as cursor:
            cursor.execute('DELETE FROM history_events WHERE identifier=?', (earlier,))
    else:
        assert events_db.delete_history_events_by_identifier([earlier], force_delete=True) is None
    stale_from, revision = _get_stale_cache_values(database)
    assert stale_from == 3000
    assert revision is not None

    assert process_historical_balances(
        database=database,
        msg_aggregator=database.msg_aggregator,
        from_ts=TimestampMS(scheduled),
    ) is True
    assert _get_stale_cache_values(database) == (None, revision)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT type, subtype, amount FROM history_events WHERE timestamp=5000',
        ).fetchall() == [('withdrawal', 'withdraw from protocol', '2')]
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE protocol=? AND timestamp=5000',
            (CPT_LIQUITY,),
        ).fetchone() == ('1',)


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('withdrawn', ['5', '4'])
def test_profit_adjustment_after_flushed_deletion(database: DBHandler, withdrawn: str) -> None:
    """A committed metric can disappear before a later full or partial profit adjustment."""
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [
            _make_balance_event(1000),
            _liquity_event(2000, '5', deposit=True),
            _liquity_event(3000, withdrawn),
            _liquity_event(4000, '2'),
        ])

    def delete_flushed_withdrawal() -> None:
        with database.user_write() as cursor:
            cursor.execute(
                'DELETE FROM history_events WHERE timestamp=3000 AND identifier IN '
                '(SELECT event_identifier FROM event_metrics)',
            )

    with (
        patch('rotkehlchen.tasks.historical_balances.METRICS_BATCH_SIZE', 1),
        patch('rotkehlchen.tasks.historical_balances.checkpoint', delete_flushed_withdrawal),
    ):
        processed = process_historical_balances(database, database.msg_aggregator)

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT type, subtype, amount, sequence_index FROM history_events '
            'WHERE timestamp>=3000',
        ).fetchall() == [('withdrawal', 'withdraw from protocol', '2', 0)]
    assert processed is False
    _assert_resume_from_stale_timestamp(database, database.msg_aggregator, expected_from_ts=0)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE protocol=? AND timestamp=4000',
            (CPT_LIQUITY,),
        ).fetchone() == ('3',)


def _insert_history_event_with_identifier(
        cursor: DBCursor,
        event: HistoryBaseEntry,
        identifier: int,
) -> int:
    """Explicitly insert a history event with a chosen identifier to simulate manual ID reuse."""
    for idx, (insertquery, _, bindings) in enumerate(event.serialize_for_db()):
        if idx == 0:
            query = insertquery.replace(
                'history_events(', 'history_events(identifier, ', 1,
            ).replace(
                'VALUES(', 'VALUES(?, ', 1,
            ).replace(
                'VALUES (', 'VALUES (?, ', 1,
            )
            cursor.execute(f'INSERT INTO {query}', (identifier, *bindings))
        else:
            cursor.execute(f'INSERT INTO {insertquery}', (identifier, *bindings))
    return identifier


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('deleted', ['earlier', 'replaced', 'raw'])
def test_profit_adjustment_rejects_stale_history(database: DBHandler, deleted: str) -> None:
    """A stale protocol balance must never turn a valid withdrawal or reused ID into income."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        events_db.add_history_events(cursor, [
            _make_balance_event(1000),
            _liquity_event(2000, '5', deposit=True),
            _liquity_event(3000, '5'),
            _liquity_event(4000, '2'),
        ])

    def load_then_delete(
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery,
    ) -> list[HistoryBaseEntry]:
        events = events_db.get_history_events_internal(cursor=cursor, filter_query=filter_query)
        earlier, later = events[-2:]
        assert earlier.identifier is not None and later.identifier is not None
        if deleted == 'raw':
            with database.user_write() as write_cursor:
                write_cursor.execute(
                    'DELETE FROM history_events WHERE identifier=?', (earlier.identifier,),
                )
        else:
            assert events_db.delete_history_events_by_identifier(
                identifiers=[later.identifier if deleted == 'replaced' else earlier.identifier],
                force_delete=True,
            ) is None
            if deleted == 'replaced':
                with database.user_write() as write_cursor:
                    assert _insert_history_event_with_identifier(
                        write_cursor, _make_balance_event(5000, '8'), later.identifier,
                    ) == later.identifier
        return events

    with patch('rotkehlchen.tasks.historical_balances.DBHistoryEvents') as db:
        db.return_value.get_history_events_internal.side_effect = load_then_delete
        assert process_historical_balances(database, database.msg_aggregator) is False

    _assert_resume_from_stale_timestamp(database, database.msg_aggregator, expected_from_ts=0)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT type, subtype, amount, notes FROM history_events WHERE timestamp >= 4000',
        ).fetchall() == (
            [('receive', 'none', '8', None)] if deleted == 'replaced'
            else [('withdrawal', 'withdraw from protocol', '2', None)]
        )


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
def test_profit_adjustments_allow_own_writes(database: DBHandler) -> None:
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [
            _make_balance_event(1000),
            _liquity_event(2000, '5', deposit=True),
            _liquity_event(3000, '6'),
            _liquity_event(4000, '2'),
        ])
    assert process_historical_balances(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT amount FROM history_events WHERE subtype='reward' ORDER BY timestamp",
        ).fetchall() == [('1',), ('2',)]


@contextmanager
def _reuse_id_after_rollback(database: DBHandler, identifier: int) -> Generator[DBCursor]:
    """Simulate another writer restoring the old ID once the writer lock is released."""
    try:
        with database.conn.write_ctx() as cursor:
            yield cursor
    finally:
        with database.conn.write_ctx() as cursor:
            assert _insert_history_event_with_identifier(
                cursor, _make_balance_event(3000), identifier,
            ) == identifier


def test_metrics_deletion_checked_before_writer_release(database: DBHandler) -> None:
    with database.user_write() as cursor:
        events_db = DBHistoryEvents(database)
        first = events_db.add_history_event(cursor, _make_balance_event(1000))
        assert first is not None
        assert (last := events_db.add_history_event(cursor, _make_balance_event(2000))) is not None
        cursor.execute('DELETE FROM history_events WHERE identifier=?', (last,))

    with patch.object(database, 'user_write', side_effect=[
        _reuse_id_after_rollback(database, last), database.user_write(),
    ]):
        assert _flush_metrics_batch(
            database=database,
            metrics_batch=[
                (first, LOCATION_ETHEREUM, None, None, 'balance', '10', 'ETH', 1000, 0, 1000),
                (last, LOCATION_ETHEREUM, None, None, 'balance', '20', 'ETH', 2000, 0, 2000),
            ],
            from_ts=None,
            first_batch_written=False,
        ) is False

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM event_metrics').fetchone()[0] == 0
    assert _get_stale_cache_values(database)[0] == 0


@pytest.mark.parametrize('stop_kind', [
    IssueKind.NEGATIVE_BALANCE,
    IssueKind.INVALID_EVENT_AMOUNT,
])
def test_deleting_stopping_event_cascades_issue_and_stop_lifecycle(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        stop_kind: IssueKind,
) -> None:
    """Deleting a stopping event (NEGATIVE_BALANCE or INVALID_EVENT_AMOUNT) cascades its issue
    immediately while keeping bucket_processing_stops with nullable issue/group links; failed or
    cancelled reprocessing preserves the stop, while successful reprocessing replaces or clears
    it."""
    events_db = DBHistoryEvents(database)
    issues_manager = DataIssuesManager(database)
    stop_amount = FVal('2') if stop_kind == IssueKind.NEGATIVE_BALANCE else FVal('-0.5')
    with database.user_write() as write_cursor:
        receive_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_make_balance_event(1000, '1'),
        )
        stop_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=stop_amount,
                location_label=TEST_ADDR1,
            ),
        )
        later_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_make_balance_event(3000, '0.5'),
        )
    assert receive_id is not None and stop_id is not None and later_id is not None

    assert process_historical_balances(database, messages_aggregator) is True
    open_issues = issues_manager.list_issues()
    assert len(open_issues) == 1
    assert open_issues[0].kind == stop_kind.value
    assert open_issues[0].event_identifier == stop_id

    _, _, stops_before = HistoricalBalancesManager(database).get_balances_at_events(
        event_identifiers=[later_id],
    )
    assert stops_before[later_id].event_identifier == stop_id
    assert stops_before[later_id].issue_kind == stop_kind
    assert stops_before[later_id].issue_id == open_issues[0].id
    assert stops_before[later_id].group_identifier is not None

    # Deleting the stopping event cascades its issue immediately, while the stop survives with
    # nullable issue_id and group_identifier links until reprocessing succeeds.
    assert events_db.delete_history_events_by_identifier([stop_id], force_delete=True) is None
    assert issues_manager.list_issues() == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT event_identifier, event_timestamp, issue_kind FROM bucket_processing_stops',
        ).fetchall() == [(stop_id, 2000, stop_kind.value)]
    _, _, stops_after_delete = HistoricalBalancesManager(database).get_balances_at_events(
        event_identifiers=[later_id],
    )
    assert stops_after_delete[later_id].event_identifier == stop_id
    assert stops_after_delete[later_id].issue_kind == stop_kind
    assert stops_after_delete[later_id].issue_id is None
    assert stops_after_delete[later_id].group_identifier is None

    # Failed or cancelled reprocessing before finalization must preserve the surviving stop row.
    for exc in (RuntimeError('processing failed'), TaskCancelledError('processing cancelled')):
        with (
            patch(
                'rotkehlchen.tasks.historical_balances._finalize_processing',
                side_effect=exc,
            ),
            pytest.raises(type(exc)),
        ):
            process_historical_balances(
                database=database,
                msg_aggregator=messages_aggregator,
                from_ts=TimestampMS(2000),
            )
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT event_identifier, event_timestamp, issue_kind '
                'FROM bucket_processing_stops',
            ).fetchall() == [(stop_id, 2000, stop_kind.value)]

    # Successful reprocessing replaces the stop when another stopping event exists.
    with database.user_write() as write_cursor:
        replacement_stop_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(2500),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
            ),
        )
    assert replacement_stop_id is not None
    assert replacement_stop_id > later_id > stop_id
    assert process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=TimestampMS(2000),
    ) is True
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT event_identifier, event_timestamp, issue_kind FROM bucket_processing_stops',
        ).fetchall() == [(replacement_stop_id, 2500, IssueKind.NEGATIVE_BALANCE.value)]
    replacement_issues = issues_manager.list_issues()
    assert len(replacement_issues) == 1
    assert replacement_issues[0].event_identifier == replacement_stop_id
    assert replacement_issues[0].id > open_issues[0].id

    # Deleting the replacement stop and reprocessing successfully clears the stop completely.
    assert events_db.delete_history_events_by_identifier(
        [replacement_stop_id],
        force_delete=True,
    ) is None
    assert issues_manager.list_issues() == []
    assert process_historical_balances(
        database=database,
        msg_aggregator=messages_aggregator,
        from_ts=TimestampMS(2500),
    ) is True
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM bucket_processing_stops').fetchone()[0] == 0
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE event_identifier = ?',
            (later_id,),
        ).fetchone() == ('1.5',)


@pytest.mark.parametrize('issue_case', [
    'negative_balance',
    'invalid_event_amount',
    'unmatched_bridge',
    'rebasing_token',
])
def test_concurrent_deletion_before_write_issue_aborts_and_marks_stale(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        issue_case: str,
) -> None:
    """Deleting an event between issue detection and DataIssuesManager.write_issue() aborts
    historical balance processing as stale rather than raising IntegrityError or marking the pass
    clean, and retrying succeeds."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        if issue_case == 'negative_balance':
            target_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('2'),
                    location_label=TEST_ADDR1,
                ),
            )
        elif issue_case == 'invalid_event_amount':
            target_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('-1'),
                    location_label=TEST_ADDR1,
                ),
            )
        elif issue_case == 'unmatched_bridge':
            events_db.add_history_event(
                write_cursor=write_cursor,
                event=_make_balance_event(1000, '5'),
            )
            target_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.BRIDGE,
                    asset=A_ETH,
                    amount=FVal('1'),
                    location_label=TEST_ADDR1,
                ),
            )
        else:  # rebasing_token
            events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(500),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                ),
            )
            events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                    asset=A_DAI,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                    counterparty=CPT_LIQUITY,
                ),
            )
            target_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(2000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    asset=A_DAI,
                    amount=FVal('12'),
                    location_label=TEST_ADDR1,
                    counterparty=CPT_LIQUITY,
                ),
            )
    assert target_id is not None

    original_write = DataIssuesManager.write_issue_with_state
    deleted = False

    def delete_before_write(
            self: DataIssuesManager,
            *args: Any,
            **kwargs: Any,
    ) -> tuple[int, str | IssueState]:
        nonlocal deleted
        payload = kwargs.get('payload')
        if not deleted and isinstance(payload, dict) and payload.get('event_identifier') == target_id:  # noqa: E501
            deleted = True
            with database.user_write() as cursor:
                cursor.execute('DELETE FROM history_events WHERE identifier = ?', (target_id,))
        return original_write(self, *args, **kwargs)

    if issue_case == 'rebasing_token':
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        with (
            patch.object(DataIssuesManager, 'write_issue_with_state', delete_before_write),
            patch.object(database.msg_aggregator, 'add_message') as add_msg_mock,
        ):
            assert process_historical_balances(
                database=database,
                msg_aggregator=messages_aggregator,
            ) is False
        assert deleted is True
        assert DataIssuesManager(database).list_issues() == []
        assert _get_stale_cache_values(database)[0] == 0
        if issue_case == 'negative_balance':
            assert not any(
                call.kwargs.get('message_type') == WSMessageType.NEGATIVE_BALANCE_DETECTED
                for call in add_msg_mock.call_args_list
            )

        assert process_historical_balances(
            database=database,
            msg_aggregator=messages_aggregator,
            from_ts=TimestampMS(0),
        ) is True
        assert DataIssuesManager(database).list_issues() == []
        assert _get_stale_cache_values(database)[0] is None
    finally:
        if issue_case == 'rebasing_token':
            GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


def test_retry_rebasing_issue_cascaded_deletion_does_not_mask_outcome(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """When a rebasing issue is cascaded away during retry_rebasing_token_issue(), NotFoundError
    is treated as done on success and never masks an original processing failure or
    cancellation."""
    events_db = DBHistoryEvents(database)
    issues_manager = DataIssuesManager(database)

    def seed_remediating_issue(ts: int) -> tuple[int, int]:
        with database.user_write() as write_cursor:
            event_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(ts),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_DAI,
                    amount=FVal('10'),
                    location_label=TEST_ADDR1,
                ),
            )
        assert event_id is not None
        issue_id = issues_manager.write_issue(
            kind=IssueKind.REBASING_TOKEN,
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            protocol=None,
            asset=A_DAI.identifier,
            payload={
                'event_identifier': event_id,
                'block_number': ts,
                'reason': 'archive_node_unavailable',
            },
            ts_start=ts,
            ts_end=ts,
        )
        issues_manager.retry_auto_remediation(issue_id)
        return event_id, issue_id

    # 1) Event deleted during successful reprocessing: NotFoundError treated as completed.
    event_ok, issue_ok = seed_remediating_issue(1000)

    def delete_and_succeed(*_args: Any, **_kwargs: Any) -> bool:
        assert events_db.delete_history_events_by_identifier([event_ok], force_delete=True) is None
        return True

    with patch(
        'rotkehlchen.tasks.historical_balances.process_historical_balances',
        side_effect=delete_and_succeed,
    ):
        retry_rebasing_token_issue(
            database=database,
            msg_aggregator=messages_aggregator,
            chains_aggregator=MagicMock(),
            issue_id=issue_ok,
            from_ts=TimestampMS(1000),
        )
    assert issues_manager.list_issues() == []

    # 2) Event deleted before processing raises RuntimeError or TaskCancelledError: original
    # exception propagates untouched instead of being masked by NotFoundError.
    for ts, exc in (
        (2000, RuntimeError('archive rpc failed')),
        (3000, TaskCancelledError('task cancelled')),
    ):
        event_fail, issue_fail = seed_remediating_issue(ts)

        def delete_and_raise(
                *_args: Any,
                _event_id: int = event_fail,
                _exc: BaseException = exc,
                **_kwargs: Any,
        ) -> bool:
            assert events_db.delete_history_events_by_identifier(
                [_event_id],
                force_delete=True,
            ) is None
            raise _exc

        with (
            patch(
                'rotkehlchen.tasks.historical_balances.process_historical_balances',
                side_effect=delete_and_raise,
            ),
            pytest.raises(type(exc), match=str(exc)),
        ):
            retry_rebasing_token_issue(
                database=database,
                msg_aggregator=messages_aggregator,
                chains_aggregator=MagicMock(),
                issue_id=issue_fail,
                from_ts=TimestampMS(ts),
            )
        assert issues_manager.list_issues() == []

    # 3) Deleting an AUTO_REMEDIATING rebasing event between write_issue_with_state() and
    # update_state() inside _write_rebasing_issue() aborts balance processing as stale.
    with database.user_write() as write_cursor:
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(3500),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
            ),
        )
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(4000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_DAI,
                amount=FVal('10'),
                location_label=TEST_ADDR1,
                counterparty=CPT_LIQUITY,
            ),
        )
        rebasing_withdraw_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(5000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                asset=A_DAI,
                amount=FVal('12'),
                location_label=TEST_ADDR1,
                counterparty=CPT_LIQUITY,
            ),
        )
    assert rebasing_withdraw_id is not None
    remediating_id = issues_manager.write_issue(
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=CPT_LIQUITY,
        asset=A_DAI.identifier,
        payload={
            'event_identifier': rebasing_withdraw_id,
            'block_number': None,
            'reason': 'unsupported_bucket',
        },
        ts_start=5000,
        ts_end=5000,
    )
    issues_manager.retry_auto_remediation(remediating_id)

    original_update_state = DataIssuesManager.update_state
    cascaded_before_update = False

    def delete_before_update_state(
            self: DataIssuesManager,
            *args: Any,
            **kwargs: Any,
    ) -> Any:
        nonlocal cascaded_before_update
        if not cascaded_before_update and kwargs.get('issue_id') == remediating_id:
            cascaded_before_update = True
            with database.user_write() as cursor:
                cursor.execute(
                    'DELETE FROM history_events WHERE identifier = ?',
                    (rebasing_withdraw_id,),
                )
        return original_update_state(self, *args, **kwargs)

    GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=True)
    try:
        with patch.object(DataIssuesManager, 'update_state', delete_before_update_state):
            assert process_historical_balances(
                database=database,
                msg_aggregator=messages_aggregator,
            ) is False
        assert cascaded_before_update is True
        assert _get_stale_cache_values(database)[0] == 0
    finally:
        GlobalDBHandler.set_asset_flag(A_DAI.identifier, AssetFlag.REBASING, enabled=False)


@pytest.mark.parametrize('method', ['value', 'token', 'hybrid'])
@pytest.mark.parametrize(('event_type', 'subtype'), [
    (HistoryEventType.RECEIVE, HistoryEventSubType.REWARD),
    (HistoryEventType.LOSS, HistoryEventSubType.LIQUIDITY_PROVISION_LOSS),
])
def test_lp_profit_has_no_balance_effect(
        method: str,
        event_type: HistoryEventType,
        subtype: HistoryEventSubType,
) -> None:
    event = _make_balance_event(1000)
    event.event_type, event.event_subtype = event_type, subtype
    event.asset = A_EUR if method == 'value' else A_ETH
    wallet_effects = Bucket.from_event(event)
    assert len(wallet_effects) == 1
    event.extra_data = {'lp_profit': {'protocol': 'curve'}}
    assert Bucket.effects_with_rule(event) == (BucketEffectRule.WALLET, wallet_effects)
    event.extra_data = {'lp_profit': {
        'method': method, 'task_id': 'liquidity_pool_profit_processing', 'exit_event_id': 123,
    }}
    assert Bucket.effects_with_rule(event) == (BucketEffectRule.NONE, [])
    assert Bucket.from_event(event) == []


@pytest.mark.parametrize('key', ['lp_operation', 'lp_profit'])
def test_lp_events_cannot_generate_legacy_profit(database: DBHandler, key: str) -> None:
    event = _make_balance_event(1000)
    event.event_type = HistoryEventType.WITHDRAWAL
    event.event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
    event.counterparty = CPT_CURVE
    directions = Bucket.from_event(event)
    assert any(
        bucket.protocol == CPT_CURVE and direction == EventDirection.OUT
        for bucket, direction in directions
    )
    event.extra_data = {key: {}}
    with patch.object(database, 'user_write') as write:
        assert _maybe_add_profit_event(
            database=database,
            event=event,
            bucket_balances={},
            rebasing_assets=frozenset(),
            negative_balance_dust_threshold=ZERO,
            bucket_directions=directions,
            expected_modification_ts=None,
        ) is None
        write.assert_not_called()


def test_balance_canonical_order(database: DBHandler) -> None:
    """Large sequence indexes cannot cross timestamps. Ties follow insertion identifiers."""
    history = DBHistoryEvents(database)
    first = _make_balance_event(1000, '10')
    first.sequence_index = 1500
    with database.user_write() as cursor:
        history.add_history_events(write_cursor=cursor, history=[
            first, _make_balance_event(2000, '2'), _make_balance_event(2000, '3'),
        ])
    manager = HistoricalBalancesManager(database)
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    query = HistoricalBalancesFilterQuery.make(timestamp=Timestamp(3))
    assert manager.get_balances(query) == (False, {A_ETH: FVal(15)})
    assert manager.get_assets_amounts_event_metrics((A_ETH,), Timestamp(0), Timestamp(3)) == (
        False, {Timestamp(1): FVal(10), Timestamp(2): FVal(15)},
    )
    with database.user_write() as cursor:
        history.add_history_event(write_cursor=cursor, event=_make_balance_event(3000, '1'))
    process_historical_balances(
        database=database, msg_aggregator=database.msg_aggregator, from_ts=TimestampMS(3000),
    )
    assert manager.get_balances(query) == (False, {A_ETH: FVal(16)})


def test_exact_bucket_totals(database: DBHandler) -> None:
    other = _make_balance_event(2000, '0.000000000000000001')
    other.location_label = TEST_ADDR2
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=[
            _make_balance_event(1000, '1'), other,
        ])
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    assert HistoricalBalancesManager(database).get_balances(
        HistoricalBalancesFilterQuery.make(timestamp=Timestamp(2)),
    ) == (False, {A_ETH: FVal('1.000000000000000001')})


def test_netvalue_opening_holdings(database: DBHandler) -> None:
    untouched = _make_balance_event(1000, '2')
    untouched.asset = A_BTC
    spend = _make_balance_event(86400000, '6')
    spend.event_type = HistoryEventType.SPEND
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=[
            _make_balance_event(1000), untouched, spend, _make_balance_event(86401000),
        ])
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    manager = HistoricalBalancesManager(database)
    opening = {A_ETH.identifier: FVal(10), A_BTC.identifier: FVal(2)}
    closing = {A_ETH.identifier: FVal(4), A_BTC.identifier: FVal(2)}
    result = manager.get_historical_netvalue(Timestamp(2), Timestamp(3))
    assert result.processing_required is False
    assert result.balances == {Timestamp(0): opening}
    assert manager.get_historical_netvalue(Timestamp(2), Timestamp(86400)).balances == {
        Timestamp(0): opening, Timestamp(86400): closing,
    }
    assert manager.get_historical_netvalue(Timestamp(86400), Timestamp(86400)).balances == {
        Timestamp(86400): closing,
    }
    assert manager.get_historical_netvalue(
        Timestamp(2), Timestamp(86400), changes_only=True,
    ).balances == {Timestamp(0): opening, Timestamp(86400): {A_ETH.identifier: FVal(4)}}
    assert manager.get_historical_netvalue(
        Timestamp(86400), Timestamp(86400), changes_only=True,
    ).balances == {Timestamp(86400): closing}


def test_netvalue_liquidation_and_restart(database: DBHandler) -> None:
    """A closed portfolio is still known to be empty until the next receive."""
    spend = _make_balance_event(2 * DAY_IN_MILLISECONDS, '10')
    spend.event_type = HistoryEventType.SPEND
    round_trip = _make_balance_event(DAY_IN_MILLISECONDS + 1, '1')
    round_trip.event_type = HistoryEventType.SPEND
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=[
            _make_balance_event(1000), _make_balance_event(DAY_IN_MILLISECONDS, '1'),
            round_trip, spend, _make_balance_event(5 * DAY_IN_MILLISECONDS - 1, '3'),
            _make_balance_event(5 * DAY_IN_MILLISECONDS, '4'),
        ])
    process_historical_balances(database, database.msg_aggregator)
    manager = HistoricalBalancesManager(database)
    end = Timestamp(5 * DAY_IN_SECONDS - 1)
    assert manager.get_historical_netvalue(
        Timestamp(0), Timestamp(0), changes_only=True,
    ).balances == {}
    assert manager.get_historical_netvalue(
        Timestamp(0), end, changes_only=True,
    ).balances == {
        Timestamp(0): {'ETH': FVal(10)},
        Timestamp(2 * DAY_IN_SECONDS): {'ETH': ZERO},
        Timestamp(4 * DAY_IN_SECONDS): {'ETH': FVal(3)},
    }
    assert manager.get_historical_netvalue(
        Timestamp(3 * DAY_IN_SECONDS), end, changes_only=True,
    ).balances == {
        Timestamp(3 * DAY_IN_SECONDS): {},
        Timestamp(4 * DAY_IN_SECONDS): {'ETH': FVal(3)},
    }


def test_unignore_rebuild(database: DBHandler) -> None:
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=cursor, event=_make_balance_event(1000),
        )
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_ETH)
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    with database.user_write() as cursor:
        database.remove_from_ignored_assets(write_cursor=cursor, asset=A_ETH)
    manager = HistoricalBalancesManager(database)
    query = HistoricalBalancesFilterQuery.make(timestamp=Timestamp(2))
    assert manager.get_balances(query) == (True, None)
    with database.conn.read_ctx() as cursor:
        assert int(database.get_static_cache(
            cursor=cursor, name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) or 0) == 1000
    process_historical_balances(
        database=database, msg_aggregator=database.msg_aggregator, from_ts=TimestampMS(1000),
    )
    assert manager.get_balances(query) == (False, {A_ETH: FVal(10)})


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
def test_incremental_bucket_replay(database: DBHandler) -> None:
    """Only fresh buckets need opening values, even across batches and profit adjustments."""
    from rotkehlchen.tasks import historical_balances

    start = ASSET_FORKS[-1].timestamp  # Earlier replays load the holdings of forked assets first.
    history = DBHistoryEvents(database)
    untouched = _make_balance_event(start + 1000, '123')
    untouched.location_label = TEST_ADDR2
    stopped = _make_balance_event(start + 2000, '3')
    stopped.asset = A_BTC
    stopped.event_type = HistoryEventType.SPEND
    with database.user_write() as cursor:
        history.add_history_events(cursor, [
            _make_balance_event(start + 1000), untouched,
            _liquity_event(start + 2000, '5', deposit=True), stopped,
        ])
    assert process_historical_balances(database, database.msg_aggregator) is True

    after_stop = _make_balance_event(start + 4000)
    after_stop.asset = A_BTC
    with database.user_write() as cursor:
        history.add_history_events(cursor, [
            _liquity_event(start + 3000, '6'), after_stop, _make_balance_event(start + 5000, '2'),
        ])

    with (
        patch.object(historical_balances, 'METRICS_BATCH_SIZE', 1),
        patch.object(
            historical_balances, '_load_bucket_balances_before_ts',
            wraps=historical_balances._load_bucket_balances_before_ts,
        ) as load,
        patch.object(Bucket, 'from_event', wraps=Bucket.from_event) as classify,
    ):
        assert process_historical_balances(
            database, database.msg_aggregator, from_ts=TimestampMS(start + 3000),
        ) is True

    assert classify.call_count == 4  # Three replayed events and the new reward.
    load.assert_called_once()
    assert load.call_args.kwargs['buckets'] == {
        Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, A_ETH.identifier),
        Bucket(LOCATION_ETHEREUM, TEST_ADDR1, CPT_LIQUITY, A_ETH.identifier),
    }
    query = HistoricalBalancesFilterQuery.make(timestamp=Timestamp(start // 1000 + 5))
    manager = HistoricalBalancesManager(database)
    _, incremental = manager.get_balances(query, group_by_account=True)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT amount FROM history_events WHERE subtype='reward'",
        ).fetchall() == [('1',)]
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE timestamp=?', (start + 5000,),
        ).fetchall() == [('13',)]
        assert cursor.execute(
            'SELECT 1 FROM event_metrics WHERE timestamp=?', (start + 4000,),
        ).fetchone() is None

    assert process_historical_balances(database, database.msg_aggregator) is True
    _, rebuilt = manager.get_balances(query, group_by_account=True)
    assert rebuilt == incremental


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('interleaved', [False, True])
def test_profit_split_replay_order(database: DBHandler, interleaved: bool) -> None:
    """The first pass must already follow the order of the rewritten history."""
    from rotkehlchen.tasks import historical_balances

    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        history.add_history_events(cursor, [
            _make_balance_event(1000), _liquity_event(2000, '5', deposit=True),
        ])
    assert process_historical_balances(database, database.msg_aggregator)
    withdrawal = _liquity_event(3000, '6')
    with database.user_write() as cursor:
        history.add_history_event(cursor, withdrawal)
        if interleaved:
            history.add_history_event(cursor, _make_balance_event(3000, '2'))
            following = _make_balance_event(3000, '3')
            following.group_identifier = withdrawal.group_identifier
            following.sequence_index = 1
            history.add_history_event(cursor, following)

    manager = HistoricalBalancesManager(database)
    query = HistoricalBalancesFilterQuery.make(timestamp=Timestamp(3))
    with patch.object(historical_balances, 'METRICS_BATCH_SIZE', 1):
        for start in (TimestampMS(3000), None):
            assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
            assert manager.get_balances(query) == (False, {A_ETH: FVal(16 if interleaved else 11)})
            with database.conn.read_ctx() as cursor:
                assert cursor.execute(
                    'SELECT he.sequence_index, em.sequence_index, em.metric_value '
                    'FROM event_metrics em JOIN history_events he '
                    'ON he.identifier=em.event_identifier '
                    'WHERE em.timestamp=3000 AND em.protocol IS NULL '
                    'ORDER BY he.sequence_index, he.identifier',
                ).fetchall() == (
                    [(0, 0, '7'), (0, 0, '8'), (1, 1, '13'), (2, 2, '16')] if interleaved else
                    [(0, 0, '6'), (1, 1, '11')]
                )


@pytest.mark.parametrize('amount', ['3', '12'])
def test_self_transfer_closing_balance(database: DBHandler, amount: str) -> None:
    """Both legs affect one bucket, even when the recorded opening balance is incomplete."""
    transfer = _make_balance_event(2000, amount)
    transfer.event_type = HistoryEventType.TRANSFER
    transfer.address = TEST_ADDR1
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        history.add_history_events(cursor, [_make_balance_event(1000, '9'), transfer])
    assert process_historical_balances(database, database.msg_aggregator)
    manager = HistoricalBalancesManager(database)
    assert manager.get_balances(HistoricalBalancesFilterQuery.make(timestamp=Timestamp(2))) == (
        False, {A_ETH: FVal(9)},
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE timestamp=2000',
        ).fetchall() == [('9',)]
    with database.user_write() as cursor:
        history.add_history_event(cursor, _make_balance_event(3000, '1'))
    assert process_historical_balances(
        database, database.msg_aggregator, from_ts=TimestampMS(3000),
    )
    assert manager.get_balances(HistoricalBalancesFilterQuery.make(timestamp=Timestamp(3))) == (
        False, {A_ETH: FVal(10)},
    )


def test_legacy_self_transfer_metrics(database: DBHandler) -> None:
    """Older replays persisted the intermediate debit before the closing credit."""
    history = DBHistoryEvents(database)
    transfer = _make_balance_event(2000, '3')
    transfer.event_type = HistoryEventType.TRANSFER
    transfer.address = TEST_ADDR1
    with database.user_write() as cursor:
        opening = history.add_history_event(cursor, _make_balance_event(1000, '9'))
        event_id = history.add_history_event(cursor, transfer)
    assert opening is not None and event_id is not None
    assert process_historical_balances(database, database.msg_aggregator)
    assert _flush_metrics_batch(
        database=database,
        metrics_batch=[
            (opening, LOCATION_ETHEREUM, TEST_ADDR1, None, 'balance', '9', 'ETH', 1000, 0, 1000),
            (event_id, LOCATION_ETHEREUM, TEST_ADDR1, None, 'balance', '6', 'ETH', 2000, 0, 2000),
            (event_id, LOCATION_ETHEREUM, TEST_ADDR1, None, 'balance', '9', 'ETH', 2000, 0, 2000),
        ],
        from_ts=None,
        first_batch_written=False,
    )
    manager = HistoricalBalancesManager(database)
    query = HistoricalBalancesFilterQuery.make(timestamp=Timestamp(2))
    assert manager.get_balances(query) == (True, {A_ETH: FVal(9)})
    with database.user_write() as cursor:  # Model a completed legacy replay.
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.INCOMPLETE_BALANCE_METRICS.value,),
        )
    assert manager.get_balances(query) == (False, {A_ETH: FVal(9)})
    result = manager.get_historical_netvalue(Timestamp(0), Timestamp(2))
    assert result.processing_required is False
    assert result.balances == {Timestamp(0): {'ETH': FVal(9)}}
    assert manager.get_assets_amounts_event_metrics((A_ETH,), Timestamp(0), Timestamp(2)) == (
        False, {Timestamp(1): FVal(9), Timestamp(2): FVal(9)},
    )
    with database.user_write() as cursor:
        history.add_history_event(cursor, _make_balance_event(3000, '1'))
    assert process_historical_balances(
        database, database.msg_aggregator, from_ts=TimestampMS(3000),
    )
    assert manager.get_balances(HistoricalBalancesFilterQuery.make(timestamp=Timestamp(3))) == (
        False, {A_ETH: FVal(10)},
    )


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
def test_profit_split_moves_rebasing_checkpoint(database: DBHandler) -> None:
    """A shifted transfer must still reconcile only after all same-time token activity."""
    withdrawal = _liquity_event(3000, '6')
    shifted = _make_balance_event(3000, '2')
    shifted.tx_ref = withdrawal.tx_ref
    shifted.group_identifier = withdrawal.group_identifier
    shifted.sequence_index = 1
    shifted.asset = A_DAI
    spend = _make_balance_event(3000, '5')
    spend.sequence_index = 1
    spend.asset = A_DAI
    spend.event_type = HistoryEventType.SPEND
    with database.user_write() as cursor:
        _add_test_evm_transactions(database, cursor, [
            (withdrawal.tx_ref, Timestamp(3), 101), (spend.tx_ref, Timestamp(3), 100),
        ])
        DBHistoryEvents(database).add_history_events(cursor, [
            _make_balance_event(1000), _liquity_event(2000, '5', deposit=True),
            withdrawal, shifted, spend,
        ])

    with (
        patch.object(GlobalDBHandler, 'get_asset_ids_with_flag', return_value={A_DAI.identifier}),
        patch(
            'rotkehlchen.tasks.historical_balances._query_rebasing_balance',
            return_value=(FVal(3), None),
        ) as query,
    ):
        assert process_historical_balances(database, database.msg_aggregator)
    query.assert_called_once()
    assert query.call_args.kwargs['event'].tx_ref == withdrawal.tx_ref
    assert query.call_args.kwargs['block_number'] == 101
    _, balances = HistoricalBalancesManager(database).get_balances(
        HistoricalBalancesFilterQuery.make(timestamp=Timestamp(3), asset=A_DAI),
    )
    assert balances == {A_DAI: FVal(3)}


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
def test_profit_split_equal_rewards(database: DBHandler) -> None:
    """A second withdrawal can consume principal before the first withdrawal resumes."""
    other = _liquity_event(3000, '3')
    other.sequence_index = 1
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [
            _make_balance_event(1000), _liquity_event(2000, '5', deposit=True),
            other, _liquity_event(3000, '8'),
        ])

    for start in (None, TimestampMS(3000), None):
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT subtype, amount FROM history_events WHERE timestamp=3000 '
                'ORDER BY sequence_index, identifier',
            ).fetchall() == [
                ('reward', '3'), ('withdraw from protocol', '3'),
                ('reward', '3'), ('withdraw from protocol', '2'),
            ]
            assert cursor.execute(
                'SELECT metric_value FROM event_metrics WHERE timestamp=3000 '
                'AND protocol=? ORDER BY sequence_index',
                (CPT_LIQUITY,),
            ).fetchall() == [('2',), ('0',)]


@pytest.mark.parametrize(('protocol', 'borrow_type'), [
    (CPT_COMPOUND_V3, HistoryEventType.RECEIVE),
    (CPT_LIQUITY, HistoryEventType.WITHDRAWAL),
])
def test_netvalue_loan_lifecycle(
        database: DBHandler,
        messages_aggregator: MessagesAggregator,
        protocol: str,
        borrow_type: HistoryEventType,
) -> None:
    """Loan principal survives spending, settles at zero, and stays separate across wallets."""
    def event(
            day: int,
            amount: int,
            address: str = TEST_ADDR1,
            subtype: HistoryEventSubType = HistoryEventSubType.GENERATE_DEBT,
    ) -> EvmEvent:
        return EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(day * DAY_IN_MILLISECONDS),
            location=LOCATION_ETHEREUM,
            location_label=address,
            event_type=(
                HistoryEventType.SPEND if amount < 0 else
                borrow_type if subtype == HistoryEventSubType.GENERATE_DEBT else
                HistoryEventType.RECEIVE
            ),
            event_subtype=subtype,
            asset=A_USDC,
            amount=FVal(abs(amount)),
            counterparty=protocol if subtype != HistoryEventSubType.NONE else None,
        )

    repay = HistoryEventSubType.PAYBACK_DEBT
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=[
            event(1, 100),
            event(2, -40, subtype=repay),
            event(3, -60, subtype=repay),
            event(5, 25),
            event(6, -25, subtype=HistoryEventSubType.NONE),
            event(7, 27, subtype=HistoryEventSubType.NONE),
            event(8, 10, TEST_ADDR2),
            event(9, -27, subtype=repay),  # Two units of interest cannot reduce the other loan.
        ])
    assert process_historical_balances(database, messages_aggregator)
    manager = HistoricalBalancesManager(database)
    asset = A_USDC.identifier
    end = Timestamp(10 * DAY_IN_SECONDS)
    result = manager.get_historical_netvalue(Timestamp(0), end, changes_only=True)
    assert result.processing_stops == 0
    assert result.liability_assets == []
    assert result.debts == {
        day * DAY_IN_SECONDS: {asset: FVal(balance)}
        for day, balance in [(1, 100), (2, 60), (3, 0), (5, 25), (8, 35), (9, 10)]
    }
    assert result.balances[Timestamp(6 * DAY_IN_SECONDS)] == {asset: ZERO}
    assert result.balances[Timestamp(9 * DAY_IN_SECONDS)] == {asset: FVal(10)}
    start = Timestamp(6 * DAY_IN_SECONDS + 1)
    assert manager.get_historical_netvalue(start, end).debts == {
        day * DAY_IN_SECONDS: {asset: FVal(balance)}
        for day, balance in [(6, 25), (7, 25), (8, 35), (9, 10)]
    }
    with database.user_write() as cursor:
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_USDC)
    assert manager.get_historical_netvalue(Timestamp(0), end, changes_only=True).debts == {}
