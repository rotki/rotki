"""Measure LP performance independently of wallet movements and taxable lot treatment."""
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from eth_utils import to_checksum_address

from rotkehlchen.accounting.cost_basis.liquidity_pools import (
    group_liquidity_pool_operations,
    lp_transaction_order,
)
from rotkehlchen.accounting.cost_basis.uniswap import (
    NFT_POOLS,
    POSITION_LEGS,
    PositionChange,
    position_changes,
)
from rotkehlchen.api.websockets.typedefs import UserMessageEntry
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.types import AssetFlag
from rotkehlchen.chain.ethereum.modules.oneinch.liquidity.constants import CPT_ONEINCH_LIQUIDITY
from rotkehlchen.chain.ethereum.modules.sushiswap.constants import CPT_SUSHISWAP
from rotkehlchen.chain.evm.decoding.across.constants import CPT_ACROSS
from rotkehlchen.chain.evm.decoding.balancer.constants import BALANCER_VERSION_MAPPING
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.hop.constants import CPT_HOP
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V1
from rotkehlchen.chain.evm.protocol_constants import LP_TOKEN_AS_POOL_PROTOCOLS
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.constants import (
    COST_BASIS_CALCULATION_VERSION,
    HISTORY_MAPPING_KEY_STATE,
    LP_PROFIT_EXTRA_DATA_KEY,
    LP_PROFIT_STALE_FLAG,
    HistoryMappingState,
)
from rotkehlchen.db.filtering import DBMultiStringFilter, DBNestedFilter, EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.liquidity_pools import DBLiquidityPools
from rotkehlchen.errors.cause import TRANSIENT_FAILURE_CAUSES, FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.types import LiquidityPoolProfitCalculationMethod
from rotkehlchen.user_messages import LocalDbProblem
from rotkehlchen.utils.misc import ts_ms_to_sec

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.price import PriceHistorian
    from rotkehlchen.types import ChainID, ChecksumEvmAddress
    from rotkehlchen.user_messages import MessagesAggregator

LP_PROFIT_TASK_ID: Final = 'liquidity_pool_profit_processing'
_PROCESSED: Final = 'lp_profit_processed_revision'
_PROTOCOLS: Final = {
    *NFT_POOLS, *BALANCER_VERSION_MAPPING, *LP_TOKEN_AS_POOL_PROTOCOLS, CPT_CURVE, CPT_UNISWAP_V1,
    CPT_SUSHISWAP, CPT_ONEINCH_LIQUIDITY, CPT_ACROSS, CPT_HOP,
}
_WRAPPED: Final = {
    (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED): ('join', False),
    (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED): ('join', True),
    (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED): ('exit', True),
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED): ('exit', False),
}
_PLAIN: Final = {
    (HistoryEventType.DEPOSIT, HistoryEventSubType.NONE): True,
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.NONE): False,
    (HistoryEventType.SPEND, HistoryEventSubType.NONE): True,
    (HistoryEventType.RECEIVE, HistoryEventSubType.NONE): False,
    (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_ASSET): True,
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REMOVE_ASSET): False,
}


@dataclass(slots=True)
class LPProfitGap:
    group_identifier: str
    reason: str
    operation_id: str
    unmatched_shares: FVal = ZERO


@dataclass(slots=True)
class LPProfitProcessingResult:
    generated_events: list[EvmEvent] = field(default_factory=list)
    gaps: list[LPProfitGap] = field(default_factory=list)
    unmatched_exposures: dict[int, dict[str, FVal]] = field(default_factory=dict)
    transient_failure_cause: FailureCause | None = None
    processed_revision: str | None = None


@dataclass(slots=True)
class _Position:
    total_shares: FVal = ZERO
    total_entry_value: FVal = ZERO
    deposited_tokens: dict[str, FVal] = field(default_factory=dict)
    has_missing_entry_prices: bool = False

    def add(self, other: _Position) -> None:
        self.total_shares += other.total_shares
        self.total_entry_value += other.total_entry_value
        self.has_missing_entry_prices |= other.has_missing_entry_prices
        for asset, amount in other.deposited_tokens.items():
            self.deposited_tokens[asset] = self.deposited_tokens.get(asset, ZERO) + amount

    def take(self, shares: FVal) -> _Position:
        """Remove the same fraction of each entry leg for an exit or share transfer."""
        fraction = min(shares / self.total_shares, ONE)
        taken = _Position(
            total_shares=min(shares, self.total_shares),
            total_entry_value=self.total_entry_value * fraction,
            deposited_tokens={a: q * fraction for a, q in self.deposited_tokens.items()},
            has_missing_entry_prices=self.has_missing_entry_prices,
        )
        self.total_shares -= taken.total_shares
        self.total_entry_value -= taken.total_entry_value
        if self.total_shares == ZERO:
            self.deposited_tokens.clear()
            self.has_missing_entry_prices = False
        else:
            for asset, amount in taken.deposited_tokens.items():
                self.deposited_tokens[asset] -= amount
        return taken


@dataclass(slots=True)
class _Operation:
    protocol: str
    pool_id: str
    operation_id: str
    kind: str
    shares: list[EvmEvent] = field(default_factory=list)
    tokens: list[EvmEvent] = field(default_factory=list)
    incomplete: bool = False
    position: PositionChange | None = None

    @property
    def anchor(self) -> EvmEvent:
        """A position update has real token legs but no NFT movement."""
        if self.shares:
            return self.shares[0]
        return min(
            self.tokens,
            key=lambda leg: (leg.asset.identifier, leg.amount, leg.sequence_index),
        )

    @property
    def share_asset(self) -> Asset:
        return Asset(self.position.token) if self.position is not None else self.shares[0].asset


def is_token_mode_comparable(
        attributable_deposited: dict[str, FVal],
        withdrawn_by_asset: dict[str, FVal],
        rebasing_assets: frozenset[str] | None = None,
) -> bool:
    """Require identical nonempty, non-rebasing assets with positive quantities.

    All pairs of redemption ratios must differ by at most 5% of the larger ratio.
    Comparing the two extremes suffices and is independent of token denominations.
    """
    if not attributable_deposited or attributable_deposited.keys() != withdrawn_by_asset.keys():
        return False

    if rebasing_assets is None:
        rebasing_assets = GlobalDBHandler.get_asset_ids_with_flag(AssetFlag.REBASING)
    if not rebasing_assets.isdisjoint(attributable_deposited):
        return False

    ratios = []
    for asset, amount in attributable_deposited.items():
        if amount <= ZERO or withdrawn_by_asset[asset] <= ZERO:
            return False
        ratios.append(withdrawn_by_asset[asset] / amount)

    return min(ratios) >= max(ratios) * FVal('0.95')


def _operations(
        cursor: DBCursor,
        events: list[EvmEvent],
        pools: dict[tuple[int, ChecksumEvmAddress], ChecksumEvmAddress],
        ignored_assets: set[str],
        protocol: str | None,
        result: LPProfitProcessingResult,
) -> list[_Operation]:
    """Identify and validate LP operations using the shared grouping rules."""
    grouped = group_liquidity_pool_operations(
        events, ignored_assets, pools, position_changes(cursor, events),
    )
    unique_ops = []
    seen: set[int] = set()
    for idx in sorted(grouped):
        grouped_op = grouped[idx]
        if (op_id := id(grouped_op)) not in seen:
            seen.add(op_id)
            unique_ops.append(grouped_op)

    operations = []
    pool_ids: dict[tuple, set[str]] = defaultdict(set)
    for grouped_op in unique_ops:
        if (
            not grouped_op.protocol or
            (grouped_op.source == 'wrapped' and grouped_op.protocol not in _PROTOCOLS) or
            (protocol is not None and grouped_op.protocol != protocol)
        ):
            continue

        raw_shares = (
            grouped_op.out_events if grouped_op.operation_type == 'exit' else grouped_op.in_events
        )
        raw_tokens = (
            grouped_op.in_events if grouped_op.operation_type == 'exit' else grouped_op.out_events
        )
        shares = [leg for leg in raw_shares if isinstance(leg, EvmEvent)]
        tokens = [leg for leg in raw_tokens if isinstance(leg, EvmEvent)]
        pool_id = grouped_op.pool_id or grouped_op.lp_token or grouped_op.pool_address or ''
        if not grouped_op.is_complete:
            # An incomplete exit still burned shares. Keep it on the timeline so it consumes
            # those shares without creating a profit/loss adjustment.
            if (
                grouped_op.operation_type == 'exit' and
                grouped_op.missing_reason != 'ambiguous_pool' and
                len(shares) != 0 and
                len({leg.asset.identifier for leg in shares}) == 1 and
                all(leg.amount > ZERO for leg in shares) and
                shares[0].asset.identifier not in ignored_assets
            ):
                op = _Operation(
                    protocol=grouped_op.protocol,
                    pool_id=pool_id,
                    operation_id=grouped_op.operation_id,
                    kind='exit',
                    shares=shares,
                    tokens=tokens,
                    incomplete=True,
                )
                share_event = shares[0]
                if op.pool_id and op.pool_id != share_event.asset.identifier:
                    pool_ids[share_event.location, op.protocol, share_event.asset.identifier].add(
                        op.pool_id,
                    )
                operations.append(op)
            else:
                result.gaps.append(LPProfitGap(
                    (shares or tokens)[0].group_identifier,
                    'incomplete_operation',
                    grouped_op.operation_id,
                ))
            continue

        op = _Operation(
            protocol=grouped_op.protocol,
            pool_id=pool_id,
            operation_id=grouped_op.operation_id,
            kind=grouped_op.operation_type,
            shares=shares,
            tokens=tokens,
            position=grouped_op.position,
        )
        if op.pool_id and op.pool_id != op.share_asset.identifier:
            pool_ids[op.anchor.location, op.protocol, op.share_asset.identifier].add(
                op.pool_id,
            )
        operations.append(op)

    # Old decodes only identify the share token. Use an explicit pool ID across the
    # whole history when that mapping is unambiguous, never a shared vault address.
    for op in operations:
        token = op.share_asset.identifier
        if not op.pool_id or op.pool_id == token:
            ids = pool_ids.get((op.anchor.location, op.protocol, token))
            op.pool_id = next(iter(ids)) if ids and len(ids) == 1 else token

    return operations


type _Movement = _Operation | EvmEvent


def _share_event(item: _Movement) -> EvmEvent:
    return item if isinstance(item, EvmEvent) else item.anchor


def _replay_order(
        cursor: DBCursor,
        timeline: list[_Movement],
) -> set[int]:
    """Resolve ties only within a chain and share token, keeping transaction legs together."""
    batches: defaultdict[tuple, list[_Movement]] = defaultdict(list)
    for item in timeline:
        event = _share_event(item)
        asset = item.asset if isinstance(item, EvmEvent) else item.share_asset
        batches[event.timestamp, event.location, asset.identifier].append(item)

    ambiguous: set[int] = set()
    timeline.clear()
    for key in sorted(batches):
        batch = batches[key]
        if len(batch) == 1:
            timeline.extend(batch)
            continue

        order = lp_transaction_order(cursor, [_share_event(item) for item in batch])
        if order is None:
            # Distinct protocols and owners have independent positions unless a transfer
            # moves inventory between them. Never invent an order for competing debits.
            positions: defaultdict[tuple, list[_Movement]] = defaultdict(list)
            for item in batch:
                if isinstance(item, EvmEvent):
                    positions = defaultdict(list, {(): batch})
                    break
                positions[item.anchor.location_label, item.protocol, item.pool_id].append(item)
            for movements in positions.values():
                if len({_share_event(item).group_identifier for item in movements}) > 1:
                    ambiguous.update(map(id, movements))
            batch.sort(key=lambda item: _share_event(item).sequence_index)
        else:
            batch.sort(key=lambda item: (
                order[_share_event(item).group_identifier], _share_event(item).sequence_index,
            ))
        timeline.extend(batch)

    return ambiguous


def _share_transfers(
        cursor: DBCursor,
        history: DBHistoryEvents,
        operations: list[_Operation],
) -> list[EvmEvent]:
    if not operations:
        return []

    transfers = history.get_history_events_internal(
        cursor=cursor,
        filter_query=EvmEventFilterQuery.make(
            assets=tuple({op.share_asset for op in operations}),
            type_and_subtype_combinations=[
                (HistoryEventType.SPEND, HistoryEventSubType.NONE),
                (HistoryEventType.TRANSFER, HistoryEventSubType.NONE),
                (HistoryEventType.TRADE, HistoryEventSubType.SPEND),
                (HistoryEventType.MULTI_TRADE, HistoryEventSubType.SPEND),
            ],
            exclude_ignored_actions=True,
        ),
    )
    if not transfers:
        return []

    # Plain user-pool joins and exits were already grouped above.
    grouped = {
        leg.identifier for op in operations for leg in (*op.shares, *op.tokens)
        if leg.event_subtype == HistoryEventSubType.NONE
    }
    return [event for event in transfers if event.identifier not in grouped]


type _Positions = defaultdict[
    tuple[str, str | None, str], defaultdict[tuple[str, str], _Position],
]


def _transfer_shares(
        event: EvmEvent,
        positions: _Positions,
        accounts: set[tuple[str, str]],
) -> None:
    # The outgoing leg carries the entry history. A matching receive must not add it again,
    # and a standalone receive has no known entry to attribute to a later exit.
    is_trade = event.event_type in (HistoryEventType.TRADE, HistoryEventType.MULTI_TRADE)
    if event.amount <= ZERO or (
        not is_trade and event.address is not None and event.address == event.location_label
    ):
        return

    token = event.asset.identifier
    sender = positions.get((event.location, event.location_label, token))
    if not sender or (total := sum((p.total_shares for p in sender.values()), ZERO)) == ZERO:
        return

    internal = not is_trade and event.address is not None and (
        event.event_type == HistoryEventType.TRANSFER or
        (location_to_chain(event.location).value, event.address) in accounts
    )
    for pool, position in sender.items():
        if position.total_shares == ZERO:
            continue
        # A fungible share may have been acquired through multiple protocols.
        shares = min(event.amount, total)
        if position.total_shares != total:
            shares = position.total_shares * (shares / total)
        moved = position.take(shares)
        if internal:
            positions[event.location, event.address, token][pool].add(moved)


class _TransientPriceFailure(Exception):
    """Retry the whole replay without disturbing previously priced exits."""

    def __init__(self, cause: FailureCause) -> None:
        super().__init__(cause.value)
        self.cause = cause


def _value(
        historian: PriceHistorian,
        currency: Asset,
        amounts: dict[str, FVal],
        event: EvmEvent,
) -> FVal | None:
    total = ZERO
    for asset, amount in sorted(amounts.items()):
        try:
            price = ONE if asset == currency.identifier else historian.query_historical_price(
                from_asset=Asset(asset),
                to_asset=currency,
                timestamp=ts_ms_to_sec(event.timestamp),
            )
        except RemoteError as e:
            raise _TransientPriceFailure(e.cause) from e
        except NoPriceForGivenTimestamp as e:
            if (
                e.rate_limited or e.remote_error or
                getattr(e, 'cause', None) in TRANSIENT_FAILURE_CAUSES
            ):
                cause = FailureCause.RATE_LIMITED if e.rate_limited else FailureCause.NETWORK
                raise _TransientPriceFailure(cause) from e
            return None
        except PriceQueryUnsupportedAsset:
            return None

        if price <= ZERO:
            return None
        total += amount * price
    return total


def _process_operation(
        op: _Operation,
        position: _Position,
        historian: PriceHistorian,
        settings: DBSettings,
        rebasing: frozenset[str],
        result: LPProfitProcessingResult,
) -> None:
    event = op.anchor
    assert event.identifier is not None
    shares = sum((leg.amount for leg in op.shares), ZERO)
    amounts: dict[str, FVal] = defaultdict(lambda: ZERO)
    for leg in op.tokens:
        amounts[leg.asset.identifier] += leg.amount

    currency = settings.main_currency
    method = settings.lp_profit_calculation_method
    if op.position is not None and op.position.empty_burn:
        if position.total_shares > ZERO:
            position.take(shares)
        return
    if op.position is not None and position.total_shares == ZERO:
        result.gaps.append(LPProfitGap(
            event.group_identifier, 'unmatched_shares', op.operation_id,
        ))
        return
    if op.kind == 'join':
        value = (
            ZERO if method == LiquidityPoolProfitCalculationMethod.TOKEN
            else _value(historian, currency, amounts, event)
        )
        position.add(_Position(
            total_shares=shares,
            total_entry_value=value if value is not None else ZERO,
            deposited_tokens=amounts,
            has_missing_entry_prices=value is None,
        ))
        return

    if shares > position.total_shares:
        result.gaps.append(LPProfitGap(
            event.group_identifier, 'unmatched_shares', op.operation_id,
            shares - position.total_shares,
        ))
        if position.total_shares <= ZERO:
            return
        amounts = {a: q * position.total_shares / shares for a, q in amounts.items()}

    if op.position is not None:
        assert op.position.fraction is not None
        # The NFT stays in the wallet even when all its current liquidity is removed.
        retained = position.total_shares
        taken = position.take(retained * op.position.fraction)
        position.total_shares = retained
    else:
        taken = position.take(shares)
    deposited = taken.deposited_tokens
    token_mode = method == LiquidityPoolProfitCalculationMethod.TOKEN or (
        method == LiquidityPoolProfitCalculationMethod.HYBRID and
        is_token_mode_comparable(deposited, amounts, rebasing)
    )
    unmatched = {}
    if token_mode:
        if op.position is not None and op.position.fraction == ZERO:
            deposited = dict.fromkeys(amounts, ZERO)
        matched = (deposited.keys() & amounts.keys()) - rebasing
        deltas = {asset: amounts[asset] - deposited[asset] for asset in sorted(matched)}
        unmatched = {
            asset: amounts.get(asset, ZERO) - deposited.get(asset, ZERO)
            for asset in sorted((deposited.keys() | amounts.keys()) - matched)
        }
        if unmatched:
            result.unmatched_exposures[event.identifier] = unmatched
    else:
        if (
            (taken.has_missing_entry_prices and taken.total_shares != ZERO) or
            (value := _value(historian, currency, amounts, event)) is None
        ):
            result.gaps.append(LPProfitGap(
                event.group_identifier, 'missing_price', op.operation_id,
            ))
            return
        deltas = {currency.identifier: value - taken.total_entry_value}

    for asset, delta in deltas.items():
        if abs(delta) <= settings.negative_balance_dust_threshold:
            continue
        profit = delta > ZERO
        result.generated_events.append(EvmEvent(
            tx_ref=event.tx_ref,
            group_identifier=event.group_identifier,
            sequence_index=0,  # assigned under the writer lock
            location=event.location,
            location_label=event.location_label,
            timestamp=event.timestamp,
            event_type=HistoryEventType.RECEIVE if profit else HistoryEventType.LOSS,
            event_subtype=(
                HistoryEventSubType.REWARD if profit else
                HistoryEventSubType.LIQUIDITY_PROVISION_LOSS
            ),
            asset=Asset(asset),
            amount=abs(delta),
            counterparty=op.protocol,
            address=event.address,
            notes=f'Liquidity pool {"profit" if profit else "loss"} in {op.protocol}',
            extra_data={LP_PROFIT_EXTRA_DATA_KEY: {
                'task_id': LP_PROFIT_TASK_ID,
                'protocol': op.protocol,
                'pool_id': op.pool_id,
                'operation_id': op.operation_id,
                'exit_event_id': event.identifier,
                'method': method.serialize(),
                'resolved_mode': 'token' if token_mode else 'value',
                'unmatched_assets': {a: str(q) for a, q in unmatched.items()},
            }},
        ))


def _revision(cursor: DBCursor) -> tuple[str, str | None]:
    """Track cost-only invalidations such as price edits as well as history changes."""
    keys = (
        LP_PROFIT_STALE_FLAG, DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value,
        DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS.value,
        DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
    )
    values = dict(cursor.execute(
        'SELECT name, value FROM key_value_cache WHERE name IN (?, ?, ?, ?, ?)',
        (*keys, _PROCESSED),
    ))
    currency, ignored, pools = cursor.execute(
        "SELECT (SELECT value FROM settings WHERE name='main_currency'), "
        '(SELECT COUNT(*) FROM ignored_actions), (SELECT COUNT(*) FROM user_liquidity_pools)',
    ).fetchone()
    revision = ':'.join(str(values.get(name, 0)) for name in keys)
    return (
        f'{COST_BASIS_CALCULATION_VERSION}:{revision}:{currency}:{ignored}:{pools}',
        values.get(_PROCESSED),
    )


def lp_profit_revision(cursor: DBCursor) -> str:
    revision, _ = _revision(cursor)
    return revision


def lp_profit_processing_due(cursor: DBCursor) -> bool:
    revision, processed = _revision(cursor)
    return revision != processed


def _replace_adjustments(
        cursor: DBCursor,
        history: DBHistoryEvents,
        result: LPProfitProcessingResult,
        protocol: str | None,
        exit_ids: set[int] | None,
) -> None:
    """Diff by exit and asset. Preserve unchanged IDs even when another exit changes."""
    existing = history.get_history_events_internal(
        cursor=cursor,
        filter_query=EvmEventFilterQuery.make(
            state_markers=[HistoryMappingState.LP_PROFIT_ADJUSTMENT],
        ),
    )
    states = history.get_event_mapping_states(
        cursor=cursor, location=None,
        entry_identifiers=[e.identifier for e in existing if e.identifier is not None],
    )
    protected: dict[int, list[tuple[str, str | None]]] = defaultdict(list)
    obsolete = {}
    by_exit = {}
    for event in existing:
        data = (event.extra_data or {}).get(LP_PROFIT_EXTRA_DATA_KEY)
        if not isinstance(data, dict) or (
            protocol is not None and data.get('protocol') != protocol
        ):
            continue
        assert event.identifier is not None
        if not isinstance(exit_id := data.get('exit_event_id'), int):
            continue
        if exit_ids is not None and exit_id not in exit_ids:
            continue
        if HistoryMappingState.CUSTOMIZED in states[event.identifier]:
            protected[exit_id].append((event.asset.identifier, data.get('resolved_mode')))
        else:
            obsolete[event.identifier] = event
            by_exit[exit_id, event.asset.identifier] = event

    additions = []
    updated_timestamps = []
    kept = []
    for event in result.generated_events:
        assert event.extra_data is not None
        data = event.extra_data[LP_PROFIT_EXTRA_DATA_KEY]
        exit_id = data['exit_event_id']
        if exit_ids is not None and exit_id not in exit_ids:
            continue
        # A customized token leg supersedes that asset only. A different mode would
        # count the same exit again, so in that case preserve the override alone.
        if any(
            asset == event.asset.identifier or mode != data['resolved_mode']
            for asset, mode in protected.get(exit_id, ())
        ):
            continue
        kept.append(event)
        if (old := by_exit.get((exit_id, event.asset.identifier))) is not None:
            assert old.identifier is not None
            event.identifier, event.sequence_index = old.identifier, old.sequence_index
            del obsolete[old.identifier]
            if old != event:
                # A delete would cascade to the user's event-specific accounting rule.
                for _, update, bindings in event.serialize_for_db():
                    cursor.execute(f'{update} WHERE identifier=?', (*bindings, old.identifier))
                updated_timestamps.append(min(old.timestamp, event.timestamp))
        else:
            additions.append(event)
    result.generated_events = kept

    if len(additions) == 0 and len(obsolete) == 0 and len(updated_timestamps) == 0:
        return

    if obsolete:
        # The generic DELETE trigger invalidates wallets too. Restore their exact prior
        # markers in this same transaction since LP adjustments have no bucket effects.
        keys = (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
            DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value,
        )
        markers = list(cursor.execute(
            'SELECT name, value FROM key_value_cache WHERE name IN (?, ?)', keys,
        ))
        cursor.executemany('DELETE FROM history_events WHERE identifier=?', [
            (identifier,) for identifier in obsolete
        ])
        cursor.execute('DELETE FROM key_value_cache WHERE name IN (?, ?)', keys)
        cursor.executemany('INSERT INTO key_value_cache(name, value) VALUES (?, ?)', markers)

    last_index = {}
    for event in additions:
        group = event.group_identifier
        if group not in last_index:
            max_idx = cursor.execute(
                'SELECT MAX(sequence_index) FROM history_events WHERE group_identifier=?',
                (group,),
            ).fetchone()[0]
            last_index[group] = -1 if max_idx is None else max_idx
        last_index[group] += 1
        event.sequence_index = last_index[group]
        event.identifier = history.add_history_event(
            write_cursor=cursor,
            event=event,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.LP_PROFIT_ADJUSTMENT},
            skip_tracking=True,
        )
        if event.identifier is None:
            raise RuntimeError(f'Failed to insert LP adjustment for {group}')

    updated_timestamps.extend(event.timestamp for event in additions)
    updated_timestamps.extend(event.timestamp for event in obsolete.values())
    mark_stale_from_ts(
        write_cursor=cursor,
        from_ts=min(updated_timestamps),
        include_balances=False,
    )


def process_liquidity_pool_profits(
        database: DBHandler,
        price_historian: PriceHistorian,
        *,
        protocol: str | None = None,
        chain_id: ChainID | None = None,
        pool_address: ChecksumEvmAddress | None = None,
        msg_aggregator: MessagesAggregator | None = None,
        refresh_from_ts: int | None = None,
) -> LPProfitProcessingResult:
    """Replay all years for the requested scope. Never hold a DB lock during pricing."""
    if (chain_id is None) != (pool_address is None):
        raise ValueError('A user pool requires both a chain ID and a pool address')
    if chain_id is not None and pool_address is not None:
        pool_address = to_checksum_address(pool_address)
        protocol = f'user_pool:{chain_id.value}:{pool_address}'

    result = LPProfitProcessingResult()
    history = DBHistoryEvents(database)
    with database.conn.read_ctx() as cursor:
        revision, _ = _revision(cursor)
        exit_ids = None
        if refresh_from_ts is not None:
            # Cost basis can refresh a manually generated adjustment but may not opt
            # the user into generating rewards for other exits or protocols.
            exit_ids = {row[0] for row in cursor.execute(
                'SELECT json_extract(h.extra_data, ?) FROM history_events_mappings m '
                'JOIN history_events h ON h.identifier=m.parent_identifier '
                'WHERE m.name=? AND m.value=? AND h.timestamp>=? AND json_valid(h.extra_data) '
                'AND NOT EXISTS (SELECT 1 FROM history_events_mappings c WHERE '
                'c.parent_identifier=h.identifier AND c.name=m.name AND c.value=?)',
                (
                    f'$.{LP_PROFIT_EXTRA_DATA_KEY}.exit_event_id', HISTORY_MAPPING_KEY_STATE,
                    HistoryMappingState.LP_PROFIT_ADJUSTMENT.serialize_for_db(), refresh_from_ts,
                    HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                ),
            ) if isinstance(row[0], int)}
            if len(exit_ids) == 0:
                result.processed_revision = revision
                return result

        settings = database.get_settings(cursor)
        ignored_assets = database.get_ignored_asset_ids(cursor)
        pools: dict[tuple[int, ChecksumEvmAddress], ChecksumEvmAddress] = {}
        share_token_ids: set[str] = set()
        for pool in DBLiquidityPools(database).get_pools(cursor=cursor, chain_id=chain_id):
            if protocol is None or protocol == f'user_pool:{pool.chain_id.value}:{pool.address}':
                pools[pool.chain_id.value, pool.address] = pool.share_token_address
                share_token_ids.add(pool.lp_token_identifier)

        query = EvmEventFilterQuery.make(
            type_and_subtype_combinations=_WRAPPED.keys(),
            exclude_ignored_actions=True,
            counterparties=[protocol] if protocol is not None and len(pools) == 0 else None,
        )
        events = history.get_history_events_internal(cursor=cursor, filter_query=query)
        if pools:
            plain = EvmEventFilterQuery.make(
                type_and_subtype_combinations=_PLAIN.keys(),
                exclude_ignored_actions=True,
            )
            plain.filters.append(DBNestedFilter(and_op=False, filters=[
                DBMultiStringFilter(
                    and_op=True, column='address', values=list({addr for _, addr in pools}),
                ),
                DBMultiStringFilter(
                    and_op=True, column='asset', values=list(share_token_ids),
                ),
            ]))
            events.extend(history.get_history_events_internal(cursor=cursor, filter_query=plain))

        if protocol is None or protocol in NFT_POOLS:
            events.extend(history.get_history_events_internal(
                cursor=cursor,
                filter_query=EvmEventFilterQuery.make(
                    type_and_subtype_combinations=POSITION_LEGS,
                    counterparties=list(NFT_POOLS) if protocol is None else [protocol],
                    exclude_ignored_actions=True,
                ),
            ))
        operations = _operations(cursor, events, pools, ignored_assets, protocol, result)
        if exit_ids is not None:
            # Earlier exits and share transfers determine the remaining entry inventory.
            # Only quote histories that feed one of the affected exits.
            last_exit: dict[tuple[str, Asset], int] = {}
            for operation in operations:
                if operation.anchor.identifier in exit_ids:
                    key = (operation.anchor.location, operation.share_asset)
                    last_exit[key] = max(last_exit.get(key, 0), operation.anchor.timestamp)
            operations = [
                op for op in operations if op.anchor.timestamp <= last_exit.get(
                    (op.anchor.location, op.share_asset), -1,
                )
            ]
        transfers = _share_transfers(cursor, history, operations)
        accounts: set[tuple[str, str]] = set()
        if transfers:
            accounts = set(cursor.execute('SELECT blockchain, account FROM blockchain_accounts'))

        timeline: list[_Movement] = [*operations, *transfers]
        ambiguous = _replay_order(cursor, timeline)

    rebasing = GlobalDBHandler.get_asset_ids_with_flag(AssetFlag.REBASING)
    positions: _Positions = defaultdict(lambda: defaultdict(_Position))
    for op in timeline:
        checkpoint()
        if id(op) in ambiguous:
            share = _share_event(op)
            # A skipped burn or transfer must not leave the old shares available again.
            asset = op.asset if isinstance(op, EvmEvent) else op.share_asset
            positions.pop((share.location, share.location_label, asset.identifier), None)
            result.gaps.append(LPProfitGap(
                share.group_identifier, 'ambiguous_transaction_order',
                'transfer' if isinstance(op, EvmEvent) else op.operation_id,
            ))
            continue
        if isinstance(op, EvmEvent):
            _transfer_shares(op, positions, accounts)
            continue

        share = op.anchor
        token = op.share_asset.identifier
        if op.incomplete:
            result.gaps.append(LPProfitGap(
                share.group_identifier, 'incomplete_operation', op.operation_id,
            ))
            if token not in rebasing:
                position = positions[share.location, share.location_label, token][
                    op.protocol, op.pool_id,
                ]
                if position.total_shares > ZERO:
                    position.take(sum((leg.amount for leg in op.shares), ZERO))
            continue

        if token in rebasing:
            result.gaps.append(LPProfitGap(
                share.group_identifier, 'rebasing_shares', op.operation_id,
            ))
            continue
        position = positions[share.location, share.location_label, token][
            op.protocol, op.pool_id,
        ]
        try:
            _process_operation(op, position, price_historian, settings, rebasing, result)
        except _TransientPriceFailure as e:
            result.gaps.append(LPProfitGap(
                share.group_identifier, 'transient_price_failure', op.operation_id,
            ))
            result.transient_failure_cause = e.cause
            result.generated_events.clear()
            return result

    with database.conn.write_ctx() as cursor:
        current, processed = _revision(cursor)
        if current != revision:
            result.gaps.append(LPProfitGap('', 'concurrent_invalidation', ''))
            result.generated_events.clear()
            return result
        _replace_adjustments(cursor, history, result, protocol, exit_ids)
        # Adjustments themselves advance the cost basis marker.
        post_revision, _ = _revision(cursor)
        result.processed_revision = post_revision
        if protocol is None and exit_ids is None and processed != post_revision:
            cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                (_PROCESSED, post_revision),
            )

    if msg_aggregator is not None and (result.gaps or result.unmatched_exposures):
        details = ''.join(
            f'Exit {exit_id} (' + ', '.join(
                f'{"+" if amount > ZERO else ""}{amount} {asset}'
                for asset, amount in exposures.items()
            ) + '). '
            for exit_id, exposures in result.unmatched_exposures.items()
        )
        msg_aggregator.add_warning(
            f'Liquidity pool processing found {len(result.gaps)} gaps and '
            f'{len(result.unmatched_exposures)} exits with unmatched assets. '
            f'{details}Check deposit history, token prices and pool weights.',
            classification=LocalDbProblem(entry=UserMessageEntry.HISTORY_EVENT),
        )
    return result
