import logging
from collections import defaultdict
from contextlib import nullcontext
from itertools import groupby
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from rotkehlchen.accounting.constants import EVENT_CATEGORY_MAPPINGS
from rotkehlchen.assets.asset import LIABILITY_PROTOCOLS, Asset, is_liability_token
from rotkehlchen.balances.dust import clamp_dust_negative_balance
from rotkehlchen.balances.historical_debt import daily_loan_balances
from rotkehlchen.balances.streams import (
    apply_daily_streams,
    stale_stream_events,
    stale_stream_metrics,
    stream_boundaries,
    stream_deltas,
    stream_event_deltas,
)
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import DAY_IN_MILLISECONDS, DAY_IN_SECONDS, ZERO
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.event_metrics import BALANCE_REPLAY_SEQUENCE, latest_balance_metrics
from rotkehlchen.db.filtering import (
    HistoricalBalancesFilterQuery,
    HistoryEventFilterQuery,
)
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.misc import InputError, NotFoundError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntry,
    HistoryEvent,
    get_event_direction,
    is_protocol_liquidation_debt_settlement,
)
from rotkehlchen.history.events.structures.types import EventDirection, HistoryEventSubType
from rotkehlchen.history.streams import is_stream
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    EventMetricKey,
    EVMTxHash,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE, ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class HistoricalBalanceEntry(NamedTuple):
    location: LocationIdentifier
    location_label: str
    protocol: str | None
    asset: Asset
    amount: FVal


class HistoricalBalanceStop(NamedTuple):
    """The event from which the balance of an account and asset can no longer be trusted.

    `group_identifier` is null when the stopping event was deleted, and `issue_id` when the
    stop has no matching data issue.
    """
    event_identifier: int
    group_identifier: str | None
    issue_id: int | None
    issue_kind: IssueKind = IssueKind.NEGATIVE_BALANCE


class HistoricalBalanceSeriesEntry(NamedTuple):
    location: LocationIdentifier
    location_label: str
    protocol: str | None
    asset: Asset
    times: list[Timestamp]
    values: list[FVal]


class HistoricalNetValue(NamedTuple):
    balances: dict[Timestamp, dict[str, FVal]]
    debts: dict[Timestamp, dict[str, FVal]]
    liability_assets: list[str]
    processing_required: bool
    processing_stops: int
    stale: bool


def _netvalue_token_ids(exclude_spam: bool) -> tuple[set[str], set[str]]:
    """Read debt and spam identifiers in bulk, without resolving every historical asset."""
    with GlobalDBHandler().conn.read_snapshot_ctx() as cursor:
        liabilities = {
            identifier for identifier, protocol, symbol in cursor.execute(
                'SELECT identifier, protocol, symbol FROM evm_tokens '
                'JOIN common_asset_details USING(identifier) '
                f'WHERE protocol IN ({",".join("?" * len(LIABILITY_PROTOCOLS))})',
                LIABILITY_PROTOCOLS,
            ) if is_liability_token(protocol, symbol)
        }
        spam = {
            row[0] for row in cursor.execute(
                'SELECT identifier FROM evm_tokens WHERE protocol=? '
                'UNION ALL SELECT identifier FROM solana_tokens WHERE protocol=?',
                (SPAM_PROTOCOL, SPAM_PROTOCOL),
            )
        } if exclude_spam else set()
    return liabilities, spam


class HistoricalBalanceDivergenceEvent(NamedTuple):
    event_identifier: int | None
    group_identifier: str | None
    tx_hash: EVMTxHash | None
    timestamp: Timestamp
    block_number: int
    tracked_balance: FVal
    onchain_balance: FVal
    difference: FVal

    def serialize(self) -> dict[str, Any]:
        return {
            'event_identifier': self.event_identifier,
            'group_identifier': self.group_identifier,
            'tx_hash': None if self.tx_hash is None else str(self.tx_hash),
            'timestamp': self.timestamp,
            'block_number': self.block_number,
            'tracked_balance': str(self.tracked_balance),
            'onchain_balance': str(self.onchain_balance),
            'difference': str(self.difference),
        }


class HistoricalBalanceDivergenceProbe(NamedTuple):
    event_index: int
    event: HistoricalBalanceDivergenceEvent
    matches: bool


class HistoricalBalanceDivergenceResult(NamedTuple):
    status: Literal[
        'diverged',
        'diverged_from_start',
        'diverged_before_period',
        'no_divergence',
        'no_checkpoints',
    ]
    location: LocationIdentifier
    address: str
    asset: Asset
    total_events: int
    tolerance: FVal
    first_diverged: HistoricalBalanceDivergenceEvent | None
    last_matching: HistoricalBalanceDivergenceEvent | None
    probes: list[HistoricalBalanceDivergenceProbe]

    def serialize(self) -> dict[str, Any]:
        return {
            'status': self.status,
            'location': self.location,
            'address': self.address,
            'asset': self.asset.identifier,
            'total_events': self.total_events,
            'tolerance': str(self.tolerance),
            'first_diverged': self.first_diverged.serialize() if self.first_diverged else None,
            'last_matching': self.last_matching.serialize() if self.last_matching else None,
            'probes': [
                {'event_index': p.event_index, 'matches': p.matches, 'event': p.event.serialize()}
                for p in self.probes
            ],
        }


class _TrackedBalanceEvent(NamedTuple):
    event_identifier: int | None
    group_identifier: str | None
    tx_hash: EVMTxHash | None
    timestamp: Timestamp
    tracked_balance: FVal
    block_number: int | None


class HistoricalBalancesManager:
    """Processes historical events and calculates balances"""

    _neutral_balance_tracking_pairs: tuple[tuple[str, str], ...] = tuple(
        (event_type.serialize(), subtype.serialize())
        for event_type, subtypes in EVENT_CATEGORY_MAPPINGS.items()
        for subtype in subtypes
        if get_event_direction(event_type=event_type, event_subtype=subtype, for_balance_tracking=True) == EventDirection.NEUTRAL  # noqa: E501
    )

    def __init__(self, db: DBHandler) -> None:
        self.db = db

    def get_balances(
            self,
            filter_query: HistoricalBalancesFilterQuery,
            group_by_account: bool = False,
    ) -> tuple[bool, dict[Asset, FVal] | list[HistoricalBalanceEntry] | None]:
        """Get historical balances for all assets at a given timestamp.

        Returns a tuple of (processing_required, balances):
        - processing_required: True if events exist but haven't been processed yet
        - balances: When group_by_account is False, a dict of asset to total amount.
          When group_by_account is True, a list of per location/account/protocol/asset entries.
          A grouped result is empty after liquidation and None before the first metric.
        """
        filter_str, filter_bindings = filter_query.prepare()
        entries: list[HistoricalBalanceEntry] = []
        totals: dict[Asset, FVal] = {}
        with self.db.conn.read_snapshot_ctx() as cursor:
            visible = (
                f"{filter_str} AND asset NOT IN ("
                "SELECT value FROM multisettings WHERE name='ignored_asset')"
            )
            deltas = stream_deltas(
                cursor, filter_query.timestamp_filter.to_ts, visible, filter_bindings,
            )
            has_history = bool(deltas)
            for location, label, protocol, asset_id, value, _, _ in latest_balance_metrics(
                cursor, visible, filter_bindings,
            ):
                has_history = True
                amount = FVal(value)
                if deltas:
                    amount += deltas.pop((location, label, protocol, asset_id), ZERO)
                asset = Asset(asset_id)
                if group_by_account:
                    if amount > ZERO:
                        entries.append(HistoricalBalanceEntry(
                            location=LocationIdentifier(location),
                            location_label=label,
                            protocol=protocol,
                            asset=asset,
                            amount=amount,
                        ))
                else:
                    totals[asset] = totals.get(asset, ZERO) + amount

            # A first incoming stream can precede every ordinary wallet event.
            for (location, label, protocol, asset_id), amount in deltas.items():
                asset = Asset(asset_id)
                if group_by_account:
                    if amount > ZERO:
                        entries.append(HistoricalBalanceEntry(
                            LocationIdentifier(location), label, protocol, asset, amount,
                        ))
                else:
                    totals[asset] = totals.get(asset, ZERO) + amount

            processing_required = self._has_unprocessed_events(
                cursor=cursor,
                through=filter_query.timestamp_filter.to_ts,
                where_clause=filter_query.unprocessed_where_clause,
                bindings=filter_query.unprocessed_bindings,
            )

        if group_by_account:
            return processing_required, entries if has_history else None

        data = {
            asset: amount for asset, amount in totals.items() if amount > ZERO
        }
        return processing_required, data or None

    def get_balance_series(
            self,
            filter_query: HistoricalBalancesFilterQuery,
    ) -> tuple[bool, list[HistoricalBalanceSeriesEntry] | None]:
        """Get historical balance series per location/account/protocol/asset bucket.

        Points where a bucket was emptied are kept with a zero value, so a series shows when
        the asset left the bucket instead of holding its last positive balance. A bucket whose
        only points in the range are zero is kept too: it was emptied there, and a client that
        starts the series from the balance before the range needs that point to end the line.
        """
        filter_str, filter_bindings = filter_query.prepare()
        query_bindings: list = [EventMetricKey.BALANCE.serialize(), *filter_bindings]
        entries: list[HistoricalBalanceSeriesEntry] = []
        current_key: tuple[LocationIdentifier, str, str | None, Asset] | None = None
        times: list[Timestamp] = []
        values: list[FVal] = []
        with self.db.conn.read_snapshot_ctx() as cursor:
            cursor.execute(
                f"""SELECT location, location_label, protocol, asset, timestamp, metric_value
                FROM event_metrics em
                WHERE metric_key = ? {filter_str}
                AND asset NOT IN (SELECT value FROM multisettings WHERE name='ignored_asset')
                ORDER BY location, location_label, protocol, asset, timestamp,
                         sequence_index, event_identifier, id
                """,
                query_bindings,
            )
            for location_raw, location_label, protocol, asset_id, timestamp, amount in cursor:
                key = (
                    LocationIdentifier(location_raw),
                    location_label,
                    protocol,
                    Asset(asset_id),
                )
                if current_key is not None and key != current_key:
                    entries.append(HistoricalBalanceSeriesEntry(
                        location=current_key[0],
                        location_label=current_key[1],
                        protocol=current_key[2],
                        asset=current_key[3],
                        times=times,
                        values=values,
                    ))
                    times = []
                    values = []

                current_key = key
                times.append(ts_ms_to_sec(timestamp))
                values.append(FVal(amount))

            if current_key is not None:
                entries.append(HistoricalBalanceSeriesEntry(
                    location=current_key[0],
                    location_label=current_key[1],
                    protocol=current_key[2],
                    asset=current_key[3],
                    times=times,
                    values=values,
                ))

            if boundaries := stream_boundaries(cursor, filter_query):
                by_key = {(e.location, e.location_label, e.protocol, e.asset): e for e in entries}
                for key, points in boundaries.items():
                    if (entry := by_key.get(key)) is None:
                        entries.append(entry := HistoricalBalanceSeriesEntry(*key, [], []))
                    for at, value in points:
                        if not entry.times or entry.times[-1] < at:
                            entry.times.append(at)
                            entry.values.append(value)
                        elif entry.times[0] > at:
                            entry.times.insert(0, at)
                            entry.values.insert(0, value)

            return self._has_unprocessed_events(
                cursor=cursor,
                through=filter_query.timestamp_filter.to_ts,
                where_clause=filter_query.unprocessed_where_clause,
                bindings=filter_query.unprocessed_bindings,
            ), entries or None

    def get_held_assets(
            self,
            filter_query: HistoricalBalancesFilterQuery,
            include_ignored: bool = False,
    ) -> tuple[bool, list[str]]:
        """Return the sorted identifiers of every asset with a positive balance at any point
        in the matching buckets, including buckets whose latest balance is zero.
        Ignored assets are left out unless `include_ignored` is True.

        Returns a tuple of (processing_required, assets) where processing_required is True
        if matching events exist that haven't been processed yet.
        """
        filter_str, filter_bindings = filter_query.prepare()
        ignored_filter = '' if include_ignored else (
            "AND asset NOT IN (SELECT value FROM multisettings WHERE name='ignored_asset')"
        )
        with self.db.conn.read_snapshot_ctx() as cursor:
            assets = [row[0] for row in cursor.execute(
                f"""SELECT DISTINCT asset FROM event_metrics em
                WHERE metric_key = ? {filter_str} {ignored_filter}
                AND metric_value > 0
                ORDER BY asset
                """,
                [EventMetricKey.BALANCE.serialize(), *filter_bindings],
            )]

            if boundaries := stream_boundaries(cursor, filter_query):
                assets = sorted(set(assets) | {
                    key[3].identifier for key, points in boundaries.items()
                    if any(value > ZERO for _, value in points)
                })

            return self._has_unprocessed_events(
                cursor=cursor,
                through=filter_query.timestamp_filter.to_ts,
                where_clause=filter_query.unprocessed_where_clause,
                bindings=filter_query.unprocessed_bindings,
            ), assets

    def get_balances_at_events(
            self,
            event_identifiers: list[int],
    ) -> tuple[
        set[int],
        dict[int, list[HistoricalBalanceEntry]],
        dict[int, HistoricalBalanceStop],
    ]:
        """Read account-wide bucket snapshots in a batch, in historical processing order.

        Return the identifiers requiring processing, the buckets keyed by event identifier and,
        for each event at or after a processing stop of its account and asset, that stop. The
        processor applies no event to a stopped bucket, so the buckets of such an event hold
        the balance from before the stop and their sum is not the balance after the event.
        Raise NotFoundError if any requested event does not exist.
        """
        balances: dict[int, list[HistoricalBalanceEntry]] = {
            identifier: [] for identifier in event_identifiers
        }
        with self.db.conn.read_snapshot_ctx() as cursor:
            events = cursor.execute(
                f'SELECT he.identifier, he.location_label, he.asset, he.timestamp, '
                f'{BALANCE_REPLAY_SEQUENCE} FROM history_events he '
                f'WHERE he.identifier IN ({",".join("?" * len(balances))})',
                list(balances),
            ).fetchall()
            if missing := balances.keys() - {event[0] for event in events}:
                raise NotFoundError(f'Unknown history event identifiers: {sorted(missing)}')

            assets = {
                asset: Asset(asset).resolve_swapped_for().identifier
                for asset in {event[2] for event in events}
            }
            bindings = [
                value for identifier, label, asset, timestamp, sequence in events
                for value in (identifier, label, assets[asset], timestamp, sequence)
            ]
            requested = (
                'WITH requested(identifier, location_label, asset, timestamp, sequence_index) AS '
                f'(VALUES {",".join(["(?, ?, ?, ?, ?)"] * len(events))}) '
            )
            metric_key = EventMetricKey.BALANCE.serialize()
            deltas = stream_event_deltas(cursor, requested, bindings)
            cursor.execute(
                requested + """, scopes AS (
                    SELECT DISTINCT em.location, em.location_label, em.protocol, em.asset
                    FROM event_metrics em JOIN (
                        SELECT DISTINCT location_label, asset FROM requested
                    ) r ON em.location_label = r.location_label AND em.asset = r.asset
                    WHERE em.metric_key = ?
                    AND em.asset NOT IN (
                        SELECT value FROM multisettings WHERE name='ignored_asset'
                    )
                ), snapshots AS (
                    SELECT r.identifier, em.location, em.location_label,
                        NULLIF(em.protocol, '') AS protocol, em.asset, em.metric_value,
                        ROW_NUMBER() OVER (
                            PARTITION BY r.identifier, em.location, COALESCE(em.protocol, '')
                            ORDER BY em.timestamp DESC, em.sequence_index DESC,
                                em.event_identifier DESC, em.id DESC
                        ) AS rank
                    FROM requested r JOIN scopes s
                        ON s.location_label = r.location_label AND s.asset = r.asset
                    JOIN event_metrics em ON em.id = (
                        SELECT m.id FROM event_metrics m
                        WHERE m.metric_key = ? AND m.location = s.location
                            AND m.location_label = s.location_label AND m.protocol IS s.protocol
                            AND m.asset = s.asset AND m.timestamp <= r.timestamp
                            AND (m.timestamp, m.sequence_index, m.event_identifier)
                                <= (r.timestamp, r.sequence_index, r.identifier)
                        ORDER BY m.timestamp DESC, m.sequence_index DESC,
                            m.event_identifier DESC, m.id DESC LIMIT 1
                    )
                ) SELECT identifier, location, location_label, protocol, asset, metric_value
                    FROM snapshots WHERE rank = 1
                """,
                [*bindings, metric_key, metric_key],
            )
            for identifier, location, label, protocol, asset, amount in cursor:
                balance = FVal(amount)
                if deltas:
                    balance += deltas.pop((identifier, location, label, protocol, asset), ZERO)
                balances[identifier].append(HistoricalBalanceEntry(
                    location=LocationIdentifier(location),
                    location_label=label,
                    protocol=protocol,
                    asset=Asset(asset),
                    amount=balance,
                ))

            for (identifier, location, label, protocol, asset), delta in deltas.items():
                balances[identifier].append(HistoricalBalanceEntry(
                    LocationIdentifier(location), label, protocol, Asset(asset), delta,
                ))

            stops = self._get_stops_at_events(
                cursor=cursor,
                requested=requested,
                bindings=bindings,
            )
            stale, last_processing_ts, incomplete = self.db.get_static_caches(
                cursor=cursor,
                names=(
                    DBCacheStatic.STALE_BALANCES_FROM_TS,
                    DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
                    DBCacheStatic.INCOMPLETE_BALANCE_METRICS,
                ),
            )
            if incomplete is not None:
                return set(balances), balances, stops
            if last_processing_ts is None:
                unprocessed_from_ts = 0
            elif stale is None:
                return set(), balances, stops
            else:
                unprocessed_from_ts = int(stale)

            exclusions = ' OR '.join(
                ['(he.type = ? AND he.subtype = ?)'] * len(self._neutral_balance_tracking_pairs),
            )
            processing = {row[0] for row in cursor.execute(
                requested + f"""SELECT r.identifier FROM requested r WHERE EXISTS (
                    SELECT 1 FROM history_events he
                    WHERE he.location_label = r.location_label
                        AND he.asset = (
                            SELECT asset FROM history_events WHERE identifier = r.identifier
                        )
                        AND he.timestamp >= ? AND he.timestamp <= r.timestamp
                        AND (he.timestamp, {BALANCE_REPLAY_SEQUENCE}, he.identifier)
                            <= (r.timestamp, r.sequence_index, r.identifier)
                        AND he.ignored = 0 AND NOT ({exclusions})
                        AND he.asset NOT IN (
                            SELECT value FROM multisettings WHERE name='ignored_asset'
                        )
                        AND NOT EXISTS (
                            SELECT 1 FROM event_metrics em
                            WHERE em.event_identifier = he.identifier AND em.metric_key = ?
                        )
                )""",
                [*bindings, unprocessed_from_ts,
                 *[value for pair in self._neutral_balance_tracking_pairs for value in pair],
                 metric_key],
            )}
            if stale is not None:
                processing.update(stale_stream_events(cursor, requested, bindings, int(stale)))
        return processing, balances, stops

    @staticmethod
    def _get_stops_at_events(
            cursor: DBCursor,
            requested: str,
            bindings: list,
    ) -> dict[int, HistoricalBalanceStop]:
        """The earliest stop of its account and asset at or before each requested event.

        Any stopped bucket of the account and asset counts, since the snapshot of an event sums
        all of them. `requested` is the CTE of the requested events and `bindings` its values.
        A stop whose event was deleted has no sequence index left, so it is ordered by its
        timestamp alone. The issue is the stopping issue matching `s.issue_kind` for the
        stopping event in the stopped bucket, whatever its state: a dismissed issue still
        describes the stop, preferring active over dismissed over resolved.
        """
        stops: dict[int, HistoricalBalanceStop] = {}
        for (
            identifier,
            stop_event_identifier,
            group_identifier,
            issue_kind_raw,
            issue_id,
        ) in cursor.execute(
            requested + f"""SELECT r.identifier, s.event_identifier, he.group_identifier,
                s.issue_kind, (
                    SELECT di.id FROM data_issues di
                    WHERE di.kind = s.issue_kind AND di.event_identifier = s.event_identifier
                        AND di.location = s.location AND di.location_label = s.location_label
                        AND di.protocol = s.protocol AND di.asset = s.asset
                    ORDER BY CASE di.state WHEN ? THEN 2 WHEN ? THEN 1 ELSE 0 END ASC,
                        di.id DESC
                    LIMIT 1
                ) FROM requested r JOIN bucket_processing_stops s
                    ON s.location_label = r.location_label AND s.asset = r.asset
                LEFT JOIN history_events he ON he.identifier = s.event_identifier
                WHERE s.event_timestamp <= r.timestamp AND (
                    he.identifier IS NULL
                    OR (s.event_timestamp, {BALANCE_REPLAY_SEQUENCE}, he.identifier)
                        <= (r.timestamp, r.sequence_index, r.identifier)
                ) AND s.asset NOT IN (
                    SELECT value FROM multisettings WHERE name='ignored_asset'
                )
                ORDER BY s.event_timestamp DESC, {BALANCE_REPLAY_SEQUENCE} DESC,
                    s.event_identifier DESC
            """,
            [
                *bindings,
                IssueState.RESOLVED.value,
                IssueState.DISMISSED.value,
            ],
        ):  # ordered latest first, so the earliest stop of each event is the one that stays
            stops[identifier] = HistoricalBalanceStop(
                event_identifier=stop_event_identifier,
                group_identifier=group_identifier,
                issue_id=issue_id,
                issue_kind=IssueKind(issue_kind_raw),
            )

        return stops

    def find_onchain_balance_divergence(
            self,
            evm_manager: EvmManager,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            tolerance: FVal = ZERO,
            from_timestamp: Timestamp | None = None,
            to_timestamp: Timestamp | None = None,
    ) -> HistoricalBalanceDivergenceResult:
        """Find the first tracked wallet-balance event that disagrees with on-chain data.

        Uses the monotonic case this diagnostic targets: tracked and on-chain balance match up to
        a point, then remain diverged because a balance-changing event is missing or incorrect.
        The database scan is narrow to one chain/address/asset wallet bucket, while remote archive
        node probes are O(log n). Transient mismatches that later resolve are outside this search.
        When supplied, from_timestamp and to_timestamp are inclusive bounds in seconds. If
        from_timestamp is positive, the balance entering the period (at from_timestamp - 1) is
        checked first; if it already differs, the search stops with diverged_before_period. When
        to_timestamp falls after the last tracked checkpoint at or before it, the tracked balance
        at to_timestamp is also compared against the chain as the final point of the period.
        If no processed checkpoints exist at or before to_timestamp, returns no_checkpoints
        without making archive calls.

        May raise:
        - InputError for an invalid timestamp range or an ERC721 checkpoint, since balanceOf
          counts the whole collection.
        - RemoteError if block lookup or archive balance lookup fails.
        """
        if (
            from_timestamp is not None
            and to_timestamp is not None
            and from_timestamp > to_timestamp
        ):
            raise InputError('from_timestamp must not be after to_timestamp')

        location = location_from_chain_id(evm_chain)
        events = self._get_tracked_wallet_balance_events(
            evm_chain=evm_chain,
            location=location,
            address=address,
            asset=asset,
            to_timestamp=(
                None if to_timestamp is None else TimestampMS((to_timestamp + 1) * 1000 - 1)
            ),
        )
        if len(events) == 0:
            return HistoricalBalanceDivergenceResult(
                status='no_checkpoints',
                location=location,
                address=address,
                asset=asset,
                total_events=0,
                tolerance=tolerance,
                first_diverged=None,
                last_matching=None,
                probes=[],
            )

        token = (
            None
            if asset == evm_manager.node_inquirer.native_token
            else asset.resolve_to_evm_token()
        )
        if token is not None and token.token_kind == TokenKind.ERC721:
            raise InputError('ERC721 balanceOf counts the collection, not an individual token')

        period_end_event: _TrackedBalanceEvent | None = None
        if to_timestamp is not None and events[-1].timestamp < to_timestamp:
            period_end_event = _TrackedBalanceEvent(
                event_identifier=None,
                group_identifier=None,
                tx_hash=None,
                timestamp=to_timestamp,
                tracked_balance=events[-1].tracked_balance,
                block_number=None,
            )

        probes: list[HistoricalBalanceDivergenceProbe] = []
        probe_cache: dict[int, HistoricalBalanceDivergenceProbe] = {}

        if from_timestamp is not None and from_timestamp > 0:
            pre_period_event: _TrackedBalanceEvent | None = None
            period_events: list[_TrackedBalanceEvent] = []
            for event in events:
                if event.timestamp < from_timestamp:
                    pre_period_event = event
                else:
                    period_events.append(event)

            tracked_events_count = len(period_events)
            search_events = (
                [*period_events, period_end_event]
                if period_end_event is not None
                else period_events
            )

            start_probe = self._probe_onchain_balance_point(
                evm_manager=evm_manager,
                probes=probes,
                event_index=0,
                event_identifier=None,
                group_identifier=None,
                tx_hash=None,
                timestamp=Timestamp(from_timestamp - 1),
                block_number=None,
                tracked_balance=(
                    pre_period_event.tracked_balance if pre_period_event is not None else ZERO
                ),
                address=address,
                asset=asset,
                token=token,
                tolerance=tolerance,
            )
            if start_probe.matches is False:
                return HistoricalBalanceDivergenceResult(
                    status='diverged_before_period',
                    location=location,
                    address=address,
                    asset=asset,
                    total_events=tracked_events_count,
                    tolerance=tolerance,
                    first_diverged=start_probe.event,
                    last_matching=None,
                    probes=probes,
                )

            if len(search_events) == 0:
                return HistoricalBalanceDivergenceResult(
                    status='no_checkpoints',
                    location=location,
                    address=address,
                    asset=asset,
                    total_events=0,
                    tolerance=tolerance,
                    first_diverged=None,
                    last_matching=None,
                    probes=probes,
                )

            last_probe = self._probe_onchain_balance_divergence(
                evm_manager=evm_manager,
                events=search_events,
                probe_cache=probe_cache,
                probes=probes,
                index=len(search_events) - 1,
                address=address,
                asset=asset,
                token=token,
                tolerance=tolerance,
            )
            if last_probe.matches is True:
                return HistoricalBalanceDivergenceResult(
                    status='no_divergence',
                    location=location,
                    address=address,
                    asset=asset,
                    total_events=tracked_events_count,
                    tolerance=tolerance,
                    first_diverged=None,
                    last_matching=last_probe.event,
                    probes=probes,
                )

            low, high = -1, len(search_events) - 1
            last_matching = start_probe.event
            first_diverged = last_probe.event
        else:
            tracked_events_count = len(events)
            search_events = (
                [*events, period_end_event]
                if period_end_event is not None
                else events
            )

            last_probe = self._probe_onchain_balance_divergence(
                evm_manager=evm_manager,
                events=search_events,
                probe_cache=probe_cache,
                probes=probes,
                index=len(search_events) - 1,
                address=address,
                asset=asset,
                token=token,
                tolerance=tolerance,
            )
            if last_probe.matches is True:
                return HistoricalBalanceDivergenceResult(
                    status='no_divergence',
                    location=location,
                    address=address,
                    asset=asset,
                    total_events=tracked_events_count,
                    tolerance=tolerance,
                    first_diverged=None,
                    last_matching=last_probe.event,
                    probes=probes,
                )

            first_probe = self._probe_onchain_balance_divergence(
                evm_manager=evm_manager,
                events=search_events,
                probe_cache=probe_cache,
                probes=probes,
                index=0,
                address=address,
                asset=asset,
                token=token,
                tolerance=tolerance,
            )
            if first_probe.matches is False:
                return HistoricalBalanceDivergenceResult(
                    status='diverged_from_start',
                    location=location,
                    address=address,
                    asset=asset,
                    total_events=tracked_events_count,
                    tolerance=tolerance,
                    first_diverged=first_probe.event,
                    last_matching=None,
                    probes=probes,
                )

            low, high = 0, len(search_events) - 1
            last_matching = first_probe.event
            first_diverged = last_probe.event

        while low + 1 < high:
            mid = (low + high) // 2
            mid_probe = self._probe_onchain_balance_divergence(
                evm_manager=evm_manager,
                events=search_events,
                probe_cache=probe_cache,
                probes=probes,
                index=mid,
                address=address,
                asset=asset,
                token=token,
                tolerance=tolerance,
            )
            if mid_probe.matches:
                low = mid
                last_matching = mid_probe.event
            else:
                high = mid
                first_diverged = mid_probe.event

        return HistoricalBalanceDivergenceResult(
            status='diverged',
            location=location,
            address=address,
            asset=asset,
            total_events=tracked_events_count,
            tolerance=tolerance,
            first_diverged=first_diverged,
            last_matching=last_matching,
            probes=probes,
        )

    @classmethod
    def _probe_onchain_balance_divergence(
            cls,
            evm_manager: EvmManager,
            events: list[_TrackedBalanceEvent],
            probe_cache: dict[int, HistoricalBalanceDivergenceProbe],
            probes: list[HistoricalBalanceDivergenceProbe],
            index: int,
            address: ChecksumEvmAddress,
            asset: Asset,
            token: EvmToken | None,
            tolerance: FVal,
    ) -> HistoricalBalanceDivergenceProbe:
        if (cached_probe := probe_cache.get(index)) is not None:
            return cached_probe

        event = events[index]
        result = cls._probe_onchain_balance_point(
            evm_manager=evm_manager,
            probes=probes,
            event_index=index + 1,
            event_identifier=event.event_identifier,
            group_identifier=event.group_identifier,
            tx_hash=event.tx_hash,
            timestamp=event.timestamp,
            block_number=event.block_number,
            tracked_balance=event.tracked_balance,
            address=address,
            asset=asset,
            token=token,
            tolerance=tolerance,
        )
        probe_cache[index] = result
        return result

    @staticmethod
    def _probe_onchain_balance_point(
            evm_manager: EvmManager,
            probes: list[HistoricalBalanceDivergenceProbe],
            event_index: int,
            event_identifier: int | None,
            group_identifier: str | None,
            tx_hash: EVMTxHash | None,
            timestamp: Timestamp,
            block_number: int | None,
            tracked_balance: FVal,
            address: ChecksumEvmAddress,
            asset: Asset,
            token: EvmToken | None,
            tolerance: FVal,
    ) -> HistoricalBalanceDivergenceProbe:
        checkpoint()
        if block_number is None:
            block_number = evm_manager.node_inquirer.get_blocknumber_by_time(
                ts=timestamp,
            )

        try:
            onchain_balance = evm_manager.node_inquirer.query_archive_balance(
                address=address,
                block_number=block_number,
                token=token,
            )
        except RemoteError as e:
            raise RemoteError(
                f'Failed to query historical on-chain balance for {asset.identifier} '
                f'at block {block_number}',
                cause=e.cause,
            ) from e

        divergence_event = HistoricalBalanceDivergenceEvent(
            event_identifier=event_identifier,
            group_identifier=group_identifier,
            tx_hash=tx_hash,
            timestamp=timestamp,
            block_number=block_number,
            tracked_balance=tracked_balance,
            onchain_balance=onchain_balance,
            difference=onchain_balance - tracked_balance,
        )
        result = HistoricalBalanceDivergenceProbe(
            event_index=event_index,
            event=divergence_event,
            matches=abs(divergence_event.difference) <= tolerance,
        )
        probes.append(result)
        return result

    def get_erc721_tokens_balances(
            self,
            address: ChecksumEvmAddress,
            assets: tuple[Asset, ...],
    ) -> dict[EvmToken, FVal]:
        """Get current balances for the given erc721 assets of a specific address by processing historical events.

        May raise:
            - NotFoundError if no events exist for the assets/address
            - DeserializationError if there is a problem deserializing an event from DB
        """  # noqa: E501
        events, _ = self._get_events_and_currency(
            assets=assets,
            address=address,
        )
        if len(events) == 0:
            raise NotFoundError(f'No historical data found for {assets} for user address {address}')  # noqa: E501

        dust_threshold = CachedSettings().get_settings().negative_balance_dust_threshold
        current_balances: dict[Asset, FVal] = defaultdict(FVal)
        for event in events:
            self._update_balances(
                event=event,
                current_balances=current_balances,
                dust_threshold=dust_threshold,
            )

        return {asset.resolve_to_evm_token(): balance for asset, balance in current_balances.items() if balance > ZERO}  # noqa: E501

    def _stream_offsets(
            self,
            assets: tuple[Asset, ...],
            from_ts: Timestamp,
            to_ts: Timestamp,
    ) -> tuple[FVal, FVal]:
        """Aggregate charts show change since the lower bound. Remove accrual before
        that bound and include the unsettled fraction at the upper bound.
        """
        identifiers = {asset.identifier for asset in assets}
        with self.db.conn.read_ctx() as cursor:
            def offset(at: Timestamp, opening: bool) -> FVal:
                return sum((
                    amount for (_, _, _, asset), amount in stream_deltas(
                        cursor, at, '', (), before_settlement=opening,
                    ).items()
                    if asset in identifiers
                ), start=ZERO)

            return offset(from_ts, True), offset(to_ts, False)

    def get_assets_amounts(
            self,
            assets: tuple[Asset, ...],
            from_ts: Timestamp,
            to_ts: Timestamp,
    ) -> tuple[dict[Timestamp, FVal], tuple[str | int | None, str | None] | None]:
        """Get historical balance amounts for the given assets within the given time range.

        If a negative amount is encountered, returns a tuple of (identifier, group_identifier)
        for the event that caused it alongside the balances.

        It does not include the value of the balances in the user's profit currency as
        that is handled separately by the frontend in a different request.

        May raise:
        - NotFoundError if no events exist for the assets in the specified time period.
        - DeserializationError if there is a problem deserializing an event from DB.
        """
        events, _ = self._get_events_and_currency(from_ts=from_ts, to_ts=to_ts, assets=assets)
        opening, closing = self._stream_offsets(assets, from_ts, to_ts)
        if len(events) == 0 and opening == closing:
            raise NotFoundError(f'No historical data found for {assets} within {from_ts=} and {to_ts=}.')  # noqa: E501

        dust_threshold = CachedSettings().get_settings().negative_balance_dust_threshold
        negative_balance_data = None
        current_balances: dict[Asset, FVal] = defaultdict(FVal)
        amounts: dict[Timestamp, FVal] = defaultdict(lambda: ZERO)
        if streamed := {event.asset.identifier for event in events if is_stream(event)}:
            # A funded stream can settle inside a window whose opening deposit is
            # outside it. Check solvency against the opening inventory and remove
            # that seed from the relative series together with pre-window accrual.
            with self.db.conn.read_ctx() as cursor:
                for chunk, placeholders in get_query_chunks(data=list(streamed)):
                    for _, _, _, asset_id, value, _, _ in latest_balance_metrics(
                        cursor, f'AND timestamp < ? AND protocol IS NULL '
                        f'AND asset IN ({placeholders})',
                        (ts_sec_to_ms(from_ts), *chunk),
                    ):
                        current_balances[Asset(asset_id)] += FVal(value)
            opening += sum(current_balances.values(), start=ZERO)
            events.sort(key=lambda e: (e.timestamp, min(0, e.sequence_index)))
        for event in events:
            if (negative_balance_data := self._update_balances(
                    event=event,
                    current_balances=current_balances,
                    dust_threshold=dust_threshold,
            )) is not None:
                break

            # Combine balances of all assets. Overwrite any existing value for this timestamp
            # so the final amount per timestamp is the cumulative result of all processed events.
            amounts[ts_ms_to_sec(event.timestamp)] = FVal(sum(current_balances[asset] for asset in assets))  # noqa: E501

        if opening != ZERO or closing != ZERO:
            if negative_balance_data is None and closing != ZERO:
                amounts[to_ts] = sum(current_balances.values(), start=closing)
            for timestamp in amounts:
                amounts[timestamp] -= opening

        return amounts, negative_balance_data

    def get_assets_amounts_event_metrics(
            self,
            assets: tuple[Asset, ...],
            from_ts: Timestamp,
            to_ts: Timestamp,
    ) -> tuple[bool, dict[Timestamp, FVal] | None]:
        """Get historical balance amounts for the given assets within the given time range.
        TODO (balances): Replace get_assets_amounts with this.

        Returns a tuple of (processing_required, amounts):
        - processing_required: True if events exist but haven't been processed yet
        - amounts: Cumulative balance at each event timestamp, relative to the start of the
          time range (starting from 0). Uses pre-computed balances from event_metrics table.
          Uses SQL LAG() window function to compute per-bucket balance deltas in the database.
          None if no data is available.
        """
        from_ts_ms, to_ts_ms = ts_sec_to_ms(from_ts), ts_sec_to_ms(to_ts)
        metric_key = EventMetricKey.BALANCE.serialize()
        asset_ids = [asset.resolve_swapped_for().identifier for asset in assets]
        rows: list[tuple[int, int, int, str, str | None]] = []
        chunk_count = 0
        with self.db.conn.read_ctx() as cursor:
            for chunk, placeholders in get_query_chunks(data=asset_ids):
                chunk_rows = cursor.execute(
                    f"""
                    WITH all_events AS (
                        SELECT
                            timestamp,
                            metric_value AS balance,
                            sequence_index, event_identifier, id,
                            location,
                            location_label,
                            protocol,
                            asset
                        FROM event_metrics em
                        WHERE metric_key = ? AND asset IN ({placeholders})
                        AND asset NOT IN (
                            SELECT value FROM multisettings WHERE name='ignored_asset'
                        )
                    ),
                    with_prev AS (
                        SELECT
                            timestamp,
                            sequence_index, event_identifier, id,
                            balance,
                            LAG(balance) OVER (
                                PARTITION BY location, location_label, protocol, asset
                                ORDER BY timestamp, sequence_index, event_identifier, id
                            ) AS prev_balance
                        FROM all_events
                    )
                    SELECT timestamp, sequence_index, event_identifier, balance, prev_balance
                    FROM with_prev
                    WHERE timestamp >= ? AND timestamp <= ?
                    ORDER BY timestamp, sequence_index, event_identifier, id
                    """,
                    (metric_key, *chunk, from_ts_ms, to_ts_ms),
                ).fetchall()
                if chunk_rows:
                    chunk_count += 1
                    rows.extend(chunk_rows)

        data: dict[Timestamp, FVal] | None = None
        if rows:
            if chunk_count > 1:
                rows.sort(key=itemgetter(0, 1, 2))
            running = ZERO
            data = {}
            for ts, _, _, balance_str, prev_balance_str in rows:
                delta = FVal(balance_str) - (
                    FVal(prev_balance_str) if prev_balance_str is not None else ZERO
                )
                running += delta
                data[ts_ms_to_sec(TimestampMS(ts))] = running

        opening, closing = self._stream_offsets(assets, from_ts, to_ts)
        if data and opening != ZERO:
            data = {ts: value - opening for ts, value in data.items()}
        if closing != ZERO:
            if data is None:
                data = {}
            data[to_ts] = next(reversed(data.values()), -opening) + closing

        for chunk, placeholders in get_query_chunks(data=asset_ids):
            if self._has_unprocessed_events(
                where_clause=f'asset IN ({placeholders}) AND timestamp >= ? AND timestamp <= ?',
                bindings=[*chunk, from_ts_ms, to_ts_ms],
                through=to_ts,
            ):
                return True, data
        return False, data

    def get_historical_netvalue(
            self,
            from_ts: Timestamp,
            to_ts: Timestamp,
            changes_only: bool = False,
    ) -> HistoricalNetValue:
        """Return closing asset balances by UTC day, including the entire final second.

        Seed each bucket from its last balance before the range. In changes-only mode
        report absolute balances only for assets whose total changed. An empty opening
        snapshot distinguishes a liquidated portfolio from a range before any history.
        """
        from_ts_ms = ts_sec_to_ms(from_ts)
        end_ms = ts_sec_to_ms(Timestamp(to_ts + 1))
        opening_day = Timestamp(from_ts - from_ts % DAY_IN_SECONDS)
        running: dict[str, FVal] = {}
        buckets: dict[tuple[str, str | None, str | None, str], FVal] = {}
        snapshots: dict[Timestamp, dict[str, FVal]] = {}
        liabilities, spam = _netvalue_token_ids(exclude_spam=changes_only)
        with self.db.conn.read_snapshot_ctx() as cursor:
            excluded, bindings = self.db.get_netvalue_exclusions(
                cursor, include_nfts=not changes_only, extra_ids=spam,
            )
            debts = daily_loan_balances(cursor, opening_day, end_ms, excluded, bindings)
            visible = f'AND asset NOT IN ({excluded})'
            if from_ts_ms > 0:
                for location, label, protocol, asset, value, _, _ in latest_balance_metrics(
                    cursor, f'AND timestamp < ? {visible}', (from_ts_ms, *bindings),
                ):
                    if (balance := FVal(value)) != ZERO:
                        buckets[location, label, protocol, asset] = balance
                        running[asset] = running.get(asset, ZERO) + balance
                    elif changes_only:
                        snapshots[opening_day] = {}

                if running:
                    snapshots[opening_day] = running.copy()

            rows = cursor.execute(
                f"""SELECT (timestamp / ?) * ? AS day, location, location_label, protocol,
                           asset, metric_value
                    FROM event_metrics
                    WHERE metric_key = ? AND timestamp >= ? AND timestamp < ? {visible}
                    ORDER BY timestamp, sequence_index, event_identifier, id""",
                (
                    DAY_IN_MILLISECONDS, DAY_IN_SECONDS, EventMetricKey.BALANCE.serialize(),
                    from_ts_ms, end_ms, *bindings,
                ),
            )
            for day, day_rows in groupby(rows, key=itemgetter(0)):
                previous: dict[str, FVal] = {}
                for _, location, label, protocol, asset, value in day_rows:
                    key = (location, label, protocol, asset)
                    balance = FVal(value)
                    total = running.get(asset, ZERO)
                    if changes_only:
                        previous.setdefault(asset, total)
                    running[asset] = total + (balance - buckets.get(key, ZERO))
                    buckets[key] = balance

                if not changes_only or len(snapshots) == 0 or day == opening_day:
                    snapshots[day] = running.copy()
                elif changes := {
                    asset: running[asset] for asset, old in previous.items()
                    if running[asset] != old
                }:
                    snapshots[day] = changes

            apply_daily_streams(
                cursor=cursor, lower=from_ts_ms, upper=ts_sec_to_ms(to_ts), snapshots=snapshots,
                changes_only=changes_only, excluded=excluded, bindings=bindings,
            )
            processing_required = self._has_unprocessed_events(
                cursor=cursor,
                where_clause=f'timestamp < ? {visible}',
                bindings=[end_ms, *bindings],
                through=to_ts,
            )
            stale_from = self.db.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS)
            processing_stops = cursor.execute(
                'SELECT COUNT(*) FROM bucket_processing_stops '
                f'WHERE event_timestamp < ? {visible}',
                (end_ms, *bindings),
            ).fetchone()[0]

        if debts:
            # A liquidation can settle a loan without any wallet movement on that day.
            balances: dict[str, FVal] = {}
            outstanding: dict[str, FVal] = {}
            for day in sorted(snapshots.keys() | debts.keys()):
                if day in snapshots:
                    balances = snapshots[day]
                else:
                    snapshots[day] = {} if changes_only else balances
                if not changes_only:
                    outstanding.update(debts.get(day, {}))
                    debts[day] = outstanding.copy()
            snapshots = dict(sorted(snapshots.items()))

        return HistoricalNetValue(
            balances=snapshots,
            debts=debts,
            liability_assets=sorted(liabilities.intersection(running)),
            processing_required=processing_required,
            processing_stops=processing_stops,
            stale=stale_from is not None and int(stale_from) < end_ms,
        )

    def _has_unprocessed_events(
            self,
            where_clause: str,
            bindings: Sequence[str | TimestampMS],
            cursor: DBCursor | None = None,
            through: Timestamp | None = None,
    ) -> bool:
        """Return True if events that should have metrics are missing them.

        A rebuild replaces the old metrics in batches. Until it also finalizes the stops,
        even a previously processed history without edits can have missing balances.

        Otherwise use the stale marker to determine which events need checking:
        - If processing never ran: check all events matching where_clause, whether or not a
          stale marker exists
        - If processing ran and stale marker is None: all events were evaluated (including
          negative balance skips)
        - If processing ran and stale marker exists: only check events >= stale_event_ts
        """
        with self.db.conn.read_ctx() if cursor is None else nullcontext(cursor) as read_cursor:
            stale_value, last_processing_ts, incomplete = self.db.get_static_caches(
                cursor=read_cursor,
                names=(
                    DBCacheStatic.STALE_BALANCES_FROM_TS,
                    DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
                    DBCacheStatic.INCOMPLETE_BALANCE_METRICS,
                ),
            )
            if incomplete is not None:
                return True
            where_clause = where_clause or '1=1'
            if last_processing_ts is not None:  # events before stale_event_ts were already evaluated  # noqa: E501
                if stale_value is None:
                    return False

                if stale_stream_metrics(
                    read_cursor, int(stale_value), through, where_clause, bindings,
                ):
                    return True
                where_clause = f'({where_clause}) AND he.timestamp >= {stale_value}'

            exclusions = ' OR '.join(['(he.type = ? AND he.subtype = ?)'] * len(self._neutral_balance_tracking_pairs))  # noqa: E501
            return read_cursor.execute(
                f"""SELECT 1 FROM history_events he
                WHERE {where_clause} AND he.ignored = 0 AND NOT ({exclusions})
                AND NOT EXISTS (
                    SELECT 1 FROM event_metrics em
                    WHERE em.event_identifier = he.identifier AND em.metric_key = ?
                ) LIMIT 1
                """,
                [
                    *bindings,
                    *[v for pair in self._neutral_balance_tracking_pairs for v in pair],
                    EventMetricKey.BALANCE.serialize(),
                ],
            ).fetchone() is not None

    def _get_tracked_wallet_balance_events(
            self,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            location: LocationIdentifier,
            address: ChecksumEvmAddress,
            asset: Asset,
            to_timestamp: TimestampMS | None = None,
    ) -> list[_TrackedBalanceEvent]:
        """Load processed wallet balance checkpoints for one chain/address/asset.

        Protocol buckets are intentionally excluded: archive-node balance queries return the
        wallet balance held by the address, not balances custodied in DeFi protocol buckets.
        A negative stop has no metric. When extending existing checkpoints to the stopping
        second, compare the post-event balance instead of carrying the previous one forward.
        A stop alone cannot establish a history and still yields no_checkpoints.
        """
        with self.db.conn.read_ctx() as cursor:
            events = [
                _TrackedBalanceEvent(
                    event_identifier=event_identifier,
                    group_identifier=group_identifier,
                    tx_hash=None if tx_ref is None else deserialize_evm_tx_hash(tx_ref),
                    timestamp=ts_ms_to_sec(TimestampMS(timestamp)),
                    tracked_balance=FVal(metric_value),
                    block_number=block_number,
                )
                for event_identifier, group_identifier, tx_ref, timestamp, metric_value, block_number in cursor.execute(  # noqa: E501
                    f"""
                    WITH metrics AS (
                        SELECT event_identifier, timestamp, metric_value, sequence_index, id
                        FROM event_metrics
                        WHERE metric_key = ?1 AND location = ?2 AND location_label = ?3
                        AND protocol IS NULL AND asset = ?4 AND (?5 IS NULL OR timestamp <= ?5)
                    ), checkpoints AS (
                        SELECT * FROM metrics
                        UNION ALL
                        SELECT event_identifier, event_timestamp, negative_amount, NULL, NULL
                        FROM bucket_processing_stops
                        WHERE location = ?2 AND location_label = ?3 AND protocol = ''
                        AND asset = ?4 AND issue_kind IN (?6, ?7)
                        AND event_timestamp BETWEEN ?5 - 999 AND ?5
                        AND EXISTS (SELECT 1 FROM metrics)
                    )
                    SELECT c.event_identifier, he.group_identifier, cei.tx_ref, c.timestamp,
                    c.metric_value, et.block_number
                    FROM checkpoints c
                    JOIN history_events he ON he.identifier = c.event_identifier
                    LEFT JOIN chain_events_info cei ON cei.identifier = c.event_identifier
                    LEFT JOIN evm_transactions et ON et.tx_hash = cei.tx_ref AND et.chain_id = ?8
                    ORDER BY c.timestamp, COALESCE(c.sequence_index, {BALANCE_REPLAY_SEQUENCE}),
                        c.event_identifier, c.id
                    """,
                    (
                        EventMetricKey.BALANCE.serialize(),
                        location,
                        address,
                        asset.resolve_swapped_for().identifier,
                        to_timestamp,
                        IssueKind.NEGATIVE_BALANCE,
                        IssueKind.REBASING_TOKEN,
                        evm_chain.serialize_for_db(),
                    ),
                )
            ]

        # RPC balances represent the state at the end of a block. Keep the last tracked
        # checkpoint for each block so earlier events in that block are not false mismatches.
        checkpoints: list[_TrackedBalanceEvent] = []
        for event in events:
            if (
                event.block_number is not None and
                checkpoints and
                checkpoints[-1].block_number == event.block_number
            ):
                checkpoints[-1] = event
            else:
                checkpoints.append(event)
        return checkpoints

    def _get_events_and_currency(
            self,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            address: ChecksumEvmAddress | None = None,
    ) -> tuple[list[HistoryEvent], Asset]:
        """Helper method to get events and main currency from DB.

        If `assets` is provided, returns only events involving these specific
        assets. For history events, only the affected asset is checked.
        Otherwise, no asset filtering is applied.

        May raise:
        - DeserializationError if there is a problem deserializing an event from DB.
        """
        with self.db.conn.read_ctx() as cursor:
            main_currency = self.db.get_setting(cursor=cursor, name='main_currency')
            filter_query = HistoryEventFilterQuery.make(
                from_ts=from_ts,
                to_ts=to_ts,
                order_by_rules=[('timestamp', True)],
                exclude_ignored_assets=True,
                assets=assets,
                exclude_subtypes=[
                    HistoryEventSubType.DEPOSIT_ASSET,
                    HistoryEventSubType.REMOVE_ASSET,
                ],
                location_labels=[address] if address else None,
            )
            events = []
            where_clauses, bindings = filter_query.prepare(
                with_order=True,
                with_group_by=False,
                with_pagination=False,
                without_ignored_asset_filter=False,
            )
            for entry in cursor.execute(f'SELECT {filter_query.get_columns()} FROM history_events {where_clauses}', bindings):  # noqa: E501
                try:
                    events.append(HistoryEvent.deserialize_from_db(entry[1:]))
                except DeserializationError as e:
                    raise DeserializationError(
                        f'Failed to deserialize event {entry} while '
                        f'processing historical balances due to {e!s}',
                    ) from e

        return events, main_currency

    @staticmethod
    def _update_balances(
            event: HistoryBaseEntry,
            current_balances: dict[Asset, FVal],
            dust_threshold: FVal,
    ) -> tuple[str | int | None, str | None] | None:
        """Updates current balances for a history event, checking for negative balances.
        Zero balance assets are removed to avoid accumulating empty entries.

        Returns a tuple of identifier & group_identifier if a negative balance would occur,
        otherwise None.
        """
        if (
            (direction := event.maybe_get_direction()) is None or
            direction == EventDirection.NEUTRAL or
            is_protocol_liquidation_debt_settlement(event)
        ):
            return None

        if direction == EventDirection.IN:
            current_balances[event.asset] = current_balances.get(event.asset, ZERO) + event.amount
        else:
            raw_new_balance = current_balances.get(event.asset, ZERO) - event.amount
            new_balance, clamped = clamp_dust_negative_balance(
                balance=raw_new_balance,
                threshold=dust_threshold,
            )
            if clamped:
                log.debug(
                    'Clamping dust negative balance %s to 0 for %s at event %s (threshold=%s)',
                    raw_new_balance,
                    event.asset.identifier,
                    event.identifier,
                    dust_threshold,
                )
            if new_balance < ZERO:
                return event.identifier, event.group_identifier

            if new_balance == ZERO:
                current_balances.pop(event.asset, None)
            else:
                current_balances[event.asset] = new_balance

        return None
