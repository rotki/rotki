import logging
import threading
from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.api.websockets.typedefs import UserMessageRecord
from rotkehlchen.assets.asset import Asset, EvmToken, Nft
from rotkehlchen.chain.ethereum.modules.uniswap.positions import is_uniswap_position
from rotkehlchen.chain.evm.nft_floor_prices import (
    FloorStatus,
    get_floor_prices,
    update_floor_prices,
)
from rotkehlchen.chain.evm.nft_metadata import get_nft_metadata, update_nft_metadata
from rotkehlchen.chain.evm.nft_prices import (
    NFT_TOKEN_PREFIXES,
    find_held_nft_prices,
    nft_rows_of_token,
)
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_USD
from rotkehlchen.constants.misc import NFT_DIRECTIVE
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.db.filtering import (
    DBFilter,
    DBIgnoredAssetsFilter,
    DBMultiStringFilter,
    NFTFilterQuery,
)
from rotkehlchen.db.queried_addresses import QueriedAddresses
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import APIKeyNotAvailable, InputError, RemoteError
from rotkehlchen.externalapis.opensea import NFT, Opensea
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.serialization.deserialize import deserialize_fval_or_zero
from rotkehlchen.types import SPAM_PROTOCOL, ChecksumEvmAddress, Price, SupportedBlockchain
from rotkehlchen.user_messages import NetworkFailure
from rotkehlchen.utils.interfaces import EthereumModule
from rotkehlchen.utils.misc import get_chunks
from rotkehlchen.utils.mixins.cacheable import CacheableMixIn, cache_response_timewise_immutable
from rotkehlchen.utils.mixins.lockable import LockableQueryMixIn, protect_with_lock

from .constants import FREE_NFT_LIMIT, is_protocol_receipt
from .structures import GalleryNft, NftCollectionHolding, NftLpHandling, NftPriceSource, NFTResult

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.evm.nft_metadata import NftMetadata
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.externalapis.coingecko import Coingecko
    from rotkehlchen.premium.premium import Premium
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# NFTs whose metadata is fetched each time
NFT_METADATA_BATCH_SIZE: Final = 50
# Collections whose floor price is asked each time. Few, since CoinGecko without a key allows
# about one query in seven seconds, which the queries of other prices share.
NFT_FLOOR_PRICE_BATCH_SIZE: Final = 5

NFT_DB_WRITE_TUPLE = tuple[
    str,  # identifier
    str | None,  # name
    str | None,  # price_in_asset
    str | None,  # price_asset
    bool,  # whether the price is manually input
    ChecksumEvmAddress,  # owner address
    bool,  # whether is an lp
    str | None,  # image_url
    str | None,  # collection_name
]
NFT_DB_READ_TUPLE = tuple[
    str,  # identifier
    str | None,  # name
    str | None,  # price_in_asset
    str | None,  # price_asset
    bool,  # whether the price is manually input
    bool,  # whether is an lp
    str | None,  # image_url
    str | None,  # collection_name
]


class NftRow(NamedTuple):
    """What the nfts table has of an NFT, apart from its price. The name and image are the
    shown ones, of the metadata if it has them, else of OpenSea."""
    identifier: str
    owner: str | None
    name: str | None
    image_url: str | None
    collection_name: str | None


# 'O' is a price of OpenSea saved before it was known whether it was the last sale of the NFT
# or the floor of its collection there. 'F' is the floor of the collection on CoinGecko.
_PRICE_SOURCES: dict[str, NftPriceSource] = {
    'O': 'opensea',
    'S': 'opensea_last_sale',
    'C': 'opensea_floor',
    'F': 'floor',
}
_OPENSEA_SOURCES = ('O', 'S', 'C')


class HeldNft(NamedTuple):
    token_id: str
    amount: FVal


class NftRowPrice(NamedTuple):
    price_in_asset: FVal
    price_asset: Asset
    price: FVal  # in the main currency
    is_manual: bool
    source: NftPriceSource | None  # where a price that is not manual comes from


def _deserialize_nft_from_db(
        entry: NFT_DB_READ_TUPLE,
        row_price: NftRowPrice,
        amount: FVal,
        metadata: NftMetadata | None,
) -> dict[str, Any]:
    """From a db tuple extract the information required by the API for an NFT.
    The given prices are for a single unit, of which the owner has `amount`.
    """
    return {
        'id': entry[0],
        'metadata_status': metadata.status.name.lower() if metadata else None,
        'name': entry[1],
        'price_in_asset': row_price.price_in_asset,
        'price_asset': row_price.price_asset,
        'manually_input': row_price.is_manual,
        'price_source': row_price.source,
        'is_lp': bool(entry[5]),
        'image_url': entry[6],
        'price': row_price.price,
        'collection_name': entry[7],
        'amount': amount,
    }


def _owner_in_id(token_id: str, owner: str | None) -> str | None:
    """The owner if it is part of what identifies the NFT, as many can hold an ERC1155 token"""
    return None if token_id.startswith(NFT_TOKEN_PREFIXES[0]) else owner


def _nft_identifier(token_id: str, owner: str | None) -> str:
    """The identifier in the nfts table for a token. See Nft.to_token_identifier"""
    address, collectible_id = token_id.rsplit(':', maxsplit=1)[1].split('/')
    return '_'.join(filter(None, (f'{NFT_DIRECTIVE}{address}', collectible_id, owner)))


def _explorer_link(token_id: str) -> str:
    return f'https://etherscan.io/nft/{token_id.rsplit(":", maxsplit=1)[1]}'


def _get_shown_token(token_id: str) -> EvmToken | None:
    """Returns the token, or None if it is not in the DB or is spam"""
    try:
        token = EvmToken(token_id)
    except (UnknownAsset, WrongAssetType):
        return None

    return token if token.protocol != SPAM_PROTOCOL else None


def _names_from_token(token: EvmToken) -> tuple[str | None, str]:
    """The name of the collection, or None if unknown, and a name for an NFT without metadata"""
    collectible_id = tokenid_to_collectible_id(token.identifier) or ''
    name = token.name if token.name not in {'', token.identifier, token.evm_address} else None
    if name is not None:  # the name of some, such as of LP positions, already ends in the id
        name = name.removesuffix(f'#{collectible_id}').strip() or None

    short_id = collectible_id if len(collectible_id) <= 12 else f'{collectible_id[:6]}...{collectible_id[-4:]}'  # noqa: E501
    return name, f'{name or f"{token.evm_address[:6]}...{token.evm_address[-4:]}"} #{short_id}'


def _collection_holdings(
        held: dict[str, tuple[ChecksumEvmAddress, str | None]],
        contracts: dict[str, ChecksumEvmAddress],
        values: dict[str, FVal],
        shown: set[str],
) -> list[NftCollectionHolding]:
    """What each owner holds of each collection, from the owner and collection name of each NFT,
    the contract and the value of each NFT"""
    holdings: dict[tuple[ChecksumEvmAddress, ChecksumEvmAddress], NftCollectionHolding] = {}
    for identifier, (owner, collection_name) in held.items():
        contract = contracts[identifier]
        saved = holdings.get(key := (contract, owner)) or NftCollectionHolding(
            address=contract,
            name=None,
            owner=owner,
            nfts=0,
            shown=0,
            value=ZERO,
        )
        holdings[key] = saved._replace(
            # the name comes from the token of each NFT, so NFTs of one contract can differ
            name=saved.name or collection_name,
            nfts=saved.nfts + 1,
            shown=saved.shown + (identifier in shown),
            value=saved.value + values[identifier],
        )

    return list(holdings.values())


def _contracts(identifiers: Collection[str]) -> dict[str, ChecksumEvmAddress]:
    """The contract of each NFT, checksummed once for each contract instead of once for each NFT"""
    by_raw: dict[str, ChecksumEvmAddress] = {}
    result = {}
    for identifier in identifiers:
        raw = identifier.removeprefix(NFT_DIRECTIVE).split('_', 1)[0]
        if (contract := by_raw.get(raw)) is None:
            contract = by_raw[raw] = Nft(identifier).evm_address
        result[identifier] = contract

    return result


class Nfts(EthereumModule, CacheableMixIn, LockableQueryMixIn):

    def __init__(
            self,
            ethereum_inquirer: EthereumInquirer,
            database: DBHandler,
            premium: Premium | None,
            msg_aggregator: MessagesAggregator,
    ) -> None:  # avoiding super() since cant't call abstract class's __init__
        CacheableMixIn.__init__(self)
        LockableQueryMixIn.__init__(self)
        self.msg_aggregator = msg_aggregator
        self.db = database
        self.ethereum = ethereum_inquirer
        self.premium = premium
        self._metadata_lock = threading.Lock()
        self._floor_price_lock = threading.Lock()
        self.opensea = Opensea(
            database=database,
            msg_aggregator=msg_aggregator,
            ethereum_inquirer=ethereum_inquirer,
        )

    @protect_with_lock()
    @cache_response_timewise_immutable()
    def _get_all_nft_data(
            self,  # pylint: disable=unused-argument
            addresses: list[ChecksumEvmAddress],
            # Kwargs here is so linters don't complain when the "magic" ignore_cache kwarg is given
            **kwargs: Any,
    ) -> tuple[dict[ChecksumEvmAddress, list[NFT]], int]:
        """May raise RemoteError"""
        result = {}
        total_nfts_num = 0
        for address in addresses:
            nfts = self.opensea.get_account_nfts(address)
            nfts_num = len(nfts)
            if nfts_num != 0:
                if self.premium is None:
                    if nfts_num + total_nfts_num > FREE_NFT_LIMIT:
                        remaining_size = FREE_NFT_LIMIT - total_nfts_num
                    else:
                        remaining_size = nfts_num

                    if remaining_size != 0:
                        result[address] = nfts[:remaining_size]
                        total_nfts_num += remaining_size
                        continue

                    break  # else we hit the nft limit so break

                result[address] = nfts
                total_nfts_num += nfts_num
        return result, total_nfts_num

    def _get_held_balances(self, cursor: DBCursor) -> dict[tuple[ChecksumEvmAddress, str], FVal]:
        """Returns the amount of each NFT token that each tracked account held on chain in the
        last balance query."""
        amounts: defaultdict[tuple[ChecksumEvmAddress, str], FVal] = defaultdict(FVal)
        for address, asset, amount in cursor.execute(
            'SELECT address, asset, amount FROM blockchain_balances_cache WHERE blockchain=? '
            'AND category=? AND (asset GLOB ? OR asset GLOB ?) ORDER BY address, asset',
            (
                SupportedBlockchain.ETHEREUM.serialize(),
                BalanceType.ASSET.serialize_for_db(),
                *(f'{prefix}*' for prefix in NFT_TOKEN_PREFIXES),
            ),
        ):
            if not is_uniswap_position(asset):  # priced as a financial position, even for old rows
                amounts[address, asset] += FVal(amount)

        return {key: amount for key, amount in amounts.items() if amount != ZERO}

    def _get_queried_addresses(self, cursor: DBCursor) -> set[ChecksumEvmAddress]:
        """The tracked accounts, or only those of them that the user has set for the module"""
        addresses = set(self.db.get_blockchain_accounts(cursor=cursor).eth)
        if (queried := QueriedAddresses(self.db).get_queried_addresses_for_module(cursor, 'nfts')) is not None:  # noqa: E501
            addresses &= set(queried)

        return addresses

    def _save_held_nfts(self) -> dict[str, NftMetadata]:
        """Keeps the nfts table in line with the NFTs that are held on chain and their metadata.

        Adds the NFTs that are not in it yet. The shown name and image are those of the metadata,
        else those of OpenSea, which only knows part of the NFTs and only answers to users with a
        key, and they are worked out again each time, so that one the metadata no longer has
        gives way to the one of OpenSea at once. Prices are not touched. These cached holdings
        and names must not advance the last user edit that premium sync compares with the backup.
        Returns the metadata used for those rows, keyed by token identifier.
        """
        with self.db.conn.read_ctx() as cursor:
            balances = self._get_held_balances(cursor)
            addresses = self._get_queried_addresses(cursor)
            owners: defaultdict[tuple[str, str | None], list[str]] = defaultdict(list)
            for address, token_id in balances:
                if address in addresses:
                    owners[token_id, _owner_in_id(token_id, address)].append(address)

            rows, opensea_values = {}, {}
            for *entry, opensea_name, opensea_image_url in cursor.execute(
                'SELECT identifier, owner_address, name, image_url, collection_name, '
                'opensea_name, opensea_image_url FROM nfts',
            ):
                row = NftRow(*entry)
                if (row_token_id := Nft(row.identifier).to_token_identifier()) is not None:
                    key = (row_token_id, _owner_in_id(row_token_id, row.owner))
                    rows[key] = row
                    opensea_values[key] = (opensea_name, opensea_image_url)

        metadata = get_nft_metadata({token_id for token_id, _ in owners})
        new_rows, changed_rows = [], []
        for (token_id, id_owner), holders in owners.items():
            if (token := _get_shown_token(token_id)) is None:
                continue

            saved = rows.get((token_id, id_owner))
            opensea_name, opensea_image_url = opensea_values.get(
                (token_id, id_owner), (None, None),
            )
            token_metadata = metadata.get(token_id)
            collection_name, fallback_name = _names_from_token(token)
            updated = NftRow(
                identifier=saved.identifier if saved is not None else _nft_identifier(token_id, id_owner),  # noqa: E501
                owner=saved.owner if saved is not None and saved.owner in holders else holders[0],
                name=(
                    (token_metadata.name if token_metadata is not None else None) or
                    opensea_name or
                    fallback_name
                ),
                image_url=(
                    (token_metadata.image_url if token_metadata is not None else None) or
                    opensea_image_url
                ),
                collection_name=(saved.collection_name if saved is not None else None) or collection_name,  # noqa: E501
            )
            if saved is None:
                new_rows.append(updated)
            elif saved != updated:
                changed_rows.append(updated)

        if len(new_rows) == 0 and len(changed_rows) == 0:
            return metadata

        with self.db.conn.write_ctx() as write_cursor:
            write_cursor.executemany(
                'INSERT OR IGNORE INTO assets(identifier) VALUES(?)',
                [(x.identifier,) for x in new_rows],
            )
            write_cursor.executemany(
                'INSERT OR IGNORE INTO nfts(identifier, owner_address, name, image_url, '
                'collection_name, last_price, last_price_asset, manual_price, is_lp'
                ') VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
                [(*x, '0', A_ETH.identifier, 0, 0) for x in new_rows],
            )
            write_cursor.executemany(
                'UPDATE nfts SET owner_address=?, name=?, image_url=?, collection_name=? '
                'WHERE identifier=?',
                [(*x[1:], x.identifier) for x in changed_rows],
            )

        return metadata

    def update_metadata(
            self,
            retry_identifier: str | None = None,
            only_tokens: Collection[str] | None = None,
    ) -> str | None:
        """Fetch the metadata of the held NFTs that have none or whose metadata is old, a limited
        number of them each time. Nothing is ever fetched for the ones that are spam or that the
        user ignored, since the server would learn that somebody looks at them, nor for those of
        accounts that the user left out of the module, which can be saved from before that.

        An explicit retry takes a gallery identifier, including the owner for ERC1155s,
        and returns the resulting metadata status. Automatic updates return None.
        """
        # A queued retry may have been ignored or its owner excluded during the previous batch.
        with self._metadata_lock:
            self._save_held_nfts()
            with self.db.conn.read_ctx() as cursor:
                held_nfts = self._get_held_nfts(
                    cursor, holders=self._get_queried_addresses(cursor),
                )
                ignored_ids = self.db.get_ignored_asset_ids(cursor)

            # Filter by owner before deduplicating the tokens shared by several accounts.
            token_ids = {
                nft.token_id for identifier, nft in held_nfts.items()
                if (retry_identifier is None or identifier == retry_identifier) and
                identifier not in ignored_ids and nft.token_id not in ignored_ids
            }
            if retry_identifier is not None and not token_ids:
                raise InputError('NFT is not held by a queried account or is ignored')
            if only_tokens is not None:
                token_ids &= set(only_tokens)

            updated = update_nft_metadata(
                evm_inquirer=self.ethereum,
                tokens=[x for token_id in token_ids if (x := _get_shown_token(token_id)) is not None],  # noqa: E501
                images_dir=GlobalDBHandler.get_nft_images_dir(),
                limit=NFT_METADATA_BATCH_SIZE,
                retry_now=retry_identifier is not None,
            )
        if updated != 0:
            metadata = self._save_held_nfts()
            if retry_identifier is not None and (result := metadata.get(next(iter(token_ids)))):
                return result.status.name.lower()

        if retry_identifier is not None:
            raise InputError('NFT metadata is not eligible for retry')

        return None

    def update_floor_prices(self, coingecko: Coingecko) -> None:
        """Ask CoinGecko for the floor prices of the collections of the held ERC721 NFTs, a
        limited number of collections each time, and give them to the NFTs that have no manual
        price or one of OpenSea.

        Nothing is asked if CoinGecko is not an oracle of current prices, since the query tells it
        which collections the user holds. Nor for the NFTs that have a price already, that are
        spam, ignored or excluded from the valuation, or of accounts that the user left out of the
        module. ERC1155 tokens get no floor price, since the tokens of one contract can be worth
        very different amounts. Without CoinGecko as an oracle, the floor prices are removed.
        """
        with self.db.conn.read_ctx() as cursor:
            uses_coingecko = CurrentPriceOracle.COINGECKO in self.db.get_settings(cursor).current_price_oracles  # noqa: E501

        if not uses_coingecko:
            with self._floor_price_lock:
                self._write_floor_prices({})
            return

        self._save_held_nfts()
        contracts = self._floor_price_contracts()
        with self._floor_price_lock:  # else two calls would ask for the same ones
            update_floor_prices(
                coingecko=coingecko,
                contracts=set(contracts.values()),
                limit=NFT_FLOOR_PRICE_BATCH_SIZE,
            )
            self._write_floor_prices(contracts)

    def apply_saved_floor_prices(self) -> None:
        """Give the floor prices that are saved to the NFTs that should have one, without asking
        CoinGecko. For when an NFT loses its manual price."""
        with self.db.conn.read_ctx() as cursor:
            if CurrentPriceOracle.COINGECKO not in self.db.get_settings(cursor).current_price_oracles:  # noqa: E501
                return

        contracts = self._floor_price_contracts()
        with self._floor_price_lock:
            self._write_floor_prices(contracts)

    def _floor_price_contracts(self) -> dict[str, ChecksumEvmAddress]:
        """Returns the NFTs that can get the floor price of their collection (identifier in the
        nfts table -> contract). See update_floor_prices."""
        with self.db.conn.read_ctx() as cursor:
            held_nfts = self._get_held_nfts(cursor, holders=self._get_queried_addresses(cursor))
            left_out = (
                self.db.get_ignored_asset_ids(cursor) |
                self.db.get_valuation_excluded_asset_ids(cursor) |
                {row[0] for row in cursor.execute(  # those that have a price already
                    'SELECT identifier FROM nfts WHERE manual_price=1 OR '
                    "(price_source IN ('O', 'S', 'C') AND CAST(last_price AS REAL) != 0)",
                )}
            )

        candidates = {
            identifier: nft.token_id for identifier, nft in held_nfts.items()
            if (
                identifier not in left_out and nft.token_id not in left_out and
                nft.token_id.startswith(NFT_TOKEN_PREFIXES[0]) and
                not is_protocol_receipt(identifier)
            )
        }
        # a manual price of the token itself, even zero, is the one the user chose
        manually_priced = {asset.identifier for asset in GlobalDBHandler.get_manual_current_prices(
            assets=[Asset(token_id) for token_id in set(candidates.values())],
        )}

        contracts: dict[str, ChecksumEvmAddress] = {}  # identifier in the nfts table -> contract
        for identifier, token_id in candidates.items():
            if token_id not in manually_priced and (token := _get_shown_token(token_id)) is not None:  # noqa: E501
                contracts[identifier] = token.evm_address

        return contracts

    def _write_floor_prices(self, contracts: dict[str, ChecksumEvmAddress]) -> None:
        """Give the saved floor prices of their collections to the given NFTs (identifier ->
        contract) that have no manual price or one of OpenSea. A floor price that is no longer
        known, or of an NFT that should not have one, is removed.

        Only the rows that change are written, and not as an edit of the user, since this runs
        every few minutes and premium sync takes the newer of the local and the remote DB."""
        floor_prices = get_floor_prices(set(contracts.values()))
        with self.db.conn.read_ctx() as cursor:
            rows = cursor.execute(
                'SELECT identifier, last_price, last_price_asset, price_source FROM nfts '
                'WHERE manual_price=0',
            ).fetchall()

        to_set, to_remove = [], []
        for identifier, last_price, last_price_asset, source in rows:
            price = deserialize_fval_or_zero(last_price, 'last_price', 'nfts')
            if source in _OPENSEA_SOURCES and price != ZERO:
                continue  # the price of OpenSea is the one of this NFT

            if (
                (contract := contracts.get(identifier)) is not None and
                (floor_price := floor_prices.get(contract)) is not None and
                floor_price.status != FloorStatus.UNLISTED and
                floor_price.asset is not None and floor_price.price != ZERO
            ):
                if (
                    source != 'F' or price != floor_price.price or
                    last_price_asset != floor_price.asset.identifier
                ):
                    to_set.append((str(floor_price.price), floor_price.asset.identifier, identifier))  # noqa: E501
            elif source == 'F':
                to_remove.append((A_ETH.identifier, identifier))

        if len(to_set) == 0 and len(to_remove) == 0:
            return

        with self.db.conn.write_ctx() as write_cursor:
            write_cursor.executemany(
                "UPDATE nfts SET last_price=?, last_price_asset=?, price_source='F' "
                'WHERE identifier=? AND manual_price=0',
                to_set,
            )
            write_cursor.executemany(
                "UPDATE nfts SET last_price='0', last_price_asset=?, price_source=NULL "
                "WHERE identifier=? AND manual_price=0 AND price_source='F'",
                to_remove,
            )

    def get_all_info(
            self,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> NFTResult:
        """Gets info for all NFTs that the given addresses hold on chain.
        Used by rest API get_nfts.

        Without premium only the most valuable NFTs are in the result, but the collections count
        and value all of them, so that the user sees what the plan leaves out.

        Returns a tuple with:
        - Mapping of addresses to list of NFTs
        - What each address holds of each collection
        - Total NFTs found - integer
        - Limit for free NFTs - integer
        """
        self._save_held_nfts()
        with self.db.conn.read_ctx() as cursor:
            held_nfts = self._get_held_nfts(cursor)
            hidden_ids = (
                self.db.get_ignored_asset_ids(cursor) |
                self.db.get_valuation_excluded_asset_ids(cursor)
            )
            held_rows: list[tuple[str, str, str, int, str | None]] = []
            held: dict[str, tuple[ChecksumEvmAddress, str | None]] = {}
            for identifier, owner, collection_name, *price_columns in cursor.execute(
                'SELECT identifier, owner_address, collection_name, last_price, last_price_asset, '
                'manual_price, price_source FROM nfts ORDER BY identifier',
            ):
                if (
                    (nft := held_nfts.get(identifier)) is not None and
                    owner in addresses and
                    identifier not in hidden_ids and
                    nft.token_id not in hidden_ids
                ):
                    held_rows.append((identifier, *price_columns))
                    held[identifier] = (owner, collection_name)

        main_currency = CachedSettings().main_currency
        prices = self._get_row_prices(
            db=self.db,
            rows=held_rows,
            held_nfts=held_nfts,
            main_currency=main_currency,
        )
        values = {
            identifier: prices[identifier].price * held_nfts[identifier].amount
            for identifier, *_ in held_rows
        }
        # sorted by identifier before, so the ones of equal value keep that order
        shown_ids = sorted(values, key=lambda x: values[x], reverse=True)
        entries_found = len(shown_ids)
        if self.premium is None:
            shown_ids = shown_ids[:FREE_NFT_LIMIT]

        token_ids = {held_nfts[x].token_id for x in shown_ids}
        self.update_metadata(only_tokens=token_ids)
        metadata = get_nft_metadata(token_ids)
        rows: dict[str, NftRow] = {}
        with self.db.conn.read_ctx() as cursor:  # again, for the metadata that was just updated
            for chunk in get_chunks(shown_ids, n=500):
                rows |= {
                    entry[0]: NftRow(*entry) for entry in cursor.execute(
                        'SELECT identifier, owner_address, name, image_url, collection_name '
                        f'FROM nfts WHERE identifier IN ({",".join("?" * len(chunk))})',
                        chunk,
                    )
                }

        contracts = _contracts(held)
        result: defaultdict[ChecksumEvmAddress, list[GalleryNft]] = defaultdict(list)
        for identifier in shown_ids:
            if (row := rows.get(identifier)) is None:
                continue  # its row went away since the first read, as by a delete in between

            # the first read checked the owner, and the metadata may have just set the collection
            held[identifier] = (owner := held[identifier][0], row.collection_name)
            token_metadata = metadata.get(token_id := (held_nft := held_nfts[identifier]).token_id)
            result[owner].append(GalleryNft(
                token_identifier=identifier,
                name=row.name,
                image_url=row.image_url or None,
                permalink=_explorer_link(token_id),
                collection_address=contracts[identifier],
                collection_name=row.collection_name,
                price_in_asset=(price := prices[identifier]).price_in_asset,
                price_asset=price.price_asset,
                price=price.price,
                price_source=price.source,
                amount=held_nft.amount,
                metadata_status=token_metadata.status.name.lower() if token_metadata else None,
                blocked_domain=token_metadata.blocked_host if token_metadata is not None else None,
            ))

        return NFTResult(
            addresses=result,
            collections=_collection_holdings(held, contracts, values, shown=set(shown_ids)),
            entries_found=entries_found,
            entries_limit=FREE_NFT_LIMIT,
        )

    def _get_held_nfts(
            self,
            cursor: DBCursor,
            holders: Collection[ChecksumEvmAddress] | None = None,
    ) -> dict[str, HeldNft]:
        """Returns the identifiers of the NFTs in the nfts table that their owner held on chain
        in the last balance query, with their token and the amount held.

        An NFT that was sold is still in the table, and an ERC721 one can be held by another
        tracked account than the one in the table. With `holders` only the ones that these accounts
        hold are returned.
        """
        amounts: dict[tuple[str, str | None], FVal] = {}
        for (address, held_id), balance in self._get_held_balances(cursor).items():
            if holders is not None and address not in holders:
                continue

            # Of an ERC721 token there is only one. After it moves between tracked accounts it is
            # in the cache of both, until each is queried.
            id_owner = _owner_in_id(held_id, address)
            amounts[held_id, id_owner] = balance if id_owner is not None else ONE

        return {
            identifier: HeldNft(token_id=token_id, amount=amount)
            for identifier, owner_address in cursor.execute(
                'SELECT identifier, owner_address FROM nfts',
            )
            if (
                (token_id := Nft(identifier).to_token_identifier()) is not None and
                (amount := amounts.get((token_id, _owner_in_id(token_id, owner_address)))) is not None  # noqa: E501
            )
        }

    @staticmethod
    def _get_row_prices(
            db: DBHandler,
            rows: list[tuple[str, str, str, int, str | None]],
            held_nfts: dict[str, HeldNft],
            main_currency: Asset,
    ) -> dict[str, NftRowPrice]:
        """Returns the price of each of the given rows (identifier, last price, its asset,
        whether it is manual and where it comes from) of the nfts table.

        It is the price that the balances use for the token of the NFT, so that both show the same
        value, and it is manual if the user set it for either of the two. The price of the row is
        only used if there is none, as for an ignored NFT.
        """
        token_prices = find_held_nft_prices(
            db=db,
            token_ids={held_nfts[identifier].token_id for identifier, *_ in rows},
            to_asset=main_currency,
        )
        # Older versions saved automatic receipt quotes. Ignore them even for the row fallback.
        unpriced_receipts = set()
        price_assets = set()
        for identifier, _, last_price_asset, manual_price, _ in rows:
            if not manual_price and is_protocol_receipt(identifier):
                unpriced_receipts.add(identifier)
            else:
                price_assets.add(Asset(last_price_asset))

        rates = Inquirer.find_prices(
            from_assets=list(price_assets),
            to_asset=main_currency,
        ) if len(price_assets) != 0 else {}
        result = {}
        for identifier, last_price, last_price_asset, manual_price, price_source in rows:
            if identifier in unpriced_receipts:
                price_in_asset = ZERO
            else:
                price_in_asset = deserialize_fval_or_zero(
                    value=last_price, name='price_in_asset', location='nft_tuple',
                )
            price_asset = Asset(last_price_asset)
            row_price = price_in_asset * rates.get(price_asset, ZERO)
            token_price = token_prices.get(held_nfts[identifier].token_id)
            is_manual = bool(manual_price) or (token_price is not None and token_price.is_manual)
            if token_price is None or (token_price.quote is None and token_price.price == row_price):  # noqa: E501
                result[identifier] = NftRowPrice(
                    price_in_asset=price_in_asset,
                    price_asset=price_asset,
                    price=row_price,
                    is_manual=is_manual,
                    source=(
                        None if is_manual or row_price == ZERO else
                        _PRICE_SOURCES.get(price_source) if price_source is not None else None
                    ),
                )
            else:
                quote = token_price.quote or (token_price.price, main_currency)
                result[identifier] = NftRowPrice(
                    *quote,
                    token_price.price,
                    is_manual,
                    None if is_manual or token_price.source is None else _PRICE_SOURCES.get(token_price.source),  # noqa: E501
                )

        return result

    def get_db_nft_balances(self, filter_query: NFTFilterQuery) -> dict[str, Any]:
        """Filters (with `filter_query`) and returns the cached nft balances in the nfts table.
        Only has the NFTs that the accounts set for the module hold on chain. See _get_held_nfts.

        The user can ignore an NFT or exclude it from the valuation both by its own identifier and
        by the one of its token. The table only has the former, so this is not left to the query.
        """
        metadata = self._save_held_nfts()
        with self.db.conn.read_ctx() as cursor:
            held_nfts = self._get_held_nfts(cursor, holders=self._get_queried_addresses(cursor))
            ignored_ids = self.db.get_ignored_asset_ids(cursor)
            excluded_ids = self.db.get_valuation_excluded_asset_ids(cursor)

        shown_ids = [
            identifier for identifier, nft in held_nfts.items()
            if identifier not in excluded_ids and nft.token_id not in excluded_ids
        ]
        filters: list[DBFilter] = []
        for db_filter in filter_query.filters:
            if not isinstance(db_filter, DBIgnoredAssetsFilter):
                filters.append(db_filter)
                continue

            only_ignored = db_filter.operator == 'IN'
            shown_ids = [
                x for x in shown_ids
                if (x in ignored_ids or held_nfts[x].token_id in ignored_ids) is only_ignored
            ]

        filters.append(DBMultiStringFilter(and_op=True, column='identifier', values=shown_ids))
        filter_query = replace(filter_query, filters=filters)
        # the page is limited but the total value is of all the entries, so price all of them
        query, bindings = filter_query.prepare(with_pagination=False)
        with self.db.conn.read_ctx() as cursor:
            rows = cursor.execute(
                'SELECT identifier, last_price, last_price_asset, manual_price, price_source '
                'FROM nfts ' + query,
                bindings,
            ).fetchall()

        prices = self._get_row_prices(
            db=self.db,
            rows=rows,
            held_nfts=held_nfts,
            main_currency=(main_currency := CachedSettings().main_currency),
        )
        usd_rate = ONE if main_currency == A_USD else Inquirer.find_main_currency_price(A_USD)
        with self.db.conn.write_ctx() as write_ctx:
            write_ctx.executemany(
                'UPDATE nfts SET usd_price=? WHERE identifier=?',
                [(
                    float(x.price / usd_rate if usd_rate != ZERO else x.price),
                    identifier,
                ) for identifier, x in prices.items()],
            )  # update the usd price since the consumer of the api always sorts by usd price

        query, bindings = filter_query.prepare()
        with self.db.conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT identifier, name, last_price, last_price_asset, manual_price, is_lp, '
                'image_url, collection_name FROM nfts ' + query,
                bindings,
            )
            entries = [
                _deserialize_nft_from_db(
                    entry=x,
                    row_price=row_price,
                    amount=(held := held_nfts[x[0]]).amount,
                    metadata=metadata.get(held.token_id),
                ) for x in cursor if (row_price := prices.get(x[0])) is not None
            ]

        return {
            'entries': entries,
            'entries_found': len(rows),
            'entries_total': len(held_nfts),
            'total_value': sum((prices[x[0]].price * held_nfts[x[0]].amount for x in rows), ZERO),
        }

    def _remove_unowned_nfts(
            self,
            cursor: DBCursor,
            addresses: set[ChecksumEvmAddress],
            fresh: dict[str, ChecksumEvmAddress],
    ) -> dict[str, str]:
        """Keep holdings and manual ERC1155 prices while replacing stale OpenSea entries.

        OpenSea may miss a current owner or report a new one before the balance query.
        Return the saved identifiers to use for incoming ERC1155s whose contract
        address was stored in lowercase in older profiles.
        """
        holders: dict[tuple[str, str | None], str | None] = {
            (token_id, _owner_in_id(token_id, owner)): None
            for owner, token_id in self._get_held_balances(cursor)
        }
        for identifier, fresh_owner in fresh.items():
            if (token_id := Nft(identifier).to_token_identifier()) is not None:
                holders[token_id, _owner_in_id(token_id, fresh_owner)] = identifier

        aliases = {}
        removed = set()
        quotes: defaultdict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
        for identifier, owner, manual, price, price_asset in cursor.execute(
            'SELECT identifier, owner_address, manual_price, last_price, last_price_asset '
            'FROM nfts',
        ):
            if (token_id := Nft(identifier).to_token_identifier()) is not None:
                if manual and token_id.startswith(NFT_TOKEN_PREFIXES[1]):
                    quotes[token_id][identifier] = (price, price_asset)

                key = (token_id, _owner_in_id(token_id, owner))
                if key in holders:
                    incoming = holders[key]
                    if incoming is None:
                        holders[key] = identifier
                        continue
                    if key[1] is not None and incoming != identifier and incoming in fresh:
                        aliases[incoming] = identifier
                        holders[key] = identifier
                        continue

            if (
                owner in addresses and identifier not in fresh and
                not (manual and is_uniswap_position(identifier))
            ):
                removed.add(identifier)

        if any(not removed.isdisjoint(entries) for entries in quotes.values()):
            module_accounts = self._get_queried_addresses(cursor)
            hidden = self.db.get_ignored_asset_ids(cursor, only_nfts=True)
            hidden.update(self.db.get_valuation_excluded_asset_ids(cursor))
            moved = []
            for (token_id, owner), existing in holders.items():
                if (
                    owner not in module_accounts or
                    (entries := quotes.get(token_id)) is None or
                    removed.isdisjoint(entries) or
                    (existing is None and _get_shown_token(token_id) is None)
                ):
                    continue

                # Keep the original rows when eligibility or the price differs by owner.
                if not hidden.isdisjoint(entries) or len(prices := set(entries.values())) > 1:
                    removed.difference_update(entries)
                    continue

                if (identifier := existing or _nft_identifier(token_id, owner)) not in entries:
                    moved.append((identifier, owner, *prices.pop()))

            self.db.add_asset_identifiers(cursor, [x[0] for x in moved])
            cursor.executemany(
                'INSERT INTO nfts(identifier, owner_address, last_price, last_price_asset, '
                'manual_price, is_lp) VALUES(?, ?, ?, ?, 1, 0) ON CONFLICT(identifier) '
                'DO UPDATE SET last_price=excluded.last_price, '
                'last_price_asset=excluded.last_price_asset, manual_price=1, '
                'price_source=NULL WHERE manual_price=0',
                moved,
            )

        cursor.executemany('DELETE FROM nfts WHERE identifier=?', [(x,) for x in removed])
        return aliases

    def query_balances(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            ignore_cache: bool = True,
    ) -> None:
        """Queries OpenSea for the prices of the NFTs of the given addresses, and saves them to
        the db along with what else it knows of the NFTs. Doesn't return anything.

        The NFTs that are held are known from the chain, so without a key for OpenSea, or if it
        fails, only their prices are not updated. The querying part is protected by a lock.
        """
        with self.db.conn.read_ctx() as cursor:
            accounts = self.db.get_blockchain_accounts(cursor=cursor)
        # Be sure that the only addresses queried already exist in the database. Fix for #4456
        queried_addresses = sorted(set(accounts.eth) & set(addresses))  # Sorting for consistency in tests  # noqa: E501
        try:
            nft_results, _ = self._get_all_nft_data(queried_addresses, ignore_cache=ignore_cache)
        except APIKeyNotAvailable:
            return
        except RemoteError as e:
            log.error('Failed to query the NFTs of OpenSea due to %s', e)
            self.msg_aggregator.add_warning(
                msg='Could not update the prices of your NFTs since the query to OpenSea failed',
                classification=NetworkFailure(record=UserMessageRecord.NFT_PRICE, error=str(e)),
            )
            return

        db_data: list[NFT_DB_WRITE_TUPLE] = []
        sources: dict[str, str] = {}  # identifier -> which price of OpenSea it has
        for address, nfts in nft_results.items():
            for nft in nfts:
                collection_name = nft.collection.name if nft.collection is not None else None
                if is_uniswap_position(nft.token_identifier):
                    continue
                db_data.append((nft.token_identifier, nft.name, str(nft.price_in_asset), nft.price_asset.identifier, False, address, False, nft.image_url, collection_name))  # noqa: E501
                sources[nft.token_identifier] = 'C' if nft.is_floor_price else 'S'

        # Update DB cache
        fresh = {x[0]: x[5] for x in db_data}
        receipts = {x for x in fresh if is_protocol_receipt(x)}
        with self.db.conn.write_ctx() as write_cursor:
            write_cursor.executemany(
                'INSERT OR IGNORE INTO assets(identifier) VALUES(?)',
                [(x,) for x in fresh],
            )
            # Keep the collection and any manual price when OpenSea checksums an old receipt id.
            write_cursor.executemany(
                'UPDATE OR IGNORE nfts SET identifier=? WHERE identifier=?',
                [(x, x.lower()) for x in receipts if x != x.lower()],
            )
            if aliases := self._remove_unowned_nfts(write_cursor, set(queried_addresses), fresh):
                db_data = [(aliases.get(x[0], x[0]), *x[1:]) for x in db_data]
                sources = {aliases.get(k, k): v for k, v in sources.items()}

            # Add new NFTs to the DB cache
            write_cursor.executemany(
                'INSERT OR IGNORE INTO nfts('
                'identifier, name, last_price, last_price_asset, manual_price, owner_address, is_lp, image_url, collection_name, opensea_name, opensea_image_url'  # noqa: E501
                ') VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                [(*x, x[1], x[7]) for x in db_data],
            )

            # Update NFTs that already exist in the cache. First, update everything except price.
            # The shown name and image are then those of the metadata again, if it has them.
            write_cursor.executemany(
                'UPDATE nfts SET name=?, owner_address=?, image_url=?, '
                'collection_name=CASE WHEN ? THEN collection_name ELSE ? END, '
                'opensea_name=?, opensea_image_url=? WHERE identifier=?',
                [(x[1], x[5], x[7], x[0] in receipts, x[8], x[1], x[7], x[0]) for x in db_data],
            )
            # Then, update price where it was not manually input.
            # To preserve user manually input price
            priced: list[tuple[str | None, str | None, str, str]] = []
            unpriced: list[tuple[str | None, str | None, str]] = []
            for entry in db_data:
                if deserialize_fval_or_zero(entry[2], 'price', 'opensea') != ZERO:
                    priced.append((entry[2], entry[3], sources[entry[0]], entry[0]))
                else:
                    unpriced.append((entry[2], entry[3], entry[0]))
            write_cursor.executemany(
                'UPDATE nfts SET last_price=?, last_price_asset=?, price_source=? '
                'WHERE identifier=? AND manual_price=0',
                priced,
            )
            # A zero price of OpenSea is a missing one, so the floor price of the collection stays
            write_cursor.executemany(
                'UPDATE nfts SET last_price=?, last_price_asset=?, price_source=NULL '
                "WHERE identifier=? AND manual_price=0 AND price_source IS NOT 'F'",
                unpriced,
            )

        self._save_held_nfts()

    def get_nfts_with_price(
            self,
            identifier: str | None = None,
            lps_handling: NftLpHandling = NftLpHandling.ALL_NFTS,
            from_asset: Asset | None = None,
            to_asset: Asset | None = None,
            only_with_manual_prices: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Queries database for prices of NFTs.
        When only manual prices are returned the price of the reference asset is not queried.
        If an identifier is provided returns the information related to that identifier only.

        If only_with_manual_prices is set to True then the price is not queried for each nft
        and the price field is set to None.
        """
        filter_query = NFTFilterQuery.make(
            lps_handling=lps_handling,
            nft_id=from_asset.identifier if from_asset is not None else identifier,
            last_price_asset=to_asset,
            only_with_manual_prices=only_with_manual_prices,
        )
        query, bindings = filter_query.prepare()
        query_str = 'SELECT identifier, last_price, last_price_asset, manual_price from nfts ' + query  # noqa: E501

        main_currency = CachedSettings().main_currency
        result = []
        with self.db.conn.read_ctx() as cursor:
            cursor.execute(query_str, bindings)
            for entry in cursor:
                if not entry[3] and is_protocol_receipt(entry[0]):
                    continue

                to_asset_id = entry[2] if entry[2] is not None else A_USD.identifier
                try:
                    target_asset = Asset(to_asset_id).check_existence()
                except UnknownAsset:
                    log.error(
                        f'Unknown asset {to_asset_id} in custom nft price DB table. Ignoring.',
                    )
                    continue

                entry_info = {
                    'asset': entry[0],
                    'manually_input': bool(entry[3]),
                    'price_asset': to_asset_id,
                    'price_in_asset': entry[1],
                    'price': None,
                }

                if only_with_manual_prices is True:
                    # if we don't need the price don't query it
                    result.append(entry_info)
                    continue

                # query the price in main currency and update it in entry_info
                if target_asset != main_currency:
                    try:
                        to_asset_main_currency_price = Inquirer.find_main_currency_price(target_asset)  # noqa: E501
                    except RemoteError as e:
                        log.error(
                            f'Error querying current price of {target_asset} in custom nft '
                            f'price api call due to {e!s}. Ignoring.',
                        )
                        continue
                    if to_asset_main_currency_price == ZERO:
                        log.error(
                            f'Could not find current price for {target_asset} in custom nft '
                            f'price api call. Ignoring.',
                        )
                        continue
                    price = to_asset_main_currency_price * FVal(entry[1])
                else:  # target_asset == main_currency
                    price = entry[1]

                entry_info['price'] = str(price)
                result.append(entry_info)

        return result

    @staticmethod
    def _rows_with_price_of(nft: Asset) -> tuple[str, tuple[str, ...]]:
        """The SQL condition and its bindings for all the rows sharing this NFT price"""
        if (
            (token_id := Nft(nft.identifier).to_token_identifier()) is not None and
            (condition := nft_rows_of_token(token_id)) is not None
        ):
            return condition

        return 'identifier=?', (nft.identifier,)

    def add_nft_with_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
    ) -> bool:
        """
        Only used by rest API add_manual_latest_price

        A token has a single price, so for an ERC1155 token it is set for all of its owners. It
        also replaces a manual price that the user had set for the token itself, which would
        otherwise still be the one in use.

        May raise:
         - InputError
        """
        condition, bindings = self._rows_with_price_of(from_asset)
        with self.db.user_write() as cursor:
            try:
                cursor.execute(
                    'UPDATE nfts SET last_price=?, last_price_asset=?, manual_price=? '
                    f'WHERE {condition}',
                    (str(price), to_asset.identifier, 1, *bindings),
                )
            except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
                raise InputError(f'Failed to write price for {from_asset.identifier} due to {e!s}') from e  # noqa: E501

            if cursor.rowcount == 0:
                raise InputError(f'Failed to write price for {from_asset.identifier}')

        self._delete_own_price_of_token(from_asset)
        return True

    @staticmethod
    def _delete_own_price_of_token(nft: Asset) -> bool:
        """Deletes the manual price that the user set for the token of the given NFT.
        Returns False if there is none."""
        if (
            (token_id := Nft(nft.identifier).to_token_identifier()) is None or
            GlobalDBHandler.get_manual_current_price(token := Asset(token_id)) is None
        ):
            return False

        Inquirer.remove_cache_prices_for_asset(GlobalDBHandler.delete_manual_latest_price(token))
        return True

    def delete_price_for_nft(self, asset: Asset) -> bool:
        """This is only used by rest API delete_manual_latest_price. For an ERC1155 token the price
        of all of its owners is deleted, as add_nft_with_price sets it for all of them.

        The manual price can also be one that was set for the token itself, so that is deleted too.

        May raise:
        - InputError if there is no manual price
        """
        condition, bindings = self._rows_with_price_of(asset)
        with self.db.user_write() as cursor:
            try:
                cursor.execute(
                    'UPDATE nfts SET last_price=?, last_price_asset=?, manual_price=?, '
                    f'price_source=NULL WHERE manual_price=1 AND {condition}',
                    ('0', 'ETH', 0, *bindings),
                )
            except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
                raise InputError(f'Failed to delete price for {asset.identifier} due to {e!s}') from e  # noqa: E501
            deleted_from_module = cursor.rowcount > 0

        if not self._delete_own_price_of_token(asset) and not deleted_from_module:
            raise InputError(f'Not found manual current price to delete for asset {asset.identifier}')  # noqa: E501

        self.apply_saved_floor_prices()
        return True

    # -- Methods following the EthereumModule interface -- #
    def on_account_addition(self, address: ChecksumEvmAddress) -> None:
        pass

    def on_account_removal(self, address: ChecksumEvmAddress) -> None:
        pass

    def deactivate(self) -> None:
        pass
