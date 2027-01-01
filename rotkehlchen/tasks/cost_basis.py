"""Materialization of cost basis on history events, into the event_cost_basis table.

It is a sibling of the historical balance processing rather than a second writer of its walk.
The balance pass can add and rewrite events as it goes (the profit events of protocol
withdrawals), and it has to be able to go stale without the cost basis going stale and the
other way around, e.g. when the cost basis method changes. So the cost basis walks the events
on its own, after the balances, with its own stale markers. `process_balances_and_cost_basis`
is what gets scheduled, so that a single processing pass advances both.

Events use the same buckets as historical balances. Wallet lots are pooled by asset unless
wallet-based tracking is enabled. What the accounting rules decide is what a
spend realizes, and which events are the two sides of a swap or of a basis transfer. An event
without a rule still moves lots, but realizes nothing.
"""
import json
import logging
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import getcontext, localcontext
from itertools import batched, starmap
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.base import remaining_after_consumption
from rotkehlchen.accounting.cost_basis.bitcoin_fork import (
    SharedBitcoinTransfer,
    exclude_shared_bitcoin_history,
    sync_bitcoin_lots,
)
from rotkehlchen.accounting.cost_basis.borrowing import (
    Borrowing,
    Loan,
    explicit_interest_payments,
    is_debt_underlying,
)
from rotkehlchen.accounting.cost_basis.canada import (
    LOSS_PRICE_LINK,
    POOL_PRICE_ORDER,
    POOL_PRICE_WINDOW,
    SUPERFICIAL_LOSS,
    CanadianACB,
    earliest_affected_sale,
)
from rotkehlchen.accounting.cost_basis.claims import ReceiptClaims
from rotkehlchen.accounting.cost_basis.eth2 import Eth2StakingCostBasis, validator_eth2_bucket
from rotkehlchen.accounting.cost_basis.france import FrancePortfolio
from rotkehlchen.accounting.cost_basis.liquidity_pools import (
    LiquidityPoolOperation,
    UserPoolsInput,
    allocate_proportional_total,
    group_liquidity_pool_operations,
    is_generated_lp_profit_event,
    order_pool_cost_basis_events,
)
from rotkehlchen.accounting.cost_basis.lots import (
    ACB_INHERITED_RECEIPTS,
    ACB_POOL_DEPLETED,
    ACB_POOL_DEPLETED_SQL,
    ACB_POOL_RESET,
    ACB_SOURCE_EVENT_IDS,
    BASIS_DEPENDENCY_EVENT_IDS,
    BASIS_TRANSFER_IN_EVENT_ID,
    COUNTS_COST_BASIS,
    COUNTS_ENTIRE_AMOUNT_SPEND,
    ETH2_CLEANUP_AMOUNT,
    ETH2_CLEANUP_BASIS,
    ETH2_CLEANUP_LOT_IDS,
    ETH2_PRINCIPAL_AMOUNT,
    ETH2_PRINCIPAL_BASIS,
    ETH2_PRINCIPAL_LOT_IDS,
    ETH2_REWARD_BASIS_PER_UNIT,
    POOL_FEES,
    POSITION_DISPOSAL_AMOUNT,
    PREFORK_PAYMENT_AMOUNT,
    SWAP_OUT_EVENT_ID,
    TRANSFER_ACB_SOURCE_EVENT_IDS,
    UNCOVERED_TAXABLE,
    BasisSource,
    BucketLots,
    ConsumedLot,
    CostBasisDirection,
    Eth2ReceiveBreakdown,
    Eth2TransferSlice,
    is_undated_transfer,
    scale_transferred_lots,
    sum_lot_amounts,
    transfer_basis,
)
from rotkehlchen.accounting.cost_basis.matched_transfers import (
    AssetMovementMatches,
    MatchedTransferState,
    get_global_collections_revision,
    get_or_load_asset_movement_matches,
)
from rotkehlchen.accounting.cost_basis.multi_trade import MultiTrade, multi_trades
from rotkehlchen.accounting.cost_basis.ordering import order_evm_blocks
from rotkehlchen.accounting.cost_basis.pnl import get_unprocessed_from_ts
from rotkehlchen.accounting.cost_basis.pools import (
    ASSET_MOVEMENT_TRANSIT_LOCATION,
    BASIS_TRANSFER_TRANSIT_LOCATION,
    owner_pool,
    pool_key_for,
)
from rotkehlchen.accounting.cost_basis.receipt_matching import ReceiptTokenMatcher, claim_reserve
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules as _Rules
from rotkehlchen.accounting.cost_basis.swap_lookahead import (
    EventBucketsCache,
    IgnoredAwarePairLookup,
    event_buckets,
    is_digixdao_burn,
    is_digixdao_refund,
    is_fiat_asset,
    pair_treatment,
    resolve_pair_lookahead,
)
from rotkehlchen.accounting.cost_basis.uk import (
    UK_ACQUIRED,
    UK_DAY_SOURCES,
    UK_MATCH,
    UK_POOLED_AMOUNT,
    UK_TRANSFER_FEES,
    UKInventory,
    UKMatching,
    uk_day,
    uk_replay_start,
)
from rotkehlchen.accounting.cost_basis.uk_prices import (
    UK_PENDING_GROUP,
    UK_PENDING_INPUTS,
    UK_PENDING_PRICES,
)
from rotkehlchen.accounting.cost_basis.uniswap import (
    NFT_POOLS,
    POSITION_EVENTS,
    PositionChange,
    position_changes,
)
from rotkehlchen.accounting.cost_basis.wrapped import (
    SHARE_PROTOCOLS,
    allows_share_transfer,
    allows_wrapped_receipt,
    carries_basis,
    is_legacy_withdrawal,
    is_one_to_one_wrapper,
    is_redemption_pair,
    split_conversions,
)
from rotkehlchen.accounting.eigenlayer import (
    EigenpodInventory,
    EigenpodMove,
    get_accounting_events,
)
from rotkehlchen.accounting.streams import has_stream_history, reconcile_streams
from rotkehlchen.api.websockets.typedefs import (
    HistoricalBalanceProcessingPhase,
    ProgressUpdateSubType,
    UserMessageEntry,
    WSMessageType,
)
from rotkehlchen.assets.asset import LIABILITY_PROTOCOLS, Asset, is_liability_token
from rotkehlchen.assets.receipt_tokens import BALANCE_ACCRUING_PROTOCOLS
from rotkehlchen.balances.dust import is_dust_shortfall
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.constants import SHAPPELA_TIMESTAMP
from rotkehlchen.chain.ethereum.modules.ens.constants import CPT_ENS
from rotkehlchen.chain.ethereum.modules.eth2.constants import UNKNOWN_VALIDATOR_INDEX
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.chain.ethereum.modules.harvest_finance.staking import harvest_exit_principals
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.extrafi.constants import CPT_EXTRAFI
from rotkehlchen.chain.evm.decoding.extrafi.lending import ExtrafiReserve
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.evm.manual_price_nfts import is_manual_price_nft
from rotkehlchen.concurrency import TaskCancelledError, checkpoint
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_ETH2, A_KFEE
from rotkehlchen.constants.timing import BTC_BCH_FORK_TS, HOUR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheStatic, invalidate_deleted_event_caches
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    LP_PROFIT_EXTRA_DATA_KEY,
    SQL_VARIABLE_CHUNK_SIZE,
    HistoryMappingState,
)
from rotkehlchen.db.filtering import EvmEventFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.liquidity_pools import DBLiquidityPools
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import TRANSIENT_FAILURE_CAUSES, FailureCause
from rotkehlchen.errors.misc import RemoteError, StaleHistoryError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.constants import ALL_SUPPORTED_EXCHANGES
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import (
    AccountingInputsChanged,
    DataIssuesManager,
    EventIssueKey,
    event_issue_key,
)
from rotkehlchen.history.data_issues.types import (
    DataIssuePayload,
    IncompleteSwapIssuePayload,
    IncompleteSwapReason,
    MissingCostBasisIssuePayload,
    MissingPriceDirection,
    MissingPriceIssuePayload,
    SwapLegSummary,
    UnmatchedExchangeTransferIssuePayload,
)
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import is_protocol_liquidation_debt_settlement
from rotkehlchen.history.events.structures.eth2 import (
    EthBlockEvent,
    EthDepositEvent,
    EthWithdrawalEvent,
)
from rotkehlchen.history.events.structures.evm_event import LP_OPERATION_EXTRA_DATA_KEY, EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.forks import ASSET_FORKS, fork_replay_start, is_prefork_bch, pending_forks
from rotkehlchen.history.price import HISTORICAL_PRICE_BATCH, HistoricalPriceBatch, PriceHistorian
from rotkehlchen.history.streams import is_stream
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_KRAKEN,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.tasks.events import (
    KRAK_TRANSFER_MATCH_WINDOW,
    LEGACY_EXCHANGE_MATCH_WINDOW,
    _get_movement_match_window,
    _should_auto_ignore_movement,
    get_unmatched_asset_movements,
)
from rotkehlchen.tasks.historical_balances import (
    MIN_EVENTS_PROCESSED_TO_SLEEP,
    STAKING_REWARD_PROTOCOLS,
    Bucket,
    _get_wallet_protocol,
    get_single_exchange_labels,
    is_harvest_exit,
    process_historical_balances,
    resolve_bucket_asset_ids,
    staking_reward,
    write_event_rows,
)
from rotkehlchen.tasks.liquidity_pool_profit import (
    lp_profit_processing_due,
    lp_profit_revision,
    process_liquidity_pool_profits,
)
from rotkehlchen.types import (
    CostBasisMethod,
    Price,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.user_messages import LocalDbProblem
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now
from rotkehlchen.utils.mixins.lockable import skip_if_running

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from rotkehlchen.accounting.cost_basis.canada import PoolPriceWindow
    from rotkehlchen.accounting.cost_basis.lots import SpendResult
    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

type CostBasisRow = tuple[
    int,  # event_identifier
    str,  # location
    str | None,  # location_label
    str | None,  # protocol
    str,  # asset
    int,  # timestamp
    int,  # sequence_index
    str,  # direction
    str | None,  # lot_created_id
    str | None,  # basis_per_unit
    str | None,  # basis_source
    str | None,  # lots_consumed_json
    str | None,  # proceeds
    str | None,  # realized_pnl
    str | None,  # taxfree_pnl
    str | None,  # basis_removed
    str | None,  # post_spend_basis_remaining
    int,  # is_taxable
    str,  # method
]

COST_BASIS_BATCH_SIZE: Final = 500
# Events walked between two checkpoints of the lots. Each one stores all lots still held, so
# this trades the space they take for how many events a pass replays before what is stale.
COST_BASIS_CHECKPOINT_INTERVAL: Final = 10_000
# How long to wait before retrying a cost basis pass that stopped early, which is what a stale
# cost basis that nothing changed since its last pass means. Rate-limit windows on price oracles
# (e.g. CoinGecko's 60s window) clear quickly, so rate-limited stalls retry much sooner.
COST_BASIS_PROCESSING_RETRY: Final = HOUR_IN_SECONDS
COST_BASIS_RATE_LIMIT_RETRY: Final = 60
COST_BASIS_ISSUE_KINDS: Final = (
    IssueKind.INVALID_EVENT_AMOUNT,
    IssueKind.MISSING_PRICE,
    IssueKind.MISSING_COST_BASIS,
    IssueKind.INCOMPLETE_SWAP,
)

# Guard digits for repeating unit rates, so valuing the full lot recovers its allocated total.
_POOL_RATE_PRECISION: Final = getcontext().prec + 4
_EXTRAFI_RESERVE_PREFIX: Final = f'{CPT_EXTRAFI}:'


def _pool_unit_basis(total: FVal, amount: FVal) -> FVal:
    rate = total / amount
    if rate * amount == total:
        return rate
    with localcontext(prec=_POOL_RATE_PRECISION):
        return total / amount


class _SwapBasis(NamedTuple):
    rate: FVal
    source: BasisSource
    out_event_id: int | None
    dependency_event_ids: tuple[int, ...] = ()
    pool_basis: FVal | None = None
    reward_rate: FVal | None = None


class _SwapSpend(NamedTuple):
    rate: FVal | None
    counts_cost_basis: bool
    count_entire_amount_spend: bool
    fee_paid_for_out_event_id: int | None = None
    # Capitalized fees whose value (or missing price) changed the proceeds of this spend
    dependency_event_ids: tuple[int, ...] = ()
    pool_proceeds: FVal | None = None
    pool_fees: FVal = ZERO
    gross_proceeds: FVal | None = None
    sale_rates: Mapping[Asset, FVal] | None = None
    disposal_fee: FVal = ZERO


class _PendingBasisTransfer(NamedTuple):
    """Lots debited at a basis transfer's OUT leg, waiting in transit for its IN leg."""
    transit_bucket: Bucket
    destination: Bucket
    move_amount: FVal
    out_event_id: int
    reward: FVal = ZERO


type _Weights = list[tuple[tuple[str, int], FVal]]


@dataclass(slots=True)
class _PoolTransfer:
    """Extracted slices stay outside all spendable buckets until their own receipt runs."""
    inputs: list[HistoryBaseEntry]
    outputs: list[HistoryBaseEntry]
    weights: _Weights
    fees: FVal = ZERO
    fee_ids: tuple[int, ...] = ()
    output_fees: dict[int, FVal] = field(default_factory=dict)
    allocations: dict[tuple[int, int], tuple[FVal, ...]] = field(default_factory=dict)
    debits: dict[int, list[ConsumedLot]] = field(default_factory=dict)
    early_receipts: list[HistoryBaseEntry] = field(default_factory=list)
    position: PositionChange | None = None
    missing_prices: frozenset[tuple[str, int]] = frozenset()

    def allocate_debit(self, identifier: int, moved: list[ConsumedLot]) -> None:
        """Allocate each input slice once and wait for each actual wallet receipt."""
        self.debits[identifier] = moved
        if len(self.outputs) <= 1 or len(moved) == 0:
            return

        allocations = [
            allocate_proportional_total(lot.amount * lot.basis_per_unit, self.weights)
            for lot in moved
        ]
        for receipt, shares in zip(self.outputs, zip(*allocations, strict=True), strict=True):
            self.allocations[identifier, _leg_id(receipt)] = shares


def _leg_id(event: HistoryBaseEntry) -> int:
    assert event.identifier is not None
    return event.identifier


def _lp_operation_matches_profit(
        exit_lp_op: Any,
        expected_op_id: Any,
) -> bool:
    """Verify an exit event's lp_operation metadata does not contradict the profit adjustment."""
    return not isinstance(exit_lp_op, dict) or (
        exit_lp_op.get('operation_type') in (None, 'exit') and (
            not isinstance(expected_op_id, str) or
            not isinstance(exit_lp_op.get('operation_id'), str) or
            exit_lp_op['operation_id'] == expected_op_id
        )
    )


def _persisted_exit_suppresses_profit(
        cursor: DBCursor,
        exit_id: int,
        from_ts: TimestampMS,
) -> bool:
    """Whether an already-materialized exit before `from_ts` realized PnL or carried basis."""
    return cursor.execute(
        'SELECT 1 FROM event_cost_basis WHERE event_identifier=? AND timestamp < ? '
        "AND direction='spend' AND ("
        f"json_extract(lots_consumed_json, '$[0].{BASIS_TRANSFER_IN_EVENT_ID}') "
        'IS NOT NULL OR (is_taxable=1 AND '
        f"json_extract(lots_consumed_json, '$[0].{COUNTS_COST_BASIS}')=1))",
        (exit_id, from_ts),
    ).fetchone() is not None


def _canonical_leg(event: HistoryBaseEntry) -> tuple[str, FVal, int]:
    return event.asset.identifier, event.amount, event.sequence_index


class _CostBasisInterruption(NamedTuple):
    """Timestamp and transient cause of an early stop in cost basis processing."""
    at: TimestampMS
    reason: FailureCause


class _UnpricedJoins(NamedTuple):
    """Reuse the actual missing mint inputs and the price cache under the same lock."""
    missing: dict[int, list[int]]
    prices: dict[tuple[str, Timestamp], Price | None]
    modification_ts: str | None


class _PendingIssue(NamedTuple):
    """A data issue collected during a cost-basis pass, awaiting DB write."""
    kind: IssueKind
    bucket: Bucket
    ts_start: TimestampMS
    ts_end: TimestampMS
    payload: DataIssuePayload


def _bucket_issue_key(bucket: Bucket, event_identifier: int) -> EventIssueKey:
    return event_issue_key(
        location=bucket.location,
        location_label=bucket.location_label,
        protocol=bucket.protocol,
        asset=bucket.asset,
        event_identifier=event_identifier,
    )


def _event_issue_bucket(
        event: HistoryBaseEntry,
        treat_eth2_as_eth: bool,
        *,
        swapped_asset_ids: Mapping[str, str] | None = None,
        fiat_asset_ids: Mapping[str, bool] | None = None,
        bucket_cache: EventBucketsCache | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
) -> Bucket:
    """Resolve the primary bucket under which a data issue for `event` is filed."""
    if not is_fiat_asset(event.asset, fiat_asset_ids):
        buckets = event_buckets(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=swapped_asset_ids,
            fiat_asset_ids=fiat_asset_ids,
            bucket_cache=bucket_cache,
            single_exchange_labels=single_exchange_labels,
        )
        if len(buckets) > 0:
            return buckets[0][0]
    location_label = event.location_label
    if (
        location_label is None and
        single_exchange_labels is not None and
        event.location in ALL_SUPPORTED_EXCHANGES
    ):
        location_label = single_exchange_labels.get(event.location)
    return Bucket(
        location=event.location,
        location_label=location_label,
        protocol=_get_wallet_protocol(event),
        asset=event.asset.identifier,
    )


type _IncompleteSwapCandidate = tuple[Bucket, TimestampMS, TimestampMS, IncompleteSwapIssuePayload]
type _StandaloneSwapResolutions = dict[EventIssueKey, tuple[int, int, dict[str, Any]]]


def _build_incomplete_swap_candidate(
        group_events: Sequence[HistoryBaseEntry],
        present_legs: Sequence[HistoryBaseEntry],
        reason: IncompleteSwapReason,
        excluded_assets: Sequence[str],
        treat_eth2_as_eth: bool,
        prepared: _PreparedEvents,
) -> _IncompleteSwapCandidate | None:
    """Build the canonical `INCOMPLETE_SWAP` issue candidate for a swap slice."""
    candidates = present_legs if len(present_legs) > 0 else group_events
    anchor = min(
        (ev for ev in candidates if ev.identifier is not None),
        key=lambda ev: ev.identifier or 0,
        default=None,
    )
    if anchor is None or anchor.identifier is None:
        return None
    anchor_bucket = _event_issue_bucket(
        anchor,
        treat_eth2_as_eth=treat_eth2_as_eth,
        swapped_asset_ids=prepared.swapped_asset_ids,
        fiat_asset_ids=prepared.fiat_asset_ids,
        bucket_cache=prepared.bucket_cache,
        single_exchange_labels=prepared.single_exchange_labels,
    )
    sorted_legs = sorted(
        (ev for ev in present_legs if ev.identifier is not None),
        key=lambda ev: (ev.sequence_index, ev.identifier or 0),
    )
    ts_start = TimestampMS(min(ev.timestamp for ev in group_events))
    ts_end = TimestampMS(max(ev.timestamp for ev in group_events))
    payload = IncompleteSwapIssuePayload(
        event_identifier=anchor.identifier,
        group_identifier=anchor.group_identifier,
        event_identifiers=sorted(
            ev.identifier for ev in group_events if ev.identifier is not None
        ),
        present_legs=[
            SwapLegSummary(
                event_identifier=ev.identifier,
                subtype=ev.event_subtype.serialize(),
                asset=ev.asset.identifier,
                amount=str(ev.amount),
            )
            for ev in sorted_legs
            if ev.identifier is not None
        ],
        missing_or_excluded_reason=reason,
        excluded_assets=sorted(set(excluded_assets)),
    )
    return anchor_bucket, ts_start, ts_end, payload


@dataclass(slots=True)
class _PreparedEvents:
    """Inputs for one replay attempt, shared by UK planning and materialization.

    Checkpoint loading and event grouping populate these indexes before either walk.
    During replay only the price, token metadata and bucket caches are filled lazily.
    """
    stored_basis: dict[int, tuple[FVal, BasisSource]] = field(default_factory=dict)
    stored_pool_weights: dict[int, tuple[list[str], FVal]] = field(default_factory=dict)
    stored_pool_proceeds: dict[int, FVal] = field(default_factory=dict)
    stored_pool_fees: dict[int, FVal] = field(default_factory=dict)
    eigenpods: EigenpodInventory = field(default_factory=lambda: EigenpodInventory(set(), {}))
    harvest_principals: dict[int, FVal] = field(default_factory=dict)
    prefork_transfers: dict[int, SharedBitcoinTransfer] = field(default_factory=dict)
    prefork_payment_amounts: dict[int, FVal] = field(default_factory=dict)
    receipt_tokens: ReceiptTokenMatcher = field(default_factory=ReceiptTokenMatcher)
    wrapped_pairs: dict[int, HistoryBaseEntry] = field(default_factory=dict)
    unruled_claims: set[int] = field(default_factory=set)
    unresolved_wrapped: set[int] = field(default_factory=set)
    paired_receipts: dict[int, int] = field(default_factory=dict)
    reserved_leg_ids: set[int] = field(default_factory=set)
    confirmed_standalone_ids: set[int] = field(default_factory=set)
    skipped_endpoints: set[int] = field(default_factory=set)
    multi_trades: dict[int, MultiTrade] = field(default_factory=dict)
    skipped_trade_ids: set[int] = field(default_factory=set)
    deferred_swap_spends: set[int] = field(default_factory=set)
    pool_operations: dict[int, LiquidityPoolOperation] = field(default_factory=dict)
    pending_exits: set[int] = field(default_factory=set)
    suppressed_profit_exits: set[int] = field(default_factory=set)
    suppressed_profit_event_ids: set[int] = field(default_factory=set)
    explicit_interest: Counter[tuple[str, Loan, FVal]] = field(default_factory=Counter)
    swapped_asset_ids: Mapping[str, str] | None = None
    fiat_asset_ids: dict[str, bool] = field(default_factory=dict)
    single_exchange_labels: Mapping[str, str] | None = None
    bucket_cache: EventBucketsCache | None = None
    price_batch_ids: set[int] = field(default_factory=set)
    prices: dict[tuple[str, Timestamp], Price | None] = field(default_factory=dict)


class _CostBasisPass:
    """The state of one walk over the events.

    The walk starts from a checkpoint of the lots when there is one before `from_ts`. Events
    between the two are only replayed to rebuild the lots of each bucket. Their rows stay as
    they are, and the basis of what they acquired is taken from those rows, so that the lots
    match what was materialized and no price is queried again.
    """

    def __init__(
            self,
            settings: DBSettings,
            rules: _Rules,
            from_ts: TimestampMS | None,
            prepared: _PreparedEvents,
            tracked_eth_accounts: set[str] | None = None,
            validator_types: dict[int, ValidatorType] | None = None,
            ignored_asset_ids: set[str] | None = None,
            asset_movement_matches: AssetMovementMatches | None = None,
            uk_plan: UKMatching | None = None,
            issues_manager: DataIssuesManager | None = None,
    ) -> None:
        self.issues_manager = issues_manager
        settings = settings.for_cost_basis()
        self.settings = settings
        self.rules = rules
        self.from_ts = from_ts
        self.prepared = prepared
        self.price_batch: HistoricalPriceBatch | None = None
        self.tracked_eth_accounts = tracked_eth_accounts
        self.ignored_asset_ids: set[str] = set() if ignored_asset_ids is None else ignored_asset_ids  # noqa: E501
        self.method = settings.cost_basis_method.serialize()
        self.uk_plan = uk_plan
        self.uk = uk_plan
        if self.uk is None and settings.cost_basis_method == CostBasisMethod.UK:
            self.uk = UKMatching()
        self.profit_currency = settings.main_currency.resolve_to_asset_with_oracles()
        self.borrowing = Borrowing()
        self.lots: BucketLots[Bucket] = (
            UKInventory(settings, self.uk) if self.uk is not None and self.uk_plan is None else
            BucketLots(settings, pool_key=pool_key_for(settings.wallet_based_cost_tracking))
        )
        self.tax_lots = self.lots.section104 if isinstance(self.lots, UKInventory) else self.lots
        self.france = (
            FrancePortfolio(self, asset_movement_matches)
            if settings.cost_basis_method == CostBasisMethod.FRANCE else None
        )
        self.canada = (
            CanadianACB(self.lots)
            if settings.cost_basis_method == CostBasisMethod.CANADA else None
        )
        self._extrafi_reserves: defaultdict[Bucket, set[Bucket]] = defaultdict(set)
        self.claims = ReceiptClaims(self.lots, prepared.receipt_tokens)
        self.rows: list[CostBasisRow] = []
        # A partial spend leaves every price in the average, even for fully consumed lots.
        self.acb_forks = {
            fork.parent: fork.timestamp for fork in ASSET_FORKS
        } if settings.cost_basis_method.uses_average_cost else {}
        self.acb_receipts: dict[Bucket, list[int]] = {}
        self.inherited_receipts: dict[Bucket, list[int]] = {}
        self.acb_resets: set[Bucket] = set()
        self.prefork_btc_lots: dict[Bucket, dict[str, FVal]] = {}
        self.blocked_buckets: set[Bucket] = set()
        self.invalid_amount_event_ids: set[int] = set()
        self.issue_keys: dict[IssueKind, set[EventIssueKey]] = {
            kind: set() for kind in COST_BASIS_ISSUE_KINDS
        }
        self.pending_issues: list[_PendingIssue] = []
        # What a swap gives to each of its sides, keyed by the identifier of the side's event.
        self._swap_basis: dict[int, _SwapBasis] = {}
        self._swap_proceeds: dict[int, _SwapSpend] = {}
        # Basis-transfer lots debited at the outgoing leg and held in transit until the
        # receiving leg is applied, keyed by the receiving event's identifier.
        self._pending_basis_transfers: dict[int, _PendingBasisTransfer] = {}
        # Receiving and fee legs already claimed by an applied swap or basis transfer (including
        # non-stale replays where `_price_swap` is skipped), so ignored OUT legs cannot steal them.
        self._claimed_pair_ids: set[int] = set()
        self._pool_transfers: dict[int, _PoolTransfer] = {}
        self._suppressed_profit_exits: set[int] = set()
        self._pending_exits: set[int] = set()
        self._waiting_profit: dict[int, list[HistoryBaseEntry]] = {}
        # Surviving legs of a swap or basis-transfer group skipped due to an ignored asset.
        self._skipped_event_ids: set[int] = set()
        self._current_lot_order: int | None = None
        self.eth2 = Eth2StakingCostBasis(host=self, validator_types=validator_types)
        self.matched_transfers = MatchedTransferState(
            host=self,
            matches=asset_movement_matches,
            claims=self.claims,
        )

    def start_replay(
            self,
            events: Sequence[HistoryBaseEntry],
            standalone: frozenset[str],
            start_ts: TimestampMS,
    ) -> None:
        """Initialize the state each walk consumes after checkpoint selection and grouping."""
        self.borrowing.explicit_interest.update(self.prepared.explicit_interest)
        self._pending_exits.update(self.prepared.pending_exits)
        self._suppressed_profit_exits.update(self.prepared.suppressed_profit_exits)
        for event_id in self.prepared.skipped_endpoints:
            self.matched_transfers.skip_endpoint(event_id)
        self.matched_transfers.index_events(
            events, standalone, start_ts=start_ts, rules=self.rules,
            transit_assets=self.france.transit_assets if self.france else None,
        )

    def _is_fiat(self, asset: Asset) -> bool:
        return is_fiat_asset(asset, self.prepared.fiat_asset_ids)

    def _event_buckets(
            self,
            event: HistoryBaseEntry,
            treat_eth2_as_eth: bool,
    ) -> Sequence[tuple[Bucket, EventDirection]]:
        return event_buckets(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=self.prepared.swapped_asset_ids,
            fiat_asset_ids=self.prepared.fiat_asset_ids,
            bucket_cache=self.prepared.bucket_cache,
            single_exchange_labels=self.prepared.single_exchange_labels,
        )

    def is_event_suppressed(self, event_id: int) -> bool:
        return event_id in self._skipped_event_ids

    def extra_touched_buckets(self, event: HistoryBaseEntry) -> Sequence[Bucket]:
        return self.eth2.extra_touched_buckets(event)

    def reserve_lot_order(self, event: HistoryBaseEntry) -> int:
        if self._current_lot_order is not None:
            return self._current_lot_order
        return self.lots.reserve_order(self.eth2.lot_order_slots(event))

    @contextmanager
    def with_lot_order(self, order: int | None) -> Generator[None]:
        prev_lot_order = self._current_lot_order
        self._current_lot_order = order
        try:
            yield
        finally:
            self._current_lot_order = prev_lot_order

    def next_lot_order(self) -> int | None:
        """Return and advance the reserved lot order slot for the current replayed event."""
        if (order := self._current_lot_order) is None:
            return None
        self._current_lot_order = order + 1
        return order

    def record_issue(
            self,
            kind: IssueKind,
            bucket: Bucket,
            event_identifier: int,
            ts_start: TimestampMS,
            payload: DataIssuePayload,
            ts_end: TimestampMS | None = None,
            *,
            emit: bool = True,
    ) -> None:
        """Track an active cost-basis issue key and optionally queue it for writing."""
        if self.uk_plan is not None:
            return

        self.issue_keys[kind].add(_bucket_issue_key(bucket, event_identifier))
        if emit:
            self.pending_issues.append(_PendingIssue(
                kind=kind,
                bucket=bucket,
                ts_start=ts_start,
                ts_end=ts_start if ts_end is None else ts_end,
                payload=payload,
            ))

    def record_missing_price(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            direction: MissingPriceDirection,
            amount: FVal | None = None,
    ) -> None:
        """Record a `MISSING_PRICE` data issue candidate for an unpriced cost-basis event."""
        if is_manual_price_nft(bucket.asset):
            return

        assert event.identifier is not None
        payload = MissingPriceIssuePayload(
            event_identifier=event.identifier,
            group_identifier=event.group_identifier,
            to_asset=self.profit_currency.identifier,
            amount=str(event.amount if amount is None else amount),
            direction=direction,
        )
        if self.canada is not None and (
            receipts := self.canada.pending_pool_receipts.get(event.identifier)
        ):
            payload['pool_receipts'] = receipts
            payload['pool_receipt_order'] = self.canada.pool_receipt_order[event.identifier]
        self.record_issue(
            kind=IssueKind.MISSING_PRICE,
            bucket=bucket,
            event_identifier=event.identifier,
            ts_start=event.timestamp,
            payload=payload,
        )

    def record_missing_cost_basis(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            requested_amount: FVal,
            covered_amount: FVal,
    ) -> None:
        """Record a `MISSING_COST_BASIS` issue candidate for uncovered spend/transfer units."""
        uncovered = requested_amount - covered_amount
        if uncovered <= ZERO:
            return
        if is_dust_shortfall(
            amount=uncovered,
            threshold=self.settings.negative_balance_dust_threshold,
        ):
            log.debug(
                'Ignoring dust missing cost-basis shortfall',
                event_identifier=event.identifier,
                bucket=bucket,
                requested_amount=requested_amount,
                covered_amount=covered_amount,
                uncovered_amount=uncovered,
                threshold=self.settings.negative_balance_dust_threshold,
            )
            return
        assert event.identifier is not None
        self.record_issue(
            kind=IssueKind.MISSING_COST_BASIS,
            bucket=bucket,
            event_identifier=event.identifier,
            ts_start=event.timestamp,
            payload=MissingCostBasisIssuePayload(
                event_identifier=event.identifier,
                group_identifier=event.group_identifier,
                requested_amount=str(requested_amount),
                covered_amount=str(covered_amount),
                uncovered_amount=str(uncovered),
                fallback_basis='0',
            ),
        )

    def price_batch_for_second(
            self,
            events: Sequence[HistoryBaseEntry],
            idx: int,
            timestamp: Timestamp,
    ) -> HistoricalPriceBatch | None:
        """Collect likely quotes without looking up fallback swap legs or cache-only streams."""
        if idx + 1 == len(events) or ts_ms_to_sec(events[idx + 1].timestamp) != timestamp:
            return None

        assets: set[Asset] = set()
        for i in range(idx, len(events)):
            event = events[i]
            if ts_ms_to_sec(event.timestamp) != timestamp:
                break
            if (
                event.identifier not in self.prepared.price_batch_ids or
                event.asset.identifier in self.ignored_asset_ids or
                is_manual_price_nft(event.asset.identifier) or
                (event.asset.identifier, timestamp) in self.prepared.prices or
                is_stream(event) or self._is_fiat(event.asset)
            ):
                continue
            assets.add(event.asset)

        if len(assets) < 2:
            return None

        return HistoricalPriceBatch(timestamp, self.profit_currency, assets)

    def get_price(self, asset: Asset, timestamp: Timestamp) -> Price | None:
        """The price of the asset in the profit currency, or None if no oracle knows it.

        An oracle rejecting the query (e.g. a 401 for history beyond its plan or a 404 for a
        delisted id) also counts as no price, since retrying would get the same answer.

        May raise NoPriceForGivenTimestamp or RemoteError if the price oracles are rate limited
        or fail transiently.
        """
        if asset == self.profit_currency:
            return Price(ONE)

        if self.france is not None and self.france.quote_timestamp != timestamp:
            # A full portfolio valuation per disposal would otherwise retain every quote
            # from every timestamp in memory until the pass finishes.
            self.prepared.prices.clear()
            self.france.quote_timestamp = timestamp
        if (key := (asset.identifier, timestamp)) in self.prepared.prices:
            return self.prepared.prices[key]

        try:
            with HISTORICAL_PRICE_BATCH.set(self.price_batch):
                price: Price | None = PriceHistorian().query_historical_price(
                    from_asset=asset,
                    to_asset=self.profit_currency,
                    timestamp=timestamp,
                )
        except PriceQueryUnsupportedAsset:
            price = None
        except NoPriceForGivenTimestamp as e:
            if e.rate_limited or e.remote_error:
                raise
            price = None
        except RemoteError as e:
            if e.cause in TRANSIENT_FAILURE_CAUSES:
                raise
            price = None

        if (
            self.france is not None and price is not None and
            (not price.num.is_finite() or price < ZERO or (
                price == ZERO and not is_manual_price_nft(asset.identifier)
            ))
        ):
            price = None
        self.prepared.prices[key] = price
        return price

    def _event_price(self, event: HistoryBaseEntry, timestamp: Timestamp) -> Price | None:
        if is_stream(event):
            candidates = [(event.asset, timestamp)]
            if (underlying := (event.extra_data or {}).get('stream_underlying')) is not None:
                candidates.append((Asset(underlying), timestamp))
            return next((quote.price for quote in PriceHistorian.get_cached_prices(
                candidates, self.profit_currency, HOUR_IN_SECONDS,
            ) if quote is not None), None)
        asset = A_BTC if is_prefork_bch(
            event.location, event.asset.identifier, event.timestamp,
        ) else event.asset
        return self.get_price(asset, timestamp)

    def _pool_bucket(self, event: HistoryBaseEntry) -> Bucket:
        return _event_issue_bucket(
            event, self.settings.treat_eth2_as_eth,
            swapped_asset_ids=self.prepared.swapped_asset_ids,
            fiat_asset_ids=self.prepared.fiat_asset_ids, bucket_cache=self.prepared.bucket_cache,
            single_exchange_labels=self.prepared.single_exchange_labels,
        )

    def _apply_pool_profit(self, event: HistoryBaseEntry) -> None:
        """Recognize only the adjustment, without acquiring or disposing of wallet inventory."""
        profit = (event.extra_data or {})[LP_PROFIT_EXTRA_DATA_KEY]
        exit_id = profit['exit_event_id']
        if (
            _leg_id(event) in self.prepared.suppressed_profit_event_ids or
            exit_id in self._suppressed_profit_exits or
            (rule := self.rules.get(event)) is None or not rule.taxable
        ):
            return
        if exit_id in self._pending_exits:
            self._waiting_profit.setdefault(exit_id, []).append(event)
            return

        loss = event.event_type == HistoryEventType.LOSS
        bucket = self._pool_bucket(event)
        value = None
        if (rate := self.get_price(event.asset, ts_ms_to_sec(event.timestamp))) is None:
            self.record_missing_price(event, bucket, 'spend' if loss else 'receive')
        else:
            value = event.amount * rate
        self.add_row(
            event=event, bucket=bucket, is_taxable=True,
            direction=CostBasisDirection.SPEND if loss else CostBasisDirection.RECEIVE,
            realized_pnl=-value if loss and value is not None else value,
            taxfree_pnl=ZERO if value is not None else None,
            proceeds=value if loss else None, basis_per_unit=None if loss else rate,
            lots_consumed=[] if loss else None, counts_cost_basis=False,
            counts_entire_amount_spend=loss,
        )

    def _pool_rule(self, operation: LiquidityPoolOperation) -> BaseEventSettings | None:
        """An override on any deposit outranks the common protocol or generic rule."""
        if (
            operation.protocol == CPT_CURVE and operation.operation_type == 'exit' and
            len(operation.out_events) == 1 and operation.in_events and
            isinstance(burn := operation.out_events[0], EvmEvent)
        ):
            if all(
                isinstance(receipt, EvmEvent) and
                is_redemption_pair(burn, receipt, self.prepared.receipt_tokens) and
                self._carry_conversion(burn, receipt)
                for receipt in operation.in_events
            ):
                return BaseEventSettings(
                    taxable=False, count_entire_amount_spend=False, count_cost_basis_pnl=False,
                    accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
                )
            # Falling back to a transfer on the burn alone would override a taxable payout.
            if (
                (rule := self.rules.get(burn)) is not None and
                rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER and any(
                    isinstance(receipt, EvmEvent) and
                    not allows_wrapped_receipt(self.rules, receipt)
                    for receipt in operation.in_events
                )
            ):
                return None

        legs = operation.out_events or operation.in_events
        for event in sorted(legs, key=_canonical_leg):
            if (info := self.rules.resolve_info(
                event_identifier=event.identifier, event_type=event.event_type,
                event_subtype=event.event_subtype,
                counterparty=getattr(event, 'counterparty', None),
            )) is not None and info.is_event_specific:
                return info.rule
        rule = self.rules.get(legs[0])
        if operation.position is None or (
            rule is not None and rule.accounting_treatment is not None
        ):
            return rule
        joining = operation.operation_type == 'join'
        return self.rules.get_for_fields(
            event_identifier=None,
            event_type=HistoryEventType.DEPOSIT if joining else HistoryEventType.SPEND,
            event_subtype=(
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED if joining else
                HistoryEventSubType.RETURN_WRAPPED
            ),
            counterparty=operation.protocol,
        ) or rule

    def _price_group_fees(self, fees: Sequence[HistoryBaseEntry], anchor: int) -> FVal:
        total = ZERO
        for fee in fees:
            if self.france is not None and not self._is_fiat(fee.asset):
                self._swap_proceeds[_leg_id(fee)] = _SwapSpend(None, False, False, anchor)
                continue
            taxable = not self.settings.include_fees_in_cost_basis and fee.asset != A_KFEE
            rate = self.get_price(fee.asset, ts_ms_to_sec(fee.timestamp))
            if rate is None and fee.asset != A_KFEE:
                self.record_missing_price(fee, self._pool_bucket(fee), 'fee')
            elif rate is not None and self.settings.include_fees_in_cost_basis:
                total += fee.amount * rate
            self._swap_proceeds[_leg_id(fee)] = _SwapSpend(
                rate, taxable or (
                    self.uk is not None and fee.asset != A_KFEE and not self._is_fiat(fee.asset)
                ), taxable, anchor,
            )
        return total

    def _pool_market_values(
            self,
            legs: Sequence[HistoryBaseEntry],
            missing: list[int] | None = None,
    ) -> _Weights:
        """A missing quote invalidates the entire distribution, even for a priced LP."""
        weights: _Weights = []
        for rank, leg in enumerate(legs):
            rate = self.get_price(leg.asset, ts_ms_to_sec(leg.timestamp))
            if rate is None or rate <= ZERO:
                if missing is None:
                    self.record_missing_price(leg, self._pool_bucket(leg), 'swap')
                else:
                    missing.append(_leg_id(leg))
            else:
                weights.append(((leg.asset.identifier, rank), leg.amount * rate))
        return weights if len(weights) == len(legs) else []

    def _pool_distribution(
            self,
            operation: LiquidityPoolOperation,
            legs: Sequence[HistoryBaseEntry],
            carry: bool,
            missing: list[int] | None = None,
    ) -> tuple[FVal | None, _Weights]:
        """A single payout can use carried basis or the burn value without a payout quote."""
        if self.france is not None and carry and (
            operation.position is None or operation.position.fraction != ZERO
        ):
            return None, [((leg.asset.identifier, rank), ONE) for rank, leg in enumerate(legs)]

        lp_value = None
        if operation.operation_type == 'exit' and not carry and operation.position is None:
            burn = operation.out_events[0]
            rate = self.get_price(burn.asset, ts_ms_to_sec(burn.timestamp))
            if rate is not None and rate > ZERO:
                lp_value = burn.amount * rate

        if len(legs) == 1 and (lp_value is not None or (
            carry and (operation.position is None or operation.position.fraction != ZERO)
        )):
            return lp_value, [((legs[0].asset.identifier, 0), ONE)]
        return lp_value, self._pool_market_values(legs, missing=missing)

    def index_canadian_pools(self, replay: _UnpricedJoins | None) -> None:
        """Count only distributable receipts in the forward-looking closing balances.

        Retained rows and a replay's missing mints already have a decision. A fresh
        multi-asset carried join can use debited costs, so defer its pricing decision
        to the actual receipt. Other distributions can check their weights up front.
        """
        assert self.canada is not None
        if replay is not None:
            self.prepared.prices = replay.prices
        for trade in self.prepared.multi_trades.values():
            if self.from_ts is not None and trade.spends[0].timestamp < self.from_ts:
                self.canada.exclude_unrecorded_receipts(set(map(_leg_id, trade.receipts)))

        for operation in self.prepared.pool_operations.values():
            if (
                not operation.in_events or operation.ignored_legs or
                (treatment := self._pool_treatment(operation)) is None
            ):
                continue
            carry, _ = treatment
            receipts = {_leg_id(leg) for leg in operation.in_events}
            if carry and (operation.position is None or operation.position.fraction != ZERO):
                self.canada.transfers.update(receipts)

            if self.from_ts is not None and operation.in_events[0].timestamp < self.from_ts:
                self.canada.exclude_unrecorded_receipts(receipts)
                continue

            joining = operation.operation_type == 'join'
            if joining and carry:
                if operation.position is None and len(operation.out_events) > 1:
                    receipt = operation.in_events[0]
                    if replay is not None and (missing := replay.missing.get(_leg_id(receipt))):
                        self.canada.exclude_unpriced_receipt(
                            receipt, self._pool_bucket(receipt), missing,
                        )
                    else:
                        self.canada.conditional_joins.append(receipt.timestamp)
                continue
            legs = operation.out_events if joining else operation.in_events
            price_ids: list[int] = []
            _, weights = self._pool_distribution(operation, legs, carry, missing=price_ids)
            if not weights:
                for receipt in operation.in_events:
                    self.canada.exclude_unpriced_receipt(
                        receipt, self._pool_bucket(receipt), price_ids,
                    )

        self.canada.conditional_joins.sort(reverse=True)

    def _pool_treatment(self, operation: LiquidityPoolOperation) -> tuple[bool, bool] | None:
        """Return whether the operation carries old basis and whether it is taxable."""
        if not operation.is_complete or (rule := self._pool_rule(operation)) is None or (
            treatment := rule.accounting_treatment
        ) is None:
            return None

        taxable = rule.taxable and self.settings.include_crypto2crypto
        carry = treatment == TxAccountingTreatment.BASIS_TRANSFER or (
            treatment == TxAccountingTreatment.LIQUIDITY_POOL and not taxable
        ) or (
            self.france is not None and
            all(not self._is_fiat(leg.asset) for leg in operation.out_events + operation.in_events)
        )
        return carry, taxable

    def _skip_pool_purchases(
            self,
            outputs: Sequence[HistoryBaseEntry],
            inputs: Sequence[HistoryBaseEntry],
            legs: Sequence[HistoryBaseEntry],
            carry: bool,
    ) -> None:
        self._skipped_event_ids.update(map(_leg_id, outputs))
        if self.uk_plan is not None:
            # Even a non-taxable SWAP creates dated purchases. A carry moves existing basis.
            price_inputs = list(map(_leg_id, legs))
            for ev in outputs:
                self.uk_plan.unpriced_receipt(
                    owner_pool(self._pool_bucket(ev)), ev,
                    _leg_id(inputs[0]) if inputs else None, price_inputs, carry,
                )

    def _start_pool_operation(self, operation: LiquidityPoolOperation, is_stale: bool) -> None:
        """Reserve all legs before the ordinary pair lookup can value a subset of them."""
        ids = {_leg_id(leg) for leg in operation.legs}
        self._claimed_pair_ids.update(ids)
        if ids & self.prepared.confirmed_standalone_ids:
            return
        if operation.ignored_legs:
            self._skipped_event_ids.update(ids)
            return
        if (treatment := self._pool_treatment(operation)) is None:
            return
        carry, taxable = treatment
        if operation.position is not None:
            self._start_position_change(operation, carry, taxable, is_stale)
            return
        exit_pool = operation.operation_type == 'exit'
        inputs = sorted(operation.out_events, key=_canonical_leg)
        outputs = sorted(operation.in_events, key=_canonical_leg)
        legs = outputs if exit_pool else inputs
        if not is_stale and not carry:
            self._skip_pool_purchases(
                [ev for ev in outputs if _leg_id(ev) not in self.prepared.stored_basis],
                inputs, legs, carry,
            )
            return  # receive() restores the exact materialized rates

        anchor = _leg_id(inputs[0])
        fees = self._price_group_fees(operation.fee_events, anchor) if is_stale else ZERO
        uk_exchange = self.uk is not None and taxable and not carry
        lp = inputs[0] if exit_pool else outputs[0]
        lp_value = None
        if uk_exchange and (lp_rate := self.get_price(
            lp.asset, ts_ms_to_sec(lp.timestamp),
        )) is not None and lp_rate > ZERO:
            lp_value = lp.amount * lp_rate

        if not is_stale:
            if (stored := self.prepared.stored_pool_weights.get(_leg_id(outputs[0]))) is None:
                self._skip_pool_purchases(outputs, inputs, legs, carry)
                return
            stored_weights, fees = stored
            weights = [
                ((leg.asset.identifier, rank), FVal(stored_weights[rank]))
                for rank, leg in enumerate(legs)
            ]
        elif uk_exchange and len(legs) == 1 and lp_value is not None:
            leg = legs[0]
            quote = self.get_price(leg.asset, ts_ms_to_sec(leg.timestamp))
            value = leg.amount * quote if quote is not None and quote > ZERO else lp_value
            weights = [((leg.asset.identifier, 0), value)]
        elif carry and not exit_pool and len(legs) > 1:
            weights = []  # Determine shares from actual debits once all deposits have run.
        else:
            if uk_exchange:
                weights = self._pool_market_values(legs)
            else:
                lp_value, weights = self._pool_distribution(operation, legs, carry)
            if not weights:
                # Debit the disposed inventory, leaving unresolved receipts unmaterialized.
                self._skip_pool_purchases(outputs, inputs, legs, carry)
                for ev in inputs:
                    self._swap_proceeds[_leg_id(ev)] = _SwapSpend(
                        None, taxable and not carry, False,
                    )
                return

        fee_ids = (
            tuple(map(_leg_id, operation.fee_events))
            if self.settings.include_fees_in_cost_basis else ()
        )
        if carry:
            transfer = _PoolTransfer(inputs, outputs, weights, fees, fee_ids)
            if fees != ZERO and len(outputs) > 1:
                transfer.output_fees = dict(zip(
                    map(_leg_id, outputs), allocate_proportional_total(fees, weights), strict=True,
                ))
            for ev in (*inputs, *outputs):
                self._pool_transfers[_leg_id(ev)] = transfer
            return

        total = lp_value if lp_value is not None else sum((v for _, v in weights), start=ZERO)
        if uk_exchange:
            # HMRC CRYPTO61674 uses the value received as proceeds, and the value
            # surrendered as cost. CRYPTO22150 apportions a shared fee between them.
            tokens = sum((value for _, value in weights), start=ZERO)
            fee = fees / 2
            if exit_pool:
                proceeds = [tokens - fee]
                basis = allocate_proportional_total(total + fee, weights)
            else:
                proceeds = allocate_proportional_total(total - fee, weights)
                basis = [tokens + fee]
        elif exit_pool:
            proceeds = [total - fees]
            basis = allocate_proportional_total(total, weights)
        else:
            proceeds = [value for _, value in weights]
            basis = [total + fees]
        for ev, amount in zip(inputs, proceeds, strict=True):
            self._swap_proceeds[_leg_id(ev)] = _SwapSpend(
                rate=amount / ev.amount, counts_cost_basis=taxable,
                count_entire_amount_spend=False,
                dependency_event_ids=fee_ids if exit_pool or uk_exchange else (),
                pool_proceeds=amount,
            )
        dependencies = tuple(map(_leg_id, inputs)) + (
            fee_ids if uk_exchange or not exit_pool else ()
        )
        for ev, amount in zip(outputs, basis, strict=True):
            self._swap_basis[_leg_id(ev)] = _SwapBasis(
                _pool_unit_basis(amount, ev.amount), BasisSource.PRICE_ORACLE,
                anchor, dependencies, amount,
            )

    def _carry_pool_lot(
            self,
            bucket: Bucket,
            entry: ConsumedLot,
            quantity: FVal,
            basis: FVal,
    ) -> None:
        """Rescale a transferred lot without turning a UK direct match into pooled cost."""
        rate = _pool_unit_basis(basis, quantity)
        if isinstance(self.lots, UKInventory):
            self.lots.deposit_lots(bucket, [entry._replace(amount=quantity, basis_per_unit=rate)])
        else:
            self.lots.obtain(
                bucket, entry.lot.lot_id, quantity, rate,
                entry.lot.timestamp, entry.lot.index, entry.lot.basis_source,
                acquisition_date_known=entry.lot.acquisition_date_known,
            )

    def _retain_position_lots(
            self,
            bucket: Bucket,
            previous: list[ConsumedLot],
            fraction: FVal,
    ) -> None:
        """Rescale each lot to its new share of the NFT, conserving its total basis."""
        if fraction == ONE:
            return

        quantities = allocate_proportional_total(ONE - fraction, [
            ((entry.lot.lot_id, index), entry.amount) for index, entry in enumerate(previous)
        ], as_units=True)
        for entry, quantity in zip(previous, quantities, strict=True):
            self._carry_pool_lot(bucket, entry, quantity, entry.amount * entry.basis_per_unit)

    def _increase_position(self, transfer: _PoolTransfer, is_stale: bool) -> None:
        """Repartition one NFT among old and new lots without changing wallet quantity."""
        assert transfer.position is not None
        position = transfer.position
        anchor = transfer.inputs[0]
        bucket = Bucket(anchor.location, anchor.location_label, None, position.token)
        previous = self.lots.extract(bucket, Asset(position.token), ONE, anchor)
        if len(previous) == 0:
            if is_stale:
                self.record_missing_cost_basis(anchor, bucket, ONE, ZERO)
            return

        additions = [
            entry for leg in transfer.inputs for entry in transfer.debits[_leg_id(leg)]
        ]
        if len(additions) == 0:
            self.lots.deposit_lots(bucket, previous)
            return

        # A legacy increase with no liquidity data can only be used on full exit.
        # Its fractional lot sizes do not determine the cost of a partial exit.
        weights = [
            ((entry.lot.lot_id, index), entry.amount * entry.basis_per_unit)
            for index, entry in enumerate(additions)
        ]
        if any(value == ZERO for _, value in weights):
            weights = [(key, ONE) for key, _ in weights]
        fraction = position.fraction
        if fraction is None:
            old_basis = sum((entry.amount * entry.basis_per_unit for entry in previous), ZERO)
            new_basis = sum((entry.amount * entry.basis_per_unit for entry in additions), ZERO)
            fraction = new_basis / (old_basis + new_basis) if min(old_basis, new_basis) > ZERO else ONE / 2  # noqa: E501

        self._retain_position_lots(bucket, previous, fraction)
        for lot, quantity, fee in zip(
            additions, allocate_proportional_total(fraction, weights, as_units=True),
            allocate_proportional_total(transfer.fees, weights), strict=True,
        ):
            self._carry_pool_lot(bucket, lot, quantity, lot.amount * lot.basis_per_unit + fee)

    def _release_position_basis(
            self,
            bucket: Bucket,
            anchor: HistoryBaseEntry,
            fraction: FVal,
            is_stale: bool,
    ) -> list[ConsumedLot]:
        """Retire removed liquidity even if a missing quote prevents pricing its payout."""
        moved = self.lots.extract(bucket, Asset(bucket.asset), ONE, anchor)
        if len(moved) == 0:
            if is_stale:
                self.record_missing_cost_basis(anchor, bucket, ONE, ZERO)
            return []
        period = self.settings.taxfree_after_period
        timestamp = ts_ms_to_sec(anchor.timestamp)
        released_amounts = allocate_proportional_total(fraction, [
            ((lot.lot.lot_id, index), lot.amount) for index, lot in enumerate(moved)
        ], as_units=True)
        removed = []
        for lot, released_amount in zip(moved, released_amounts, strict=True):
            # Every acquisition contributes the same fraction. The remaining
            # holdings still represent one indivisible NFT.
            original = lot.amount * lot.basis_per_unit
            released_basis = original * fraction
            is_taxable_lot = not (period is not None and lot.lot.timestamp + period < timestamp)
            removed.append(lot._replace(
                amount=released_amount,
                basis_per_unit=_pool_unit_basis(released_basis, released_amount),
                taxable=is_taxable_lot,
            ))
            self._carry_pool_lot(bucket, lot, lot.amount, original - released_basis)
        return removed

    def _start_position_change(
            self,
            operation: LiquidityPoolOperation,
            carry: bool,
            taxable: bool,
            is_stale: bool,
    ) -> None:
        """Account for increases and collections where no share changes hands."""
        position = operation.position
        assert position is not None
        if position.empty_burn:
            anchor = operation.out_events[0]
            identifier = _leg_id(anchor)
            bucket = Bucket(anchor.location, anchor.location_label, None, position.token)
            moved = self.lots.extract(bucket, Asset(position.token), ONE, anchor)
            self._skipped_event_ids.add(identifier)
            if is_stale:
                self.add_row(
                    event=anchor,
                    bucket=bucket,
                    direction=CostBasisDirection.SPEND,
                    realized_pnl=ZERO,
                    taxfree_pnl=ZERO,
                    basis_removed=sum((lot.amount * lot.basis_per_unit for lot in moved), ZERO),
                    lots_consumed=[lot.serialize() for lot in moved],
                    post_spend_basis_remaining=self.lots.basis_remaining(bucket),
                    is_taxable=False,
                    counts_cost_basis=False,
                    counts_entire_amount_spend=False,
                )
            return

        joining = operation.operation_type == 'join'
        legs = sorted(operation.out_events if joining else operation.in_events, key=_canonical_leg)
        anchor = legs[0]
        identifier = _leg_id(anchor)
        bucket = Bucket(anchor.location, anchor.location_label, None, position.token)
        fee_ids = (
            tuple(map(_leg_id, operation.fee_events))
            if self.settings.include_fees_in_cost_basis else ()
        )
        if joining and carry:
            fees = (
                self._price_group_fees(operation.fee_events, identifier)
                if is_stale else self.prepared.stored_pool_fees.get(identifier, ZERO)
            )
            transfer = _PoolTransfer(legs, [], [], fees, fee_ids, position=position)
            for leg in legs:
                self._pool_transfers[_leg_id(leg)] = transfer
            return

        removed = []
        if not joining and position.fraction is not None and position.fraction > ZERO:
            removed = self._release_position_basis(bucket, anchor, position.fraction, is_stale)
            if len(removed) == 0:
                return
            if carry or taxable:
                self._suppressed_profit_exits.update(map(_leg_id, legs))

        if not is_stale and (not carry or (not joining and position.fraction == ZERO)):
            if joining:
                weights = []
                for i, leg in enumerate(legs):
                    if (proceeds := self.prepared.stored_pool_proceeds.get(_leg_id(leg))) is None:
                        return
                    weights.append(((leg.asset.identifier, i), proceeds))
                fees = self.prepared.stored_pool_fees.get(identifier, ZERO)
                old = self.lots.extract(bucket, Asset(position.token), ONE, anchor)
                if len(old) == 0:
                    return
                total = sum((value for _, value in weights), fees)
                prior = sum((lot.amount * lot.basis_per_unit for lot in old), ZERO)
                fraction = position.fraction or total / (prior + total)
                self._retain_position_lots(bucket, old, fraction)
                self.lots.obtain(
                    bucket, str(identifier), fraction, _pool_unit_basis(total, fraction),
                    ts_ms_to_sec(anchor.timestamp), basis_source=BasisSource.PRICE_ORACLE,
                )
            else:
                self._skip_pool_purchases(
                    [ev for ev in legs if _leg_id(ev) not in self.prepared.stored_basis],
                    (), legs, False,
                )
            return

        fees = self._price_group_fees(operation.fee_events, identifier) if is_stale else ZERO
        if not is_stale and carry:
            if (saved := self.prepared.stored_pool_weights.get(identifier)) is not None:
                saved_weights, fees = saved
                weights = [
                    ((leg.asset.identifier, i), FVal(saved_weights[i]))
                    for i, leg in enumerate(legs)
                ]
            elif len(legs) == 1 and position.fraction != ZERO:
                fees = self.prepared.stored_pool_fees.get(identifier, ZERO)
                weights = [((anchor.asset.identifier, 0), ONE)]
            else:
                self._skip_pool_purchases(legs, (), legs, True)
                return
        else:
            _, weights = self._pool_distribution(operation, legs, carry)
        if not weights:
            if joining:
                for leg in legs:
                    self._swap_proceeds[_leg_id(leg)] = _SwapSpend(None, taxable, False)
            else:
                self._skip_pool_purchases(legs, (), legs, carry and position.fraction != ZERO)
                if not carry and position.fraction is not None and position.fraction > ZERO:
                    disposal_amount = sum((lot.amount for lot in removed), ZERO)
                    total_basis = sum((lot.amount * lot.basis_per_unit for lot in removed), ZERO)
                    self.add_row(
                        event=anchor,
                        bucket=bucket,
                        direction=CostBasisDirection.SPEND,
                        proceeds=None,
                        realized_pnl=None if taxable else ZERO,
                        taxfree_pnl=None if taxable else ZERO,
                        basis_removed=total_basis,
                        lots_consumed=[lot.serialize() for lot in removed],
                        post_spend_basis_remaining=self.lots.basis_remaining(bucket),
                        is_taxable=taxable,
                        counts_cost_basis=taxable,
                        counts_entire_amount_spend=False,
                        basis_dependency_event_ids=fee_ids,
                        position_disposal_amount=disposal_amount,
                    )
            return

        if joining:
            old = self.lots.extract(bucket, Asset(position.token), ONE, anchor)
            if len(old) == 0:
                self.record_missing_cost_basis(anchor, bucket, ONE, ZERO)
                return
            total = sum((value for _, value in weights), fees)
            prior = sum((lot.amount * lot.basis_per_unit for lot in old), ZERO)
            fraction = position.fraction or total / (prior + total)
            self._retain_position_lots(bucket, old, fraction)
            self.lots.obtain(
                bucket, str(identifier), fraction, _pool_unit_basis(total, fraction),
                ts_ms_to_sec(anchor.timestamp), basis_source=BasisSource.PRICE_ORACLE,
            )
            for leg, (_, amount) in zip(legs, weights, strict=True):
                self._swap_proceeds[_leg_id(leg)] = _SwapSpend(
                    amount / leg.amount, taxable, False, pool_proceeds=amount,
                    pool_fees=fees if leg is anchor else ZERO,
                )
            return

        assert position.fraction is not None
        if position.fraction == ZERO:
            # Fee-only collections earn income through the reward rule. Give the
            # received tokens market basis without reducing the NFT's principal.
            for leg, (_, value) in zip(legs, weights, strict=True):
                self._swap_basis[_leg_id(leg)] = _SwapBasis(
                    value / leg.amount, BasisSource.PRICE_ORACLE, None,
                )
            return

        disposal_amount = sum((lot.amount for lot in removed), ZERO)
        if carry:
            if is_stale:
                self.add_row(
                    event=anchor,
                    bucket=bucket,
                    direction=CostBasisDirection.SPEND,
                    realized_pnl=ZERO,
                    basis_removed=sum((lot.amount * lot.basis_per_unit for lot in removed), ZERO),
                    lots_consumed=[lot.serialize() for lot in removed],
                    post_spend_basis_remaining=self.lots.basis_remaining(bucket),
                    basis_transfer_in_event_id=identifier,
                    position_disposal_amount=disposal_amount,
                )
            transfer = _PoolTransfer([anchor], legs, weights, fees, fee_ids, position=position)
            transfer.allocate_debit(identifier, removed)
            transfer.output_fees = dict(zip(
                map(_leg_id, legs), allocate_proportional_total(fees, weights), strict=True,
            ))
            for leg in legs:
                self._pool_transfers[_leg_id(leg)] = transfer
            return

        total = sum((value for _, value in weights), ZERO) - fees
        # Multiply first so a repeating unit rate cannot round the final gain.
        exempt_proceeds = taxable_basis = exempt_basis = ZERO
        for lot in removed:
            if not lot.taxable:
                exempt_proceeds += (lot.amount / disposal_amount) * total
                exempt_basis += lot.amount * lot.basis_per_unit
            else:
                taxable_basis += lot.amount * lot.basis_per_unit
        self.add_row(
            event=anchor,
            bucket=bucket,
            direction=CostBasisDirection.SPEND,
            proceeds=total,
            realized_pnl=(total - exempt_proceeds - taxable_basis) if taxable else ZERO,
            taxfree_pnl=(exempt_proceeds - exempt_basis) if taxable else ZERO,
            basis_removed=taxable_basis + exempt_basis,
            lots_consumed=[lot.serialize() for lot in removed],
            post_spend_basis_remaining=self.lots.basis_remaining(bucket),
            is_taxable=taxable,
            counts_cost_basis=taxable,
            counts_entire_amount_spend=False,
            basis_dependency_event_ids=fee_ids,
            position_disposal_amount=disposal_amount,
        )
        for leg, (_, value) in zip(legs, weights, strict=True):
            self._swap_basis[_leg_id(leg)] = _SwapBasis(
                value / leg.amount, BasisSource.PRICE_ORACLE, identifier,
            )

    def _apply_pool_transfer(
            self,
            transfer: _PoolTransfer,
            event: HistoryBaseEntry,
            is_stale: bool,
    ) -> None:
        bucket = self._pool_bucket(event)
        if event.maybe_get_direction(for_balance_tracking=True) == EventDirection.OUT:
            debit, _ = self.claims.debit(event, bucket)
            moved = self.lots.extract(bucket, event.asset, debit, event)
            transfer.allocate_debit(_leg_id(event), moved)
            if self.france is not None:
                self.france.pending_pool[_leg_id(event)] = bucket.asset, event.amount
            covered = sum_lot_amounts(moved)
            if isinstance(self.lots, UKInventory) and covered < debit:
                # The uncovered part can come from an entirely unpriced join.
                # There is no physical lot on which to carry its price dependencies.
                transfer.missing_prices |= self.lots.uncovered_prices(bucket, debit - covered)
            if is_stale:
                self.record_missing_cost_basis(
                    event, bucket, event.amount, covered,
                )
                self.add_row(
                    event, bucket, CostBasisDirection.SPEND, realized_pnl=ZERO,
                    basis_removed=sum(
                        (lot.amount * lot.basis_per_unit for lot in moved), start=ZERO,
                    ),
                    lots_consumed=[lot.serialize() for lot in moved],
                    post_spend_basis_remaining=self.lots.basis_remaining(bucket),
                    basis_transfer_in_event_id=(
                        _leg_id(transfer.outputs[0]) if transfer.outputs else None
                    ),
                    pool_fees=(
                        transfer.fees
                        if not transfer.outputs and event is transfer.inputs[0] else ZERO
                    ),
                )
        else:
            transfer.early_receipts.append(event)

        if len(transfer.debits) == len(transfer.inputs):
            if len(transfer.outputs) == 0:
                self._increase_position(transfer, is_stale)
                if self.france is not None:
                    for leg in transfer.inputs:
                        self.france.pending_pool.pop(_leg_id(leg), None)
                return
            for receipt in transfer.early_receipts:
                self._credit_pool_receipt(transfer, receipt, is_stale)
            transfer.early_receipts.clear()

    def _credit_pool_receipt(
            self,
            transfer: _PoolTransfer,
            receipt: HistoryBaseEntry,
            is_stale: bool,
    ) -> None:
        """Split each origin's basis by payout value and receipt units by input share."""
        if not transfer.weights:
            # Positive, fully covered deposits can use carried basis without a new quote.
            # Uncovered units still need their share of the mint, so use market values
            # for the whole join if any deposit has incomplete or zero basis.
            for rank, leg in enumerate(transfer.inputs):
                moved = transfer.debits[_leg_id(leg)]
                basis = sum((lot.amount * lot.basis_per_unit for lot in moved), start=ZERO)
                if basis <= ZERO or sum_lot_amounts(moved) < leg.amount:
                    missing_ids: list[int] | None = None
                    if self.canada is not None and _leg_id(receipt) not in self.canada.excluded:
                        missing_ids = []
                    if self.france is not None:
                        transfer.weights = [
                            ((leg.asset.identifier, i), ONE)
                            for i, leg in enumerate(transfer.inputs)
                        ]
                    else:
                        transfer.weights = self._pool_market_values(
                            transfer.inputs, missing=missing_ids,
                        )
                    if not transfer.weights:
                        if self.canada is not None and missing_ids:
                            self.canada.unpriced_joins[_leg_id(receipt)] = missing_ids
                        if self.uk_plan is not None:
                            self.uk_plan.unpriced_receipt(
                                owner_pool(self._pool_bucket(receipt)), receipt,
                                _leg_id(transfer.inputs[0]), list(map(_leg_id, transfer.inputs)),
                                carry=True,
                            )
                        return
                    break
                transfer.weights.append(((leg.asset.identifier, rank), basis))

        input_weights = transfer.weights
        if len(transfer.inputs) > 1 and len(transfer.outputs) > 1:
            # A French many-to-many exchange carries each origin into every receipt.
            input_weights = [
                ((leg.asset.identifier, i), ONE) for i, leg in enumerate(transfer.inputs)
            ]
        amounts = (
            [receipt.amount] if len(transfer.inputs) == 1
            else allocate_proportional_total(receipt.amount, input_weights, as_units=True)
        )
        destination = self._pool_bucket(receipt)
        if destination in self.blocked_buckets:
            return

        if self.france is not None:
            pending = self.france.pending_pool
            if _leg_id(receipt) not in pending:
                # The first payout replaces the debited principal with outstanding claims.
                for leg in transfer.inputs:
                    pending.pop(_leg_id(leg), None)
                for leg in transfer.outputs:
                    pending[_leg_id(leg)] = self._pool_bucket(leg).asset, leg.amount
            pending.pop(_leg_id(receipt))

        # On joins the input weights determine the minted units. On exits each payout
        # already has its own fee share. Split that share across the original lots.
        if len(transfer.inputs) == 1:
            fees = [transfer.output_fees.get(_leg_id(receipt), transfer.fees)]
        else:
            fees = allocate_proportional_total(transfer.fees, input_weights)
        lot_ids: dict[str, None] = {}
        total = ZERO
        for leg, amount, fee in zip(transfer.inputs, amounts, fees, strict=True):
            allocations = transfer.allocations.pop((_leg_id(leg), _leg_id(receipt)), ())
            moved = transfer.debits[_leg_id(leg)]
            sizes = [((lot.lot.lot_id, i), lot.amount) for i, lot in enumerate(moved)]
            input_amount = (
                transfer.position.fraction
                if transfer.position is not None and transfer.position.fraction is not None
                else leg.amount
            )
            if (missing := input_amount - sum_lot_amounts(moved)) > ZERO:
                sizes.append(((str(receipt.identifier), len(moved)), missing))
            if self.uk is not None and missing == ZERO:
                # Match the conversion and rounding of an ordinary one-to-one wrap.
                converted, _ = scale_transferred_lots(moved, input_amount, amount)
                quantities = [entry.amount for entry in converted]
            else:
                quantities = allocate_proportional_total(amount, sizes, as_units=True)
            lot_fees = allocate_proportional_total(fee, sizes)
            total += fee
            for i, entry in enumerate(moved):
                basis = allocations[i] if allocations else entry.amount * entry.basis_per_unit
                total += basis
                lot_ids[entry.lot.lot_id] = None
                self._carry_pool_lot(destination, entry, quantities[i], basis + lot_fees[i])
            if missing > ZERO:
                lot_ids[str(receipt.identifier)] = None
                self.lots.obtain(
                    bucket=destination, lot_id=str(receipt.identifier), amount=quantities[-1],
                    basis_per_unit=_pool_unit_basis(lot_fees[-1], quantities[-1]),
                    timestamp=ts_ms_to_sec(receipt.timestamp),
                    order=self.next_lot_order(), basis_source=BasisSource.ZERO_COST,
                    acquisition_date_known=False,
                )

        if self.uk is not None and transfer.missing_prices:
            self.uk.gaps.add_to_pool(owner_pool(destination), ZERO, transfer.missing_prices)
        self.claims.receive(receipt, destination)
        if is_stale:
            self.add_row(
                receipt, destination, CostBasisDirection.RECEIVE, lot_created_id=','.join(lot_ids),
                basis_per_unit=_pool_unit_basis(total, receipt.amount),
                basis_source=BasisSource.TRANSFER_IN,
                basis_dependency_event_ids=(
                    tuple(map(_leg_id, transfer.inputs)) if transfer.position is None else ()
                ) + transfer.fee_ids,
                pool_fees=transfer.fees,
                pool_basis=total,
                pool_weights=(
                    [str(value) for _, value in transfer.weights]
                    if receipt is transfer.outputs[0] else None
                ),
            )

    def _price_swap_fees(
            self,
            fees: Sequence[HistoryBaseEntry],
            *,
            payment: HistoryBaseEntry,
            receipt_timestamp: TimestampMS,
            fiat_buy: bool,
            fiat_sale: bool,
            spend_rates: Mapping[Asset, FVal],
            receipt_rates: Mapping[Asset, FVal],
    ) -> tuple[FVal, tuple[int, ...], tuple[int, ...]]:
        """Return capitalized fees, their price dependencies and the unresolved subset.

        Use gross execution rates before fees can change either side of the swap.
        """
        anchor = _leg_id(payment)
        timestamp = ts_ms_to_sec(payment.timestamp)
        total = ZERO
        dependencies: list[int] = []
        missing: list[int] = []
        expense = not self.settings.include_fees_in_cost_basis
        for fee in fees:
            identifier = _leg_id(fee)
            asset = fee.asset
            rate: FVal | None
            if asset == A_KFEE:
                # Kraken credits can contribute to swap cost without a separate disposal.
                rate = None if expense or (
                    self.france is not None and fiat_buy
                ) else self.get_price(asset, timestamp)
            elif expense:
                rate = ONE if asset == self.profit_currency else receipt_rates.get(
                    asset, spend_rates.get(asset),
                )
                if rate is None:
                    rate = self.get_price(asset, timestamp)
            elif self.france is not None and fiat_buy and not self._is_fiat(asset):
                # Withholding crypto on a purchase reduces units received, not EUR paid.
                self._swap_proceeds[identifier] = _SwapSpend(None, False, False, anchor)
                continue
            elif self.france is not None and fiat_sale and asset in spend_rates:
                rate = spend_rates[asset]
            elif (rate := self.get_price(asset, timestamp)) is None:
                rate = spend_rates.get(asset, receipt_rates.get(asset))

            if rate is None:
                if not expense and (asset != A_KFEE or fee.amount < ZERO):
                    missing.append(identifier)
                    dependencies.append(identifier)
                if asset != A_KFEE and (
                    self.from_ts is None or fee.timestamp >= self.from_ts or
                    (not expense and receipt_timestamp >= self.from_ts)
                ):
                    self.record_missing_price(fee, self._pool_bucket(fee), 'fee')
            elif not expense:
                total += fee.amount * rate
                if rate != ZERO or fee.amount < ZERO:
                    dependencies.append(identifier)

            if asset == A_KFEE:
                self._swap_proceeds[identifier] = _SwapSpend(None, False, False)
            else:
                self._swap_proceeds[identifier] = _SwapSpend(
                    rate, expense or (self.uk is not None and not self._is_fiat(asset)),
                    expense, anchor,
                )

        return total, tuple(dependencies), tuple(missing)

    def _trade_weights(
            self,
            spends: tuple[HistoryBaseEntry, ...],
            receipts: tuple[HistoryBaseEntry, ...],
            *,
            french_sale: bool,
            portfolio_purchase: bool,
    ) -> tuple[_Weights, _Weights, tuple[int, ...]]:
        """Only one unpriced leg can inherit the opposite total.

        French purchases use the fiat invested, even without token quotes. French sales
        require the value received, including any tokens exchanged alongside cash.
        """
        missing: list[int] = []
        if french_sale and len(spends) == 1:
            # One asset takes all the proceeds. Its oracle price is irrelevant.
            inputs = [((spends[0].asset.identifier, 0), ONE)]
        else:
            inputs = self._pool_market_values(spends, missing=missing)
        outputs = self._pool_market_values(receipts, missing=[] if portfolio_purchase else missing)
        if bool(inputs) != bool(outputs) and (
            self.france is None or (portfolio_purchase and inputs)
        ):
            unpriced, priced = (receipts, inputs) if inputs else (spends, outputs)
            if len(unpriced) == 1:
                value = sum((v for _, v in priced), start=ZERO)
                target = outputs if inputs else inputs
                target.append(((unpriced[0].asset.identifier, 0), value))
                missing.clear()
        if missing:
            missing_ids = set(missing)
            for leg in spends + receipts:
                if _leg_id(leg) in missing_ids:
                    self.record_missing_price(leg, self._pool_bucket(leg), 'swap')
        return inputs, outputs, tuple(missing)

    def _start_multi_trade(self, trade: MultiTrade, is_stale: bool) -> None:
        """Reserve all legs together, leaving explicit receipt and fee rules independent."""
        spends, receipts = trade.spends, trade.paired_receipts
        fees = tuple(fee for fee in trade.paired_fees if fee.amount != ZERO)
        self._claimed_pair_ids.update(map(_leg_id, spends + receipts + fees))
        if self.france is not None and all(
            not self._is_fiat(leg.asset) for leg in spends + trade.receipts
        ):
            # A token exchange moves the existing French portfolio, without a new investment.
            if is_stale:
                self._price_group_fees(fees, _leg_id(spends[0]))
            if len(receipts) == 0:
                for leg in spends:
                    self._swap_proceeds[_leg_id(leg)] = _SwapSpend(None, False, False)
                return
            legs = receipts if len(receipts) > 1 else spends
            transfer = _PoolTransfer(
                list(spends), list(receipts),
                [((leg.asset.identifier, i), ONE) for i, leg in enumerate(legs)],
            )
            for leg in spends + receipts:
                self._pool_transfers[_leg_id(leg)] = transfer
            return

        if not is_stale:
            self._skip_pool_purchases(
                [ev for ev in receipts if _leg_id(ev) not in self.prepared.stored_basis],
                spends, spends + receipts, False,
            )
            return

        if len(spends) == len(trade.receipts) == 1:
            rule = self.rules.get(spends[0])
            assert rule is not None
            self._price_swap(
                out_event=spends[0], in_event=trade.receipts[0], fee_events=fees,
                timestamp=ts_ms_to_sec(spends[0].timestamp), is_taxable=rule.taxable,
                treat_eth2_as_eth=self.settings.treat_eth2_as_eth, pair_receipt=bool(receipts),
            )
            return

        self._price_multi_trade(trade, fees)

    def _price_multi_trade(
            self,
            trade: MultiTrade,
            fee_events: Sequence[HistoryBaseEntry],
    ) -> None:
        """Allocate gross consideration and fee-adjusted proceeds independently."""
        spends, receipts = trade.spends, trade.receipts
        anchor = _leg_id(spends[0])
        fiat_buy = all(self._is_fiat(leg.asset) for leg in spends)
        # Pure French token exchanges were transferred in _start_multi_trade. Any
        # remaining exchange with crypto payments also has cash paid or received.
        french_sale = self.france is not None and not fiat_buy
        fiat_sale = french_sale or all(self._is_fiat(leg.asset) for leg in receipts)
        cash = tuple(leg for leg in spends if self._is_fiat(leg.asset)) if french_sale else ()
        if cash:
            spends = tuple(leg for leg in spends if not self._is_fiat(leg.asset))
            for leg in cash:
                self._swap_proceeds[_leg_id(leg)] = _SwapSpend(None, False, False)
        taxable = self.settings.include_crypto2crypto or fiat_sale
        uk_exchange = self.uk is not None and taxable and not fiat_sale and not fiat_buy
        portfolio_purchase = (
            self.france is not None and fiat_buy and
            len(trade.paired_receipts) == len(receipts) and
            all(not self._is_fiat(leg.asset) for leg in receipts)
        )
        inputs, outputs, missing = self._trade_weights(
            spends, receipts, french_sale=french_sale, portfolio_purchase=portfolio_purchase,
        )
        paid = sum((value for _, value in inputs), start=ZERO)
        received = sum((value for _, value in outputs), start=ZERO)
        proceeds = received if fiat_sale or uk_exchange else paid
        if cash:
            # BOI-RPPM-PVBMC-30-20 §60. Only the balance is consideration for the crypto.
            cash_values = self._pool_market_values(cash)
            if cash_values:
                proceeds -= sum((v for _, v in cash_values), start=ZERO)
            else:
                proceeds = ZERO
                missing += tuple(map(_leg_id, cash))
        gross = allocate_proportional_total(proceeds, inputs) if inputs and proceeds > ZERO else []
        spend_rates = {
            leg.asset: share / leg.amount for leg, share in zip(spends, gross, strict=True)
        } if gross else {}
        fees, fee_ids, missing_fees = self._price_swap_fees(
            fee_events, payment=trade.spends[0], receipt_timestamp=receipts[0].timestamp,
            fiat_buy=fiat_buy, fiat_sale=fiat_sale, spend_rates=spend_rates,
            receipt_rates={
                leg.asset: value / leg.amount
                for leg, (_, value) in zip(receipts, outputs, strict=True)
            } if outputs and fee_events else {},
        )
        disposal_fee = fees if fiat_sale else fees / 2 if uk_exchange else ZERO
        net = gross
        if self.france is not None and fiat_sale and missing_fees:
            net = []
        elif gross and disposal_fee != ZERO:
            net = allocate_proportional_total(proceeds - disposal_fee, inputs)

        for idx, leg in enumerate(spends):
            rule = self.rules.get(leg)
            assert rule is not None
            amount = net[idx] if net else None
            self._swap_proceeds[_leg_id(leg)] = _SwapSpend(
                rate=None if amount is None else amount / leg.amount,
                counts_cost_basis=taxable and rule.taxable,
                count_entire_amount_spend=False, pool_proceeds=amount,
                gross_proceeds=gross[idx] if gross else None,
                sale_rates=spend_rates if self.france is not None and fiat_sale else None,
                dependency_event_ids=(
                    (missing if amount is None else ()) +
                    (fee_ids if fiat_sale or uk_exchange else ())
                ),
            )

        if portfolio_purchase and inputs and len(outputs) == 0 and len(missing_fees) == 0:
            # The French portfolio has one capital balance. Anchor the contribution
            # once, without inventing a unit price for any of the tokens.
            dependencies = tuple(map(_leg_id, spends)) + fee_ids
            for idx, leg in enumerate(receipts):
                self._swap_basis[_leg_id(leg)] = _SwapBasis(
                    ZERO, BasisSource.EVENT_AMOUNT, anchor, dependencies,
                    paid + fees if idx == 0 else ZERO,
                )
            return

        if len(outputs) == 0 or (
            self.france is not None and fiat_buy and (len(inputs) == 0 or missing_fees)
        ):
            # The quantities and acquisition dates are known even when the split is unknown.
            for leg in trade.paired_receipts:
                self._swap_basis[_leg_id(leg)] = _SwapBasis(
                    ZERO, BasisSource.ZERO_COST, anchor, missing + missing_fees,
                )
            return

        # Quoted receipts can establish cost even when the individual disposals
        # cannot be priced. Those missing payment prices do not affect a later sale.
        total = received if fiat_sale or len(inputs) == 0 else paid
        dependencies = (tuple(map(_leg_id, spends)) if inputs else ()) + fee_ids
        for leg, basis in zip(receipts, allocate_proportional_total(
            total + fees - disposal_fee, outputs,
        ), strict=True):
            if leg.identifier not in trade.overrides:
                self._swap_basis[_leg_id(leg)] = _SwapBasis(
                    _pool_unit_basis(basis, leg.amount),
                    BasisSource.EVENT_AMOUNT if fiat_buy and inputs else BasisSource.PRICE_ORACLE,
                    anchor, dependencies, basis,
                )

    def _swap_price(self, asset: Asset, timestamp: Timestamp) -> Price | None:
        """A default zero is not evidence that the payment on the other leg was worth zero."""
        if (
            (price := self.get_price(asset, timestamp)) == ZERO and
            is_manual_price_nft(asset.identifier)
        ):
            return None

        return price

    def _price_swap(
            self,
            out_event: HistoryBaseEntry,
            in_event: HistoryBaseEntry,
            fee_events: Sequence[HistoryBaseEntry],
            timestamp: Timestamp,
            is_taxable: bool,
            treat_eth2_as_eth: bool,
            *,
            pair_receipt: bool = True,
    ) -> None:
        """Value the acquisition, disposal and fee legs of a swap.

        A fiat side states that value itself. Otherwise it is the market price of what was
        given, or of what was received if what was given has no price. When
        `include_fees_in_cost_basis` is enabled, priced fee legs are folded into the acquired
        asset's basis (or subtracted from disposal proceeds when selling for fiat).
        Taxable UK token exchanges use the value received for proceeds when available, and
        split shared fees equally between the two legs. UK token fees are disposals
        even when capitalized. Expensed fees are taxable spends in every method. A swap
        between two crypto assets realizes nothing if the user does not count those as taxable.
        If neither side has a price, the spent side has no proceeds, so its PnL is left unknown
        rather than booking its whole basis as a loss.
        """
        assert out_event.identifier is not None
        assert in_event.identifier is not None
        out_is_fiat = self._is_fiat(out_event.asset)
        in_is_fiat = self._is_fiat(in_event.asset)
        source = BasisSource.PRICE_ORACLE
        out_priced_receipt = True
        # Evaluate the preferred leg first so the secondary leg is only queried on fallback:
        # priority is (1) fiat out, (2) fiat in, (3) out, (4) in.
        if not out_is_fiat and in_is_fiat:
            if (in_price := self._swap_price(in_event.asset, timestamp)) is not None:
                base_total, out_priced_receipt = in_event.amount * in_price, False
            elif (
                self.france is None and
                (out_price := self._swap_price(out_event.asset, timestamp)) is not None
            ):
                base_total = out_event.amount * out_price
            else:
                base_total, source = ZERO, BasisSource.ZERO_COST
        elif (out_price := self._swap_price(out_event.asset, timestamp)) is not None:
            base_total = out_event.amount * out_price
            if out_is_fiat:
                source = BasisSource.EVENT_AMOUNT
        elif (
            self.france is None and
            (in_price := self._swap_price(in_event.asset, timestamp)) is not None
        ):
            base_total, out_priced_receipt = in_event.amount * in_price, False
        elif (
            is_manual_price_nft(out_event.asset.identifier) and
            is_manual_price_nft(in_event.asset.identifier)
        ):
            base_total, source = ZERO, BasisSource.FREE_ACQUISITION
        else:
            base_total, source = ZERO, BasisSource.ZERO_COST
        priced = source != BasisSource.ZERO_COST  # priced fees below may change `source`

        if not priced and (
            self.from_ts is None or
            out_event.timestamp >= self.from_ts or
            in_event.timestamp >= self.from_ts
        ):
            missing = in_event if (
                (self.france is not None and in_is_fiat) or
                is_manual_price_nft(out_event.asset.identifier)
            ) else out_event
            self.record_missing_price(
                event=out_event,
                amount=missing.amount,
                bucket=_event_issue_bucket(
                    missing,
                    treat_eth2_as_eth=treat_eth2_as_eth,
                    swapped_asset_ids=self.prepared.swapped_asset_ids,
                    fiat_asset_ids=self.prepared.fiat_asset_ids,
                    bucket_cache=self.prepared.bucket_cache,
                ),
                direction='swap',
            )

        taxable = is_taxable and (in_is_fiat or self.settings.include_crypto2crypto)
        uk_exchange = self.uk is not None and taxable and not in_is_fiat and not out_is_fiat
        proceeds = base_total
        if uk_exchange and out_priced_receipt and priced and (
            in_price := self._swap_price(in_event.asset, timestamp)
        ) is not None:
            proceeds = in_event.amount * in_price
        fee_value = base_total if self.settings.include_fees_in_cost_basis else proceeds
        total_fees, fee_dependencies, missing_fee_ids = self._price_swap_fees(
            fee_events, payment=out_event, receipt_timestamp=in_event.timestamp,
            fiat_buy=out_is_fiat, fiat_sale=in_is_fiat,
            spend_rates={
                out_event.asset: fee_value / out_event.amount,
            } if priced and fee_events else {},
            receipt_rates={
                in_event.asset: base_total / in_event.amount,
            } if priced and fee_events else {},
        )
        disposal_fee = total_fees / 2 if uk_exchange else ZERO
        if in_is_fiat:
            out_rate = (base_total - total_fees) / out_event.amount
            in_rate = base_total / in_event.amount
        else:
            # HMRC CRYPTO22257 values the consideration received for the disposal and
            # the consideration given for the acquisition. CRYPTO22150 splits shared fees.
            in_total = base_total + total_fees - disposal_fee
            if source == BasisSource.ZERO_COST and total_fees > ZERO:
                source = BasisSource.PRICE_ORACLE
            in_rate = in_total / in_event.amount
            out_rate = proceeds / out_event.amount

        in_dependencies = (
            *((out_event.identifier,) if out_priced_receipt else ()),
            *fee_dependencies,
        )
        french_sale = self.france is not None and in_is_fiat
        french_buy = self.france is not None and out_is_fiat
        if french_buy and (len(missing_fee_ids) != 0 or not priced):
            source = BasisSource.ZERO_COST
            in_dependencies = (
                *((out_event.identifier,) if not priced else ()),
                *missing_fee_ids,
            )

        if pair_receipt:
            self._swap_basis[in_event.identifier] = _SwapBasis(
                rate=in_rate,
                source=source,
                out_event_id=out_event.identifier,
                dependency_event_ids=in_dependencies,
                pool_basis=base_total + total_fees if french_buy else None,
                # The receipt includes any capitalized fees. Only the gross one-to-one
                # exchange rate measures the value of the newly earned units.
                reward_rate=(
                    out_rate if taxable and priced and
                    out_event.identifier in self.claims.tokens.exchanges else None
                ),
            )
        self._swap_proceeds[out_event.identifier] = _SwapSpend(
            rate=out_rate if priced and (not french_sale or len(missing_fee_ids) == 0) else None,
            counts_cost_basis=taxable,
            count_entire_amount_spend=False,
            dependency_event_ids=fee_dependencies if in_is_fiat or uk_exchange else (),
            pool_proceeds=base_total - total_fees if french_sale else None,
            gross_proceeds=base_total if french_sale and priced else None,
            disposal_fee=disposal_fee,
        )

    def sync_prefork_bitcoin(self, source: Bucket, child: Bucket) -> list[ConsumedLot]:
        """Reconcile the child pool and return the lots actually removed on BCH."""
        changes = sync_bitcoin_lots(
            self.lots, source, child, self.prefork_btc_lots.setdefault(source, {}),
        )
        if changes.depleted and self.acb_forks:
            self.track_acb_spend(child, depleted=True)
            self.acb_resets.add(child)
        if changes.added and (sources := self.acb_receipts.pop(source, None)):
            self.inherited_receipts.setdefault(child, []).extend(sources)
            self.acb_receipts.setdefault(child, []).extend(sources)
        return changes.debited

    def _sync_active_bitcoin_pool(self, bucket: Bucket) -> None:
        """Apply each BTC debit before another purchase can change the child's average."""
        if (parent := self.lots.pool_key(bucket)) in self.prefork_btc_lots:
            self.sync_prefork_bitcoin(parent, self.lots.pool_key(parent._replace(
                location=LOCATION_BITCOIN_CASH, asset=A_BCH.identifier,
            )))

    def _carry_bitcoin_transfer(
            self,
            source: Bucket,
            destination: Bucket,
            moved: list[ConsumedLot],
    ) -> list[ConsumedLot]:
        """Use the debited child lots for the BCH credit, preserving the BTC lots on BTC."""
        child = self.lots.pool_key(source._replace(location=LOCATION_BITCOIN_CASH, asset='BCH'))
        sources = self.acb_receipts.get(child)
        debited = self.sync_prefork_bitcoin(source, child)
        if destination.asset == A_BCH.identifier:
            target = self.lots.pool_key(destination)
            if debited and sources and self.acb_receipts.get(target) is not sources:
                self.inherited_receipts.setdefault(target, []).extend(sources)
                self.acb_receipts.setdefault(target, []).extend(sources)
            return debited

        target = self.lots.pool_key(destination)
        recipient = self.lots.pool_key(target._replace(
            location=LOCATION_BITCOIN_CASH, asset=A_BCH.identifier,
        ))
        if self.lots.has_bucket(target):
            self.sync_prefork_bitcoin(target, recipient)
        # Mark the parent credit as already mirrored. Its lot IDs may differ from
        # the BCH lots credited here, even when both chains tracked both addresses.
        previous = self.prefork_btc_lots.setdefault(target, {})
        for entry in moved:
            key = entry.lot.lot_id
            previous[key] = previous.get(key, ZERO) + entry.amount
        if debited:
            self.lots.deposit_lots(recipient, debited)
            if sources:
                self.inherited_receipts.setdefault(recipient, []).extend(sources)
                self.acb_receipts.setdefault(recipient, []).extend(sources)
        return moved

    def _transfer_shared_bitcoin(self, shared: SharedBitcoinTransfer, is_stale: bool) -> None:
        """Reproduce the decoder's proportional transfers, with one row per original payment."""
        if len(shared.outgoing) == len(shared.incoming) == 1:
            self.transfer(
                event=shared.outgoing[0].event, source=shared.outgoing[0].bucket,
                destination=shared.incoming[0].bucket, in_event=shared.incoming[0].event,
                is_stale=is_stale,
            )
            return

        sources = []
        lot_ids: list[list[str]] = [[] for _ in shared.incoming]
        basis = [ZERO] * len(shared.incoming)
        remaining = [leg.event.amount for leg in shared.incoming]
        for index, sender in enumerate(shared.outgoing):
            event = sender.event
            if not (
                sender.bucket.asset == 'BTC' and
                self.lots.pool_key(sender.bucket) in self.prefork_btc_lots
            ):
                sources.append(_leg_id(event))

            # Assign the rounding remainder to the last leg on each side.
            amounts = allocate_proportional_total(
                event.amount,
                [(('', i), value) for i, value in enumerate(remaining)],
                as_units=True,
            )
            spent = []
            for i, (recipient, amount) in enumerate(zip(shared.incoming, amounts, strict=True)):
                received = remaining[i] if index == len(shared.outgoing) - 1 else amount
                moved, ids, value = self.move_lots(
                    event=event, source=sender.bucket, destination=recipient.bucket,
                    move_amount=amount, dest_amount=received, received=recipient.event,
                )
                spent.extend(moved)
                lot_ids[i].extend(ids)
                basis[i] += value
                remaining[i] -= received

            if is_stale:
                if (covered := sum_lot_amounts(spent)) < event.amount:
                    self.record_missing_cost_basis(
                        event=event, bucket=sender.bucket, requested_amount=event.amount,
                        covered_amount=covered,
                    )
                self.add_row(
                    event=event, bucket=sender.bucket, direction=CostBasisDirection.SPEND,
                    lots_consumed=[entry.serialize() for entry in spent], realized_pnl=ZERO,
                    basis_removed=transfer_basis(spent)[1],
                    post_spend_basis_remaining=self.lots.basis_remaining(sender.bucket),
                )

        if is_stale:
            for i, recipient in enumerate(shared.incoming):
                self.add_row(
                    event=recipient.event, bucket=recipient.bucket,
                    direction=CostBasisDirection.RECEIVE, lot_created_id=','.join(lot_ids[i]),
                    basis_per_unit=basis[i] / recipient.event.amount,
                    basis_source=BasisSource.TRANSFER_IN, acb_source_event_ids=sources,
                )

    def _consume_acb_reset(self, bucket: Bucket) -> bool:
        """The first row after a drain without a spend row starts a new average."""
        if self.acb_resets and (pool := self.lots.pool_key(bucket)) in self.acb_resets:
            self.acb_resets.remove(pool)
            return True

        return False

    def track_acb_receipt(self, bucket: Bucket, timestamp: TimestampMS, event_id: int) -> None:
        if timestamp < self.acb_forks.get(bucket.asset, 0):
            self.acb_receipts.setdefault(self.lots.pool_key(bucket), []).append(event_id)

    def track_acb_spend(self, bucket: Bucket, depleted: bool) -> list[int] | None:
        """Attach the inherited receipts once. Later spends follow the same pool until a drain."""
        bucket = self.lots.pool_key(bucket)
        if depleted:
            self.acb_receipts.pop(bucket, None)
        return self.inherited_receipts.pop(bucket, None)

    def replay_fork_receipts(
            self,
            cursor: DBCursor,
            start_ts: TimestampMS,
            from_ts: TimestampMS,
    ) -> dict[int, list[tuple[Bucket, str, bool]]]:
        """Retained rows bypass add_row. Replay their ACB changes alongside the lots."""
        rows: dict[int, list[tuple[Bucket, str, bool]]] = {}
        if len(self.acb_forks) == 0 or (
            start_ts > ASSET_FORKS[-1].timestamp and len(self.inherited_receipts) == 0 and
            len(self.acb_resets) == 0
        ):
            return rows

        for event_id, location, label, protocol, asset, direction, depleted in cursor.execute(
            'SELECT event_identifier, location, location_label, protocol, asset, direction, '
            f'{ACB_POOL_DEPLETED_SQL} IS 1 '
            'FROM event_cost_basis WHERE timestamp >= ? AND timestamp < ? '
            "AND asset IN ('BTC', 'BCH', 'BSV', 'ETH', 'ETC') AND "
            "((direction='receive' AND (timestamp < ? OR asset='BCH')) OR "
            "json_extract(lots_consumed_json, '$[0].lot_id') IS NOT NULL) ORDER BY id",
            (start_ts, from_ts, ASSET_FORKS[-1].timestamp),
        ):
            rows.setdefault(event_id, []).append((
                Bucket(location, label, protocol, asset), direction, depleted,
            ))
        return rows

    def add_row(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            direction: CostBasisDirection,
            lot_created_id: str | None = None,
            basis_per_unit: FVal | None = None,
            basis_source: BasisSource | None = None,
            lots_consumed: list[dict[str, str | int | bool]] | None = None,
            proceeds: FVal | None = None,
            realized_pnl: FVal | None = None,
            taxfree_pnl: FVal | None = None,
            basis_removed: FVal | None = None,
            post_spend_basis_remaining: FVal | None = None,
            is_taxable: bool = False,
            *,
            basis_dependency_event_ids: Sequence[int] = (),
            acb_source_event_ids: Sequence[int] | None = None,
            transfer_acb_source_event_ids: Sequence[int] = (),
            acb_pool_depleted: bool = False,
            superficial_loss: FVal | None = None,
            loss_price_link: bool = False,
            pool_price_window: PoolPriceWindow | None = None,
            swap_out_event_id: int | None = None,
            counts_cost_basis: bool | None = None,
            counts_entire_amount_spend: bool | None = None,
            basis_transfer_in_event_id: int | None = None,
            pool_weights: list[str] | None = None,
            pool_fees: FVal = ZERO,
            pool_basis: FVal | None = None,
            position_disposal_amount: FVal | None = None,
            swap_proceeds: _SwapSpend | None = None,
            uncovered_taxable: bool | None = None,
            eth2_principal: Eth2TransferSlice | None = None,
            eth2_cleanup: Eth2TransferSlice | None = None,
            eth2_receive_breakdown: Eth2ReceiveBreakdown | None = None,
    ) -> None:
        if self.uk_plan is not None:
            return

        assert event.identifier is not None
        lots_json: str | None
        payment_amount = self.prepared.prefork_payment_amounts.get(event.identifier)
        inherited_sources = self.claims.inherited_receipts.pop(event.identifier, None)
        if direction == CostBasisDirection.RECEIVE:
            assert lots_consumed is None
            metadata: dict[str, int | str | Sequence[int] | list[str]] = {}
            if (
                self.france is not None and lot_created_id is not None and
                basis_per_unit is not None and basis_source is not None and
                basis_source != BasisSource.TRANSFER_IN
            ):
                pool_basis = self.france.acquire(
                    event, basis_per_unit, basis_source, pool_basis, eth2_receive_breakdown,
                    basis_dependency_event_ids,
                )
                metadata.update(self.france.serialize())
            if payment_amount is not None:
                metadata[PREFORK_PAYMENT_AMOUNT] = str(payment_amount)
            if self.canada is not None and lot_created_id:
                # The price and taxable income exclude any prior loss carried into this pool.
                if basis_source == BasisSource.TRANSFER_IN or isinstance(event, AssetMovement):
                    purchased = ZERO
                elif (
                    eth2_receive_breakdown is not None and eth2_receive_breakdown.principal_lot_ids
                ):
                    purchased = eth2_receive_breakdown.reward_amount
                else:
                    purchased = event.amount
                if (adjustment := self.canada.on_receipt(bucket, event, purchased)) is not None:
                    if adjustment.amount > ZERO:
                        metadata[SUPERFICIAL_LOSS] = str(adjustment.amount)
                    inherited_sources = [*(inherited_sources or ()), adjustment.sale_id]
            if self._consume_acb_reset(bucket):
                metadata[ACB_POOL_RESET] = True
            if self.uk is not None and (acquired := self.uk.acquired.get(event.identifier)):
                metadata[UK_ACQUIRED] = acquired
                if receipt := self.uk.receipts.get(event.identifier):
                    metadata[UK_POOLED_AMOUNT] = str(receipt.remaining_amount)
                    if sources := self.uk.sources.get(event.identifier):
                        metadata[UK_DAY_SOURCES] = sources
            if acb_pool_depleted:
                metadata[ACB_POOL_DEPLETED] = True
                self.track_acb_spend(bucket, depleted=True)
            elif metadata.get(UK_POOLED_AMOUNT) != '0':
                self.track_acb_receipt(bucket, event.timestamp, event.identifier)
            if pool_basis is not None:
                metadata['pool_basis'] = str(pool_basis)
            if pool_weights is not None:
                metadata['pool_weights'] = pool_weights
                if pool_fees != ZERO:
                    metadata[POOL_FEES] = str(pool_fees)
            elif pool_fees != ZERO:
                metadata[POOL_FEES] = str(pool_fees)
            if swap_out_event_id is not None:
                metadata[SWAP_OUT_EVENT_ID] = swap_out_event_id
            if basis_dependency_event_ids:
                metadata[BASIS_DEPENDENCY_EVENT_IDS] = list(basis_dependency_event_ids)
            if inherited_sources:
                # Preserve the report's implicit transfer inputs when adding a price link.
                if acb_source_event_ids is None and basis_source == BasisSource.TRANSFER_IN:
                    acb_source_event_ids = basis_dependency_event_ids or (event.identifier,)
                acb_source_event_ids = (*(acb_source_event_ids or ()), *inherited_sources)
            if acb_source_event_ids is not None and self.settings.cost_basis_method.uses_average_cost:  # noqa: E501
                metadata[ACB_SOURCE_EVENT_IDS] = acb_source_event_ids
            if transfer_acb_source_event_ids and self.settings.cost_basis_method.uses_average_cost:
                metadata[TRANSFER_ACB_SOURCE_EVENT_IDS] = list(transfer_acb_source_event_ids)
            if eth2_principal is not None:
                metadata[ETH2_PRINCIPAL_AMOUNT] = str(eth2_principal.amount)
                metadata[ETH2_PRINCIPAL_BASIS] = str(eth2_principal.basis)
            if eth2_receive_breakdown is not None:
                metadata.update(eth2_receive_breakdown.serialize())
            lots_json = json.dumps(metadata) if metadata else None
        elif lots_consumed is None:
            lots_json = None
        else:
            # A disposal recognizes the gain now and a transfer defers it to the next sale.
            if event.identifier in self._pending_exits and (
                basis_transfer_in_event_id is not None or
                (is_taxable and counts_cost_basis)
            ):
                self._suppressed_profit_exits.add(event.identifier)
            spend_metadata: dict[
                str, int | bool | str | Sequence[int] | Sequence[str] | dict[str, list[int]],
            ] = {}
            if self.france is not None and (counts_cost_basis or (
                not is_taxable and event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.DONATE
            )):
                disposal = self.france.dispose(
                    event=event, bucket=bucket, amount=position_disposal_amount or event.amount,
                    gross=(
                        swap_proceeds.gross_proceeds if swap_proceeds is not None and
                        swap_proceeds.gross_proceeds is not None else proceeds
                    ),
                    sale_rates=None if swap_proceeds is None else swap_proceeds.sale_rates,
                    net=proceeds, expense=bool(counts_entire_amount_spend), taxable=is_taxable,
                    lots=lots_consumed, dependencies=basis_dependency_event_ids,
                )
                proceeds = disposal.spend_value
                basis_removed = disposal.basis
                post_spend_basis_remaining = disposal.remaining
                realized_pnl = disposal.realized_pnl
                taxfree_pnl = None if realized_pnl is None else ZERO
                basis_dependency_event_ids = disposal.dependencies
                spend_metadata.update(disposal.metadata)
            elif self.france is not None and (
                is_taxable or swap_out_event_id is not None or
                event.event_type == HistoryEventType.LOSS or
                event.event_subtype == HistoryEventSubType.FEE or (
                    event.event_type == HistoryEventType.SPEND and
                    event.event_subtype in (
                        HistoryEventSubType.NONE, HistoryEventSubType.PAYBACK_DEBT,
                    )
                )
            ):
                if not self._is_fiat(event.asset):
                    spend_metadata.update(self.france.finish_expense(bucket))
                if is_taxable:  # Expense only. No disposal was recognized.
                    basis_removed = ZERO
                    post_spend_basis_remaining = self.france.remaining
            if payment_amount is not None:
                spend_metadata[PREFORK_PAYMENT_AMOUNT] = str(payment_amount)
            if superficial_loss is not None:
                spend_metadata[SUPERFICIAL_LOSS] = str(superficial_loss)
            if loss_price_link:
                spend_metadata[LOSS_PRICE_LINK] = True
            if pool_price_window is not None:
                spend_metadata[POOL_PRICE_WINDOW] = pool_price_window
            if self.canada is not None and (
                order := self.canada.pool_spend_order.get(event.identifier)
            ) is not None:
                spend_metadata[POOL_PRICE_ORDER] = order
            if position_disposal_amount is not None:
                spend_metadata[POSITION_DISPOSAL_AMOUNT] = str(position_disposal_amount)
            if pool_fees != ZERO:
                spend_metadata[POOL_FEES] = str(pool_fees)
            if swap_out_event_id is not None:
                spend_metadata[SWAP_OUT_EVENT_ID] = swap_out_event_id
            if counts_cost_basis is not None:
                spend_metadata[COUNTS_COST_BASIS] = counts_cost_basis
            if counts_entire_amount_spend is not None:
                spend_metadata[COUNTS_ENTIRE_AMOUNT_SPEND] = counts_entire_amount_spend
            if basis_transfer_in_event_id is not None:
                spend_metadata[BASIS_TRANSFER_IN_EVENT_ID] = basis_transfer_in_event_id
            if uncovered_taxable is not None:
                spend_metadata[UNCOVERED_TAXABLE] = uncovered_taxable
            if eth2_principal is not None:
                spend_metadata[ETH2_PRINCIPAL_AMOUNT] = str(eth2_principal.amount)
                spend_metadata[ETH2_PRINCIPAL_BASIS] = str(eth2_principal.basis)
                spend_metadata[ETH2_PRINCIPAL_LOT_IDS] = list(eth2_principal.lot_ids)
            if eth2_cleanup is not None:
                spend_metadata[ETH2_CLEANUP_AMOUNT] = str(eth2_cleanup.amount)
                spend_metadata[ETH2_CLEANUP_BASIS] = str(eth2_cleanup.basis)
                spend_metadata[ETH2_CLEANUP_LOT_IDS] = list(eth2_cleanup.lot_ids)
            if basis_dependency_event_ids:
                spend_metadata[BASIS_DEPENDENCY_EVENT_IDS] = list(basis_dependency_event_ids)
            direct = 0
            if self.uk is not None and (inputs := self.uk.gaps.inputs.get(event.identifier)):
                spend_metadata[UK_PENDING_INPUTS] = inputs
            if self.uk is not None and counts_cost_basis:
                if self.uk.gaps.direct or self.uk.gaps.draws:
                    anchors, group = self.uk.gaps.spend(event.identifier, bucket.asset)
                    if anchors:
                        spend_metadata[UK_PENDING_PRICES] = sorted(anchors)
                    if group:
                        spend_metadata[UK_PENDING_GROUP] = group
                if transfer_fees := self.uk.transfer_fees.pop(event.identifier, None):
                    spend_metadata[UK_TRANSFER_FEES] = sorted(transfer_fees)
                direct = len(self.uk.disposals.get(event.identifier, ()))
                for lot in lots_consumed[:direct]:
                    lot[UK_MATCH] = True
            if len(lots_consumed) > direct and self.settings.cost_basis_method.uses_average_cost:
                if self._consume_acb_reset(bucket):
                    spend_metadata[ACB_POOL_RESET] = True
                if acb_source_event_ids is not None and len(acb_source_event_ids) > 0:
                    spend_metadata[ACB_SOURCE_EVENT_IDS] = acb_source_event_ids
                depleted = (
                    acb_source_event_ids is None and not isinstance(event, EthWithdrawalEvent) and
                    (self.tax_lots.amount_remaining(bucket) if self.canada is None else
                     self.canada.pool_quantity(bucket)) == ZERO
                )
                if depleted:
                    spend_metadata[ACB_POOL_DEPLETED] = True
                if inherited := self.track_acb_spend(bucket, depleted) or inherited_sources:
                    spend_metadata[ACB_INHERITED_RECEIPTS] = inherited
            if len(spend_metadata) == 0:
                lots_json = json.dumps(lots_consumed)
            elif lots_consumed:
                lots_json = json.dumps([
                    {**lots_consumed[0], **spend_metadata},
                    *lots_consumed[1:],
                ])
            else:
                lots_json = json.dumps([spend_metadata])
        if (
            (self.france is None or not counts_cost_basis) and
            bucket.protocol == CPT_EXTRAFI and post_spend_basis_remaining is not None and
            (reserves := self._extrafi_reserves.get(bucket))
        ):
            # The public row includes the other reserves and any unassigned lots.
            post_spend_basis_remaining = sum(
                (self.lots.basis_remaining(reserve) for reserve in sorted(reserves)),
                start=self.lots.basis_remaining(bucket),
            )
        rate_str: str | None
        if basis_per_unit is None:
            rate_str = None
        elif pool_basis is not None:
            with localcontext(prec=_POOL_RATE_PRECISION):
                rate_str = str(basis_per_unit)
        else:
            rate_str = str(basis_per_unit)
        self.rows.append((
            event.identifier,
            bucket.location,
            bucket.location_label,
            bucket.protocol,
            bucket.asset,
            event.timestamp,
            event.sequence_index,
            direction.value,
            lot_created_id,
            rate_str,
            None if basis_source is None else basis_source.value,
            lots_json,
            None if proceeds is None else str(proceeds),
            None if realized_pnl is None else str(realized_pnl),
            None if taxfree_pnl is None else str(taxfree_pnl),
            None if basis_removed is None else str(basis_removed),
            str(post_spend_basis_remaining) if post_spend_basis_remaining is not None else None,
            int(is_taxable),
            self.method,
        ))

    def _deposit_moved_lots(
            self,
            destination: Bucket,
            moved: list[ConsumedLot],
            source_amount: FVal,
            dest_amount: FVal,
            received: HistoryBaseEntry,
            *,
            record_missing_for: tuple[HistoryBaseEntry, Bucket] | None = None,
            matched: bool = False,
    ) -> tuple[list[str], FVal]:
        """Deposit extracted lots into `destination`, adding a zero-basis lot for any shortfall."""
        converted, missing = scale_transferred_lots(
            moved, source_amount, dest_amount, matched=matched,
        )
        self.lots.deposit_lots(
            destination=destination, moved=converted, receipt_id=received.identifier,
        )
        lot_ids, basis = transfer_basis(moved)
        if missing > ZERO:
            if record_missing_for is not None:
                spend_event, issue_bucket = record_missing_for
                self.record_missing_cost_basis(
                    event=spend_event,
                    bucket=issue_bucket,
                    requested_amount=source_amount,
                    covered_amount=sum_lot_amounts(moved),
                )
            lot_ids.append(lot_id := str(received.identifier))
            self.lots.obtain(
                bucket=destination,
                lot_id=lot_id,
                amount=missing,
                receipt_id=received.identifier,
                basis_per_unit=ZERO,
                timestamp=ts_ms_to_sec(received.timestamp),
                order=self.next_lot_order(),
                basis_source=BasisSource.ZERO_COST,
                acquisition_date_known=False,
            )
        return lot_ids, basis

    def move_lots(
            self,
            event: HistoryBaseEntry,
            source: Bucket,
            destination: Bucket,
            move_amount: FVal,
            dest_amount: FVal,
            received: HistoryBaseEntry,
            is_stale: bool = False,
            issue_bucket: Bucket | None = None,
            wallet_limit: FVal | None = None,
            untracked_amount: FVal = ZERO,
    ) -> tuple[list[ConsumedLot], list[str], FVal]:
        """Move lots between buckets, creating a zero-basis lot for any uncovered remainder."""
        moved = None
        tracked = (
            move_amount if untracked_amount == ZERO else
            remaining_after_consumption(move_amount, untracked_amount)
        )
        if not self.settings.wallet_based_cost_tracking and move_amount == dest_amount:
            if self.lots.pool_key(source) == self.lots.pool_key(destination):
                moved = self.lots.preview(
                    source,
                    tracked if wallet_limit is None else wallet_limit,
                )
            elif (
                isinstance(self.lots, UKInventory) and
                owner_pool(source) == owner_pool(destination)
            ):
                moved = self.lots.move_principal(
                    source, destination, event, move_amount, received.identifier,
                )
        if moved is not None:
            lot_ids, basis = transfer_basis(moved)
            covered = sum_lot_amounts(moved)
            if (unknown_amount := remaining_after_consumption(move_amount, covered)) > ZERO:
                if is_stale:
                    self.record_missing_cost_basis(
                        event=event,
                        bucket=source if issue_bucket is None else issue_bucket,
                        requested_amount=move_amount,
                        covered_amount=covered,
                    )
                lot_ids.append(lot_id := str(received.identifier))
                self.lots.obtain(
                    bucket=destination,
                    lot_id=lot_id,
                    amount=unknown_amount,
                    basis_per_unit=ZERO,
                    timestamp=ts_ms_to_sec(received.timestamp),
                    order=self.next_lot_order(),
                    basis_source=BasisSource.ZERO_COST,
                    acquisition_date_known=False,
                )
            return moved, lot_ids, basis

        moved = self.lots.extract(source, event.asset, tracked, event)
        incoming = moved
        if (
            self.prefork_btc_lots and event.timestamp < BTC_BCH_FORK_TS * 1000 and
            source.asset == A_BTC.identifier and destination.asset in ('BTC', 'BCH') and
            (parent := self.lots.pool_key(source)) in self.prefork_btc_lots and
            parent != self.lots.pool_key(destination)
        ):
            incoming = self._carry_bitcoin_transfer(parent, destination, moved)

        lot_ids, basis = self._deposit_moved_lots(
            destination=destination,
            moved=incoming,
            matched=source.location == ASSET_MOVEMENT_TRANSIT_LOCATION,
            source_amount=move_amount,
            dest_amount=dest_amount,
            received=received,
            record_missing_for=(
                (event, source if issue_bucket is None else issue_bucket) if is_stale else None
            ),
        )
        return moved, lot_ids, basis

    def _withdraw_with_reward(
            self,
            event: HistoryBaseEntry,
            source: Bucket,
            destination: Bucket,
            reward: FVal,
            is_stale: bool,
            *,
            out_event_id: int | None = None,
    ) -> None:
        """Keep principal lots and price only the reward when history has no separate reward.

        Reuse the mixed withdrawal metadata used by ETH2 so checkpoint replay and exports
        can distinguish the reward price from the blended basis of the incoming transfer.
        """
        claim_return = out_event_id is not None or event.identifier in self.claims.tokens.exchanges
        protocol = (
            event.counterparty if claim_return and isinstance(event, EvmEvent) else source.protocol
        )
        rule = self.rules.get_for_fields(
            event_identifier=event.identifier,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            counterparty=protocol,
        )
        timestamp = ts_ms_to_sec(event.timestamp)
        taxable = claim_return or self._is_taxable_receive(event, rule)
        if reward == event.amount:
            if claim_return:
                self.claims.interest[_leg_id(event)] = reward
            self.receive(event, destination, timestamp, is_stale, rule, is_taxable=taxable)
            return

        principal = event.amount - reward
        moved, lot_ids, basis = self.move_lots(
            event=event,
            source=source,
            destination=destination,
            move_amount=principal,
            dest_amount=principal,
            received=event,
            is_stale=is_stale,
        )
        price, price_source = self.resolve_receive_basis(event, timestamp, is_stale)
        self.obtain_acquisition(event, destination, reward, price, timestamp)
        if not is_stale:
            return

        if price_source == BasisSource.ZERO_COST:
            self.record_missing_price(
                event=event, bucket=destination, direction='receive', amount=reward,
            )
        realized, taxfree = self.compute_receive_pnl(reward, price, price_source, taxable)
        if out_event_id is None:  # A separate token burn already recorded the spend.
            self.add_row(
                event=event,
                bucket=source,
                direction=CostBasisDirection.SPEND,
                lots_consumed=[entry.serialize() for entry in moved],
                realized_pnl=ZERO,
                basis_removed=basis,
                post_spend_basis_remaining=self.lots.basis_remaining(source),
                eth2_principal=Eth2TransferSlice(principal, basis, tuple(lot_ids)),
            )
        self.add_row(
            event=event,
            bucket=destination,
            direction=CostBasisDirection.RECEIVE,
            lot_created_id=','.join([*lot_ids, str(event.identifier)]),
            basis_per_unit=(basis + reward * price) / event.amount,
            basis_source=price_source,
            realized_pnl=realized,
            taxfree_pnl=taxfree,
            is_taxable=taxable,
            acb_source_event_ids=(out_event_id or _leg_id(event),) if claim_return else None,
            eth2_receive_breakdown=Eth2ReceiveBreakdown(
                principal, basis, tuple(lot_ids), reward, price,
            ),
        )

    def transfer(
            self,
            event: HistoryBaseEntry,
            source: Bucket,
            destination: Bucket,
            is_stale: bool,
            in_event: HistoryBaseEntry | None = None,
            transfer_amount: FVal | None = None,
            row_source: Bucket | None = None,
            row_destination: Bucket | None = None,
    ) -> None:
        """Move the basis along with an asset that moves between two buckets of the user.

        `in_event` is the receiving side when it is an event of its own, as in a basis transfer
        to another asset. If the source bucket holds less than what moves then the history of
        the rest is not known, and it arrives at the destination as a lot of the receiving
        event with no basis.
        """
        untracked_amount = ZERO
        move_amount = event.amount if transfer_amount is None else transfer_amount
        wallet_limit = None
        if event.event_type == HistoryEventType.TRANSFER and source.asset == destination.asset:
            covered, move_amount = self.claims.debit(event, source, destination)
            if move_amount == ZERO and self.france is None:
                return
            untracked_amount = move_amount - covered
            if self.france is not None:
                wallet_limit = covered
        received = event if in_event is None else in_event
        dest_amount = move_amount if in_event is None else in_event.amount
        source_basis_before = (
            self.lots.basis_remaining(source) if is_stale and source == destination else None
        )
        reserve_sources = self.lots.acb_sources(source) if row_source is not None else None
        acb_sources: Sequence[int] | None = (
            (_leg_id(event),) if in_event is not None else reserve_sources
        )
        if (
            source.asset == 'BTC' and destination.asset == 'BCH' and
            event.timestamp < BTC_BCH_FORK_TS * 1000 and
            self.lots.pool_key(source) in self.prefork_btc_lots
        ):
            # The child carries its own receipt history, independent of the BTC withdrawal.
            acb_sources = ()
        moved, lot_ids, basis = self.move_lots(
            event=event,
            source=source,
            destination=destination,
            move_amount=move_amount,
            dest_amount=dest_amount,
            received=received,
            is_stale=is_stale,
            issue_bucket=row_source,
            wallet_limit=wallet_limit,
            untracked_amount=untracked_amount,
        )

        in_is_stale = self.from_ts is None or received.timestamp >= self.from_ts
        if not is_stale and not in_is_stale:
            return

        principal = (
            Eth2TransferSlice(move_amount, basis, tuple(lot_ids))
            if move_amount != event.amount and transfer_amount is None else None
        )
        if is_stale:
            self.add_row(
                event=event,
                bucket=source if row_source is None else row_source,
                direction=CostBasisDirection.SPEND,
                eth2_principal=principal,
                acb_source_event_ids=reserve_sources,
                lots_consumed=[entry.serialize() for entry in moved],
                realized_pnl=ZERO,
                basis_removed=(
                    transfer_basis(moved)[1]
                    if source.asset == 'BTC' and destination.asset == 'BCH'
                    else basis
                ),
                post_spend_basis_remaining=(
                    self.lots.basis_remaining(source) if source_basis_before is None
                    else source_basis_before - basis
                ),
            )
        if in_is_stale:
            # The actual receipt can consist entirely of uncredited interest.
            received_amount = received.amount if wallet_limit is not None else dest_amount
            self.add_row(
                event=received,
                bucket=destination if row_destination is None else row_destination,
                direction=CostBasisDirection.RECEIVE,
                eth2_principal=principal,
                lot_created_id=','.join(lot_ids),
                basis_per_unit=basis / received_amount,
                basis_source=BasisSource.TRANSFER_IN,
                acb_source_event_ids=acb_sources,
            )

    def _move_eigenpod_lots(
            self,
            event: HistoryBaseEntry,
            move: EigenpodMove,
            source: Bucket,
            destination: Bucket,
            is_stale: bool,
    ) -> None:
        """Reserve lots by router index. A partial claim always takes the oldest requests."""
        def reserve(index: int) -> Bucket:
            return Bucket(source.location, move.pod, f'eigenlayer:delayed:{index}', source.asset)

        if move.is_claim is False:
            request = reserve(move.positions.start)
            self.transfer(event, source, request, is_stale, row_destination=destination)
            self.lots.add_acb_sources(request, (_leg_id(event),))
            return

        moved: list[ConsumedLot] = []
        sources: list[int] = []
        for position in move.positions:
            bucket = reserve(position)
            sources.extend(self.lots.acb_sources(bucket))
            moved.extend(self.lots.extract(bucket, event.asset, None, event))
            self.lots.drop_bucket(bucket)  # A completed router index is never reused.

        lot_ids, basis = self._deposit_moved_lots(
            destination, moved, event.amount, event.amount, event,
            record_missing_for=(event, source) if is_stale else None,
        )
        if is_stale:
            self.add_row(
                event=event,
                bucket=source,
                direction=CostBasisDirection.SPEND,
                acb_source_event_ids=sources,
                lots_consumed=[entry.serialize() for entry in moved],
                realized_pnl=ZERO,
                basis_removed=basis,
                post_spend_basis_remaining=sum(
                    (self.lots.basis_remaining(reserve(index)) for index in move.pending), ZERO,
                ),
            )
            self.add_row(
                event=event,
                bucket=destination,
                direction=CostBasisDirection.RECEIVE,
                lot_created_id=','.join(lot_ids),
                basis_per_unit=basis / event.amount,
                basis_source=BasisSource.TRANSFER_IN,
                acb_source_event_ids=sources,
            )

    def _is_taxable_receive(
            self,
            event: HistoryBaseEntry,
            rule: BaseEventSettings | None,
    ) -> bool:
        """Whether an incoming non-swap, non-transfer event realizes taxable income."""
        if is_stream(event):
            return (
                not (event.extra_data or {}).get('provisional') and (rule is None or rule.taxable)
            )

        if isinstance(event, AssetMovement):
            return False

        if (
            event.location == LOCATION_KRAKEN and
            event.event_type == HistoryEventType.STAKING and
            event.event_subtype == HistoryEventSubType.REWARD
        ):
            return True

        if isinstance(event, EthBlockEvent):
            return event.event_type == HistoryEventType.STAKING

        return rule is not None and rule.taxable

    def resolve_receive_basis(
            self,
            event: HistoryBaseEntry,
            timestamp: Timestamp,
            is_stale: bool,
            swap_basis: tuple[FVal, BasisSource] | None = None,
    ) -> tuple[FVal, BasisSource]:
        """Resolve per-unit basis and source for an incoming lot."""
        assert event.identifier is not None
        if (
            not is_stale and
            (stored := self.prepared.stored_basis.get(event.identifier)) is not None
        ):
            return stored
        if swap_basis is not None:
            return swap_basis
        if (price := self._event_price(event, timestamp)) is not None:
            if price == ZERO and is_manual_price_nft(event.asset.identifier):
                return ZERO, BasisSource.FREE_ACQUISITION
            return price, BasisSource.PRICE_ORACLE
        return ZERO, BasisSource.ZERO_COST

    @staticmethod
    def compute_receive_pnl(
            amount: FVal,
            basis: FVal,
            basis_source: BasisSource,
            is_taxable: bool,
    ) -> tuple[FVal | None, FVal | None]:
        """Compute `(realized_pnl, taxfree_pnl)` for an incoming event."""
        if is_taxable and basis_source != BasisSource.ZERO_COST:
            return amount * basis, ZERO
        return None, None

    def _resolve_spend_treatment(
            self,
            event: HistoryBaseEntry,
            timestamp: Timestamp,
            rule: BaseEventSettings | None,
            swap_proceeds: _SwapSpend | None,
            *,
            price_non_taxable_rule: bool = True,
    ) -> tuple[FVal | None, bool, bool]:
        """Resolve `(rate, counts_cost_basis, count_entire_amount_spend)` for a spend event."""
        if event.asset == A_KFEE:
            return None, False, False
        if swap_proceeds is not None:
            return (
                swap_proceeds.rate,
                swap_proceeds.counts_cost_basis,
                swap_proceeds.count_entire_amount_spend,
            )
        if rule is not None:
            if (
                rule.accounting_treatment == TxAccountingTreatment.SWAP and
                (is_digixdao_burn(event) or event.identifier in self.prepared.deferred_swap_spends)
            ):
                return None, False, False
            counts_cost_basis = rule.taxable and rule.count_cost_basis_pnl
            count_entire_amount_spend = rule.taxable and rule.count_entire_amount_spend
            rate = (
                self._event_price(event, timestamp)
                if price_non_taxable_rule or count_entire_amount_spend else None
            )
            return rate, counts_cost_basis, count_entire_amount_spend
        if isinstance(event, AssetMovement) and event.event_subtype == HistoryEventSubType.FEE:
            return self._event_price(event, timestamp), True, True
        return None, False, False

    @staticmethod
    def compute_spend_pnl(
            amount: FVal,
            rate: FVal | None,
            counts_cost_basis: bool,
            count_entire_amount_spend: bool,
            result: SpendResult | None = None,
            pool_proceeds: FVal | None = None,
            disposal_fee: FVal = ZERO,
    ) -> tuple[FVal | None, FVal | None, FVal | None]:
        """Compute `(proceeds, realized_pnl, taxfree_pnl)` for a spend event."""
        if rate is not None:
            proceeds = amount * rate - disposal_fee if pool_proceeds is None else pool_proceeds
            if counts_cost_basis and result is not None:
                # Partition proceeds so taxable_proceeds + taxfree_proceeds == proceeds exactly,
                # eliminating 1-ULP Decimal drift on mixed taxable/tax-free disposals.
                taxfree_proceeds = (amount - result.taxable_amount) * rate
                if count_entire_amount_spend:
                    realized_pnl = -taxfree_proceeds - result.taxable_basis
                else:
                    realized_pnl = (proceeds - taxfree_proceeds) - result.taxable_basis
                taxfree_pnl = taxfree_proceeds - result.taxfree_basis
            else:
                realized_pnl = -proceeds if count_entire_amount_spend else ZERO
                taxfree_pnl = ZERO
            return proceeds, realized_pnl, taxfree_pnl

        if counts_cost_basis or count_entire_amount_spend:
            return None, None, None

        return None, ZERO, ZERO

    def _carry_conversion(self, outgoing: EvmEvent, incoming: EvmEvent) -> bool:
        """Choose the cost treatment only after a physical conversion has been established."""
        if self.france is not None and (
            outgoing.counterparty in SHARE_PROTOCOLS or outgoing.counterparty == CPT_CURVE
        ) and not self._is_fiat(outgoing.asset) and not self._is_fiat(incoming.asset):
            # A complete crypto-only exchange does not add invested capital in France.
            return allows_share_transfer(self.rules, outgoing) and allows_share_transfer(
                self.rules, incoming,
            )
        return carries_basis(self.rules, outgoing, incoming)

    def index_wrapped_pairs(
            self,
            events: list[HistoryBaseEntry],
            groups: Mapping[str, list[HistoryBaseEntry]],
            wrapped_indices: list[int],
            mark_unresolved: Callable[[Sequence[HistoryBaseEntry]], None],
    ) -> None:
        """Reserve supplies and redemptions after pool and debt operations claim their legs."""
        conversions: defaultdict[tuple[str, str, bool], list[int]] = defaultdict(list)
        for idx in wrapped_indices:
            ev = events[idx]
            if (
                not isinstance(ev, EvmEvent) or not ev.counterparty or ev.amount <= ZERO or
                ev.identifier in self.prepared.reserved_leg_ids or
                ev.identifier in self.prepared.confirmed_standalone_ids
            ):
                continue
            joining = ev.event_subtype in (
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED, HistoryEventSubType.RECEIVE_WRAPPED,
            )
            if joining and ev.counterparty not in SHARE_PROTOCOLS:
                continue  # Receipt tokens can be minted directly to a beneficiary.
            conversions[ev.group_identifier, ev.counterparty, joining].append(idx)

        for (group_id, protocol, joining), indices in conversions.items():
            if joining and not is_one_to_one_wrapper(protocol) and self.france is None:
                continue  # Other supplies follow the ordinary outgoing rule.
            if protocol in BALANCE_ACCRUING_PROTOCOLS and all(
                events[i].event_type == HistoryEventType.WITHDRAWAL and
                events[i].event_subtype == HistoryEventSubType.REDEEM_WRAPPED for i in indices
            ):
                for i in indices:
                    self.index_standalone_claim(events[i])
                continue

            strict = is_one_to_one_wrapper(protocol) or (
                self.france is not None and protocol in SHARE_PROTOCOLS
            )
            if len(indices) != 2 and not strict:
                continue  # Other vaults can have multiple outputs without a known allocation.
            if len(indices) == 1 and self.rules.has_event_override(_leg_id(events[indices[0]])):
                continue
            pairs, unresolved = split_conversions(
                events, indices, self.prepared.receipt_tokens, groups[group_id],
            )
            if strict:
                mark_unresolved(unresolved)
            for outgoing, incoming in pairs:
                out_id, in_id = _leg_id(outgoing), _leg_id(incoming)
                if protocol in BALANCE_ACCRUING_PROTOCOLS:
                    self.claims.tokens.exchanges[out_id] = incoming
                if self._carry_conversion(outgoing, incoming):
                    self.prepared.wrapped_pairs[out_id] = incoming
                    self.prepared.reserved_leg_ids.update((out_id, in_id))
                    if self.canada is not None:
                        self.canada.register_transfer((outgoing, incoming), self.ignored_asset_ids)
                elif (
                    (rule := self.rules.get(outgoing)) is not None and
                    rule.accounting_treatment == TxAccountingTreatment.SWAP
                ):
                    self.prepared.paired_receipts[in_id] = out_id
                else:
                    # A deposit's carry rule must not bypass a conflicting receipt override.
                    self.prepared.reserved_leg_ids.update((out_id, in_id))

    def index_standalone_claim(self, event: HistoryBaseEntry) -> None:
        """Only infer a missing leg when the effective rule permits carrying principal."""
        if not event.location_label or event.identifier is None:
            return
        rule = self.rules.get(event)
        if rule is None:
            if self.france is None and self.canada is None:
                # With no rule, cash-only entries are priced independently. They still
                # establish the wallet's supply history for subsequent interest.
                self.prepared.unruled_claims.add(event.identifier)
                return
        elif (
            rule.taxable or rule.count_entire_amount_spend or rule.count_cost_basis_pnl or
            rule.accounting_treatment != TxAccountingTreatment.BASIS_TRANSFER
        ):
            if event.event_type == HistoryEventType.WITHDRAWAL:
                self.claims.tokens.repriced_returns.add(event.identifier)
                return
            if self.france is None or rule.taxable:
                return
        self.claims.tokens.exchanges[event.identifier] = None

    def _transfer_claim(
            self,
            event: EvmEvent,
            bucket: Bucket,
            is_stale: bool,
    ) -> bool:
        """Reconcile a standalone deposit or withdrawal with the wallet's reserve."""
        if event.identifier in self.claims.tokens.repriced_returns:
            # Even without a decoded burn, retire the principal before pricing the receipt.
            claim, debit, principal = self.claims.custom_return(
                event, claim_reserve(event, bucket),
            )
            if principal > ZERO:
                spent = self.lots.spend(
                    claim, Asset(claim.asset), debit, ts_ms_to_sec(event.timestamp), event,
                )
                if is_stale:
                    self.record_missing_cost_basis(
                        event, claim, principal, debit - spent.uncovered_amount,
                    )
                    self.add_row(
                        event, claim, CostBasisDirection.SPEND, realized_pnl=ZERO,
                        lots_consumed=[lot.serialize() for lot in spent.consumed],
                        basis_removed=spent.basis_removed,
                        post_spend_basis_remaining=self.tax_lots.basis_remaining(claim),
                    )
            return False

        if (
            event.identifier not in self.claims.tokens.exchanges or
            self.claims.tokens.exchanges[event.identifier] is not None
        ):
            return False

        move = self.claims.exchange(event, bucket)
        if move.interest > ZERO:
            self._withdraw_with_reward(
                event, move.source, move.destination, move.interest, is_stale,
            )
        else:
            self.transfer(event, move.source, move.destination, is_stale)
        return True

    def _withdrawal_interest(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
    ) -> FVal | None:
        """Only infer income when the wallet has a known supply history for this reserve."""
        if (
            event.event_subtype != HistoryEventSubType.REDEEM_WRAPPED or
            event.event_type != HistoryEventType.WITHDRAWAL or
            not isinstance(event, EvmEvent) or event.counterparty not in BALANCE_ACCRUING_PROTOCOLS
        ):
            return None

        if event.identifier in self.prepared.unruled_claims:
            _, _, interest = self.claims.redeem(claim_reserve(event, bucket), event.amount)
            return interest
        return self.claims.interest.get(_leg_id(event))

    def obtain_acquisition(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            amount: FVal,
            basis: FVal,
            timestamp: Timestamp,
            basis_source: BasisSource | None = None,
    ) -> None:
        """Acquire only the new units, excluding any principal returned with a reward."""
        assert event.identifier is not None
        if amount <= ZERO:
            return

        # A standalone transfer may have a price at arrival but no purchase date.
        acquisition_date_known = not is_undated_transfer(event.event_type, event.event_subtype)
        if (
            self.uk_plan is not None and acquisition_date_known and
            not isinstance(event, AssetMovement) and not event.asset.is_nft()
        ):
            self.uk_plan.acquire(owner_pool(bucket), event, amount, basis, basis_source)
        if isinstance(self.lots, UKInventory):
            self.lots.obtain(
                bucket, str(event.identifier), amount, basis, timestamp, self.next_lot_order(),
                basis_source, acquisition_id=event.identifier,
                acquisition_date_known=acquisition_date_known,
            )
        else:
            self.lots.obtain(
                bucket, str(event.identifier), amount, basis, timestamp, self.next_lot_order(),
                basis_source, acquisition_date_known=acquisition_date_known,
            )

    def receive(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
            *,
            is_taxable: bool | None = None,
    ) -> None:
        assert event.identifier is not None
        swap_basis = self._swap_basis.pop(event.identifier, None)
        taxable = (
            swap_basis is None and self._is_taxable_receive(event, rule)
            if is_taxable is None else is_taxable
        )
        split = event.identifier in self.claims.interest
        interest = self._withdrawal_interest(event, bucket)
        principal_only = (
            self.france is not None and
            swap_basis is None and event.identifier not in self.france.taxed_returns and
            ((split and interest == ZERO) or (
                not taxable and event.identifier in self.prepared.receipt_tokens.supply_mints
            ))
        )
        # Resolving a standalone bridge withdrawal as external income changes it to RECEIVE.
        undated_transfer = is_undated_transfer(event.event_type, event.event_subtype)
        if principal_only and taxable:
            # A taxable withdrawal rule applies only to rewards. The principal is already
            # in the portfolio and this burn did not trigger a taxable reacquisition.
            basis, basis_source = ZERO, BasisSource.FREE_ACQUISITION
        elif self.france is not None and swap_basis is None and not taxable and (
            undated_transfer or isinstance(event, AssetMovement) or
            event.event_subtype == HistoryEventSubType.GENERATE_DEBT
        ):
            # A loan or transfer changes holdings without adding invested capital. The
            # asset still needs a price when valuing the portfolio at a later disposal.
            if undated_transfer:
                self.france.transfer_in(event, bucket.asset)
            basis, basis_source = ZERO, BasisSource.FREE_ACQUISITION
        else:
            basis, basis_source = self.resolve_receive_basis(
                event=event,
                timestamp=timestamp,
                is_stale=is_stale,
                swap_basis=None if swap_basis is None else (swap_basis.rate, swap_basis.source),
            )
        if principal_only and basis_source == BasisSource.ZERO_COST:
            basis_source = BasisSource.FREE_ACQUISITION
        lot_id = str(event.identifier)
        self.obtain_acquisition(
            event, bucket, event.amount, basis, timestamp,
            basis_source=(
                BasisSource.UNPRICED
                if basis_source == BasisSource.ZERO_COST and (
                    is_stream(event) or event.event_type == HistoryEventType.MULTI_TRADE
                ) else None
            ),
        )
        self.claims.receive(event, bucket)
        if is_stale:
            if swap_basis is None and basis_source == BasisSource.ZERO_COST:
                self.record_missing_price(event=event, bucket=bucket, direction='receive')
            income_rate = basis
            if interest is not None:
                reward_rate = basis if swap_basis is None else swap_basis.reward_rate
                if interest == ZERO:
                    taxable = False  # Known principal alone is never withdrawal income.
                elif reward_rate is not None and (
                    rule is None or rule.taxable or
                    rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER or
                    is_legacy_withdrawal(self.rules, event)
                ):
                    taxable = True
                    income_rate = reward_rate
            income = (
                interest if interest is not None and (taxable or self.france is not None)
                else event.amount
            )
            realized_pnl, taxfree_pnl = self.compute_receive_pnl(
                amount=income,
                basis=income_rate,
                basis_source=basis_source,
                is_taxable=taxable,
            )
            self.add_row(
                event=event,
                bucket=bucket,
                direction=CostBasisDirection.RECEIVE,
                lot_created_id=lot_id,
                basis_per_unit=basis,
                basis_source=basis_source,
                realized_pnl=realized_pnl,
                taxfree_pnl=taxfree_pnl,
                is_taxable=taxable,
                eth2_receive_breakdown=Eth2ReceiveBreakdown(
                    principal_amount=event.amount - income,
                    principal_basis=event.amount * basis - income * income_rate,
                    principal_lot_ids=(),
                    reward_amount=income,
                    reward_basis_per_unit=income_rate,
                ) if ZERO < income < event.amount else None,
                basis_dependency_event_ids=() if swap_basis is None else swap_basis.dependency_event_ids,  # noqa: E501
                swap_out_event_id=None if swap_basis is None else swap_basis.out_event_id,
                pool_basis=(
                    swap_basis.pool_basis if swap_basis is not None else
                    ZERO if principal_only else None
                ),
            )

    def spend(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
    ) -> None:
        """Consume the lots of what is spent, and realize what the rule of the event says.

        A taxable spend realizes the difference between what the asset is worth and its basis
        if the rule counts the cost basis, and on top of that the whole amount as an expense if
        the rule counts the entire amount as spent. The lots are consumed in any case.
        """
        assert event.identifier is not None
        if (
            is_prefork_bch(event.location, event.asset.identifier, event.timestamp) and
            A_BTC.identifier not in self.ignored_asset_ids
        ):
            child = self.lots.pool_key(bucket)
            source = self.lots.pool_key(child._replace(location=LOCATION_BITCOIN, asset='BTC'))
            if source not in self.blocked_buckets and self.lots.has_bucket(source):
                self.sync_prefork_bitcoin(source, child)

        if event.identifier in self.prepared.unruled_claims:
            self.claims.exchange(event, bucket)
        if (receipt := self.claims.tokens.exchanges.get(event.identifier)) is None:
            debit, requested = self.claims.debit(event, bucket)
        else:
            bucket, debit, requested = self.claims.custom_return(
                receipt, claim_reserve(receipt, self._pool_bucket(receipt)._replace(
                    location_label=bucket.location_label,
                )), bucket,
            )
            self._claimed_pair_ids.add(_leg_id(receipt))
            if requested == ZERO:
                return  # The entire withdrawal is income. No principal was disposed of.
            if (
                self.france is not None and rule is not None and
                rule.taxable and rule.count_cost_basis_pnl
            ):
                self.france.taxed_returns.add(_leg_id(receipt))
        interest = self.borrowing.apply(event)
        swap_proceeds = self._swap_proceeds.pop(event.identifier, None)
        result = self.lots.spend(
            bucket=bucket,
            asset=event.asset,
            amount=debit,
            timestamp=timestamp,
            event=event,
        )
        if self.france is not None and swap_proceeds is None and (
            (
                event.event_type == HistoryEventType.EXCHANGE_TRANSFER and
                event.event_subtype == HistoryEventSubType.SPEND
            ) or (
                event.event_type == HistoryEventType.DEPOSIT and
                event.event_subtype == HistoryEventSubType.BRIDGE
            )
        ):
            self.france.transfer_out(event, bucket.asset, event.amount - result.uncovered_amount)
        if self.uk_plan is not None and event.identifier in self.uk_plan.retained_sales:
            self.uk_plan.dispose(owner_pool(bucket), event, debit, result)
        if self.prefork_btc_lots and timestamp < BTC_BCH_FORK_TS and event.asset == A_BTC:
            self._sync_active_bitcoin_pool(bucket)
        if not is_stale:
            if self.canada is not None and (
                denied := self.canada.retained_losses.pop(event.identifier, None)
            ) is not None:
                self.canada.defer(bucket, event, denied)
            return

        if debit < requested:
            shortfall = requested - debit
            result = result._replace(
                taxable_amount=result.taxable_amount + shortfall,
                uncovered_amount=result.uncovered_amount + shortfall,
            )
        if result.uncovered_amount > ZERO:
            self.record_missing_cost_basis(
                event=event,
                bucket=bucket,
                requested_amount=requested,
                covered_amount=requested - result.uncovered_amount,
            )

        rate, counts_cost_basis, count_entire_amount_spend = self._resolve_spend_treatment(
            event=event,
            timestamp=timestamp,
            rule=rule,
            swap_proceeds=swap_proceeds,
        )
        if self.uk_plan is not None and counts_cost_basis and not event.asset.is_nft():
            self.uk_plan.dispose(owner_pool(bucket), event, debit, result)
        expense_amount = requested
        if interest > ZERO and swap_proceeds is None and not (
            counts_cost_basis or count_entire_amount_spend or
            self.rules.has_event_override(event.identifier)
        ):
            expense_amount = interest
            count_entire_amount_spend = True
            if rule is None:
                rate = self._event_price(event, timestamp)

        if (
            swap_proceeds is None and
            rate is None and
            (counts_cost_basis or count_entire_amount_spend)
        ):
            self.record_missing_price(
                event=event,
                bucket=bucket,
                direction='fee' if event.event_subtype == HistoryEventSubType.FEE else 'spend',
                amount=requested,
            )
        proceeds, realized_pnl, taxfree_pnl = self.compute_spend_pnl(
            amount=expense_amount,
            rate=rate,
            counts_cost_basis=counts_cost_basis,
            count_entire_amount_spend=count_entire_amount_spend,
            result=result,
            pool_proceeds=None if swap_proceeds is None else swap_proceeds.pool_proceeds,
            disposal_fee=ZERO if swap_proceeds is None else swap_proceeds.disposal_fee,
        )
        is_taxable = counts_cost_basis or count_entire_amount_spend
        superficial_loss = None
        loss_price_link = False
        pool_price_window = None
        if counts_cost_basis and (self.uk is not None or self.lots.has_unpriced_lots) and any(
            entry.lot.basis_source == BasisSource.UNPRICED for entry in result.consumed
        ):
            # A UK sale can match an unpriced stream before it enters the lot book.
            realized_pnl = taxfree_pnl = None
        elif self.canada is not None and counts_cost_basis:
            superficial_loss, loss_price_link, pool_price_window = self.canada.loss_adjustment(
                bucket=bucket,
                event=event,
                sold=requested,
                basis=result.taxable_basis,
                proceeds=proceeds,
                check_price_inputs=(
                    (swap_proceeds is not None and bool(swap_proceeds.dependency_event_ids)) or
                    (bool(result.consumed) and self.canada.pool_quantity(bucket) == ZERO)
                ),
            )
            if superficial_loss is not None:
                assert realized_pnl is not None
                realized_pnl += superficial_loss

        self.add_row(
            event=event,
            bucket=bucket,
            direction=CostBasisDirection.SPEND,
            lots_consumed=[entry.serialize() for entry in result.consumed],
            superficial_loss=superficial_loss,
            loss_price_link=loss_price_link,
            pool_price_window=pool_price_window,
            position_disposal_amount=expense_amount if expense_amount != event.amount else None,
            proceeds=proceeds,
            realized_pnl=realized_pnl,
            taxfree_pnl=taxfree_pnl,
            basis_removed=result.basis_removed,
            post_spend_basis_remaining=self.tax_lots.basis_remaining(bucket),
            is_taxable=is_taxable,
            basis_dependency_event_ids=(
                () if swap_proceeds is None else swap_proceeds.dependency_event_ids
            ),
            swap_out_event_id=(
                None if swap_proceeds is None else swap_proceeds.fee_paid_for_out_event_id
            ),
            counts_cost_basis=counts_cost_basis if is_taxable else None,
            counts_entire_amount_spend=count_entire_amount_spend if is_taxable else None,
            pool_fees=ZERO if swap_proceeds is None else swap_proceeds.pool_fees,
            swap_proceeds=swap_proceeds,
            uncovered_taxable=(
                False
                if is_taxable and counts_cost_basis and result.is_uncovered_taxfree_dust
                else None
            ),
        )

    def _apply_fiat_event(
            self,
            event: HistoryBaseEntry,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
    ) -> None:
        """Record fiat income, expenses and capitalized fees without tracking fiat lots."""
        assert event.identifier is not None
        swap_proceeds = self._swap_proceeds.pop(event.identifier, None)
        swap_basis = self._swap_basis.pop(event.identifier, None)
        if not is_stale:
            return

        bucket = Bucket(
            location=event.location,
            location_label=event.location_label,
            protocol=_get_wallet_protocol(event),
            asset=event.asset.identifier,
        )
        direction = event.maybe_get_direction()
        if swap_proceeds is not None or direction == EventDirection.OUT:
            rate, _counts_cost_basis, count_entire_amount_spend = self._resolve_spend_treatment(
                event=event,
                timestamp=timestamp,
                rule=rule,
                swap_proceeds=swap_proceeds,
                price_non_taxable_rule=False,
            )
            if not count_entire_amount_spend and not (
                swap_proceeds is not None and event.event_subtype == HistoryEventSubType.FEE
            ):
                return

            if swap_proceeds is None and rate is None:
                self.record_missing_price(
                    event=event,
                    bucket=bucket,
                    direction='fee' if event.event_subtype == HistoryEventSubType.FEE else 'spend',
                )
            proceeds, realized_pnl, taxfree_pnl = self.compute_spend_pnl(
                amount=event.amount,
                rate=rate,
                counts_cost_basis=False,
                count_entire_amount_spend=count_entire_amount_spend,
            )
            self.add_row(
                event=event,
                bucket=bucket,
                direction=CostBasisDirection.SPEND,
                lots_consumed=[],
                proceeds=proceeds,
                realized_pnl=realized_pnl,
                taxfree_pnl=taxfree_pnl,
                basis_removed=ZERO,
                post_spend_basis_remaining=ZERO,
                is_taxable=count_entire_amount_spend,
                swap_out_event_id=(
                    None if swap_proceeds is None else swap_proceeds.fee_paid_for_out_event_id
                ),
                counts_cost_basis=False,
                counts_entire_amount_spend=count_entire_amount_spend,
            )
            return

        if swap_basis is None and direction == EventDirection.IN and self._is_taxable_receive(event, rule):  # noqa: E501
            basis, basis_source = self.resolve_receive_basis(
                event=event,
                timestamp=timestamp,
                is_stale=True,
            )
            if basis_source == BasisSource.ZERO_COST:
                self.record_missing_price(event=event, bucket=bucket, direction='receive')
            realized_pnl, taxfree_pnl = self.compute_receive_pnl(
                amount=event.amount,
                basis=basis,
                basis_source=basis_source,
                is_taxable=True,
            )
            self.add_row(
                event=event,
                bucket=bucket,
                direction=CostBasisDirection.RECEIVE,
                lot_created_id=None,
                basis_per_unit=basis,
                basis_source=basis_source,
                realized_pnl=realized_pnl,
                taxfree_pnl=taxfree_pnl,
                is_taxable=True,
            )

    def _maybe_transfer_basis(
            self,
            event: HistoryBaseEntry,
            in_event: HistoryBaseEntry,
            out_buckets: Sequence[tuple[Bucket, EventDirection]],
            is_stale: bool,
            treat_eth2_as_eth: bool,
    ) -> bool:
        """Debit the outgoing leg of a basis transfer into transit until its receiving leg runs.

        Returns False if the events are not a single-bucket spend and receive, in which case
        each is left to be applied on its own. Keeping the lots in transit until `in_event` is
        applied ensures intervening events on the destination bucket cannot consume basis from
        the future receipt.
        """
        assert event.identifier is not None and in_event.identifier is not None
        if len(out_buckets) != 1 or self._is_fiat(in_event.asset):
            return False

        in_buckets = self._event_buckets(event=in_event, treat_eth2_as_eth=treat_eth2_as_eth)
        if (
            len(in_buckets) != 1 or
            out_buckets[0][1] != EventDirection.OUT or
            in_buckets[0][1] != EventDirection.IN or
            out_buckets[0][0] in self.blocked_buckets or
            in_buckets[0][0] in self.blocked_buckets
        ):
            return False

        source = out_buckets[0][0]
        destination = in_buckets[0][0]
        if (
            self.uk_plan is not None and event.amount != in_event.amount and
            owner_pool(source) == owner_pool(destination)
        ):
            self.uk_plan.scaled_receipts.add(in_event.identifier)
        principal = covered = event.amount
        reward = ZERO
        if self.claims.tokens.exchanges.get(event.identifier) is in_event:
            source, destination, covered, reward = self.claims.exchange(
                event, source, in_event, destination,
            )
            principal = in_event.amount - reward
        else:
            covered, _ = self.claims.debit(event, source)

        transit = Bucket(
            location=BASIS_TRANSFER_TRANSIT_LOCATION,
            location_label=f'{event.identifier}->{in_event.identifier}',
            protocol=None,
            asset='transit' if self.france is None else source.asset,
        )
        moved = self.lots.transfer(
            source=source,
            destination=transit,
            asset=event.asset,
            amount=covered,
            event=event,
        )
        self._pending_basis_transfers[in_event.identifier] = _PendingBasisTransfer(
            transit_bucket=transit,
            destination=destination,
            move_amount=principal,
            out_event_id=event.identifier,
            reward=reward,
        )
        self._claimed_pair_ids.add(in_event.identifier)
        if is_stale and principal > ZERO:
            if (covered := sum_lot_amounts(moved)) < principal:
                self.record_missing_cost_basis(
                    event=event,
                    bucket=source,
                    requested_amount=principal,
                    covered_amount=covered,
                )
            basis = sum((entry.amount * entry.basis_per_unit for entry in moved), start=ZERO)
            self.add_row(
                event=event,
                bucket=source,
                direction=CostBasisDirection.SPEND,
                lots_consumed=[entry.serialize() for entry in moved],
                realized_pnl=ZERO,
                basis_removed=basis,
                post_spend_basis_remaining=self.lots.basis_remaining(source),
                basis_transfer_in_event_id=in_event.identifier,
                position_disposal_amount=principal if reward > ZERO else None,
            )
        return True

    def _complete_basis_transfer_in(
            self,
            event: HistoryBaseEntry,
            pending: _PendingBasisTransfer,
            is_stale: bool,
    ) -> None:
        """Credit the destination bucket with lots held in transit from the basis transfer OUT."""
        transit = pending.transit_bucket
        if pending.destination in self.blocked_buckets:
            self.lots.drop_bucket(transit)
            return

        if pending.reward > ZERO:
            self._withdraw_with_reward(
                event, transit, pending.destination, pending.reward, is_stale,
                out_event_id=pending.out_event_id,
            )
            self.lots.drop_bucket(transit)
            return

        _moved, lot_ids, basis = self.move_lots(
            event=event,
            source=transit,
            destination=pending.destination,
            move_amount=pending.move_amount,
            dest_amount=event.amount,
            received=event,
        )
        self.lots.drop_bucket(transit)
        self.claims.receive(event, pending.destination)
        if is_stale:
            self.add_row(
                event=event,
                bucket=pending.destination,
                direction=CostBasisDirection.RECEIVE,
                lot_created_id=','.join(lot_ids),
                basis_per_unit=basis / event.amount,
                basis_source=BasisSource.TRANSFER_IN,
                basis_dependency_event_ids=(pending.out_event_id,),
            )

    @property
    def has_pending_pair(self) -> bool:
        """Whether the last applied event left state for an event after it.

        That state is what pairs the two sides of a swap, a basis transfer, an ignored
        swap/basis-transfer group, or an IN leg of a match waiting for its OUT leg.
        """
        return (
            len(self._swap_basis) != 0 or
            len(self._swap_proceeds) != 0 or
            len(self._pending_basis_transfers) != 0 or
            len(self._pool_transfers) != 0 or
            len(self._waiting_profit) != 0 or
            len(self._claimed_pair_ids) != 0 or
            len(self._skipped_event_ids) != 0 or
            self.matched_transfers.has_pending
        )

    def progress_limit(self, through: TimestampMS) -> TimestampMS:
        """Keep unresolved transfer legs and conditional Canadian loss windows stale."""
        if self.canada is not None:
            through = self.canada.limit_progress(through, self.from_ts or TimestampMS(0))
        if (deferred := self.matched_transfers.earliest_deferred_ts) is not None:
            return min(through, deferred)
        return through

    def _should_skip_ignored_group(
            self,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry,
            treatment: TxAccountingTreatment,
            swap_fee_events: Sequence[HistoryBaseEntry],
    ) -> bool:
        """Skip the whole swap or basis-transfer group when any leg uses an ignored asset."""
        if len(self.ignored_asset_ids) == 0:
            return False

        assert next_event.identifier is not None
        if (
            next_event.identifier in self._claimed_pair_ids or
            next_event.identifier in self._swap_basis or
            next_event.identifier in self._pending_basis_transfers
        ):
            return False

        is_swap = treatment != TxAccountingTreatment.BASIS_TRANSFER
        if is_swap and any(
            fee.identifier in self._claimed_pair_ids or fee.identifier in self._swap_proceeds
            for fee in swap_fee_events
        ):
            return False

        if not (
            event.asset.identifier in self.ignored_asset_ids or
            next_event.asset.identifier in self.ignored_asset_ids or
            (
                is_swap and
                any(fee.asset.identifier in self.ignored_asset_ids for fee in swap_fee_events)
            )
        ):
            return False

        self._skipped_event_ids.add(next_event.identifier)
        if is_swap:
            for fee in swap_fee_events:
                assert fee.identifier is not None
                self._skipped_event_ids.add(fee.identifier)
        return True

    def serialize_checkpoint(self, events_since_interval: int = 0) -> str:
        """The state of the pass that a later pass can resume from, see `restore_checkpoint`.

        Only valid between events with no pending pair, as the pairing state is not included.
        `events_since_interval` is 0 for a permanent interval checkpoint and positive for a
        terminal checkpoint that later incremental passes replace until the interval is reached.
        """
        with localcontext(prec=_POOL_RATE_PRECISION):
            next_order, buckets = self.lots.serialize_state()
            section104 = (
                self.lots.section104.serialize_state() if isinstance(self.lots, UKInventory)
                else None
            )
        return json.dumps({
            'method': self.method,
            **({
                'uk_section104': section104,
                'uk_reserved': {key: str(value.num) for key, value in self.uk.reserved.items()},
                'uk_pending_pools': self.uk.gaps.checkpoint(),
            } if self.uk is not None else {}),
            'wallet_based_cost_tracking': self.settings.wallet_based_cost_tracking,
            **self.claims.checkpoint(),
            'principal': [[key, str(value)] for key, value in self.borrowing.principal.items()],
            'next_order': next_order,
            'buckets': [[list(bucket), state] for bucket, state in buckets],
            'acb_receipts': list(self.acb_receipts.items()),
            'acb_resets': list(self.acb_resets),
            'inherited_receipts': list(self.inherited_receipts.items()),
            'prefork_btc_lots': [
                (bucket, {key: str(amount) for key, amount in amounts.items()})
                for bucket, amounts in self.prefork_btc_lots.items()
            ],
            'blocked_buckets': [list(bucket) for bucket in self.blocked_buckets],
            'invalid_amount_event_ids': list(self.invalid_amount_event_ids),
            'events_since_interval': events_since_interval,
            **(self.france.checkpoint() if self.france is not None else {}),
            **({'canada': self.canada.serialize_state()} if self.canada is not None else {}),
            **self.eth2.serialize_state(),
        }, separators=(',', ':'))

    def restore_checkpoint(self, serialized: str) -> int | None:
        """Continue from a state written by `serialize_checkpoint`.

        Returns the checkpoint's `events_since_interval` count, or None without changing the
        pass if the method or wallet setting differs.
        Raises DeserializationError if the state cannot resume the calculation.
        """
        if (
            (state := json.loads(serialized))['method'] != self.method or
            state.get('wallet_based_cost_tracking', True) !=
            self.settings.wallet_based_cost_tracking
        ):
            return None

        if self.france is not None:
            self.france.restore(state)
        self.lots.restore_state(
            next_order=state['next_order'],
            buckets=[(Bucket(*bucket), lots) for bucket, lots in state['buckets']],
        )
        if isinstance(self.lots, UKInventory):
            next_order, section104 = state['uk_section104']
            self.lots.section104.restore_state(
                next_order=next_order,
                buckets=[(Bucket(*bucket), lots) for bucket, lots in section104],
            )
        if self.uk is not None:
            self.uk.reserved = {
                int(key): FVal(value) for key, value in state['uk_reserved'].items()
            }
            self.uk.gaps.restore(state['uk_pending_pools'])
        self.acb_resets = set(starmap(Bucket, state.get('acb_resets', ())))
        self._extrafi_reserves.clear()
        for bucket in self.lots.buckets():
            if bucket.protocol is not None and bucket.protocol.startswith(_EXTRAFI_RESERVE_PREFIX):
                self._extrafi_reserves[bucket._replace(protocol=CPT_EXTRAFI)].add(bucket)
        self.acb_receipts = {Bucket(*k): v for k, v in state.get('acb_receipts', ())}
        self.inherited_receipts = {Bucket(*k): v for k, v in state.get('inherited_receipts', ())}
        self.prefork_btc_lots = {
            Bucket(*bucket): {key: FVal(amount) for key, amount in amounts.items()}
            for bucket, amounts in state.get('prefork_btc_lots', ())
        }
        self.blocked_buckets = set(starmap(Bucket, state['blocked_buckets']))
        self.invalid_amount_event_ids = set(state['invalid_amount_event_ids'])
        self.claims.restore(state)
        self.borrowing.principal = {
            Loan(*key): FVal(value) for key, value in state.get('principal', ())
        }
        if self.canada is not None:
            self.canada.restore_state(state['canada'])
        self.eth2.restore_state(state)
        return int(state.get('events_since_interval', 0))

    def apply(
            self,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry | None,
            treat_eth2_as_eth: bool,
            swap_fee_events: Sequence[HistoryBaseEntry] = (),
            *,
            lot_order: int | None = None,
    ) -> None:
        """Apply the event to the lots of the buckets it affects.

        A pool operation, swap or matched transfer may span later events. May raise
        NoPriceForGivenTimestamp or RemoteError if the price oracles are rate limited or fail
        transiently.
        """
        with self.with_lot_order(lot_order):
            if event.identifier is None:
                return

            precomputed: tuple[
                Sequence[tuple[Bucket, EventDirection]],
                BaseEventSettings | None,
                TxAccountingTreatment | None,
            ] | None = None
            if (paired := self.prepared.wrapped_pairs.get(event.identifier)) is not None or (
                self.matched_transfers.has_deferred_state and
                not self.is_event_suppressed(event.identifier)
            ):
                bucket_directions = self._event_buckets(event, treat_eth2_as_eth)
                if paired is not None:
                    next_event = paired
                rule = self.rules.get(event)
                if paired is not None and (rule is None or rule.accounting_treatment is None):
                    rule = self.rules.get(paired)
                next_buckets = (
                    () if next_event is None
                    else self._event_buckets(next_event, treat_eth2_as_eth)
                )
                treatment = pair_treatment(
                    event=event,
                    next_event=next_event,
                    rule=rule,
                    bucket_directions=bucket_directions,
                    next_buckets=next_buckets,
                    fiat_asset_ids=self.prepared.fiat_asset_ids,
                )
                if (
                    paired is not None and self.france is not None and
                    (rule is None or rule.accounting_treatment is None)
                ):
                    # A verified non-taxable pair can omit the treatment on either leg.
                    treatment = TxAccountingTreatment.BASIS_TRANSFER
                if self.matched_transfers.maybe_defer_event(
                    event=event,
                    next_event=next_event,
                    treat_eth2_as_eth=treat_eth2_as_eth,
                    swap_fee_events=swap_fee_events,
                    bucket_directions=bucket_directions,
                    next_buckets=next_buckets,
                    treatment=treatment,
                ):
                    return
                precomputed = (bucket_directions, rule, treatment)

            self._apply(
                event=event,
                next_event=next_event,
                treat_eth2_as_eth=treat_eth2_as_eth,
                swap_fee_events=swap_fee_events,
                precomputed=precomputed,
            )
            if self.france is not None:
                self.france.taxed_returns.discard(event.identifier)
                if self.france.retained:
                    self.france.replay(event.identifier)
            if self.canada is not None:
                self.canada.replay_receipt(event)
            self._swap_basis.pop(event.identifier, None)  # left by a side that was not applied
            self._swap_proceeds.pop(event.identifier, None)
            if (leftover := self._pending_basis_transfers.pop(event.identifier, None)) is not None:
                self.lots.drop_bucket(leftover.transit_bucket)
            self._claimed_pair_ids.discard(event.identifier)
            self.claims.interest.pop(event.identifier, None)
            if event.identifier in self._pending_exits:
                self._pending_exits.remove(event.identifier)
                for adjustment in self._waiting_profit.pop(event.identifier, []):
                    self._apply_pool_profit(adjustment)
            self.matched_transfers.on_event_applied(
                event=event,
                treat_eth2_as_eth=treat_eth2_as_eth,
            )

    def _ignore_staking_receipt(self, event: HistoryBaseEntry) -> bool:
        """Keep untracked and deferred staking receipts out of both lots and future holdings."""
        return (
            isinstance(event, EthBlockEvent | EthWithdrawalEvent) and
            self.tracked_eth_accounts is not None and
            event.location_label not in self.tracked_eth_accounts and
            event.identifier not in self.prepared.eigenpods.withdrawals
        ) or (
            self.settings.eth_staking_taxable_after_withdrawal_enabled and
            event.location == LOCATION_KRAKEN and
            event.asset == A_ETH2 and
            event.event_type == HistoryEventType.STAKING and
            event.event_subtype == HistoryEventSubType.REWARD and
            ts_ms_to_sec(event.timestamp) < SHAPPELA_TIMESTAMP
        )

    def _apply(
            self,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry | None,
            treat_eth2_as_eth: bool,
            swap_fee_events: Sequence[HistoryBaseEntry] = (),
            *,
            precomputed: tuple[
                Sequence[tuple[Bucket, EventDirection]],
                BaseEventSettings | None,
                TxAccountingTreatment | None,
            ] | None = None,
    ) -> None:
        if event.identifier is None:
            return

        is_stale = self.from_ts is None or event.timestamp >= self.from_ts
        if is_generated_lp_profit_event(event):
            if is_stale and event.asset.identifier not in self.ignored_asset_ids:
                self._apply_pool_profit(event)
            return
        if isinstance(self.lots, UKInventory) and self.lots.matching.gaps.additions:
            self.lots.matching.gaps.activate(event.identifier)
        if event.identifier in self.prepared.skipped_trade_ids:
            return
        if (trade := self.prepared.multi_trades.get(event.identifier)) is not None:
            self._start_multi_trade(trade, is_stale)
        if (operation := self.prepared.pool_operations.get(event.identifier)) is not None:
            self._start_pool_operation(operation, is_stale)
        if (transfer := self._pool_transfers.pop(event.identifier, None)) is not None:
            self._apply_pool_transfer(transfer, event, is_stale)
            return

        if event.identifier in self.prepared.unresolved_wrapped or (
            self.canada is not None and event.identifier in self.canada.suppressed
        ):
            return

        if event.identifier in self._skipped_event_ids:
            self._skipped_event_ids.remove(event.identifier)
            return

        if (
            event.asset.identifier not in self.ignored_asset_ids and
            self.eth2.handle_informational_event(event, is_stale=is_stale)
        ):
            return

        if event.amount == ZERO or is_protocol_liquidation_debt_settlement(event):
            return

        if (
            (self.france is not None or self.uk is not None) and isinstance(event, EvmEvent) and
            event.event_subtype in (
                HistoryEventSubType.RECEIVE_WRAPPED, HistoryEventSubType.RETURN_WRAPPED,
            ) and _debt_token(event) is not None
        ):
            # These tokens track a liability. Only the borrowed assets enter the portfolio.
            return

        if (
            pending_transfer := self._pending_basis_transfers.pop(event.identifier, None)
        ) is not None:
            self._complete_basis_transfer_in(
                event=event,
                pending=pending_transfer,
                is_stale=is_stale,
            )
            return

        timestamp = ts_ms_to_sec(event.timestamp)
        if precomputed is not None:
            bucket_directions, rule, treatment = precomputed
        else:
            bucket_directions = self._event_buckets(event, treat_eth2_as_eth)
            rule = self.rules.get(event)
            next_buckets = (
                () if next_event is None else self._event_buckets(next_event, treat_eth2_as_eth)
            )
            treatment = pair_treatment(
                event=event,
                next_event=next_event,
                rule=rule,
                bucket_directions=bucket_directions,
                next_buckets=next_buckets,
                fiat_asset_ids=self.prepared.fiat_asset_ids,
            )
        if treatment is not None:
            assert next_event is not None
            standalone = self.prepared.confirmed_standalone_ids
            if event.identifier in standalone or (
                next_event.identifier is not None and next_event.identifier in standalone
            ):
                treatment = None
            elif self._should_skip_ignored_group(
                event=event,
                next_event=next_event,
                treatment=treatment,
                swap_fee_events=swap_fee_events,
            ):
                return

        if event.asset.identifier in self.ignored_asset_ids:
            return

        if event.amount < ZERO:
            for bucket, _direction in bucket_directions:
                if bucket not in self.blocked_buckets:
                    self.blocked_buckets.add(bucket)
                    self.invalid_amount_event_ids.add(event.identifier)
                    self.record_issue(
                        kind=IssueKind.INVALID_EVENT_AMOUNT,
                        bucket=bucket,
                        event_identifier=event.identifier,
                        ts_start=event.timestamp,
                        payload={
                            'event_identifier': event.identifier,
                            'amount': str(event.amount),
                        },
                        emit=is_stale,
                    )
            if (
                isinstance(event, EthDepositEvent | EthWithdrawalEvent) and
                event.validator_index != UNKNOWN_VALIDATOR_INDEX
            ):
                self.blocked_buckets.add(validator_eth2_bucket(event.validator_index))
            return

        shared = self.prepared.prefork_transfers.get(event.identifier)
        if self.prefork_btc_lots and timestamp < BTC_BCH_FORK_TS:
            # Commit purchases before the debit so BCH can use replacement lots even
            # when the surviving event was decoded on the other chain.
            if shared is not None:
                for leg in shared.outgoing:
                    self._sync_active_bitcoin_pool(leg.bucket)
            elif event.asset == A_BTC:
                for bucket, direction in bucket_directions:
                    if direction == EventDirection.OUT:
                        self._sync_active_bitcoin_pool(bucket)

        if treatment is not None:
            assert next_event is not None and next_event.identifier is not None
            defer_swap = (
                self.france is not None and
                not self._is_fiat(event.asset) and not self._is_fiat(next_event.asset)
            )
            if treatment == TxAccountingTreatment.BASIS_TRANSFER or defer_swap:
                if self._maybe_transfer_basis(
                    event=event,
                    in_event=next_event,
                    out_buckets=bucket_directions,
                    is_stale=is_stale,
                    treat_eth2_as_eth=treat_eth2_as_eth,
                ):
                    if defer_swap:
                        for fee in swap_fee_events:
                            fee_id = _leg_id(fee)
                            self._claimed_pair_ids.add(fee_id)
                            self._swap_proceeds[fee_id] = _SwapSpend(
                                None, False, False, event.identifier,
                            )
                    return
            else:
                assert rule is not None
                self._claimed_pair_ids.add(next_event.identifier)
                for fee in swap_fee_events:
                    assert fee.identifier is not None
                    self._claimed_pair_ids.add(fee.identifier)
                if (
                    self.from_ts is None or
                    next_event.timestamp >= self.from_ts or
                    any(fee.timestamp >= self.from_ts for fee in swap_fee_events)
                ):
                    self._price_swap(
                        out_event=event,
                        in_event=next_event,
                        fee_events=swap_fee_events,
                        timestamp=timestamp,
                        is_taxable=rule.taxable,
                        treat_eth2_as_eth=treat_eth2_as_eth,
                    )

        if self._is_fiat(event.asset):
            self._apply_fiat_event(
                event=event,
                timestamp=timestamp,
                is_stale=is_stale,
                rule=rule,
            )
            return

        if len(bucket_directions) == 0:
            return

        if shared is not None:
            if all(
                leg.bucket not in self.blocked_buckets
                for leg in (*shared.outgoing, *shared.incoming)
            ):
                self._transfer_shared_bitcoin(shared, is_stale)
            return

        if len(bucket_directions) == 1:
            bucket, direction = bucket_directions[0]
            if (
                is_stale and self.france is not None and
                event.identifier in self.france.conflicting_receipts
            ):
                self.record_missing_cost_basis(event, bucket, event.amount, ZERO)
            if (match := self.matched_transfers.get_match(event.identifier)) is not None:
                if direction == EventDirection.OUT:
                    self.matched_transfers.apply_out(
                        event=event,
                        source=bucket,
                        match=match,
                        timestamp=timestamp,
                        is_stale=is_stale,
                        rule=rule,
                        treat_eth2_as_eth=treat_eth2_as_eth,
                    )
                else:
                    if (
                        self.uk_plan is not None and not match.is_cross_asset and
                        event.amount < match.move_amount_for_in(event.identifier)
                    ):
                        self.uk_plan.scaled_receipts.add(event.identifier)
                    self.matched_transfers.apply_in(
                        event=event,
                        destination=bucket,
                        match=match,
                        timestamp=timestamp,
                        is_stale=is_stale,
                        rule=rule,
                    )
                return

            if bucket in self.blocked_buckets:
                return

            if (
                isinstance(event, EvmEvent) and event.location_label and
                event.identifier not in self._claimed_pair_ids and
                event.counterparty in BALANCE_ACCRUING_PROTOCOLS and
                self._transfer_claim(event, bucket, is_stale)
            ):
                return

            if direction == EventDirection.IN:
                if self._ignore_staking_receipt(event):
                    return

                if isinstance(event, EthWithdrawalEvent):
                    self.eth2.apply_withdrawal(
                        event=event,
                        wallet_bucket=bucket,
                        timestamp=timestamp,
                        is_stale=is_stale,
                        rule=rule,
                    )
                else:
                    self.borrowing.apply(event)
                    self.receive(event, bucket, timestamp, is_stale, rule)
            else:
                if is_stream(event) and (event.extra_data or {}).get('provisional'):
                    rule = None
                self.spend(event, bucket, timestamp, is_stale, rule)
            return

        source = next((b for b, d in bucket_directions if d == EventDirection.OUT), None)
        destination = next((b for b, d in bucket_directions if d == EventDirection.IN), None)
        if (
            isinstance(event, EthDepositEvent) and
            event.validator_index != UNKNOWN_VALIDATOR_INDEX and
            source is not None and
            destination is not None
        ):
            self.eth2.apply_deposit(
                event=event,
                source=source,
                destination=destination,
                is_stale=is_stale,
            )
            return

        if (
            source is not None and
            destination is not None and
            source != destination and
            source not in self.blocked_buckets and
            destination not in self.blocked_buckets
        ):
            if (move := self.prepared.eigenpods.moves.get(event.identifier)) is not None:
                self._move_eigenpod_lots(event, move, source, destination, is_stale)
            elif (
                source.protocol == CPT_THEGRAPH and
                event.event_type == HistoryEventType.INFORMATIONAL and
                not self.lots.has_bucket(source)
            ):
                # A vesting contract's untracked principal arrives with unknown basis.
                self._deposit_moved_lots(destination, [], event.amount, event.amount, event)
                if is_stale:
                    self.add_row(
                        event=event,
                        bucket=destination,
                        direction=CostBasisDirection.RECEIVE,
                        lot_created_id=str(event.identifier),
                        basis_per_unit=ZERO,
                        basis_source=BasisSource.TRANSFER_IN,
                    )
            elif source.protocol in STAKING_REWARD_PROTOCOLS and self.lots.has_bucket(source):
                principal = self.lots.amount_remaining(source)
                if (reward := staking_reward(
                    event, source, principal, self.settings.negative_balance_dust_threshold,
                    self.prepared.harvest_principals,
                )) > ZERO:
                    self._withdraw_with_reward(event, source, destination, reward, is_stale)
                elif principal > event.amount and is_harvest_exit(event, source):
                    self.transfer(
                        event, source, destination, is_stale,
                        in_event=event, transfer_amount=principal,
                    )
                else:
                    self.transfer(event, source, destination, is_stale)
            elif (
                CPT_EXTRAFI in (source.protocol, destination.protocol) and
                (reserve := ExtrafiReserve.from_event(event)) is not None
            ):
                # Keep the protocol and wallet on the public rows. Only the internal
                # inventory has a pool per lending reserve, as with validator deposits.
                internal = Bucket(
                    reserve.location, reserve.account,
                    f'{_EXTRAFI_RESERVE_PREFIX}{reserve.reserve_index}', reserve.wrapped_asset,
                )
                if source.protocol == CPT_EXTRAFI:
                    self.transfer(event, internal, destination, is_stale, row_source=source)
                else:
                    self._extrafi_reserves[destination].add(internal)
                    self.transfer(event, source, internal, is_stale, row_destination=destination)
                    assert event.identifier is not None
                    self.lots.add_acb_sources(internal, (event.identifier,))
            else:
                self.transfer(event, source, destination, is_stale)


def _write_rows(
        write_cursor: DBCursor,
        rows: list[CostBasisRow],
        from_ts: TimestampMS | None,
        first_batch_written: bool,
        match_snapshot: str | None,
        collections_revision: str | None,
) -> None:
    """Write a batch of rows, dropping the rows that are being replaced on the first write.

    The delete is what keeps a pass idempotent. The unique constraint of the table can not,
    since SQLite treats the NULL location labels and protocols of two rows as distinct. The
    checkpoints after `from_ts` hold lots that the stale events may change, and go with them.
    The asset movement matches and global asset collection revision the rewritten rows are
    computed with replace the stored ones along with them.
    """
    if not first_batch_written:
        if from_ts is None:
            write_cursor.execute('DELETE FROM event_cost_basis')
            write_cursor.execute('DELETE FROM cost_basis_checkpoints')
        else:
            write_cursor.execute(
                'DELETE FROM event_cost_basis WHERE timestamp >= ? OR event_identifier IN '
                '(SELECT identifier FROM history_events WHERE timestamp >= ?)',
                (from_ts, from_ts),
            )
            write_cursor.execute(
                'DELETE FROM cost_basis_checkpoints WHERE timestamp > ?',
                (from_ts,),
            )
        stale_floor = 0 if from_ts is None else from_ts
        write_cursor.execute(
            'INSERT INTO key_value_cache(name, value) VALUES (?, ?) '
            'ON CONFLICT(name) DO UPDATE SET value = excluded.value '
            'WHERE CAST(key_value_cache.value AS INTEGER) > CAST(excluded.value AS INTEGER)',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value, str(stale_floor)),
        )
        if match_snapshot is not None:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                (DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT.value, match_snapshot),
            )
        if collections_revision is not None:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                (DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION.value, collections_revision),
            )

    write_event_rows(
        write_cursor,
        'INSERT OR REPLACE INTO event_cost_basis(event_identifier, location, location_label, '
        'protocol, asset, timestamp, sequence_index, direction, lot_created_id, basis_per_unit, '
        'basis_source, lots_consumed_json, proceeds, realized_pnl, taxfree_pnl, basis_removed, '
        'post_spend_basis_remaining, is_taxable, method) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        rows,
    )


def _write_checkpoint(
        write_cursor: DBCursor,
        cost_basis_pass: _CostBasisPass,
        timestamp: TimestampMS,
        events_since_interval: int = 0,
        replace_timestamp: TimestampMS | None = None,
) -> None:
    """Store the lots of the pass as they are after all events before `timestamp`."""
    # Ignored forks have no inheritance step. Keep their inputs only while this
    # checkpoint could still be used to replay the fork after unignoring the child.
    for bucket in tuple(cost_basis_pass.acb_receipts):
        if cost_basis_pass.acb_forks[bucket.asset] < timestamp:
            del cost_basis_pass.acb_receipts[bucket]

    if replace_timestamp is not None and replace_timestamp != timestamp:
        write_cursor.execute(
            'DELETE FROM cost_basis_checkpoints WHERE timestamp = ?',
            (replace_timestamp,),
        )
    write_cursor.execute(
        'INSERT OR REPLACE INTO cost_basis_checkpoints(timestamp, state) VALUES (?, ?)',
        (timestamp, cost_basis_pass.serialize_checkpoint(events_since_interval)),
    )


def _checkpoint_ts(
        cost_basis_pass: _CostBasisPass,
        max_seen_ts: TimestampMS,
        next_min_ts: TimestampMS | None,
        events_since_checkpoint: int,
) -> TimestampMS | None:
    """The timestamp to checkpoint the lots at after the event, or None if not here.

    A checkpoint holds all events strictly before its timestamp, so it can only be taken at a
    strict chronological cut where every remaining event (accounting for clock-skewed matched
    pairs) has timestamp > `max_seen_ts` and no pair of events is halfway applied.
    """
    if (
        events_since_checkpoint < COST_BASIS_CHECKPOINT_INTERVAL or
        next_min_ts is None or
        next_min_ts <= max_seen_ts or
        cost_basis_pass.has_pending_pair or
        (cost_basis_pass.uk is not None and uk_day(next_min_ts) == uk_day(max_seen_ts))
    ):
        return None

    return next_min_ts


def _record_progress(
        write_cursor: DBCursor,
        processed_ts: TimestampMS,
        modification_ts_at_start: str | None,
) -> None:
    """Record that the pass wrote the rows of all events before `processed_ts`.

    It is written along with those rows, so that they can be read while the pass goes on. The
    modification marker the pass started with is kept with it, since a change to the events or
    the settings after that may make the rows outdated.
    """
    write_cursor.executemany(
        'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
        [
            (DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS.value, str(processed_ts)),
            (DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS.value, modification_ts_at_start or '0'),
        ],
    )


def _write_cost_basis_issues(
        database: DBHandler,
        cost_basis_pass: _CostBasisPass,
) -> None:
    """Flush all pending data issues collected by `cost_basis_pass` and clear its buffer."""
    if len(cost_basis_pass.pending_issues) == 0:
        return

    issues_manager = cost_basis_pass.issues_manager or DataIssuesManager(database)
    for pending in cost_basis_pass.pending_issues:
        issues_manager.write_issue(
            kind=pending.kind,
            location=pending.bucket.location,
            location_label=pending.bucket.location_label,
            protocol=pending.bucket.protocol,
            asset=pending.bucket.asset,
            payload=pending.payload,
            ts_start=pending.ts_start,
            ts_end=pending.ts_end,
        )
        if pending.kind == IssueKind.INVALID_EVENT_AMOUNT:
            log.warning(
                'Invalid event amount %s for %s at event %s. Skipping %s for cost basis.',
                pending.payload.get('amount'),
                pending.bucket.asset,
                pending.payload.get('event_identifier'),
                pending.bucket,
            )
    cost_basis_pass.pending_issues = []


def _resolve_cost_basis_issues(
        database: DBHandler,
        cost_basis_pass: _CostBasisPass,
        from_ts: TimestampMS | None,
        to_ts: TimestampMS | None = None,
) -> None:
    """Resolve unseen cost-basis data issues in the committed `[from_ts, to_ts)` window."""
    issues_manager = cost_basis_pass.issues_manager or DataIssuesManager(database)
    for kind, active_keys in cost_basis_pass.issue_keys.items():
        issues_manager.resolve_event_issues_except(
            kind=kind,
            still_active_keys=active_keys,
            from_ts=from_ts,
            to_ts=to_ts,
        )

    if to_ts is None:
        issues_manager.resolve_event_issues_except(
            kind=IssueKind.INVALID_EVENT_AMOUNT,
            still_active_ids=cost_basis_pass.invalid_amount_event_ids,
        )


def _load_standalone_swap_resolutions(cursor: DBCursor) -> _StandaloneSwapResolutions:
    """Return confirmed `dismiss_as_standalone` `INCOMPLETE_SWAP` fingerprints by natural key."""
    resolutions: _StandaloneSwapResolutions = {}
    for (
        location,
        location_label,
        protocol,
        asset,
        event_identifier,
        ts_start,
        ts_end,
        payload_json,
    ) in cursor.execute(
        'SELECT location, location_label, protocol, asset, event_identifier, '
        'ts_start, ts_end, payload_json FROM data_issues '
        'WHERE kind = ? AND state = ? AND event_identifier IS NOT NULL '
        "AND json_extract(payload_json, '$.resolution.manual') = 1 "
        "AND json_extract(payload_json, '$.resolution.disposition') = ?",
        (IssueKind.INCOMPLETE_SWAP.value, IssueState.RESOLVED.value, 'dismiss_as_standalone'),
    ):
        payload = dict(json.loads(payload_json))
        payload.pop('resolution', None)
        resolutions[event_issue_key(
            location=location,
            location_label=location_label,
            protocol=protocol,
            asset=asset,
            event_identifier=event_identifier,
        )] = (ts_start, ts_end, payload)
    return resolutions


def _matches_standalone_swap_resolution(
        candidate: _IncompleteSwapCandidate,
        standalone_resolutions: _StandaloneSwapResolutions,
) -> bool:
    """Whether `candidate` still matches an unchanged confirmed `dismiss_as_standalone` issue."""
    anchor_bucket, ts_start, ts_end, payload = candidate
    key = _bucket_issue_key(anchor_bucket, payload['event_identifier'])
    return standalone_resolutions.get(key) == (ts_start, ts_end, dict(payload))


def _debt_token(event: EvmEvent) -> EvmToken | None:
    if event.counterparty not in LIABILITY_PROTOCOLS:
        return None

    try:
        debt = event.asset.resolve_to_evm_token()
    except (UnknownAsset, WrongAssetType):
        return None

    return debt if is_liability_token(event.counterparty, debt.symbol) else None


def _debt_repayment_burn_ids(group_events: Sequence[HistoryBaseEntry]) -> set[int]:
    """Match one debt burn per repayment. Accrued interest can make the amounts differ."""
    repayments = [
        event for event in group_events
        if (
            event.event_subtype == HistoryEventSubType.PAYBACK_DEBT and
            event.event_type == HistoryEventType.SPEND and
            event.amount > ZERO and
            isinstance(event, EvmEvent) and
            event.counterparty in LIABILITY_PROTOCOLS and
            event.location_label is not None
        )
    ]
    matched: set[int] = set()
    for burn in group_events:
        if not repayments:
            break
        if (
            burn.event_subtype != HistoryEventSubType.RETURN_WRAPPED or
            burn.event_type != HistoryEventType.SPEND or
            burn.amount <= ZERO or burn.identifier is None or
            not isinstance(burn, EvmEvent) or
            (debt := _debt_token(burn)) is None
        ):
            continue

        for idx, payment in enumerate(repayments):
            if (
                payment.location_label == burn.location_label and
                payment.counterparty == burn.counterparty and
                is_debt_underlying(debt, payment.asset)
            ):
                matched.add(burn.identifier)
                repayments.pop(idx)
                break

    return matched


def _is_swap_leg_event(event: HistoryBaseEntry, rules: _Rules) -> bool:
    """Whether an event is a swap leg (either ruled `SWAP` or a `TRADE`/`MULTI_TRADE` leg)."""
    if (
        (rule := rules.get(event)) is not None and
        rule.accounting_treatment == TxAccountingTreatment.SWAP
    ):
        return True
    return (
        event.event_type in {HistoryEventType.TRADE, HistoryEventType.MULTI_TRADE} and
        (spend_rule := rules.get_for_fields(
            event_identifier=None,
            event_type=event.event_type,
            event_subtype=HistoryEventSubType.SPEND,
            counterparty=None,
        )) is not None and
        spend_rule.accounting_treatment == TxAccountingTreatment.SWAP
    )


def _partition_group_slices(
        group_events: Sequence[HistoryBaseEntry],
        rules: _Rules,
        ignored_asset_ids: set[str],
        treat_eth2_as_eth: bool,
        *,
        standalone_ids: set[int],
        paired_receipts: Mapping[int, int] | None = None,
        swapped_asset_ids: Mapping[str, str] | None = None,
        fiat_asset_ids: Mapping[str, bool] | None = None,
        bucket_cache: EventBucketsCache | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
) -> tuple[
    list[list[HistoryBaseEntry]],
    list[list[HistoryBaseEntry]],
    list[HistoryBaseEntry],
    list[HistoryBaseEntry],
]:
    """Partition events sharing `group_identifier` into swap slices, basis-transfer slices,
    an unpaired swap slice (if any), and remaining unrelated events (such as EVM gas fees).
    """
    swap_slices: list[list[HistoryBaseEntry]] = []
    basis_transfer_slices: list[list[HistoryBaseEntry]] = []
    claimed_indices: set[int] = set()
    total = len(group_events)
    pair_lookup = (
        IgnoredAwarePairLookup(
            events=group_events,
            paired_receipts=paired_receipts,
            ignored_asset_ids=ignored_asset_ids,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=swapped_asset_ids,
            fiat_asset_ids=fiat_asset_ids,
            bucket_cache=bucket_cache,
            single_exchange_labels=single_exchange_labels,
        )
        if total > 1 else None
    )
    idx = 0
    while idx < total:
        if idx in claimed_indices:
            idx += 1
            continue
        event = group_events[idx]
        if event.amount <= ZERO or event.identifier in standalone_ids:
            idx += 1
            continue
        rule = rules.get(event)
        if (
            rule is not None and
            rule.accounting_treatment in {
                TxAccountingTreatment.SWAP,
                TxAccountingTreatment.BASIS_TRANSFER,
            }
        ):
            lookahead = resolve_pair_lookahead(
                reserved_ids=standalone_ids,
                events=group_events,
                idx=idx,
                rules=rules,
                treat_eth2_as_eth=treat_eth2_as_eth,
                pair_lookup=pair_lookup,
                swapped_asset_ids=swapped_asset_ids,
                fiat_asset_ids=fiat_asset_ids,
                bucket_cache=bucket_cache,
                single_exchange_labels=single_exchange_labels,
            )
            next_idx = lookahead.pair_idx
            next_ev = lookahead.pair_event
            if next_ev is not None and next_idx not in claimed_indices:
                treatment = pair_treatment(
                    event=event,
                    next_event=next_ev,
                    rule=rule,
                    bucket_directions=event_buckets(
                        event,
                        treat_eth2_as_eth,
                        swapped_asset_ids=swapped_asset_ids,
                        fiat_asset_ids=fiat_asset_ids,
                        bucket_cache=bucket_cache,
                        single_exchange_labels=single_exchange_labels,
                    ),
                    next_buckets=event_buckets(
                        next_ev,
                        treat_eth2_as_eth,
                        swapped_asset_ids=swapped_asset_ids,
                        fiat_asset_ids=fiat_asset_ids,
                        bucket_cache=bucket_cache,
                        single_exchange_labels=single_exchange_labels,
                    ),
                    fiat_asset_ids=fiat_asset_ids,
                )
                if treatment == TxAccountingTreatment.BASIS_TRANSFER:
                    basis_transfer_slices.append([event, next_ev])
                    claimed_indices.update((idx, next_idx))
                    idx += 1
                    continue
                if treatment == TxAccountingTreatment.SWAP:
                    slice_events = [event, next_ev, *lookahead.swap_fee_events]
                    claimed_indices.update((idx, next_idx))
                    # Lookahead returns the same objects in group order, skipping approvals
                    # and unrelated ignored events. Stop at this swap's last fee.
                    fee_idx = next_idx
                    for fee in lookahead.swap_fee_events:
                        fee_idx += 1
                        while group_events[fee_idx] is not fee:
                            fee_idx += 1
                        claimed_indices.add(fee_idx)
                    swap_slices.append(slice_events)
                    idx += 1
                    continue
        idx += 1

    unpaired_swap_indices = [
        i for i, ev in enumerate(group_events)
        if (
            i not in claimed_indices and
            ev.amount > ZERO and
            ev.event_subtype != HistoryEventSubType.FEE and
            ev.identifier not in standalone_ids and
            _is_swap_leg_event(ev, rules)
        )
    ]
    unpaired_swap_slice: list[HistoryBaseEntry] = []
    if len(unpaired_swap_indices) > 0:
        unpaired_types = {group_events[i].event_type for i in unpaired_swap_indices}
        unpaired_fee_indices = [
            i for i, ev in enumerate(group_events)
            if (
                i not in claimed_indices and
                ev.amount > ZERO and
                ev.event_subtype == HistoryEventSubType.FEE and
                ev.identifier not in standalone_ids and
                ev.event_type in unpaired_types and
                getattr(ev, 'counterparty', None) != CPT_GAS
            )
        ]
        all_unpaired_indices = sorted((*unpaired_swap_indices, *unpaired_fee_indices))
        claimed_indices.update(all_unpaired_indices)
        unpaired_swap_slice = [group_events[i] for i in all_unpaired_indices]

    other_events = [ev for i, ev in enumerate(group_events) if i not in claimed_indices]
    return swap_slices, basis_transfer_slices, unpaired_swap_slice, other_events


def _handle_ignored_swap_slice(
        slice_events: Sequence[HistoryBaseEntry],
        ignored_asset_ids: set[str],
        standalone_resolutions: _StandaloneSwapResolutions,
        treat_eth2_as_eth: bool,
        cost_basis_pass: _CostBasisPass,
) -> bool:
    """Detect ignored-asset INCOMPLETE_SWAP issues; return True if any leg was ignored."""
    ignored_legs = [ev for ev in slice_events if ev.asset.identifier in ignored_asset_ids]
    if len(ignored_legs) == 0:
        return False

    active_legs = [ev for ev in slice_events if ev.asset.identifier not in ignored_asset_ids]
    if len(active_legs) == 0:
        return True

    candidate = _build_incomplete_swap_candidate(
        group_events=slice_events,
        present_legs=active_legs,
        reason='ignored_asset',
        excluded_assets=[ev.asset.identifier for ev in ignored_legs],
        treat_eth2_as_eth=treat_eth2_as_eth,
        prepared=cost_basis_pass.prepared,
    )
    slice_is_stale = (
        cost_basis_pass.from_ts is None or
        any(ev.timestamp >= cost_basis_pass.from_ts for ev in slice_events)
    )
    if slice_is_stale and candidate is not None:
        anchor_bucket, ts_start, ts_end, payload = candidate
        cost_basis_pass.record_issue(
            kind=IssueKind.INCOMPLETE_SWAP,
            bucket=anchor_bucket,
            event_identifier=payload['event_identifier'],
            ts_start=ts_start,
            ts_end=ts_end,
            payload=payload,
        )

    if (
        candidate is not None and
        _matches_standalone_swap_resolution(candidate, standalone_resolutions)
    ):
        cost_basis_pass.prepared.confirmed_standalone_ids.update(
            ev.identifier for ev in active_legs if ev.identifier is not None
        )
    return True


def _has_zero_amount_counterpart_leg(
        unpaired_swap_slice: Sequence[HistoryBaseEntry],
        other_events: Sequence[HistoryBaseEntry],
) -> bool:
    """Whether every non-fee leg in `unpaired_swap_slice` has a zero-amount opposite-direction
    counterpart leg of the same `event_type` in `other_events`."""
    non_fee_legs = [
        ev for ev in unpaired_swap_slice
        if ev.amount > ZERO and ev.event_subtype != HistoryEventSubType.FEE
    ]
    if len(non_fee_legs) == 0:
        return False

    zero_counterparts: set[tuple[HistoryEventType, EventDirection]] = set()
    for ev in other_events:
        if (
            ev.amount == ZERO and
            ev.event_subtype != HistoryEventSubType.FEE and
            (direction := ev.maybe_get_direction()) is not None
        ):
            zero_counterparts.add((ev.event_type, direction))

    if len(zero_counterparts) == 0:
        return False

    for leg in non_fee_legs:
        leg_dir = leg.maybe_get_direction()
        if leg_dir is None:
            return False
        opposite_dir = EventDirection.IN if leg_dir == EventDirection.OUT else EventDirection.OUT
        if (leg.event_type, opposite_dir) not in zero_counterparts:
            return False

    return True


def _is_standalone_non_swap_slice(
        unpaired_swap_slice: Sequence[HistoryBaseEntry],
) -> bool:
    """Whether `unpaired_swap_slice` consists solely of legitimately single-sided events
    that should not raise `INCOMPLETE_SWAP`, namely ENS v2 NameWrapper `MIGRATE/SPEND`
    migrations (`counterparty == CPT_ENS`).
    """
    non_fee_legs = [
        ev for ev in unpaired_swap_slice
        if ev.amount > ZERO and ev.event_subtype != HistoryEventSubType.FEE
    ]
    return len(non_fee_legs) > 0 and all(
        ev.event_type == HistoryEventType.MIGRATE and
        ev.event_subtype == HistoryEventSubType.SPEND and
        getattr(ev, 'counterparty', None) == CPT_ENS
        for ev in non_fee_legs
    )


def _detect_incomplete_swaps(
        events: list[HistoryBaseEntry],
        rules: _Rules,
        ignored_asset_ids: set[str],
        standalone_resolutions: _StandaloneSwapResolutions,
        treat_eth2_as_eth: bool,
        cost_basis_pass: _CostBasisPass,
        *,
        user_pool_addresses: UserPoolsInput | None = None,
        positions: Mapping[int, PositionChange] | None = None,
) -> None:
    """Reserve pool and redemption legs, record incomplete swaps and mark standalone IDs.

    Order adjacent matched redemptions and delay early receipt token mints for replay.
    """
    canada = cost_basis_pass.canada
    prepared = cost_basis_pass.prepared
    groups: dict[str, list[HistoryBaseEntry]] = {}
    wrapped_indices: list[int] = []
    for idx, ev in enumerate(events):
        groups.setdefault(ev.group_identifier, []).append(ev)
        if is_digixdao_refund(ev) and rules.has_specific_rule(ev):
            prepared.reserved_leg_ids.add(_leg_id(ev))
        if (
            ev.event_subtype in (
                HistoryEventSubType.RETURN_WRAPPED, HistoryEventSubType.RECEIVE_WRAPPED,
            ) and isinstance(ev, EvmEvent) and _debt_token(ev) is not None
        ):
            if canada is not None:
                canada.suppressed.add(_leg_id(ev))
            continue  # A liability marker cannot be paired as a share.
        if ev.event_subtype in (
            HistoryEventSubType.RETURN_WRAPPED, HistoryEventSubType.REDEEM_WRAPPED,
            HistoryEventSubType.DEPOSIT_FOR_WRAPPED, HistoryEventSubType.RECEIVE_WRAPPED,
        ):
            wrapped_indices.append(idx)

    confirmed_standalone_ids = prepared.confirmed_standalone_ids
    pool_legs = group_liquidity_pool_operations(
        events, ignored_asset_ids, user_pool_addresses or set(), positions,
    )
    for group_events in groups.values():
        if len(group_events) > 1:
            prepared.explicit_interest.update(explicit_interest_payments(group_events, rules))
            confirmed_standalone_ids.update(_debt_repayment_burn_ids(group_events))

    for idx, operation in pool_legs.items():
        if (
            operation.source == 'wrapped' and not operation.ignored_legs and
            is_one_to_one_wrapper(operation.protocol)
        ):
            # Match reserves and validate WETH payouts before assuming an LP exit.
            continue
        anchor = _leg_id(events[idx])
        if anchor in prepared.reserved_leg_ids or anchor in confirmed_standalone_ids:
            continue
        legs = operation.legs
        leg_ids = {_leg_id(leg) for leg in legs}
        if leg_ids & confirmed_standalone_ids:
            continue
        prepared.reserved_leg_ids.update(leg_ids)
        prepared.pool_operations[anchor] = operation
        if operation.is_complete:
            continue

        if operation.ignored_legs:
            if canada is not None:
                canada.excluded.update(leg_ids)
            if (
                operation.protocol or len(legs) > 2 or
                any(_is_swap_leg_event(leg, rules) for leg in legs)
            ):
                _handle_ignored_swap_slice(
                    slice_events=legs, ignored_asset_ids=ignored_asset_ids,
                    standalone_resolutions=standalone_resolutions,
                    treat_eth2_as_eth=treat_eth2_as_eth,
                    cost_basis_pass=cost_basis_pass,
                )
        elif (
            (cost_basis_pass.from_ts is None or
             events[idx].timestamp >= cost_basis_pass.from_ts) and
            (candidate := _build_incomplete_swap_candidate(
                group_events=legs, present_legs=legs, reason='missing_counterpart_leg',
                excluded_assets=[], treat_eth2_as_eth=treat_eth2_as_eth, prepared=prepared,
            )) is not None
        ):
            bucket, start, end, payload = candidate
            cost_basis_pass.record_issue(
                kind=IssueKind.INCOMPLETE_SWAP, bucket=bucket, ts_start=start, ts_end=end,
                event_identifier=payload['event_identifier'], payload=payload,
            )

    def mark_unresolved(
            legs: Sequence[HistoryBaseEntry],
            *,
            keep_inventory: bool = False,
    ) -> None:
        """Report incomplete groups and only suppress legs that cannot move independently."""
        if not legs:
            return

        active = [leg for leg in legs if leg.asset.identifier not in ignored_asset_ids]
        excluded = [
            leg.asset.identifier for leg in legs if leg.asset.identifier in ignored_asset_ids
        ]
        if not active or (candidate := _build_incomplete_swap_candidate(
            group_events=legs, present_legs=active,
            reason='ignored_asset' if excluded else 'missing_counterpart_leg',
            excluded_assets=excluded, treat_eth2_as_eth=treat_eth2_as_eth, prepared=prepared,
        )) is None:
            return

        bucket, start, end, payload = candidate
        if cost_basis_pass.from_ts is None or end >= cost_basis_pass.from_ts:
            cost_basis_pass.record_issue(
                kind=IssueKind.INCOMPLETE_SWAP, bucket=bucket, ts_start=start,
                ts_end=end, event_identifier=payload['event_identifier'], payload=payload,
            )
        ids = {_leg_id(leg) for leg in legs}
        if _matches_standalone_swap_resolution(candidate, standalone_resolutions):
            confirmed_standalone_ids.update(ids)
        elif not keep_inventory:
            prepared.reserved_leg_ids.update(ids)
            if canada is None:
                prepared.unresolved_wrapped.update(ids)
            else:
                canada.suppressed.update(ids)

    def resolve_multi_rule(event: HistoryBaseEntry) -> tuple[bool, TxAccountingTreatment | None]:
        if (rule := rules.get(event)) is None:
            return False, None
        return True, rule.accounting_treatment

    for group_events in groups.values():
        if len(group_events) < 2:
            continue
        for trade in multi_trades(group_events, resolve_multi_rule):
            legs = trade.legs
            ids = set(map(_leg_id, legs))
            if ids & prepared.reserved_leg_ids or ids & confirmed_standalone_ids:
                continue
            prepared.reserved_leg_ids.update(ids)
            if _handle_ignored_swap_slice(
                legs, ignored_asset_ids, standalone_resolutions,
                treat_eth2_as_eth, cost_basis_pass,
            ):
                skipped = ids - confirmed_standalone_ids
                prepared.skipped_endpoints.update(skipped)
                prepared.skipped_trade_ids.update(skipped)
                if canada is not None:
                    canada.excluded.update(skipped)
                continue
            if trade.has_conflicting_spends:
                # A non-swap rule detaches a payment. Keep each explicit rule, but
                # never turn the remaining deferred payments into standalone sales.
                if not cost_basis_pass.settings.include_crypto2crypto and all(
                    not is_fiat_asset(leg.asset, prepared.fiat_asset_ids) for leg in trade.receipts
                ):
                    prepared.deferred_swap_spends.update(map(_leg_id, trade.spends))
                mark_unresolved(legs, keep_inventory=True)
                continue
            prepared.multi_trades[_leg_id(trade.spends[0])] = trade

    if wrapped_indices:
        cost_basis_pass.index_wrapped_pairs(
            events, groups, wrapped_indices, mark_unresolved,
        )

    reserved_ids = confirmed_standalone_ids | prepared.reserved_leg_ids
    tokens = prepared.receipt_tokens
    supply_groups = {
        events[i].group_identifier for i in wrapped_indices if (
            events[i].event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED and
            getattr(events[i], 'counterparty', None) in BALANCE_ACCRUING_PROTOCOLS
        )
    }
    for group_id in supply_groups:
        group_events = groups[group_id]
        implicit, unresolved = tokens.index_supply_mints(
            group_events, reserved_ids, rules, ignored_asset_ids,
        )
        if unresolved:
            mark_unresolved(unresolved)
            reserved_ids.update(_leg_id(leg) for leg in unresolved)
        if implicit:
            # A missing mint must not consume an unrelated same-transaction receive.
            reserved_ids.update(implicit)
            prepared.reserved_leg_ids.update(implicit)
        blocked_deposits: set[int] = set()
        for deposit in group_events:
            if (
                deposit.event_subtype != HistoryEventSubType.DEPOSIT_FOR_WRAPPED or
                deposit.identifier is None or not isinstance(deposit, EvmEvent)
            ):
                continue
            if deposit.identifier in implicit:
                cost_basis_pass.index_standalone_claim(deposit)
            elif (
                (rule := rules.get(deposit)) is not None and
                rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER and
                not allows_share_transfer(rules, deposit)
            ):
                blocked_deposits.add(deposit.identifier)

        for mint in group_events:
            if (
                mint.identifier is not None and
                (deposit_id := tokens.supply_mints.get(mint.identifier)) is not None and
                isinstance(mint, EvmEvent) and (deposit_id in blocked_deposits or (
                    (mint.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED or
                     rules.has_event_override(mint.identifier)) and
                    not allows_share_transfer(rules, mint)
                ))
            ):
                reserved_ids.update((deposit_id, mint.identifier))
                prepared.reserved_leg_ids.update((deposit_id, mint.identifier))

    prepared.paired_receipts.update(tokens.supply_mints)
    for group_events in groups.values():
        swap_slices, basis_transfer_slices, unpaired_swap_slice, other_events = (
            _partition_group_slices(
                group_events=group_events,
                standalone_ids=reserved_ids,
                paired_receipts=prepared.paired_receipts,
                rules=rules,
                ignored_asset_ids=ignored_asset_ids,
                treat_eth2_as_eth=treat_eth2_as_eth,
                swapped_asset_ids=prepared.swapped_asset_ids,
                fiat_asset_ids=prepared.fiat_asset_ids,
                bucket_cache=prepared.bucket_cache,
                single_exchange_labels=prepared.single_exchange_labels,
            )
        )
        # A gas quote can start a batch before replay reaches an ignored swap or a
        # basis transfer. Only include independent legs and the primary side of active swaps.
        prepared.price_batch_ids.update(
            ev.identifier for ev in other_events if (
                ev.identifier is not None and ev.identifier not in prepared.reserved_leg_ids and
                ev.amount > ZERO and (
                    ev.event_type in (HistoryEventType.SPEND, HistoryEventType.RECEIVE) or
                    ev.event_subtype == HistoryEventSubType.FEE
                )
            )
        )
        if canada is not None:
            for transfer_legs in basis_transfer_slices:
                canada.register_transfer(transfer_legs, ignored_asset_ids)
        for slice_events in swap_slices:
            if _handle_ignored_swap_slice(
                slice_events=slice_events,
                ignored_asset_ids=ignored_asset_ids,
                standalone_resolutions=standalone_resolutions,
                treat_eth2_as_eth=treat_eth2_as_eth,
                cost_basis_pass=cost_basis_pass,
            ):
                for leg in slice_events:
                    if (leg_id := _leg_id(leg)) not in confirmed_standalone_ids:
                        prepared.skipped_endpoints.add(leg_id)
                        if cost_basis_pass.canada is not None:
                            cost_basis_pass.canada.excluded.add(leg_id)
            else:
                outgoing, incoming, *fees = slice_events
                if cost_basis_pass.france is None and not cost_basis_pass._is_fiat(incoming.asset):
                    prepared.price_batch_ids.add(_leg_id(outgoing))
                prepared.price_batch_ids.update(map(_leg_id, fees))

        if (
            len(unpaired_swap_slice) > 0 and
            not _handle_ignored_swap_slice(
                slice_events=unpaired_swap_slice,
                ignored_asset_ids=ignored_asset_ids,
                standalone_resolutions=standalone_resolutions,
                treat_eth2_as_eth=treat_eth2_as_eth,
                cost_basis_pass=cost_basis_pass,
            ) and
            not _has_zero_amount_counterpart_leg(unpaired_swap_slice, other_events) and
            not _is_standalone_non_swap_slice(unpaired_swap_slice)
        ):
            slice_is_stale = (
                cost_basis_pass.from_ts is None or
                any(ev.timestamp >= cost_basis_pass.from_ts for ev in unpaired_swap_slice)
            )
            if slice_is_stale and (candidate := _build_incomplete_swap_candidate(
                group_events=unpaired_swap_slice,
                present_legs=[ev for ev in unpaired_swap_slice if ev.amount > ZERO],
                reason='missing_counterpart_leg',
                excluded_assets=[],
                treat_eth2_as_eth=treat_eth2_as_eth, prepared=prepared,
            )) is not None:
                anchor_bucket, ts_start, ts_end, payload = candidate
                cost_basis_pass.record_issue(
                    kind=IssueKind.INCOMPLETE_SWAP,
                    bucket=anchor_bucket,
                    event_identifier=payload['event_identifier'],
                    ts_start=ts_start,
                    ts_end=ts_end,
                    payload=payload,
                )

    tokens.order_supply_mints(events)


def _detect_unmatched_exchange_transfer_issues(
        database: DBHandler,
        issues_manager: DataIssuesManager,
        ignored_asset_ids: set[str],
        ignored_action_ids: set[str],
        asset_movement_time_range: int,
        due_from: int = 0,
) -> None:
    """Report unmatched transfers and remember when to check again.

    With only the clock advancing, older warnings cannot have changed. Limit the scan
    to movements whose window could expire in the due second or later.
    """
    longest_window = max(
        asset_movement_time_range, KRAK_TRANSFER_MATCH_WINDOW, LEGACY_EXCHANGE_MATCH_WINDOW,
    )
    unmatched_movements, _fee_events = get_unmatched_asset_movements(
        database=database,
        from_ts=TimestampMS((due_from - longest_window) * 1000 - 999) if due_from else None,
    )
    now = ts_now()
    next_check: Timestamp | None = None
    unmatched_keys: set[EventIssueKey] = set()
    for movement in unmatched_movements:
        if (
            movement.identifier is None or
            movement.amount <= ZERO or
            movement.asset.is_fiat() or
            _should_auto_ignore_movement(movement) or
            movement.asset.identifier in ignored_asset_ids or
            movement.group_identifier in ignored_action_ids or
            movement.event_subtype not in {HistoryEventSubType.SPEND, HistoryEventSubType.RECEIVE}
        ):
            continue
        expires = Timestamp((movement.timestamp + 999) // 1000 + _get_movement_match_window(
            asset_movement=movement,
            default_match_window=asset_movement_time_range,
        ))
        if expires < due_from:
            continue
        if expires > now:
            if next_check is None or expires < next_check:
                next_check = expires
            continue

        unmatched_keys.add(event_issue_key(
            location=movement.location,
            location_label=movement.location_label,
            protocol=None,
            asset=movement.asset.identifier,
            event_identifier=movement.identifier,
        ))
        payload = UnmatchedExchangeTransferIssuePayload(
            event_identifier=movement.identifier,
            group_identifier=movement.group_identifier,
            subtype=(
                'spend' if movement.event_subtype == HistoryEventSubType.SPEND else 'receive'
            ),
            amount=str(movement.amount),
        )
        if movement.extra_data is not None:
            tx_ref = (
                movement.extra_data.get('transaction_id') or
                movement.extra_data.get('reference')
            )
            if isinstance(tx_ref, str) and tx_ref != '':
                payload['tx_ref'] = tx_ref
            if isinstance(address := movement.extra_data.get('address'), str) and address != '':
                payload['address'] = address
        issues_manager.write_issue(
            kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
            location=movement.location,
            location_label=movement.location_label,
            protocol=None,
            asset=movement.asset.identifier,
            payload=payload,
            ts_start=movement.timestamp,
            ts_end=movement.timestamp,
        )

    if due_from == 0:
        issues_manager.resolve_event_issues_except(
            kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
            still_active_keys=unmatched_keys,
        )
    with database.conn.write_ctx() as write_cursor:
        if (
            database.get_settings(write_cursor).asset_movement_time_range !=
            asset_movement_time_range
        ):
            return  # preserve the full recheck requested during this pass
        if next_check is None:
            write_cursor.execute('DELETE FROM key_value_cache WHERE name=?', (
                DBCacheStatic.NEXT_UNMATCHED_TRANSFER_CHECK_TS.value,
            ))
        else:
            database.set_static_cache(
                write_cursor, DBCacheStatic.NEXT_UNMATCHED_TRANSFER_CHECK_TS, next_check,
            )


def _check_due_transfers(database: DBHandler) -> bool:
    """An otherwise current cost ledger may still have transfers awaiting a match."""
    issues_manager = DataIssuesManager(database, track_accounting=True)
    with database.conn.read_ctx() as cursor:
        due_from = database.get_static_cache(
            cursor, DBCacheStatic.NEXT_UNMATCHED_TRANSFER_CHECK_TS,
        )
        if due_from is None or due_from > ts_now():
            return True

        ignored_asset_ids = database.get_ignored_asset_ids(cursor=cursor)
        ignored_action_ids = database.get_ignored_action_ids(cursor)
        window = database.get_settings(cursor).asset_movement_time_range

    try:
        _detect_unmatched_exchange_transfer_issues(
            database=database,
            issues_manager=issues_manager,
            ignored_asset_ids=ignored_asset_ids,
            ignored_action_ids=ignored_action_ids,
            asset_movement_time_range=window,
            due_from=due_from,
        )
    except StaleHistoryError:
        return False  # a concurrent deletion already marked history stale
    return True


def _interruption_reason(error: NoPriceForGivenTimestamp | RemoteError) -> FailureCause:
    """Classify the transient price-oracle failure that interrupted cost basis processing."""
    if isinstance(error, NoPriceForGivenTimestamp):
        return FailureCause.RATE_LIMITED if error.rate_limited else FailureCause.NETWORK
    return error.cause


def cost_basis_retry_delay(stalled_reason: Timestamp | str | None) -> int:
    """Return the retry cooldown in seconds for a stalled cost basis pass."""
    if stalled_reason == FailureCause.RATE_LIMITED.value:
        return COST_BASIS_RATE_LIMIT_RETRY
    return COST_BASIS_PROCESSING_RETRY


def get_cost_basis_stalled_info(
        cursor: DBCursor,
        database: DBHandler,
) -> dict[str, Any] | None:
    """Return the persisted stall reason, start timestamp, and next retry timestamp when cost
    basis processing is paused waiting to retry after a transient price-oracle failure, or None."""
    stale_from_ts, stalled_reason, stalled_since, last_processing_ts = database.get_static_caches(
        cursor=cursor,
        names=(
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            DBCacheStatic.COST_BASIS_STALLED_REASON,
            DBCacheStatic.COST_BASIS_STALLED_SINCE,
            DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        ),
    )
    if stale_from_ts is None or stalled_reason is None:
        return None
    since = int(stalled_since if stalled_since is not None else (last_processing_ts or 0))
    last_attempt_ts = int(last_processing_ts) if last_processing_ts is not None else since
    return {
        'reason': stalled_reason,
        'since': since,
        'retry_at': last_attempt_ts + cost_basis_retry_delay(stalled_reason),
    }


def _finalize_processing(
        database: DBHandler,
        modification_ts_at_start: int | None,
        interrupted: _CostBasisInterruption | None = None,
        serialized_single_exchange_labels: str | None = None,
) -> None:
    """Record the pass, and clear or advance the stale marker if nothing changed while it ran.

    The progress of the pass is dropped, since the stale marker covers what is left to do.

    Events that changed keep the marker they set, and so does a change of the cost basis
    settings, which wipes what the pass wrote. A pass that stopped early advances the marker to
    the event it stopped at, so earlier events are no longer seen as stale, and persists the
    transient failure reason and stall start timestamp until a later pass completes cleanly.
    """
    now = ts_now()
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
            value=now,
        )
        if interrupted is None and serialized_single_exchange_labels is not None:
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.COST_BASIS_SINGLE_EXCHANGE_LABELS,
                value=serialized_single_exchange_labels,
            )
        existing_stalled_since = (
            database.get_static_cache(
                cursor=write_cursor,
                name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
            )
            if interrupted is not None else None
        )
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?, ?, ?)',
            (
                DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS.value,
                DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS.value,
                DBCacheStatic.LAST_COST_BASIS_FAILURE_TS.value,
                DBCacheStatic.COST_BASIS_STALLED_REASON.value,
                DBCacheStatic.COST_BASIS_STALLED_SINCE.value,
            ),
        )
        if interrupted is not None:
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.COST_BASIS_STALLED_REASON,
                value=interrupted.reason.value,
            )
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
                value=existing_stalled_since if existing_stalled_since is not None else now,
            )
        modification_ts = database.get_static_cache(
            cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
        )
        if modification_ts is not None and int(modification_ts) > (modification_ts_at_start or 0):
            if interrupted is not None and (
                (stale_from_ts := database.get_static_cache(
                    cursor=write_cursor,
                    name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                )) is None or int(stale_from_ts) > interrupted.at
            ):
                database.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                    value=str(interrupted.at),
                )
            return

        if interrupted is not None:
            write_cursor.executemany(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                [
                    (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value, str(interrupted.at)),
                    (DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value, '0'),
                ],
            )
            return

        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?)',
            (
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
            ),
        )


def _abort_stale_pass(database: DBHandler, from_ts: TimestampMS | None) -> None:
    """Discard progress and retry the entire affected range, including any committed batches."""
    log.info('History changed during cost basis processing, retrying from %s', from_ts or 0)
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?, ?, ?)',
            (
                DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS.value,
                DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS.value,
                DBCacheStatic.LAST_COST_BASIS_FAILURE_TS.value,
                DBCacheStatic.COST_BASIS_STALLED_REASON.value,
                DBCacheStatic.COST_BASIS_STALLED_SINCE.value,
            ),
        )
        invalidate_deleted_event_caches(write_cursor=write_cursor, from_ts=from_ts or 0)


def _record_failure(
        database: DBHandler,
        cost_basis_pass: _CostBasisPass,
        modification_ts_at_start: str | None,
        from_ts: TimestampMS | None = None,
) -> None:
    """Record that a pass failed, keeping what it committed usable by the next pass.

    If nothing changed the events since the pass started, both modification markers are reset
    together, so that the progress the pass recorded still matches the stale marker. If
    flushing pending issues detects a concurrently deleted event, discard the stale pass
    progress and mark the range for retry without masking the original failure.
    """
    history_stale = False
    try:
        _write_cost_basis_issues(database, cost_basis_pass)
    except StaleHistoryError:
        history_stale = True
        cost_basis_pass.pending_issues = []
        log.info(
            'History changed while flushing pending cost basis issues after a failure; '
            'discarding stale pass progress',
        )
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
            value=ts_now(),
        )
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?)',
            (
                DBCacheStatic.COST_BASIS_STALLED_REASON.value,
                DBCacheStatic.COST_BASIS_STALLED_SINCE.value,
            ),
        )
        if history_stale:
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name IN (?, ?)',
                (
                    DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS.value,
                    DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS.value,
                ),
            )
            invalidate_deleted_event_caches(write_cursor=write_cursor, from_ts=from_ts or 0)
        elif modification_ts_at_start is not None:
            write_cursor.execute(
                'UPDATE key_value_cache SET value = ? WHERE name IN (?, ?) AND value = ?',
                (
                    '0',
                    DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
                    DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS.value,
                    modification_ts_at_start,
                ),
            )


def _earliest_straddling_group_ts(
        cursor: DBCursor,
        from_ts: TimestampMS,
) -> TimestampMS | None:
    """Return the earliest timestamp before `from_ts` belonging to a group with legs at or after
    `from_ts`, or to a non-terminal `INCOMPLETE_SWAP` spanning across `from_ts`.
    """
    candidates: list[TimestampMS] = []
    if (group_row := cursor.execute(
        'SELECT MIN(earlier.timestamp) FROM history_events AS earlier '
        'WHERE earlier.timestamp < ? AND earlier.group_identifier IN ('
        'SELECT group_identifier FROM history_events WHERE timestamp >= ?)',
        (from_ts, from_ts),
    ).fetchone()) is not None and group_row[0] is not None:
        candidates.append(TimestampMS(group_row[0]))
    if (issue_row := cursor.execute(
        'SELECT MIN(ts_start) FROM data_issues '
        'WHERE kind = ? AND state IN (?, ?, ?) AND ts_start < ? AND ts_end >= ?',
        (
            IssueKind.INCOMPLETE_SWAP.value,
            IssueState.OPEN.value,
            IssueState.AUTO_REMEDIATING.value,
            IssueState.UNRESOLVED.value,
            from_ts,
            from_ts,
        ),
    ).fetchone()) is not None and issue_row[0] is not None:
        candidates.append(TimestampMS(issue_row[0]))
    return min(candidates, default=None)


@skip_if_running
def process_cost_basis(
        database: DBHandler,
        msg_aggregator: MessagesAggregator,
        *,
        on_checkpoint_restored: Callable[[TimestampMS], None] | None = None,
) -> bool:
    """Materialize the cost basis of the history events that are stale.

    Processes everything on the first pass, and afterwards only from the stale marker forward.
    Rows of another cost basis method mean the method changed, which redoes everything. A pass
    that only redoes a part starts from the last checkpoint of the lots before that part, so
    it reads and replays only the events after the checkpoint. Notify the optional observer
    once a checkpoint has passed validation, including the transfer match check.

    Returns True on completion, or False after a concurrent deletion or transient price
    failure. The stale marker is kept so the next pass redoes the affected range. The
    ``skip_if_running`` decorator returns None instead when another pass is running.
    """
    database.sync_spam_assets()
    with database.conn.read_ctx() as cursor:
        streams = has_stream_history(cursor)
    if streams:
        with database.user_write() as cursor:
            reconcile_streams(database, cursor)
    DBHistoryEvents(database).apply_manual_price_changes()
    standalone: dict[str, TimestampMS] = {}
    changed_sale = None
    retried_inputs = False
    replay: _UnpricedJoins | None = None
    while True:
        try:
            result = _process_cost_basis(
                database, msg_aggregator, standalone, on_checkpoint_restored, replay, changed_sale,
            )
        except AccountingInputsChanged:
            if retried_inputs:
                return False
            retried_inputs = True
            replay = None
            changed_sale = None
            standalone.clear()
            continue
        if isinstance(result, bool):
            return result and _check_due_transfers(database)
        if isinstance(result, _UnpricedJoins):
            replay = result
        elif isinstance(result, dict):
            standalone.update(result)
            replay = None
        else:
            changed_sale = result


def _process_cost_basis(
        database: DBHandler,
        msg_aggregator: MessagesAggregator,
        standalone: dict[str, TimestampMS],
        on_checkpoint_restored: Callable[[TimestampMS], None] | None,
        replay: _UnpricedJoins | None,
        changed_sale: TimestampMS | None,
) -> bool | dict[str, TimestampMS] | _UnpricedJoins | TimestampMS:
    """Retry invalidated transfers, unpriced joins or changed UK matches under the same lock."""
    collections_revision = get_global_collections_revision()
    with database.conn.read_ctx() as cursor:
        unprocessed_from_ts = get_unprocessed_from_ts(
            cursor=cursor,
            database=database,
            include_lookback=False,
            collections_revision=collections_revision,
        )
        stored_collections_revision = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION,
        )
        collections_changed = stored_collections_revision != collections_revision
        if unprocessed_from_ts is None and not collections_changed:
            return True  # nothing changed since the last pass
        revision = lp_profit_revision(cursor)
        refresh_profits = lp_profit_processing_due(cursor) and cursor.execute(
            'SELECT 1 FROM history_events_mappings WHERE name=? AND value=? LIMIT 1',
            (HISTORY_MAPPING_KEY_STATE,
             HistoryMappingState.LP_PROFIT_ADJUSTMENT.serialize_for_db()),
        ).fetchone() is not None

    if unprocessed_from_ts is None:
        # Global asset collections changed while nothing in the user DB was stale, and no
        # validated match was affected. Record the new revision without rebuilding rows.
        with database.user_write() as write_cursor:
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION,
                value=collections_revision,
            )
        return True

    if refresh_profits:
        refreshed = process_liquidity_pool_profits(
            database, PriceHistorian(), refresh_from_ts=unprocessed_from_ts,
            msg_aggregator=msg_aggregator,
        )
        if refreshed.transient_failure_cause is not None:
            _finalize_processing(database, None, _CostBasisInterruption(
                at=unprocessed_from_ts, reason=refreshed.transient_failure_cause,
            ))
            return False
        if refreshed.processed_revision is None:
            return False
        revision = refreshed.processed_revision

    issues_manager = DataIssuesManager(database, track_accounting=True)
    with database.conn.read_ctx() as cursor:
        if lp_profit_revision(cursor) != revision:
            return False
        # Capture before reading settings, rules, checkpoints, or events so any concurrent change
        # during startup bumps the marker past this value and keeps the stale marker at completion.
        modification_ts_at_start = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
        )
        single_exchange_labels = get_single_exchange_labels(cursor=cursor, database=database)
        unprocessed_from_ts = get_unprocessed_from_ts(
            cursor=cursor,
            database=database,
            include_lookback=False,
            collections_revision=collections_revision,
            single_exchange_labels=single_exchange_labels,
        )
        if unprocessed_from_ts is None:
            return True
        stored_collections_revision = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION,
        )
        collections_changed = stored_collections_revision != collections_revision
        settings = database.get_settings(cursor)
        rules = _Rules(database=database, cursor=cursor)
        ignored_asset_ids = database.get_ignored_asset_ids(cursor=cursor)
        user_pool_addresses = DBLiquidityPools(database).get_pool_share_tokens(cursor=cursor)
        ignored_action_ids = database.get_ignored_action_ids(cursor)
        standalone_resolutions = _load_standalone_swap_resolutions(cursor)
        tracked_eth_accounts: set[str] = set(database.get_blockchain_accounts(cursor).eth)
        serialized_single_exchange_labels = json.dumps(sorted(single_exchange_labels.items()))
        previous_single_exchange_labels = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_SINGLE_EXCHANGE_LABELS,
        )
        single_exchange_labels_changed = (
            previous_single_exchange_labels != serialized_single_exchange_labels and
            (previous_single_exchange_labels is not None or len(single_exchange_labels) > 0)
        )
        asset_movement_matches, serialized_match_snapshot = get_or_load_asset_movement_matches(
            database=database,
            cursor=cursor,
            treat_eth2_as_eth=settings.treat_eth2_as_eth,
            include_french_transfers=settings.cost_basis_method == CostBasisMethod.FRANCE,
            tracked_eth_accounts=tracked_eth_accounts,
            ignored_asset_ids=ignored_asset_ids,
            collections_revision=collections_revision,
            single_exchange_labels=single_exchange_labels,
        )
        raw_snapshot = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT,
        )

        validator_types: dict[int, ValidatorType] = {
            validator_index: ValidatorType.deserialize_from_db(validator_type)
            for validator_index, validator_type in cursor.execute(
                'SELECT validator_index, validator_type FROM eth2_validators '
                'WHERE validator_index IS NOT NULL',
            )
        }
        from_ts: TimestampMS | None = None
        snapshot_to_write: str | None = serialized_match_snapshot
        collections_revision_to_write: str | None = (
            collections_revision if collections_changed else None
        )
        if (
            unprocessed_from_ts > 0 and
            not single_exchange_labels_changed and
            cursor.execute('SELECT 1 FROM event_cost_basis LIMIT 1').fetchone() is not None and
            cursor.execute(
                'SELECT 1 FROM event_cost_basis WHERE method != ? LIMIT 1',
                (settings.cost_basis_method.serialize(),),
            ).fetchone() is None
        ):
            # A pooled withdrawal may already be checkpointed when its receipt becomes
            # blocked. Rebuild the healthy spend at the withdrawal's original position.
            from_ts = unprocessed_from_ts
            if standalone:
                from_ts = min(from_ts, *standalone.values())
            if raw_snapshot == serialized_match_snapshot:
                snapshot_to_write = None
            elif (changed_min_ts := asset_movement_matches.earliest_changed_ts(
                raw_stored_snapshot=raw_snapshot,
            )) is not None and changed_min_ts < from_ts:
                # A match added, removed, or changed since the rows were computed (a link, an
                # ignore, a deleted or edited leg, or a global collection update) changes the rows
                # of all its legs, also those before the stale marker that the change set.
                from_ts = changed_min_ts

            if (
                settings.cost_basis_method == CostBasisMethod.CANADA and
                from_ts < unprocessed_from_ts
            ):
                from_ts = earliest_affected_sale(cursor, from_ts)
            if settings.cost_basis_method == CostBasisMethod.UK:
                if changed_sale is not None:
                    from_ts = min(from_ts, changed_sale)
                from_ts = uk_replay_start(from_ts)

            # Roll back `from_ts` when a multi-timestamp group or open INCOMPLETE_SWAP straddles
            # `from_ts`, so checkpointing, row replacement, and windowed auto-resolution (which
            # filters on `ts_start >= from_ts`) all cover the group's earliest leg.
            while (
                earlier_ts := _earliest_straddling_group_ts(cursor=cursor, from_ts=from_ts)
            ) is not None and earlier_ts < from_ts:
                from_ts = earlier_ts

        prepared = _PreparedEvents(single_exchange_labels=single_exchange_labels)

        def _make_pass(
                pass_from_ts: TimestampMS | None,
                uk_plan: UKMatching | None = None,
        ) -> _CostBasisPass:
            return _CostBasisPass(
                settings=settings,
                uk_plan=uk_plan,
                rules=rules,
                from_ts=pass_from_ts,
                prepared=prepared,
                tracked_eth_accounts=tracked_eth_accounts,
                validator_types=validator_types,
                ignored_asset_ids=ignored_asset_ids,
                asset_movement_matches=asset_movement_matches,
                issues_manager=issues_manager,
            )

        cost_basis_pass = _make_pass(from_ts)
        start_ts = TimestampMS(0)
        restored_terminal_ts: TimestampMS | None = None
        restored_state: str | None = None
        events_since_interval = 0
        if from_ts is not None:
            checkpoint_limit = fork_replay_start(from_ts, ignored_asset_ids)
            stepped_back_for_orphan = False
            stepped_back_for_invalid_checkpoint = False
            while (checkpoint_row := cursor.execute(
                'SELECT timestamp, state FROM cost_basis_checkpoints WHERE timestamp <= ? '
                'ORDER BY timestamp DESC LIMIT 1',
                (checkpoint_limit,),
            ).fetchone()) is not None:
                candidate_start_ts = TimestampMS(checkpoint_row[0])
                try:
                    restored_events_since_interval = cost_basis_pass.restore_checkpoint(
                        checkpoint_row[1],
                    )
                except DeserializationError as e:
                    log.warning(
                        'Rejecting inconsistent cost basis checkpoint; stepping back to an '
                        'earlier checkpoint',
                        timestamp=candidate_start_ts,
                        error=str(e),
                    )
                    stepped_back_for_invalid_checkpoint = True
                    cost_basis_pass = _make_pass(from_ts)
                    checkpoint_limit = TimestampMS(candidate_start_ts - 1)
                    continue

                if restored_events_since_interval is None:
                    break

                split_min_ts, has_orphaned_transit = asset_movement_matches.check_checkpoint(
                    candidate_start_ts=candidate_start_ts,
                    lots=cost_basis_pass.lots,
                    blocked_buckets=cost_basis_pass.blocked_buckets,
                )
                if split_min_ts is not None or has_orphaned_transit:
                    # A match link was created or removed across this checkpoint after it was
                    # taken; step back to an earlier clean checkpoint so both legs replay cleanly.
                    if split_min_ts is not None:
                        from_ts = min(from_ts, split_min_ts)
                    if has_orphaned_transit:
                        stepped_back_for_orphan = True
                    cost_basis_pass = _make_pass(from_ts)
                    next_limit = TimestampMS(candidate_start_ts - 1)
                    checkpoint_limit = (
                        min(split_min_ts, next_limit) if split_min_ts is not None else next_limit
                    )
                    continue

                start_ts = candidate_start_ts
                restored_state = checkpoint_row[1]
                if on_checkpoint_restored is not None:
                    on_checkpoint_restored(start_ts)
                if restored_events_since_interval > 0:
                    restored_terminal_ts = start_ts
                    events_since_interval = restored_events_since_interval
                break

            if stepped_back_for_orphan or stepped_back_for_invalid_checkpoint:
                from_ts = min(from_ts, start_ts)

            # Pull `from_ts` back if any match spans `from_ts`, clamping at `start_ts` when an
            # earlier leg was already checkpointed into transit, so every replayed leg and
            # deferred destination event affected by legs at `>= from_ts` is rewritten.
            from_ts = asset_movement_matches.pullback_from_ts(
                start_ts=start_ts,
                from_ts=from_ts,
            )

            if stepped_back_for_invalid_checkpoint and start_ts == 0:
                from_ts = None

            cost_basis_pass.from_ts = from_ts

            if from_ts is not None:
                if cost_basis_pass.france is not None:
                    cost_basis_pass.france.load_retained_rows(cursor, start_ts, from_ts)
                for event_identifier, basis_per_unit, raw_basis_source, raw_lots_json in cursor.execute(  # noqa: E501
                    'SELECT event_identifier, basis_per_unit, basis_source, lots_consumed_json '
                    'FROM event_cost_basis '
                    'WHERE direction = ? AND basis_source IS NOT NULL AND timestamp >= ? '
                    'AND timestamp < ?',
                    (
                        CostBasisDirection.RECEIVE.value,
                        start_ts,
                        from_ts,
                    ),
                ):
                    basis_source = BasisSource(raw_basis_source)
                    if basis_source == BasisSource.TRANSFER_IN:
                        if raw_lots_json and ('pool_weights' in raw_lots_json or POOL_FEES in raw_lots_json):  # noqa: E501
                            pool_data = json.loads(raw_lots_json)
                            if 'pool_weights' in pool_data:
                                prepared.stored_pool_weights[event_identifier] = (
                                    pool_data['pool_weights'], FVal(pool_data.get(POOL_FEES, 0)),
                                )
                            elif POOL_FEES in pool_data:
                                prepared.stored_pool_fees[event_identifier] = FVal(
                                    pool_data[POOL_FEES],
                                )
                        continue
                    basis = FVal(basis_per_unit)
                    if (
                        raw_lots_json and
                        ETH2_REWARD_BASIS_PER_UNIT in raw_lots_json and
                        isinstance(metadata := json.loads(raw_lots_json), dict) and
                        isinstance(raw_reward_basis := metadata.get(ETH2_REWARD_BASIS_PER_UNIT), str) and  # noqa: E501
                        raw_reward_basis != ''
                    ):
                        basis = FVal(raw_reward_basis)
                    prepared.stored_basis[event_identifier] = (basis, basis_source)
                if cost_basis_pass.uk is not None:
                    cost_basis_pass.uk.retained_sales = {
                        event_id for event_id, in cursor.execute(
                            'SELECT event_identifier FROM event_cost_basis '
                            "WHERE direction='spend' AND is_taxable=1 "
                            'AND timestamp >= ? AND timestamp < ? '
                            f"AND json_extract(lots_consumed_json, '$[0].{COUNTS_COST_BASIS}')=1",
                            (start_ts, from_ts),
                        )
                    }
                for event_identifier, raw_proceeds, raw_lots_json in cursor.execute(
                    'SELECT event_identifier, proceeds, lots_consumed_json '
                    'FROM event_cost_basis '
                    'WHERE direction = ? AND timestamp >= ? AND timestamp < ? '
                    'AND (proceeds IS NOT NULL OR lots_consumed_json LIKE ? OR '
                    '(? AND lots_consumed_json LIKE ?))',
                    (
                        CostBasisDirection.SPEND.value,
                        start_ts,
                        from_ts,
                        f'%"{POOL_FEES}"%', cost_basis_pass.canada is not None,
                        f'%"{LOSS_PRICE_LINK}"%',
                    ),
                ):
                    if raw_proceeds is not None:
                        prepared.stored_pool_proceeds[event_identifier] = FVal(
                            raw_proceeds,
                        )
                    if (
                        raw_lots_json and (POOL_FEES in raw_lots_json or (
                            cost_basis_pass.canada is not None and
                            LOSS_PRICE_LINK in raw_lots_json
                        )) and isinstance(spend_lots := json.loads(raw_lots_json), list) and
                        spend_lots and isinstance(spend_lots[0], dict)
                    ):
                        if isinstance(raw_fee := spend_lots[0].get(POOL_FEES), str):
                            prepared.stored_pool_fees[event_identifier] = FVal(raw_fee)
                        if (
                            (canada := cost_basis_pass.canada) is not None and
                            spend_lots[0].get(LOSS_PRICE_LINK)
                        ):
                            canada.retained_losses[event_identifier] = FVal(
                                spend_lots[0].get(SUPERFICIAL_LOSS, 0),
                            )

        if from_ts is not None and cost_basis_pass.canada is not None:
            cost_basis_pass.canada.load_prior_receipts(cursor, start_ts, from_ts)

        retained_acb = {} if from_ts is None else cost_basis_pass.replay_fork_receipts(
            cursor, start_ts, from_ts,
        )
        events_db = DBHistoryEvents(database)
        event_filter = HistoryEventFilterQuery.make(
            order_by_rules=[
                ('timestamp', True),
                ('group_identifier', True),
                ('sequence_index', True),
                ('history_events_identifier', True),
            ],
            exclude_ignored_assets=False,
            exclude_fully_ignored_groups=len(ignored_asset_ids) != 0,
            exclude_ignored_actions=True,
        )
        if start_ts != 0:
            event_filter.timestamp_filter.from_ts = Timestamp(start_ts)
            event_filter.timestamp_filter.scaling_factor = None
        raw_events, prepared.eigenpods = get_accounting_events(
            cursor, events_db, event_filter,
        )

        if A_BTC.identifier not in ignored_asset_ids and A_BCH.identifier not in ignored_asset_ids:
            raw_events = exclude_shared_bitcoin_history(
                cursor=cursor,
                events=raw_events,
                transfers=prepared.prefork_transfers,
                payment_amounts=prepared.prefork_payment_amounts,
            )

        # A checkpoint contains the NFT lots but liquidity is denominated in pool
        # units. Include earlier position changes when determining withdrawal ratios.
        positions = {}
        if any(
            isinstance(e, EvmEvent) and e.counterparty in NFT_POOLS and
            (e.event_type, e.event_subtype) in POSITION_EVENTS for e in raw_events
        ):
            position_events: Sequence[HistoryBaseEntry] = raw_events
            if start_ts != 0:
                position_events = events_db.get_history_events_internal(
                    cursor=cursor,
                    filter_query=EvmEventFilterQuery.make(
                        counterparties=list(NFT_POOLS),
                        type_and_subtype_combinations=POSITION_EVENTS,
                        exclude_ignored_actions=True,
                    ),
                )
            positions = position_changes(cursor, position_events)

        lp_profit_events: list[HistoryBaseEntry] = []
        for ev in raw_events:
            if not ev.extra_data:
                continue
            if not is_generated_lp_profit_event(ev):
                # The shared balance bucket lookup ignores any event with this key.
                # Remove invalid tags only on this pass's deserialized events.
                ev.extra_data.pop(LP_PROFIT_EXTRA_DATA_KEY, None)
                continue
            prepared.reserved_leg_ids.add(_leg_id(ev))
            lp_profit_events.append(ev)

        raw_events_by_id = {ev.identifier: ev for ev in raw_events if ev.identifier is not None}
        customized_profit_ids: set[int] = set()
        in_window_profit_events: list[HistoryBaseEntry] = []
        if lp_profit_events:
            profit_states = events_db.get_event_mapping_states(
                cursor=cursor,
                location=None,
                entry_identifiers=[_leg_id(ev) for ev in lp_profit_events],
            )
            customized_profit_ids = {
                event_id for event_id, states in profit_states.items()
                if HistoryMappingState.CUSTOMIZED in states
            }
            missing_exit_ids = {
                ev.extra_data[LP_PROFIT_EXTRA_DATA_KEY]['exit_event_id']
                for ev in lp_profit_events
                if ev.extra_data is not None and
                ev.extra_data[LP_PROFIT_EXTRA_DATA_KEY]['exit_event_id'] not in raw_events_by_id
            }
            persisted_exits: dict[int, tuple[str, str, str | None, int, str, str, str | None, int, int]] = {}  # noqa: E501
            if missing_exit_ids:
                for batch in batched(
                    sorted(missing_exit_ids), SQL_VARIABLE_CHUNK_SIZE, strict=False,
                ):
                    placeholders = ','.join('?' * len(batch))
                    for row in cursor.execute(
                        'SELECT he.identifier, he.group_identifier, he.location, he.location_label, '  # noqa: E501
                        'he.timestamp, he.type, he.subtype, he.extra_data, he.ignored, '
                        'EXISTS(SELECT 1 FROM ignored_actions ia WHERE ia.identifier=he.group_identifier) '  # noqa: E501
                        f'FROM history_events he WHERE he.identifier IN ({placeholders})',
                        tuple(batch),
                    ):
                        persisted_exits[row[0]] = row[1:]

            for ev in lp_profit_events:
                assert ev.extra_data is not None
                ev_id = _leg_id(ev)
                profit = ev.extra_data[LP_PROFIT_EXTRA_DATA_KEY]
                exit_id: int = profit['exit_event_id']
                expected_op_id = profit.get('operation_id')
                is_customized = ev_id in customized_profit_ids

                if (exit_ev := raw_events_by_id.get(exit_id)) is not None:
                    exit_lp_op = (exit_ev.extra_data or {}).get(LP_OPERATION_EXTRA_DATA_KEY)
                    if (
                        exit_ev.group_identifier == ev.group_identifier and
                        exit_ev.location == ev.location and
                        exit_ev.location_label == ev.location_label and
                        (exit_ev.maybe_get_direction() == EventDirection.OUT or
                         exit_id in positions) and
                        _lp_operation_matches_profit(exit_lp_op, expected_op_id)
                    ):
                        prepared.pending_exits.add(exit_id)
                        in_window_profit_events.append(ev)
                        if (
                            from_ts is not None and
                            exit_ev.timestamp < from_ts <= ev.timestamp and
                            _persisted_exit_suppresses_profit(cursor, exit_id, from_ts)
                        ):
                            prepared.suppressed_profit_exits.add(exit_id)
                    elif not is_customized:
                        prepared.suppressed_profit_event_ids.add(ev_id)
                    continue

                persisted = persisted_exits.get(exit_id)
                if persisted is None:
                    if not is_customized:
                        prepared.suppressed_profit_event_ids.add(ev_id)
                    continue

                (
                    exit_group, exit_location, exit_label, exit_ts,
                    exit_type_str, exit_subtype_str, exit_extra_raw, exit_ignored, group_ignored,
                ) = persisted
                exit_lp_op = None
                if exit_extra_raw:
                    try:
                        parsed_extra = json.loads(exit_extra_raw)
                        if isinstance(parsed_extra, dict):
                            exit_lp_op = parsed_extra.get(LP_OPERATION_EXTRA_DATA_KEY)
                    except json.JSONDecodeError:
                        exit_lp_op = None
                try:
                    exit_type = HistoryEventType.deserialize(exit_type_str)
                    exit_subtype = HistoryEventSubType.deserialize(exit_subtype_str)
                except DeserializationError:
                    exit_type = None
                    exit_subtype = None
                is_valid_pre_checkpoint = (
                    start_ts != 0 and
                    exit_ts < start_ts and
                    exit_ignored == 0 and
                    group_ignored == 0 and
                    exit_group == ev.group_identifier and
                    exit_location == ev.location and
                    exit_label == ev.location_label and
                    (
                        exit_type in (HistoryEventType.SPEND, HistoryEventType.DEPOSIT) or (
                            exit_type == HistoryEventType.WITHDRAWAL and
                            exit_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
                        )
                    ) and
                    _lp_operation_matches_profit(exit_lp_op, expected_op_id)
                )
                if not is_valid_pre_checkpoint:
                    if not is_customized:
                        prepared.suppressed_profit_event_ids.add(ev_id)
                    continue
                if (
                    from_ts is not None and
                    ev.timestamp >= from_ts and
                    _persisted_exit_suppresses_profit(cursor, exit_id, from_ts)
                ):
                    prepared.suppressed_profit_exits.add(exit_id)

    treat_eth2_as_eth = settings.treat_eth2_as_eth
    events = raw_events
    prepared.swapped_asset_ids = resolve_bucket_asset_ids(
        events=events,
        treat_eth2_as_eth=treat_eth2_as_eth,
    )
    prepared.harvest_principals = harvest_exit_principals(database, prepared.swapped_asset_ids)
    for ev in events:
        asset_id = ev.asset.identifier
        if asset_id not in prepared.fiat_asset_ids:
            # For France, custom assets (e.g. shares) are non-digital consideration.
            # Like fiat, value them on exchange without carrying them as inventory.
            prepared.fiat_asset_ids[asset_id] = (
                not ev.asset.is_crypto() if cost_basis_pass.france is not None
                else ev.asset.is_fiat()
            )
    prepared.bucket_cache = {
        event_id: Bucket.eigenpod_transfer(move)
        for event_id, move in prepared.eigenpods.moves.items()
    }
    _detect_incomplete_swaps(
        user_pool_addresses=user_pool_addresses,
        positions=positions,
        events=events,
        rules=rules,
        ignored_asset_ids=ignored_asset_ids,
        standalone_resolutions=standalone_resolutions,
        treat_eth2_as_eth=treat_eth2_as_eth,
        cost_basis_pass=cost_basis_pass,
    )
    if in_window_profit_events:
        exit_id_to_op: dict[int, LiquidityPoolOperation] = {}
        for operation in prepared.pool_operations.values():
            if operation.operation_type == 'exit':
                for leg in operation.out_events or operation.in_events:
                    exit_id_to_op[_leg_id(leg)] = operation
        for ev in in_window_profit_events:
            ev_id = _leg_id(ev)
            if ev_id in customized_profit_ids:
                continue
            assert ev.extra_data is not None
            profit = ev.extra_data[LP_PROFIT_EXTRA_DATA_KEY]
            exit_op = exit_id_to_op.get(profit['exit_event_id'])
            expected_op_id = profit.get('operation_id')
            if (
                exit_op is None or
                not exit_op.is_complete or
                (isinstance(expected_op_id, str) and exit_op.operation_id != expected_op_id)
            ):
                prepared.suppressed_profit_event_ids.add(ev_id)

    with database.conn.read_ctx() as cursor:
        if prepared.pool_operations and (ambiguous := order_pool_cost_basis_events(
            cursor, events, prepared.pool_operations.values(),
        )):
            msg_aggregator.add_warning(
                'Could not verify the transaction order for simultaneous liquidity pool events. '
                'Check the cost basis for transactions ' + ', '.join(sorted(ambiguous)),
                classification=LocalDbProblem(entry=UserMessageEntry.HISTORY_EVENT),
            )
        order_evm_blocks(cursor, events)

    standalone_matches = frozenset(standalone)
    cost_basis_pass.start_replay(events, standalone_matches, start_ts)
    forks = pending_forks(start_ts, ignored_asset_ids)
    if cost_basis_pass.canada is not None:
        try:
            if replay is not None and replay.modification_ts != modification_ts_at_start:
                replay = None
            cost_basis_pass.index_canadian_pools(replay)
        except (NoPriceForGivenTimestamp, RemoteError) as e:
            _finalize_processing(database, None, _CostBasisInterruption(
                at=unprocessed_from_ts, reason=_interruption_reason(e),
            ))
            return False
        cost_basis_pass.canada.index_events(
            forks=forks.copy(),
            blocked=cost_basis_pass.blocked_buckets.copy(),
            events=events,
            validators=cost_basis_pass.eth2,
            claims=cost_basis_pass.claims,
            harvest_principals=prepared.harvest_principals,
            ignore_staking_receipt=cost_basis_pass._ignore_staking_receipt,
            event_buckets=cost_basis_pass._event_buckets,
            treat_eth2_as_eth=treat_eth2_as_eth,
            ignored_asset_ids=ignored_asset_ids,
            matched_transfers=cost_basis_pass.matched_transfers,
        )

    log.debug(
        'Starting cost basis processing of %s events from_ts=%s start_ts=%s',
        len(events),
        from_ts,
        start_ts,
    )
    first_batch_written, total_events = False, len(events)
    resolved_from_ts: TimestampMS | None = from_ts
    max_seen_ts = TimestampMS(0)
    pair_lookup = (
        IgnoredAwarePairLookup(
            events=events,
            paired_receipts=prepared.paired_receipts,
            ignored_asset_ids=ignored_asset_ids,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=prepared.swapped_asset_ids,
            fiat_asset_ids=prepared.fiat_asset_ids,
            bucket_cache=prepared.bucket_cache,
            single_exchange_labels=prepared.single_exchange_labels,
        )
        if total_events != 0 else None
    )

    def apply_forks(actor: _CostBasisPass, through: int) -> TimestampMS:
        """Snapshot surviving lots before processing events at the fork timestamp."""
        last_applied = TimestampMS(0)
        while forks and forks[0].timestamp <= through:
            fork = forks.pop(0)
            lots = actor.lots
            for source in lots.buckets():
                if source.asset != fork.parent:
                    continue

                child = fork.destination(source)
                if (
                    child in actor.blocked_buckets or
                    source in actor.blocked_buckets
                ):
                    continue

                if source in actor.prefork_btc_lots:
                    actor.sync_prefork_bitcoin(source, child)
                    del actor.prefork_btc_lots[source]
                    last_applied = fork.timestamp
                    continue

                if lots.amount_remaining(source) == ZERO:
                    continue

                if lots.inherit_lots(source, child, fork.genesis):
                    if sources := actor.acb_receipts.pop(source, None):
                        if child.asset not in ignored_asset_ids:
                            actor.inherited_receipts[child] = sources
                        if child.asset in actor.acb_forks:
                            actor.acb_receipts.setdefault(child, []).extend(sources)
                    last_applied = fork.timestamp
                if source.asset in ignored_asset_ids:
                    lots.drop_bucket(source)
        return last_applied

    def apply_event(actor: _CostBasisPass, idx: int, event: HistoryBaseEntry) -> None:
        ts = ts_ms_to_sec(event.timestamp)
        if idx == 0 or ts_ms_to_sec(events[idx - 1].timestamp) != ts:
            actor.price_batch = actor.price_batch_for_second(events, idx, ts)
        if forks:
            apply_forks(actor, event.timestamp)
        if isinstance(event, EthWithdrawalEvent) and event.is_exit_or_blocknumber == 0:
            actor.eth2.prebuffer_requests(events, idx)

        lookahead_pair = resolve_pair_lookahead(
            reserved_ids=prepared.reserved_leg_ids,
            events=events,
            idx=idx,
            rules=rules,
            treat_eth2_as_eth=treat_eth2_as_eth,
            pair_lookup=pair_lookup,
            swapped_asset_ids=prepared.swapped_asset_ids,
            fiat_asset_ids=prepared.fiat_asset_ids,
            bucket_cache=prepared.bucket_cache,
            single_exchange_labels=prepared.single_exchange_labels,
        )
        actor.apply(
            event=event,
            next_event=lookahead_pair.pair_event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swap_fee_events=lookahead_pair.swap_fee_events,
        )

    def plan_uk_matches() -> _CostBasisInterruption | dict[str, TimestampMS] | None:
        """Identify future purchases using a separate inventory before writing any rows."""
        assert cost_basis_pass.uk is not None
        planner = _make_pass(from_ts, uk_plan=cost_basis_pass.uk)
        if restored_state is not None:
            planner.restore_checkpoint(restored_state)
        planner.start_replay(events, standalone_matches, start_ts)
        for idx, event in enumerate(events):
            if idx % MIN_EVENTS_PROCESSED_TO_SLEEP == 0:
                checkpoint()
            try:
                apply_event(planner, idx, event)
            except (NoPriceForGivenTimestamp, RemoteError) as e:
                log.warning('Stopping UK cost basis planning at event %s: %s', event.identifier, e)
                return _CostBasisInterruption(
                    # Preserve the raw marker. Reapplying the lookback on every retry
                    # would keep moving an unchanged failure another 30 days back.
                    at=unprocessed_from_ts or TimestampMS(0), reason=_interruption_reason(e),
                )
            if invalidated := planner.matched_transfers.invalidated_matches:
                return invalidated
        cost_basis_pass.uk.plan()
        return None

    send_ws_every = msg_aggregator.how_many_events_per_ws(total_events)
    interrupted: _CostBasisInterruption | None = None
    record_failure = True  # unless the pass ends or is cancelled
    try:
        if cost_basis_pass.uk is not None:
            if isinstance(planned := plan_uk_matches(), dict):
                record_failure = False
                return planned
            if planned is not None:
                _finalize_processing(
                    database, int(modification_ts_at_start or 0), interrupted=planned,
                )
                record_failure = False
                return False
            if from_ts:
                with database.conn.read_ctx() as cursor:
                    if (earlier := cost_basis_pass.uk.changed_sale(cursor, from_ts)) is not None:
                        record_failure = False
                        return earlier
            forks = pending_forks(start_ts, ignored_asset_ids)
        for idx, event in enumerate(events):
            max_seen_ts = max(max_seen_ts, event.timestamp)
            try:
                apply_event(cost_basis_pass, idx, event)
            except (NoPriceForGivenTimestamp, RemoteError) as e:
                log.warning('Stopping cost basis processing at event %s: %s', event.identifier, e)
                interrupted = _CostBasisInterruption(
                    at=cost_basis_pass.progress_limit(event.timestamp),
                    reason=_interruption_reason(e),
                )
                break

            if retained_acb and event.identifier is not None:
                # A shared transfer processes both rows at the surviving event.
                retained_ids = (event.identifier,) if (
                    shared := prepared.prefork_transfers.get(event.identifier)
                ) is None else shared.event_ids()
                for retained_id in retained_ids:
                    for bucket, direction, depleted in retained_acb.pop(retained_id, ()):
                        cost_basis_pass.acb_resets.discard(cost_basis_pass.lots.pool_key(bucket))
                        if direction == CostBasisDirection.RECEIVE.value and not depleted:
                            cost_basis_pass.track_acb_receipt(bucket, event.timestamp, retained_id)
                        else:
                            cost_basis_pass.track_acb_spend(bucket, depleted)

            if invalidated := cost_basis_pass.matched_transfers.invalidated_matches:
                record_failure = False
                return invalidated

            events_since_interval += 1
            if idx % MIN_EVENTS_PROCESSED_TO_SLEEP == 0:
                time.sleep(0)

            if idx % send_ws_every == 0:
                msg_aggregator.add_message(
                    message_type=WSMessageType.PROGRESS_UPDATES,
                    data={
                        'subtype': str(ProgressUpdateSubType.HISTORICAL_BALANCE_PROCESSING),
                        'phase': str(HistoricalBalanceProcessingPhase.COST_BASIS),
                        'total': total_events,
                        'processed': idx,
                    },
                )

            next_min_ts = events[idx + 1].timestamp if idx + 1 < total_events else None
            if (canada := cost_basis_pass.canada) is not None and canada.unpriced_joins:
                # Finish discovering skipped mints together, without publishing estimates.
                # All earlier batches kept the affected loss window stale.
                if (
                    next_min_ts is None or len(canada.conditional_joins) == 0 or
                    next_min_ts > canada.conditional_joins[0]
                ):
                    break
                cost_basis_pass.rows.clear()
                cost_basis_pass.pending_issues.clear()
                checkpoint()
                continue
            if (
                (checkpoint_ts := _checkpoint_ts(
                    cost_basis_pass=cost_basis_pass,
                    max_seen_ts=max_seen_ts,
                    next_min_ts=next_min_ts,
                    events_since_checkpoint=events_since_interval,
                )) is not None or
                len(cost_basis_pass.rows) >= COST_BASIS_BATCH_SIZE
            ):
                processed_ts: TimestampMS | None = None
                with database.user_write() as write_cursor:
                    issues_manager.check_accounting_revision()
                    _write_rows(
                        write_cursor=write_cursor,
                        rows=cost_basis_pass.rows,
                        from_ts=from_ts,
                        first_batch_written=first_batch_written,
                        match_snapshot=snapshot_to_write,
                        collections_revision=collections_revision_to_write,
                    )
                    if checkpoint_ts is not None:
                        apply_forks(cost_basis_pass, checkpoint_ts - 1)
                        _write_checkpoint(
                            write_cursor=write_cursor,
                            cost_basis_pass=cost_basis_pass,
                            timestamp=checkpoint_ts,
                            events_since_interval=0,
                            replace_timestamp=restored_terminal_ts,
                        )
                        restored_terminal_ts = None
                        events_since_interval = 0
                    next_idx = idx + 1
                    if next_idx < total_events:
                        processed_ts = cost_basis_pass.progress_limit(events[next_idx].timestamp)
                        _record_progress(
                            write_cursor=write_cursor,
                            processed_ts=processed_ts,
                            modification_ts_at_start=modification_ts_at_start,
                        )
                first_batch_written, cost_basis_pass.rows = True, []
                _write_cost_basis_issues(database, cost_basis_pass)
                if processed_ts is not None and (
                    resolved_from_ts is None or processed_ts > resolved_from_ts
                ):
                    _resolve_cost_basis_issues(
                        database=database,
                        cost_basis_pass=cost_basis_pass,
                        from_ts=resolved_from_ts,
                        to_ts=processed_ts,
                    )
                    resolved_from_ts = processed_ts
                checkpoint()  # cancellation checkpoint of the cost basis processing loop

        if (canada := cost_basis_pass.canada) is not None and canada.unpriced_joins:
            if replay is not None:
                canada.unpriced_joins.update(replay.missing)
            record_failure = False
            return _UnpricedJoins(
                canada.unpriced_joins, prepared.prices, modification_ts_at_start,
            )

        # A terminal checkpoint may follow the last real event. Date it after the last
        # inherited lot so a backfill before that fork cannot reuse the snapshot.
        can_checkpoint = interrupted is None and not cost_basis_pass.has_pending_pair
        if can_checkpoint:
            max_seen_ts = max(max_seen_ts, apply_forks(cost_basis_pass, ASSET_FORKS[-1].timestamp))

        with database.user_write() as write_cursor:  # also when empty, to drop the replaced rows
            issues_manager.check_accounting_revision()
            _write_rows(
                write_cursor=write_cursor,
                rows=cost_basis_pass.rows,
                from_ts=from_ts,
                first_batch_written=first_batch_written,
                match_snapshot=snapshot_to_write,
                collections_revision=collections_revision_to_write,
            )
            if can_checkpoint and (total_events != 0 or max_seen_ts != 0):
                _write_checkpoint(
                    write_cursor=write_cursor,
                    cost_basis_pass=cost_basis_pass,
                    timestamp=TimestampMS(max_seen_ts + 1),
                    events_since_interval=(
                        0 if events_since_interval >= COST_BASIS_CHECKPOINT_INTERVAL
                        else events_since_interval
                    ),
                    replace_timestamp=restored_terminal_ts,
                )
        _write_cost_basis_issues(database, cost_basis_pass)
        if interrupted is not None:
            if resolved_from_ts is None or interrupted.at > resolved_from_ts:
                _resolve_cost_basis_issues(
                    database=database,
                    cost_basis_pass=cost_basis_pass,
                    from_ts=resolved_from_ts,
                    to_ts=interrupted.at,
                )
        else:
            _resolve_cost_basis_issues(
                database=database,
                cost_basis_pass=cost_basis_pass,
                from_ts=resolved_from_ts,
                to_ts=None,
            )
            _detect_unmatched_exchange_transfer_issues(
                database=database,
                issues_manager=issues_manager,
                ignored_asset_ids=ignored_asset_ids,
                ignored_action_ids=ignored_action_ids,
                asset_movement_time_range=settings.asset_movement_time_range,
            )

        _finalize_processing(
            database=database,
            modification_ts_at_start=(
                None if modification_ts_at_start is None else int(modification_ts_at_start)
            ),
            interrupted=interrupted,
            serialized_single_exchange_labels=serialized_single_exchange_labels,
        )
        record_failure = False
    except StaleHistoryError as e:
        _abort_stale_pass(database, from_ts)
        record_failure = False
        if isinstance(e, AccountingInputsChanged):
            raise
        return False
    except TaskCancelledError:
        record_failure = False  # what the pass committed is resumed as it is
        raise
    finally:
        if record_failure:
            _record_failure(
                database=database,
                cost_basis_pass=cost_basis_pass,
                modification_ts_at_start=modification_ts_at_start,
                from_ts=from_ts,
            )

    if interrupted is not None:
        return False

    msg_aggregator.add_message(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.HISTORICAL_BALANCE_PROCESSING),
            'phase': str(HistoricalBalanceProcessingPhase.COST_BASIS),
            'total': total_events,
            'processed': total_events,
        },
    )
    log.debug('Completed cost basis processing of %s events', total_events)
    return True


def process_balances_and_cost_basis(
        database: DBHandler,
        msg_aggregator: MessagesAggregator,
        from_ts: TimestampMS | None = None,
        chains_aggregator: ChainsAggregator | None = None,
        skip_balances: bool = False,
) -> bool | None:
    """Process the historical balances and then the cost basis of the history events.

    The balances go first since their pass can still add events. `from_ts` only scopes the
    balances, the cost basis has its own stale marker. The completion of the balance
    processing is announced once the cost basis is done too, so that the progress that is
    shown covers both. Returns None if the requested pass is already running.
    """
    ran = True
    try:
        if skip_balances:
            if (processed := process_cost_basis(
                database=database,
                msg_aggregator=msg_aggregator,
            )) is None:
                ran = False
                return None
            return processed

        if (processed := process_historical_balances(
            database=database,
            msg_aggregator=msg_aggregator,
            from_ts=from_ts,
            chains_aggregator=chains_aggregator,
            notify_completion=False,
        )) is None:
            ran = False
            return None

        if not processed:
            return False

        process_cost_basis(
            database=database,
            msg_aggregator=msg_aggregator,
        )
        return processed
    finally:
        if ran:
            msg_aggregator.add_message(
                message_type=WSMessageType.HISTORICAL_BALANCE_PROCESSING_COMPLETED,
                data={},
            )
