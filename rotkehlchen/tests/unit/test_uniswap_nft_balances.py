from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from eth_abi import encode

from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3, CPT_UNISWAP_V4
from rotkehlchen.chain.evm.decoding.uniswap.utils import (
    decode_uniswap_v3_like_position_create_or_exit,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_USD
from rotkehlchen.db.filtering import NFTFilterQuery
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.externalapis.opensea import NFT
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.tasks.assets import detect_tokens_from_decoded_events
from rotkehlchen.tests.utils.factories import make_ethereum_event, make_evm_address
from rotkehlchen.types import ChecksumEvmAddress, Price

if TYPE_CHECKING:
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.rotkehlchen import Rotkehlchen


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize(('floor', 'liquidity_price'), [('0', '500'), ('7', '500'), ('7', '0')])
@pytest.mark.parametrize(('protocol', 'contract'), [
    (CPT_UNISWAP_V3, '0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
    (CPT_UNISWAP_V4, '0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e'),
])
def test_position_with_collection_price(
        protocol: str,
        contract: str,
        rotkehlchen_instance: Rotkehlchen,
        ethereum_accounts: list[ChecksumEvmAddress],
        floor: str,
        liquidity_price: str,
) -> None:
    """A position is still held if its quote fails. Its collection cannot price it."""
    rotki = rotkehlchen_instance
    assert rotki.set_settings(ModifiableDBSettings(
        active_modules=['nfts'],
        main_currency=A_USD.resolve_to_asset_with_oracles(),
    ))[0]
    ethereum = rotki.chains_aggregator.ethereum
    manager = string_to_evm_address(contract)
    events = decode_uniswap_v3_like_position_create_or_exit(
        decoded_events=[make_ethereum_event(
            index=1,
            location_label=(owner := ethereum_accounts[0]),
            event_type=HistoryEventType.RECEIVE,
            asset=Asset(f'eip155:1/erc721:{manager}/999999999'),
            address=ZERO_ADDRESS,
        )],
        evm_inquirer=ethereum.node_inquirer,
        nft_manager=manager,
        counterparty=protocol,
        token_symbol='LP',
        token_name='Position',
    )
    assert events[0].event_subtype == HistoryEventSubType.RECEIVE_WRAPPED
    assert (token := EvmToken(events[0].asset.identifier)).protocol == protocol
    nfts = rotki.chains_aggregator.get_module('nfts')
    assert nfts is not None
    nft_id = f'_nft_{manager}_999999999'
    with (
        patch.object(
            ethereum.node_inquirer,
            'multicall_2',
            return_value=[(True, encode(['address'], [owner]))],
        ),
        patch.object(nfts.opensea, 'get_account_nfts', return_value=[NFT(
            token_identifier=nft_id,
            background_color=None,
            image_url=None,
            name='Position',
            external_link=None,
            permalink=None,
            price_asset=A_USD,
            price_in_asset=(price := FVal(floor)),
            price=price,
            collection=None,
        )]),
        patch(
            f'rotkehlchen.inquirer.get_uniswap_{protocol[-2:]}_position_price',
            return_value=Price(FVal(liquidity_price)),
        ) as quote,
    ):
        detect_tokens_from_decoded_events(
            database=rotki.data.db,
            evm_inquirer=ethereum.node_inquirer,
            events=events,
        )
        if floor == '7':
            # Simulate a previous release having saved the collection price.
            with rotki.data.db.user_write() as cursor:
                cursor.execute('INSERT INTO assets(identifier) VALUES(?)', (nft_id,))
                cursor.execute(
                    'INSERT INTO nfts(identifier, last_price, last_price_asset, manual_price, '
                    'owner_address, is_lp) VALUES(?, ?, ?, 0, ?, 0)',
                    (nft_id, floor, A_USD.identifier, owner),
                )
        else:
            nfts.query_balances([owner])

        for enabled in (True, False, True):
            assert rotki.set_settings(ModifiableDBSettings(
                active_modules=['nfts'] if enabled else [],
            ))[0]
            Inquirer.remove_cache_prices_for_asset({token})
            balances, prices = ethereum.tokens.query_tokens_for_addresses(addresses=[owner])
            assert token in balances.get(owner, {})
            assert balances[owner][token] == ONE
            assert quote.called
            assert prices[token] == FVal(liquidity_price)

        assert nfts.get_db_nft_balances(NFTFilterQuery.make())['entries'] == []
        assert nfts.get_nfts_with_price(identifier=nft_id) == []
        if liquidity_price == '0':
            # A user-supplied quote remains a valid fallback, even after an OpenSea refresh.
            with rotki.data.db.user_write() as cursor:
                cursor.execute('UPDATE nfts SET manual_price=1 WHERE identifier=?', (nft_id,))
            assert (module := rotki.chains_aggregator.get_module('nfts')) is not None
            with patch.object(module.opensea, 'get_account_nfts', return_value=[]):
                module.query_balances([owner])
            assert ethereum.tokens.query_tokens_for_addresses([owner])[1][token] == price
            GlobalDBHandler.add_manual_latest_price(token, A_USD, Price(ZERO))
            Inquirer.remove_cache_prices_for_asset({token})
            assert ethereum.tokens.query_tokens_for_addresses([owner])[1][token] == ZERO


@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_opensea_skips_position_collections(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Only ask for the stats of ordinary collections, even with misleading collection names."""
    assert (nfts := blockchain.get_module('nfts')) is not None
    ordinary = {'contract': make_evm_address(), 'collection': 'Uniswap V3 Positions'}
    with patch.object(nfts.opensea, '_query', return_value={'nfts': [
        {'contract': '0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e'.lower(), 'collection': 'LP'},
        {'contract': '0xC36442b4a4522E871399CD717aBDD847Ab11FE88', 'collection': 'LP'},
        ordinary,
    ]}):
        assert nfts.opensea._consume_assets_endpoint(ethereum_accounts[0]) == [ordinary]
