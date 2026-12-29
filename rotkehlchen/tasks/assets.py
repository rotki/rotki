import logging
from collections import defaultdict
from itertools import groupby
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from rotkehlchen.api.websockets.typedefs import UserMessageEntry, WSMessageType
from rotkehlchen.assets.asset import Asset, EvmToken, UnderlyingToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.spam_assets import is_spam_contract
from rotkehlchen.assets.types import AssetFlag
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    check_if_spam_token,
    get_or_create_evm_token,
    mark_token_without_decimals,
    name_for_answered_token,
)
from rotkehlchen.chain.base.modules.aave.v3.constants import (
    AAVE_V3_DATA_PROVIDER as AAVE_V3_DATA_PROVIDER_BASE,
)
from rotkehlchen.chain.ethereum.modules.aave.v3.constants import (
    AAVE_V3_DATA_PROVIDER as AAVE_V3_DATA_PROVIDER_ETH,
    AAVE_V3_DATA_PROVIDER_OLD as AAVE_V3_DATA_PROVIDER_ETH_OLD,
    ETHERFI_AAVE_V3_DATA_PROVIDER as ETHERFI_AAVE_V3_DATA_PROVIDER_ETH,
    LIDO_AAVE_V3_DATA_PROVIDER as LIDO_AAVE_V3_DATA_PROVIDER_ETH,
)
from rotkehlchen.chain.ethereum.modules.spark.constants import (
    SPARK_DATA_PROVIDER as SPARK_DATA_PROVIDER_ETH,
)
from rotkehlchen.chain.ethereum.utils import MULTICALL_CHUNKS
from rotkehlchen.chain.evm.constants import EVM_ADDRESS_REGEX, ZERO_ADDRESS
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.aave.v3.constants import (
    AAVE_V3_DATA_PROVIDER as AAVE_V3_DATA_PROVIDER_EVM,
)
from rotkehlchen.chain.evm.decoding.aave.v3.interest import variable_debt_flag
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.chain.evm.tokens import query_erc1155_balances, query_owned_erc721_tokens
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.gnosis.modules.aave.v3.constants import (
    AAVE_V3_DATA_PROVIDER as AAVE_V3_DATA_PROVIDER_GNO,
)
from rotkehlchen.chain.gnosis.modules.monerium.constants import (
    GNOSIS_MONERIUM_LEGACY_ADDRESSES,
    V1_TO_V2_MONERIUM_MAPPINGS as GNOSIS_MONERIUM_MAPPINGS,
)
from rotkehlchen.chain.gnosis.modules.spark.constants import (
    SPARK_DATA_PROVIDER as SPARK_DATA_PROVIDER_GNOSIS,
)
from rotkehlchen.chain.polygon_pos.modules.monerium.constants import (
    POLYGON_MONERIUM_LEGACY_ADDRESSES,
    V1_TO_V2_MONERIUM_MAPPINGS as POLYGON_MONERIUM_MAPPINGS,
)
from rotkehlchen.chain.scroll.modules.aave.v3.constants import (
    AAVE_V3_DATA_PROVIDER as AAVE_V3_DATA_PROVIDER_SCRL,
)
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.constants import (
    CHAIN_EVENT_FIELDS,
    HISTORY_BASE_ENTRY_FIELDS,
    HISTORY_MAPPING_KEY_STATE,
    HistoryMappingState,
)
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EVENTS_WITH_COUNTERPARTY_JOIN
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import (
    NotERC20Conformant,
    NotERC721Conformant,
    RemoteError,
    TokenQueryFailed,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.globaldb.cache import (
    globaldb_general_cache_exists,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.auto_notes import TRANSFER_VERBS
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.chains import (
    EVM_LOCATIONS,
    location_to_chain,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import (
    CHAINID_TO_SUPPORTED_BLOCKCHAIN,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    SPAM_PROTOCOL,
    SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
    CacheType,
    ChainID,
    SupportedBlockchain,
    TokenKind,
)
from rotkehlchen.user_messages import LocalDbProblem
from rotkehlchen.utils.misc import get_chunks, ts_now, ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from threading import Semaphore

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.externalapis.coingecko import Coingecko
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash


# Positional flags for PoolDataProvider.getReserveTokensAddresses: aToken, stableDebt, variableDebt
LENDING_RESERVE_TOKEN_FLAGS: Final = (
    AssetFlag.ACCRUING_INTEREST_SUPPLY,
    AssetFlag.UNSUPPORTED_INTEREST,
    AssetFlag.ACCRUING_INTEREST_DEBT,
)


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

SYMBOL_AND_NAME_ASSETS_QUERY = (
    'SELECT C.symbol, A.name, A.identifier, B.chain, B.token_kind, B.address '
    'FROM evm_tokens as B LEFT JOIN common_asset_details AS C ON C.identifier = B.identifier '
    'JOIN assets as A on A.identifier=B.identifier WHERE B.PROTOCOL IS NOT ? ORDER BY C.symbol'
)
# tokens of each chain the token details retry goes through per run
TOKEN_DETAILS_RETRY_BATCH_SIZE: Final = 50
TOKEN_DETAILS_RETRY_CHUNK_SIZE: Final = 25
# single token queries that can fail in a row before the nodes are considered down
TOKEN_DETAILS_RETRY_MAX_FAILED_QUERIES: Final = 3
TOKEN_DETAILS_QUERY: Final = (
    'SELECT A.name, C.symbol, B.decimals FROM assets AS A JOIN evm_tokens AS B '
    'ON A.identifier=B.identifier LEFT JOIN common_asset_details AS C '
    'ON C.identifier=A.identifier WHERE A.identifier=?'
)
MULTISEND_SPAM_THRESHOLD = 50
KNOWN_FALSE_POSITIVES: Final = (
    {
    'eip155:1/erc20:0xA0b73E1Ff0B80914AB6fe0444E65848C4C34450b',  # crypto.com CRO token
    'eip155:1/erc20:0xB63B606Ac810a52cCa15e44bB630fd42D8d1d83d',  # crypto.com
    } |
    set(GNOSIS_MONERIUM_MAPPINGS.keys()) |
    set(GNOSIS_MONERIUM_MAPPINGS.values()) |
    set(POLYGON_MONERIUM_MAPPINGS.keys()) |
    set(POLYGON_MONERIUM_MAPPINGS.values())
)


def _add_spam_asset(
        detected_spam_assets: list[str],
        globaldb: GlobalDBHandler,
        user_db: DBHandler,
        user_db_cursor: DBCursor,
) -> int:
    """Updates the protocol to SPAM_PROTOCOL for the list of assets
    provided and also ignores it, returning the number of deleted data issues.
    """
    with globaldb.conn.write_ctx() as write_cursor:
        query = 'UPDATE evm_tokens SET protocol=? WHERE identifier=?'
        write_cursor.executemany(
            query,
            [(SPAM_PROTOCOL, identifier) for identifier in detected_spam_assets],
        )

    return user_db.ignore_multiple_assets(
        write_cursor=user_db_cursor,
        assets=detected_spam_assets,
    )


def _user_trusts_erc1155_contract(
        user_db: DBHandler,
        address: ChecksumEvmAddress,
        chain_id: ChainID,
) -> bool:
    """Check if the user marked a token of the contract as not being spam, or has used the
    contract in an own transaction. The decoder does not hide its tokens by name then, so they
    should not be hidden later either."""
    if is_spam_contract(address=address, chain_id=chain_id, token_kind=TokenKind.ERC1155) is False:
        return True

    if chain_id not in CHAINID_TO_SUPPORTED_BLOCKCHAIN:
        return False  # users can add tokens of any chain, but these have no transactions

    with user_db.conn.read_ctx() as cursor:
        return DBEvmTx(user_db).user_sent_transaction_with_logs_of(
            cursor=cursor,
            address=address,
            chain_id=chain_id,  # type: ignore[arg-type]  # checked above
        )


def autodetect_spam_assets_in_db(user_db: DBHandler) -> None:
    """
    Autodetect spam tokens already in the globaldb and ignore them.
    If any token gets detected a ws message will be sent to refresh balances for the chain
    where it was detected.
    """
    globaldb = GlobalDBHandler()
    detected_spam_assets = []
    chains_to_refresh: set[ChainID] = set()

    # Check if any tokens in the global DB not marked as spam are actually matching
    # the spam patterns
    with globaldb.conn.read_ctx() as cursor:
        cursor.execute(SYMBOL_AND_NAME_ASSETS_QUERY, (SPAM_PROTOCOL,))
        for symbol, name, identifier, chain_id, token_kind, address in cursor:
            if identifier in KNOWN_FALSE_POSITIVES:
                continue

            if check_if_spam_token(symbol=symbol, name=name) is False:
                continue

            # check if the asset is whitelisted and skip if it is
            with GlobalDBHandler().conn.read_ctx() as globaldb_cursor:
                if globaldb_general_cache_exists(
                    cursor=globaldb_cursor,
                    key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
                    value=identifier,
                ):
                    continue

            deserialized_chain_id = ChainID.deserialize_from_db(chain_id)
            if (
                token_kind == TokenKind.ERC1155.serialize_for_db() and
                _user_trusts_erc1155_contract(
                    user_db=user_db,
                    address=address,
                    chain_id=deserialized_chain_id,
                )
            ):
                continue

            detected_spam_assets.append(identifier)
            chains_to_refresh.add(deserialized_chain_id)
            log.debug(f'Detected spam token {identifier} at chain {deserialized_chain_id}')

    if len(detected_spam_assets) == 0:
        with user_db.conn.write_ctx() as write_cursor:
            write_cursor.execute(  # remember last time spam detection ran
                'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                (DBCacheStatic.LAST_SPAM_ASSETS_DETECT_KEY.value, str(ts_now())),
            )
        return

    # update the user list of ignored assets
    with user_db.conn.write_ctx() as write_cursor:
        deleted_issues = _add_spam_asset(
            detected_spam_assets=detected_spam_assets,
            globaldb=globaldb,
            user_db=user_db,
            user_db_cursor=write_cursor,
        )
        write_cursor.execute(  # remember last time spam detection ran
            'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
            (DBCacheStatic.LAST_SPAM_ASSETS_DETECT_KEY.value, str(ts_now())),
        )

    if deleted_issues > 0:
        user_db.msg_aggregator.add_message(
            message_type=WSMessageType.DATA_ISSUES_REMOVED,
            data={'assets': detected_spam_assets},
        )

    for chain in chains_to_refresh:
        if chain not in CHAINID_TO_SUPPORTED_BLOCKCHAIN:
            continue

        user_db.msg_aggregator.add_message(
            message_type=WSMessageType.REFRESH_BALANCES,
            data={
                'type': 'blockchain_balances',
                'blockchain': chain.to_blockchain().serialize(),
            },
        )


def update_owned_assets(user_db: DBHandler) -> None:
    """Wrapper to be used in async task to update owned assets"""
    with user_db.conn.read_ctx() as cursor:
        user_db.update_owned_assets_in_globaldb(cursor=cursor)

    with user_db.conn.write_ctx() as write_cursor:
        write_cursor.execute(  # remember last task ran
            'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
            (DBCacheStatic.LAST_OWNED_ASSETS_UPDATE.value, str(ts_now())),
        )


def _find_missing_tokens(
        token_to_underlying: dict[ChecksumEvmAddress, ChecksumEvmAddress],
        chain_id: ChainID,
) -> tuple[ChecksumEvmAddress, ...]:
    """Check if aave tokens are stored in the globaldb.
    We consider a token as stored when it has the aave v3 protocol set. This means that
    it was not added by decoders but by the logic of update_aave_v3_underlying_assets.

    Returns all tokens that are not stored in the global db with the correct protocol set.
    """
    with GlobalDBHandler().conn.read_ctx() as cursor:
        cursor.execute(
            'SELECT address, protocol FROM evm_tokens '
            f"WHERE address IN ({','.join('?' * len(token_to_underlying))}) "
            'AND chain=?',
            tuple(token_to_underlying.keys()) + (chain_id.serialize_for_db(),),
        )

        missing_tokens = set(token_to_underlying.keys())
        for row in cursor:
            if row[1] == CPT_AAVE_V3:
                missing_tokens.remove(row[0])

    return tuple(missing_tokens)


def _batch_query_properties(
        node_inquirer: EvmNodeInquirer,
        addresses: tuple[ChecksumEvmAddress, ...],
) -> dict[ChecksumEvmAddress, tuple[str, str, int]]:
    """Query details for the provided addresses.
    It queries each property for all the tokens in a multicall.

    May raise:
    - RemoteError
    """
    contract = EvmContract(
        address=ZERO_ADDRESS,  # not important for the usage here
        abi=node_inquirer.contracts.erc20_abi,
        deployed_block=0,
    )
    enc_name = contract.encode(method_name='name')
    enc_symbol = contract.encode(method_name='symbol')
    enc_decimals = contract.encode(method_name='decimals')
    values = []

    for method_name, encoded in zip(
        ('name', 'symbol', 'decimals'),
        (enc_name, enc_symbol, enc_decimals),
        strict=False,
    ):
        calls = [(address, encoded) for address in addresses]
        values.append([
            contract.decode(x, method_name)[0]
            for x in node_inquirer.multicall(calls)
        ])

    return {
        address: (values[0][idx], values[1][idx], values[2][idx])
        for idx, address in enumerate(addresses)
    }


def update_nft_transfer_notes(database: DBHandler, identifier: str, name: str) -> None:
    """Replace only the original transfer text, preserving protocol notes and user edits."""
    collectible_id = tokenid_to_collectible_id(identifier)
    amount = "amount || ' ' || " if '/erc1155:' in identifier else ''
    with database.user_write() as cursor:
        cursor.executemany(
            'UPDATE history_events AS h SET notes=REPLACE(notes, asset, ?) '
            'WHERE asset=? AND type=? AND NOT EXISTS (SELECT 1 FROM history_events_mappings '
            'WHERE parent_identifier=h.identifier AND name=? AND value=?) '
            'AND notes=(SELECT ? || ' + amount + "asset || ' with id ' || ? || ' from ' || "
            "CASE WHEN ? THEN location_label || ' to ' || COALESCE(counterparty, address) "
            "ELSE COALESCE(counterparty, address) || ' to ' || location_label END "
            'FROM chain_events_info WHERE identifier=h.identifier)',
            [(
                name or 'ERC721 token', identifier, event_type.serialize(),
                HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                f'{verb} ', collectible_id,
                event_type in (HistoryEventType.SPEND, HistoryEventType.TRANSFER),
            ) for event_type, verb in TRANSFER_VERBS.items()],
        )


class TokenMissingDetails(NamedTuple):
    """An EVM token missing its details, with the (name, symbol, decimals) it has saved"""
    identifier: str
    chain_id: ChainID
    address: ChecksumEvmAddress
    saved: tuple[str | None, str | None, int]


def _get_tokens_missing_details(
        chain_id: ChainID,
        after_identifier: str,
) -> list[TokenMissingDetails]:
    """Get up to TOKEN_DETAILS_RETRY_BATCH_SIZE EVM tokens of the given chain whose name is
    their identifier, which is what is saved when the details could not be queried, or NULL,
    which older versions saved when repairing them failed. Both show the identifier as name.
    Spam tokens are skipped. Tokens are returned ordered by identifier, starting after the
    given one, with the details they have now, to detect a change while they are queried.
    """
    with GlobalDBHandler().conn.read_ctx() as cursor:
        return [
            TokenMissingDetails(
                identifier=identifier,
                chain_id=chain_id,
                address=address,
                saved=(name, symbol, decimals),
            ) for identifier, address, name, symbol, decimals in cursor.execute(
                'SELECT A.identifier, B.address, A.name, C.symbol, B.decimals FROM '
                'assets AS A JOIN evm_tokens AS B ON A.identifier=B.identifier LEFT JOIN '
                'common_asset_details AS C ON C.identifier=A.identifier '
                'WHERE (A.name IS NULL OR A.name=A.identifier) '
                "AND (B.token_kind=? OR (B.token_kind IN (?, ?) AND A.identifier LIKE '%/%/%' "
                'AND A.name=A.identifier)) AND B.protocol IS NOT ? AND A.identifier>? '
                'AND B.chain=? ORDER BY A.identifier LIMIT ?',
                (
                    TokenKind.ERC20.serialize_for_db(),
                    TokenKind.ERC721.serialize_for_db(),
                    TokenKind.ERC1155.serialize_for_db(),
                    SPAM_PROTOCOL,
                    after_identifier,
                    chain_id.serialize_for_db(),
                    TOKEN_DETAILS_RETRY_BATCH_SIZE,
                ),
            )
        ]


def _warn_decimals_change(
        database: DBHandler,
        token: TokenMissingDetails,
        info: dict[str, Any],
) -> None:
    """Warn the user that the decimals of a token with events changed, since the amounts of
    its events were calculated with the old ones and its transactions are not redecoded."""
    with database.conn.read_ctx() as cursor:
        if cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE asset=?', (token.identifier,),
        ).fetchone()[0] == 0:
            return

    symbol = info.get('symbol') or token.saved[1]
    database.msg_aggregator.add_warning(
        f'The decimals of token {f"{symbol} ({token.identifier})" if symbol else token.identifier} '  # noqa: E501
        f'were found to be {info["decimals"]} instead of {token.saved[2]}. Redecode its '
        'transactions to fix the amounts of its existing events.',
        classification=LocalDbProblem(entry=UserMessageEntry.ASSET),
    )


def _save_found_token_details(
        database: DBHandler,
        decoding_lock: Semaphore,
        token: TokenMissingDetails,
        info: dict[str, Any],
) -> None:
    """Save the details of a token that was missing them, after its query answered. The info
    only has the properties the contract returned, never defaults, and may be empty. What came
    back is saved, the missing symbol and decimals keep their value, and a missing name is
    replaced so the token is not selected again. See name_for_answered_token for why an
    answered query is final. The token is read again under the token lock and the details are
    only written if it still has the ones it had when selected, since a user edit, an asset
    update or a decoder may have changed it while it was queried.

    The decoding_lock of the chain decoder is held, taken before the token lock as decoding
    does, so that a decoding running meanwhile has written its events before the decimals
    change and the warning counts them. Otherwise it could write events made with the old
    decimals after the check, and the user would not be warned about them.
    """
    is_nft = tokenid_to_collectible_id(token.identifier) is not None
    if 'name' not in info:
        info = {**info, 'name': name_for_answered_token(
            symbol=info.get('symbol') or token.saved[1],
            chain_id=token.chain_id,
            address=token.address,
        )}

    with decoding_lock:
        with database.get_or_create_token_lock, GlobalDBHandler().conn.write_ctx() as write_cursor:
            if write_cursor.execute(TOKEN_DETAILS_QUERY, (token.identifier,)).fetchone() != token.saved:  # noqa: E501
                log.debug('Token %s was changed or deleted while it was queried', token.identifier)
                return

            for prop, query in (
                ('name', 'UPDATE assets SET name=? WHERE identifier=?'),
                ('symbol', 'UPDATE common_asset_details SET symbol=? WHERE identifier=?'),
                ('decimals', 'UPDATE evm_tokens SET decimals=? WHERE identifier=?'),
            ):
                if prop in info:
                    write_cursor.execute(query, (info[prop], token.identifier))

            if 'decimals' not in info and not is_nft:
                mark_token_without_decimals(write_cursor, token.identifier)

        AssetResolver.clean_memory_cache(token.identifier)  # so the token is loaded from the DB
        log.debug('Saved the queried details of token %s: %s', token.identifier, info)
        # TODO: confirm whether a warning or only a log line
        if is_nft:
            update_nft_transfer_notes(database, token.identifier, info['name'])
        elif 'decimals' in info and info['decimals'] != token.saved[2]:
            _warn_decimals_change(database=database, token=token, info=info)


def _query_tokens_one_by_one(
        chain_id: ChainID,
        node_inquirer: EvmNodeInquirer,
        chunk: list[TokenMissingDetails],
        failed_in_row: int,
) -> tuple[dict[ChecksumEvmAddress, dict[str, Any]], set[ChecksumEvmAddress], int, int]:
    """Query the tokens of a chunk that failed one at a time, so a token that makes the query
    fail does not take the rest of the chunk with it. Stops when
    TOKEN_DETAILS_RETRY_MAX_FAILED_QUERIES queries fail in a row, counting the ones that
    failed before, since the nodes are probably down.

    Returns the details found, the addresses whose query answered, the number of tokens of
    the chunk that were queried and the number of queries that failed in a row.
    """
    infos: dict[ChecksumEvmAddress, dict[str, Any]] = {}
    answered: set[ChecksumEvmAddress] = set()
    queried = 0
    for token in chunk:
        queried += 1
        try:
            infos |= node_inquirer.get_multiple_erc20_contracts_info([token.address])
        except RemoteError as e:
            log.warning(
                'Failed to query the details of token %s at %s due to %s',
                token.address, chain_id.to_name(), e,
            )
            if (failed_in_row := failed_in_row + 1) == TOKEN_DETAILS_RETRY_MAX_FAILED_QUERIES:
                break
        else:
            answered.add(token.address)
            failed_in_row = 0

    return infos, answered, queried, failed_in_row


def _token_detail_batches(
        tokens: list[TokenMissingDetails],
) -> Iterator[tuple[bool, list[TokenMissingDetails]]]:
    """Keep cursor order, batching ERC20 calls and querying each NFT collection separately."""
    for is_nft, group in groupby(
        tokens, key=lambda x: tokenid_to_collectible_id(x.identifier) is not None,
    ):
        for chunk in get_chunks(list(group), 1 if is_nft else TOKEN_DETAILS_RETRY_CHUNK_SIZE):
            yield is_nft, chunk


def _retry_chain_token_details(
        database: DBHandler,
        chain_id: ChainID,
        node_inquirer: EvmNodeInquirer,
        decoding_lock: Semaphore,
        tokens: list[TokenMissingDetails],
) -> int:
    """Query in chunks the details of the given tokens of a chain and save them for the ones
    whose query answered. A failed chunk is queried again one token at a time, and querying
    the chain stops when TOKEN_DETAILS_RETRY_MAX_FAILED_QUERIES single queries fail in a row.
    The decoding_lock of the chain decoder is only taken to save, not while the nodes are
    queried, so a slow or failing query does not hold back the decoding.

    Returns the number of tokens that were queried, which are always the first ones.
    """
    failed_in_row, queried = 0, 0
    for is_nft, chunk in _token_detail_batches(tokens):
        if is_nft:
            queried += 1
            nft = chunk[0]
            try:
                metadata = node_inquirer.get_erc721_contract_info(nft.address)
            except TokenQueryFailed as e:
                log.warning('Failed to query NFT details for %s due to %s', nft.identifier, e)
                failed_in_row += 1
                if failed_in_row == TOKEN_DETAILS_RETRY_MAX_FAILED_QUERIES:
                    break
                continue
            except NotERC721Conformant:
                metadata = {}  # an answered contract without name or symbol is final

            failed_in_row = 0
            _save_found_token_details(
                database=database,
                decoding_lock=decoding_lock,
                token=nft,
                info={key: value for key, value in metadata.items() if value},
            )
            continue

        try:
            infos = node_inquirer.get_multiple_erc20_contracts_info([x.address for x in chunk])
        except RemoteError as e:
            log.warning(
                'Failed to query token details at %s due to %s. Querying them one by one',
                chain_id.to_name(), e,
            )
            infos, answered, chunk_queried, failed_in_row = _query_tokens_one_by_one(
                chain_id=chain_id,
                node_inquirer=node_inquirer,
                chunk=chunk,
                failed_in_row=failed_in_row,
            )
            queried += chunk_queried
        else:
            answered, failed_in_row = {x.address for x in chunk}, 0
            queried += len(chunk)

        for token in chunk:  # a token with no details came back is not in the infos
            if token.address in answered:
                _save_found_token_details(
                    database=database,
                    decoding_lock=decoding_lock,
                    token=token,
                    info=infos.get(token.address, {}),
                )

        if failed_in_row == TOKEN_DETAILS_RETRY_MAX_FAILED_QUERIES:
            log.error('Stopping token details retry at %s as the nodes fail', chain_id.to_name())
            break

    return queried


def retry_missing_token_details(chains_aggregator: ChainsAggregator) -> None:
    """Query again the details of EVM tokens saved with their identifier or NULL as name,
    which is what is saved when their details could not be queried, and fill them in. The
    transactions of the tokens are not redecoded.

    Every run goes through the next TOKEN_DETAILS_RETRY_BATCH_SIZE such tokens of each chain
    with accounts, in chunks, with a cursor per chain so that a chain whose nodes fail can't
    hold back the others. The identifier of the last token is saved before querying so that
    tokens that keep failing can't block the rest. If querying a chain stops early because
    the nodes fail, its cursor is moved back to the last token queried, so the next run starts
    with the tokens that were never tried.
    """
    with chains_aggregator.database.conn.write_ctx() as write_cursor:
        chains_aggregator.database.set_static_cache(  # remember last task ran
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_TOKEN_DETAILS_RETRY_TS,
            value=ts_now(),
        )

    # only chains where the user has accounts can be expected to have working nodes
    for chain_id in EVM_CHAIN_IDS_WITH_TRANSACTIONS:
        if len(chains_aggregator.accounts.get(blockchain := chain_id.to_blockchain())) == 0:
            continue

        with chains_aggregator.database.conn.read_ctx() as cursor:
            cursor_identifier = chains_aggregator.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.TOKEN_DETAILS_RETRY_CURSOR,
                blockchain=blockchain.serialize(),
            ) or ''

        tokens = _get_tokens_missing_details(chain_id=chain_id, after_identifier=cursor_identifier)
        if len(tokens) == 0 and cursor_identifier == '':
            continue  # no placeholders on this chain

        with chains_aggregator.database.conn.write_ctx() as write_cursor:
            chains_aggregator.database.set_dynamic_cache(  # wraps when the batch is not full
                write_cursor=write_cursor,
                name=DBCacheDynamic.TOKEN_DETAILS_RETRY_CURSOR,
                value=tokens[-1].identifier if len(tokens) == TOKEN_DETAILS_RETRY_BATCH_SIZE else '',  # noqa: E501
                blockchain=blockchain.serialize(),
            )

        if len(tokens) == 0:
            continue

        evm_manager = chains_aggregator.get_evm_manager(chain_id=chain_id)
        if (queried := _retry_chain_token_details(
            database=chains_aggregator.database,
            chain_id=chain_id,
            node_inquirer=evm_manager.node_inquirer,
            decoding_lock=evm_manager.transactions_decoder.undecoded_tx_query_lock,
            tokens=tokens,
        )) < len(tokens):  # stopped early, so the next run starts with the ones not queried
            with chains_aggregator.database.conn.write_ctx() as write_cursor:
                chains_aggregator.database.set_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.TOKEN_DETAILS_RETRY_CURSOR,
                    value=tokens[queried - 1].identifier if queried != 0 else cursor_identifier,
                    blockchain=blockchain.serialize(),
                )


def update_nft_metadata_of_user(chains_aggregator: ChainsAggregator) -> None:
    """Fetch the metadata of some of the NFTs that the user holds. See Nfts.update_metadata"""
    with chains_aggregator.database.conn.write_ctx() as write_cursor:
        chains_aggregator.database.set_static_cache(  # remember last task ran
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_NFT_METADATA_UPDATE_TS,
            value=ts_now(),
        )

    if (nft_module := chains_aggregator.get_module('nfts')) is not None:
        nft_module.update_metadata()


def update_nft_floor_prices_of_user(
        chains_aggregator: ChainsAggregator,
        coingecko: Coingecko,
) -> None:
    """Update some of the floor prices of the collections of the NFTs that the user holds.
    See Nfts.update_floor_prices"""
    with chains_aggregator.database.conn.write_ctx() as write_cursor:
        chains_aggregator.database.set_static_cache(  # remember last task ran
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_NFT_FLOOR_PRICE_UPDATE_TS,
            value=ts_now(),
        )

    if (nft_module := chains_aggregator.get_module('nfts')) is not None:
        nft_module.update_floor_prices(coingecko)


def _update_lending_protocol_underlying_assets(
        chains_aggregator: ChainsAggregator,
        providers_info: Sequence[tuple[ChainID, ChecksumEvmAddress]],
        cache_key: DBCacheStatic,
        protocol: Literal['aave-v3', 'spark'],
) -> None:
    """Common logic to fetch the Aave v3 like underlying assets and populate `underlying_tokens_list` in globaldb

    This function is heavy since it makes several queries to external nodes. The logic has
    been refactored to do the following:

    1. Query all the reserver tokens (getAllReservesTokens).
    2. For each reserve token query the debt tokens (getReserveTokensAddresses).
    3. Check if we have the addresses for the debt tokens in the db.
    4. For the addresses we don't have in the db, query
    their properties (name, symbol, decimals).
    5. For each reserve token create it or ensure that the protocol is aave-v3 and the
    underlying token is set properly.
    """  # noqa: E501
    for chain_id, data_provider_address in providers_info:
        if len(chains_aggregator.accounts.get(chain_id.to_blockchain())) == 0:
            continue  # avoid querying chains without nodes connected

        node_inquirer = chains_aggregator.get_evm_manager(chain_id=chain_id).node_inquirer  # type: ignore[arg-type]  # all iterated ChainIDs are supported
        data_provider = node_inquirer.contracts.contract(address=data_provider_address)
        underlying_tokens = []

        try:
            for _, token_address in data_provider.call(
                node_inquirer=node_inquirer,
                method_name='getAllReservesTokens',
            ):  # get all the underlying tokens
                try:
                    underlying_tokens.append(deserialize_evm_address(token_address))
                except DeserializationError as e:
                    log.error(f'Failed to deserialize {protocol} underlying token address: {token_address} due to {e!s}')  # noqa: E501
                    continue

            reserve_tokens_raw = node_inquirer.multicall(
                calls=[(  # get all the reserve tokens for each underlying token
                    data_provider.address,
                    data_provider.encode(
                        method_name='getReserveTokensAddresses',
                        arguments=[underlying_token],
                    ),
                ) for underlying_token in underlying_tokens],
                calls_chunk_size=4 if chain_id in {ChainID.ARBITRUM_ONE, ChainID.BASE} else MULTICALL_CHUNKS,  # arbiscan and basescan API breaks with chunk_size > 4  # noqa: E501
            )
        except RemoteError as e:
            log.error(f'Failed to query {protocol} reserve tokens addresses due to {e!s}')
            continue

        # map reserve tokens to underlying tokens and their positional asset flag
        reserve_to_underlying: dict[ChecksumEvmAddress, ChecksumEvmAddress] = {}
        reserve_to_flag: dict[ChecksumEvmAddress, AssetFlag] = {}
        for underlying_token_address, tokens_raw in zip(underlying_tokens, reserve_tokens_raw, strict=False):  # noqa: E501
            for reserve, flag in zip(
                data_provider.decode(
                    method_name='getReserveTokensAddresses',
                    arguments=[underlying_token_address],
                    result=tokens_raw,
                ),
                LENDING_RESERVE_TOKEN_FLAGS,
                strict=True,
            ):
                if (deserialized_reserve := deserialize_evm_address(reserve)) != ZERO_ADDRESS:
                    if deserialized_reserve in reserve_to_underlying:
                        continue  # the same token can appear multiple times
                    reserve_to_underlying[deserialized_reserve] = underlying_token_address
                    reserve_to_flag[deserialized_reserve] = (
                        variable_debt_flag(chain_id, underlying_token_address)
                        if flag == AssetFlag.ACCRUING_INTEREST_DEBT else flag
                    )

        # check the missing tokens and query their properties
        missing_tokens = _find_missing_tokens(reserve_to_underlying, node_inquirer.chain_id)
        try:
            address_to_properties = _batch_query_properties(node_inquirer, missing_tokens)
        except RemoteError as e:
            log.error(f'Failed to query {protocol} reserve tokens addresses due to {e!s}')
            continue

        # add the mappings of underlying tokens to the globaldb
        encounter = TokenEncounterInfo(should_notify=False)
        for reserve_address, underlying_address in reserve_to_underlying.items():
            if (properties := address_to_properties.get(reserve_address)) is None:
                name = symbol = decimals = None
            else:
                name, symbol, decimals = properties

            try:
                # calling get_or_create_evm_token along with the underlying_tokens attribute
                # will first ensure that both underlying and reserve tokens info is added,
                # then the mapping is saved. This order is necessary due to its FK relationship
                # Here we provide name, symbol and decimals since we have queried them previously
                token = get_or_create_evm_token(
                    userdb=node_inquirer.database,
                    evm_address=reserve_address,
                    chain_id=chain_id,
                    protocol=protocol,
                    token_kind=TokenKind.ERC20,
                    underlying_tokens=[UnderlyingToken(address=underlying_address, token_kind=TokenKind.ERC20, weight=ONE)],  # noqa: E501
                    symbol=symbol,
                    name=name,
                    decimals=decimals,
                    encounter=encounter,
                )
                GlobalDBHandler.set_asset_flag(
                    identifier=token.identifier,
                    flag=reserve_to_flag[reserve_address],
                    enabled=True,
                )
            except DeserializationError as e:
                log.error(
                    f'Failed to deserialize {protocol} reserve token address: '
                    f'{reserve_address} at {node_inquirer.chain_name} due to {e!s}',
                )
            except NotERC20Conformant as e:
                log.error(
                    f'Failed to add underlying token {underlying_address} for '
                    f'{reserve_address} at {node_inquirer.chain_name} due to {e!s}',
                )

    with chains_aggregator.database.conn.write_ctx() as write_cursor:
        chains_aggregator.database.set_static_cache(  # remember last task ran
            write_cursor=write_cursor,
            name=cache_key,
            value=ts_now(),
        )


def update_aave_v3_underlying_assets(chains_aggregator: ChainsAggregator) -> None:
    """Fetch the Aave V3 underlying assets and populate `underlying_tokens_list` in globaldb"""
    _update_lending_protocol_underlying_assets(
        chains_aggregator=chains_aggregator,
        providers_info=(
            (ChainID.ETHEREUM, AAVE_V3_DATA_PROVIDER_ETH),
            (ChainID.ETHEREUM, AAVE_V3_DATA_PROVIDER_ETH_OLD),
            (ChainID.ETHEREUM, LIDO_AAVE_V3_DATA_PROVIDER_ETH),
            (ChainID.ETHEREUM, ETHERFI_AAVE_V3_DATA_PROVIDER_ETH),
            (ChainID.OPTIMISM, AAVE_V3_DATA_PROVIDER_EVM),
            (ChainID.POLYGON_POS, AAVE_V3_DATA_PROVIDER_EVM),
            (ChainID.ARBITRUM_ONE, AAVE_V3_DATA_PROVIDER_EVM),
            (ChainID.BASE, AAVE_V3_DATA_PROVIDER_BASE),
            (ChainID.GNOSIS, AAVE_V3_DATA_PROVIDER_GNO),
            (ChainID.SCROLL, AAVE_V3_DATA_PROVIDER_SCRL),
        ),
        protocol=CPT_AAVE_V3,
        cache_key=DBCacheStatic.LAST_AAVE_V3_ASSETS_UPDATE,
    )


def update_spark_underlying_assets(chains_aggregator: ChainsAggregator) -> None:
    """Fetch the Spark underlying assets and populate `underlying_tokens_list` in globaldb"""
    _update_lending_protocol_underlying_assets(
        chains_aggregator=chains_aggregator,
        providers_info=(
            (ChainID.ETHEREUM, SPARK_DATA_PROVIDER_ETH),
            (ChainID.GNOSIS, SPARK_DATA_PROVIDER_GNOSIS),
        ),
        protocol=CPT_SPARK,
        cache_key=DBCacheStatic.LAST_SPARK_ASSETS_UPDATE,
    )


def maybe_detect_new_tokens(database: DBHandler) -> None:
    """Checks history events with IN direction newer than the last balance snapshot and saves
    their fungible tokens as detected. NFTs are skipped since their ownership has to be checked
    in the chain, which detect_tokens_from_decoded_events does for newly decoded events."""
    settings = CachedSettings().get_settings()
    if not settings.auto_detect_tokens:
        return

    disabled_per_chain = settings.disabled_chain_queries
    with database.conn.read_ctx() as cursor:
        tracked_accounts = {address_tuple[0] for address_tuple in cursor.execute(
            'SELECT DISTINCT account FROM blockchain_accounts;',
        )}

        last_save_time = database.get_last_balance_save_time(cursor)
        detected_tokens: defaultdict[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str], set[Asset]] = defaultdict(set)  # noqa: E501
        # we query the decoded history events that are the first event of each distinct
        # unignored asset for that account that happened on or after last_save_time.
        for event_data in cursor.execute(
            # events that are the earliest events of distinct assets after last_save_time
            f'SELECT {HISTORY_BASE_ENTRY_FIELDS}, {CHAIN_EVENT_FIELDS} '
            f'{EVENTS_WITH_COUNTERPARTY_JOIN} LEFT JOIN multisettings ms ON '
            'asset = ms.value AND ms.name = "ignored_asset" '
            'WHERE ms.value IS NULL AND timestamp >= ? GROUP BY asset, location_label;',
            (ts_sec_to_ms(last_save_time),),
        ):
            event = EvmEvent.deserialize_from_db(event_data[1:])
            if (
                event.location not in EVM_LOCATIONS or
                not event.asset.is_evm_token() or
                # the ownership of NFTs has to be checked in the chain, so they are only cached
                # by detect_tokens_from_decoded_events or a full token detection.
                event.asset.resolve_to_evm_token().token_kind != TokenKind.ERC20 or
                event.maybe_get_direction() != EventDirection.IN
            ):
                continue

            chain: SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE = location_to_chain(event.location)  # type: ignore[assignment]  # event.location is one of EVM_LOCATIONS
            if (
                event.location_label is None or
                EVM_ADDRESS_REGEX.fullmatch(event.location_label) is None or
                event.location_label not in tracked_accounts
            ):
                log.warning(
                    f'Found invalid or non-tracked location label {event.location_label} in '
                    f'history {event=} in {event.location} while detecting new tokens. Skipping.',
                )
                continue

            if (disabled := disabled_per_chain.get(chain)) is not None and (
                len(disabled) == 0 or event.location_label in disabled
            ):
                continue

            detected_tokens[chain, event.location_label].add(event.asset)

    with (
        database.conn.read_ctx() as cursor,
        database.conn.write_ctx() as write_cursor,
    ):
        for (chain, location_label), tokens in detected_tokens.items():
            if chain == SupportedBlockchain.GNOSIS:
                token_exceptions = GNOSIS_MONERIUM_LEGACY_ADDRESSES
            elif chain == SupportedBlockchain.POLYGON_POS:
                token_exceptions = POLYGON_MONERIUM_LEGACY_ADDRESSES
            else:
                token_exceptions = set()

            old_tokens, _ = database.get_tokens_for_address(
                cursor=cursor,
                address=(address := string_to_evm_address(location_label)),
                blockchain=chain,
                token_exceptions=token_exceptions,
            )
            database.save_tokens_for_address(
                write_cursor=write_cursor,
                address=address,
                blockchain=chain,
                tokens=list(set(old_tokens or {}).union(tokens)),
            )


def _get_tracked_sender_tx_refs(
        cursor: DBCursor,
        chain_id: ChainID,
        tx_refs: set[EVMTxHash],
        tracked_accounts: set[ChecksumEvmAddress],
) -> set[EVMTxHash]:
    """Returns which of the given transactions were sent by a tracked account"""
    sent_by_tracked: set[EVMTxHash] = set()
    for chunk in get_chunks(list(tx_refs), n=500):
        sent_by_tracked.update(
            tx_hash for tx_hash, from_address in cursor.execute(
                'SELECT tx_hash, from_address FROM evm_transactions WHERE chain_id=? AND '
                f'tx_hash IN ({",".join(["?"] * len(chunk))})',
                (chain_id.serialize_for_db(), *chunk),
            ) if from_address in tracked_accounts
        )

    return sent_by_tracked


def detect_tokens_from_decoded_events(
        database: DBHandler,
        evm_inquirer: EvmNodeInquirer,
        events: Sequence[EvmEvent],
) -> None:
    """Save as detected the tokens that tracked accounts received in the given decoded events.

    This is what makes the tokens of newly decoded transactions show up in balances without
    a full token detection. Contrary to maybe_detect_new_tokens it also takes into account
    historical transactions decoded after the latest balance snapshot. To avoid caching
    spam from unsolicited airdrops, receives older than the snapshot are only considered if
    they were decoded with a counterparty or their transaction was sent by a tracked
    account. Newer receives are all considered, as maybe_detect_new_tokens did.

    This is the only automatic path caching erc721 and erc1155 tokens, and they are only saved if
    the account currently owns the specific token id. The tokens are added to the existing
    cache, so a failed ownership check can be retried by the next full token detection
    without having lost the previously cached tokens.
    """
    if len(events) == 0:
        return

    settings = CachedSettings().get_settings()
    if not settings.auto_detect_tokens:
        return

    chain = evm_inquirer.blockchain
    if (disabled := settings.disabled_chain_queries.get(chain)) is not None and len(disabled) == 0:
        return  # the whole chain is disabled

    with database.conn.read_ctx() as cursor:
        tracked_accounts = set(database.get_blockchain_accounts(cursor).get(chain))
        ignored_asset_ids = database.get_ignored_asset_ids(cursor)
        last_save_ts = ts_sec_to_ms(database.get_last_balance_save_time(cursor))
        candidates: defaultdict[ChecksumEvmAddress, set[str]] = defaultdict(set)
        needs_sender_check: list[tuple[ChecksumEvmAddress, str, EVMTxHash]] = []
        for event in events:
            if event.maybe_get_direction() == EventDirection.IN:
                recipient = event.location_label
            elif (
                event.event_type == HistoryEventType.TRANSFER and
                event.event_subtype == HistoryEventSubType.NONE and
                '/erc1155:' in event.asset.identifier
            ):
                recipient = event.address
            else:
                continue

            if (
                recipient is None or
                (address := string_to_evm_address(recipient)) not in tracked_accounts or
                (disabled is not None and address in disabled) or
                event.asset.identifier in ignored_asset_ids
            ):
                continue

            if event.counterparty is not None or event.timestamp >= last_save_ts:
                candidates[address].add(event.asset.identifier)
            else:
                needs_sender_check.append((address, event.asset.identifier, event.tx_ref))

        if len(needs_sender_check) != 0:
            sent_by_tracked = _get_tracked_sender_tx_refs(
                cursor=cursor,
                chain_id=evm_inquirer.chain_id,
                tx_refs={tx_ref for _, _, tx_ref in needs_sender_check},
                tracked_accounts=tracked_accounts,
            )
            for address, asset_id, tx_ref in needs_sender_check:
                if tx_ref in sent_by_tracked:
                    candidates[address].add(asset_id)

        for address, asset_ids in candidates.items():  # skip cached tokens to avoid NFT calls
            asset_ids.difference_update(database.get_cached_token_ids(
                cursor=cursor,
                address=address,
                chain_id=evm_inquirer.chain_id,
                token_ids=asset_ids,
            ))

    fungible_tokens: list[tuple[ChecksumEvmAddress, EvmToken]] = []
    erc721_tokens: list[tuple[ChecksumEvmAddress, EvmToken]] = []
    erc1155_tokens: list[tuple[ChecksumEvmAddress, EvmToken]] = []
    # sorted so the calls batched into the multicall below have a deterministic
    # order regardless of set hash randomization
    for address, asset_id in sorted((a, x) for a, ids in candidates.items() for x in ids):
        try:
            token = EvmToken(asset_id)
        except (UnknownAsset, WrongAssetType):
            continue  # not an evm token

        if token.chain_id != evm_inquirer.chain_id or token.protocol == SPAM_PROTOCOL:
            continue

        if token.token_kind == TokenKind.ERC721:
            erc721_tokens.append((address, token))
        elif token.token_kind == TokenKind.ERC1155:
            erc1155_tokens.append((address, token))
        else:
            fungible_tokens.append((address, token))

    ownership = query_owned_erc721_tokens(evm_inquirer=evm_inquirer, candidates=erc721_tokens)
    erc1155_result = query_erc1155_balances(evm_inquirer=evm_inquirer, candidates=erc1155_tokens)
    if len(ownership_failed := (
        (ownership.failed - ownership.reverted) | erc1155_result.unknown  # reverted: not owned
    )) != 0:
        log.error(
            'Failed to check the ownership of %s NFTs in '
            '%s. They will be picked up by the next full token detection.',
            len(ownership_failed),
            evm_inquirer.chain_name,
        )

    tokens_per_address: defaultdict[ChecksumEvmAddress, list[EvmToken]] = defaultdict(list)
    for address, token in (
        *fungible_tokens,
        *ownership.owned,
        *(pair for pair, balance in erc1155_result.balances.items() if balance != ZERO),
    ):
        tokens_per_address[address].append(token)

    if len(tokens_per_address) == 0:
        return

    with database.user_write() as write_cursor:
        for address, tokens in tokens_per_address.items():
            database.add_tokens_for_address(
                write_cursor=write_cursor,
                address=address,
                blockchain=chain,
                tokens=tokens,
            )
