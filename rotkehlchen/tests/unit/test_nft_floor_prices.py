"""Tests for the floor prices of NFT collections: what CoinGecko is asked, when, and how they end
up as the prices of the NFTs"""
import json
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest
import requests

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet
from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.evm.nft_floor_prices import (
    FloorStatus,
    get_floor_prices,
    update_floor_prices,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_USD
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.constants.timing import DAY_IN_SECONDS, HOUR_IN_SECONDS, WEEK_IN_SECONDS
from rotkehlchen.db.cache import POSITION_PRICE_PREFIX
from rotkehlchen.db.filtering import NFTFilterQuery
from rotkehlchen.db.settings import CachedSettings, ModifiableDBSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.coingecko import NftFloorPrice
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.inquirer import CachedPriceEntry, Inquirer
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.tests.utils.api import api_url_for, assert_proper_sync_response_with_result
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.tests.utils.nfts import hold_nfts_on_chain
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    SUPPORTED_EVM_CHAINS_TYPE,
    ChainID,
    ChecksumEvmAddress,
    Price,
    SupportedBlockchain,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.externalapis.coingecko import Coingecko

TEST_ACC1 = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
TEST_ACC2 = string_to_evm_address('0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12')


class FakeCoingecko:
    """Answers the floor prices of `prices`. A value that is an exception is raised, and a
    contract that is not in it is not listed."""

    def __init__(self, prices: dict[ChecksumEvmAddress, Any]) -> None:
        self.prices = prices
        self.asked: list[ChecksumEvmAddress] = []

    def nft_floor_price(self, contract_address: ChecksumEvmAddress) -> NftFloorPrice | None:
        self.asked.append(contract_address)
        if isinstance(price := self.prices.get(contract_address), Exception):
            raise price
        return price


def _create_token(
        database: DBHandler,
        token_kind: Any = TokenKind.ERC721,
        **kwargs: Any,
) -> EvmToken:
    return get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        collectible_id='1',
        symbol='APE',
        name='Apes',
        decimals=0,
        **kwargs,
    )


def _nft_id(token: EvmToken, owner: str | None = None) -> str:
    parts = [f'_nft_{token.evm_address}', tokenid_to_collectible_id(token.identifier)]
    return '_'.join(str(x) for x in [*parts, *([owner] if owner is not None else [])])


def test_coingecko_floor_price(coingecko: Coingecko) -> None:
    """Test that the floor price is in ETH if that is the currency of the collection, else in USD,
    that a collection that CoinGecko does not know or that has no floor has none, and that an
    answer that is not the one of a collection is a failure, which keeps the known price"""
    eth, usd, unknown, no_floor, zero, broken, empty, no_floor_key, bad_floor = (make_evm_address() for _ in range(9))  # noqa: E501
    answers: dict[str, tuple[int, Any]] = {
        eth: (200, {'native_currency': 'ethereum', 'floor_price': {'native_currency': 5.97, 'usd': 8745.06}}),  # noqa: E501
        usd: (200, {'native_currency': 'apecoin', 'floor_price': {'native_currency': 1000, 'usd': 300}}),  # noqa: E501
        unknown: (HTTPStatus.NOT_FOUND, {'error': 'nft collection not found'}),
        no_floor: (200, {'native_currency': 'ethereum', 'floor_price': None}),
        zero: (200, {'native_currency': 'ethereum', 'floor_price': {'native_currency': 0, 'usd': 0}}),  # noqa: E501
        broken: (200, {'native_currency': 'ethereum', 'floor_price': {'native_currency': 'a lot'}}),  # noqa: E501
        empty: (200, []),
        no_floor_key: (200, {'native_currency': 'ethereum'}),
        bad_floor: (200, {'native_currency': 'ethereum', 'floor_price': '5.97'}),
    }

    def get(url: str, **_: Any) -> Mock:
        assert url.startswith('https://api.coingecko.com/api/v3/nfts/ethereum/contract/')
        status, data = answers[url.rsplit('/', maxsplit=1)[1]]
        return Mock(status_code=status, text=json.dumps(data), url=url)

    with (
        patch.object(coingecko, '_rate_limiter'),
        patch.object(coingecko.session, 'get', side_effect=get),
    ):
        assert coingecko.nft_floor_price(eth) == NftFloorPrice(price=FVal('5.97'), asset=A_ETH)
        assert coingecko.nft_floor_price(usd) == NftFloorPrice(price=FVal(300), asset=A_USD)
        for contract in (unknown, no_floor, zero):
            assert coingecko.nft_floor_price(contract) is None
        for contract in (broken, empty, no_floor_key, bad_floor):
            with pytest.raises(RemoteError) as error:
                coingecko.nft_floor_price(contract)
            assert error.value.cause == FailureCause.BAD_DATA


def test_when_floor_prices_are_asked(globaldb: Any, freezer: Any) -> None:  # pylint: disable=unused-argument
    """Test that listed collections are asked again after a day, unlisted ones after a week and
    failed ones after a wait that doubles, that a failure keeps the known price, that the limit
    is kept, and that a rate limit ends the run"""
    freezer.move_to('2026-01-01 00:00:00')
    listed, unlisted, failing = (make_evm_address() for _ in range(3))
    # of contracts asked about at the same time, the one first in order is asked first
    rate_limited, waiting = sorted(make_evm_address() for _ in range(2))
    floor = NftFloorPrice(price=FVal(2), asset=A_ETH)
    coingecko = FakeCoingecko({listed: floor, failing: floor})
    contracts = {listed, unlisted, failing}
    assert update_floor_prices(coingecko, contracts, limit=2) == 2  # type: ignore[arg-type]
    assert update_floor_prices(coingecko, contracts, limit=2) == 1  # type: ignore[arg-type]
    assert sorted(coingecko.asked) == sorted(contracts)
    saved = get_floor_prices(contracts)
    assert {x: y.status for x, y in saved.items()} == {
        listed: FloorStatus.LISTED, unlisted: FloorStatus.UNLISTED, failing: FloorStatus.LISTED,
    }
    assert (saved[listed].price, saved[listed].asset) == (FVal(2), A_ETH)

    coingecko.prices[failing] = RemoteError('down', cause=FailureCause.NETWORK)
    freezer.tick(DAY_IN_SECONDS)
    coingecko.asked.clear()
    update_floor_prices(coingecko, contracts, limit=10)  # type: ignore[arg-type]
    assert sorted(coingecko.asked) == sorted({listed, failing})
    saved = get_floor_prices(contracts)
    assert (saved[failing].status, saved[failing].failures) == (FloorStatus.FAILED, 1)
    assert (saved[failing].price, saved[failing].asset) == (FVal(2), A_ETH)

    for wait, failures in ((HOUR_IN_SECONDS, 2), (2 * HOUR_IN_SECONDS, 3)):
        freezer.tick(wait - 1)
        coingecko.asked.clear()
        update_floor_prices(coingecko, {failing}, limit=10)  # type: ignore[arg-type]
        assert coingecko.asked == []
        freezer.tick(1)
        update_floor_prices(coingecko, {failing}, limit=10)  # type: ignore[arg-type]
        assert coingecko.asked == [failing]
        assert get_floor_prices({failing})[failing].failures == failures

    freezer.tick(WEEK_IN_SECONDS)
    coingecko.asked.clear()
    update_floor_prices(coingecko, {unlisted}, limit=10)  # type: ignore[arg-type]
    assert coingecko.asked == [unlisted]

    coingecko.prices[rate_limited] = RemoteError('slow down', cause=FailureCause.RATE_LIMITED)
    coingecko.asked.clear()
    update_floor_prices(coingecko, {rate_limited, waiting}, limit=10)  # type: ignore[arg-type]
    assert coingecko.asked == [rate_limited]
    assert waiting not in get_floor_prices({waiting})


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
def test_floor_prices_of_held_nfts(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
        freezer: Any,
) -> None:
    """Test that only the held ERC721 NFTs that have no other price get the floor price of their
    collection, that CoinGecko is not asked for the others, that OpenSea replaces a floor price
    and nothing replaces a manual one, and that the floor price goes when the collection does"""
    freezer.move_to('2026-01-01 00:00:00')
    database = blockchain.database
    ape, unlisted, of_opensea, manual = (_create_token(database) for _ in range(4))
    shared = _create_token(database, TokenKind.ERC1155)
    spam, ignored, excluded = _create_token(database, protocol=SPAM_PROTOCOL), _create_token(database), _create_token(database)  # noqa: E501
    tokens = (ape, unlisted, of_opensea, manual, shared, spam, ignored, excluded)
    held = {_nft_id(x, TEST_ACC1 if x == shared else None): TEST_ACC1 for x in tokens}
    hold_nfts_on_chain(database, held)
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    nfts._save_held_nfts()
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, ignored)
        database.add_asset_identifiers(write_cursor, [_nft_id(excluded)])
        database.add_valuation_excluded_assets(write_cursor, [_nft_id(excluded)])
        write_cursor.execute(
            "UPDATE nfts SET last_price='3', price_source='O' WHERE identifier=?",
            (_nft_id(of_opensea),),
        )
    nfts.add_nft_with_price(from_asset=Asset(_nft_id(manual)), to_asset=A_ETH, price=Price(ONE))

    coingecko = FakeCoingecko({
        x.evm_address: NftFloorPrice(price=FVal('5.97'), asset=A_ETH)
        for x in tokens if x != unlisted
    })
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert set(coingecko.asked) == {ape.evm_address, unlisted.evm_address}

    def prices() -> dict[str, tuple[FVal, str | None]]:
        return {
            x['id']: (x['price_in_asset'], x['price_source'])
            for x in nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
        }

    assert prices() == {  # the balances leave out the excluded ones
        _nft_id(ape): (FVal('5.97'), 'floor'),
        _nft_id(unlisted): (ZERO, None),
        _nft_id(of_opensea): (FVal(3), 'opensea'),
        _nft_id(manual): (ONE, None),
        _nft_id(shared, TEST_ACC1): (ZERO, None),
        _nft_id(ignored): (ZERO, None),
    }
    gallery = nfts.get_all_info([TEST_ACC1], ignore_cache=True)
    assert {x.token_identifier for x in gallery.addresses[TEST_ACC1] if x.price_source == 'floor'} == {_nft_id(ape)}  # noqa: E501

    # OpenSea without a price keeps the floor price, and with one replaces it, saying which one
    for opensea_price, is_floor_price, expected in (
            (ZERO, False, (FVal('5.97'), 'floor')),
            (FVal(4), False, (FVal(4), 'opensea_last_sale')),
            (FVal(5), True, (FVal(5), 'opensea_floor')),
    ):
        of_ape = Mock(token_identifier=_nft_id(ape), collection=None, price_in_asset=opensea_price, price_asset=A_ETH, image_url=None, is_floor_price=is_floor_price)  # noqa: E501
        of_ape.name = 'Ape'
        with patch.object(nfts, '_get_all_nft_data', return_value=({TEST_ACC1: [of_ape]}, 1)):
            nfts.query_balances([TEST_ACC1])
        assert prices()[_nft_id(ape)] == expected

    # a manual price replaces the floor price, which is back as soon as it is deleted
    with database.user_write() as write_cursor:
        write_cursor.execute(
            "UPDATE nfts SET last_price='0', price_source=NULL WHERE identifier=?",
            (_nft_id(ape),),
        )
    nfts.add_nft_with_price(from_asset=Asset(_nft_id(ape)), to_asset=A_ETH, price=Price(FVal(10)))
    freezer.tick(DAY_IN_SECONDS)
    coingecko.asked.clear()
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert coingecko.asked == []  # the ape has a manual price, and unlisted ones wait a week
    assert prices()[_nft_id(ape)] == (FVal(10), None)
    nfts.delete_price_for_nft(Asset(_nft_id(ape)))
    assert prices()[_nft_id(ape)] == (FVal('5.97'), 'floor')

    # without CoinGecko as an oracle it is not asked, and the floor prices go
    coingecko.asked.clear()
    with database.user_write() as write_cursor:
        database.set_settings(write_cursor, ModifiableDBSettings(
            current_price_oracles=[CurrentPriceOracle.DEFILLAMA],
        ))
    freezer.tick(WEEK_IN_SECONDS)
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert coingecko.asked == []
    assert prices()[_nft_id(ape)] == (ZERO, None)
    with database.user_write() as write_cursor:
        database.set_settings(write_cursor, ModifiableDBSettings(
            current_price_oracles=[CurrentPriceOracle.COINGECKO],
        ))

    # a floor price goes when the collection is no longer listed
    freezer.tick(DAY_IN_SECONDS)
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert prices()[_nft_id(ape)] == (FVal('5.97'), 'floor')
    del coingecko.prices[ape.evm_address]
    freezer.tick(DAY_IN_SECONDS)
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert prices()[_nft_id(ape)] == (ZERO, None)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
@pytest.mark.parametrize(('cached_price', 'expected'), [
    (None, (FVal(6000), 'opensea_last_sale')),  # the last sale on OpenSea
    (FVal(7000), (FVal(7000), None)),  # an oracle priced the token in the balance query
])
def test_shared_erc1155_price_keeps_its_source(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
        cached_price: FVal | None,
        expected: tuple[FVal, str | None],
) -> None:
    """Test that both owners of an ERC1155 token that OpenSea priced for only one of them show
    where the price comes from, and that a price of an oracle is not said to be of OpenSea"""
    database = blockchain.database
    with database.user_write() as write_cursor:
        database.set_settings(write_cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
    shared = _create_token(database, TokenKind.ERC1155)
    hold_nfts_on_chain(database, {
        _nft_id(shared, TEST_ACC1): TEST_ACC1,
        _nft_id(shared, TEST_ACC2): TEST_ACC2,
    })
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    nfts._save_held_nfts()
    with database.user_write() as write_cursor:
        write_cursor.execute(
            "UPDATE nfts SET last_price='6000', last_price_asset='USD', price_source='S' "
            'WHERE identifier=?',
            (_nft_id(shared, TEST_ACC1),),
        )
    if cached_price is not None:
        Inquirer.set_cached_price(
            cache_key=(Asset(shared.identifier), CachedSettings().main_currency),
            cached_price=CachedPriceEntry(
                price=Price(cached_price),
                time=ts_now(),
                oracle=CurrentPriceOracle.BLOCKCHAIN,
            ),
        )

    entries = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
    assert {x['id']: (x['price'], x['price_source'], x['manually_input']) for x in entries} == {
        _nft_id(shared, owner): (*expected, False) for owner in (TEST_ACC1, TEST_ACC2)
    }


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
def test_floor_prices_are_not_edits_of_the_user(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
        freezer: Any,
) -> None:
    """Test that refreshing the floor prices does not make the DB look newer for premium sync,
    whether there are no NFTs or the floor price is the same, and only writes when it changes"""
    freezer.move_to('2026-01-01 00:00:00')
    database = blockchain.database
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    coingecko = FakeCoingecko({})
    with database.conn.read_ctx() as cursor:
        last_write = database.get_setting(cursor, 'last_write_ts')

    freezer.tick(HOUR_IN_SECONDS)
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') == last_write  # no NFTs

    ape = _create_token(database)
    hold_nfts_on_chain(database, {_nft_id(ape): TEST_ACC1})
    with database.conn.read_ctx() as cursor:
        last_write = database.get_setting(cursor, 'last_write_ts')
    coingecko.prices[ape.evm_address] = NftFloorPrice(price=FVal(2), asset=A_ETH)
    freezer.tick(HOUR_IN_SECONDS)
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') == last_write  # newly detected NFT
    with patch.object(database.conn, 'write_ctx', wraps=database.conn.write_ctx) as write_ctx:
        freezer.tick(DAY_IN_SECONDS)
        nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert len(coingecko.asked) == 2
    assert write_ctx.call_count == 0  # the floor price is the same
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') == last_write

    entries = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
    assert [(x['price_in_asset'], x['price_source']) for x in entries] == [(FVal(2), 'floor')]
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') == last_write  # sorting price cache


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
@pytest.mark.parametrize('manual_price', [ZERO, FVal(3)])
def test_no_floor_price_for_a_token_with_a_manual_price(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
        manual_price: FVal,
) -> None:
    """Test that CoinGecko is not asked about the collection of an NFT whose token has a manual
    price, also of zero, so that it does not learn which collections the user holds"""
    database = blockchain.database
    ape = _create_token(database)
    hold_nfts_on_chain(database, {_nft_id(ape): TEST_ACC1})
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    GlobalDBHandler.add_manual_latest_price(
        from_asset=Asset(ape.identifier),
        to_asset=A_ETH,
        price=Price(manual_price),
    )
    coingecko = FakeCoingecko({ape.evm_address: NftFloorPrice(price=FVal(2), asset=A_ETH)})
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert coingecko.asked == []


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
def test_floor_price_back_after_token_price_is_deleted(
        rotkehlchen_api_server: APIServer,
        inquirer: Any,  # pylint: disable=unused-argument
) -> None:
    """Test that deleting the manual price of an NFT's token, which replaced the one of the NFT,
    gives the NFT the saved floor price of its collection again"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    ape = _create_token(rotki.data.db)
    hold_nfts_on_chain(rotki.data.db, {_nft_id(ape): TEST_ACC1})
    nfts = rotki.chains_aggregator.get_module('nfts')
    assert nfts is not None
    coingecko = FakeCoingecko({ape.evm_address: NftFloorPrice(price=FVal(2), asset=A_ETH)})
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    nfts.add_nft_with_price(from_asset=Asset(_nft_id(ape)), to_asset=A_ETH, price=Price(ONE))

    for method, body in (
        ('put', {'from_asset': ape.identifier, 'to_asset': 'ETH', 'price': '3'}),
        ('delete', {'asset': ape.identifier}),
    ):
        response = getattr(requests, method)(
            api_url_for(rotkehlchen_api_server, 'latestassetspriceresource'),
            json=body,
        )
        assert_proper_sync_response_with_result(response)

    entries = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
    assert [(x['price_in_asset'], x['price_source'], x['manually_input']) for x in entries] == [
        (FVal(2), 'floor', False),
    ]


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize(('chain', 'protocol', 'contract'), [
    (SupportedBlockchain.ETHEREUM, 'uniswap-v3', '0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
    (SupportedBlockchain.ETHEREUM, 'uniswap-v4', '0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e'),
    (SupportedBlockchain.POLYGON_POS, 'quickswap-v3', '0x8eF88E4c7CfbbaC1C163f7eddd4B578792201de6'),  # noqa: E501
    (SupportedBlockchain.BASE, 'quickswap-v4', '0x84715977598247125C3D6E2e85370d1F6fDA1eaF'),
    (SupportedBlockchain.OPTIMISM, 'velodrome', '0x416b433906b1B72FA758e166e239c43d68dC6F29'),
    (SupportedBlockchain.BASE, 'aerodrome', '0x827922686190790b37229fd06084350E74485b72'),
])
def test_cached_position_price(
        blockchain: ChainsAggregator,
        chain: SUPPORTED_EVM_CHAINS_TYPE,
        protocol: str,
        contract: str,
) -> None:
    """Keep a successful on-chain quote across logins, without querying the collection."""
    assert (nfts := blockchain.get_module('nfts')) is not None
    token = get_or_create_evm_token(
        userdb=blockchain.database,
        evm_address=string_to_evm_address(contract),
        chain_id=chain.to_chain_id(),
        token_kind=TokenKind.ERC721,
        collectible_id='7',
        symbol='LP',
        name='Position',
        decimals=0,
        protocol=protocol,
    )
    Inquirer.set_cached_price(
        cache_key=(token, CachedSettings().main_currency),
        cached_price=CachedPriceEntry(
            price=Price(FVal(500)),
            time=ts_now(),
            oracle=CurrentPriceOracle.BLOCKCHAIN,
        ),
    )
    blockchain.balances.get(chain)[TEST_ACC1].assets[token][protocol] = Balance(
        amount=ONE,
        value=FVal(500),
    )
    blockchain._update_blockchain_balances_cache(chain)
    coingecko = FakeCoingecko({})
    nfts.update_floor_prices(coingecko)  # type: ignore[arg-type]
    assert coingecko.asked == []

    def cached_balance() -> Balance:
        update = blockchain.get_balances_update(
            chain=chain,
            from_cache=True,
            only_cache=True,
        )
        balance = update.per_account.get(chain)[TEST_ACC1].assets[token][protocol]
        assert update.totals.assets[token][protocol] == balance
        return balance

    expected = Balance(amount=ONE, value=FVal(500))
    assert cached_balance() == expected
    Inquirer.remove_cache_prices_for_asset({token})
    assert cached_balance() == expected
    with patch.object(Inquirer, 'valuation_excluded_ids', frozenset({token.identifier})):
        assert cached_balance() == Balance(amount=ONE)

    # A new balance query with no quote must not resurrect the previous price.
    blockchain.balances.get(chain)[TEST_ACC1].assets[token][protocol] = Balance(amount=ONE)
    blockchain._update_blockchain_balances_cache(chain)
    assert cached_balance() == Balance(amount=ONE)
    GlobalDBHandler.add_manual_latest_price(token, CachedSettings().main_currency, Price(FVal(42)))
    assert cached_balance() == Balance(amount=ONE, value=FVal(42))


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('recipient_first', [True, False])
@pytest.mark.parametrize('new_price', [FVal(780), ZERO])
@pytest.mark.parametrize('redetect', [False, True])
def test_transferred_position_price(
        blockchain: ChainsAggregator,
        recipient_first: bool,
        new_price: FVal,
        redetect: bool,
) -> None:
    """The recipient's last quote must survive a separate refresh of the previous owner."""
    token = get_or_create_evm_token(
        userdb=blockchain.database,
        evm_address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='7',
        symbol='LP',
        name='Position',
        decimals=0,
        protocol=(protocol := 'uniswap-v3'),
    )
    chain = SupportedBlockchain.ETHEREUM

    def refresh(address: ChecksumEvmAddress, price: FVal | None) -> None:
        sheet = BalanceSheet()
        sheet.assets[A_ETH]['blockchain'] = Balance(amount=ONE)
        if price is not None:
            sheet.assets[token][protocol] = Balance(amount=ONE, value=price)
            Inquirer.set_cached_price(
                cache_key=(token, CachedSettings().main_currency),
                cached_price=CachedPriceEntry(
                    price=Price(price),
                    time=ts_now(),
                    oracle=CurrentPriceOracle.BLOCKCHAIN,
                ),
            )
        with patch.object(blockchain, 'query_eth_balances', return_value={address: sheet}):
            blockchain.query_balances(blockchain=chain, addresses=[address])
        Inquirer.remove_cache_prices_for_asset({token})

    def remove_position(address: ChecksumEvmAddress) -> None:
        if not redetect:
            refresh(address, None)
            return

        with blockchain.database.user_write() as cursor:
            blockchain.database.save_tokens_for_address(
                write_cursor=cursor, address=address, blockchain=chain, tokens=[token],
            )
            blockchain.database.set_blockchain_detected_token_balances_cache(
                write_cursor=cursor,
                blockchain=chain,
                balances_per_address={address: {}},
                failed_detection_addresses=set(),
                queried_assets=(),
                queried_nfts={address: {token.identifier}},
                unknown_nfts={},
                observed_at=ts_now(),
            )

    def cached_balance(address: ChecksumEvmAddress) -> Balance:
        update = blockchain.get_balances_update(chain=chain, from_cache=True, only_cache=True)
        return update.per_account.eth[address].assets[token][protocol]

    refresh(TEST_ACC1, FVal(500))
    with blockchain.database.user_write() as cursor:  # Existing profiles have ownerless quotes.
        cursor.execute(
            'UPDATE key_value_cache SET value=? WHERE name=?',
            (f'500:{CachedSettings().main_currency.identifier}',
             f'{POSITION_PRICE_PREFIX}{token.identifier}'),
        )
        assert cursor.rowcount == 1
    assert cached_balance(TEST_ACC1) == Balance(amount=ONE, value=FVal(500))
    if recipient_first is False:
        remove_position(TEST_ACC1)
    refresh(TEST_ACC2, new_price)
    assert cached_balance(TEST_ACC2) == (expected := Balance(amount=ONE, value=new_price))
    if recipient_first:
        remove_position(TEST_ACC1)
        assert cached_balance(TEST_ACC2) == expected

    remove_position(TEST_ACC2)
    with blockchain.database.conn.read_ctx() as cursor:
        assert token.identifier not in blockchain.database.get_cached_position_prices(
            cursor=cursor,
            currency=CachedSettings().main_currency,
        )


def test_position_contracts_match_frontend() -> None:
    """Offline snapshots and the frontend must classify the same managers as positions."""
    from rotkehlchen.chain.evm.liquidity_positions import POSITION_CONTRACTS

    catalog = (
        Path(__file__).parents[3] / 'frontend/app/src/modules/assets/liquidity-positions.json'
    )
    assert json.loads(catalog.read_text()) == sorted(POSITION_CONTRACTS)
