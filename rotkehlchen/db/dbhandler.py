import json
import logging
import os
import re
import shutil
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from threading import Semaphore
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Unpack, cast, overload

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.cost_basis.lots import BasisSource, CostBasisDirection
from rotkehlchen.accounting.structures.balance import (
    Balance,
    BalanceSheet,
    BalanceType,
    ClaimEntry,
)
from rotkehlchen.api.websockets.typedefs import UserMessageEntry, WSMessageType
from rotkehlchen.assets.asset import Asset, EvmToken, Nft
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.types import AssetFlag, AssetType
from rotkehlchen.balances.manual import ManuallyTrackedBalance
from rotkehlchen.chain.accounts import (
    BlockchainAccountData,
    BlockchainAccounts,
    SingleBlockchainAccountData,
)
from rotkehlchen.chain.balances import BlockchainBalances
from rotkehlchen.chain.bitcoin.hdkey import HDKey
from rotkehlchen.chain.bitcoin.xpub import (
    XpubData,
    XpubDerivedAddressData,
    deserialize_derivation_path_for_db,
    deserialize_xpub_type_from_db,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    CPT_EIGENLAYER,
    EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
    EIGENPOD_MANAGER,
)
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.superfluid.constants import CPT_SUPERFLUID
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.chain.evm.liquidity_positions import POSITION_PREFIXES, is_liquidity_position
from rotkehlchen.chain.evm.types import NodeName, WeightedNode
from rotkehlchen.chain.gnosis.constants import BRIDGE_QUERIED_ADDRESS_PREFIX
from rotkehlchen.connections.types import (
    ConnectionIdentifier,
    ConnectorIdentifier,
    IntegrationConnection,
    connection_range_name,
)
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL, ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_ETH2, A_USD
from rotkehlchen.constants.limits import FREE_USER_NOTES_LIMIT
from rotkehlchen.constants.misc import CONTRACT_TAG_NAME, NFT_DIRECTIVE, USERDB_NAME
from rotkehlchen.constants.timing import HOUR_IN_SECONDS
from rotkehlchen.db.bitcointx import DBBitcoinTx
from rotkehlchen.db.cache import (
    POSITION_PRICE_PREFIX,
    AddressArgType,
    BinancePairLastTradeArgsType,
    BlockchainAddressArgType,
    BlockchainArgType,
    ConnectionAccountArgsType,
    ConnectionArgsType,
    DBCacheDynamic,
    DBCacheStatic,
    ExtraTxArgType,
    IndexArgType,
    LabeledLocationIdArgsType,
    SignatureArgType,
    bump_cost_basis_match_cache_version,
    mark_stale_from_ts,
    track_history_event_deletions,
)
from rotkehlchen.db.connections import DBConnections
from rotkehlchen.db.constants import (
    BINANCE_HISTORY_START_TS_KEY,
    BINANCE_MARKETS_KEY,
    COST_BASIS_CALCULATION_VERSION,
    COST_BASIS_SETTINGS,
    EVM_ACCOUNTS_DETAILS_LAST_QUERIED_TS,
    EVM_ACCOUNTS_DETAILS_TOKENS,
    EXTRAINTERNALTXPREFIX,
    HISTORICAL_BALANCES_CALCULATION_VERSION,
    HISTORY_MAPPING_KEY_STATE,
    KDF_ITER,
    KRAKEN_ACCOUNT_TYPE_KEY,
    KRAKEN_FUTURES_API_KEY_KEY,
    KRAKEN_FUTURES_API_SECRET_KEY,
    SQL_VARIABLE_CHUNK_SIZE,
    USER_CREDENTIAL_MAPPING_KEYS,
    VALUATION_EXCLUDED_ASSET_SETTING,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType, DBCursor
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.liquidity_pools import mark_lp_profit_stale
from rotkehlchen.db.locations import DBLocations
from rotkehlchen.db.misc import detect_sqlcipher_version, evaluate_integrity_check_rows
from rotkehlchen.db.pending_transactions import PendingTransactionsTracker
from rotkehlchen.db.schema import DB_SCRIPT_CREATE_TABLES
from rotkehlchen.db.settings import (
    DEFAULT_ASK_USER_UPON_SIZE_DISCREPANCY,
    DEFAULT_LAST_DATA_MIGRATION,
    DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
    DEFAULT_PREMIUM_SHOULD_SYNC,
    DEFAULT_TREAT_ETH2_AS_ETH,
    ROTKEHLCHEN_DB_VERSION,
    STRING_KEYS_REMOVE_IF_EMPTY,
    CachedSettings,
    DBSettings,
    ModifiableDBSettings,
    db_settings_from_dict,
    serialize_db_setting,
)
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.db.upgrade_manager import DBUpgradeManager
from rotkehlchen.db.utils import (
    TUPLE_TYPE_ENTRIES,
    DBAssetBalance,
    DBTupleType,
    LocationData,
    SingleDBAssetBalance,
    Tag,
    combine_asset_balances,
    db_tuple_to_str,
    deserialize_tags_from_db,
    form_query_to_filter_timestamps,
    get_query_chunks,
    insert_tag_mappings,
    is_valid_db_blockchain_account,
    protect_password_sqlcipher,
    replace_tag_mappings,
    str_to_bool,
    unlock_database,
)
from rotkehlchen.errors.api import (
    AuthenticationError,
    IncorrectApiKeyFormat,
    RotkehlchenPermissionError,
)
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import (
    DBUpgradeError,
    InputError,
    SystemPermissionError,
    TagConstraintError,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.constants import SUPPORTED_EXCHANGES, exchange_location
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.exchanges.kraken import KrakenAccountType
from rotkehlchen.exchanges.regions import EXCHANGE_REGIONS, REGION_KEY, ExchangeRegion
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.globaldb.utils import get_spam_asset_ids
from rotkehlchen.history.data_issues.bucket_state import (
    delete_balance_checks,
    get_evm_location_code,
    invalidate_swapped_asset_identities,
)
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.observations import (
    delete_wallet_observations,
    record_token_detection_observations,
)
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import (
    location_from_chain,
    location_from_chain_id,
)
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BINANCEUS,
    LOCATION_ETHEREUM,
    LOCATION_EXTERNAL,
    LOCATION_KRAKEN,
    LOCATION_SOLANA,
    LOCATION_TOTAL,
    LOCATION_ZKSYNC_LITE,
)
from rotkehlchen.locations.types import (
    ROOT_LOCATION_IDENTIFIER,
    LocationIdentifier,
    deserialize_location_identifier,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.premium.premium import PremiumCredentials
from rotkehlchen.serialization.deserialize import deserialize_hex_color_code, deserialize_timestamp
from rotkehlchen.types import (
    ADDRESSBOOK_BLOCKCHAIN_GROUP_PREFIX,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    EVM_CHAINS_WITH_TRANSACTIONS,
    SUPPORTED_BITCOIN_CHAINS,
    SUPPORTED_BITCOIN_CHAINS_TYPE,
    SUPPORTED_EVM_CHAINS,
    SUPPORTED_EVM_CHAINS_TYPE,
    SUPPORTED_EVM_EVMLIKE_CHAINS,
    SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
    SUPPORTED_EVMLIKE_CHAINS,
    SUPPORTED_EVMLIKE_CHAINS_TYPE,
    SUPPORTED_SUBSTRATE_CHAINS_TYPE,
    AnyBlockchainAddress,
    ApiKey,
    ApiSecret,
    BlockchainAddress,
    BTCAddress,
    ChainID,
    ChecksumEvmAddress,
    CostBasisMethod,
    EventMetricKey,
    ExchangeAuthCredentials,
    ExchangePurgeType,
    ExternalService,
    ExternalServiceApiCredentials,
    HexColorCode,
    ListOfBlockchainAddresses,
    PurgeableModuleName,
    SolanaAddress,
    SupportedBlockchain,
    Timestamp,
    UserNote,
)
from rotkehlchen.user_messages import (
    ROTKI_PREMIUM_SERVICE,
    AuthFailure,
    LocalDbProblem,
    UnknownAssetSeen,
)
from rotkehlchen.utils.data_structures import LRUCacheWithRemove
from rotkehlchen.utils.hashing import file_md5
from rotkehlchen.utils.misc import get_chunks, ts_ms_to_sec, ts_now
from rotkehlchen.utils.redaction import redact_url
from rotkehlchen.utils.serialization import rlk_jsondumps

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable, Mapping, Sequence

    from rotkehlchen.accounting.types import EventAccountingRuleStatus
    from rotkehlchen.chain.substrate.types import SubstrateAddress
    from rotkehlchen.db.filtering import UserNotesFilterQuery
    from rotkehlchen.globaldb.handler import GlobalDBState
    from rotkehlchen.history.price import Price
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

DBINFO_FILENAME = 'dbinfo.json'
# Legacy price:currency entries have no owner suffix.
_POSITION_PRICE_OWNER_FILTER: Final = (
    " AND (instr(value, '|') = 0 OR substr(value, instr(value, '|') + 1) = ?)"
)

# Tuples that contain first the name of a table and then the columns that
# reference assets ids. This is used to query all assets that a user has ever owned.
TABLES_WITH_ASSETS = (
    ('manually_tracked_balances', 'asset'),
    ('margin_positions', 'pl_currency', 'fee_currency'),
    ('timed_balances', 'currency'),
    ('history_events', 'asset'),
)

DB_BACKUP_RE = re.compile(r'(\d+)_rotkehlchen_db_v(\d+).backup')

EXCHANGE_TRADE_EVENT_TYPES: tuple[str, ...] = (
    HistoryEventType.TRADE.serialize(),
    HistoryEventType.MULTI_TRADE.serialize(),
)
EXCHANGE_ASSET_MOVEMENT_EVENT_TYPES: tuple[str, ...] = (
    HistoryEventType.EXCHANGE_TRANSFER.serialize(),
    HistoryEventType.EXCHANGE_ADJUSTMENT.serialize(),
)


# https://stackoverflow.com/questions/4814167/storing-time-series-data-relational-or-non
# http://www.sql-join.com/sql-join-types


class TimedBalanceRangeData(NamedTuple):
    """Asset-independent timed_balances timestamp data for a [from_ts, to_ts] range.

    Used by `_infer_zero_timed_balances`. Since it depends only on the time range and
    not on the asset, it can be computed once and reused across all assets of a
    collection instead of re-scanning timed_balances for every asset.
    """
    num_distinct_timestamps: int
    all_timestamps: tuple[Timestamp, ...]
    all_categories: tuple[str, ...]


class DBHandler:
    def __init__(
            self,
            user_data_dir: Path,
            password: str,
            msg_aggregator: MessagesAggregator,
            initial_settings: ModifiableDBSettings | None,
            sql_vm_instructions_cb: int,
            resume_from_backup: bool,
    ):
        """Database constructor

        May raise:
        - DBUpgradeError if the rotki DB version is newer than the software or
        there is a DB upgrade and there is an error or if the version is older
        than the one supported or if db is in a half-upgraded state and there is no backup.
        - AuthenticationError if SQLCipher version problems are detected
        - SystemPermissionError if the DB file's permissions are not correct
        - DBSchemaError if database schema is malformed
        """
        self.msg_aggregator = msg_aggregator
        self.user_data_dir = user_data_dir
        self.sql_vm_instructions_cb = sql_vm_instructions_cb
        self.sqlcipher_version = detect_sqlcipher_version()
        self.setting_to_default_type = {
            'version': (int, ROTKEHLCHEN_DB_VERSION),
            'last_write_ts': (int, Timestamp(0)),
            'premium_should_sync': (str_to_bool, DEFAULT_PREMIUM_SHOULD_SYNC),
            'main_currency': (Asset, A_USD),
            'ongoing_upgrade_from_version': (int, None),
            'last_data_migration': (int, DEFAULT_LAST_DATA_MIGRATION),
            'non_syncing_exchanges': (lambda data: frozenset(ConnectionIdentifier(x) for x in json.loads(data)), frozenset()),  # noqa: E501
            'beacon_rpc_endpoint': (str, None),
            'btc_mempool_api': (str, None),
            'ask_user_upon_size_discrepancy': (str_to_bool, DEFAULT_ASK_USER_UPON_SIZE_DISCREPANCY),  # noqa: E501
            'treat_eth2_as_eth': (str_to_bool, DEFAULT_TREAT_ETH2_AS_ETH),
            'negative_balance_dust_threshold': (FVal, DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD),
        }
        self.accounting_revision = 0
        self.conn: DBConnection = None  # type: ignore
        # Lock to make sure that 2 callers of get_or_create_evm_token do not go in at the same time
        self.get_or_create_token_lock = Semaphore()
        # A global token can be cached before its profile transaction commits. Keep
        # interrupted inserts pending so the next lookup retries them under the same lock.
        self.pending_token_identifiers: set[str] = set()
        self.match_asset_movements_lock = Semaphore()
        self.match_bridge_transactions_lock = Semaphore()
        self.processable_events_cache: LRUCacheWithRemove[
            tuple[tuple[int | None, str | None], int], EventAccountingRuleStatus,
        ]
        self.invalidate_rule_status_cache()
        self._ignored_asset_ids_cache: dict[bool, set[str]] = {}
        # Bumped on every cache invalidation. get_ignored_asset_ids snapshots it
        # before querying and skips the write-back if it changed in the meantime,
        # so an invalidation issued while a query is in flight cannot be
        # resurrected by that query's stale result. Same pattern as
        # CacheableMixIn.cache_flush_generation.
        self._ignored_assets_flush_generation = 0
        self._spam_sync_state: tuple[GlobalDBState, int] | None = None
        # Memoizes the unfiltered history_events (group) counts queried on every history
        # page load, keyed by group_by. Each value carries the write connection's
        # total_changes counter at query time: any DB write since then makes the entry
        # stale, so no write path needs to know about this cache to invalidate it.
        self._history_events_count_cache: dict[str | None, tuple[int, int]] = {}
        self._matched_group_reduction_cache: tuple[int, int] | None = None
        self._history_event_links_exist_cache: dict[HistoryEventLinkType, tuple[bool, int]] = {}
        self._history_events_ts_bounds_cache: tuple[int | None, int | None, int] | None = None
        self._unfiltered_history_events_count_cache: dict[
            tuple[bool, bool, bool, bool], tuple[int, int],
        ] = {}
        # tracks, in memory, which chains may have transactions pending receipt fetching or
        # decoding so the periodic scheduler can skip its full-table "is there work?" scans
        self.pending_txs_tracker = PendingTransactionsTracker()
        # Writers that can replace an already stored EVM transaction, its authorizations
        # or its fee invalidate outstanding decode batches before committing.
        self.evm_transaction_generation = 0
        # Indexed sync imports transactions itself. Only a purge invalidates its coverage.
        self.evm_transaction_purge_generation = 0
        self.password = password
        try:
            self._connect()
            self._check_unfinished_upgrades(resume_from_backup=resume_from_backup)
            fresh_db = self._run_actions_after_first_connection()
            # Mirroring assets on login must preserve a same-second edit after a backup.
            with self.conn.write_ctx(commit_ts=fresh_db or initial_settings is not None) as cursor:
                if initial_settings is not None:
                    self.set_settings(cursor, initial_settings)
                self.update_owned_assets_in_globaldb(cursor)
                self.sync_globaldb_assets(cursor)
        except BaseException:
            self.disconnect()
            raise

    def _check_unfinished_upgrades(self, resume_from_backup: bool) -> None:
        """
        Checks the database whether there are any not finished upgrades and automatically uses a
        backup if there are any. If no backup found, throws an error to the user
        """
        with self.conn.read_ctx() as cursor:
            try:
                ongoing_upgrade_from_version = self.get_setting(
                    cursor=cursor,
                    name='ongoing_upgrade_from_version',
                )
            except sqlcipher.OperationalError:  # pylint: disable=no-member
                return  # fresh database. Nothing to upgrade.
        if ongoing_upgrade_from_version is None:
            return  # We are all good

        # if there is an unfinished upgrade, check user approval to resume from backup
        if resume_from_backup is False:
            raise RotkehlchenPermissionError(
                error_message=(
                    'The encrypted database is in a semi upgraded state. '
                    'Either resume from a backup or solve the issue manually.'
                ),
                payload=None,
            )

        backup_postfix = f'rotkehlchen_db_v{ongoing_upgrade_from_version}.backup'
        found_backups = list(filter(
            lambda x: x[-len(backup_postfix):] == backup_postfix,
            os.listdir(self.user_data_dir),
        ))
        if len(found_backups) == 0:
            raise DBUpgradeError(
                f'Your encrypted database is in a half-upgraded state at '
                f'v{ongoing_upgrade_from_version} and there was no backup '
                'found. Please open an issue on our github or contact us in our discord server.',
            )

        backup_to_use = max(found_backups)  # Use latest backup
        # Leave WAL mode before replacing the file so old WAL pages cannot override the backup.
        self.conn.disable_read_pool()
        try:
            with self.conn.cursor() as cursor:
                journal_mode = cursor.execute('PRAGMA journal_mode=DELETE').fetchone()
        except sqlcipher.OperationalError as e:  # pylint: disable=no-member
            raise DBUpgradeError(
                f'Could not restore database backup: failed to disable WAL mode: {e!s}',
            ) from e
        if journal_mode != ('delete',):
            raise DBUpgradeError('Could not restore database backup: WAL mode is still enabled.')

        self.disconnect()
        shutil.copyfile(
            self.user_data_dir / backup_to_use,
            self.user_data_dir / USERDB_NAME,
        )
        self.msg_aggregator.add_warning(
            f'Your encrypted database was in a half-upgraded state. '
            f'Trying to login with a backup {backup_to_use}',
            classification=LocalDbProblem(entry=UserMessageEntry.DB_UPGRADE),
        )
        self._connect()

    def logout(self) -> None:
        self.password = ''
        if self.conn is not None:  # pyright: ignore[reportUnnecessaryComparison]  # Can be None before/after connect.
            self.disconnect()
        try:
            dbinfo = {'sqlcipher_version': self.sqlcipher_version, 'md5_hash': self.get_md5hash()}
        except (SystemPermissionError, FileNotFoundError) as e:
            # If there is problems opening the DB at destruction just log and exit
            log.error(f'At DB teardown could not open the DB: {e!s}')
            return

        Path(self.user_data_dir / DBINFO_FILENAME).write_text(rlk_jsondumps(dbinfo), encoding='utf8')  # noqa: E501

    def _check_settings(self) -> None:
        """Check that the non_syncing_exchanges setting only has existing connections."""
        with self.conn.read_ctx() as cursor:
            non_syncing_exchanges = self.get_setting(
                cursor=cursor,
                name='non_syncing_exchanges',
            )
            existing = {x.identifier for x in DBConnections.get_all(cursor)}

        if len(valid := non_syncing_exchanges & existing) != len(non_syncing_exchanges):
            with self.user_write() as write_cursor:
                self.set_non_syncing_exchanges(write_cursor, valid)

    def _run_actions_after_first_connection(self) -> bool:
        """Run startup checks and return whether the DB was created on this connection.

        Such as:
            - DB Upgrades
            - Create tables that are missing for new version
            - sanity checks

        May raise:
        - AuthenticationError if a wrong password is given or if the DB is corrupt
        - DBUpgradeError if there is a problem with DB upgrading or if the version
        is older than the one supported.
        - DBSchemaError if database schema is malformed.
        """
        # Run upgrades if needed -- only for user DB
        fresh_db = DBUpgradeManager(self).run_upgrades()
        if fresh_db:  # create tables during the first run and add the DB version
            with self.conn.write_ctx() as write_cursor:
                write_cursor.executescript(DB_SCRIPT_CREATE_TABLES)
                DBLocations.seed_builtin_locations(write_cursor)
                write_cursor.execute(
                    'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
                    ('version', str(ROTKEHLCHEN_DB_VERSION)),
                )

        # run checks on the database
        self.conn.schema_sanity_check()
        self._check_settings()
        with self.conn.write_ctx() as write_cursor:
            track_history_event_deletions(write_cursor)

        # Only now that upgrades ran, WAL mode is on and the schema is checked,
        # configure the lazy pool of read-only connections isolating read_ctx()
        # readers from write commits.
        self.conn.enable_read_pool(reader_setup=self._setup_read_pool_connection)
        return fresh_db

    def _setup_read_pool_connection(self, reader: DBConnection) -> None:
        """Key and configure a read-only pool connection of the user DB"""
        unlock_database(
            db_connection=reader,
            password=self.password,
            sqlcipher_version=self.sqlcipher_version,
            apply_optimizations=False,  # readers cannot (and need not) switch journal mode
        )
        with reader.read_ctx() as cursor:  # match the write connection's cache size
            cursor.execute('PRAGMA cache_size = -32768')

    def get_md5hash(self) -> str:
        """Get the md5hash of the DB

        May raise:
        - SystemPermissionError if there are permission errors when accessing the DB
        """
        assert getattr(self, 'conn', None) is None, 'md5hash requires a closed DB'
        return file_md5(self.user_data_dir / USERDB_NAME)

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['version']) -> int:
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['last_write_ts']) -> Timestamp:
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['premium_should_sync']) -> bool:
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['main_currency']) -> Asset:
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['ongoing_upgrade_from_version']) -> int | None:  # noqa: E501
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['last_data_migration']) -> int | None:
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['non_syncing_exchanges']) -> frozenset[ConnectionIdentifier]:  # noqa: E501
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['beacon_rpc_endpoint']) -> str:
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['ask_user_upon_size_discrepancy']) -> bool:  # noqa: E501
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['treat_eth2_as_eth']) -> bool:
        ...

    @overload
    def get_setting(self, cursor: DBCursor, name: Literal['negative_balance_dust_threshold']) -> FVal:  # noqa: E501
        ...

    def get_setting(
            self,
            cursor: DBCursor,
            name: Literal[
                'version',
                'last_write_ts',
                'premium_should_sync',
                'main_currency',
                'ongoing_upgrade_from_version',
                'last_data_migration',
                'non_syncing_exchanges',
                'beacon_rpc_endpoint',
                'btc_mempool_api',
                'ask_user_upon_size_discrepancy',
                'treat_eth2_as_eth',
                'negative_balance_dust_threshold',
            ],
    ) -> int | Timestamp | bool | Asset | frozenset[ConnectionIdentifier] | str | FVal | None:
        deserializer, default_value = self.setting_to_default_type[name]
        if (result := cursor.execute('SELECT value FROM settings WHERE name=?;', (name,)).fetchone()) is not None:  # noqa: E501
            return deserializer(result[0])  # type: ignore

        return default_value  # type: ignore

    def set_setting(
            self,
            write_cursor: DBCursor,
            name: Literal[
                'version',
                'last_write_ts',
                'premium_should_sync',
                'ongoing_upgrade_from_version',
                'main_currency',
                'non_syncing_exchanges',
                'ask_user_upon_size_discrepancy',
                'asset_movement_amount_tolerance',
                'negative_balance_dust_threshold',
            ],
            value: int | (Timestamp | Asset) | str | bool | FVal,
    ) -> None:
        write_cursor.execute(
            'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
            (name, str(value)),
        )
        CachedSettings().update_entry(name, value)

    def _connect(self) -> None:
        """Connect to the DB using password

        May raise:
        - SystemPermissionError if we are unable to open the DB file,
        probably due to permission errors
        - AuthenticationError if the given password is not the right one for the DB
        """
        fullpath = self.user_data_dir / USERDB_NAME
        try:
            conn = DBConnection(
                path=str(fullpath),
                connection_type=DBConnectionType.USER,
                sql_vm_instructions_cb=self.sql_vm_instructions_cb,
            )
        except sqlcipher.OperationalError as e:  # pylint: disable=no-member
            raise SystemPermissionError(
                f'Could not open database file: {fullpath}. Permission errors?',
            ) from e

        try:
            unlock_database(
                db_connection=conn,
                password=self.password,
                sqlcipher_version=self.sqlcipher_version,
            )
        except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
            conn.close()
            raise AuthenticationError(
                'Wrong password or invalid/corrupt database for user',
            ) from e

        self.conn = conn

    def _change_password(self, new_password: str) -> bool:
        new_password_for_sqlcipher = protect_password_sqlcipher(new_password)
        script = f"PRAGMA rekey='{new_password_for_sqlcipher}';"
        if self.sqlcipher_version == 3:
            script += f'PRAGMA kdf_iter={KDF_ITER};'
        try:
            with self.conn.write_ctx() as write_cursor:
                write_cursor.executescript(script)
        except sqlcipher.OperationalError as e:  # pylint: disable=no-member
            log.error('Could not re-key the open user database while changing password: %s', e)
            return False
        return True

    def change_password(self, new_password: str) -> bool:
        """Changes the password for the currently logged in user"""
        # The rekey re-encrypts every page, so pooled readers keyed with the old
        # password would only read garbage afterwards: close them now and key a
        # fresh pool below once the effective password is known.
        self.conn.disable_read_pool()
        try:
            result = self._change_password(new_password)
            if result is True:
                self.password = new_password
                # Backups made before are encrypted with the old password, so the rekey counts
                # as a write. The DB is then newer than them and a premium backup is due.
                with self.conn.write_ctx() as write_cursor:
                    password_change_ts = Timestamp(max(
                        ts_now(),
                        self.get_setting(write_cursor, name='last_write_ts') + 1,
                    ))
                    self.set_setting(
                        write_cursor,
                        name='last_write_ts',
                        value=password_change_ts,
                    )
                    self.conn.minimum_write_ts = password_change_ts
                    self.set_static_cache(
                        write_cursor=write_cursor,
                        name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
                        value=password_change_ts,
                    )
        finally:  # re-enable even if the rekey raised, else all reads stay serialized
            try:
                self.conn.enable_read_pool(reader_setup=self._setup_read_pool_connection)
            except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
                log.error('Could not re-key the user DB read pool after password change: %s', e)
        return result

    def disconnect(self) -> None:
        conn = self.conn
        if conn:
            conn.close()
            self.conn = None  # type: ignore[assignment]
        self.invalidate_rule_status_cache()
        self._history_events_count_cache.clear()
        self._matched_group_reduction_cache = None
        self._history_event_links_exist_cache.clear()
        self._history_events_ts_bounds_cache = None
        self._unfiltered_history_events_count_cache.clear()

    def db_integrity_check(self) -> tuple[bool, str | None]:
        """Run `PRAGMA integrity_check` on the user DB.

        Returns (True, None) if the database is structurally sound. Otherwise returns
        (False, error_message) with the messages reported by SQLite, or with the database
        error raised when running the pragma.
        """
        try:
            with self.conn.read_ctx() as cursor:
                rows = cursor.execute('PRAGMA integrity_check;').fetchall()
        except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
            return False, str(e)
        return evaluate_integrity_check_rows(rows)

    @overload
    def export_unencrypted(
            self,
            tempdbfile: tempfile._TemporaryFileWrapper[bytes],
            *,
            for_backup: Literal[False] = False,
    ) -> Path: ...

    @overload
    def export_unencrypted(
            self,
            tempdbfile: tempfile._TemporaryFileWrapper[bytes],
            *,
            for_backup: Literal[True],
    ) -> tuple[Path, Timestamp]: ...

    def export_unencrypted(
            self,
            tempdbfile: tempfile._TemporaryFileWrapper[bytes],
            *,
            for_backup: bool = False,
    ) -> Path | tuple[Path, Timestamp]:
        """Export the unencrypted DB to the temppath as plaintext DB

        The critical section is absolutely needed as a context switch
        from inside this execute script can result in:
        1. coming into this code again from another greenlet which can result
        to DB plaintext already in use
        2. Having a DB transaction open between the attach and detach and not
        closed when we detach which will result in DB plaintext locked.

        Returns the path and, for premium backups, the write time of this exact snapshot.

        May raise:
        - sqlcipher.OperationalError if the export fails, for example on a full disk. The
        plaintext DB is detached in that case too.
        """
        tempdbpath = Path(tempdbfile.name)
        tempdbfile.close()  # close the file to allow re-opening by export_unencrypted in windows https://github.com/rotki/rotki/issues/5051

        # flush the wal file to have up to date information when exporting data
        self.conn.wal_checkpoint()
        with self.conn.write_ctx() as write_cursor:
            write_cursor.executescript(f"ATTACH DATABASE '{tempdbpath}' AS plaintext KEY '';")
            try:
                write_cursor.executescript("SELECT sqlcipher_export('plaintext');")
            finally:  # left attached, the file stays open and every later export fails
                write_cursor.executescript('DETACH DATABASE plaintext;')

            if for_backup:
                # Read and reserve the snapshot time before another writer can commit.
                last_write_ts = self.get_setting(write_cursor, name='last_write_ts')
                self.conn.minimum_write_ts = last_write_ts + 1
                return tempdbpath, last_write_ts

        return tempdbpath

    def import_unencrypted(self, unencrypted_db_data: bytes) -> None:
        """Imports an unencrypted DB from raw data

        May raise:
        - DBUpgradeError if the rotki DB version is newer than the software or
        there is a DB upgrade and there is an error or if the version is older
        than the one supported.
        - AuthenticationError if the wrong password is given
        """
        self.conn.wal_checkpoint(mode='(TRUNCATE)')
        self.disconnect()
        rdbpath = self.user_data_dir / USERDB_NAME
        # Make copy of existing encrypted DB before removing it
        shutil.copy2(
            rdbpath,
            self.user_data_dir / 'rotkehlchen_temp_backup.db',
        )
        rdbpath.unlink()

        # dump the unencrypted data into a temporary file
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdirname:  # needed on windows, see https://tinyurl.com/tmp-win-err  # noqa: E501
            tempdbpath = Path(tmpdirname) / 'temp.db'
            tempdbpath.write_bytes(unencrypted_db_data)

            # Now attach to the unencrypted DB and copy it to our DB and encrypt it
            self.conn = DBConnection(
                path=tempdbpath,
                connection_type=DBConnectionType.USER,
                sql_vm_instructions_cb=self.sql_vm_instructions_cb,
            )
            password_for_sqlcipher = protect_password_sqlcipher(self.password)
            script = f"ATTACH DATABASE '{rdbpath}' AS encrypted KEY '{password_for_sqlcipher}';"
            if self.sqlcipher_version == 3:
                script += f'PRAGMA encrypted.kdf_iter={KDF_ITER};'
            script += "SELECT sqlcipher_export('encrypted');DETACH DATABASE encrypted;"
            with self.conn.write_ctx() as write_cursor:
                write_cursor.executescript(script)
            self.disconnect()

        try:
            self._connect()
        except SystemPermissionError as e:
            raise AssertionError(
                f'Permission error when reopening the DB. {e!s}. Should never happen here',
            ) from e
        self.invalidate_ignored_assets_cache()
        self._run_actions_after_first_connection()
        with self.conn.write_ctx(commit_ts=False) as cursor:
            self.accounting_revision += 1
            self.sync_globaldb_assets(cursor)
        self.invalidate_outdated_historical_balances()
        self.invalidate_outdated_cost_basis()
        # all went okay, remove the original temp backup
        (self.user_data_dir / 'rotkehlchen_temp_backup.db').unlink()

    @contextmanager
    def user_write(self) -> Generator[DBCursor]:
        """Get a write context for the user db and after write is finished
        also update the last write timestamp
        """
        # TODO: Rethink this
        with self.conn.write_ctx(commit_ts=True) as cursor:
            yield cursor

    def get_settings(self, cursor: DBCursor, have_premium: bool = False) -> DBSettings:
        """Aggregates settings from DB and from the given args and returns the settings object"""
        cursor.execute('SELECT name, value FROM settings;')
        settings_dict = {}
        for q in cursor:
            settings_dict[q[0]] = q[1]

        # Also add the non-DB saved settings
        settings_dict['have_premium'] = have_premium
        return db_settings_from_dict(settings_dict, self.msg_aggregator)

    def wipe_cost_basis(self, write_cursor: DBCursor) -> None:
        """Drop the materialized cost basis and mark it as stale from the start.

        The balances do not depend on what the cost basis depends on and are left as they are.
        """
        write_cursor.execute('DELETE FROM event_cost_basis')
        write_cursor.execute('DELETE FROM cost_basis_checkpoints')
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?, ?, ?, ?, ?)',
            (
                DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS.value,
                DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS.value,
                DBCacheStatic.LAST_COST_BASIS_FAILURE_TS.value,
                DBCacheStatic.COST_BASIS_STALLED_REASON.value,
                DBCacheStatic.COST_BASIS_STALLED_SINCE.value,
                DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT.value,
                DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION.value,
            ),
        )
        bump_cost_basis_match_cache_version(write_cursor)
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=0, include_balances=False)

    def refresh_rebasing_assets(self, write_cursor: DBCursor) -> frozenset[str]:
        """Invalidate balances and cost basis affected by flag edits in another profile.

        The global database is shared, but only the profile that made an edit could mark its
        own events stale. Keep the snapshot and stale markers in the same user transaction.
        """
        assets = GlobalDBHandler.get_asset_ids_with_flag(AssetFlag.REBASING)
        previous = self.get_static_cache(
            write_cursor, DBCacheStatic.HISTORICAL_BALANCE_REBASING_ASSETS,
        )
        if previous == (snapshot := json.dumps(sorted(assets))):
            return assets

        self.set_static_cache(
            write_cursor, DBCacheStatic.HISTORICAL_BALANCE_REBASING_ASSETS, snapshot,
        )
        if previous is not None:
            changed = assets.symmetric_difference(json.loads(previous))
        elif self.get_static_cache(
            write_cursor, DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
        ) is None:
            return assets
        else:
            # A pre-snapshot profile may also have reconciled an asset whose flag was removed.
            changed = assets.union(row[0] for row in write_cursor.execute(
                'SELECT asset FROM event_metrics WHERE metric_key=? '
                'UNION SELECT asset FROM data_issues WHERE kind=?',
                (EventMetricKey.REBASE_YIELD.serialize(), IssueKind.REBASING_TOKEN.value),
            ))

        if (first := write_cursor.execute(
            'SELECT MIN(timestamp) FROM history_events '
            'WHERE asset IN (SELECT value FROM json_each(?))',
            (json.dumps(list(changed)),),
        ).fetchone()[0]) is not None:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=first)
        return assets

    def invalidate_outdated_historical_balances(self) -> None:
        """Invalidate balances after a calculation change or an asset upgrade.

        Check the global upgrade mapping on login, restore and asset updates. An upgrade
        changes the lots of ordinary sales even when there are no matched transfers to
        invalidate and the next balance pass isn't due yet. Use `write_ctx` directly so
        restoring a backup does not bump `last_write_ts`.
        """
        with self.conn.write_ctx() as write_cursor:
            self.refresh_rebasing_assets(write_cursor)
            invalidate_swapped_asset_identities(write_cursor)
            if self.get_static_cache(
                cursor=write_cursor,
                name=DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION,
            ) == str(HISTORICAL_BALANCES_CALCULATION_VERSION):
                return

            if write_cursor.execute(
                'SELECT EXISTS(SELECT 1 FROM event_metrics) OR '
                'EXISTS(SELECT 1 FROM bucket_processing_stops) OR '
                'EXISTS(SELECT 1 FROM key_value_cache WHERE name = ?)',
                (DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS.value,),
            ).fetchone()[0] == 1:
                mark_stale_from_ts(
                    write_cursor=write_cursor,
                    from_ts=0,
                    include_cost_basis=False,
                )
            self.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION,
                value=str(HISTORICAL_BALANCES_CALCULATION_VERSION),
            )

    def invalidate_outdated_cost_basis(self) -> None:
        """Drop cost basis materialized by an incompatible calculation.

        Runs at login and after restoring a backup via `import_unencrypted`, since a pass only
        runs once something is stale and would otherwise keep the rows an older calculation got
        wrong. Uses `write_ctx` directly so
        restoring a backup does not bump `last_write_ts`.
        """

        with self.conn.write_ctx() as write_cursor:
            (
                version, aave_checked, dates_checked, wrapped_checked, fees_checked,
            ) = self.get_static_caches(
                cursor=write_cursor,
                names=(
                    DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
                    DBCacheStatic.AAVE_V2_SUPPLY_MIGRATION_TS,
                    DBCacheStatic.LOT_DATES_MIGRATION_TS,
                    DBCacheStatic.WRAPPED_CONVERSIONS_MIGRATION_TS,
                    DBCacheStatic.SPLIT_TRANSFER_FEES_MIGRATION_TS,
                ),
            )
            # Before the setting existed all results were per-wallet, even though the
            # calculation version is unchanged. Record the default and rebuild them once.
            write_cursor.execute(
                'INSERT OR IGNORE INTO settings(name, value) VALUES(?, ?)',
                ('wallet_based_cost_tracking', str(DBSettings.wallet_based_cost_tracking)),
            )
            if write_cursor.rowcount == 0 and version == str(COST_BASIS_CALCULATION_VERSION):
                # Pre-release version 1 also covered passes without Aave V2 reserve tracking.
                # Unchanged history never reaches the checkpoint compatibility check.
                if None not in (aave_checked, dates_checked, wrapped_checked, fees_checked):
                    return

                needs_rebuild = aave_checked is None and write_cursor.execute(
                    'SELECT 1 FROM chain_events_info c JOIN history_events h USING(identifier) '
                    'JOIN event_cost_basis b ON b.event_identifier=h.identifier '
                    'WHERE c.counterparty=? AND h.type=? AND h.subtype=? LIMIT 1',
                    (
                        CPT_AAVE_V2,
                        HistoryEventType.WITHDRAWAL.serialize(),
                        HistoryEventSubType.REDEEM_WRAPPED.serialize(),
                    ),
                ).fetchone() is not None
            else:
                needs_rebuild = write_cursor.execute(
                    'SELECT EXISTS(SELECT 1 FROM event_cost_basis) OR '
                    'EXISTS(SELECT 1 FROM cost_basis_checkpoints) OR '
                    'EXISTS(SELECT 1 FROM key_value_cache WHERE name IN (?, ?, ?, ?))',
                    (
                        DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS.value,
                        DBCacheStatic.LAST_COST_BASIS_FAILURE_TS.value,
                        DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS.value,
                        DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT.value,
                    ),
                ).fetchone()[0] == 1
                self.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
                    value=str(COST_BASIS_CALCULATION_VERSION),
                )

            if fees_checked is None:
                # Match signatures can be unchanged for an incorrect UK pool. Include
                # inferred transfers too, which need not have explicit history links.
                if not needs_rebuild:
                    needs_rebuild = write_cursor.execute(
                        'SELECT 1 FROM event_cost_basis WHERE basis_source=? LIMIT 1',
                        (BasisSource.TRANSFER_IN.value,),
                    ).fetchone() is not None
                self.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.SPLIT_TRANSFER_FEES_MIGRATION_TS,
                    value=ts_now(),
                )
            if wrapped_checked is None:
                # The old rules could reprice principal even with no checkpoint to invalidate.
                if not needs_rebuild:
                    needs_rebuild = write_cursor.execute(
                        'SELECT 1 FROM history_events h '
                        'JOIN chain_events_info c USING(identifier) WHERE h.subtype IN (?, ?) OR '
                        '(c.counterparty IN (?, ?) AND h.subtype IN (?, ?)) LIMIT 1',
                        (
                            HistoryEventSubType.RECEIVE_WRAPPED.serialize(),
                            HistoryEventSubType.RETURN_WRAPPED.serialize(),
                            CPT_WETH, CPT_AAVE_V2,
                            HistoryEventSubType.DEPOSIT_FOR_WRAPPED.serialize(),
                            HistoryEventSubType.REDEEM_WRAPPED.serialize(),
                        ),
                    ).fetchone() is not None
                self.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.WRAPPED_CONVERSIONS_MIGRATION_TS,
                    value=ts_now(),
                )
            if needs_rebuild:
                self.wipe_cost_basis(write_cursor)
            if aave_checked is None:
                self.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.AAVE_V2_SUPPLY_MIGRATION_TS,
                    value=ts_now(),
                )
            if dates_checked is None:
                # Standalone exchange and bridge receipts used to assume a purchase at
                # arrival. Include the source of a linked bridge, whose lots now carry over,
                # and unpriced exit rewards previously treated as missing principal.
                if not needs_rebuild and (earliest := write_cursor.execute(
                    'SELECT MIN(h.timestamp) FROM history_events h '
                    'JOIN event_cost_basis b ON b.event_identifier=h.identifier '
                    'WHERE (b.direction=? AND ('
                    '((h.type=? OR (h.type=? AND h.subtype=?)) AND b.basis_source!=?) OR '
                    '(h.entry_type=? AND b.basis_source=?))) OR h.identifier IN ('
                    'SELECT left_event_id FROM history_event_links WHERE link_type=?)',
                    (
                        CostBasisDirection.RECEIVE.value,
                        HistoryEventType.EXCHANGE_TRANSFER.serialize(),
                        HistoryEventType.WITHDRAWAL.serialize(),
                        HistoryEventSubType.BRIDGE.serialize(),
                        BasisSource.TRANSFER_IN.value,
                        HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(),
                        BasisSource.ZERO_COST.value,
                        HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),
                    ),
                ).fetchone()[0]) is not None:
                    mark_stale_from_ts(write_cursor, earliest, include_balances=False)

                self.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.LOT_DATES_MIGRATION_TS,
                    value=ts_now(),
                )

    def set_settings(self, write_cursor: DBCursor, settings: ModifiableDBSettings) -> None:
        # Compared to the stored value, not CachedSettings, which may not describe this DB yet,
        # as right after a premium restore replaced it
        eth2_mapping_changed = (
            settings.treat_eth2_as_eth is not None and
            settings.treat_eth2_as_eth != self.get_setting(write_cursor, 'treat_eth2_as_eth')
        )
        dust_threshold_changed = (
            settings.negative_balance_dust_threshold is not None and
            settings.negative_balance_dust_threshold != self.get_setting(
                write_cursor,
                'negative_balance_dust_threshold',
            )
        )
        previous_settings = self.get_settings(write_cursor)
        settings.validate_holding_periods(previous_settings)
        settings_dict = settings.serialize()
        # Settings whose value is an empty string and which support being unset
        # are removed from the DB (instead of stored as ''), so the dataclass
        # default kicks in on the next read.
        to_delete = [
            (name,) for name, value in settings_dict.items()
            if name in STRING_KEYS_REMOVE_IF_EMPTY and value == ''
        ]
        to_upsert = [
            (name, value) for name, value in settings_dict.items()
            if not (name in STRING_KEYS_REMOVE_IF_EMPTY and value == '')
        ]
        if len(to_delete) > 0:
            write_cursor.executemany(
                'DELETE FROM settings WHERE name=?',
                to_delete,
            )
        if len(to_upsert) > 0:
            write_cursor.executemany(
                'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
                to_upsert,
            )
        if eth2_mapping_changed:  # the saved ETH and ETH2 comparisons used the previous mapping
            delete_balance_checks(write_cursor=write_cursor, assets=(A_ETH.identifier, A_ETH2.identifier))  # noqa: E501
            delete_wallet_observations(write_cursor=write_cursor, assets=(A_ETH.identifier, A_ETH2.identifier))  # noqa: E501
        if dust_threshold_changed:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=0, include_cost_basis=False)
        new_settings = self.get_settings(write_cursor)
        if previous_settings.asset_movement_time_range != new_settings.asset_movement_time_range:
            self.set_static_cache(
                write_cursor, DBCacheStatic.NEXT_UNMATCHED_TRANSFER_CHECK_TS, Timestamp(0),
            )
        if (
            previous_settings.lp_profit_calculation_method !=
            new_settings.lp_profit_calculation_method
        ):
            mark_lp_profit_stale(write_cursor)
        if (previous_settings.cost_basis_method == CostBasisMethod.FRANCE) != (
            new_settings.cost_basis_method == CostBasisMethod.FRANCE
        ):
            from rotkehlchen.history.data_issues.manager import switch_cost_basis_decisions

            self.accounting_revision += 1
            switch_cost_basis_decisions(write_cursor)
        if any(
            getattr(previous_settings, name) != getattr(new_settings, name)
            for name in COST_BASIS_SETTINGS
        ) or (
            new_settings.cost_basis_method == CostBasisMethod.FRANCE and
            previous_settings.historical_price_oracles != new_settings.historical_price_oracles
        ):
            self.wipe_cost_basis(write_cursor)
        CachedSettings().update_entries(settings)

    def patch_frontend_settings(
            self,
            write_cursor: DBCursor,
            patch: dict[str, Any],
            remove: list[str],
    ) -> None:
        """Merge patch into the frontend_settings blob, leaving keys neither argument names alone.

        json_set replaces a top-level key wholesale; json_patch would merge record valued keys
        (explorers, the themes) recursively. Key names are validated by the API schema, so the
        paths need no quoting.
        """
        # Ensure the row holds a JSON object: a missing row, the '' default or invalid JSON would
        # make json_set return NULL, and json_set/json_remove leave a non-object unchanged.
        write_cursor.execute(
            "INSERT INTO settings(name, value) VALUES('frontend_settings', '{}') "
            "ON CONFLICT(name) DO UPDATE SET value='{}' WHERE value IS NULL "
            "OR json_valid(value)=0 OR json_type(value)<>'object'",
        )
        if len(patch) > 0:
            # json(?) keeps an object value an object instead of storing it as a string
            write_cursor.execute(
                'UPDATE settings SET value = json_set(value, '
                f"{', '.join(['?, json(?)'] * len(patch))}) WHERE name='frontend_settings'",
                [x for key, value in patch.items() for x in (f'$.{key}', json.dumps(value))],
            )

        if len(remove) > 0:
            write_cursor.execute(
                f"UPDATE settings SET value = json_remove(value, {', '.join(['?'] * len(remove))}) "  # noqa: E501
                "WHERE name='frontend_settings'",
                [f'$.{key}' for key in remove],
            )

        CachedSettings().update_entry('frontend_settings', write_cursor.execute(
            "SELECT value FROM settings WHERE name='frontend_settings'",
        ).fetchone()[0])

    def get_cache_for_api(self, cursor: DBCursor) -> dict[str, int]:
        """Returns a few key-value pairs that are used in the API
        from the `key_value_cache` table of the DB. Defaults to `Timestamp(0)` if not found"""
        cursor.execute(
            'SELECT name, value FROM key_value_cache WHERE name IN (?,?);',
            (DBCacheStatic.LAST_DATA_UPLOAD_TS.value, DBCacheStatic.LAST_BALANCE_SAVE.value),
        )
        db_cache = {name: int(value) for name, value in cursor}
        return {  # Return with default value, if needed
            DBCacheStatic.LAST_BALANCE_SAVE.value: db_cache.get(DBCacheStatic.LAST_BALANCE_SAVE.value, 0),  # noqa: E501
            DBCacheStatic.LAST_DATA_UPLOAD_TS.value: db_cache.get(DBCacheStatic.LAST_DATA_UPLOAD_TS.value, 0),  # noqa: E501
        }

    @staticmethod
    def _deserialize_static_cache_value(name: DBCacheStatic, value: str) -> Timestamp | str:
        if name in (  # Return string for these cache entries, timestamp for all others
            DBCacheStatic.ACCOUNTING_RULE_DEFAULTS,
            DBCacheStatic.DOCKER_DEVICE_INFO,
            DBCacheStatic.GNOSIS_PAY_SAFE_MIGRATION,
            DBCacheStatic.MONERIUM_OAUTH_CREDENTIALS,
            DBCacheStatic.ETHERSCAN_API_KEY_TIER,
            DBCacheStatic.EVM_ACCOUNTS_DETECT_RETRIES,
            DBCacheStatic.STALE_BALANCES_FROM_TS,
            DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
            DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION,
            DBCacheStatic.HISTORICAL_BALANCE_SINGLE_EXCHANGE_LABELS,
            DBCacheStatic.HISTORICAL_BALANCE_ASSET_REPLACEMENTS,
            DBCacheStatic.HISTORICAL_BALANCE_REBASING_ASSETS,
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
            DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS,
            DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS,
            DBCacheStatic.COST_BASIS_STALLED_REASON,
            DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT,
            DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION,
            DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION,
            DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
            DBCacheStatic.COST_BASIS_SINGLE_EXCHANGE_LABELS,
            DBCacheStatic.BEACONCHAIN_VALIDATOR_QUERY_LIMIT,
            DBCacheStatic.CURRENT_BALANCE_DETECTION_CURSOR,
            DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON,
        ):
            return value

        return Timestamp(int(value))

    @overload
    def get_static_cache(
            self,
            cursor: DBCursor,
            name: Literal[
                DBCacheStatic.ACCOUNTING_RULE_DEFAULTS,
                DBCacheStatic.CURRENT_BALANCE_DETECTION_CURSOR,
                DBCacheStatic.DOCKER_DEVICE_INFO,
                DBCacheStatic.ETHERSCAN_API_KEY_TIER,
                DBCacheStatic.EVM_ACCOUNTS_DETECT_RETRIES,
                DBCacheStatic.GNOSIS_PAY_SAFE_MIGRATION,
                DBCacheStatic.MONERIUM_OAUTH_CREDENTIALS,
                DBCacheStatic.STALE_BALANCES_FROM_TS,
                DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
                DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION,
                DBCacheStatic.HISTORICAL_BALANCE_SINGLE_EXCHANGE_LABELS,
                DBCacheStatic.HISTORICAL_BALANCE_ASSET_REPLACEMENTS,
                DBCacheStatic.HISTORICAL_BALANCE_REBASING_ASSETS,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
                DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS,
                DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS,
                DBCacheStatic.COST_BASIS_STALLED_REASON,
                DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT,
                DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION,
                DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION,
                DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
                DBCacheStatic.COST_BASIS_SINGLE_EXCHANGE_LABELS,
                DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON,
            ],
    ) -> str | None:
        ...

    @overload
    def get_static_cache(
            self,
            cursor: DBCursor,
            name: Literal[
                DBCacheStatic.LAST_BALANCE_SAVE,
                DBCacheStatic.LAST_DATA_UPLOAD_TS,
                DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
                DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
                DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS,
                DBCacheStatic.LAST_BACKED_UP_WRITE_TS,
                DBCacheStatic.LAST_DATA_UPDATES_TS,
                DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS,
                DBCacheStatic.LAST_OWNED_ASSETS_UPDATE,
                DBCacheStatic.LAST_EVM_ACCOUNTS_DETECT_TS,
                DBCacheStatic.LAST_SPAM_ASSETS_DETECT_KEY,
                DBCacheStatic.LAST_AUGMENTED_SPAM_ASSETS_DETECT_KEY,
                DBCacheStatic.LAST_ETH2_EVENTS_PROCESSING_TS,
                DBCacheStatic.LAST_WITHDRAWALS_EXIT_QUERY_TS,
                DBCacheStatic.LAST_MONERIUM_QUERY_TS,
                DBCacheStatic.LAST_AAVE_V3_ASSETS_UPDATE,
                DBCacheStatic.AAVE_V2_SUPPLY_MIGRATION_TS,
                DBCacheStatic.LOT_DATES_MIGRATION_TS,
                DBCacheStatic.WRAPPED_CONVERSIONS_MIGRATION_TS,
                DBCacheStatic.SPLIT_TRANSFER_FEES_MIGRATION_TS,
                DBCacheStatic.LAST_DELETE_PAST_CALENDAR_EVENTS,
                DBCacheStatic.LAST_CREATE_REMINDER_CHECK_TS,
                DBCacheStatic.LAST_GRAPH_DELEGATIONS_CHECK_TS,
                DBCacheStatic.LAST_GNOSISPAY_QUERY_TS,
                DBCacheStatic.LAST_SPARK_ASSETS_UPDATE,
                DBCacheStatic.LAST_DB_UPGRADE,
                DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
                DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
                DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
                DBCacheStatic.NEXT_UNMATCHED_TRANSFER_CHECK_TS,
                DBCacheStatic.COST_BASIS_STALLED_SINCE,
                DBCacheStatic.LAST_TOKEN_DETAILS_RETRY_TS,
                DBCacheStatic.LAST_NFT_METADATA_UPDATE_TS,
                DBCacheStatic.LAST_NFT_FLOOR_PRICE_UPDATE_TS,
                DBCacheStatic.PENDING_DETECTION_FROM_TS,
            ],
    ) -> Timestamp | None:
        ...

    @overload
    def get_static_cache(
            self,
            cursor: DBCursor,
            name: DBCacheStatic,
    ) -> Timestamp | str | None:
        ...

    def get_static_cache(
            self,
            cursor: DBCursor,
            name: DBCacheStatic,
    ) -> Timestamp | str | None:
        """Returns the cache value from the `key_value_cache` table of the DB
        according to the given `name`. Defaults to `None` if not found"""
        if (value := cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?;', (name.value,),
        ).fetchone()) is None:
            return None

        return self._deserialize_static_cache_value(name=name, value=value[0])

    def get_static_caches(
            self,
            cursor: DBCursor,
            names: tuple[DBCacheStatic, ...],
    ) -> tuple[Timestamp | str | None, ...]:
        """Returns cache values in the same order as the requested static cache names."""
        if len(names) == 0:
            return ()

        name_values = tuple(name.value for name in names)
        cursor.execute(
            f"SELECT {','.join('MAX(CASE WHEN name=? THEN value END)' for _ in names)} "
            f"FROM key_value_cache WHERE name IN ({','.join('?' for _ in names)})",
            name_values + name_values,
        )
        return tuple(
            None if value is None else self._deserialize_static_cache_value(name=name, value=value)
            for name, value in zip(names, cursor.fetchone(), strict=True)
        )

    def set_static_cache(
            self,
            write_cursor: DBCursor,
            name: DBCacheStatic,
            value: Timestamp | str,
    ) -> None:
        """Save the name-value pair of the cache with constant name
        to the `key_value_cache` table of the DB"""
        write_cursor.execute(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
            (name.value, value),
        )

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_CRYPTOTX_OFFSET],
            **kwargs: Unpack[ConnectionArgsType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.BANK_SESSION],
            **kwargs: Unpack[ConnectionArgsType],
    ) -> str | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.BINANCE_PAIR_LAST_ID],
            **kwargs: Unpack[BinancePairLastTradeArgsType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.BINANCE_PAIR_LAST_QUERY_TS],
            **kwargs: Unpack[BinancePairLastTradeArgsType],
    ) -> Timestamp | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_QUERY_TS],
            **kwargs: Unpack[LabeledLocationIdArgsType],
    ) -> Timestamp | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.CONNECTION_LAST_QUERY_TS],
            **kwargs: Unpack[ConnectionAccountArgsType],
    ) -> Timestamp | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_QUERY_ID],
            **kwargs: Unpack[ConnectionAccountArgsType],
    ) -> str | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_BLOCK_ID],
            **kwargs: Unpack[LabeledLocationIdArgsType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.SOLANA_TOKEN_ACCOUNT],
            **kwargs: Unpack[AddressArgType],
    ) -> tuple[SolanaAddress, SolanaAddress] | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.SOLANA_TX_PRE_WSOL_BALANCES],
            **kwargs: Unpack[SignatureArgType],
    ) -> dict[SolanaAddress, int] | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT],
            **kwargs: Unpack[AddressArgType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.SOLANA_TX_BACKFILL_FAILED_ATTEMPTS],
            **kwargs: Unpack[AddressArgType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.WITHDRAWALS_TS],
            **kwargs: Unpack[AddressArgType],
    ) -> Timestamp | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.WITHDRAWALS_IDX],
            **kwargs: Unpack[AddressArgType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.EXTRA_INTERNAL_TX],
            **kwargs: Unpack[ExtraTxArgType],
    ) -> ChecksumEvmAddress | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS],
            **kwargs: Unpack[IndexArgType],
    ) -> Timestamp | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_BTC_TX_BLOCK, DBCacheDynamic.LAST_BCH_TX_BLOCK],
            **kwargs: Unpack[AddressArgType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[
                DBCacheDynamic.LINEA_AIRDROP_ALLOCATION,
                DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
            ],
            **kwargs: Unpack[AddressArgType],
    ) -> str | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.ZKSYNC_LITE_BALANCES_CLAIMED],
            **kwargs: Unpack[AddressArgType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED],
            **kwargs: Unpack[AddressArgType],
    ) -> int | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.ZKSYNC_LITE_ELIGIBILITY],
            **kwargs: Unpack[AddressArgType],
    ) -> str | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS],
            **kwargs: Unpack[BlockchainArgType],
    ) -> Timestamp | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_ADDRESS_BALANCES_QUERY_TS],
            **kwargs: Unpack[BlockchainAddressArgType],
    ) -> Timestamp | None:
        ...

    @overload
    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: Literal[DBCacheDynamic.TOKEN_DETAILS_RETRY_CURSOR],
            **kwargs: Unpack[BlockchainArgType],
    ) -> str | None:
        ...

    def get_dynamic_cache(
            self,
            cursor: DBCursor,
            name: DBCacheDynamic,
            **kwargs: Any,
    ) -> int | Timestamp | str | ChecksumEvmAddress | tuple[SolanaAddress, SolanaAddress] | dict[SolanaAddress, int] | None:  # noqa: E501
        """Returns the cache value from the `key_value_cache` table of the DB
        according to the given `name` and `kwargs`. Defaults to `None` if not found."""
        value = cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?;', (name.get_db_key(**kwargs),),
        ).fetchone()
        return None if value is None else name.deserialize_callback(value[0])

    def delete_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: DBCacheDynamic,
            **kwargs: str,
    ) -> None:
        """Delete the cache value from the `key_value_cache` table of the DB
        according to the given `name` and `kwargs` if it exists"""
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?;', (name.get_db_key(**kwargs),),
        ).fetchone()

    @staticmethod
    def delete_dynamic_caches(
            write_cursor: DBCursor,
            key_parts: Sequence[str],
    ) -> None:
        """Delete cache entries whose names start with any of the given `key_parts`"""
        placeholders = ' OR '.join(['name LIKE ?'] * len(key_parts))
        write_cursor.execute(
            f'DELETE FROM key_value_cache WHERE {placeholders}',
            [f'{key_part}%' for key_part in key_parts],
        )

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_CRYPTOTX_OFFSET],
            value: int,
            **kwargs: Unpack[ConnectionArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.BANK_SESSION],
            value: str,
            **kwargs: Unpack[ConnectionArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.BINANCE_PAIR_LAST_ID],
            value: int,
            **kwargs: Unpack[BinancePairLastTradeArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.BINANCE_PAIR_LAST_QUERY_TS],
            value: Timestamp,
            **kwargs: Unpack[BinancePairLastTradeArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_QUERY_TS],
            value: Timestamp,
            **kwargs: Unpack[LabeledLocationIdArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.CONNECTION_LAST_QUERY_TS],
            value: Timestamp,
            **kwargs: Unpack[ConnectionAccountArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_QUERY_ID],
            value: str,
            **kwargs: Unpack[ConnectionAccountArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_BLOCK_ID],
            value: int,
            **kwargs: Unpack[LabeledLocationIdArgsType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.WITHDRAWALS_TS],
            value: Timestamp,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.WITHDRAWALS_IDX],
            value: int,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.EXTRA_INTERNAL_TX],
            value: ChecksumEvmAddress,
            **kwargs: Unpack[ExtraTxArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS],
            value: Timestamp,
            **kwargs: Unpack[IndexArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_BTC_TX_BLOCK, DBCacheDynamic.LAST_BCH_TX_BLOCK],
            value: int,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[
                DBCacheDynamic.LINEA_AIRDROP_ALLOCATION,
                DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
            ],
            value: str,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.ZKSYNC_LITE_BALANCES_CLAIMED],
            value: int,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED],
            value: int,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.ZKSYNC_LITE_ELIGIBILITY],
            value: str,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.SOLANA_TOKEN_ACCOUNT],
            value: str,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT],
            value: int,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.SOLANA_TX_BACKFILL_FAILED_ATTEMPTS],
            value: int,
            **kwargs: Unpack[AddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS],
            value: Timestamp,
            **kwargs: Unpack[BlockchainArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.LAST_ADDRESS_BALANCES_QUERY_TS],
            value: Timestamp,
            **kwargs: Unpack[BlockchainAddressArgType],
    ) -> None:
        ...

    @overload
    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: Literal[DBCacheDynamic.TOKEN_DETAILS_RETRY_CURSOR],
            value: str,
            **kwargs: Unpack[BlockchainArgType],
    ) -> None:
        ...

    def set_dynamic_cache(
            self,
            write_cursor: DBCursor,
            name: DBCacheDynamic,
            value: int | Timestamp | ChecksumEvmAddress | SolanaAddress | str,
            **kwargs: Any,
    ) -> None:
        """Save the name-value pair of the cache with variable name to the `key_value_cache` table."""  # noqa: E501
        write_cursor.execute(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
            (name.get_db_key(**kwargs), value),
        )

    @staticmethod
    def get_cached_position_prices(cursor: DBCursor, currency: Asset) -> dict[str, FVal]:
        """Read the on-chain quotes stored with the balances, only in the requested currency."""
        return {
            name.removeprefix(POSITION_PRICE_PREFIX): FVal(parts[0])
            for name, value in cursor.execute(
                'SELECT name, value FROM key_value_cache WHERE name GLOB ?',
                (f'{POSITION_PRICE_PREFIX}*',),
            ) if (parts := value.partition(':'))[2].partition('|')[0] == currency.identifier
        }

    def set_blockchain_balances_cache(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
            balances: dict[str, BalanceSheet | Balance],
            position_prices: dict[str, Price] | None = None,
    ) -> None:
        rows: list[tuple[str, str, str, str, str, str, str, str]] = []
        quotes: list[tuple[str, str]] = []
        unpriced: list[tuple[str]] = []
        currency = CachedSettings().main_currency.identifier if position_prices else ''
        for address, entry in balances.items():
            if isinstance(entry, Balance):
                rows.append((
                    blockchain.serialize(),
                    address,
                    blockchain.get_native_token_id(),
                    '',
                    BalanceType.ASSET.serialize_for_db(),
                    str(entry.amount),
                    str(entry.awaiting_claim),
                    json.dumps([claim.serialize() for claim in entry.claims]),
                ))
                continue

            for category, balance_mapping in (
                (BalanceType.ASSET, entry.assets),
                (BalanceType.LIABILITY, entry.liabilities),
            ):
                for asset, labeled_balances in balance_mapping.items():
                    if position_prices is not None and is_liquidity_position(asset.identifier):
                        name = f'{POSITION_PRICE_PREFIX}{asset.identifier}'
                        if (price := position_prices.get(asset.identifier)) is not None:
                            quotes.append((name, f'{price}:{currency}|{address}'))
                        else:  # Do not inherit a previous owner's quote after a transfer.
                            unpriced.append((name,))

                    for label, balance in labeled_balances.items():
                        rows.append((
                            blockchain.serialize(),
                            address,
                            asset.identifier,
                            label,
                            category.serialize_for_db(),
                            str(balance.amount),
                            str(balance.awaiting_claim),
                            json.dumps([claim.serialize() for claim in balance.claims]),
                        ))

        if len(rows) == 0:
            return

        if unpriced:
            write_cursor.executemany('DELETE FROM key_value_cache WHERE name=?', unpriced)
        if quotes:
            write_cursor.executemany(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)', quotes,
            )

        self.add_asset_identifiers(
            write_cursor=write_cursor,
            asset_identifiers=list({row[2] for row in rows}),
        )
        write_cursor.executemany(
            'INSERT OR REPLACE INTO blockchain_balances_cache('
            'blockchain, address, asset, label, category, amount, awaiting_claim, claims'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            rows,
        )

    def set_blockchain_detected_token_balances_cache(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
            balances_per_address: Mapping[ChecksumEvmAddress, Mapping[Asset | EvmToken, FVal]],
            failed_detection_addresses: set[ChecksumEvmAddress],
            queried_assets: Collection[str],
            queried_nfts: Mapping[ChecksumEvmAddress, Collection[str]],
            unknown_nfts: Mapping[ChecksumEvmAddress, Collection[str]],
            observed_at: Timestamp,
            observation_indices_per_address: Mapping[ChecksumEvmAddress, Mapping[str, int]] | None = None,  # noqa: E501
    ) -> None:
        """Replace the cached token balances of the addresses with the detected ones.

        `queried_assets` were queried for all addresses and `queried_nfts` only for their own
        address. The balance of `unknown_nfts` could not be queried, so the cached one is kept.
        """
        rows: list[tuple[str, str, str, str, str, str]] = []
        asset_category = BalanceType.ASSET.serialize_for_db()
        liability_category = BalanceType.LIABILITY.serialize_for_db()
        chain = blockchain.serialize()
        chain_id = blockchain.to_chain_id().serialize_for_db()
        for address, token_balances in balances_per_address.items():
            if address in failed_detection_addresses:
                continue

            previous_tokens = []
            write_cursor.execute(
                'SELECT value FROM evm_accounts_details WHERE account=? AND chain_id=? AND key=?',
                (address, chain_id, EVM_ACCOUNTS_DETAILS_TOKENS),
            )
            for (token_identifier,) in write_cursor:
                try:
                    previous_tokens.append(EvmToken(token_identifier))
                except (DeserializationError, UnknownAsset):
                    continue

            unknown = unknown_nfts.get(address, ())
            kept_assets = (blockchain.get_native_token_id(), *unknown)
            write_cursor.execute(
                'DELETE FROM blockchain_balances_cache WHERE blockchain=? AND address=? '
                f'AND label=? AND category=? AND asset NOT IN ({",".join("?" * len(kept_assets))})',  # noqa: E501
                (chain, address, DEFAULT_BALANCE_LABEL, asset_category, *kept_assets),
            )
            write_cursor.executemany(
                'DELETE FROM blockchain_balances_cache WHERE blockchain=? AND address=? '
                'AND asset=? AND label=? AND category=?',
                [(
                    chain,
                    address,
                    token.identifier,
                    token.protocol or DEFAULT_BALANCE_LABEL,
                    liability_category if token.is_liability() else asset_category,
                ) for token in previous_tokens if token.identifier not in unknown],
            )
            observation_amounts: dict[str, FVal] = {}
            for asset, amount in token_balances.items():
                token = asset if isinstance(asset, EvmToken) else EvmToken(asset.identifier)
                observation_amounts[token.identifier] = amount
                rows.append((
                    chain,
                    address,
                    token.identifier,
                    token.protocol or DEFAULT_BALANCE_LABEL,
                    liability_category if token.is_liability() else asset_category,
                    str(amount),
                ))

            # Detection also replaces position balances, but supplies no new prices.
            if removed_quotes := [
                (f'{POSITION_PRICE_PREFIX}{token.identifier}', address)
                for token in previous_tokens if (
                    is_liquidity_position(token.identifier) and
                    token.identifier not in unknown and token.identifier not in observation_amounts
                )
            ]:
                write_cursor.executemany(
                    'DELETE FROM key_value_cache WHERE name=?' + _POSITION_PRICE_OWNER_FILTER,
                    removed_quotes,
                )

            # Token detection replaces the token rows without touching the address-wide balance
            # stamp. Publish token-specific provenance instead: the tokens it found, and an
            # explicit zero for the previously detected tokens it no longer finds. Only assets
            # reconciliation can ask about are zeroed (see the helper), not every candidate.
            record_token_detection_observations(
                write_cursor=write_cursor,
                blockchain=blockchain,
                address=address,
                amounts=observation_amounts,
                previous_assets=tuple(token.identifier for token in previous_tokens),
                queried_assets={*queried_assets, *queried_nfts.get(address, ())},
                observed_at=observed_at,
                observation_indices=(
                    observation_indices_per_address.get(address)
                    if observation_indices_per_address is not None else None
                ),
            )

        if len(rows) == 0:
            return

        self.add_asset_identifiers(
            write_cursor=write_cursor,
            asset_identifiers=list({row[2] for row in rows}),
        )
        write_cursor.executemany(
            'INSERT OR REPLACE INTO blockchain_balances_cache('
            'blockchain, address, asset, label, category, amount'
            ') VALUES (?, ?, ?, ?, ?, ?)',
            rows,
        )

    def get_blockchain_balances_cache(
            self,
            cursor: DBCursor,
            blockchain: SupportedBlockchain | None = None,
            addresses: ListOfBlockchainAddresses | None = None,
    ) -> BlockchainBalances:
        query = (
            'SELECT blockchain, address, asset, label, category, amount, awaiting_claim, claims '
            'FROM blockchain_balances_cache'
        )
        bindings: list[str] = []
        conditions: list[str] = []
        if blockchain is not None:
            conditions.append('blockchain = ?')
            bindings.append(blockchain.serialize())
        if addresses:
            placeholders = ', '.join('?' for _ in addresses)
            conditions.append(f'address IN ({placeholders})')
            bindings.extend(addresses)
        if len(conditions) != 0:
            query += f' WHERE {" AND ".join(conditions)}'
        query += ' ORDER BY blockchain, address, asset, label'

        result = BlockchainBalances(db=self)
        for row in cursor.execute(query, bindings):
            chain_str, address, asset_identifier, label, category, amount, awaiting_claim, claims = row  # noqa: E501
            chain = SupportedBlockchain.deserialize(chain_str)
            balance = Balance(
                amount=FVal(amount),
                awaiting_claim=FVal(awaiting_claim),
                claims=tuple(ClaimEntry.deserialize(claim) for claim in json.loads(claims)),
            )
            if chain.is_bitcoin():
                cast('dict[BTCAddress, Balance]', result.get(chain))[address] += balance
                continue

            account_balances = cast(
                'defaultdict[BlockchainAddress, BalanceSheet]',
                result.get(chain),
            )
            target_mapping = (
                account_balances[address].assets
                if BalanceType.deserialize_from_db(category) == BalanceType.ASSET
                else account_balances[address].liabilities
            )
            target_mapping[Asset(asset_identifier)][label] += balance

        return result

    def delete_blockchain_balances_cache(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain | None = None,
            address: BlockchainAddress | None = None,
    ) -> None:
        query = 'DELETE FROM blockchain_balances_cache'
        bindings: list[str] = []
        conditions: list[str] = []
        if blockchain is not None:
            conditions.append('blockchain = ?')
            bindings.append(blockchain.serialize())
        if address is not None:
            conditions.append('address = ?')
            bindings.append(address)
        if len(conditions) != 0:
            query += f' WHERE {" AND ".join(conditions)}'

        if blockchain is None or blockchain.is_evm():
            # A transfer can leave a stale balance at the sender after the recipient
            # updated the quote.
            price_bindings = [POSITION_PRICE_PREFIX, 'eip155:*/erc721:*', *bindings]
            owner_filter = ''
            if address is not None:
                owner_filter = _POSITION_PRICE_OWNER_FILTER
                price_bindings.append(address)

            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name IN (SELECT ? || asset FROM '
                'blockchain_balances_cache WHERE asset GLOB ?' +
                (f' AND {" AND ".join(conditions)}' if conditions else '') + ')' + owner_filter,
                price_bindings,
            )

        write_cursor.execute(query, bindings)

    @staticmethod
    def is_chain_fully_disabled(
            cursor: DBCursor,
            chain: SupportedBlockchain,
            disabled_addresses: frozenset[str],
    ) -> bool:
        """Whether a disable rule covers the whole chain or every tracked account.

        Beacon-chain accounts are validator public keys, not blockchain_accounts rows.
        """
        if len(disabled_addresses) == 0:
            return True

        if chain == SupportedBlockchain.ETHEREUM_BEACONCHAIN:
            accounts = cursor.execute('SELECT public_key FROM eth2_validators')
        else:
            accounts = cursor.execute(
                'SELECT account FROM blockchain_accounts WHERE blockchain=?',
                (chain.value,),
            )
        return {row[0] for row in accounts}.issubset(disabled_addresses)

    def delete_balances_query_ts_for_disabled_chains(
            self,
            write_cursor: DBCursor,
            disabled_chain_queries: Mapping[SupportedBlockchain, frozenset[str]],
    ) -> None:
        """Delete the last balances query timestamp and cached balances of chains left with
        no active address. That is the case when the whole chain is disabled or when every
        tracked address of it is. A chain with some addresses still enabled is kept since those
        are refreshed and update the timestamp.

        Nothing refreshes the timestamp while no address of the chain is queried, so it would keep
        being reported as the last refresh time. The cached balances go with it since they are
        priced using that timestamp, so keeping them would show them with a zero value once the
        chain is enabled again, until its next refresh.
        """
        for chain, disabled_addresses in disabled_chain_queries.items():
            if not self.is_chain_fully_disabled(
                cursor=write_cursor,
                chain=chain,
                disabled_addresses=disabled_addresses,
            ):
                continue

            self.delete_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
                blockchain=chain.serialize(),
            )
            self.delete_blockchain_balances_cache(write_cursor=write_cursor, blockchain=chain)

    def delete_balances_cache_if_chain_disabled(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
    ) -> None:
        """Undo a balances cache write for a chain that is now fully disabled.

        Settings can disable a chain while a remote balance or token detection query is in
        flight. The persisted settings are read in the writer's transaction so that a late write
        cannot recreate a fully disabled chain's cache after the settings cleanup has committed.
        """
        if (disabled_addresses := self.get_settings(write_cursor).disabled_chain_queries.get(blockchain)) is not None:  # noqa: E501
            self.delete_balances_query_ts_for_disabled_chains(
                write_cursor=write_cursor,
                disabled_chain_queries={blockchain: disabled_addresses},
            )

    def get_historical_balance_cache(
            self,
            cursor: DBCursor,
            blockchain: SupportedBlockchain,
            address: str,
            asset: Asset,
            block_number: int,
    ) -> FVal | None:
        if (result := cursor.execute(
            'SELECT amount FROM historical_balance_cache '
            'WHERE blockchain=? AND address=? AND asset=? AND block_number=?',
            (blockchain.value, address, asset.identifier, block_number),
        ).fetchone()) is None:
            return None

        return FVal(result[0])

    def set_historical_balance_cache(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
            address: str,
            asset: Asset,
            amount: FVal,
            timestamp: Timestamp,
            block_number: int,
    ) -> None:
        write_cursor.execute(
            'INSERT OR REPLACE INTO historical_balance_cache('
            'blockchain, address, asset, amount, timestamp, block_number'
            ') VALUES (?, ?, ?, ?, ?, ?)',
            (blockchain.value, address, asset.identifier, str(amount), timestamp, block_number),
        )

    def add_external_service_credentials(
            self,
            write_cursor: DBCursor,
            credentials: list[ExternalServiceApiCredentials],
    ) -> None:
        if any(credential.service == ExternalService.BEACONCHAIN for credential in credentials):
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name=?;',
                (DBCacheStatic.BEACONCHAIN_VALIDATOR_QUERY_LIMIT.value,),
            )
        write_cursor.executemany(
            'INSERT OR REPLACE INTO external_service_credentials(name, api_key, api_secret) VALUES(?, ?, ?)',  # noqa: E501
            [c.serialize_for_db() for c in credentials],
        )

    def delete_external_service_credentials(self, services: list[ExternalService]) -> None:
        with self.user_write() as cursor:
            cursor.executemany(
                'DELETE FROM external_service_credentials WHERE name=?;',
                [(service.name.lower(),) for service in services],
            )
            if ExternalService.BEACONCHAIN in services:
                cursor.execute(
                    'DELETE FROM key_value_cache WHERE name=?;',
                    (DBCacheStatic.BEACONCHAIN_VALIDATOR_QUERY_LIMIT.value,),
                )

    def get_all_external_service_credentials(self) -> list[ExternalServiceApiCredentials]:
        """Returns a list with all the external service credentials saved in the DB"""
        with self.conn.read_ctx() as cursor:
            cursor.execute('SELECT name, api_key, api_secret from external_service_credentials;')

            result = []
            for q in cursor:
                try:
                    service = ExternalService.deserialize(q[0])
                except DeserializationError:
                    log.error(f'Unknown external service name "{q[0]}" found in the DB')
                    continue

                result.append(ExternalServiceApiCredentials(
                    service=service,
                    api_key=q[1],
                    api_secret=q[2],
                ))
        return result

    def get_external_service_credentials(
            self,
            service_name: ExternalService,
    ) -> ExternalServiceApiCredentials | None:
        """If existing it returns the external service credentials for the given service"""
        with self.conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT api_key, api_secret from external_service_credentials WHERE name=?;',
                (service_name.name.lower(),),
            )
            if (result := cursor.fetchone()) is None:
                return None

            # There can only be 1 result, since name is the primary key of the table
            return ExternalServiceApiCredentials(service=service_name, api_key=result[0], api_secret=result[1])  # noqa: E501

    @staticmethod
    def _mark_accounting_stale_for_groups(
            write_cursor: DBCursor,
            group_identifiers: Sequence[str],
            include_balances: bool = False,
    ) -> None:
        """Invalidate cost basis and optionally balances from the earliest event in these
        groups or any connected exchange and bridge transfers.
        """
        if len(group_identifiers) == 0:
            return

        min_ts: int | None = None
        event_ids: list[int] = []
        for chunk, placeholders in get_query_chunks(data=list(dict.fromkeys(group_identifiers))):
            for event_id, event_ts, address, counterparty in write_cursor.execute(
                f'SELECT h.identifier,h.timestamp,c.address,c.counterparty FROM history_events h '
                f'LEFT JOIN chain_events_info c ON c.identifier=h.identifier '
                f'AND ((c.counterparty=? AND h.location=?) OR c.counterparty=?) '
                f'WHERE h.group_identifier IN ({placeholders})',
                (CPT_EIGENLAYER, LOCATION_ETHEREUM, CPT_SUPERFLUID, *chunk),
            ):
                # Ignoring deployment or queue evidence changes historical wallet effects.
                if counterparty == CPT_SUPERFLUID or address in (
                    EIGENPOD_MANAGER, EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
                ):
                    include_balances = True
                event_ids.append(event_id)
                if min_ts is None or event_ts < min_ts:
                    min_ts = event_ts

        if (
            (matched_min_ts := DBHistoryEvents.get_earliest_matched_component_ts(
                cursor=write_cursor,
                event_ids=event_ids,
            )) is not None and
            (min_ts is None or matched_min_ts < min_ts)
        ):
            min_ts = matched_min_ts

        if min_ts is not None:
            mark_stale_from_ts(
                write_cursor=write_cursor, from_ts=min_ts, include_balances=include_balances,
            )

    @staticmethod
    def _mark_cost_basis_stale_for_eth_accounts(
            write_cursor: DBCursor,
            addresses: Sequence[str],
    ) -> None:
        """Mark materialized cost basis stale from the earliest EthBlockEvent or EthWithdrawalEvent
        whose location_label is one of the given ETH addresses.
        """
        if len(addresses) == 0:
            return

        entry_types = (
            HistoryBaseEntryType.ETH_BLOCK_EVENT.serialize_for_db(),
            HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(),
        )
        timestamps = [
            row[0] for chunk, placeholders in get_query_chunks(data=addresses)
            if (row := write_cursor.execute(
                f'SELECT MIN(timestamp) FROM history_events '
                f'WHERE entry_type IN (?, ?) AND location_label IN ({placeholders})',
                (*entry_types, *chunk),
            ).fetchone()) is not None
        ]
        if (min_ts := min((ts for ts in timestamps if ts is not None), default=None)) is not None:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=min_ts, include_balances=False)

    @staticmethod
    def _invalidate_fork_holdings(write_cursor: DBCursor, assets: list[str]) -> None:
        """A child can have an opening balance without a single history event of its own."""
        from rotkehlchen.history.forks import ASSET_FORKS

        # A parent may itself be inherited (BTC -> BCH -> BSV), with no direct receipt.
        relevant = set(assets)
        for fork in reversed(ASSET_FORKS):
            if fork.child in relevant:
                relevant.add(fork.parent)

        inherited: set[str] = set()
        starts: list[int] = []
        for fork in ASSET_FORKS:
            if fork.parent not in relevant or (
                fork.parent not in inherited and write_cursor.execute(
                    'SELECT 1 FROM history_events WHERE asset=? AND timestamp>=? AND timestamp<? '
                    'LIMIT 1',
                    (fork.parent, fork.genesis * 1000, fork.timestamp),
                ).fetchone() is None
            ):
                continue

            inherited.add(fork.child)
            if fork.parent in assets:
                starts.append(fork.genesis * 1000)
            elif fork.child in assets:
                starts.append(fork.timestamp)

        if starts:
            mark_stale_from_ts(write_cursor, from_ts=min(starts))

    def add_to_ignored_assets(self, write_cursor: DBCursor, asset: Asset) -> int:
        """Ignore an asset and return the number of deleted data issues."""
        return self.ignore_multiple_assets(write_cursor, [asset.identifier])

    def ignore_multiple_assets(self, write_cursor: DBCursor, assets: list[str]) -> int:
        """Ignore assets, repair existing event flags and return the number of deleted issues."""
        self._invalidate_fork_holdings(write_cursor, assets)
        changed_groups: set[str] = set()
        for chunk, placeholders in get_query_chunks(data=assets):
            ms_placeholders = ','.join(["('ignored_asset', ?)"] * len(chunk))
            write_cursor.execute(
                f'INSERT OR IGNORE INTO multisettings(name, value) VALUES {ms_placeholders}',
                chunk,
            )
            changed_groups.update(row[0] for row in write_cursor.execute(
                f'UPDATE history_events SET ignored=1 WHERE asset IN ({placeholders}) '
                'AND ignored!=1 RETURNING group_identifier',
                chunk,
            ))
        if len(changed_groups) > 0:
            self.accounting_revision += 1
            self._mark_accounting_stale_for_groups(
                write_cursor=write_cursor,
                group_identifiers=list(changed_groups),
            )
        self.invalidate_ignored_assets_cache()
        from rotkehlchen.history.data_issues.manager import DataIssuesManager
        return DataIssuesManager(self).delete_issues_for_assets(
            assets=assets,
            write_cursor=write_cursor,
        )

    def remove_from_ignored_assets(self, write_cursor: DBCursor, asset: Asset) -> None:
        """Remove an asset from the ignored assets and un-ignore history events with this asset."""
        write_cursor.execute(
            "DELETE FROM multisettings WHERE name='ignored_asset' AND value=?;",
            (asset.identifier,),
        )
        self._invalidate_fork_holdings(write_cursor, [asset.identifier])
        changed_groups = {
            row[0] for row in write_cursor.execute(
                'UPDATE history_events SET ignored=? WHERE asset=? AND ignored!=? '
                'RETURNING group_identifier',
                (0, asset.identifier, 0),
            )
        }
        if len(changed_groups) > 0:
            self.accounting_revision += 1
            self._mark_accounting_stale_for_groups(
                write_cursor=write_cursor,
                include_balances=True,
                group_identifiers=list(changed_groups),
            )
        self.invalidate_ignored_assets_cache()

    def invalidate_rule_status_cache(self) -> None:
        """Replace the cache so in-flight lookups can only publish to the old one."""
        self.processable_events_cache = LRUCacheWithRemove(maxsize=1500)  # five 100-group pages

    def invalidate_ignored_assets_cache(self) -> None:
        self._ignored_assets_flush_generation += 1  # before the clear, so in-flight queries always notice  # noqa: E501
        self._ignored_asset_ids_cache.clear()
        # Ignored events can change which legs are covered by a pairing rule.
        self.invalidate_rule_status_cache()

    def _may_cache_ignored_assets(self, flush_generation: int) -> bool:
        """Whether a queried ignored assets result may be written to the cache.

        Not the case if the cache was invalidated after `flush_generation` was
        snapshotted (the result may predate the change that invalidated), nor
        while any write transaction or savepoint stack is open on the connection:
        the invalidating writers call invalidate_ignored_assets_cache before
        committing, so a concurrent reader would re-cache the pre-commit state,
        and the writing task itself reads its own yet-uncommitted data which must
        not become visible to others through the cache.
        """
        return (
            self._ignored_assets_flush_generation == flush_generation and
            self.conn.write_task_ident is None and
            self.conn.savepoint_task_ident is None
        )

    def total_changes_caches_bypassed(self, cursor: DBCursor) -> bool:
        """Whether caches validated against conn.total_changes must be neither served nor
        filled for reads through cursor.

        That is the case while a write transaction or savepoint is open on the shared
        connection (its rows are uncommitted, so other readers don't see them and the
        writer sees rows that may be rolled back), and when cursor reads a pooled reader's
        snapshot (read_snapshot_ctx), which can predate the current total_changes.
        """
        return (
            self.conn.write_task_ident is not None or
            self.conn.savepoint_task_ident is not None or
            cursor.in_pooled_snapshot
        )

    def get_ignored_asset_ids(self, cursor: DBCursor, only_nfts: bool = False) -> set[str]:
        """Gets the ignored asset ids without converting each one of them to an asset object

        We used to have a heavier version which converted them to an asset but removed
        it due to unnecessary roundtrips to the global DB for each asset initialization
        """
        if (cached := self._ignored_asset_ids_cache.get(only_nfts)) is not None:
            return set(cached)
        flush_generation = self._ignored_assets_flush_generation
        if (
                only_nfts is True and
                (all_cached := self._ignored_asset_ids_cache.get(False)) is not None
        ):
            nfts_only = {asset_id for asset_id in all_cached if asset_id.startswith(NFT_DIRECTIVE)}
            if self._may_cache_ignored_assets(flush_generation):
                self._ignored_asset_ids_cache[True] = nfts_only
            return set(nfts_only)
        bindings = []
        query = "SELECT value FROM multisettings WHERE name='ignored_asset' "
        if only_nfts is True:
            query += 'AND value LIKE ?'
            bindings.append(f'{NFT_DIRECTIVE}%')
        cursor.execute(query, bindings)
        result = {x[0] for x in cursor}
        if self._may_cache_ignored_assets(flush_generation):
            self._ignored_asset_ids_cache[only_nfts] = result
        return set(result)

    @staticmethod
    def get_tokens_of_nfts(cursor: DBCursor, nft_ids: Collection[str]) -> set[str]:
        """Returns the tokens of the NFTs (identifiers of the NFT module) in the given ids. The
        balances have the token, so what the user asked for the NFT has to apply to it too.

        An ERC1155 token that the module also has for an owner whose NFT is not given is left
        out, since the NFT of that owner was not meant.
        """
        def get_token(nft_id: str) -> str | None:
            try:  # this runs at login, so an identifier without a valid address can't stop it
                return Nft(nft_id).to_token_identifier()
            except ValueError:
                return None

        def collectible(nft_id: str) -> tuple[str, str]:
            """Filter possible co-owners before checksumming each token's address."""
            address, _, suffix = nft_id[len(NFT_DIRECTIVE):].partition('_')
            return address.lower().removeprefix('0x'), suffix.partition('_')[0]

        nft_ids = {nft_id for nft_id in nft_ids if nft_id.startswith(NFT_DIRECTIVE)}
        tokens = {
            token_id for nft_id in nft_ids
            if (token_id := get_token(nft_id)) is not None
        }
        if len(tokens) == 0:
            return tokens

        requested = {collectible(nft_id) for nft_id in nft_ids}
        return tokens - {
            token_id for (nft_id,) in cursor.execute('SELECT identifier FROM nfts')
            if nft_id not in nft_ids and collectible(nft_id) in requested and
            (token_id := get_token(nft_id)) is not None
        }

    @staticmethod
    def get_valuation_excluded_asset_ids(cursor: DBCursor) -> set[str]:
        """Gets the ids of the assets the user excluded from current valuation"""
        return {row[0] for row in cursor.execute(
            'SELECT value FROM multisettings WHERE name=?',
            (VALUATION_EXCLUDED_ASSET_SETTING,),
        )}

    @staticmethod
    def add_valuation_excluded_assets(write_cursor: DBCursor, asset_ids: Iterable[str]) -> None:
        write_cursor.executemany(
            'INSERT OR IGNORE INTO multisettings(name, value) VALUES(?, ?)',
            [(VALUATION_EXCLUDED_ASSET_SETTING, asset_id) for asset_id in asset_ids],
        )

    @staticmethod
    def remove_valuation_excluded_assets(
            write_cursor: DBCursor,
            asset_ids: Iterable[str],
    ) -> None:
        write_cursor.executemany(
            'DELETE FROM multisettings WHERE name=? AND value=?',
            [(VALUATION_EXCLUDED_ASSET_SETTING, asset_id) for asset_id in asset_ids],
        )

    def add_to_ignored_action_ids(
            self,
            write_cursor: DBCursor,
            identifiers: list[str],
    ) -> None:
        """Adds a list of identifiers to be ignored.

        Raises InputError in case of adding already existing ignored action
        """
        tuples = [(x,) for x in identifiers]
        try:
            write_cursor.executemany(
                'INSERT INTO ignored_actions(identifier) VALUES(?)',
                tuples,
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError('One of the given action ids already exists in the database') from e
        self._mark_accounting_stale_for_groups(
            write_cursor=write_cursor,
            group_identifiers=identifiers,
        )

    def remove_from_ignored_action_ids(
            self,
            write_cursor: DBCursor,
            identifiers: list[str],
    ) -> None:
        """Removes a list of identifiers to be ignored.

        Raises InputError in case of removing an action that is not in the DB
        """
        tuples = [(x,) for x in identifiers]
        write_cursor.executemany(
            'DELETE FROM ignored_actions WHERE identifier=?;',
            tuples,
        )
        affected_rows = write_cursor.rowcount
        if affected_rows != len(identifiers):
            raise InputError(
                f'Tried to remove {len(identifiers) - affected_rows} '
                f'ignored actions that do not exist',
            )
        self._mark_accounting_stale_for_groups(
            write_cursor=write_cursor,
            group_identifiers=identifiers,
        )

    def get_ignored_action_ids(
            self,
            cursor: DBCursor,
            identifiers: Collection[str] | None = None,
    ) -> set[str]:
        """Get the ignored action identifiers, optionally restricted to the given ones.

        Pass identifiers whenever the caller only needs membership checks for a known
        set (e.g. the events of one history page) -- long-lived accounts accumulate tens
        of thousands of ignored actions and materializing them all is wasteful.
        """
        if identifiers is None:
            return {entry[0] for entry in cursor.execute('SELECT identifier from ignored_actions;')}  # noqa: E501

        ignored_ids: set[str] = set()
        for chunk, placeholders in get_query_chunks(data=list(identifiers)):
            ignored_ids.update(entry[0] for entry in cursor.execute(
                f'SELECT identifier FROM ignored_actions WHERE identifier IN ({placeholders})',
                chunk,
            ))
        return ignored_ids

    def add_multiple_balances(self, write_cursor: DBCursor, balances: list[DBAssetBalance]) -> None:  # noqa: E501
        """Execute addition of multiple balances in the DB"""
        serialized_balances = [balance.serialize_for_db() for balance in balances]
        try:
            write_cursor.executemany(
                'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
                'VALUES(?, ?, ?, ?, ?)',
                serialized_balances,
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                'Adding timed_balance failed. Either unknown asset identifier '
                'or an entry for the given timestamp already exists',
            ) from e

    def delete_cowswap_trade_data(self, write_cursor: DBCursor) -> None:
        """Delete all cowswap trade/orders data from the DB"""
        write_cursor.execute('DELETE FROM cowswap_orders;')

    def delete_gnosispay_data(self, write_cursor: DBCursor) -> None:
        """Delete all saved gnosispay merchant data from the DB"""
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?;',
            (DBCacheStatic.LAST_GNOSISPAY_QUERY_TS.value,),
        )
        write_cursor.execute('DELETE FROM gnosispay_data;')

    def delete_loopring_data(self, write_cursor: DBCursor) -> None:
        """Delete all legacy loopring related data"""
        write_cursor.execute(
            'DELETE FROM multisettings WHERE name LIKE ? ESCAPE ?',
            ('loopring\\_%', '\\'),
        )

    def purge_module_data(self, module_name: PurgeableModuleName | None) -> None:
        with self.user_write() as cursor:
            if module_name is None:
                self.delete_loopring_data(cursor)
                self.delete_cowswap_trade_data(cursor)
                self.delete_gnosispay_data(cursor)
                log.debug('Purged all module data from the DB')
                return
            elif module_name == 'loopring':
                self.delete_loopring_data(cursor)
            elif module_name == 'cowswap':
                self.delete_cowswap_trade_data(cursor)
            elif module_name == 'gnosis_pay':
                self.delete_gnosispay_data(cursor)
            else:
                log.debug(f'Requested to purge {module_name} data from the DB but nothing to do')
                return

            log.debug(f'Purged {module_name} data from the DB')

    def get_used_query_range(self, cursor: DBCursor, name: str) -> tuple[Timestamp, Timestamp] | None:  # noqa: E501
        """Get the last start/end timestamp range that has been queried for name

        Currently possible names are:
        - {connection identifier}_margins
        - {connection identifier}_history_events
        - {connection identifier}_history_events_futures
        - {connection identifier}_lending_history
        - gnosisbridge_{address}
        """
        cursor.execute('SELECT start_ts, end_ts FROM used_query_ranges WHERE name=?', (name,))
        result = cursor.fetchone()
        if result is None:
            return None

        return Timestamp(int(result[0])), Timestamp(int(result[1]))

    def purge_exchange_data(
            self,
            write_cursor: DBCursor,
            location: LocationIdentifier,
            data_type: ExchangePurgeType = ExchangePurgeType.ALL,
    ) -> None:
        """Delete the events of the location's connections and make them query again.

        Only purging everything or the other events forgets the queried ranges. Trades and
        asset movements used to have ranges of their own, which no longer exist.
        """
        connection_ids = DBConnections.identifiers_at_location(write_cursor, location)
        if data_type == ExchangePurgeType.ALL:
            DBConnections.delete_progress(write_cursor, connection_ids)
        elif data_type == ExchangePurgeType.OTHER:
            DBConnections.delete_progress(
                write_cursor,
                connection_ids,
                kinds=['history_events', 'history_events_futures', 'margins'],
            )
        where_clause = 'WHERE location = ?'
        where_bindings: tuple[str, ...] = (location,)
        if data_type == ExchangePurgeType.TRADES:
            where_clause += f' AND type IN ({",".join("?" for _ in EXCHANGE_TRADE_EVENT_TYPES)})'
            where_bindings += tuple(EXCHANGE_TRADE_EVENT_TYPES)
        elif data_type == ExchangePurgeType.ASSET_MOVEMENTS:
            where_clause += (
                f' AND type IN ({",".join("?" for _ in EXCHANGE_ASSET_MOVEMENT_EVENT_TYPES)})'
            )
            where_bindings += tuple(EXCHANGE_ASSET_MOVEMENT_EVENT_TYPES)
        elif data_type == ExchangePurgeType.OTHER:
            excluded_types = tuple(
                EXCHANGE_TRADE_EVENT_TYPES + EXCHANGE_ASSET_MOVEMENT_EVENT_TYPES,
            )
            where_clause += f' AND type NOT IN ({",".join("?" for _ in excluded_types)})'
            where_bindings += excluded_types

        events_db = DBHistoryEvents(database=self)
        if data_type in (ExchangePurgeType.ALL, ExchangePurgeType.ASSET_MOVEMENTS):
            events_db.restore_matched_events_before_purge(
                write_cursor=write_cursor,
                identifiers={
                    row[0] for row in write_cursor.execute(
                        f'SELECT identifier FROM history_events {where_clause}',
                        where_bindings,
                    )
                },
            )

        events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause=where_clause,
            where_bindings=where_bindings,
        )

    def update_used_query_range(self, write_cursor: DBCursor, name: str, start_ts: Timestamp, end_ts: Timestamp) -> None:  # noqa: E501
        write_cursor.execute(
            'INSERT OR REPLACE INTO used_query_ranges(name, start_ts, end_ts) VALUES (?, ?, ?)',
            (name, str(start_ts), str(end_ts)),
        )

    def get_last_balance_save_time(self, cursor: DBCursor) -> Timestamp:
        cursor.execute(
            'SELECT MAX(timestamp) from timed_location_data',
        )
        result = cursor.fetchone()
        if result is None or result[0] is None:
            return Timestamp(0)

        return Timestamp(int(result[0]))

    def add_multiple_location_data(self, write_cursor: DBCursor, location_data: list[LocationData]) -> None:  # noqa: E501
        """Execute addition of multiple location data in the DB

        May raise InputError if a location does not exist or already has data at the timestamp.
        """
        for entry in location_data:
            try:
                write_cursor.execute(
                    'INSERT INTO timed_location_data('
                    '    timestamp, location, usd_value) '
                    ' VALUES(?, ?, ?)',
                    (entry.time, entry.location, entry.usd_value),
                )
            except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
                if DBLocations.get(write_cursor, entry.location) is None:
                    raise InputError(
                        f'Tried to add a timed_location_data for unknown location {entry.location}',  # noqa: E501
                    ) from e
                raise InputError(
                    f'Tried to add a timed_location_data for '
                    f'{entry.location} at already existing timestamp {entry.time}.',
                ) from e

    @staticmethod
    def _invalidate_stream_ownership(
            cursor: DBCursor,
            accounts: Iterable[tuple[SupportedBlockchain, str]],
    ) -> None:
        """A newly tracked endpoint turns an external flow into a transfer or vice versa."""
        affected = {(get_evm_location_code(chain), address) for chain, address in accounts}
        earliest = min((
            timestamp for location, timestamp, sender, receiver in cursor.execute(
                "SELECT h.location,h.timestamp,json_extract(h.extra_data,'$.sender'),"
                "json_extract(h.extra_data,'$.receiver') FROM chain_events_info c "
                'JOIN history_events h ON h.identifier=c.identifier '
                'WHERE c.counterparty=? AND json_valid(h.extra_data)', (CPT_SUPERFLUID,),
            ) if (location, sender) in affected or (location, receiver) in affected
        ), default=None)
        if earliest is not None:
            mark_stale_from_ts(cursor, earliest)

    def add_blockchain_accounts(
            self,
            write_cursor: DBCursor,
            account_data: list[BlockchainAccountData],
    ) -> None:
        # Insert the blockchain account addresses and labels to the DB
        blockchain_accounts_query, bindings_to_insert = [], []
        for entry in account_data:
            blockchain_accounts_query.append((entry.chain.value, entry.address))
            if entry.label:
                bindings_to_insert.append((entry.address, entry.chain.value, entry.label))
        try:
            write_cursor.executemany(
                'INSERT INTO blockchain_accounts(blockchain, account) VALUES (?, ?)',
                blockchain_accounts_query,
            )
            if len(bindings_to_insert) > 0:
                write_cursor.executemany(
                    'INSERT OR REPLACE INTO address_book(address, blockchain, name) VALUES (?, ?, ?)',  # noqa: E501
                    bindings_to_insert,
                )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                f'Blockchain account/s {[x.address for x in account_data]} already exist',
            ) from e

        insert_tag_mappings(write_cursor=write_cursor, data=account_data, object_reference_keys=['address'])  # noqa: E501
        self._invalidate_stream_ownership(
            write_cursor, ((entry.chain, entry.address) for entry in account_data),
        )
        if len(eth_addresses := [
            entry.address for entry in account_data
            if entry.chain == SupportedBlockchain.ETHEREUM
        ]) > 0:
            self._mark_cost_basis_stale_for_eth_accounts(
                write_cursor=write_cursor,
                addresses=eth_addresses,
            )

    def edit_blockchain_accounts(
            self,
            write_cursor: DBCursor,
            account_data: list[BlockchainAccountData],
    ) -> None:
        """Edit the given blockchain accounts

        At this point in the calling chain we should already know that:
        - All tags exist in the DB
        - All accounts exist in the DB
        """
        # Update the blockchain account labels in the DB
        bindings_to_update, bindings_to_delete = [], []
        for entry in account_data:
            if entry.label:
                bindings_to_update.append((entry.address, entry.chain.value, entry.label))
            else:
                bindings_to_delete.append((entry.address, entry.chain.value))

        modified_count, deleted_count = 0, 0
        if len(bindings_to_update) > 0:
            write_cursor.executemany(
                'INSERT OR REPLACE INTO address_book(address, blockchain, name) VALUES (?, ?, ?);',
                bindings_to_update,
            )
            modified_count += write_cursor.rowcount

        if len(bindings_to_delete) > 0:
            write_cursor.executemany(
                'DELETE FROM address_book WHERE address=? AND blockchain=?;',
                bindings_to_delete,
            )
            deleted_count += write_cursor.rowcount

        if modified_count != len(bindings_to_update):
            msg = (
                f'When updating blockchain accounts expected {len(bindings_to_update)} '
                f'modified, but instead there were {modified_count}. Should not happen.'
            )
            log.error(msg)
            raise InputError(msg)

        if deleted_count != len(bindings_to_delete):
            msg = (
                f'When updating blockchain accounts expected {len(bindings_to_delete)} '
                f'deleted, but instead there were {deleted_count}. Should not happen.'
            )
            log.error(msg)
            raise InputError(msg)

        replace_tag_mappings(
            write_cursor=write_cursor,
            data=account_data,
            object_reference_keys=['address'],
        )

    def remove_single_blockchain_accounts(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
            accounts: ListOfBlockchainAddresses,
    ) -> None:
        """Removes the given blockchain accounts from the DB

        May raise:
        - InputError if any of the given accounts to delete did not exist
        """
        # Assure all are there
        accounts_number = write_cursor.execute(
            f'SELECT COUNT(*) from blockchain_accounts WHERE blockchain = ? '
            f'AND account IN ({",".join("?" * len(accounts))})',
            (blockchain.value, *accounts),
        ).fetchone()[0]
        if accounts_number != len(accounts):
            raise InputError(
                f'Tried to remove {len(accounts) - accounts_number} '
                f'{blockchain.value} accounts that do not exist',
            )

        tuples = [(blockchain.value, x) for x in accounts]
        self._invalidate_stream_ownership(write_cursor, ((blockchain, a) for a in accounts))

        # First remove all transaction related information for this address.
        # Needs to happen before the address is removed since removing the address
        # will also remove evmtx_address_mappings, thus making it impossible
        # to figure out which transactions are touched by this address
        if blockchain in EVM_CHAINS_WITH_TRANSACTIONS:
            for address in accounts:
                self.delete_data_for_evm_address(write_cursor, address, blockchain)  # type: ignore

        elif blockchain in SUPPORTED_EVMLIKE_CHAINS:
            for address in accounts:
                self.delete_data_for_evmlike_address(write_cursor, address, blockchain)  # type: ignore

        elif blockchain in SUPPORTED_BITCOIN_CHAINS:
            for address in accounts:
                self.delete_data_for_bitcoin_address(write_cursor, address, blockchain)  # type: ignore  # mypy doesn't understand the blockchain if check
        elif blockchain == SupportedBlockchain.SOLANA:
            solana_tx_db = DBSolanaTx(self)
            for address in accounts:
                solana_tx_db.delete_data_for_address(write_cursor, address)  # type: ignore

        write_cursor.executemany(
            'DELETE FROM blockchain_accounts WHERE '
            'blockchain = ? and account = ?;', tuples,
        )
        if blockchain == SupportedBlockchain.ETHEREUM:
            self._mark_cost_basis_stale_for_eth_accounts(
                write_cursor=write_cursor,
                addresses=accounts,
            )
        if (location_code := get_evm_location_code(blockchain)) is not None:
            delete_balance_checks(
                write_cursor=write_cursor,
                accounts=[(location_code, account) for account in accounts],
            )
            delete_wallet_observations(
                write_cursor=write_cursor,
                accounts=tuple((location_code, account) for account in accounts),
            )
        # Only remove the address' tag mappings if it is no longer tracked on any
        # other chain. The same address (e.g. an EVM address) can be tracked on
        # multiple chains, all sharing a single address-keyed tag mapping, so the
        # mapping must survive until the address is removed from its last chain.
        write_cursor.executemany(
            'DELETE FROM tag_mappings WHERE object_reference = ? AND NOT EXISTS('
            'SELECT 1 FROM blockchain_accounts WHERE account = ?);',
            [(account, account) for account in accounts],
        )

    def get_tokens_for_address(
            self,
            cursor: DBCursor,
            address: ChecksumEvmAddress,
            blockchain: SupportedBlockchain,
            token_exceptions: set[ChecksumEvmAddress],
    ) -> tuple[list[EvmToken] | None, Timestamp | None]:
        """Gets the detected tokens for the given address if the given current time
        is recent enough.

        If not, or if there is no saved entry, return None.
        """
        last_queried_ts = None
        querystr = (
            "SELECT key, value FROM evm_accounts_details WHERE account=? AND chain_id=? "
            "AND (key=? OR key=?) AND NOT EXISTS "
            "(SELECT 1 FROM multisettings WHERE name='ignored_asset' AND "
            "value = evm_accounts_details.value)"
        )
        bindings = (address, blockchain.to_chain_id().serialize_for_db(), EVM_ACCOUNTS_DETAILS_LAST_QUERIED_TS, EVM_ACCOUNTS_DETAILS_TOKENS)  # noqa: E501
        cursor.execute(querystr, bindings)

        returned_list = []
        for (key, value) in cursor:
            if key == EVM_ACCOUNTS_DETAILS_LAST_QUERIED_TS:
                # At the moment last_queried_timestamp is not used. It used to be a cache for the
                # query but since we made token detection not run it is no longer used, but is
                # written. This will probably change in the future again. Related issue:
                # https://github.com/rotki/rotki/issues/5252
                last_queried_ts = deserialize_timestamp(value)
            else:  # should be EVM_ACCOUNTS_DETAILS_TOKENS
                try:
                    # This method is used directly when querying the balances and it is easier
                    # to resolve the token here
                    token = EvmToken(value)
                except (DeserializationError, UnknownAsset):
                    self.msg_aggregator.add_warning(
                        f'Could not deserialize {value} as a token when reading latest '
                        f'tokens list of {address}',
                        classification=LocalDbProblem(entry=UserMessageEntry.TOKEN_LIST),
                    )
                    continue

                if token.evm_address not in token_exceptions:
                    returned_list.append(token)

        if len(returned_list) == 0 and last_queried_ts is None:
            return None, None

        return returned_list, last_queried_ts

    def get_evm_account_proxies(
            self,
            cursor: DBCursor,
            blockchain: SupportedBlockchain,
    ) -> dict[str, dict[ChecksumEvmAddress, set[ChecksumEvmAddress]]]:
        """Return the cached proxy mappings grouped by proxy type and owner address."""
        cursor.execute(
            'SELECT account, proxy_type, proxy_address FROM evm_account_proxies WHERE chain_id=?',
            (blockchain.to_chain_id().serialize_for_db(),),
        )
        mappings: dict[str, dict[ChecksumEvmAddress, set[ChecksumEvmAddress]]] = defaultdict(
            lambda: defaultdict(set),
        )
        for account, proxy_type, proxy_address in cursor:
            mappings[proxy_type][account].add(proxy_address)

        return mappings

    def save_evm_account_proxies(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
            accounts: Sequence[ChecksumEvmAddress],
            mappings: dict[str, dict[ChecksumEvmAddress, set[ChecksumEvmAddress]]],
            proxy_types: Sequence[str],
    ) -> None:
        """Replace the cached mappings of the given proxy types for the given accounts."""
        if len(accounts) == 0:
            return

        chain_id = blockchain.to_chain_id().serialize_for_db()
        placeholders = ', '.join('?' for _ in accounts)
        for proxy_type in proxy_types:
            write_cursor.execute(
                f'DELETE FROM evm_account_proxies WHERE chain_id=? AND proxy_type=? AND account IN ({placeholders})',  # noqa: E501
                (chain_id, proxy_type, *accounts),
            )
        rows = [
            (account, chain_id, proxy_type, proxy_address)
            for proxy_type, owners_to_proxies in mappings.items()
            if proxy_type in proxy_types
            for account, proxies in owners_to_proxies.items()
            for proxy_address in proxies
        ]
        if len(rows) != 0:
            write_cursor.executemany(
                'INSERT OR REPLACE INTO evm_account_proxies '
                '(account, chain_id, proxy_type, proxy_address) VALUES (?, ?, ?, ?)',
                rows,
            )

    def save_tokens_for_address(
            self,
            write_cursor: DBCursor,
            address: ChecksumEvmAddress,
            blockchain: SupportedBlockchain,
            tokens: Sequence[Asset],
    ) -> None:
        """Saves detected tokens for an address"""
        now = ts_now()
        chain_id = blockchain.to_chain_id().serialize_for_db()
        insert_rows: list[tuple[ChecksumEvmAddress, int, str, str | Timestamp]] = [
            (
                address,
                chain_id,
                EVM_ACCOUNTS_DETAILS_TOKENS,
                x.identifier,
            )
            for x in tokens
        ]
        # Also add the update row for the timestamp
        insert_rows.append(
            (
                address,
                chain_id,
                EVM_ACCOUNTS_DETAILS_LAST_QUERIED_TS,
                now,
            ),
        )
        self.add_asset_identifiers(
            write_cursor=write_cursor,
            asset_identifiers=[token.identifier for token in tokens],
        )
        # Delete previous entries for tokens
        write_cursor.execute(
            'DELETE FROM evm_accounts_details WHERE account=? AND chain_id=? AND KEY IN(?, ?)',
            (address, chain_id, EVM_ACCOUNTS_DETAILS_TOKENS, EVM_ACCOUNTS_DETAILS_LAST_QUERIED_TS),
        )
        # Insert new values
        write_cursor.executemany(
            'INSERT OR REPLACE INTO evm_accounts_details '
            '(account, chain_id, key, value) VALUES (?, ?, ?, ?)',
            insert_rows,
        )

    def add_tokens_for_address(
            self,
            write_cursor: DBCursor,
            address: ChecksumEvmAddress,
            blockchain: SupportedBlockchain,
            tokens: Iterable[Asset],
    ) -> None:
        """Adds tokens to the detected tokens of an address keeping the already saved ones.
        Unlike save_tokens_for_address it doesn't touch the last queried timestamp since
        this is not a full token detection."""
        chain_id = blockchain.to_chain_id().serialize_for_db()
        token_identifiers = [token.identifier for token in tokens]
        self.add_asset_identifiers(
            write_cursor=write_cursor,
            asset_identifiers=token_identifiers,
        )
        write_cursor.executemany(
            'INSERT OR IGNORE INTO evm_accounts_details '
            '(account, chain_id, key, value) VALUES (?, ?, ?, ?)',
            [
                (address, chain_id, EVM_ACCOUNTS_DETAILS_TOKENS, token_identifier)
                for token_identifier in token_identifiers
            ],
        )

    def get_cached_token_ids(
            self,
            cursor: DBCursor,
            address: ChecksumEvmAddress,
            chain_id: ChainID,
            token_ids: Collection[str],
    ) -> set[str]:
        """Returns which of the given token identifiers are in the detected tokens of the
        address. Queries by the full primary key in bounded chunks so it doesn't scan the
        detected tokens of other accounts or load every cached token of the chain."""
        cached: set[str] = set()
        for chunk in get_chunks(list(token_ids), n=500):
            cached.update(row[0] for row in cursor.execute(
                'SELECT value FROM evm_accounts_details WHERE account=? AND chain_id=? AND '
                f'key=? AND value IN ({",".join(["?"] * len(chunk))})',
                (address, chain_id.serialize_for_db(), EVM_ACCOUNTS_DETAILS_TOKENS, *chunk),
            ))

        return cached

    def _deserialize_account_blockchain_from_db(
            self,
            chain_str: str,
            account: str,
    ) -> SupportedBlockchain | None:
        try:
            blockchain = SupportedBlockchain.deserialize(chain_str)
        except DeserializationError:
            log.warning(f'Unsupported blockchain {chain_str} found in DB. Ignoring...')
            return None

        if is_valid_db_blockchain_account(blockchain=blockchain, account=account) is False:
            self.msg_aggregator.add_warning(
                f'Invalid {chain_str} account in DB: {account}. '
                f'This should not happen unless the DB was manually modified. '
                f'Skipping entry. This needs to be fixed manually. If you '
                f'can not do that alone ask for help in the issue tracker',
                classification=LocalDbProblem(entry=UserMessageEntry.BLOCKCHAIN_ACCOUNT),
            )
            return None

        return blockchain

    def get_blockchains_for_accounts(
            self,
            cursor: DBCursor,
            accounts: list[BlockchainAddress],
    ) -> list[tuple[BlockchainAddress, SupportedBlockchain]]:
        """Gets all blockchains for the specified accounts.
        Returns a list of tuples containing the address and blockchain entries.
        """
        return [
            (account, blockchain)
            for entry in cursor.execute(
                'SELECT blockchain, account FROM blockchain_accounts '
                f"WHERE account IN ({','.join(['?'] * len(accounts))});",
                accounts,
            )
            if (blockchain := self._deserialize_account_blockchain_from_db(
                chain_str=entry[0],
                account=(account := entry[1]),
            )) is not None
        ]

    def get_evm_accounts(self, cursor: DBCursor) -> list[ChecksumEvmAddress]:
        """Returns a list of unique EVM accounts from all EVM chains."""
        placeholders = ','.join('?' * len(SUPPORTED_EVM_CHAINS))
        cursor.execute(
            f'SELECT DISTINCT account FROM blockchain_accounts WHERE blockchain IN ({placeholders});',  # noqa: E501
            [chain.value for chain in SUPPORTED_EVM_CHAINS],
        )
        return [entry[0] for entry in cursor]

    def get_blockchain_accounts(self, cursor: DBCursor) -> BlockchainAccounts:
        """Returns a Blockchain accounts instance containing all blockchain account addresses"""
        cursor.execute(
            'SELECT blockchain, account FROM blockchain_accounts;',
        )
        accounts_lists = defaultdict(list)
        for entry in cursor:
            if (blockchain := self._deserialize_account_blockchain_from_db(
                chain_str=entry[0],
                account=(account := entry[1]),
            )) is not None:
                accounts_lists[blockchain.get_key()].append(account)

        return BlockchainAccounts(**{x: tuple(y) for x, y in accounts_lists.items()})

    def get_blockchain_account_data(
            self,
            cursor: DBCursor,
            blockchain: SupportedBlockchain,
    ) -> list[SingleBlockchainAccountData]:
        """Returns account data for a particular blockchain.

        Each account entry contains address and potentially label and tags
        """
        query = cursor.execute(
            "SELECT A.account, COALESCE(C1.name, C2.name), "
            "(SELECT group_concat(tag_name, ',') "
            "FROM tag_mappings WHERE object_reference = A.account) "
            "FROM blockchain_accounts AS A "
            "LEFT OUTER JOIN address_book AS C1 "
            "ON C1.address = A.account AND C1.blockchain = A.blockchain "
            "LEFT OUTER JOIN address_book AS C2 "
            "ON C2.address = A.account AND C2.blockchain = ? "
            "WHERE A.blockchain=?;",
            (f'{ADDRESSBOOK_BLOCKCHAIN_GROUP_PREFIX}{blockchain.get_address_chain_group().name}', blockchain.value),  # noqa: E501
        )

        data = []
        for entry in query:
            tags = deserialize_tags_from_db(entry[2])
            data.append(SingleBlockchainAccountData(
                address=entry[0],
                label=entry[1],
                tags=tags,
            ))

        return data

    @overload
    def get_single_blockchain_addresses(
            self,
            cursor: DBCursor,
            blockchain: SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
    ) -> list[ChecksumEvmAddress]:
        ...

    @overload
    def get_single_blockchain_addresses(
            self,
            cursor: DBCursor,
            blockchain: SUPPORTED_BITCOIN_CHAINS_TYPE,
    ) -> list[BTCAddress]:
        ...

    @overload
    def get_single_blockchain_addresses(
            self,
            cursor: DBCursor,
            blockchain: SUPPORTED_SUBSTRATE_CHAINS_TYPE,
    ) -> list[SubstrateAddress]:
        ...

    @overload
    def get_single_blockchain_addresses(
            self,
            cursor: DBCursor,
            blockchain: Literal[SupportedBlockchain.SOLANA],
    ) -> list[SolanaAddress]:
        ...

    def get_single_blockchain_addresses(
            self,
            cursor: DBCursor,
            blockchain: SupportedBlockchain,
    ) -> list[AnyBlockchainAddress]:
        """Returns addresses for a particular blockchain"""
        addresses = []
        cursor.execute(
            'SELECT account FROM blockchain_accounts WHERE blockchain=?',
            (blockchain.value,),
        )
        for entry in cursor:
            if not is_valid_db_blockchain_account(blockchain, entry[0]):
                self.msg_aggregator.add_warning(
                    f'Invalid {blockchain} account in DB: {entry[0]}. '
                    f'This should not happen unless the DB was manually modified. '
                    f'Skipping entry. This needs to be fixed manually. If you '
                    f'can not do that alone ask for help in the issue tracker',
                    classification=LocalDbProblem(entry=UserMessageEntry.BLOCKCHAIN_ACCOUNT),
                )
                continue

            addresses.append(entry[0])

        return addresses

    def is_blockchain_account_tracked(
            self,
            cursor: DBCursor,
            blockchain: SupportedBlockchain,
            account: AnyBlockchainAddress,
    ) -> bool:
        """Return whether the account is currently tracked on the given blockchain."""
        return cursor.execute(
            'SELECT 1 FROM blockchain_accounts WHERE blockchain=? AND account=?',
            (blockchain.value, account),
        ).fetchone() is not None

    def get_manually_tracked_balances(
            self,
            cursor: DBCursor,
            balance_type: BalanceType | None = BalanceType.ASSET,
            include_entries_with_missing_assets: bool = False,
    ) -> list[ManuallyTrackedBalance]:
        """Returns the manually tracked balances from the DB"""
        query_balance_type = ''
        if balance_type is not None:
            query_balance_type = f"WHERE A.category='{balance_type.serialize_for_db()}'"
        query = cursor.execute(
            f"SELECT A.asset, A.label, A.amount, A.location, group_concat(B.tag_name,','), "
            f"A.category, A.id FROM manually_tracked_balances as A "
            f"LEFT OUTER JOIN tag_mappings as B on B.object_reference = A.id "
            f"{query_balance_type} GROUP BY label;",
        )

        data = []
        for entry in query:
            tags = deserialize_tags_from_db(entry[4])
            if (
                (asset_is_missing := not Asset(entry[0]).exists()) is True
                and include_entries_with_missing_assets is False
            ):
                continue

            try:
                balance_type = BalanceType.deserialize_from_db(entry[5])
                data.append(ManuallyTrackedBalance(
                    identifier=entry[6],
                    asset=Asset(entry[0]),
                    label=entry[1],
                    amount=FVal(entry[2]),
                    location=LocationIdentifier(entry[3]),
                    tags=tags,
                    balance_type=balance_type,
                    asset_is_missing=asset_is_missing,
                ))
            except (DeserializationError, ValueError) as e:
                # ValueError would be due to FVal failing
                self.msg_aggregator.add_warning(
                    f'Unexpected data in a ManuallyTrackedBalance entry in the DB: {e!s}',
                    classification=LocalDbProblem(entry=UserMessageEntry.MANUALLY_TRACKED_BALANCE),
                )

        return data

    def add_manually_tracked_balances(self, write_cursor: DBCursor, data: list[ManuallyTrackedBalance]) -> None:  # noqa: E501
        """Adds manually tracked balances in the DB

        May raise:
        - InputError if one of the given balance entries already exist in the DB
        """
        # Insert the manually tracked balances in the DB
        try:
            for entry in data:
                write_cursor.execute(
                    'INSERT INTO manually_tracked_balances(asset, label, amount, location, category) '  # noqa: E501
                    'VALUES (?, ?, ?, ?, ?)', (entry.asset.identifier, entry.label, str(entry.amount), entry.location, entry.balance_type.serialize_for_db()),  # noqa: E501
                )
                entry.identifier = write_cursor.lastrowid
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                f'One of the manually tracked balance entries already exists in the DB. {e!s}',
            ) from e

        insert_tag_mappings(write_cursor=write_cursor, data=data, object_reference_keys=['identifier'])  # noqa: E501

        # make sure assets are included in the global db user owned assets
        GlobalDBHandler.add_user_owned_assets([x.asset for x in data])

    def edit_manually_tracked_balances(self, write_cursor: DBCursor, data: list[ManuallyTrackedBalance]) -> None:  # noqa: E501
        """Edits manually tracked balances

        Edits the manually tracked balances for each of the given balance labels.

        At this point in the calling chain we should already know that:
        - All tags exist in the DB

        May raise:
        - InputError if any of the manually tracked balance labels to edit do not
        exist in the DB or if any of the new labels already exist for a different entry
        """
        # Check that the new labels don't conflict with existing entries
        for entry in data:
            write_cursor.execute(
                'SELECT id FROM manually_tracked_balances WHERE label=? AND id!=?',
                (entry.label, entry.identifier),
            )
            if write_cursor.fetchone() is not None:
                raise InputError(
                    f'A manually tracked balance entry with label "{entry.label}" already exists',
                )

        # Update the manually tracked balance entries in the DB
        tuples = [(
            entry.asset.identifier,
            str(entry.amount),
            entry.location,
            BalanceType.serialize_for_db(entry.balance_type),
            entry.label,
            entry.identifier,
        ) for entry in data]

        write_cursor.executemany(
            'UPDATE manually_tracked_balances SET asset=?, amount=?, location=?, category=?, label=?'  # noqa: E501
            'WHERE id=?;', tuples,
        )
        if write_cursor.rowcount != len(data):
            msg = 'Tried to edit manually tracked balance entry that did not exist in the DB'
            raise InputError(msg)
        replace_tag_mappings(write_cursor=write_cursor, data=data, object_reference_keys=['identifier'])  # noqa: E501

    def remove_manually_tracked_balances(self, write_cursor: DBCursor, ids: list[int]) -> None:
        """
        Removes manually tracked balances for the given ids

        May raise:
        - InputError if any of the given manually tracked balance labels
        to delete did not exist
        """
        tuples = [(x,) for x in ids]
        write_cursor.executemany(
            'DELETE FROM tag_mappings WHERE object_reference = ?;', tuples,
        )
        write_cursor.executemany(
            'DELETE FROM manually_tracked_balances WHERE id = ?;', tuples,
        )
        affected_rows = write_cursor.rowcount
        if affected_rows != len(ids):
            raise InputError(
                f'Tried to remove {len(ids) - affected_rows} '
                f'manually tracked balance ids that do not exist',
            )

    def save_balances_data(
            self,
            write_cursor: DBCursor,
            data: dict[str, Any],
            timestamp: Timestamp,
            main_to_usd_rate: Price,
    ) -> None:
        """The keys of the data dictionary can be any kind of asset plus 'location'
        and 'net_value'. This gives us the balance data per assets, the balance data
        per location and finally the total balance. `main_to_usd_rate` is the conversion
        rate from the main currency to USD.

        The balances are saved in the DB at the given timestamp
        """
        balances = []
        locations = []

        for key, val in data['assets'].items():
            msg = f'at this point the key should be of Asset type and not {type(key)} {key!s}'
            assert isinstance(key, Asset), msg
            balances.append(DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=key,
                amount=val['amount'],
                usd_value=val['value'] * main_to_usd_rate,
            ))

        for key, val in data['liabilities'].items():
            msg = f'at this point the key should be of Asset type and not {type(key)} {key!s}'
            assert isinstance(key, Asset), msg
            balances.append(DBAssetBalance(
                category=BalanceType.LIABILITY,
                time=timestamp,
                asset=key,
                amount=val['amount'],
                usd_value=val['value'] * main_to_usd_rate,
            ))

        for key2, val2 in data['location'].items():
            # Here we know val2 is just a Dict since the key to data is 'location'
            val2 = cast('dict', val2)
            location = deserialize_location_identifier(key2)
            locations.append(LocationData(
                time=timestamp,
                location=location,
                usd_value=str(val2['value'] * main_to_usd_rate),
            ))
        locations.append(LocationData(
            time=timestamp,
            location=LOCATION_TOTAL,  # pylint: disable=no-member
            usd_value=str(data['net_value'] * main_to_usd_rate),
        ))
        try:
            self.add_multiple_balances(write_cursor, balances)
            self.add_multiple_location_data(write_cursor, locations)
        except InputError as err:
            self.msg_aggregator.add_warning(
                str(err),
                classification=LocalDbProblem(entry=UserMessageEntry.BALANCE_SNAPSHOT),
            )

    def add_exchange(
            self,
            name: str,
            connector: str,
            api_key: ApiKey,
            api_secret: ApiSecret | None,
            passphrase: str | None = None,
            kraken_account_type: KrakenAccountType | None = None,
            kraken_futures_api_key: ApiKey | None = None,
            kraken_futures_api_secret: ApiSecret | None = None,
            binance_selected_trade_pairs: list[str] | None = None,
            binance_history_start_ts: Timestamp | None = None,
            region: ExchangeRegion | None = None,
    ) -> ConnectionIdentifier:
        """Persist a new exchange connection. Its data belongs to the exchange's location.

        May raise InputError if the connector is not a supported exchange or the name is taken.
        """
        if connector not in SUPPORTED_EXCHANGES:
            raise InputError(f'Unsupported exchange {connector!s}')

        with self.user_write() as cursor:
            identifier = DBConnections.add(
                write_cursor=cursor,
                name=name,
                connector=ConnectorIdentifier(connector),
                location=exchange_location(connector),
                api_key=api_key,
                api_secret=api_secret,
                passphrase=passphrase,
            ).identifier
            settings: dict[str, Any] = {}
            if connector == LOCATION_KRAKEN:
                if kraken_account_type is not None:
                    settings[KRAKEN_ACCOUNT_TYPE_KEY] = kraken_account_type.serialize()
                if kraken_futures_api_key is not None and kraken_futures_api_secret is not None:
                    settings[KRAKEN_FUTURES_API_KEY_KEY] = kraken_futures_api_key
                    settings[KRAKEN_FUTURES_API_SECRET_KEY] = kraken_futures_api_secret
            if region is not None:
                settings[EXCHANGE_REGIONS[connector].db_key] = region.serialize()
            if connector in (LOCATION_BINANCE, LOCATION_BINANCEUS):
                if binance_selected_trade_pairs is not None:
                    settings[BINANCE_MARKETS_KEY] = json.dumps(binance_selected_trade_pairs)
                now = ts_now()
                if binance_history_start_ts is None:
                    binance_history_start_ts = (
                        imported_history_end
                        if (imported_history_end := self.get_latest_binance_csv_import_timestamp(cursor)) is not None  # noqa: E501
                        else now
                    )

                binance_history_start_ts = min(binance_history_start_ts, now)
                settings[BINANCE_HISTORY_START_TS_KEY] = binance_history_start_ts
                if binance_history_start_ts > 0:
                    self.update_used_query_range(
                        write_cursor=cursor,
                        name=connection_range_name(identifier, 'history_events'),
                        start_ts=Timestamp(0),
                        end_ts=Timestamp(binance_history_start_ts - 1),
                    )
            DBConnections.set_settings(cursor, identifier, settings)
            mark_stale_from_ts(
                write_cursor=cursor,
                from_ts=0,
                include_balances=True,
                include_cost_basis=True,
            )

        return identifier

    @staticmethod
    def get_latest_binance_csv_import_timestamp(cursor: DBCursor) -> Timestamp | None:
        """Return the newest Binance CSV event timestamp in seconds, if one exists."""
        if (timestamp := cursor.execute(
            'SELECT MAX(H.timestamp) FROM history_events H '
            'INNER JOIN history_events_mappings M ON H.identifier=M.parent_identifier '
            'WHERE H.location=? AND M.name=? AND M.value=?',
            (
                LOCATION_BINANCE,
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.IMPORTED_FROM_CSV.serialize_for_db(),
            ),
        ).fetchone()[0]) is None:
            return None

        return Timestamp(ts_ms_to_sec(timestamp))

    def edit_exchange(
            self,
            write_cursor: DBCursor,
            identifier: ConnectionIdentifier,
            new_name: str | None,
            api_key: ApiKey | None,
            api_secret: ApiSecret | None,
            passphrase: str | None,
            kraken_account_type: KrakenAccountType | None,
            kraken_futures_api_key: ApiKey | None,
            kraken_futures_api_secret: ApiSecret | None,
            binance_selected_trade_pairs: list[str] | None,
            region: ExchangeRegion | None,
    ) -> None:
        """May raise InputError if the connection does not exist or the name is taken"""
        DBConnections(self).edit(
            write_cursor=write_cursor,
            identifier=identifier,
            new_name=new_name,
            credentials=ExchangeAuthCredentials(
                api_key=api_key,
                api_secret=api_secret,
                passphrase=passphrase,
            ),
        )
        connection = DBConnections.get(write_cursor, identifier)
        assert connection is not None, 'edit checked that it exists'
        settings: dict[str, Any] = {}
        if connection.connector == LOCATION_KRAKEN:
            if kraken_account_type is not None:
                settings[KRAKEN_ACCOUNT_TYPE_KEY] = kraken_account_type.serialize()
            if kraken_futures_api_key is not None and kraken_futures_api_secret is not None:
                settings[KRAKEN_FUTURES_API_KEY_KEY] = kraken_futures_api_key
                settings[KRAKEN_FUTURES_API_SECRET_KEY] = kraken_futures_api_secret
        if region is not None:
            region_setting = EXCHANGE_REGIONS[connection.connector]
            stored_region = DBConnections.get_settings(write_cursor, identifier).get(region_setting.db_key)  # noqa: E501
            previous_region = (
                stored_region if stored_region is not None
                else next(iter(region_setting.regions)).serialize()
            )
            if previous_region != region.serialize():
                # The old endpoint's coverage cannot establish what the new one has returned.
                write_cursor.execute(
                    'DELETE FROM used_query_ranges WHERE name=?',
                    (connection_range_name(identifier, 'history_events'),),
                )
            settings[region_setting.db_key] = region.serialize()
        if connection.connector in (LOCATION_BINANCE, LOCATION_BINANCEUS) and binance_selected_trade_pairs is not None:  # noqa: E501
            settings[BINANCE_MARKETS_KEY] = json.dumps(binance_selected_trade_pairs)
        DBConnections.set_settings(write_cursor, identifier, settings)

    def remove_exchange(self, write_cursor: DBCursor, identifier: str) -> None:
        """Remove a connection with its settings and progress, and from the non-syncing
        setting. Used for bank connections too. May raise InputError."""
        DBConnections(self).delete(write_cursor, identifier)
        mark_stale_from_ts(
            write_cursor=write_cursor,
            from_ts=0,
            include_balances=True,
            include_cost_basis=True,
        )

    def set_non_syncing_exchanges(
            self,
            write_cursor: DBCursor,
            identifiers: Collection[ConnectionIdentifier],
    ) -> None:
        self.set_setting(
            write_cursor=write_cursor,
            name='non_syncing_exchanges',
            value=serialize_db_setting(
                value=identifiers,
                setting='non_syncing_exchanges',
                is_modifiable=True,
            ),
        )

    def get_exchange_credentials(
            self,
            cursor: DBCursor,
            connectors: Collection[str] | None = None,
    ) -> list[IntegrationConnection]:
        """Every exchange and bank connection, optionally only of the given connectors"""
        return DBConnections.get_all(cursor, connectors)

    def get_exchange_credentials_extras(self, identifier: str) -> dict[str, Any]:
        """Returns any extra settings of an exchange connection"""
        with self.conn.read_ctx() as cursor:
            connection = DBConnections.get(cursor, identifier)
            raw_settings = DBConnections.get_settings(cursor, identifier)

        extras: dict[str, Any] = {}
        connector = connection.connector if connection is not None else None
        region_setting = EXCHANGE_REGIONS.get(connector) if connector is not None else None
        for key, value in raw_settings.items():
            if key not in USER_CREDENTIAL_MAPPING_KEYS:
                log.error('Unknown credential setting %s found in the DB. Skipping.', key)
                continue

            if key == KRAKEN_ACCOUNT_TYPE_KEY:
                try:
                    extras[key] = KrakenAccountType.deserialize(value)
                except DeserializationError as e:
                    log.error('Couldnt deserialize kraken account type from DB. %s', e)
            elif key in (KRAKEN_FUTURES_API_KEY_KEY, KRAKEN_FUTURES_API_SECRET_KEY):
                extras[key] = value
            elif region_setting is not None and key == region_setting.db_key:
                try:
                    extras[REGION_KEY] = region_setting.regions.deserialize(value)
                except DeserializationError as e:
                    log.error('Couldnt deserialize %s region from DB. %s', connector, e)
            elif key == BINANCE_HISTORY_START_TS_KEY:
                try:
                    extras[key] = Timestamp(int(value))
                except ValueError:
                    log.error('Could not deserialize Binance history start timestamp from DB')
            else:  # can only be BINANCE_MARKETS_KEY
                try:
                    extras[key] = json.loads(value)
                except json.JSONDecodeError as e:
                    log.error('Could not deserialize binance markets from DB. %s', e)

        return extras

    @staticmethod
    def set_binance_pairs(write_cursor: DBCursor, identifier: ConnectionIdentifier, pairs: list[str]) -> None:  # noqa: E501
        """Sets the market pairs used by the user on a specific binance connection"""
        DBConnections.set_settings(write_cursor, identifier, {BINANCE_MARKETS_KEY: json.dumps(pairs)})  # noqa: E501

    def get_binance_pairs(self, identifier: ConnectionIdentifier) -> list[str]:
        """Gets the market pairs used by the user on a specific binance connection"""
        with self.conn.read_ctx() as cursor:
            data = DBConnections.get_settings(cursor, identifier).get(BINANCE_MARKETS_KEY)
        return json.loads(data) if data else []

    def write_tuples(
            self,
            write_cursor: DBCursor,
            tuple_type: DBTupleType,
            query: str,
            tuples: Sequence[tuple[Any, ...]],
            **kwargs: SolanaAddress | ChecksumEvmAddress | None,
    ) -> None:
        """
        Helper function to help write multiple tuples of some kind of entry and
        log the error if anything is raised.

        For transactions the query is INSERT OR IGNORE as the uniqueness constraints
        are known in advance. Also when used for inputting transactions make sure that
        for one write it's all for the same chain id.

        For the other tables simple `INSERT` is used but the primary key is a unique
        identifier each time so they can't be considered duplicates.
        """
        relevant_address = kwargs.get('relevant_address')
        try:
            write_cursor.executemany(query, tuples)
            if relevant_address is not None:
                if tuple_type == 'evm_transaction':
                    tx_hash_idx, chain_id_idx = 0, 1
                else:  # relevant address can only be left for internal tx
                    # tuple: (trace_id, from, to, value, gas, gas_used, source, tx_hash, chain_id)
                    tx_hash_idx, chain_id_idx = 7, 8
                write_cursor.executemany(
                    'INSERT OR IGNORE INTO evmtx_address_mappings(tx_id, address) '
                    'SELECT TX.identifier, ? FROM evm_transactions TX WHERE '
                    'TX.tx_hash=? AND TX.chain_id=?',
                    [(relevant_address, x[tx_hash_idx], x[chain_id_idx]) for x in tuples],
                )
        except sqlcipher.IntegrityError:  # pylint: disable=no-member
            # That means that one of the tuples hit a constraint, probably some
            # foreign key connection is broken. Try to put them 1 by one.
            for entry in tuples:
                self.write_single_tuple(
                    write_cursor=write_cursor,
                    tuple_type=tuple_type,
                    query=query,
                    entry=entry,
                    relevant_address=relevant_address,
                )
        except OverflowError:
            self.msg_aggregator.add_error(
                f'Failed to add "{tuple_type}" to the DB with overflow error. '
                f'Check the logs for more details',
                classification=LocalDbProblem(entry=TUPLE_TYPE_ENTRIES[tuple_type]),
            )
            log.error(
                f'Overflow error while trying to add "{tuple_type}" tuples to the'
                f' DB. Tuples: {tuples} with query: {query}',
            )

    @staticmethod
    def should_redecode_after_mapping(
            cursor: DBCursor,
            tx_id: int,
            relevant_address: SolanaAddress | ChecksumEvmAddress,
            tx_ref: bytes,
            location: LocationIdentifier,
    ) -> bool:
        """Check a newly added mapping on an existing transaction. For the first mapping,
        retain a by-hash decode that already attributed an event to this address.
        """
        mapping_table = (
            'solanatx_address_mappings' if location == LOCATION_SOLANA else
            'evmtx_address_mappings'
        )
        return cursor.execute(
            f'SELECT CASE WHEN EXISTS('
            f'SELECT 1 FROM {mapping_table} WHERE tx_id=? AND address!=?'
            f') THEN 1 ELSE NOT EXISTS('
            f'SELECT 1 FROM history_events h '
            f'INNER JOIN chain_events_info c ON h.identifier=c.identifier '
            f'WHERE c.tx_ref=? AND h.location=? AND h.location_label=? LIMIT 1'
            f') END',
            (tx_id, relevant_address, tx_ref, location, relevant_address),
        ).fetchone()[0] == 1

    @staticmethod
    def write_single_tuple(
            write_cursor: DBCursor,
            tuple_type: DBTupleType,
            query: str,
            entry: tuple[Any, ...],
            relevant_address: SolanaAddress | ChecksumEvmAddress | None,
    ) -> tuple[int | None, bool, bool]:
        """Helper to write an entry of a tuple type and handle address mapping.

        Returns (row_id, is_new, should_redecode), where is_new is True if the row was
        freshly inserted and should_redecode is True if an address mapping was added to
        an existing transaction whose decoded events may be stale. row_id is None only
        when a non-UNIQUE constraint error (or InterfaceError) occurs.
        """
        tx_id = None
        is_new = False
        should_redecode = False
        try:
            write_cursor.execute(query, entry)
            if tuple_type == 'evm_transaction':
                if is_new := write_cursor.rowcount == 1:  # capture before SELECT resets rowcount
                    tx_id = write_cursor.lastrowid
                else:
                    tx_id = write_cursor.execute(
                        'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
                        (entry[0], entry[1]),
                    ).fetchone()[0]
                mapping_table = 'evmtx_address_mappings'
            elif tuple_type == 'solana_transaction':
                if is_new := write_cursor.rowcount == 1:
                    tx_id = write_cursor.lastrowid
                else:
                    tx_id = write_cursor.execute(
                        'SELECT identifier FROM solana_transactions WHERE signature=?',
                        (entry[4],),  # signature is the 5th element (index 4) in the entry tuple
                    ).fetchone()[0]
                mapping_table = 'solanatx_address_mappings'
            elif tuple_type == 'solana_instruction':
                is_new = write_cursor.rowcount == 1
                return write_cursor.lastrowid if is_new else None, is_new, should_redecode
            else:
                return tx_id, is_new, should_redecode

            # add address mapping if relevant_address is provided and transaction exists
            if relevant_address is not None and tx_id is not None:
                write_cursor.execute(
                    f'INSERT OR IGNORE INTO {mapping_table}(tx_id, address) VALUES (?, ?)',
                    (tx_id, relevant_address),
                )
                if is_new is False and write_cursor.rowcount == 1:
                    if tuple_type == 'solana_transaction':
                        location, tx_ref = LOCATION_SOLANA, entry[4]
                    else:
                        chain_id = ChainID.deserialize_from_db(entry[1])
                        if chain_id not in EVM_CHAIN_IDS_WITH_TRANSACTIONS:
                            raise DeserializationError(
                                f'Unsupported EVM transaction chain ID {chain_id}',
                            )
                        location, tx_ref = location_from_chain_id(chain_id), entry[0]
                    should_redecode = DBHandler.should_redecode_after_mapping(
                        cursor=write_cursor,
                        tx_id=tx_id,
                        relevant_address=relevant_address,
                        tx_ref=tx_ref,
                        location=location,
                    )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            string_repr = db_tuple_to_str(entry, tuple_type)
            log.warning(
                f'Did not add "{string_repr}" to the DB due to "{e!s}".'
                f'Some other constraint was hit.',
            )
        except sqlcipher.InterfaceError:  # pylint: disable=no-member
            log.critical(f'Interface error with tuple: {entry}')

        return tx_id, is_new, should_redecode

    def add_margin_positions(self, write_cursor: DBCursor, margin_positions: list[MarginPosition]) -> None:  # noqa: E501
        margin_tuples: list[tuple[Any, ...]] = []
        for margin in margin_positions:
            open_time = 0 if margin.open_time is None else margin.open_time
            margin_tuples.append((
                margin.identifier,
                margin.location,
                open_time,
                margin.close_time,
                str(margin.profit_loss),
                margin.pl_currency.identifier,
                str(margin.fee),
                margin.fee_currency.identifier,
                margin.link,
                margin.notes,
            ))

        query = """
            INSERT INTO margin_positions(
              id,
              location,
              open_time,
              close_time,
              profit_loss,
              pl_currency,
              fee,
              fee_currency,
              link,
              notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        self.write_tuples(write_cursor=write_cursor, tuple_type='margin_position', query=query, tuples=margin_tuples)  # noqa: E501

    def get_margin_positions(
            self,
            cursor: DBCursor,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            location: LocationIdentifier | None = None,
    ) -> list[MarginPosition]:
        """Returns a list of margin positions optionally filtered by time and location

        The returned list is ordered from oldest to newest
        """
        query = 'SELECT * FROM margin_positions '
        if location is not None:
            query += f"WHERE location='{location}' "
        query, bindings = form_query_to_filter_timestamps(query, 'close_time', from_ts, to_ts)
        results = cursor.execute(query, bindings)

        margin_positions = []
        for result in results:
            try:
                margin = MarginPosition.deserialize_from_db(result)
            except DeserializationError as e:
                self.msg_aggregator.add_error(
                    f'Error deserializing margin position from the DB. '
                    f'Skipping it. Error was: {e!s}',
                    classification=LocalDbProblem(entry=UserMessageEntry.MARGIN_POSITION),
                )
                continue
            except UnknownAsset as e:
                self.msg_aggregator.add_error(
                    f'Error deserializing margin position from the DB. Skipping it. '
                    f'Unknown asset {e.identifier} found',
                    classification=UnknownAssetSeen(identifier=e.identifier),
                )
                continue
            margin_positions.append(margin)

        return margin_positions

    def get_entries_count(
            self,
            cursor: DBCursor,
            entries_table: Literal[
                'address_book',
                'evm_transactions',
                'entries_notes',
                'user_notes',
                'assets',
                'history_events',
                'accounting_rules',
                'unresolved_remote_conflicts',
                'calendar',
            ],
            op: Literal['OR', 'AND'] = 'OR',
            group_by: str | None = None,
            **kwargs: Any,
    ) -> int:
        """Returns how many of a certain type of entry are saved in the DB

        The unfiltered history_events counts are memoized since they scan the whole
        (potentially huge) table and are queried on every history page request. A
        cached count is only served while the connection's total_changes counter is
        unchanged, i.e. while no DB row has been written since it was computed.
        """
        # snapshot BEFORE counting, so a write racing the count below can only
        # invalidate, never validate, the cached entry
        may_cache = entries_table == 'history_events' and len(kwargs) == 0
        total_changes = self.conn.total_changes if may_cache else 0
        cache_bypassed = self.total_changes_caches_bypassed(cursor)
        if (
            may_cache and
            cache_bypassed is False and
            (cache_entry := self._history_events_count_cache.get(group_by)) is not None and
            cache_entry[1] == total_changes
        ):
            return cache_entry[0]

        if group_by is not None:
            cursorstr = f'SELECT COUNT(DISTINCT {group_by}) from {entries_table}'
        else:
            cursorstr = f'SELECT COUNT(*) from {entries_table}'
        if len(kwargs) != 0:
            cursorstr += ' WHERE'
            cursorstr += op.join([f' {arg} = "{val}" ' for arg, val in kwargs.items()])
        cursorstr += ';'
        cursor.execute(cursorstr)

        count = cursor.fetchone()[0]
        if (
            may_cache and
            cache_bypassed is False and
            # Re-read total_changes before checking the writer state. This ordering ensures
            # that a writer starting after the read either changes the counter or is still
            # visible below, so its pre-commit state can never be cached as current.
            self.conn.total_changes == total_changes and
            self.total_changes_caches_bypassed(cursor) is False
        ):
            self._history_events_count_cache[group_by] = (count, total_changes)
        return count

    def delete_data_for_evm_address(
            self,
            write_cursor: DBCursor,
            address: ChecksumEvmAddress,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
    ) -> None:
        """Deletes all evm related data from the DB for a single evm address"""
        if blockchain == SupportedBlockchain.ETHEREUM:  # mainnet only behaviour
            write_cursor.execute('DELETE FROM used_query_ranges WHERE name = ?', (f'aave_events_{address}',))  # noqa: E501
            write_cursor.execute(  # queried addresses per module
                'DELETE FROM multisettings WHERE name LIKE ? ESCAPE ? AND value = ?',
                ('queried\\_address\\_%', '\\', address),
            )
            # Delete withdrawals related data
            self.delete_dynamic_cache(write_cursor=write_cursor, name=DBCacheDynamic.WITHDRAWALS_TS, address=address)  # noqa: E501
            self.delete_dynamic_cache(write_cursor=write_cursor, name=DBCacheDynamic.WITHDRAWALS_IDX, address=address)  # noqa: E501

        write_cursor.execute(
            'DELETE FROM evm_accounts_details WHERE account=? AND chain_id=?',
            (address, blockchain.to_chain_id().serialize_for_db()),
        )
        write_cursor.execute(
            'DELETE FROM evm_account_proxies WHERE account=? AND chain_id=?',
            (address, blockchain.to_chain_id().serialize_for_db()),
        )

        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name LIKE ? ESCAPE ? AND value = ?',
            (f'{EXTRAINTERNALTXPREFIX}\\_{blockchain.to_chain_id().value}%', '\\', address),
        )

        dbtx = DBEvmTx(self)
        dbtx.delete_transactions(write_cursor=write_cursor, address=address, chain=blockchain)
        if blockchain == SupportedBlockchain.GNOSIS:
            write_cursor.execute(
                'DELETE FROM used_query_ranges WHERE name=?',
                (f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}',),
            )

    def delete_data_for_evmlike_address(
            self,
            write_cursor: DBCursor,
            address: ChecksumEvmAddress,
            blockchain: SUPPORTED_EVMLIKE_CHAINS_TYPE,  # pylint: disable=unused-argument
    ) -> None:
        """Deletes all evmlike chain related data from the DB for a single evm address

        For now it's always gonna be only zksync lite.
        """
        other_addresses = self.get_single_blockchain_addresses(
            cursor=write_cursor,
            blockchain=SupportedBlockchain.ZKSYNC_LITE,
        )
        other_addresses.remove(address)  # exclude the address in question so it's only the others
        self.delete_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED,
            address=address,
        )

        # delete events by tx_hash
        write_cursor.execute(
            'SELECT tx_hash, from_address, to_address FROM zksynclite_transactions WHERE '
            'from_address=? OR to_address=?',
            (address, address),
        )
        hashes_to_remove = [
            x[0] for x in write_cursor
            if x[1] not in other_addresses and x[2] not in other_addresses  # pylint: disable=unsupported-membership-test
        ]
        db_history_events = DBHistoryEvents(database=self)
        for hashes_chunk in get_chunks(hashes_to_remove, n=1000):  # limit num of hashes in a query
            placeholders = ', '.join(['?'] * len(hashes_chunk))
            write_cursor.execute(  # delete transactions themselves
                f'DELETE FROM zksynclite_transactions WHERE tx_hash IN ({placeholders})',
                hashes_chunk,
            )
            db_history_events.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause=f'WHERE identifier IN (SELECT H.identifier FROM history_events H INNER JOIN chain_events_info C ON H.identifier=C.identifier AND C.tx_ref IN ({placeholders}) AND H.location=?)',  # noqa: E501
                where_bindings=tuple(hashes_chunk) + (LOCATION_ZKSYNC_LITE,),
            )

    def delete_data_for_bitcoin_address(
            self,
            write_cursor: DBCursor,
            address: BTCAddress,
            blockchain: SUPPORTED_BITCOIN_CHAINS_TYPE,
    ) -> None:
        """Deletes all bitcoin related data from the DB for a single bitcoin address"""
        DBBitcoinTx(self).delete_data_for_address(
            write_cursor=write_cursor,
            location=(location := location_from_chain(blockchain)),
            address=address,
        )
        DBHistoryEvents(database=self).delete_location_events(
            write_cursor=write_cursor,
            location=location,
            address=address,
        )
        self.delete_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK if blockchain == SupportedBlockchain.BITCOIN else DBCacheDynamic.LAST_BCH_TX_BLOCK,  # noqa: E501
            address=address,
        )

    def set_rotkehlchen_premium(self, credentials: PremiumCredentials) -> None:
        """Save the rotki premium credentials in the DB"""
        # Use write_ctx directly (not user_write) to skip the last_write_ts bump.
        # If we are starting on a new machine then this write is mandatory and to
        # sync with data from server we need an empty last_write_ts in that case.
        with self.conn.write_ctx() as cursor:
            # We don't care about previous value so simple insert or replace should work
            cursor.execute(  # premium credentials always had the external location
                'INSERT OR REPLACE INTO user_credentials'
                '(name, location, api_key, api_secret, passphrase) VALUES (?, ?, ?, ?, ?)',
                ('rotkehlchen', str(LOCATION_EXTERNAL), credentials.serialize_key(), credentials.serialize_secret(), None),  # noqa: E501
            )

    def delete_premium_credentials(self) -> bool:
        """Delete the rotki premium credentials in the DB for the logged-in user"""
        with self.user_write() as cursor:
            try:
                cursor.execute(
                    'DELETE FROM user_credentials WHERE name=?', ('rotkehlchen',),
                )
            except sqlcipher.OperationalError as e:  # pylint: disable=no-member
                log.error(f'Could not delete rotki premium credentials: {e!s}')
                return False
        return True

    def get_rotkehlchen_premium(self, cursor: DBCursor) -> PremiumCredentials | None:
        cursor.execute(
            "SELECT api_key, api_secret FROM user_credentials where name='rotkehlchen';",
        )
        result = cursor.fetchone()
        if result is None:
            return None

        try:
            credentials = PremiumCredentials(
                given_api_key=result[0],
                given_api_secret=result[1],
            )
        except IncorrectApiKeyFormat:
            self.msg_aggregator.add_error(
                'Incorrect rotki API Key/Secret format found in the DB. Skipping ...',
                classification=AuthFailure(service=ROTKI_PREMIUM_SERVICE, account=None),
            )
            return None

        return credentials

    def get_netvalue_exclusions(
            self,
            cursor: DBCursor,
            include_nfts: bool,
            extra_ids: Collection[str] = (),
    ) -> tuple[str, tuple[str, ...]]:
        """Build the asset exclusion subquery shared by snapshot and event net value."""
        # Balances can have the token of an NFT instead of the identifier that was ignored.
        excluded_ids = self.get_tokens_of_nfts(
            cursor=cursor,
            nft_ids=self.get_ignored_asset_ids(cursor, only_nfts=True),
        )
        excluded_ids.update(extra_ids)
        excluded_query = (
            "SELECT value FROM multisettings WHERE name='ignored_asset' "
            'UNION SELECT value FROM json_each(?)'
        )
        bindings: tuple[str, ...] = (json.dumps(list(excluded_ids)),)
        if not include_nfts:
            # Keep the potentially large set of collectibles in SQLite. Compare only the
            # prefix through the separator after the 42-character contract address, either
            # _nft_<address>_ or eip155:<chain>/erc721:<address>/.
            excluded_query += (
                ' UNION SELECT identifier FROM assets WHERE '
                '(identifier GLOB ? OR identifier GLOB ? OR identifier GLOB ? '
                'OR identifier GLOB ?) AND substr(identifier, 1, '
                f'CASE WHEN identifier GLOB ? THEN {len(NFT_DIRECTIVE) + 43} '
                f"ELSE instr(identifier, '/') + {len('erc721:') + 43} END) "
                'COLLATE NOCASE NOT IN (SELECT value FROM json_each(?))'
            )
            bindings += (
                f'{NFT_DIRECTIVE}*', 'eip155:*/erc721:*', 'eip155:*/erc1155:*',
                'solana/nft:*', f'{NFT_DIRECTIVE}*', json.dumps(POSITION_PREFIXES),
            )
        return excluded_query, bindings

    def get_netvalue_data(
            self,
            from_ts: Timestamp,
            include_nfts: bool = True,
    ) -> tuple[list[str], list[str]]:
        """Get all entries of net value data from the DB

        Ignored assets are subtracted from the stored snapshot totals here, at query time,
        instead of being left out when the snapshot is taken. Ignoring is reversible, so the
        per-asset rows have to stay in timed_balances for the value to come back if the asset
        is unignored later.

        Keep the grouped query but add the decimal strings exactly. SQLite SUM converts
        them to floats, so even subtracting 0.1 and 0.2 from 200.3 can display as 199.99.
        """
        with self.conn.read_ctx() as cursor:
            excluded_values: defaultdict[Timestamp, FVal] = defaultdict(FVal)
            excluded_query, bindings = self.get_netvalue_exclusions(cursor, include_nfts)
            query = (
                'SELECT timestamp, category, group_concat(usd_value) FROM timed_balances '
                f'WHERE timestamp >= ? AND currency IN ({excluded_query}) '
                "AND usd_value != '0' GROUP BY timestamp, category"
            )

            asset_category = BalanceType.ASSET.serialize_for_db()  # pylint: disable=no-member
            for timestamp, category, usd_values in cursor.execute(query, (from_ts, *bindings)):
                # FVal strings never contain commas. As with SUM, an imported NaN or
                # Infinity must not turn a whole snapshot into a non-finite value.
                values = map(Decimal, usd_values.split(','))
                subtotal = FVal(sum(filter(Decimal.is_finite, values)))
                # The total is assets minus liabilities, so an excluded liability adds back.
                if category == asset_category:
                    excluded_values[timestamp] += subtotal
                else:
                    excluded_values[timestamp] -= subtotal

            data, times_int = [], []
            for entry in cursor.execute(  # the total entries in ascending time
                'SELECT timestamp, usd_value FROM timed_location_data '
                'WHERE location=? AND timestamp >= ? ORDER BY timestamp ASC;',
                (ROOT_LOCATION_IDENTIFIER, from_ts),
            ):
                times_int.append(entry[0])
                data.append(
                    entry[1] if (excluded := excluded_values.get(entry[0])) is None
                    else str(FVal(entry[1]) - excluded),
                )

        return times_int, data

    @staticmethod
    def _count_distinct_balance_timestamps(
            cursor: DBCursor,
            from_ts: Timestamp,
            to_ts: Timestamp,
    ) -> int:
        """Number of distinct timestamps with any timed balance in the given range."""
        return cursor.execute(
            'SELECT COUNT(DISTINCT timestamp) FROM timed_balances WHERE timestamp BETWEEN ? AND ?',
            (from_ts, to_ts),
        ).fetchone()[0]

    @staticmethod
    def _query_balance_timestamps_and_categories(
            cursor: DBCursor,
            from_ts: Timestamp,
            to_ts: Timestamp,
    ) -> tuple[tuple[Timestamp, ...], tuple[str, ...]]:
        """All (timestamp, category) timed balances in the range, ordered by timestamp ASC."""
        # zip(*cursor) consumes the cursor in a single pass and transposes the rows into a
        # (timestamps, categories) pair, so there is no need to materialize them with fetchall().
        columns = tuple(zip(*cursor.execute(
            'SELECT timestamp, category FROM timed_balances WHERE timestamp BETWEEN ? AND ? '
            'ORDER BY timestamp ASC',
            (from_ts, to_ts),
        ), strict=True))
        if len(columns) == 0:  # no rows in the range
            return (), ()

        all_timestamps, all_categories = columns
        return all_timestamps, all_categories

    def _infer_zero_timed_balances(
            self,
            cursor: DBCursor,
            balances: list[SingleDBAssetBalance],
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            range_data: TimedBalanceRangeData | None = None,
    ) -> list[SingleDBAssetBalance]:
        """
        Given a list of asset specific timed balances, infers the missing zero timed balances
        for the asset. We add 0 balances on the start and end of a period of 0 balances.
        It addresses this issue: https://github.com/rotki/rotki/issues/2822

        Example
        We have the following timed balances for ETH (value, time):
        (1, 1), (1, 2), (2, 3), (5, 7), (5, 12)
        The timestamps of all timed balances in the DB are:
        (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)
        So we need to infer the following zero timed balances:
        (0, 4), (0, 6), (0, 8), (0, 11)

        Keep in mind that in a case like this (1, 1), (1, 2), (5, 4) we will infer (0, 3)
        despite the fact that it is not strictly needed by the front end.

        The two timed_balances scans below depend only on the time range, not on the asset.
        When inferring for many assets of the same range (e.g. a collection) the caller can
        precompute them once and pass `range_data` to avoid re-scanning per asset.
        """
        if len(balances) == 0:
            return []

        if from_ts is None:
            from_ts = Timestamp(0)
        if to_ts is None:
            to_ts = ts_now()

        num_distinct_timestamps = (
            range_data.num_distinct_timestamps if range_data is not None
            else self._count_distinct_balance_timestamps(cursor, from_ts, to_ts)
        )
        asset_timestamps = [b.time for b in balances if b.amount != ZERO]  # ignore timestamps from 0 balances added by the ssf_graph_multiplier setting  # noqa: E501
        if len(asset_timestamps) == num_distinct_timestamps:
            return []

        if range_data is not None:
            all_timestamps, all_categories = range_data.all_timestamps, range_data.all_categories
        else:
            all_timestamps, all_categories = self._query_balance_timestamps_and_categories(cursor, from_ts, to_ts)  # noqa: E501
        # dicts maintain insertion order in python 3.7+
        timestamps_have_asset_balance = dict.fromkeys(all_timestamps, False)
        timestamps_with_asset_balance = dict.fromkeys(asset_timestamps, True)
        timestamps_have_asset_balance.update(timestamps_with_asset_balance)
        prev_has_asset_balance = timestamps_have_asset_balance[all_timestamps[0]]  # the value of the first timestamp  # noqa: E501
        prev_timestamp = all_timestamps[0]
        inferred_balances: list[SingleDBAssetBalance] = []
        is_zero_period_open = False
        last_asset_category = BalanceType.deserialize_from_db(all_categories[-1])  # just a placeholder value, no need to calculate the actual value here  # noqa: E501
        for idx, (timestamp, has_asset_balance) in enumerate(timestamps_have_asset_balance.items()):  # noqa: E501
            if idx == len(timestamps_have_asset_balance) - 1 and has_asset_balance is False:
                # If there is no balance for the last timestamp add a zero balance.
                inferred_balances.append(
                    SingleDBAssetBalance(
                        time=timestamp,
                        amount=ZERO,
                        usd_value=ZERO,
                        category=last_asset_category,
                    ),
                )
            elif has_asset_balance is False and prev_has_asset_balance is True:
                # add the start of a zero balance period
                inferred_balances.append(
                    SingleDBAssetBalance(
                        time=timestamp,
                        amount=ZERO,
                        usd_value=ZERO,
                        category=BalanceType.deserialize_from_db(all_categories[idx - 1]),  # the category of the previous timed_balance of the asset  # noqa: E501
                    ),
                )
                is_zero_period_open = True
            elif has_asset_balance is True and prev_has_asset_balance is False and is_zero_period_open is True:  # noqa: E501
                # add the end of a zero balance period
                inferred_balances.append(
                    SingleDBAssetBalance(
                        time=prev_timestamp,
                        amount=ZERO,
                        usd_value=ZERO,
                        category=inferred_balances[-1].category,  # the category of the asset at the start of the zero balance period  # noqa: E501
                    ),
                )
                is_zero_period_open = False
                last_asset_category = inferred_balances[-1].category
            elif has_asset_balance is True:
                last_asset_category = BalanceType.deserialize_from_db(all_categories[idx])
            prev_has_asset_balance, prev_timestamp = has_asset_balance, timestamp
        return inferred_balances

    def query_timed_balances(
            self,
            cursor: DBCursor,
            asset: Asset,
            balance_type: BalanceType,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
            settings: DBSettings | None = None,
            range_data: TimedBalanceRangeData | None = None,
    ) -> list[SingleDBAssetBalance]:
        """Query all balance entries for an asset and balance type within a range of timestamps

        `settings` and `range_data` may be passed by callers that query many assets over the
        same range (e.g. `query_collection_timed_balances`) to avoid re-reading settings and
        re-scanning timed_balances for the zero-balance inference once per asset.
        """
        if from_ts is None:
            from_ts = Timestamp(0)
        if to_ts is None:
            to_ts = ts_now()

        if settings is None:
            # cached settings are kept in sync on write, so avoid a full settings DB
            # read + deserialization on every per-asset timed-balances query
            settings = CachedSettings().get_settings()
        querystr = (
            'SELECT timestamp, amount, usd_value, category FROM timed_balances '
            'WHERE timestamp BETWEEN ? AND ? AND currency=?'
        )
        bindings = [from_ts, to_ts, asset.identifier]

        if settings.treat_eth2_as_eth and asset == A_ETH:
            querystr = querystr.replace('currency=?', 'currency IN (?,?)')
            bindings.append('ETH2')

        querystr += ' AND category=?'
        bindings.append(balance_type.serialize_for_db())
        querystr += ' ORDER BY timestamp ASC;'

        cursor.execute(querystr, bindings)
        results = cursor.fetchall()
        balances = []
        results_length = len(results)
        for idx, result in enumerate(results):
            entry_time = result[0]
            category = BalanceType.deserialize_from_db(result[3])
            balances.append(
                SingleDBAssetBalance(
                    time=entry_time,
                    amount=FVal(result[1]),
                    usd_value=FVal(result[2]),
                    category=category,
                ),
            )
            if settings.ssf_graph_multiplier == 0 or idx == results_length - 1:
                continue

            next_result_time = results[idx + 1][0]
            max_diff = settings.balance_save_frequency * HOUR_IN_SECONDS * settings.ssf_graph_multiplier  # noqa: E501
            while next_result_time - entry_time > max_diff:
                entry_time += settings.balance_save_frequency * HOUR_IN_SECONDS
                if entry_time >= next_result_time:
                    break

                balances.append(
                    SingleDBAssetBalance(
                        time=entry_time,
                        amount=ZERO,
                        usd_value=ZERO,
                        category=category,
                    ),
                )

        if settings.infer_zero_timed_balances is True:
            inferred_balances = self._infer_zero_timed_balances(cursor, balances, from_ts, to_ts, range_data=range_data)  # noqa: E501
            if len(inferred_balances) != 0:
                balances.extend(inferred_balances)
                balances.sort(key=lambda x: x.time)

        if settings.treat_eth2_as_eth and asset.identifier == 'ETH':
            return combine_asset_balances(balances)

        return balances

    def query_collection_timed_balances(
            self,
            cursor: DBCursor,
            collection_id: int,
            from_ts: Timestamp | None = None,
            to_ts: Timestamp | None = None,
    ) -> list[SingleDBAssetBalance]:
        """Query all balance entries for all assets of a collection within a range of timestamps
        """
        if from_ts is None:
            from_ts = Timestamp(0)
        if to_ts is None:
            to_ts = ts_now()

        # Read settings and (when zero-inference is on) the asset-independent timed_balances
        # timestamps once, then reuse them for every asset of the collection instead of
        # re-reading settings and re-scanning timed_balances per asset. infer_zero_timed_balances
        # is a cached setting kept in sync on write, so read it from CachedSettings to avoid a
        # full settings DB read + deserialization.
        settings = CachedSettings().get_settings()
        range_data = None
        if settings.infer_zero_timed_balances is True:
            all_timestamps, all_categories = self._query_balance_timestamps_and_categories(cursor, from_ts, to_ts)  # noqa: E501
            range_data = TimedBalanceRangeData(
                num_distinct_timestamps=self._count_distinct_balance_timestamps(cursor, from_ts, to_ts),  # noqa: E501
                all_timestamps=all_timestamps,
                all_categories=all_categories,
            )

        with GlobalDBHandler().conn.read_ctx() as global_cursor:
            global_cursor.execute(
                'SELECT asset FROM multiasset_mappings WHERE collection_id=?',
                (collection_id,),
            )
            asset_balances: list[SingleDBAssetBalance] = []
            for x in global_cursor:
                asset_balances.extend(self.query_timed_balances(
                    cursor=cursor,
                    asset=Asset(x[0]),
                    balance_type=BalanceType.ASSET,
                    from_ts=from_ts,
                    to_ts=to_ts,
                    settings=settings,
                    range_data=range_data,
                ))

        asset_balances.sort(key=lambda x: x.time)
        return combine_asset_balances(asset_balances)

    def query_owned_assets(self, cursor: DBCursor) -> list[Asset]:
        """Query the DB for a list of all assets ever owned

        The assets are taken from:
        - Balance snapshots
        - Manual balances
        """
        # but think on the performance. This is a synchronous api call so if
        # it starts taking too much time the calling logic needs to change
        results = set()
        asset_ids_by_table: dict[str, set[str]] = {}
        for table_entry in TABLES_WITH_ASSETS:
            table_name = table_entry[0]
            columns = table_entry[1:]
            columns_str = ', '.join(columns)
            bindings: tuple | tuple[str] = ()
            condition = ''
            if table_name in {'manually_tracked_balances', 'timed_balances'}:
                bindings = (BalanceType.LIABILITY.serialize_for_db(),)
                condition = ' WHERE category!=?'

            try:
                cursor.execute(
                    f'SELECT DISTINCT {columns_str} FROM {table_name} {condition};',
                    bindings,
                )
            except sqlcipher.OperationalError as e:    # pylint: disable=no-member
                log.error(f'Could not fetch assets from table {table_name}. {e!s}')
                continue

            table_asset_ids: set[str] = set()
            for result in cursor:
                for asset_id in result:
                    if asset_id is None:
                        continue
                    if isinstance(asset_id, str) is False:
                        self.msg_aggregator.add_error(
                            f'Asset with non-string type {type(asset_id)} found in the '
                            f'database. Skipping it.',
                            classification=LocalDbProblem(entry=UserMessageEntry.ASSET),
                        )
                        continue
                    table_asset_ids.add(asset_id)

            if len(table_asset_ids) != 0:
                asset_ids_by_table[table_name] = table_asset_ids

        all_asset_ids = set().union(*asset_ids_by_table.values()) if asset_ids_by_table else set()
        normalized_map, unknown_ids = AssetResolver.bulk_check_existence(all_asset_ids)
        for table_name, table_asset_ids in asset_ids_by_table.items():
            for asset_id in table_asset_ids:
                if asset_id in unknown_ids:
                    if table_name == 'manually_tracked_balances':
                        self.msg_aggregator.add_warning(
                            f'Unknown/unsupported asset {asset_id} found in the '
                            f'manually tracked balances. Have you modified the assets DB? '
                            f'Make sure that the aforementioned asset is in there.',
                            classification=UnknownAssetSeen(identifier=asset_id),
                        )
                    else:
                        log.debug(
                            f'Unknown/unsupported asset {asset_id} found in the database '
                            f'If you believe this should be supported open an issue in github',
                        )
                    continue

                results.add(Asset(normalized_map.get(asset_id, asset_id)))

        return list(results)

    def update_owned_assets_in_globaldb(self, cursor: DBCursor) -> None:
        """Makes sure all owned assets of the user are in the Global DB"""
        assets = self.query_owned_assets(cursor)
        GlobalDBHandler.add_user_owned_assets(assets)

    def add_asset_identifiers(self, write_cursor: DBCursor, asset_identifiers: list[str]) -> None:
        """Mirror identifiers in bounded bulk inserts, ignoring those already present."""
        for chunk in get_chunks(list(dict.fromkeys(asset_identifiers)), n=SQL_VARIABLE_CHUNK_SIZE):
            placeholders = ','.join(['(?)'] * len(chunk))
            write_cursor.execute(
                f'INSERT OR IGNORE INTO assets(identifier) VALUES {placeholders}',
                chunk,
            )

    def sync_globaldb_assets(self, write_cursor: DBCursor) -> None:
        """Mirror all global identifiers and repair spam exclusions at login and restore."""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            self.add_asset_identifiers(
                write_cursor=write_cursor,
                asset_identifiers=[
                    row[0] for row in cursor.execute('SELECT identifier FROM assets')
                ],
            )
            spam = get_spam_asset_ids(cursor)
        self.ignore_multiple_assets(write_cursor, list(spam))

    def sync_spam_assets(self) -> None:
        """Reconcile global spam changes before accounting snapshots the profile's exclusions."""
        globaldb = GlobalDBHandler()
        generation = self._ignored_assets_flush_generation
        state = globaldb.get_change_state() if self._may_cache_ignored_assets(generation) else None
        if state is not None and self._spam_sync_state == (state, generation):
            return

        with self.conn.read_ctx() as cursor:
            ignored = self.get_ignored_asset_ids(cursor)
        with globaldb.conn.read_ctx() as cursor:
            spam = get_spam_asset_ids(cursor)
        if spam <= ignored:
            if (
                state is not None and state == globaldb.get_change_state() and
                self._may_cache_ignored_assets(generation)
            ):
                self._spam_sync_state = (state, generation)
            return

        # A concurrent unmark may have completed while waiting for the profile writer.
        with self.user_write() as write_cursor, globaldb.conn.read_ctx() as cursor:
            missing = list(get_spam_asset_ids(cursor) - self.get_ignored_asset_ids(write_cursor))
            if len(missing) == 0:
                return
            deleted = self.ignore_multiple_assets(write_cursor, missing)
        if deleted > 0:
            self.msg_aggregator.add_message(
                message_type=WSMessageType.DATA_ISSUES_REMOVED, data={'assets': missing},
            )

    def delete_asset_identifier(self, write_cursor: DBCursor, asset_id: str) -> None:
        """Deletes an asset identifier from the user db asset identifier table

        May raise:
        - InputError if a foreign key error is encountered during deletion
        """
        try:
            write_cursor.execute(
                'DELETE FROM assets WHERE identifier=?;',
                (asset_id,),
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                f'Failed to delete asset with id {asset_id} from the DB since '
                f'the user owns it now or did some time in the past',
            ) from e

    def replace_asset_identifier(self, source_identifier: str, target_asset: Asset) -> None:
        """Replaces a given source identifier either both in the global or the local
        user DB with another given asset. There is some limitations/checks for the
        source and target. This is not checked here but at the api level. The limitations are:
        - source and target should not both be EVM assets
        - source and target should not be the same

        DO NOT call this without these checks as it will put the DBs in an inconsistent state.

        May raise:
        - UnknownAsset if the source_identifier can be found nowhere
        - InputError if it's not possible to perform the replacement for some reason
        """
        globaldb = GlobalDBHandler()
        globaldb_data = globaldb.get_asset_data(identifier=source_identifier, form_with_incomplete_data=True)  # noqa: E501

        with self.conn.read_ctx() as cursor:
            userdb_query = cursor.execute(
                'SELECT COUNT(*) FROM assets WHERE identifier=?;', (source_identifier,),
            ).fetchone()[0]

        if userdb_query == 0 and globaldb_data is None:
            raise UnknownAsset(source_identifier)

        if globaldb_data is not None:
            globaldb.delete_asset_by_identifier(source_identifier)

        if userdb_query != 0:
            # Merge the source and target rows in the timed_balances table. The summation
            # is done in python with FVal because amount/usd_value are TEXT columns holding
            # arbitrary-precision values; SQLite's SUM() would coerce them to floats and
            # corrupt the stored balances. Collapsing per (category, timestamp) here also
            # guarantees a single resulting row, which a plain UPDATE could not (it would
            # leave the target's own row behind, duplicating and double-counting it).
            merged: dict[tuple[str, int], list[FVal]] = defaultdict(lambda: [ZERO, ZERO])
            with self.conn.read_ctx() as cursor:
                cursor.execute(
                    'SELECT category, timestamp, amount, usd_value FROM timed_balances '
                    'WHERE currency IN (?, ?)',
                    (source_identifier, target_asset.identifier),
                )
                for category, timestamp, amount, usd_value in cursor:
                    totals = merged[category, timestamp]
                    totals[0] += FVal(amount)
                    totals[1] += FVal(usd_value)

            with self.user_write() as write_cursor:
                write_cursor.execute(
                    'DELETE FROM timed_balances WHERE currency IN (?, ?)',
                    (source_identifier, target_asset.identifier),
                )
                write_cursor.executemany(
                    'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
                    'VALUES(?, ?, ?, ?, ?)',
                    [
                        (category, timestamp, target_asset.identifier, str(amount), str(usd_value))
                        for (category, timestamp), (amount, usd_value) in merged.items()
                    ],
                )
                # the tricky part here is that we need to disable foreign keys for this
                # approach and disabling foreign keys needs a commit. So rollback is impossible.
                # But there is no way this can fail. (famous last words)
                write_cursor.executescript('PRAGMA foreign_keys = OFF;')
                write_cursor.execute(
                    'DELETE from assets WHERE identifier=?;',
                    (target_asset.identifier,),
                )
                write_cursor.executescript('PRAGMA foreign_keys = ON;')
                write_cursor.execute(
                    'UPDATE assets SET identifier=? WHERE identifier=?;',
                    (target_asset.identifier, source_identifier),
                )
                delete_balance_checks(  # the history events now sit under the target asset
                    write_cursor=write_cursor,
                    assets=(source_identifier, target_asset.identifier),
                )
                # The identity changed, so neither the observations nor the derived metrics of
                # either identity describe the new asset. A stop is not merged into the target
                # bucket: the stale marker requests a full reprocess, which recomputes both
                # metrics and stops under the new identity.
                delete_wallet_observations(
                    write_cursor=write_cursor,
                    assets=(source_identifier, target_asset.identifier),
                )
                write_cursor.executemany(
                    'DELETE FROM event_metrics WHERE asset = ?',
                    [(source_identifier,), (target_asset.identifier,)],
                )
                write_cursor.executemany(
                    'DELETE FROM bucket_processing_stops WHERE asset = ?',
                    [(source_identifier,), (target_asset.identifier,)],
                )
                mark_stale_from_ts(write_cursor=write_cursor, from_ts=0)

    def get_latest_location_value_distribution(self) -> list[LocationData]:
        """Gets the latest location data

        Returns a list of `LocationData` all at the latest timestamp.
        Essentially this returns the distribution of netvalue across all locations
        """
        with self.conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT timestamp, location, usd_value FROM timed_location_data WHERE '
                'timestamp=(SELECT MAX(timestamp) FROM timed_location_data) AND usd_value!=0;',
            )
            return [LocationData(
                time=x[0],
                location=x[1],
                usd_value=x[2],
            ) for x in cursor]

    def get_latest_asset_value_distribution(self) -> list[DBAssetBalance]:
        """Gets the latest asset distribution data

        Returns a list of `DBAssetBalance` all at the latest timestamp.
        Essentially this returns the distribution of netvalue across all assets

        This will NOT include liabilities

        The list is sorted by usd value going from higher to lower
        """
        with self.conn.read_ctx() as cursor:
            ignored_asset_ids = self.get_ignored_asset_ids(cursor)
            treat_eth2_as_eth = CachedSettings().get_settings().treat_eth2_as_eth
            cursor.execute(
                'SELECT timestamp, currency, amount, usd_value, category FROM timed_balances '
                'WHERE timestamp=(SELECT MAX(timestamp) from timed_balances) AND category = ? '
                'ORDER BY CAST(usd_value AS REAL) DESC;',
                (BalanceType.ASSET.serialize_for_db(),),  # pylint: disable=no-member
            )
            asset_balances = []
            eth_balance = DBAssetBalance(
                time=Timestamp(0),
                category=BalanceType.ASSET,
                asset=A_ETH,
                amount=ZERO,
                usd_value=ZERO,
            )
            for result in cursor:
                asset = Asset(result[1]).check_existence()
                time = Timestamp(result[0])
                amount = FVal(result[2])
                usd_value = FVal(result[3])
                if asset.identifier in ignored_asset_ids:
                    continue
                # show eth & eth2 as eth in value distribution by asset
                if treat_eth2_as_eth is True and asset in (A_ETH, A_ETH2):
                    eth_balance.time = time
                    eth_balance.amount += amount
                    eth_balance.usd_value += usd_value
                else:
                    asset_balances.append(
                        DBAssetBalance(
                            time=time,
                            asset=asset,
                            amount=amount,
                            usd_value=usd_value,
                            category=BalanceType.deserialize_from_db(result[4]),
                        ),
                    )
            # only add the eth_balance if it contains a balance > 0
            if eth_balance.amount > ZERO:
                # respect descending order `usd_value`
                for index, balance in enumerate(asset_balances):
                    if eth_balance.usd_value > balance.usd_value:
                        asset_balances.insert(index, eth_balance)
                        break
                else:
                    asset_balances.append(eth_balance)
        return asset_balances

    def get_tags(self, cursor: DBCursor) -> dict[str, Tag]:
        tags_mapping: dict[str, Tag] = {}
        cursor.execute(
            'SELECT name, description, background_color, foreground_color FROM tags;',
        )
        # fetchall() on purpose: it materializes the rows under a single statement_lock
        # hold and resets the statement immediately, so other threads sharing the
        # connection can't interleave with a statement left open mid-iteration.
        for result in cursor.fetchall():
            name = result[0]
            description = result[1]

            if description is not None and not isinstance(description, str):
                self.msg_aggregator.add_warning(
                    f'Tag {name} with invalid description found in the DB. Skipping tag',
                    classification=LocalDbProblem(entry=UserMessageEntry.TAG),
                )
                continue

            try:
                background_color = deserialize_hex_color_code(result[2])
                foreground_color = deserialize_hex_color_code(result[3])
            except DeserializationError as e:
                self.msg_aggregator.add_warning(
                    f'Tag {name} with invalid color code found in the DB. {e!s}. Skipping tag',
                    classification=LocalDbProblem(entry=UserMessageEntry.TAG),
                )
                continue

            tags_mapping[name] = Tag(
                name=name,
                description=description,
                background_color=background_color,
                foreground_color=foreground_color,
            )

        return tags_mapping

    def add_tag(
            self,
            write_cursor: DBCursor,
            name: str,
            description: str | None,
            background_color: HexColorCode,
            foreground_color: HexColorCode,
    ) -> None:
        """Adds a new tag to the DB

        Raises:
        - TagConstraintError: If the tag with the given name already exists
        """
        try:
            write_cursor.execute(
                'INSERT INTO tags'
                '(name, description, background_color, foreground_color) VALUES (?, ?, ?, ?)',
                (name, description, background_color, foreground_color),
            )
        except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
            msg = str(e)
            if 'UNIQUE constraint failed: tags.name' in msg:
                raise TagConstraintError(
                    f'Tag with name {name} already exists. Tag name matching is case insensitive.',
                ) from e

            # else something really bad happened
            log.error(f'Unexpected DB error: {msg} while adding a tag')
            raise

    def edit_tag(
            self,
            write_cursor: DBCursor,
            name: str,
            new_name: str | None,
            description: str | None,
            background_color: HexColorCode | None,
            foreground_color: HexColorCode | None,
    ) -> None:
        """Edits a tag already existing in the DB

        Raises:
        - TagConstraintError: If the tag name to edit does not exist in the DB
          or if trying to rename a reserved system tag.
        - InputError: If no field to edit was given.
        """
        if name.lower() == CONTRACT_TAG_NAME.lower() and new_name is not None:
            raise TagConstraintError(f'Cannot rename reserved system tag "{name}"')

        if new_name == name:
            new_name = None

        if new_name is not None and new_name.lower() != name.lower():  # TODO: Perhaps this can be simplified by changing DB schema to have an int primary key and lose the complicated logic here # noqa: E501
            write_cursor.execute(  # name editing case. Create new tag, copy old tag & mappings to it, delete old tag  # noqa: E501
                'SELECT description, background_color, foreground_color FROM tags WHERE name = ?;',
                (name,),
            )
            result = write_cursor.fetchone()
            if result is None:
                raise TagConstraintError(
                    f'Tried to edit tag with name "{name}" which does not exist',
                )

            updated_description = description if description is not None else result[0]
            updated_background = background_color if background_color is not None else result[1]
            updated_foreground = foreground_color if foreground_color is not None else result[2]

            try:
                write_cursor.execute(
                    'INSERT INTO tags(name, description, background_color, foreground_color) '
                    'VALUES (?, ?, ?, ?)',
                    (new_name, updated_description, updated_background, updated_foreground),
                )
            except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
                msg = str(e)
                if 'UNIQUE constraint failed: tags.name' in msg:
                    msg = f'Tag with name {new_name} already exists. Tag name matching is case insensitive.'  # noqa: E501
                else:
                    msg = f'Unexpected DB error: {msg} while editing a tag'
                    log.error(msg)

                raise TagConstraintError(msg) from e

            write_cursor.execute(
                'UPDATE tag_mappings SET tag_name = ? WHERE tag_name = ? COLLATE NOCASE;',
                (new_name, name),
            )
            write_cursor.execute('DELETE FROM tags WHERE name = ?;', (name,))
            return

        query_values = []
        querystr = 'UPDATE tags SET '
        if new_name is not None:
            querystr += 'name = ?,'
            query_values.append(new_name)
        if description is not None:
            querystr += 'description = ?,'
            query_values.append(description)
        if background_color is not None:
            querystr += 'background_color = ?,'
            query_values.append(background_color)
        if foreground_color is not None:
            querystr += 'foreground_color = ?,'
            query_values.append(foreground_color)

        if len(query_values) == 0:
            raise InputError(f'No field was given to edit for tag "{name}"')

        querystr = querystr[:-1] + 'WHERE name = ?;'
        query_values.append(name)
        write_cursor.execute(querystr, query_values)
        if write_cursor.rowcount < 1:
            raise TagConstraintError(
                f'Tried to edit tag with name "{name}" which does not exist',
            )
        if new_name is not None:
            write_cursor.execute(
                'UPDATE tag_mappings SET tag_name = ? WHERE tag_name = ? COLLATE NOCASE;',
                (new_name, name),
            )

    def delete_tag(self, write_cursor: DBCursor, name: str) -> None:
        """Deletes a tag already existing in the DB

        Raises:
        - TagConstraintError: If the tag name to delete does not exist in the DB
          or if the tag is a reserved system tag.
        """
        if name.lower() == CONTRACT_TAG_NAME.lower():
            raise TagConstraintError(f'Cannot delete reserved system tag "{name}"')

        write_cursor.execute(
            'DELETE FROM tag_mappings WHERE '
            'tag_name = ?;', (name,),
        )
        write_cursor.execute('DELETE from tags WHERE name = ?;', (name,))
        if write_cursor.rowcount < 1:
            raise TagConstraintError(
                f'Tried to delete tag with name "{name}" which does not exist',
            )

    def ensure_tags_exist(
            self,
            cursor: DBCursor,
            given_data: (
                list[SingleBlockchainAccountData] |
                list[BlockchainAccountData] |
                list[ManuallyTrackedBalance] |
                list[XpubData]
            ),
            action: Literal['adding', 'editing'],
            data_type: Literal['blockchain accounts', 'manually tracked balances', 'bitcoin xpub', 'bitcoin cash xpub'],  # noqa: E501
    ) -> None:
        """Make sure that tags included in the data exist in the DB

        May Raise:
        - TagConstraintError if the tags don't exist in the DB
        """
        existing_tags = self.get_tags(cursor)
        # tag comparison is case-insensitive
        existing_tag_keys = [key.lower() for key in existing_tags]

        unknown_tags: set[str] = set()
        for entry in given_data:
            if entry.tags is not None:
                unknown_tags.update(
                    # tag comparison is case-insensitive
                    {t.lower() for t in entry.tags}.difference(existing_tag_keys),
                )

        if len(unknown_tags) != 0:
            raise TagConstraintError(
                f'When {action} {data_type}, unknown tags '
                f'{", ".join(unknown_tags)} were found',
            )

    def add_bitcoin_xpub(
            self,
            write_cursor: DBCursor,
            xpub_data: XpubData,
    ) -> None:
        """Add the xpub to the DB

        May raise:
        - InputError if the xpub data already exist
        """
        try:
            write_cursor.execute(
                'INSERT INTO xpubs(xpub, derivation_path, label, blockchain, xpub_type) '
                'VALUES (?, ?, ?, ?, ?)',
                (
                    xpub_data.xpub.xpub,
                    xpub_data.serialize_derivation_path_for_db(),
                    xpub_data.label,
                    xpub_data.blockchain.value,
                    xpub_data.serialize_xpub_type_for_db(),
                ),
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                f'Xpub {xpub_data.xpub.xpub} for {xpub_data.blockchain.value} with '
                f'derivation path {xpub_data.derivation_path} is already tracked',
            ) from e

    def delete_bitcoin_xpub(
            self,
            write_cursor: DBCursor,
            xpub_data: XpubData,
    ) -> None:
        """Deletes an xpub from the DB. Also deletes all derived addresses and mappings

        May raise:
        - InputError if the xpub does not exist in the DB
        """
        write_cursor.execute(
            'SELECT COUNT(*) FROM xpubs WHERE xpub=? AND derivation_path IS ? AND blockchain=?;',
            (
                xpub_data.xpub.xpub,
                xpub_data.serialize_derivation_path_for_db(),
                xpub_data.blockchain.value,
            ),
        )
        if write_cursor.fetchone()[0] == 0:
            derivation_str = (
                'no derivation path' if xpub_data.derivation_path is None else
                f'derivation path {xpub_data.derivation_path}'
            )
            raise InputError(
                f'Tried to remove non existing xpub {xpub_data.xpub.xpub} '
                f'for {xpub_data.blockchain!s} with {derivation_str}',
            )

        # Delete the tag mappings for all derived addresses
        write_cursor.execute(
            'DELETE FROM tag_mappings WHERE '
            'object_reference IN ('
            'SELECT address from xpub_mappings WHERE xpub=? AND derivation_path IS ? AND blockchain IS ?);',  # noqa: E501
            (
                xpub_data.xpub.xpub,
                xpub_data.serialize_derivation_path_for_db(),
                xpub_data.blockchain.value,
            ),
        )
        # Delete the tag mappings for the xpub itself (type ignore is for xpub is not None
        key = xpub_data.xpub.xpub + xpub_data.serialize_derivation_path_for_db()  # type: ignore
        write_cursor.execute('DELETE FROM tag_mappings WHERE object_reference=?', (key,))
        # Delete any derived addresses
        write_cursor.execute(
            'DELETE FROM blockchain_accounts WHERE blockchain=? AND account IN ('
            'SELECT address from xpub_mappings WHERE xpub=? AND derivation_path IS ? AND blockchain=?);',  # noqa: E501
            (
                xpub_data.blockchain.value,
                xpub_data.xpub.xpub,
                xpub_data.serialize_derivation_path_for_db(),
                xpub_data.blockchain.value,
            ),
        )
        # And then finally delete the xpub itself
        write_cursor.execute(
            'DELETE FROM xpubs WHERE xpub=? AND derivation_path IS ? AND blockchain=?;',
            (
                xpub_data.xpub.xpub,
                xpub_data.serialize_derivation_path_for_db(),
                xpub_data.blockchain.value,
            ),
        )

    def edit_bitcoin_xpub(self, write_cursor: DBCursor, xpub_data: XpubData) -> None:
        """Edit the xpub tags and label

        May raise:
        - InputError if the xpub data already exist
        """
        try:
            write_cursor.execute(
                'SELECT address from xpub_mappings WHERE xpub=? AND derivation_path IS ? AND blockchain=?',  # noqa: E501
                (
                    xpub_data.xpub.xpub,
                    xpub_data.serialize_derivation_path_for_db(),
                    xpub_data.blockchain.value,
                ),
            )
            addresses_data = [
                BlockchainAccountData(
                    chain=xpub_data.blockchain,
                    address=x[0],
                    tags=xpub_data.tags,
                )
                for x in write_cursor
            ]
            # Update tag mappings of the derived addresses
            replace_tag_mappings(
                write_cursor=write_cursor,
                data=addresses_data,
                object_reference_keys=['address'],
            )
            key = xpub_data.xpub.xpub + xpub_data.serialize_derivation_path_for_db()  # type: ignore
            # Delete the tag mappings for the xpub itself (type ignore is for xpub is not None)
            write_cursor.execute('DELETE FROM tag_mappings WHERE object_reference=?', (key,))
            replace_tag_mappings(
                # if we got tags add them to the xpub
                write_cursor=write_cursor,
                data=[xpub_data],
                object_reference_keys=['xpub.xpub', 'derivation_path'],
            )
            write_cursor.execute(
                'UPDATE xpubs SET label=? WHERE xpub=? AND derivation_path=? AND blockchain=?',
                (
                    xpub_data.label,
                    xpub_data.xpub.xpub,
                    xpub_data.serialize_derivation_path_for_db(),
                    xpub_data.blockchain.value,
                ),
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                f'There was an error when updating Xpub {xpub_data.xpub.xpub} with '
                f'derivation path {xpub_data.derivation_path}',
            ) from e

    def get_bitcoin_xpub_data(
            self,
            cursor: DBCursor,
            blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
    ) -> list[XpubData]:
        query = cursor.execute(
            "SELECT A.xpub, A.blockchain, A.derivation_path, A.label, "
            "group_concat(B.tag_name,','), A.xpub_type FROM xpubs as A "
            "LEFT OUTER JOIN tag_mappings AS B ON "
            "B.object_reference = A.xpub || A.derivation_path WHERE A.blockchain=? GROUP BY A.xpub || A.derivation_path",  # noqa: E501
            (blockchain.value,),
        )
        result = []
        for entry in query:
            tags = deserialize_tags_from_db(entry[4])
            result.append(XpubData(
                xpub=HDKey.from_xpub(entry[0], xpub_type=deserialize_xpub_type_from_db(entry[5]), path='m'),  # noqa: E501
                blockchain=SupportedBlockchain.deserialize(entry[1]),  # type: ignore
                derivation_path=deserialize_derivation_path_for_db(entry[2]),
                label=entry[3],
                tags=tags,
            ))

        return result

    def get_last_consecutive_xpub_derived_indices(self, cursor: DBCursor, xpub_data: XpubData) -> tuple[int, int]:  # noqa: E501
        """
        Get the last known receiving and change derived indices from the given
        xpub that are consecutive since the beginning.

        For example if we have derived indices 0, 1, 4, 5 then this will return 1.

        This tells us from where to start deriving again safely
        """
        returned_indices = []
        for acc_idx in (0, 1):
            query = cursor.execute(
                'SELECT derived_index from xpub_mappings WHERE xpub=? AND '
                'derivation_path IS ? AND account_index=? AND blockchain = ? '
                'ORDER BY derived_index;',
                (
                    xpub_data.xpub.xpub,
                    xpub_data.serialize_derivation_path_for_db(),
                    acc_idx,
                    xpub_data.blockchain.value,
                ),
            )
            prev_index = -1
            for result in query:
                index = int(result[0])
                if index != prev_index + 1:
                    break

                prev_index = index

            returned_indices.append(0 if prev_index == -1 else prev_index)

        return tuple(returned_indices)  # type: ignore

    def get_addresses_to_xpub_mapping(
            self,
            cursor: DBCursor,
            blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
            addresses: Sequence[BTCAddress],
    ) -> dict[BTCAddress, XpubData]:
        data = {}
        for address in addresses:
            cursor.execute(
                'SELECT B.address, A.xpub, A.derivation_path, A.xpub_type FROM xpubs as A '
                'LEFT OUTER JOIN xpub_mappings as B '
                'ON B.xpub = A.xpub AND B.derivation_path IS A.derivation_path AND B.blockchain = A.blockchain '  # noqa: E501
                'WHERE B.address=? AND B.blockchain=?;', (address, blockchain.value),
            )
            result = cursor.fetchall()
            if len(result) == 0:
                continue

            data[result[0][0]] = XpubData(
                xpub=HDKey.from_xpub(
                    result[0][1],
                    xpub_type=deserialize_xpub_type_from_db(result[0][3]),
                    path='m',
                ),
                blockchain=blockchain,
                derivation_path=deserialize_derivation_path_for_db(result[0][2]),
            )

        return data

    def get_xpub_derived_addresses(
            self,
            cursor: DBCursor,
            xpub_data: XpubData,
    ) -> list[BTCAddress]:
        """Get all derived addresses for a specific xpub"""
        cursor.execute(
            'SELECT address FROM xpub_mappings WHERE xpub=? AND derivation_path IS ? AND '
            'blockchain=?',
            (
                xpub_data.xpub.xpub,
                xpub_data.serialize_derivation_path_for_db(),
                xpub_data.blockchain.value,
            ),
        )
        return [BTCAddress(row[0]) for row in cursor.fetchall()]

    def ensure_xpub_mappings_exist(
            self,
            write_cursor: DBCursor,
            xpub_data: XpubData,
            derived_addresses_data: list[XpubDerivedAddressData],
    ) -> None:
        """Create if not existing the mappings between the addresses and the xpub"""
        tuples = [
            (
                x.address,
                xpub_data.xpub.xpub,
                '' if xpub_data.derivation_path is None else xpub_data.derivation_path,
                x.account_index,
                x.derived_index,
                xpub_data.blockchain.value,
            ) for x in derived_addresses_data
        ]
        for entry in tuples:
            try:
                write_cursor.execute(
                    'INSERT INTO xpub_mappings'
                    '(address, xpub, derivation_path, account_index, derived_index, blockchain) '
                    'VALUES (?, ?, ?, ?, ?, ?)',
                    entry,
                )
            except sqlcipher.IntegrityError:  # pylint: disable=no-member
                # mapping already exists
                continue

    def get_db_info(self, cursor: DBCursor) -> dict[str, Any]:
        filepath = self.user_data_dir / USERDB_NAME
        size = Path(self.user_data_dir / USERDB_NAME).stat().st_size
        version = self.get_setting(cursor, 'version')
        return {
            'filepath': str(filepath),
            'size': int(size),
            'version': int(version),
        }

    def get_backups(self) -> list[dict[str, Any]]:
        """Returns a list of dicts with possible backups of the user DB"""
        backups = []
        for root, _, files in os.walk(self.user_data_dir):
            for filename in files:
                match = DB_BACKUP_RE.search(filename)
                if match:
                    timestamp = match.group(1)
                    version = match.group(2)
                    try:
                        size: int | None = Path(Path(root) / filename).stat().st_size
                    except OSError:
                        size = None
                    backups.append({
                        'time': int(timestamp),
                        'version': int(version),
                        'size': size,
                    })

        return backups

    def create_db_backup(self) -> Path:
        """May raise:
        - OSError
        """
        with self.conn.read_ctx() as cursor:
            version = self.get_setting(cursor, 'version')
        new_db_filename = f'{ts_now()}_rotkehlchen_db_v{version}.backup'
        new_db_path = self.user_data_dir / new_db_filename
        # VACUUM INTO refuses an existing target; a timestamp collision within the
        # same second overwrites, as the previous copyfile-based backup did
        new_db_path.unlink(missing_ok=True)
        try:
            # A consistent snapshot instead of checkpoint+copyfile, which could
            # produce a stale backup (a PASSIVE checkpoint stops at the oldest
            # pooled reader's snapshot and its result was never checked) or a torn
            # one (a concurrent commit's auto-checkpoint rewriting pages mid-copy)
            self.conn.vacuum_into(new_db_path)
        except sqlcipher.Error as e:  # pylint: disable=no-member
            raise OSError(f'Failed to create a DB backup due to {e!s}') from e
        return new_db_path

    def get_associated_locations(self) -> set[LocationIdentifier]:
        """Locations that data or a connection is directly assigned to"""
        with self.conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT location FROM margin_positions UNION '
                'SELECT location FROM history_events UNION '
                'SELECT location_identifier FROM integration_connections',
            )
            return {LocationIdentifier(loc[0]) for loc in cursor}

    def should_save_balances(
            self,
            cursor: DBCursor,
            last_query_ts: Timestamp | None = None,
    ) -> bool:
        """
        Returns whether we should save a balance snapshot depending on whether the last snapshot
        and last query timestamps are older than the period defined by the save frequency setting.
        """
        # balance_save_frequency is a cached setting kept in sync on every write, so read it from
        # the in-memory cache instead of doing a full settings DB read (this runs on every
        # scheduler tick and balance query).
        # Setting is saved in hours, convert to seconds here
        period = CachedSettings().get_settings().balance_save_frequency * 60 * 60
        now = ts_now()
        if last_query_ts is not None and now - last_query_ts < period:
            return False

        last_save = self.get_last_balance_save_time(cursor)
        return now - last_save > period

    def get_rpc_nodes(
            self,
            blockchain: SupportedBlockchain,
            only_active: bool = False,
    ) -> Sequence[WeightedNode]:
        """
        Get all the nodes in the database. If only_active is set to true only the nodes that
        have the column active set to True will be returned.
        """
        with self.conn.read_ctx() as cursor:
            if only_active:
                cursor.execute('SELECT identifier, name, endpoint, owned, weight, active, blockchain FROM rpc_nodes WHERE blockchain=? AND active=1 AND (CAST(weight as decimal) != 0 OR owned == 1) ORDER BY name;', (blockchain.value,))  # noqa: E501
            else:
                cursor.execute(
                    'SELECT identifier, name, endpoint, owned, weight, active, blockchain FROM rpc_nodes WHERE blockchain=? ORDER BY name;', (blockchain.value,),  # noqa: E501
                )

            return [
                WeightedNode(
                    identifier=entry[0],
                    node_info=NodeName(
                        name=entry[1],
                        endpoint=entry[2],
                        owned=bool(entry[3]),
                        blockchain=SupportedBlockchain.deserialize(entry[6]),  # type: ignore
                    ),
                    weight=FVal(entry[4]),
                    active=bool(entry[5]),
                )
                for entry in cursor
            ]

    def get_rpc_node_capabilities(self, node: NodeName) -> tuple[bool | None, bool | None]:
        """Return persisted (is_archive, is_pruned), with None for unchecked capabilities."""
        with self.conn.read_ctx() as cursor:
            result = cursor.execute(
                'SELECT is_archive, is_pruned FROM rpc_nodes WHERE endpoint=? AND blockchain=?',
                (node.endpoint, node.blockchain.value),
            ).fetchone()
        if result is None:
            return None, None
        return (
            None if result[0] is None else bool(result[0]),
            None if result[1] is None else bool(result[1]),
        )

    def set_rpc_node_capabilities(
            self,
            node: NodeName,
            is_archive: bool | None,
            is_pruned: bool | None,
    ) -> None:
        """Persist both capabilities for an EVM node."""
        with self.user_write() as cursor:
            cursor.execute(
                'UPDATE rpc_nodes SET is_archive=?, is_pruned=? WHERE endpoint=? AND blockchain=?',
                (is_archive, is_pruned, node.endpoint, node.blockchain.value),
            )

    def rebalance_rpc_nodes_weights(
            self,
            write_cursor: DBCursor,
            proportion_to_share: FVal,
            exclude_identifier: int | None,
            blockchain: SupportedBlockchain,
    ) -> None:
        """
        Weights for nodes have to be in the range between 0 and 1. This function adjusts the
        weights of all other nodes to keep the proportions correct. After setting a node weight
        to X, the `proportion_to_share` between all remaining nodes becomes `1 - X`.
        exclude_identifier is the identifier of the node whose weight we add or edit.
        In case of deletion it's omitted and `None`is passed.
        """
        if exclude_identifier is None:
            write_cursor.execute('SELECT identifier, weight FROM rpc_nodes WHERE owned=0 AND blockchain=?', (blockchain.value,))  # noqa: E501
        else:
            write_cursor.execute(
                'SELECT identifier, weight FROM rpc_nodes WHERE identifier !=? AND owned=0 AND blockchain=?',  # noqa: E501
                (exclude_identifier, blockchain.value),
            )
        new_weights = []
        nodes_weights = write_cursor.fetchall()
        weight_sum = sum(FVal(node[1]) for node in nodes_weights)
        for node_id, weight in nodes_weights:

            if exclude_identifier:
                new_weight = FVal(weight) / weight_sum * proportion_to_share if weight_sum != ZERO else ZERO  # noqa: E501
            else:
                new_weight = FVal(weight) / weight_sum if weight_sum != ZERO else ZERO
            new_weights.append((str(new_weight), node_id))

        write_cursor.executemany(
            'UPDATE rpc_nodes SET weight=? WHERE identifier=?',
            new_weights,
        )

    def add_rpc_node(self, node: WeightedNode) -> None:
        """
        Adds a new rpc node.
        """
        with self.user_write() as write_cursor:
            try:
                write_cursor.execute(
                    'INSERT INTO rpc_nodes(name, endpoint, owned, active, weight, blockchain) VALUES (?, ?, ?, ?, ?, ?)',   # noqa: E501
                    node.serialize_for_db(),
                )
            except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
                raise InputError(
                    f'Node for {node.node_info.blockchain} with endpoint '
                    f'{redact_url(node.node_info.endpoint)} already exists in db',
                ) from e
            self.rebalance_rpc_nodes_weights(
                write_cursor=write_cursor,
                proportion_to_share=ONE - node.weight,
                exclude_identifier=write_cursor.lastrowid,
                blockchain=node.node_info.blockchain,
            )

    def update_rpc_node(self, node: WeightedNode) -> None:
        """
        Edits an existing rpc node.
        Note: we don't allow editing the blockchain field.
        May raise:
        - InputError if no entry with such
        """
        with self.user_write() as cursor:
            try:
                cursor.execute(
                    'UPDATE rpc_nodes SET name=?, endpoint=?, owned=?, active=?, weight=?, '
                    'is_archive=CASE WHEN endpoint=? THEN is_archive ELSE NULL END, '
                    'is_pruned=CASE WHEN endpoint=? THEN is_pruned ELSE NULL END '
                    'WHERE identifier=? AND blockchain=?',
                    (
                        node.node_info.name,
                        node.node_info.endpoint,
                        node.node_info.owned,
                        node.active,
                        str(node.weight),
                        node.node_info.endpoint,
                        node.node_info.endpoint,
                        node.identifier,
                        node.node_info.blockchain.value,
                    ),
                )
            except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
                raise InputError(
                    f'Node for {node.node_info.blockchain} with endpoint '
                    f'{redact_url(node.node_info.endpoint)} already exists in db',
                ) from e

            if cursor.rowcount == 0:
                raise InputError(f"Node with identifier {node.identifier} doesn't exist")

            self.rebalance_rpc_nodes_weights(
                write_cursor=cursor,
                proportion_to_share=ONE - node.weight,
                exclude_identifier=node.identifier,
                blockchain=node.node_info.blockchain,
            )

    def delete_rpc_node(self, identifier: int, blockchain: SupportedBlockchain) -> None:
        """Delete a rpc node by identifier and blockchain.
        May raise:
        - InputError if no entry with such identifier is in the database.
        """
        with self.user_write() as cursor:
            cursor.execute('DELETE FROM rpc_nodes WHERE identifier=? AND blockchain=?', (identifier, blockchain.value))   # noqa: E501
            if cursor.rowcount == 0:
                raise InputError(f'node with id {identifier} and blockchain {blockchain.value} was not found in the database')  # noqa: E501
            self.rebalance_rpc_nodes_weights(
                write_cursor=cursor,
                proportion_to_share=ONE,
                exclude_identifier=None,
                blockchain=blockchain,
            )

    def get_user_notes(
            self,
            filter_query: UserNotesFilterQuery,
            cursor: DBCursor,
            has_premium: bool,
    ) -> list[UserNote]:
        """Returns all the notes created by a user filtered by the given filter"""
        query, bindings = filter_query.prepare()
        if has_premium:
            query = 'SELECT identifier, title, content, location, last_update_timestamp, is_pinned FROM user_notes ' + query  # noqa: E501
            cursor.execute(query, bindings)
        else:
            query = 'SELECT identifier, title, content, location, last_update_timestamp, is_pinned FROM (SELECT identifier, title, content, location, last_update_timestamp, is_pinned from user_notes ORDER BY last_update_timestamp DESC LIMIT ?) ' + query  # noqa: E501
            cursor.execute(query, [FREE_USER_NOTES_LIMIT] + bindings)

        return [UserNote.deserialize_from_db(entry) for entry in cursor]

    def get_user_notes_and_limit_info(
            self,
            filter_query: UserNotesFilterQuery,
            cursor: DBCursor,
            has_premium: bool,
    ) -> tuple[list[UserNote], int]:
        """Gets all user_notes for the query from the DB

        Also returns how many are the total found for the filter
        """
        user_notes = self.get_user_notes(filter_query=filter_query, cursor=cursor, has_premium=has_premium)  # noqa: E501
        query, bindings = filter_query.prepare(with_pagination=False)
        query = 'SELECT COUNT(*) from user_notes ' + query
        total_found_result = cursor.execute(query, bindings)
        return user_notes, total_found_result.fetchone()[0]

    def add_user_note(
            self,
            title: str,
            content: str,
            location: str,
            is_pinned: bool,
            has_premium: bool,
    ) -> int:
        """Add a user_note entry to the DB
        Possible location values are hardcoded in frontend/app/src/types/notes.ts
        """
        with self.user_write() as write_cursor:
            if has_premium is False:
                num_user_notes = self.get_entries_count(
                    cursor=write_cursor,
                    entries_table='user_notes',
                )
                if num_user_notes >= FREE_USER_NOTES_LIMIT:
                    msg = (
                        f'The limit of {FREE_USER_NOTES_LIMIT} user notes has been '
                        f'reached in the free plan. To get more notes you can upgrade to '
                        f'premium: https://rotki.com/products'
                    )
                    raise InputError(msg)

            write_cursor.execute(
                'INSERT INTO user_notes(title, content, location, last_update_timestamp, is_pinned) VALUES(?, ?, ?, ?, ?)',  # noqa: E501
                (title, content, location, ts_now(), is_pinned),
            )
            return write_cursor.lastrowid

    def edit_user_note(self, user_note: UserNote) -> None:
        """Edit an already existing user_note entry's content.
        May raise:
        - InputError if editing a user note that does not exist.
        """
        with self.user_write() as write_cursor:
            write_cursor.execute(
                'UPDATE user_notes SET title=?, content=?, last_update_timestamp=?, is_pinned=? WHERE identifier=?',  # noqa: E501
                (
                    user_note.title,
                    user_note.content,
                    ts_now(),
                    user_note.is_pinned,
                    user_note.identifier,
                ),
            )
            if write_cursor.rowcount == 0:
                raise InputError(f'User note with identifier {user_note.identifier} does not exist')  # noqa: E501

    def delete_user_note(self, identifier: int) -> None:
        """Delete user note entry from the DB.
        May raise:
        - InputError if identifier not present in DB.
        """
        with self.user_write() as write_cursor:
            write_cursor.execute('DELETE FROM user_notes WHERE identifier=?', (identifier,))
            if write_cursor.rowcount == 0:
                raise InputError(f'User note with identifier {identifier} not found in database')

    def get_nft_mappings(self, identifiers: list[str]) -> dict[str, dict]:
        """
        Given a list of nft identifiers, return a list of nft info (id, name, collection_name)
        for those identifiers.
        """
        with self.conn.read_ctx() as cursor:
            cursor.execute(
                f'SELECT identifier, name, collection_name, image_url FROM nfts WHERE '
                f'identifier IN ({",".join("?" * len(identifiers))})',
                identifiers,
            )
            serialized_nft_type = AssetType.NFT.serialize()
            return {
                entry[0]: {
                    'name': entry[1],
                    'asset_type': serialized_nft_type,
                    'collection_name': entry[2],
                    'image_url': entry[3],
                } for entry in cursor
            }

    def add_skipped_external_event(
            self,
            write_cursor: DBCursor,
            location: LocationIdentifier,
            data: dict[str, Any],
            extra_data: dict[str, Any] | None,
    ) -> None:
        """Add a skipped external event to the DB. Duplicates are ignored."""
        serialized_extra_data = None
        if extra_data is not None:
            serialized_extra_data = json.dumps(extra_data, separators=(',', ':'))
        write_cursor.execute(
            'INSERT OR IGNORE INTO skipped_external_events(data, location, extra_data) VALUES(?, ?, ?)',  # noqa: E501
            (json.dumps(data, separators=(',', ':')), location, serialized_extra_data),
        )

    def get_chains_to_detect_evm_accounts(self) -> list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE]:
        """Reads the DB for the excluding chains and calculate which chains to
        perform EVM account detection on"""
        # cached settings are kept in sync on write, so read the excluded chains from there
        # to avoid a full settings DB read + deserialization (and an extra read_ctx)
        excluded_chains = CachedSettings().get_settings().evmchains_to_skip_detection
        return list(set(SUPPORTED_EVM_EVMLIKE_CHAINS) - set(excluded_chains))
