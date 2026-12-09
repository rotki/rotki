import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Self, TypeVar

from eth_utils import is_hex_address

from rotkehlchen.accounting.types import SchemaEventType
from rotkehlchen.api.v1.types import IncludeExcludeFilterData
from rotkehlchen.assets.ignored_assets_handling import IgnoredAssetsHandling
from rotkehlchen.assets.types import AssetFlag, AssetType
from rotkehlchen.chain.ethereum.modules.nft.structures import NftLpHandling
from rotkehlchen.chain.hyperliquid.validation import is_valid_hyperliquid_token_address
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.db.constants import (
    CHAIN_EVENT_FIELDS,
    ETH_STAKING_EVENT_FIELDS,
    HISTORY_BASE_ENTRY_FIELDS,
    HISTORY_MAPPING_KEY_STATE,
    TX_DECODED,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.locations import subtree_query
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import compute_cache_key
from rotkehlchen.history.events.structures.auto_notes import AUTO_NOTES_SQL
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.locations.types import ROOT_LOCATION_IDENTIFIER, LocationScope
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    ADDRESSBOOK_BLOCKCHAIN_GROUP_PREFIX,
    SUPPORTED_CHAIN_IDS,
    BTCAddress,
    BTCTxId,
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    EVMTxHash,
    OptionalBlockchainAddress,
    OptionalChainAddress,
    SolanaAddress,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.types import EvmAccount
    from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
    from rotkehlchen.locations.types import LocationIdentifier


class InvalidFilter(InputError):
    """Raised if an invalid filter combination or ordering attribute has been given.

    Subclasses InputError so the API surfaces it as a 400 wherever filter queries are built.
    """


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


ALL_EVENTS_DATA_JOIN: Final = """FROM history_events
LEFT JOIN chain_events_info ON history_events.identifier=chain_events_info.identifier
LEFT JOIN eth_staking_events_info ON history_events.identifier=eth_staking_events_info.identifier """  # noqa: E501
EVENTS_WITH_COUNTERPARTY_JOIN: Final = 'FROM history_events INNER JOIN chain_events_info ON history_events.identifier=chain_events_info.identifier '  # noqa: E501
# Without table statistics sqlite sees every single column index as equally selective and
# would search history_events by a low cardinality column like entry_type. CROSS JOIN pins
# chain_events_info as the outer loop so that idx_chain_events_info_counterparty is used.
EVENTS_BY_COUNTERPARTY_JOIN: Final = 'FROM chain_events_info CROSS JOIN history_events ON history_events.identifier=chain_events_info.identifier '  # noqa: E501
ETH_STAKING_EVENT_JOIN: Final = 'FROM history_events INNER JOIN eth_staking_events_info ON history_events.identifier=eth_staking_events_info.identifier '  # noqa: E501
ETH_DEPOSIT_EVENT_JOIN = ALL_EVENTS_DATA_JOIN


T = TypeVar('T')
V = TypeVar('V')

# A column ordering attribute always names a single (optionally table-qualified) column, so it
# can only contain identifier characters. Anything else is rejected since a column name is
# spliced directly into the ORDER BY clause and can't be passed as a bound parameter.
ORDER_BY_COLUMN_RE: Final = re.compile(r'[A-Za-z_][A-Za-z0-9_.]*')


def is_valid_order_by_attribute(attribute: str) -> bool:
    """Check that an ORDER BY attribute is shaped like a plain column name.

    Non-string input (e.g. a None entry produced from an empty string) is treated as invalid.
    """
    return isinstance(attribute, str) and ORDER_BY_COLUMN_RE.fullmatch(attribute) is not None


@dataclass(frozen=True)
class TimestampProximityOrder:
    """Order rows by how close their timestamp is to a fixed anchor timestamp.

    The anchor is a typed numeric value emitted as a bound query parameter, never spliced into
    the SQL, so this can only ever express the proximity ordering and not arbitrary SQL. Use it
    instead of a hand-built ``ABS(timestamp - ...)`` string.
    """
    anchor: TimestampMS
    ascending: bool = True


@dataclass(frozen=True)
class LevenshteinOrder:
    """Order rows by the Levenshtein distance of their name/symbol to a search term.

    The term is emitted as bound query parameters, never spliced into the SQL, so this can only
    ever express the fuzzy ordering and not arbitrary SQL. Requires the ``levenshtein`` scalar
    function to be registered on the connection (done for the global DB connection in
    rotkehlchen/db/drivers/sqlite.py).
    """
    term: str
    name_field: str = 'name'
    symbol_field: str = 'symbol'
    ascending: bool = True


# A single ordering rule is either a (column_name, ascending) pair - validated as a plain column
# name - or a typed proximity/levenshtein ordering. No other shape can reach the ORDER BY clause.
OrderByRule = tuple[str, bool] | TimestampProximityOrder | LevenshteinOrder


class DBFilterOrder(NamedTuple):
    rules: Sequence[OrderByRule]
    case_sensitive: bool

    def prepare(self) -> tuple[str, list[Any]]:
        querystr = 'ORDER BY '
        bindings: list[Any] = []
        for idx, rule in enumerate(self.rules):
            if idx != 0:
                querystr += ','

            if isinstance(rule, TimestampProximityOrder):
                querystr += f"ABS(timestamp - ?) {'ASC' if rule.ascending else 'DESC'}"
                bindings.append(rule.anchor)
                continue

            if isinstance(rule, LevenshteinOrder):
                if not (
                    is_valid_order_by_attribute(rule.name_field) and
                    is_valid_order_by_attribute(rule.symbol_field)
                ):
                    raise InvalidFilter(f'Invalid levenshtein order fields {rule.name_field}, {rule.symbol_field}')  # noqa: E501
                querystr += (
                    'MIN('
                    f"levenshtein(?, lower(COALESCE({rule.name_field}, ''))), "
                    f"levenshtein(?, lower(COALESCE({rule.symbol_field}, '')))"
                    f") {'ASC' if rule.ascending else 'DESC'}"
                )
                bindings.extend((rule.term, rule.term))
                continue

            attribute, ascending = rule
            if not is_valid_order_by_attribute(attribute):
                raise InvalidFilter(f'Unsupported sort attribute {attribute}')
            if attribute in {'amount', 'fee', 'rate', 'last_price', 'last_price_asset', 'manual_price', 'pnl_taxable', 'pnl_free'}:  # noqa: E501
                order_by = f'CAST({attribute} AS REAL)'
            else:
                order_by = attribute

            if self.case_sensitive is False:
                querystr += f"{order_by} COLLATE NOCASE {'ASC' if ascending else 'DESC'}"
            else:
                querystr += f"{order_by} {'ASC' if ascending else 'DESC'}"

        return querystr, bindings


class DBFilterPagination(NamedTuple):
    limit: int | None
    offset: int | None

    def prepare(self) -> str:
        return f'LIMIT {self.limit or -1}' + (f' OFFSET {self.offset}' if self.offset else '')


class DBFilterGroupBy(NamedTuple):
    field_name: str

    def prepare(self) -> str:
        return f'GROUP BY {self.field_name}'


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBFilter:
    and_op: bool

    def prepare(self) -> tuple[list[str], Collection[Any]]:
        raise NotImplementedError('prepare should be implemented by subclasses')


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBNestedFilter(DBFilter):
    """Filter that allows combination of multiple subfilters with different operands."""
    filters: list[DBFilter]

    def prepare(self) -> tuple[list[str], list[Any]]:
        filterstrings = []
        bindings: list[Any] = []
        for single_filter in self.filters:
            filters, single_bindings = single_filter.prepare()
            if len(filters) == 0:
                continue

            operator = ' AND ' if single_filter.and_op else ' OR '
            filterstrings.append(f'{operator.join(filters)}')
            bindings.extend(single_bindings)

        operator = ' AND ' if self.and_op else ' OR '
        return [f'({operator.join(filterstrings)})'], bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBTimestampFilter(DBFilter):
    from_ts: Timestamp | None = None
    to_ts: Timestamp | None = None
    scaling_factor: FVal | None = None
    timestamp_field: str | None = None
    inclusive_end_second: bool = False

    def prepare(self) -> tuple[list[str], list[Any]]:
        filters = []
        bindings = []
        timestamp_field = 'timestamp'
        if self.timestamp_field is not None:
            timestamp_field = self.timestamp_field
        if self.from_ts is not None:
            filters.append(f'{timestamp_field} >= ?')
            from_ts = self.from_ts
            if self.scaling_factor is not None:
                from_ts = Timestamp((from_ts * self.scaling_factor).to_int(exact=False))
            bindings.append(from_ts)
        if self.to_ts is not None:
            if self.scaling_factor is not None and self.inclusive_end_second:
                # Second-precision upper bounds are inclusive of the entire second
                # [to_ts * scale, (to_ts + 1) * scale) so sub-second timestamps like
                # 23:59:59.500 are not dropped between adjacent PnL periods.
                filters.append(f'{timestamp_field} < ?')
                to_ts = Timestamp(((self.to_ts + 1) * self.scaling_factor).to_int(exact=False))
            else:
                filters.append(f'{timestamp_field} <= ?')
                to_ts = self.to_ts
                if self.scaling_factor is not None:
                    to_ts = Timestamp((to_ts * self.scaling_factor).to_int(exact=False))
            bindings.append(to_ts)

        return filters, bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBAmountRangeFilter(DBFilter):
    """Filter a TEXT amount column by a numeric range, casting it to REAL.

    The cast loses precision beyond float range, which is acceptable for searching.
    """
    column: str = 'amount'
    min_amount: FVal | None = None
    max_amount: FVal | None = None

    def prepare(self) -> tuple[list[str], list[Any]]:
        filters, bindings = [], []
        if self.min_amount is not None:
            filters.append(f'CAST({self.column} AS REAL) >= ?')
            bindings.append(float(self.min_amount))
        if self.max_amount is not None:
            filters.append(f'CAST({self.column} AS REAL) <= ?')
            bindings.append(float(self.max_amount))

        return filters, bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBEvmTransactionJoinsFilter(DBFilter):
    """This join finds transactions involving any of the address/chain combos.
    Including internal ones. This uses the mappings we create in the DB at transaction
    addition to signify relevant addresses for a transaction.
    """
    accounts: list[EvmAccount]

    def prepare(self) -> tuple[list[str], list[Any]]:
        query_filters: list[str] = []
        bindings: list[ChecksumEvmAddress | int] = []
        query_filter_str = (
            'INNER JOIN evmtx_address_mappings WHERE '
            'evm_transactions.identifier=evmtx_address_mappings.tx_id AND ('
        )
        individual_queries = []
        for address, _ in self.accounts:  # chain not used here but accessed earlier up the chain
            individual_query = '(evmtx_address_mappings.address = ?'
            bindings.append(address)
            individual_query += ')'

            individual_queries.append(individual_query)

        query_filter_str += ' OR '.join(individual_queries)
        query_filters.append(query_filter_str + ')')

        query = f' {" ".join(query_filters)} '
        return [query], bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBTransactionsPendingDecodingFilter(DBFilter):
    """Find EVM or Solana transactions without a decoded mapping, optionally by EVM chain."""
    mappings_table_name: str
    chain_id: ChainID | None = None

    def prepare(self) -> tuple[list[str], list[Any]]:
        query_filters = [
            (
                f'NOT EXISTS (SELECT 1 FROM {self.mappings_table_name} AS B '
                'WHERE B.tx_id=C.identifier AND B.value=?)'
            ),
        ]
        bindings: list[int] = [TX_DECODED]
        if self.chain_id is not None:
            bindings.append(self.chain_id.serialize_for_db())
            query_filters.append('C.chain_id=?')

        query = ' AND '.join(query_filters)
        return [query], bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBTransactionsExcludedHashesFilter(DBFilter):
    """Leaves out the given transactions of an evm undecoded transactions query, which
    joins the transactions as `C`"""
    tx_hashes: Sequence[EVMTxHash]

    def prepare(self) -> tuple[list[str], list[Any]]:
        if len(self.tx_hashes) == 0:
            return [], []

        return [f"C.tx_hash NOT IN ({','.join('?' * len(self.tx_hashes))})"], list(self.tx_hashes)


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBEvmTransactionHashFilter(DBFilter):
    tx_hash: EVMTxHash | None = None

    def prepare(self) -> tuple[list[str], list[Any]]:
        if self.tx_hash is None:
            return [], []

        return ['evm_transactions.tx_hash=?'], [self.tx_hash]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBEvmChainIDFilter(DBFilter):
    chain_id: SUPPORTED_CHAIN_IDS | None = None
    table_name: str | None = None

    def prepare(self) -> tuple[list[str], list[Any]]:
        if self.chain_id is None:
            return [], []

        prefix = f'{self.table_name}.' if self.table_name else ''
        return [f'{prefix}chain_id=?'], [self.chain_id.serialize_for_db()]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBReportDataReportIDFilter(DBFilter):
    report_id: str | int | None = None

    def prepare(self) -> tuple[list[str], list[Any]]:
        if self.report_id is None:
            return [], []

        if isinstance(self.report_id, str):
            try:
                value = int(self.report_id)
            except DeserializationError as e:
                log.error(f'Failed to filter a DB transaction query by report_id: {e!s}')
                return [], []
        else:
            value = self.report_id

        return ['report_id=?'], [value]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBReportDataEventTypeFilter(DBFilter):
    event_type: str | SchemaEventType | None = None

    def prepare(self) -> tuple[list[str], list[Any]]:
        if self.event_type is None:
            return [], []

        if isinstance(self.event_type, str):
            try:
                value = SchemaEventType.deserialize_from_db(self.event_type)
            except DeserializationError as e:
                log.error(f'Failed to filter a DB transaction query by event_type: {e!s}')
                return [], []
        else:
            value = self.event_type

        return ['event_type=?'], [str(value)]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBLocationFilter(DBFilter):
    """Match rows by location. The subtree scope also covers every descendant of the location."""
    location: LocationIdentifier
    scope: LocationScope = LocationScope.EXACT

    def prepare(self) -> tuple[list[str], list[Any]]:
        if self.scope == LocationScope.EXACT:
            return ['location=?'], [self.location]
        if self.location == ROOT_LOCATION_IDENTIFIER:
            return [], []  # every location is below the root, so there is nothing to filter

        return [f'location IN ({subtree_query("?")})'], [self.location]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBExcludedLocationsFilter(DBFilter):
    """Reject rows at any of the locations. The subtree scope also rejects their descendants."""
    locations: list[LocationIdentifier]
    scope: LocationScope = LocationScope.EXACT

    def prepare(self) -> tuple[list[str], list[Any]]:
        if len(self.locations) == 0:
            return [], []

        placeholders = ','.join('?' * len(self.locations))
        if self.scope == LocationScope.SUBTREE:
            placeholders = subtree_query(placeholders)
        return [f'location NOT IN ({placeholders})'], list(self.locations)


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBNullableConnectorFilter(DBFilter):
    connector: LocationIdentifier | None

    def prepare(self) -> tuple[list[str], list[Any]]:
        return ['connector IS ?'], [self.connector]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBSubStringFilter(DBFilter):
    field: str
    search_string: str

    def prepare(self) -> tuple[list[str], list[Any]]:
        return [f'{self.field} LIKE ?'], [f'%{self.search_string}%']


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBAssetFlagFilter(DBFilter):
    asset_flag: AssetFlag

    def prepare(self) -> tuple[list[str], list[Any]]:
        return [
            'INNER JOIN asset_flags AS AF USING(identifier) WHERE AF.flag=?',
        ], [self.asset_flag.value]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBFilterQuery(ABC):
    and_op: bool
    filters: list[DBFilter]
    join_clause: DBFilter | None = None
    group_by: DBFilterGroupBy | None = None
    order_by: DBFilterOrder | None = None
    pagination: DBFilterPagination | None = None

    def prepare_conditions(
            self,
            without_ignored_asset_filter: bool = False,
    ) -> tuple[list[str], list[str], list[Any]]:
        """Prepare the join and filter predicates for reuse within a query flow."""
        query_parts: list[str] = []
        filterstrings: list[str] = []
        bindings: list[Any] = []
        if self.join_clause is not None:
            join_querystr, single_bindings = self.join_clause.prepare()
            query_parts.append(join_querystr[0])
            bindings.extend(single_bindings)

        for fil in self.filters:
            if without_ignored_asset_filter and isinstance(fil, DBIgnoredAssetsFilter):
                continue
            filters, single_bindings = fil.prepare()
            if len(filters) == 0:
                continue
            operator = ' AND ' if fil.and_op else ' OR '
            filterstrings.append(f'({operator.join(filters)})')
            bindings.extend(single_bindings)

        return query_parts, filterstrings, bindings

    def prepare(
            self,
            with_pagination: bool = True,
            with_order: bool = True,
            with_group_by: bool = False,
            without_ignored_asset_filter: bool = False,
            extra_conditions: list[tuple[str, list[Any]]] | None = None,
            prepared_conditions: tuple[list[str], list[str], list[Any]] | None = None,
    ) -> tuple[str, list[Any]]:
        """Prepares a filter by converting the filters to a query string

        Can be configured to:
        - with_pagination: Use or not the pagination filters
        - with_order: Use or not the order by filters
        - with_group_by: Use or not the group by filters
        - without_ignored_asset_filter: This is only for history events query and since we have
        quite a complicated query in the backend to count the limited grouped history events, there
        is no need to rerun the ignored assets filter as it's already part of the inner
        query in order to not count ignored/spam assets in the limit of free events.
        TODO: Quite hacky. Improve this.
        - extra_conditions: Additional SQL conditions (with bindings) to inject into the
        WHERE clause. Each entry is a (sql_fragment, bindings) tuple. These are appended
        after the normal filters but before GROUP BY / ORDER BY / PAGINATION.
        """
        if prepared_conditions is None:
            query_parts, filterstrings, bindings = self.prepare_conditions(
                without_ignored_asset_filter=without_ignored_asset_filter,
            )
        else:
            query_parts = prepared_conditions[0].copy()
            filterstrings = prepared_conditions[1].copy()
            bindings = prepared_conditions[2].copy()

        if extra_conditions is not None:
            for condition_sql, condition_bindings in extra_conditions:
                filterstrings.append(f'({condition_sql})')
                bindings.extend(condition_bindings)

        if len(filterstrings) != 0:
            operator = ' AND ' if self.and_op else ' OR '
            filter_query = f'{"WHERE " if self.join_clause is None else "AND ("}{operator.join(filterstrings)}{"" if self.join_clause is None else ")"}'  # noqa: E501
            query_parts.append(filter_query)

        if with_group_by and self.group_by is not None:
            groupby_query = self.group_by.prepare()
            query_parts.append(groupby_query)

        if with_order and self.order_by is not None:
            orderby_query, orderby_bindings = self.order_by.prepare()
            query_parts.append(orderby_query)
            bindings.extend(orderby_bindings)

        if with_pagination and self.pagination is not None:
            pagination_query = self.pagination.prepare()
            query_parts.append(pagination_query)

        return ' '.join(query_parts), bindings

    @classmethod
    def create(
            cls,
            and_op: bool,
            limit: int | None,
            offset: int | None,
            order_by_case_sensitive: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            group_by_field: str | None = None,
    ) -> Self:
        if limit is None or offset is None:
            pagination = None
        else:
            pagination = DBFilterPagination(limit=limit, offset=offset)

        group_by = None
        if group_by_field is not None:
            group_by = DBFilterGroupBy(field_name=group_by_field)

        order_by = None
        if order_by_rules is not None:
            order_by = DBFilterOrder(rules=order_by_rules, case_sensitive=order_by_case_sensitive)

        return cls(
            and_op=and_op,
            filters=[],
            group_by=group_by,
            order_by=order_by,
            pagination=pagination,
        )


class FilterWithTimestamp:

    timestamp_filter: DBTimestampFilter

    @property
    def from_ts(self) -> Timestamp:
        if self.timestamp_filter.from_ts is None:
            return Timestamp(0)

        return self.timestamp_filter.from_ts

    @from_ts.setter
    def from_ts(self, from_ts: Timestamp | None) -> None:
        self.timestamp_filter.from_ts = from_ts

    @property
    def to_ts(self) -> Timestamp:
        if self.timestamp_filter.to_ts is None:
            return ts_now()

        return self.timestamp_filter.to_ts

    @to_ts.setter
    def to_ts(self, to_ts: Timestamp | None) -> None:
        self.timestamp_filter.to_ts = to_ts


class FilterWithLocation:

    location_filter: DBLocationFilter | None = None

    @property
    def location(self) -> LocationIdentifier | None:
        if self.location_filter is None:
            return None

        return self.location_filter.location


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class EvmTransactionsFilterQuery(DBFilterQuery, FilterWithTimestamp):

    @property
    def accounts(self) -> list[EvmAccount] | None:
        if not isinstance(self.join_clause, DBEvmTransactionJoinsFilter):
            return None

        return self.join_clause.accounts

    @property
    def chain_id(self) -> SUPPORTED_CHAIN_IDS | None:
        if isinstance(self.filters[-1], DBEvmChainIDFilter):
            return self.filters[-1].chain_id
        return None

    @classmethod
    def make(
            cls: type[EvmTransactionsFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            accounts: list[EvmAccount] | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            tx_hash: EVMTxHash | None = None,
            chain_id: SUPPORTED_CHAIN_IDS | None = None,
    ) -> EvmTransactionsFilterQuery:
        """May raise:
        - InvalidFilter for invalid combination of filters
        """
        if order_by_rules is None:
            order_by_rules = [('timestamp', True)]

        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        # Create the timestamp filter so that from/to ts works. But add it only if needed
        filter_query.timestamp_filter = DBTimestampFilter(
            and_op=True,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        filters: list[DBFilter] = []
        if tx_hash is not None:  # tx_hash means single result so make it as single filter
            filters.append(DBEvmTransactionHashFilter(and_op=True, tx_hash=tx_hash))
            if chain_id is not None:  # keep it as last (see chain_id property of this filter)
                filters.append(DBEvmChainIDFilter(and_op=True, chain_id=chain_id, table_name='evm_transactions'))  # noqa: E501

        else:
            if accounts is not None:
                if filter_query.join_clause is not None:  # atm "should not happen"
                    raise InvalidFilter('Unable to filter by account due to conflicting filter')

                filter_query.join_clause = DBEvmTransactionJoinsFilter(
                    and_op=False,
                    accounts=accounts,
                )

            filters.append(filter_query.timestamp_filter)
            if chain_id is not None:  # keep it as last (see chain_id property of this filter)
                filters.append(DBEvmChainIDFilter(
                    and_op=True,
                    table_name='evm_transactions',
                    chain_id=chain_id,
                ))

        filter_query.filters = filters
        return filter_query


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBAssetFilter(DBFilter):
    asset: Asset
    asset_key: str

    def prepare(self) -> tuple[list[str], list[Any]]:
        return [f'{self.asset_key}=?'], [self.asset.identifier]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBIgnoreValuesFilter(DBFilter):
    column: str
    values: Collection[Any]

    def prepare(self) -> tuple[list[str], Collection[Any]]:
        if len(self.values) == 0:
            return [], []
        return [f'{self.column} NOT IN ({", ".join(["?"] * len(self.values))})'], self.values


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBNotEqualFilter(DBFilter):
    """Filter a column by comparing its column to its value for inequality"""
    column: str
    value: str | (bytes | (int | bool))
    alias: str | None = None

    def key_name(self) -> str:
        key_name = self.column
        if self.alias is not None:
            key_name = f'{self.alias}.{key_name}'

        return key_name

    def prepare(self) -> tuple[list[str], list[Any]]:
        return [f'{self.key_name()}!=?'], [self.value]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBEqualsFilter(DBNotEqualFilter):
    """Filter a column by comparing its column to its value for equality.
    For nullable columns that's where we want to include the null rows set
    include_null_values to true.
    """
    include_null_values: bool = False

    def prepare(self) -> tuple[list[str], list[Any]]:
        key_name = self.key_name()
        if self.include_null_values is False:
            return [f'{key_name}=?'], [self.value]

        return [f'{key_name}=? OR ({key_name} IS NULL)'], [self.value]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBMultiValueFilter[T](DBFilter):
    """Filter a column having a value out of a selection of values"""
    column: str
    values: Sequence[T]
    operator: Literal['IN', 'NOT IN'] = 'IN'

    def prepare(self) -> tuple[list[str], Sequence[T]]:
        placeholders = ', '.join(['?'] * len(self.values))
        query = f'{self.column} {self.operator} ({placeholders})'
        if self.operator == 'NOT IN':  # NOT IN needs special treatment of NULL
            query = f'({query} OR {self.column} IS NULL)'  # Enclose in parentheses so OR works when combined with other filters  # noqa: E501

        return [query], self.values


class DBMultiStringFilter(DBMultiValueFilter[str]):
    """Filter a column having a string value out of a selection of values"""


class DBMultiBytesFilter(DBMultiValueFilter[bytes]):
    """Filter a column having a bytes value out of a selection of values"""


class DBMultiIntegerFilter(DBMultiValueFilter[int]):
    """Filter a column having an integer value out of a selection of values"""


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBAssetMovementsMatchFilter(DBFilter):
    """Batch matching filter for multiple (assets, from_ts_ms, to_ts_ms) tuples."""
    asset_timestamp_ranges: list[tuple[tuple[Asset, ...], TimestampMS, TimestampMS]]

    def prepare(self) -> tuple[list[str], list[Any]]:
        or_conditions: list[str] = []
        bindings: list[Any] = []

        for assets_in_collection, from_ts, to_ts in self.asset_timestamp_ranges:
            if len(assets_in_collection) == 0:
                continue

            asset_placeholders = ', '.join(['?'] * len(assets_in_collection))
            or_conditions.append(
                f'(asset IN ({asset_placeholders}) AND timestamp >= ? AND timestamp <= ?)',
            )
            bindings.extend(asset.identifier for asset in assets_in_collection)
            bindings.extend((from_ts, to_ts))

        if len(or_conditions) == 0:
            return [], []

        return [' OR '.join(or_conditions)], bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBOptionalChainAddressesFilter(DBFilter):
    """Filter the address column by a selection of optional chain addresses"""
    optional_chain_addresses: (
        list[OptionalChainAddress] |
        list[OptionalBlockchainAddress] |
        None
    )

    def prepare(self) -> tuple[list[str], list[str]]:
        query_filters = []
        bindings: list[str | ChecksumEvmAddress] = []
        if self.optional_chain_addresses is not None:
            for optional_chain_address in self.optional_chain_addresses:
                query_part = 'address = ?'
                bindings.append(optional_chain_address.address)
                if optional_chain_address.blockchain is not None:
                    query_part += ' AND blockchain = ?'
                    bindings.append(optional_chain_address.blockchain.value)
                query_filters.append(query_part)
        return query_filters, bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBBitcoinEventAddressFilter(DBFilter):
    """Filter history events by bitcoin/bch counterparty addresses."""
    addresses: list[ChecksumEvmAddress | SolanaAddress | BTCAddress]

    def prepare(self) -> tuple[list[str], list[Any]]:
        if len(self.addresses) == 0:
            return [], []

        placeholders = ', '.join(['?'] * len(self.addresses))
        return [(
            'history_events_identifier IN ('
            'SELECT event_identifier FROM bitcoin_events_addresses '
            f'WHERE address IN ({placeholders}))'
        )], self.addresses


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class ReportDataFilterQuery(DBFilterQuery, FilterWithTimestamp):

    @property
    def report_id_filter(self) -> DBReportDataReportIDFilter | None:
        if len(self.filters) >= 1 and isinstance(self.filters[0], DBReportDataReportIDFilter):
            return self.filters[0]
        return None

    @property
    def event_type_filter(self) -> DBReportDataEventTypeFilter | None:
        if len(self.filters) >= 2 and isinstance(self.filters[1], DBReportDataEventTypeFilter):
            return self.filters[1]
        return None

    @property
    def report_id(self) -> str | int | None:
        report_id_filter = self.report_id_filter
        if report_id_filter is None:
            return None
        return report_id_filter.report_id

    @property
    def event_type(self) -> str | SchemaEventType | None:
        event_type_filter = self.event_type_filter
        if event_type_filter is None:
            return None
        return event_type_filter.event_type

    @classmethod
    def make(
            cls: type[ReportDataFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            report_id: int | None = None,
            event_type: str | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
    ) -> ReportDataFilterQuery:
        if order_by_rules is None:
            order_by_rules = [('timestamp', True)]

        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        filters: list[DBFilter] = []
        if report_id is not None:
            filters.append(DBReportDataReportIDFilter(and_op=True, report_id=report_id))
        if event_type is not None:
            filters.append(DBReportDataEventTypeFilter(and_op=True, event_type=event_type))

        filter_query.timestamp_filter = DBTimestampFilter(
            and_op=True,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        filters.append(filter_query.timestamp_filter)
        filter_query.filters = filters
        return filter_query


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBNullFilter(DBFilter):
    columns: list[str]
    verb: Literal['IS', 'IS NOT'] = 'IS'

    def prepare(self) -> tuple[list[str], list[Any]]:
        return [f'{column} {self.verb} NULL' for column in self.columns], []


@dataclass
class DBAccountingRuleEventIdFilter(DBFilter):
    """Filter rules that are linked to specific event IDs."""
    values: list[int]

    def prepare(self) -> tuple[list[str], list[Any]]:
        placeholders = ','.join('?' for _ in self.values)
        return [(
            f'EXISTS (SELECT 1 FROM accounting_rule_events '
            f'WHERE rule_id = accounting_rules.identifier '
            f'AND event_id IN ({placeholders}))'
        )], self.values


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class HistoryEventStateMarkersJoinsFilter(DBFilter):
    """This join finds history events with any of the specified state markers."""
    state_markers: list[HistoryMappingState]

    def prepare(self) -> tuple[list[str], list[Any]]:
        placeholders = ','.join('?' * len(self.state_markers))
        bindings: list[str | int] = [
            HISTORY_MAPPING_KEY_STATE,
            *[m.serialize_for_db() for m in self.state_markers],
        ]
        if HistoryMappingState.MATCHED in self.state_markers:
            auto_matched_value = HistoryMappingState.MATCHED.serialize_for_db()
            query = (
                'WHERE history_events_identifier IN ('
                'SELECT hem.parent_identifier FROM history_events_mappings hem '
                f'WHERE hem.name = ? AND hem.value IN ({placeholders})'
                ' AND NOT EXISTS ('
                'SELECT 1 FROM history_event_links hel '
                'WHERE hel.right_event_id = hem.parent_identifier AND hel.link_type = ?'
                ')'
                ' UNION '
                'SELECT hel.left_event_id FROM history_event_links hel '
                'JOIN history_events_mappings hem ON hem.parent_identifier = hel.right_event_id '
                'WHERE hem.name = ? AND hem.value = ?'
                ')'
            )
            bindings.extend([
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
                HISTORY_MAPPING_KEY_STATE, auto_matched_value,
            ])
        else:
            query = (
                'INNER JOIN history_events_mappings '
                'ON history_events_mappings.parent_identifier = history_events_identifier '
                f'WHERE history_events_mappings.name = ? AND history_events_mappings.value IN ({placeholders})'  # noqa: E501
            )
        return [query], bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBUntrackedWithdrawalsFilter(DBFilter):
    """Excludes eth withdrawal events whose withdrawal address is not a tracked ETH account.

    The withdrawn ETH lands on ethereum mainnet, so an address we don't track there is not
    ours and its withdrawals are neither income nor part of the portfolio. This is evaluated
    against blockchain_accounts at query time so that tracking or untracking the address
    later flips the events in and out of view without any stored state to keep in sync.
    """

    def prepare(self) -> tuple[list[str], list[Any]]:
        return [
            ('(entry_type!=? OR location_label IN '
             '(SELECT account FROM blockchain_accounts WHERE blockchain=?))'),
        ], [
            HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(),
            SupportedBlockchain.ETHEREUM.value,
        ]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBIgnoredActionsFilter(DBFilter):
    """Excludes history events whose group_identifier is in ignored_actions."""

    def prepare(self) -> tuple[list[str], list[Any]]:
        return [
            'NOT EXISTS (SELECT 1 FROM ignored_actions WHERE ignored_actions.identifier = group_identifier)',  # noqa: E501
        ], []


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBFullyIgnoredGroupsFilter(DBFilter):
    """Excludes history events whose group consists exclusively of ignored-asset events.

    Keeps ignored-asset legs that share a ``group_identifier`` with at least one
    non-ignored event so callers (such as cost-basis processing) can still detect
    and skip mixed swaps or basis transfers involving an ignored asset, without
    loading standalone ignored/spam groups.

    When paired with a bounded timestamp filter, uses a correlated ``EXISTS`` predicate
    so SQLite keeps driving the outer query through the timestamp index instead of
    materializing every non-ignored group first. For unbounded full scans, keeps the
    ``IN`` predicate which is faster over the whole table.
    """
    timestamp_filter: DBTimestampFilter | None = None

    def prepare(self) -> tuple[list[str], list[Any]]:
        if (
            self.timestamp_filter is not None and
            (self.timestamp_filter.from_ts is not None or self.timestamp_filter.to_ts is not None)
        ):
            return [
                (
                    '(ignored = 0 OR EXISTS ('
                    'SELECT 1 FROM ('
                    'SELECT group_identifier AS member_group_identifier, ignored '
                    'FROM history_events'
                    ') AS members '
                    'WHERE members.member_group_identifier = group_identifier '
                    'AND +members.ignored = 0))'
                ),
            ], []
        return [
            'group_identifier IN (SELECT group_identifier FROM history_events WHERE ignored = 0)',
        ], []


class HistoryBaseEntryFilterQuery(DBFilterQuery, FilterWithTimestamp, FilterWithLocation, ABC):

    @classmethod
    def make(
            cls,
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
    ) -> Self:
        """May raise:
        - InvalidFilter for invalid combination of filters
        """
        if order_by_rules is None:
            order_by_rules = [
                ('timestamp', True),
                ('group_identifier', True),
                ('sequence_index', True),
            ]

        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
            group_by_field='group_identifier',
        )
        if state_markers is not None and len(state_markers) > 0:
            if filter_query.join_clause is not None:  # atm "should not happen"
                raise InvalidFilter('Unable to filter by state markers due to conflicting filter')

            filter_query.join_clause = HistoryEventStateMarkersJoinsFilter(
                and_op=True,
                state_markers=state_markers,
            )

        filters: list[DBFilter] = []
        if assets is not None:
            if len(assets) == 1:
                filters.append(DBAssetFilter(and_op=True, asset=assets[0], asset_key='asset'))
            else:
                filters.append(
                    DBMultiStringFilter(
                        and_op=True,
                        column='asset',
                        values=[asset.identifier for asset in assets],
                    ),
                )
        if entry_types is not None:
            filters.append(DBMultiIntegerFilter(
                and_op=True,
                column='entry_type',
                values=[x.value for x in entry_types.values],
                operator=entry_types.operator,
            ))
        if event_types is not None:
            filters.append(DBMultiStringFilter(
                and_op=True,
                column='type',
                values=[x.serialize() for x in event_types],
                operator='IN',
            ))
        if event_subtypes is not None:
            filters.append(DBMultiStringFilter(
                and_op=True,
                column='subtype',
                values=[x.serialize() for x in event_subtypes],
                operator='IN',
            ))
        if type_and_subtype_combinations is not None:
            filters.append(DBNestedFilter(and_op=False, filters=[
                DBNestedFilter(
                    and_op=True,
                    filters=[DBEqualsFilter(
                        and_op=True,
                        column='type',
                        value=type_combination[0].serialize(),
                    ), DBEqualsFilter(
                        and_op=True,
                        column='subtype',
                        value=type_combination[1].serialize(),
                    )],
                )
                for type_combination in type_and_subtype_combinations
            ]))

        if exclude_subtypes is not None:
            filters.append(DBMultiStringFilter(
                and_op=True,
                column='subtype',
                values=[x.serialize() for x in exclude_subtypes],
                operator='NOT IN',
            ))
        if location is not None:
            filter_query.location_filter = DBLocationFilter(
                and_op=True,
                location=location,
                scope=location_scope,
            )
            filters.append(filter_query.location_filter)
        if excluded_locations is not None:  # exclusions expand the same way as the inclusion
            filters.append(DBExcludedLocationsFilter(
                and_op=True,
                locations=excluded_locations,
                scope=location_scope,
            ))
        if location_labels is not None:
            cls.match_location_label(filters=filters, labels=location_labels)

        if ignored_ids is not None:
            filters.append(
                DBIgnoreValuesFilter(
                    and_op=True,
                    column='history_events_identifier',
                    values=ignored_ids,
                ),
            )
        if null_columns is not None:
            filters.append(
                DBNullFilter(
                    and_op=True,
                    columns=null_columns,
                ),
            )
        if group_identifiers is not None:
            filters.append(
                DBMultiStringFilter(
                    and_op=True,
                    column='group_identifier',
                    values=group_identifiers,
                ),
            )
        if exclude_ignored_assets is True:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='ignored',
                value=0,
            ))
        if exclude_ignored_actions is True:
            filters.append(DBIgnoredActionsFilter(and_op=True))
        if exclude_untracked_withdrawals is True:
            filters.append(DBUntrackedWithdrawalsFilter(and_op=True))
        if identifiers is not None:
            filters.append(
                DBMultiIntegerFilter(
                    and_op=True,
                    column='history_events_identifier',
                    values=identifiers,
                ),
            )
        if notes_substring is not None:
            filters.append(
                DBSubStringFilter(  # a NULL notes column means the notes are auto generated, so search what they would be  # noqa: E501
                    and_op=True,
                    field=f'COALESCE(notes, {AUTO_NOTES_SQL})',
                    search_string=notes_substring,
                ),
            )
        if min_amount is not None or max_amount is not None:
            filters.append(DBAmountRangeFilter(
                and_op=True,
                min_amount=min_amount,
                max_amount=max_amount,
            ))

        filter_query.timestamp_filter = DBTimestampFilter(
            and_op=True,
            from_ts=from_ts,
            to_ts=to_ts,
            scaling_factor=FVal(1000),  # these timestamps are in MS
            inclusive_end_second=True,
        )
        if exclude_fully_ignored_groups is True:
            filters.append(DBFullyIgnoredGroupsFilter(
                and_op=True,
                timestamp_filter=filter_query.timestamp_filter,
            ))
        filters.append(filter_query.timestamp_filter)
        filter_query.filters = filters
        return filter_query

    def requires_counterparty(self) -> bool:
        """True if only events of specific counterparties can match this filter.

        A counterparty usually narrows the events down far more than any of the
        history_events columns, so such queries are driven from chain_events_info.
        """
        return self.and_op and any(
            isinstance(filter_, DBMultiStringFilter) and
            filter_.column == 'counterparty' and
            filter_.operator == 'IN'
            for filter_ in self.filters
        )

    @abstractmethod
    def get_join_query(self) -> str:
        """Returns the join query needed for this particular type of history event filter"""

    @staticmethod
    @abstractmethod
    def get_columns() -> str:
        """Returns all the fields/columns of this query. There is places where just using
        * does not work due to ambiguous fields. This method helps with that."""

    @staticmethod
    def match_location_label(filters: list[DBFilter], labels: list[str]) -> None:
        """Add filters to match the given location labels.

       Subclasses can override this method to provide additional filtering logic.
       """
        filters.append(DBMultiStringFilter(
            and_op=True,
            column='location_label',
            values=labels,
            operator='IN',
        ))


class HistoryEventFilterQuery(HistoryBaseEntryFilterQuery):
    """This is the event query for all types of events"""

    def get_join_query(self) -> str:
        return 'FROM history_events '

    @staticmethod
    def get_columns() -> str:
        return HISTORY_BASE_ENTRY_FIELDS


class AssetMovementMatchFilterQuery(HistoryEventFilterQuery):
    """Filter query used to fetch candidate events for multiple asset movements."""

    @classmethod
    def make(
            cls,
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
            asset_timestamp_ranges: list[tuple[tuple[Asset, ...], TimestampMS, TimestampMS]] | None = None,  # noqa: E501
            entry_types_to_exclude: list[HistoryBaseEntryType] | None = None,
    ) -> Self:
        if asset_timestamp_ranges is None:
            asset_timestamp_ranges = []
        if entry_types_to_exclude is None:
            entry_types_to_exclude = []

        filter_query = super().make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types if entry_types is not None else IncludeExcludeFilterData(
                values=entry_types_to_exclude,
                operator='NOT IN',
            ),
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            state_markers=state_markers,
            notes_substring=notes_substring,
            min_amount=min_amount,
            max_amount=max_amount,
        )
        if len(asset_timestamp_ranges) != 0:
            filter_query.filters.append(DBAssetMovementsMatchFilter(
                and_op=True,
                asset_timestamp_ranges=asset_timestamp_ranges,
            ))
        return filter_query


class HistoryEventWithTxRefFilterQuery(HistoryBaseEntryFilterQuery):
    """Filter for events with a transaction reference."""
    @classmethod
    def make(
            cls,
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
            tx_refs: list[EVMTxHash | BTCTxId | Signature] | None = None,
    ) -> Self:
        if entry_types is None:
            entry_types = IncludeExcludeFilterData(values=[
                HistoryBaseEntryType.SOLANA_EVENT,
                HistoryBaseEntryType.EVM_EVENT,
                HistoryBaseEntryType.EVM_SWAP_EVENT,
                HistoryBaseEntryType.SOLANA_SWAP_EVENT,
                HistoryBaseEntryType.BITCOIN_EVENT,
                HistoryBaseEntryType.HISTORY_EVENT,
                HistoryBaseEntryType.BANK_TRANSACTION_EVENT,
            ])

        filter_query = super().make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types,
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            state_markers=state_markers,
            notes_substring=notes_substring,
            min_amount=min_amount,
            max_amount=max_amount,
        )
        if tx_refs is not None and len(tx_refs) > 0:
            filter_query.filters.append(DBMultiBytesFilter(
                and_op=True,
                column='tx_ref',
                values=[
                    # BTCTxId is simply a NewType (can't be used with isinstance) wrapping str
                    bytes.fromhex(tx_ref) if isinstance(tx_ref, str) else
                    tx_ref.to_bytes() if isinstance(tx_ref, Signature) else
                    tx_ref  # EVMTxHash
                    for tx_ref in tx_refs
                ],
            ))

        return filter_query

    def get_join_query(self) -> str:
        if self.requires_counterparty():
            return EVENTS_BY_COUNTERPARTY_JOIN

        return EVENTS_WITH_COUNTERPARTY_JOIN

    @staticmethod
    def get_columns() -> str:
        return f'{HISTORY_BASE_ENTRY_FIELDS}, {CHAIN_EVENT_FIELDS}'

    @staticmethod
    def match_location_label(filters: list[DBFilter], labels: list[str]) -> None:
        """Check if labels match either location_label or address fields."""
        filters.append(DBNestedFilter(
            and_op=False,
            filters=[DBMultiStringFilter(
                and_op=True,
                column='location_label',
                values=labels,
                operator='IN',
            ), DBMultiStringFilter(
                and_op=True,
                column='address',
                values=labels,
                operator='IN',
            )],
        ))


class HistoryEventWithCounterpartyFilterQuery(HistoryEventWithTxRefFilterQuery):
    """Filter for querying events by counterparties without selecting a chain-specific query."""
    @classmethod
    def make(
            cls,
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
            tx_refs: list[EVMTxHash | BTCTxId | Signature] | None = None,
            counterparties: list[str] | None = None,
            addresses: list[ChecksumEvmAddress | SolanaAddress | BTCAddress] | None = None,
    ) -> Self:
        if entry_types is None:
            entry_types = IncludeExcludeFilterData(values=[
                HistoryBaseEntryType.HISTORY_EVENT,
                HistoryBaseEntryType.SOLANA_EVENT,
                HistoryBaseEntryType.EVM_EVENT,
                HistoryBaseEntryType.EVM_SWAP_EVENT,
                HistoryBaseEntryType.SOLANA_SWAP_EVENT,
                HistoryBaseEntryType.BITCOIN_EVENT,
                HistoryBaseEntryType.BANK_TRANSACTION_EVENT,
            ])

        filter_query = super().make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types,
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            state_markers=state_markers,
            notes_substring=notes_substring,
            min_amount=min_amount,
            max_amount=max_amount,
            tx_refs=tx_refs,
        )
        if counterparties is not None and len(counterparties) > 0:
            filter_query.filters.append(DBMultiStringFilter(
                and_op=True,
                column='counterparty',
                values=counterparties,
                operator='IN',
            ))

        if addresses is not None and len(addresses) > 0:
            filter_query.filters.append(DBNestedFilter(
                and_op=False,
                filters=[DBMultiStringFilter(
                    and_op=True,
                    column='address',
                    values=addresses,
                    operator='IN',
                ), DBBitcoinEventAddressFilter(
                    and_op=True,
                    addresses=addresses,
                )],
            ))

        return filter_query


class SolanaEventFilterQuery(HistoryEventWithCounterpartyFilterQuery):
    @classmethod
    def make(  # type: ignore[override]
            cls,
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
            signatures: list[Signature] | None = None,
            counterparties: list[str] | None = None,
            addresses: list[SolanaAddress] | None = None,
    ) -> Self:
        if entry_types is None:
            entry_types = IncludeExcludeFilterData(values=[
                HistoryBaseEntryType.SOLANA_EVENT,
                HistoryBaseEntryType.SOLANA_SWAP_EVENT,
            ])

        filter_query = super().make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types,
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            state_markers=state_markers,
            notes_substring=notes_substring,
            min_amount=min_amount,
            max_amount=max_amount,
            counterparties=counterparties,
        )

        if signatures is not None:
            filter_query.filters.append(DBMultiBytesFilter(
                and_op=True,
                column='tx_ref',
                values=[sig.to_bytes() for sig in signatures],
                operator='IN',
            ))

        if addresses is not None:
            filter_query.filters.append(DBMultiStringFilter(
                and_op=True,
                column='address',
                values=addresses,
                operator='IN',
            ))

        return filter_query

    @staticmethod
    def get_columns() -> str:
        return f'{HISTORY_BASE_ENTRY_FIELDS}, {CHAIN_EVENT_FIELDS}'

    @staticmethod
    def match_location_label(filters: list[DBFilter], labels: list[str]) -> None:
        """Check if labels match either location_label or address fields.
        In solana events, addresses can appear in both fields, so we need to check both.
        """
        filters.append(DBNestedFilter(
            and_op=False,
            filters=[DBMultiStringFilter(
                and_op=True,
                column='location_label',
                values=labels,
                operator='IN',
            ), DBMultiStringFilter(
                and_op=True,
                column='address',
                values=labels,
                operator='IN',
            )],
        ))


class EvmEventFilterQuery(HistoryEventWithCounterpartyFilterQuery):
    @classmethod
    def make(  # type: ignore[override]
            cls,
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
            tx_hashes: list[EVMTxHash] | None = None,
            counterparties: list[str] | None = None,
            addresses: list[ChecksumEvmAddress] | None = None,
            excluded_addresses: list[ChecksumEvmAddress] | None = None,
    ) -> Self:
        if entry_types is None:
            entry_types = IncludeExcludeFilterData(values=[HistoryBaseEntryType.EVM_EVENT, HistoryBaseEntryType.EVM_SWAP_EVENT])  # noqa: E501

        filter_query = super().make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types,
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            state_markers=state_markers,
            notes_substring=notes_substring,
            min_amount=min_amount,
            max_amount=max_amount,
            counterparties=counterparties,
        )

        if tx_hashes is not None:
            filter_query.filters.append(DBMultiBytesFilter(
                and_op=True,
                column='tx_ref',
                values=tx_hashes,
                operator='IN',
            ))

        if addresses is not None:
            filter_query.filters.append(DBMultiStringFilter(
                and_op=True,
                column='address',
                values=addresses,
                operator='IN',
            ))

        if excluded_addresses is not None:
            filter_query.filters.append(DBMultiStringFilter(
                and_op=True,
                column='address',
                values=excluded_addresses,
                operator='NOT IN',
            ))

        return filter_query

    @staticmethod
    def get_columns() -> str:
        return f'{HISTORY_BASE_ENTRY_FIELDS}, {CHAIN_EVENT_FIELDS}'

    @staticmethod
    def match_location_label(filters: list[DBFilter], labels: list[str]) -> None:
        """Check if labels match either location_label or address fields.

        In EVM events, addresses can appear in both fields, so we need to check both.
        """
        filters.append(DBNestedFilter(
            and_op=False,
            filters=[DBMultiStringFilter(
                and_op=True,
                column='location_label',
                values=labels,
                operator='IN',
            ), DBMultiStringFilter(
                and_op=True,
                column='address',
                values=labels,
                operator='IN',
            )],
        ))


class EthStakingEventFilterQuery(HistoryBaseEntryFilterQuery, ABC):

    @classmethod
    def make(
            cls,
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
            validator_indices: list[int] | None = None,
    ) -> Self:
        if entry_types is None:
            entry_type_values = [HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT, HistoryBaseEntryType.ETH_BLOCK_EVENT, HistoryBaseEntryType.ETH_DEPOSIT_EVENT]  # noqa: E501
            entry_types = IncludeExcludeFilterData(values=entry_type_values)

        filter_query = super().make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types,
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            state_markers=state_markers,
            notes_substring=notes_substring,
            min_amount=min_amount,
            max_amount=max_amount,
        )
        if validator_indices is not None:
            filter_query.filters.append(DBMultiIntegerFilter(
                and_op=True,
                column='validator_index',
                values=validator_indices,
                operator='IN',
            ))

        return filter_query

    def get_join_query(self) -> str:
        return ETH_STAKING_EVENT_JOIN

    @staticmethod
    def get_columns() -> str:
        return f'{HISTORY_BASE_ENTRY_FIELDS}, {ETH_STAKING_EVENT_FIELDS}'


class WithdrawalTypesFilter(Enum):
    ALL = auto()
    ONLY_EXITS = auto()
    ONLY_PARTIAL = auto()


class EthWithdrawalFilterQuery(EthStakingEventFilterQuery):

    @classmethod
    def make(
            cls: type[EthWithdrawalFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            notes_substring: str | None = None,
            min_amount: FVal | None = None,
            max_amount: FVal | None = None,
            validator_indices: list[int] | None = None,
            withdrawal_types_filter: WithdrawalTypesFilter = WithdrawalTypesFilter.ALL,
    ) -> EthWithdrawalFilterQuery:
        if entry_types is None:
            entry_type_values = [HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT]
            entry_types = IncludeExcludeFilterData(values=entry_type_values)

        filter_query = super().make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types,
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            state_markers=state_markers,
            notes_substring=notes_substring,
            min_amount=min_amount,
            max_amount=max_amount,
            validator_indices=validator_indices,
        )
        if withdrawal_types_filter != WithdrawalTypesFilter.ALL:
            filter_query.filters.append(DBEqualsFilter(
                and_op=True,
                column='is_exit_or_blocknumber',
                value=0 if withdrawal_types_filter == WithdrawalTypesFilter.ONLY_PARTIAL else 1,
            ))

        return filter_query

    def get_join_query(self) -> str:
        return ETH_STAKING_EVENT_JOIN


class EthDepositEventFilterQuery(EvmEventFilterQuery, EthStakingEventFilterQuery):
    @classmethod
    def make(  # type: ignore  # it is expected to be incompatible with supertype
            cls: type[EthDepositEventFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            assets: tuple[Asset, ...] | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            type_and_subtype_combinations: Iterable[tuple[HistoryEventType, HistoryEventSubType]] | None = None,  # noqa: E501
            exclude_subtypes: list[HistoryEventSubType] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_labels: list[str] | None = None,
            excluded_locations: list[LocationIdentifier] | None = None,
            ignored_ids: list[int] | None = None,
            null_columns: list[str] | None = None,
            identifiers: list[int] | None = None,
            group_identifiers: list[str] | None = None,
            entry_types: IncludeExcludeFilterData | None = None,
            exclude_ignored_assets: bool = False,
            exclude_fully_ignored_groups: bool = False,
            exclude_ignored_actions: bool = False,
            exclude_untracked_withdrawals: bool = False,
            state_markers: list[HistoryMappingState] | None = None,
            tx_hashes: list[EVMTxHash] | None = None,
            validator_indices: list[int] | None = None,
    ) -> EthDepositEventFilterQuery:
        if entry_types is None:
            entry_type_values = [HistoryBaseEntryType.ETH_DEPOSIT_EVENT]
            entry_types = IncludeExcludeFilterData(values=entry_type_values)

        filter_query = EvmEventFilterQuery.make(
            and_op=and_op,
            order_by_rules=order_by_rules,
            limit=limit,
            offset=offset,
            from_ts=from_ts,
            to_ts=to_ts,
            assets=assets,
            event_types=event_types,
            event_subtypes=event_subtypes,
            type_and_subtype_combinations=type_and_subtype_combinations,
            exclude_subtypes=exclude_subtypes,
            location=location,
            location_scope=location_scope,
            location_labels=location_labels,
            excluded_locations=excluded_locations,
            ignored_ids=ignored_ids,
            null_columns=null_columns,
            identifiers=identifiers,
            group_identifiers=group_identifiers,
            entry_types=entry_types,
            exclude_ignored_assets=exclude_ignored_assets,
            exclude_fully_ignored_groups=exclude_fully_ignored_groups,
            exclude_ignored_actions=exclude_ignored_actions,
            exclude_untracked_withdrawals=exclude_untracked_withdrawals,
            tx_hashes=tx_hashes,
            state_markers=state_markers,
        )
        if validator_indices is not None:
            filter_query.filters.append(DBMultiIntegerFilter(
                and_op=True,
                column='validator_index',
                values=validator_indices,
                operator='IN',
            ))

        return filter_query  # type: ignore  # we are creating an EthDepositEventFilterQuery

    def get_join_query(self) -> str:
        return ETH_DEPOSIT_EVENT_JOIN

    @staticmethod
    def get_columns() -> str:
        return f'{HISTORY_BASE_ENTRY_FIELDS}, {CHAIN_EVENT_FIELDS}, {ETH_STAKING_EVENT_FIELDS}'


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBSubtableSelectFilter(DBFilter):
    """Filter that filters rows from a select of another table"""
    asset_key: str
    operator: Literal['IN', 'NOT IN']
    select_value: str
    select_table: str
    select_condition: str | None

    def prepare(self) -> tuple[list[str], list[Any]]:
        null_check = ''  # for NOT IN comparison remember NULL is a special case
        if self.operator == 'NOT IN':
            null_check = f'{self.asset_key} IS NULL OR '
        querystr = f'{null_check}{self.asset_key} {self.operator} (SELECT {self.select_value} FROM {self.select_table}'  # noqa: E501
        if self.select_condition is not None:
            querystr += f' WHERE {self.select_condition}'
        querystr += ')'
        return [querystr], []


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBIgnoredAssetsFilter(DBSubtableSelectFilter):
    """Filter that filters ignored assets"""
    select_value: str = field(default='value', init=False)
    select_table: str = field(default='multisettings', init=False)
    select_condition: str = field(default="name='ignored_asset'", init=False)


class UserNotesFilterQuery(DBFilterQuery, FilterWithTimestamp):

    @classmethod
    def make(
            cls: type[UserNotesFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            location: str | None = None,
            substring_search: str | None = None,
    ) -> UserNotesFilterQuery:
        if order_by_rules is None:
            order_by_rules = [('last_update_timestamp', True)]
        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        filters: list[DBFilter] = []
        filter_query.timestamp_filter = DBTimestampFilter(
            and_op=True,
            from_ts=from_ts,
            to_ts=to_ts,
            timestamp_field='last_update_timestamp',
        )
        if substring_search is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='title',
                search_string=substring_search,
            ))
        if location is not None:
            filters.append(DBEqualsFilter(and_op=True, column='location', value=location))
        filters.append(filter_query.timestamp_filter)
        filter_query.filters = filters
        return filter_query


class AddressbookFilterQuery(DBFilterQuery):
    """Filter used to find paginated addressbook entries.

    - Filters by `blockchain`, `name` substring and optional chain-address pairs.
    - `strict_blockchain` controls how the `blockchain` filter behaves:
        - When True (default), matches entries whose `blockchain` exactly equals
        the provided chain (e.g., `eth`).
        - When False, matches all blockchains where the address format is valid
        for the chain family of the provided chain. For example, providing an
        EVM chain such as `eth` will match any EVM-based blockchain group.
    """
    @classmethod
    def make(
            cls: type[AddressbookFilterQuery],
            and_op: bool = True,
            limit: int | None = None,
            offset: int | None = None,
            blockchain: SupportedBlockchain | None = None,
            strict_blockchain: bool = True,
            optional_chain_addresses: list[OptionalChainAddress] | None = None,
            substring_search: str | None = None,
            order_by_rules: Sequence[OrderByRule] | None = None,
    ) -> AddressbookFilterQuery:
        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        filters: list[DBFilter] = []
        if substring_search is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='name',
                search_string=substring_search,
            ))
        if blockchain is not None:
            if strict_blockchain is True:
                filters.append(DBEqualsFilter(
                    and_op=True,
                    column='blockchain',
                    value=blockchain.value,
                ))
            else:
                filters.append(DBMultiStringFilter(
                    and_op=True,
                    column='blockchain',
                    values=[f'{ADDRESSBOOK_BLOCKCHAIN_GROUP_PREFIX}{blockchain.get_address_chain_group().name}', blockchain.value],  # noqa: E501
                ))

        if optional_chain_addresses is not None:
            filters.append(DBOptionalChainAddressesFilter(
                and_op=False,
                optional_chain_addresses=optional_chain_addresses,
            ))
        filter_query.filters = filters
        return filter_query


class AssetsFilterQuery(DBFilterQuery):
    ignored_assets_handling: IgnoredAssetsHandling = IgnoredAssetsHandling.NONE

    @classmethod
    def make(
            cls: type[AssetsFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            name: str | None = None,
            symbol: str | None = None,
            address: ChecksumEvmAddress | str | None = None,
            substring_search: str | None = None,
            search_column: str | None = None,
            asset_type: AssetType | None = None,
            asset_flag: AssetFlag | None = None,
            identifiers: list[str] | None = None,
            show_user_owned_assets_only: bool = False,
            show_whitelisted_assets_only: bool = False,
            return_exact_matches: bool = False,
            chain_id: ChainID | None = None,
            identifier_column_name: str = 'identifier',
            ignored_assets_handling: IgnoredAssetsHandling = IgnoredAssetsHandling.NONE,
            rank_by_levenshtein: bool = False,
    ) -> AssetsFilterQuery:
        if order_by_rules is None:
            order_by_rules = [('name', True)]

        # When a name/symbol search is active, rank the (already LIKE-prefiltered) matches by
        # levenshtein closeness so the best matches lead, mirroring the assets search dropdown.
        # The requested/default column sort is kept as the tiebreaker.
        if rank_by_levenshtein and (term := name if name is not None else symbol) is not None:
            order_by_rules = [LevenshteinOrder(term=term.casefold()), *order_by_rules]

        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
            order_by_case_sensitive=False,
        )
        filter_query.ignored_assets_handling = ignored_assets_handling
        if asset_flag is not None:
            filter_query.join_clause = DBAssetFlagFilter(and_op=True, asset_flag=asset_flag)

        filters: list[DBFilter] = []
        if name is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='name',
                search_string=name,
            ))
        if symbol is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='symbol',
                search_string=symbol,
            ))
        if asset_type is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='type',
                value=asset_type.serialize_for_db(),
            ))
        if substring_search is not None and search_column is not None:
            if return_exact_matches is True:
                filters.append(DBEqualsFilter(
                    and_op=True,
                    column=search_column,
                    value=substring_search,
                ))
            else:
                filters.append(DBSubStringFilter(
                    and_op=True,
                    field=search_column,
                    search_string=substring_search,
                ))
        if identifiers is not None:
            filters.append(DBMultiStringFilter(
                and_op=True,
                column=identifier_column_name,
                values=identifiers,
            ))
        if show_user_owned_assets_only is True:
            filters.append(DBSubtableSelectFilter(
                and_op=True,
                asset_key=identifier_column_name,
                operator='IN',
                select_value='asset_id',
                select_table='user_owned_assets',
                select_condition=None,
            ))
        if chain_id is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='chain',
                value=chain_id.serialize_for_db(),
            ))
        if address is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='address',
                value=address,
            ))
        if show_whitelisted_assets_only is True:
            filters.append(DBSubtableSelectFilter(
                and_op=True,
                asset_key=identifier_column_name,
                operator='IN',
                select_value='value',
                select_table='general_cache',
                select_condition=f"key='{compute_cache_key((CacheType.SPAM_ASSET_FALSE_POSITIVE,))}'",
            ))
        filter_query.filters = filters
        return filter_query


class ConnectorAssetMappingsFilterQuery(DBFilterQuery):
    """DBFilterQuery with a nullable connector filter. Without a connector_filter no filter is
    applied. A connector_filter whose connector is None matches the mappings shared by every
    connector (`connector IS NULL`)."""
    connector_filter: DBNullableConnectorFilter | None = None

    @classmethod
    def make(
            cls: type[ConnectorAssetMappingsFilterQuery],
            limit: int,
            offset: int,
            connector: LocationIdentifier | Literal['common'] | None = None,
            connector_symbol: str | None = None,
            and_op: bool = True,
    ) -> ConnectorAssetMappingsFilterQuery:
        """Make and return the ConnectorAssetMappingsFilterQuery instance according to the passed
        arguments. `limit` and `offset` are for pagination and works with DBFilterPagination.
        `connector` None applies no filter, "common" selects the mappings shared by every
        connector and any other value the mappings of that connector."""
        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
        )
        if connector_symbol is not None:
            filter_query.filters.append(DBSubStringFilter(
                and_op=True,
                field='exchange_symbol',
                search_string=connector_symbol,
            ))
        if connector is not None:
            filter_query.connector_filter = DBNullableConnectorFilter(
                and_op=True,
                connector=None if connector == 'common' else connector,
            )
            filter_query.filters.append(filter_query.connector_filter)
        return filter_query


class CounterpartyAssetMappingsFilterQuery(DBFilterQuery):
    """DBFilterQuery for filtering asset mappings by counterparty data.

    counterparty: External entity that exchanges assets (e.g., "Hyperliquid").
    counterparty symbol: Identifier used by the counterparty for an asset (e.g., "HYPE").
    """
    @classmethod
    def make(
            cls: type[CounterpartyAssetMappingsFilterQuery],
            limit: int,
            offset: int,
            counterparty: str | None = None,
            counterparty_symbol: str | None = None,
            and_op: bool = True,
    ) -> CounterpartyAssetMappingsFilterQuery:
        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
        )
        if counterparty_symbol is not None:
            filter_query.filters.append(DBSubStringFilter(
                and_op=True,
                field='symbol',
                search_string=counterparty_symbol,
            ))
        if counterparty is not None:
            filter_query.filters.append(DBEqualsFilter(
                and_op=True,
                column='counterparty',
                value=counterparty,
            ))

        return filter_query


class CustomAssetsFilterQuery(DBFilterQuery):
    @classmethod
    def make(
            cls: type[CustomAssetsFilterQuery],
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            identifier: str | None = None,
            name: str | None = None,
            custom_asset_type: str | None = None,
    ) -> CustomAssetsFilterQuery:
        if order_by_rules is None:
            order_by_rules = [('name', True)]

        filter_query = cls.create(
            and_op=True,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        filters: list[DBFilter] = []
        if identifier is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='identifier',
                alias='B',  # assets table.
                value=identifier,
            ))
        if name is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='name',
                search_string=name,
            ))
        if custom_asset_type is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='type',
                alias='A',  # custom_assets table
                value=custom_asset_type,
            ))
        filter_query.filters = filters
        return filter_query


class NFTFilterQuery(DBFilterQuery):
    @classmethod
    def make(
            cls: type[NFTFilterQuery],
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            owner_addresses: Sequence[ChecksumEvmAddress] | None = None,
            name: str | None = None,
            collection_name: str | None = None,
            ignored_assets_handling: IgnoredAssetsHandling = IgnoredAssetsHandling.NONE,
            lps_handling: NftLpHandling = NftLpHandling.ALL_NFTS,
            nft_id: str | None = None,
            last_price_asset: Asset | None = None,
            only_with_manual_prices: bool = False,
            with_price: bool = True,
    ) -> NFTFilterQuery:
        filter_query = cls.create(
            and_op=True,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        filters: list[DBFilter] = []
        if owner_addresses is not None:
            filters.append(DBMultiStringFilter(
                and_op=True,
                column='owner_address',
                values=owner_addresses,
            ))
        if name is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='name',
                search_string=name,
            ))
        if collection_name is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='collection_name',
                search_string=collection_name,
            ))
        if ignored_assets_handling is not IgnoredAssetsHandling.NONE:
            filters.append(DBIgnoredAssetsFilter(
                and_op=True,
                asset_key='identifier',
                operator=ignored_assets_handling.operator(),
            ))
        if lps_handling != NftLpHandling.ALL_NFTS:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='is_lp',
                value=lps_handling == NftLpHandling.ONLY_LPS,
            ))
        if nft_id is not None:
            filters.append(DBSubStringFilter(
                and_op=True,
                field='identifier',
                search_string=nft_id,
            ))
        if last_price_asset is not None:
            filters.append(DBAssetFilter(
                and_op=True,
                asset=last_price_asset,
                asset_key='last_price_asset',
            ))
        if only_with_manual_prices is True:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='manual_price',
                value=1,
            ))
        if with_price is True:
            filters.append(DBNullFilter(
                and_op=True,
                verb='IS NOT',
                columns=['last_price'],
            ))

        filter_query.filters = filters
        return filter_query


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class MultiTableFilterQuery:
    """
    Filter query that allows to reuse filters for different tables structures
    (e.g. different column names).
    """
    and_op: bool
    filters: list[tuple[DBFilter, str]]  # filter + table name for which to use it.

    def prepare(self, target_table_name: str) -> tuple[str, list[Any]]:
        """Generates query and bindings for table `target_table_name`."""
        query_parts = []
        bindings: list[Any] = []
        filterstrings = []

        for (single_filter, table_name) in self.filters:
            if table_name != target_table_name:
                continue

            filters, single_bindings = single_filter.prepare()
            if len(filters) == 0:
                continue

            operator = ' AND ' if single_filter.and_op is True else ' OR '
            filterstrings.append(f'({operator.join(filters)})')
            bindings.extend(single_bindings)

        if len(filterstrings) != 0:
            operator = ' AND ' if self.and_op is True else ' OR '
            filter_query = f'WHERE {operator.join(filterstrings)}'
            query_parts.append(filter_query)

        return ' '.join(query_parts), bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class LevenshteinFilterQuery(MultiTableFilterQuery):
    """
    Filter query for levenshtein search. Accepts a substring or an address to filter by and a
    chain id. Is used for querying both assets and nfts.
    """
    substring_search: str | None
    ignored_assets_handling: IgnoredAssetsHandling = IgnoredAssetsHandling.NONE

    @classmethod
    def make(
            cls,
            and_op: bool = True,
            substring_search: str | None = None,
            chain_id: ChainID | None = None,
            address: ChecksumEvmAddress | SolanaAddress | str | None = None,
            asset_type: AssetType | None = None,
            ignored_assets_handling: IgnoredAssetsHandling = IgnoredAssetsHandling.NONE,
    ) -> LevenshteinFilterQuery:
        assert substring_search is not None or address is not None  # substring search and address can't be none at the same time  # noqa: E501
        filter_query = LevenshteinFilterQuery(
            and_op=and_op,
            filters=[],
            substring_search=substring_search,
        )
        filter_query.ignored_assets_handling = ignored_assets_handling
        filters: list[tuple[DBFilter, str]] = []  # filter + table name for which to use it.
        if substring_search is not None:
            name_filter = DBSubStringFilter(
                and_op=True,
                field='name',
                search_string=substring_search,
            )
            assets_substring_filter = DBNestedFilter(
                and_op=False,
                filters=[
                    name_filter,
                    DBSubStringFilter(
                        and_op=True,
                        field='symbol',
                        search_string=substring_search,
                    ),
                ],
            )
            filters.append((assets_substring_filter, 'assets'))
            nfts_substring_filter = DBNestedFilter(
                and_op=False,
                filters=[
                    name_filter,
                    DBSubStringFilter(
                        and_op=True,
                        field='collection_name',
                        search_string=substring_search,
                    ),
                ],
            )
            filters.append((nfts_substring_filter, 'nfts'))

        # Handle chain_id and asset_type filters with native token inclusion
        chain_and_type_filters: list[DBFilter] = []
        native_token_id: str | None = None

        if chain_id is not None:
            chain_and_type_filters.append(DBEqualsFilter(
                and_op=True,
                column='chain',
                value=chain_id.serialize_for_db(),
            ))
            native_token_id = chain_id.to_blockchain().get_native_token_id()

        if asset_type is not None:
            chain_and_type_filters.append(DBEqualsFilter(
                and_op=True,
                column='assets.type',
                value=asset_type.serialize_for_db(),
            ))
            if asset_type == AssetType.SOLANA_TOKEN:
                native_token_id = SupportedBlockchain.SOLANA.get_native_token_id()

        # Combine chain and type filters with the native token identifier filter
        if len(chain_and_type_filters) > 0:
            chain_and_type_filter = DBNestedFilter(and_op=True, filters=chain_and_type_filters)
            filters.append((
                DBNestedFilter(
                    and_op=False,
                    filters=[chain_and_type_filter, DBEqualsFilter(
                        and_op=True,
                        column='assets.identifier',
                        value=native_token_id,
                    )],
                ) if native_token_id is not None else chain_and_type_filter,
                'assets',
            ))

        if address is not None:
            if is_valid_hyperliquid_token_address(address):
                column = 'hyperliquid_tokens.address'
            elif is_hex_address(address):
                column = 'evm_tokens.address'
            else:
                column = 'solana_tokens.address'
            filters.append((DBEqualsFilter(and_op=True, column=column, value=address), 'assets'))

        filter_query.filters = filters
        return filter_query


class EvmTransactionsNotDecodedFilterQuery(DBFilterQuery):
    """
    Filter used to find the transactions that have not been decoded yet using chain and
    addresses as filter.

    Returns them oldest first so that decoding can happen in chronological order.
    """
    @classmethod
    def make(
            cls: type[EvmTransactionsNotDecodedFilterQuery],
            limit: int | None = None,
            chain_id: ChainID | None = None,
    ) -> EvmTransactionsNotDecodedFilterQuery:
        filter_query = cls.create(
            and_op=True,
            limit=limit,
            offset=0,
            order_by_rules=[('C.timestamp', True)],  # order by ascending timestamp
        )
        filter_query.filters = [DBTransactionsPendingDecodingFilter(
            and_op=True,
            mappings_table_name='evm_tx_mappings',
            chain_id=chain_id,
        )]
        return filter_query


class SolanaTransactionsNotDecodedFilterQuery(DBFilterQuery):

    @classmethod
    def make(
            cls: type[SolanaTransactionsNotDecodedFilterQuery],
            limit: int | None = None,
    ) -> SolanaTransactionsNotDecodedFilterQuery:
        filter_query = cls.create(
            and_op=True,
            limit=limit,
            offset=0,
            order_by_rules=[('C.block_time', True)],  # order by ascending timestamp
        )
        filter_query.filters = [DBTransactionsPendingDecodingFilter(
            and_op=True,
            mappings_table_name='solana_tx_mappings',
        )]
        return filter_query


class AccountingRulesFilterQuery(DBFilterQuery):
    """Filter accounting rules using pagination by type, subtype and counterparty.

    If `custom_rule_handling` is 'only', filter only rules that apply to specific event IDs.
    If `custom_rule_handling` is 'exclude', filter only rules that do not apply to specific event IDs.
    If `event_ids` is provided, custom_rule_handling cannot be 'only' or 'exclude' (they are mutually exclusive).
    """  # noqa: E501

    @classmethod
    def make(
            cls: type[AccountingRulesFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            event_types: list[HistoryEventType] | None = None,
            event_subtypes: list[HistoryEventSubType] | None = None,
            counterparties: list[str | None] | None = None,
            identifiers: list[int] | None = None,
            custom_rule_handling: Literal['all', 'only', 'exclude'] = 'all',
            event_ids: list[int] | None = None,
    ) -> AccountingRulesFilterQuery:
        if order_by_rules is None:
            order_by_rules = [('accounting_rules.identifier', False)]

        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        filters: list[DBFilter] = []
        if event_types is not None:
            filters.append(DBMultiStringFilter(
                and_op=True,
                column='type',
                values=[x.serialize() for x in event_types],
                operator='IN',
            ))
        if event_subtypes is not None:
            filters.append(DBMultiStringFilter(
                and_op=True,
                column='subtype',
                values=[x.serialize() for x in event_subtypes],
                operator='IN',
            ))
        if counterparties is not None:
            non_null_counterparties = []
            has_null = False
            for counterparty in counterparties:
                if counterparty is None:
                    has_null = True
                    continue
                non_null_counterparties.append(counterparty)

            if has_null:
                non_null_counterparties.append('NONE')
            if len(non_null_counterparties) != 0:
                filters.append(DBMultiStringFilter(
                    and_op=True,
                    column='counterparty',
                    values=non_null_counterparties,
                    operator='IN',
                ))
        if identifiers is not None:
            filters.append(DBMultiIntegerFilter(
                and_op=True,
                column='accounting_rules.identifier',
                values=identifiers,
            ))
        if custom_rule_handling != 'all':
            filters.append(DBEqualsFilter(
                and_op=True,
                column='is_event_specific',
                value=0 if custom_rule_handling == 'exclude' else 1,
            ))
        if event_ids is not None:
            filters.append(DBAccountingRuleEventIdFilter(
                and_op=True,
                values=event_ids,
            ))

        filter_query.filters = filters
        return filter_query


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBDataIssueManualResolutionFilter(DBFilter):
    """Matches data issues whose payload records a manual confirmation (`resolution.manual`)."""

    def prepare(self) -> tuple[list[str], list[Any]]:
        return ["json_extract(payload_json, '$.resolution.manual') = 1"], []


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DataIssuesFilterQuery(DBFilterQuery):
    """Filter query for data issues inbox rows."""

    @classmethod
    def make(
            cls,
            and_op: bool = True,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            states: Sequence[str] | None = None,
            kinds: Sequence[str] | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_label: str | None = None,
            asset: Asset | None = None,
            manual_only: bool = False,
    ) -> Self:
        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=(('ts_start', False), ('id', False)),
        )
        filters: list[DBFilter] = []
        if manual_only is True:
            filters.extend((
                DBEqualsFilter(and_op=True, column='state', value='resolved'),
                DBDataIssueManualResolutionFilter(and_op=True),
            ))
        elif states is not None and len(states) != 0:
            filters.append(DBMultiStringFilter(and_op=True, column='state', values=states))
        if kinds is not None and len(kinds) != 0:
            filters.append(DBMultiStringFilter(and_op=True, column='kind', values=kinds))
        if location is not None:
            filters.append(DBLocationFilter(and_op=True, location=location, scope=location_scope))
        if location_label is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='location_label',
                value=location_label,
            ))
        if asset is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='asset',
                value=asset.resolve_swapped_for().identifier,
            ))
        if from_ts is not None:
            filters.append(DBTimestampFilter(
                and_op=True,
                from_ts=from_ts,
                scaling_factor=FVal(1000),  # ts_end is stored in MS
                timestamp_field='ts_end',
            ))
        if to_ts is not None:
            filters.append(DBTimestampFilter(
                and_op=True,
                to_ts=to_ts,
                scaling_factor=FVal(1000),  # ts_start is stored in MS
                timestamp_field='ts_start',
            ))

        filter_query.filters = filters
        return filter_query


class PaginatedFilterQuery(DBFilterQuery):
    """Filter for queries that only require pagination"""

    @classmethod
    def make(
            cls,
            and_op: bool = True,
            limit: int | None = None,
            offset: int | None = None,
            order_by_rules: Sequence[OrderByRule] | None = None,
    ) -> PaginatedFilterQuery:
        if order_by_rules is None:
            order_by_rules = [('identifier', False)]

        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        filter_query.filters = []
        return filter_query


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class SolanaTransactionsFilterQuery(DBFilterQuery, FilterWithTimestamp):
    """Filter query for Solana transactions.
    If `signature` is provided, other filter parameters (timestamp, success) are ignored.
    """

    @classmethod
    def make(
            cls: type[SolanaTransactionsFilterQuery],
            and_op: bool = True,
            order_by_rules: Sequence[OrderByRule] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            signature: Signature | None = None,
            success: bool | None = None,
    ) -> SolanaTransactionsFilterQuery:
        """May raise:
        - InvalidFilter for invalid combination of filters
        """
        if order_by_rules is None:
            order_by_rules = [('block_time', True)]

        filter_query = cls.create(
            and_op=and_op,
            limit=limit,
            offset=offset,
            order_by_rules=order_by_rules,
        )
        # Create the timestamp filter so that from/to ts works. But add it only if needed
        filter_query.timestamp_filter = DBTimestampFilter(
            and_op=True,
            from_ts=from_ts,
            to_ts=to_ts,
            timestamp_field='block_time',
        )
        filters: list[DBFilter] = []
        if signature is not None:  # signature means single result so make it as single filter
            filters.append(DBEqualsFilter(and_op=True, column='signature', value=signature.to_bytes()))  # noqa: E501
        else:
            filters.append(filter_query.timestamp_filter)
            if success is not None:
                filters.append(DBEqualsFilter(and_op=True, column='success', value=int(success)))

        filter_query.filters = filters
        return filter_query


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class HistoricalBalancesFilterQuery(DBFilterQuery, FilterWithTimestamp):
    """Filter query for historical balances over event_metrics."""

    unprocessed_where_clause: str = ''
    unprocessed_bindings: list[Any] = field(default_factory=list)

    @classmethod
    def make(
            cls,
            and_op: bool = True,
            timestamp: Timestamp | None = None,
            from_timestamp: Timestamp | None = None,
            asset: Asset | None = None,
            location: LocationIdentifier | None = None,
            location_scope: LocationScope = LocationScope.EXACT,
            location_label: str | None = None,
            protocol: str | None = None,
    ) -> Self:
        filter_query = cls.create(
            and_op=and_op,
            limit=None,
            offset=None,
        )
        filters: list[DBFilter] = []
        unprocessed_clauses: list[str] = []
        unprocessed_bindings: list[Any] = []

        filter_query.timestamp_filter = DBTimestampFilter(
            and_op=True,
            from_ts=from_timestamp,
            to_ts=timestamp,
            scaling_factor=(scaling_factor := FVal(1000)),  # timestamps are in MS
            timestamp_field='timestamp',
        )
        filters.append(filter_query.timestamp_filter)
        if from_timestamp is not None:
            unprocessed_clauses.append('timestamp >= ?')
            unprocessed_bindings.append((from_timestamp * scaling_factor).to_int(exact=False))
        if timestamp is not None:
            unprocessed_clauses.append('timestamp <= ?')
            unprocessed_bindings.append((timestamp * scaling_factor).to_int(exact=False))

        if asset is not None:
            asset_filter = DBEqualsFilter(
                and_op=True,
                column='asset',
                value=asset.resolve_swapped_for().identifier,
                alias='em',
            )
            filters.append(asset_filter)
            unprocessed_clauses.append('asset = ?')
            unprocessed_bindings.append(asset.identifier)

        if location is not None:
            filters.append(location_filter := DBLocationFilter(
                and_op=True,
                location=location,
                scope=location_scope,
            ))
            location_clauses, location_bindings = location_filter.prepare()
            unprocessed_clauses.extend(location_clauses)
            unprocessed_bindings.extend(location_bindings)

        if location_label is not None:
            label_filter = DBEqualsFilter(
                and_op=True,
                column='location_label',
                value=location_label,
                alias='em',
            )
            filters.append(label_filter)
            unprocessed_clauses.append('location_label = ?')
            unprocessed_bindings.append(location_label)

        # protocol filter only goes in main query, not in unprocessed check
        if protocol is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='protocol',
                value=protocol,
                alias='em',
            ))

        filter_query.filters = filters
        filter_query.unprocessed_where_clause = ' AND '.join(unprocessed_clauses)
        filter_query.unprocessed_bindings = unprocessed_bindings
        return filter_query

    def prepare(
            self,
            with_pagination: bool = False,
            with_order: bool = False,
            with_group_by: bool = False,
            without_ignored_asset_filter: bool = False,
            extra_conditions: list[tuple[str, list[Any]]] | None = None,
            prepared_conditions: tuple[list[str], list[str], list[Any]] | None = None,
    ) -> tuple[str, list[Any]]:
        """Prepare filters for the event_metrics query.

        Overrides parent to return filter string with AND (not WHERE) since the query
        already has a WHERE clause.
        """
        filter_str, bindings = super().prepare(
            with_pagination=with_pagination,
            with_order=with_order,
            with_group_by=with_group_by,
            without_ignored_asset_filter=without_ignored_asset_filter,
            extra_conditions=extra_conditions,
            prepared_conditions=prepared_conditions,
        )
        if filter_str.startswith('WHERE '):
            filter_str = 'AND ' + filter_str[6:]

        return filter_str, bindings


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBInternalTxConflictsFailedFilter(DBFilter):
    """Filter for rows that have a recorded failed retry."""
    failed: bool = False

    def prepare(self) -> tuple[list[str], list[Any]]:
        if not self.failed:
            return [], []

        return [
            'c.last_retry_ts IS NOT NULL AND c.last_error IS NOT NULL',
        ], []


INTERNAL_TX_CONFLICTS_JOIN: Final = (
    'LEFT JOIN evm_transactions et '
    'ON et.tx_hash = c.transaction_hash AND et.chain_id = c.chain '
)


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBNullSafeTimestampFilter(DBTimestampFilter):
    """Timestamp filter that also includes rows where the timestamp is NULL.

    Useful for LEFT JOIN queries where the joined table may not have a matching row.
    """

    def prepare(self) -> tuple[list[str], list[Any]]:
        filters, bindings = super().prepare()
        if len(filters) == 0:
            return [], []

        timestamp_field = self.timestamp_field or 'timestamp'
        null_safe = f'({timestamp_field} IS NULL OR ({" AND ".join(filters)}))'
        return [null_safe], bindings


INTERNAL_TX_CONFLICTS_COLUMN_MAP: Final = {
    'chain': 'c.chain',
    'tx_hash': 'c.transaction_hash',
    'timestamp': 'et.timestamp',
    'action': 'c.action',
    'repull_reason': 'c.repull_reason',
    'redecode_reason': 'c.redecode_reason',
    'last_retry_ts': 'c.last_retry_ts',
    'last_error': 'c.last_error',
}


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class InternalTxConflictsFilterQuery(DBFilterQuery, FilterWithTimestamp):

    @classmethod
    def make(
            cls: type[InternalTxConflictsFilterQuery],
            from_ts: Timestamp,
            to_ts: Timestamp,
            tx_hash: EVMTxHash | None = None,
            chain_id: ChainID | None = None,
            fixed: bool = False,
            failed: bool = False,
            limit: int | None = None,
            offset: int | None = None,
            order_by_rules: Sequence[tuple[str, bool]] | None = None,
    ) -> InternalTxConflictsFilterQuery:
        if order_by_rules is not None:
            resolved_rules = []
            for attr, asc in order_by_rules:
                if attr not in INTERNAL_TX_CONFLICTS_COLUMN_MAP:
                    raise InvalidFilter(
                        f'Invalid order_by attribute {attr}. '
                        f'Valid values: {", ".join(INTERNAL_TX_CONFLICTS_COLUMN_MAP)}',
                    )
                resolved_rules.append((INTERNAL_TX_CONFLICTS_COLUMN_MAP[attr], asc))
        else:
            resolved_rules = [('c.chain', True), ('c.transaction_hash', True)]

        filter_query = cls.create(
            and_op=True,
            limit=limit if limit is not None else (-1 if offset is not None else None),
            offset=offset if offset is not None else (0 if limit is not None else None),
            order_by_rules=resolved_rules,
        )
        filter_query.timestamp_filter = DBNullSafeTimestampFilter(
            and_op=True,
            from_ts=from_ts,
            to_ts=to_ts,
            timestamp_field='et.timestamp',
        )
        filters: list[DBFilter] = [
            DBEqualsFilter(
                and_op=True,
                column='fixed',
                value=int(fixed),
                alias='c',
            ),
            filter_query.timestamp_filter,
        ]
        if tx_hash is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='transaction_hash',
                value=tx_hash,
                alias='c',
            ))
        if chain_id is not None:
            filters.append(DBEqualsFilter(
                and_op=True,
                column='chain',
                value=chain_id.serialize_for_db(),
                alias='c',
            ))
        if failed:
            filters.append(
                DBInternalTxConflictsFailedFilter(and_op=True, failed=True),
            )
        filter_query.filters = filters
        return filter_query
