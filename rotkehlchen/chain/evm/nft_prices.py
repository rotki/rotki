from collections import defaultdict
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.assets.asset import Asset, Nft
from rotkehlchen.chain.ethereum.modules.nft.constants import is_protocol_receipt
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import NFT_DIRECTIVE
from rotkehlchen.constants.resolver import evm_address_to_identifier, tokenid_to_collectible_id
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.types import ChainID, Price, TokenKind

if TYPE_CHECKING:
    from collections.abc import Collection

    from rotkehlchen.db.dbhandler import DBHandler

# The NFT module only knows of NFTs in Ethereum
NFT_TOKEN_PREFIXES: Final = tuple(
    evm_address_to_identifier(address='', chain_id=ChainID.ETHEREUM, token_type=token_kind)
    for token_kind in (TokenKind.ERC721, TokenKind.ERC1155)
)


def nft_rows_of_token(token_id: str) -> tuple[str, tuple[str, ...]] | None:
    """Returns the SQL condition and its bindings that match the entries of the NFT module for the
    given ERC721 or ERC1155 token. There is one for each owner of an ERC1155 token.

    Returns None if the module can't have any entry for it.
    """
    if (
        not token_id.startswith(NFT_TOKEN_PREFIXES) or
        (collectible_id := tokenid_to_collectible_id(token_id)) is None
    ):
        return None

    address = token_id.rsplit(':', maxsplit=1)[-1].split('/', maxsplit=1)[0]
    nft_id = f'{NFT_DIRECTIVE}{address}_{collectible_id}'
    if token_id.startswith(NFT_TOKEN_PREFIXES[0]):
        return 'identifier=?', (nft_id,)

    # Match old lowercase contract addresses without a scan of all NFTs.
    return '(identifier GLOB ? OR identifier GLOB ?)', (
        f'{nft_id}_*', f'{NFT_DIRECTIVE}{address.lower()}_{collectible_id}_*',
    )


def delete_nft_token_manual_price(db: DBHandler, token_id: str) -> bool:
    """Deletes the manual price that the NFT module has for the given token.
    Returns False if there is none."""
    if (condition := nft_rows_of_token(token_id)) is None:
        return False

    with db.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE nfts SET last_price=?, last_price_asset=?, manual_price=0, price_source=NULL '
            f'WHERE manual_price=1 AND {condition[0]}',
            ('0', A_ETH.identifier, *condition[1]),
        )
        return write_cursor.rowcount > 0


class NftTokenPrice(NamedTuple):
    price: Price  # of a single unit
    is_manual: bool
    source: str | None = None  # price_source in the nfts table, of a price that is not manual


def find_nft_token_prices(
        db: DBHandler,
        token_ids: Collection[str],
        to_asset: Asset,
        ignore_cache: bool = False,
        only_cache: bool = False,
) -> dict[str, NftTokenPrice]:
    """Find the prices that the NFT module has for the given ERC721 and ERC1155 tokens.

    The entries of the module are per owner for ERC1155, while a token has a single price. The
    manual prices are preferred and from those that are left the lowest one is used, so that the
    value of the token is not overstated. Without the module only its manual prices are used.
    NFTs that are ignored or excluded from the valuation provide no price, whether the user chose
    the NFT or its token.

    A token that has a manual price of its own is skipped, since that price is what the user chose
    even if it is zero. Callers only see a zero price, which is also what a missing price looks
    like. A manual price of zero in the module is also a price, used before those of OpenSea but
    after the manual prices of other owners. A zero price from OpenSea is a missing one.

    If only_cache is True then the price of the asset an NFT is priced in is not queried.
    Tokens without a price are not in the result.
    """
    excluded_ids = Inquirer.valuation_excluded_ids
    wanted_ids = {
        token_id for token_id in token_ids
        if token_id.startswith(NFT_TOKEN_PREFIXES) and token_id not in excluded_ids
    }
    if len(wanted_ids) != 0:
        wanted_ids -= {asset.identifier for asset in GlobalDBHandler.get_manual_current_prices(
            assets=[Asset(token_id) for token_id in wanted_ids],
        )}
    if len(wanted_ids) == 0:
        return {}

    query = 'SELECT identifier, last_price, last_price_asset, manual_price, price_source FROM nfts'
    if 'nfts' not in CachedSettings().get_settings().active_modules:
        query += ' WHERE manual_price=1'

    quotes: defaultdict[str, list[tuple[FVal, Asset, bool, str | None]]] = defaultdict(list)
    with db.conn.read_ctx() as cursor:
        ignored_ids = db.get_ignored_asset_ids(cursor)
        wanted_ids -= ignored_ids
        for identifier, last_price, last_price_asset, manual_price, source in cursor.execute(query):  # noqa: E501
            if (
                identifier not in excluded_ids and
                identifier not in ignored_ids and
                (token_id := Nft(identifier).to_token_identifier()) in wanted_ids and
                (manual_price == 1 or not is_protocol_receipt(identifier)) and
                ((price := FVal(last_price)) != ZERO or manual_price == 1)
            ):
                quotes[token_id].append((
                    price,
                    Asset(last_price_asset),
                    is_manual := bool(manual_price),
                    None if is_manual else source,
                ))

    if len(quotes) == 0:
        return {}

    # a price of zero is zero in any asset, so it needs no rate
    price_assets = {x[1] for entries in quotes.values() for x in entries if x[0] != ZERO}
    rates: dict[Asset, Price] = {}
    if to_asset in price_assets:
        price_assets.remove(to_asset)
        rates[to_asset] = Price(ONE)

    if only_cache:
        rates.update({
            asset: entry.price for asset in price_assets
            if (entry := Inquirer.get_cached_current_price_entry((asset, to_asset))) is not None
        })
    elif len(price_assets) != 0:
        rates.update(Inquirer.find_prices(
            from_assets=list(price_assets),
            to_asset=to_asset,
            ignore_cache=ignore_cache,
        ))

    return {
        token_id: min(prices, key=lambda x: (not x.is_manual, x.price == ZERO, x.price))
        for token_id, entries in quotes.items()
        if len(prices := [
            NftTokenPrice(price=Price(price * rate), is_manual=is_manual, source=source)
            for price, asset, is_manual, source in entries
            if (rate := rates.get(asset, ZERO)) != ZERO or price == ZERO
        ]) != 0
    }


class HeldNftPrice(NamedTuple):
    price: Price  # of a single unit
    is_manual: bool
    quote: tuple[Price, Asset] | None = None  # the manual price of the token, as the user set it
    source: str | None = None  # price_source in the nfts table, of a price that is not manual


def find_held_nft_prices(
        db: DBHandler,
        token_ids: Collection[str],
        to_asset: Asset,
) -> dict[str, HeldNftPrice]:
    """Find the prices that the balances use for the given tokens of NFTs.

    A token's own price comes first. Only its manual price and the price that the last balance
    query found are used, so that showing the NFTs does not ask the oracles for each of them.
    The price that the last balance query found is of an oracle, since the price of the module
    is only used when there is none and is not cached, so it has no source in the nfts table.
    """
    prices: dict[str, HeldNftPrice] = {}
    for asset, (price_asset, price) in GlobalDBHandler.get_manual_current_prices(
        assets=[Asset(token_id) for token_id in token_ids],
    ).items():
        rate = (
            ONE if price == ZERO or price_asset == to_asset
            else Inquirer.find_price(from_asset=price_asset, to_asset=to_asset)
        )
        prices[asset.identifier] = HeldNftPrice(
            price=Price(price * rate),
            is_manual=True,
            quote=(price, price_asset),
        )

    for token_id in token_ids:
        if (
            token_id not in prices and
            (entry := Inquirer.get_cached_current_price_entry((Asset(token_id), to_asset))) is not None and  # noqa: E501
            entry.price != ZERO
        ):
            prices[token_id] = HeldNftPrice(price=entry.price, is_manual=False)

    prices.update({
        token_id: HeldNftPrice(
            price=nft_price.price,
            is_manual=nft_price.is_manual,
            source=nft_price.source,
        )
        for token_id, nft_price in find_nft_token_prices(
            db=db,
            token_ids=[token_id for token_id in token_ids if token_id not in prices],
            to_asset=to_asset,
        ).items()
    })
    return prices
