import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Union

from eth_utils import is_checksum_address

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.api.websockets.typedefs import UserMessageEntry
from rotkehlchen.assets.asset import Asset, AssetWithOracles
from rotkehlchen.chain.accounts import BlockchainAccountData, SingleBlockchainAccountData
from rotkehlchen.chain.dogecoin.validation import is_valid_dogecoin_address
from rotkehlchen.chain.substrate.utils import is_valid_substrate_address
from rotkehlchen.db.checks import db_script_normalizer
from rotkehlchen.db.constants import KDF_ITER, SQL_VARIABLE_CHUNK_SIZE
from rotkehlchen.fval import FVal
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.types import (
    HexColorCode,
    Price,
    SupportedBlockchain,
    Timestamp,
)
from rotkehlchen.utils.misc import pairwise_longest, rgetattr, timestamp_to_date

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.balances.manual import ManuallyTrackedBalance
    from rotkehlchen.chain.bitcoin.xpub import XpubData
    from rotkehlchen.db.drivers.sqlite import DBConnection, DBCursor

TAG_REFERENCE_ENTRY_TYPE = Union[
    'ManuallyTrackedBalance',
    BlockchainAccountData,
    'XpubData',
    'SingleBlockchainAccountData',
]


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBAssetBalance:
    category: BalanceType
    time: Timestamp
    asset: Asset
    amount: FVal
    usd_value: FVal

    def serialize(
            self,
            currency_and_price: tuple[AssetWithOracles, Price] | None = None,
            display_date_in_localtime: bool = True,
    ) -> dict[str, str | int]:
        """Serializes a `DBAssetBalance` to dict.
        It accepts an `export_data` tuple of the user's local currency and the value of the
        currency in USD e.g (EUR, 1.01). If provided, the data is serialized for human consumption.
        """
        if currency_and_price:
            return {
                'timestamp': timestamp_to_date(
                    ts=self.time,
                    formatstr='%Y-%m-%d %H:%M:%S',
                    treat_as_local=display_date_in_localtime,
                ),
                'category': self.category.serialize(),
                'asset': str(self.asset),
                'asset_symbol': self.asset.symbol_or_name(),
                'amount': str(self.amount),
                f'{currency_and_price[0].symbol.lower()}_value': str(self.usd_value * currency_and_price[1]),  # noqa: E501
            }
        return {
            'timestamp': int(self.time),
            'category': self.category.serialize(),
            'asset_identifier': str(self.asset.identifier),
            'amount': str(self.amount),
            'usd_value': str(self.usd_value),
        }

    def serialize_for_db(self) -> tuple[str, int, str, str, str]:
        """Serializes a `DBAssetBalance` to be written into the DB.
        (category, time, currency, amount, usd_value)
        """
        return (
            self.category.serialize_for_db(),
            self.time,
            self.asset.identifier,
            str(self.amount),
            str(self.usd_value),
        )

    @classmethod
    def deserialize_from_db(cls, entry: tuple[str, int, str, str, str]) -> DBAssetBalance:
        """Takes a timed balance from the DB and turns it into a `DBAssetBalance` object.
        May raise:
        - DeserializationError if the category from the db is invalid.
        - UnknownAsset if the asset identifier is malformed.
        """
        return cls(
            category=BalanceType.deserialize_from_db(entry[0]),
            time=Timestamp(entry[1]),
            asset=Asset(entry[2]).check_existence(),
            amount=FVal(entry[3]),
            usd_value=FVal(entry[4]),
        )


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class SingleDBAssetBalance:
    category: BalanceType
    time: Timestamp
    amount: FVal
    usd_value: FVal


class LocationData(NamedTuple):
    time: Timestamp
    location: LocationIdentifier
    usd_value: str

    def serialize(
            self,
            currency_and_price: tuple[AssetWithOracles, Price] | None = None,
            display_date_in_localtime: bool = True,
    ) -> dict[str, str | int]:
        if currency_and_price:
            return {
                'timestamp': timestamp_to_date(
                    ts=self.time,
                    formatstr='%Y-%m-%d %H:%M:%S',
                    treat_as_local=display_date_in_localtime,
                ),
                'location': self.location,
                f'{currency_and_price[0].symbol.lower()}_value': str(FVal(self.usd_value) * currency_and_price[1]),   # noqa: E501
            }
        return {
            'timestamp': int(self.time),
            'location': self.location,
            'usd_value': self.usd_value,
        }


class Tag(NamedTuple):
    name: str
    description: str | None
    background_color: HexColorCode
    foreground_color: HexColorCode

    def serialize(self) -> dict[str, str]:
        return self._asdict()  # pylint: disable=no-member


def str_to_bool(s: str) -> bool:
    return s == 'True'


def form_query_to_filter_timestamps(
        query: str,
        timestamp_attribute: str,
        from_ts: Timestamp | None,
        to_ts: Timestamp | None,
) -> tuple[str, tuple | (tuple[Timestamp] | tuple[Timestamp, Timestamp])]:
    """Formulates the query string and its bindings to filter for timestamps"""
    got_from_ts = from_ts is not None
    got_to_ts = to_ts is not None
    if got_from_ts or got_to_ts:
        query += ' WHERE ' if 'WHERE' not in query else 'AND '

    filters = []
    bindings = []
    if got_from_ts:
        filters.append(f'{timestamp_attribute} >= ?')
        bindings.append(from_ts)
    if got_to_ts:
        filters.append(f'{timestamp_attribute} <= ?')
        bindings.append(to_ts)

    query += ' AND '.join(filters)
    query += f' ORDER BY {timestamp_attribute} ASC;'

    return query, tuple(bindings)


def deserialize_tags_from_db(val: str | None) -> list[str] | None:
    """Read tags from the DB and turn it into a List of tags"""
    if val is None:
        tags = None
    else:
        tags = val.split(',')
        if len(tags) == 1 and tags[0] == '':
            tags = None

    return tags


def _get_tag_reference(
        entry: TAG_REFERENCE_ENTRY_TYPE,
        object_reference_keys: list[
            Literal['identifier', 'chain', 'address', 'xpub.xpub', 'derivation_path'],
        ],
) -> str:
    reference = ''
    for key in object_reference_keys:
        value = rgetattr(entry, key)
        if value is not None:  # value.value is for SupportedBlockchain
            reference += str(value) if key != 'chain' else value.value
    return reference


def _prepare_tag_mappings(
        entry: TAG_REFERENCE_ENTRY_TYPE,
        object_reference_keys: list[
            Literal['identifier', 'chain', 'address', 'xpub.xpub', 'derivation_path'],
        ],
) -> list[tuple[str, str]]:
    """Common function to prepare tag mappings. Caller has to make sure entry.tags is not None"""
    mapping_tuples = []
    reference = _get_tag_reference(entry, object_reference_keys)
    mapping_tuples.extend([(reference, tag) for tag in entry.tags])  # type: ignore[union-attr]
    return mapping_tuples


def insert_tag_mappings(
        write_cursor: DBCursor,
        data: list[ManuallyTrackedBalance] | (list[BlockchainAccountData] | list[XpubData] | list[SingleBlockchainAccountData]),  # noqa: E501
        object_reference_keys: list[
            Literal['identifier', 'chain', 'address', 'xpub.xpub', 'derivation_path'],
        ],
) -> None:
    """
    Inserts the tag mappings from a list of potential data entries. If multiple keys are given
    then the concatenation of their values is what goes in as the object reference.
    """
    mapping_tuples = []
    for entry in data:
        if entry.tags is not None:
            mapping_tuples.extend(_prepare_tag_mappings(entry, object_reference_keys))

    write_cursor.executemany(
        'INSERT OR IGNORE INTO tag_mappings(object_reference, tag_name) VALUES (?, ?)', mapping_tuples,  # noqa: E501
    )


def replace_tag_mappings(
        write_cursor: DBCursor,
        data: list[ManuallyTrackedBalance] | (list[BlockchainAccountData] | list[XpubData] | list[SingleBlockchainAccountData]),  # noqa: E501
        object_reference_keys: list[
            Literal['identifier', 'chain', 'address', 'xpub.xpub', 'derivation_path'],
        ],
) -> None:
    """Just like insert_tag_mappings but first deletes all existing mappings"""
    insert_tuples = []
    delete_tuples = []
    for entry in data:
        # Always delete current tags even if there are no new tags.
        delete_tuples.append((_get_tag_reference(entry, object_reference_keys),))
        if entry.tags is not None:
            insert_tuples.extend(_prepare_tag_mappings(entry, object_reference_keys))

    write_cursor.executemany(
        'DELETE FROM tag_mappings WHERE object_reference = ?;', delete_tuples,
    )
    write_cursor.executemany(
        'INSERT OR IGNORE INTO tag_mappings(object_reference, tag_name) VALUES (?, ?)', insert_tuples,  # noqa: E501
    )


def is_valid_db_blockchain_account(
        blockchain: SupportedBlockchain,
        account: str,
) -> bool:
    """Validates a blockchain address already stored in DB."""
    if blockchain in (
        SupportedBlockchain.BITCOIN,
        SupportedBlockchain.BITCOIN_CASH,
        SupportedBlockchain.SOLANA,
    ):
        return True

    if blockchain.is_evm_or_evmlike():
        return is_checksum_address(account)

    if blockchain.is_substrate():  # mypy does not understand the type narrowing here
        return is_valid_substrate_address(blockchain, account)  # type: ignore[arg-type]

    if blockchain == SupportedBlockchain.DOGECOIN:
        return is_valid_dogecoin_address(account)

    raise AssertionError(f'Should not store blockchain: {blockchain} addresses in the DB')


def _append_or_combine(balances: list[SingleDBAssetBalance], entry: SingleDBAssetBalance) -> list[SingleDBAssetBalance]:  # noqa: E501
    """Append entry to balances or combine with last if timestamp is the same"""
    if len(balances) == 0 or balances[-1].time != entry.time:
        balances.append(entry)
    else:
        balances[-1].amount += entry.amount
        balances[-1].usd_value += entry.usd_value

    return balances


def combine_asset_balances(balances: list[SingleDBAssetBalance]) -> list[SingleDBAssetBalance]:
    """Returns a list with all balances of the same timestamp combined"""
    new_balances: list[SingleDBAssetBalance] = []
    for balance, next_balance in pairwise_longest(balances):
        if next_balance is None:
            new_balances = _append_or_combine(new_balances, balance)
            break

        if balance.time != next_balance.time:
            new_balances = _append_or_combine(new_balances, balance)
            new_balances.append(next_balance)
        else:
            balance.amount += next_balance.amount
            balance.usd_value += next_balance.usd_value
            new_balances = _append_or_combine(new_balances, balance)

    return new_balances


def table_exists(cursor: DBCursor, name: str, schema: str | None = None) -> bool:
    exists: bool = cursor.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone()[0] == 1
    if exists and schema is not None:
        cursor.execute("SELECT sql from sqlite_master WHERE type='table' AND name=?", (name,))
        returned_schema = cursor.fetchone()[0].lower()
        returned_properties = re.findall(
            pattern=r'createtable.*?\((.+)\)',
            string=db_script_normalizer(returned_schema),
        )[0]
        given_properties = re.findall(
            pattern=r'createtable.*?\((.+)\)',
            string=db_script_normalizer(schema.lower()),
        )[0]
        return returned_properties == given_properties
    return exists


DBTupleType = Literal[
    'margin_position',
    'evm_transaction',
    'evm_internal_transaction',
    'zksynclite_transaction',
    'evm_transactions_authorization',
    'solana_transaction',
    'solana_account_key',
    'solana_instruction',
    'solana_instruction_account',
]
# Every solana part is a piece of a stored transaction, so they share its group
TUPLE_TYPE_ENTRIES: Final[dict[DBTupleType, UserMessageEntry]] = {
    'margin_position': UserMessageEntry.MARGIN_POSITION,
    'evm_transaction': UserMessageEntry.TRANSACTION,
    'evm_internal_transaction': UserMessageEntry.TRANSACTION,
    'zksynclite_transaction': UserMessageEntry.TRANSACTION,
    'evm_transactions_authorization': UserMessageEntry.TRANSACTION,
    'solana_transaction': UserMessageEntry.TRANSACTION,
    'solana_account_key': UserMessageEntry.TRANSACTION,
    'solana_instruction': UserMessageEntry.TRANSACTION,
    'solana_instruction_account': UserMessageEntry.TRANSACTION,
}


def db_tuple_to_str(
        data: tuple[Any, ...],
        tuple_type: DBTupleType,
) -> str:
    """Turns a tuple DB entry for evm_transaction, etc into a user readable string

    This is only intended for error messages.
    """
    if tuple_type == 'margin_position':
        return (
            f'Margin position with id {data[0]} in {LocationIdentifier(data[1])} '
            f'for {data[5]} closed at timestamp {data[3]}'
        )
    if tuple_type == 'zksynclite_transaction':
        return f'ZKSyncLite transaction with hash "{data[0].hex()}"'

    if tuple_type == 'solana_transaction':
        return f'Solana transaction with signature {data[4].hex()[:16]}...'
    if tuple_type == 'solana_instruction':
        return f'Solana instruction with execution_index {data[1]} in transaction {data[0]}'
    if tuple_type == 'solana_account_key':
        return f'Solana account key at index {data[1]} for transaction {data[0]}'
    if tuple_type == 'solana_instruction_account':
        return f'Solana instruction account at order {data[2]} for instruction {data[1]}'

    # else can only be evm transaction
    assert tuple_type == 'evm_transaction', 'only DBTupleType possible here is evm_transaction'
    return f'EVM transaction with hash 0x{data[0].hex()} and chain id {data[1]}'


def protect_password_sqlcipher(password: str) -> str:
    """A single quote in the password would close the string. To escape it double it

    source: https://stackoverflow.com/a/603579/110395
"""
    return password.replace(r"'", r"''")


def update_table_schema(
        write_cursor: DBCursor,
        table_name: str,
        schema: str,
        insert_columns: str | None = None,
        insert_order: str = '',
        insert_where: str | None = None,
        allow_pk_renumber: bool = False,
) -> bool:
    """Update the schema of a given table. Need to provide:
    1. The name
    2. The schema
    3. The insert_columns of the old table that are to be inserted to the new one. If missing * is used
    4. Optionally an order of insertion parentheses in case not all are added or names changed.
    5. Optionally a WHERE statement for the insertion
    6. Optionally allow_pk_renumber to permit dropping an existing INTEGER PRIMARY KEY from
       insert_columns. This silently reassigns rowids and breaks any external references to the
       old id (e.g. tag_mappings.object_reference), so it is rejected by default. Only set it
       when the renumbering is intentional and nothing references the id.

    Also is made error-proof to simply create the table if the old one for some
    reason did not exist.

    Returns True if the table existed and insertions were made and False otherwise

    May raise:
    - ValueError if insert_columns drops an existing INTEGER PRIMARY KEY without allow_pk_renumber
    """  # noqa: E501
    indexes = write_cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
        (table_name,),
    ).fetchall()  # fetch existing indexes. `sql IS NOT NULL` excludes auto-created PK indexes
    new_table_name = f'{table_name}_new' if table_exists(write_cursor, table_name) else table_name
    select_insert_columns = '*' if insert_columns is None else insert_columns
    write_cursor.execute(f'CREATE TABLE IF NOT EXISTS {new_table_name} ({schema});')
    if new_table_name != table_name:
        # Guard against silently renumbering an INTEGER PRIMARY KEY (rowid alias). If the new
        # schema declares one and the old table already has that column but it is omitted from an
        # explicit insert_columns, sqlite reassigns fresh rowids and any external reference to
        # the old id (e.g. tag_mappings.object_reference) is orphaned. See the
        # manually_tracked_balances regression fixed in the v51->v52 upgrade.
        if (
            insert_columns is not None and
            allow_pk_renumber is False and
            (pk_match := re.search(r'(\w+)\s+INTEGER\b[^,]*\bPRIMARY\s+KEY\b', schema, re.IGNORECASE)) is not None  # noqa: E501
        ):
            pk_column = pk_match.group(1).lower()
            old_columns = {row[1].lower() for row in write_cursor.execute(f'PRAGMA table_info({table_name})')}  # noqa: E501
            insert_column_set = {column.strip().strip('"').lower() for column in insert_columns.split(',')}  # noqa: E501
            if pk_column in old_columns and pk_column not in insert_column_set:
                raise ValueError(
                    f"update_table_schema for '{table_name}' would renumber the INTEGER PRIMARY "
                    f"KEY '{pk_column}' because it is not part of insert_columns. This silently "
                    f'breaks external references to that id (e.g. tag_mappings). Include '
                    f"'{pk_column}' in insert_columns, or pass allow_pk_renumber=True if the "
                    f'renumbering is intentional and nothing references the id.',
                )

        insert_where = f' WHERE {insert_where}' if insert_where else ''
        write_cursor.execute(f'INSERT OR IGNORE INTO {new_table_name}{insert_order} SELECT {select_insert_columns} FROM {table_name}{insert_where}')  # noqa: E501
        write_cursor.execute(f'DROP TABLE {table_name}')
        write_cursor.execute(f'ALTER TABLE {new_table_name} RENAME TO {table_name}')
        for index_sql in indexes:
            write_cursor.execute(index_sql[0].replace('INSERT', 'INSERT OR IGNORE'))
        return True

    return False


def get_query_chunks[T](
        data: Sequence[T],
        chunk_size: int = SQL_VARIABLE_CHUNK_SIZE,
) -> list[tuple[Sequence[T], str]]:
    """Chunk data to be included in a query as placeholder variables.
    Returns a list of tuples containing the bindings and string of placeholders for each chunk.
    """
    assert chunk_size > 0, f'chunk_size should be > 0. Got {chunk_size}'

    return [
        ((chunk := data[i:i + chunk_size]), ','.join(['?'] * len(chunk)))
        for i in range(0, len(data), chunk_size)
    ]


def unlock_database(
        db_connection: DBConnection,
        password: str,
        sqlcipher_version: int,
        apply_optimizations: bool = True,
) -> None:
    """Unlock an SQLCipher encrypted database connection.

    Applies the decryption key and sets up standard pragmas for rotkehlchen databases.
    This includes foreign keys, cache optimization, and WAL mode.

    If `apply_optimizations` is True, also sets cache size, enables WAL mode,
    and sets `synchronous=NORMAL` when WAL mode is active.

    Note: Remember to close the connection in case of failures/exceptions.

    May raise:
    - sqlcipher.DatabaseError if the password is incorrect or database is corrupted
    """
    script = f"PRAGMA key='{protect_password_sqlcipher(password)}';"
    if sqlcipher_version == 3:
        script += f'PRAGMA kdf_iter={KDF_ITER};'

    with db_connection.write_ctx() as write_cursor:
        write_cursor.executescript(script)
        # the following will fail with DatabaseError in case of wrong password.
        # If this goes away at any point it needs to be replaced by something
        # that checks the password is correct at this same point in the code
        write_cursor.execute('PRAGMA schema_version')
        write_cursor.execute('PRAGMA foreign_keys=ON')
        if apply_optimizations:
            # Optimizations for the combined trades view
            write_cursor.execute('PRAGMA cache_size = -32768')
            # switch to WAL mode: https://www.sqlite.org/wal.html
            journal_mode = write_cursor.execute('PRAGMA journal_mode=WAL;').fetchone()
            if journal_mode is not None and journal_mode[0].lower() == 'wal':
                # In WAL mode, synchronous=NORMAL is safe against corruption and avoids
                # fsync on every commit (syncing on WAL checkpoints instead).
                write_cursor.execute('PRAGMA synchronous = NORMAL')
