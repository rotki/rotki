from contextlib import ExitStack
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import patch
from uuid import uuid4

import pytest
import requests

from rotkehlchen.accounting.structures.balance import Balance, BalanceType
from rotkehlchen.assets.asset import Asset, CustomAsset, EvmToken, HyperliquidToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.types import AssetFlag, AssetType
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.balances.manual import ManuallyTrackedBalance
from rotkehlchen.chain.evm.constants import (
    LAST_SPAM_ERC1155_TXS_CACHE,
    LAST_SPAM_NFT_TXS_CACHE,
    LAST_SPAM_TXS_CACHE,
)
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_EUR, A_OP, A_USDC, A_WSOL
from rotkehlchen.constants.misc import DEFAULT_BALANCE_LABEL, ONE
from rotkehlchen.constants.resolver import (
    hyperliquid_token_address_to_identifier,
    solana_address_to_identifier,
)
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.custom_assets import DBCustomAssets
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.misc import TokenQueryFailed
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import (
    globaldb_get_general_cache_values,
    globaldb_set_general_cache_values,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.globaldb.utils import set_token_spam_protocol
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BANKS,
    LOCATION_BINANCE,
    LOCATION_ETHEREUM,
    LOCATION_POLONIEX,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_response,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.constants import A_GNO, A_RDN
from rotkehlchen.tests.utils.database import clean_ignored_assets
from rotkehlchen.tests.utils.factories import (
    UNIT_BTC_ADDRESS1,
    UNIT_BTC_ADDRESS2,
    make_evm_address,
    make_evm_tx_hash,
    make_solana_address,
)
from rotkehlchen.tests.utils.rotkehlchen import setup_balances
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    BTCAddress,
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    HyperliquidTokenAddress,
    SolanaAddress,
    Timestamp,
    TimestampMS,
    TokenKind,
)

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


def assert_substring_in_search_result(
        data: list[dict[str, Any]],
        substring: str,
) -> None:
    """Asserts that a given substring is present in the search result."""
    for entry in data:
        substr_in_name = substr_in_symbol = None
        if entry['name'] is not None:
            substr_in_name = substring.casefold() in entry['name'].casefold()
        if entry['symbol'] is not None:
            substr_in_symbol = substring.casefold() in entry['symbol'].casefold()
        assert substr_in_name or substr_in_symbol, f'no match for {substring}'


def assert_asset_at_top_position(
        asset_id: str,
        max_position_index: int,
        result: list[dict[str, Any]],
) -> None:
    """Asserts that an asset appears at the top of the search results."""
    assert any(asset_id == entry['identifier'] for entry in result)
    for index, entry in enumerate(result):
        if entry['identifier'] == asset_id:
            assert index <= max_position_index


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('btc_accounts', [[UNIT_BTC_ADDRESS1, UNIT_BTC_ADDRESS2]])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_query_owned_assets(
        rotkehlchen_api_server_with_exchanges: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that using the query all owned assets endpoint works"""
    # Disable caching of query results
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    rotki.chains_aggregator.cache_ttl_secs = 0
    setup = setup_balances(
        rotki=rotki,
        ethereum_accounts=ethereum_accounts,
        btc_accounts=btc_accounts,
        manually_tracked_balances=[ManuallyTrackedBalance(
            identifier=-1,
            asset=A_EUR,
            label='My EUR bank',
            amount=FVal(1550),
            location=LOCATION_BANKS,
            tags=None,
            balance_type=BalanceType.ASSET,
        )],
    )

    db = DBHistoryEvents(rotki.data.db)
    with db.db.user_write() as write_cursor:
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='1',
                sequence_index=1,
                timestamp=TimestampMS(1),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDC,
                amount=ONE,
            ),
        )

    # Get all our mocked balances and save them in the DB
    with ExitStack() as stack:
        setup.enter_all_patches(stack)
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ), json={'save_data': True},
        )
    assert_proper_response(response)

    # And now check that the query owned assets endpoint works
    with ExitStack() as stack:
        setup.enter_all_patches(stack)
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'ownedassetsresource',
            ),
        )
    result = assert_proper_sync_response_with_result(response)
    assert set(result) == {'ETH', 'BTC', 'EUR', A_RDN, A_USDC}


@pytest.mark.parametrize('new_db_unlock_actions', [None])
def test_ignored_assets_modification(rotkehlchen_api_server: APIServer) -> None:
    """Test that using the ignored assets endpoint to modify the ignored assets list works fine"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    clean_ignored_assets(rotki.data.db)
    # add three assets to ignored assets
    ignored_assets = [A_GNO.identifier, A_RDN.identifier, 'XMR']
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'ignoredassetsresource',
        ), json={'assets': ignored_assets},
    )
    result = assert_proper_sync_response_with_result(response)
    expected_ignored_assets = set(ignored_assets)
    assert expected_ignored_assets == set(result['successful'])

    with rotki.data.db.conn.read_ctx() as cursor:
        # check they are there
        assert rotki.data.db.get_ignored_asset_ids(cursor) == expected_ignored_assets
        # Query for ignored assets and check that the response returns them
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server,
                'ignoredassetsresource',
            ),
        )
        result = assert_proper_sync_response_with_result(response)
        assert expected_ignored_assets == set(result)

        # remove 2 assets from ignored assets
        response = requests.delete(
            api_url_for(
                rotkehlchen_api_server,
                'ignoredassetsresource',
            ), json={'assets': [A_GNO.identifier, 'XMR']},
        )
        result = assert_proper_sync_response_with_result(response)
        assert set(result['successful']) == {A_GNO.identifier, 'XMR'}
        assert len(result['no_action']) == 0

        # check that the changes are reflected
        assets_after_deletion = {A_RDN.identifier}
        assert rotki.data.db.get_ignored_asset_ids(cursor) == assets_after_deletion
        # Query for ignored assets and check that the response returns them
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server,
                'ignoredassetsresource',
            ),
        )
        result = assert_proper_sync_response_with_result(response)
        assert assets_after_deletion == set(result)


@pytest.mark.parametrize('new_db_unlock_actions', [None])
@pytest.mark.parametrize('method', ['put', 'delete'])
@pytest.mark.parametrize('data_migration_version', [0])
def test_ignored_assets_endpoint_errors(rotkehlchen_api_server: APIServer, method: str) -> None:
    """Test errors are handled properly at the ignored assets endpoint"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen

    # add three assets to ignored assets
    ignored_assets = [A_GNO.identifier, A_RDN.identifier, 'XMR']
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'ignoredassetsresource',
        ), json={'assets': ignored_assets},
    )
    assert_proper_response(response)

    # Test that omitting the assets argument is an error
    response = getattr(requests, method)(
        api_url_for(
            rotkehlchen_api_server,
            'ignoredassetsresource',
        ),
    )
    assert_error_response(
        response=response,
        contained_in_msg='"assets": ["Missing data for required field',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that invalid type for assets list is an error
    response = getattr(requests, method)(
        api_url_for(
            rotkehlchen_api_server,
            'ignoredassetsresource',
        ), json={'assets': 'foo'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='"assets": ["Not a valid list."',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that list with invalid asset is an error
    response = getattr(requests, method)(
        api_url_for(
            rotkehlchen_api_server,
            'ignoredassetsresource',
        ), json={'assets': ['notanasset']},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Unknown asset notanasset provided',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that list with one valid and one invalid is rejected and not even the
    # valid one is processed
    asset = 'ETH' if method == 'put' else 'XMR'
    response = getattr(requests, method)(
        api_url_for(
            rotkehlchen_api_server,
            'ignoredassetsresource',
        ), json={'assets': [asset, 'notanasset']},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Unknown asset notanasset provided',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # Check that assets did not get modified
    with rotki.data.db.conn.read_ctx() as cursor:
        assert rotki.data.db.get_ignored_asset_ids(cursor) >= set(ignored_assets)

        # Test the adding an already existing asset or removing a non-existing asset is an error
        asset = A_RDN.identifier if method == 'put' else 'ETH'
        response = getattr(requests, method)(
            api_url_for(
                rotkehlchen_api_server,
                'ignoredassetsresource',
            ), json={'assets': [asset]},
        )
        result = assert_proper_sync_response_with_result(response)
        assert result == {
            'successful': [],
            'no_action': [asset],
        }
        # Check that assets did not get modified
        assert rotki.data.db.get_ignored_asset_ids(cursor) >= set(ignored_assets)


def test_get_assets_mappings(rotkehlchen_api_server: APIServer) -> None:
    """Test that providing a list of asset identifiers, the appropriate assets mappings are returned."""  # noqa: E501
    queried_assets = ('BTC', 'TRY', 'EUR', A_DAI.identifier, A_OP.identifier)
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        set_token_spam_protocol(
            write_cursor=write_cursor,
            token=A_DAI.resolve_to_evm_token(),
            is_spam=True,
        )

    # add custom asset
    db_custom_assets = DBCustomAssets(
        db_handler=rotkehlchen_api_server.rest_api.rotkehlchen.data.db,
    )
    custom_asset_id = str(uuid4())
    db_custom_assets.add_custom_asset(CustomAsset.initialize(
        identifier=custom_asset_id,
        name='My Custom Prop',
        custom_asset_type='random',
    ))
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'assetsmappingresource',
        ),
        json={'identifiers': queried_assets},
    )
    result = assert_proper_sync_response_with_result(response)
    assets = result['assets']
    assert len(assets) == len(queried_assets)
    for identifier, details in assets.items():
        assert identifier in queried_assets
        if identifier == A_DAI.identifier:
            assert details['evm_chain'] == 'ethereum'
            assert 'custom_asset_type' not in details
            assert details['asset_type'] != 'custom asset'
            assert details['collection_id'] == '23'
            assert details['is_spam'] is True
            assert details['coingecko'] == 'dai'
            assert details['cryptocompare'] == 'DAI'
        elif identifier == A_OP.identifier:
            assert details['evm_chain'] == 'optimism'
            assert 'custom_asset_type' not in details
            assert details['asset_type'] != 'custom asset'
            assert details['coingecko'] == 'optimism'
            assert details['cryptocompare'] == 'OP'
        elif identifier == custom_asset_id:
            assert details['custom_asset_type'] == 'random'
            assert details['asset_type'] == 'custom asset'
        else:
            assert 'evm_chain' not in details
            assert 'custom_asset_type' not in details
            assert details['asset_type'] != 'custom asset'

    assert result['asset_collections'] == {
        '23': {
            'name': 'Multi Collateral Dai',
            'symbol': 'DAI',
            'main_asset': 'eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F',
        },
        '40': {
            'name': 'Bitcoin',
            'symbol': 'BTC',
            'main_asset': 'BTC',
        },
    }

    # check that providing an invalid identifier returns only valid ones if any.
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'assetsmappingresource',
        ),
        json={'identifiers': ['BTC', 'TRY', 'invalid']},
    )
    result = assert_proper_sync_response_with_result(response)
    assets = result['assets']
    assert len(assets) == 2
    assert all(identifier in {'BTC', 'TRY'} for identifier in assets)


def test_unmark_spam_nft_when_node_is_unreachable(rotkehlchen_api_server: APIServer) -> None:
    """An unavailable node must not prevent the user from restoring an ignored collectible."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    nft = get_or_create_evm_token(
        userdb=rotki.data.db,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id='1',
        protocol=SPAM_PROTOCOL,
    )
    with patch.object(
        rotki.chains_aggregator.ethereum.node_inquirer,
        'get_erc721_contract_info',
        side_effect=TokenQueryFailed('no node'),
    ) as query:
        assert_proper_response(requests.delete(
            api_url_for(rotkehlchen_api_server, 'spamtokenresource'),
            json={'token': nft.identifier},
        ))
    query.assert_called_once_with(nft.evm_address)
    restored = GlobalDBHandler.get_evm_token_by_identifier(nft.identifier)
    assert restored is not None
    assert restored.protocol is None
    assert restored.name == nft.identifier
    with rotki.data.db.conn.read_ctx() as cursor:
        assert nft.identifier not in rotki.data.db.get_ignored_asset_ids(cursor)


@pytest.mark.parametrize(('method', 'endpoint'), [
    ('post', 'falsepositivespamtokenresource'),
    ('delete', 'spamtokenresource'),
])
@pytest.mark.parametrize(('token_kind', 'range_type', 'spam_cache', 'other_range_type', 'other_cache'), [  # noqa: E501
    (TokenKind.ERC721, 'nfttxs', LAST_SPAM_NFT_TXS_CACHE, 'erc1155txs', LAST_SPAM_ERC1155_TXS_CACHE),  # noqa: E501
    (TokenKind.ERC1155, 'erc1155txs', LAST_SPAM_ERC1155_TXS_CACHE, 'nfttxs', LAST_SPAM_NFT_TXS_CACHE),  # noqa: E501
])
def test_unmarking_spam_nft_resets_ranges(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        method: str,
        endpoint: str,
        token_kind: Literal[TokenKind.ERC721, TokenKind.ERC1155],
        range_type: str,
        spam_cache: str,
        other_range_type: str,
        other_cache: str,
) -> None:
    """Marking an NFT as not spam queries the transfers of its kind in its chain again, since
    those of its contract may have been skipped. Also when detecting if the chain is active. The
    other ranges, timestamps and chains are kept.
    """
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    nft = get_or_create_evm_token(
        userdb=db,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        collectible_id='1',
        decimals=0,
        protocol=SPAM_PROTOCOL,
    )
    assert nft.name == nft.identifier
    address = make_evm_address()
    sender = make_evm_address()
    amount = '1 ' if token_kind == TokenKind.ERC1155 else ''
    notes = f'Receive {amount}{nft.identifier} with id 1 from {sender} to {address}'
    with db.user_write() as write_cursor:
        for index, note in enumerate((notes, f'{notes} (my edit)', f'Protocol: {notes}')):
            DBHistoryEvents(db).add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=index,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_ETHEREUM,
                    location_label=address,
                    address=sender,
                    asset=nft,
                    amount=ONE,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    notes=note,
                ),
                mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
                if index == 1 else None,
            )
        write_cursor.executemany(
            'INSERT INTO used_query_ranges(name, start_ts, end_ts) VALUES(?, 0, 1)',
            [(f'{name}_{address}',) for name in (
                f'ETH{range_type}', 'ETHtokentxs', f'ETH{other_range_type}', f'GNOSIS{range_type}',
            )],
        )
        for location, location_name in (kept_checks := [
            ('ethereum', LAST_SPAM_TXS_CACHE),
            ('ethereum', other_cache),
            ('gnosis', spam_cache),
        ]) + [('ethereum', spam_cache)]:
            db.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_QUERY_TS,
                value=Timestamp(1),
                location=location,
                location_name=location_name,
                account_id=address,
            )

    with patch.object(
        rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
        'get_erc721_contract_info',
        return_value={'name': 'Game items', 'symbol': 'ITEM'},
    ):
        assert_proper_response(requests.request(
            method=method,
            url=api_url_for(rotkehlchen_api_server, endpoint),
            json={'token': nft.identifier},
        ))
    restored = globaldb.get_evm_token_by_identifier(nft.identifier)
    assert restored is not None
    assert (restored.name, restored.symbol, restored.protocol) == ('Game items', 'ITEM', None)
    with db.conn.read_ctx() as cursor:
        assert [row[0] for row in cursor.execute(
            'SELECT notes FROM history_events WHERE asset=? ORDER BY sequence_index',
            (nft.identifier,),
        )] == [
            notes.replace(nft.identifier, 'Game items'),
            f'{notes} (my edit)',
            f'Protocol: {notes}',
        ]
        assert {row[0] for row in cursor.execute(
            'SELECT name FROM used_query_ranges WHERE name LIKE ?', (f'%{address}',),
        )} == {
            f'ETHtokentxs_{address}',
            f'ETH{other_range_type}_{address}',
            f'GNOSIS{range_type}_{address}',
        }
        assert {row[0] for row in cursor.execute(
            'SELECT name FROM key_value_cache WHERE name LIKE ?', (f'%{address}%',),
        )} == {f'{location}_{name}_{address}_last_query_ts' for location, name in kept_checks}


@pytest.mark.parametrize(('method', 'endpoint'), [
    ('post', 'falsepositivespamtokenresource'),
    ('delete', 'spamtokenresource'),
])
def test_unmarking_spam_nft_of_unsupported_chain(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        method: str,
        endpoint: str,
) -> None:
    """NFTs of chains that rotki has no accounts in have no ranges, but can still be unmarked."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    nft = EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.LINEA,
        token_kind=TokenKind.ERC721,
        collectible_id='1',
        name='NFT',
        symbol='NFT',
        decimals=0,
        protocol=SPAM_PROTOCOL,
    )
    globaldb.add_asset(nft)
    with db.user_write() as write_cursor:
        db.add_asset_identifiers(write_cursor, [nft.identifier])
        db.add_to_ignored_assets(write_cursor=write_cursor, asset=nft)

    assert_proper_response(requests.request(
        method=method,
        url=api_url_for(rotkehlchen_api_server, endpoint),
        json={'token': nft.identifier},
    ))
    assert EvmToken(nft.identifier).protocol is None
    with db.conn.read_ctx() as cursor:
        assert nft.identifier not in db.get_ignored_asset_ids(cursor)


def test_mark_token_of_unsupported_chain_as_spam(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Tokens of chains that rotki has no accounts in have no balances, but can still be marked
    as spam, also together with tokens of other chains.
    """
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    tokens = [EvmToken.initialize(
        address=make_evm_address(),
        chain_id=chain_id,
        token_kind=TokenKind.ERC20,
        name='Token',
        symbol='TOKEN',
        decimals=18,
    ) for chain_id in (ChainID.LINEA, ChainID.ETHEREUM)]
    for token in tokens:
        globaldb.add_asset(token)
    with db.user_write() as write_cursor:
        db.add_asset_identifiers(write_cursor, identifiers := [x.identifier for x in tokens])

    assert_proper_response(requests.post(
        url=api_url_for(rotkehlchen_api_server, 'spamtokenresource'),
        json={'tokens': identifiers},
    ))
    assert [EvmToken(identifier).protocol for identifier in identifiers] == [SPAM_PROTOCOL] * 2
    with db.conn.read_ctx() as cursor:
        assert db.get_ignored_asset_ids(cursor).issuperset(identifiers)


def test_false_positive(rotkehlchen_api_server: APIServer, globaldb: GlobalDBHandler) -> None:
    """Test the endpoint to add/remove an asset from the whitelist of spam assets"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    with globaldb.conn.read_ctx() as cursor:
        existing_whitelisted_count = cursor.execute(
            'SELECT COUNT(*) from general_cache WHERE key=?',
            ('SPAM_ASSET_FALSE_POSITIVE',),
        ).fetchone()[0]

    # setup as if DAI was in the spam assets
    with db.user_write() as write_cursor:
        db.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DAI)

    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'UPDATE evm_tokens SET protocol=? WHERE identifier=?',
            (SPAM_PROTOCOL, A_DAI.identifier),
        )
    AssetResolver.clean_memory_cache(A_DAI.identifier)

    dai = A_DAI.resolve_to_evm_token()
    assert dai.protocol == SPAM_PROTOCOL

    response = requests.post(  # mark it as false positive
        api_url_for(
            rotkehlchen_api_server,
            'falsepositivespamtokenresource',
        ), json={'token': A_DAI.identifier},
    )
    assert_proper_response(response)

    # check that the asset is not ignored and has the right protocol value
    dai = A_DAI.resolve_to_evm_token()
    assert dai.protocol is None
    with db.conn.read_ctx() as cursor:
        assert A_DAI not in db.get_ignored_asset_ids(cursor=cursor)

    with globaldb.conn.read_ctx() as cursor:
        assert A_DAI.identifier in globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
        )

    # check that we can query it from the api
    response = requests.get(api_url_for(rotkehlchen_api_server, 'falsepositivespamtokenresource'))
    result = assert_proper_sync_response_with_result(response)
    assert A_DAI in result

    # remove it from the list of false positives
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'falsepositivespamtokenresource',
        ), json={'token': A_DAI.identifier},
    )
    with globaldb.conn.read_ctx() as cursor:
        assert len(globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
        )) == existing_whitelisted_count

    # test that a solana token can also be marked as false positive
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'UPDATE solana_tokens SET protocol=? WHERE identifier=?',
            (SPAM_PROTOCOL, A_WSOL.identifier),
        )
    AssetResolver.clean_memory_cache(A_WSOL.identifier)
    assert A_WSOL.resolve_to_solana_token().protocol == SPAM_PROTOCOL

    assert_proper_response(requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'falsepositivespamtokenresource',
        ), json={'token': A_WSOL.identifier},
    ))
    assert A_WSOL.resolve_to_solana_token().protocol is None

    assert_proper_response(requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'falsepositivespamtokenresource',
        ), json={'token': A_WSOL.identifier},
    ))


def test_setting_tokens_as_spam(rotkehlchen_api_server: APIServer) -> None:
    """Test the endpoints which set the spam protocol on tokens"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    globaldb = GlobalDBHandler()

    # add token to whitelist to see that it gets removed
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
            values=(A_DAI.identifier,),
        )

    eth_address = make_evm_address()
    issues_manager = DataIssuesManager(db)
    issues_manager.write_issue(
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=eth_address,
        protocol=None,
        asset=A_DAI.identifier,
        ts_start=TimestampMS(1_000),
        ts_end=TimestampMS(1_000),
        payload={
            'delta': '30',
            'derived_balance': '0',
            'latest_event_identifier': None,
            'observed_balance': '30',
            'queried_at_ts': 1,
        },
    )
    kept_issue_id = issues_manager.write_issue(
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=eth_address,
        protocol=None,
        asset=A_USDC.identifier,
        ts_start=TimestampMS(1_000),
        ts_end=TimestampMS(1_000),
        payload={
            'delta': '5',
            'derived_balance': '0',
            'latest_event_identifier': None,
            'observed_balance': '5',
            'queried_at_ts': 1,
        },
    )
    with rotki.chains_aggregator.balances_lock:
        rotki.chains_aggregator.balances.eth[eth_address].assets[A_DAI][DEFAULT_BALANCE_LABEL] = Balance(amount=FVal(30))  # noqa: E501
        rotki.chains_aggregator.totals = rotki.chains_aggregator.balances.recalculate_totals()
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'spamtokenresource',
        ), json={'tokens': [A_DAI.identifier, A_OP.identifier]},
    )
    assert_proper_response(response)
    assert A_DAI.resolve_to_evm_token().protocol == SPAM_PROTOCOL
    assert A_OP.resolve_to_evm_token().protocol == SPAM_PROTOCOL
    with db.conn.read_ctx() as cursor:
        assert {A_DAI, A_OP}.issubset(rotki.data.db.get_ignored_asset_ids(cursor))
    assert [issue.id for issue in issues_manager.list_issues()] == [kept_issue_id]

    # check that we removed the asset from the balances
    assert len(rotki.chains_aggregator.balances.eth[eth_address].assets) == 0
    update = rotki.chains_aggregator.get_balances_update(None)
    assert update.totals == update.per_account.recalculate_totals()

    with globaldb.conn.read_ctx() as cursor:
        assert A_DAI.identifier not in globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
        )

    # Marking an already-ignored token as spam still deletes any leftover data issues for it.
    with db.user_write() as write_cursor:
        db.add_to_ignored_assets(write_cursor=write_cursor, asset=A_GNO)
    issues_manager.write_issue(
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=eth_address,
        protocol=None,
        asset=A_GNO.identifier,
        ts_start=TimestampMS(2_000),
        ts_end=TimestampMS(2_000),
        payload={
            'delta': '2',
            'derived_balance': '0',
            'latest_event_identifier': None,
            'observed_balance': '2',
            'queried_at_ts': 2,
        },
    )
    assert_proper_response(requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'spamtokenresource',
        ), json={'tokens': [A_GNO.identifier]},
    ))
    assert A_GNO.resolve_to_evm_token().protocol == SPAM_PROTOCOL
    assert [issue.id for issue in issues_manager.list_issues()] == [kept_issue_id]

    # check that it fails if we try to add any other asset type
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'spamtokenresource',
        ), json={'tokens': [A_BTC.identifier]},
    )
    assert_error_response(
        response=response,
        contained_in_msg='is not one of',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # remove the spam protocol
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'spamtokenresource',
        ), json={'token': A_DAI.identifier},
    )
    assert_proper_response(response)
    assert A_DAI.resolve_to_evm_token().protocol is None

    # test adding a solana token as spam
    assert_proper_response(requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'spamtokenresource',
        ), json={'tokens': [A_WSOL.identifier]},
    ))
    assert A_WSOL.resolve_to_solana_token().protocol == SPAM_PROTOCOL

    # remove the spam protocol from the solana token
    assert_proper_response(requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'spamtokenresource',
        ), json={'token': A_WSOL.identifier},
    ))
    assert A_WSOL.resolve_to_solana_token().protocol is None


def test_edit_tokens_nullable(rotkehlchen_api_server: APIServer) -> None:
    """Check that evm tokens can be edited with symbol and decimal being None"""
    token = EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        name='Custom 2',
    )
    GlobalDBHandler.add_asset(token)
    response = requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json={
            'asset_type': token.asset_type.serialize(),
            'identifier': token.identifier,
            'name': 'A new name',
            'address': token.evm_address,
            'token_kind': str(token.token_kind.name),
            'evm_chain': token.chain_id.to_name(),
            'symbol': None,
            'decimals': None,
        },
    )
    assert_proper_response(response)
    token = EvmToken(token.identifier)
    assert token.name == 'A new name'
    assert token.symbol == ''
    assert token.decimals is None
    assert token.get_decimals() == 18


def test_add_token_with_missing_metadata(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Check that a token can be added with name, symbol and decimals missing, as the DB
    allows and as an exported token with missing metadata carries them"""
    result = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json={
            'asset_type': 'evm token',
            'address': make_evm_address(),
            'evm_chain': 'ethereum',
            'token_kind': 'erc20',
            'name': None,
            'symbol': None,
            'decimals': None,
        },
    ))
    assert globaldb.conn.cursor().execute(
        'SELECT A.name, C.symbol, B.decimals FROM assets AS A '
        'JOIN evm_tokens AS B ON A.identifier=B.identifier '
        'JOIN common_asset_details AS C ON A.identifier=C.identifier WHERE A.identifier=?',
        (result['identifier'],),
    ).fetchone() == (None, None, None)
    details = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={'identifiers': [result['identifier']]},
    ))['entries'][0]
    assert details['name'] is details['symbol'] is details['decimals'] is None

    token, = globaldb.retrieve_assets_optimized([result['identifier']])
    assert isinstance(token, EvmToken)
    assert (token.name, token.symbol, token.decimals) == (result['identifier'], '', None)


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_add_solana_token(rotkehlchen_api_server: APIServer) -> None:
    token_identifier = solana_address_to_identifier(
        address=(token_address := SolanaAddress('BENGEso6uSrcCYyRsanYgmDwLi34QSpihU2FX2xvpump')),
        token_type=TokenKind.SPL_TOKEN,
    )
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=(payload := {
            'asset_type': 'solana token',
            'address': token_address,
            'name': 'TrollBoss',
            'symbol': 'TROLLBOSS',
            'decimals': 6,
            'coingecko': None,
            'cryptocompare': None,
            'token_kind': 'spl_token',
            'protocol': '',
            'started': 1754563797,
        }),
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['identifier'] == token_identifier

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={'identifiers': [token_identifier]},
    ))
    assert result['entries_found'] == 1
    assert result['entries'] == [
        {
            'address': token_address,
            'identifier': token_identifier,
            'asset_type': payload['asset_type'],
            'coingecko': None,
            'cryptocompare': None,
            'decimals': payload['decimals'],
            'name': payload['name'],
            'symbol': payload['symbol'],
            'started': payload['started'],
            'forked': None,
            'is_rebasing': False,
            'swapped_for': None,
            'protocol': None,
            'token_kind': ' '.join(payload['token_kind'].split('_')),  # type: ignore[attr-defined]  # it is a string
        },
    ]


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('coingecko_cache_coinlist', [{'some-token': {}}])
@pytest.mark.parametrize('cryptocompare_cache_coinlist', [{'WIF': {}}])
def test_edit_solana_token(
        rotkehlchen_api_server: APIServer,
        cache_coinlist: list[dict[str, dict]],
) -> None:
    """Test that editing a solana token via the api works correctly.
    Regression test for a problem where editing a token changed its asset type to EVM token and
    resulted in unknown asset errors.
    """
    token_dict = (a_dogwifhat := Asset(
        identifier='solana/token:EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm',
    )).resolve_to_solana_token().to_dict()
    del token_dict['identifier']
    del token_dict['forked']
    token_dict['name'] = 'Some Token'
    token_dict['symbol'] = 'ST'
    token_dict['coingecko'] = 'some-token'
    assert_proper_response(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=token_dict,
    ))
    # Reload the token from the db and check that only the edited attributes have changed.
    token_after_edit = Asset(a_dogwifhat.identifier).resolve_to_solana_token()
    assert token_after_edit.asset_type == AssetType.SOLANA_TOKEN
    assert token_after_edit.cryptocompare == 'WIF'
    assert token_after_edit.decimals == 6
    assert token_after_edit.name == 'Some Token'
    assert token_after_edit.symbol == 'ST'
    assert token_after_edit.coingecko == 'some-token'


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_add_and_retrieve_hyperliquid_token(rotkehlchen_api_server: APIServer) -> None:
    token_address = '0x1234567890abcdef1234567890abcdef'
    payload: dict[str, Any] = {
        'asset_type': 'hyperliquid token',
        'address': token_address,
        'name': '$TEST',
        'symbol': 'TEST',
        'decimals': 6,
        'coingecko': None,
        'cryptocompare': None,
        'started': 1749829092,
        'forked': A_BTC.identifier,
    }
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=payload,
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['identifier'] == (
        token_identifier := hyperliquid_token_address_to_identifier(token_address)
    )

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={'identifiers': [token_identifier]},
    ))
    assert result['entries_found'] == 1
    assert result['entries'] == [{
        'address': token_address,
        'identifier': token_identifier,
        'is_rebasing': False,
        'asset_type': payload['asset_type'],
        'coingecko': None,
        'cryptocompare': None,
        'decimals': payload['decimals'],
        'name': payload['name'],
        'symbol': payload['symbol'],
        'started': payload['started'],
        'forked': payload['forked'],
        'swapped_for': None,
    }]
    assert Asset(token_identifier).resolve_to_hyperliquid_token().forked == A_BTC
    assert next(
        asset for asset in GlobalDBHandler.get_assets_with_symbol(payload['symbol'])
        if asset.identifier == token_identifier
    ).resolve_to_hyperliquid_token().forked == A_BTC
    assert next(
        GlobalDBHandler.retrieve_assets_optimized([token_identifier]),
    ).resolve_to_hyperliquid_token().forked == A_BTC

    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=payload | {'address': 123},
    )
    assert_error_response(
        response=response,
        contained_in_msg='is not a Hyperliquid Core token address',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('coingecko_cache_coinlist', [{'some-token': {}}])
@pytest.mark.parametrize('cryptocompare_cache_coinlist', [{'TEST': {}}])
def test_edit_hyperliquid_token(
        rotkehlchen_api_server: APIServer,
        cache_coinlist: list[dict[str, dict]],
) -> None:
    token = HyperliquidToken.initialize(
        address=HyperliquidTokenAddress('0x1234567890abcdef1234567890abcdef'),
        name='$TEST',
        symbol='TEST',
        decimals=6,
        started=Timestamp(1749829092),
        cryptocompare='TEST',
    )
    GlobalDBHandler.add_asset(token)

    token_dict = Asset(token.identifier).resolve_to_hyperliquid_token().to_dict()
    del token_dict['identifier']
    del token_dict['forked']
    token_dict['name'] = 'Some Token'
    token_dict['symbol'] = 'ST'
    token_dict['decimals'] = 8
    token_dict['coingecko'] = 'some-token'
    assert_proper_response(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=token_dict,
    ))

    token_after_edit = Asset(token.identifier).resolve_to_hyperliquid_token()
    assert token_after_edit.asset_type == AssetType.HYPERLIQUID_TOKEN
    assert token_after_edit.address == token.address
    assert token_after_edit.cryptocompare == 'TEST'
    assert token_after_edit.decimals == 8
    assert token_after_edit.name == 'Some Token'
    assert token_after_edit.symbol == 'ST'
    assert token_after_edit.coingecko == 'some-token'

    GlobalDBHandler.add_asset(incomplete_token := HyperliquidToken.initialize(
        address=HyperliquidTokenAddress('0x00000000000000000000000000000001'),
    ))
    incomplete_token_dict = Asset(
        incomplete_token.identifier,
    ).resolve_to_hyperliquid_token().to_dict()
    del incomplete_token_dict['identifier']
    del incomplete_token_dict['forked']
    assert_proper_response(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=incomplete_token_dict,
    ))


def test_get_assets_details(rotkehlchen_api_server: APIServer) -> None:
    """Test the minimal MCP-only POST /assets/details endpoint."""
    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={'identifiers': [
            A_BTC.identifier, A_DAI.identifier, A_EUR.identifier, 'NON_EXISTENT_ASSET',
        ]},
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['entries_found'] == 3
    entries_by_id = {entry['identifier']: entry for entry in result['entries']}
    assert set(entries_by_id) == {A_BTC.identifier, A_DAI.identifier, A_EUR.identifier}
    assert entries_by_id[A_EUR.identifier]['started'] == 915148800

    assert entries_by_id[A_BTC.identifier]['asset_type'] == AssetType.OWN_CHAIN.serialize()
    assert entries_by_id[A_BTC.identifier]['symbol'] == 'BTC'
    assert entries_by_id[A_BTC.identifier]['is_rebasing'] is False

    dai = entries_by_id[A_DAI.identifier]
    assert dai['asset_type'] == AssetType.EVM_TOKEN.serialize()
    assert dai['symbol'] == 'DAI'
    assert dai['evm_chain'] == 'ethereum'
    assert dai['decimals'] == 18
    assert dai['is_rebasing'] is False

    # Missing required identifiers field returns 400
    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Missing data for required field',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('solana', [False, True])
def test_assets_details_token_fork(rotkehlchen_api_server: APIServer, solana: bool) -> None:
    """Return the fork stored by the asset editor for either token type."""
    identifier = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json={
            'name': 'Forked token',
            'symbol': 'FORK',
            'decimals': 8,
            'forked': A_BTC.identifier,
        } | ({
            'asset_type': 'solana token',
            'address': make_solana_address(),
            'token_kind': 'spl token',
        } if solana else {
            'asset_type': 'evm token',
            'address': make_evm_address(),
            'evm_chain': 'ethereum',
            'token_kind': 'erc20',
        }),
    ))['identifier']
    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={'identifiers': [identifier]},
    ))
    assert result['entries'][0]['forked'] == A_BTC.identifier


def test_assets_details_duplicate_across_batches(rotkehlchen_api_server: APIServer) -> None:
    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={'identifiers': ['BTC', *(f'absent-{i}' for i in range(499)), 'btc']},
    ))
    assert result['entries_found'] == 1
    assert [entry['identifier'] for entry in result['entries']] == ['BTC']


def test_edit_rebasing_asset_flag(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    token = EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        name=None,
    )
    globaldb.add_asset(token)
    payload = {
        'asset_type': token.asset_type.serialize(),
        'identifier': token.identifier,
        'name': None,
        'address': token.evm_address,
        'token_kind': str(token.token_kind.name),
        'evm_chain': token.chain_id.to_name(),
        'symbol': None,
        'decimals': None,
    }
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        database.add_asset_identifiers(
            write_cursor=write_cursor,
            asset_identifiers=[token.identifier],
        )
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='unrelated',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=ONE,
            ), HistoryEvent(
                group_identifier='rebasing',
                sequence_index=0,
                timestamp=TimestampMS(5000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=token,
                amount=ONE,
            )],
        )
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?)',
            (
                DBCacheStatic.STALE_BALANCES_FROM_TS.value,
                DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value,
            ),
        )

    assert_proper_response(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=payload | {'is_rebasing': True},
    ))
    assert token.identifier in globaldb.get_asset_ids_with_flag(AssetFlag.REBASING)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) == '5000'
    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'assetsdetailsresource'),
        json={'identifiers': [token.identifier]},
    ))
    assert result['entries'][0]['is_rebasing'] is True

    # Omitting the optional field must preserve the existing flag.
    assert_proper_response(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=payload,
    ))
    assert token.identifier in globaldb.get_asset_ids_with_flag(AssetFlag.REBASING)

    assert_proper_response(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=payload | {'is_rebasing': False},
    ))
    assert token.identifier not in globaldb.get_asset_ids_with_flag(AssetFlag.REBASING)
