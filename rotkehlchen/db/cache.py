import json
from typing import TYPE_CHECKING, Any, Final, TypedDict, Unpack, overload

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.db.constants import EXTRAINTERNALTXPREFIX
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.types import BTCAddress, ChecksumEvmAddress, SolanaAddress, Timestamp
from rotkehlchen.utils.misc import ts_now_in_ms
from rotkehlchen.utils.mixins.enums import Enum

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.db.drivers.sqlite import DBCursor

POSITION_PRICE_PREFIX: Final = 'position_price_'
IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX: Final = 'ignored_ced_'


class DBCacheStatic(Enum):
    """It contains all the keys that don't depend on a variable
    that can be stored in the `key_value_cache` table"""
    LAST_BALANCE_SAVE: Final = 'last_balance_save'
    LAST_DATA_UPLOAD_TS: Final = 'last_data_upload_ts'
    # When this device last uploaded or restored a premium backup in the current format.
    # Once set, a legacy format backup from the server is refused.
    LAST_PREMIUM_BACKUP_V1_SYNC_TS: Final = 'last_premium_backup_v1_sync_ts'
    # When the user password was last changed, while the server backup still uses the old
    # password. Reset to zero after a successful premium backup upload.
    PREMIUM_BACKUP_PASSWORD_CHANGE_TS: Final = 'premium_backup_password_change_ts'
    # When the current streak of failed premium backup uploads began, while the local DB holds
    # writes that no backup has. Absent once an upload succeeds or nothing is at risk.
    LAST_DATA_UPLOAD_FAILURE_TS: Final = 'last_data_upload_failure_ts'
    # The `UploadFailureReason` of the latest failure in that streak.
    LAST_DATA_UPLOAD_FAILURE_REASON: Final = 'last_data_upload_failure_reason'
    # The `last_write_ts` of the DB the server backup holds, set when this device uploads or
    # restores it and zeroed when the backup is deleted. Writes after it are in no backup.
    LAST_BACKED_UP_WRITE_TS: Final = 'last_backed_up_write_ts'
    LAST_DATA_UPDATES_TS: Final = 'last_data_updates_ts'
    LAST_DATA_UPDATES_FAILED_TS: Final = 'last_data_updates_failed_ts'
    LAST_OWNED_ASSETS_UPDATE: Final = 'last_owned_assets_update'
    LAST_EVM_ACCOUNTS_DETECT_TS: Final = 'last_evm_accounts_detect_ts'
    # JSON of EVM activity checks that failed recoverably and should be retried soon
    EVM_ACCOUNTS_DETECT_RETRIES: Final = 'evm_accounts_detect_retries'
    LAST_SPAM_ASSETS_DETECT_KEY: Final = 'last_spam_assets_detect_key'
    LAST_AUGMENTED_SPAM_ASSETS_DETECT_KEY: Final = 'last_augmented_spam_assets_detect_key'
    LAST_ETH2_EVENTS_PROCESSING_TS: Final = 'last_eth2_events_processing_ts'
    LAST_WITHDRAWALS_EXIT_QUERY_TS: Final = 'last_withdrawals_exit_query_ts'
    LAST_MONERIUM_QUERY_TS: Final = 'last_monerium_query_ts'
    LAST_AAVE_V3_ASSETS_UPDATE: Final = 'last_aave_v3_assets_update'
    LAST_DELETE_PAST_CALENDAR_EVENTS: Final = 'last_delete_past_calendar_events'
    LAST_CREATE_REMINDER_CHECK_TS: Final = 'last_create_reminder_check_ts'
    LAST_GRAPH_DELEGATIONS_CHECK_TS: Final = 'last_graph_delegations_check_ts'
    LAST_GNOSISPAY_QUERY_TS: Final = 'last_gnosispay_query_ts'
    GNOSIS_PAY_SAFE_MIGRATION: Final = 'gnosis_pay_safe_migration'
    LAST_SPARK_ASSETS_UPDATE: Final = 'last_spark_assets_update'
    LAST_DB_UPGRADE: Final = 'last_db_upgrade'
    LAST_TOKEN_DETAILS_RETRY_TS: Final = 'last_token_details_retry_ts'
    LAST_NFT_METADATA_UPDATE_TS: Final = 'last_nft_metadata_update_ts'
    LAST_NFT_FLOOR_PRICE_UPDATE_TS: Final = 'last_nft_floor_price_update_ts'
    DOCKER_DEVICE_INFO: Final = 'docker_device_info'
    MONERIUM_OAUTH_CREDENTIALS: Final = 'monerium_oauth_credentials'
    # Earliest timestamp from which balance caches are stale due to event modifications.
    # When events are added/edited/deleted, balances must be recalculated from this point.
    STALE_BALANCES_FROM_TS: Final = 'stale_balances_from_ts'
    # Timestamp when events were last modified. Used to detect concurrent modifications
    # during historical balance processing.
    STALE_BALANCES_MODIFICATION_TS: Final = 'stale_balances_modification_ts'
    # Present from the first committed metrics batch until the stops are finalized.
    INCOMPLETE_BALANCE_METRICS: Final = 'incomplete_balance_metrics'
    LAST_HISTORICAL_BALANCE_PROCESSING_TS: Final = 'last_historical_balance_processing_ts'
    # The `HISTORICAL_BALANCES_CALCULATION_VERSION` that stored historical balances were
    # computed with
    HISTORICAL_BALANCES_CALCULATION_VERSION: Final = 'historical_balances_calculation_version'
    # Serialized `single_exchange_labels` map used during the last historical balance pass.
    # A change forces a full rebuild so previously merged or split NULL-labeled exchange rows
    # stay equivalent to a cold rebuild.
    HISTORICAL_BALANCE_SINGLE_EXCHANGE_LABELS: Final = 'historical_balance_single_exchange_labels'
    # Effective replacements used to detect a redirected or removed token upgrade.
    HISTORICAL_BALANCE_ASSET_REPLACEMENTS: Final = 'historical_balance_asset_replacements'
    # Global rebasing flags last applied to this user database.
    HISTORICAL_BALANCE_REBASING_ASSETS: Final = 'historical_balance_rebasing_assets'
    # Cost basis counterparts of the three balance markers above. They are separate so that
    # a cost basis method change only invalidates cost basis and not balances.
    STALE_COST_BASIS_FROM_TS: Final = 'stale_cost_basis_from_ts'
    STALE_COST_BASIS_MODIFICATION_TS: Final = 'stale_cost_basis_modification_ts'
    LAST_COST_BASIS_PROCESSING_TS: Final = 'last_cost_basis_processing_ts'
    LAST_COST_BASIS_FAILURE_TS: Final = 'last_cost_basis_failure_ts'
    # Earliest matching window expiry in seconds, or zero to recheck all after a setting change.
    NEXT_UNMATCHED_TRANSFER_CHECK_TS: Final = 'next_unmatched_transfer_check_ts'
    # Transient FailureCause ('rate_limited' or 'network') recorded when cost basis processing
    # stops early due to price oracle failures and waits for the next retry. Cleared on completion.
    COST_BASIS_STALLED_REASON: Final = 'cost_basis_stalled_reason'
    # Unix timestamp when the current transient stall began (preserved across stalled retries,
    # cleared on completion, hard failure, or cost basis wipe).
    COST_BASIS_STALLED_SINCE: Final = 'cost_basis_stalled_since'
    # How far a cost basis pass that has not finished got: the rows of events before this
    # timestamp are its own. It only holds while the cost basis modification marker is still the
    # one the pass started with, which is stored along with it.
    COST_BASIS_PASS_PROCESSED_TS: Final = 'cost_basis_pass_processed_ts'
    COST_BASIS_PASS_MODIFICATION_TS: Final = 'cost_basis_pass_modification_ts'
    # Map validated transfer signatures to their earliest leg. French portfolio accounting
    # stores one aggregate fingerprint and uses its in-memory batches for append boundaries.
    COST_BASIS_MATCH_SNAPSHOT: Final = 'cost_basis_match_snapshot'
    # Monotonic invalidation marker for cached validated transfer components.
    # Bumped when match links or existing history events change so incremental passes that only
    # append new events can reuse validated historical matches without reloading every endpoint.
    COST_BASIS_MATCH_CACHE_VERSION: Final = 'cost_basis_match_cache_version'
    # Digest of GlobalDB asset collection mappings (`multiasset_mappings`) last validated for
    # materialized cost-basis matches. Checked before an early return so collection updates also
    # rewind affected materialized rows.
    COST_BASIS_COLLECTIONS_REVISION: Final = 'cost_basis_collections_revision'
    # The `COST_BASIS_CALCULATION_VERSION` that the materialized cost basis was computed with
    COST_BASIS_CALCULATION_VERSION: Final = 'cost_basis_calculation_version'
    # Recheck profiles predating the stored Aave V2 withdrawal principal and interest split.
    AAVE_V2_SUPPLY_MIGRATION_TS: Final = 'aave_v2_supply_split_migration_ts'
    # When existing receipts were checked for missing acquisition-date provenance.
    LOT_DATES_MIGRATION_TS: Final = 'transfer_lot_dates_migration_ts'
    # When existing history was checked for wrapped conversions priced as purchases.
    WRAPPED_CONVERSIONS_MIGRATION_TS: Final = 'wrapped_conversions_migration_ts'
    # When existing transfer rows were checked for non-conserving fee allocations.
    SPLIT_TRANSFER_FEES_MIGRATION_TS: Final = 'split_transfer_fees_migration_ts'
    # Serialized `single_exchange_labels` map used during the last cost basis pass.
    # A change forces a full rebuild so previously merged or split NULL-labeled exchange rows
    # stay equivalent to a cold rebuild.
    COST_BASIS_SINGLE_EXCHANGE_LABELS: Final = 'cost_basis_single_exchange_labels'
    # The id of the last manual historical price change, recorded in the global DB, that
    # this profile's cost basis was invalidated for
    LAST_MANUAL_PRICE_CHANGE_ID: Final = 'last_manual_price_change_id'
    LAST_DATA_ISSUE_REMEDIATION_TS: Final = 'last_data_issue_remediation_ts'
    LAST_CURRENT_BALANCE_DETECTION_TS: Final = 'last_current_balance_detection_ts'
    PENDING_DETECTION_FROM_TS: Final = 'pending_detection_from_ts'
    CURRENT_BALANCE_DETECTION_CURSOR: Final = 'current_balance_detection_cursor'
    LAST_INTERNAL_TX_CONFLICTS_REPULL_TS: Final = 'last_internal_tx_conflicts_repull_ts'
    BEACONCHAIN_VALIDATOR_QUERY_LIMIT: Final = 'beaconchain_validator_query_limit'
    ETHERSCAN_API_KEY_TIER: Final = 'etherscan_api_key_tier'
    ACCOUNTING_RULE_DEFAULTS: Final = 'accounting_rule_defaults'


class LabeledLocationIdArgsType(TypedDict):
    """Type of kwargs, used to get the value of `DBCacheDynamic.LAST_QUERY_TS` and `DBCacheDynamic.LAST_BLOCK_ID`"""  # noqa: E501
    location: str
    location_name: str
    account_id: str


class ConnectionArgsType(TypedDict):
    """Type of kwargs of the caches of one connection, such as `DBCacheDynamic.BANK_SESSION`"""
    connection: str


class ConnectionAccountArgsType(ConnectionArgsType):
    """Type of kwargs of the per account caches of one connection, such as
    `DBCacheDynamic.CONNECTION_LAST_QUERY_TS`"""
    account_id: str


class AddressArgType(TypedDict):
    """Type of kwargs for dynamic caches keyed by a blockchain address."""
    address: ChecksumEvmAddress | BTCAddress | SolanaAddress


class BlockchainArgType(TypedDict):
    """Type of kwargs, used to get the value of `LAST_BLOCKCHAIN_BALANCES_QUERY_TS`"""
    blockchain: str


class BlockchainAddressArgType(TypedDict):
    """Type of kwargs, used to get the value of `LAST_ADDRESS_BALANCES_QUERY_TS`"""
    blockchain: str
    address: str


class IndexArgType(TypedDict):
    """Type of kwargs, used to get the value of `DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS`"""
    index: int


class ExtraTxArgType(TypedDict):
    """Type of kwargs, used to get the value of `DBCacheDynamic.EXTRA_INTERNAL_TX`"""
    chain_id: int
    # Receiver is optional since in at least one decoder (rainbow) the receiver address
    # of the needed internal transaction is unknown.
    receiver: ChecksumEvmAddress | None
    tx_hash: str  # using str instead of EVMTxHash because DB schema is in TEXT


class BinancePairLastTradeArgsType(ConnectionArgsType):
    """Type of kwargs used for Binance pair-specific progress caches."""
    queried_pair: str


class CustomizedEventOriginalArgType(TypedDict):
    """Type of kwargs for `DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX`"""
    group_identifier: str
    sequence_index: int


class SignatureArgType(TypedDict):
    """Type of kwargs for `DBCacheDynamic.SOLANA_TX_PRE_WSOL_BALANCES`"""
    signature: str


def _deserialize_int_from_str(value: str) -> int | None:
    return int(value)


def _deserialize_timestamp_from_str(value: str) -> Timestamp | None:
    return Timestamp(int(value))


def _deserialize_solana_token_account_from_str(value: str) -> tuple[SolanaAddress, SolanaAddress] | None:  # noqa: E501
    """Deserialize cached token account data as (owner, mint) tuple from comma-separated string."""
    try:
        owner, mint = value.split(',')
        return SolanaAddress(owner), SolanaAddress(mint)
    except ValueError:
        return None


def _deserialize_solana_pre_wsol_balances_from_str(value: str) -> dict[SolanaAddress, int] | None:
    """Deserialize cached pre-tx WSOL ATA lamport balances from JSON."""
    try:
        data = json.loads(value)
        if not isinstance(data, dict):
            return None
        return {SolanaAddress(k): int(v) for k, v in data.items()}
    except (ValueError, TypeError):
        return None


class DBCacheDynamic(Enum):
    """It contains all the formattable keys that depend on a variable
    that can be stored in the `key_value_cache` table.

    The keys of a connection start with its identifier followed by an underscore, see
    `connection_cache_prefix`, so that removing a connection can drop all of them.
    """
    LAST_CRYPTOTX_OFFSET: Final = '{connection}_last_cryptotx_offset', _deserialize_int_from_str
    BANK_SESSION: Final = '{connection}_bank_session', lambda x: x  # opaque connector session blob
    CONNECTION_LAST_QUERY_TS: Final = '{connection}_{account_id}_last_query_ts', _deserialize_timestamp_from_str  # noqa: E501
    LAST_QUERY_ID: Final = '{connection}_{account_id}_last_query_id', lambda x: x  # return it as is, a string  # noqa: E501
    LAST_QUERY_TS: Final = '{location}_{location_name}_{account_id}_last_query_ts', _deserialize_timestamp_from_str  # noqa: E501
    LAST_BLOCK_ID: Final = '{location}_{location_name}_{account_id}_last_block_id', _deserialize_int_from_str  # noqa: E501
    WITHDRAWALS_TS: Final = 'ethwithdrawalsts_{address}', _deserialize_timestamp_from_str
    WITHDRAWALS_IDX: Final = 'ethwithdrawalsidx_{address}', _deserialize_int_from_str
    EXTRA_INTERNAL_TX: Final = f'{EXTRAINTERNALTXPREFIX}_{{chain_id}}_{{receiver}}_{{tx_hash}}', string_to_evm_address  # noqa: E501
    LAST_PRODUCED_BLOCKS_QUERY_TS: Final = 'last_produced_blocks_query_ts_{index}', _deserialize_timestamp_from_str  # noqa: E501
    BINANCE_PAIR_LAST_ID: Final = '{connection}_{queried_pair}', _deserialize_int_from_str
    BINANCE_PAIR_LAST_QUERY_TS: Final = '{connection}_{queried_pair}_last_query_ts', _deserialize_timestamp_from_str  # noqa: E501
    LAST_BTC_TX_BLOCK: Final = 'last_btc_tx_block_{address}', _deserialize_int_from_str
    LAST_BCH_TX_BLOCK: Final = 'last_bch_tx_block_{address}', _deserialize_int_from_str
    LINEA_AIRDROP_ALLOCATION: Final = 'linea_airdrop_allocation_{address}', lambda x: x
    ZKSYNC_LITE_BALANCES_CLAIMED: Final = 'zksync_lite_balances_claimed_{address}', _deserialize_int_from_str  # noqa: E501
    ZKSYNC_LITE_ELIGIBILITY: Final = 'zksync_lite_eligibility_{address}', lambda x: x
    ZKSYNC_LITE_HISTORY_SYNCED: Final = 'zksync_lite_history_synced_{address}', _deserialize_int_from_str  # noqa: E501
    SOLANA_TOKEN_ACCOUNT: Final = 'solana_token_account_{address}', _deserialize_solana_token_account_from_str  # noqa: E501
    SOLANA_TX_PRE_WSOL_BALANCES: Final = 'solana_tx_pre_wsol_balances_{signature}', _deserialize_solana_pre_wsol_balances_from_str  # noqa: E501
    SOLANA_PENDING_SIGNATURES: Final = 'solana_pending_signatures_{address}', lambda x: x
    SOLANA_TX_BACKFILL_FROM_SLOT: Final = 'solana_tx_backfill_from_slot_{address}', _deserialize_int_from_str  # noqa: E501
    SOLANA_TX_BACKFILL_FAILED_ATTEMPTS: Final = 'solana_tx_backfill_failed_attempts_{address}', _deserialize_int_from_str  # noqa: E501
    CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX: Final = 'customized_event_original_{group_identifier}_{sequence_index}', _deserialize_int_from_str  # noqa: E501
    LAST_BLOCKCHAIN_BALANCES_QUERY_TS: Final = (
        '{blockchain}_last_balances_query_ts',
        _deserialize_timestamp_from_str,
    )
    # unlike the chain-wide timestamp, this one is set only for the addresses a refresh covered
    LAST_ADDRESS_BALANCES_QUERY_TS: Final = (
        'address_balances_query_ts_{blockchain}_{address}',
        _deserialize_timestamp_from_str,
    )
    # identifier of the last token of the chain the details retry task went through
    TOKEN_DETAILS_RETRY_CURSOR: Final = '{blockchain}_token_details_retry_cursor', lambda x: x

    @overload
    def get_db_key(self, **kwargs: Unpack[ConnectionArgsType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[ConnectionAccountArgsType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[LabeledLocationIdArgsType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[BinancePairLastTradeArgsType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[AddressArgType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[BlockchainArgType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[BlockchainAddressArgType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[ExtraTxArgType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[IndexArgType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[CustomizedEventOriginalArgType]) -> str:
        ...

    @overload
    def get_db_key(self, **kwargs: Unpack[SignatureArgType]) -> str:
        ...

    def get_db_key(self, **kwargs: Any) -> str:
        """Get the key that is used in the DB schema for the given kwargs.

        May Raise KeyError if incompatible kwargs are passed. Pass the kwargs according to the
        supported overloads only. The potential KeyError is handled by type checking. It is
        considered a programming error and it is not handled explicitly."""
        return self.value[0].format(**kwargs)

    @property
    def deserialize_callback(self) -> Callable[[str], int | Timestamp | ChecksumEvmAddress | None]:
        return self.value[1]


_KEEP_EARLIEST_TS: Final = (
    'ON CONFLICT(name) DO UPDATE SET value = excluded.value '
    'WHERE CAST(key_value_cache.value AS INTEGER) > CAST(excluded.value AS INTEGER)'
)
_ADVANCE_VERSION: Final = (
    'ON CONFLICT(name) DO UPDATE SET value = CAST('
    'MAX(CAST(key_value_cache.value AS INTEGER) + 1, CAST(excluded.value AS INTEGER)) AS TEXT)'
)


def track_history_event_deletions(write_cursor: DBCursor) -> None:
    """Invalidate accounting in the deleting transaction, even for direct SQL and reused IDs.

    All user DB writes share one connection. Temporary triggers on that writer cover
    committed batches and incremental opening balances without rescanning past events before
    each profit adjustment. The regular deletion helper also accounts for linked events.
    """
    now_ms = "CAST(unixepoch('subsec') * 1000 AS INTEGER)"
    # A cascade loses the issue range used by _earliest_straddling_group_ts(). The
    # anchor has the lowest ID, but an earlier leg can survive its deletion. Widen
    # only cost basis here. The parent deletion below advances the version markers.
    write_cursor.execute(
        'CREATE TEMP TRIGGER IF NOT EXISTS track_deleted_swap_anchors '
        'AFTER DELETE ON main.data_issues '
        f"WHEN OLD.kind = '{IssueKind.INCOMPLETE_SWAP}' AND OLD.ts_start < OLD.ts_end "
        'AND OLD.event_identifier IS NOT NULL '
        'AND NOT EXISTS (SELECT 1 FROM history_events WHERE identifier = OLD.event_identifier) '
        'BEGIN INSERT INTO key_value_cache(name, value) VALUES '
        f"('{DBCacheStatic.STALE_COST_BASIS_FROM_TS.value}', OLD.ts_start) "
        f'{_KEEP_EARLIEST_TS}; END',
    )
    write_cursor.execute(
        'CREATE TEMP TRIGGER IF NOT EXISTS track_history_event_deletions '
        'AFTER DELETE ON main.history_events BEGIN '
        'INSERT INTO key_value_cache(name, value) VALUES '
        f"('{DBCacheStatic.STALE_BALANCES_FROM_TS.value}', OLD.timestamp), "
        f"('{DBCacheStatic.STALE_COST_BASIS_FROM_TS.value}', OLD.timestamp) "
        f'{_KEEP_EARLIEST_TS}; '
        'INSERT INTO key_value_cache(name, value) VALUES '
        f"('{DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value}', {now_ms}), "
        f"('{DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value}', {now_ms}), "
        f"('{DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION.value}', {now_ms}) "
        f'{_ADVANCE_VERSION}; END',
    )


def mark_stale_from_ts(
        write_cursor: DBCursor,
        from_ts: int,
        include_balances: bool = True,
        include_cost_basis: bool = True,
) -> None:
    """Record stale processing markers and monotonically advance their modification timestamps.

    The `*_FROM_TS` keys only move backward (to the minimum timestamp); the `*_MODIFICATION_TS`
    keys always advance by at least 1 even within the same millisecond so an in-flight pass
    cannot miss a concurrent invalidation.
    """
    from_ts_keys: list[str] = []
    mod_ts_keys: list[str] = []
    if include_balances:
        from_ts_keys.append(DBCacheStatic.STALE_BALANCES_FROM_TS.value)
        mod_ts_keys.append(DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value)
    if include_cost_basis:
        from_ts_keys.append(DBCacheStatic.STALE_COST_BASIS_FROM_TS.value)
        mod_ts_keys.append(DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value)
    if len(from_ts_keys) == 0:
        return

    from_ts_str = str(from_ts)
    write_cursor.executemany(
        f'INSERT INTO key_value_cache(name, value) VALUES (?, ?) {_KEEP_EARLIEST_TS}',
        [(key, from_ts_str) for key in from_ts_keys],
    )
    now_str = str(ts_now_in_ms())
    write_cursor.executemany(
        f'INSERT INTO key_value_cache(name, value) VALUES (?, ?) {_ADVANCE_VERSION}',
        [(key, now_str) for key in mod_ts_keys],
    )


def bump_cost_basis_match_cache_version(write_cursor: DBCursor) -> None:
    """Monotonically advance the cached asset-movement-match invalidation marker."""
    now_str = str(ts_now_in_ms())
    write_cursor.execute(
        f'INSERT INTO key_value_cache(name, value) VALUES (?, ?) {_ADVANCE_VERSION}',
        (DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION.value, now_str),
    )


def invalidate_deleted_event_caches(write_cursor: DBCursor, from_ts: int) -> None:
    """A raw deletion can invalidate both passes and any matches involving the deleted events."""
    mark_stale_from_ts(write_cursor=write_cursor, from_ts=from_ts)
    bump_cost_basis_match_cache_version(write_cursor)
