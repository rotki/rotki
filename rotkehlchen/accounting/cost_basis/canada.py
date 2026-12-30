"""Canadian adjusted cost base (ACB) and superficial losses on taxable capital property.

Dates are calendar dates in Toronto. A pool represents one taxpayer's identical property.
There is no inference of affiliated persons, registered accounts or rights to acquire.
"""
import json
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Final, Literal
from zoneinfo import ZoneInfo

from rotkehlchen.accounting.cost_basis.canada_aave import AAVE_V2_CLAIM, AaveV2Claims
from rotkehlchen.accounting.cost_basis.eth2 import ValidatorPrincipal, validator_eth2_bucket
from rotkehlchen.accounting.cost_basis.lots import (
    ACB_POOL_DEPLETED,
    BASIS_DEPENDENCY_EVENT_IDS,
    ETH2_PRINCIPAL_LOT_IDS,
    ETH2_REWARD_AMOUNT,
    BasisSource,
    SharedAverageCost,
    is_undated_transfer,
)
from rotkehlchen.accounting.cost_basis.pools import (
    ASSET_MOVEMENT_TRANSIT_LOCATION,
    BASIS_TRANSFER_TRANSIT_LOCATION,
    pool_filter,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import CPT_EIGENLAYER
from rotkehlchen.chain.ethereum.modules.eth2.constants import UNKNOWN_VALIDATOR_INDEX
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.extrafi.constants import CPT_EXTRAFI
from rotkehlchen.constants import DAY_IN_SECONDS, ZERO
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntryType,
    is_protocol_liquidation_debt_settlement,
)
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.tasks.historical_balances import (
    STAKING_REWARD_PROTOCOLS,
    Bucket,
    is_harvest_exit,
    staking_reward,
)
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from rotkehlchen.accounting.cost_basis.lots import BucketLots
    from rotkehlchen.accounting.cost_basis.matched_transfers import MatchedTransferState
    from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
    from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.data_issues.types import PendingPoolReceipts
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.history.forks import AssetFork

SUPERFICIAL_LOSS: Final = 'superficial_loss'
LOSS_PRICE_LINK: Final = 'loss_price_link'
PENDING_POOL_PRICES: Final = 'pending_pool_prices'
POOL_PRICE_WINDOW: Final = 'pool_price_window'
POOL_PRICE_ORDER: Final = 'pool_price_order'
type PoolPriceWindow = Literal['purchase', 'holding']
_WINDOW: Final = 30
_EPOCH_DAY: Final = date(1970, 1, 1).toordinal()
_MS_PER_DAY: Final = DAY_IN_SECONDS * 1000
_TIMEZONE: Final = 'America/Toronto'
_CLAIM_PREFIXES: Final = (f'{CPT_EIGENLAYER}:delayed:', f'{CPT_EXTRAFI}:')


def _shared_property(bucket: Bucket) -> bool:
    """Distinct reserve claims and delayed withdrawal requests carry their own basis."""
    return (
        bucket.location not in (
            ASSET_MOVEMENT_TRANSIT_LOCATION, BASIS_TRANSFER_TRANSIT_LOCATION,
        ) and
        bucket.protocol not in (AAVE_V2_CLAIM, CPT_EIGENLAYER, CPT_EXTRAFI) and
        (bucket.protocol is None or not bucket.protocol.startswith(_CLAIM_PREFIXES))
    )


def canada_pool(bucket: Bucket) -> Bucket:
    """Group shared property under its asset for the report's upstream price lookup."""
    return Bucket('', None, None, bucket.asset) if _shared_property(bucket) else bucket


def canada_pool_filter(pool: Bucket) -> tuple[str, tuple[str | None, ...]]:
    """Internal reserve/queue names are written on public rows under the protocol name."""
    if not _shared_property(pool):
        return pool_filter(pool)

    return (
        'asset = ? AND (protocol IS NULL OR protocol NOT IN (?, ?, ?))',
        (pool.asset, AAVE_V2_CLAIM, CPT_EIGENLAYER, CPT_EXTRAFI),
    )


def _day(timestamp: int) -> int:
    try:
        return datetime.fromtimestamp(timestamp // 1000, tz=ZoneInfo(_TIMEZONE)).date().toordinal()
    except (ValueError, OverflowError, OSError):
        # The history API accepts dates outside datetime's range. Preserve ordering in UTC.
        return _EPOCH_DAY + timestamp // _MS_PER_DAY


def _window_start(timestamp: int) -> int:
    """Local midnight 30 days earlier. A window crossing DST need not span 61 * 24 hours."""
    start = _day(timestamp) - _WINDOW
    if start < _EPOCH_DAY:
        return 0
    if start > date.max.toordinal():
        return (start - _EPOCH_DAY) * _MS_PER_DAY
    return int(datetime.combine(
        date.fromordinal(start), time.min, tzinfo=ZoneInfo(_TIMEZONE),
    ).timestamp()) * 1000


def earliest_affected_sale(cursor: DBCursor, timestamp: int) -> TimestampMS:
    """A later change can alter both repurchases and closing holdings of an earlier sale.

    A priced loss with no denial may have gained a replacement. Missing selling fees
    and acquisition prices can also turn apparent gains into losses. At a sell-out
    a new replacement needs to recover the price history of the depleted pool.
    An earlier sale's own window cannot include the changed quantity, so rewind once.
    """
    if cursor.execute(
        "SELECT 1 FROM settings WHERE name = 'cost_basis_method' AND value = 'canada'",
    ).fetchone() is not None and (row := cursor.execute(
        'SELECT timestamp FROM event_cost_basis '
        'WHERE timestamp >= ? AND timestamp < ? '
        "AND is_taxable=1 AND direction='spend' AND (proceeds IS NULL "
        f"OR json_extract(lots_consumed_json, '$[0].{SUPERFICIAL_LOSS}') IS NOT NULL "
        f"OR json_extract(lots_consumed_json, '$[0].{ACB_POOL_DEPLETED}') "
        f"OR json_extract(lots_consumed_json, '$[0].{BASIS_DEPENDENCY_EVENT_IDS}') IS NOT NULL) "
        'ORDER BY timestamp LIMIT 1', (_window_start(timestamp), timestamp),
    ).fetchone()) is not None:
        return TimestampMS(row[0])
    return TimestampMS(timestamp)


@dataclass(slots=True)
class _DayEnd:
    day: int
    acquired: FVal
    held: FVal
    last_purchase: int | None = None


@dataclass(frozen=True, slots=True)
class _DeferredLoss:
    through_day: int
    amount: FVal
    sale_id: int


@dataclass(slots=True)
class _PoolQuote:
    event_id: int
    timestamp: int
    order: int
    day: int
    consumers: set[int] = field(default_factory=set)


class CanadianPoolPrices:
    """Share missing pool inputs across sales in the same report.

    An earlier undistributed receipt can change average cost even outside the replacement
    window. A later receipt can only change a qualifying loss. Both are prefixes of the
    same time-ordered quotes. Each spend points to the end of its prefix, then a reverse
    pass links all the quotes to their consumers without enumerating every pair.
    """

    def __init__(self, cursor: DBCursor) -> None:
        self._quotes: dict[tuple[str, str], list[_PoolQuote]] = {}
        for event_id, timestamp, raw in cursor.execute(
            'SELECT event_identifier, ts_start, '
            "json_extract(payload_json, '$.pool_receipts', '$.pool_receipt_order') "
            'FROM data_issues WHERE kind=? AND state IN (?, ?, ?) '
            'AND event_identifier IS NOT NULL '
            "AND json_type(payload_json, '$.pool_receipts')='object'",
            (IssueKind.MISSING_PRICE.value, *OPEN_ISSUE_STATES),
        ):
            day = _day(timestamp)
            assets, positions = json.loads(raw)
            for asset, kind in assets.items():
                self._quotes.setdefault((asset, kind), []).append(
                    _PoolQuote(event_id, timestamp, (positions or {}).get(asset, 0), day),
                )
        for quotes in self._quotes.values():
            quotes.sort(key=attrgetter('timestamp', 'order'))

    def add_spend(
            self,
            pool: Bucket,
            event_id: int,
            timestamp: int,
            lots_json: str | None,
    ) -> None:
        if len(self._quotes) == 0 or not _shared_property(pool):
            return

        metadata = (
            json.loads(lots_json)[0] if lots_json and (
                POOL_PRICE_WINDOW in lots_json or POOL_PRICE_ORDER in lots_json
            ) else {}
        )
        window = metadata.get(POOL_PRICE_WINDOW)
        for kind in ('purchase', 'transfer'):
            if (quotes := self._quotes.get((pool.asset, kind))) is None:
                continue
            if window == 'holding' or (window == 'purchase' and kind == 'purchase'):
                end = bisect_right(quotes, _day(timestamp) + _WINDOW, key=attrgetter('day'))
            else:
                end = bisect_right(
                    quotes, (timestamp, metadata.get(POOL_PRICE_ORDER, 0)),
                    key=attrgetter('timestamp', 'order'),
                )
            if end > 0:
                quotes[end - 1].consumers.add(event_id)

    def link(
            self,
            sources: set[int],
            dependencies: PnlPriceDependencies | None,
    ) -> None:
        for quotes in self._quotes.values():
            active = False
            group = None
            for quote in reversed(quotes):
                if quote.consumers:
                    active = True
                    if dependencies is not None:
                        group = dependencies.share_price_consumers(quote.consumers, group)
                if active:
                    sources.add(quote.event_id)
                    if group is not None and dependencies is not None:
                        dependencies.price_consumers[quote.event_id].add(group)


class CanadianACB:
    """Index quantities once, before applying disposals. Only eventful days occupy space.

    Cumulative acquisitions and closing holdings allow overlapping windows to be queried
    independently in logarithmic time. A denied loss changes the cost of the pool, never
    its quantity, so later sales can use the adjusted cost without a second pricing pass.
    """

    def __init__(self, lots: BucketLots[Bucket]) -> None:
        self.lots = lots
        self.transfers: set[int] = set()
        self.excluded: set[int] = set()
        self.suppressed: set[int] = set()
        self.aave = AaveV2Claims(lots)
        self.aave_exchanges: dict[int, HistoryBaseEntry | None] = {}
        self.aave_interest: dict[int, FVal] = {}
        self._days: dict[str, list[_DayEnd]] = {}
        self.pending_pool_receipts: dict[int, PendingPoolReceipts] = {}
        self.pool_receipt_order: dict[int, dict[str, int]] = {}
        self.pool_spend_order: dict[int, int] = {}
        self._skipped_receipts: dict[int, tuple[str, Sequence[int]]] = {}
        self.conditional_joins: list[TimestampMS] = []
        self.unpriced_joins: dict[int, list[int]] = {}
        self._unpriced: dict[tuple[str, bool], dict[int, TimestampMS]] = {}
        self._pending: dict[str, _DeferredLoss] = {}
        self._opening: dict[str, int] = {}
        self._pools: defaultdict[str, SharedAverageCost] = defaultdict(SharedAverageCost)
        self.retained_losses: dict[int, FVal] = {}
        self._retained_receipts: dict[int, tuple[Bucket, FVal]] = {}
        self.lots.shared_acb = self._pool

    def _pool(self, bucket: Bucket) -> SharedAverageCost | None:
        """Keep protocol quantities and provenance separate while sharing the per-asset ACB."""
        return self._pools[bucket.asset] if _shared_property(bucket) else None

    def quantity(self, asset: str) -> FVal:
        return self._pools[asset].amount

    def pool_quantity(self, bucket: Bucket) -> FVal:
        """A separate reserve can drain while the liquid asset still has a balance."""
        if _shared_property(bucket):
            return self.quantity(bucket.asset)
        return self.lots.amount_remaining(bucket)

    def _record(
            self,
            asset: str,
            day: int,
            change: FVal,
            purchase_id: int | None = None,
            purchased: FVal | None = None,
    ) -> None:
        days = self._days.setdefault(asset, [])
        if not days:
            days.append(_DayEnd(day, ZERO, self.quantity(asset)))
        elif days[-1].day != day:
            days.append(_DayEnd(day, days[-1].acquired, days[-1].held, days[-1].last_purchase))
        if purchase_id is not None:
            days[-1].last_purchase = purchase_id
            days[-1].acquired += change if purchased is None else purchased
        days[-1].held = max(ZERO, days[-1].held + change)

    def load_prior_receipts(
            self,
            cursor: DBCursor,
            start_ts: TimestampMS,
            from_ts: TimestampMS,
    ) -> None:
        """Load the checkpoint's trailing purchases and receipts to replay without pricing."""
        for (
            event_id, location, label, protocol, asset, timestamp, amount, source, entry,
            event_type, subtype,
        ) in cursor.execute(
            'SELECT c.event_identifier, c.location, c.location_label, c.protocol, c.asset, '
            'c.timestamp, CASE WHEN '
            f"json_array_length(c.lots_consumed_json, '$.{ETH2_PRINCIPAL_LOT_IDS}') > 0 "
            f"THEN json_extract(c.lots_consumed_json, '$.{ETH2_REWARD_AMOUNT}') "
            'ELSE h.amount END, c.basis_source, h.entry_type, h.type, h.subtype '
            'FROM event_cost_basis c JOIN history_events h ON c.event_identifier = h.identifier '
            "WHERE c.timestamp >= ? AND c.timestamp < ? AND c.direction = 'receive' "
            'AND c.lot_created_id IS NOT NULL ORDER BY c.timestamp, c.id',
            (_window_start(start_ts), from_ts),
        ):
            bucket = Bucket(location, label, protocol, asset)
            purchased = ZERO if (
                source == BasisSource.TRANSFER_IN.value or
                entry == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize_for_db() or
                is_undated_transfer(
                    HistoryEventType.deserialize(event_type),
                    HistoryEventSubType.deserialize(subtype),
                )
            ) else FVal(amount)
            if timestamp >= start_ts:
                self._retained_receipts[event_id] = (bucket, purchased)
            elif purchased > ZERO:
                self._record(asset, _day(timestamp), ZERO, event_id, purchased)

    def limit_progress(self, progress: TimestampMS, start: TimestampMS) -> TimestampMS:
        """Keep a loss stale until all carried mints in its window have been verified.

        The fallback to market weights depends on actual lot debits. Checkpoints can
        still be saved, but an interrupted pass must restart before a provisional loss.
        """
        while self.conditional_joins and self.conditional_joins[-1] < progress:
            self.conditional_joins.pop()
        if len(self.conditional_joins) == 0:
            return progress
        return min(progress, max(start, TimestampMS(_window_start(self.conditional_joins[-1]))))

    def exclude_unrecorded_receipts(self, receipts: set[int]) -> None:
        """A skipped distribution has no retained lot and must not inflate closing units."""
        self.excluded.update(receipts.difference(self._retained_receipts))

    def exclude_unpriced_receipt(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            price_ids: Sequence[int],
    ) -> None:
        """A missing pool weight suppresses the receipt, but can change an earlier loss."""
        assert event.identifier is not None
        self.excluded.add(event.identifier)
        purchase = event.identifier not in self.transfers
        days = self._unpriced.setdefault((bucket.asset, purchase), {})
        day = _day(event.timestamp)
        days[day] = max(event.timestamp, days.get(day, event.timestamp))
        self._skipped_receipts[event.identifier] = (bucket.asset, price_ids)
        for price_id in price_ids:
            self.pending_pool_receipts.setdefault(price_id, {})[bucket.asset] = (
                'purchase' if purchase else 'transfer'
            )

    def replay_receipt(self, event: HistoryBaseEntry) -> None:
        """Kept rows do not visit add_row, but must restore their opening and adjustments."""
        if event.identifier is not None and (
            receipt := self._retained_receipts.pop(event.identifier, None)
        ) is not None:
            self.on_receipt(receipt[0], event, receipt[1])

    def register_transfer(
            self,
            legs: Sequence[HistoryBaseEntry],
            ignored_asset_ids: set[str],
    ) -> None:
        """Ignoring one side suppresses the entire basis transfer."""
        target = (
            self.excluded if any(leg.asset.identifier in ignored_asset_ids for leg in legs)
            else self.transfers
        )
        target.update(leg.identifier for leg in legs if leg.identifier is not None)

        if (
            target is self.transfers and len(legs) == 2 and
            isinstance(leg := legs[0], EvmEvent) and leg.counterparty == CPT_AAVE_V2 and
            leg.location_label and leg.identifier is not None and
            leg.event_subtype == HistoryEventSubType.RETURN_WRAPPED and
            legs[1].event_subtype == HistoryEventSubType.REDEEM_WRAPPED
        ):
            self.aave_exchanges[leg.identifier] = legs[1]

    def register_aave_exchange(self, event: HistoryBaseEntry, rules: CostBasisRules) -> None:
        """A missing aToken leg can be inferred only for the default reserve treatment."""
        if (
            not isinstance(event, EvmEvent) or event.counterparty != CPT_AAVE_V2 or
            not event.location_label or event.identifier is None
        ):
            return
        if (rule := rules.get(event)) is not None and (
            rule.taxable or rule.count_entire_amount_spend or rule.count_cost_basis_pnl or
            rule.accounting_treatment != TxAccountingTreatment.BASIS_TRANSFER
        ):
            return
        self.aave_exchanges[event.identifier] = None

    def _index_claim_move(
            self,
            event: HistoryBaseEntry,
            source: Bucket,
            destination: Bucket,
            amount: FVal,
    ) -> None:
        """A newly identified aToken becomes available without a second purchase."""
        day = _day(event.timestamp)
        if _shared_property(source):
            self._record(source.asset, day, -amount)
        self._record(destination.asset, day, amount)

    def _index_stake(
            self,
            event: HistoryBaseEntry,
            day: int,
            source: Bucket,
            destination: Bucket,
            stakes: dict[Bucket, FVal],
            harvest_principals: Mapping[int, FVal],
    ) -> None:
        """Mirror mixed withdrawals, including principal migrated into a stake on another chain."""
        if destination.protocol in STAKING_REWARD_PROTOCOLS:
            if destination not in stakes:
                stakes[destination] = self.lots.amount_remaining(destination)
            stakes[destination] += event.amount
        if source.protocol not in STAKING_REWARD_PROTOCOLS:
            return

        if source not in stakes and self.lots.has_bucket(source):
            stakes[source] = self.lots.amount_remaining(source)
        reward = staking_reward(
            event, source, stakes.get(source), self.lots.settings.negative_balance_dust_threshold,
            harvest_principals,
        )
        staked = stakes.get(source, ZERO)
        moved = staked if is_harvest_exit(event, source) else min(staked, event.amount)
        stakes[source] = staked - moved
        if source.asset != destination.asset:
            self._record(source.asset, day, -moved)
            change = event.amount
        else:
            change = event.amount - moved
        if change != ZERO:
            self._record(
                destination.asset, day, change,
                event.identifier if reward > ZERO else None, reward,
            )

    def index_events(
            self,
            events: Sequence[HistoryBaseEntry],
            event_buckets: Callable[[HistoryBaseEntry, bool], Sequence[tuple[Bucket, EventDirection]]],  # noqa: E501
            treat_eth2_as_eth: bool,
            ignored_asset_ids: set[str],
            matched_transfers: MatchedTransferState,
            validators: ValidatorPrincipal,
            ignore_staking_receipt: Callable[[HistoryBaseEntry], bool],
            harvest_principals: Mapping[int, FVal],
            forks: list[AssetFork],
            blocked: set[Bucket],
    ) -> None:
        """Follow the pass's normalized buckets and reserved transfer legs, without pricing."""
        principal = ValidatorPrincipal(validators.validator_types)
        principal.restore_state(validators.serialize_state())
        aave = self.aave.for_index(self._index_claim_move)
        rewards: dict[int, FVal] = {}
        stakes: dict[Bucket, FVal] = {}
        last_skip = None
        order = 0
        for idx, event in enumerate(events):
            # Fork snapshots precede events at the same instant. They carry existing units.
            while forks and forks[0].timestamp <= event.timestamp:
                fork = forks.pop(0)
                parent = self._days.get(fork.parent)
                inherited = parent[-1].held if parent else self.quantity(fork.parent)
                if inherited > ZERO:
                    self._record(fork.child, _day(fork.timestamp), inherited)

            if (event_id := event.identifier) is None:
                continue
            # Use final replay order, including any block and transaction reordering.
            # A checkpoint never splits a timestamp. Only its tied spends need a marker.
            if skipped := self._skipped_receipts.get(event_id):
                asset, price_ids = skipped
                order = order + 1 if last_skip == event.timestamp else 1
                last_skip = event.timestamp
                for price_id in price_ids:
                    self.pool_receipt_order.setdefault(price_id, {}).setdefault(asset, order)
            elif last_skip == event.timestamp:
                self.pool_spend_order[event_id] = order

            if (
                event_id in self.excluded or
                event_id in self.suppressed or
                event.asset.identifier in ignored_asset_ids or ignore_staking_receipt(event) or
                is_protocol_liquidation_debt_settlement(event)
            ):
                continue
            if event.event_type == HistoryEventType.INFORMATIONAL and (
                principal.handle_informational_event(event, is_stale=False)
            ):
                continue
            if event.amount == ZERO:
                continue

            directions = event_buckets(event, treat_eth2_as_eth)
            validator = (
                validator_eth2_bucket(event.validator_index)
                if isinstance(event, EthDepositEvent | EthWithdrawalEvent) and
                event.validator_index != UNKNOWN_VALIDATOR_INDEX else None
            )
            if event.amount < ZERO:
                blocked.update(bucket for bucket, _ in directions)
                if validator is not None:
                    blocked.add(validator)
                continue
            if (
                not directions or (validator is not None and validator in blocked) or
                (blocked and any(bucket in blocked for bucket, _ in directions))
            ):
                continue

            day = _day(event.timestamp)
            match = matched_transfers.get_match(event_id)
            if match is not None and matched_transfers.is_pooled(match):
                # The shared wallet pool stays intact in transit, only an arrival fee reduces it.
                if event_id in match.in_id_set:
                    fee = match.move_amount_for_in(event_id) - event.amount
                    if fee > ZERO:
                        self._record(directions[0][0].asset, day, -fee)
                continue

            if (
                isinstance(event, EthDepositEvent) and
                event.validator_index != UNKNOWN_VALIDATOR_INDEX
            ):
                principal.record_deposit(event)
                continue
            if isinstance(event, EthWithdrawalEvent):
                if event.is_exit_or_blocknumber == 0:
                    principal.prebuffer_requests(events, idx)
                validator_type = (
                    ValidatorType.DISTRIBUTING if validators.validator_types is None
                    else validators.validator_types.get(event.validator_index)
                )
                if validator_type is not None:
                    tracked = principal.tracked_principal(event.validator_index)
                    original, drain = principal.withdrawal_principal(event, validator_type)
                    reward = max(ZERO, event.amount - original)
                    moved = tracked if drain else min(tracked, original)
                    self._record(
                        directions[0][0].asset, day, event.amount - moved,
                        event_id if reward > ZERO else None, reward,
                    )
                    continue

            outgoing = event.amount
            if len(directions) == 1 and match is None:
                bucket, direction = directions[0]
                if event_id in self.aave_exchanges:
                    destination = None
                    if (receipt := self.aave_exchanges[event_id]) is not None:
                        incoming = event_buckets(receipt, treat_eth2_as_eth)
                        if len(incoming) != 1 or (destination := incoming[0][0]) in blocked:
                            continue
                    move = aave.exchange(event, bucket, receipt, destination)
                    if _shared_property(move.source):
                        self._record(move.source.asset, day, -move.covered)
                    if receipt is None and _shared_property(move.destination):
                        self._record(
                            move.destination.asset, day, event.amount,
                            event_id if move.interest > ZERO else None, move.interest,
                        )
                    elif (
                        receipt is not None and receipt.identifier is not None and
                        receipt.identifier in self.transfers
                    ):
                        # The OUT leg already updated the claim. An explicitly repriced
                        # receipt still enters as an ordinary acquisition below.
                        rewards[receipt.identifier] = move.interest
                    continue
                if (interest := rewards.pop(event_id, None)) is not None:
                    self._record(
                        bucket.asset, day, event.amount, event_id if interest > ZERO else None,
                        interest,
                    )
                    continue
                if direction == EventDirection.IN:
                    aave.receive(event, bucket)
                else:
                    outgoing = aave.debit(event, bucket)

            if len(directions) == 2 and all(_shared_property(bucket) for bucket, _ in directions):
                (source, first), (destination, _) = directions
                if first == EventDirection.IN:
                    source, destination = destination, source
                if source.protocol in STAKING_REWARD_PROTOCOLS or (
                    source.asset == destination.asset and
                    destination.protocol in STAKING_REWARD_PROTOCOLS
                ):
                    self._index_stake(
                        event, day, source, destination, stakes, harvest_principals,
                    )
                    continue
                if source.asset == destination.asset:
                    if event.event_type == HistoryEventType.TRANSFER:
                        _, unknown = aave.transfer(event, source, destination)
                        if unknown > ZERO:
                            self._record(destination.asset, day, unknown)
                    continue

            for bucket, direction in directions:
                if not _shared_property(bucket):
                    continue
                if direction == EventDirection.OUT:
                    self._record(bucket.asset, day, -outgoing)
                else:
                    acquisition = (
                        len(directions) == 1 and match is None and
                        event_id not in self.transfers and not isinstance(event, AssetMovement) and
                        not is_undated_transfer(event.event_type, event.event_subtype)
                    )
                    self._record(
                        bucket.asset, day, event.amount, event_id if acquisition else None,
                    )

    def _replacement_units(
            self,
            bucket: Bucket,
            timestamp: TimestampMS,
            sold: FVal,
            trace_prices: bool,
    ) -> tuple[FVal, PoolPriceWindow | None]:
        """Return min(S, P, B) and which future receipts could increase it."""
        if not (days := self._days.get(bucket.asset)) or not _shared_property(bucket):
            return ZERO, None

        day = _day(timestamp)
        before = bisect_right(days, day - _WINDOW - 1, key=attrgetter('day'))
        end = days[bisect_right(days, day + _WINDOW, key=attrgetter('day')) - 1]
        # CRA 2005-0150811E5: a partial disposal of the initial purchase alone does
        # not constitute a replacement. A second purchase can be on either side of the sale.
        purchased = ZERO if end.last_purchase == self._opening.get(bucket.asset) else (
            end.acquired - (days[before - 1].acquired if before else ZERO)
        )
        # CRA 2004-0073011E5: closing holdings include older identical property.
        units = min(sold, purchased, end.held)
        if not trace_prices or units == sold or len(self._unpriced) == 0:
            return units, None

        # A purchase can raise both P and B. A principal return can only raise B,
        # so it matters only when a qualifying purchase exceeds closing holdings.
        for purchase in (True, False):
            if not purchase and purchased <= units:
                break
            if (pending := self._unpriced.get((bucket.asset, purchase))) and any(
                date_ in pending and pending[date_] >= timestamp
                for date_ in range(day, day + _WINDOW + 1)
            ):
                return units, 'holding' if purchased > units else 'purchase'
        return units, None

    def loss_adjustment(
            self,
            bucket: Bucket,
            event: HistoryBaseEntry,
            sold: FVal,
            basis: FVal,
            proceeds: FVal | None,
            check_price_inputs: bool,
    ) -> tuple[FVal | None, bool, PoolPriceWindow | None]:
        """Return the denied loss, downstream price link and unresolved pool inputs.

        Separate expenses never enter the capital loss. Missing sale and fee prices can
        affect the next disposal even when today's estimated loss is zero or unknown.
        """
        loss = None if proceeds is None else basis - proceeds
        if loss is not None and loss <= ZERO and not check_price_inputs:
            return None, False, None

        units, window = self._replacement_units(
            bucket, event.timestamp, sold, loss is not None and loss > ZERO,
        )
        denied = None
        if loss is not None and loss > ZERO:
            denied = loss if units == sold else loss * units / sold
        if linked := units > ZERO or window is not None:
            self.defer(bucket, event, denied or ZERO)
        return denied, linked, window

    def defer(self, bucket: Bucket, event: HistoryBaseEntry, denied: FVal) -> None:
        """A zero amount can still link an unpriced sale to its replacement."""
        if self.quantity(bucket.asset) > ZERO:
            if denied > ZERO:
                self._pools[bucket.asset].basis += denied
        else:
            assert event.identifier is not None
            self._pending[bucket.asset] = _DeferredLoss(
                _day(event.timestamp) + _WINDOW, denied, event.identifier,
            )

    def on_receipt(
            self,
            bucket: Bucket,
            event: HistoryBaseEntry,
            purchased: FVal,
    ) -> _DeferredLoss | None:
        """A transfer can restore ownership even though it is not itself a purchase."""
        assert event.identifier is not None
        if not _shared_property(bucket) or (held := self.quantity(bucket.asset)) == ZERO:
            return None
        if purchased > ZERO and not is_undated_transfer(event.event_type, event.event_subtype):
            if held == purchased:
                self._opening[bucket.asset] = event.identifier
            else:
                self._opening.pop(bucket.asset, None)

        if (
            (pending := self._pending.pop(bucket.asset, None)) is None or
            _day(event.timestamp) > pending.through_day
        ):
            return None
        if pending.amount > ZERO:
            self._pools[bucket.asset].basis += pending.amount
        return pending

    def serialize_state(self) -> dict[str, Any]:
        return {
            # Reconstructing the total from each custodian's rounded share loses precision.
            'pools': {
                asset: (str(pool.amount.num), str(pool.basis.num))
                for asset, pool in self._pools.items() if pool.amount > ZERO
            },
            **self.aave.checkpoint(),
            'opening': self._opening,
            'pending': [
                (asset, loss.through_day, str(loss.amount), loss.sale_id)
                for asset, loss in self._pending.items()
            ],
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        if 'pools' not in state:
            raise DeserializationError('Checkpoint predates shared Canadian ACB totals')
        self._pools = defaultdict(SharedAverageCost, {
            asset: SharedAverageCost(FVal(amount), FVal(basis))
            for asset, (amount, basis) in state['pools'].items()
        })
        self.aave.restore(state)
        self._opening = state['opening']
        self._pending = {
            asset: _DeferredLoss(day, FVal(loss), sale_id)
            for asset, day, loss, sale_id in state['pending']
        }
