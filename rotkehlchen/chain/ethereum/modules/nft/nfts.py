import logging
from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.assets.asset import Asset, Nft
from rotkehlchen.chain.evm.nft_prices import (
    NFT_TOKEN_PREFIXES,
    find_held_nft_prices,
    nft_rows_of_token,
)
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_USD
from rotkehlchen.db.filtering import (
    DBFilter,
    DBIgnoredAssetsFilter,
    DBMultiStringFilter,
    NFTFilterQuery,
)
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.externalapis.opensea import NFT, Opensea
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_fval_or_zero
from rotkehlchen.types import ChecksumEvmAddress, Price, SupportedBlockchain
from rotkehlchen.utils.interfaces import EthereumModule
from rotkehlchen.utils.mixins.cacheable import CacheableMixIn, cache_response_timewise_immutable
from rotkehlchen.utils.mixins.lockable import LockableQueryMixIn, protect_with_lock

from .constants import FREE_NFT_LIMIT
from .structures import NftLpHandling, NFTResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.premium.premium import Premium
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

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


class HeldNft(NamedTuple):
    token_id: str
    amount: FVal


class NftRowPrice(NamedTuple):
    price_in_asset: FVal
    price_asset: Asset
    price: FVal  # in the main currency
    is_manual: bool


def _deserialize_nft_from_db(
        entry: NFT_DB_READ_TUPLE,
        row_price: NftRowPrice,
        amount: FVal,
) -> dict[str, Any]:
    """From a db tuple extract the information required by the API for an NFT.
    The given prices are for a single unit, of which the owner has `amount`.
    """
    return {
        'id': entry[0],
        'name': entry[1],
        'price_in_asset': row_price.price_in_asset,
        'price_asset': row_price.price_asset,
        'manually_input': row_price.is_manual,
        'is_lp': bool(entry[5]),
        'image_url': entry[6],
        'price': row_price.price,
        'collection_name': entry[7],
        'amount': amount,
    }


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

    def get_all_info(
            self,
            addresses: list[ChecksumEvmAddress],
            ignore_cache: bool,
    ) -> NFTResult:
        """Gets info for all NFTs of the given addresses.
        Used by rest API get_nfts.

        Returns a tuple with:
        - Mapping of addresses to list of NFTs
        - Total NFTs found - integer
        - Limit for free NFTs - integer

        May raise:
        - RemoteError
        """
        result, total_nfts_num = self._get_all_nft_data(addresses, ignore_cache=ignore_cache)
        # the filtering happens outside `_get_all_nft_data` to avoid invalidating the cache on
        # every addition/removal to ignored nfts
        result = self._filter_ignored_nfts(result)

        return NFTResult(
            addresses=result,
            entries_found=total_nfts_num,
            entries_limit=FREE_NFT_LIMIT,
        )

    def _get_held_nfts(self, cursor: DBCursor) -> dict[str, HeldNft]:
        """Returns the identifiers of the NFTs in the nfts table that their owner held on chain
        in the last balance query, with their token and the amount held.

        The table is only as fresh as the last OpenSea query, so an NFT sold since then is
        still in it. For the same reason an ERC721 NFT can be held by another tracked account than
        the one in the table.
        """
        amounts: defaultdict[tuple[str | None, str], FVal] = defaultdict(FVal)
        for address, asset, amount in cursor.execute(
            'SELECT address, asset, amount FROM blockchain_balances_cache WHERE blockchain=? '
            'AND category=? AND (asset GLOB ? OR asset GLOB ?)',
            (
                SupportedBlockchain.ETHEREUM.serialize(),
                BalanceType.ASSET.serialize_for_db(),
                *(f'{prefix}*' for prefix in NFT_TOKEN_PREFIXES),
            ),
        ):
            if not asset.startswith(NFT_TOKEN_PREFIXES[0]):
                amounts[address, asset] += FVal(amount)
            elif FVal(amount) != ZERO:
                # There is only one, so it has None as its owner and is not summed. After it moves
                # between tracked accounts it is in the cache of both, until each is queried.
                amounts[None, asset] = ONE

        return {
            identifier: HeldNft(token_id=token_id, amount=amount)
            for identifier, owner_address in cursor.execute(
                'SELECT identifier, owner_address FROM nfts',
            )
            if (
                (token_id := Nft(identifier).to_token_identifier()) is not None and
                (amount := amounts.get((
                    None if token_id.startswith(NFT_TOKEN_PREFIXES[0]) else owner_address,
                    token_id,
                ), ZERO)) != ZERO
            )
        }

    @staticmethod
    def _get_row_prices(
            db: DBHandler,
            rows: list[tuple[str, str, str, int]],
            held_nfts: dict[str, HeldNft],
            main_currency: Asset,
    ) -> dict[str, NftRowPrice]:
        """Returns the price of each of the given rows (identifier, last price, its asset and
        whether it is manual) of the nfts table.

        It is the price that the balances use for the token of the NFT, so that both show the same
        value, and it is manual if the user set it for either of the two. The price of the row is
        only used if there is none, as for an ignored NFT.
        """
        token_prices = find_held_nft_prices(
            db=db,
            token_ids={held_nfts[identifier].token_id for identifier, _, _, _ in rows},
            to_asset=main_currency,
        )
        rates = Inquirer.find_prices(
            from_assets=list({Asset(price_asset) for _, _, price_asset, _ in rows}),
            to_asset=main_currency,
        ) if len(rows) != 0 else {}
        result = {}
        for identifier, last_price, last_price_asset, manual_price in rows:
            price_in_asset = deserialize_fval_or_zero(value=last_price, name='price_in_asset', location='nft_tuple')  # noqa: E501
            price_asset = Asset(last_price_asset)
            row_price = price_in_asset * rates.get(price_asset, ZERO)
            token_price = token_prices.get(held_nfts[identifier].token_id)
            is_manual = bool(manual_price) or (token_price is not None and token_price.is_manual)
            if token_price is None or (token_price.quote is None and token_price.price == row_price):  # noqa: E501
                result[identifier] = NftRowPrice(price_in_asset, price_asset, row_price, is_manual)
            else:
                quote = token_price.quote or (token_price.price, main_currency)
                result[identifier] = NftRowPrice(*quote, token_price.price, is_manual)

        return result

    def get_db_nft_balances(self, filter_query: NFTFilterQuery) -> dict[str, Any]:
        """Filters (with `filter_query`) and returns the cached nft balances in the nfts table.
        Only has the NFTs that are held on chain. See _get_held_nfts.

        The user can ignore an NFT or exclude it from the valuation both by its own identifier and
        by the one of its token. The table only has the former, so this is not left to the query.
        """
        with self.db.conn.read_ctx() as cursor:
            held_nfts = self._get_held_nfts(cursor)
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
                'SELECT identifier, last_price, last_price_asset, manual_price FROM nfts ' + query,
                bindings,
            ).fetchall()

        prices = self._get_row_prices(
            db=self.db,
            rows=rows,
            held_nfts=held_nfts,
            main_currency=(main_currency := CachedSettings().main_currency),
        )
        usd_rate = ONE if main_currency == A_USD else Inquirer.find_main_currency_price(A_USD)
        with self.db.user_write() as write_ctx:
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
                    amount=held_nfts[x[0]].amount,
                ) for x in cursor if (row_price := prices.get(x[0])) is not None
            ]

        return {
            'entries': entries,
            'entries_found': len(rows),
            'entries_total': len(held_nfts),
            'total_value': sum((prices[x[0]].price * held_nfts[x[0]].amount for x in rows), ZERO),
        }

    def query_balances(
            self,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> None:
        """Queries NFT balances for the specified addresses and saves them to the db.
        Doesn't return anything. The actual opensea querying part is protected by a lock.

        May raise:
        - RemoteError
        """
        with self.db.conn.read_ctx() as cursor:
            accounts = self.db.get_blockchain_accounts(cursor=cursor)
        # Be sure that the only addresses queried already exist in the database. Fix for #4456
        queried_addresses = sorted(set(accounts.eth) & set(addresses))  # Sorting for consistency in tests  # noqa: E501
        nft_results, _ = self._get_all_nft_data(queried_addresses, ignore_cache=True)
        db_data: list[NFT_DB_WRITE_TUPLE] = []
        for address, nfts in nft_results.items():
            for nft in nfts:
                collection_name = nft.collection.name if nft.collection is not None else None
                if collection_name == 'Uniswap V3 Positions':  # skip all uniswap v3 positions - they are handled by UniswapV3Balances now.  # noqa: E501
                    continue
                db_data.append((nft.token_identifier, nft.name, str(nft.price_in_asset), nft.price_asset.identifier, False, address, False, nft.image_url, collection_name))  # noqa: E501

        # Update DB cache
        fresh_nfts_identifiers = [x[0] for x in db_data]
        with self.db.user_write() as write_cursor:
            # Remove NFTs that the user no longer owns from the DB cache
            write_cursor.execute(
                f'DELETE FROM nfts WHERE owner_address IN '
                f'({",".join("?" * len(addresses))}) AND identifier NOT IN '
                f'({",".join("?" * len(fresh_nfts_identifiers))})',
                tuple(addresses) + tuple(fresh_nfts_identifiers),
            )

            # Add new NFTs to the DB cache
            write_cursor.executemany(
                'INSERT OR IGNORE INTO assets(identifier) VALUES(?)',
                [(x,) for x in fresh_nfts_identifiers],
            )
            write_cursor.executemany(
                'INSERT OR IGNORE INTO nfts('
                'identifier, name, last_price, last_price_asset, manual_price, owner_address, is_lp, image_url, collection_name'  # noqa: E501
                ') VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
                db_data,
            )

            # Update NFTs that already exist in the cache. First, update everything except price
            write_cursor.executemany(
                'UPDATE nfts SET name=?, owner_address=?, image_url=?, collection_name=? '
                'WHERE identifier=?',
                [(x[1], x[5], x[7], x[8], x[0]) for x in db_data],
            )
            # Then, update price where it was not manually input.
            # To preserve user manually input price
            write_cursor.executemany(
                'UPDATE nfts SET last_price=?, last_price_asset=? '
                'WHERE identifier=? AND manual_price=0',
                [(x[2], x[3], x[0]) for x in db_data],
            )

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
    def _rows_with_price_of(nft: Asset) -> tuple[str, str]:
        """The SQL condition and its binding for the rows that share the price of the given NFT"""
        if (
            (token_id := Nft(nft.identifier).to_token_identifier()) is not None and
            (condition := nft_rows_of_token(token_id)) is not None
        ):
            return condition

        return 'identifier=?', nft.identifier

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
        condition, binding = self._rows_with_price_of(from_asset)
        with self.db.user_write() as cursor:
            try:
                cursor.execute(
                    'UPDATE nfts SET last_price=?, last_price_asset=?, manual_price=? '
                    f'WHERE {condition}',
                    (str(price), to_asset.identifier, 1, binding),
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
        condition, binding = self._rows_with_price_of(asset)
        with self.db.user_write() as cursor:
            try:
                cursor.execute(
                    'UPDATE nfts SET last_price=?, last_price_asset=?, manual_price=? '
                    f'WHERE manual_price=1 AND {condition}',
                    ('0', 'ETH', 0, binding),
                )
            except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
                raise InputError(f'Failed to delete price for {asset.identifier} due to {e!s}') from e  # noqa: E501
            deleted_from_module = cursor.rowcount > 0

        if not self._delete_own_price_of_token(asset) and not deleted_from_module:
            raise InputError(f'Not found manual current price to delete for asset {asset.identifier}')  # noqa: E501

        return True

    def _filter_ignored_nfts(self, nfts_data: dict[ChecksumEvmAddress, list[NFT]]) -> dict[ChecksumEvmAddress, list[NFT]]:  # noqa: E501
        """Remove ignored NFTs from NFTs data."""
        with self.db.conn.read_ctx() as cursor:
            ignored_nft_ids = self.db.get_ignored_asset_ids(cursor=cursor, only_nfts=True)

        for address, nfts in nfts_data.items():
            nfts_data[address] = [x for x in nfts if x.token_identifier not in ignored_nft_ids]

        return nfts_data

    # -- Methods following the EthereumModule interface -- #
    def on_account_addition(self, address: ChecksumEvmAddress) -> None:
        pass

    def on_account_removal(self, address: ChecksumEvmAddress) -> None:
        pass

    def deactivate(self) -> None:
        pass
