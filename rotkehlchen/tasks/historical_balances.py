import json
import logging
import time
from collections import defaultdict
from enum import StrEnum
from functools import partial
from itertools import batched, groupby
from typing import TYPE_CHECKING, Final, Literal, NamedTuple

from eth_utils import is_address, to_checksum_address
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.constants import EVENT_CATEGORY_MAPPINGS, EXCHANGE
from rotkehlchen.accounting.eigenlayer import EigenpodMove, get_accounting_events
from rotkehlchen.accounting.streams import has_stream_history, reconcile_streams
from rotkehlchen.api.websockets.typedefs import (
    HistoricalBalanceProcessingPhase,
    ProgressUpdateSubType,
    WSMessageType,
)
from rotkehlchen.assets.asset import Asset
from rotkehlchen.balances.dust import clamp_dust_negative_balance, is_dust_shortfall
from rotkehlchen.balances.ordering import (
    BlockOrder,
    order_balance_events,
    transaction_blocks,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import CPT_EIGENLAYER
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import (
    CPT_HARVEST_FINANCE,
    FARM_TOKEN_ID,
    HARVEST_AUTO_STAKE,
)
from rotkehlchen.chain.ethereum.modules.harvest_finance.staking import harvest_exit_principals
from rotkehlchen.chain.ethereum.modules.liquity.constants import CPT_LIQUITY, LIQUITY_TROVE_OWNER
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.cowswap.constants import CPT_COWSWAP
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.extrafi.constants import CPT_EXTRAFI
from rotkehlchen.chain.evm.decoding.extrafi.lending import (
    ExtrafiPrincipal,
    ExtrafiReserve,
    is_native_lending_event,
)
from rotkehlchen.chain.evm.decoding.quickswap.constants import (
    CPT_QUICKSWAP_V3,
    CPT_QUICKSWAP_V4,
)
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.evm.decoding.uniswap.constants import (
    CPT_UNISWAP_V3,
    CPT_UNISWAP_V4,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.gnosis.modules.gnosisdao.constants import CPT_GNOSISDAO
from rotkehlchen.chain.hyperliquid.modules.project_x.constants import CPT_PROJECT_X
from rotkehlchen.concurrency import TaskCancelledError, checkpoint
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_ETH2, A_GRT, A_GRT_ARB
from rotkehlchen.db.cache import (
    DBCacheStatic,
    bump_cost_basis_match_cache_version,
    invalidate_deleted_event_caches,
)
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    LP_PROFIT_EXTRA_DATA_KEY,
    SQL_VARIABLE_CHUNK_SIZE,
    HistoryMappingState,
)
from rotkehlchen.db.event_metrics import latest_balance_metrics
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents, get_bitcoin_counterparty_addresses
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import NotFoundError, StaleHistoryError
from rotkehlchen.exchanges.constants import ALL_SUPPORTED_EXCHANGES
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_state import (
    BucketKey,
    BucketRunState,
    BucketStop,
    get_retained_stops,
    invalidate_swapped_asset_identities,
    make_bucket_key,
    replace_bucket_stops,
    wallet_bucket_assets,
)
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import (
    DataIssuesManager,
    EventIssueKey,
    make_auto_remediation_attempt,
)
from rotkehlchen.history.data_issues.types import (
    InvalidEventAmountIssuePayload,
    NegativeBalanceIssuePayload,
    RebasingQueryFailure,
    RebasingTokenIssuePayload,
    UnmatchedBridgeIssuePayload,
)
from rotkehlchen.history.events.structures.base import (
    get_event_direction,
    is_protocol_liquidation_debt_settlement,
)
from rotkehlchen.history.events.structures.evm_event import LP_OPERATION_EXTRA_DATA_KEY, EvmEvent
from rotkehlchen.history.events.structures.onchain_event import OnchainEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.forks import (
    ASSET_FORKS,
    FORK_SEQUENCE_INDEX,
    fork_replay_start,
    pending_forks,
)
from rotkehlchen.history.streams import is_stream
from rotkehlchen.locations.chains import (
    BLOCKCHAIN_LOCATIONS,
    location_to_chain_id,
)
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_ETHEREUM,
    LOCATION_HYPERLIQUID,
    LOCATION_KRAKEN,
)
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.tasks.bridges import (
    get_bridge_match_window,
    get_event_bridge_data,
    get_unmatched_bridge_events,
)
from rotkehlchen.types import (
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    ChainID,
    EventMetricKey,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now, ts_sec_to_ms
from rotkehlchen.utils.mixins.lockable import skip_if_running

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.history.forks import AssetFork
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

type EventTypeSubtypePairs = set[tuple[HistoryEventType, HistoryEventSubType]]
type MetricRow = tuple[
    int | None,
    str,
    str | None,
    str | None,
    str,
    str,
    str,
    int,
    int,
    int,
]

# Counterparties whose liquidations seize collateral that was booked as a deposit to the
# protocol, so the liquidation loss has to leave the protocol bucket instead of the wallet.
PROTOCOL_BUCKET_LIQUIDATION_COUNTERPARTIES: Final = {CPT_COMPOUND_V3}

# Concentrated-liquidity AMM counterparties whose DEPOSIT_TO_PROTOCOL / WITHDRAW_FROM_PROTOCOL
# events are always liquidity-pool movements (impermanent-loss rebalancing prevents per-asset
# protocol buckets). Handling them here covers legacy decoded events without extra_data.
LIQUIDITY_POOL_ONLY_COUNTERPARTIES: Final = {
    CPT_PROJECT_X,
    CPT_QUICKSWAP_V3,
    CPT_QUICKSWAP_V4,
    CPT_UNISWAP_V3,
    CPT_UNISWAP_V4,
}

# Protocol withdrawals that can trigger synthetic interest events when withdrawal exceeds deposit.
PROTOCOL_WITHDRAWAL_EVENTS: Final[EventTypeSubtypePairs] = {
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL),
    (HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET),
}

# Events that affect both wallet and protocol buckets.
# Wallet direction comes from get_event_direction, protocol direction is the opposite.
DUAL_BUCKET_PROTOCOL_EVENTS: Final[EventTypeSubtypePairs] = {
    *PROTOCOL_WITHDRAWAL_EVENTS,
    (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL),
    (HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET),
}

# Kraken and Hyperliquid core staking/unstaking events are internal spot <-> staking moves.
# They don't move the asset out of the user's account, so they should not affect balances.
INTERNAL_STAKING_EVENTS: Final[EventTypeSubtypePairs] = {
    (HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET),
    (HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET),
}
INTERNAL_STAKING_LOCATIONS: Final = {LOCATION_KRAKEN, LOCATION_HYPERLIQUID}
STAKING_REWARD_PROTOCOLS: Final = (CPT_THEGRAPH, CPT_HARVEST_FINANCE)

# Events that affect both sender and receiver wallet buckets.
# Sender direction is OUT, receiver direction is IN.
DUAL_BUCKET_TRANSFER_EVENTS: Final[EventTypeSubtypePairs] = {
    (HistoryEventType.TRANSFER, HistoryEventSubType.NONE),
    (HistoryEventType.TRANSFER, HistoryEventSubType.DONATE),
}

# CowSwap native asset order deposits, refunds and cancellations are an escrow lifecycle. A
# successful order is accounted by its eventual trade, while refunds and cancellations only return
# escrowed assets, so none of these escrow transfers should affect wallet balances.
COWSWAP_ORDER_EVENTS_TO_IGNORE: Final[EventTypeSubtypePairs] = {
    (HistoryEventType.DEPOSIT, HistoryEventSubType.PLACE_ORDER),
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.CANCEL_ORDER),
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REFUND),
}

HYPERCORE_BUCKET_PROTOCOL: Final = 'bucket_hypercore'
"""Protocol of the buckets that hold HyperCore balances.

It is deliberately not a counterparty, so no decoded or user-edited event can share these
buckets with the HyperEVM ones of the same address.
"""

METRICS_BATCH_SIZE: Final = 500
# How many events to process before voluntarily releasing the GIL, so concurrent
# DB readers (e.g. the history page) interleave instead of waiting out the switch
# interval per row while this pure-Python loop runs.
MIN_EVENTS_PROCESSED_TO_SLEEP: Final = 25


def _is_curve_llamalend_repay_withdrawal(event: HistoryBaseEntry) -> bool:
    """Return True for Curve LlamaLend collateral withdrawals after repaying a loan.

    Curve's LLAMMA soft-liquidation AMM converts collateral into the borrowed asset (e.g. crvUSD)
    off-tx, so repaying a loan can return an asset that was never directly deposited into the
    ``curve`` protocol bucket.
    """
    return (
        event.event_type == HistoryEventType.WITHDRAWAL and
        event.event_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL and
        getattr(event, 'counterparty', None) == CPT_CURVE and
        event.notes is not None and
        event.notes.endswith('from Curve after repaying loan')
    )


def get_single_exchange_labels(
        cursor: DBCursor,
        database: DBHandler,
) -> dict[str, str]:
    """Return a ``location -> label`` map for exchanges with exactly one known account label.

    Legacy or imported exchange events can have ``location_label=NULL`` alongside events that
    carry the exchange's label (e.g. ``"Bybit 1"``). When an exchange location has only one
    distinct label across connected credentials and persisted events, normalizing ``NULL`` to
    that label keeps all events for that exchange in a single balance bucket.
    """
    labels_by_location: defaultdict[str, set[str]] = defaultdict(set)
    for connection in database.get_exchange_credentials(cursor):
        if connection.location in ALL_SUPPORTED_EXCHANGES and connection.name != '':
            labels_by_location[str(connection.location)].add(connection.name)

    exchange_locations = [str(loc) for loc in ALL_SUPPORTED_EXCHANGES]
    placeholders = ','.join('?' * len(exchange_locations))
    for location, label in cursor.execute(
        'SELECT DISTINCT location, location_label FROM history_events '
        f'WHERE location IN ({placeholders}) AND location_label IS NOT NULL AND location_label != ""',  # noqa: E501
        exchange_locations,
    ):
        labels_by_location[location].add(label)

    return {
        location: next(iter(labels))
        for location, labels in labels_by_location.items()
        if len(labels) == 1
    }


def _get_wallet_protocol(event: HistoryBaseEntry) -> str | None:
    """Protocol of the bucket that holds what the event's account owns outright.

    HyperCore and HyperEVM share the hyperliquid location and the address, but only HyperEVM
    balances live on chain. Every hyperliquid event that is not an EVM event is HyperCore
    activity, so it is kept in its own bucket and the wallet bucket holds only what a HyperEVM
    node reports.
    """
    if event.location == LOCATION_HYPERLIQUID and not isinstance(event, EvmEvent):
        return HYPERCORE_BUCKET_PROTOCOL

    return None


class BucketEffectRule(StrEnum):
    """The branch of Bucket.effects_with_rule that decided an event's bucket effects.

    Diagnostics report it next to every effect so an effect can be traced to the rule that
    produced it. ``NONE``, ``IGNORED_*`` and ``NO_BALANCE_DIRECTION`` produce no effect.
    """
    NONE = 'none'
    IGNORED_COWSWAP_ESCROW = 'ignored_cowswap_escrow'
    IGNORED_EXCHANGE_INTERNAL_STAKING = 'ignored_exchange_internal_staking'
    IGNORED_EXCHANGE_TRANSFER = 'ignored_exchange_transfer'
    IGNORED_PROTOCOL_DEBT_SETTLEMENT = 'ignored_protocol_debt_settlement'
    PROTOCOL_DEPOSIT_WITHDRAWAL = 'protocol_deposit_withdrawal'
    OWNED_ADDRESS_TRANSFER = 'owned_address_transfer'
    EIGENPOD_QUEUE = 'eigenpod_queue'
    NO_BALANCE_DIRECTION = 'no_balance_direction'
    DELEGATION_MIGRATION = 'delegation_migration'
    PROTOCOL_LIQUIDATION = 'protocol_liquidation'
    WALLET = 'wallet'


type BucketEffects = list[tuple[Bucket, Literal[EventDirection.IN, EventDirection.OUT]]]


# After LP profit and The Graph overrides, these families only affect the wallet or
# have no balance direction. Leave debt settlement and location-dependent categories
# to the full classifier. Only the direction is shared, never the bound buckets.
_WALLET_DIRECTIONS: Final[
    dict[tuple[HistoryEventType, HistoryEventSubType], EventDirection | None]
] = {
    (event_type, subtype): get_event_direction(event_type, subtype, for_balance_tracking=True)
    for event_type in (
        HistoryEventType.RECEIVE,
        HistoryEventType.SPEND,
        HistoryEventType.TRADE,
        HistoryEventType.MULTI_TRADE,
        HistoryEventType.INFORMATIONAL,
        HistoryEventType.EXCHANGE_ADJUSTMENT,
    )
    for subtype, categories in EVENT_CATEGORY_MAPPINGS[event_type].items()
    if subtype != HistoryEventSubType.PAYBACK_DEBT and EXCHANGE not in categories
}


class Bucket(NamedTuple):
    """Represents a unique bucket for tracking historical balances.

    A bucket uniquely identifies where an asset balance is held:
    - location: The blockchain/exchange location (e.g., 'ethereum', 'kraken')
    - location_label: The specific address or account label
    - protocol: The DeFi protocol if funds are deposited there (e.g., 'aave'), or None for wallet
    - asset: The asset identifier
    """
    location: str
    location_label: str | None
    protocol: str | None
    asset: str

    def serialize(self) -> dict[str, str | None]:
        return {
            'asset': self.asset,
            'protocol': self.protocol,
            'location': LocationIdentifier(self.location),
            'location_label': self.location_label,
        }

    @classmethod
    def eigenpod_transfer(cls, move: EigenpodMove) -> BucketEffects:
        """Keep pending ETH separate from spendable funds and other router users."""
        queued = cls(LOCATION_ETHEREUM, move.pod, CPT_EIGENLAYER, A_ETH.identifier)
        if move.is_claim:
            return [
                (queued, EventDirection.OUT),
                (cls(LOCATION_ETHEREUM, move.owner, None, A_ETH.identifier), EventDirection.IN),
            ]
        return [
            (cls(LOCATION_ETHEREUM, move.pod, None, A_ETH.identifier), EventDirection.OUT),
            (queued, EventDirection.IN),
        ]

    @classmethod
    def from_event(
            cls,
            event: HistoryBaseEntry,
            treat_eth2_as_eth: bool = False,
            swapped_asset_ids: Mapping[str, str] | None = None,
            single_exchange_labels: Mapping[str, str] | None = None,
            eigenpod_moves: Mapping[int, EigenpodMove] | None = None,
    ) -> BucketEffects:
        """Returns list of (Bucket, direction) pairs affected by this event.

        See effects_with_rule for the cases handled.
        """
        return cls.effects_with_rule(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=swapped_asset_ids,
            single_exchange_labels=single_exchange_labels,
            eigenpod_moves=eigenpod_moves,
        )[1]

    @classmethod
    def effects_with_rule(
            cls,
            event: HistoryBaseEntry,
            treat_eth2_as_eth: bool = False,
            swapped_asset_ids: Mapping[str, str] | None = None,
            single_exchange_labels: Mapping[str, str] | None = None,
            eigenpod_moves: Mapping[int, EigenpodMove] | None = None,
    ) -> tuple[BucketEffectRule, BucketEffects]:
        """Returns the rule deciding the event's effects and the (Bucket, direction) pairs.

        Handles the following cases:
        - CowSwap native asset order deposits/refunds/cancellations: ignored as escrow transfers
        - Protocol deposits/withdrawals: affects both wallet and protocol buckets
        - Transfers: affects sender (OUT) and receiver (IN) wallet buckets.
        - Wrapped token deposits/redemptions: tracked as wallet-held asset conversions
        - Borrowing/repaying debt: the borrowed assets are held by the wallet, so these are
          tracked in the wallet bucket like any other receive/spend. Compound v3 protocol-settled
          liquidation debt (SPEND/PAYBACK_DEBT with ``extra_data={'is_liquidation': True}`` or
          legacy Compound v3 liquidation rows) never leaves the wallet and has no bucket effect
        - Liquidations of protocol held collateral: tracked in protocol bucket
        - Everything else: tracked in wallet bucket, which for HyperCore activity is its own
          hyperliquid bucket (see _get_wallet_protocol)
        """
        if (
            eigenpod_moves and event.identifier is not None and
            (move := eigenpod_moves.get(event.identifier)) is not None
        ):
            return BucketEffectRule.EIGENPOD_QUEUE, cls.eigenpod_transfer(move)

        # The real join and exit legs already account for every wallet movement.
        lp_profit = (event.extra_data or {}).get(LP_PROFIT_EXTRA_DATA_KEY)
        if (
            isinstance(lp_profit, dict) and
            isinstance(lp_profit.get('task_id'), str) and
            isinstance(lp_profit.get('exit_event_id'), int)
        ):
            return BucketEffectRule.NONE, []

        location = event.location
        location_label = event.location_label
        if (
            location_label is None and
            single_exchange_labels is not None and
            location in ALL_SUPPORTED_EXCHANGES
        ):
            location_label = single_exchange_labels.get(location)
        wallet_protocol = _get_wallet_protocol(event)
        if (
            swapped_asset_ids is not None and
            (cached_asset := swapped_asset_ids.get(event.asset.identifier)) is not None
        ):
            asset = cached_asset
        else:
            asset = (
                A_ETH.identifier if treat_eth2_as_eth is True and event.asset == A_ETH2 else
                event.asset.resolve_swapped_for().identifier
            )
        event_key = (event.event_type, event.event_subtype)
        counterparty = getattr(event, 'counterparty', None)
        if counterparty == CPT_THEGRAPH and event.amount == ZERO:
            return BucketEffectRule.NONE, []  # No evidence of a prior delegation.

        if (
            counterparty == CPT_THEGRAPH and
            event_key == (HistoryEventType.INFORMATIONAL, HistoryEventSubType.NONE) and
            isinstance(event, EvmEvent) and
            location == LOCATION_ETHEREUM and
            location_label is not None and
            event.asset == A_GRT and
            event.amount > ZERO and
            isinstance(delegator := (event.extra_data or {}).get('delegator_l2'), str) and
            is_address(delegator)
        ):
            return BucketEffectRule.DELEGATION_MIGRATION, [
                (cls(location, location_label, CPT_THEGRAPH, asset), EventDirection.OUT),
                (cls(
                    LOCATION_ARBITRUM_ONE, to_checksum_address(delegator),
                    CPT_THEGRAPH, A_GRT_ARB.identifier,
                ), EventDirection.IN),
            ]

        if (direction := _WALLET_DIRECTIONS.get(event_key)) is not None:
            if direction == EventDirection.NEUTRAL:
                return BucketEffectRule.NO_BALANCE_DIRECTION, []
            return BucketEffectRule.WALLET, [
                (cls(location, location_label, wallet_protocol, asset), direction),
            ]

        address = getattr(event, 'address', None)
        if event.event_type == HistoryEventType.TRANSFER and is_stream(event):
            address = (event.extra_data or {}).get('receiver')
        if (  # Bitcoin/BCH events are plain HistoryEvents with no address column, so recover the
            # counterparty from the notes. Without it a transfer between two owned addresses
            # would only debit the sender bucket and never credit the receiver.
            address is None and
            event_key in DUAL_BUCKET_TRANSFER_EVENTS and
            event.location in (LOCATION_BITCOIN, LOCATION_BITCOIN_CASH) and
            len(addresses := get_bitcoin_counterparty_addresses(
                location=event.location,
                notes=event.notes,
            )) == 1
        ):
            address = addresses[0]

        if (
            event_key in COWSWAP_ORDER_EVENTS_TO_IGNORE and
            counterparty == CPT_COWSWAP
        ):
            return BucketEffectRule.IGNORED_COWSWAP_ESCROW, []

        if (  # Only exchange-side events, which have no counterparty. HyperEVM events share
            # the hyperliquid location, but a staking deposit there has a protocol counterparty.
            event.location in INTERNAL_STAKING_LOCATIONS and
            event_key in INTERNAL_STAKING_EVENTS and
            counterparty is None
        ):
            return BucketEffectRule.IGNORED_EXCHANGE_INTERNAL_STAKING, []

        if (
            event.event_type == HistoryEventType.TRANSFER and
            event.location in ALL_SUPPORTED_EXCHANGES
        ):
            return BucketEffectRule.IGNORED_EXCHANGE_TRANSFER, []

        if (
            event.event_type == HistoryEventType.TRANSFER and
            wallet_protocol == HYPERCORE_BUCKET_PROTOCOL
        ):
            transfer_direction = (event.extra_data or {}).get('transfer_direction')
            if transfer_direction is None and event.notes is not None:
                if event.notes.startswith('Hyperliquid spot send from '):
                    transfer_direction = 'in'
                elif (
                    event.notes.startswith('Hyperliquid spot send to ') and
                    event.notes != f'Hyperliquid spot send to {location_label}'
                ):
                    transfer_direction = 'out'
            if transfer_direction in ('in', 'out'):
                return BucketEffectRule.WALLET, [(cls(
                    location=location,
                    location_label=location_label,
                    protocol=wallet_protocol,
                    asset=asset,
                ), EventDirection.IN if transfer_direction == 'in' else EventDirection.OUT)]
            return BucketEffectRule.IGNORED_EXCHANGE_TRANSFER, []

        is_legacy_protocol_asset_event = (
            event_key in (
                (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_ASSET),
                (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REMOVE_ASSET),
            ) and
            event.location in BLOCKCHAIN_LOCATIONS and
            counterparty not in (None, '') and
            counterparty not in ALL_SUPPORTED_EXCHANGES
        )
        is_liquidity_pool = (
            (event.extra_data or {}).get('liquidity_pool') is True or
            (
                (
                    event_key in (
                        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL),
                        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL),
                    ) or
                    is_legacy_protocol_asset_event
                ) and
                counterparty in LIQUIDITY_POOL_ONLY_COUNTERPARTIES
            )
        )
        if is_legacy_protocol_asset_event:  # Legacy DeFi events before migration 46dbfb6ead
            legacy_wallet_direction: Literal[EventDirection.IN, EventDirection.OUT] = (
                EventDirection.OUT
                if event_key == (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_ASSET)
                else EventDirection.IN
            )
            if is_liquidity_pool or counterparty == CPT_GNOSISDAO:
                return BucketEffectRule.WALLET, [(cls(
                    location=location,
                    location_label=location_label,
                    protocol=wallet_protocol,
                    asset=asset,
                ), legacy_wallet_direction)]
            return BucketEffectRule.PROTOCOL_DEPOSIT_WITHDRAWAL, [
                (cls(
                    location=location,
                    location_label=location_label,
                    protocol=wallet_protocol,
                    asset=asset,
                ), legacy_wallet_direction),
                (cls(
                    location=location,
                    location_label=location_label,
                    protocol=counterparty,
                    asset=asset,
                ), EventDirection.IN if legacy_wallet_direction == EventDirection.OUT else EventDirection.OUT),  # noqa: E501
            ]

        if (  # Depositing/withdrawing to protocols affects both wallet and protocol buckets
            event_key in DUAL_BUCKET_PROTOCOL_EVENTS and
            not is_liquidity_pool and
            counterparty not in (None, '') and
            (wallet_direction := event.maybe_get_direction(for_balance_tracking=True)) is not None
        ):
            protocol_label = location_label
            if (
                counterparty == CPT_LIQUITY and location == LOCATION_ETHEREUM and
                event.event_type == HistoryEventType.WITHDRAWAL and
                event.event_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL and
                event.asset == A_ETH and
                isinstance(owner := (event.extra_data or {}).get(LIQUITY_TROVE_OWNER), str) and
                is_address(owner)
            ):
                protocol_label = to_checksum_address(owner)

            return BucketEffectRule.PROTOCOL_DEPOSIT_WITHDRAWAL, [
                (cls(  # type: ignore[list-item]  # wallet_direction will not be neutral for dual bucket protocol events.
                    location=location,
                    location_label=location_label,
                    protocol=wallet_protocol,
                    asset=asset,
                ), wallet_direction),
                (cls(
                    location=location,
                    location_label=protocol_label,
                    protocol=counterparty,
                    asset=(
                        reserve.wrapped_asset if counterparty == CPT_EXTRAFI and
                        (reserve := ExtrafiReserve.from_event(event)) is not None else asset
                    ),
                ), EventDirection.IN if wallet_direction == EventDirection.OUT else EventDirection.OUT),  # noqa: E501
            ]

        if (  # Transfers affect both sender and receiver wallet buckets.
            event_key in DUAL_BUCKET_TRANSFER_EVENTS and
            address is not None
        ):
            # EigenLayer marks native receipts as transfers but keeps the recipient as the label.
            if (
                counterparty == CPT_EIGENLAYER and
                event.event_subtype == HistoryEventSubType.NONE and
                location == LOCATION_ETHEREUM and
                event.asset == A_ETH and
                location_label is not None
            ):
                location_label, address = address, location_label

            return BucketEffectRule.OWNED_ADDRESS_TRANSFER, [
                (cls(
                    location=location,
                    location_label=location_label,
                    protocol=wallet_protocol,
                    asset=asset,
                ), EventDirection.OUT),
                (cls(
                    location=location,
                    location_label=address,
                    protocol=wallet_protocol,
                    asset=asset,
                ), EventDirection.IN),
            ]

        if (
            (direction := event.maybe_get_direction(for_balance_tracking=True)) is None or
            direction == EventDirection.NEUTRAL
        ):
            return BucketEffectRule.NO_BALANCE_DIRECTION, []

        if (
            event_key == (HistoryEventType.LOSS, HistoryEventSubType.LIQUIDATE) and
            counterparty in PROTOCOL_BUCKET_LIQUIDATION_COUNTERPARTIES
        ):
            return BucketEffectRule.PROTOCOL_LIQUIDATION, [(cls(
                location=location,
                location_label=location_label,
                protocol=counterparty,
                asset=asset,
            ), direction)]

        if is_protocol_liquidation_debt_settlement(event):
            return BucketEffectRule.IGNORED_PROTOCOL_DEBT_SETTLEMENT, []

        # Everything else: wallet bucket. Token protocol metadata describes asset identity,
        # not custody.
        return BucketEffectRule.WALLET, [(cls(
            location=location,
            location_label=location_label,
            protocol=wallet_protocol,
            asset=asset,
        ), direction)]


type ModifiedBucketData = tuple[TimestampMS, int]
type ModifiedBuckets = dict[Bucket, ModifiedBucketData]
type RebasingReconciliationPoints = dict[tuple[int, Bucket], int | None]


def _load_bucket_balances_before_ts(
        database: DBHandler,
        from_ts: TimestampMS,
        buckets: set[Bucket],
        treat_eth2_as_eth: bool,
) -> dict[Bucket, FVal]:
    """Seek each requested bucket in the latest-balance index, including legacy ETH2 rows.

    Only a recorded zero establishes that a delegation was fully returned.
    """
    balances: dict[Bucket, FVal] = {}
    requested = [
        bucket._replace(asset=asset)
        for bucket in buckets
        for asset in wallet_bucket_assets(bucket.asset, treat_eth2_as_eth)
    ]
    with database.conn.read_ctx() as cursor:
        for chunk in batched(requested, (SQL_VARIABLE_CHUNK_SIZE - 2) // 4, strict=False):
            for location, label, protocol, asset, value in cursor.execute(
                f"""WITH requested(location, label, protocol, asset) AS (
                        VALUES {','.join(['(?, ?, ?, ?)'] * len(chunk))}
                    )
                    SELECT r.*, (
                        SELECT metric_value FROM event_metrics
                        WHERE metric_key = ? AND location = r.location
                            AND location_label IS r.label AND protocol IS r.protocol
                            AND asset = r.asset AND timestamp < ?
                        ORDER BY timestamp DESC, sequence_index DESC, event_identifier DESC,
                                 id DESC LIMIT 1
                    ) FROM requested r""",
                [*(field for bucket in chunk for field in bucket),
                 EventMetricKey.BALANCE.serialize(), from_ts],
            ):
                if value is not None:
                    key = Bucket(
                        location, label, protocol,
                        A_ETH.identifier if treat_eth2_as_eth and asset == A_ETH2.identifier else asset,  # noqa: E501
                    )
                    balances[key] = balances.get(key, ZERO) + FVal(value)

    return balances


def _load_fork_balances_before_ts(
        database: DBHandler,
        from_ts: TimestampMS,
        forks: Sequence[AssetFork],
        treat_eth2_as_eth: bool,
) -> tuple[dict[Bucket, FVal], ModifiedBuckets]:
    """Load the opening balances of all buckets a pending fork can read or credit.

    A fork credits holdings that no replayed event touches, so they cannot wait for the
    prefetch of an event batch. Each balance comes with the event its fork metric refers to.
    """
    balances: dict[Bucket, FVal] = {}
    anchors: ModifiedBuckets = {}
    if len(forks) == 0:
        return balances, anchors

    assets = sorted({
        asset
        for fork in forks
        for forked in (fork.parent, fork.child)
        for asset in wallet_bucket_assets(forked, treat_eth2_as_eth)
    })
    with database.conn.read_ctx() as cursor:
        for location, label, protocol, asset, value, event_id, timestamp in latest_balance_metrics(
            cursor=cursor,
            filters=f"AND timestamp < ? AND asset IN ({','.join('?' * len(assets))})",
            bindings=(from_ts, *assets),
        ):
            bucket = Bucket(
                location, label, protocol,
                A_ETH.identifier if treat_eth2_as_eth and asset == A_ETH2.identifier else asset,
            )
            balances[bucket] = balances.get(bucket, ZERO) + FVal(value)
            anchor = (timestamp, event_id)
            anchors[bucket] = max(anchors.get(bucket, anchor), anchor)

    return balances, anchors


def _events_with_bucket_effects(
        database: DBHandler,
        events: Sequence[HistoryBaseEntry],
        from_ts: TimestampMS | None,
        balances: dict[Bucket, FVal],
        treat_eth2_as_eth: bool,
        classify: Callable[[HistoryBaseEntry], BucketEffects],
        rebasing_effects: dict[int, BucketEffects],
) -> Iterator[tuple[HistoryBaseEntry, BucketEffects]]:
    """Reuse reconciliation effects and prefetch only unseen buckets before each replay batch.

    Retained stops are already in balances. Earlier batches own their running balances even
    after the corresponding metrics have been flushed.
    """
    def effects(event: HistoryBaseEntry) -> BucketEffects:
        if event.identifier is not None and event.identifier in rebasing_effects:
            return rebasing_effects.pop(event.identifier)
        return classify(event)

    if from_ts is None or from_ts == 0:
        for event in events:
            yield event, effects(event)
        return

    looked_up = set(balances)
    for batch in batched(events, METRICS_BATCH_SIZE, strict=False):
        prepared = [(event, effects(event)) for event in batch]
        if len(missing := {
            bucket for _, directions in prepared for bucket, _ in directions
            if bucket not in looked_up
        }) != 0:
            looked_up.update(missing)
            balances.update(_load_bucket_balances_before_ts(
                database=database,
                from_ts=from_ts,
                buckets=missing,
                treat_eth2_as_eth=treat_eth2_as_eth,
            ))
        yield from prepared


def resolve_bucket_asset_ids(
        events: Sequence[HistoryBaseEntry],
        treat_eth2_as_eth: bool,
) -> dict[str, str]:
    """Pre-resolve each distinct event asset identifier to its bucket asset identifier.

    Folds ``treat_eth2_as_eth`` and ``Asset.resolve_swapped_for()`` into a plain dict once per
    pass so hot loops avoid repeated ``AssetResolver`` LRU lock acquisitions and lowercasing.
    """
    resolved: dict[str, str] = {}
    for event in events:
        asset_id = event.asset.identifier
        if asset_id in resolved:
            continue
        resolved[asset_id] = (
            A_ETH.identifier if treat_eth2_as_eth is True and event.asset == A_ETH2 else
            event.asset.resolve_swapped_for().identifier
        )
    return resolved


def _get_rebasing_reconciliation_points(
        database: DBHandler,
        events: Sequence[HistoryBaseEntry],
        rebasing_assets: frozenset[str],
        classify: Callable[[HistoryBaseEntry], BucketEffects],
) -> tuple[RebasingReconciliationPoints, dict[int, BucketEffects]]:
    """Return reconciliation points and the rebasing effects already classified for replay.

    Chains with sub-second blocks can have multiple blocks at the same timestamp.
    Reconciling once at the timestamp's final event against its highest block ensures the queried
    end-of-block balance covers every event applied for that timestamp and no later event.
    """
    if len(rebasing_assets) == 0:
        return {}, {}

    effects: dict[int, BucketEffects] = {}
    rebasing_events: list[EvmEvent] = []
    transaction_keys: set[tuple[bytes, int]] = set()
    for event in events:
        if (
            event.identifier is None or
            not isinstance(event, EvmEvent) or
            event.asset.identifier not in rebasing_assets
        ):
            continue

        effects[event.identifier] = classify(event)
        if len(effects[event.identifier]) == 0:
            continue

        rebasing_events.append(event)
        transaction_keys.add((
            bytes(event.tx_ref),
            location_to_chain_id(event.location),
        ))

    parents = transaction_blocks(database, transaction_keys)
    last_points: dict[tuple[int, TimestampMS, Bucket], tuple[int, int]] = {}
    missing_points: dict[tuple[bytes, int, Bucket], int] = {}
    for event in rebasing_events:
        assert event.identifier is not None
        chain_id = location_to_chain_id(event.location)
        tx_key = (bytes(event.tx_ref), chain_id)
        if (parent := parents.get(tx_key)) is None:
            for bucket, _ in effects[event.identifier]:
                missing_points[*tx_key, bucket] = event.identifier
            continue

        for bucket, _ in effects[event.identifier]:
            point_key = (chain_id, event.timestamp, bucket)
            previous = last_points.get(point_key)
            last_points[point_key] = (
                event.identifier,
                parent[0] if previous is None else max(parent[0], previous[1]),
            )

    return {
        **{(event_identifier, bucket): block_number for (
            _chain_id, _timestamp, bucket,
        ), (event_identifier, block_number) in last_points.items()},
        **{(event_identifier, bucket): None for (
            _tx_hash, _chain_id, bucket,
        ), event_identifier in missing_points.items()},
    }, effects


def _reorder_after_profit_split(
        reward: HistoryBaseEntry,
        remaining: list[tuple[HistoryBaseEntry, BucketEffects]],
        rebasing_assets: frozenset[str],
        points: RebasingReconciliationPoints,
        block_order: BlockOrder | None = None,
) -> None:
    """Mirror the SQL sequence shift and restore replay order within this timestamp.
    A rebasing checkpoint belongs to the last event with a known block, even when
    another transaction now sorts last. The highest block itself is unchanged.
    """
    for event, _ in remaining:
        if event is not reward and event.group_identifier == reward.group_identifier:
            event.sequence_index += 1

    if block_order is None:
        remaining.sort(key=lambda pair: (pair[0].sequence_index, pair[0].identifier or 0))
    else:
        positions = block_order.insert_reward(reward)
        remaining.sort(key=lambda pair: positions[pair[0].identifier])
    if not points:
        return

    last: dict[Bucket, int] = {}
    missing: set[tuple[bytes, Bucket]] = set()
    for event, directions in reversed(remaining):
        if not isinstance(event, EvmEvent) or event.asset.identifier not in rebasing_assets:
            continue

        assert event.identifier is not None
        for bucket, _ in directions:
            key = (event.identifier, bucket)
            if key in points and points[key] is None:
                # Missing-block checkpoints stay on the last leg of their own transaction.
                missing.add((event.tx_ref, bucket))
            elif (event.tx_ref, bucket) not in missing:
                final_id = last.setdefault(bucket, event.identifier)
                if final_id != event.identifier and key in points:
                    points[final_id, bucket] = points.pop(key)


def _query_rebasing_balance(
        event: HistoryBaseEntry,
        bucket: Bucket,
        block_number: int | None,
        chains_aggregator: ChainsAggregator | None,
) -> tuple[FVal | None, RebasingQueryFailure | None]:
    """Return the cached or queried post-block token balance for a rebasing wallet bucket."""
    if block_number is None:
        return None, 'missing_transaction'
    if (
        chains_aggregator is None or
        bucket.location_label is None or
        bucket.protocol is not None or
        not isinstance(event, EvmEvent)
    ):
        return None, 'unsupported_bucket'

    try:
        token = Asset(bucket.asset).resolve_to_evm_token()
        chain_id = ChainID(location_to_chain_id(event.location))
    except (UnknownAsset, ValueError, WrongAssetType):
        return None, 'unsupported_bucket'

    if chain_id not in EVM_CHAIN_IDS_WITH_TRANSACTIONS:
        return None, 'unsupported_bucket'
    evm_manager = chains_aggregator.get_evm_manager(chain_id)

    balance = evm_manager.node_inquirer.get_historical_token_balance(
        address=string_to_evm_address(bucket.location_label),
        token=token,
        block_number=block_number,
        queried_timestamp=ts_ms_to_sec(event.timestamp),
    )
    if balance is not None:
        return balance, None
    if evm_manager.node_inquirer.has_archive_node() is False:
        return None, 'archive_node_unavailable'
    return None, 'historical_balance_query_failed'


def _write_rebasing_issue(
        issues_manager: DataIssuesManager,
        active_rebasing_keys: set[EventIssueKey],
        event: HistoryBaseEntry,
        bucket: Bucket,
        block_number: int | None,
        reason: RebasingQueryFailure,
) -> None:
    """Persist why a rebasing balance could not be verified."""
    assert event.identifier is not None, 'Processed history events should have identifiers'
    active_rebasing_keys.add((*_bucket_key(bucket), event.identifier))
    issue_id, issue_state = issues_manager.write_issue_with_state(
        kind=IssueKind.REBASING_TOKEN,
        location=bucket.location,
        location_label=bucket.location_label,
        protocol=bucket.protocol,
        asset=bucket.asset,
        payload=RebasingTokenIssuePayload(
            event_identifier=event.identifier,
            block_number=block_number,
            reason=reason,
        ),
        ts_start=event.timestamp,
        ts_end=event.timestamp,
    )
    if issue_state == IssueState.AUTO_REMEDIATING:
        try:
            issues_manager.update_state(
                issue_id=issue_id,
                state=IssueState.UNRESOLVED,
                attempt=make_auto_remediation_attempt(success=False, reason=reason),
            )
        except NotFoundError as e:
            raise StaleHistoryError from e


@skip_if_running
def process_historical_balances(
        database: DBHandler,
        msg_aggregator: MessagesAggregator,
        from_ts: TimestampMS | None = None,
        chains_aggregator: ChainsAggregator | None = None,
        notify_completion: bool = True,
) -> bool:
    """Process events and compute balance metrics.

    Returns True once processing runs to completion, or False if it stopped early because a
    concurrently deleted event made the loaded batch stale. The ``skip_if_running`` decorator
    returns None instead when another run holds the lock; remediation callers must distinguish
    that case.
    When a chain aggregator is supplied, negative rebasing balances can make cached or archive-node
    historical balance queries. Results are cached per address, token and block.
    A caller that has more to do before the processing counts as complete, like the cost basis
    pass, disables `notify_completion` and sends the completion message itself.
    """
    log.debug(f'Starting historical balance processing from_ts={from_ts}')
    database.sync_spam_assets()
    issues_manager = DataIssuesManager(database, track_accounting=True)
    with database.user_write() as write_cursor:
        if has_stream_history(write_cursor):
            reconcile_streams(database, write_cursor)
        if database.get_static_cache(write_cursor, DBCacheStatic.INCOMPLETE_BALANCE_METRICS) is not None:  # noqa: E501
            # An interrupted pass may have removed checkpoints before this pass's cutoff.
            from_ts = None
        if invalidate_swapped_asset_identities(write_cursor):
            # The metrics of the old identity were dropped, so a scoped pass would start in the
            # middle of a history whose earlier events are not represented under the new
            # identity. Rebuild all of it.
            from_ts = None

        rebasing_assets = database.refresh_rebasing_assets(write_cursor)
        modification_ts_at_start = database.get_static_cache(
            cursor=write_cursor,
            name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
        )

    settings = CachedSettings().get_settings()
    treat_eth2_as_eth = settings.treat_eth2_as_eth is True
    negative_balance_dust_threshold = settings.negative_balance_dust_threshold
    bucket_balances: dict[Bucket, FVal] = {}
    with database.conn.read_ctx() as cursor:
        single_exchange_labels = get_single_exchange_labels(cursor=cursor, database=database)
        serialized_single_exchange_labels = json.dumps(sorted(single_exchange_labels.items()))
        if from_ts is not None:
            # A deletion since scheduling may have invalidated the opening bucket balances.
            if (stale_from_ts := database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.STALE_BALANCES_FROM_TS,
            )) is not None:
                from_ts = min(from_ts, TimestampMS(int(stale_from_ts)))

            previous_single_exchange_labels = database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.HISTORICAL_BALANCE_SINGLE_EXCHANGE_LABELS,
            )
            if (
                previous_single_exchange_labels != serialized_single_exchange_labels and
                (previous_single_exchange_labels is not None or len(single_exchange_labels) > 0)
            ):
                from_ts = None
        ignored = database.get_ignored_asset_ids(cursor)
        if from_ts is not None:
            from_ts = fork_replay_start(from_ts, ignored)
        forks = pending_forks(from_ts or 0, ignored)
        last_run_ts = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
        )
        event_filter = HistoryEventFilterQuery.make(
            order_by_rules=[
                ('timestamp', True),
                ('sequence_index', True),
                ('history_events_identifier', True),
            ],
            exclude_ignored_assets=True,
        )
        if from_ts is not None:
            event_filter.timestamp_filter.from_ts = Timestamp(from_ts)
            event_filter.timestamp_filter.scaling_factor = None
        events, eigenpods = get_accounting_events(cursor, DBHistoryEvents(database), event_filter)

    modified_buckets: ModifiedBuckets = {}
    if from_ts is not None:
        bucket_balances, modified_buckets = _load_fork_balances_before_ts(
            database=database,
            from_ts=from_ts,
            forks=forks,
            treat_eth2_as_eth=treat_eth2_as_eth,
        )
        with database.conn.read_ctx() as cursor:
            retained_stops = get_retained_stops(cursor=cursor, from_ts=from_ts)
        for (location, label, protocol, asset), stop in retained_stops.items():
            # a bucket stopped before from_ts must not resume from the balance before its break
            bucket_balances[Bucket(
                location=location,
                location_label=label or None,
                protocol=protocol or None,
                asset=A_ETH.identifier if treat_eth2_as_eth and asset == A_ETH2 else asset,
            )] = stop.negative_amount

    if (total_events := len(events)) == 0 and not (forks and bucket_balances):
        log.debug('No events to process for historical balances')
        # Ignoring the last parent can leave derived metrics with no event to replay.
        try:
            with database.user_write() as write_cursor:
                issues_manager.check_accounting_revision()
                _write_metrics_batch(write_cursor, [], from_ts, first_batch_written=False)
            for kind in (IssueKind.NEGATIVE_BALANCE, IssueKind.REBASING_TOKEN):
                issues_manager.resolve_event_issues_except(
                    kind=kind, still_active_keys=set(), from_ts=from_ts,
                )
            _finalize_processing(
                database=database,
                issues_manager=issues_manager,
                modification_ts_at_start=modification_ts_at_start,
                from_ts=from_ts,
                stopped_buckets={},
                serialized_single_exchange_labels=serialized_single_exchange_labels,
            )
        except StaleHistoryError:
            _mark_balances_for_retry(database, from_ts)
            return False

        if notify_completion:
            msg_aggregator.add_message(
                message_type=WSMessageType.HISTORICAL_BALANCE_PROCESSING_COMPLETED,
                data={},
            )
        return True

    swapped_asset_ids = resolve_bucket_asset_ids(events, treat_eth2_as_eth)
    harvest_principals = harvest_exit_principals(database, swapped_asset_ids)
    classify = partial(
        Bucket.from_event,
        eigenpod_moves=eigenpods.moves,
        treat_eth2_as_eth=treat_eth2_as_eth,
        swapped_asset_ids=swapped_asset_ids,
        single_exchange_labels=single_exchange_labels,
    )
    block_orders = order_balance_events(database, events)
    rebasing_reconciliation_points, rebasing_effects = _get_rebasing_reconciliation_points(
        database=database,
        events=events,
        rebasing_assets=rebasing_assets,
        classify=classify,
    )
    prepared_events = _events_with_bucket_effects(
        database=database,
        events=events,
        from_ts=from_ts,
        balances=bucket_balances,
        treat_eth2_as_eth=treat_eth2_as_eth,
        classify=classify,
        rebasing_effects=rebasing_effects,
    )
    auto_create_profit_events = settings.auto_create_profit_events is not False
    metrics_batch: list[MetricRow] = []

    def apply_forks(through: TimestampMS) -> None:
        """Anchor each opening metric to the last parent event, at the fork instant.

        Sequence -1 places it before real events at that timestamp. No invented receipt
        enters history or generates income.
        """
        while forks and forks[0].timestamp <= through:
            fork = forks.pop(0)
            for source, child in fork.destinations(bucket_balances):
                # A fork cannot reconcile a stopped bucket's missing history.
                amount = bucket_balances[source]
                if amount <= ZERO or bucket_balances.get(child, ZERO) < ZERO:
                    continue

                anchor_ts, anchor = modified_buckets[source]
                if anchor_ts < fork.genesis * 1000:
                    continue

                balance = bucket_balances[child] = bucket_balances.get(child, ZERO) + amount
                modified_buckets[child] = (fork.timestamp, anchor)
                if child.asset in ignored:
                    continue

                metrics_batch.append((
                    anchor, child.location, child.location_label, child.protocol,
                    EventMetricKey.BALANCE.serialize(), str(balance), child.asset,
                    fork.timestamp, FORK_SEQUENCE_INDEX, fork.timestamp + FORK_SEQUENCE_INDEX,
                ))

    run_state = BucketRunState[Bucket](make_key=_bucket_key)
    active_rebasing_keys: set[EventIssueKey] = set()
    first_batch_written, send_ws_every = False, msg_aggregator.how_many_events_per_ws(total_events)

    def ordered_events() -> Iterator[tuple[HistoryBaseEntry, BucketEffects]]:
        """A split can reorder the rest of its timestamp, including other transactions
        and events beyond the current prefetch batch. Buffer only that suffix on a split.
        """
        nonlocal total_events
        if not auto_create_profit_events:
            for event, directions in prepared_events:
                apply_forks(event.timestamp)
                yield event, directions
            return

        extrafi: ExtrafiPrincipal | None = None
        expected_modification_ts = modification_ts_at_start
        split_rewards: defaultdict[int, list[int]] = defaultdict(list)
        for timestamp, same_time in groupby(prepared_events, key=lambda pair: pair[0].timestamp):
            apply_forks(timestamp)
            split_rewards.clear()
            pending = iter(same_time)
            while (current := next(pending, None)) is not None:
                event, directions = current
                assert event.identifier is not None
                lending_event = event if is_native_lending_event(event) else None
                if lending_event is not None and extrafi is None:
                    extrafi = ExtrafiPrincipal(database, from_ts, negative_balance_dust_threshold)
                if directions and (adjustment := _maybe_add_profit_event(
                    database=database,
                    event=event,
                    bucket_balances=bucket_balances,
                    rebasing_assets=rebasing_assets,
                    bucket_directions=directions,
                    harvest_principals=harvest_principals,
                    negative_balance_dust_threshold=negative_balance_dust_threshold,
                    expected_modification_ts=expected_modification_ts,
                    split_rewards=split_rewards.get(event.identifier, ()),
                    extrafi=extrafi,
                )) is not None:
                    reward, expected_modification_ts = adjustment
                    if reward is not event:
                        assert reward.identifier is not None
                        split_rewards[event.identifier].append(reward.identifier)
                        total_events += 1
                        remaining = [current, *pending, (reward, classify(reward))]
                        _reorder_after_profit_split(
                            reward=reward,
                            remaining=remaining,
                            rebasing_assets=rebasing_assets,
                            points=rebasing_reconciliation_points,
                            block_order=block_orders.get(timestamp),
                        )
                        pending = iter(remaining)
                        continue

                    directions = classify(reward)

                if (
                    extrafi is not None and lending_event is not None and
                    lending_event.event_type != HistoryEventType.RECEIVE
                ):
                    extrafi.record(lending_event)
                yield event, directions

    applied_at_tie = 0
    tie_start = 0
    try:
        for idx, (event, directions) in enumerate(ordered_events()):
            if (order := block_orders.get(event.timestamp)) is not None and applied_at_tie == 0:
                tie_start = len(metrics_batch)
            if directions:
                _apply_to_buckets(
                    database=database,
                    issues_manager=issues_manager,
                    event=event,
                    bucket_balances=bucket_balances,
                    chains_aggregator=chains_aggregator,
                    metrics_batch=metrics_batch,
                    modified_buckets=modified_buckets,
                    run_state=run_state,
                    active_rebasing_keys=active_rebasing_keys,
                    last_run_ts=last_run_ts,
                    rebasing_assets=rebasing_assets,
                    rebasing_reconciliation_points=rebasing_reconciliation_points,
                    negative_balance_dust_threshold=negative_balance_dust_threshold,
                    bucket_directions=directions,
                    harvest_principals=harvest_principals,
                )

            if order is not None:
                applied_at_tie += 1
                if applied_at_tie == len(order.events):
                    _set_replay_positions(metrics_batch, tie_start, order, swapped_asset_ids)
                    applied_at_tie = 0

            if idx % MIN_EVENTS_PROCESSED_TO_SLEEP == 0:
                time.sleep(0)  # release the GIL so concurrent DB readers interleave

            if idx % send_ws_every == 0:
                msg_aggregator.add_message(
                    message_type=WSMessageType.PROGRESS_UPDATES,
                    data={
                        'subtype': str(ProgressUpdateSubType.HISTORICAL_BALANCE_PROCESSING),
                        'phase': str(HistoricalBalanceProcessingPhase.BALANCES),
                        'total': total_events,
                        'processed': idx,
                    },
                )

            if applied_at_tie == 0 and len(metrics_batch) >= METRICS_BATCH_SIZE:
                if not _flush_metrics_batch(
                    database=database,
                    issues_manager=issues_manager,
                    metrics_batch=metrics_batch,
                    from_ts=from_ts,
                    first_batch_written=first_batch_written,
                ):
                    return False
                first_batch_written, metrics_batch = True, []
                checkpoint()  # cancellation checkpoint of the balance processing loop
                time.sleep(0)

        apply_forks(ASSET_FORKS[-1].timestamp)
        if (len(metrics_batch) != 0 or not first_batch_written) and not _flush_metrics_batch(
            database=database,
            issues_manager=issues_manager,
            metrics_batch=metrics_batch,
            from_ts=from_ts,
            first_batch_written=first_batch_written,
        ):
            return False

        issues_manager.resolve_superseded_negative_balance_issues(assets=rebasing_assets)
        issues_manager.resolve_event_issues_except(
            kind=IssueKind.REBASING_TOKEN,
            still_active_keys=active_rebasing_keys,
            from_ts=from_ts,
        )
        active_nb_stop_keys = {
            (location, location_label, protocol, asset, stop.event_identifier)
            for (location, location_label, protocol, asset), stop in run_state.stops.items()
            if stop.issue_kind == IssueKind.NEGATIVE_BALANCE
        }
        issues_manager.resolve_event_issues_except(
            kind=IssueKind.NEGATIVE_BALANCE,
            still_active_keys=active_nb_stop_keys,
            from_ts=from_ts,
        )
        _detect_unmatched_bridge_issues(database=database)
        _finalize_processing(
            database=database,
            issues_manager=issues_manager,
            modification_ts_at_start=modification_ts_at_start,
            from_ts=from_ts,
            stopped_buckets=run_state.stops,
            serialized_single_exchange_labels=serialized_single_exchange_labels,
        )
    except StaleHistoryError:
        _mark_balances_for_retry(database, from_ts)
        return False

    msg_aggregator.add_message(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.HISTORICAL_BALANCE_PROCESSING),
            'phase': str(HistoricalBalanceProcessingPhase.BALANCES),
            'total': total_events,
            'processed': total_events,
        },
    )
    if notify_completion:
        msg_aggregator.add_message(
            message_type=WSMessageType.HISTORICAL_BALANCE_PROCESSING_COMPLETED,
            data={},
        )
    log.debug('Completed historical balance processing for %s events', total_events)
    return True


def _fail_rebasing_remediation(
        database: DBHandler,
        issue_id: int,
        reason: str,
) -> None:
    issues_manager = DataIssuesManager(database)
    try:
        if issues_manager.get_issue(issue_id).state != IssueState.AUTO_REMEDIATING:
            return

        issues_manager.update_state(
            issue_id=issue_id,
            state=IssueState.UNRESOLVED,
            attempt=make_auto_remediation_attempt(success=False, reason=reason),
        )
    except NotFoundError:
        log.debug(
            'Rebasing issue %s no longer exists; skipping remediation failure (%s)',
            issue_id,
            reason,
        )


def retry_rebasing_token_issue(
        database: DBHandler,
        msg_aggregator: MessagesAggregator,
        chains_aggregator: ChainsAggregator,
        issue_id: int,
        from_ts: TimestampMS,
) -> None:
    """Reprocess balances from a rebasing issue and finish its remediation attempt.

    A pending stale-balances marker older than the issue widens the reprocessed range because
    finalizing this run clears that marker.
    """
    with database.conn.read_ctx() as cursor:
        if (stale_from_ts := database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        )) is not None:
            from_ts = min(from_ts, TimestampMS(int(stale_from_ts)))

    try:
        processing_completed = process_historical_balances(
            database=database,
            msg_aggregator=msg_aggregator,
            from_ts=from_ts,
            chains_aggregator=chains_aggregator,
        )
    except TaskCancelledError:
        _fail_rebasing_remediation(database, issue_id, 'processing_cancelled')
        raise
    except Exception:  # remediation state must recover from any processing failure
        _fail_rebasing_remediation(database, issue_id, 'processing_failed')
        raise

    if processing_completed is None:
        _fail_rebasing_remediation(database, issue_id, 'processing_already_running')
        return
    if not processing_completed:
        _fail_rebasing_remediation(database, issue_id, 'processing_interrupted')
        return

    issues_manager = DataIssuesManager(database)
    try:
        issue = issues_manager.get_issue(issue_id)
        attempt = make_auto_remediation_attempt(success=True)
        if issue.state == IssueState.AUTO_REMEDIATING:
            issues_manager.update_state(
                issue_id=issue_id,
                state=IssueState.RESOLVED,
                attempt=attempt,
                resolution={'reason': 'no_longer_reproduces'},
            )
        elif issue.state == IssueState.RESOLVED:
            issues_manager.append_auto_remediation_attempt(
                issue_id=issue_id,
                attempt=attempt,
                resolution={'reason': 'no_longer_reproduces'},
            )
    except NotFoundError:
        log.debug(
            'Rebasing issue %s no longer exists after reprocessing; treating remediation as done',
            issue_id,
        )


def _detect_unmatched_bridge_issues(database: DBHandler) -> None:
    """Surface bridge legs whose counterpart is unknown as data issues.

    A linked bridge pair is an internal transfer the scanner can follow across
    chains. An unlinked deposit past its bridge's settlement window means money
    left a tracked bucket for an unknown destination; an unlinked withdrawal is
    an inflow from an unknown source. Both are reported in the issues inbox and
    auto-resolved once the leg gets matched, ignored, or resolved as external.
    """
    issues_manager = DataIssuesManager(database, track_accounting=True)
    with database.conn.read_ctx() as cursor:
        ignored_assets = database.get_ignored_asset_ids(cursor)
    deposits, withdrawals = get_unmatched_bridge_events(database=database)
    now_ms = ts_sec_to_ms(ts_now())
    default_window = CachedSettings().get_settings().bridge_match_time_range
    unmatched_ids: set[int] = set()
    for direction, events in (('deposit', deposits), ('withdrawal', withdrawals)):
        for event in events:
            if event.identifier is None or event.asset.identifier in ignored_assets:
                continue

            counterparty = getattr(event, 'counterparty', None)
            window = get_bridge_match_window(
                event=event,
                default_window=default_window,
            ) if direction == 'deposit' else default_window  # grace so we don't race the matcher
            if now_ms < event.timestamp + window * 1000:
                continue  # the counterpart leg may still legitimately appear

            unmatched_ids.add(event.identifier)
            payload = UnmatchedBridgeIssuePayload(
                event_identifier=event.identifier,
                group_identifier=event.group_identifier,
                direction=direction,
            )
            if counterparty is not None:
                payload['counterparty'] = counterparty
            if len(bridge_data := get_event_bridge_data(event)) > 0:
                payload['bridge'] = bridge_data
            issues_manager.write_issue(
                kind=IssueKind.UNMATCHED_BRIDGE,
                location=event.location,
                location_label=event.location_label,
                protocol=counterparty,
                asset=event.asset.identifier,
                payload=payload,
                ts_start=event.timestamp,
                ts_end=event.timestamp,
            )

    issues_manager.resolve_unmatched_bridge_issues_except(still_unmatched_ids=unmatched_ids)


def _finalize_processing(
        database: DBHandler,
        issues_manager: DataIssuesManager,
        modification_ts_at_start: str | None,
        from_ts: TimestampMS | None,
        stopped_buckets: Mapping[BucketKey, BucketStop],
        serialized_single_exchange_labels: str,
) -> None:
    """Update cache timestamps. Only clears stale marker if no modifications during processing.

    Also settles the bucket processing stops, since this is only reached by a pass that ran to
    completion: a cancelled or failed pass leaves the stops, and so the blockages, as they were.

    Also records the earliest ``from_ts`` of the passes the current balance detection has not
    seen yet, with 0 meaning a full pass, so the detection only compares the touched buckets.

    Uses a snapshot of the modification timestamp taken before reading events. If the current
    modification timestamp is strictly greater than the snapshot, events were modified during
    processing and the stale marker is kept for the next run.
    """
    with database.user_write() as write_cursor:
        issues_manager.check_accounting_revision()
        replace_bucket_stops(write_cursor=write_cursor, stops=stopped_buckets, from_ts=from_ts)
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.INCOMPLETE_BALANCE_METRICS.value,),
        )
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
            value=ts_now(),
        )
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.HISTORICAL_BALANCE_SINGLE_EXCHANGE_LABELS,
            value=serialized_single_exchange_labels,
        )
        pending_from_ts = write_cursor.execute(
            'SELECT value FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.PENDING_DETECTION_FROM_TS.value,),
        ).fetchone()
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.PENDING_DETECTION_FROM_TS,
            value=Timestamp(min(
                this_pass_from_ts := from_ts or 0,
                this_pass_from_ts if pending_from_ts is None else int(pending_from_ts[0]),
            )),
        )

        if (
            (modification_ts := write_cursor.execute(
                'SELECT value FROM key_value_cache WHERE name = ?',
                (DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value,),
            ).fetchone()) is None or
            int(modification_ts[0]) > int(modification_ts_at_start or 0)
        ):
            if modification_ts is not None:
                log.debug(
                    'Events modified during historical balance processing, '
                    'keeping stale marker for next run',
                )
            return

        # Keep the modification revision so investigations can distinguish histories
        # processed in the same second. Only the range start schedules another replay.
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        )


def _has_missing_events(cursor: DBCursor, rows: Sequence[tuple]) -> bool:
    """Check the event IDs in the first column while the writer still owns the transaction."""
    event_ids = {row[0] for row in rows if row[0] is not None}
    for chunk, placeholders in get_query_chunks(data=list(event_ids)):
        if cursor.execute(
            f'SELECT COUNT(*) FROM history_events WHERE identifier IN ({placeholders})',
            chunk,
        ).fetchone()[0] != len(chunk):
            return True

    return False


def write_event_rows(write_cursor: DBCursor, statement: str, rows: Sequence[tuple]) -> None:
    """Write metrics or basis rows, distinguishing deleted events before IDs can be reused."""
    try:
        write_cursor.executemany(statement, rows)
    except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
        if (
            getattr(e, 'sqlite_errorcode', None) == sqlcipher.SQLITE_CONSTRAINT_FOREIGNKEY and  # pylint: disable=no-member
            _has_missing_events(write_cursor, rows)
        ):
            raise StaleHistoryError from e
        raise


def _mark_balances_for_retry(database: DBHandler, from_ts: TimestampMS | None) -> None:
    log.info('History changed during balance processing, retrying from %s', from_ts or 0)
    with database.user_write() as write_cursor:
        invalidate_deleted_event_caches(write_cursor=write_cursor, from_ts=from_ts or 0)


def _set_replay_positions(
        metrics: list[MetricRow],
        start: int,
        order: BlockOrder,
        swapped_asset_ids: Mapping[str, str],
) -> None:
    """A split can reassign earlier slots. Finalize only after the whole tie is known.

    Store the position on the balance itself. A separate position is needed only for a
    reordered event without a balance. It belongs to the event, so omit the wallet label to
    keep it out of token detection and use the resolved asset to avoid invalidating upgrades.
    """
    positions = order.positions()
    recorded = set()
    for i in range(start, len(metrics)):
        row = metrics[i]
        position = positions[row[0]]
        metrics[i] = (*row[:8], position, row[7] + position)
        recorded.add(row[0])

    for position, event in enumerate(order.events):
        if event.identifier not in recorded and position != event.sequence_index:
            metrics.append((
                event.identifier, event.location, None, None,
                EventMetricKey.REPLAY_POSITION.serialize(), str(position),
                swapped_asset_ids[event.asset.identifier], event.timestamp, position,
                event.timestamp + position,
            ))


def _write_metrics_batch(
        write_cursor: DBCursor,
        metrics_batch: list[MetricRow],
        from_ts: TimestampMS | None,
        first_batch_written: bool,
) -> None:
    """Write metrics batch to DB, deleting old entries on first write."""
    if not first_batch_written:
        write_cursor.execute(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
            (DBCacheStatic.INCOMPLETE_BALANCE_METRICS.value, ts_now()),
        )
        if from_ts is not None:
            write_cursor.execute(
                'DELETE FROM event_metrics WHERE metric_key IN (?, ?, ?) AND timestamp >= ?',
                (
                    EventMetricKey.BALANCE.serialize(), EventMetricKey.REBASE_YIELD.serialize(),
                    EventMetricKey.REPLAY_POSITION.serialize(), from_ts,
                ),
            )
        else:
            write_cursor.execute('DELETE FROM event_metrics')
    if len(metrics_batch) != 0:
        write_event_rows(
            write_cursor,
            'INSERT OR REPLACE INTO event_metrics '
            '(event_identifier, location, location_label, protocol, metric_key, metric_value, asset, timestamp, sequence_index, sort_key) '  # noqa: E501
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            metrics_batch,
        )


def _flush_metrics_batch(
        database: DBHandler,
        metrics_batch: list[MetricRow],
        from_ts: TimestampMS | None,
        first_batch_written: bool,
        issues_manager: DataIssuesManager | None = None,
) -> bool:
    """Retry if an accounting input changed or a loaded event was deleted before the flush."""
    try:
        with database.user_write() as write_cursor:
            if issues_manager is not None:
                issues_manager.check_accounting_revision()
            _write_metrics_batch(
                write_cursor=write_cursor,
                metrics_batch=metrics_batch,
                from_ts=from_ts,
                first_batch_written=first_batch_written,
            )
    except StaleHistoryError:
        _mark_balances_for_retry(database, from_ts)
        return False
    return True


def _bucket_key(bucket: Bucket) -> BucketKey:
    return make_bucket_key(
        location=bucket.location,
        location_label=bucket.location_label,
        protocol=bucket.protocol,
        asset=bucket.asset,
    )


def is_harvest_exit(event: HistoryBaseEntry, source: Bucket) -> bool:
    """AutoStake burns the user's entire share balance, even if the payout rounds down."""
    return (
        source.protocol == CPT_HARVEST_FINANCE and
        source.location_label is not None and
        isinstance(event, EvmEvent) and
        event.location == LOCATION_ETHEREUM and
        event.address == HARVEST_AUTO_STAKE and
        event.asset.identifier == FARM_TOKEN_ID and
        event.event_type == HistoryEventType.STAKING and
        event.event_subtype == HistoryEventSubType.REMOVE_ASSET and
        event.amount > ZERO
    )


def staking_reward(
        event: HistoryBaseEntry,
        source: Bucket,
        principal: FVal | None,
        dust_threshold: FVal,
        harvest_principals: Mapping[int, FVal] | None,
) -> FVal:
    """Infer only the excess over a stake in this account and chain.

    A Graph delegator can withdraw rewards after recovering all principal. Harvest
    burns every share on exit, so another FARM payout requires another stake.
    """
    if (
        source.location_label is None or
        not isinstance(event, EvmEvent) or
        principal is None or not ZERO <= principal < event.amount
    ):
        return ZERO

    pair = event.event_type, event.event_subtype
    if source.protocol == CPT_THEGRAPH:
        if event.asset not in (A_GRT, A_GRT_ARB) or pair not in (
            (HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET),
            (HistoryEventType.INFORMATIONAL, HistoryEventSubType.NONE),
        ):
            return ZERO
    elif (
        principal == ZERO or not is_harvest_exit(event, source) or
        event.identifier is None or harvest_principals is None or
        harvest_principals.get(event.identifier) != principal
    ):
        return ZERO

    reward = event.amount - principal
    return ZERO if is_dust_shortfall(reward, dust_threshold) else reward


def _apply_to_buckets(
        database: DBHandler,
        issues_manager: DataIssuesManager,
        event: HistoryBaseEntry,
        bucket_balances: dict[Bucket, FVal],
        chains_aggregator: ChainsAggregator | None,
        metrics_batch: list[MetricRow],
        modified_buckets: ModifiedBuckets,
        run_state: BucketRunState[Bucket],
        active_rebasing_keys: set[EventIssueKey],
        last_run_ts: Timestamp | None,
        rebasing_assets: frozenset[str],
        rebasing_reconciliation_points: RebasingReconciliationPoints,
        negative_balance_dust_threshold: FVal,
        bucket_directions: BucketEffects,
        harvest_principals: Mapping[int, FVal] | None = None,
) -> None:
    """Apply the given event to the buckets it affects."""
    # A self-transfer has one closing balance. Applying its debit independently can
    # create a false negative stop before the matching credit reaches the same bucket.
    self_transfer = (
        len(bucket_directions) == 2 and
        bucket_directions[0][0] == bucket_directions[1][0] and
        bucket_directions[0][1] != bucket_directions[1][1]
    )
    if self_transfer:
        bucket_directions = bucket_directions[:1]

    for bucket_idx, (bucket, direction) in enumerate(bucket_directions):
        if (
            direction == EventDirection.OUT and bucket.protocol == CPT_THEGRAPH and
            event.event_type == HistoryEventType.INFORMATIONAL and bucket not in bucket_balances
        ):
            continue  # Vesting migrations can have no recorded Ethereum delegation.

        if (
            (current_balance := bucket_balances.get(bucket, ZERO)) < ZERO and
            not run_state.is_awaiting_reconciliation(bucket)
        ):
            continue

        if event.amount < ZERO:
            assert event.identifier is not None, 'Processed history events should have identifiers'
            if run_state.is_awaiting_reconciliation(bucket):
                run_state.reconcile(bucket)
            issues_manager.write_issue(
                kind=IssueKind.INVALID_EVENT_AMOUNT,
                location=bucket.location,
                location_label=bucket.location_label,
                protocol=bucket.protocol,
                asset=bucket.asset,
                payload=InvalidEventAmountIssuePayload(
                    event_identifier=event.identifier,
                    amount=str(event.amount),
                ),
                ts_start=event.timestamp,
                ts_end=event.timestamp,
            )
            issues_manager.resolve_event_issues(
                kind=IssueKind.NEGATIVE_BALANCE,
                issues=[(
                    bucket.location,
                    bucket.location_label,
                    bucket.protocol,
                    bucket.asset,
                    event.identifier,
                )],
            )
            log.warning(
                'Invalid negative amount %s for %s at event %s. Skipping %s.',
                event.amount,
                event.asset.identifier,
                event.identifier,
                bucket,
            )
            run_state.record_stop(
                bucket=bucket,
                event=event,
                balance_before_event=current_balance,
                negative_amount=event.amount,
                issue_kind=IssueKind.INVALID_EVENT_AMOUNT,
            )
            bucket_balances[bucket] = event.amount
            continue

        raw_new_balance = current_balance if self_transfer else (
            current_balance + event.amount if direction == EventDirection.IN else
            current_balance - event.amount
        )
        if run_state.is_awaiting_reconciliation(bucket):
            new_balance, clamped = raw_new_balance, False
        elif (
            direction == EventDirection.OUT and bucket.protocol in STAKING_REWARD_PROTOCOLS and
            (
                (raw_new_balance > ZERO and is_harvest_exit(event, bucket)) or
                staking_reward(
                    event, bucket, bucket_balances.get(bucket), negative_balance_dust_threshold,
                    harvest_principals,
                ) > ZERO
            )
        ):
            new_balance, clamped = ZERO, False
        elif (
            direction == EventDirection.OUT and
            raw_new_balance < ZERO and
            bucket.protocol == CPT_CURVE and
            _is_curve_llamalend_repay_withdrawal(event)
        ):
            log.debug(
                'Clamping Curve LlamaLend soft-liquidation negative protocol balance %s to 0 '
                'for %s at event %s in %s',
                raw_new_balance,
                event.asset.identifier,
                event.identifier,
                bucket,
            )
            new_balance, clamped = ZERO, False
        else:
            new_balance, clamped = clamp_dust_negative_balance(
                balance=raw_new_balance,
                threshold=negative_balance_dust_threshold,
            )
        if clamped:
            log.debug(
                'Clamping dust negative balance %s to 0 for %s at event %s in %s (threshold=%s)',
                raw_new_balance,
                event.asset.identifier,
                event.identifier,
                bucket,
                negative_balance_dust_threshold,
            )
        if (
            bucket.asset in rebasing_assets and
            event.asset.identifier in rebasing_assets
        ):
            assert event.identifier is not None, 'Processed history events should have identifiers'
            if new_balance < ZERO and not isinstance(event, EvmEvent):
                _write_rebasing_issue(
                    issues_manager=issues_manager,
                    active_rebasing_keys=active_rebasing_keys,
                    event=event,
                    bucket=bucket,
                    block_number=None,
                    reason='unsupported_bucket',
                )
                run_state.record_stop(
                    bucket, event, current_balance, new_balance,
                    issue_kind=IssueKind.REBASING_TOKEN,
                )
                bucket_balances[bucket] = new_balance
                continue

            if new_balance < ZERO and not run_state.is_awaiting_reconciliation(bucket):
                run_state.await_reconciliation(bucket, event, current_balance, new_balance)

            if (negative_event := run_state.negative_event(bucket)) is not None:
                reconciliation_key = (event.identifier, bucket)
                if (
                    reconciliation_key not in rebasing_reconciliation_points or
                    any(other_bucket == bucket for other_bucket, _direction in bucket_directions[bucket_idx + 1:])  # noqa: E501
                ):
                    bucket_balances[bucket] = new_balance
                    continue  # balanceOf is end-of-block state; reconcile only at the final event

                block_number = rebasing_reconciliation_points[reconciliation_key]
                onchain_balance, failure = _query_rebasing_balance(
                    event=event,
                    bucket=bucket,
                    block_number=block_number,
                    chains_aggregator=chains_aggregator,
                )
                if failure is not None:
                    if run_state.report_failure_once(bucket):
                        _write_rebasing_issue(
                            issues_manager=issues_manager,
                            active_rebasing_keys=active_rebasing_keys,
                            event=negative_event,
                            bucket=bucket,
                            block_number=block_number,
                            reason=failure,
                        )
                    bucket_balances[bucket] = new_balance
                    continue

                assert onchain_balance is not None
                assert negative_event.identifier is not None
                run_state.reconcile(bucket)
                active_rebasing_keys.discard((*_bucket_key(bucket), negative_event.identifier))
                metrics_batch.append((
                    event.identifier,
                    bucket.location,
                    bucket.location_label,
                    bucket.protocol,
                    EventMetricKey.REBASE_YIELD.serialize(),
                    str(onchain_balance - new_balance),
                    bucket.asset,
                    event.timestamp,
                    event.sequence_index,
                    event.timestamp + event.sequence_index,
                ))
                new_balance = onchain_balance
        elif new_balance < ZERO:
            assert event.identifier is not None, 'Processed history events should have identifiers'
            payload: NegativeBalanceIssuePayload = {
                'event_identifier': event.identifier,
                'in_memory_negative_amount': str(new_balance),
                'derived_balance_before_event': str(current_balance),
            }
            if (
                isinstance(event, OnchainEvent) and
                event.event_type == HistoryEventType.WITHDRAWAL and
                event.event_subtype == HistoryEventSubType.REMOVE_ASSET and
                event.counterparty is not None and
                any(str(loc) == event.counterparty for loc in ALL_SUPPORTED_EXCHANGES) and
                event.counterparty not in database.get_associated_locations()
            ):
                payload['reason'] = 'untracked_exchange'

            issues_manager.write_issue(
                IssueKind.NEGATIVE_BALANCE,
                location=bucket.location,
                location_label=bucket.location_label,
                protocol=bucket.protocol,
                asset=bucket.asset,
                payload=payload,
                ts_start=event.timestamp,
                ts_end=event.timestamp,
            )
            issues_manager.resolve_event_issues(
                kind=IssueKind.INVALID_EVENT_AMOUNT,
                issues=[(
                    bucket.location,
                    bucket.location_label,
                    bucket.protocol,
                    bucket.asset,
                    event.identifier,
                )],
            )
            database.msg_aggregator.add_message(
                message_type=WSMessageType.NEGATIVE_BALANCE_DETECTED,
                data={
                    'event_identifier': event.identifier,
                    'group_identifier': event.group_identifier,
                    'asset': event.asset.identifier,
                    'bucket': bucket.serialize(),
                    'balance_before': str(current_balance),
                    'last_run_ts': last_run_ts,
                },
            )
            log.warning(
                'Negative balance detected for %s at event %s. Skipping %s.',
                event.asset.identifier,
                event.identifier,
                bucket,
            )
            run_state.record_stop(bucket, event, current_balance, new_balance)
            bucket_balances[bucket] = new_balance
            continue

        bucket_balances[bucket] = new_balance
        metrics_batch.append((
            event.identifier,
            bucket.location,
            bucket.location_label,
            bucket.protocol,
            EventMetricKey.BALANCE.serialize(),
            str(new_balance),
            bucket.asset,
            event.timestamp,
            event.sequence_index,
            event.timestamp + event.sequence_index,
        ))
        if event.identifier is not None:
            modified_buckets[bucket] = (event.timestamp, event.identifier)


def _maybe_add_profit_event(
        database: DBHandler,
        event: HistoryBaseEntry,
        bucket_balances: dict[Bucket, FVal],
        rebasing_assets: frozenset[str],
        negative_balance_dust_threshold: FVal,
        bucket_directions: BucketEffects,
        expected_modification_ts: str | None,
        split_rewards: Sequence[int] = (),
        extrafi: ExtrafiPrincipal | None = None,
        harvest_principals: Mapping[int, FVal] | None = None,
) -> tuple[OnchainEvent, str | None] | None:
    """Return the reward and updated history marker, if yield was earned.

    A full conversion returns the original event with its new type. A split returns a new
    reward to apply before the withdrawal, whose amount changed but whose effects still apply.

    Profit adjustments change source history permanently. Check the revision under the writer
    lock: a deletion can invalidate the opening balance or any batch, even if IDs were reused.
    """
    if event.extra_data and (
        LP_OPERATION_EXTRA_DATA_KEY in event.extra_data or
        LP_PROFIT_EXTRA_DATA_KEY in event.extra_data
    ):
        return None

    for bucket, direction in bucket_directions:
        if (current_balance := bucket_balances.get(bucket, ZERO)) < ZERO:
            continue

        if (
            bucket.protocol == CPT_EXTRAFI and direction == EventDirection.OUT and
            is_native_lending_event(event)
        ):
            if extrafi is None or (principal := extrafi.available(event)) is None:
                continue
            current_balance = principal

        if (
            direction == EventDirection.OUT and
            (new_balance := current_balance - event.amount) < ZERO and
            not is_dust_shortfall(-new_balance, negative_balance_dust_threshold) and
            bucket.asset not in rebasing_assets and
            bucket.protocol is not None and
            (event.event_type, event.event_subtype) in PROTOCOL_WITHDRAWAL_EVENTS and
            isinstance(event, OnchainEvent) and
            (bucket.protocol not in STAKING_REWARD_PROTOCOLS or staking_reward(
                event, bucket, bucket_balances.get(bucket), negative_balance_dust_threshold,
                harvest_principals,
            ) > ZERO) and
            not (bucket.protocol == CPT_CURVE and _is_curve_llamalend_repay_withdrawal(event))
        ):
            # Withdrawal exceeds deposit, meaning yield was earned. Only applies to
            # protocol withdrawals without wrapped tokens (WITHDRAW_FROM_PROTOCOL,
            # REMOVE_ASSET). Create a profit event to account for the earned yield.
            break  # Break loop and create profit event.
    else:
        return None  # no yield earned detected

    with database.user_write() as write_cursor:
        if (
            database.get_static_cache(
                cursor=write_cursor,
                name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
            ) != expected_modification_ts or
            (row := write_cursor.execute(
                'SELECT EXISTS(SELECT 1 FROM history_events_mappings '
                'WHERE parent_identifier=he.identifier AND name=? AND value=?) '
                'FROM history_events he WHERE identifier=? AND group_identifier=? '
                'AND type=? AND subtype=? AND asset=? AND timestamp=?',
                (
                    HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                    event.identifier, event.group_identifier, event.event_type.serialize(),
                    event.event_subtype.serialize(), event.asset.identifier, event.timestamp,
                ),
            ).fetchone()) is None
        ):
            raise StaleHistoryError

        if row[0]:  # Keep a customized withdrawal intact and surface its shortfall normally.
            return None

        # Reordering can consume more principal after a split. Only rewards already
        # split off this withdrawal in this replay are exempt from the duplicate check.
        for reward_id, in write_cursor.execute(
            'SELECT he.identifier FROM history_events he '
            'JOIN chain_events_info cei ON he.identifier = cei.identifier '
            'WHERE group_identifier=? AND type=? AND subtype=? '
            'AND location_label=? AND asset=? AND amount=? AND counterparty=?',
            (
                event.group_identifier,
                HistoryEventType.RECEIVE.serialize(),
                HistoryEventSubType.REWARD.serialize(),
                event.location_label,
                event.asset.identifier,
                str(profit_amount := abs(new_balance)),
                bucket.protocol,
            ),
        ):
            if reward_id not in split_rewards:
                return None

        # If the entire amount of the withdrawal is profit, convert the withdrawal itself
        # to an receive/reward event
        if (new_withdraw_amount := event.amount - profit_amount) == ZERO:
            event.event_type = HistoryEventType.RECEIVE
            event.event_subtype = HistoryEventSubType.REWARD
            event.notes = f'Profit earned from {event.asset} in {bucket.protocol}'
            write_cursor.execute(
                'UPDATE history_events SET type=?, subtype=?, notes=? WHERE identifier=?',
                (
                    event.event_type.serialize(),
                    event.event_subtype.serialize(),
                    event.notes,
                    event.identifier,
                ),
            )
            write_cursor.execute(
                'INSERT OR IGNORE INTO history_events_mappings(parent_identifier, name, value) '
                'VALUES(?, ?, ?)',
                (event.identifier, HISTORY_MAPPING_KEY_STATE, HistoryMappingState.PROFIT_ADJUSTMENT.serialize_for_db()),  # noqa: E501
            )
            bump_cost_basis_match_cache_version(write_cursor)
            return event, expected_modification_ts

        # First increment the sequence indexes to ensure an unused index for the
        # new event. Can't adjust in a single query or it may try to set an index
        # to an existing index and cause unique constraint errors.
        write_cursor.execute(  # Increment but make negative so it is unique
            'UPDATE history_events SET sequence_index = -(sequence_index + 1) '
            'WHERE group_identifier = ? AND sequence_index >= ?',
            (event.group_identifier, event.sequence_index),
        )
        write_cursor.execute(  # Shift back to positive
            'UPDATE history_events SET sequence_index = -sequence_index '
            'WHERE group_identifier = ? AND sequence_index < 0',
            (event.group_identifier,),
        )
        # Update the amount of the withdrawal event in both the amount and notes columns.
        # Replace the amount in the notes with spaces on each side to prevent matching part of
        # an address or something if the amount is only a single digit.
        if event.notes is not None:
            event.notes = event.notes.replace(f' {event.amount} ', f' {new_withdraw_amount} ')
        event.amount = new_withdraw_amount
        write_cursor.execute(
            'UPDATE history_events SET amount=?, notes=? WHERE identifier=?',
            (str(event.amount), event.notes, event.identifier),
        )
        # Add the profit event
        identifier = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=(profit_event := type(event)(
                group_identifier=event.group_identifier,
                tx_ref=event.tx_ref,
                sequence_index=event.sequence_index,
                timestamp=event.timestamp,
                location=event.location,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.REWARD,
                asset=event.asset,
                amount=profit_amount,
                location_label=event.location_label,
                notes=f'Profit earned from {event.asset} in {bucket.protocol}',
                counterparty=bucket.protocol,
                address=event.address,
            )),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.PROFIT_ADJUSTMENT},
        )
        profit_event.identifier = identifier
        return profit_event, database.get_static_cache(
            cursor=write_cursor,
            name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
        )
