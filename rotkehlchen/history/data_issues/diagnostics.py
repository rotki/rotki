"""Read-only diagnostics of the historical balance engine.

These explain why a bucket stopped, what each event did to it and what the inbox issues rest
on, so that an agent or a user does not have to reconstruct the engine's state by hand. They
reuse the engine's own rules (Bucket.effects_with_rule) instead of reimplementing them.

Every amount is computed with decimal arithmetic and returned as a decimal string. Timestamps
carry their unit in the key name (``_ms`` or ``_s``). Nothing here writes, refreshes or
queries a remote: a diagnosis only reads the evidence already in the database, and says so
when that evidence is missing, stale or incomplete instead of treating it as zero.
"""
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from itertools import groupby, starmap
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Final, Literal

from eth_utils import is_checksum_address

from rotkehlchen.accounting.cost_basis.pnl import get_unprocessed_from_ts
from rotkehlchen.accounting.cost_basis.report import query_pnl_report_open_issue_ids
from rotkehlchen.accounting.eigenlayer import get_accounting_events, get_eigenpod_group_effects
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.types import AssetFlag
from rotkehlchen.balances.dust import clamp_dust_negative_balance
from rotkehlchen.balances.ordering import order_balance_events
from rotkehlchen.chain.ethereum.modules.harvest_finance.staking import harvest_exit_principals
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_GRT, A_GRT_ARB
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import TX_DECODED, HistoryMappingState
from rotkehlchen.db.event_metrics import BALANCE_REPLAY_SEQUENCE
from rotkehlchen.db.filtering import DataIssuesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.actions import build_suggested_actions
from rotkehlchen.history.data_issues.bucket_checks import BucketStatus
from rotkehlchen.history.data_issues.bucket_state import (
    BucketStop,
    get_bucket_stops,
    make_bucket_key,
    wallet_bucket_assets,
)
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind, IssueState
from rotkehlchen.history.data_issues.cost_basis_context import (
    get_missing_cost_basis_contexts_for_issues,
)
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.reconciliation import get_reconciliation_report
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import EventDirection
from rotkehlchen.history.forks import FORK_SEQUENCE_INDEX
from rotkehlchen.locations.chains import EVM_LOCATIONS, location_to_chain_id
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE, LOCATION_ETHEREUM
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.tasks.historical_balances import (
    Bucket,
    BucketEffectRule,
    get_single_exchange_labels,
    is_harvest_exit,
    staking_reward,
)
from rotkehlchen.types import SPAM_PROTOCOL, EventMetricKey, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from rotkehlchen.accounting.eigenlayer import EigenpodMove
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.data_issues.types import DataIssue
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

DEFAULT_TRACE_PAGE_SIZE: Final = 200
MAX_TRACE_PAGE_SIZE: Final = 1000
MAX_LISTED_STOPS: Final = 50
# A shortfall this small relative to the amount moved is more likely decimal residue (a
# rounded amount on one leg) than missing history.
RESIDUE_RELATIVE_THRESHOLD: Final = FVal('0.000001')

# A link or domain inside an asset's name or symbol, a common phishing lure in airdropped tokens.
LINK_IN_TEXT_RE: Final = re.compile(
    r'https?://|www\.|t\.me/|\b[a-z0-9-]+\.(?:com|io|org|net|xyz|app|finance|site|top|me|co|gift|claims?|vip|pro)\b',
    re.IGNORECASE,
)

type TraceRowStatus = Literal[
    'applied',
    'stop',
    'negative_awaiting_rebase_reconciliation',
    'skipped_after_stop',
]


def _letter_scripts(text: str) -> set[str]:
    """The scripts of the text's letters, e.g. LATIN and CYRILLIC, from their Unicode names."""
    return {
        unicodedata.name(char, 'UNKNOWN').split(' ', 1)[0]
        for char in text if char.isalpha()
    }


def asset_signals(identifiers: Iterable[str]) -> dict[str, list[str]]:
    """Structural warning signs of the assets' metadata, for the assets that have any.

    Only flags are returned, never the name or symbol: those are attacker-controlled on a scam
    token and must not reach an agent as text it could read as instructions. The flags are
    evidence, not a verdict: an unfamiliar or unpriced asset is not flagged at all, and a
    flagged one is not necessarily spam.

    - ``spam_flagged``: rotki or the user already marked the token as spam.
    - ``mixed_scripts``: the name or symbol mixes letters of several scripts, like a Cyrillic
      letter inside a Latin word, which is how lookalikes of known tokens are made.
    - ``invisible_characters``: zero-width, bidirectional or other format characters.
    - ``link_in_metadata``: a URL or domain in the name or symbol.
    - ``unknown_asset``: the identifier does not resolve to an asset.
    """
    signals: dict[str, list[str]] = {}
    for identifier in dict.fromkeys(identifiers):
        try:
            asset = AssetResolver.resolve_asset(identifier)
        except (UnknownAsset, WrongAssetType):
            signals[identifier] = ['unknown_asset']
            continue

        texts = [text for text in (asset.name, getattr(asset, 'symbol', None)) if text]
        flags = []
        if getattr(asset, 'protocol', None) == SPAM_PROTOCOL:
            flags.append('spam_flagged')
        if any(len(_letter_scripts(text)) > 1 for text in texts):
            flags.append('mixed_scripts')
        if any(unicodedata.category(char) == 'Cf' for text in texts for char in text):
            flags.append('invisible_characters')
        if any(LINK_IN_TEXT_RE.search(text) for text in texts):
            flags.append('link_in_metadata')
        if len(flags) != 0:
            signals[identifier] = flags

    return signals


def serialize_bucket(bucket: Bucket) -> dict[str, Any]:
    return {
        'location': bucket.location,
        'location_label': bucket.location_label,
        'protocol': bucket.protocol,
        'asset': bucket.asset,
    }


def make_bucket(
        location: str,
        location_label: str | None,
        protocol: str | None,
        asset: str,
) -> Bucket:
    return Bucket(
        location=location,
        location_label=location_label or None,
        protocol=protocol or None,
        asset=asset,
    )


def serialize_event_summary(
        event: HistoryBaseEntry,
        mapping_states: Sequence[HistoryMappingState] = (),
) -> dict[str, Any]:
    """The facts of an event a diagnosis needs, without its free text notes.

    Notes and other free text are left out on purpose: they can carry attacker-controlled
    token names and links, and the structured fields already state what happened.
    """
    return {
        'event_identifier': event.identifier,
        'group_identifier': event.group_identifier,
        'tx_ref': None if (tx_ref := getattr(event, 'tx_ref', None)) is None else str(tx_ref),
        'entry_type': event.entry_type.serialize(),
        'location': event.location,
        'location_label': event.location_label,
        'address': getattr(event, 'address', None),
        'timestamp_ms': event.timestamp,
        'sequence_index': event.sequence_index,
        'event_type': event.event_type.serialize(),
        'event_subtype': event.event_subtype.serialize(),
        'asset': event.asset.identifier,
        'amount': str(event.amount),
        'counterparty': getattr(event, 'counterparty', None),
        'mapping_states': [state.serialize() for state in mapping_states],
        'metadata_keys': sorted((event.extra_data or {}).keys()),
    }


def serialize_effects(
        event: HistoryBaseEntry,
        treat_eth2_as_eth: bool,
        single_exchange_labels: Mapping[str, str] | None = None,
        eigenpod_moves: Mapping[int, EigenpodMove] | None = None,
) -> dict[str, Any]:
    """The rule deciding the event's balance effects and the signed effect on each bucket."""
    rule, effects = Bucket.effects_with_rule(
        event=event,
        treat_eth2_as_eth=treat_eth2_as_eth,
        single_exchange_labels=single_exchange_labels,
        eigenpod_moves=eigenpod_moves,
    )
    return {
        'rule': rule.value,
        'effects': [{
            'bucket': serialize_bucket(bucket),
            'direction': 'in' if direction == EventDirection.IN else 'out',
            'signed_amount': str(event.amount if direction == EventDirection.IN else -event.amount),  # noqa: E501
        } for bucket, direction in effects],
    }


def get_mapping_states(
        cursor: DBCursor,
        events: Iterable[HistoryBaseEntry],
) -> dict[int, list[HistoryMappingState]]:
    if len(identifiers := [x.identifier for x in events if x.identifier is not None]) == 0:
        return {}

    return DBHistoryEvents.get_event_mapping_states(
        cursor=cursor,
        location=None,
        entry_identifiers=identifiers,
    )


def get_processing_state(cursor: DBCursor, database: DBHandler) -> dict[str, Any]:
    """Freshness of the derived balances: when they were processed and what is stale since.

    ``stale_from_ts_ms`` is the earliest event timestamp whose derived balances are out of
    date, None when nothing is stale. ``revision`` changes whenever events are modified, so a
    caller can tell whether two diagnoses looked at the same history.
    """
    last_processing = database.get_static_cache(
        cursor=cursor,
        name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
    )
    stale_from = database.get_static_cache(
        cursor=cursor,
        name=DBCacheStatic.STALE_BALANCES_FROM_TS,
    )
    modification = database.get_static_cache(
        cursor=cursor,
        name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
    )
    return {
        'last_processing_ts_s': last_processing,
        'stale_from_ts_ms': None if stale_from is None else int(stale_from),  # cached as text
        'revision': f'{last_processing or 0}:{modification or 0}',
        'observed_at_ts_s': ts_now(),
    }


def _count_pending_decoding(cursor: DBCursor) -> dict[str, int]:
    """Saved EVM transactions of tracked accounts that are not decoded yet, per chain id."""
    return {
        str(chain_id): count for chain_id, count in cursor.execute(
            'SELECT T.chain_id, COUNT(DISTINCT T.identifier) FROM evm_transactions AS T '
            'INNER JOIN evmtx_address_mappings AS M ON M.tx_id = T.identifier '
            'WHERE NOT EXISTS (SELECT 1 FROM evm_tx_mappings AS D '
            'WHERE D.tx_id = T.identifier AND D.value = ?) GROUP BY T.chain_id',
            (TX_DECODED,),
        )
    }


def _archive_node_capabilities(cursor: DBCursor) -> dict[str, dict[str, int]]:
    """Active RPC nodes per chain by whether they serve archive state, from their saved probe.

    Rebasing token reconciliation and the divergence search query past balances, which only an
    archive node serves. ``unknown`` counts nodes whose capabilities were not probed yet.
    """
    capabilities: dict[str, dict[str, int]] = defaultdict(
        lambda: {'archive': 0, 'not_archive': 0, 'unknown': 0},
    )
    for blockchain, is_archive, count in cursor.execute(
        'SELECT blockchain, is_archive, COUNT(*) FROM rpc_nodes WHERE active = 1 '
        'GROUP BY blockchain, is_archive',
    ):
        capabilities[blockchain][
            'unknown' if is_archive is None else 'archive' if is_archive else 'not_archive'
        ] += count
    return dict(sorted(capabilities.items()))


def _serialize_stop(
        key: tuple[str, str | None, str | None, str],
        stop: BucketStop,
) -> dict[str, Any]:
    location, label, protocol, asset = key
    return {
        'bucket': serialize_bucket(make_bucket(location, label, protocol, asset)),
        'event_identifier': stop.event_identifier,
        'group_identifier': stop.group_identifier,
        'event_timestamp_ms': stop.event_timestamp,
        'derived_balance_before_event': str(stop.derived_balance_before_event),
        'negative_amount': str(stop.negative_amount),
        'issue_kind': stop.issue_kind.value,
        'event_deleted': stop.group_identifier is None,
    }


def get_accounting_health(
        database: DBHandler,
        processing_active: bool = False,
) -> dict[str, Any]:
    """Whether the derived balances can be trusted, and why not when they can't.

    ``status`` is the first of these that applies: ``disabled``, ``unprocessed`` (never
    processed), ``processing_pending`` (events changed since the last pass), ``blocked``
    (a bucket stopped), ``mismatch`` (a comparison of a bucket with history disagrees with the
    chain), ``observed_only_mismatch`` (the only disagreements are holdings the account has no
    history of at all), ``unverified`` (some buckets were never compared or can't be),
    ``healthy``. An unfinished cost basis pass also yields ``processing_pending`` unless
    a blocked or mismatched balance already explains what needs attention.
    An unverified bucket is not a healthy one: only ``reconciled`` buckets have
    been checked against an observation.

    Observed-only holdings are kept apart because they are usually unsolicited airdrops, while
    a disagreement over a bucket with history points at the history itself. They are not
    assumed to be spam: ``observed_only_with_asset_signals`` only counts those whose metadata
    looks deceptive, and a holding received through a transaction rotki missed looks the same.
    """

    settings = CachedSettings().get_settings()
    with database.conn.read_ctx() as cursor:
        processing_state = get_processing_state(cursor=cursor, database=database)
        cost_basis_pending = get_unprocessed_from_ts(cursor=cursor, database=database) is not None
        stalled_reason = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_REASON,
        ) if cost_basis_pending else None
        pending_decoding = _count_pending_decoding(cursor)
        issue_counts: Counter[tuple[str, str]] = Counter({
            (kind, state): count for kind, state, count in cursor.execute(
                'SELECT kind, state, COUNT(*) FROM data_issues GROUP BY kind, state',
            )
        })
        last_remediation = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
        )
        last_detection = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_CURRENT_BALANCE_DETECTION_TS,
        )
        archive_nodes = _archive_node_capabilities(cursor)

    report = get_reconciliation_report(
        database=database,
        processing_active=processing_active,
    )
    reason_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for bucket in report.all_buckets:
        for reason in bucket.reasons:
            reason_counts[bucket.status.value][reason.value] += 1

    totals = {status.value: count for status, count in report.totals.items()}
    observed_only = [  # a holding the account has no history of at all, often an airdrop
        bucket.asset for bucket in report.all_buckets
        if bucket.status == BucketStatus.MISMATCH and bucket.last_event_ts is None
    ]
    observed_only_signals = asset_signals(observed_only)
    mismatch_breakdown = {
        'with_history': totals.get(BucketStatus.MISMATCH.value, 0) - len(observed_only),
        'observed_only': len(observed_only),
        'observed_only_with_asset_signals': sum(
            asset in observed_only_signals for asset in observed_only
        ),
    }
    stops = {  # the report's stops, so ignored assets and untracked accounts are left out
        (bucket.location, bucket.location_label, bucket.protocol, bucket.asset): bucket.stop
        for bucket in report.all_buckets if bucket.stop is not None
    }
    if processing_state['last_processing_ts_s'] is None:
        status = 'unprocessed'
    elif processing_state['stale_from_ts_ms'] is not None or report.processing:
        status = 'processing_pending'
    elif len(stops) != 0:
        status = 'blocked'
    elif mismatch_breakdown['with_history'] != 0:
        status = 'mismatch'
    elif mismatch_breakdown['observed_only'] != 0:
        status = 'observed_only_mismatch'
    elif cost_basis_pending:
        status = 'processing_pending'
    elif (
        totals.get(BucketStatus.PENDING.value, 0) != 0 or
        totals.get(BucketStatus.NOT_COMPARED.value, 0) != 0 or
        sum(pending_decoding.values()) != 0
    ):
        status = 'unverified'
    else:
        status = 'healthy'

    sorted_stops = sorted(stops.items(), key=lambda item: item[1].event_timestamp)
    return {
        'status': status,
        'feature_enabled': True,
        'settings': {
            'treat_eth2_as_eth': settings.treat_eth2_as_eth,
            'auto_create_profit_events': settings.auto_create_profit_events,
            'bridge_match_time_range_s': settings.bridge_match_time_range,
            'bridge_match_amount_tolerance': str(settings.bridge_match_amount_tolerance),
            'reconciliation_tolerance': str(settings.asset_movement_amount_tolerance),
            'negative_balance_dust_threshold': str(settings.negative_balance_dust_threshold),
        },
        'processing': processing_state | {
            'active': processing_active,
            'cost_basis_pending': cost_basis_pending,
            'cost_basis_stalled_reason': stalled_reason,
            'has_unprocessed_events': report.processing,
            'last_remediation_ts_s': last_remediation,
            'last_current_balance_detection_ts_s': last_detection,
        },
        'comparison_coverage': {
            'buckets_total': sum(totals.values()),
            'counts': totals,
            'mismatch_breakdown': mismatch_breakdown,
            'reason_counts': {
                status_name: dict(sorted(counts.items()))
                for status_name, counts in sorted(reason_counts.items())
            },
        },
        'stops': {
            'count': len(stops),
            'entries': list(starmap(_serialize_stop, sorted_stops[:MAX_LISTED_STOPS])),
            'truncated': len(stops) > MAX_LISTED_STOPS,
        },
        'pending_decoding': {
            'transactions_by_chain_id': pending_decoding,
            'total': sum(pending_decoding.values()),
        },
        'issues': {
            'counts': [
                {'kind': kind, 'state': state, 'count': count}
                for (kind, state), count in sorted(issue_counts.items())
            ],
            'open_total': sum(
                count for (_, state), count in issue_counts.items()
                if state in (IssueState.OPEN, IssueState.UNRESOLVED, IssueState.AUTO_REMEDIATING)
            ),
        },
        'capabilities': {
            # Diagnosis never queries a node. Rebasing reconciliation and divergence search do,
            # and need an archive node; their results show up as issues and observations.
            'diagnosis_uses_network': False,
            'archive_nodes_by_chain': archive_nodes,
            'archive_queries_possible_for': [
                chain for chain, counts in archive_nodes.items() if counts['archive'] != 0
            ],
        },
    }


def _bucket_event_assets(bucket: Bucket, treat_eth2_as_eth: bool) -> tuple[Asset, ...]:
    """Every asset whose events can land in the bucket: its own, the ones swapped for it and
    ETH2 when it is aggregated under ETH."""
    swapped = (
        source for source, target in GlobalDBHandler().get_asset_replacements().items()
        if target == bucket.asset
    )
    return tuple(Asset(identifier) for identifier in dict.fromkeys((
        *wallet_bucket_assets(asset=bucket.asset, treat_eth2_as_eth=treat_eth2_as_eth),
        *swapped,
    )))


def _get_stored_metrics(
        cursor: DBCursor,
        bucket: Bucket,
) -> tuple[dict[tuple[int, str], FVal], tuple[TimestampMS, FVal] | None]:
    """Return the bucket's event metrics and any fork opening anchored to another asset."""
    stored, opening = {}, None
    for event_id, key, value, timestamp, sequence in cursor.execute(
        'SELECT event_identifier, metric_key, metric_value, timestamp, sequence_index '
        'FROM event_metrics WHERE location = ? AND location_label IS ? AND protocol IS ? '
        'AND asset = ?',
        (bucket.location, bucket.location_label, bucket.protocol, bucket.asset),
    ):
        if sequence == FORK_SEQUENCE_INDEX and key == EventMetricKey.BALANCE.serialize():
            opening = (timestamp, FVal(value))
        else:
            stored[event_id, key] = FVal(value)

    return stored, opening


def _order_trace_events(
        database: DBHandler,
        cursor: DBCursor,
        events: list[HistoryBaseEntry],
) -> None:
    """A filtered trace may lack other assets that prevented a timestamp from being sorted.

    Prefer the recorded replay order. Before the first pass, sort using known parents.
    """
    if database.get_static_cache(
        cursor, DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
    ) is None:
        order_balance_events(database, events)
        return

    tied: list[int | None] = []
    for _, same_time in groupby(events, key=attrgetter('timestamp')):
        if len(batch := list(same_time)) > 1:
            tied.extend(event.identifier for event in batch)

    if tied:
        positions: dict[int | None, int] = {}
        for chunk, placeholders in get_query_chunks(data=tied):
            positions.update(cursor.execute(
                f'SELECT he.identifier, {BALANCE_REPLAY_SEQUENCE} FROM history_events he '
                f'WHERE he.identifier IN ({placeholders})', chunk,
            ))
        events.sort(key=lambda event: (
            event.timestamp, positions.get(event.identifier, event.sequence_index),
            event.identifier,
        ))


def _trace_rows(
        database: DBHandler,
        bucket: Bucket,
        from_ts: TimestampMS | None = None,
) -> tuple[list[dict[str, Any]], BucketStop | None, dict[str, Any]]:
    """Replay the events of one bucket the way the processor applies them, without writing.

    Each row carries the exact balance before and after the effect, the rule that produced it
    and the balance the last processing pass stored for that event, so a row whose replayed
    balance disagrees with the stored one reveals metrics that are out of date.

    Rebasing tokens are reconciled against on-chain balances during processing, which a read
    can't redo. The stored rebase yield is added back instead and the trace says so.
    """
    settings = CachedSettings().get_settings()
    treat_eth2_as_eth = settings.treat_eth2_as_eth is True
    negative_balance_dust_threshold = settings.negative_balance_dust_threshold
    rebasing_assets = GlobalDBHandler.get_asset_ids_with_flag(AssetFlag.REBASING)
    rebasing = bucket.asset in rebasing_assets
    assets = _bucket_event_assets(bucket=bucket, treat_eth2_as_eth=treat_eth2_as_eth)
    harvest_principals = harvest_exit_principals(database, (bucket.asset,))
    location: LocationIdentifier | None = LocationIdentifier(bucket.location)
    if (
        bucket.protocol == CPT_THEGRAPH and location == LOCATION_ARBITRUM_ONE and
        bucket.asset == A_GRT_ARB.identifier
    ):
        # The incoming delegation is recorded on Ethereum, with the L1 asset.
        location = None
        assets = (*assets, A_GRT)
    event_filter = HistoryEventFilterQuery.make(
        order_by_rules=[
            ('timestamp', True),
            ('sequence_index', True),
            ('history_events_identifier', True),
        ],
        location=location,
        assets=assets,
        exclude_ignored_assets=True,
    )
    with database.conn.read_ctx() as cursor:
        single_exchange_labels = get_single_exchange_labels(cursor=cursor, database=database)
        events, eigenpods = get_accounting_events(
            cursor, DBHistoryEvents(database), event_filter,
            include_eigenpods=location == LOCATION_ETHEREUM and A_ETH in assets,
        )
        stored, opening = _get_stored_metrics(cursor=cursor, bucket=bucket)
        stop = get_bucket_stops(cursor).get(make_bucket_key(
            location=bucket.location,
            location_label=bucket.location_label,
            protocol=bucket.protocol,
            asset=bucket.asset,
        ))
        mapping_states = get_mapping_states(cursor=cursor, events=events)
        _order_trace_events(database, cursor, events)

    rows: list[dict[str, Any]] = []
    balance, stopped, awaiting_rebase = ZERO, False, False
    has_balance = False
    stored_mismatches = 0
    balance_metric = EventMetricKey.BALANCE.serialize()
    rebase_metric = EventMetricKey.REBASE_YIELD.serialize()
    for event in events:
        if opening is not None and event.timestamp >= opening[0]:
            balance, opening = opening[1], None

        rule, effects = Bucket.effects_with_rule(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            single_exchange_labels=single_exchange_labels,
            eigenpod_moves=eigenpods.moves,
        )
        for effect_bucket, direction in effects:
            if effect_bucket != bucket or (
                rule == BucketEffectRule.DELEGATION_MIGRATION and
                direction == EventDirection.OUT and not has_balance
            ):
                continue

            signed = event.amount if direction == EventDirection.IN else -event.amount
            before = balance
            status: TraceRowStatus
            rebase_yield = None
            if stopped:
                status, after = 'skipped_after_stop', balance
            elif event.amount < ZERO:  # the processor stops the bucket without applying the amount
                status, stopped, after, awaiting_rebase = 'stop', True, before, False
            else:
                if direction == EventDirection.OUT and has_balance:
                    if event.amount < before and is_harvest_exit(event, bucket):
                        signed = -before
                    elif event.amount > before:
                        signed += staking_reward(
                            event, bucket, before, negative_balance_dust_threshold,
                            harvest_principals,
                        )
                after = before + signed
                has_balance = True
                if (
                    event.identifier is not None and
                    (rebase_yield := stored.get((event.identifier, rebase_metric))) is not None
                ):
                    after += rebase_yield
                    awaiting_rebase = False
                if not awaiting_rebase:
                    after, _ = clamp_dust_negative_balance(
                        balance=after,
                        threshold=negative_balance_dust_threshold,
                    )
                if after < ZERO and (  # only on-chain rebasing events await reconciliation
                    rebasing and
                    event.asset.identifier in rebasing_assets and
                    isinstance(event, EvmEvent)
                ):
                    status, awaiting_rebase = 'negative_awaiting_rebase_reconciliation', True
                elif after < ZERO:
                    status, stopped = 'stop', True
                else:
                    status = 'applied'
                balance = after

            stored_balance = None if event.identifier is None else stored.get(
                (event.identifier, balance_metric),
            )
            if status == 'applied' and stored_balance is not None and stored_balance != after:
                stored_mismatches += 1
            if from_ts is not None and event.timestamp < from_ts:
                continue

            rows.append({
                'event_identifier': event.identifier,
                'group_identifier': event.group_identifier,
                'timestamp_ms': event.timestamp,
                'sequence_index': event.sequence_index,
                'event_type': event.event_type.serialize(),
                'event_subtype': event.event_subtype.serialize(),
                'event_asset': event.asset.identifier,
                'counterparty': getattr(event, 'counterparty', None),
                'rule': rule.value,
                'direction': 'in' if direction == EventDirection.IN else 'out',
                'signed_amount': str(signed),
                'balance_before': str(before),
                'balance_after': str(after),
                'rebase_yield': None if rebase_yield is None else str(rebase_yield),
                'stored_balance': None if stored_balance is None else str(stored_balance),
                'status': status,
                'customized': HistoryMappingState.CUSTOMIZED in mapping_states.get(
                    event.identifier or -1, (),
                ),
            })

    return rows, stop, {
        'rebasing_asset': rebasing,
        'awaiting_rebase_reconciliation': awaiting_rebase,
        'final_balance': str(balance if opening is None else opening[1]),
        'stored_balance_mismatches': stored_mismatches,
    }


def trace_bucket(
        database: DBHandler,
        bucket: Bucket,
        from_ts: TimestampMS | None = None,
        limit: int = DEFAULT_TRACE_PAGE_SIZE,
        offset: int | None = None,
) -> dict[str, Any]:
    """The ordered effects of every event on one bucket, with exact running balances.

    Without an explicit offset the page starts a few rows before the stop, when there is one,
    so the event that stopped the bucket and what led to it come first.
    """
    rows, stop, summary = _trace_rows(database=database, bucket=bucket, from_ts=from_ts)
    limit = min(max(limit, 1), MAX_TRACE_PAGE_SIZE)
    stop_index = next((idx for idx, row in enumerate(rows) if row['status'] == 'stop'), None)
    if offset is None:
        offset = 0 if stop_index is None else max(stop_index - 10, 0)
    offset = max(offset, 0)
    with database.conn.read_ctx() as cursor:
        processing_state = get_processing_state(cursor=cursor, database=database)

    return {
        'bucket': serialize_bucket(bucket),
        'processing': processing_state,
        'summary': summary | {
            'effects_total': len(rows),
            'stop_row_index': stop_index,
            'skipped_after_stop': sum(row['status'] == 'skipped_after_stop' for row in rows),
            'derived_balances_stale': processing_state['stale_from_ts_ms'] is not None,
        },
        'stop': None if stop is None else _serialize_stop(
            key=make_bucket_key(
                location=bucket.location,
                location_label=bucket.location_label,
                protocol=bucket.protocol,
                asset=bucket.asset,
            ),
            stop=stop,
        ),
        'rows': rows[offset:offset + limit],
        'asset_signals': asset_signals(
            [bucket.asset, *(row['event_asset'] for row in rows[offset:offset + limit])],
        ),
        'pagination': {
            'offset': offset,
            'limit': limit,
            'total': len(rows),
            'truncated': offset + limit < len(rows),
        },
    }


def serialize_issue(issue: DataIssue) -> dict[str, Any]:
    return {
        'id': issue.id,
        'kind': issue.kind,
        'state': issue.state,
        'severity': issue.severity,
        'bucket': serialize_bucket(make_bucket(
            location=issue.location,
            location_label=issue.location_label,
            protocol=issue.protocol,
            asset=issue.asset,
        )),
        'group_identifier': issue.group_identifier,
        'event_identifier': issue.event_identifier,
        'ts_start_ms': issue.ts_start,
        'ts_end_ms': issue.ts_end,
        'created_at_ts_s': issue.created_at,
        'resolved_at_ts_s': issue.resolved_at,
        'auto_remediation_attempts': len(issue.auto_remediation_attempts),
        'suggested_actions': build_suggested_actions(issue),
    }


def list_data_issues(
        database: DBHandler,
        filter_query: DataIssuesFilterQuery,
        pnl_report_filter: HistoryEventFilterQuery | None = None,
) -> dict[str, Any]:
    """The issues matching the filter, with the issues of one transaction grouped together.

    ``groups`` gathers the issues by the transaction (event group) they were raised on, since
    several issues of one transaction usually share a cause. That a group shares a cause is a
    hypothesis, never established by the grouping itself. A balance mismatch says whether it
    is ``observed_only``, see get_accounting_health, and ``asset_signals`` flags the listed
    assets whose metadata looks deceptive.
    """
    manager = DataIssuesManager(database)
    with database.conn.read_snapshot_ctx() as cursor:
        effective_query = (
            filter_query.with_issue_ids(query_pnl_report_open_issue_ids(
                database=database,
                filter_query=pnl_report_filter,
                cursor=cursor,
            ))
            if pnl_report_filter is not None else filter_query
        )
        issues = manager.list_issues(effective_query, cursor=cursor)
        entries_found = manager.count_issues(effective_query, cursor=cursor)
        event_groups = _event_groups(
            cursor=cursor,
            event_identifiers=[
                event_id for issue in issues
                if isinstance(event_id := issue.payload.get('event_identifier'), int)
            ],
        )

    serialized = []
    by_group: dict[str, list[int]] = defaultdict(list)
    for issue in issues:
        entry = serialize_issue(issue)
        if issue.kind == IssueKind.CURRENT_BALANCE_MISMATCH:
            entry['observed_only'] = _is_observed_only(issue)
        if entry['group_identifier'] is None and entry['event_identifier'] is not None:
            entry['group_identifier'] = event_groups.get(entry['event_identifier'])
        if (group := entry['group_identifier']) is not None:
            by_group[group].append(issue.id)
        serialized.append(entry)

    return {
        'entries': serialized,
        'entries_found': entries_found,
        'asset_signals': asset_signals(
            asset for entry in serialized if (asset := entry['bucket']['asset']) != ''
        ),
        'groups': [
            {'group_identifier': group, 'issue_ids': ids, 'shared_cause': 'hypothesis'}
            for group, ids in by_group.items() if len(ids) > 1
        ],
    }


def _is_observed_only(issue: DataIssue) -> bool:
    """Whether a balance mismatch is a holding the account has no history of at all.

    The detector compares such a holding against a zero it verified to have no history, and
    that zero comes with no latest event.
    """
    return (
        issue.payload.get('latest_event_identifier') is None and
        FVal(issue.payload.get('derived_balance', '0')) == ZERO
    )


def _event_groups(cursor: DBCursor, event_identifiers: Sequence[int]) -> dict[int, str]:
    if len(event_identifiers) == 0:
        return {}

    placeholders = ','.join('?' * len(event_identifiers))
    return dict(cursor.execute(
        f'SELECT identifier, group_identifier FROM history_events '
        f'WHERE identifier IN ({placeholders})',
        tuple(event_identifiers),
    ))


def _get_event(database: DBHandler, event_identifier: int) -> HistoryBaseEntry | None:
    with database.conn.read_ctx() as cursor:
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(identifiers=[event_identifier]),
        )
    return events[0] if len(events) == 1 else None


def get_group_events(database: DBHandler, group_identifier: str) -> list[HistoryBaseEntry]:
    with database.conn.read_ctx() as cursor:
        return DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                group_identifiers=[group_identifier],
                order_by_rules=[('sequence_index', True)],
            ),
        )


def _pending_decoding_for_account(
        database: DBHandler,
        location: str,
        location_label: str | None,
) -> int | None:
    """Undecoded transactions of the account on the location's chain, None when that can't
    apply to it. An address tracked on several chains has its transactions of each saved, and
    only the ones of this chain can hold back this bucket."""
    if location not in EVM_LOCATIONS or location_label is None:
        return None

    with database.conn.read_ctx() as cursor:
        return cursor.execute(
            'SELECT COUNT(DISTINCT M.tx_id) FROM evmtx_address_mappings AS M '
            'INNER JOIN evm_transactions AS T ON T.identifier = M.tx_id '
            'WHERE M.address = ? AND T.chain_id = ? AND NOT EXISTS ('
            'SELECT 1 FROM evm_tx_mappings AS D WHERE D.tx_id = M.tx_id AND D.value = ?)',
            (location_label, location_to_chain_id(LocationIdentifier(location)), TX_DECODED),
        ).fetchone()[0]


def _action(tool: str, why: str, **arguments: Any) -> dict[str, Any]:
    return {'tool': tool, 'arguments': arguments, 'why': why}


def _stop_matches_issue_kind(stop: BucketStop, issue_kind: str) -> bool:
    """Whether ``stop`` is the kind of stop that corresponds to ``issue_kind``.

    Older passes stored rebasing failures as ``NEGATIVE_BALANCE`` until the bucket is replayed.
    """
    if issue_kind == IssueKind.REBASING_TOKEN:
        return stop.issue_kind in (IssueKind.NEGATIVE_BALANCE, IssueKind.REBASING_TOKEN)
    return stop.issue_kind == issue_kind


def _explain_bucket_stop_issue(
        database: DBHandler,
        issue: DataIssue,
        bucket: Bucket,
        explanation: dict[str, Any],
) -> tuple[HistoryBaseEntry, list[dict[str, Any]]] | None:
    """Populate the evidence shared by issues whose trigger event stops a bucket.

    Returns ``(trigger, trace_rows)`` when the trigger event still exists, or ``None`` after
    recording ``trigger_event_missing``.
    """
    event_identifier = issue.payload.get('event_identifier')
    if not isinstance(event_identifier, int) or (
        trigger := _get_event(database, event_identifier)
    ) is None:
        explanation['missing_prerequisites'].append({
            'code': 'trigger_event_missing',
            'detail': 'The event that raised the issue no longer exists',
        })
        return None

    treat_eth2_as_eth = CachedSettings().get_entry('treat_eth2_as_eth') is True
    facts, hypotheses = explanation['facts'], explanation['hypotheses']
    group_events = get_group_events(database, trigger.group_identifier)
    with database.conn.read_ctx() as cursor:
        single_exchange_labels = get_single_exchange_labels(cursor=cursor, database=database)
        mapping_states = get_mapping_states(cursor=cursor, events=group_events)
        moves, _ = get_eigenpod_group_effects(cursor, DBHistoryEvents(database), group_events)
    explanation['trigger_event'] = serialize_event_summary(
        event=trigger,
        mapping_states=mapping_states.get(event_identifier, ()),
    ) | serialize_effects(
        event=trigger,
        treat_eth2_as_eth=treat_eth2_as_eth,
        single_exchange_labels=single_exchange_labels,
        eigenpod_moves=moves,
    )
    explanation['same_transaction_effects_on_bucket'] = [
        {
            'event_identifier': event.identifier,
            'sequence_index': event.sequence_index,
            'event_type': event.event_type.serialize(),
            'event_subtype': event.event_subtype.serialize(),
            'rule': rule.value,
            'signed_amount': str(event.amount if direction == EventDirection.IN else -event.amount),  # noqa: E501
        }
        for event in group_events
        for rule, effects in (Bucket.effects_with_rule(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            single_exchange_labels=single_exchange_labels,
            eigenpod_moves=moves,
        ),)
        for effect_bucket, direction in effects
        if effect_bucket == bucket
    ]

    rows, stop, summary = _trace_rows(database=database, bucket=bucket)
    stop_matches_issue = (
        stop is not None and
        stop.event_identifier == event_identifier and
        _stop_matches_issue_kind(stop=stop, issue_kind=issue.kind)
    )
    facts['bucket_stopped_at_this_event'] = stop_matches_issue
    if stop is not None:
        facts['bucket_stop_event_timestamp_ms'] = stop.event_timestamp
        if stop_matches_issue:
            facts.setdefault(
                'derived_balance_before_event',
                str(stop.derived_balance_before_event),
            )
    later = [row for row in rows if row['status'] == 'skipped_after_stop']
    explanation['affected_later_history'] = {
        'events_not_applied': len(later),
        'first_timestamp_ms': later[0]['timestamp_ms'] if later else None,
        'last_timestamp_ms': later[-1]['timestamp_ms'] if later else None,
        'replayed_final_balance': summary['final_balance'],
    }
    if issue.state in (IssueState.RESOLVED, IssueState.DISMISSED):
        if stop_matches_issue:
            explanation['confirmed_conflicts'].append({
                'code': 'closed_issue_but_bucket_still_stopped',
                'detail': f'The issue is {issue.state} but the bucket is still stopped. '
                          'Dismissing or resolving an issue does not repair the history',
            })
    else:
        problem = (
            'invalid event amount'
            if issue.kind == IssueKind.INVALID_EVENT_AMOUNT
            else 'negative balance'
        )
        missing_stop_reason: str | None = None
        if stop is None:
            missing_stop_reason = 'has no processing stop anymore'
        elif stop.event_identifier == event_identifier and not stop_matches_issue:
            missing_stop_reason = f'stop at this event is now for {stop.issue_kind.value}'
        if missing_stop_reason is not None:
            explanation['confirmed_conflicts'].append({
                'code': 'open_issue_without_stop',
                'detail': f'The issue is open but the bucket {missing_stop_reason}, so '
                          f'the last processing pass did not reproduce the {problem}',
            })
    if any(
            HistoryMappingState.CUSTOMIZED in states for states in mapping_states.values()
    ):
        hypotheses.append({
            'code': 'customized_transaction',
            'detail': 'The transaction has customized events, whose effects the current '
                      'decoders would not necessarily produce',
            'basis': ['mapping_states of the transaction events'],
        })
    for attempt in reversed(issue.auto_remediation_attempts):
        if (last_result := attempt.get('result')) is not None:
            facts['last_redecode_comparison'] = last_result
            break

    is_evm_event = isinstance(trigger, EvmEvent) and trigger.location in EVM_LOCATIONS
    explanation['next_actions'].extend([
        _action('trace_bucket', 'See every effect on the bucket up to and after the stop', bucket=serialize_bucket(bucket)),  # noqa: E501
        _action(
            'inspect_transaction',
            (
                'Compare the decoded effects with the receipt transfers'
                if is_evm_event
                else 'Inspect all events in this group and their net effects per bucket'
            ),
            group_identifier=trigger.group_identifier,
        ),
    ])
    if is_evm_event:
        explanation['next_actions'].append(_action(
            'preview_remediation',
            'See what the current decoders would change',
            kind='redecode',
            group_identifiers=[trigger.group_identifier],
        ))
    return trigger, rows


def _explain_negative_balance(
        database: DBHandler,
        issue: DataIssue,
        bucket: Bucket,
        explanation: dict[str, Any],
) -> None:
    payload = issue.payload
    facts, hypotheses = explanation['facts'], explanation['hypotheses']
    if (balance_before := payload.get('derived_balance_before_event')) is not None:
        facts['derived_balance_before_event'] = balance_before
    if (negative := payload.get('in_memory_negative_amount')) is not None:
        facts['balance_after_event'] = negative
        facts['shortfall'] = str(-FVal(negative))
    if payload.get('reason') == 'untracked_exchange':
        facts['withdrawal_from_untracked_exchange'] = True

    if (context := _explain_bucket_stop_issue(
        database=database,
        issue=issue,
        bucket=bucket,
        explanation=explanation,
    )) is None:
        return
    trigger, rows = context

    applied_before = [
        row for row in rows
        if row['status'] == 'applied' and row['timestamp_ms'] <= trigger.timestamp
    ]
    if not any(row['direction'] == 'in' for row in applied_before):
        hypotheses.append({
            'code': 'missing_inflow_history',
            'detail': 'No event before the trigger added this asset to the bucket. The '
                      'inflow may be undecoded, in an unsynced range, or from an untracked '
                      'account or exchange',
            'basis': ['trace_bucket rows before the trigger event'],
        })
    if (
        (shortfall := facts.get('shortfall')) is not None and
        trigger.amount != ZERO and
        FVal(shortfall) <= trigger.amount * RESIDUE_RELATIVE_THRESHOLD
    ):
        hypotheses.append({
            'code': 'decimal_residue',
            'detail': f'The shortfall {shortfall} is negligible next to the amount moved '
                      f'{trigger.amount}. A rounded amount on one leg, rather than missing '
                      'history, would explain it',
            'basis': ['shortfall', 'trigger_event.amount'],
        })


def _explain_invalid_event_amount(
        database: DBHandler,
        issue: DataIssue,
        bucket: Bucket,
        explanation: dict[str, Any],
) -> None:
    if (invalid_amount := issue.payload.get('amount')) is not None:
        explanation['facts']['invalid_amount'] = invalid_amount
    _explain_bucket_stop_issue(
        database=database,
        issue=issue,
        bucket=bucket,
        explanation=explanation,
    )


def explain_data_issue(database: DBHandler, issue_id: int) -> dict[str, Any]:
    """Explain one issue: the facts it rests on, hypotheses about its cause, conflicts between
    the issue and the bucket's actual state, missing prerequisites and next steps.

    May raise NotFoundError if there is no such issue.
    """
    issue = DataIssuesManager(database).get_issue(issue_id)
    bucket = make_bucket(
        location=issue.location,
        location_label=issue.location_label,
        protocol=issue.protocol,
        asset=issue.asset,
    )
    with database.conn.read_ctx() as cursor:
        processing_state = get_processing_state(cursor=cursor, database=database)

    explanation: dict[str, Any] = {
        'issue': serialize_issue(issue),
        'processing': processing_state,
        'facts': {},
        'hypotheses': [],
        'confirmed_conflicts': [],
        'missing_prerequisites': [],
        'next_actions': [],
        'remediation_history': [{
            key: value for key, value in attempt.items()
            if key not in ('transactions', 'divergence', 'revision')
        } for attempt in issue.auto_remediation_attempts],
    }
    if processing_state['stale_from_ts_ms'] is not None:
        explanation['missing_prerequisites'].append({
            'code': 'derived_balances_stale',
            'detail': 'Events changed since the last processing pass, so derived balances '
                      'from stale_from_ts_ms on may not reflect them yet',
        })
    if (pending := _pending_decoding_for_account(
        database=database,
        location=issue.location,
        location_label=bucket.location_label,
    )):
        explanation['missing_prerequisites'].append({
            'code': 'pending_decoding',
            'detail': f'{pending} transactions of the account are not decoded yet',
        })

    cost_basis_context = None
    if issue.kind in (IssueKind.NEGATIVE_BALANCE, IssueKind.REBASING_TOKEN):
        _explain_negative_balance(
            database=database,
            issue=issue,
            bucket=bucket,
            explanation=explanation,
        )
        if issue.kind == IssueKind.REBASING_TOKEN:
            explanation['facts']['rebasing_query_failure'] = issue.payload.get('reason')
            explanation['facts']['block_number'] = issue.payload.get('block_number')
            if issue.payload.get('reason') == 'archive_node_unavailable':
                explanation['missing_prerequisites'].append({
                    'code': 'archive_node_unavailable',
                    'detail': 'Reconciling a rebasing balance needs an archive node',
                })
    elif issue.kind == IssueKind.INVALID_EVENT_AMOUNT:
        _explain_invalid_event_amount(
            database=database,
            issue=issue,
            bucket=bucket,
            explanation=explanation,
        )
    elif issue.kind == IssueKind.CURRENT_BALANCE_MISMATCH:
        payload = issue.payload
        explanation['facts'] |= {
            'derived_balance': payload.get('derived_balance'),
            'observed_balance': payload.get('observed_balance'),
            'delta': payload.get('delta'),
            'observed_at_ts_s': payload.get('queried_at_ts'),
            'latest_event_identifier': payload.get('latest_event_identifier'),
        }
        if (accrued_interest := payload.get('accrued_interest')) is not None:
            explanation['facts']['accrued_interest'] = accrued_interest
        if (delta := payload.get('delta')) is not None and (
            observed := payload.get('observed_balance')
        ) is not None and FVal(observed) != ZERO and abs(FVal(delta)) <= abs(FVal(observed)) * RESIDUE_RELATIVE_THRESHOLD:  # noqa: E501
            explanation['hypotheses'].append({
                'code': 'decimal_residue',
                'detail': 'The difference is negligible next to the balance',
                'basis': ['delta', 'observed_balance'],
            })
        elif delta is not None and FVal(delta) > ZERO:
            explanation['hypotheses'].append({
                'code': 'missing_inflow_history',
                'detail': 'The chain holds more than the history explains',
                'basis': ['delta'],
            })
        elif delta is not None:
            explanation['hypotheses'].append({
                'code': 'missing_outflow_history_or_wrong_direction',
                'detail': 'The history explains more than the chain holds: an outflow is '
                          'missing or an event was given the wrong balance direction',
                'basis': ['delta'],
            })
        explanation['next_actions'].append(_action(
            'trace_bucket',
            'Find the events whose effects disagree with the chain',
            bucket=serialize_bucket(bucket),
        ))
    elif issue.kind == IssueKind.UNMATCHED_BRIDGE:
        payload = issue.payload
        explanation['facts'] |= {
            'direction': payload.get('direction'),
            'counterparty': payload.get('counterparty'),
            'has_bridge_metadata': 'bridge' in payload,
        }
        if (event_identifier := payload.get('event_identifier')) is not None:
            explanation['next_actions'].append(_action(
                'explain_bridge_match',
                'See every candidate counterpart and why it was rejected',
                event_identifier=event_identifier,
            ))
    elif issue.kind == IssueKind.MISSING_PRICE:
        payload = issue.payload
        explanation['facts'] |= {
            'to_asset': payload.get('to_asset'),
            'amount': payload.get('amount'),
            'direction': payload.get('direction'),
        }
    elif issue.kind == IssueKind.MISSING_COST_BASIS:
        with database.conn.read_ctx() as cursor:
            cost_basis_context = get_missing_cost_basis_contexts_for_issues(
                cursor=cursor,
                issues=(issue,),
            ).get(issue.id)
        payload = issue.payload
        explanation['facts'] |= {
            'requested_amount': payload.get('requested_amount'),
            'covered_amount': payload.get('covered_amount'),
            'uncovered_amount': payload.get('uncovered_amount'),
            'fallback_basis': payload.get('fallback_basis'),
        }
        if cost_basis_context is not None:
            explanation['facts']['missing_cost_basis_context'] = cost_basis_context
    elif issue.kind == IssueKind.INCOMPLETE_SWAP:
        payload = issue.payload
        explanation['facts'] |= {
            'event_identifiers': payload.get('event_identifiers'),
            'present_legs': payload.get('present_legs'),
            'missing_or_excluded_reason': payload.get('missing_or_excluded_reason'),
            'excluded_assets': payload.get('excluded_assets'),
        }
    elif issue.kind == IssueKind.UNMATCHED_EXCHANGE_TRANSFER:
        payload = issue.payload
        explanation['facts'] |= {
            'subtype': payload.get('subtype'),
            'amount': payload.get('amount'),
            'tx_ref': payload.get('tx_ref'),
            'address': payload.get('address'),
        }
        if (event_identifier := payload.get('event_identifier')) is not None:
            explanation['next_actions'].append(_action(
                'explain_exchange_transfer_match',
                'See every candidate counterpart and why it was rejected',
                event_identifier=event_identifier,
            ))

    if (
        issue.kind in (
            IssueKind.NEGATIVE_BALANCE, IssueKind.CURRENT_BALANCE_MISMATCH,
            IssueKind.MISSING_COST_BASIS, IssueKind.REBASING_TOKEN,
        ) and issue.location in EVM_LOCATIONS and bucket.protocol is None and
        bucket.location_label is not None and is_checksum_address(bucket.location_label) and
        '/erc721:' not in bucket.asset
    ):
        explanation['next_actions'].insert(0, _action(
            'find_balance_divergence',
            'Check processed wallet balances against an archive node. Local receipts and '
            'decoded events can agree even when the indexer is wrong.',
            issue_id=issue_id,
        ))

    explanation['suggested_actions'] = build_suggested_actions(
        issue=issue,
        cost_basis_context=cost_basis_context,
    )

    if issue.state in (IssueState.DISMISSED, IssueState.RESOLVED) and issue.payload.get(
        'resolution',
    ) is not None:
        explanation['facts']['resolution'] = {
            key: value for key, value in issue.payload['resolution'].items() if key != 'note'
        }

    explanation['asset_signals'] = asset_signals([issue.asset] + (
        [trigger['asset']] if (trigger := explanation.get('trigger_event')) is not None else []
    ))
    return explanation


def _count_later_effects(
        database: DBHandler,
        cursor: DBCursor,
        stops: dict[Bucket, BucketStop],
) -> dict[Bucket, int]:
    """Visit each event once, counting only effects after the exact stored trigger.

    Missing or filtered triggers have unknown impact. Two buckets can count the same
    transfer. Use the replay order for effects with the same timestamp.
    """
    if not stops:
        return {}

    events, pods = get_accounting_events(
        cursor, DBHistoryEvents(database), HistoryEventFilterQuery.make(
            from_ts=Timestamp(min(stop.event_timestamp for stop in stops.values()) // 1000),
            exclude_ignored_assets=True,
            order_by_rules=[
                ('timestamp', True), ('sequence_index', True), ('history_events_identifier', True),
            ],
        ),
    )
    _order_trace_events(database, cursor, events)
    labels = get_single_exchange_labels(cursor=cursor, database=database)
    merge_eth = CachedSettings().get_entry('treat_eth2_as_eth') is True
    swapped = GlobalDBHandler().get_asset_replacements()
    counts: dict[Bucket, int] = {}
    for event in events:
        for bucket, _ in Bucket.from_event(
            event=event,
            treat_eth2_as_eth=merge_eth,
            single_exchange_labels=labels,
            eigenpod_moves=pods.moves,
            swapped_asset_ids=swapped,
        ):
            if bucket in counts:
                counts[bucket] += 1
            elif (stop := stops.get(bucket)) is not None and stop.event_identifier == event.identifier:  # noqa: E501
                counts[bucket] = 0

    return counts


def rank_accounting_issues(
        database: DBHandler,
        limit: int,
        states: list[IssueState] | None = None,
) -> dict[str, Any]:
    """Rank distinct affected buckets before limiting. Related issues are evidence of
    overlap, not a claim that repairing the stop will resolve every issue in the bucket.
    """
    by_bucket: dict[Bucket, list[DataIssue]] = defaultdict(list)
    by_group: dict[str, list[int]] = defaultdict(list)
    with database.conn.read_snapshot_ctx() as cursor:
        processing = get_processing_state(cursor, database)
        issues = DataIssuesManager(database).list_issues(
            DataIssuesFilterQuery.make(states=states or OPEN_ISSUE_STATES), cursor=cursor,
        )
        for issue in issues:
            by_bucket[make_bucket(
                issue.location, issue.location_label, issue.protocol, issue.asset,
            )].append(issue)
            if issue.group_identifier:
                by_group[issue.group_identifier].append(issue.id)
        stops = {
            bucket: stop for key, stop in get_bucket_stops(cursor).items()
            if (bucket := make_bucket(*key)) in by_bucket
        }
        later = _count_later_effects(database, cursor, stops)

    entries: list[dict[str, Any]] = []
    for bucket, related in by_bucket.items():
        stop = stops.get(bucket)
        trigger = next((
            issue for issue in related if stop is not None and
            issue.event_identifier == stop.event_identifier and
            _stop_matches_issue_kind(stop, issue.kind)
        ), None)
        first = trigger or min(related, key=lambda x: (x.ts_start, x.id))
        shared = by_group.get(first.group_identifier or '', [])
        entries.append({
            'issue_id': first.id,
            'kind': first.kind,
            'state': first.state,
            'bucket': serialize_bucket(bucket),
            'group_identifier': first.group_identifier,
            'blocked': stop is not None,
            'stop_event_identifier': stop.event_identifier if stop else None,
            'affected_later_events': later.get(bucket) if stop else 0,
            'issues_by_kind': dict(Counter(issue.kind for issue in related)),
            'issues_in_bucket': len(related),
            'cost_basis_at_or_after_stop': sum(
                issue.kind == IssueKind.MISSING_COST_BASIS and
                issue.ts_start >= stop.event_timestamp
                for issue in related
            ) if stop else 0,
            'auto_remediation_attempts': len(first.auto_remediation_attempts),
            'same_group': [{'issue_id': i} for i in shared if i != first.id][:10],
            'same_group_count': max(len(shared) - 1, 0),
        })

    entries.sort(key=lambda row: (
        -(row['affected_later_events'] or 0),
        -row['cost_basis_at_or_after_stop'],
        -row['issues_in_bucket'],
        row['issue_id'],
    ))
    return {
        'processing': processing,
        'issues_found': len(issues),
        'buckets_found': len(entries),
        'entries': entries[:limit],
    }
