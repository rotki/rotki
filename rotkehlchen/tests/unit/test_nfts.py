from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.accounting.structures.balance import Balance
from rotkehlchen.assets.asset import Asset, EvmToken, Nft
from rotkehlchen.assets.ignored_assets_handling import IgnoredAssetsHandling
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.balances import BlockchainBalancesUpdate
from rotkehlchen.chain.evm.constants import CRYPTOPUNKS_ADDRESS
from rotkehlchen.chain.evm.nft_prices import (
    delete_nft_token_manual_price,
    find_nft_token_prices,
)
from rotkehlchen.chain.evm.tokens import (
    ERC721OwnershipResult,
    NftBalancesResult,
    query_owned_erc721_tokens,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL, ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_EUR, A_USD, A_USDC
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.filtering import NFTFilterQuery
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.constants import LOCATION_TOTAL
from rotkehlchen.tests.utils.constants import DEFAULT_TESTS_MAIN_CURRENCY
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.tests.utils.nfts import hold_nfts_on_chain
from rotkehlchen.types import (
    EVM_TOKEN_KINDS_TYPE,
    SPAM_PROTOCOL,
    ChainID,
    ChecksumEvmAddress,
    Price,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.evm.tokens import EvmTokens
    from rotkehlchen.db.drivers.sqlite import DBCursor

TEST_ACC1 = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')  # yabir.eth
TEST_ACC2 = string_to_evm_address('0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12')  # lefteris.eth
OPENSEA_STOREFRONT = string_to_evm_address('0x495f947276749Ce646f68AC8c248420045cb7b5e')  # ERC1155
PENGUIN_7535 = Asset('eip155:1/erc721:0x524cAB2ec69124574082676e6F654a18df49A048/7535')


def _add_nft_module_entry(
        write_cursor: DBCursor,
        nft_id: str,
        owner_address: ChecksumEvmAddress,
        usd_price: str,
) -> None:
    """Store an NFT in the nfts table as if the NFT module had queried it"""
    write_cursor.execute('INSERT INTO assets(identifier) VALUES(?)', (nft_id,))
    write_cursor.execute(
        'INSERT INTO nfts(identifier, name, last_price, last_price_asset, manual_price, '
        'owner_address, is_lp) VALUES(?, ?, ?, ?, ?, ?, ?)',
        (nft_id, 'Pudgy Penguin', usd_price, A_USD.identifier, 0, owner_address, 0),
    )


def _queried_tokens(
        tokens: EvmTokens,
        address: ChecksumEvmAddress,
) -> tuple[dict[ChecksumEvmAddress, list[EvmToken]], list[tuple[ChecksumEvmAddress, EvmToken]]]:
    """Query the token balances of the address without querying the chain.

    Returns the tokens sent to the balanceOf query and the ones sent to the ownerOf query.
    """
    with (
        patch('rotkehlchen.chain.evm.tokens.generate_multicall_chunks', return_value=[]) as chunks_mock,  # noqa: E501
        patch(
            'rotkehlchen.chain.evm.tokens.query_owned_erc721_tokens',
            return_value=ERC721OwnershipResult(owned=set(), failed=set(), reverted=set()),
        ) as ownership_mock,
    ):
        tokens.query_tokens_for_addresses(addresses=[address])

    return (
        chunks_mock.call_args.kwargs['addresses_to_tokens'],
        ownership_mock.call_args.kwargs['candidates'],
    )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_addresses_queried_for_nfts(blockchain):
    """Tests that nfts are only queried for addresses stored in the database preventing the
    IntegrityError described in https://github.com/rotki/rotki/issues/4456
    """
    nft_module = blockchain.get_module('nfts')
    nft_module.query_balances(addresses=[TEST_ACC1, TEST_ACC2])
    with blockchain.database.conn.read_ctx() as cursor:
        hold_nfts_on_chain(blockchain.database, dict(cursor.execute(
            'SELECT identifier, owner_address FROM nfts',
        ).fetchall()))
    balances = nft_module.get_db_nft_balances(filter_query=NFTFilterQuery.make())['entries']
    assert any(x['name'] == 'yabir.eth' for x in balances)


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x1143fd695a33ac740C84B93fd57f1f8396C1Af05']])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_nfts_floor_prices(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
):
    """Test that if the floor price is given in something else than ETH we correctly
    represent it.
    """
    nft_module = blockchain.get_module('nfts')
    assert nft_module is not None
    nfts = nft_module.opensea.get_account_nfts(ethereum_accounts[0])
    assert len(nfts) == 1
    assert nfts[0].collection is not None
    assert nfts[0].collection.floor_price == FVal(599)
    assert nfts[0].collection.floor_price_asset == Asset('eip155:137/erc20:0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174')  # USDC.e on polygon # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 3600}])
def test_nfts_of_collection_without_floor_price(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
):
    """Test that the NFTs of a collection with a zero floor price are not dropped.

    Opensea's collection stats no longer contain average_price, and a collection
    without listings, like GasHawk NFTs here, has a floor_price of 0.0.
    """
    nft_module = blockchain.get_module('nfts')
    assert nft_module is not None
    nfts = nft_module.opensea.get_account_nfts(ethereum_accounts[0])
    assert len(nfts) == 3
    gashawk = next(
        nft for nft in nfts
        if nft.collection is not None and nft.collection.name == 'GasHawk NFTs'
    )
    assert gashawk.collection is not None
    assert gashawk.collection.floor_price is None
    assert gashawk.price_in_asset == ZERO


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{
    (A_USDC, DEFAULT_TESTS_MAIN_CURRENCY): ONE,
    (A_ETH, DEFAULT_TESTS_MAIN_CURRENCY): FVal(3600),
}])
def test_sorting_nfts(blockchain: ChainsAggregator):
    """Test that if we have NFTs priced using different currencies then they are properly sorted
    by usd price when queried from the database.
    Regression test for https://github.com/rotki/rotki/issues/8022
    """
    with blockchain.database.user_write() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO assets(identifier) VALUES(?)',
            (
                ('_nft_0xfd9d8036f899ed5a9fd8cac7968e5f24d3db2a64_1_0xc37b40ABdB939635068d3c5f13E7faF686F03B65',),
                ('_nft_0x57f1887a8bf19b14fc0df6fd9b2acc9af147ea85_26612040215479394739615825115912800930061094786769410446114278812336794170041',),
            ),
        )
        write_cursor.executemany(
            'INSERT INTO nfts (identifier, name, last_price, last_price_asset, '
            'manual_price, owner_address, is_lp, image_url, '
            'collection_name, usd_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            [
                ('_nft_0xfd9d8036f899ed5a9fd8cac7968e5f24d3db2a64_1_0xc37b40ABdB939635068d3c5f13E7faF686F03B65', 'GasHawk Nest NFT', '1', 'ETH', '0', '0xc37b40ABdB939635068d3c5f13E7faF686F03B65', '0', 'https://ipfs.io/ipfs/bafkreiadpakefxttuc5ry74hoswmlcp7ju5tq25lyghw2epa64u4nag3k4', 'GasHawk NFTs', '0.0'),  # noqa: E501
                ('_nft_0x57f1887a8bf19b14fc0df6fd9b2acc9af147ea85_26612040215479394739615825115912800930061094786769410446114278812336794170041', 'yabir.eth', '20', 'eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48', '1', '0xc37b40ABdB939635068d3c5f13E7faF686F03B65', '0', 'https://metadata.ens.domains/mainnet/0x57f1887a8bf19b14fc0df6fd9b2acc9af147ea85/0x3ad5e1887ef8024efa6d5070ccfda4868783a5343e1089e47fda9b4f7ce4f2b9/image', 'ENS: Ethereum Name Service', '0.0'),  # noqa: E501
            ],
        )

        nft_ids = [row[0] for row in write_cursor.execute('SELECT identifier FROM nfts')]

    hold_nfts_on_chain(blockchain.database, dict.fromkeys(nft_ids, TEST_ACC1))
    nft_module = blockchain.get_module('nfts')
    balances = nft_module.get_db_nft_balances(filter_query=NFTFilterQuery.make(order_by_rules=[('usd_price', False)]))['entries']  # type: ignore  # noqa: E501
    assert balances[0]['id'] == '_nft_0xfd9d8036f899ed5a9fd8cac7968e5f24d3db2a64_1_0xc37b40ABdB939635068d3c5f13E7faF686F03B65'  # gashawk with higher price first # noqa: E501
    assert balances[1]['id'] == '_nft_0x57f1887a8bf19b14fc0df6fd9b2acc9af147ea85_26612040215479394739615825115912800930061094786769410446114278812336794170041'  # noqa: E501

    with blockchain.database.user_write() as write_cursor:
        blockchain.database.add_valuation_excluded_assets(write_cursor, [balances[0]['id']])

    assert nft_module is not None
    result = nft_module.get_db_nft_balances(filter_query=NFTFilterQuery.make(limit=1))
    assert [entry['id'] for entry in result['entries']] == [balances[1]['id']]
    assert result['entries_found'] == 1
    assert result['total_value'] == balances[1]['price']


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xA2a6D337e042009EbAC0f0c398Fef08Dc1074f19']])
@pytest.mark.freeze_time('2026-01-01 00:00:00 GMT')
@pytest.mark.parametrize('gnosis_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_duplicate_balances(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts,
        gnosis_accounts,
        allow_gnosis_etherscan: None,
):
    """Checks that an NFT that both the chain and the NFT module know of is once in the balances,
    as its on chain token."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    blockchain = rotki.chains_aggregator
    nft_token = get_or_create_evm_token(  # penguins NFT
        userdb=blockchain.database,
        evm_address=string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
    )
    gnosis_pay_nft_token = get_or_create_evm_token(  # gnosis OG NFT
        userdb=blockchain.database,
        evm_address=string_to_evm_address('0x88997988a6A5aAF29BA973d298D276FE75fb69ab'),
        chain_id=ChainID.GNOSIS,
        token_kind=TokenKind.ERC721,
    )
    with blockchain.database.user_write() as write_cursor:
        blockchain.database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=ethereum_accounts[0],
            blockchain=blockchain.ethereum.node_inquirer.chain_id.to_blockchain(),
            tokens=[nft_token],
        )
        blockchain.database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=gnosis_accounts[0],
            blockchain=blockchain.gnosis.node_inquirer.chain_id.to_blockchain(),
            tokens=[gnosis_pay_nft_token],
        )
    nft_module = blockchain.get_module('nfts')
    assert nft_module is not None
    nft_module.query_balances(addresses=ethereum_accounts)
    with (
        patch.object(blockchain.ethereum.tokens, '_get_nft_module_candidates', return_value={}),
        patch.object(
            blockchain.ethereum.tokens,
            '_get_multicall_token_balances',
            return_value={ethereum_accounts[0]: {nft_token: ONE}},
        ),
    ):
        balances = rotki.query_balances()

    assert balances['assets'][nft_token]['amount'] == ONE
    assert Asset('_nft_0x524cAB2ec69124574082676e6F654a18df49A048_7535') not in balances['assets']
    assert Asset('eip155:100/erc721:0x88997988a6A5aAF29BA973d298D276FE75fb69ab') in balances['assets']  # noqa: E501


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_add_and_delete_nft_custom_price(blockchain: ChainsAggregator):
    """Test that adding and deleting a custom price for an NFT works correctly.

    Regression test: delete_price_for_nft used to set last_price and last_price_asset to NULL,
    which violated the NOT NULL constraints added in the v43-to-v44 DB upgrade.
    """
    nft_id = '_nft_0x524cAB2ec69124574082676e6F654a18df49A048_7535'
    with blockchain.database.user_write() as write_cursor:
        write_cursor.execute('INSERT INTO assets(identifier) VALUES(?)', (nft_id,))
        write_cursor.execute(
            'INSERT INTO nfts (identifier, name, last_price, last_price_asset, '
            'manual_price, owner_address, is_lp, image_url, '
            'collection_name, usd_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (nft_id, 'Test NFT', '0', 'ETH', 0, TEST_ACC1, 0, '', 'Test Collection', 0.0),
        )

    nft_module = blockchain.get_module('nfts')
    assert nft_module is not None
    assert nft_module.add_nft_with_price(  # set a custom price
        from_asset=(nft_asset := Asset(nft_id)),
        to_asset=A_ETH,
        price=Price(FVal('1.5')),
    ) is True
    with blockchain.database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT last_price, last_price_asset, manual_price FROM nfts WHERE identifier=?',
            (nft_id,),
        ).fetchone() == ('1.5', 'ETH', 1)

    # delete the custom price (this used to fail with NOT NULL constraint)
    assert nft_module.delete_price_for_nft(asset=nft_asset) is True
    with blockchain.database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT last_price, last_price_asset, manual_price FROM nfts WHERE identifier=?',
            (nft_id,),
        ).fetchone() == ('0', 'ETH', 0)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('module_active', [True, False])
def test_nft_module_excludes_no_tokens(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        module_active: bool,
) -> None:
    """The NFTs that the NFT module has stored exclude no token from the token balance query,
    since only the chain tells what an account owns.

    Regression test for https://github.com/rotki/rotki/issues/13295 and
    https://github.com/rotki/rotki/issues/13340
    """
    db = blockchain.database
    penguins = string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048')
    tokens = [get_or_create_evm_token(
        userdb=db,
        evm_address=penguins,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id=collectible_id,
    ) for collectible_id in (None, '7535')]
    with db.user_write() as write_cursor:
        db.save_tokens_for_address(
            write_cursor=write_cursor,
            address=(user_address := ethereum_accounts[0]),
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=tokens,
        )
        _add_nft_module_entry(
            write_cursor=write_cursor,
            nft_id=f'_nft_{penguins}_7535',
            owner_address=user_address,
            usd_price='3',
        )
        db.set_settings(write_cursor, ModifiableDBSettings(
            active_modules=['nfts'] if module_active else [],
        ))

    # #7535 is checked on its own with ownerOf and the collection token with balanceOf
    assert _queried_tokens(blockchain.ethereum.tokens, user_address) == (
        {user_address: [tokens[0]]},
        [(user_address, tokens[1])],
    )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xA2a6D337e042009EbAC0f0c398Fef08Dc1074f19']])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize(('mocked_current_prices', 'expected_value'), [
    ({(PENGUIN_7535, DEFAULT_TESTS_MAIN_CURRENCY): ZERO, (A_ETH, DEFAULT_TESTS_MAIN_CURRENCY): FVal(3)}, FVal(6)),  # noqa: E501
    ({(PENGUIN_7535, DEFAULT_TESTS_MAIN_CURRENCY): FVal(5), (A_ETH, DEFAULT_TESTS_MAIN_CURRENCY): FVal(3)}, FVal(5)),  # noqa: E501
])
def test_disabled_nft_module_keeps_nft_in_balances(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        expected_value: FVal,
) -> None:
    """Regression test for https://github.com/rotki/rotki/issues/13340

    After the NFT module is disabled, an NFT that token detection found is counted once in
    the balances. Its value comes from the manual price set for it in the NFT module, unless
    its ERC721 token has a price of its own, such as a manual price set after disabling.
    The account is the owner of #7535, so the recorded ownerOf query counts it.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    nft_token = get_or_create_evm_token(
        userdb=rotki.data.db,
        evm_address=string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='7535',
    )
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.save_tokens_for_address(
            write_cursor=write_cursor,
            address=(user_address := ethereum_accounts[0]),
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[nft_token],
        )
        _add_nft_module_entry(
            write_cursor=write_cursor,
            nft_id=(nft_id := f'_nft_{nft_token.evm_address}_7535'),
            owner_address=user_address,
            usd_price='0',
        )

    assert (nft_module := rotki.chains_aggregator.get_module('nfts')) is not None
    nft_module.add_nft_with_price(from_asset=Asset(nft_id), to_asset=A_ETH, price=Price(FVal(2)))
    rotki.set_settings(ModifiableDBSettings(active_modules=[]))

    # saving the snapshot would query the main currency's USD rate online
    with patch.object(rotki.data.db, 'should_save_balances', return_value=False):
        assets = rotki.query_balances()['assets']

    assert assets[nft_token]['amount'] == ONE
    assert assets[nft_token]['value'] == expected_value
    assert Asset(nft_id) not in assets


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_nft_module_adds_nothing_to_balances(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """The balances have the NFTs that are in the chain balances, valued there. The entries of
    the NFT module are not added to them, so one that was sold does not count."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    penguins = string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048')
    with rotki.data.db.user_write() as write_cursor:
        for nft_id in (held_id := f'_nft_{penguins}_7535', sold_id := f'_nft_{penguins}_7536'):
            _add_nft_module_entry(
                write_cursor=write_cursor,
                nft_id=nft_id,
                owner_address=ethereum_accounts[0],
                usd_price='3',
            )

    account = rotki.chains_aggregator.balances.eth[ethereum_accounts[0]]
    account.assets[held_token := get_or_create_evm_token(
        userdb=rotki.data.db,
        evm_address=penguins,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='7535',
    )][DEFAULT_BALANCE_LABEL] = Balance(amount=ONE, value=FVal(5))
    with patch.object(
        rotki.chains_aggregator,
        'query_balances',
        return_value=BlockchainBalancesUpdate(
            given_chain=None,
            per_account=rotki.chains_aggregator.balances,
            totals=account,
        ),
    ):
        assets = rotki.query_balances()['assets']

    assert assets[held_token]['value'] == FVal(5)
    assert Asset(held_id) not in assets
    assert Asset(sold_id) not in assets
    assert Asset(f'eip155:1/erc721:{penguins}/7536') not in assets


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_USD: ONE, (A_USD, A_EUR): ONE}])
def test_only_held_nfts_are_in_nft_balances(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """The NFT balances only have the NFTs that were held in the last balance query, and their
    total value counts all units of an ERC1155 token. An ERC721 NFT that was moved to another
    tracked account since the module was last queried is still held, but the units of an ERC1155
    token are of their own account."""
    address, other_address = ethereum_accounts
    penguins = '0x524cAB2ec69124574082676e6F654a18df49A048'
    with blockchain.database.user_write() as write_cursor:
        for nft_id, price in (
                (held_erc721 := f'_nft_{penguins}_7535', '3'),
                (moved_erc721 := f'_nft_{penguins}_7536', '4'),
                (f'_nft_{penguins}_7537', '100'),
                (held_erc1155 := f'_nft_{OPENSEA_STOREFRONT}_1_{address}', '2'),
                (moved_erc1155 := f'_nft_{OPENSEA_STOREFRONT}_2_{address}', '100'),
        ):
            _add_nft_module_entry(write_cursor, nft_id, address, price)

    hold_nfts_on_chain(blockchain.database, {
        held_erc721: address,
        moved_erc721: other_address,
        moved_erc1155: other_address,
    })
    # the account that it moved from has not been queried since, so it is in the cache of both
    hold_nfts_on_chain(blockchain.database, {moved_erc721: address})
    hold_nfts_on_chain(blockchain.database, {held_erc1155: address}, amount=FVal(5))
    assert (nft_module := blockchain.get_module('nfts')) is not None
    result = nft_module.get_db_nft_balances(filter_query=NFTFilterQuery.make())
    assert {x['id']: (x['amount'], x['price_in_asset']) for x in result['entries']} == {
        held_erc721: (ONE, FVal(3)),
        moved_erc721: (ONE, FVal(4)),
        held_erc1155: (FVal(5), FVal(2)),
        # not in the module before, with the price of its token
        f'_nft_{OPENSEA_STOREFRONT}_2_{other_address}': (ONE, FVal(100)),
    }
    assert result['entries_found'] == result['entries_total'] == 4
    assert result['total_value'] == FVal(117)  # 3 + 4 + 5 * 2 + 100


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{(A_ETH, A_USD): FVal(3), (A_USD, A_USD): ONE}])
def test_nft_balances_have_the_price_of_the_token(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """The NFT balances use the price that the balances have for the token of each NFT, and only
    without any the one of the row. Setting a price for an NFT makes it the one of its token."""
    db, (owner, other_owner) = blockchain.database, ethereum_accounts
    penguins = string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048')
    own_price, own_zero, ignored = (f'_nft_{penguins}_{x}' for x in (1, 2, 3))
    first_store, second_store = (f'_nft_{OPENSEA_STOREFRONT}_1_{x}' for x in ethereum_accounts)
    with db.user_write() as write_cursor:
        for nft_id, address, price in (
                (own_price, owner, '4'),
                (own_zero, owner, '4'),
                (ignored, owner, '4'),
                (first_store, owner, '4'),
                (second_store, other_owner, '2'),
        ):
            _add_nft_module_entry(write_cursor, nft_id, address, price)
        db.add_to_ignored_assets(write_cursor, Asset(ignored))
        db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_USD.resolve_to_asset_with_oracles()))  # noqa: E501

    for collectible_id, price_asset, price in (('1', A_ETH, '2'), ('2', A_USD, '0')):
        GlobalDBHandler.add_manual_latest_price(
            from_asset=get_or_create_evm_token(
                userdb=db,
                evm_address=penguins,
                chain_id=ChainID.ETHEREUM,
                token_kind=TokenKind.ERC721,
                collectible_id=collectible_id,
            ),
            to_asset=price_asset,
            price=Price(FVal(price)),
        )

    hold_nfts_on_chain(db, {
        own_price: owner,
        own_zero: owner,
        ignored: owner,
        first_store: owner,
        second_store: other_owner,
    })
    assert (nft_module := blockchain.get_module('nfts')) is not None

    def get_prices() -> dict[str, FVal]:
        result = nft_module.get_db_nft_balances(filter_query=NFTFilterQuery.make())
        prices = {x['id']: x['price'] for x in result['entries']}
        assert result['total_value'] == sum(prices.values())
        return prices

    assert get_prices() == {
        own_price: FVal(6),
        own_zero: ZERO,
        ignored: FVal(4),
        first_store: FVal(2),
        second_store: FVal(2),
    }

    # The price set for the NFT replaces the one of its token, and is for all owners of an ERC1155
    nft_module.add_nft_with_price(Asset(own_price), A_USD, Price(FVal(7)))
    nft_module.add_nft_with_price(Asset(first_store), A_USD, Price(FVal(9)))
    prices = get_prices()
    assert prices[own_price] == FVal(7)
    assert prices[first_store] == prices[second_store] == FVal(9)

    # and it can also be deleted through the token
    for token_id in (
        f'eip155:1/erc721:{penguins}/1',
        f'eip155:1/erc1155:{OPENSEA_STOREFRONT}/1',
    ):
        assert delete_nft_token_manual_price(db, token_id) is True
        assert delete_nft_token_manual_price(db, token_id) is False
    prices = get_prices()
    assert prices[own_price] == prices[first_store] == prices[second_store] == ZERO
    assert prices[ignored] == FVal(4)
    assert delete_nft_token_manual_price(db, A_USDC.identifier) is False


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{(A_ETH, A_USD): FVal(3), (A_USD, A_USD): ONE}])
def test_manual_price_of_the_token_is_the_one_of_its_nft(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """A manual price of the token is shown as the manual price of the NFT, in the asset it was set
    in, and can be deleted through the NFT. That leaves the price of OpenSea as it was."""
    db, address, nft_id = blockchain.database, ethereum_accounts[0], '_nft_0x524cAB2ec69124574082676e6F654a18df49A048_7535'  # noqa: E501
    with db.user_write() as write_cursor:
        _add_nft_module_entry(write_cursor, nft_id, address, '6')
        db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_USD.resolve_to_asset_with_oracles()))  # noqa: E501
    get_or_create_evm_token(
        userdb=db,
        evm_address=string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='7535',
    )
    hold_nfts_on_chain(db, {nft_id: address})
    assert (nft_module := blockchain.get_module('nfts')) is not None

    def get_price() -> tuple[FVal, Asset, FVal, bool]:
        entry = nft_module.get_db_nft_balances(filter_query=NFTFilterQuery.make())['entries'][0]
        return entry['price_in_asset'], entry['price_asset'], entry['price'], entry['manually_input']  # noqa: E501

    assert get_price() == (FVal(6), A_USD, FVal(6), False)
    for price, value in ((FVal(5), FVal(15)), (FVal(2), FVal(6))):  # the last as in OpenSea
        GlobalDBHandler.add_manual_latest_price(PENGUIN_7535, A_ETH, Price(price))
        assert get_price() == (price, A_ETH, value, True)

    assert nft_module.delete_price_for_nft(Asset(nft_id)) is True
    assert GlobalDBHandler.get_manual_current_price(PENGUIN_7535) is None
    assert get_price() == (FVal(6), A_USD, FVal(6), False)
    with pytest.raises(InputError):
        nft_module.delete_price_for_nft(Asset(nft_id))


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{(A_USD, A_USD): ONE}])
def test_hiding_the_token_hides_its_nft(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Ignoring the token of an NFT or excluding it from the valuation does the same to the NFT"""
    db, address = blockchain.database, ethereum_accounts[0]
    penguins = '0x524cAB2ec69124574082676e6F654a18df49A048'
    nft_id, other_id = (f'_nft_{penguins}_{x}' for x in (1, 2))
    token_id = f'eip155:1/erc721:{penguins}/1'
    with db.user_write() as write_cursor:
        for identifier, price in ((nft_id, '25'), (other_id, '3')):
            _add_nft_module_entry(write_cursor, identifier, address, price)
        db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_USD.resolve_to_asset_with_oracles()))  # noqa: E501
    hold_nfts_on_chain(db, {nft_id: address, other_id: address})
    assert (nft_module := blockchain.get_module('nfts')) is not None

    def get_shown(handling: IgnoredAssetsHandling) -> tuple[set[str], FVal]:
        result = nft_module.get_db_nft_balances(
            filter_query=NFTFilterQuery.make(ignored_assets_handling=handling),
        )
        assert result['entries_found'] == len(result['entries'])
        assert result['entries_total'] == 2
        return {x['id'] for x in result['entries']}, result['total_value']

    assert get_shown(IgnoredAssetsHandling.EXCLUDE) == ({nft_id, other_id}, FVal(28))
    with db.user_write() as write_cursor:
        db.add_valuation_excluded_assets(write_cursor, [token_id])
    for handling in (IgnoredAssetsHandling.EXCLUDE, IgnoredAssetsHandling.NONE):
        assert get_shown(handling) == ({other_id}, FVal(3))

    with db.user_write() as write_cursor:
        db.remove_valuation_excluded_assets(write_cursor, [token_id])
    assert find_nft_token_prices(db, [token_id], to_asset=A_USD) == {
        token_id: (FVal(25), False, None),
    }
    with db.user_write() as write_cursor:
        db.add_to_ignored_assets(write_cursor, Asset(token_id))

    assert get_shown(IgnoredAssetsHandling.EXCLUDE) == ({other_id}, FVal(3))
    assert get_shown(IgnoredAssetsHandling.SHOW_ONLY) == ({nft_id}, FVal(25))
    assert get_shown(IgnoredAssetsHandling.NONE) == ({nft_id, other_id}, FVal(28))
    assert find_nft_token_prices(db, [token_id], to_asset=A_USD) == {}


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
def test_tokens_of_nfts_skips_unrelated_collectibles(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Checking a second ERC1155 owner should only resolve the requested collectibles."""
    db, (owner, other) = blockchain.database, ethereum_accounts
    with db.user_write() as cursor:
        for token_id in range(25):
            _add_nft_module_entry(cursor, f'_nft_{OPENSEA_STOREFRONT}_{token_id}_{owner}', owner, '1')  # noqa: E501
        _add_nft_module_entry(cursor, f'_nft_{str(OPENSEA_STOREFRONT).lower()}_2_{other}', other, '1')  # noqa: E501

    with (
        db.conn.read_ctx() as cursor,
        patch.object(Nft, 'to_token_identifier', autospec=True, side_effect=Nft.to_token_identifier) as resolve,  # noqa: E501
    ):
        assert db.get_tokens_of_nfts(cursor, {
            f'_nft_{OPENSEA_STOREFRONT}_1_{owner}',
            f'_nft_{OPENSEA_STOREFRONT}_2_{owner}',
        }) == {f'eip155:1/erc1155:{OPENSEA_STOREFRONT}/1'}
        assert resolve.call_count <= 3


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
def test_tokens_of_nfts(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """What the user asks for an NFT applies to its token, unless another owner has an NFT of the
    same ERC1155 token. The net value leaves out the tokens of the ignored NFTs."""
    db, (owner, other_owner) = blockchain.database, ethereum_accounts
    penguins = '0x524cAB2ec69124574082676e6F654a18df49A048'
    erc721 = f'_nft_{penguins}_1'
    first_store, second_store = (f'_nft_{OPENSEA_STOREFRONT}_1_{x}' for x in ethereum_accounts)
    token = f'eip155:1/erc721:{penguins}/1'
    store_token = f'eip155:1/erc1155:{OPENSEA_STOREFRONT}/1'
    with db.user_write() as write_cursor:
        for nft_id, address in (
                (erc721, owner), (first_store, owner), (second_store, other_owner),
        ):
            _add_nft_module_entry(write_cursor, nft_id, address, '1')
        db.add_asset_identifiers(write_cursor, [token, store_token])
        write_cursor.executemany(
            'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
            'VALUES (?, ?, ?, ?, ?)',
            [('A', 1, token, '1', '5'), ('A', 1, store_token, '1', '7')],
        )
        write_cursor.execute(
            'INSERT INTO timed_location_data(timestamp, location, usd_value) VALUES (?, ?, ?)',
            (1, LOCATION_TOTAL, '20'),
        )

    for ignored, expected_tokens, expected_value in (
        ((), set(), 20),
        ((erc721, A_USDC.identifier), {token}, 15),
        ((first_store,), {token}, 15),
        ((second_store,), {token, store_token}, 8),
    ):
        with db.user_write() as write_cursor:
            for identifier in ignored:
                db.add_to_ignored_assets(write_cursor, Asset(identifier))
        with db.conn.read_ctx() as cursor:
            ignored_ids = db.get_ignored_asset_ids(cursor)
            assert db.get_tokens_of_nfts(cursor, ignored_ids) == expected_tokens
        assert [FVal(x) for x in db.get_netvalue_data(Timestamp(0))[1]] == [FVal(expected_value)]


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{(A_ETH, A_USD): FVal(3)}])
def test_find_nft_token_prices(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Manual prices are preferred to the ones of OpenSea, whatever they are, and then the lowest
    one is used. Without the module only manual prices are used. NFTs that are ignored, excluded
    from the valuation or without a price provide none. A manual price of zero is a price, both
    in the module and for the token itself."""
    db, storefront = blockchain.database, OPENSEA_STOREFRONT
    owner, other_owner = ethereum_accounts
    with db.user_write() as write_cursor:
        for collectible_id, address, price in (
                ('1', owner, '4'), ('1', other_owner, '2'),
                ('2', owner, '4'), ('2', other_owner, '2'),
                ('3', owner, '4'),
                ('4', owner, '4'),
                ('5', owner, '0'),
                ('6', owner, '0'), ('6', other_owner, '2'),
                ('7', owner, '4'),
        ):
            _add_nft_module_entry(
                write_cursor=write_cursor,
                nft_id=f'_nft_{storefront}_{collectible_id}_{address}',
                owner_address=address,
                usd_price=price,
            )
        write_cursor.execute(
            'UPDATE nfts SET manual_price=1, last_price_asset=? WHERE identifier=?',
            ('ETH', f'_nft_{storefront}_2_{owner}'),
        )
        write_cursor.execute(  # an asset without a rate, since zero does not need one
            'UPDATE nfts SET manual_price=1, last_price_asset=? WHERE identifier=?',
            (A_USDC.identifier, f'_nft_{storefront}_6_{owner}'),
        )
        db.add_to_ignored_assets(write_cursor, Asset(f'_nft_{storefront}_3_{owner}'))

    token_ids = [f'eip155:1/erc1155:{storefront}/{x}' for x in range(1, 9)]
    first, second, manual_zero, own_zero = (token_ids[x] for x in (0, 1, 5, 6))
    get_or_create_evm_token(
        userdb=db,
        evm_address=OPENSEA_STOREFRONT,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id='7',
        decimals=0,
    )
    GlobalDBHandler.add_manual_latest_price(Asset(own_zero), A_USD, Price(ZERO))
    token_ids.append(A_USDC.identifier)
    with patch.object(
        Inquirer,
        'valuation_excluded_ids',
        frozenset({f'_nft_{storefront}_4_{owner}'}),
    ):
        assert find_nft_token_prices(db, token_ids, to_asset=A_USD) == {
            first: (FVal(2), False, None),
            second: (FVal(12), True, None),
            manual_zero: (ZERO, True, None),
        }
        with db.user_write() as write_cursor:
            db.set_settings(write_cursor, ModifiableDBSettings(active_modules=[]))

        assert find_nft_token_prices(db, token_ids, to_asset=A_USD) == {
            second: (FVal(12), True, None),
            manual_zero: (ZERO, True, None),
        }


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_USD: ONE}])
def test_cached_balances_use_nft_module_price(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """All units of an ERC1155 token in the cached balances are valued at the price that the NFT
    module has for it, as the balance query does."""
    db, address = blockchain.database, ethereum_accounts[0]
    get_or_create_evm_token(
        userdb=db,
        evm_address=OPENSEA_STOREFRONT,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id='1',
        decimals=0,
    )
    nft_id = f'_nft_{OPENSEA_STOREFRONT}_1_{address}'
    with db.user_write() as write_cursor:
        _add_nft_module_entry(write_cursor, nft_id, address, '2')
        db.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
            value=ts_now(),
            blockchain=SupportedBlockchain.ETHEREUM.serialize(),
        )
        db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_USD.resolve_to_asset_with_oracles()))  # noqa: E501

    hold_nfts_on_chain(db, {nft_id: address}, amount=FVal(5))
    token = Asset(f'eip155:1/erc1155:{OPENSEA_STOREFRONT}/1')
    for value in (FVal(10), ZERO):
        balances = blockchain.get_balances_update(
            chain=SupportedBlockchain.ETHEREUM,
            from_cache=True,
        ).per_account.eth[address].assets
        assert balances[token] == {DEFAULT_BALANCE_LABEL: Balance(amount=FVal(5), value=value)}
        # the second time the user has valued the token at zero, which the module must not override
        GlobalDBHandler.add_manual_latest_price(token, A_USD, Price(ZERO))


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
def test_detection_checks_nfts_of_the_module(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """The NFTs that the NFT module has stored are checked on chain in the token detection, also
    without any event for them. Only the held ones are detected. That includes the ones the user
    ignored, which are still listed as such, but not those of a known spam contract."""
    db, address = blockchain.database, ethereum_accounts[0]
    penguins = string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048')
    spam_contract = make_evm_address()
    get_or_create_evm_token(
        userdb=db,
        evm_address=spam_contract,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='1',
        protocol=SPAM_PROTOCOL,
    )
    token_kinds: tuple[tuple[ChecksumEvmAddress, EVM_TOKEN_KINDS_TYPE], ...] = (
        (penguins, TokenKind.ERC721),
        (OPENSEA_STOREFRONT, TokenKind.ERC1155),
    )
    for contract, token_kind in token_kinds:
        for collectible_id in ('1', '2', '3'):
            get_or_create_evm_token(
                userdb=db,
                evm_address=contract,
                chain_id=ChainID.ETHEREUM,
                token_kind=token_kind,
                collectible_id=collectible_id,
                name='Collection',
                decimals=0,
            )
    with db.user_write() as write_cursor:
        for nft_id in (
                *(f'_nft_{penguins}_{x}' for x in (1, 2, 3)),
                *(f'_nft_{OPENSEA_STOREFRONT}_{x}_{address}' for x in (1, 2)),
                f'_nft_{spam_contract}_2',
        ):
            _add_nft_module_entry(write_cursor, nft_id, address, '3')
        db.add_to_ignored_assets(write_cursor, Asset(f'_nft_{penguins}_3'))

    first_penguin, second_penguin, ignored_penguin = (EvmToken(f'eip155:1/erc721:{penguins}/{x}') for x in (1, 2, 3))  # noqa: E501
    first_store, second_store = (EvmToken(f'eip155:1/erc1155:{OPENSEA_STOREFRONT}/{x}') for x in (1, 2))  # noqa: E501
    tokens = blockchain.ethereum.tokens
    with (
        patch.object(tokens, 'maybe_detect_proxies_tokens'),
        patch.object(tokens, '_detect_tokens', return_value=({address: []}, set(), {address: {}})),
        patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
        patch(
            'rotkehlchen.chain.evm.tokens.query_owned_erc721_tokens',
            return_value=ERC721OwnershipResult(
                owned={(address, first_penguin), (address, ignored_penguin)},
                failed=set(),
                reverted=set(),
            ),
        ) as ownership_mock,
        patch(
            'rotkehlchen.chain.evm.tokens.query_erc1155_balances',
            return_value=NftBalancesResult(
                balances={(address, first_store): FVal(5), (address, second_store): ZERO},
                unknown=set(),
            ),
        ) as balances_mock,
    ):
        tokens._query_new_tokens([address])

    assert ownership_mock.call_args.kwargs['candidates'] == [
        (address, first_penguin), (address, second_penguin), (address, ignored_penguin),
    ]
    assert balances_mock.call_args.kwargs['candidates'] == [
        (address, first_store), (address, second_store),
    ]
    with db.conn.read_ctx() as cursor:
        detected, _ = db.get_tokens_for_address(
            cursor=cursor,
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
            token_exceptions=set(),
        )
        assert detected is not None
        assert set(detected) == {first_penguin, ignored_penguin, first_store}
        assert dict(cursor.execute(
            'SELECT asset, amount FROM blockchain_balances_cache WHERE address=?', (address,),
        ).fetchall()) == {
            first_penguin.identifier: '1',
            ignored_penguin.identifier: '1',
            first_store.identifier: '5',
        }


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
def test_new_nfts_of_the_module_are_saved(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        freezer: Any,
) -> None:
    """The NFTs of the module that are not in the cached balances are saved if they are held,
    keeping the tokens that the address already has. One that is only in the detected tokens was
    sold and is checked, since it can have been bought back."""
    db, address, tokens = blockchain.database, ethereum_accounts[0], blockchain.ethereum.tokens
    contract = string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048')
    known, held, sold, held_store, bought_back = (get_or_create_evm_token(
        userdb=db,
        evm_address=evm_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        collectible_id=collectible_id,
        name='Collection',
        decimals=0,
    ) for evm_address, token_kind, collectible_id in cast('list[tuple[ChecksumEvmAddress, EVM_TOKEN_KINDS_TYPE, str]]', [  # noqa: E501
        (contract, TokenKind.ERC721, '1'),
        (contract, TokenKind.ERC721, '2'),
        (contract, TokenKind.ERC721, '3'),
        (OPENSEA_STOREFRONT, TokenKind.ERC1155, '1'),
        (contract, TokenKind.ERC721, '4'),
    ]))
    with db.user_write() as write_cursor:
        for nft_id in (
                *(f'_nft_{contract}_{x}' for x in (1, 2, 3, 4)),
                f'_nft_{OPENSEA_STOREFRONT}_1_{address}',
        ):
            _add_nft_module_entry(write_cursor, nft_id, address, '3')
        db.save_tokens_for_address(
            write_cursor=write_cursor,
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[known, bought_back],
        )

    hold_nfts_on_chain(db, {f'_nft_{contract}_1': address})
    with db.conn.read_ctx() as cursor:
        last_write = db.get_setting(cursor, 'last_write_ts')

    freezer.tick(60)
    with (
        patch(
            'rotkehlchen.chain.evm.tokens.query_owned_erc721_tokens',
            return_value=ERC721OwnershipResult(
                owned={(address, held), (address, bought_back)}, failed=set(), reverted=set(),
            ),
        ) as ownership_mock,
        patch(
            'rotkehlchen.chain.evm.tokens.query_erc1155_balances',
            return_value=NftBalancesResult(
                balances={(address, held_store): FVal(5)},
                unknown=set(),
            ),
        ),
    ):
        tokens.save_held_nft_module_tokens([address])

    assert ownership_mock.call_args.kwargs['candidates'] == [
        (address, held), (address, sold), (address, bought_back),
    ]
    with db.conn.read_ctx() as cursor:
        assert db.get_setting(cursor, 'last_write_ts') == last_write
        detected, _ = db.get_tokens_for_address(
            cursor=cursor,
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
            token_exceptions=set(),
        )
        assert set(detected or []) == {known, held, held_store, bought_back}
        assert dict(cursor.execute(
            'SELECT asset, amount FROM blockchain_balances_cache WHERE address=?', (address,),
        ).fetchall()) == {
            known.identifier: '1',
            held.identifier: '1',
            held_store.identifier: '5',
            bought_back.identifier: '1',
        }


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_balance_query_checks_nfts_of_the_module_once(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """The balance query checks the NFTs of the module that are not detected yet along with the
    detected ones, in a single query for each kind, and saves those that are held. If the chain is
    not reached for one of them the balances of the rest are still returned."""
    db, (address, no_tokens_address) = blockchain.database, ethereum_accounts
    contract = string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048')
    detected, held, sold, unreached, store, unreached_store, other_held = (get_or_create_evm_token(
        userdb=db,
        evm_address=evm_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        collectible_id=collectible_id,
        name='Collection',
        decimals=0,
    ) for evm_address, token_kind, collectible_id in cast('list[tuple[ChecksumEvmAddress, EVM_TOKEN_KINDS_TYPE, str]]', [  # noqa: E501
        *((contract, TokenKind.ERC721, x) for x in ('1', '2', '3', '4')),
        *((OPENSEA_STOREFRONT, TokenKind.ERC1155, x) for x in ('1', '2')),
        (contract, TokenKind.ERC721, '5'),
    ]))
    with db.user_write() as write_cursor:
        for nft_id, owner in (
                *((f'_nft_{contract}_{x}', address) for x in (1, 2, 3, 4)),
                *((f'_nft_{OPENSEA_STOREFRONT}_{x}_{address}', address) for x in (1, 2)),
                (f'_nft_{contract}_5', no_tokens_address),
        ):
            _add_nft_module_entry(write_cursor, nft_id, owner, '3')
        db.save_tokens_for_address(write_cursor, address, SupportedBlockchain.ETHEREUM, [detected])

    with (
        patch('rotkehlchen.chain.evm.tokens.generate_multicall_chunks', return_value=[]),
        patch(
            'rotkehlchen.chain.evm.tokens.query_owned_erc721_tokens',
            return_value=ERC721OwnershipResult(
                owned={(address, detected), (address, held), (no_tokens_address, other_held)},
                failed={(address, unreached)},
                reverted=set(),
            ),
        ) as ownership_mock,
        patch(
            'rotkehlchen.chain.evm.tokens.query_erc1155_balances',
            return_value=NftBalancesResult(
                balances={(address, store): FVal(5)},
                unknown={(address, unreached_store)},
            ),
        ) as balances_mock,
        patch.object(Inquirer, 'find_holding_prices', return_value={}),
    ):
        balances, _ = blockchain.ethereum.tokens.query_tokens_for_addresses(ethereum_accounts)

    ownership_mock.assert_called_once()
    assert ownership_mock.call_args.kwargs['candidates'] == [
        *((address, x) for x in (detected, held, sold, unreached)),
        (no_tokens_address, other_held),
    ]
    balances_mock.assert_called_once()
    assert balances_mock.call_args.kwargs['candidates'] == [
        (address, store), (address, unreached_store),
    ]
    assert balances == {
        address: {detected: ONE, held: ONE, store: FVal(5)},
        no_tokens_address: {other_held: ONE},
    }
    with db.conn.read_ctx() as cursor:
        for account, expected in (
            (address, {detected, held, store}),
            (no_tokens_address, {other_held}),
        ):
            saved, _ = db.get_tokens_for_address(
                cursor=cursor,
                address=account,
                blockchain=SupportedBlockchain.ETHEREUM,
                token_exceptions=set(),
            )
            assert set(saved or []) == expected


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
def test_cryptopunks_ownership(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """CryptoPunks predates ERC721 and has no ownerOf, so its own method is used"""
    address = ethereum_accounts[0]
    owned, not_owned, other = (get_or_create_evm_token(
        userdb=blockchain.database,
        evm_address=evm_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id=collectible_id,
        name='Collection',
        decimals=0,
    ) for evm_address, collectible_id in (
        (CRYPTOPUNKS_ADDRESS, '1'), (CRYPTOPUNKS_ADDRESS, '2'), (make_evm_address(), '1'),
    ))
    outputs = [(True, bytes(12) + bytes.fromhex(x[2:])) for x in (address, TEST_ACC2, address)]
    with patch.object(blockchain.ethereum.node_inquirer, 'multicall_2', return_value=outputs) as mock:  # noqa: E501
        result = query_owned_erc721_tokens(
            evm_inquirer=blockchain.ethereum.node_inquirer,
            candidates=[(address, token) for token in (owned, not_owned, other)],
        )

    assert result.owned == {(address, owned), (address, other)}
    assert result.failed == result.reverted == set()
    assert [call[1][:10] for call in mock.call_args.kwargs['calls']] == [
        '0x58178168', '0x58178168', '0x6352211e',  # punkIndexToAddress twice and ownerOf
    ]


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('optimism_accounts', [[TEST_ACC1]])
def test_detection_of_other_chains_ignores_nft_module(
        blockchain: ChainsAggregator,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    """The NFT module only has Ethereum NFTs, so they are not checked in any other chain"""
    with blockchain.database.user_write() as write_cursor:
        _add_nft_module_entry(
            write_cursor=write_cursor,
            nft_id='_nft_0x524cAB2ec69124574082676e6F654a18df49A048_7535',
            owner_address=optimism_accounts[0],
            usd_price='3',
        )

    assert blockchain.optimism.tokens._get_nft_module_candidates(optimism_accounts) == {}


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize(('quantity', 'expected_price'), [
    ({}, FVal(6)),
    ({'quantity': '3'}, FVal(2)),
])
def test_opensea_last_sale_price_is_per_unit(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        quantity: dict[str, str],
        expected_price: FVal,
) -> None:
    """The total price of the last sale is for all the units that were sold in it"""
    assert (nft_module := blockchain.get_module('nfts')) is not None
    assert nft_module.opensea._deserialize_nft(
        entry={
            'identifier': '1',
            'contract': OPENSEA_STOREFRONT,
            'token_standard': 'erc1155',
            'name': 'Item',
            'image_url': None,
            'opensea_url': None,
            'metadata_url': None,
            'last_sale': {
                'total_price': str(6 * 10 ** 18),
                'payment_token': {'symbol': 'ETH', 'eth_price': '1'},
                **quantity,
            },
        },
        owner_address=ethereum_accounts[0],
        eth_usd_price=ONE,
    ).price_in_asset == expected_price


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('prices', [('3', '10'), ('10', '3'), ('0', '3')])
def test_erc1155_manual_price_of_several_owners(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        prices: tuple[str, str],
) -> None:
    """The NFT module can have a manual price of an ERC1155 token for each owner. The lowest one is
    used once the module is disabled, whatever the order and the queried accounts are."""
    db = blockchain.database
    token = get_or_create_evm_token(
        userdb=db,
        evm_address=OPENSEA_STOREFRONT,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id='1',
    )
    with db.user_write() as write_cursor:
        for address, price in zip(ethereum_accounts, prices, strict=True):
            db.save_tokens_for_address(
                write_cursor=write_cursor,
                address=address,
                blockchain=SupportedBlockchain.ETHEREUM,
                tokens=[token],
            )
            _add_nft_module_entry(
                write_cursor=write_cursor,
                nft_id=f'_nft_{OPENSEA_STOREFRONT}_1_{address}',
                owner_address=address,
                usd_price=price,
            )
        write_cursor.execute('UPDATE nfts SET manual_price=1')
        db.set_settings(write_cursor, ModifiableDBSettings(active_modules=[]))

    for addresses in (ethereum_accounts, ethereum_accounts[:1], ethereum_accounts[1:]):
        with (
            patch(
                'rotkehlchen.chain.evm.tokens.query_erc1155_balances',
                return_value=NftBalancesResult(
                    balances={(address, token): ONE for address in addresses},
                    unknown=set(),
                ),
            ),
            patch.object(Inquirer, 'find_holding_prices', return_value={}),
            patch.object(Inquirer, 'find_prices', return_value={A_USD: ONE}),
        ):
            _, token_prices = blockchain.ethereum.tokens.query_tokens_for_addresses(addresses)

        assert token_prices[token] == FVal(3)


@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('listed_with_own_price', [False, True])
def test_transfer_to_old_erc1155_entry(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        listed_with_own_price: bool,
) -> None:
    """Moving a price must not add another holding for a legacy lowercase contract."""
    db = blockchain.database
    sender, recipient = ethereum_accounts
    first = f'_nft_{OPENSEA_STOREFRONT}_1_{sender}'
    second = f'_nft_{str(OPENSEA_STOREFRONT).lower()}_1_{recipient}'
    hold_nfts_on_chain(db, {first: sender})
    assert (nfts := blockchain.get_module('nfts')) is not None
    nfts._save_held_nfts()
    nfts.add_nft_with_price(Asset(first), A_USD, Price(ZERO))
    fresh = {}
    with db.user_write() as cursor:
        _add_nft_module_entry(cursor, second, recipient, usd_price='3')
        if listed_with_own_price:
            cursor.execute('UPDATE nfts SET manual_price=1 WHERE identifier=?', (second,))
            sale = Mock(
                token_identifier=f'_nft_{OPENSEA_STOREFRONT}_1_{recipient}',
                collection=None, price_in_asset=ONE, price_asset=A_USD,
                image_url=None, is_floor_price=False,
            )
            sale.name = 'Pudgy Penguin'
            fresh[recipient] = [sale]

    hold_nfts_on_chain(db, {first: sender}, amount=ZERO)
    hold_nfts_on_chain(db, {second: recipient})
    with patch.object(nfts, '_get_all_nft_data', return_value=(fresh, len(fresh))):
        nfts.query_balances(ethereum_accounts)

    entry, = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
    assert entry['price_in_asset'] == (FVal(3) if listed_with_own_price else ZERO)
    assert entry['manually_input'] is True
    assert nfts.delete_price_for_nft(Asset(entry['id'])) is True


def test_nft_to_token_identifier() -> None:
    """An ERC721 NFT maps to its ERC721 token. An ERC1155 NFT, whose identifier also has
    the owner address, maps to its ERC1155 token, which is the same for all owners."""
    penguins = string_to_evm_address('0x524cAB2ec69124574082676e6F654a18df49A048')
    assert Nft(f'_nft_{penguins}_7535').to_token_identifier() == (
        f'eip155:1/erc721:{penguins}/7535'
    )
    assert Nft(f'_nft_{OPENSEA_STOREFRONT}_1_{TEST_ACC1}').to_token_identifier() == (
        f'eip155:1/erc1155:{OPENSEA_STOREFRONT}/1'
    )
    assert Nft(f'_nft_{penguins}').to_token_identifier() is None
