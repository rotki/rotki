import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Any, Final, Literal, cast, overload

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.api.v1.types import IncludeExcludeFilterData
from rotkehlchen.api.websockets.typedefs import (
    ProgressUpdateSubType,
    UserMessageEntry,
    WSMessageType,
)
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.arbitrum_one.modules.hyperliquid.constants import (
    BRIDGE_ADDRESS as HYPERLIQUID_BRIDGE_ADDRESS,
)
from rotkehlchen.chain.bitcoin.bch.validation import is_valid_bitcoin_cash_address
from rotkehlchen.chain.bitcoin.validation import is_valid_btc_address
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.monerium.constants import CPT_MONERIUM
from rotkehlchen.chain.evm.decoding.superfluid.constants import CPT_SUPERFLUID
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import HOUR_IN_SECONDS, ZERO
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_ETH, A_ETH2
from rotkehlchen.constants.timing import BTC_BCH_FORK_TS, DAY_IN_SECONDS
from rotkehlchen.db.cache import (
    IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX,
    DBCacheDynamic,
    DBCacheStatic,
    bump_cost_basis_match_cache_version,
    mark_stale_from_ts,
)
from rotkehlchen.db.constants import (
    CHAIN_EVENT_FIELDS,
    CHAIN_EVENT_NULL_FIELDS,
    CHAIN_FIELD_LENGTH,
    COST_BASIS_LINK_TYPES,
    ETH_STAKING_EVENT_FIELDS,
    ETH_STAKING_EVENT_NULL_FIELDS,
    ETH_STAKING_FIELD_LENGTH,
    HISTORY_BASE_ENTRY_FIELDS,
    HISTORY_BASE_ENTRY_LENGTH,
    HISTORY_MAPPING_KEY_STATE,
    LP_PROFIT_EXTRA_DATA_KEY,
    SQL_VARIABLE_CHUNK_SIZE,
    TX_DECODED,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.filtering import (
    ALL_EVENTS_DATA_JOIN,
    EVENTS_BY_COUNTERPARTY_JOIN,
    EVENTS_WITH_COUNTERPARTY_JOIN,
    DBEqualsFilter,
    DBIgnoredActionsFilter,
    DBIgnoredAssetsFilter,
    DBMultiIntegerFilter,
    DBTimestampFilter,
    DBUntrackedWithdrawalsFilter,
    EthDepositEventFilterQuery,
    EthWithdrawalFilterQuery,
    EvmEventFilterQuery,
    HistoryBaseEntryFilterQuery,
    HistoryEventFilterQuery,
    HistoryEventWithCounterpartyFilterQuery,
    HistoryEventWithTxRefFilterQuery,
    SolanaEventFilterQuery,
)
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.constants import ALL_SUPPORTED_EXCHANGES
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.bucket_state import delete_balance_checks_of_cleared_accounts
from rotkehlchen.history.events.constants import CHAIN_ENTRY_TYPES, STAKING_ENTRY_TYPES
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.bank_transaction import BankTransactionEvent
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntry,
    HistoryBaseEntryType,
    HistoryEvent,
)
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.eth2 import (
    EthBlockEvent,
    EthDepositEvent,
    EthWithdrawalEvent,
)
from rotkehlchen.history.events.structures.evm_event import BRIDGE_EXTRA_DATA_KEY, EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.onchain_event import OnchainEvent
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.solana_swap import SolanaSwapEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import query_price_or_use_default
from rotkehlchen.history.streams import STREAM_PREFIX
from rotkehlchen.locations.chains import (
    BITCOIN_LOCATIONS,
    is_bitcoin_location,
    is_evm_location,
    is_evm_or_evmlike_location,
    location_from_chain,
    location_to_chain,
    location_to_chain_id,
)
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_EXTERNAL,
    LOCATION_SOLANA,
    LOCATION_ZKSYNC_LITE,
)
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_fval
from rotkehlchen.types import (
    CHAINS_WITH_TRANSACTIONS,
    BTCTxId,
    ChainID,
    ChecksumEvmAddress,
    CostBasisMethod,
    EVMTxHash,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.user_messages import LocalDbProblem, UnknownAssetSeen
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping, Sequence

    from rotkehlchen.chain.solana.rpc import Signature
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

NOTES_ADDRESS_MARKER_RE = re.compile(r'\b(?:to|from)\b\s+(.+)$')

_PROTECTED_EVENT_BINDINGS: Final = (
    HISTORY_MAPPING_KEY_STATE,
    HistoryMappingState.CUSTOMIZED.serialize_for_db(),
    HistoryMappingState.MATCHED.serialize_for_db(),
)

HISTORY_EVENT_INSERT_COLUMNS: Final = (
    'entry_type, group_identifier, sequence_index, timestamp, location, '
    'location_label, asset, amount, notes, type, subtype, extra_data, ignored'
)
HISTORY_EVENT_INSERT_ROW_PLACEHOLDER: Final = '(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
HISTORY_EVENT_BULK_BATCH_SIZES: Final[tuple[int, ...]] = tuple(
    size for size in (256, 128, 64, 32, 16, 8, 4, 2, 1)
    if size <= SQL_VARIABLE_CHUNK_SIZE // 13
)
HISTORY_EVENT_INSERT_CHUNK_SIZE: Final = HISTORY_EVENT_BULK_BATCH_SIZES[0]
HISTORY_EVENT_INSERT_SQL_BY_SIZE: Final[dict[int, str]] = {
    size: (
        f'INSERT OR IGNORE INTO history_events({HISTORY_EVENT_INSERT_COLUMNS}) '
        f'VALUES {",".join([HISTORY_EVENT_INSERT_ROW_PLACEHOLDER] * size)} '
        'RETURNING identifier, group_identifier, sequence_index'
    )
    for size in HISTORY_EVENT_BULK_BATCH_SIZES
}
HISTORY_EVENT_LOOKUP_SQL_BY_SIZE: Final[dict[int, str]] = {
    size: (
        'SELECT identifier, entry_type, group_identifier, sequence_index, timestamp, '
        'location, location_label, asset, amount, notes, type, subtype, extra_data, '
        'ignored FROM history_events '
        f'WHERE (group_identifier, sequence_index) IN (VALUES {",".join(["(?, ?)"] * size)})'
    )
    for size in HISTORY_EVENT_BULK_BATCH_SIZES
}
HISTORY_EVENT_CUSTOMIZED_LOOKUP_SQL_BY_SIZE: Final[dict[int, str]] = {
    size: (
        'SELECT parent_identifier FROM history_events_mappings '
        f'WHERE parent_identifier IN ({",".join(["?"] * size)}) AND name=? AND value=?'
    )
    for size in HISTORY_EVENT_BULK_BATCH_SIZES
}
HISTORY_EVENT_IGNORED_ASSETS_LOOKUP_SQL_BY_SIZE: Final[dict[int, str]] = {
    size: (
        "SELECT value FROM multisettings WHERE name = 'ignored_asset' "
        f'AND value IN ({",".join(["?"] * size)})'
    )
    for size in HISTORY_EVENT_BULK_BATCH_SIZES
}
HISTORY_EVENT_UPDATE_WITH_IGNORED_SQL: Final = (
    'UPDATE history_events SET entry_type=?, group_identifier=?, '
    'sequence_index=?, timestamp=?, location=?, location_label=?, asset=?, '
    'amount=?, notes=?, type=?, subtype=?, extra_data=?, ignored=? '
    'WHERE identifier=?'
)


def iter_fixed_size_batches[T](
        items: Sequence[T],
        batch_sizes: Sequence[int] = HISTORY_EVENT_BULK_BATCH_SIZES,
) -> Iterator[Sequence[T]]:
    """Yield slices of ``items`` whose lengths come only from ``batch_sizes`` (descending,
    ending with 1) so SQLite's statement cache sees a small, bounded set of SQL shapes."""
    offset = 0
    total = len(items)
    for batch_size in batch_sizes:
        while total - offset >= batch_size:
            yield items[offset:offset + batch_size]
            offset += batch_size


def get_bitcoin_counterparty_addresses(
        location: LocationIdentifier,
        notes: str | None,
) -> list[str]:
    """Extract counterparty addresses from normalized bitcoin/bch notes."""
    if notes is None:
        return []

    if (match := NOTES_ADDRESS_MARKER_RE.search(notes)) is None:
        return []

    validator = is_valid_btc_address if location == LOCATION_BITCOIN else (
        lambda value: is_valid_bitcoin_cash_address(value) or is_valid_btc_address(value)
    )
    return [
        address for entry in match.group(1).split(',')
        if validator(address := entry.strip())
    ]


def _build_matched_movement_exclusion(
        filter_query: HistoryBaseEntryFilterQuery,
        prepared_conditions: tuple[list[str], list[str], list[Any]],
) -> tuple[str, list[Any]]:
    """Keep one visible group per connected set of movements before pagination.

    A multi-match links separate transactions, each of which can have its own
    movements. Give such transactions one key even if a filter hides the linking
    movement. The latest visible movement wins, with smaller ids breaking ties.
    If no movement is visible, keep the latest visible transaction instead.
    """
    base_filters, bindings = filter_query.prepare(
        with_pagination=False,
        with_order=False,
        with_group_by=False,
        without_ignored_asset_filter=True,
        prepared_conditions=prepared_conditions,
    )
    filtered_groups = visible = visible_movement = ''
    if base_filters:
        filtered_groups = (
            'filtered_groups AS (SELECT group_identifier FROM ('
                f'SELECT {filter_query.get_columns()} {filter_query.get_join_query()}) '
                f'{base_filters}'
            '), '
        )
        visible = 'WHERE member IN filtered_groups'
        visible_movement = 'AND movement IN filtered_groups'

    # Only a movement with multiple links can join different transactions. Propagate
    # the smallest such ID through their groups, including the movement itself since
    # it can also appear on the other side of a symmetric exchange match.
    link_type = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
    sql = (
        'group_identifier NOT IN ('
        f'WITH RECURSIVE {filtered_groups}multi AS MATERIALIZED ('
            'SELECT DISTINCT l.left_event_id, h.group_identifier AS member '
            'FROM history_event_links l JOIN history_events h '
            'ON h.identifier IN (l.left_event_id, l.right_event_id) '
            'WHERE l.link_type = ? AND l.left_event_id IN ('
                'SELECT left_event_id FROM history_event_links WHERE link_type = ? '
                'GROUP BY left_event_id HAVING COUNT(*) > 1'
            ')'
        '), connected(member, root) AS ('
            'SELECT member, MIN(left_event_id) FROM multi GROUP BY member '
            'UNION SELECT b.member, c.root FROM connected c '
            'CROSS JOIN multi a ON a.member = c.member AND a.left_event_id > c.root '
            'CROSS JOIN multi b ON b.left_event_id = a.left_event_id'
        '), aliases AS ('
            'SELECT member, MIN(root) AS root FROM connected GROUP BY member'
        '), links AS MATERIALIZED ('
            'SELECT root, '
            'm.group_identifier AS movement, m.timestamp AS move_ts, l.left_event_id, '
            't.group_identifier AS txn, t.timestamp AS txn_ts, l.right_event_id '
            'FROM history_event_links l '
            'JOIN history_events m ON m.identifier = l.left_event_id '
            'JOIN history_events t ON t.identifier = l.right_event_id '
            'LEFT JOIN aliases ON member = t.group_identifier '
            'WHERE l.link_type = ? AND (m.entry_type != t.entry_type '
            'OR l.left_event_id < l.right_event_id)'
        '), candidates(member, component, side, ts, eid) AS ('
            'SELECT movement, COALESCE(root, txn), 0, move_ts, left_event_id FROM links '
            'UNION ALL SELECT txn, root, 1, txn_ts, right_event_id FROM links '
            'WHERE root IS NOT NULL'
        f') SELECT txn FROM links WHERE root IS NULL {visible_movement} '
        'UNION ALL SELECT member FROM ('
            'SELECT member, FIRST_VALUE(member) OVER ('
                'PARTITION BY component ORDER BY side, ts DESC, eid'
            f') AS winner FROM candidates {visible}'
        ') WHERE member != winner)'
    )
    return sql, [*bindings, link_type, link_type, link_type]


type HistoryEventsReturnType = list[HistoryBaseEntry] | list[tuple[int, HistoryBaseEntry]]


@dataclass(frozen=True)
class HistoryEventsResult:
    events: HistoryEventsReturnType
    ignored_group_identifiers: set[str]
    entries_with_limit_count: int | None = None


@dataclass(frozen=True)
class HistoryEventsWithCountResult(HistoryEventsResult):
    entries_found: int = 0
    entries_with_limit: int = 0


class DBHistoryEvents:
    @staticmethod
    def transaction_events_reference_address(
            cursor: DBCursor,
            tx_ref: bytes,
            location: LocationIdentifier,
            address: str,
    ) -> bool:
        """Return whether a transaction already has an event attributed to address."""
        return cursor.execute(
            'SELECT 1 FROM history_events h '
            'INNER JOIN chain_events_info c ON h.identifier=c.identifier '
            'WHERE c.tx_ref=? AND h.location=? AND h.location_label=? LIMIT 1',
            (tx_ref, location, address),
        ).fetchone() is not None

    def __init__(self, database: DBHandler) -> None:
        self.db = database

    @staticmethod
    def rule_status_revision(cursor: DBCursor) -> tuple[int | None, str | None]:
        """A new sibling can change a pair. The match version covers edits and deletions,
        while the highest event ID covers appends without invalidating on unrelated writes.
        """
        return cursor.execute(
            'SELECT MAX(identifier), (SELECT value FROM key_value_cache WHERE name=?) '
            'FROM history_events',
            (DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION.value,),
        ).fetchone()

    def get_address_interactions(self) -> list[dict[str, str]]:
        """Return tracked-account interactions, including directed matched bridge legs
        and deposits to a shared exchange deposit address.

        Ordinary event pairs are unordered and chain-local. Bridge links retain their
        deposit-to-withdrawal direction and require a transaction reference on both legs;
        synthetic plain history counterparts cannot provide a transaction interaction.

        A shared exchange deposit address can reveal a link between accounts, although
        exchanges may reuse addresses across customers. An address is recognized from an
        onchain exchange transfer or an exchange-reported deposit. Each transaction to
        that address is reported separately, within its chain.
        The public Hyperliquid bridge on Arbitrum is excluded: all users share it,
        so deposits to it do not provide evidence of common account ownership.

        The exchange behind a recognized address is reported only when the evidence names
        exactly one exchange: the counterparty of an onchain exchange transfer or the
        location of the exchange asset movement that reported the address. Conflicting or
        missing evidence still links the accounts but leaves the exchange out.
        """
        interactions: list[dict[str, str]] = []
        chain_data = {}
        bridge_chain_bindings: list[str | int] = []
        exchange_locations = tuple(sorted({str(location) for location in ALL_SUPPORTED_EXCHANGES}))
        exchange_placeholders = ','.join('?' for _ in exchange_locations)
        with self.db.conn.read_ctx() as cursor:
            for chain in CHAINS_WITH_TRANSACTIONS:
                location = location_from_chain(chain)
                collation = 'NOCASE' if is_evm_or_evmlike_location(location) else 'BINARY'
                addresses = 'SELECT identifier, address FROM chain_events_info'
                if is_bitcoin_location(location):
                    addresses = (
                        'SELECT event_identifier AS identifier, address '
                        'FROM bitcoin_events_addresses'
                    )
                rows = cursor.execute(
                    'SELECT DISTINCT MIN(source.account, target.account) AS source, '
                    'MAX(source.account, target.account) AS target, c.tx_ref '
                    'FROM history_events h '
                    'JOIN chain_events_info c ON c.identifier=h.identifier '
                    f'JOIN ({addresses}) a ON a.identifier=h.identifier '
                    'JOIN blockchain_accounts source ON source.blockchain=? '
                    f'AND source.account=h.location_label COLLATE {collation} '
                    'JOIN blockchain_accounts target ON target.blockchain=source.blockchain '
                    f'AND target.account=a.address COLLATE {collation} '
                    f'WHERE h.location=? AND source.account!=target.account COLLATE {collation} '
                    'ORDER BY source, target, c.tx_ref',
                    (chain.value, location),
                )
                event_class = (
                    BitcoinEvent if is_bitcoin_location(location) else
                    SolanaEvent if location == LOCATION_SOLANA else EvmEvent
                )
                chain_data[location] = (chain.serialize(), event_class)
                bridge_chain_bindings.extend((
                    location, chain.value, int(is_evm_or_evmlike_location(location)),
                ))
                interactions.extend({
                    'chain': chain.serialize(),
                    'source': source,
                    'target': target,
                    'tx_hash': str(event_class._deserialize_tx_ref(tx_ref)),
                } for source, target, tx_ref in rows)

                rows = cursor.execute(
                    'WITH evidence(address, exchange) AS ('
                    'SELECT a.address, '
                    f'CASE WHEN c.counterparty IN ({exchange_placeholders}) '
                    'THEN c.counterparty END FROM history_events h '
                    f'JOIN ({addresses}) a ON a.identifier=h.identifier '
                    'JOIN chain_events_info c ON c.identifier=h.identifier '
                    'WHERE h.location=? AND h.type=? AND h.subtype=? '
                    "UNION SELECT json_extract(h.extra_data, '$.address'), "
                    f'CASE WHEN h.location IN ({exchange_placeholders}) THEN h.location END '
                    'FROM history_events h WHERE h.entry_type=? AND h.subtype=? '
                    "AND json_extract(h.extra_data, '$.address') IS NOT NULL "
                    "AND (json_extract(h.extra_data, '$.blockchain') IS NULL OR "
                    "json_extract(h.extra_data, '$.blockchain')=?)"
                    '), deposit_addresses(address, exchange) AS ('
                    f'SELECT address, CASE WHEN COUNT(DISTINCT exchange)=1 THEN MIN(exchange) END '
                    f'FROM evidence GROUP BY address COLLATE {collation}'
                    '), deposits(account, address, tx_ref, exchange) AS ('
                    'SELECT DISTINCT account.account, a.address, c.tx_ref, d.exchange '
                    'FROM history_events h '
                    'JOIN chain_events_info c ON c.identifier=h.identifier '
                    f'JOIN ({addresses}) a ON a.identifier=h.identifier '
                    'JOIN blockchain_accounts account ON account.blockchain=? '
                    f'AND account.account=h.location_label COLLATE {collation} '
                    f'JOIN deposit_addresses d ON d.address=a.address COLLATE {collation} '
                    'WHERE h.location=? AND ((h.type=? AND h.subtype=?) '
                    'OR (h.type=? AND h.subtype=?)) '
                    'AND NOT (h.location=? AND a.address=? COLLATE NOCASE) '
                    'AND NOT EXISTS (SELECT 1 FROM blockchain_accounts tracked '
                    f'WHERE tracked.blockchain=? AND tracked.account=a.address COLLATE {collation})'  # noqa: E501
                    ') SELECT DISTINCT MIN(own.account, other.account) AS source, '
                    'MAX(own.account, other.account) AS target, own.address, own.tx_ref, '
                    'own.exchange FROM deposits own JOIN deposits other '
                    f'ON other.address=own.address COLLATE {collation} '
                    f'AND other.account!=own.account COLLATE {collation} '
                    'ORDER BY source, target, own.tx_ref',
                    (
                        *exchange_locations,
                        location,
                        HistoryEventType.EXCHANGE_TRANSFER.serialize(),
                        HistoryEventSubType.SPEND.serialize(),
                        *exchange_locations,
                        HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize_for_db(),
                        HistoryEventSubType.RECEIVE.serialize(),
                        chain.serialize(),
                        chain.value,
                        location,
                        HistoryEventType.SPEND.serialize(),
                        HistoryEventSubType.NONE.serialize(),
                        HistoryEventType.EXCHANGE_TRANSFER.serialize(),
                        HistoryEventSubType.SPEND.serialize(),
                        LOCATION_ARBITRUM_ONE,
                        HYPERLIQUID_BRIDGE_ADDRESS,
                        chain.value,
                    ),
                )
                interactions.extend({
                    'chain': chain.serialize(),
                    'source': source,
                    'target': target,
                    'tx_hash': str(event_class._deserialize_tx_ref(tx_ref)),
                    'deposit_address': deposit_address,
                    **({'deposit_exchange': exchange} if exchange is not None else {}),
                } for source, target, deposit_address, tx_ref, exchange in rows)

            # Resolve each leg against accounts on its own chain in one query. The
            # link, not event metadata or a shared transaction hash, establishes the pair.
            rows = cursor.execute(
                'WITH chains(location, blockchain, is_evm) AS (VALUES '
                f'{",".join("(?, ?, ?)" for _ in CHAINS_WITH_TRANSACTIONS)}) '
                'SELECT DISTINCT deposit.location, source.account, deposit_tx.tx_ref, '
                'withdrawal.location, target.account, withdrawal_tx.tx_ref '
                'FROM history_event_links link '
                'JOIN history_events deposit ON deposit.identifier=link.left_event_id '
                'JOIN history_events withdrawal ON withdrawal.identifier=link.right_event_id '
                'JOIN chain_events_info deposit_tx ON deposit_tx.identifier=deposit.identifier '
                'JOIN chain_events_info withdrawal_tx ON withdrawal_tx.identifier=withdrawal.identifier '  # noqa: E501
                'JOIN chains source_chain ON source_chain.location=deposit.location '
                'JOIN chains target_chain ON target_chain.location=withdrawal.location '
                'JOIN blockchain_accounts source ON source.blockchain=source_chain.blockchain '
                'AND ((source_chain.is_evm=1 AND source.account=deposit.location_label COLLATE NOCASE) '  # noqa: E501
                'OR (source_chain.is_evm=0 AND source.account=deposit.location_label COLLATE BINARY)) '  # noqa: E501
                'JOIN blockchain_accounts target ON target.blockchain=target_chain.blockchain '
                'AND ((target_chain.is_evm=1 AND target.account=withdrawal.location_label COLLATE NOCASE) '  # noqa: E501
                'OR (target_chain.is_evm=0 AND target.account=withdrawal.location_label COLLATE BINARY)) '  # noqa: E501
                'WHERE link.link_type=? AND deposit.location!=withdrawal.location '
                'AND source.account!=target.account COLLATE BINARY '
                'AND (source_chain.is_evm=0 OR target_chain.is_evm=0 '
                'OR source.account!=target.account COLLATE NOCASE)',
                [*bridge_chain_bindings, HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db()],
            )
            for source_location, source, source_tx, target_location, target, target_tx in rows:
                source_chain, source_event_class = chain_data[source_location]
                target_chain, target_event_class = chain_data[target_location]
                interactions.append({
                    'chain': source_chain,
                    'source': source,
                    'target': target,
                    'tx_hash': str(source_event_class._deserialize_tx_ref(source_tx)),
                    'target_chain': target_chain,
                    'target_tx_hash': str(target_event_class._deserialize_tx_ref(target_tx)),
                })

        return sorted(
            interactions,
            key=lambda row: (
                row['chain'], row['source'], row['target'], row['tx_hash'],
                row.get('target_chain', ''), row.get('target_tx_hash', ''),
                row.get('deposit_address', ''),
            ),
        )

    @staticmethod
    def _mark_events_modified(
            write_cursor: DBCursor,
            timestamp: TimestampMS,
            cost_basis_from_ts: TimestampMS | None = None,
    ) -> None:
        """Track earliest modified event timestamp and when modification occurred.

        Updates two cache entries for the balances and the same two for the cost basis so that
        both pipelines always go stale together:
        - STALE_*_FROM_TS: the minimum event timestamp that may need re-processing
        - STALE_*_MODIFICATION_TS: monotonically advancing modification marker (for detecting
          concurrent modifications during processing)

        When ``cost_basis_from_ts`` is earlier than ``timestamp`` (for example, when a modified
        event belongs to an ``ASSET_MOVEMENT_MATCH`` component with an earlier leg), balances are
        marked stale from ``timestamp`` while cost basis is marked stale from
        ``cost_basis_from_ts`` in a single write per marker pair.
        """

        if cost_basis_from_ts is None or cost_basis_from_ts >= timestamp:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=timestamp)
            return

        mark_stale_from_ts(
            write_cursor=write_cursor,
            from_ts=timestamp,
            include_cost_basis=False,
        )
        mark_stale_from_ts(
            write_cursor=write_cursor,
            from_ts=cost_basis_from_ts,
            include_balances=False,
        )

    def mark_asset_events_modified(self, write_cursor: DBCursor, asset: str) -> None:
        """Mark historical balances stale from the first event holding the given asset."""
        if (first_event := write_cursor.execute(
            'SELECT MIN(timestamp) FROM history_events WHERE asset=?',
            (asset,),
        ).fetchone()) is not None and first_event[0] is not None:
            self._mark_events_modified(
                write_cursor=write_cursor,
                timestamp=TimestampMS(first_event[0]),
            )

    def apply_manual_price_changes(self) -> None:
        """Mark cost basis stale for manual edits and ECB revisions since
        this profile last looked, whichever profile changed them.

        All profiles share the global DB. Check for changes at login, after manual edits
        and before scheduling or starting a cost basis pass. Only the recent changes are kept
        there, so a profile that missed some that were removed since marks its whole cost
        basis stale instead.
        """

        def last_applied_id(cursor: DBCursor) -> int:
            row = cursor.execute(
                'SELECT value FROM key_value_cache WHERE name=?',
                (DBCacheStatic.LAST_MANUAL_PRICE_CHANGE_ID.value,),
            ).fetchone()
            return -1 if row is None else int(row[0])

        with self.db.conn.read_ctx() as cursor:
            after_id = last_applied_id(cursor)
        changes, pruned_through = GlobalDBHandler.get_manual_price_changes(after_id)
        if not changes and after_id >= pruned_through:
            return  # the scheduler usually has nothing to apply

        with self.db.user_write() as write_cursor:
            # Another caller may have advanced the profile while we read the global DB.
            if (current_id := last_applied_id(write_cursor)) > after_id:
                after_id = current_id
                changes = [change for change in changes if change[0] > after_id]
            if after_id < pruned_through:  # changes this profile did not apply were removed
                if (first_event := write_cursor.execute(
                    'SELECT MIN(timestamp) FROM history_events',
                ).fetchone()[0]) is not None:
                    mark_stale_from_ts(
                        write_cursor=write_cursor,
                        from_ts=TimestampMS(first_event),
                        include_balances=False,
                    )
            elif len(changes) == 0:
                return
            elif self.db.get_settings(write_cursor).cost_basis_method == CostBasisMethod.FRANCE:
                # Any holding can price a sale of another asset. Invalidate the portfolio
                # once for the entire batch, including any earlier same-day FX conversions.
                earliest = min(change[3] for change in changes)
                self._mark_cost_basis_stale_for_price_change(
                    write_cursor=write_cursor,
                    from_asset=None,
                    to_asset=None,
                    timestamp=earliest,
                )
            else:
                for _, from_identifier, to_identifier, timestamp in changes:
                    try:
                        self._mark_cost_basis_stale_for_price_change(
                            write_cursor=write_cursor,
                            from_asset=Asset(from_identifier),
                            to_asset=Asset(to_identifier),
                            timestamp=timestamp,
                        )
                    except UnknownAsset as e:  # the asset was deleted along with its prices
                        log.debug('Skipping price change of a deleted asset: %s', e)

            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                (
                    DBCacheStatic.LAST_MANUAL_PRICE_CHANGE_ID.value,
                    str(max((change[0] for change in changes), default=pruned_through)),
                ),
            )

    @staticmethod
    def _mark_cost_basis_stale_for_price_change(
            write_cursor: DBCursor,
            from_asset: Asset | None,
            to_asset: Asset | None,
            timestamp: Timestamp,
    ) -> None:
        """Invalidate from the first event that could use the changed historical price.

        May raise UnknownAsset if either asset is no longer in the global DB.
        """
        window_start = timestamp - HOUR_IN_SECONDS
        if from_asset is None:  # Portfolio-wide batch. FX rates can apply to the entire UTC day.
            window_start = min(window_start, timestamp - timestamp % DAY_IN_SECONDS)
        window_start_ms = ts_sec_to_ms(Timestamp(max(0, window_start)))
        if from_asset is None or to_asset is None or (from_asset.is_fiat() and to_asset.is_fiat()):
            row = write_cursor.execute(
                'SELECT MIN(timestamp) FROM history_events WHERE timestamp >= ?',
                (window_start_ms,),
            ).fetchone()
        else:
            assets = [from_asset.identifier]
            # A stream may use the cached one-to-one underlying quote. Limit dependency
            # checks to assets with calculated accruals in this profile.
            assets.extend(row[0] for row in write_cursor.execute(
                'SELECT DISTINCT asset FROM history_events WHERE group_identifier GLOB ? '
                'AND sequence_index<0 AND timestamp>=? AND json_valid(extra_data) '
                "AND json_extract(extra_data,'$.stream_underlying')=?",
                (STREAM_PREFIX + '*', window_start_ms, from_asset.identifier),
            ))
            if to_asset != from_asset and not to_asset.is_fiat():
                assets.append(to_asset.identifier)
            if A_ETH.identifier in assets:  # PriceHistorian also uses ETH prices for ETH2 events.
                assets.append(A_ETH2.identifier)
            placeholders = ','.join('?' * len(assets))
            query = (
                'SELECT MIN(timestamp) FROM history_events '
                f'WHERE asset IN ({placeholders}) AND timestamp >= ?'
            )
            bindings: list[str | int] = [*assets, window_start_ms]
            if A_BTC.identifier in assets and window_start_ms < (cutoff := BTC_BCH_FORK_TS * 1000):
                # BCH wallets can contain pre-fork Bitcoin history with no BTC rows.
                query += ' OR (asset=? AND location=? AND timestamp >= ? AND timestamp < ?)'
                bindings.extend((
                    A_BCH.identifier, LOCATION_BITCOIN_CASH, window_start_ms, cutoff,
                ))
            row = write_cursor.execute(query, bindings).fetchone()

        if row is not None and row[0] is not None:
            mark_stale_from_ts(
                write_cursor=write_cursor,
                from_ts=TimestampMS(row[0]),
                include_balances=False,
            )

    def _execute_and_track_modified(
            self,
            write_cursor: DBCursor,
            result: DBCursor | Sequence[tuple[TimestampMS]],
    ) -> int:
        """Iterate cursor results, track earliest timestamp, and return count.
        Single-pass iteration to compute both count and minimum timestamp.
        """
        count, min_ts = 0, None
        for (ts,) in result:
            count += 1
            if min_ts is None or ts < min_ts:
                min_ts = ts

        if count > 0 and min_ts is not None:
            self._mark_events_modified(write_cursor=write_cursor, timestamp=min_ts)
        return count

    def mark_events_stale_by_query(
            self,
            write_cursor: DBCursor,
            query: str,
            bindings: tuple,
    ) -> int:
        """Mark the historical balances stale from the earliest timestamp the given query
        selects, without modifying any event.

        This is for changes that alter how already stored events are interpreted (e.g. an
        eth account being tracked or untracked flipping whether its validator withdrawals
        count) rather than changing the events themselves.

        The query must select a single timestamp column. Returns the number of rows it matched.
        """
        return self._execute_and_track_modified(
            write_cursor=write_cursor,
            result=write_cursor.execute(query, bindings),
        )

    @staticmethod
    def get_min_linked_movement_timestamp(
            cursor: DBCursor,
            target_where_clause: str,
            target_bindings: Sequence[Any],
    ) -> TimestampMS | None:
        """Return the earliest timestamp of any `ASSET_MOVEMENT_MATCH` counterpart linked to
        `history_events` rows matching `target_where_clause` (aliased as `target`), or None.
        """
        row = cursor.execute(
            'SELECT MIN(other.timestamp) '
            'FROM history_events target '
            'JOIN history_event_links l '
            'ON l.link_type = ? AND '
            '(l.left_event_id = target.identifier OR l.right_event_id = target.identifier) '
            'JOIN history_events other '
            'ON other.identifier = CASE WHEN l.left_event_id = target.identifier '
            'THEN l.right_event_id ELSE l.left_event_id END '
            f'WHERE {target_where_clause}',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(), *target_bindings),
        ).fetchone()
        return TimestampMS(row[0]) if row is not None and row[0] is not None else None

    def delete_events_and_track(
            self,
            write_cursor: DBCursor,
            where_clause: str,
            where_bindings: tuple,
    ) -> int:
        """Delete history_events and track the earliest affected timestamp for cache invalidation.
        Also cleans up any cached original positions for the deleted events.

        Returns the number of rows deleted.
        """
        matched_min_ts: TimestampMS | None = None
        # Resolve the earliest timestamp across connected transfer components
        # before DELETE cascades away their history_event_links rows. Split seed and
        # recursive lookups by left/right endpoint with CROSS JOIN so SQLCipher uses
        # idx_history_event_links_composite and UNIQUE(right_event_id, link_type) instead
        # of scanning every link for each target.
        link_types = COST_BASIS_LINK_TYPES
        if write_cursor.execute(
            'SELECT 1 FROM history_event_links WHERE link_type IN (?, ?) LIMIT 1',
            link_types,
        ).fetchone() is not None and (row := write_cursor.execute(
            f'WITH RECURSIVE target_ids(identifier) AS MATERIALIZED ('
            f'SELECT identifier FROM history_events {where_clause}'
            '), seeds(event_id) AS ('
            'SELECT hel.left_event_id FROM target_ids t '
            'CROSS JOIN history_event_links hel '
            'WHERE hel.link_type IN (?, ?) AND hel.left_event_id = t.identifier '
            'UNION '
            'SELECT hel.right_event_id FROM target_ids t '
            'CROSS JOIN history_event_links hel '
            'WHERE hel.right_event_id = t.identifier AND hel.link_type IN (?, ?)'
            '), comp(event_id) AS ('
            'SELECT event_id FROM seeds '
            'UNION '
            'SELECT hel.right_event_id FROM comp '
            'CROSS JOIN history_event_links hel '
            'WHERE hel.link_type IN (?, ?) AND hel.left_event_id = comp.event_id '
            'UNION '
            'SELECT hel.left_event_id FROM comp '
            'CROSS JOIN history_event_links hel '
            'WHERE hel.right_event_id = comp.event_id AND hel.link_type IN (?, ?)'
            ') '
            'SELECT MIN(timestamp) FROM history_events '
            'WHERE identifier IN (SELECT event_id FROM comp)',
            (*where_bindings, *(link_types * 4)),
        ).fetchone()) is not None and row[0] is not None:
            matched_min_ts = TimestampMS(row[0])

        deleted_ids, group_ids, accounts = [], set(), set()
        if len(rows := write_cursor.execute(
            f'DELETE FROM history_events {where_clause} RETURNING timestamp, identifier, group_identifier, location, location_label',  # noqa: E501
            where_bindings,
        ).fetchall()) > 0:
            bump_cost_basis_match_cache_version(write_cursor)
            min_ts: TimestampMS | None = None
            for row in rows:
                ts = TimestampMS(row[0])
                if min_ts is None or ts < min_ts:
                    min_ts = ts
                deleted_ids.append(row[1])
                group_ids.add(row[2])
                accounts.add((row[3], row[4]))
            delete_balance_checks_of_cleared_accounts(write_cursor=write_cursor, accounts=accounts)
            write_cursor.execute(
                "DELETE FROM key_value_cache WHERE name LIKE 'customized_event_original_%' "
                f"AND value IN ({','.join('?' * len(deleted_ids))})",
                [str(x) for x in deleted_ids],
            )
            write_cursor.execute(
                f"DELETE FROM key_value_cache WHERE name LIKE '{IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX}%' "  # noqa: E501
                f"AND value IN ({','.join('?' * len(group_ids))})",
                list(group_ids),
            )
            # Also drop the deleted events' backups: history_events_backup has no FK to
            # history_events, and a backup for a deleted event is unrestorable anyway --
            # every restore flow finds its targets via history_event_links, which
            # cascade away with the event. Even though history_events.identifier uses
            # AUTOINCREMENT so deleted identifiers are not reused, cleaning up avoids
            # leaking orphaned backup rows.
            write_cursor.execute(
                f"DELETE FROM history_events_backup WHERE identifier IN ({','.join('?' * len(deleted_ids))})",  # noqa: E501
                deleted_ids,
            )
            if min_ts is not None:
                group_min_ts = self.get_earliest_group_ts(
                    cursor=write_cursor,
                    group_identifiers=group_ids,
                )
                self._mark_events_modified(
                    write_cursor=write_cursor,
                    timestamp=min_ts,
                    cost_basis_from_ts=self._earliest_ts(matched_min_ts, group_min_ts),
                )
        return len(rows)

    def update_events_and_track(
            self,
            write_cursor: DBCursor,
            where_clause: str,
            where_bindings: tuple,
            set_clause: str,
            set_bindings: tuple = (),
    ) -> int:
        """Update history_events and track the earliest affected timestamp for cache invalidation.

        This method exists because edit_history_event requires a HistoryEvent object,
        making it unsuitable for bulk updates.

        Returns the number of rows updated.
        """
        rows = write_cursor.execute(
            f'UPDATE history_events {set_clause} {where_clause} '
            'RETURNING timestamp, identifier, group_identifier',
            set_bindings + where_bindings,
        ).fetchall()
        if len(rows) == 0:
            return 0

        bump_cost_basis_match_cache_version(write_cursor)
        min_ts = TimestampMS(min(row[0] for row in rows))
        cost_basis_from_ts: TimestampMS | None = None
        matched_min_ts = self.get_earliest_matched_component_ts(
            cursor=write_cursor,
            event_ids=[row[1] for row in rows],
        )
        group_min_ts = self.get_earliest_group_ts(
            cursor=write_cursor,
            group_identifiers={row[2] for row in rows},
        )
        cost_basis_from_ts = self._earliest_ts(matched_min_ts, group_min_ts)
        self._mark_events_modified(
            write_cursor=write_cursor,
            timestamp=min_ts,
            cost_basis_from_ts=cost_basis_from_ts,
        )
        return len(rows)

    @staticmethod
    def _get_bitcoin_counterparty_addresses_for_event(
            location: LocationIdentifier,
            event_type: HistoryEventType,
            notes: str | None,
            decoded_addresses: Sequence[str] | None,
    ) -> Sequence[str]:
        if (
            location not in (LOCATION_BITCOIN, LOCATION_BITCOIN_CASH) or
            event_type not in (
                HistoryEventType.SPEND,
                HistoryEventType.RECEIVE,
                HistoryEventType.TRANSFER,
            )
        ):
            return ()

        if decoded_addresses is not None:
            return decoded_addresses

        return get_bitcoin_counterparty_addresses(
            location=location,
            notes=notes,
        )

    @staticmethod
    def _store_bitcoin_event_counterparty_addresses(
            write_cursor: DBCursor,
            identifier: int,
            location: LocationIdentifier,
            event_type: HistoryEventType,
            notes: str | None,
            decoded_addresses: Sequence[str] | None,
            clear_existing: bool = True,
    ) -> None:
        # clear_existing is only needed when editing an event (its location/addresses may have
        # changed). On a fresh insert the identifier is a brand new rowid and the FK to
        # history_events is ON DELETE CASCADE, so there can never be pre-existing rows to delete.
        if clear_existing:
            write_cursor.execute(
                'DELETE FROM bitcoin_events_addresses WHERE event_identifier=?',
                (identifier,),
            )

        if len(addresses := DBHistoryEvents._get_bitcoin_counterparty_addresses_for_event(
            location=location,
            event_type=event_type,
            notes=notes,
            decoded_addresses=decoded_addresses,
        )) == 0:
            return

        write_cursor.executemany(
            'INSERT OR IGNORE INTO bitcoin_events_addresses('
            'event_identifier, address'
            ') VALUES(?, ?)',
            [(identifier, address) for address in addresses],
        )

    def add_history_event(
            self,
            write_cursor: DBCursor,
            event: HistoryBaseEntry,
            mapping_values: dict[str, HistoryMappingState] | None = None,
            skip_tracking: bool = False,
            ignored_assets: set[str] | None = None,
    ) -> int | None:
        """Insert a single history entry to the DB. Returns its identifier or
        None if it already exists. This function serializes the event depending
        on type to the appropriate DB tables.

        Optionally map it to a specific value used to map attributes
        to some events

        May raise:
        - DeserializationError if the event could not be serialized for the DB
        - sqlcipher.IntegrityError: If the asset of the added history event does not exist in
        the DB. Can only happen if an event with an unresolved asset is passed.
        """
        identifier = None  # overwritten by first write
        for idx, (insertquery, _, bindings) in enumerate(event.serialize_for_db()):
            if idx == 0:
                write_cursor.execute(f'INSERT OR IGNORE INTO {insertquery}', bindings)
                if write_cursor.rowcount == 0:
                    return None  # already exists
                identifier = write_cursor.lastrowid  # keep identifier to use in next insertions
            else:
                write_cursor.execute(f'INSERT OR IGNORE INTO {insertquery}', (identifier, *bindings))  # noqa: E501

        # The `ignored` column defaults to 0 on insert. When the caller precomputes the
        # ignored-asset set (e.g. add_history_events for a batch), only issue an UPDATE for the
        # rare events whose asset is ignored, avoiding a per-event correlated subquery. Callers
        # that don't pass the set fall back to determining the flag inline.
        if ignored_assets is None:
            write_cursor.execute(
                'UPDATE history_events SET ignored=(CASE WHEN EXISTS '
                "(SELECT 1 FROM multisettings WHERE name = 'ignored_asset' AND value = ?) "
                'THEN 1 ELSE 0 END) WHERE identifier=?',
                (event.asset.identifier, identifier),
            )
        elif event.asset.identifier in ignored_assets:
            write_cursor.execute(
                'UPDATE history_events SET ignored=1 WHERE identifier=?',
                (identifier,),
            )

        if mapping_values is not None:
            write_cursor.executemany(
                'INSERT OR IGNORE INTO history_events_mappings(parent_identifier, name, value) '
                'VALUES(?, ?, ?)',
                [(identifier, k, v.serialize_for_db()) for k, v in mapping_values.items()],
            )

        assert identifier is not None
        if isinstance(event, EvmEvent) and event.interest_index is not None:
            write_cursor.execute(
                'INSERT INTO event_interest_indices(event_identifier, interest_index) VALUES(?,?)',
                (identifier, str(event.interest_index)),
            )
        self._store_bitcoin_event_counterparty_addresses(
            write_cursor=write_cursor,
            identifier=identifier,
            location=event.location,
            event_type=event.event_type,
            notes=event.notes,
            decoded_addresses=event.counterparty_addresses if isinstance(event, BitcoinEvent) else None,  # noqa: E501
            clear_existing=False,  # fresh insert: no pre-existing rows can exist (see method)
        )

        if not skip_tracking:
            group_min_ts = self.get_earliest_group_ts(
                cursor=write_cursor,
                group_identifiers=(event.group_identifier,),
            )
            self._mark_events_modified(
                write_cursor=write_cursor,
                timestamp=event.timestamp,
                cost_basis_from_ts=group_min_ts,
            )
        return identifier

    @staticmethod
    def _update_existing_history_events(
            write_cursor: DBCursor,
            duplicate_candidates: list[tuple[
                HistoryBaseEntry,
                tuple[tuple[str, str, tuple[Any, ...]], ...],
                int,
            ]],
            updated_ids: set[int],
            affected_groups: set[str],
            min_timestamp: TimestampMS | None,
    ) -> tuple[TimestampMS | None, bool]:
        """Refresh non-customized duplicate history events in bulk.

        Returns ``(min_timestamp, any_updated)``.
        """
        unique_keys = list({
            (event.group_identifier, event.sequence_index)
            for event, _, _ in duplicate_candidates
        })
        existing_by_key: dict[tuple[Any, int], tuple[Any, ...]] = {}
        for key_batch in iter_fixed_size_batches(unique_keys):
            params = [val for pair in key_batch for val in pair]
            for row in write_cursor.execute(
                HISTORY_EVENT_LOOKUP_SQL_BY_SIZE[len(key_batch)],
                params,
            ):
                existing_by_key[row[2], row[3]] = row

        # Only check customization state for rows where at least one duplicate candidate differs.
        changed_ids: set[int] = set()
        for event, serialized, ignored_flag in duplicate_candidates:
            existing = existing_by_key[event.group_identifier, event.sequence_index]
            if existing[1:] != (*serialized[0][2], ignored_flag):
                changed_ids.add(existing[0])

        if len(changed_ids) == 0:
            return min_timestamp, False

        customized_state_db = HistoryMappingState.CUSTOMIZED.serialize_for_db()
        customized_ids: set[int] = set()
        for id_batch in iter_fixed_size_batches(list(changed_ids)):
            customized_ids.update(
                row[0] for row in write_cursor.execute(
                    HISTORY_EVENT_CUSTOMIZED_LOOKUP_SQL_BY_SIZE[len(id_batch)],
                    (*id_batch, HISTORY_MAPPING_KEY_STATE, customized_state_db),
                )
            )

        base_updates: list[tuple[Any, ...]] = []
        secondary_updates: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        for event, serialized, ignored_flag in duplicate_candidates:
            key = (event.group_identifier, event.sequence_index)
            existing = existing_by_key[key]
            new_base_with_ignored = (*serialized[0][2], ignored_flag)
            if existing[1:] == new_base_with_ignored:
                continue

            identifier = existing[0]
            if identifier in customized_ids:
                continue

            base_updates.append((*new_base_with_ignored, identifier))
            for _, update_str, sec_bindings in serialized[1:]:
                secondary_updates[update_str].append((*sec_bindings, identifier))

            existing_by_key[key] = (identifier, *new_base_with_ignored)
            updated_ids.add(identifier)
            affected_groups.add(event.group_identifier)
            earliest = min(TimestampMS(existing[4]), event.timestamp)
            if min_timestamp is None or earliest < min_timestamp:
                min_timestamp = earliest

        if len(base_updates) != 0:
            write_cursor.executemany(HISTORY_EVENT_UPDATE_WITH_IGNORED_SQL, base_updates)
        for update_str, rows in secondary_updates.items():
            write_cursor.executemany(f'{update_str} WHERE identifier=?', rows)

        return min_timestamp, len(base_updates) != 0

    def reconcile_swap_fees(
            self,
            write_cursor: DBCursor,
            history: list[HistoryBaseEntry],
            fee_counts: dict[str, int],
    ) -> list[HistoryBaseEntry]:
        """Match fees and rebates by asset and subtype before the positional upsert.

        Only include groups with complete breakdowns in fee_counts. A grouped edit marks
        both legs as customized even when the user removed the last fee, leaving no fee
        row to check. Preserve the entire fee breakdown in that case.
        """
        # A new fee can shift all the rebates. Keep each surviving event's identifier
        # so its accounting rule cannot move to another asset or to a fee.
        incoming = {
            (event.group_identifier, event.sequence_index): event for event in history
            if 2 <= event.sequence_index < 2 + fee_counts.get(event.group_identifier, 0)
        }
        positions: defaultdict[tuple[str, str, str], list[int]] = defaultdict(list)
        for (group, index), event in reversed(incoming.items()):
            positions[group, event.event_subtype.serialize(), event.asset.identifier].append(index)

        customized_legs: dict[str, set[int]] = defaultdict(set)
        protected = set()
        obsolete = []
        shifted = []
        for chunk, placeholders in get_query_chunks(list(fee_counts), SQL_VARIABLE_CHUNK_SIZE - 4):
            for identifier, group_id, index, subtype, asset, customized in write_cursor.execute(
                'SELECT h.identifier, h.group_identifier, h.sequence_index, h.subtype, h.asset, '
                'm.parent_identifier '
                'FROM history_events h LEFT JOIN history_events_mappings m '
                'ON h.identifier=m.parent_identifier AND m.name=? AND m.value=? '
                f'WHERE h.group_identifier IN ({placeholders}) '
                'AND (m.parent_identifier IS NOT NULL OR h.subtype IN (?, ?)) '
                'ORDER BY h.group_identifier, h.sequence_index',
                (
                    HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                    *chunk, HistoryEventSubType.FEE.serialize(),
                    HistoryEventSubType.CASHBACK.serialize(),
                ),
            ):
                if customized is not None:
                    customized_legs[group_id].add(index)
                    if index >= 2 or len(customized_legs[group_id]) == 2:
                        protected.add(group_id)
                elif index >= 2:
                    if not (indices := positions.get((group_id, subtype, asset))):
                        obsolete.append((group_id, identifier))
                    elif (new_index := indices.pop()) != index:
                        shifted.append((group_id, new_index, identifier))

        for ids, placeholders in get_query_chunks([
            identifier for group_id, identifier in obsolete if group_id not in protected
        ]):
            self.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause=f'WHERE identifier IN ({placeholders})',
                where_bindings=tuple(ids),
            )

        # Vacate all moving slots before assigning the new ones. Adjacent fees can
        # move together in either direction under UNIQUE(group_identifier, sequence_index).
        moves = [
            (index, identifier) for group, index, identifier in shifted if group not in protected
        ]
        for ids, placeholders in get_query_chunks([identifier for _, identifier in moves]):
            self.update_events_and_track(
                write_cursor=write_cursor,
                set_clause='SET sequence_index=-sequence_index',
                where_clause=f'WHERE identifier IN ({placeholders})',
                where_bindings=tuple(ids),
            )
        if moves:
            write_cursor.executemany(
                'UPDATE history_events SET sequence_index=? WHERE identifier=?', moves,
            )

        # If an order repeats across pages, upsert only the final breakdown used
        # for matching. Older rows can otherwise reinsert a rebate at its old index.
        return [
            event for event in history
            if event.sequence_index < 2 or event.group_identifier not in fee_counts or (
                event.group_identifier not in protected and
                incoming.get((event.group_identifier, event.sequence_index)) is event
            )
        ]

    def add_history_events(
            self,
            write_cursor: DBCursor,
            history: Sequence[HistoryBaseEntry],
            update_existing: bool = False,
    ) -> int:
        """Insert a list of history events in the database using bulk SQL operations and
        batched modification tracking.

        Returns the number of newly inserted events, excluding duplicates. When
        ``update_existing`` is true, non-customized duplicate events are refreshed.

        This method processes ``history`` in bounded chunks of ``HISTORY_EVENT_INSERT_CHUNK_SIZE``
        in input order so serialization, duplicate-lookup, and secondary-write buffers stay
        bounded regardless of batch size:
        - Inserts new rows via multi-row ``INSERT OR IGNORE ... RETURNING`` with the ``ignored``
          flag populated inline from the chunk's ignored-asset lookup.
        - Writes secondary tables (``chain_events_info``, ``eth_staking_events_info``, and
          ``bitcoin_events_addresses``) via bulk ``executemany``.
        - Collects the minimum affected timestamp and calls ``_mark_events_modified()`` once
          at the end of the batch.

        Check add_history_event() to see possible Exceptions
        """
        if not history:
            return 0

        inserted_count = 0
        has_updates = False
        min_timestamp: TimestampMS | None = None
        cost_basis_from_ts: TimestampMS | None = None
        affected_groups: set[str] = set()
        updated_ids: set[int] = set()

        for offset in range(0, len(history), HISTORY_EVENT_INSERT_CHUNK_SIZE):
            chunk = history[offset:offset + HISTORY_EVENT_INSERT_CHUNK_SIZE]

            # Look up ignored flags only for assets present in this chunk directly through
            # write_cursor so small writes avoid scanning all ignored assets while still reading
            # the current transactional `multisettings` state instead of the read cache.
            ignored_assets: set[str] = set()
            for asset_batch in iter_fixed_size_batches(
                list({event.asset.identifier for event in chunk}),
            ):
                ignored_assets.update(
                    row[0] for row in write_cursor.execute(
                        HISTORY_EVENT_IGNORED_ASSETS_LOOKUP_SQL_BY_SIZE[len(asset_batch)],
                        asset_batch,
                    )
                )

            # Deduplicate (group_identifier, sequence_index) within this chunk so only the first
            # occurrence is sent to INSERT OR IGNORE; later occurrences in the same chunk are
            # guaranteed duplicates and only matter when update_existing=True.
            first_entries: list[tuple[
                HistoryBaseEntry,
                tuple[tuple[str, str, tuple[Any, ...]], ...],
                int,
            ]] = []
            first_index_by_key: dict[tuple[Any, int], int] = {}
            in_chunk_duplicates: list[tuple[
                HistoryBaseEntry,
                tuple[tuple[str, str, tuple[Any, ...]], ...],
                int,
            ]] = []
            duplicate_order: list[tuple[bool, int]] = []

            for event in chunk:
                key = (event.group_identifier, event.sequence_index)
                if key in first_index_by_key:
                    if update_existing:
                        duplicate_order.append((True, len(in_chunk_duplicates)))
                        in_chunk_duplicates.append((
                            event,
                            event.serialize_for_db(),
                            int(event.asset.identifier in ignored_assets),
                        ))
                else:
                    entry_idx = len(first_entries)
                    first_index_by_key[key] = entry_idx
                    first_entries.append((
                        event,
                        event.serialize_for_db(),
                        int(event.asset.identifier in ignored_assets),
                    ))
                    if update_existing:
                        duplicate_order.append((False, entry_idx))

            returned_rows: list[tuple[int, str, int]] = []
            for entry_batch in iter_fixed_size_batches(first_entries):
                params: list[Any] = []
                for _, serialized, ignored_flag in entry_batch:
                    params.extend(serialized[0][2])
                    params.append(ignored_flag)
                returned_rows.extend(write_cursor.execute(
                    HISTORY_EVENT_INSERT_SQL_BY_SIZE[len(entry_batch)],
                    params,
                ).fetchall())

            inserted_indices: set[int] = set()
            secondary_inserts: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
            bitcoin_address_rows: list[tuple[int, str]] = []
            for identifier, group_identifier, sequence_index in returned_rows:
                entry_idx = first_index_by_key[group_identifier, sequence_index]
                if update_existing:
                    inserted_indices.add(entry_idx)
                event, serialized, _ = first_entries[entry_idx]
                inserted_count += 1
                affected_groups.add(event.group_identifier)
                if min_timestamp is None or event.timestamp < min_timestamp:
                    min_timestamp = event.timestamp
                if isinstance(event, EvmEvent) and event.interest_index is not None:
                    secondary_inserts[
                        'event_interest_indices(event_identifier, interest_index) VALUES(?, ?)'
                    ].append((identifier, str(event.interest_index)))
                for insert_query, _, sec_bindings in serialized[1:]:
                    secondary_inserts[insert_query].append((identifier, *sec_bindings))
                if len(addresses := self._get_bitcoin_counterparty_addresses_for_event(
                    location=event.location,
                    event_type=event.event_type,
                    notes=event.notes,
                    decoded_addresses=(
                        event.counterparty_addresses if isinstance(event, BitcoinEvent) else None
                    ),
                )) != 0:
                    bitcoin_address_rows.extend((identifier, address) for address in addresses)

            for insert_query, rows in secondary_inserts.items():
                write_cursor.executemany(f'INSERT OR IGNORE INTO {insert_query}', rows)

            if len(bitcoin_address_rows) != 0:
                write_cursor.executemany(
                    'INSERT OR IGNORE INTO bitcoin_events_addresses('
                    'event_identifier, address'
                    ') VALUES(?, ?)',
                    bitcoin_address_rows,
                )

            if update_existing and len(duplicate_candidates := [
                in_chunk_duplicates[idx] if is_in_chunk_dup else first_entries[idx]
                for is_in_chunk_dup, idx in duplicate_order
                if is_in_chunk_dup or idx not in inserted_indices
            ]) != 0:
                min_timestamp, chunk_updated = self._update_existing_history_events(
                    write_cursor=write_cursor,
                    duplicate_candidates=duplicate_candidates,
                    updated_ids=updated_ids,
                    affected_groups=affected_groups,
                    min_timestamp=min_timestamp,
                )
                if chunk_updated:
                    has_updates = True

            if len(updated_ids) >= SQL_VARIABLE_CHUNK_SIZE:
                cost_basis_from_ts = self._earliest_ts(
                    cost_basis_from_ts,
                    self.get_earliest_matched_component_ts(
                        cursor=write_cursor,
                        event_ids=list(updated_ids),
                    ),
                )
                updated_ids.clear()
            if len(affected_groups) >= SQL_VARIABLE_CHUNK_SIZE:
                cost_basis_from_ts = self._earliest_ts(
                    cost_basis_from_ts,
                    self.get_earliest_group_ts(
                        cursor=write_cursor,
                        group_identifiers=affected_groups,
                    ),
                )
                affected_groups.clear()

        # Call tracking ONCE for the entire batch with minimum timestamp
        if min_timestamp is not None:
            if has_updates:
                bump_cost_basis_match_cache_version(write_cursor)
            if len(updated_ids) != 0:
                cost_basis_from_ts = self._earliest_ts(
                    cost_basis_from_ts,
                    self.get_earliest_matched_component_ts(
                        cursor=write_cursor,
                        event_ids=list(updated_ids),
                    ),
                )
            if len(affected_groups) != 0:
                cost_basis_from_ts = self._earliest_ts(
                    cost_basis_from_ts,
                    self.get_earliest_group_ts(
                        cursor=write_cursor,
                        group_identifiers=affected_groups,
                    ),
                )
            self._mark_events_modified(
                write_cursor=write_cursor,
                timestamp=min_timestamp,
                cost_basis_from_ts=cost_basis_from_ts,
            )

        return inserted_count

    @staticmethod
    def save_history_event_backup(
            write_cursor: DBCursor,
            identifier: int | None,
    ) -> None:
        """Create a backup copy of an event before modifying it so it can be restored to its
        original state later. Use insert or ignore so we keep the earliest original version if
        multiple edits happen.
        """
        if write_cursor.execute(
            'INSERT OR IGNORE INTO history_events_backup '
            'SELECT * FROM history_events WHERE identifier=?',
            (identifier,),
        ).rowcount == 0:
            return  # A backup already exists for this event

        write_cursor.execute(
            'INSERT INTO chain_events_info_backup '
            'SELECT * FROM chain_events_info WHERE identifier=?',
            (identifier,),
        )

    @staticmethod
    def _restore_match_extra_data(
            current_extra_raw: str | None,
            backup_extra_raw: str | None,
    ) -> str | None:
        """Undo match-managed keys in ``extra_data`` while preserving other user-edited keys."""
        if current_extra_raw == backup_extra_raw:
            return current_extra_raw

        try:
            backup_extra = json.loads(backup_extra_raw) if backup_extra_raw is not None else None
        except json.JSONDecodeError:
            backup_extra = None
        backup_dict = backup_extra if isinstance(backup_extra, dict) else {}

        if current_extra_raw is None:
            restored_from_backup = {
                key: backup_dict[key]
                for key in ('matched_asset_movement', 'matched_bridge')
                if key in backup_dict
            }
            return json.dumps(restored_from_backup) if len(restored_from_backup) != 0 else None

        try:
            current_extra = json.loads(current_extra_raw)
        except json.JSONDecodeError:
            return backup_extra_raw

        if not isinstance(current_extra, dict):
            return backup_extra_raw

        restored = dict(current_extra)
        removed_bridge_match = (
            'matched_bridge' in restored and 'matched_bridge' not in backup_dict
        )
        for key in ('matched_asset_movement', 'matched_bridge'):
            if key in backup_dict:
                restored[key] = backup_dict[key]
            else:
                restored.pop(key, None)

        if removed_bridge_match and 'bridge' in restored and 'bridge' not in backup_dict:
            restored.pop('bridge', None)

        if len(restored) == 0:
            return None if backup_extra_raw is None else '{}'

        return json.dumps(restored)

    @staticmethod
    def maybe_restore_history_events_from_backup(
            write_cursor: DBCursor,
            identifiers: list[int],
    ) -> None:
        """Restore match-modified fields of history events from their backups in bulk.

        Events without a backup are silently skipped. Preserves later user edits to
        user-controlled fields (such as amount, timestamp, asset, location, location_label,
        sequence_index, group_identifier, AssetMovement/Monerium/untouched bridge notes,
        non-match extra_data keys, and onchain address), restores zkSync Lite exit amounts
        promoted by bridge matching, and recomputes ``ignored`` from the current
        ``ignored_asset`` settings in the same transaction.
        """
        asset_movement_entry_type_db = HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize_for_db()
        informational_type_db = HistoryEventType.INFORMATIONAL.serialize()
        none_subtype_db = HistoryEventSubType.NONE.serialize()
        bridge_subtype_db = HistoryEventSubType.BRIDGE.serialize()
        min_restored_ts: TimestampMS | None = None
        matched_min_ts: TimestampMS | None = None
        restored_groups: set[str] = set()
        for chunk, placeholders in get_query_chunks(
            data=identifiers,
            # UPDATE below binds 7 fixed parameters in addition to chunk.
            chunk_size=SQL_VARIABLE_CHUNK_SIZE - 7,
        ):
            if (ts_row := write_cursor.execute(
                'SELECT MIN(COALESCE(h.timestamp, b.timestamp)) FROM history_events_backup b '
                'LEFT JOIN history_events h ON h.identifier = b.identifier '
                f'WHERE b.identifier IN ({placeholders})',
                chunk,
            ).fetchone()) is not None and ts_row[0] is not None:
                if min_restored_ts is None or ts_row[0] < min_restored_ts:
                    min_restored_ts = TimestampMS(ts_row[0])

                # Pre-invalidate connected transfers and affected groups
                # for events that actually have a backup before restoring their fields.
                backed_up_ids: list[int] = []
                for ev_id, group_id in write_cursor.execute(
                    'SELECT b.identifier, COALESCE(h.group_identifier, b.group_identifier) '
                    'FROM history_events_backup b '
                    'LEFT JOIN history_events h ON h.identifier = b.identifier '
                    f'WHERE b.identifier IN ({placeholders})',
                    chunk,
                ):
                    backed_up_ids.append(ev_id)
                    restored_groups.add(group_id)

                if (
                    len(backed_up_ids) != 0 and
                    (chunk_matched_ts := DBHistoryEvents.get_earliest_matched_component_ts(
                        cursor=write_cursor,
                        event_ids=backed_up_ids,
                    )) is not None and
                    (matched_min_ts is None or chunk_matched_ts < matched_min_ts)
                ):
                    matched_min_ts = chunk_matched_ts

            restored_extra_data_updates: list[tuple[str | None, int]] = []
            for ev_id, curr_extra_raw, backup_extra_raw in write_cursor.execute(
                'SELECT b.identifier, h.extra_data, b.extra_data '
                'FROM history_events_backup AS b '
                'INNER JOIN history_events AS h ON h.identifier = b.identifier '
                f'WHERE b.identifier IN ({placeholders})',
                chunk,
            ).fetchall():
                restored_extra_raw = DBHistoryEvents._restore_match_extra_data(
                    current_extra_raw=curr_extra_raw,
                    backup_extra_raw=backup_extra_raw,
                )
                if restored_extra_raw != curr_extra_raw:
                    restored_extra_data_updates.append((restored_extra_raw, ev_id))

            # Update existing history_events rows in place instead of using INSERT OR REPLACE,
            # which deletes the row first and fires ON DELETE CASCADE across child tables
            # (history_events_mappings, history_event_links, history_event_link_ignores,
            # eth_staking_events_info, and accounting_rule_events). Callers explicitly drop
            # whichever links or mappings the restore is meant to undo.
            # Only restore fields modified by matching so later user edits to amount, timestamp,
            # asset, location, location_label, etc. are preserved (except zkSync Lite exit amounts
            # promoted from 0 during bridge matching), and recompute `ignored` from the event's
            # asset and current `ignored_asset` settings.
            write_cursor.execute(
                'UPDATE history_events SET '
                'entry_type = b.entry_type, '
                'amount = CASE '
                'WHEN b.location = ? AND b.type = ? AND b.subtype = ? THEN b.amount '
                'ELSE history_events.amount END, '
                'notes = CASE '
                'WHEN (history_events.entry_type = ? AND b.entry_type = ?) '
                'OR (b.subtype = ? AND history_events.type = b.type '
                'AND history_events.subtype = b.subtype) '
                'OR EXISTS (SELECT 1 FROM chain_events_info_backup AS cb '
                'WHERE cb.identifier = b.identifier AND cb.counterparty = ?) '
                'THEN history_events.notes '
                'ELSE b.notes END, '
                'type = b.type, '
                'subtype = b.subtype, '
                'ignored = CASE WHEN EXISTS ('
                "SELECT 1 FROM multisettings WHERE name = 'ignored_asset' "
                'AND value = history_events.asset'
                ') THEN 1 ELSE 0 END '
                'FROM history_events_backup AS b '
                'WHERE history_events.identifier = b.identifier '
                f'AND history_events.identifier IN ({placeholders})',
                (
                    LOCATION_ZKSYNC_LITE,
                    informational_type_db,
                    none_subtype_db,
                    asset_movement_entry_type_db,
                    asset_movement_entry_type_db,
                    bridge_subtype_db,
                    CPT_MONERIUM,
                    *chunk,
                ),
            )
            if len(restored_extra_data_updates) != 0:
                write_cursor.executemany(
                    'UPDATE history_events SET extra_data = ? WHERE identifier = ?',
                    restored_extra_data_updates,
                )
            bump_cost_basis_match_cache_version(write_cursor)
            write_cursor.execute(
                'INSERT OR IGNORE INTO history_events('
                'identifier, entry_type, group_identifier, sequence_index, timestamp, '
                'location, location_label, asset, amount, notes, type, subtype, extra_data, '
                'ignored) '
                'SELECT b.identifier, b.entry_type, b.group_identifier, b.sequence_index, '
                'b.timestamp, b.location, b.location_label, b.asset, b.amount, b.notes, '
                'b.type, b.subtype, b.extra_data, '
                "CASE WHEN EXISTS (SELECT 1 FROM multisettings WHERE name = 'ignored_asset' "
                'AND value = b.asset) THEN 1 ELSE 0 END '
                f'FROM history_events_backup AS b WHERE b.identifier IN ({placeholders})',
                chunk,
            )
            write_cursor.execute(
                'UPDATE chain_events_info SET counterparty = b.counterparty '
                'FROM chain_events_info_backup AS b '
                'WHERE chain_events_info.identifier = b.identifier '
                f'AND chain_events_info.identifier IN ({placeholders})',
                chunk,
            )
            write_cursor.execute(
                'INSERT OR IGNORE INTO chain_events_info '
                f'SELECT * FROM chain_events_info_backup WHERE identifier IN ({placeholders})',
                chunk,
            )
            # Delete backup entries (also deletes backup chain info via foreign key)
            write_cursor.execute(
                f'DELETE FROM history_events_backup WHERE identifier IN ({placeholders})',
                chunk,
            )
            # Re-derive bitcoin counterparty addresses from the restored notes (clear_existing
            # drops addresses extracted from the pre-restore edited notes).
            for identifier, raw_location, raw_type, notes in write_cursor.execute(
                f'SELECT identifier, location, type, notes FROM history_events '
                f'WHERE identifier IN ({placeholders}) AND location IN (?, ?)',
                [*chunk, *(x for x in BITCOIN_LOCATIONS)],
            ).fetchall():  # materialized since the writes below reuse the cursor
                DBHistoryEvents._store_bitcoin_event_counterparty_addresses(
                    write_cursor=write_cursor,
                    identifier=identifier,
                    location=LocationIdentifier(raw_location),
                    event_type=HistoryEventType.deserialize(raw_type),
                    notes=notes,
                    decoded_addresses=None,  # re-derived from the restored notes
                )
        if min_restored_ts is not None:
            group_min_ts = DBHistoryEvents.get_earliest_group_ts(
                cursor=write_cursor,
                group_identifiers=restored_groups,
            )
            DBHistoryEvents._mark_events_modified(
                write_cursor=write_cursor,
                timestamp=min_restored_ts,
                cost_basis_from_ts=DBHistoryEvents._earliest_ts(matched_min_ts, group_min_ts),
            )

    @staticmethod
    def _earliest_ts(*timestamps: TimestampMS | None) -> TimestampMS | None:
        return min((ts for ts in timestamps if ts is not None), default=None)

    @staticmethod
    def get_earliest_group_ts(
            cursor: DBCursor,
            group_identifiers: Collection[str],
    ) -> TimestampMS | None:
        """Return the earliest timestamp across all history events in ``group_identifiers``."""
        if len(group_identifiers) == 0:
            return None

        min_ts: TimestampMS | None = None
        for chunk, placeholders in get_query_chunks(list(set(group_identifiers))):
            if (row := cursor.execute(
                f'SELECT MIN(timestamp) FROM history_events '
                f'WHERE group_identifier IN ({placeholders})',
                chunk,
            ).fetchone()) is not None and row[0] is not None and (
                min_ts is None or row[0] < min_ts
            ):
                min_ts = TimestampMS(row[0])

        return min_ts

    @staticmethod
    def get_earliest_matched_component_ts(
            cursor: DBCursor,
            event_ids: Collection[int],
    ) -> TimestampMS | None:
        """Return the earliest timestamp across the full connected transfer
        component(s) containing any linked event in ``event_ids``, or ``None`` if none of
        ``event_ids`` participate in a match link.

        Callers that delete, replace, or unlink match edges must invoke this before removing
        rows from ``history_event_links`` so the traversal still reaches every event in the
        affected component(s).
        """
        if len(event_ids) == 0:
            return None

        link_types = COST_BASIS_LINK_TYPES
        if cursor.execute(
            'SELECT 1 FROM history_event_links WHERE link_type IN (?, ?) LIMIT 1',
            link_types,
        ).fetchone() is None:
            return None

        min_ts: TimestampMS | None = None
        unique_ids = list(set(event_ids))
        for chunk, placeholders in get_query_chunks(
            data=unique_ids,
            # seeds binds chunk twice + 8 link_type bindings across seeds and recursive joins
            chunk_size=(SQL_VARIABLE_CHUNK_SIZE - 8) // 2,
        ):
            if (row := cursor.execute(
                'WITH RECURSIVE seeds(event_id) AS ('
                'SELECT hel.left_event_id FROM history_event_links hel '
                f'WHERE hel.link_type IN (?, ?) AND hel.left_event_id IN ({placeholders}) '
                'UNION '
                'SELECT hel.right_event_id FROM history_event_links hel '
                f'WHERE hel.right_event_id IN ({placeholders}) AND hel.link_type IN (?, ?)'
                '), comp(event_id) AS ('
                'SELECT event_id FROM seeds '
                'UNION '
                'SELECT hel.right_event_id FROM comp '
                'CROSS JOIN history_event_links hel '
                'WHERE hel.link_type IN (?, ?) AND hel.left_event_id = comp.event_id '
                'UNION '
                'SELECT hel.left_event_id FROM comp '
                'CROSS JOIN history_event_links hel '
                'WHERE hel.right_event_id = comp.event_id AND hel.link_type IN (?, ?)'
                ') '
                'SELECT MIN(timestamp) FROM history_events '
                'WHERE identifier IN (SELECT event_id FROM comp)',
                (*link_types, *chunk, *chunk, *(link_types * 3)),
            ).fetchone()) is not None and row[0] is not None and (
                min_ts is None or row[0] < min_ts
            ):
                min_ts = TimestampMS(row[0])

        return min_ts

    def mark_french_bridge_matching_stale(
            self,
            write_cursor: DBCursor,
            event_ids: Sequence[int],
    ) -> None:
        """A changed transaction ID or no-match decision can remove an inferred transfer.

        The transfer snapshot pulls replay back to the other leg if it is earlier.
        """
        if self.db.get_settings(write_cursor).cost_basis_method != CostBasisMethod.FRANCE:
            return

        if (timestamp := write_cursor.execute(
            'SELECT MIN(timestamp) FROM history_events '
            'WHERE identifier IN (SELECT value FROM json_each(?))',
            (json.dumps(event_ids),),
        ).fetchone()[0]) is not None:
            bump_cost_basis_match_cache_version(write_cursor)
            mark_stale_from_ts(
                write_cursor=write_cursor, from_ts=timestamp, include_balances=False,
            )

    @staticmethod
    def mark_cost_basis_stale_for_matched_components(
            write_cursor: DBCursor,
            event_ids: Collection[int],
            *,
            bridge_link_only: bool = False,
    ) -> None:
        """Mark materialized cost basis stale from the earliest timestamp across the full
        connected transfer component(s) of ``event_ids``.

        Callers that delete or unlink match edges must invoke this before removing rows from
        ``history_event_links`` so the traversal still reaches every event in the affected
        component(s).
        """
        # French matching detects appended links by their endpoints. Keep the revision
        # unchanged only for these inserts so edits always force revalidation.
        if not bridge_link_only or write_cursor.execute(
            "SELECT 1 FROM settings WHERE name='cost_basis_method' AND value=?",
            (CostBasisMethod.FRANCE.serialize(),),
        ).fetchone() is None:
            bump_cost_basis_match_cache_version(write_cursor)

        if (min_ts := DBHistoryEvents.get_earliest_matched_component_ts(
            cursor=write_cursor,
            event_ids=event_ids,
        )) is not None:
            mark_stale_from_ts(
                write_cursor=write_cursor,
                from_ts=min_ts,
                include_balances=False,
            )

    def restore_matched_events_before_purge(
            self,
            write_cursor: DBCursor,
            identifiers: set[int],
    ) -> None:
        """Undo asset movement matching for events linked to the purged events.

        Matched events on the other side still carry modified fields from the matching process.
        This restores them from backup and removes any auto-created adjustment events.
        """
        if len(identifiers) == 0:
            return

        link_type_db = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
        matched_db = HistoryMappingState.MATCHED.serialize_for_db()
        linked_events: set[int] = set()
        events_to_restore: set[int] = set()

        for chunk, placeholders in get_query_chunks(list(identifiers)):
            for linked_column in ('left_event_id', 'right_event_id'):
                for left_id, right_id in write_cursor.execute(
                    'SELECT left_event_id, right_event_id FROM history_event_links '
                    f'WHERE link_type=? AND {linked_column} IN ({placeholders})',
                    (link_type_db, *chunk),
                ):
                    linked_events.update((left_id, right_id))
                    if left_id in identifiers and right_id not in identifiers:
                        events_to_restore.add(right_id)
                    elif right_id in identifiers and left_id not in identifiers:
                        events_to_restore.add(left_id)

        if len(linked_events) == 0:
            return

        self.mark_cost_basis_stale_for_matched_components(
            write_cursor=write_cursor,
            event_ids=linked_events,
        )

        # Preserve surviving matches on non-purged endpoints whose other edge is not being purged
        # (e.g. a Coinbase deposit matched to both a purged Kraken withdrawal and a wallet send).
        still_matched_left_ids: set[int] = set()
        still_matched_right_ids: set[int] = set()
        for chunk, placeholders in get_query_chunks(list(events_to_restore)):
            for left_id, right_id in write_cursor.execute(
                'SELECT left_event_id, right_event_id FROM history_event_links '
                f'WHERE link_type=? AND left_event_id IN ({placeholders})',
                (link_type_db, *chunk),
            ):
                if right_id not in identifiers:
                    still_matched_left_ids.add(left_id)
            for left_id, right_id in write_cursor.execute(
                'SELECT left_event_id, right_event_id FROM history_event_links '
                f'WHERE right_event_id IN ({placeholders}) AND link_type=?',
                (*chunk, link_type_db),
            ):
                if left_id not in identifiers:
                    still_matched_right_ids.add(right_id)

        # clean up any adjustment events auto-created during matching on either side of the
        # match, skipping non-purged movements that still own a surviving left-side match.
        adjustment_cleanup_ids = [
            ev_id for ev_id in linked_events
            if ev_id not in still_matched_left_ids
        ]
        for chunk, placeholders in get_query_chunks(adjustment_cleanup_ids):
            self.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause=(
                    f'WHERE type = ? AND group_identifier IN '
                    f'(SELECT group_identifier FROM history_events '
                    f'WHERE identifier IN ({placeholders})) '
                    f'AND identifier IN (SELECT parent_identifier FROM history_events_mappings '
                    f'WHERE name = ? AND value = ?)'
                ),
                where_bindings=(
                    HistoryEventType.EXCHANGE_ADJUSTMENT.serialize(),
                    *chunk,
                    HISTORY_MAPPING_KEY_STATE,
                    matched_db,
                ),
            )

        restore_ids = [
            ev_id for ev_id in events_to_restore
            if ev_id not in still_matched_right_ids
        ]
        if len(restore_ids) == 0:
            return

        # Mark stale from the earliest surviving matched event timestamp even if it has no
        # backup row (e.g., an exchange AssetMovement whose onchain counterpart is purged).
        min_surviving_ts: int | None = None
        for chunk, placeholders in get_query_chunks(list(events_to_restore)):
            if (ts_row := write_cursor.execute(
                f'SELECT MIN(timestamp) FROM history_events WHERE identifier IN ({placeholders})',
                chunk,
            ).fetchone()) is not None and ts_row[0] is not None:
                min_surviving_ts = (
                    ts_row[0] if min_surviving_ts is None else min(min_surviving_ts, ts_row[0])
                )

        # put each surviving event back to its pre-match state (in-place update keeps surviving
        # left-side links intact)
        self.maybe_restore_history_events_from_backup(
            write_cursor=write_cursor,
            identifiers=restore_ids,
        )
        if min_surviving_ts is not None:
            mark_stale_from_ts(
                write_cursor=write_cursor,
                from_ts=TimestampMS(min_surviving_ts),
            )

        # and drop their MATCHED mappings in one go
        for chunk, placeholders in get_query_chunks(restore_ids):
            write_cursor.execute(
                f'DELETE FROM history_events_mappings '
                f'WHERE parent_identifier IN ({placeholders}) '
                f'AND name = ? AND value = ?',
                (*chunk, HISTORY_MAPPING_KEY_STATE, matched_db),
            )

    def get_csv_imported_events_summary(
            self,
            location: LocationIdentifier | None = None,
    ) -> list[dict[str, int | LocationIdentifier]]:
        """Return CSV-imported event and customized-event counts grouped by location."""
        location_filter = '' if location is None else ' AND H.location=?'
        bindings: tuple[str | int, ...] = (
            HISTORY_MAPPING_KEY_STATE,
            HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            HISTORY_MAPPING_KEY_STATE,
            HistoryMappingState.IMPORTED_FROM_CSV.serialize_for_db(),
            *((location,) if location is not None else ()),
        )
        with self.db.conn.read_ctx() as cursor:
            rows = cursor.execute(
                'SELECT H.location, COUNT(*), SUM(EXISTS('
                'SELECT 1 FROM history_events_mappings C '
                'WHERE C.parent_identifier=H.identifier AND C.name=? AND C.value=?)) '
                'FROM history_events H INNER JOIN history_events_mappings M '
                'ON M.parent_identifier=H.identifier '
                'WHERE M.name=? AND M.value=?' + location_filter + ' GROUP BY H.location '
                'ORDER BY H.location',
                bindings,
            ).fetchall()

        return [
            {
                'location': LocationIdentifier(row[0]),
                'events_count': row[1],
                'customized_events_count': row[2],
            }
            for row in rows
        ]

    def purge_csv_imported_events(
            self,
            location: LocationIdentifier | None = None,
    ) -> int:
        """Atomically purge CSV-imported events, optionally limited to one location."""
        where_clause = (
            'WHERE identifier IN (SELECT parent_identifier FROM history_events_mappings '
            'WHERE name=? AND value=?)'
        )
        bindings: tuple[str | int, ...] = (
            HISTORY_MAPPING_KEY_STATE,
            HistoryMappingState.IMPORTED_FROM_CSV.serialize_for_db(),
        )
        if location is not None:
            where_clause += ' AND location=?'
            bindings += (location,)

        with self.db.user_write() as write_cursor:
            identifiers = {
                row[0] for row in write_cursor.execute(
                    f'SELECT identifier FROM history_events {where_clause}',
                    bindings,
                )
            }
            self.restore_matched_events_before_purge(
                write_cursor=write_cursor,
                identifiers=identifiers,
            )
            return self.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause=where_clause,
                where_bindings=bindings,
            )

    def edit_history_event(
            self,
            write_cursor: DBCursor,
            event: HistoryBaseEntry,
            mapping_state: HistoryMappingState | None,
            save_backup: bool = False,
    ) -> None:
        """
        Edit a history entry to the DB with information provided by the user.
        NOTE: extra_data is preserved when the given event has none, since the edit
        schemas of some entry types provide no control over it. Edits replacing
        extra_data also carry over omitted matching and liquidity pool metadata.
        Marks the event with the specified mapping state if provided.
        Only tracks modification for balance/cost-basis cache invalidation if fields
        consumed by balance or cost-basis processing change (including on-chain
        counterparty/address details, Bitcoin/BCH notes and Aave V2 delegation notes).

        May raise:
            - InputError if an error occurred.
        """
        old_data = write_cursor.execute(
            'SELECT he.timestamp, he.asset, he.amount, he.type, he.subtype, he.location_label, '
            'he.sequence_index, he.extra_data, he.location, he.group_identifier, he.notes, '
            'he.entry_type, cei.counterparty, cei.address, cei.tx_ref '
            'FROM history_events AS he '
            'LEFT JOIN chain_events_info AS cei ON cei.identifier = he.identifier '
            'WHERE he.identifier=?',
            (event.identifier,),
        ).fetchone()
        assert event.identifier is not None

        if old_data is not None and old_data[6] < 0 and old_data[9].startswith(STREAM_PREFIX):
            raise InputError('Edit the source flow instead of its calculated stream accrual.')

        old_extra_data: dict[str, Any] | None = None
        if old_data is not None:
            old_extra_data = HistoryBaseEntry.deserialize_extra_data(
                entry=old_data,
                extra_data=old_data[7],
            )
        if old_extra_data is not None:
            if event.extra_data is None and event.entry_type == HistoryBaseEntryType.HISTORY_EVENT:
                # The edit schema of plain history events provides no extra_data control,
                # so an edit must not wipe it (e.g. events matched to asset movements).
                event.extra_data = old_extra_data
            else:
                for key in (
                    'matched_asset_movement', 'matched_bridge', 'liquidity_pool',
                    'lp_operation', LP_PROFIT_EXTRA_DATA_KEY,
                ):
                    if key in old_extra_data and (
                        event.extra_data is None or key not in event.extra_data
                    ):
                        event.extra_data = (event.extra_data or {}) | {key: old_extra_data[key]}

        if save_backup:
            self.save_history_event_backup(write_cursor=write_cursor, identifier=event.identifier)

        for idx, (_, updatestr, bindings) in enumerate(event.serialize_for_db()):
            if idx == 0:  # base history event data
                try:
                    write_cursor.execute(
                        f'{updatestr}, ignored=(CASE WHEN EXISTS '
                        "(SELECT 1 FROM multisettings WHERE name = 'ignored_asset' AND value = ?) "
                        'THEN 1 ELSE 0 END) WHERE identifier=?',
                        (*bindings, event.asset.identifier, event.identifier))
                except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
                    raise InputError(
                        f'Tried to edit event to have group_identifier {event.group_identifier} '
                        f'and sequence_index {event.sequence_index} but it already exists',
                    ) from e
                if write_cursor.rowcount != 1:
                    raise InputError(f'Tried to edit event with id {event.identifier} but could not find it in the DB')  # noqa: E501

            else:  # all other data
                write_cursor.execute(f'{updatestr} WHERE identifier=?', (*bindings, event.identifier))  # noqa: E501

        # An index belongs to the original token, account and transaction.
        if (
            old_data[1] != event.asset.identifier or old_data[5] != event.location_label or
            old_data[8] != event.location or old_data[9] != event.group_identifier or
            (isinstance(event, EvmEvent) and old_data[14] != event.tx_ref)
        ):
            write_cursor.execute(
                'DELETE FROM event_interest_indices WHERE event_identifier=?',
                (event.identifier,),
            )

        self._store_bitcoin_event_counterparty_addresses(
            write_cursor=write_cursor,
            identifier=event.identifier,
            location=event.location,
            event_type=event.event_type,
            notes=event.notes,
            decoded_addresses=event.counterparty_addresses if isinstance(event, BitcoinEvent) else None,  # noqa: E501
        )

        # Mark event state and store original position for duplicate prevention during redecode.
        # Only store original position on first customization (when INSERT succeeds).
        if mapping_state is not None and self.set_event_mapping_state(
            write_cursor=write_cursor,
            event=event,
            mapping_state=mapping_state,
        ) and mapping_state == HistoryMappingState.CUSTOMIZED and isinstance(event, OnchainEvent):
            write_cursor.execute(
                'INSERT INTO key_value_cache (name, value) VALUES (?, ?)',
                (DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.get_db_key(
                    group_identifier=event.group_identifier,
                    sequence_index=old_data[6],
                ), str(event.identifier)),
            )

        # Track modification only if balance- or cost-basis-affecting fields changed.
        # old_data cannot be None here because the UPDATE above raised InputError on missing rows.
        old_btc_notes = old_data[10] if old_data[8] in BITCOIN_LOCATIONS else None
        new_btc_notes = event.notes if event.location in BITCOIN_LOCATIONS else None
        new_address = (
            str(address) if (address := getattr(event, 'address', None)) is not None else None
        )
        old_extra = old_extra_data or {}
        new_extra = event.extra_data or {}
        old_matched_movement = old_extra.get('matched_asset_movement')
        new_matched_movement = new_extra.get('matched_asset_movement')
        if (
            old_data[:7] == (
                event.timestamp,
                event.asset.identifier,
                str(event.amount),
                event.event_type.serialize(),
                event.event_subtype.serialize(),
                event.location_label,
                event.sequence_index,
            ) and
            old_data[8:10] == (event.location, event.group_identifier) and
            old_data[11:14] == (
                event.entry_type.value,
                getattr(event, 'counterparty', None),
                new_address,
            ) and
            old_btc_notes == new_btc_notes and
            (old_data[12] != CPT_AAVE_V2 or old_data[10] == event.notes) and
            (old_data[12] != CPT_SUPERFLUID or (
                mapping_state != HistoryMappingState.CUSTOMIZED and old_extra == new_extra and
                isinstance(event, EvmEvent) and old_data[14] == event.tx_ref
            )) and
            old_extra.get('cdp_id') == new_extra.get('cdp_id') and
            old_extra.get('is_liquidation') == new_extra.get('is_liquidation') and
            old_extra.get('liquidity_pool') == new_extra.get('liquidity_pool') and
            old_extra.get('lp_operation') == new_extra.get('lp_operation') and
            old_extra.get(LP_PROFIT_EXTRA_DATA_KEY) == new_extra.get(LP_PROFIT_EXTRA_DATA_KEY) and
            old_extra.get('source_validator_index') == new_extra.get('source_validator_index') and
            old_extra.get('target_validator_index') == new_extra.get('target_validator_index') and
            old_matched_movement == new_matched_movement
        ):
            if old_extra.get(BRIDGE_EXTRA_DATA_KEY) != new_extra.get(BRIDGE_EXTRA_DATA_KEY) or (
                event.event_type == HistoryEventType.EXCHANGE_TRANSFER and
                old_extra.get('transaction_id') != new_extra.get('transaction_id')
            ):
                self.mark_french_bridge_matching_stale(write_cursor, [event.identifier])
            return

        bump_cost_basis_match_cache_version(write_cursor)
        min_ts = TimestampMS(min(old_data[0], event.timestamp))
        if old_matched_movement != new_matched_movement:
            linked_groups = [
                group_id
                for matched in (old_matched_movement, new_matched_movement)
                if isinstance(matched, dict) and isinstance(group_id := matched.get('group_identifier'), str)  # noqa: E501
            ]
            if len(linked_groups) > 0:
                placeholders = ','.join('?' * len(linked_groups))
                row = write_cursor.execute(
                    f'SELECT MIN(timestamp) FROM history_events WHERE group_identifier IN ({placeholders})',  # noqa: E501
                    linked_groups,
                ).fetchone()
                if row is not None and row[0] is not None:
                    min_ts = TimestampMS(min(min_ts, row[0]))
        cost_basis_from_ts: TimestampMS | None = None
        matched_min_ts = self.get_earliest_matched_component_ts(
            cursor=write_cursor,
            event_ids=(event.identifier,),
        )
        group_min_ts = self.get_earliest_group_ts(
            cursor=write_cursor,
            group_identifiers=(old_data[9], event.group_identifier),
        )
        cost_basis_from_ts = self._earliest_ts(matched_min_ts, group_min_ts)
        self._mark_events_modified(
            write_cursor=write_cursor,
            timestamp=min_ts,
            cost_basis_from_ts=cost_basis_from_ts,
        )

    @staticmethod
    def set_event_mapping_state(
            write_cursor: DBCursor,
            event: HistoryBaseEntry,
            mapping_state: HistoryMappingState,
    ) -> bool:
        """Mark an event with the specified mapping state

        Returns True if newly marked with this state, False if it was already marked.
        """
        write_cursor.execute(
            'INSERT OR IGNORE INTO history_events_mappings(parent_identifier, name, value) '
            'VALUES(?, ?, ?)',
            (event.identifier, HISTORY_MAPPING_KEY_STATE, mapping_state.serialize_for_db()),
        )
        return write_cursor.rowcount == 1

    def get_history_events_identifiers(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
    ) -> list[int]:
        """Get the identifiers of history events matching the given filter.

        This is useful for bulk operations where we need to know which events
        match a filter before performing an action on them.
        """
        filters, query_bindings = filter_query.prepare(
            with_pagination=False,
            with_order=False,
        )
        query = f'SELECT history_events.identifier AS history_events_identifier {ALL_EVENTS_DATA_JOIN}' + filters  # noqa: E501
        with self.db.conn.read_ctx() as cursor:
            cursor.execute(query, query_bindings)
            return [row[0] for row in cursor]

    def delete_history_events_by_filter(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            force_delete: bool = False,
            requested_identifiers: list[int] | None = None,
    ) -> tuple[int, str | None]:
        """Delete history events matching the given filter query.

        Returns (count_deleted, error_msg). error_msg is None on success.
        """
        if len(ids_to_delete := self.get_history_events_identifiers(filter_query=filter_query)) == 0:  # noqa: E501
            return 0, None

        if requested_identifiers is not None and len(missing_ids := set(requested_identifiers) - set(ids_to_delete)) != 0:  # noqa: E501
            return 0, f'Tried to remove history event(s) with id(s) {missing_ids} which do not exist'  # noqa: E501

        if (error_msg := self.delete_history_events_by_identifier(
            identifiers=ids_to_delete,
            force_delete=force_delete,
        )) is not None:
            return 0, error_msg

        return len(ids_to_delete), None

    def delete_history_events_by_identifier(
            self,
            identifiers: list[int],
            force_delete: bool = False,
    ) -> str | None:
        """
        Delete the history events with the given identifiers. If deleting an event
        makes it the last event of a transaction hash then do not allow deletion
        unless force_delete is True. The reason for this limitation is that if a
        user deletes the last event of a transaction there is no way at the moment
        to retrieve it as the caller(the frontend) no longer knows the transaction
        hash to redecode.

        With force_delete True, the frontend specifically keeps the transaction hash
        and calls redecode right after.

        If any identifier is missing the entire call fails and an error message
        is returned. Otherwise, None is returned.
        """
        for identifier in identifiers:
            if force_delete is False:
                with self.db.conn.read_ctx() as cursor:
                    # Bitcoin events are guarded the same way as EVM ones: their transaction
                    # stays marked as decoded, so deleting the last event of it would leave
                    # nothing behind for the frontend to find the transaction by, and no
                    # decode run would produce the events again.
                    cursor.execute(
                        'SELECT COUNT(*) == 1 FROM history_events WHERE group_identifier=(SELECT '
                        'group_identifier FROM history_events WHERE identifier=? AND entry_type IN (?, ?))',  # noqa: E501
                        (
                            identifier,
                            HistoryBaseEntryType.EVM_EVENT.serialize_for_db(),
                            HistoryBaseEntryType.BITCOIN_EVENT.serialize_for_db(),
                        ),
                    )
                    if bool(cursor.fetchone()[0]) is True:
                        return (
                            f'Tried to remove history event with id {identifier} '
                            f'which was the last event of a transaction'
                        )

            with self.db.user_write() as write_cursor:
                if self.delete_events_and_track(
                    write_cursor=write_cursor,
                    where_clause='WHERE identifier=?',
                    where_bindings=(identifier,),
                ) != 1:
                    return f'Tried to remove history event with id {identifier} which does not exist'  # noqa: E501

        if identifiers:
            self._delete_orphaned_lp_profit_adjustments(
                deleted_identifiers=identifiers,
                force_delete=force_delete,
            )

        return None

    def _delete_orphaned_lp_profit_adjustments(
            self,
            deleted_identifiers: list[int],
            force_delete: bool,
    ) -> None:
        """Remove uncustomized LP profit adjustments whose source exit event was deleted."""
        with self.db.user_write() as write_cursor:
            lp_state = HistoryMappingState.LP_PROFIT_ADJUSTMENT.serialize_for_db()
            customized_state = HistoryMappingState.CUSTOMIZED.serialize_for_db()
            rows: list[tuple[int, str, int]] = []
            for batch in batched(deleted_identifiers, SQL_VARIABLE_CHUNK_SIZE, strict=False):
                placeholders = ','.join('?' * len(batch))
                rows.extend(write_cursor.execute(
                    'SELECT H.identifier, H.group_identifier, H.entry_type '
                    'FROM history_events_mappings M '
                    'JOIN history_events H ON H.identifier=M.parent_identifier '
                    'WHERE M.name=? AND M.value=? '
                    'AND H.extra_data IS NOT NULL AND json_valid(H.extra_data) '
                    f'AND json_extract(H.extra_data, ?) IN ({placeholders}) '
                    'AND NOT EXISTS ('
                    'SELECT 1 FROM history_events_mappings C '
                    'WHERE C.parent_identifier=H.identifier AND C.name=? AND C.value=?'
                    ')',
                    (
                        HISTORY_MAPPING_KEY_STATE,
                        lp_state,
                        f'$.{LP_PROFIT_EXTRA_DATA_KEY}.exit_event_id',
                        *batch,
                        HISTORY_MAPPING_KEY_STATE,
                        customized_state,
                    ),
                ))
            if len(rows) == 0:
                return

            to_delete: list[int] = []
            if force_delete:
                to_delete = [row[0] for row in rows]
            else:
                evm_btc = (
                    HistoryBaseEntryType.EVM_EVENT.serialize_for_db(),
                    HistoryBaseEntryType.BITCOIN_EVENT.serialize_for_db(),
                )
                by_group: dict[str, list[tuple[int, int]]] = {}
                for ev_id, group_id, entry_type in rows:
                    by_group.setdefault(group_id, []).append((ev_id, entry_type))
                for group_id, group_rows in by_group.items():
                    if any(entry_type in evm_btc for _, entry_type in group_rows):
                        total_in_group = write_cursor.execute(
                            'SELECT COUNT(*) FROM history_events WHERE group_identifier=?',
                            (group_id,),
                        ).fetchone()[0]
                        if total_in_group <= len(group_rows):
                            continue
                    to_delete.extend(ev_id for ev_id, _ in group_rows)

            if to_delete:
                for batch in batched(to_delete, SQL_VARIABLE_CHUNK_SIZE, strict=False):
                    delete_placeholders = ','.join('?' * len(batch))
                    self.delete_events_and_track(
                        write_cursor=write_cursor,
                        where_clause=f'WHERE identifier IN ({delete_placeholders})',
                        where_bindings=tuple(batch),
                    )

    def reset_eth_staking_data(
            self,
            entry_type: Literal[HistoryBaseEntryType.ETH_BLOCK_EVENT, HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT],  # noqa: E501
    ) -> None:
        """Reset Ethereum staking events and related cache data.
        Removes all stored events of the specified type and clears associated
        cache entries to enable fresh data retrieval.
        """
        with self.db.conn.write_ctx() as write_cursor:
            self.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause='WHERE entry_type=?',
                where_bindings=(entry_type.serialize_for_db(),),
            )
            if entry_type == HistoryBaseEntryType.ETH_BLOCK_EVENT:
                key_parts = [DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS.value[0][:30]]
            else:
                key_parts = [
                    DBCacheDynamic.WITHDRAWALS_TS.value[0].split('_')[0],
                    DBCacheDynamic.WITHDRAWALS_IDX.value[0].split('_')[0],
                ]

            self.db.delete_dynamic_caches(write_cursor=write_cursor, key_parts=key_parts)

    def delete_location_events(
            self,
            write_cursor: DBCursor,
            location: LocationIdentifier,
            address: str | None,
            customized_handling: Literal['preserve_events', 'preserve_transactions'] = 'preserve_events',  # noqa: E501
    ) -> None:
        """Delete all uncustomized history events for the given location and optionally address.
        For EVM and Solana, only deletes events that also have a corresponding tx in the DB.
        Also avoids deleting any events that are matched with asset movements.

        customized_handling controls how customized/matched events affect deletion:
        - 'preserve_events': only the individual customized/matched events are kept.
        - 'preserve_transactions': all events in a transaction are kept when any event
          in that transaction is customized or matched.
        Custom events without an associated blockchain transaction are unaffected.
        """
        has_protected_events = write_cursor.execute(
            'SELECT 1 FROM history_events_mappings WHERE name=? AND value IN (?, ?) LIMIT 1',
            _PROTECTED_EVENT_BINDINGS,
        ).fetchone() is not None
        if is_bitcoin_location(location):
            # A redecode only replaces events with a transaction reference. Address removal
            # also clears legacy address history without one.
            join_or_where = (
                'INNER JOIN chain_events_info C ON H.identifier=C.identifier AND'
                if customized_handling == 'preserve_transactions' else 'WHERE'
            )
            base_bindings: tuple = ()
        elif is_evm_location(location):
            join_or_where = (
                'INNER JOIN chain_events_info C ON H.identifier=C.identifier '
                'AND EXISTS ('
                'SELECT 1 FROM evm_transactions T WHERE T.tx_hash = C.tx_ref AND T.chain_id = ?'
                ') AND'
            )
            base_bindings = (location_to_chain_id(location),)
        else:
            sub_query = (
                'SELECT signature FROM solana_transactions'
                if location == LOCATION_SOLANA else
                'SELECT tx_hash FROM evm_transactions'
            )
            join_or_where = (
                'INNER JOIN chain_events_info C ON H.identifier=C.identifier '
                f'AND C.tx_ref IN ({sub_query}) AND'
            )
            base_bindings = ()

        base_query = f'SELECT H.identifier from history_events H {join_or_where} H.location = ?'
        bindings: tuple = (*base_bindings, location)
        filter_conditions = ''
        if has_protected_events:
            if customized_handling == 'preserve_transactions':
                base_query += (
                    ' AND C.tx_ref NOT IN (SELECT C2.tx_ref FROM history_events_mappings M '
                    'JOIN history_events H2 ON H2.identifier=M.parent_identifier '
                    'JOIN chain_events_info C2 ON C2.identifier=H2.identifier '
                    'WHERE H2.location=? AND M.name=? AND M.value IN (?, ?))'
                )
                bindings += (location, *_PROTECTED_EVENT_BINDINGS)
            else:
                filter_conditions += (
                    ' AND identifier NOT IN (SELECT parent_identifier '
                    'FROM history_events_mappings WHERE name=? AND value IN (?, ?))'
                )
                bindings += _PROTECTED_EVENT_BINDINGS
        if address is not None:
            filter_conditions += ' AND location_label = ?'
            bindings += (address,)

        self.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause=f'WHERE identifier IN ({base_query}){filter_conditions}',
            where_bindings=bindings,
        )

    def reset_events_for_redecode(
            self,
            write_cursor: DBCursor,
            location: LocationIdentifier,
    ) -> None:
        """Reset the given location's events, etc. for re-decoding.
        Handles different cases depending on the location:
        * All - deletes non-customized events of the location. If any event of a transaction
          is customized, all events of that transaction are preserved.
        * EVM, Solana and Bitcoin - removes the TX_DECODED mapping of the chain's saved
          transactions to enable re-processing, except for the ones containing customized
          events.
        """
        self.delete_location_events(
            write_cursor=write_cursor,
            location=location,
            address=None,
            customized_handling='preserve_transactions',
        )

        # zksynclite's decode status is stored in zksynclite_transactions.is_decoded, so it
        # is the one location whose transactions are not marked through a mappings table.
        tx_where = ''
        tx_where_bindings: tuple = ()
        join_bindings: tuple = ()
        if is_evm_location(location):
            mappings_table, tx_table = 'evm_tx_mappings', 'evm_transactions'
            join_on = 'T.tx_hash = C.tx_ref AND T.chain_id = ?'
            tx_where = ' WHERE chain_id=?'
            tx_where_bindings = join_bindings = (location_to_chain_id(location),)
        elif location == LOCATION_SOLANA:
            mappings_table, tx_table = 'solana_tx_mappings', 'solana_transactions'
            join_on = 'T.signature = C.tx_ref'
        elif is_bitcoin_location(location):
            mappings_table, tx_table = 'bitcoin_tx_mappings', 'bitcoin_transactions'
            # The transaction keeps its id as hex text while the event keeps it as bytes.
            # Both bitcoin chains also share the tables and every transaction id made before
            # the fork exists on both, so the location has to take part in the match or
            # resetting one chain would reset the other's transactions too.
            join_on = 'T.tx_id = lower(hex(C.tx_ref)) AND T.location = ?'
            tx_where = ' WHERE location=?'
            tx_where_bindings = join_bindings = (location,)
        else:
            return

        query = (
            f'DELETE FROM {mappings_table} WHERE tx_id IN '
            f'(SELECT identifier FROM {tx_table}{tx_where}) AND value=?'
        )
        bindings: tuple = (*tx_where_bindings, TX_DECODED)
        if write_cursor.execute(
            'SELECT 1 FROM history_events_mappings WHERE name=? AND value IN (?, ?) LIMIT 1',
            _PROTECTED_EVENT_BINDINGS,
        ).fetchone() is not None:
            query += (
                f' AND tx_id NOT IN ('
                f'SELECT DISTINCT T.identifier FROM {tx_table} T '
                f'INNER JOIN chain_events_info C ON {join_on} '
                f'INNER JOIN history_events H ON C.identifier = H.identifier '
                f'INNER JOIN history_events_mappings M ON C.identifier = M.parent_identifier '
                f'WHERE H.location=? AND M.name=? AND M.value IN (?, ?))'
            )
            bindings += (*join_bindings, location, *_PROTECTED_EVENT_BINDINGS)

        write_cursor.execute(query, bindings)

    @staticmethod
    def has_only_customized_events(
            cursor: DBCursor,
            tx_ref: bytes,
            location: LocationIdentifier,
    ) -> bool:
        """An address purge retains just the edits. A subsequent sync must fill in siblings."""
        return cursor.execute(
            'SELECT 1 FROM chain_events_info C '
            'CROSS JOIN history_events H ON H.identifier=C.identifier '
            'LEFT JOIN history_events_mappings M ON M.parent_identifier=C.identifier '
            'AND M.name=? AND M.value IN (?, ?) WHERE C.tx_ref=? AND H.location=? '
            'AND (M.value IS NULL OR M.value=?) LIMIT 1',
            (*_PROTECTED_EVENT_BINDINGS, tx_ref, location, HistoryMappingState.MATCHED.serialize_for_db()),  # noqa: E501
        ).fetchone() is None

    @staticmethod
    def get_protected_tx_refs(
            cursor: DBCursor,
            tx_refs: Sequence[bytes],
            location: LocationIdentifier,
            delete_customized: bool = False,
    ) -> set[bytes]:
        """Get the requested transaction references with edited or matched events.

        A transaction can span groups, and several transactions can share a block group.
        Start from the requested references so a single refresh does not scan all edits.
        Resetting customizations does not authorize removal of asset movement matches.
        """
        bindings = (
            (HISTORY_MAPPING_KEY_STATE, None, HistoryMappingState.MATCHED.serialize_for_db())
            if delete_customized else _PROTECTED_EVENT_BINDINGS
        )
        protected: set[bytes] = set()
        for chunk, placeholders in get_query_chunks(tx_refs):
            protected.update(row[0] for row in cursor.execute(
                'SELECT C.tx_ref FROM chain_events_info C '
                'CROSS JOIN history_events H ON H.identifier=C.identifier '
                'CROSS JOIN history_events_mappings M ON M.parent_identifier=C.identifier '
                f'WHERE C.tx_ref IN ({placeholders}) AND H.location=? '
                'AND M.name=? AND M.value IN (?, ?)',
                (*chunk, location, *bindings),
            ))

        return protected

    def delete_events_by_tx_ref(
            self,
            write_cursor: DBCursor,
            tx_refs: Sequence[EVMTxHash | BTCTxId | Signature],
            location: LocationIdentifier,
            customized_handling: Literal['delete', 'preserve_events', 'preserve_transactions'] = 'preserve_events',  # noqa: E501
    ) -> set[bytes]:
        """Delete events for the given transactions on this chain.

        'delete' replaces all events. 'preserve_events' keeps individual edits.
        'preserve_transactions' skips transactions with any edited or matched event.
        Return the skipped transaction references so callers can skip their new events too.
        """
        skipped: set[bytes] = set()
        for chunk in batched(tx_refs, SQL_VARIABLE_CHUNK_SIZE, strict=False):
            refs = [bytes.fromhex(x) if isinstance(x, str) else bytes(x) for x in chunk]
            if customized_handling == 'preserve_transactions':
                protected = self.get_protected_tx_refs(
                    cursor=write_cursor,
                    tx_refs=refs,
                    location=location,
                )
                skipped.update(protected)
                if len(refs := [ref for ref in refs if ref not in protected]) == 0:
                    continue

            placeholders = ','.join('?' * len(refs))
            # A pre-fork bitcoin transaction or an EVM hash can appear on multiple chains.
            where = (
                'WHERE location=? AND identifier IN (SELECT identifier FROM chain_events_info '
                f'WHERE tx_ref IN ({placeholders}))'
            )
            bindings: tuple = (location, *refs)
            if customized_handling == 'preserve_events':
                where += (
                    ' AND NOT EXISTS (SELECT 1 FROM history_events_mappings M '
                    'WHERE M.parent_identifier=history_events.identifier '
                    'AND M.name=? AND M.value=?)'
                )
                bindings += (
                    HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                )

            self.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause=where,
                where_bindings=bindings,
            )

        return skipped

    @staticmethod
    @overload
    def get_event_mapping_states(
            cursor: DBCursor,
            location: LocationIdentifier | None,
            mapping_state: HistoryMappingState,
            entry_identifiers: Sequence[int] | None = None,
    ) -> list[int]:
        ...

    @staticmethod
    @overload
    def get_event_mapping_states(
            cursor: DBCursor,
            location: LocationIdentifier | None,
            mapping_state: None = None,
            entry_identifiers: Sequence[int] | None = None,
    ) -> dict[int, list[HistoryMappingState]]:
        ...

    @staticmethod
    def get_event_mapping_states(
            cursor: DBCursor,
            location: LocationIdentifier | None,
            mapping_state: HistoryMappingState | None = None,
            entry_identifiers: Sequence[int] | None = None,
    ) -> dict[int, list[HistoryMappingState]] | list[int]:
        """Get the mapping states of each event in the database that has a mapping state,
        optionally filtered by location.

        If entry_identifiers is given the lookup is scoped to those events (e.g. a single
        page) instead of scanning the whole name='state' mappings table, which can grow
        large (matched asset movements, customized and csv-imported events all live there).
        Only supported for the dict (mapping_state is None) variant.
        """
        if entry_identifiers is not None:
            assert mapping_state is None, 'entry_identifiers scoping is only for the dict variant'
            scoped_states: dict[int, list[HistoryMappingState]] = defaultdict(list)
            for chunk, placeholders in get_query_chunks(entry_identifiers):
                for identifier, state_value in cursor.execute(
                    f'SELECT parent_identifier, value FROM history_events_mappings '
                    f'WHERE name=? AND parent_identifier IN ({placeholders})',
                    (HISTORY_MAPPING_KEY_STATE, *chunk),
                ):
                    scoped_states[identifier].append(HistoryMappingState(state_value))

            return scoped_states

        where_str = 'A.name = ? '
        bindings: list[Any] = [HISTORY_MAPPING_KEY_STATE]
        if mapping_state is not None:
            where_str += 'AND A.value = ? '
            bindings.append(mapping_state.serialize_for_db())

        if location is None:
            cursor.execute(
                f'SELECT parent_identifier, value FROM history_events_mappings A WHERE {where_str}',  # noqa: E501
                bindings,
            )
        else:
            cursor.execute(
                'SELECT A.parent_identifier, A.value FROM history_events_mappings A '
                'JOIN history_events C ON C.identifier=A.parent_identifier '
                f'WHERE {where_str} AND C.location=?',
                (*bindings, location),
            )

        if mapping_state is not None:
            return [x[0] for x in cursor]

        mapping_states = defaultdict(list)
        for (identifier, state_value) in cursor:
            mapping_states[identifier].append(HistoryMappingState(state_value))

        return mapping_states

    def get_evm_event_by_identifier(self, identifier: int) -> EvmEvent | None:
        """Returns the EVM event with the given identifier"""
        with self.db.conn.read_ctx() as cursor:
            event_data = cursor.execute(
                f'SELECT {HISTORY_BASE_ENTRY_FIELDS}, {CHAIN_EVENT_FIELDS} {EVENTS_WITH_COUNTERPARTY_JOIN} WHERE history_events.identifier=? AND entry_type=?',  # noqa: E501
                (identifier, HistoryBaseEntryType.EVM_EVENT.value),
            ).fetchone()
            if event_data is None:
                log.debug(f'Didnt find evm event with identifier {identifier}')
                return None

        try:
            deserialized = EvmEvent.deserialize_from_db(event_data[1:])
        except (DeserializationError, UnknownAsset) as e:
            log.debug(f'Failed to deserialize evm event {event_data} due to {e!s}')
            return None

        return deserialized

    @staticmethod
    def _create_history_events_query(
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: bool = False,
            match_exact_events: bool = True,
            include_order: bool = True,
            include_entries_with_limit_count: bool = False,
            has_matched_movement_links: bool = True,
    ) -> tuple[str, list]:
        """Returns the sql queries and bindings for the history events without pagination."""
        chain_fields, staking_fields, join_clause = DBHistoryEvents._build_events_query_parts(
            filter_query=filter_query,
            # when whole groups are returned the filters only pick the groups, and the
            # events of a matching group do not need to have the counterparty themselves
            filters_select_events=match_exact_events,
        )
        # group_has_ignored_assets is NOT included here. It used to be a window function
        # (MAX(ignored) OVER (PARTITION BY group_identifier)) which forced a full table scan
        # before LIMIT could be applied. Instead, we run a targeted post-query lookup
        # only for the group_identifiers that ended up in the current page.
        base_suffix = f'{HISTORY_BASE_ENTRY_FIELDS}, {chain_fields}, {staking_fields} {join_clause}'  # noqa: E501
        if aggregate_by_group_ids:
            prepared_conditions = filter_query.prepare_conditions(
                without_ignored_asset_filter=True,
            )
            extra_conditions: list[tuple[str, list[Any]]] | None = None
            if has_matched_movement_links:
                exclusion_sql, exclusion_bindings = _build_matched_movement_exclusion(
                    filter_query=filter_query,
                    prepared_conditions=prepared_conditions,
                )
                extra_conditions = [(exclusion_sql, exclusion_bindings)]
            filters, query_bindings = filter_query.prepare(
                with_group_by=True,
                with_pagination=False,
                with_order=match_exact_events is True and include_order is True,  # skip order when we want the whole group of events since we order in an outer part of the query later  # noqa: E501
                without_ignored_asset_filter=True,
                extra_conditions=extra_conditions,
                prepared_conditions=prepared_conditions,
            )
            prefix = 'SELECT COUNT(*), *'
        else:
            filters, query_bindings = filter_query.prepare(
                with_order=match_exact_events is True and include_order is True,  # same as above
                with_pagination=False,
            )
            prefix = (
                'SELECT COUNT(*) OVER(), *'
                if include_entries_with_limit_count else
                'SELECT *'
            )

        if entries_limit is None:
            suffix, limit = base_suffix, []
        else:
            suffix, limit = (
                f'* FROM (SELECT {base_suffix}) WHERE group_identifier IN ('
                'SELECT DISTINCT group_identifier FROM history_events '
                'ORDER BY timestamp DESC, sequence_index ASC LIMIT ?)'  # only select the last LIMIT groups  # noqa: E501
            ), [entries_limit]

        if match_exact_events is False:  # return all group events instead of just the filtered ones.  # noqa: E501
            if include_order is True and filter_query.order_by is not None:
                order_by, order_by_bindings = filter_query.order_by.prepare()
            else:
                order_by, order_by_bindings = '', []

            # The inner GROUP BY query only needs group_identifier for filtering,
            # not the full JOINs and window function that base_suffix provides.
            # Use a lightweight query (like the count query) for the inner part.
            if entries_limit is None:
                inner_suffix = f'{filter_query.get_columns()} {filter_query.get_join_query()}'
                inner_limit: list = []
            else:
                inner_suffix = (
                    f'* FROM (SELECT {filter_query.get_columns()} {filter_query.get_join_query()}) '  # noqa: E501
                    'WHERE group_identifier IN ('
                    'SELECT DISTINCT group_identifier FROM history_events '
                    'ORDER BY timestamp DESC, sequence_index ASC LIMIT ?)'
                )
                inner_limit = [entries_limit]

            return (
                (
                    f'{prefix} FROM (SELECT {base_suffix} WHERE group_identifier IN '
                    f'(SELECT group_identifier FROM (SELECT {inner_suffix}) {filters}) {order_by})'
                ),
                inner_limit + query_bindings + order_by_bindings,
            )

        return f'{prefix} FROM (SELECT {suffix}) {filters}', limit + query_bindings

    @staticmethod
    def _build_events_query_parts(
            filter_query: HistoryBaseEntryFilterQuery,
            filters_select_events: bool,
    ) -> tuple[str, str, str]:
        entry_type_filter_values: Sequence[int] | None = None
        for filter_ in filter_query.filters:
            if (
                isinstance(filter_, DBMultiIntegerFilter) and
                filter_.column == 'entry_type' and
                filter_.operator == 'IN'
            ):
                entry_type_filter_values = filter_.values
                break

        include_chain = include_staking = False
        if entry_type_filter_values is None:
            include_chain = include_staking = True
        else:
            entry_types = {HistoryBaseEntryType(value) for value in entry_type_filter_values}
            include_chain = len(entry_types & CHAIN_ENTRY_TYPES) > 0
            include_staking = len(entry_types & STAKING_ENTRY_TYPES) > 0

        if include_chain:
            chain_fields = CHAIN_EVENT_FIELDS
            chain_join = (
                'LEFT JOIN chain_events_info ON '
                'history_events.identifier=chain_events_info.identifier '
            )
        else:
            chain_fields = CHAIN_EVENT_NULL_FIELDS
            chain_join = ''

        if include_staking:
            staking_fields = ETH_STAKING_EVENT_FIELDS
            staking_join = (
                'LEFT JOIN eth_staking_events_info ON '
                'history_events.identifier=eth_staking_events_info.identifier '
            )
        else:
            staking_fields = ETH_STAKING_EVENT_NULL_FIELDS
            staking_join = ''

        if include_chain and filters_select_events and filter_query.requires_counterparty():
            events_join = EVENTS_BY_COUNTERPARTY_JOIN
        else:
            events_join = f'FROM history_events {chain_join}'

        return chain_fields, staking_fields, f'{events_join}{staking_join}'

    @staticmethod
    def _create_history_events_count_query(
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: bool = False,
            prepared_conditions: tuple[list[str], list[str], list[Any]] | None = None,
            has_matched_movement_links: bool = True,
    ) -> tuple[str, list]:
        """Returns a lightweight sql query for counting history events."""
        base_suffix = f'{filter_query.get_columns()} {filter_query.get_join_query()}'
        if aggregate_by_group_ids:
            if prepared_conditions is None:
                prepared_conditions = filter_query.prepare_conditions(
                    without_ignored_asset_filter=True,
                )
            # Check if there are actual user filters (location, asset, etc.)
            base_filters, _ = filter_query.prepare(
                with_group_by=False,
                with_pagination=False,
                with_order=False,
                without_ignored_asset_filter=True,
                prepared_conditions=prepared_conditions,
            )
            if not base_filters and entries_limit is None:
                # Unfiltered: query group_identifier directly so SQLite can use the
                # covering index without fetching full rows from the table.
                if has_matched_movement_links:
                    exclusion_sql, exclusion_bindings = _build_matched_movement_exclusion(
                        filter_query=filter_query,
                        prepared_conditions=prepared_conditions,
                    )
                    return (
                        f'SELECT group_identifier FROM history_events WHERE ({exclusion_sql}) GROUP BY group_identifier',  # noqa: E501
                        exclusion_bindings,
                    )
                return (
                    'SELECT group_identifier FROM history_events GROUP BY group_identifier',
                    [],
                )

            extra_conditions: list[tuple[str, list[Any]]] | None = None
            if has_matched_movement_links:
                exclusion_sql, exclusion_bindings = _build_matched_movement_exclusion(
                    filter_query=filter_query,
                    prepared_conditions=prepared_conditions,
                )
                extra_conditions = [(exclusion_sql, exclusion_bindings)]
            filters, query_bindings = filter_query.prepare(
                with_group_by=True,
                with_pagination=False,
                with_order=False,
                without_ignored_asset_filter=True,
                extra_conditions=extra_conditions,
                prepared_conditions=prepared_conditions,
            )
        else:
            filters, query_bindings = filter_query.prepare(
                with_order=False,
                with_pagination=False,
                prepared_conditions=prepared_conditions,
            )

        if entries_limit is None:
            suffix, limit = base_suffix, []
        else:
            suffix, limit = (
                f'* FROM (SELECT {base_suffix}) WHERE group_identifier IN ('
                'SELECT DISTINCT group_identifier FROM history_events '
                'ORDER BY timestamp DESC, sequence_index ASC LIMIT ?)'
            ), [entries_limit]

        return f'SELECT * FROM (SELECT {suffix}) {filters}', limit + query_bindings

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool = ...,
    ) -> list[tuple[int, HistoryBaseEntry]]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[HistoryBaseEntry]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: EthDepositEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, EthDepositEvent]]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: EthDepositEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[EthDepositEvent]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: EthWithdrawalFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[EthWithdrawalEvent]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: EvmEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, EvmEvent]]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: EvmEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[EvmEvent]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: SolanaEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, SolanaEvent]]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: SolanaEventFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[SolanaEvent]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithCounterpartyFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, SolanaEvent | EvmEvent]]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithCounterpartyFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[SolanaEvent | EvmEvent]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithTxRefFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, SolanaEvent | EvmEvent | HistoryEvent]]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithTxRefFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[SolanaEvent | EvmEvent | HistoryEvent]:
        ...

    @overload
    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery | HistoryEventWithCounterpartyFilterQuery | HistoryEventWithTxRefFilterQuery | SolanaEventFilterQuery | EvmEventFilterQuery | EthDepositEventFilterQuery | EthWithdrawalFilterQuery,  # noqa: E501
            entries_limit: int | None,
            aggregate_by_group_ids: bool = ...,
            match_exact_events: bool = ...,
    ) -> (
        list[tuple[int, HistoryBaseEntry]] | list[HistoryBaseEntry] |
        list[tuple[int, SolanaEvent | EvmEvent]] | list[SolanaEvent | EvmEvent] |
        list[tuple[int, SolanaEvent | EvmEvent | HistoryEvent]] | list[SolanaEvent | EvmEvent | HistoryEvent] |  # noqa: E501
        list[tuple[int, SolanaEvent]] | list[SolanaEvent] |
        list[tuple[int, EvmEvent]] | list[EvmEvent] |
        list[tuple[int, EthDepositEvent]] | list[EthDepositEvent] |
        list[tuple[int, EthWithdrawalEvent]] | list[EthWithdrawalEvent]
    ):
        """
        This fallback is needed for runtime boolean values that can't be resolved
        to literal types at type checking time.
        """

    def get_history_events(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery | HistoryEventWithCounterpartyFilterQuery | HistoryEventWithTxRefFilterQuery | SolanaEventFilterQuery | EvmEventFilterQuery | EthDepositEventFilterQuery | EthWithdrawalFilterQuery,  # noqa: E501
            entries_limit: int | None,
            aggregate_by_group_ids: bool = False,
            match_exact_events: bool = True,
    ) -> (
        list[tuple[int, HistoryBaseEntry]] | list[HistoryBaseEntry] |
        list[tuple[int, SolanaEvent | EvmEvent]] | list[SolanaEvent | EvmEvent] |
        list[tuple[int, SolanaEvent | EvmEvent | HistoryEvent]] | list[SolanaEvent | EvmEvent | HistoryEvent] |  # noqa: E501
        list[tuple[int, SolanaEvent]] | list[SolanaEvent] |
        list[tuple[int, EvmEvent]] | list[EvmEvent] |
        list[tuple[int, EthDepositEvent]] | list[EthDepositEvent] |
        list[tuple[int, EthWithdrawalEvent]] | list[EthWithdrawalEvent]
    ):
        """Get all events from the DB, deserialized depending on the event type."""
        result = self._get_history_events_with_ignored_groups(
            cursor=cursor,
            filter_query=filter_query,
            entries_limit=entries_limit,
            aggregate_by_group_ids=aggregate_by_group_ids,
            match_exact_events=match_exact_events,
            include_ignored_group_identifiers=False,  # this method only returns result.events
        )
        return result.events

    def _get_history_events_with_ignored_groups(
            self,
            cursor: DBCursor,
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: bool = False,
            match_exact_events: bool = True,
            include_entries_with_limit_count: bool = False,
            include_ignored_group_identifiers: bool = True,
    ) -> HistoryEventsResult:
        """Query a page of history events, aggregated by group if aggregate_by_group_ids.

        Aggregated queries omit the matched movement exclusion while no
        ASSET_MOVEMENT_MATCH link exists. The links probe and the page query are separate
        statements, so if the first link is committed between them the page would show
        both sides of the new pair. Probing again after the page catches that case and
        reruns the query with the exclusion. The second probe is served from the
        _has_event_links cache unless the DB changed in the meantime.
        """
        query_page = partial(
            self._query_history_events_page,
            cursor=cursor,
            filter_query=filter_query,
            entries_limit=entries_limit,
            aggregate_by_group_ids=aggregate_by_group_ids,
            match_exact_events=match_exact_events,
            include_entries_with_limit_count=include_entries_with_limit_count,
            include_ignored_group_identifiers=include_ignored_group_identifiers,
        )
        if aggregate_by_group_ids is False:
            return query_page(has_matched_movement_links=False)

        has_links = partial(
            self._has_event_links,
            cursor=cursor,
            link_type=HistoryEventLinkType.ASSET_MOVEMENT_MATCH,
        )
        if has_links():
            return query_page(has_matched_movement_links=True)

        result = query_page(has_matched_movement_links=False)
        if has_links():
            return query_page(has_matched_movement_links=True)

        return result

    def _query_history_events_page(
            self,
            cursor: DBCursor,
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: bool,
            match_exact_events: bool,
            include_entries_with_limit_count: bool,
            include_ignored_group_identifiers: bool,
            has_matched_movement_links: bool,
    ) -> HistoryEventsResult:
        base_query, filters_bindings = self._create_history_events_query(
            filter_query=filter_query,
            aggregate_by_group_ids=aggregate_by_group_ids,
            match_exact_events=match_exact_events,
            entries_limit=entries_limit,
            include_order=True,
            include_entries_with_limit_count=include_entries_with_limit_count,
            has_matched_movement_links=has_matched_movement_links,
        )
        if filter_query.pagination is not None:
            # Append LIMIT/OFFSET to the same SELECT as the ORDER BY instead of wrapping
            # in an outer query, so sqlite's sorter keeps only the page rows rather than
            # sorting all grouped rows into a temp b-tree first.
            base_query = f'{base_query} {filter_query.pagination.prepare()}'

        ethereum_tracked_accounts: set[ChecksumEvmAddress] | None = None
        cursor.execute(base_query, filters_bindings)
        output_grouped: list[tuple[int, HistoryBaseEntry]] = []
        output_flat: list[HistoryBaseEntry] = []
        has_entries_count_column = (
            include_entries_with_limit_count and aggregate_by_group_ids is False
        )
        entries_with_limit_count: int | None = None
        type_idx = 1 if has_entries_count_column else 0
        if aggregate_by_group_ids is True:
            type_idx = 1
        data_start_idx = type_idx + 1
        failed_to_deserialize = False
        # End of the meaningful data columns (base + chain + staking).
        # group_has_ignored_assets is no longer embedded in the query. Instead we do a
        # targeted post-loop lookup for only the current-page group_identifiers, which
        # lets SQLite use LIMIT early termination without evaluating a window function
        # over all rows first.
        data_end_idx = data_start_idx + HISTORY_BASE_ENTRY_LENGTH + CHAIN_FIELD_LENGTH + ETH_STAKING_FIELD_LENGTH  # noqa: E501
        chain_end_idx = data_start_idx + HISTORY_BASE_ENTRY_LENGTH + CHAIN_FIELD_LENGTH + 1
        asset_cache: dict[str, Asset] = {}

        for entry in cursor:
            if has_entries_count_column and entries_with_limit_count is None:
                entries_with_limit_count = int(entry[0])
            entry_type = HistoryBaseEntryType(entry[type_idx])
            try:
                deserialized_event: HistoryBaseEntry
                # Deserialize event depending on its type
                if entry_type == HistoryBaseEntryType.EVM_EVENT:
                    deserialized_event = EvmEvent.deserialize_from_db(
                        entry=entry[data_start_idx:chain_end_idx],
                        asset_cache=asset_cache,
                    )
                elif entry_type in (
                        HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
                        HistoryBaseEntryType.ETH_BLOCK_EVENT,
                ):
                    location_label_tuple = entry[data_start_idx + 5:data_start_idx + 6]
                    data = (
                        entry[data_start_idx:data_start_idx + 4] +
                        location_label_tuple +
                        entry[data_start_idx + 7:data_start_idx + 8] +
                        entry[data_start_idx + 10:data_start_idx + 12] +
                        entry[data_start_idx + HISTORY_BASE_ENTRY_LENGTH + CHAIN_FIELD_LENGTH:data_start_idx + HISTORY_BASE_ENTRY_LENGTH + CHAIN_FIELD_LENGTH + ETH_STAKING_FIELD_LENGTH + 1]  # noqa: E501
                    )
                    if entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT:
                        deserialized_event = EthWithdrawalEvent.deserialize_from_db(data)
                    else:
                        if ethereum_tracked_accounts is None:  # do the query only once if needed
                            with self.db.conn.read_ctx() as second_cursor:
                                second_cursor.execute(
                                    'SELECT account FROM blockchain_accounts WHERE blockchain=?',
                                    (SupportedBlockchain.ETHEREUM.get_key().upper(),),
                                )
                                ethereum_tracked_accounts = {string_to_evm_address(row[0]) for row in second_cursor}  # noqa: E501

                        deserialized_event = EthBlockEvent.deserialize_from_db(data, fee_recipient_tracked=location_label_tuple[0] in ethereum_tracked_accounts)  # noqa: E501

                elif entry_type == HistoryBaseEntryType.ETH_DEPOSIT_EVENT:
                    data = (
                        entry[data_start_idx:data_start_idx + 4] +
                        entry[data_start_idx + 5:data_start_idx + 6] +
                        entry[data_start_idx + 7:data_start_idx + 9] +
                        entry[data_start_idx + HISTORY_BASE_ENTRY_LENGTH:data_start_idx + HISTORY_BASE_ENTRY_LENGTH + 1] +  # noqa: E501
                        entry[data_start_idx + HISTORY_BASE_ENTRY_LENGTH + CHAIN_FIELD_LENGTH:data_start_idx + HISTORY_BASE_ENTRY_LENGTH + CHAIN_FIELD_LENGTH + 1]  # noqa: E501
                    )
                    deserialized_event = EthDepositEvent.deserialize_from_db(data)
                elif entry_type in (
                        HistoryBaseEntryType.SOLANA_EVENT,
                        HistoryBaseEntryType.BITCOIN_EVENT,
                ):
                    deserialized_event = (
                        SolanaEvent if entry_type == HistoryBaseEntryType.SOLANA_EVENT
                        else BitcoinEvent
                    ).deserialize_from_db(
                        entry=entry[data_start_idx:chain_end_idx],
                        asset_cache=asset_cache,
                    )
                else:
                    data = entry[data_start_idx:data_end_idx]
                    deserialized_event = (
                        AssetMovement if entry_type == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT else  # noqa: E501
                        BankTransactionEvent if entry_type == HistoryBaseEntryType.BANK_TRANSACTION_EVENT else  # noqa: E501
                        SwapEvent if entry_type == HistoryBaseEntryType.SWAP_EVENT else
                        EvmSwapEvent if entry_type == HistoryBaseEntryType.EVM_SWAP_EVENT else
                        SolanaSwapEvent if entry_type == HistoryBaseEntryType.SOLANA_SWAP_EVENT else  # noqa: E501
                        HistoryEvent
                    ).deserialize_from_db(
                        entry=data,
                        asset_cache=asset_cache,
                    )
            except (DeserializationError, UnknownAsset) as e:
                log.error(f'Failed to deserialize history event {entry} due to {e!s}')
                failed_to_deserialize = True
                continue

            if aggregate_by_group_ids is True:
                output_grouped.append((entry[0], deserialized_event))
            else:
                output_flat.append(deserialized_event)

        if failed_to_deserialize:
            self.db.msg_aggregator.add_error(
                'Could not deserialize one or more history event(s). '
                'Try redecoding the event(s) or check the logs for more details.',
                classification=LocalDbProblem(entry=UserMessageEntry.HISTORY_EVENT),
            )

        # Determine which of the returned groups have any ignored assets. We do this as
        # a targeted lookup on only the current-page group_identifiers rather than via a
        # window function over all rows, allowing LIMIT early-termination in the data query.
        # Callers that don't consume ignored_group_identifiers (get_history_events and thus
        # get_history_events_internal) skip it entirely: on an unpaginated full-history fetch
        # page_group_ids would otherwise be every group the user
        # has, building a single IN(...) that exceeds SQLite's variable limit (32766) and is
        # discarded anyway. Chunk the lookup for the callers that do need it.
        ignored_group_identifiers: set[str] = set()
        if include_ignored_group_identifiers:
            if aggregate_by_group_ids:
                page_group_ids = [event.group_identifier for _, event in output_grouped]
            else:
                page_group_ids = [event.group_identifier for event in output_flat]
            for chunk, placeholders in get_query_chunks(page_group_ids):
                ignored_group_identifiers.update(
                    row[0] for row in cursor.execute(
                        f'SELECT DISTINCT group_identifier FROM history_events '
                        f'WHERE group_identifier IN ({placeholders}) AND ignored=1',
                        chunk,
                    )
                )

        if aggregate_by_group_ids is True:
            return HistoryEventsResult(
                events=output_grouped,
                ignored_group_identifiers=ignored_group_identifiers,
                entries_with_limit_count=entries_with_limit_count,
            )
        return HistoryEventsResult(
            events=output_flat,
            ignored_group_identifiers=ignored_group_identifiers,
            entries_with_limit_count=entries_with_limit_count,
        )

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool = ...,
    ) -> list[tuple[int, HistoryBaseEntry]]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[HistoryBaseEntry]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: EthDepositEventFilterQuery,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, EthDepositEvent]]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: EthDepositEventFilterQuery,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[EthDepositEvent]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: EthWithdrawalFilterQuery,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[EthWithdrawalEvent]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: EvmEventFilterQuery,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, EvmEvent]]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: EvmEventFilterQuery,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[EvmEvent]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: SolanaEventFilterQuery,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, SolanaEvent]]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: SolanaEventFilterQuery,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[SolanaEvent]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithCounterpartyFilterQuery,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, SolanaEvent | EvmEvent]]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithCounterpartyFilterQuery,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[SolanaEvent | EvmEvent]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithTxRefFilterQuery,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
    ) -> list[tuple[int, SolanaEvent | EvmEvent | HistoryEvent]]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventWithTxRefFilterQuery,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
    ) -> list[SolanaEvent | EvmEvent | HistoryEvent]:
        ...

    @overload
    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery | HistoryEventWithCounterpartyFilterQuery | HistoryEventWithTxRefFilterQuery | SolanaEventFilterQuery | EvmEventFilterQuery | EthDepositEventFilterQuery | EthWithdrawalFilterQuery,  # noqa: E501
            aggregate_by_group_ids: bool = ...,
            match_exact_events: bool = ...,
    ) -> (
        list[tuple[int, HistoryBaseEntry]] | list[HistoryBaseEntry] |
        list[tuple[int, SolanaEvent | EvmEvent]] | list[SolanaEvent | EvmEvent] |
        list[tuple[int, SolanaEvent | EvmEvent | HistoryEvent]] | list[SolanaEvent | EvmEvent | HistoryEvent] |  # noqa: E501
        list[tuple[int, SolanaEvent]] | list[SolanaEvent] |
        list[tuple[int, EvmEvent]] | list[EvmEvent] |
        list[tuple[int, EthDepositEvent]] | list[EthDepositEvent] |
        list[tuple[int, EthWithdrawalEvent]] | list[EthWithdrawalEvent]
    ):
        """
        This fallback is needed for runtime boolean values that can't be resolved
        to literal types at type checking time.
        """

    def get_history_events_internal(
            self,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery | HistoryEventWithCounterpartyFilterQuery | HistoryEventWithTxRefFilterQuery | SolanaEventFilterQuery | EvmEventFilterQuery | EthDepositEventFilterQuery | EthWithdrawalFilterQuery,  # noqa: E501
            aggregate_by_group_ids: bool = False,
            match_exact_events: bool = True,
    ) -> (
        list[tuple[int, HistoryBaseEntry]] | list[HistoryBaseEntry] |
        list[tuple[int, SolanaEvent | EvmEvent]] | list[SolanaEvent | EvmEvent] |
        list[tuple[int, SolanaEvent | EvmEvent | HistoryEvent]] | list[SolanaEvent | EvmEvent | HistoryEvent] |  # noqa: E501
        list[tuple[int, SolanaEvent]] | list[SolanaEvent] |
        list[tuple[int, EvmEvent]] | list[EvmEvent] |
        list[tuple[int, EthDepositEvent]] | list[EthDepositEvent] |
        list[tuple[int, EthWithdrawalEvent]] | list[EthWithdrawalEvent]
    ):
        """Internal method that gets all events from the DB without limit restrictions.

        This method is used internally by the system and in tests where we need
        to retrieve all events without applying premium tier limits.
        """
        return self.get_history_events(
            cursor=cursor,
            filter_query=filter_query,
            entries_limit=None,
            aggregate_by_group_ids=aggregate_by_group_ids,
            match_exact_events=match_exact_events,
        )

    @overload
    def get_history_events_and_limit_info(
            self,
            cursor: DBCursor,
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[True],
            match_exact_events: bool,
            need_entries_found: bool = ...,
    ) -> HistoryEventsWithCountResult:
        ...

    @overload
    def get_history_events_and_limit_info(
            self,
            cursor: DBCursor,
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: Literal[False] = ...,
            match_exact_events: bool = ...,
            need_entries_found: bool = ...,
    ) -> HistoryEventsWithCountResult:
        ...

    @overload
    def get_history_events_and_limit_info(
            self,
            cursor: DBCursor,
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: bool = False,
            match_exact_events: bool = ...,
            need_entries_found: bool = ...,
    ) -> HistoryEventsWithCountResult:
        """
        This fallback is needed due to
        https://github.com/python/mypy/issues/6113#issuecomment-869828434
        """

    def get_history_events_and_limit_info(
            self,
            cursor: DBCursor,
            filter_query: HistoryBaseEntryFilterQuery,
            entries_limit: int | None,
            aggregate_by_group_ids: bool = False,
            match_exact_events: bool = False,
            need_entries_found: bool = True,
    ) -> HistoryEventsWithCountResult:
        """Gets all history events for all types, based on the filter query.

        Also returns how many are the total found for the filter and the total found applying
        the limit if provided. Otherwise count_with_limit and count_without_limit are equal.
        """
        events_result = self._get_history_events_with_ignored_groups(
            cursor=cursor,
            filter_query=filter_query,
            entries_limit=entries_limit,
            aggregate_by_group_ids=aggregate_by_group_ids,
            match_exact_events=match_exact_events,
            include_entries_with_limit_count=False,  # use separate lightweight count query
        )
        # Always use a separate lightweight count query (no COUNT(*) OVER() window in data
        # query) so that SQLite can apply LIMIT early-termination in the data query.
        count_without_limit, count_with_limit = self.get_history_events_count(
            cursor=cursor,
            query_filter=filter_query,
            entries_limit=entries_limit,
            aggregate_by_group_ids=aggregate_by_group_ids,
            need_count_without_limit=need_entries_found,
        )
        return HistoryEventsWithCountResult(
            events=events_result.events,
            entries_found=count_without_limit,
            entries_with_limit=count_with_limit,
            ignored_group_identifiers=events_result.ignored_group_identifiers,
        )

    def get_entries_assets_history_events(
            self,
            cursor: DBCursor,
            query_filter: HistoryEventFilterQuery,
    ) -> list[Asset]:
        """Returns asset from base entry events using the desired filter"""
        query, bindings = query_filter.prepare(with_pagination=False)
        query = (
            f'SELECT DISTINCT asset FROM '
            f'(SELECT {query_filter.get_columns()} {query_filter.get_join_query()}) '
            f'{query}'
        )
        assets = []
        cursor.execute(query, bindings)
        for asset_id in cursor:
            try:
                assets.append(Asset(asset_id[0]).check_existence())
            except (UnknownAsset, DeserializationError) as e:
                self.db.msg_aggregator.add_error(
                    f'Found asset {asset_id} in the base history events table and '
                    f'is not in the assets database. {e!s}',
                    classification=UnknownAssetSeen(identifier=asset_id[0]),
                )
        return assets

    @staticmethod
    def get_counterparties_at_location(
            cursor: DBCursor,
            location: LocationIdentifier,
            entry_types: Sequence[HistoryBaseEntryType],
    ) -> set[str]:
        """Return the distinct counterparties the user has events of `entry_types` for at
        `location`.

        One scan answering "which protocols appear at all on this chain", so a caller with a
        long list of protocols to check can skip the ones that cannot match instead of running
        a narrow per-protocol query only to get an empty result back.
        """
        if len(entry_types) == 0:
            return set()

        placeholders = ','.join(['?'] * len(entry_types))
        serialized_types = tuple(x.serialize_for_db() for x in entry_types)
        # Unary `+entry_type` guarantees SQLite drives from idx_history_events_location
        # rather than scanning all events of a common entry_type across every chain.
        return {row[0] for row in cursor.execute(
            'SELECT DISTINCT counterparty FROM history_events '
            'INNER JOIN chain_events_info '
            'ON history_events.identifier = chain_events_info.identifier '
            f'WHERE location = ? AND +entry_type IN ({placeholders}) '
            'AND counterparty IS NOT NULL',
            (location, *serialized_types),
        )}

    def get_history_event_group_position(
            self,
            group_identifier: str,
            filter_query: HistoryBaseEntryFilterQuery,
    ) -> int | None:
        """Get the 0-based position of the given group in the filtered and sorted
        list of groups (timestamp DESC, group_identifier as tiebreaker).

        The filter_query is used to restrict which events are considered, matching
        the same filtering applied when viewing history events.

        Returns the position (0-based offset of the group among all distinct groups),
        or None if the group does not exist in the filtered results.

        Like _get_history_events_with_ignored_groups, probes the links again afterwards
        and recomputes with the matched movement exclusion if the first link was
        committed while the position was being computed.
        """
        with self.db.conn.read_ctx() as cursor:
            has_links = partial(
                self._has_event_links,
                cursor=cursor,
                link_type=HistoryEventLinkType.ASSET_MOVEMENT_MATCH,
            )
            group_position = partial(
                self._get_group_position,
                cursor=cursor,
                group_identifier=group_identifier,
                filter_query=filter_query,
            )
            if has_links():
                return group_position(has_matched_movement_links=True)

            position = group_position(has_matched_movement_links=False)
            if has_links():
                return group_position(has_matched_movement_links=True)

            return position

    def _get_group_position(
            self,
            cursor: DBCursor,
            group_identifier: str,
            filter_query: HistoryBaseEntryFilterQuery,
            has_matched_movement_links: bool,
    ) -> int | None:
        # Build the full grouped query using the same logic as the main events query
        # This correctly handles all filter types (EVM, Solana, etc.) with proper JOINs
        query, query_bindings = self._create_history_events_query(
            filter_query=filter_query,
            entries_limit=None,
            aggregate_by_group_ids=True,
            include_order=False,
            has_matched_movement_links=has_matched_movement_links,
        )

        # Get the target group's max timestamp from the filtered groups
        target_ts_result = cursor.execute(
            f'SELECT MAX(timestamp) FROM ({query}) WHERE group_identifier = ?',
            query_bindings + [group_identifier],
        ).fetchone()
        if target_ts_result is None or target_ts_result[0] is None:
            return None

        target_group_ts = target_ts_result[0]

        # Count how many distinct groups in the filtered set sort before the target group
        # in timestamp DESC order (with group_identifier as tiebreaker for equal timestamps)
        return cursor.execute(
            'SELECT COUNT(*) FROM ('
            f'  SELECT group_identifier, MAX(timestamp) as group_ts FROM ({query})'
            '  GROUP BY group_identifier'
            '  HAVING group_ts > ? OR (group_ts = ? AND group_identifier < ?)'
            ')',
            query_bindings + [target_group_ts, target_group_ts, group_identifier],
        ).fetchone()[0]

    @staticmethod
    def _classify_unfiltered_flags(
            query_filter: HistoryBaseEntryFilterQuery,
            aggregate_by_group_ids: bool,
    ) -> tuple[bool, bool, bool, int | None, int | None] | None:
        """If ``query_filter`` has no user filters beyond the default boolean exclusion flags
        (exclude_ignored_assets, exclude_untracked_withdrawals, exclude_ignored_actions) and
        optional timestamp bounds, return
        ``(exclude_ignored, exclude_untracked_withdrawals, exclude_ignored_actions, from_min, to_max)``.
        Otherwise return None.
        """  # noqa: E501
        if (
            query_filter.and_op is False or
            query_filter.join_clause is not None or
            query_filter.get_join_query().strip() != 'FROM history_events'
        ):
            return None

        exclude_ignored = False
        exclude_untracked_withdrawals = False
        exclude_ignored_actions = False
        from_min: int | None = None
        to_max: int | None = None
        for fil in query_filter.filters:
            if aggregate_by_group_ids and isinstance(fil, DBIgnoredAssetsFilter):
                continue
            if (
                isinstance(fil, DBEqualsFilter) and
                fil.and_op is True and
                fil.column == 'ignored' and
                fil.value == 0 and
                fil.include_null_values is False and
                fil.alias is None
            ):
                exclude_ignored = True
            elif isinstance(fil, DBUntrackedWithdrawalsFilter) and fil.and_op is True:
                exclude_untracked_withdrawals = True
            elif isinstance(fil, DBIgnoredActionsFilter) and fil.and_op is True:
                exclude_ignored_actions = True
            elif (
                isinstance(fil, DBTimestampFilter) and
                fil.and_op is True and
                fil.timestamp_field is None
            ):
                ts_conds, ts_bindings = fil.prepare()
                for cond, bound in zip(ts_conds, ts_bindings, strict=True):
                    if cond == 'timestamp >= ?':
                        from_min = bound if from_min is None else max(from_min, bound)
                    elif cond == 'timestamp <= ?':
                        to_max = bound if to_max is None else min(to_max, bound)
                    elif cond == 'timestamp < ?':
                        inclusive_bound = bound - 1
                        to_max = (
                            inclusive_bound
                            if to_max is None else min(to_max, inclusive_bound)
                        )
                    else:
                        return None
            else:
                conds, _ = fil.prepare()
                if len(conds) != 0:
                    return None

        return (
            exclude_ignored,
            exclude_untracked_withdrawals,
            exclude_ignored_actions,
            from_min,
            to_max,
        )

    def _get_history_events_timestamp_bounds(
            self,
            cursor: DBCursor,
    ) -> tuple[int | None, int | None]:
        """Return ``(MIN(timestamp), MAX(timestamp))`` for history_events via index seeks,
        memoized on the write connection's total_changes counter.
        """
        total_changes = self.db.conn.total_changes
        cache_bypassed = self.db.total_changes_caches_bypassed(cursor)
        if (
            cache_bypassed is False and
            (cache_entry := self.db._history_events_ts_bounds_cache) is not None and
            cache_entry[2] == total_changes
        ):
            return cache_entry[0], cache_entry[1]

        # Separate scalar subqueries let SQLite resolve both bounds via O(log N)
        # index seeks on idx_history_events_timestamp instead of scanning the index.
        min_ts, max_ts = cursor.execute(
            'SELECT '
            '(SELECT MIN(timestamp) FROM history_events), '
            '(SELECT MAX(timestamp) FROM history_events)',
        ).fetchone()
        if (
            cache_bypassed is False and
            self.db.conn.total_changes == total_changes and
            self.db.total_changes_caches_bypassed(cursor) is False
        ):
            self.db._history_events_ts_bounds_cache = (min_ts, max_ts, total_changes)
        return min_ts, max_ts

    def _get_unfiltered_history_events_count(
            self,
            cursor: DBCursor,
            query_filter: HistoryBaseEntryFilterQuery,
            aggregate_by_group_ids: bool,
            prepared_conditions: tuple[list[str], list[str], list[Any]],
    ) -> int | None:
        """Compute and memoize unfiltered history_events counts keyed on total_changes.

        Return None for filters the shortcut cannot handle or when a write could
        make the probes and count see different database states.
        """
        if (flags := self._classify_unfiltered_flags(
            query_filter=query_filter,
            aggregate_by_group_ids=aggregate_by_group_ids,
        )) is None:
            return None

        exclude_ignored, exclude_untracked_wd, exclude_ignored_actions, from_min, to_max = flags
        conn = self.db.conn
        total_changes = conn.total_changes
        if self.db.total_changes_caches_bypassed(cursor):
            return None

        if from_min is not None or to_max is not None:
            min_ts, max_ts = self._get_history_events_timestamp_bounds(cursor=cursor)
            if (
                conn.total_changes != total_changes or
                self.db.total_changes_caches_bypassed(cursor)
            ):
                return None
            if min_ts is None or max_ts is None:
                return 0
            if (
                (from_min is not None and min_ts < from_min) or
                (to_max is not None and max_ts > to_max)
            ):
                return None
        cache_key = (
            aggregate_by_group_ids,
            exclude_ignored,
            exclude_untracked_wd,
            exclude_ignored_actions,
        )
        if (
            (cache_entry := self.db._unfiltered_history_events_count_cache.get(cache_key)) is not None and  # noqa: E501
            cache_entry[1] == total_changes
        ):
            return cache_entry[0]

        has_matched_movement_links = (
            self._has_event_links(
                cursor=cursor,
                link_type=HistoryEventLinkType.ASSET_MOVEMENT_MATCH,
            )
            if aggregate_by_group_ids else False
        )
        eth_wd_entry_type = HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db()
        has_ignored_events = (
            cursor.execute(
                'SELECT 1 FROM history_events WHERE ignored > 0 '
                'UNION ALL SELECT 1 FROM history_events WHERE ignored < 0 LIMIT 1',
            ).fetchone() is not None
            if exclude_ignored else False
        )
        has_eth_withdrawals = (
            cursor.execute(
                'SELECT 1 FROM history_events WHERE entry_type = ? LIMIT 1',
                (eth_wd_entry_type,),
            ).fetchone() is not None
            if exclude_untracked_wd else False
        )
        has_ignored_actions = (
            cursor.execute('SELECT 1 FROM ignored_actions LIMIT 1').fetchone() is not None
            if exclude_ignored_actions else False
        )

        if not (has_ignored_events or has_eth_withdrawals or has_ignored_actions):
            if aggregate_by_group_ids is False:
                count = self.db.get_entries_count(cursor=cursor, entries_table='history_events')
            elif has_matched_movement_links:
                exclusion_sql, exclusion_bindings = _build_matched_movement_exclusion(
                    filter_query=query_filter,
                    prepared_conditions=([], [], []),
                )
                count = cursor.execute(
                    'SELECT COUNT(*) FROM ('
                    f'SELECT group_identifier FROM history_events WHERE ({exclusion_sql}) '
                    'GROUP BY group_identifier)',
                    exclusion_bindings,
                ).fetchone()[0]
            else:
                count = self.db.get_entries_count(
                    cursor=cursor,
                    entries_table='history_events',
                    group_by='group_identifier',
                )
        elif aggregate_by_group_ids is False and has_ignored_actions is False:
            total_rows = self.db.get_entries_count(cursor=cursor, entries_table='history_events')
            excluded_subqueries: list[str] = []
            excluded_bindings: list[Any] = []
            if has_ignored_events:
                excluded_subqueries.extend((
                    'SELECT identifier FROM history_events WHERE ignored > 0',
                    'SELECT identifier FROM history_events WHERE ignored < 0',
                ))
            if has_eth_withdrawals:
                excluded_subqueries.append(
                    'SELECT identifier FROM history_events '
                    'WHERE entry_type = ? AND NOT EXISTS ('
                    'SELECT 1 FROM blockchain_accounts '
                    'WHERE blockchain = ? AND account = history_events.location_label)',
                )
                excluded_bindings.extend((
                    eth_wd_entry_type,
                    SupportedBlockchain.ETHEREUM.value,
                ))
            excluded_rows = cursor.execute(
                f'SELECT COUNT(*) FROM ({" UNION ".join(excluded_subqueries)})',
                excluded_bindings,
            ).fetchone()[0]
            count = total_rows - excluded_rows
        else:
            where_parts: list[str] = []
            count_bindings: list[Any] = []
            if has_ignored_events:
                where_parts.append('+ignored=?')
                count_bindings.append(0)
            if has_eth_withdrawals:
                where_parts.append(
                    '(entry_type!=? OR location_label IN '
                    '(SELECT account FROM blockchain_accounts WHERE blockchain=?))',
                )
                count_bindings.extend((eth_wd_entry_type, SupportedBlockchain.ETHEREUM.value))
            if has_ignored_actions:
                where_parts.append(
                    'NOT EXISTS (SELECT 1 FROM ignored_actions '
                    'WHERE ignored_actions.identifier = group_identifier)',
                )
            if aggregate_by_group_ids:
                if has_matched_movement_links:
                    exclusion_sql, exclusion_bindings = _build_matched_movement_exclusion(
                        filter_query=query_filter,
                        prepared_conditions=prepared_conditions,
                    )
                    where_parts.append(f'({exclusion_sql})')
                    count_bindings.extend(exclusion_bindings)
                # Use +group_identifier so SQLite does a sequential table scan + temp B-tree
                # instead of random rowid lookups through sqlite_autoindex_history_events_1.
                count = cursor.execute(
                    'SELECT COUNT(*) FROM ('
                    f'SELECT 1 FROM history_events WHERE {" AND ".join(where_parts)} '
                    'GROUP BY +group_identifier)',
                    count_bindings,
                ).fetchone()[0]
            else:
                count = cursor.execute(
                    f'SELECT COUNT(*) FROM history_events WHERE {" AND ".join(where_parts)}',
                    count_bindings,
                ).fetchone()[0]

        if (
            conn.total_changes != total_changes or
            self.db.total_changes_caches_bypassed(cursor)
        ):
            return None
        self.db._unfiltered_history_events_count_cache[cache_key] = (count, total_changes)
        return count

    def _query_history_events_count(
            self,
            cursor: DBCursor,
            query_filter: HistoryBaseEntryFilterQuery,
            aggregate_by_group_ids: bool,
            entries_limit: int | None,
            prepared_conditions: tuple[list[str], list[str], list[Any]],
    ) -> int:
        """Count events using the exact query, rechecking links after grouped counts.

        The links probe and count are separate statements. If the first matched
        movement link commits between them, rerun with the exclusion so both sides
        of the pair are not counted as separate groups.
        """
        def count_events(has_matched_movement_links: bool) -> int:
            query, bindings = self._create_history_events_count_query(
                filter_query=query_filter,
                aggregate_by_group_ids=aggregate_by_group_ids,
                entries_limit=entries_limit,
                prepared_conditions=prepared_conditions,
                has_matched_movement_links=has_matched_movement_links,
            )
            return cursor.execute(f'SELECT COUNT(*) FROM ({query})', bindings).fetchone()[0]

        if aggregate_by_group_ids is False:
            return count_events(has_matched_movement_links=False)

        has_links = partial(
            self._has_event_links,
            cursor=cursor,
            link_type=HistoryEventLinkType.ASSET_MOVEMENT_MATCH,
        )
        if has_links():
            return count_events(has_matched_movement_links=True)

        count = count_events(has_matched_movement_links=False)
        if has_links():
            return count_events(has_matched_movement_links=True)

        return count

    def get_history_events_count(
            self,
            cursor: DBCursor,
            query_filter: HistoryBaseEntryFilterQuery,
            aggregate_by_group_ids: bool = False,
            entries_limit: int | None = None,
            need_count_without_limit: bool = True,
    ) -> tuple[int, int]:
        """
        Returns how many events matching the filter but ignoring pagination are in the DB.
        We return two integers. The first one being the number of events returned and the second
        the number of events if any limit is applied, otherwise the second value matches
        the first.
        """
        prepared_conditions = query_filter.prepare_conditions(
            without_ignored_asset_filter=aggregate_by_group_ids,
        )
        if need_count_without_limit:
            unfiltered_count = self._get_unfiltered_history_events_count(
                cursor=cursor,
                query_filter=query_filter,
                aggregate_by_group_ids=aggregate_by_group_ids,
                prepared_conditions=prepared_conditions,
            )
            if unfiltered_count is not None:
                count_without_limit = unfiltered_count
            else:
                count_without_limit = self._query_history_events_count(
                    cursor=cursor,
                    query_filter=query_filter,
                    aggregate_by_group_ids=aggregate_by_group_ids,
                    entries_limit=None,
                    prepared_conditions=prepared_conditions,
                )

            if entries_limit is None:
                return count_without_limit, count_without_limit
        else:
            count_without_limit = 0
            if entries_limit is None:
                unfiltered_count = self._get_unfiltered_history_events_count(
                    cursor=cursor,
                    query_filter=query_filter,
                    aggregate_by_group_ids=aggregate_by_group_ids,
                    prepared_conditions=prepared_conditions,
                )
                if unfiltered_count is not None:
                    return count_without_limit, unfiltered_count

        # Otherwise, get the limited count
        count_with_limit = self._query_history_events_count(
            cursor=cursor,
            query_filter=query_filter,
            aggregate_by_group_ids=aggregate_by_group_ids,
            entries_limit=entries_limit,
            prepared_conditions=prepared_conditions,
        )

        # If we're grouping by event IDs and got 0 results but should have some,
        # fall back to using the minimum of limit and total
        if aggregate_by_group_ids and count_with_limit == 0 and entries_limit is not None and entries_limit > 0:  # noqa: E501
            count_with_limit = min(entries_limit, count_without_limit)

        return count_without_limit, count_with_limit

    def get_amount_stats(
            self,
            cursor: DBCursor,
            query_filters: str,
            bindings: list[Any],
    ) -> list[tuple[str, FVal]]:
        """Returns the sum of the amounts received by asset"""
        query = (
            'SELECT asset, SUM(CAST(amount AS REAL))'
            f'FROM history_events {query_filters} GROUP BY asset;'
        )
        cursor.execute(query, bindings)
        assets_amounts = []
        for row in cursor:
            try:
                asset = row[0]  # existence is guaranteed due the foreign key relation
                amount = deserialize_fval(
                    value=row[1],
                    name='total amount in history events stats',
                    location='get_amount_stats',
                )
                assets_amounts.append((asset, amount))
            except DeserializationError as e:
                log.debug(f'Failed to deserialize amount {row[1]}. {e!s}')
        return assets_amounts

    def get_amount_and_value_stats(
            self,
            cursor: DBCursor,
            query_filters: str,
            bindings: list[Any],
            counterparty: str,
    ) -> tuple[list[tuple[str, FVal, FVal]], FVal]:
        """Returns the sum of the amounts received by asset and the sum of value in main currency
        at the time of the events and the total value of all the assets queried in main currency.
        """
        total_events = cursor.execute(
            f'SELECT COUNT(*) FROM history_events {query_filters}',
            bindings,
        ).fetchone()[0]

        assets_amounts: dict[str, FVal] = defaultdict(FVal)
        assets_value: dict[str, FVal] = defaultdict(FVal)
        total_value: FVal = ZERO
        query_location: str = 'get_amount_stats'
        log.debug(f'Will process {counterparty} stats for {total_events} events')
        send_ws_every_events = self.db.msg_aggregator.how_many_events_per_ws(total_events)
        for idx, row in enumerate(cursor.execute(
            f'SELECT asset, amount, timestamp FROM history_events {query_filters};',
            bindings,
        )):
            if idx % send_ws_every_events == 0:
                self.db.msg_aggregator.add_message(
                    message_type=WSMessageType.PROGRESS_UPDATES,
                    data={
                        'total': total_events,
                        'processed': idx,
                        'subtype': str(ProgressUpdateSubType.STATS_PRICE_QUERY),
                        'counterparty': counterparty,
                    },
                )

            try:
                asset = row[0]  # existence is guaranteed due the foreign key relation
                amount = deserialize_fval(
                    value=row[1],
                    name='total amount in history events stats',
                    location=query_location,
                )
                price = query_price_or_use_default(
                    asset=Asset(asset),
                    time=ts_ms_to_sec(row[2]),
                    default_value=ZERO,
                    location=query_location,
                )
                assets_amounts[asset] += amount
                assets_value[asset] += (value := amount * price)
                total_value += value
            except DeserializationError as e:
                log.debug(f'Failed to deserialize amount {row[1]}. {e!s}')

        # send final message
        self.db.msg_aggregator.add_message(
            message_type=WSMessageType.PROGRESS_UPDATES,
            data={
                'total': total_events,
                'processed': total_events,
                'subtype': str(ProgressUpdateSubType.STATS_PRICE_QUERY),
                'counterparty': counterparty,
            },
        )
        final_amounts = []
        for asset, amount in assets_amounts.items():
            final_amounts.append((asset, amount, assets_value[asset]))

        return final_amounts, total_value

    def get_hidden_event_ids(
            self,
            cursor: DBCursor,
            entry_identifiers: Sequence[int] | None = None,
    ) -> set[int]:
        """Returns the event identifiers that should be hidden in the UI

        These are, at the moment, special cases where due to grouping different event
        types with similar info they all appear together but the UI should just show one.

        If entry_identifiers is given the search is scoped to those events (e.g. a single
        page) instead of the whole DB; otherwise every hidden event in the DB is returned.

        Returned as a set since the only use is per-event membership testing during
        serialization (see HistoryBaseEntry.serialize_for_api). A list there is an O(N*M)
        scan (N events serialized x M hidden ids); a set makes it O(N).
        """
        # Only 1 type of hidden event for now: the sequence_index=1 eth staking event of a
        # staking group with more than 2 events. The COUNT subquery is over the whole group
        # (correct regardless of scoping) since group membership does not depend on the page.
        base_query = (
            'SELECT E.identifier FROM history_events E JOIN eth_staking_events_info S '
            'ON E.identifier=S.identifier WHERE {extra}E.sequence_index=1 '
            'AND (SELECT COUNT(*) FROM history_events E2 WHERE '
            'E2.group_identifier=E.group_identifier) > 2'
        )
        if entry_identifiers is None:
            return {x[0] for x in cursor.execute(base_query.format(extra=''))}

        hidden: set[int] = set()
        for chunk, placeholders in get_query_chunks(entry_identifiers):
            hidden.update(x[0] for x in cursor.execute(
                base_query.format(extra=f'E.identifier IN ({placeholders}) AND '),
                tuple(chunk),
            ))

        return hidden

    def edit_event_extra_data(
            self,
            write_cursor: DBCursor,
            event: HistoryBaseEntry,
            extra_data: Mapping[str, Any],
    ) -> None:
        """Edit an event's extra data in the DB and save it. Does not turn it into
        a customized event. This is meant to be used programmatically.

        The given event should be one pulled from the DB, which means the identifier
        field should be populated.
        """
        assert event.identifier is not None, 'event should have identifier populated'
        write_cursor.execute(
            'UPDATE history_events SET extra_data=? WHERE identifier=?',
            (json.dumps(extra_data), event.identifier),
        )
        if isinstance(event, EvmEvent) and event.counterparty == CPT_SUPERFLUID:
            self._mark_events_modified(write_cursor, event.timestamp)
        event.extra_data = extra_data

    def query_wrap_stats(self, from_ts: Timestamp, to_ts: Timestamp) -> dict[str, Any]:
        """Query simple statistics about the user to show them as a wrap for the year
        This logic is temporary and will be removed.
        """
        from_ts_ms, to_ts_ms = ts_sec_to_ms(from_ts), ts_sec_to_ms(to_ts)
        with self.db.conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT SUM(CAST(amount AS FLOAT)) FROM history_events JOIN chain_events_info '
                'ON history_events.identifier=chain_events_info.identifier WHERE '
                "asset='ETH' AND type='spend' and subtype='fee' AND counterparty='gas' AND "
                'timestamp >= ? AND timestamp <= ?',
                (from_ts_ms, to_ts_ms),
            )
            if (amount := cursor.fetchone()[0]) is not None:
                eth_on_gas = str(amount)
            else:
                eth_on_gas = '0'

            skip_spam_assets = "history_events.asset NOT IN (SELECT value FROM multisettings WHERE name = 'ignored_asset')"  # noqa: E501
            cursor.execute(
                'SELECT location_label, SUM(CAST(amount AS FLOAT)) FROM history_events JOIN chain_events_info '  # noqa: E501
                'ON history_events.identifier=chain_events_info.identifier WHERE '
                "asset='ETH' AND type='spend' and subtype='fee' AND counterparty='gas' AND "
                'timestamp >= ? AND timestamp <= ? GROUP BY location_label',
                (from_ts_ms, to_ts_ms),
            )
            eth_on_gas_per_address = {row[0]: str(row[1]) for row in cursor}
            cursor.execute(
                'SELECT chain_id, COUNT(DISTINCT group_identifier) as tx_count FROM chain_events_info '  # noqa: E501
                'JOIN history_events ON chain_events_info.identifier = history_events.identifier '
                'JOIN evm_transactions ON evm_transactions.tx_hash = chain_events_info.tx_ref '
                'WHERE history_events.timestamp >= ? AND history_events.timestamp <= ? AND '
                f'{skip_spam_assets} GROUP BY chain_id',
                (from_ts_ms, to_ts_ms),
            )
            transactions_per_chain: dict[str, int] = {}
            for row in cursor:
                chain = ChainID.deserialize_from_db(row[0]).to_blockchain()
                transactions_per_chain[chain.name] = row[1]

            cursor.execute(
                'SELECT COUNT(DISTINCT history_events.group_identifier) FROM chain_events_info '
                'JOIN history_events ON chain_events_info.identifier = history_events.identifier '
                'WHERE history_events.location = ? AND history_events.timestamp >= ? AND history_events.timestamp <= ? '  # noqa: E501
                f'AND {skip_spam_assets}',
                (LOCATION_SOLANA, from_ts_ms, to_ts_ms),
            )
            if solana_count := cursor.fetchone()[0]:
                transactions_per_chain[SupportedBlockchain.SOLANA.name] = solana_count

            cursor.execute(
                'SELECT location, COUNT(DISTINCT group_identifier) FROM history_events '
                'WHERE location IN (?, ?) AND timestamp >= ? AND timestamp <= ? '
                f'AND {skip_spam_assets} GROUP BY location',
                (
                    LOCATION_BITCOIN,
                    LOCATION_BITCOIN_CASH,
                    from_ts_ms,
                    to_ts_ms,
                ),
            )
            for row in cursor:
                chain = location_to_chain(row[0])  # only blockchain locations are queried here
                transactions_per_chain[chain.name] = row[1]

            cursor.execute(
                f'SELECT location, COUNT(DISTINCT group_identifier) AS unique_events FROM history_events '  # noqa: E501
                f'WHERE location IN ({",".join("?" * len(possible_trades_locations := ALL_SUPPORTED_EXCHANGES + (LOCATION_EXTERNAL,)))}) AND timestamp BETWEEN ? AND ? GROUP BY location',  # noqa: E501
                (*list(possible_trades_locations), from_ts_ms, to_ts_ms),
            )
            trades_by_exchange = {str(LocationIdentifier(row[0])): row[1] for row in cursor}
            cursor.execute(
                """
                SELECT transaction_symbol, transaction_amount FROM gnosispay_data
                WHERE timestamp >= ? AND timestamp <= ?
                GROUP BY transaction_symbol
                ORDER BY MAX(
                    CASE
                        WHEN transaction_symbol = 'EUR' THEN CAST(transaction_amount AS FLOAT)
                        ELSE CAST(billing_amount AS FLOAT)
                    END
                ) DESC
                """,
                (from_ts, to_ts),
            )
            gnosis_max_payments_by_currency = [
                {'symbol': symbol, 'amount': str(amount)}
                for symbol, amount in cursor
            ]

            placeholders = ','.join('?' * len(CHAINS_WITH_TRANSACTIONS))
            bindings = tuple(location_from_chain(blockchain) for blockchain in CHAINS_WITH_TRANSACTIONS)  # noqa: E501
            cursor.execute(
                "SELECT unixepoch(date(datetime(timestamp/1000, 'unixepoch'), 'localtime'), 'utc'), COUNT(DISTINCT group_identifier) as tx_count "  # noqa: E501
                f'FROM history_events WHERE location IN ({placeholders}) '
                'AND timestamp >= ? AND timestamp <= ? AND asset NOT IN '
                "(SELECT value FROM multisettings WHERE name = 'ignored_asset') "
                "GROUP BY date(datetime(timestamp/1000, 'unixepoch'), 'localtime') ORDER BY "
                'tx_count DESC LIMIT 10',
                (*bindings, from_ts_ms, to_ts_ms),
            )
            top_days_by_number_of_transactions = [{
                'timestamp': row[0],
                'amount': str(row[1]),
            } for row in cursor]

            cursor.execute(
                'SELECT counterparty, COUNT(DISTINCT tx_ref) AS unique_transaction_count '
                'FROM chain_events_info JOIN history_events ON '
                'chain_events_info.identifier = history_events.identifier '
                "WHERE counterparty IS NOT NULL AND counterparty != 'gas' "
                'AND timestamp BETWEEN ? AND ? '
                'GROUP BY counterparty ORDER BY unique_transaction_count DESC',
                (from_ts_ms, to_ts_ms),
            )
            transactions_per_protocol = [
                {'protocol': row[0], 'transactions': row[1]}
                for row in cursor
            ]

        return {
            'eth_on_gas': eth_on_gas,
            'eth_on_gas_per_address': eth_on_gas_per_address,
            'transactions_per_chain': transactions_per_chain,
            'trades_by_exchange': trades_by_exchange,
            'gnosis_max_payments_by_currency': gnosis_max_payments_by_currency,
            'top_days_by_number_of_transactions': top_days_by_number_of_transactions,
            'transactions_per_protocol': transactions_per_protocol,
        }

    def _has_event_links(
            self,
            cursor: DBCursor,
            link_type: HistoryEventLinkType,
    ) -> bool:
        """Return whether history_event_links has any rows for ``link_type``.

        Memoized on the write connection's total_changes counter using the same
        invalidation protocol as DBHandler.get_entries_count.
        """
        total_changes = self.db.conn.total_changes
        cache_bypassed = self.db.total_changes_caches_bypassed(cursor)
        if (
            cache_bypassed is False and
            (cache_entry := self.db._history_event_links_exist_cache.get(link_type)) is not None and  # noqa: E501
            cache_entry[1] == total_changes
        ):
            return cache_entry[0]

        has_links = cursor.execute(
            'SELECT 1 FROM history_event_links WHERE link_type = ? LIMIT 1',
            (link_type.serialize_for_db(),),
        ).fetchone() is not None
        if (
            cache_bypassed is False and
            self.db.conn.total_changes == total_changes and
            self.db.total_changes_caches_bypassed(cursor) is False
        ):
            self.db._history_event_links_exist_cache[link_type] = (has_links, total_changes)
        return has_links

    def get_matched_joined_group_reduction(self, cursor: DBCursor) -> int:
        """Return how many group_identifiers are merged into joined matched groups across the DB.

        Subtracting this from the raw distinct group count gives the page- and filter-independent
        number of logical aggregated groups in history_events. Memoized on the write connection's
        total_changes counter (same invalidation protocol as DBHandler.get_entries_count).
        """
        total_changes = self.db.conn.total_changes
        cache_bypassed = self.db.total_changes_caches_bypassed(cursor)
        if (
            cache_bypassed is False and
            (cache_entry := self.db._matched_group_reduction_cache) is not None and
            cache_entry[1] == total_changes
        ):
            return cache_entry[0]

        parent: dict[str, str] = {}

        def find(group_id: str) -> str:
            root = group_id
            while (next_parent := parent.get(root, root)) != root:
                root = next_parent
            while (next_parent := parent.get(group_id, group_id)) != root:
                parent[group_id] = root
                group_id = next_parent
            return root

        merged_groups = 0
        for left_group, right_group in cursor.execute(
            'SELECT he_left.group_identifier, he_right.group_identifier '
            'FROM history_event_links hel '
            'JOIN history_events he_left ON he_left.identifier = hel.left_event_id '
            'JOIN history_events he_right ON he_right.identifier = hel.right_event_id '
            'WHERE hel.link_type IN (?, ?) '
            'AND he_left.group_identifier != he_right.group_identifier',
            (
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
                HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),
            ),
        ):
            left_root, right_root = find(left_group), find(right_group)
            if left_root != right_root:
                parent[right_root] = left_root
                merged_groups += 1

        if (
            cache_bypassed is False and
            self.db.conn.total_changes == total_changes and
            self.db.total_changes_caches_bypassed(cursor) is False
        ):
            self.db._matched_group_reduction_cache = (merged_groups, total_changes)

        return merged_groups

    def process_matched_asset_movements(
            self,
            cursor: DBCursor,
            aggregate_by_group_ids: bool,
            events_result: list[tuple[int, HistoryBaseEntry]] | list[HistoryBaseEntry],
            entries_found: int,
            entries_with_limit: int,
            ignored_group_identifiers: set[str],
            link_type: HistoryEventLinkType = HistoryEventLinkType.ASSET_MOVEMENT_MATCH,
    ) -> tuple[
        list[tuple[int, HistoryBaseEntry]] | list[HistoryBaseEntry],
        dict[str, str],
        int,
        int,
        set[str],
        dict[int, int],
    ]:
        """Process the events_result joining asset movements with the group of their matched event.

        Handles two cases:
        - aggregate_by_group_ids is True: Only one entry for each movement & matched event pair
         is included, with its grouped_events_num incremented to account for the other events
         that will be included in that group. This entry will be given the group_identifier of the
         matched event when the events are serialized (references the joined_group_ids dict).
        - aggregate_by_group_ids is False: If a matched event group_identifier is included in the
         result, the corresponding asset movement events are added to the result.

        Returns a tuple containing the processed events, joined group ids dict, entries found,
        entries with limit, group identifiers with ignored assets, and a mapping of each linked
        event id to its link pair anchor (the left event id) so that display grouping can tell
        apart several matched pairs joined into the same group.
        """
        joined_group_ids: dict[str, str] = {}
        event_to_pair: dict[int, int] = {}
        if (
            len(events_result) == 0 or
            self._has_event_links(cursor=cursor, link_type=link_type) is False
        ):
            return (
                events_result,
                joined_group_ids,
                entries_found,
                entries_with_limit,
                ignored_group_identifiers,
                event_to_pair,
            )

        if aggregate_by_group_ids:
            events_list = [event for _, event in cast('list[tuple[int, HistoryBaseEntry]]', events_result)]  # noqa: E501
        else:
            events_list = cast('list[HistoryBaseEntry]', events_result)

        result_group_ids = {event.group_identifier for event in events_list}
        group_ids_to_count: set[str] = set()
        # a set since the same link can be found from several chunks
        matched_rows: set[tuple[int, int, str, str, int]] = set()
        link_value = link_type.serialize_for_db()
        for chunk, placeholders in get_query_chunks(
            list(result_group_ids),
            chunk_size=SQL_VARIABLE_CHUNK_SIZE - 3,
        ):
            # Traverse each group once in either direction. A batch can have hundreds
            # of linked movements, all sharing a single transaction.
            for row in cursor.execute(
                'WITH RECURSIVE linked(group_identifier) AS ('
                    'SELECT group_identifier FROM history_events '
                    f'WHERE group_identifier IN ({placeholders}) '
                    'UNION '
                    'SELECT t.group_identifier FROM linked '
                    'CROSS JOIN history_events m USING (group_identifier) '
                    'CROSS JOIN history_event_links l ON l.left_event_id = m.identifier '
                    'JOIN history_events t ON t.identifier = l.right_event_id '
                    'WHERE l.link_type = ? '
                    'UNION '
                    'SELECT m.group_identifier FROM linked '
                    'CROSS JOIN history_events t USING (group_identifier) '
                    'CROSS JOIN history_event_links l ON l.right_event_id = t.identifier '
                    'JOIN history_events m ON m.identifier = l.left_event_id '
                    'WHERE l.link_type = ?'
                ') SELECT l.left_event_id, l.right_event_id, m.group_identifier, '
                't.group_identifier, m.entry_type, t.entry_type, m.timestamp '
                'FROM linked CROSS JOIN history_events m USING (group_identifier) '
                'CROSS JOIN history_event_links l ON l.left_event_id = m.identifier '
                'JOIN history_events t ON t.identifier = l.right_event_id '
                'WHERE l.link_type = ?',
                (*chunk, link_value, link_value, link_value),
            ):
                movement_id, match_id, movement_group, match_group, move_type, match_type, ts = row
                if (
                    link_type == HistoryEventLinkType.ASSET_MOVEMENT_MATCH and
                    move_type == match_type
                ):
                    # Exchange pairs are stored in both directions. Use the same side as
                    # pagination and anchor any additional legs to that side too.
                    if movement_id > match_id:
                        continue
                    event_to_pair[match_id] = movement_id

                matched_rows.add((movement_id, match_id, movement_group, match_group, ts))
                group_ids_to_count.add(movement_group)
                group_ids_to_count.add(match_group)

        if len(matched_rows) == 0:
            return (
                events_result,
                joined_group_ids,
                entries_found,
                entries_with_limit,
                ignored_group_identifiers,
                event_to_pair,
            )

        group_counts: dict[str, int] = {}
        for chunk, placeholders in get_query_chunks(list(group_ids_to_count)):
            for row in cursor.execute(
                f'SELECT group_identifier, COUNT(*) FROM history_events '
                f'WHERE group_identifier IN ({placeholders}) GROUP BY group_identifier',
                tuple(chunk),
            ):
                group_counts[row[0]] = row[1]

        joined_members: dict[str, list[str]] = {}  # joined group id -> its group ids
        header_order: dict[str, int] = {}
        for movement_id, match_id, movement_group_identifier, match_group_identifier, _ in sorted(
            matched_rows,
            # Match the latest movement and smaller ID tie-breaker used for pagination.
            key=lambda row: (-row[4], row[0], row[1]),
        ):
            event_to_pair[match_id] = event_to_pair.setdefault(movement_id, movement_id)
            # Merge the two sets under the highest priority movement from either
            # set. A later row can link two sets whose headers were already chosen.
            move_header = joined_group_ids.get(movement_group_identifier)
            match_header = joined_group_ids.get(match_group_identifier)
            if move_header is not None and match_header is not None:
                canonical_group_identifier = min(
                    move_header, match_header, key=header_order.__getitem__,
                )
            elif move_header is not None:
                canonical_group_identifier = move_header
            elif match_header is not None:
                canonical_group_identifier = match_header
            else:
                canonical_group_identifier = movement_group_identifier
                header_order[canonical_group_identifier] = len(header_order)
            for group_identifier in (movement_group_identifier, match_group_identifier):
                if (joined_id := joined_group_ids.get(group_identifier)) is None:
                    joined_group_ids[group_identifier] = canonical_group_identifier
                    joined_members.setdefault(canonical_group_identifier, []).append(group_identifier)  # noqa: E501
                elif joined_id != canonical_group_identifier:  # merge the two joined groups
                    for member in joined_members.pop(joined_id):
                        joined_group_ids[member] = canonical_group_identifier
                        joined_members[canonical_group_identifier].append(member)

        processed_events_result: list[tuple[int, HistoryBaseEntry]] | list[HistoryBaseEntry] = []
        if aggregate_by_group_ids:
            # Aggregating by group. Only the first event of each joined group is kept, with
            # grouped_events_num covering the events of all its groups.
            emitted_joined_ids: set[str] = set()
            events_to_replace, processed_result_idx = {}, 0
            movement_events_in_result = {}
            for grouped_events_num, event in cast('list[tuple[int, HistoryBaseEntry]]', events_result):  # noqa: E501
                if (
                    event.entry_type == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT and
                    event.event_subtype != HistoryEventSubType.FEE
                ):
                    movement_events_in_result[event.group_identifier] = event

                events_num = grouped_events_num
                if (movement_group_id := joined_group_ids.get(event.group_identifier)) is not None:
                    if movement_group_id in emitted_joined_ids:  # already processed, so skip.
                        entries_found -= 1
                        entries_with_limit -= 1
                        continue

                    emitted_joined_ids.add(movement_group_id)
                    events_num = sum(
                        group_counts.get(group_identifier, 0)
                        for group_identifier in joined_members[movement_group_id]
                    )
                    if event.entry_type != HistoryBaseEntryType.ASSET_MOVEMENT_EVENT:
                        events_to_replace[movement_group_id] = processed_result_idx

                processed_events_result.append(
                    (events_num, event),   # type: ignore[arg-type]  # will be a list of tuple[int, HistoryBaseEntry]
                )
                processed_result_idx += 1

            # Replace any matched events with their associated movement since frontend requires
            # the movement to be the header event for matched pairs when aggregating by group id.
            missing_movement_group_ids: list[str] = []
            for movement_group_id, idx in events_to_replace.items():
                if (movement_event := movement_events_in_result.get(movement_group_id)) is not None:  # noqa: E501
                    processed_events_result[idx] = (processed_events_result[idx][0], movement_event)  # type: ignore  # will be a list of tuple[int, HistoryBaseEntry]  # noqa: E501
                else:
                    missing_movement_group_ids.append(movement_group_id)

            if len(missing_movement_group_ids) != 0:
                for event in self.get_history_events_internal(
                    cursor=cursor,
                    filter_query=HistoryEventFilterQuery.make(
                        group_identifiers=missing_movement_group_ids,
                        entry_types=IncludeExcludeFilterData([HistoryBaseEntryType.ASSET_MOVEMENT_EVENT]),
                        exclude_subtypes=[HistoryEventSubType.FEE],
                    ),
                ):
                    idx = events_to_replace[event.group_identifier]
                    processed_events_result[idx] = (processed_events_result[idx][0], event)  # type: ignore  # will be a list of tuple[int, HistoryBaseEntry]

        else:  # Not aggregating. Need to include all associated events in the movement groups.
            events_by_group: dict[str, list[HistoryBaseEntry]] = defaultdict(list)
            for event in cast('list[HistoryBaseEntry]', events_result):
                events_by_group[event.group_identifier].append(event)

            # Collect the group ids joined with some of the current events, but that
            # are not already present in the current event list.
            present_joined_ids = {
                joined_group_ids.get(group_identifier) for group_identifier in events_by_group
            }
            needed_group_ids = {
                group_identifier for group_identifier, joined_id in joined_group_ids.items()
                if joined_id in present_joined_ids and group_identifier not in events_by_group
            }

            # Load the actual events for these associated groups
            joined_events_by_group: dict[str, list[HistoryBaseEntry]] = defaultdict(list)
            if len(needed_group_ids) > 0:
                joined_events_result = self._get_history_events_with_ignored_groups(
                    cursor=cursor,
                    filter_query=HistoryEventFilterQuery.make(
                        group_identifiers=list(needed_group_ids),
                    ),
                    entries_limit=None,
                )
                for joined_event in joined_events_result.events:
                    joined_events_by_group[joined_group_ids[joined_event.group_identifier]].append(joined_event)  # type: ignore  # will be a list of HistoryBaseEntry
                ignored_group_identifiers.update(
                    joined_events_result.ignored_group_identifiers,
                )

            # Include the newly loaded events with the first present group of their joined
            # group. Several groups of the same joined group can be present in the page, so
            # pop them to add their events only once.
            for group_identifier, events in events_by_group.items():
                if (group_joined_id := joined_group_ids.get(group_identifier)) is not None:
                    events.extend(joined_events_by_group.pop(group_joined_id, []))

                processed_events_result.extend(sorted(events, key=lambda event: event.timestamp))  # type: ignore  # will be a list of HistoryBaseEntry

        return (
            processed_events_result,
            joined_group_ids,
            entries_found,
            entries_with_limit,
            ignored_group_identifiers,
            event_to_pair,
        )
