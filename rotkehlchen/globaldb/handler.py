import hashlib
import json
import logging
import shutil
from collections import defaultdict
from pathlib import Path
from string import ascii_lowercase, ascii_uppercase
from threading import Lock
from time import perf_counter
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, cast, overload

import rsqlite
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.assets.asset import (
    Asset,
    AssetWithNameAndType,
    AssetWithOracles,
    CryptoAsset,
    CustomAsset,
    EvmToken,
    HyperliquidToken,
    Nft,
    SolanaToken,
    UnderlyingToken,
)
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.types import (
    ACCRUING_INTEREST_FLAGS,
    AccruingAsset,
    AssetData,
    AssetFlag,
    AssetType,
)
from rotkehlchen.chain.ethereum.modules.compound.utils import is_compound_v2_share
from rotkehlchen.chain.evm.constants import DEFAULT_TOKEN_DECIMALS
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.structures import EvmTokenDetectionData
from rotkehlchen.constants.assets import CONSTANT_ASSETS
from rotkehlchen.constants.misc import (
    DEFAULT_SQL_VM_INSTRUCTIONS_CB,
    GLOBALDB_NAME,
    GLOBALDIR_NAME,
    IMAGESDIR_NAME,
    NFT_DIRECTIVE,
    NFTIMAGESDIR_NAME,
)
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.constants.timing import DAY_IN_MILLISECONDS, DAY_IN_SECONDS, MONTH_IN_SECONDS
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType, DBCursor
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.globaldb.cache import (
    globaldb_get_unique_cache_value,
    globaldb_set_unique_cache_value,
)
from rotkehlchen.history.deserialization import deserialize_price
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    EVM_TOKEN_KINDS_TYPE,
    SPAM_PROTOCOL,
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    ConnectorAssetMappingDeleteEntry,
    ConnectorAssetMappingUpdateEntry,
    CounterpartyAssetMappingDeleteEntry,
    CounterpartyAssetMappingUpdateEntry,
    HyperliquidTokenAddress,
    Price,
    SolanaAddress,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.data_structures import LRUCacheWithRemove
from rotkehlchen.utils.misc import (
    timestamp_to_date,
    timestamp_to_daystart_timestamp,
    ts_now,
    ts_now_in_ms,
)
from rotkehlchen.utils.serialization import (
    deserialize_asset_with_oracles_from_db,
    deserialize_generic_asset_from_db,
)

from .upgrades.manager import configure_globaldb
from .utils import GLOBAL_DB_VERSION, globaldb_get_setting_value, initialize_globaldb

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Sequence

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.filtering import (
        ConnectorAssetMappingsFilterQuery,
        CounterpartyAssetMappingsFilterQuery,
    )
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.user_messages import MessagesAggregator

MANUAL_SERIALIZED: Final = HistoricalPriceOracle.MANUAL.serialize_for_db()
# At the same timestamp prefer a manual price, then ECB, then other sources.
DEFAULT_PRICE_ORDER: Final = (
    f"CASE WHEN source_type='{MANUAL_SERIALIZED}' THEN 0 "
    f"WHEN source_type='{HistoricalPriceOracle.ECB.serialize_for_db()}' THEN 1 ELSE 2 END"
)
HISTORICAL_PRICE_MISS_TTL_SECONDS: Final = MONTH_IN_SECONDS
# How often expired price misses are deleted. A deletion scans the whole table, since
# nothing indexes checked_at, so it runs at most this often instead of with every write.
HISTORICAL_PRICE_MISS_PRUNE_INTERVAL_SECONDS: Final = DAY_IN_SECONDS
# How long a manual price change stays recorded for the profiles that did not apply it yet
MANUAL_PRICE_CHANGES_RETENTION_MS: Final = 30 * DAY_IN_MILLISECONDS
logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


type GlobalDBState = tuple[DBConnection, int]
type ManualPrice = tuple[Asset, Asset, Price]
_ASCII_LOWER: Final = str.maketrans(ascii_uppercase, ascii_lowercase)


def price_asset_key(identifier: str) -> str:
    """Match price_history's SQLite NOCASE collation, which only folds ASCII letters."""
    return identifier.lower() if identifier.isascii() else identifier.translate(_ASCII_LOWER)


class ManualPriceChanges(NamedTuple):
    # (change id, from asset identifier, to asset identifier, price timestamp)
    changes: list[tuple[int, str, str, Timestamp]]
    # Changes with an id up to this one were removed for being older than the retention.
    # A profile that applied the changes only up to a lower id may have missed some of them.
    pruned_through: int


_ALL_ASSETS_TABLES_JOINS = """
FROM assets LEFT JOIN common_asset_details on assets.identifier=common_asset_details.identifier
LEFT JOIN evm_tokens ON evm_tokens.identifier=assets.identifier
LEFT JOIN custom_assets ON custom_assets.identifier=assets.identifier
LEFT JOIN solana_tokens ON solana_tokens.identifier=assets.identifier
LEFT JOIN hyperliquid_tokens ON hyperliquid_tokens.identifier=assets.identifier
"""


ALL_ASSETS_TABLES_QUERY_WITH_COLLECTIONS = (
    'SELECT assets.identifier, assets.name, common_asset_details.symbol, chain, assets.type, custom_assets.type, collection_id, asset_collections.name, asset_collections.symbol, asset_collections.main_asset, evm_tokens.protocol, common_asset_details.coingecko, common_asset_details.cryptocompare, solana_tokens.protocol, hyperliquid_tokens.address' +  # noqa: E501
    _ALL_ASSETS_TABLES_JOINS +
    'LEFT JOIN multiasset_mappings ON assets.identifier=multiasset_mappings.asset LEFT JOIN asset_collections ON multiasset_mappings.collection_id=asset_collections.id'  # noqa: E501
)


def _prioritize_manual_balances_query(
        sources: tuple[HistoricalPriceOracle, ...] | None = None,
        timestamp: Timestamp | None = None,
) -> tuple[str, list]:
    """Build ORDER BY clause and query bindings for historical price lookup.

    The ORDER BY applies only to rows that already matched the WHERE clause.
    Priority is:
      1. row with timestamp closest to ``timestamp``
      2. for equally-close rows, manual prices first
      3. then explicit source order, or ECB first by default
      4. any non-listed sources last
    """
    if sources is None:
        source_priority_case = DEFAULT_PRICE_ORDER
        bindings: list = []
    else:
        bindings = [MANUAL_SERIALIZED]
        # assign a numerical priority to the rows based on the oracle priority order
        # so then the SQL query sorts by it
        case_parts, priority = ['CASE WHEN source_type=? THEN 0'], 1
        for source in sources:
            if source == HistoricalPriceOracle.MANUAL:  # manual price entries always first
                continue

            case_parts.append(f'WHEN source_type=? THEN {priority}')
            bindings.append(source.serialize_for_db())
            priority += 1

        # 999 is an intentionally very low-priority rank for any source not explicitly
        # listed above. This keeps unknown/unlisted sources after all preferred ones.
        case_parts.append('ELSE 999 END')
        source_priority_case = ' '.join(case_parts)

    if timestamp is not None:
        # ABS(timestamp - ?) is the first placeholder in ORDER BY, so timestamp
        # must be bound first, followed by the CASE placeholders for source_type.
        bindings = [timestamp, *bindings]

    return f' ORDER BY ABS(timestamp - ?), {source_priority_case}', bindings


class GlobalDBHandler:
    """A singleton class controlling the global DB"""
    __instance: GlobalDBHandler | None = None
    _data_directory: Path | None = None
    _packaged_db_conn: DBConnection | None = None
    conn: DBConnection
    used_backup: bool  # specifies if the global DB was restored from a backup
    packaged_db_lock: Lock
    # guards the lazy creation of _packaged_db_conn. Class-level since the
    # connection may first be needed concurrently from any two threads
    _packaged_db_conn_lock: Lock = Lock()
    _price_misses_guard_lock: Lock = Lock()
    msg_aggregator: MessagesAggregator | None = None
    _price_misses_global_generation: int = 0
    _price_misses_asset_generation: defaultdict[str, int]
    _price_misses_last_prune_ts: int  # when expired misses were last deleted by this process
    _manual_current_prices_cache: LRUCacheWithRemove[str, tuple[GlobalDBState, ManualPrice | None]]
    _collections_revision_cache: tuple[GlobalDBState, str] | None = None
    _asset_replacements: tuple[GlobalDBState, MappingProxyType[str, str]] | None = None

    def __new__(   # noqa: PYI034  # singleton is an exception
            cls,
            data_dir: Path | None = None,
            sql_vm_instructions_cb: int | None = None,
            perform_assets_updates: bool | None = None,
            msg_aggregator: MessagesAggregator | None = None,
            cached_statements: int | None = None,
    ) -> GlobalDBHandler:
        """
        Initializes the GlobalDB.

        If the data dir is given it uses the already existing global DB in that directory,
        of if there is none copies the built-in one there.

        If perform_assets_updates is True any assets data will be updated before applying
        schema-breaking changes.

        May raise:
        - DBSchemaError if GlobalDB's schema is malformed
        """
        if GlobalDBHandler.__instance is not None:
            return GlobalDBHandler.__instance
        assert data_dir is not None, 'First instantiation of GlobalDBHandler should have a data_dir'  # noqa: E501
        assert sql_vm_instructions_cb is not None, 'First instantiation of GlobalDBHandler should have a sql_vm_instructions_cb'  # noqa: E501
        assert msg_aggregator is not None, 'First instantiation of GlobalDBHandler should have a messages_aggregator'  # noqa: E501
        assert perform_assets_updates is not None, 'First instantiation of GlobalDBHandler should have a perform_assets_updates'  # noqa: E501

        GlobalDBHandler.__instance = object.__new__(cls)
        GlobalDBHandler.__instance._data_directory = data_dir
        GlobalDBHandler.__instance.msg_aggregator = msg_aggregator
        GlobalDBHandler.__instance._price_misses_global_generation = 0
        GlobalDBHandler.__instance._price_misses_asset_generation = defaultdict(int)
        GlobalDBHandler.__instance._price_misses_last_prune_ts = 0
        GlobalDBHandler.__instance._manual_current_prices_cache = LRUCacheWithRemove(maxsize=4096)
        GlobalDBHandler.__instance._collections_revision_cache = None
        GlobalDBHandler.__instance._asset_replacements = None

        global_dir = data_dir / GLOBALDIR_NAME
        global_dir.mkdir(parents=True, exist_ok=True)
        if not (global_dir / GLOBALDB_NAME).is_file():
            # if no global db exists, copy the built-in file
            root_dir = Path(__file__).resolve().parent.parent
            builtin_data_dir = root_dir / 'data'
            shutil.copyfile(builtin_data_dir / GLOBALDB_NAME, global_dir / GLOBALDB_NAME)

        GlobalDBHandler.__instance.conn, GlobalDBHandler.__instance.used_backup = initialize_globaldb(  # noqa: E501
            global_dir=global_dir,
            db_filename=GLOBALDB_NAME,
            sql_vm_instructions_cb=sql_vm_instructions_cb,
            cached_statements=cached_statements,
        )
        GlobalDBHandler.__instance.packaged_db_lock = Lock()

        # initialise the asset resolver here since asset updater class might require it.
        AssetResolver(globaldb=GlobalDBHandler.__instance, constant_assets=CONSTANT_ASSETS)
        configure_globaldb(
            global_dir=global_dir,
            db_filename=GLOBALDB_NAME,
            msg_aggregator=msg_aggregator,
            globaldb=GlobalDBHandler.__instance if perform_assets_updates else None,
            connection=GlobalDBHandler.__instance.conn,
        )
        return GlobalDBHandler.__instance

    def filepath(self) -> Path:
        """This should only be called after initialization of the global DB"""
        return self._data_directory / GLOBALDIR_NAME / GLOBALDB_NAME  # type: ignore [operator]

    def get_change_state(self) -> GlobalDBState | None:
        """Only reuse cached rows on the same connection, outside writes and savepoints.

        Check the state before and after loading so a concurrent write cannot make
        old rows appear current. Rolled back writes can only cause an extra read.
        """
        conn = self.conn
        changes = conn.total_changes
        if conn.write_task_ident is not None or conn.savepoint_task_ident is not None:
            return None
        return conn, changes

    def cleanup(self) -> None:
        self._manual_current_prices_cache.clear()
        self._collections_revision_cache = None
        self._asset_replacements = None
        self.conn.close()
        if self._packaged_db_conn is not None:
            self._packaged_db_conn.close()

    @staticmethod
    def packaged_db_conn() -> DBConnection:
        """Return a DBConnection instance for the packaged global db."""
        instance = GlobalDBHandler()
        with GlobalDBHandler._packaged_db_conn_lock:
            # check under the lock so two threads needing the connection for the
            # first time cannot both create one (leaking the loser's sqlite handle)
            if instance._packaged_db_conn is None:
                instance._packaged_db_conn = DBConnection(
                    path=Path(__file__).resolve().parent.parent / 'data' / GLOBALDB_NAME,
                    connection_type=DBConnectionType.PACKAGED_GLOBAL,
                    sql_vm_instructions_cb=DEFAULT_SQL_VM_INSTRUCTIONS_CB,
                )

        return instance._packaged_db_conn

    @staticmethod
    def get_schema_version() -> int:
        """Get the version of the DB Schema"""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return globaldb_get_setting_value(cursor, 'version', GLOBAL_DB_VERSION)

    @staticmethod
    def get_setting_value(name: str, default_value: int) -> int:
        """Get the value of a setting or default. Typing is always int for now"""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return globaldb_get_setting_value(cursor, name, default_value)

    @staticmethod
    def add_setting_value(name: str, value: Any) -> None:
        """Add the value of a setting"""
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
                (name, str(value)),
            )

    @staticmethod
    def add_asset(asset: AssetWithNameAndType) -> None:
        """
        Add an asset in the DB.

        May raise InputError in case of error, meaning asset exists or some constraint hit"""
        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                write_cursor.execute(
                    'INSERT INTO assets(identifier, name, type) '
                    'VALUES(?, ?, ?);',
                    (
                        asset.identifier,
                        asset.name,
                        asset.asset_type.serialize_for_db(),
                    ),
                )
                if asset.asset_type == AssetType.CUSTOM_ASSET:
                    write_cursor.execute(
                        'INSERT INTO custom_assets(identifier, type, notes) VALUES(?, ?, ?)',
                        cast('CustomAsset', asset).serialize_for_db(),
                    )
                    return

                # since the asset is not a custom asset it can only be an asset with oracles
                asset = cast('AssetWithOracles', asset)
                forked, started, swapped_for = None, None, None
                if asset.is_crypto():
                    if asset.is_evm_token():
                        asset = cast('EvmToken', asset)
                        GlobalDBHandler.add_evm_token_data(write_cursor, asset)
                    elif asset.is_solana_token():
                        asset = cast('SolanaToken', asset)
                        GlobalDBHandler.add_solana_token_data(write_cursor, asset)
                    elif asset.is_hyperliquid_token():
                        asset = cast('HyperliquidToken', asset)
                        GlobalDBHandler.add_hyperliquid_token_data(write_cursor, asset)
                    else:
                        asset = cast('CryptoAsset', asset)

                    forked = asset.forked.identifier if asset.forked else None
                    started = asset.started
                    swapped_for = asset.swapped_for.identifier if asset.swapped_for else None

                write_cursor.execute(
                    'INSERT INTO common_asset_details(identifier, symbol, coingecko, cryptocompare, forked, started, swapped_for)'  # noqa: E501
                    'VALUES(?, ?, ?, ?, ?, ?, ?);',
                    (
                        asset.identifier,
                        asset.symbol,
                        asset.coingecko,
                        asset.cryptocompare,
                        forked,
                        started,
                        swapped_for,
                    ),
                )
        except rsqlite.IntegrityError as e:
            raise InputError(
                f'Failed to add asset {asset.identifier} into the assets table due to {e!s}',
            ) from e

    @staticmethod
    def get_assets_mappings(identifiers: list[str]) -> tuple[dict[str, dict], dict[str, dict[str, str]]]:  # noqa: E501
        """
        Given a list of asset identifiers, return a list of asset information
        (id, name, symbol, collection) for those identifiers and a dictionary that maps the
        collection id to their properties.
        """
        result: dict[str, dict[str, Any]] = {}
        asset_collections = {}
        identifiers_query = f'assets.identifier IN ({",".join("?" * len(identifiers))})'
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
                ALL_ASSETS_TABLES_QUERY_WITH_COLLECTIONS +
                ' WHERE ' + identifiers_query,
                tuple(identifiers),
            )
            for entry in cursor:
                result[entry[0]] = {
                    'name': entry[1],
                    'symbol': entry[2],
                    'asset_type': AssetType.deserialize_from_db(entry[4]).serialize(),
                }
                if entry[3] is not None:
                    result[entry[0]].update({'evm_chain': ChainID.deserialize_from_db(entry[3]).to_name()})  # noqa: E501
                if entry[5] is not None:
                    result[entry[0]].update({'custom_asset_type': entry[5]})
                if entry[6] is not None:
                    result[entry[0]].update({'collection_id': str(entry[6])})
                    if entry[6] not in asset_collections:
                        asset_collections[str(entry[6])] = {
                            'name': entry[7],
                            'symbol': entry[8],
                            'main_asset': entry[9],
                        }
                if entry[10] == SPAM_PROTOCOL or entry[13] == SPAM_PROTOCOL:
                    result[entry[0]].update({'is_spam': True})
                if entry[11] is not None:
                    result[entry[0]].update({'coingecko': entry[11]})
                if entry[12] is not None:
                    result[entry[0]].update({'cryptocompare': entry[12]})
        return result, asset_collections

    @staticmethod
    def get_asset_data(
            identifier: str,
            form_with_incomplete_data: bool,
    ) -> AssetData | None:
        """Get all details of a single asset by identifier

        Returns None if identifier can't be matched to an asset
        """
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT A.identifier, A.type, A.name, B.symbol, B.started, B.swapped_for, '
                'B.coingecko, B.cryptocompare, B.forked from assets AS A JOIN  '
                'common_asset_details AS B ON A.identifier = B.identifier WHERE A.identifier=?;',
                (identifier,),
            )
            result = cursor.fetchone()
            if result is None:
                return None

            # Since comparison is case-insensitive let's return original identifier
            saved_identifier = result[0]  # get the identifier as saved in the DB.
            db_serialized_type = result[1]
            name = result[2]
            symbol = result[3]
            started = result[4]
            swapped_for = result[5]
            coingecko = result[6]
            cryptocompare = result[7]
            forked = result[8]
            decimals = None
            protocol = None
            address = None
            chain_id = None
            token_kind = None

            try:
                asset_type = AssetType.deserialize_from_db(db_serialized_type)
            except DeserializationError as e:
                log.debug(
                    f'Failed to read asset {identifier} from the DB due to '
                    f'{e!s}. Skipping',
                )
                return None

            query = None
            if asset_type == AssetType.EVM_TOKEN:
                query = 'SELECT decimals, protocol, address, token_kind, chain from evm_tokens WHERE identifier=?'  # noqa: E501
            elif asset_type == AssetType.SOLANA_TOKEN:
                query = 'SELECT decimals, protocol, address, token_kind, NULL from solana_tokens WHERE identifier=?'  # noqa: E501
            elif asset_type == AssetType.HYPERLIQUID_TOKEN:
                query = 'SELECT decimals, NULL, address, NULL, NULL from hyperliquid_tokens WHERE identifier=?'  # noqa: E501

            if query is not None:
                if (token_result := cursor.execute(query, (saved_identifier,)).fetchone()) is None:
                    log.error(
                        f'Found token {saved_identifier} in the DB assets table but not '
                        f'in the token details table.',
                    )
                    return None

                decimals, protocol, address, token_kind_raw, chain_raw = token_result
                chain_id = ChainID.deserialize_from_db(chain_raw) if chain_raw is not None else None  # noqa: E501
                token_kind = (
                    TokenKind.deserialize_from_db(token_kind_raw)
                    if token_kind_raw is not None
                    else None
                )
                missing_basic_data = name is None or symbol is None or decimals is None
                if missing_basic_data and form_with_incomplete_data is False:
                    log.debug(
                        f'Considering token with identifier {saved_identifier} '
                        f'as unknown since its missing either decimals or name or symbol',
                    )
                    return None

        return AssetData(
            identifier=saved_identifier,
            name=name,
            symbol=symbol,
            asset_type=asset_type,
            started=started,
            forked=forked,
            swapped_for=swapped_for,
            address=address,
            chain_id=chain_id,
            token_kind=token_kind,
            decimals=decimals,
            coingecko=coingecko,
            cryptocompare=cryptocompare,
            protocol=protocol,
        )

    @staticmethod
    def fetch_underlying_tokens(
            cursor: DBCursor,
            parent_token_identifier: str,
    ) -> tuple[UnderlyingToken, ...]:
        """Fetch the underlying tokens of a token. Empty if it has none"""
        return tuple(UnderlyingToken.deserialize_from_db(x) for x in cursor.execute(
            'SELECT B.address, B.token_kind, A.weight FROM underlying_tokens_list AS A JOIN evm_tokens AS B ON B.identifier=A.identifier WHERE A.parent_token_entry=?;',  # noqa: E501
            (parent_token_identifier,),
        ))

    @staticmethod
    def _add_underlying_tokens(
            write_cursor: DBCursor,
            parent_token_identifier: str,
            underlying_tokens: Sequence[UnderlyingToken],
            chain_id: ChainID,
    ) -> None:
        """Add the underlying tokens for the parent token

        May raise InputError
        """
        for underlying_token in underlying_tokens:
            if evm_address_to_identifier(
                address=underlying_token.address,
                chain_id=chain_id,
                token_type=underlying_token.token_kind,
            ) == parent_token_identifier:
                raise InputError(f'{parent_token_identifier} cannot be its own underlying token')

            # make sure underlying token address is tracked if not already there
            asset_id = GlobalDBHandler.get_evm_token_identifier(
                cursor=write_cursor,
                address=underlying_token.address,
                chain_id=chain_id,
                token_kind=underlying_token.token_kind,
            )
            if asset_id is None:
                try:  # underlying token does not exist. Track it
                    asset_id = underlying_token.get_identifier(parent_chain=chain_id)
                    write_cursor.execute(
                        'INSERT INTO assets(identifier, name, type)'
                        'VALUES(?, ?, ?);',
                        (asset_id, None, AssetType.EVM_TOKEN.serialize_for_db()),
                    )
                    write_cursor.execute(
                        'INSERT INTO evm_tokens(identifier, address, chain, token_kind)'
                        'VALUES(?, ?, ?, ?)',
                        (
                            asset_id,
                            underlying_token.address,
                            chain_id.serialize_for_db(),
                            underlying_token.token_kind.serialize_for_db(),
                        ),
                    )
                    write_cursor.execute(
                        'INSERT INTO common_asset_details(identifier, symbol, coingecko, cryptocompare, forked, started, swapped_for)'  # noqa: E501
                        'VALUES(?, ?, ?, ?, ?, ?, ?)',
                        (asset_id, None, None, '', None, None, None),
                    )
                except rsqlite.IntegrityError as e:
                    raise InputError(
                        f'Failed to add underlying tokens for {parent_token_identifier} '
                        f'due to {e!s}',
                    ) from e
            try:
                write_cursor.execute(
                    'INSERT INTO underlying_tokens_list(identifier, weight, parent_token_entry) '
                    'VALUES(?, ?, ?)',
                    (
                        asset_id,
                        str(underlying_token.weight),
                        parent_token_identifier,
                    ),
                )
            except rsqlite.IntegrityError as e:
                raise InputError(
                    f'Failed to add underlying tokens for {parent_token_identifier} '
                    f'due to {e!s}',
                ) from e

    @staticmethod
    def get_evm_token_identifier(
            cursor: DBCursor,
            address: ChecksumEvmAddress,
            chain_id: ChainID,
            token_kind: EVM_TOKEN_KINDS_TYPE,
    ) -> str | None:
        """Returns the asset identifier of an EVM token by address and kind if it can be found.

        For collectibles the one saved without an id is preferred over the ones with an id.
        """
        query = cursor.execute(
            'SELECT identifier from evm_tokens WHERE address=? AND chain=? AND token_kind=? '
            'ORDER BY identifier=? DESC;',
            (
                address,
                chain_id.serialize_for_db(),
                token_kind.serialize_for_db(),
                evm_address_to_identifier(
                    address=address,
                    chain_id=chain_id,
                    token_type=token_kind,
                ),
            ),
        )
        result = query.fetchall()
        if len(result) == 0:
            return None

        return result[0][0]

    @staticmethod
    def check_asset_exists(asset: AssetWithOracles) -> list[str] | None:
        """
        Checks if an asset of a given type, symbol and name exists in the DB already

        For non ethereum tokens with no unique identifier like an address this is the
        only way to check if something already exists in the DB.

        If it exists it returns a list of the identifiers of the assets.
        """
        with GlobalDBHandler().conn.read_ctx() as cursor:
            result = [x[0] for x in cursor.execute(
                'SELECT A.identifier from assets AS A JOIN common_asset_details as C '
                'ON A.identifier=C.identifier WHERE A.type=? AND A.name=? AND C.symbol=?;',
                (asset.asset_type.serialize_for_db(), asset.name, asset.symbol),
            )]

        if len(result) == 0:
            return None

        return result

    @staticmethod
    def get_evm_token(address: ChecksumEvmAddress, chain_id: ChainID) -> EvmToken | None:
        """Gets all details for an evm token by its address

        If no token for the given address can be found None is returned.
        """
        return GlobalDBHandler._get_single_token_from_db(
            table_name='evm_tokens',
            token_class=EvmToken,
            address_filter=('address', address),
            chain_filter=('chain', chain_id.serialize_for_db()),
            extra_columns=['B.chain'],
        )

    @staticmethod
    def get_evm_token_by_identifier(identifier: str) -> EvmToken | None:
        """Get the exact EVM token, including placeholders, without using the resolver cache."""
        return GlobalDBHandler._get_single_token_from_db(
            table_name='evm_tokens',
            token_class=EvmToken,
            address_filter=('identifier', identifier),
            extra_columns=['B.chain'],
        )

    @staticmethod
    def get_solana_token(address: SolanaAddress) -> SolanaToken | None:
        """Gets all details for a solana token by its address

        If no token for the given address can be found None is returned.
        """
        return GlobalDBHandler._get_single_token_from_db(
            table_name='solana_tokens',
            token_class=SolanaToken,
            address_filter=('address', address),
        )

    @staticmethod
    def get_evm_tokens(
            chain_id: ChainID,
            exceptions: set[ChecksumEvmAddress] | None = None,
            protocol: str | None = None,
            ignore_spam: bool = True,
    ) -> list[EvmToken]:
        """Gets all ethereum tokens from the DB

        Can also accept filtering parameters.
        - List of addresses to ignore via exceptions
        - Protocol for which to return tokens
        - ignore_spam (default True) to filter out "spam protocol" assets
        """
        return GlobalDBHandler._get_tokens_from_db(
            table_name='evm_tokens',
            token_class=EvmToken,
            exceptions=exceptions,
            protocol=protocol,
            ignore_spam=ignore_spam,
            chain_filter=('chain', chain_id.serialize_for_db()),
            extra_columns=['B.chain'],
        )

    @staticmethod
    @overload
    def _get_single_token_from_db(
            table_name: str,
            token_class: type[EvmToken],
            address_filter: tuple[str, Any],
            chain_filter: tuple[str, Any] | None = None,
            extra_columns: list[str] | None = None,
    ) -> EvmToken | None:
        ...

    @staticmethod
    @overload
    def _get_single_token_from_db(
            table_name: str,
            token_class: type[SolanaToken],
            address_filter: tuple[str, Any],
            chain_filter: tuple[str, Any] | None = None,
            extra_columns: list[str] | None = None,
    ) -> SolanaToken | None:
        ...

    @staticmethod
    def _get_single_token_from_db(
            table_name: str,
            token_class: type[EvmToken | SolanaToken],
            address_filter: tuple[str, Any],
            chain_filter: tuple[str, Any] | None = None,
            extra_columns: list[str] | None = None,
    ) -> SolanaToken | EvmToken | None:
        """Generic helper to retrieve a single token by address from database.

        Args:
            table_name: Database table to query
            token_class: Token class to use for deserialization
            address_filter: Tuple of (column, value) for address filtering
            chain_filter: Optional tuple of (column, value) for chain filtering
            extra_columns: Additional columns to select
        """
        base_columns = [
            'A.identifier', 'B.address', 'B.token_kind', 'B.decimals', 'C.name',
            'A.symbol', 'A.started', 'A.swapped_for', 'A.coingecko', 'A.cryptocompare', 'B.protocol',  # noqa: E501
        ]
        if extra_columns:
            base_columns[2:2] = extra_columns

        select_columns = ', '.join(base_columns)
        querystr = (
            f'SELECT {select_columns} '
            f'FROM {table_name} AS B JOIN '
            f'common_asset_details AS A ON B.identifier = A.identifier '
            f'JOIN assets AS C on C.identifier=A.identifier WHERE '
        )
        bindings_list, where_conditions = [], []
        address_column, address_value = address_filter
        where_conditions.append(f'B.{address_column}=?')
        bindings_list.append(address_value)

        if chain_filter:
            chain_column, chain_value = chain_filter
            where_conditions.append(f'B.{chain_column}=?')
            bindings_list.append(chain_value)

        querystr += ' AND '.join(where_conditions) + ';'
        with GlobalDBHandler().conn.read_ctx() as cursor:
            if len(results := cursor.execute(querystr, bindings_list).fetchall()) == 0:
                return None

            token_data = results[0]
            underlying_tokens: tuple[UnderlyingToken, ...] = ()
            if issubclass(token_class, EvmToken):
                underlying_tokens = GlobalDBHandler.fetch_underlying_tokens(cursor, token_data[0])

        try:
            if issubclass(token_class, EvmToken):
                return token_class.deserialize_from_db(
                    entry=token_data,
                    underlying_tokens=underlying_tokens,
                )
            else:
                return token_class.deserialize_from_db(entry=token_data)
        except UnknownAsset as e:
            log.error(
                f'Found unknown swapped_for asset {e!s} in '
                f'the DB when deserializing a {token_class!s}',
            )
            return None

    @staticmethod
    def _get_tokens_from_db(
            table_name: str,
            token_class: type[EvmToken | SolanaToken],
            exceptions: set | None = None,
            protocol: str | None = None,
            ignore_spam: bool = True,
            chain_filter: tuple[str, Any] | None = None,
            extra_columns: list[str] | None = None,
    ) -> list:
        """Generic helper to retrieve tokens from database.

        Args:
            table_name: Database table to query
            token_class: Token class to use for deserialization
            exceptions: Addresses to exclude
            protocol: Specific protocol filter
            ignore_spam: Filter spam protocols
            chain_filter: Tuple of (column, value) for chain filtering
            extra_columns: Additional columns to select
        """
        base_columns = [
            'A.identifier', 'B.address', 'B.token_kind', 'B.decimals', 'A.name',
            'C.symbol', 'C.started', 'C.swapped_for', 'C.coingecko', 'C.cryptocompare', 'B.protocol',  # noqa: E501
        ]
        if extra_columns:
            base_columns[2:2] = extra_columns

        select_columns = ', '.join(base_columns)

        # Build query
        querystr = (
            f'SELECT {select_columns} '
            f'FROM {table_name} as B LEFT OUTER JOIN '
            f'assets AS A on B.identifier = A.identifier JOIN common_asset_details AS C ON '
            f'C.identifier = B.identifier'
        )

        bindings_list = []
        where_conditions = []
        if chain_filter:
            column, value = chain_filter
            where_conditions.append(f'B.{column} = ?')
            bindings_list.append(value)

        if exceptions is not None:
            questionmarks = ','.join('?' * len(exceptions))
            where_conditions.append(f'B.address NOT IN ({questionmarks})')
            bindings_list.extend(exceptions)

        if protocol is not None:
            where_conditions.append('B.protocol=?')
            bindings_list.append(protocol)

        if ignore_spam:
            where_conditions.append('(B.protocol!=? OR protocol IS NULL)')
            bindings_list.append(SPAM_PROTOCOL)

        if where_conditions:
            querystr += ' WHERE ' + ' AND '.join(where_conditions)
        querystr += ';'

        bindings = tuple(bindings_list)
        with GlobalDBHandler().conn.read_ctx() as cursor:
            entries = cursor.execute(querystr, bindings).fetchall()
            underlying_by_parent: dict[str, list[UnderlyingToken]] = defaultdict(list)
            if issubclass(token_class, EvmToken) and len(entries) != 0:
                # One query for all parents instead of one per token. Scoped to the same
                # filter so only the underlying tokens of the selected tokens are read.
                parents_query = querystr.replace(select_columns, 'B.identifier', 1).rstrip(';')
                for parent_id, address, token_kind, weight in cursor.execute(
                    'SELECT A.parent_token_entry, B.address, B.token_kind, A.weight '
                    'FROM underlying_tokens_list AS A JOIN evm_tokens AS B '
                    'ON B.identifier=A.identifier '
                    f'WHERE A.parent_token_entry IN ({parents_query}) ORDER BY A.rowid',
                    bindings,
                ):
                    underlying_by_parent[parent_id].append(
                        UnderlyingToken.deserialize_from_db((address, token_kind, weight)),
                    )

        tokens: list = []
        for entry in entries:
            try:
                token: EvmToken | SolanaToken
                if issubclass(token_class, EvmToken):
                    token = token_class.deserialize_from_db(
                        entry,
                        tuple(underlying_by_parent.get(entry[0], ())),
                    )
                else:
                    token = token_class.deserialize_from_db(entry)
                tokens.append(token)
            except UnknownAsset as e:
                log.error(
                    'Found unknown swapped_for asset %s in the DB when deserializing a %s',
                    e,
                    token_class,
                )

        return tokens

    @staticmethod
    def get_token_detection_data(
            chain_id: ChainID,
            exceptions: set[ChecksumEvmAddress],
            protocol: str | None = None,
    ) -> tuple[list[EvmTokenDetectionData], list[EvmTokenDetectionData]]:
        """Query EVM token data from the database for token detection.

        Retrieves basic token information including identifier, address, and decimals.
        Tokens in the exceptions set are excluded from results. If a token doesn't have
        decimals we default to 18.

        Returns a tuple of (erc20_tokens, erc721_tokens) with each list containing
        token detection data for that type. ERC1155 tokens are in neither, since they are only
        checked for the addresses that have events with them.
        """
        erc20_tokens, erc721_tokens = [], []
        query = 'SELECT identifier, address, token_kind, decimals FROM evm_tokens WHERE chain=? AND token_kind!=?'  # noqa: E501
        bindings: list[int | str] = [chain_id.serialize_for_db(), TokenKind.ERC1155.serialize_for_db()]  # noqa: E501
        if protocol is not None:
            query += ' AND protocol=?'
            bindings.append(protocol)

        erc721_token_kind = TokenKind.ERC721.serialize_for_db()
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(query, bindings)
            for identifier, address, token_kind, decimals in cursor:
                if address in exceptions:
                    continue

                details = EvmTokenDetectionData(
                    identifier=identifier,
                    address=address,
                    decimals=decimals if decimals is not None else DEFAULT_TOKEN_DECIMALS,  # TODO: at least two tokens are missing the decimals in my DB and also the EvmToken class allows decimals to be None. We need to think if that is correct and if we should enforce or not for all the erc20s to have decimals.  # noqa: E501
                )
                if token_kind == erc721_token_kind:
                    erc721_tokens.append(details)
                else:
                    erc20_tokens.append(details)

        return erc20_tokens, erc721_tokens

    @staticmethod
    def get_addresses_by_protocol(chain_id: ChainID, protocol: str) -> tuple[ChecksumEvmAddress, ...]:  # noqa: E501
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT address FROM evm_tokens WHERE protocol=? AND chain=?',
                (protocol, chain_id.serialize_for_db()),
            )
            return tuple(string_to_evm_address(entry[0]) for entry in cursor)

    @staticmethod
    def get_token_name(address: ChecksumEvmAddress, chain_id: ChainID) -> str | None:
        """Gets address -> name for the token and given chain if existing"""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT assets.name FROM evm_tokens INNER JOIN assets ON '
                'evm_tokens.identifier = assets.identifier WHERE address = ? and chain = ?',
                (address, chain_id.serialize_for_db()),
            )
            result = cursor.fetchone()
            return result if result is None else result[0]

    @staticmethod
    def add_evm_token_data(write_cursor: DBCursor, entry: EvmToken) -> None:
        """Adds ethereum token specific information into the global DB

        May raise InputError if the token already exists or we fail to add the underlying tokens
        """
        GlobalDBHandler._add_token_data(
            write_cursor=write_cursor,
            query='INSERT INTO evm_tokens (identifier, token_kind, address, chain, decimals, protocol) VALUES (?,?,?,?,?,?)',  # noqa: E501
            bindings=(
                entry.identifier,
                entry.token_kind.serialize_for_db(),
                entry.evm_address,
                entry.chain_id.serialize_for_db(),
                entry.decimals,
                entry.protocol,
            ),
            token_type='evm',
            post_insert_callback=lambda: GlobalDBHandler._add_underlying_tokens(
                write_cursor=write_cursor,
                parent_token_identifier=entry.identifier,
                underlying_tokens=entry.underlying_tokens,
                chain_id=entry.chain_id,
            ),
        )

    @staticmethod
    def add_solana_token_data(write_cursor: DBCursor, entry: SolanaToken) -> None:
        """Adds solana token specific information into the global DB

        May raise InputError if the token already exists
        """
        GlobalDBHandler._add_token_data(
            write_cursor=write_cursor,
            query='INSERT INTO solana_tokens (identifier, token_kind, address, decimals, protocol) VALUES (?,?,?,?,?)',  # noqa: E501
            bindings=(
                entry.identifier,
                entry.token_kind.serialize_for_db(),
                entry.mint_address,
                entry.decimals,
                entry.protocol,
            ),
            token_type='solana',
        )

    @staticmethod
    def add_hyperliquid_token_data(
            write_cursor: DBCursor,
            entry: HyperliquidToken,
    ) -> None:
        """Add Hyperliquid Core token-specific information to the global DB."""
        GlobalDBHandler._add_token_data(
            write_cursor=write_cursor,
            query='INSERT INTO hyperliquid_tokens (identifier, decimals, address) VALUES (?,?,?)',
            bindings=(entry.identifier, entry.decimals, entry.address),
            token_type='hyperliquid',
        )

    @staticmethod
    def _add_token_data(
            write_cursor: DBCursor,
            query: str,
            bindings: tuple,
            token_type: Literal['evm', 'solana', 'hyperliquid'],
            post_insert_callback: Callable | None = None,
    ) -> None:
        """Generic function to add token-specific data to the global DB"""
        try:
            write_cursor.execute(query, bindings)
        except rsqlite.IntegrityError as e:
            exception_msg = str(e)
            if 'FOREIGN KEY' in exception_msg:
                msg = (
                    f'{token_type} token with address {bindings[2]} can not be put '
                    f'in the DB due to asset with identifier {bindings[0]} doesnt exist'
                )
            else:
                msg = f'{token_type} token with identifier {bindings[0]} already exists in the DB'
            raise InputError(msg) from e

        if post_insert_callback:
            post_insert_callback()

    @staticmethod
    def edit_evm_token(entry: EvmToken) -> str:
        """Edits an EVM token entry in the DB
        May raise:
        - InputError if there is an error during updating

        Returns the token's rotki identifier and clears the cache of the asset resolver
        """
        def evm_update_callback(write_cursor: DBCursor, _entry: EvmToken) -> None:
            write_cursor.execute(
                'UPDATE evm_tokens SET token_kind=?, chain=?, address=?, decimals=?, '
                'protocol=? WHERE identifier=?',
                (
                    _entry.token_kind.serialize_for_db(),
                    _entry.chain_id.serialize_for_db(),
                    _entry.evm_address,
                    _entry.decimals,
                    _entry.protocol,
                    _entry.identifier,
                ),
            )
            if write_cursor.rowcount != 1:
                raise InputError(f'Tried to edit non existing token with address {_entry.evm_address} at chain {entry.chain_id}')  # noqa: E501

            write_cursor.execute(
                'DELETE from underlying_tokens_list WHERE parent_token_entry=?',
                (_entry.identifier,),
            )
            GlobalDBHandler._add_underlying_tokens(
                write_cursor=write_cursor,
                parent_token_identifier=_entry.identifier,
                underlying_tokens=_entry.underlying_tokens,
                chain_id=_entry.chain_id,
            )

        return GlobalDBHandler._edit_token(
            entry=entry,
            check_rowcount=False,
            address=entry.evm_address,
            token_specific_update_callback=evm_update_callback,
        )

    @staticmethod
    def edit_token_fields(token: EvmToken | SolanaToken, fields: set[str]) -> None:
        """Persist only the given fields of an already existing token.

        Unlike edit_evm_token/edit_solana_token the rest of the row is left untouched, so the
        placeholder values a loaded token holds for missing metadata are never written back to
        the DB.

        May raise:
        - InputError if a constraint is hit or the underlying tokens are invalid
        """
        table_columns: dict[str, list[str]] = {
            'assets': [x for x in ('name',) if x in fields],
            'common_asset_details': [
                x for x in ('symbol', 'coingecko', 'cryptocompare', 'started') if x in fields
            ],
            token.db_table: [x for x in ('decimals', 'protocol') if x in fields],
        }
        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                for table, columns in table_columns.items():
                    if len(columns) == 0:
                        continue

                    write_cursor.execute(
                        f'UPDATE {table} SET {", ".join(f"{x}=?" for x in columns)} '
                        'WHERE identifier=?',
                        (*(getattr(token, x) for x in columns), token.identifier),
                    )

                if 'underlying_tokens' in fields and isinstance(token, EvmToken):
                    write_cursor.execute(
                        'DELETE FROM underlying_tokens_list WHERE parent_token_entry=?',
                        (token.identifier,),
                    )
                    GlobalDBHandler._add_underlying_tokens(
                        write_cursor=write_cursor,
                        parent_token_identifier=token.identifier,
                        underlying_tokens=token.underlying_tokens,
                        chain_id=token.chain_id,
                    )

                GlobalDBHandler._invalidate_price_misses(write_cursor, (token.identifier,))
        except rsqlite.IntegrityError as e:
            raise InputError(
                f'Failed to update DB entry for token {token.identifier} due to a '
                f'constraint being hit. Make sure the new values are valid',
            ) from e

        AssetResolver.clean_memory_cache(token.identifier)
        GlobalDBHandler.bump_price_misses_generation((token.identifier,))

    @staticmethod
    def edit_solana_token(entry: SolanaToken) -> str:
        """Edits a Solana token entry in the DB
        May raise:
        - InputError if there is an error during updating

        Returns the token's rotki identifier and clears the cache of the asset resolver
        """
        return GlobalDBHandler._edit_token(
            entry=entry,
            token_specific_update_callback=lambda _write_cursor, _entry: _write_cursor.execute(
                'UPDATE solana_tokens SET token_kind=?, address=?, decimals=?, '
                'protocol=? WHERE identifier=?',
                (
                    _entry.token_kind.serialize_for_db(),
                    _entry.mint_address,
                    _entry.decimals,
                    _entry.protocol,
                    _entry.identifier,
                ),
            ),
            address=entry.mint_address,
            check_rowcount=True,
        )

    @staticmethod
    def edit_hyperliquid_token(entry: HyperliquidToken) -> str:
        """Edit a Hyperliquid Core token and clear its resolver cache entry."""
        return GlobalDBHandler._edit_token(
            entry=entry,
            token_specific_update_callback=lambda write_cursor, token: write_cursor.execute(
                'UPDATE hyperliquid_tokens SET address=?, decimals=? WHERE identifier=?',
                (token.address, token.decimals, token.identifier),
            ),
            address=entry.address,
            check_rowcount=True,
        )

    @staticmethod
    def _edit_token(
            entry: SolanaToken | EvmToken | HyperliquidToken,
            check_rowcount: bool,
            token_specific_update_callback: Callable,
            address: SolanaAddress | ChecksumEvmAddress | HyperliquidTokenAddress | None,
    ) -> str:
        """Generic token editing function that handles the common pattern."""
        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                write_cursor.execute(
                    'UPDATE common_asset_details SET symbol=?, coingecko=?, '
                    'cryptocompare=?, forked=?, started=?, swapped_for=? WHERE identifier=?;',
                    (
                        entry.symbol,
                        entry.coingecko,
                        entry.cryptocompare,
                        entry.forked.identifier if entry.forked else None,
                        entry.started,
                        entry.swapped_for.identifier if entry.swapped_for else None,
                        entry.identifier,
                    ),
                )
                write_cursor.execute(
                    'UPDATE assets SET name=?, type=? WHERE identifier=?;',
                    (
                        entry.name,
                        entry.asset_type.serialize_for_db(),
                        entry.identifier,
                    ),
                )

                token_specific_update_callback(write_cursor, entry)
                if write_cursor.rowcount != 1 and check_rowcount:
                    raise InputError(f'Tried to edit non existing token with address {address}')

                GlobalDBHandler._invalidate_price_misses(write_cursor, (entry.identifier,))

        except rsqlite.IntegrityError as e:
            chain_info = f' at chain {entry.chain_id}' if hasattr(entry, 'chain_id') else ''
            raise InputError(
                f'Failed to update DB entry for token with address {address}{chain_info} '
                f'due to a constraint being hit. Make sure the new values are valid ',
            ) from e

        AssetResolver.clean_memory_cache(entry.identifier)
        GlobalDBHandler.bump_price_misses_generation((entry.identifier,))
        return entry.identifier

    @staticmethod
    def set_tokens_protocol_if_missing(tokens: list[EvmToken], new_protocol: str) -> None:
        """Update the protocol of the evm tokens and clean the resolver cache"""
        identifiers = [token.identifier for token in tokens if token.protocol != new_protocol]
        if len(identifiers) == 0:
            return

        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            for chunk, placeholders in get_query_chunks(data=identifiers):
                write_cursor.execute(
                    f'UPDATE evm_tokens SET protocol = ? WHERE identifier IN ({placeholders})',
                    (new_protocol, *chunk),
                )
            GlobalDBHandler._invalidate_price_misses(write_cursor, identifiers)

        for identifier in identifiers:
            AssetResolver.clean_memory_cache(identifier)
        GlobalDBHandler.bump_price_misses_generation(identifiers)

    @staticmethod
    def edit_user_asset(asset: AssetWithOracles) -> None:
        """Edits an already existing user asset in the DB. Atm only AssetWithOracles are supported.

        May raise InputError if the token already exists or other error
        """
        try:
            asset.check_existence()
        except UnknownAsset as e:
            raise InputError(
                f'Tried to edit non existing asset with identifier {asset.identifier}',
            ) from e

        if asset.is_evm_token():
            GlobalDBHandler.edit_evm_token(asset)  # type: ignore[arg-type]  # It's evm token as guaranteed by the if
            return

        if asset.is_solana_token():
            GlobalDBHandler.edit_solana_token(asset)   # type: ignore[arg-type]  # it is definitely a solana token
            return

        if asset.is_hyperliquid_token():
            GlobalDBHandler.edit_hyperliquid_token(asset)  # type: ignore[arg-type]  # it is definitely a Hyperliquid token
            return

        details_update_query = 'UPDATE common_asset_details SET symbol=?, coingecko=?, cryptocompare=?'  # noqa: E501
        details_update_bindings: tuple = (asset.symbol, asset.coingecko, asset.cryptocompare)
        if asset.is_crypto():
            asset = cast('CryptoAsset', asset)
            details_update_query += ', forked=?, started=?, swapped_for=?'
            details_update_bindings += (
                asset.forked.identifier if asset.forked else None,
                asset.started,
                asset.swapped_for.identifier if asset.swapped_for else None,
            )
        details_update_query += ' WHERE identifier=?'
        details_update_bindings += (asset.identifier,)
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            try:
                write_cursor.execute(details_update_query, details_update_bindings)
            except rsqlite.IntegrityError as e:
                raise InputError(
                    f'Failed to update DB entry for common_asset_details with identifier '
                    f'{asset.identifier} due to a constraint being hit. Make sure the new values '
                    f'are valid.',
                ) from e

            if write_cursor.rowcount != 1:
                raise InputError(
                    f'Tried to edit non existing asset with identifier {asset.identifier}',
                )

            try:
                write_cursor.execute(
                    'UPDATE assets SET name=?, type=? WHERE identifier=?',
                    (
                        asset.name,
                        asset.asset_type.serialize_for_db(),
                        asset.identifier,
                    ),
                )
            except rsqlite.IntegrityError as e:
                raise InputError(
                    f'Failed to update DB entry for asset with identifier {asset.identifier} '
                    f'due to a constraint being hit. Make sure the new values are valid.',
                ) from e

            GlobalDBHandler._invalidate_price_misses(write_cursor, (asset.identifier,))

        AssetResolver.clean_memory_cache(asset.identifier)
        GlobalDBHandler.bump_price_misses_generation((asset.identifier,))

    @staticmethod
    def add_user_owned_assets(assets: list[Asset]) -> None:
        """Make sure all assets in the list are included in the user owned assets

        These assets are there so that when someone tries to delete assets from the global DB
        they don't delete assets that are owned by any local user.
        """
        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                write_cursor.executemany(
                    'INSERT OR IGNORE INTO user_owned_assets(asset_id) VALUES(?)',
                    [(x.identifier,) for x in assets if not x.identifier.startswith(NFT_DIRECTIVE)],  # noqa: E501
                )
        except rsqlite.IntegrityError as e:
            log.error(
                f'One of the following asset ids caused a DB IntegrityError ({e!s}): '
                f'{",".join([x.identifier for x in assets])}',
            )  # should not ever happen but need to handle with informative log if it does

    @staticmethod
    def get_asset_ids_with_flag(flag: AssetFlag) -> frozenset[str]:
        """Return the identifiers of all assets carrying the given flag."""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return frozenset(entry[0] for entry in cursor.execute(
                'SELECT identifier FROM asset_flags WHERE flag=?',
                (flag.value,),
            ))

    @staticmethod
    def has_any_asset_flag(identifier: str, flags: Collection[AssetFlag]) -> bool:
        """Check a single asset without loading every identifier with the requested flags."""
        placeholders = ','.join('?' * len(flags))
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return cursor.execute(
                f'SELECT 1 FROM asset_flags WHERE identifier=? AND flag IN ({placeholders})',
                (identifier, *(flag.value for flag in flags)),
            ).fetchone() is not None

    @staticmethod
    def get_asset_ids_with_flags(flags: Collection[AssetFlag]) -> dict[AssetFlag, set[str]]:
        """Return a mapping from each requested flag to the identifiers of assets carrying it."""
        result: dict[AssetFlag, set[str]] = {flag: set() for flag in flags}
        if len(result) == 0:
            return result

        flag_values = tuple(flag.value for flag in result)
        placeholders = ','.join('?' * len(flag_values))
        with GlobalDBHandler().conn.read_ctx() as cursor:
            for identifier, flag_value in cursor.execute(
                f'SELECT identifier, flag FROM asset_flags WHERE flag IN ({placeholders})',
                flag_values,
            ):
                result[AssetFlag(flag_value)].add(identifier)

        return result

    @staticmethod
    def get_accruing_assets(identifier: str | None = None) -> dict[str, AccruingAsset]:
        """Load reserve metadata in bulk, or for just the asset being revalidated."""
        placeholders = ','.join('?' * len(ACCRUING_INTEREST_FLAGS))
        query = (
            'SELECT F.identifier, E.protocol, E.decimals, F.flag FROM asset_flags AS F '
            'LEFT JOIN evm_tokens AS E ON E.identifier = F.identifier '
            f'WHERE F.flag IN ({placeholders})'
        )
        bindings = [flag.value for flag in ACCRUING_INTEREST_FLAGS]
        if identifier is not None:
            query += ' AND F.identifier = ?'
            bindings.append(identifier)

        with GlobalDBHandler().conn.read_ctx() as cursor:
            return {
                asset: AccruingAsset(protocol, decimals, AssetFlag(flag))
                for asset, protocol, decimals, flag in cursor.execute(query, bindings)
            }

    @staticmethod
    def set_asset_flag(identifier: str, flag: AssetFlag, enabled: bool) -> bool:
        """Enable or disable an asset flag and return whether the database changed."""
        conn = GlobalDBHandler().conn
        with conn.read_ctx() as cursor:
            exists = cursor.execute(
                'SELECT 1 FROM asset_flags WHERE identifier=? AND flag=?',
                (identifier, flag.value),
            ).fetchone() is not None
        if exists == enabled:
            return False

        with conn.write_ctx() as write_cursor:
            if enabled:
                write_cursor.execute(
                    'INSERT OR IGNORE INTO asset_flags(identifier, flag) VALUES (?, ?)',
                    (identifier, flag.value),
                )
            else:
                write_cursor.execute(
                    'DELETE FROM asset_flags WHERE identifier=? AND flag=?',
                    (identifier, flag.value),
                )

            return write_cursor.rowcount != 0

    @staticmethod
    def delete_asset_by_identifier(identifier: str) -> None:
        """Delete an asset by identifier EVEN if it's in the owned assets table
         May raise:
         - InputError if no asset with the provided identifier was found"""
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            write_cursor.execute('DELETE FROM assets WHERE identifier=?;', (identifier,))
            if write_cursor.rowcount != 1:
                raise InputError(
                    f'Tried to delete asset with identifier {identifier} '
                    f'but it was not found in the DB',
                )
            GlobalDBHandler.bump_price_misses_generation((identifier,))

    @staticmethod
    def get_assets_with_symbol(
            symbol: str,
            asset_type: AssetType | None = None,
            chain_id: ChainID | None = None,
    ) -> list[AssetWithOracles]:
        """Find all asset entries that have the given symbol"""
        evm_token_type = AssetType.EVM_TOKEN.serialize_for_db()    # pylint: disable=no-member
        extra_check_evm = ''
        evm_query_list: list[int | str] = [evm_token_type, symbol]
        solana_query_list: list[int | str] = [AssetType.SOLANA_TOKEN.serialize_for_db(), symbol]
        hyperliquid_query_list: list[int | str] = [
            AssetType.HYPERLIQUID_TOKEN.serialize_for_db(),
            symbol,
        ]
        if chain_id is not None:
            extra_check_evm += ' AND B.chain=? '
            evm_query_list.append(chain_id.serialize_for_db())

        extra_check_common = ''
        common_query_list: list[int | str] = [
            evm_token_type,
            AssetType.CUSTOM_ASSET.serialize_for_db(),
            AssetType.SOLANA_TOKEN.serialize_for_db(),
            AssetType.HYPERLIQUID_TOKEN.serialize_for_db(),
            symbol,
        ]
        if asset_type is not None:
            extra_check_common += ' AND A.type=? '
            common_query_list.append(asset_type.serialize_for_db())

        querystr = f"""
        SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, null, C.swapped_for, C.coingecko, C.cryptocompare, B.protocol, B.chain, B.token_kind, null, null FROM assets as A JOIN evm_tokens as B
        ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND C.symbol = ? COLLATE NOCASE{extra_check_evm}
        UNION ALL
        SELECT A.identifier, A.type, null, null, A.name, B.symbol, B.started, B.forked, B.swapped_for, B.coingecko, B.cryptocompare, null, null, null, null, null from assets as A JOIN common_asset_details as B
        ON B.identifier = A.identifier WHERE A.type NOT IN (?, ?, ?, ?) AND B.symbol = ? COLLATE NOCASE{extra_check_common}
        UNION ALL
        SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, null, C.swapped_for, C.coingecko, C.cryptocompare, B.protocol, null, B.token_kind, null, null from assets as A JOIN solana_tokens as B
        ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND C.symbol = ? COLLATE NOCASE
        UNION ALL
        SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, C.forked, C.swapped_for, C.coingecko, C.cryptocompare, null, null, null, null, null from assets as A JOIN hyperliquid_tokens as B
        ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND C.symbol = ? COLLATE NOCASE
        """  # noqa: E501
        assets = []
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
                querystr,
                evm_query_list + common_query_list + solana_query_list + hyperliquid_query_list,
            )
            for entry in cursor.fetchall():
                asset_type = AssetType.deserialize_from_db(entry[1])
                underlying_tokens: tuple[UnderlyingToken, ...] = ()
                if asset_type == AssetType.EVM_TOKEN:
                    underlying_tokens = GlobalDBHandler().fetch_underlying_tokens(
                        cursor=cursor,
                        parent_token_identifier=entry[0],
                    )

                try:
                    asset = deserialize_asset_with_oracles_from_db(
                        asset_type=asset_type,
                        asset_data=entry,
                        underlying_tokens=underlying_tokens,
                    )
                except UnknownAsset as e:
                    log.error(f'Asset with identifier {entry[0]} is missing either name, symbol or decimals. {e!s}')  # noqa: E501
                    continue
                except (DeserializationError, WrongAssetType) as e:
                    log.error(f'Asset with identifier {entry[0]} has wrong asset type. {e!s}')
                    continue

                if hasattr(asset, 'protocol') and asset.protocol == 'spam':
                    continue

                assets.append(asset)

        return assets

    @staticmethod
    def get_historical_price(
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            max_seconds_distance: int,
            sources: tuple[HistoricalPriceOracle, ...] | None = None,
            same_day: bool = False,
            *,
            include_current: bool = True,
    ) -> HistoricalPrice | None:
        """Gets the price around a particular timestamp

        Without explicit sources, include_current controls manual current-only overrides.
        With same_day, limit the search window to the UTC day containing timestamp.
        If no price can be found returns None
        """
        querystr = (
            'SELECT from_asset, to_asset, source_type, timestamp, price FROM price_history '
            'WHERE from_asset=? AND to_asset=? AND timestamp between ? AND ?'
        )
        start, end = timestamp - max_seconds_distance, timestamp + max_seconds_distance
        if same_day:
            daystart = timestamp - timestamp % DAY_IN_SECONDS
            start, end = max(start, daystart), min(end, daystart + DAY_IN_SECONDS - 1)

        querylist = [from_asset.identifier, to_asset.identifier, start, end]
        if sources is not None:
            if (amount := len(sources)) == 0:
                return None

            placeholders = ', '.join(['?'] * amount)
            querystr += f' AND source_type IN ({placeholders}) '
            querylist.extend(source_entry.serialize_for_db() for source_entry in sources)
        elif not include_current:
            querystr += ' AND source_type != ?'
            querylist.append(HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db())

        # pick the row closest to the target timestamp first, then break ties by
        # source preference (manual first, then configured oracle order)
        order_str, order_bindings = _prioritize_manual_balances_query(
            sources=sources,
            timestamp=timestamp,
        )
        querystr += f'{order_str} LIMIT 1'
        querylist += order_bindings

        with GlobalDBHandler().conn.read_ctx() as cursor:
            if (result := cursor.execute(querystr, querylist).fetchone()) is None:
                return None

        return HistoricalPrice.deserialize_from_db(result)

    @staticmethod
    def has_historical_price_from(asset: Asset, source: HistoricalPriceOracle) -> bool:
        """Whether any price of the asset, at any time and in any currency, came from the source"""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return cursor.execute(
                'SELECT 1 FROM price_history WHERE from_asset=? AND source_type=? LIMIT 1',
                (asset.identifier, source.serialize_for_db()),
            ).fetchone() is not None

    @staticmethod
    def get_historical_price_pairs(
            assets: set[Asset],
            quotes: tuple[Asset, ...],
            source: HistoricalPriceOracle,
    ) -> set[tuple[str, str]]:
        """Probe the primary key once per candidate pair, regardless of the history length."""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return set(cursor.execute(
                'SELECT a.value, q.value FROM json_each(?) a CROSS JOIN json_each(?) q '
                'WHERE EXISTS (SELECT 1 FROM price_history WHERE from_asset=a.value '
                'AND to_asset=q.value AND source_type=?)',
                (
                    json.dumps([asset.identifier for asset in assets]),
                    json.dumps([quote.identifier for quote in quotes]),
                    source.serialize_for_db(),
                ),
            ))

    @staticmethod
    def get_historical_prices(
            query_data: list[tuple[Asset, Asset, Timestamp]],
            max_seconds_distance: int,
            source: HistoricalPriceOracle | set[HistoricalPriceOracle] | None = None,
            same_day: bool = False,
            *,
            include_current: bool = True,
            preserve_timestamp: bool = False,
    ) -> list[HistoricalPrice | None]:
        """Given a list of from/to/timestamp data to query returns all values
        that could be found in the DB and None for those that could not be found.

        Select the nearest quote among the requested sources. Without explicit sources,
        include_current controls manual current-only overrides.
        Set preserve_timestamp to return the actual observation time for audit reports.
        Uses O(log N) nearest-timestamp index lookups on each side of every unique
        `(from_asset, to_asset, timestamp)` so dense historical caches never scan
        or materialize unrequested rows in SQLite or Python.
        """
        if len(query_data) == 0:
            return []
        if max_seconds_distance < 0:
            return [None] * len(query_data)

        serialized_source = (
            source.serialize_for_db() if isinstance(source, HistoricalPriceOracle) else None
        )
        daily_sources = (
            f"'{HistoricalPriceOracle.XRATESCOM.serialize_for_db()}',"
            f"'{HistoricalPriceOracle.ECB.serialize_for_db()}'"
        )
        if isinstance(source, set):
            if len(source) == 0:
                return [None] * len(query_data)

            # Seek one neighbor per eligible oracle. Filtering the whole window can scan
            # thousands of quotes from unrelated sources when none of them are usable.
            values = ','.join(f"('{x.serialize_for_db()}')" for x in source)
            nearest = (
                f'WITH eligible(oracle) AS (VALUES {values}) '
                'SELECT from_asset, to_asset, source_type, timestamp, price '
                'FROM eligible JOIN price_history ON price_history.rowid=('
                '    SELECT rowid FROM price_history WHERE from_asset=? AND to_asset=? '
                '    AND source_type=oracle AND timestamp BETWEEN ? AND ? '
                '    AND (timestamp {boundary} ? OR source_type NOT IN (' + daily_sources + ')) '
                '    ORDER BY timestamp {order} LIMIT 1'
                ') ORDER BY timestamp {order}, ' + DEFAULT_PRICE_ORDER + ', source_type LIMIT 1'
            )
            right_query = nearest.format(order='ASC', boundary='<')
            left_query = nearest.format(order='DESC', boundary='>=')
        elif source is None:
            current_filter = '' if include_current else (
                f"AND source_type != '{HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db()}' "
            )
            right_query = (
                'SELECT from_asset, to_asset, source_type, timestamp, price '
                'FROM price_history '
                'WHERE from_asset=? AND to_asset=? AND timestamp BETWEEN ? AND ? '
                f'{current_filter}'
                f'AND (timestamp < ? OR source_type NOT IN ({daily_sources})) '
                f'ORDER BY timestamp ASC, {DEFAULT_PRICE_ORDER}, source_type ASC LIMIT 1'
            )
            left_query = (
                'SELECT from_asset, to_asset, source_type, timestamp, price '
                'FROM price_history '
                'WHERE from_asset=? AND to_asset=? AND timestamp = ('
                '    SELECT timestamp FROM price_history '
                '    WHERE from_asset=?1 AND to_asset=?2 AND timestamp BETWEEN ? AND ? '
                f'    {current_filter}'
                f'    AND (timestamp >= ? OR source_type NOT IN ({daily_sources})) '
                '    ORDER BY timestamp DESC LIMIT 1'
                f') {current_filter}'
                f'AND (timestamp >= ?5 OR source_type NOT IN ({daily_sources})) '
                f'ORDER BY {DEFAULT_PRICE_ORDER}, source_type ASC LIMIT 1'
            )
        else:
            right_query = (
                'SELECT from_asset, to_asset, source_type, timestamp, price '
                'FROM price_history '
                'WHERE from_asset=? AND to_asset=? AND source_type=? '
                'AND timestamp BETWEEN ? AND ? '
                'ORDER BY timestamp ASC LIMIT 1'
            )
            left_query = (
                'SELECT from_asset, to_asset, source_type, timestamp, price '
                'FROM price_history '
                'WHERE from_asset=? AND to_asset=? AND source_type=? '
                'AND timestamp BETWEEN ? AND ? '
                'ORDER BY timestamp DESC LIMIT 1'
            )

        prices_results: list[HistoricalPrice | None] = []
        query_cache: dict[tuple[str, str, Timestamp], HistoricalPrice | None] = {}
        with GlobalDBHandler().conn.read_snapshot_ctx() as cursor:
            for from_asset, to_asset, queried_timestamp in query_data:
                from_key = price_asset_key(from_asset.identifier)
                to_key = price_asset_key(to_asset.identifier)
                cache_key = (from_key, to_key, queried_timestamp)
                if cache_key in query_cache:
                    prices_results.append(query_cache[cache_key])
                    continue

                daystart = queried_timestamp - queried_timestamp % DAY_IN_SECONDS
                dayend = daystart + DAY_IN_SECONDS
                hi = queried_timestamp + max_seconds_distance
                left_lo = queried_timestamp - max_seconds_distance
                if same_day or source in (
                    HistoricalPriceOracle.XRATESCOM, HistoricalPriceOracle.ECB,
                ):
                    hi = min(hi, dayend - 1)
                    left_lo = max(left_lo, daystart)
                if serialized_source is None:
                    right_row = cursor.execute(
                        right_query,
                        (from_key, to_key, queried_timestamp, hi, dayend),
                    ).fetchone()
                else:
                    right_row = cursor.execute(
                        right_query,
                        (from_key, to_key, serialized_source, queried_timestamp, hi),
                    ).fetchone()

                best_row = right_row
                if right_row is None or right_row[3] != queried_timestamp:
                    left_hi = queried_timestamp - 1
                    if right_row is not None:
                        left_lo = max(left_lo, queried_timestamp - (right_row[3] - queried_timestamp))  # noqa: E501

                    if left_lo <= left_hi:
                        if serialized_source is None:
                            left_row = cursor.execute(
                                left_query,
                                (from_key, to_key, left_lo, left_hi, daystart),
                            ).fetchone()
                        else:
                            left_row = cursor.execute(
                                left_query,
                                (from_key, to_key, serialized_source, left_lo, left_hi),
                            ).fetchone()

                        if left_row is not None:
                            if right_row is None:
                                best_row = left_row
                            else:
                                left_key = (
                                    queried_timestamp - left_row[3],
                                    0 if left_row[2] == MANUAL_SERIALIZED else 1,
                                )
                                right_key = (
                                    right_row[3] - queried_timestamp,
                                    0 if right_row[2] == MANUAL_SERIALIZED else 1,
                                )
                                if left_key <= right_key:
                                    best_row = left_row

                if best_row is None:
                    result: HistoricalPrice | None = None
                else:
                    db_price = HistoricalPrice.deserialize_from_db(best_row)
                    result = db_price if (
                        preserve_timestamp or db_price.timestamp == queried_timestamp
                    ) else db_price._replace(
                        timestamp=queried_timestamp,
                    )

                query_cache[cache_key] = result
                prices_results.append(result)

        return prices_results

    @staticmethod
    def invalidate_ecb_prices(
            days: list[int] | None,
            new_rate: Callable[[str, str, int], Price | None],
    ) -> None:
        """Invalidate revised ECB prices and valuations using a superseded fallback."""
        query = ' FROM price_history WHERE source_type=?'
        bindings = []
        if days is not None:
            query += ' AND timestamp IN (SELECT value FROM json_each(?))'
            bindings.append(json.dumps([day * DAY_IN_SECONDS for day in days]))

        with GlobalDBHandler().conn.write_ctx() as cursor:
            # One fiat change rewinds every potentially converted asset. Record
            # only the earliest day actually used, in the same transaction.
            earliest = min(cursor.execute(
                'DELETE' + query + ' RETURNING timestamp, from_asset, to_asset',
                (HistoricalPriceOracle.ECB.serialize_for_db(), *bindings),
            ), default=None)
            for timestamp, base, quote, price in cursor.execute(
                'SELECT timestamp, from_asset, to_asset, price' + query + ' ORDER BY timestamp',
                (HistoricalPriceOracle.XRATESCOM.serialize_for_db(), *bindings),
            ):
                if earliest is not None and timestamp >= earliest[0]:
                    break
                if (
                    (rate := new_rate(base, quote, timestamp // DAY_IN_SECONDS)) is not None and
                    rate != deserialize_price(price)
                ):
                    earliest = (timestamp, base, quote)
                    break

            if earliest is not None:
                GlobalDBHandler._record_price_change(
                    write_cursor=cursor,
                    from_asset=Asset(earliest[1]),
                    to_asset=Asset(earliest[2]),
                    timestamp=Timestamp(earliest[0]),
                )

    @staticmethod
    def add_historical_prices(entries: list[HistoricalPrice]) -> None:
        """Cache quotes and invalidate fallback valuations when new cToken prices arrive."""
        insert = (
            'INSERT OR IGNORE INTO price_history'
            '(from_asset, to_asset, source_type, timestamp, price) VALUES (?, ?, ?, ?, ?)'
        )
        regular, shares = [], []
        for entry in entries:
            if (
                entry.source != HistoricalPriceOracle.MANUAL_CURRENT and
                is_compound_v2_share(entry.from_asset)
            ):
                shares.append(entry)
            else:
                regular.append(entry.serialize_for_db())

        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            try:
                write_cursor.executemany(insert, regular)
            except rsqlite.IntegrityError as e:
                # INSERT OR IGNORE makes retrying already inserted rows safe.
                log.error('Retrying historical price entries individually after DB error: %s', e)
                for row in regular:
                    try:
                        write_cursor.execute(insert, row)
                    except rsqlite.IntegrityError as entry_error:
                        log.error('Failed to cache historical price %s: %s', row, entry_error)

            # A redemption can use the amount received when no share quote is available.
            # Only a new quote can change that basis. Each profile replays from the earliest
            # affected point, so one notification per pair is enough for the entire batch.
            changed: dict[tuple[Asset, Asset], Timestamp] = {}
            for entry in shares:
                try:
                    write_cursor.execute(insert, entry.serialize_for_db())
                except rsqlite.IntegrityError as e:
                    log.error('Failed to cache historical price %s: %s', entry, e)
                    continue

                if write_cursor.rowcount > 0:
                    key = (entry.from_asset, entry.to_asset)
                    changed[key] = min(entry.timestamp, changed.get(key, entry.timestamp))

            for (from_asset, to_asset), timestamp in changed.items():
                GlobalDBHandler._record_price_change(
                    write_cursor, from_asset, to_asset, timestamp,
                )

    @staticmethod
    def add_single_historical_price(entry: HistoricalPrice) -> bool:
        """
        Adds the given historical price entries in the DB.
        Returns True if the operation succeeded and False otherwise.
        If the price for the specified asset pair, oracle type and timestamp already exists,
        it is replaced.
        """
        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                serialized = entry.serialize_for_db()
                write_cursor.execute(
                    """INSERT OR REPLACE INTO price_history(
                    from_asset, to_asset, source_type, timestamp, price
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    serialized,
                )
                GlobalDBHandler._record_price_change(
                    write_cursor=write_cursor,
                    from_asset=entry.from_asset,
                    to_asset=entry.to_asset,
                    timestamp=entry.timestamp,
                )
        except rsqlite.IntegrityError as e:
            log.error(
                f'Failed to add single historical price. {e!s}. ',
            )
            return False

        return True

    @staticmethod
    def _record_price_change(
            write_cursor: DBCursor,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
    ) -> None:
        """Record that a historical price changed, for every profile to pick up.

        All profiles share manual, ECB and cToken prices, while the cost basis
        computed with them is stored per profile, which may not be logged in. Each change gets
        an id that is strictly greater than every earlier one, even within the same millisecond,
        so a profile that has seen every change up to an id never misses a later one.
        """
        write_cursor.execute(
            'INSERT INTO general_cache(key, value, last_queried_ts) '
            'SELECT ?1, ?2, MAX(?3, COALESCE(MAX(last_queried_ts) + 1, 0)) '
            'FROM general_cache WHERE key=?1 '
            'ON CONFLICT(key, value) DO UPDATE SET last_queried_ts=excluded.last_queried_ts',
            (
                CacheType.MANUAL_PRICE_CHANGES.serialize(),
                json.dumps([from_asset.identifier, to_asset.identifier, timestamp]),
                now_ms := ts_now_in_ms(),
            ),
        )
        # Every balance snapshot records the manual current prices it turns historical, so
        # the log is kept to the recent changes. An id is never below the time it was recorded
        # at, so the ones below the cutoff are older than the retention.
        if len(pruned := write_cursor.execute(
            'DELETE FROM general_cache WHERE key=? AND last_queried_ts < ? '
            'RETURNING last_queried_ts',
            (
                CacheType.MANUAL_PRICE_CHANGES.serialize(),
                now_ms - MANUAL_PRICE_CHANGES_RETENTION_MS,
            ),
        ).fetchall()) != 0:
            globaldb_set_unique_cache_value(
                write_cursor=write_cursor,
                key_parts=(CacheType.MANUAL_PRICE_CHANGES_PRUNED_THROUGH,),
                value=str(max(row[0] for row in pruned)),
            )

    @staticmethod
    def get_manual_price_changes(after_id: int) -> ManualPriceChanges:
        """The price changes recorded with an id greater than `after_id`, and the id up
        to which older changes were removed (-1 if none were). See ManualPriceChanges."""
        changes = []
        with GlobalDBHandler().conn.read_ctx() as cursor:
            for value, change_id in cursor.execute(
                'SELECT value, last_queried_ts FROM general_cache '
                'WHERE key=? AND last_queried_ts > ?',
                (CacheType.MANUAL_PRICE_CHANGES.serialize(), after_id),
            ):
                from_identifier, to_identifier, timestamp = json.loads(value)
                changes.append((change_id, from_identifier, to_identifier, Timestamp(timestamp)))

            pruned_through = globaldb_get_unique_cache_value(
                cursor=cursor,
                key_parts=(CacheType.MANUAL_PRICE_CHANGES_PRUNED_THROUGH,),
            )

        return ManualPriceChanges(
            changes=changes,
            pruned_through=-1 if pruned_through is None else int(pruned_through),
        )

    @staticmethod
    def add_manual_historical_prices(entries: list[HistoricalPrice]) -> None:
        """Add the given manual historical prices, keeping any already stored for the same
        pair and timestamp, and record each one added as a manual price change.

        If any addition causes a DB error it's skipped and an error is logged
        """
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            for entry in entries:
                try:
                    write_cursor.execute(
                        'INSERT OR IGNORE INTO price_history('
                        'from_asset, to_asset, source_type, timestamp, price'
                        ') VALUES (?, ?, ?, ?, ?)',
                        entry.serialize_for_db(),
                    )
                except rsqlite.IntegrityError as e:
                    log.error('Failed to add manual historical price %s due to %s', entry, e)
                    continue

                if write_cursor.rowcount == 1:
                    GlobalDBHandler._record_price_change(
                        write_cursor=write_cursor,
                        from_asset=entry.from_asset,
                        to_asset=entry.to_asset,
                        timestamp=entry.timestamp,
                    )

    @staticmethod
    def add_manual_latest_price(from_asset: Asset, to_asset: Asset, price: Price) -> set[Asset]:
        """
        Adds manual current price and turns previously known manual current price into a
        historical manual price.

        Returns a sets of asset from pairs involving `from_asset` to invalidate their
        cached prices.
        May raise:
        - InputError if some db constraint was hit. Probably means manual price duplication.
        """
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            demoted_prices = write_cursor.execute(
                'SELECT to_asset, timestamp FROM price_history WHERE source_type=? AND from_asset=?',  # noqa: E501
                (HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(), from_asset.identifier),
            ).fetchall()
            try:
                write_cursor.execute(
                    'UPDATE price_history SET source_type=? WHERE source_type=? AND from_asset=?',
                    (
                        HistoricalPriceOracle.MANUAL.serialize_for_db(),
                        HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(),
                        from_asset.identifier,
                    ),
                )
            except rsqlite.IntegrityError as e:
                # if we got an error, do an extra query to give more information to the user.
                # In case of an error there has to be a corresponding entry in the db.
                with GlobalDBHandler().conn.read_ctx() as cursor:
                    timestamp = cursor.execute(
                        'SELECT timestamp FROM price_history WHERE source_type=? AND from_asset=?',
                        (
                            HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(),
                            from_asset.identifier,
                        ),
                    ).fetchone()[0]
                raise InputError(
                    f'Failed to add manual current price because manual price already exists '
                    f'at {timestamp_to_date(ts=timestamp)}',
                ) from e
            for demoted_to_asset, demoted_timestamp in demoted_prices:
                GlobalDBHandler._record_price_change(
                    write_cursor=write_cursor,
                    from_asset=from_asset,
                    to_asset=Asset(demoted_to_asset),
                    timestamp=Timestamp(demoted_timestamp),
                )

            try:
                write_cursor.execute(
                    'INSERT INTO '
                    'price_history(from_asset, to_asset, source_type, timestamp, price) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (
                        from_asset.identifier,
                        to_asset.identifier,
                        HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(),
                        ts_now(),
                        str(price),
                    ),
                )
            except rsqlite.IntegrityError as e:
                # Means foreign keys failure. Should not happen since is checked by marshmallow
                raise InputError(f'Failed to add manual current price due to: {e!s}') from e

            #  invalidate the cached price for the assets that are using manual current as type and
            # and that are connected to the given asset
            write_cursor.execute(
                'SELECT from_asset, to_asset FROM price_history WHERE source_type=? AND (from_asset=? OR to_asset=?)',  # noqa: E501
                (HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(), from_asset.identifier, from_asset.identifier),  # noqa: E501
            )
            return {Asset(asset) for entry in write_cursor for asset in entry}

    @staticmethod
    def get_manual_current_price(asset: Asset) -> tuple[Asset, Price] | None:
        """The stored identifier may differ in casing from the requested asset."""
        return next(iter(GlobalDBHandler.get_manual_current_prices([asset]).values()), None)

    @staticmethod
    def get_manual_current_prices(
            assets: Sequence[Asset],
    ) -> dict[Asset, tuple[Asset, Price]]:
        """Cache hits and misses per asset. Query only missing keys via the pair index.

        Filtering by source alone would scan all historical prices on every cold lookup.
        Key returned entries by the canonical assets.identifier when present. When multiple
        MANUAL_CURRENT rows exist for an asset, pick the first by (to_asset NOCASE, timestamp)
        so single/bulk and cold/warm lookups stay consistent with the primary-key index order.
        """
        if len(assets) == 0:
            return {}

        instance = GlobalDBHandler()
        state = instance.get_change_state()
        prices: dict[Asset, tuple[Asset, Price]] = {}
        missing: dict[str, ManualPrice | None] = {}
        for asset in assets:
            key = price_asset_key(asset.identifier)
            if (
                state is None or
                (cached := instance._manual_current_prices_cache.get(key)) is None or
                cached[0] != state
            ):
                missing[key] = None
            elif (entry := cached[1]) is not None:
                prices[entry[0]] = (entry[1], entry[2])

        if len(missing) == 0:
            return prices

        selected_rows: dict[str, tuple[tuple[str, int], str, str, str]] = {}
        with instance.conn.read_ctx() as cursor:
            for chunk, placeholders in get_query_chunks(data=list(missing)):
                for from_id, to_id, raw_ts, raw_price in cursor.execute(
                    'SELECT COALESCE(a.identifier, ph.from_asset), ph.to_asset, '
                    'ph.timestamp, ph.price '
                    'FROM price_history AS ph '
                    'LEFT JOIN assets AS a ON a.identifier = ph.from_asset '
                    f'WHERE ph.source_type=? AND ph.from_asset IN ({placeholders})',
                    (HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(), *chunk),
                ):
                    key = price_asset_key(from_id)
                    row_rank = (price_asset_key(to_id), raw_ts)
                    if (prev := selected_rows.get(key)) is None or row_rank < prev[0]:
                        selected_rows[key] = (row_rank, from_id, to_id, raw_price)

        for key, (_, from_id, to_id, raw_price) in selected_rows.items():
            entry = (Asset(from_id), Asset(to_id), deserialize_price(raw_price))
            missing[key] = entry
            prices[entry[0]] = (entry[1], entry[2])

        if state is not None and state == instance.get_change_state():
            for key, entry in missing.items():
                instance._manual_current_prices_cache.add(key, (state, entry))
        return prices

    @staticmethod
    def get_all_manual_latest_prices(
            from_asset: Asset | None = None,
            to_asset: Asset | None = None,
    ) -> list[tuple[str, str, str]]:
        """Returns all the manual current prices in the price_history table"""
        query = 'SELECT from_asset, to_asset, price FROM price_history WHERE source_type=?'
        bindings = [HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db()]
        if from_asset is not None:
            query += ' AND from_asset=?'
            bindings.append(from_asset.identifier)
        if to_asset is not None:
            query += ' AND to_asset=?'
            bindings.append(to_asset.identifier)

        with GlobalDBHandler().conn.read_ctx() as read_cursor:
            read_cursor.execute(query, bindings)
            return read_cursor.fetchall()

    @staticmethod
    def delete_manual_latest_price(asset: Asset) -> set[Asset]:
        """
        Deletes manual current price from globaldb and returns the set of assets to invalidate

        May raise:
        - InputError if asset was not found in the price_history table
        """
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            # get asset pairs to invalidate their prices from cache after deletion
            write_cursor.execute(
                'SELECT from_asset, to_asset FROM price_history WHERE source_type=? AND (from_asset=? OR to_asset=?);',  # noqa: E501
                (HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(), asset.identifier, asset.identifier),  # noqa: E501
            )
            assets_to_invalidate = {Asset(asset) for entry in write_cursor for asset in entry}

            # Execute the deletion
            write_cursor.execute(
                'DELETE FROM price_history WHERE source_type=? AND from_asset=?',
                (HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(), asset.identifier),
            )
            if write_cursor.rowcount != 1:
                raise InputError(
                    f'Not found manual current price to delete for asset {asset!s}',
                )

            return assets_to_invalidate

    @staticmethod
    def get_manual_prices(
            from_asset: Asset | None,
            to_asset: Asset | None,
    ) -> list[dict[str, int | str]]:
        """Returns prices added to the database by the user for an asset"""
        querystr = (
            'SELECT from_asset, to_asset, source_type, timestamp, price FROM price_history '
            'WHERE source_type=? '
        )
        # Start by adding the manual source type to the list of params
        params = [HistoricalPriceOracle.MANUAL.serialize_for_db()]  # pylint: disable=no-member
        if from_asset is not None:
            querystr += 'AND from_asset=? '
            params.append(from_asset.identifier)
        if to_asset is not None:
            querystr += 'AND to_asset=? '
            params.append(to_asset.identifier)
        querystr += 'ORDER BY timestamp'

        with GlobalDBHandler().conn.read_ctx() as cursor:
            query = cursor.execute(querystr, tuple(params))
            return [
                {
                    'from_asset': entry[0],
                    'to_asset': entry[1],
                    'timestamp': entry[3],
                    'price': entry[4],
                }
                for entry in query
            ]

    @staticmethod
    def edit_manual_price(entry: HistoricalPrice) -> bool:
        """Edits a manually inserted historical price. Returns false if no row
        was updated and true otherwise.
        """
        querystr = (
            'UPDATE price_history SET price=? WHERE from_asset=? AND to_asset=? '
            'AND source_type=? AND timestamp=? '
        )
        entry_serialized = entry.serialize_for_db()
        # Price that is the last entry should be the first and the rest of the
        # positions are correct in the tuple
        params_update = entry_serialized[-1:] + entry_serialized[:-1]
        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                write_cursor.execute(querystr, params_update)

                if write_cursor.rowcount == 0:
                    return False

                GlobalDBHandler._record_price_change(
                    write_cursor=write_cursor,
                    from_asset=entry.from_asset,
                    to_asset=entry.to_asset,
                    timestamp=entry.timestamp,
                )
        except rsqlite.IntegrityError as e:
            log.error(
                f'Failed to edit manual historical prices from {entry.from_asset} '
                f'to {entry.to_asset} at timestamp: {entry.timestamp!s} due to {e!s}',
            )
            return False

        return True

    @staticmethod
    def delete_historical_price(
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> bool:
        """
        Deletes a historical price entry given by its primary key.
        Returns True if one row was deleted and False otherwise
        """
        querystr = (
            'DELETE FROM price_history WHERE from_asset=? AND to_asset=? '
            'AND timestamp=? AND source_type=?'
        )
        bindings = (
            from_asset.identifier,
            to_asset.identifier,
            timestamp,
            source_type.serialize_for_db(),
        )
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            write_cursor.execute(querystr, bindings)
            if write_cursor.rowcount != 1:
                log.error(
                    f'Failed to delete historical price from {from_asset} to {to_asset} '
                    f'and timestamp: {timestamp!s} for source: {source_type!s}.',
                )
                return False

            daystart_ts = timestamp_to_daystart_timestamp(timestamp)
            affected_timestamps = tuple(dict.fromkeys((timestamp, daystart_ts)))
            placeholders = ', '.join('?' * len(affected_timestamps))
            write_cursor.execute(
                'DELETE FROM historical_price_misses '
                f'WHERE from_asset=? AND timestamp IN ({placeholders})',
                (from_asset.identifier, *affected_timestamps),
            )
            GlobalDBHandler.bump_price_misses_generation((from_asset.identifier,))
            GlobalDBHandler._record_price_change(
                write_cursor=write_cursor,
                from_asset=from_asset,
                to_asset=to_asset,
                timestamp=timestamp,
            )

        return True

    @staticmethod
    def delete_historical_prices(
            from_asset: Asset,
            to_asset: Asset,
            source: HistoricalPriceOracle | None = None,
    ) -> None:
        querystr = 'DELETE FROM price_history WHERE from_asset=? AND to_asset=?'
        query_list = [from_asset.identifier, to_asset.identifier]
        if source is not None:
            querystr += ' AND source_type=?'
            query_list.append(source.serialize_for_db())

        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                write_cursor.execute(querystr, tuple(query_list))
                if source is None:
                    GlobalDBHandler._invalidate_price_misses(write_cursor, (from_asset.identifier,))  # noqa: E501
                else:
                    write_cursor.execute(
                        'DELETE FROM historical_price_misses '
                        'WHERE from_asset=? AND source_type=?',
                        (from_asset.identifier, source.serialize_for_db()),
                    )
                    GlobalDBHandler.bump_price_misses_generation((from_asset.identifier,))
        except rsqlite.IntegrityError as e:
            log.error(
                f'Failed to delete historical prices from {from_asset} to {to_asset} '
                f'and source: {source!s} due to {e!s}',
            )

    @staticmethod
    def bump_price_misses_generation(identifiers: Sequence[str] | None = None) -> None:
        """Increment the miss generation counter(s) to invalidate in-flight miss writes."""
        instance = GlobalDBHandler()
        with GlobalDBHandler._price_misses_guard_lock:
            if identifiers is None:
                instance._price_misses_global_generation += 1
            else:
                for identifier in identifiers:
                    instance._price_misses_asset_generation[identifier.lower()] += 1

    @staticmethod
    def _get_price_miss_guard(identifier: str) -> tuple[int, int]:
        """Return `(global_generation, asset_generation)` for `identifier`."""
        instance = GlobalDBHandler()
        with GlobalDBHandler._price_misses_guard_lock:
            return (
                instance._price_misses_global_generation,
                instance._price_misses_asset_generation.get(identifier.lower(), 0),
            )

    @staticmethod
    def _invalidate_price_misses(
            write_cursor: DBCursor,
            identifiers: Sequence[str] | None = None,
    ) -> None:
        """Delete cached historical price misses and bump the corresponding generation(s).

        Must be called inside `write_ctx()`.
        """
        if identifiers is None:
            write_cursor.execute('DELETE FROM historical_price_misses')
            GlobalDBHandler.bump_price_misses_generation()
            return

        if len(identifiers) == 0:
            return

        if len(identifiers) == 1:
            write_cursor.execute(
                'DELETE FROM historical_price_misses WHERE from_asset=?',
                (identifiers[0],),
            )
        else:
            for chunk, placeholders in get_query_chunks(list(identifiers)):
                write_cursor.execute(
                    f'DELETE FROM historical_price_misses WHERE from_asset IN ({placeholders})',
                    chunk,
                )
        GlobalDBHandler.bump_price_misses_generation(identifiers)

    @staticmethod
    def get_historical_price_misses(
            from_asset: Asset,
            timestamps: Sequence[Timestamp],
            min_checked_at: Timestamp | None = None,
    ) -> set[tuple[HistoricalPriceOracle, Timestamp]]:
        """Return non-expired cached `(oracle, timestamp)` misses for `from_asset`."""
        if len(timestamps) == 0:
            return set()

        unique_timestamps = tuple(dict.fromkeys(timestamps))
        placeholders = ', '.join('?' * len(unique_timestamps))
        cutoff = (
            Timestamp(ts_now() - HISTORICAL_PRICE_MISS_TTL_SECONDS)
            if min_checked_at is None else min_checked_at
        )
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return {
                (HistoricalPriceOracle.deserialize_from_db(source_type), Timestamp(ts))
                for source_type, ts in cursor.execute(
                    'SELECT source_type, timestamp FROM historical_price_misses '
                    f'WHERE from_asset=? AND timestamp IN ({placeholders}) AND checked_at >= ?',
                    (from_asset.identifier, *unique_timestamps, cutoff),
                )
            }

    @staticmethod
    def get_historical_price_misses_and_guard(
            from_asset: Asset,
            timestamps: Sequence[Timestamp],
            min_checked_at: Timestamp | None = None,
    ) -> tuple[set[tuple[HistoricalPriceOracle, Timestamp]], tuple[int, int]]:
        """Return both the non-expired cached misses for `from_asset` and the current guard."""
        guard = GlobalDBHandler._get_price_miss_guard(from_asset.identifier)
        misses = GlobalDBHandler.get_historical_price_misses(
            from_asset=from_asset,
            timestamps=timestamps,
            min_checked_at=min_checked_at,
        )
        return misses, guard

    @staticmethod
    def get_nft_images_dir() -> Path:
        """Where the images that NFTs have on chain are saved. nft_metadata has their names"""
        data_directory = GlobalDBHandler()._data_directory
        assert data_directory is not None, 'always set with the instance'
        return data_directory / IMAGESDIR_NAME / NFTIMAGESDIR_NAME

    @staticmethod
    def add_historical_price_misses(
            from_asset: Asset,
            misses: Sequence[tuple[HistoricalPriceOracle, Timestamp]],
            expected_guard: tuple[int, int] | None = None,
            checked_at: Timestamp | None = None,
    ) -> None:
        """Persist confirmed per-oracle historical price misses for `from_asset`.

        When `expected_guard` is provided, the current generation guard is checked inside the
        write transaction; if the asset mapping or miss cache was invalidated while the query
        was in flight, the stale misses are dropped instead of being written.

        Expired misses are never read again, so the same transaction also deletes them, at most
        once per HISTORICAL_PRICE_MISS_PRUNE_INTERVAL_SECONDS. Otherwise the table would keep
        every miss ever recorded, since point-in-time misses are keyed by the exact timestamp.
        """
        if len(misses) == 0:
            return

        now = ts_now() if checked_at is None else checked_at
        entries = [
            (from_asset.identifier, oracle.serialize_for_db(), ts, now, from_asset.identifier)
            for oracle, ts in misses
        ]
        try:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                if (
                    expected_guard is not None and
                    GlobalDBHandler._get_price_miss_guard(from_asset.identifier) != expected_guard
                ):
                    log.debug(
                        'Skipping stale historical price misses for %s after concurrent asset update',  # noqa: E501
                        from_asset.identifier,
                    )
                    return

                write_cursor.executemany(
                    'INSERT OR REPLACE INTO historical_price_misses('
                    'from_asset, source_type, timestamp, checked_at) '
                    'SELECT ?, ?, ?, ? WHERE EXISTS ('
                    'SELECT 1 FROM assets WHERE identifier=?'
                    ')',
                    entries,
                )
                if (
                    (current_ts := ts_now()) - (instance := GlobalDBHandler())._price_misses_last_prune_ts >=  # noqa: E501
                    HISTORICAL_PRICE_MISS_PRUNE_INTERVAL_SECONDS
                ):
                    write_cursor.execute(
                        'DELETE FROM historical_price_misses WHERE checked_at < ?',
                        (current_ts - HISTORICAL_PRICE_MISS_TTL_SECONDS,),
                    )
                    instance._price_misses_last_prune_ts = current_ts
        except rsqlite.IntegrityError as e:
            log.error(
                'Failed to add historical price misses for %s due to %s',
                from_asset.identifier,
                e,
            )

    @staticmethod
    def delete_historical_price_misses(from_asset: Asset) -> None:
        """Delete all cached historical price misses for `from_asset`."""
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            GlobalDBHandler._invalidate_price_misses(write_cursor, (from_asset.identifier,))

    @staticmethod
    def get_historical_price_range(
            from_asset: Asset,
            to_asset: Asset,
            source: HistoricalPriceOracle | None = None,
    ) -> tuple[Timestamp, Timestamp] | None:
        querystr = 'SELECT MIN(timestamp), MAX(timestamp) FROM price_history WHERE from_asset=? AND to_asset=?'  # noqa: E501
        query_list = [from_asset.identifier, to_asset.identifier]
        if source is not None:
            querystr += ' AND source_type=?'
            query_list.append(source.serialize_for_db())

        with GlobalDBHandler().conn.read_ctx() as cursor:
            query = cursor.execute(querystr, tuple(query_list))
            result = query.fetchone()
            if result is None or None in (result[0], result[1]):
                return None
            return result[0], result[1]

    @staticmethod
    def get_historical_price_data(source: HistoricalPriceOracle) -> list[dict[str, Any]]:
        """Return a list of assets and first/last ts

        Only used by the API so just returning it as List of dicts from here"""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            query = cursor.execute(
                'SELECT from_asset, to_asset, MIN(timestamp), MAX(timestamp) FROM '
                'price_history WHERE source_type=? GROUP BY from_asset, to_asset',
                (source.serialize_for_db(),),
            )
            return [
                {'from_asset': entry[0],
                 'to_asset': entry[1],
                 'from_timestamp': entry[2],
                 'to_timestamp': entry[3],
                 } for entry in query]

    @staticmethod
    def _invalidate_pool_import_checkpoints(write_cursor: DBCursor) -> None:
        """Asset resets remove imported pool metadata, so subsequent discovery must repair it."""
        write_cursor.execute(
            'DELETE FROM unique_cache WHERE key LIKE ? OR key LIKE ?',
            (f'{CacheType.BALANCER_SNAPSHOT.serialize()}%', f'{CacheType.BEETS_DISCOVERY_BLOCK.serialize()}%'),  # noqa: E501
        )

    def hard_reset_assets_list(
            self,
            user_db: DBHandler,
            force: bool = False,
    ) -> tuple[bool, str]:
        """
        Delete all custom asset entries and repopulate from the last
        builtin version
        """
        root_dir = Path(__file__).resolve().parent.parent
        builtin_database = root_dir / 'data' / GLOBALDB_NAME

        # A cursor of the write connection and not read_ctx: the ATTACH below is
        # connection-level state that the nested write_ctx must see, so it cannot
        # happen on a pooled read-only connection
        with self.conn.cursor() as read_cursor:
            # First check that the operation can be made. If the difference is not the
            # empty set the operation is dangerous and the user should be notified.
            with user_db.user_write() as user_db_cursor:
                diff_ids = self.get_user_added_assets(
                    cursor=read_cursor,
                    user_db_cursor=user_db_cursor,
                    user_db=user_db,
                    only_owned=True,
                )
                if len(diff_ids) != 0 and not force:
                    msg = 'There are assets that can not be deleted. Check logs for more details.'
                    return False, msg

            with self.packaged_db_lock:
                read_cursor.execute(f"ATTACH DATABASE '{builtin_database}' AS clean_db;")
                try:
                    # Check that versions match
                    query = read_cursor.execute("SELECT value from clean_db.settings WHERE name='version';")  # noqa: E501
                    version = query.fetchone()
                    if version is None or int(version[0]) != globaldb_get_setting_value(read_cursor, 'version', GLOBAL_DB_VERSION):  # noqa: E501
                        msg = (
                            'Failed to restore assets. Global database is not '
                            'updated to the latest version'
                        )
                        return False, msg

                    clean_db_has_hyperliquid_tokens = read_cursor.execute(
                        "SELECT COUNT(*) FROM clean_db.sqlite_master "
                        "WHERE type='table' AND name='hyperliquid_tokens'",
                    ).fetchone()[0] == 1

                    # Take the user DB transaction before the global one. Every other
                    # path holding both simultaneously (e.g. update_owned_assets_in_globaldb
                    # called inside a user_write at login) nests the global write inside
                    # the user one, so opening them global-first here could deadlock
                    # against such a thread (each waiting on the lock the other holds).
                    with user_db.conn.write_ctx(
                            commit_ts=True,
                            disable_foreign_keys=True,
                    ) as user_db_cursor:
                        user_db_cursor.execute('DELETE FROM assets')
                        with self.conn.write_ctx() as write_cursor:
                            # These rows all cascade away. Clear them in bulk to avoid scanning
                            # the remaining child rows for each asset or underlying token.
                            write_cursor.execute('DELETE FROM underlying_tokens_list')
                            write_cursor.execute('DELETE FROM common_asset_details')
                            write_cursor.execute('DELETE FROM asset_collections')
                            write_cursor.execute('DELETE FROM price_history')
                            write_cursor.execute('DELETE FROM binance_pairs')
                            write_cursor.execute('DELETE FROM assets')
                            GlobalDBHandler.bump_price_misses_generation()
                            # Copy assets
                            write_cursor.execute('INSERT INTO assets SELECT * FROM clean_db.assets;')  # noqa: E501
                            write_cursor.execute(
                                'INSERT INTO asset_flags SELECT * FROM clean_db.asset_flags',
                            )
                            write_cursor.execute('INSERT INTO evm_tokens SELECT * FROM clean_db.evm_tokens;')  # noqa: E501
                            write_cursor.execute('INSERT INTO solana_tokens SELECT * FROM clean_db.solana_tokens;')  # noqa: E501
                            if clean_db_has_hyperliquid_tokens:
                                write_cursor.execute('INSERT INTO hyperliquid_tokens SELECT * FROM clean_db.hyperliquid_tokens;')  # noqa: E501
                            write_cursor.execute('INSERT INTO underlying_tokens_list SELECT * FROM clean_db.underlying_tokens_list;')  # noqa: E501
                            write_cursor.execute('INSERT INTO common_asset_details SELECT * FROM clean_db.common_asset_details;')  # noqa: E501
                            write_cursor.execute('INSERT INTO asset_collections SELECT * FROM clean_db.asset_collections')  # noqa: E501
                            write_cursor.execute('INSERT INTO multiasset_mappings SELECT * FROM clean_db.multiasset_mappings')  # noqa: E501
                            self._invalidate_pool_import_checkpoints(write_cursor)

                            # A failed user copy must also roll back the global reset.
                            write_cursor.execute('SELECT identifier FROM assets')
                            user_db.add_asset_identifiers(
                                write_cursor=user_db_cursor,
                                asset_identifiers=[row[0] for row in write_cursor],
                            )

                    with user_db.conn.read_ctx() as cursor:
                        # Update the owned assets table
                        user_db.update_owned_assets_in_globaldb(cursor)

                except (rsqlite.Error, sqlcipher.Error) as e:  # pylint: disable=no-member
                    log.error('Failed to restore assets due to %s', e)
                    return False, 'Failed to restore assets. Read logs to get more information.'
                finally:  # on the way out always detach the DB. Make sure no transaction is active
                    # not cancellable: this cleanup must run even in a cancelled task,
                    # else clean_db stays attached on the process-lifetime connection
                    # and every later asset reset fails until restart
                    with self.conn.critical_section_and_transaction_lock(cancellable=False):
                        read_cursor.execute("DETACH DATABASE 'clean_db';")

        return True, ''

    def soft_reset_assets_list(self) -> tuple[bool, str]:
        """
        Resets assets to the state in the packaged global db. Custom assets added by the user
        won't be affected by this reset.
        """
        root_dir = Path(__file__).resolve().parent.parent
        builtin_database = root_dir / 'data' / GLOBALDB_NAME

        with self.packaged_db_lock:
            # A cursor of the write connection and not read_ctx: the ATTACH below is
            # connection-level state that the write_ctx further down must see, so it
            # cannot happen on a pooled read-only connection. Attached outside the
            # try below so that a failed ATTACH is not followed by the finally's
            # DETACH, whose 'no such database' error would mask the original one.
            try:
                with self.conn.cursor() as attach_cursor:
                    attach_cursor.execute(f"ATTACH DATABASE '{builtin_database}' AS clean_db;")
            except rsqlite.Error as e:
                log.error('Failed to attach the packaged globaldb due to %s', e)
                return False, 'Failed to restore assets. Read logs to get more information.'

            try:
                with self.conn.cursor() as read_cursor:
                    # Check that versions match
                    query = read_cursor.execute("SELECT value from clean_db.settings WHERE name='version';")  # noqa: E501
                    version = query.fetchone()
                    if version is None or int(version[0]) != globaldb_get_setting_value(read_cursor, 'version', GLOBAL_DB_VERSION):  # noqa: E501
                        msg = (
                            'Failed to restore assets. Global database is not '
                            'updated to the latest version'
                        )
                        return False, msg

                    clean_db_has_hyperliquid_tokens = read_cursor.execute(
                        "SELECT COUNT(*) FROM clean_db.sqlite_master "
                        "WHERE type='table' AND name='hyperliquid_tokens'",
                    ).fetchone()[0] == 1

                    # Get the list of ids that we will restore
                    query = read_cursor.execute('SELECT identifier from clean_db.assets;')
                    shipped_asset_ids = set(query.fetchall())
                    asset_ids = ', '.join([f"'{identifier[0]}'" for identifier in shipped_asset_ids])  # noqa: E501
                    query = read_cursor.execute('SELECT id FROM clean_db.asset_collections')
                    shipped_collection_ids = set(query.fetchall())
                    collection_ids = ', '.join([f"'{identifier[0]}'" for identifier in shipped_collection_ids])  # noqa: E501

                with self.conn.write_ctx(disable_foreign_keys=True) as write_cursor:
                    # If versions match drop tables
                    write_cursor.execute(f'DELETE FROM assets WHERE identifier IN ({asset_ids});')
                    write_cursor.execute(f'DELETE FROM evm_tokens WHERE identifier IN ({asset_ids});')  # noqa: E501
                    write_cursor.execute(f'DELETE FROM solana_tokens WHERE identifier IN ({asset_ids});')  # noqa: E501
                    write_cursor.execute(f'DELETE FROM hyperliquid_tokens WHERE identifier IN ({asset_ids});')  # noqa: E501
                    write_cursor.execute(f'DELETE FROM underlying_tokens_list WHERE parent_token_entry IN ({asset_ids});')  # noqa: E501
                    write_cursor.execute(f'DELETE FROM common_asset_details WHERE identifier IN ({asset_ids});')  # noqa: E501
                    write_cursor.execute(
                        'DELETE FROM asset_flags WHERE identifier IN (SELECT identifier FROM clean_db.assets)',  # noqa: E501
                    )
                    write_cursor.execute(f'DELETE FROM historical_price_misses WHERE from_asset IN ({asset_ids});')  # noqa: E501
                    GlobalDBHandler.bump_price_misses_generation()
                    write_cursor.execute(f'DELETE FROM asset_collections WHERE id IN ({collection_ids})')  # noqa: E501
                    write_cursor.execute(f'DELETE FROM multiasset_mappings WHERE collection_id IN ({collection_ids})')  # noqa: E501
                    # Copy assets
                    write_cursor.execute('INSERT INTO assets SELECT * FROM clean_db.assets;')
                    write_cursor.execute('INSERT INTO evm_tokens SELECT * FROM clean_db.evm_tokens;')  # noqa: E501
                    write_cursor.execute('INSERT INTO solana_tokens SELECT * FROM clean_db.solana_tokens;')  # noqa: E501
                    if clean_db_has_hyperliquid_tokens:
                        write_cursor.execute('INSERT INTO hyperliquid_tokens SELECT * FROM clean_db.hyperliquid_tokens;')  # noqa: E501
                    write_cursor.execute('INSERT INTO underlying_tokens_list SELECT * FROM clean_db.underlying_tokens_list;')  # noqa: E501
                    write_cursor.execute('INSERT INTO common_asset_details SELECT * FROM clean_db.common_asset_details;')  # noqa: E501
                    write_cursor.execute('INSERT INTO asset_flags SELECT * FROM clean_db.asset_flags')  # noqa: E501
                    write_cursor.execute('INSERT INTO asset_collections SELECT * FROM clean_db.asset_collections')  # noqa: E501
                    write_cursor.execute('INSERT INTO multiasset_mappings SELECT * FROM clean_db.multiasset_mappings')  # noqa: E501
                    self._invalidate_pool_import_checkpoints(write_cursor)
            except rsqlite.Error as e:
                log.error(f'Failed to restore assets in globaldb due to {e!s}')
                return False, 'Failed to restore assets. Read logs to get more information.'
            finally:  # on the way out always detach the DB. Make sure no transaction is active
                # critical section so the progress callback cannot abort the DETACH of
                # a cancelled task, and not cancellable so the slot acquire cannot
                # raise either: if this cleanup is skipped, clean_db stays attached on
                # the process-lifetime connection and every later asset reset fails
                # until restart
                with self.conn.critical_section_and_transaction_lock(cancellable=False), self.conn.cursor() as detach_cursor:  # noqa: E501
                    detach_cursor.execute("DETACH DATABASE 'clean_db';")

        return True, ''

    @staticmethod
    def get_user_added_assets(
            cursor: DBCursor,
            user_db_cursor: DBCursor,
            user_db: DBHandler,
            only_owned: bool = False,
    ) -> set[str]:
        """
        Create a list of the asset identifiers added by the user.

        If only_owned the assets added by the user and at some point he had are returned.
        Given cursor of the Global DB must be read only

        May raise:
        - sqlite3.Error if the user_db couldn't be correctly attached
        """
        if only_owned:
            # Update the list of owned assets only when the owned-assets subset is requested.
            # This is expensive and not needed when computing all user-added assets.
            user_db.update_owned_assets_in_globaldb(user_db_cursor)
            query = cursor.execute('SELECT asset_id from user_owned_assets;')
        else:
            query = cursor.execute('SELECT identifier from assets;')
        user_ids = {tup[0] for tup in query}

        # Get built in identifiers
        with GlobalDBHandler().packaged_db_conn().read_ctx() as packaged_cursor:
            query = packaged_cursor.execute('SELECT identifier from assets;')
            shipped_ids = {tup[0] for tup in query}

        return user_ids - shipped_ids

    @staticmethod
    def retrieve_assets_optimized(
            asset_ids: list[str],
            use_packaged_db: bool = False,
    ) -> Iterator[AssetWithNameAndType]:
        """Retrieve assets in chunks without running one query per asset."""
        for asset, _ in GlobalDBHandler._retrieve_assets_with_rows(asset_ids, use_packaged_db):
            yield asset

    @staticmethod
    def get_assets_details(identifiers: list[str]) -> list[dict[str, Any]]:
        """Return each matching asset once, including case variants across query batches."""
        rebasing_ids = GlobalDBHandler.get_asset_ids_with_flag(AssetFlag.REBASING)
        entries = {}
        for asset, row in GlobalDBHandler._retrieve_assets_with_rows(identifiers):
            entry = asset.to_dict()
            entry['is_rebasing'] = asset.identifier in rebasing_ids
            if asset.asset_type == AssetType.FIAT:
                entry['started'] = row[6]
            elif asset.asset_type in (
                AssetType.EVM_TOKEN, AssetType.SOLANA_TOKEN, AssetType.HYPERLIQUID_TOKEN,
            ):
                entry.update(name=row[4], symbol=row[5], forked=row[7])

            entries[asset.identifier] = entry

        return list(entries.values())

    @staticmethod
    def _retrieve_assets_with_rows(
            asset_ids: list[str],
            use_packaged_db: bool = False,
    ) -> Iterator[tuple[AssetWithNameAndType, tuple[Any, ...]]]:
        """Keep the original fields for API reads. The resolver substitutes missing token
        names and symbols and does not model token forks or fiat start dates.
        """
        if len(asset_ids) == 0:
            return

        unique_asset_ids = list(dict.fromkeys(asset_ids))
        chunks = get_query_chunks(unique_asset_ids, chunk_size=500)
        total_chunks = len(chunks)
        log.debug('Starting optimized assets retrieval for %s ids in %s chunks', len(unique_asset_ids), total_chunks)  # noqa: E501
        retrieval_start = perf_counter()
        connection = GlobalDBHandler().packaged_db_conn() if use_packaged_db is True else GlobalDBHandler().conn  # noqa: E501
        yielded_assets = 0
        with connection.read_ctx() as cursor:
            for chunk_index, (ids_chunk, placeholders) in enumerate(chunks, start=1):
                chunk_start = perf_counter()
                query = f"""
                SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, C.forked, C.swapped_for, C.coingecko, C.cryptocompare, B.protocol, B.chain, B.token_kind, null, null FROM assets as A JOIN evm_tokens as B
                ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND A.identifier IN ({placeholders})
                UNION ALL
                SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, C.forked, C.swapped_for, C.coingecko, C.cryptocompare, B.protocol, null, B.token_kind, null, null FROM assets as A JOIN solana_tokens as B
                ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND A.identifier IN ({placeholders})
                UNION ALL
                SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, C.forked, C.swapped_for, C.coingecko, C.cryptocompare, null, null, null, null, null FROM assets as A JOIN hyperliquid_tokens as B
                ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND A.identifier IN ({placeholders})
                UNION ALL
                SELECT A.identifier, A.type, null, null, A.name, B.symbol, B.started, B.forked, B.swapped_for, B.coingecko, B.cryptocompare, null, null, null, null, null from assets as A JOIN common_asset_details as B
                ON B.identifier = A.identifier WHERE A.type != ? AND A.type != ? AND A.type != ? AND A.type != ? AND A.identifier IN ({placeholders})
                UNION ALL
                SELECT A.identifier, A.type, null, null, A.name, null, null, null, null, null, null, null, null, null, B.notes, B.type FROM assets AS A JOIN custom_assets AS B ON B.identifier=A.identifier WHERE A.type = ? AND A.identifier IN ({placeholders})
                """  # noqa: E501
                cursor.execute(
                    query,
                    (
                        AssetType.EVM_TOKEN.serialize_for_db(),
                        *ids_chunk,
                        AssetType.SOLANA_TOKEN.serialize_for_db(),
                        *ids_chunk,
                        AssetType.HYPERLIQUID_TOKEN.serialize_for_db(),
                        *ids_chunk,
                        AssetType.EVM_TOKEN.serialize_for_db(),
                        AssetType.SOLANA_TOKEN.serialize_for_db(),
                        AssetType.HYPERLIQUID_TOKEN.serialize_for_db(),
                        AssetType.CUSTOM_ASSET.serialize_for_db(),
                        *ids_chunk,
                        AssetType.CUSTOM_ASSET.serialize_for_db(),
                        *ids_chunk,
                    ),
                )
                rows: list[tuple[Any, ...]] = []
                evm_parent_ids: list[str] = []
                for row in cursor:
                    rows.append(row)
                    if AssetType.deserialize_from_db(row[1]) == AssetType.EVM_TOKEN:
                        evm_parent_ids.append(row[0])

                if len(rows) == 0:
                    log.debug(f'Chunk {chunk_index}/{total_chunks} returned 0 rows in {perf_counter() - chunk_start:.3f}s')  # noqa: E501
                    continue

                underlying_tokens_map: dict[str, list[UnderlyingToken]] = {}
                for evm_ids_chunk, evm_placeholders in get_query_chunks(evm_parent_ids, chunk_size=500):  # noqa: E501
                    cursor.execute(
                        'SELECT U.parent_token_entry, B.address, B.token_kind, U.weight '
                        'FROM ('
                        '    SELECT identifier, parent_token_entry, weight '
                        '    FROM underlying_tokens_list '
                        '    INDEXED BY idx_underlying_tokens_parent_entry '
                        f'    WHERE parent_token_entry IN ({evm_placeholders})'
                        ') AS U '
                        'JOIN evm_tokens AS B INDEXED BY sqlite_autoindex_evm_tokens_1 '
                        'ON B.identifier = U.identifier',
                        tuple(evm_ids_chunk),
                    )
                    for parent_id, address, token_kind, weight in cursor:
                        underlying_tokens_map.setdefault(parent_id, []).append(
                            UnderlyingToken.deserialize_from_db((address, token_kind, weight)),
                        )

                for row in rows:
                    asset_type = AssetType.deserialize_from_db(row[1])
                    yielded_assets += 1
                    yield deserialize_generic_asset_from_db(
                        asset_type=asset_type,
                        asset_data=list(row),
                        underlying_tokens=underlying_tokens_map.get(row[0], ()),
                    ), row

                log.debug('Chunk %s/%s resolved %s assets in %.3fs', chunk_index, total_chunks, len(rows), perf_counter() - chunk_start)  # noqa: E501

        log.debug(f'Optimized assets retrieval completed: yielded {yielded_assets} assets in {perf_counter() - retrieval_start:.3f}s')  # noqa: E501

    @staticmethod
    def resolve_asset(
            identifier: str,
            use_packaged_db: bool = False,
    ) -> AssetWithNameAndType:
        """
        Resolve asset in only one query to the database

        If `use_packaged_db` is True, it checks the packaged global db.

        The functions called here could also potentially raise WrongAssetType
        but due to the way they are called they should not. The expected type
        is always based on what type the asset already has in DB when called
        from this function.

        May raise:
        - UnknownAsset if the asset is not found in the database
        """
        if identifier.startswith(NFT_DIRECTIVE):
            return Nft(identifier)
        query = """
        SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, null, C.swapped_for, C.coingecko, C.cryptocompare, B.protocol, B.chain, B.token_kind, null, null FROM assets as A JOIN evm_tokens as B
        ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND A.identifier = ?
        UNION ALL
        SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, null, C.swapped_for, C.coingecko, C.cryptocompare, B.protocol, null, B.token_kind, null, null FROM assets as A JOIN solana_tokens as B
        ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND A.identifier = ?
        UNION ALL
        SELECT A.identifier, A.type, B.address, B.decimals, A.name, C.symbol, C.started, C.forked, C.swapped_for, C.coingecko, C.cryptocompare, null, null, null, null, null FROM assets as A JOIN hyperliquid_tokens as B
        ON B.identifier = A.identifier JOIN common_asset_details AS C ON C.identifier = B.identifier WHERE A.type = ? AND A.identifier = ?
        UNION ALL
        SELECT A.identifier, A.type, null, null, A.name, B.symbol, B.started, B.forked, B.swapped_for, B.coingecko, B.cryptocompare, null, null, null, null, null from assets as A JOIN common_asset_details as B
        ON B.identifier = A.identifier WHERE A.type != ? AND A.type != ? AND A.type != ? AND A.type != ? AND A.identifier = ?
        UNION ALL
        SELECT A.identifier, A.type, null, null, A.name, null, null, null, null, null, null, null, null, null, B.notes, B.type FROM assets AS A JOIN custom_assets AS B ON B.identifier=A.identifier WHERE A.identifier = ?
        """  # noqa: E501
        connection = GlobalDBHandler().packaged_db_conn() if use_packaged_db is True else GlobalDBHandler().conn  # noqa: E501
        with connection.read_ctx() as cursor:
            cursor.execute(
                query,
                (
                    AssetType.EVM_TOKEN.serialize_for_db(),
                    identifier,
                    AssetType.SOLANA_TOKEN.serialize_for_db(),
                    identifier,
                    AssetType.HYPERLIQUID_TOKEN.serialize_for_db(),
                    identifier,
                    AssetType.EVM_TOKEN.serialize_for_db(),
                    AssetType.SOLANA_TOKEN.serialize_for_db(),
                    AssetType.HYPERLIQUID_TOKEN.serialize_for_db(),
                    AssetType.CUSTOM_ASSET.serialize_for_db(),
                    identifier,
                    identifier,
                ),
            )

            asset_data = cursor.fetchone()
            if asset_data is None:
                raise UnknownAsset(identifier)

            asset_type = AssetType.deserialize_from_db(asset_data[1])
            underlying_tokens: tuple[UnderlyingToken, ...] = ()
            if asset_type == AssetType.EVM_TOKEN:
                underlying_tokens = GlobalDBHandler().fetch_underlying_tokens(
                    cursor=cursor,
                    parent_token_identifier=identifier,
                )

            if (
                not use_packaged_db and asset_data[8] is not None and
                asset_data[0] not in GlobalDBHandler().get_asset_replacements()
            ):
                # A circular replacement would recursively construct CryptoAsset
                # before its own entry could be added to the resolver cache.
                asset_data = list(asset_data)
                asset_data[8] = None

            return deserialize_generic_asset_from_db(
                asset_type=asset_type,
                asset_data=asset_data,
                underlying_tokens=underlying_tokens,
            )

    def resolve_asset_from_packaged_and_store(self, identifier: str) -> AssetWithNameAndType:
        """
        Reads an asset from the packaged globaldb and adds it to the database if missing or edits
        the local version of the asset overwriting it with that of the packaged DB.

        May raise:
        - UnknownAsset
        """
        asset = self.resolve_asset(
            identifier=identifier,
            use_packaged_db=True,
        )
        # make sure that the asset is saved on the user's global db. First check if it exists
        with self.conn.read_ctx() as cursor:
            asset_count = cursor.execute(
                'SELECT COUNT(*) FROM assets WHERE identifier=?',
                (identifier,),
            ).fetchone()[0]

        if asset_count == 0:
            # the asset doesn't exist and need to be added
            self.add_asset(asset)
        elif asset.asset_type == AssetType.EVM_TOKEN:
            # in this case the asset exists and needs to be updated
            self.edit_evm_token(cast('EvmToken', asset))
        elif asset.asset_type == AssetType.SOLANA_TOKEN:
            self.edit_solana_token(cast('SolanaToken', asset))
        elif asset.asset_type == AssetType.HYPERLIQUID_TOKEN:
            self.edit_hyperliquid_token(cast('HyperliquidToken', asset))
        else:
            self.edit_user_asset(cast('CryptoAsset', asset))

        return asset

    @staticmethod
    def get_asset_type(identifier: str, use_packaged_db: bool = False) -> AssetType:
        """
        For a given identifier return the type of the asset associated to that identifier.
        If `use_packaged_db` is True, it checks the packaged global db.

        May raise:
        - UnknownAsset: if the asset is not present in the database
        """
        if identifier.startswith(NFT_DIRECTIVE):
            return AssetType.NFT

        connection = GlobalDBHandler().packaged_db_conn() if use_packaged_db is True else GlobalDBHandler().conn  # noqa: E501
        with connection.read_ctx() as cursor:
            type_in_db = cursor.execute(
                'SELECT type FROM assets WHERE identifier=?',
                (identifier,),
            ).fetchone()

        if type_in_db is None:  # should not happen
            raise UnknownAsset(identifier)

        return AssetType.deserialize_from_db(type_in_db[0])

    @staticmethod
    def asset_id_exists(identifier: str, use_packaged_db: bool = False) -> str:
        """
        For a given identifier return the normalized identifier if it exists.
        If `use_packaged_db` is True, it checks the packaged global db.

        May raise:
        - UnknownAsset: if the asset is not present in the database
        """
        if identifier.startswith(NFT_DIRECTIVE):
            return identifier

        connection = GlobalDBHandler.packaged_db_conn() if use_packaged_db is True else GlobalDBHandler().conn  # noqa: E501
        with connection.read_ctx() as cursor:
            normalized_id = cursor.execute(
                'SELECT identifier FROM assets WHERE identifier=?',
                (identifier,),
            ).fetchone()

        if normalized_id is None:  # should not happen
            raise UnknownAsset(identifier)

        return normalized_id[0]

    def get_asset_replacements(self) -> MappingProxyType[str, str]:
        """Resolve the sparse upgrade graph without recursively loading crypto assets.

        A cycle has no current version. Leave every asset leading into one under
        its own identifier so the next balance pass can retain those metrics.
        """
        state = self.get_change_state()
        if (
            state is not None and
            (cached := self._asset_replacements) is not None and
            cached[0] == state
        ):
            return cached[1]

        with self.conn.read_ctx() as cursor:
            direct = dict(cursor.execute(
                'SELECT c.identifier, a.identifier FROM common_asset_details c '
                'JOIN assets a ON a.identifier = c.swapped_for WHERE c.swapped_for IS NOT NULL',
            ))

        replacements: dict[str, str] = {}
        for source, replacement in direct.items():
            target = replacement
            seen = {source}
            while target not in seen:
                if target not in direct:
                    replacements[source] = target
                    break

                seen.add(target)
                target = direct[target]

        result = MappingProxyType(replacements)
        if state is not None and state == self.get_change_state():
            self._asset_replacements = (state, result)

        return result

    @staticmethod
    def get_collections_revision() -> str:
        """Memoize the collection and asset replacement digest until the next GlobalDB write."""
        instance = GlobalDBHandler()
        state = instance.get_change_state()
        if (
            state is not None and
            (cached := instance._collections_revision_cache) is not None and
            cached[0] == state
        ):
            return cached[1]

        digest = hashlib.blake2b(digest_size=16)
        with instance.conn.read_ctx() as cursor:
            for collection_id, asset_id in cursor.execute(
                'SELECT mm.collection_id, mm.asset '
                'FROM multiasset_mappings AS mm '
                'JOIN asset_collections AS ac ON mm.collection_id = ac.id '
                'ORDER BY mm.collection_id, mm.asset',
            ):
                digest.update(f'{collection_id}:{asset_id}\n'.encode())
        for identifier, target in sorted(instance.get_asset_replacements().items()):
            digest.update(f'upgrade:{identifier}:{target}\n'.encode())
        revision = digest.hexdigest()

        if state is not None and state == instance.get_change_state():
            instance._collections_revision_cache = (state, revision)

        return revision

    @staticmethod
    def get_collection_main_asset(identifier: str) -> str | None:
        """Return the main asset in a collection for a given asset identifier.

        TODO: There's still a need for hierarchical collections
        https://github.com/rotki/rotki/issues/8639
        """
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
               'SELECT ac.main_asset FROM asset_collections AS ac '
               'INNER JOIN multiasset_mappings AS mm ON mm.collection_id = ac.id '
               'WHERE mm.asset = ? ORDER BY mm.rowid LIMIT 1',
               (identifier,),
            )
            result = cursor.fetchone()

        return result[0] if result is not None else None

    @staticmethod
    def get_collection_main_assets(identifiers: set[str]) -> dict[str, str]:
        """Return collection main assets for identifiers in bulk."""
        if len(identifiers) == 0:
            return {}

        main_assets: dict[str, str] = {}
        with GlobalDBHandler().conn.read_ctx() as cursor:
            for chunk, placeholders in get_query_chunks(data=list(identifiers)):
                cursor.execute(
                    'SELECT mm.asset, ac.main_asset FROM asset_collections AS ac '
                    'INNER JOIN multiasset_mappings AS mm ON mm.collection_id = ac.id '
                    f'WHERE mm.asset IN ({placeholders}) AND mm.rowid = ('
                    'SELECT MIN(candidate.rowid) FROM multiasset_mappings AS candidate '
                    'WHERE candidate.asset=mm.asset)',
                    chunk,
                )
                main_assets.update(cursor)

        return main_assets

    @staticmethod
    def asset_in_collection(collection_id: int, asset_id: str) -> bool:
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT COUNT(*) FROM multiasset_mappings WHERE collection_id=? AND asset=?',
                (collection_id, asset_id),
            )
            return cursor.fetchone()[0] == 1

    @staticmethod
    def get_or_write_abi(serialized_abi: str, abi_name: str | None = None) -> int:
        """
        Finds and returns the id of the given abi.
        If the abi doesn't exist in the db, inserts it there.
        """
        # check if the abi is already present in the database
        with GlobalDBHandler().conn.read_ctx() as cursor:
            existing_abi_id = cursor.execute(
                'SELECT id FROM contract_abi WHERE value=?',
                (serialized_abi,),
            ).fetchone()

        if existing_abi_id is not None:
            return existing_abi_id[0]
        else:
            with GlobalDBHandler().conn.write_ctx() as cursor:
                cursor.execute(
                    'INSERT INTO contract_abi(name, value) VALUES(?, ?)',
                    (abi_name, serialized_abi),
                )
                return cursor.lastrowid

    @staticmethod
    def get_assets_in_same_collection(identifier: str) -> tuple[Asset, ...]:
        """
        Query the assets that belong to the collection of the queried asset. If the
        asset isn't in any collection we return a list with the asset queried.
        """
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT MM.asset FROM multiasset_mappings AS MM JOIN asset_collections AS AC '
                'ON MM.collection_id = AC.id WHERE MM.collection_id = (SELECT collection_id '
                'FROM multiasset_mappings WHERE asset=?)',
                (identifier,),
            )
            collection_assets = tuple(Asset(row[0]) for row in cursor)

        if len(collection_assets) == 0:
            return (Asset(identifier),)

        return collection_assets

    @staticmethod
    def get_location_asset_symbols(
            assets: Sequence[AssetWithOracles],
            location: LocationIdentifier,
    ) -> dict[AssetWithOracles, set[str]]:
        """Return mapping-backed symbols for assets and members of their collections.

        Both location-specific and common mappings are included. An asset's bare symbol is only
        returned when the asset or a collection member has a matching location mapping row.
        """
        unique_assets = list(dict.fromkeys(assets))
        symbols: dict[AssetWithOracles, set[str]] = {
            asset: set() for asset in unique_assets
        }
        if len(unique_assets) == 0:
            return symbols

        assets_by_identifier = {asset.identifier.lower(): asset for asset in unique_assets}
        with GlobalDBHandler().conn.read_ctx() as cursor:
            for start in range(0, len(unique_assets), 500):
                chunk = unique_assets[start:start + 500]
                values = ','.join(['(?)'] * len(chunk))
                cursor.execute(
                    f'WITH requested_assets(requested_identifier) AS (VALUES {values}), '
                    'related_assets(requested_identifier, identifier) AS ('
                    'SELECT requested_identifier, requested_identifier FROM requested_assets '
                    'UNION SELECT requested.requested_identifier, related.asset '
                    'FROM requested_assets AS requested '
                    'JOIN multiasset_mappings AS requested_mapping '
                    'ON requested_mapping.asset=requested.requested_identifier '
                    'JOIN multiasset_mappings AS related '
                    'ON related.collection_id=requested_mapping.collection_id'
                    ') SELECT DISTINCT RA.requested_identifier, LM.exchange_symbol, CAD.symbol '
                    'FROM related_assets AS RA '
                    'JOIN connector_asset_mappings AS LM ON LM.local_id=RA.identifier '
                    'JOIN common_asset_details AS CAD ON CAD.identifier=LM.local_id '
                    'WHERE LM.connector=? OR LM.connector IS NULL',
                    (
                        *(asset.identifier for asset in chunk),
                        location,
                    ),
                )
                for requested_identifier, exchange_symbol, asset_symbol in cursor:
                    symbols[assets_by_identifier[requested_identifier.lower()]].update((
                        exchange_symbol,
                        asset_symbol,
                    ))

        return symbols

    @staticmethod
    def get_assetid_from_exchange_name(exchange: LocationIdentifier | None, symbol: str, default: str) -> str:  # noqa: E501
        """Returns the asset's identifier from the ticker symbol of the given exchange according to
        connector_asset_mappings table. Use exchange=None to get the common id for all exchanges.
        If the mapping is not present returns default."""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            connector_filter, bindings = '', [symbol]
            if exchange is not None:
                connector_filter = 'connector IS ? OR'
                bindings.append(exchange)
            identifier = cursor.execute(
                f'SELECT local_id FROM connector_asset_mappings WHERE exchange_symbol=? AND ({connector_filter} connector IS NULL)',  # noqa: E501
                bindings,
            ).fetchone()

        return default if identifier is None else identifier[0]

    @staticmethod
    def get_exchange_name_from_assetid(
            exchange: LocationIdentifier,
            identifier: str,
            default: str,
    ) -> str:
        """Return an exchange symbol for an asset identifier, or ``default`` if unmapped.

        A connector-specific mapping wins over a shared mapping.
        """
        with GlobalDBHandler().conn.read_ctx() as cursor:
            result = cursor.execute(
                'SELECT exchange_symbol FROM connector_asset_mappings WHERE local_id=? AND '
                '(connector=? OR connector IS NULL) ORDER BY connector IS NULL LIMIT 1',
                (identifier, exchange),
            ).fetchone()

        return default if result is None else result[0]

    @staticmethod
    def query_asset_mappings_by_type(
            dict_keys: tuple[str, str, str],
            mapping_type: Literal['connector', 'counterparty'],
            query_columns: Literal['local_id, connector, exchange_symbol', 'local_id, counterparty, symbol'],  # noqa: E501
            filter_query: ConnectorAssetMappingsFilterQuery | CounterpartyAssetMappingsFilterQuery,
            connector_or_counterparty_reader_callback: Callable,
    ) -> tuple[list[dict[str, str | LocationIdentifier | None]], int, int]:
        """Query asset mappings based on the mapping type.

        Returns:
          - A list of mapping dictionaries.
          - The count of mappings matching the filter.
          - The total count of mappings.

        For connector mappings, keys are: 'asset', 'connector', 'connector_symbol'.
        For counterparty mappings, keys are: 'asset', 'counterparty', 'counterparty_symbol'.
        """
        with GlobalDBHandler().conn.read_ctx() as cursor:
            mappings_total = cursor.execute(
                f'SELECT COUNT(*) FROM {mapping_type}_asset_mappings',
            ).fetchone()[0]

            query, bindings = filter_query.prepare(with_pagination=False)
            mappings_count = cursor.execute(
                f'SELECT COUNT(*) FROM {mapping_type}_asset_mappings {query}', bindings,
            ).fetchone()[0]

            query, bindings = filter_query.prepare()
            cursor.execute(
                f'SELECT {query_columns} FROM {mapping_type}_asset_mappings {query}', bindings,
            )
            return [
                connector_or_counterparty_reader_callback(dict(zip(dict_keys, entry, strict=False)))  # noqa: E501
                for entry in cursor
            ], mappings_count, mappings_total

    @staticmethod
    def _execute_mapping_operation(
            entries: list[ConnectorAssetMappingUpdateEntry] | list[ConnectorAssetMappingDeleteEntry] | list[CounterpartyAssetMappingDeleteEntry] | list[CounterpartyAssetMappingUpdateEntry],  # noqa: E501
            sql_query: str,
            sql_bindings_fn: Callable,
            operation_name: Literal['add', 'update', 'delete'],
            mapping_type: Literal['connector', 'counterparty'],
            skip_errors: bool = False,
            pre_check_fn: Callable | None = None,
    ) -> None:
        """Generic function to handle asset mapping operations.

        - entries: List of mapping entries to process.
        - error_msg: Template for the error message in case of operation failure.
        - sql_bindings_fn: A function that accepts an entry and returns a tuple of values to bind into sql_query.
        - skip_errors: If True, errors during execution will be logged as debug logs instead of stopping execution.
        - pre_check_fn: Optional function to perform a pre-execution check.
        - sql_query: SQL statement to execute. This should be a parameterized query (using placeholders)
                     that works with the bindings provided by sql_bindings_fn.

        May raise:
            - InputError if operations fail and skip_errors is False
        """  # noqa: E501
        exists_str = 'already exists' if operation_name == 'add' else 'does not exist'
        with (globaldb := GlobalDBHandler()).conn.write_ctx() as write_cursor:
            for entry in entries:
                msg = f'the {mapping_type} asset mapping {entry} because it {exists_str} in the DB.'  # noqa: E501
                try:
                    if pre_check_fn is not None:
                        with globaldb.conn.read_ctx() as cursor:
                            pre_check_fn(cursor, entry)

                    write_cursor.execute(sql_query, sql_bindings_fn(entry))
                    if not (sql_query.startswith(('UPDATE', 'DELETE')) and write_cursor.rowcount != 1):  # noqa: E501
                        continue

                except rsqlite.IntegrityError as e:
                    if not skip_errors:
                        raise InputError(f'Failed to {operation_name} {msg}') from e

                if not skip_errors:
                    raise InputError(f'Failed to {operation_name} {msg}')

                log.debug(f'Skipping {operation_name} of {msg}')

    @staticmethod
    def add_connector_asset_mappings(
            entries: list[ConnectorAssetMappingUpdateEntry],
            skip_errors: bool = False,
    ) -> None:
        """Adds the given mapping entries of asset identifiers and their symbols in the given
        connector to the connector_asset_mappings table.

        May Raise (if skip_errors is False):
        - InputError if any of the pairs of connector and exchange_symbol already exist"""
        GlobalDBHandler._execute_mapping_operation(
            entries=entries,
            skip_errors=skip_errors,
            pre_check_fn=GlobalDBHandler._connector_asset_mapping_null_precheck,
            sql_bindings_fn=lambda entry: entry.serialize_for_db(),
            sql_query='INSERT INTO connector_asset_mappings(local_id, exchange_symbol, connector) VALUES(?, ?, ?)',  # noqa: E501
            operation_name='add',
            mapping_type='connector',
        )

    @staticmethod
    def _connector_asset_mapping_null_precheck(cursor: DBCursor, entry: ConnectorAssetMappingUpdateEntry) -> None:  # noqa: E501
        if (
                entry.connector is None and
                cursor.execute(
                    'SELECT COUNT(*) FROM connector_asset_mappings WHERE connector IS NULL AND local_id=? AND exchange_symbol=?',  # noqa: E501
                    entry.serialize_for_db()[:2],  # the asset and the exchange symbol.
                ).fetchone()[0] > 0
        ):
            raise rsqlite.IntegrityError('Entry already exists in the DB')

    @staticmethod
    def update_connector_asset_mappings(
            entries: list[ConnectorAssetMappingUpdateEntry],
            skip_errors: bool = False,
    ) -> None:
        """Updates the mapped asset identifiers in the connector_asset_mappings table based on
        their connector symbol.

        May Raise (if skip_errors is False):
        - InputError if any of the pairs of connector and exchange_symbol does not exist"""
        GlobalDBHandler._execute_mapping_operation(
            entries=entries,
            skip_errors=skip_errors,
            sql_bindings_fn=lambda entry: entry.serialize_for_db(),
            sql_query='UPDATE connector_asset_mappings SET local_id=? WHERE exchange_symbol=? AND connector IS ?',  # noqa: E501
            operation_name='update',
            mapping_type='connector',
        )

    @staticmethod
    def delete_connector_asset_mappings(
            entries: list[ConnectorAssetMappingDeleteEntry],
            skip_errors: bool = False,
    ) -> None:
        """Deletes the mappings of given asset identifiers in the given connector from the
        connector_asset_mappings table.

        May Raise (if skip_errors is False):
        - InputError if any of the pairs of connector and exchange_symbol does not exist"""
        GlobalDBHandler._execute_mapping_operation(
            entries=entries,
            skip_errors=skip_errors,
            sql_bindings_fn=lambda entry: entry.serialize_for_db(),
            sql_query='DELETE FROM connector_asset_mappings WHERE exchange_symbol=? AND connector IS ?',  # noqa: E501
            operation_name='delete',
            mapping_type='connector',
        )

    @staticmethod
    def add_counterparty_asset_mappings(
            entries: list[CounterpartyAssetMappingUpdateEntry],
            skip_errors: bool = False,
    ) -> None:
        """Adds the given mapping entries of asset identifiers and their symbols for the given
        counterparty to the counterparty_asset_mappings table.

        May raise (if skip_errors is False):
            - InputError if any of the pairs of counterparty and symbol already exist
        """
        GlobalDBHandler._execute_mapping_operation(
            entries=entries,
            skip_errors=skip_errors,
            sql_bindings_fn=lambda entry: entry.serialize_for_db(),
            sql_query='INSERT INTO counterparty_asset_mappings(local_id, symbol, counterparty) VALUES(?, ?, ?)',  # noqa: E501
            operation_name='add',
            mapping_type='counterparty',
        )

    @staticmethod
    def update_counterparty_asset_mappings(
            entries: list[CounterpartyAssetMappingUpdateEntry],
            skip_errors: bool = False,
    ) -> None:
        """Updates the mapped asset identifiers in the counterparty_asset_mappings table
        based on their counterparty symbol.

        May raise(if skip_errors is False):
            - InputError if any of the pairs of counterparty and symbol does not exist
        """
        GlobalDBHandler._execute_mapping_operation(
            entries=entries,
            skip_errors=skip_errors,
            sql_bindings_fn=lambda entry: entry.serialize_for_db(),
            sql_query='UPDATE counterparty_asset_mappings SET local_id=? WHERE symbol=? AND counterparty=?',  # noqa: E501
            operation_name='update',
            mapping_type='counterparty',
        )

    @staticmethod
    def delete_counterparty_asset_mappings(
            entries: list[CounterpartyAssetMappingDeleteEntry],
            skip_errors: bool = False,
    ) -> None:
        """Deletes the mappings of given asset identifiers for the given counterparty from the
        counterparty_asset_mappings table.

        May raise (if skip_errors is False):
            - InputError if any of the pairs of counterparty and symbol does not exist
        """
        GlobalDBHandler._execute_mapping_operation(
            entries=entries,
            skip_errors=skip_errors,
            sql_bindings_fn=lambda entry: entry.serialize_for_db(),
            sql_query='DELETE FROM counterparty_asset_mappings WHERE symbol=? AND counterparty=?',
            operation_name='delete',
            mapping_type='counterparty',
        )

    @staticmethod
    def get_protocol_for_asset(asset_identifier: str) -> str | None:
        """Get the protocol of the asset with the given identifier."""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return protocol[0] if (protocol := cursor.execute(
                'SELECT protocol FROM evm_tokens WHERE identifier=?;',
                (asset_identifier,),
            ).fetchone()) is not None else None
