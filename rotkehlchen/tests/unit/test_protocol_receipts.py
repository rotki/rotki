from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from eth_abi import encode

from rotkehlchen.accounting.structures.balance import ClaimEntry
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.ethereum.modules.lido.balances import LidoBalances
from rotkehlchen.chain.ethereum.modules.lido.constants import CPT_LIDO, WITHDRAWAL_QUEUE
from rotkehlchen.chain.ethereum.modules.nft.constants import is_protocol_receipt
from rotkehlchen.chain.ethereum.modules.uniswap.positions import POSITION_MANAGERS
from rotkehlchen.chain.evm.constants import ETH_SPECIAL_ADDRESS, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.fluid.balances import FluidBalances
from rotkehlchen.chain.evm.decoding.fluid.constants import CPT_FLUID, FLUID_VAULT_FACTORY
from rotkehlchen.chain.evm.nft_prices import find_nft_token_prices
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_USD
from rotkehlchen.db.filtering import NFTFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.externalapis.coingecko import NftFloorPrice
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.tests.utils.factories import make_ethereum_event, make_evm_address
from rotkehlchen.tests.utils.nfts import hold_nfts_on_chain
from rotkehlchen.types import (
    ChainID,
    ChecksumEvmAddress,
    Price,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)

if TYPE_CHECKING:
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.rotkehlchen import Rotkehlchen


@pytest.mark.parametrize(('identifier', 'expected'), [
    (WITHDRAWAL_QUEUE, True),
    (str(FLUID_VAULT_FACTORY).lower(), True),
    (f'_nft_{str(WITHDRAWAL_QUEUE).lower()}_7', True),
    (f'eip155:1/erc721:{FLUID_VAULT_FACTORY}/7', True),
    *[(f'eip155:1/erc721:{manager}/7', True) for manager in POSITION_MANAGERS],
    (f'eip155:10/erc721:{WITHDRAWAL_QUEUE}/7', False),
    (f'eip155:1/erc20:{WITHDRAWAL_QUEUE}', False),
    (f'_nft_{ZERO_ADDRESS}_7', False),
])
def test_is_protocol_receipt(identifier: str, expected: bool) -> None:
    assert is_protocol_receipt(identifier) is expected


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('contract', [WITHDRAWAL_QUEUE, FLUID_VAULT_FACTORY])
def test_receipt_marketplace_prices(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        contract: ChecksumEvmAddress,
) -> None:
    """OpenSea can discover a receipt without pricing it from its last sale or collection."""
    assert (nfts := blockchain.get_module('nfts')) is not None
    hold_nfts_on_chain(blockchain.database, {
        (identifier := f'_nft_{contract}_7'): (owner := ethereum_accounts[0]),
    })
    entry = {
        'contract': str(contract).lower(), 'identifier': '7', 'token_standard': 'erc721',
        'name': 'Receipt', 'collection': 'receipts', 'image_url': None, 'metadata_url': None,
        'opensea_url': None, 'last_sale': {
            'payment_token': {'symbol': 'ETH', 'eth_price': '1'}, 'total_price': str(10**18),
        },
    }
    with patch.object(nfts.opensea, '_query', return_value={'nfts': [entry]}) as request:
        nfts.query_balances([owner])
        # Another collectible in the account can trigger this account-wide lookup.
        nfts.opensea.gather_account_collections(account=owner)
    assert [call.kwargs['endpoint'] for call in request.call_args_list] == ['assets', 'assets']
    with patch(
        'rotkehlchen.externalapis.coingecko.Coingecko.nft_floor_price',
        return_value=NftFloorPrice(price=FVal(5), asset=A_ETH),
    ) as floor:
        nfts.update_floor_prices(Inquirer()._coingecko)
        floor.assert_not_called()

    row = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries'][0]
    assert row['id'] == identifier
    assert row['price_in_asset'] == ZERO
    assert row['price_source'] is None


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('contract', [WITHDRAWAL_QUEUE, str(WITHDRAWAL_QUEUE).lower()])
def test_receipt_metadata_refresh(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        contract: str,
) -> None:
    """Keep the saved collection when neither the token nor OpenSea supplies a name."""
    assert (nfts := blockchain.get_module('nfts')) is not None
    db = blockchain.database
    hold_nfts_on_chain(db, {
        (identifier := f'_nft_{contract}_42'): (owner := ethereum_accounts[0]),
    })
    with db.user_write() as cursor:
        db.add_asset_identifiers(cursor, [identifier])
        cursor.execute(
            'INSERT INTO nfts(identifier, owner_address, collection_name, last_price, '
            'last_price_asset, manual_price, is_lp) '
            "VALUES (?, ?, 'Withdrawals', '3', 'USD', 1, 0)",
            (identifier, owner),
        )

    with patch.object(nfts.opensea, '_query', return_value={'nfts': [{
        'contract': str(WITHDRAWAL_QUEUE).lower(), 'identifier': '42', 'token_standard': 'erc721',
        'name': None, 'collection': 'withdrawals', 'image_url': 'https://example.org/42.png',
        'metadata_url': None, 'opensea_url': None,
    }]}) as request:
        nfts.query_balances([owner])

    request.assert_called_once()
    row, = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
    assert row['id'] == f'_nft_{WITHDRAWAL_QUEUE}_42'
    assert row['collection_name'] == 'Withdrawals'
    assert row['image_url'] == 'https://example.org/42.png'
    assert row['manually_input'] is True
    assert row['price_in_asset'] == FVal(3)


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('contract', [WITHDRAWAL_QUEUE, FLUID_VAULT_FACTORY])
def test_stale_receipt_price(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
        contract: ChecksumEvmAddress,
) -> None:
    """Legacy prices cannot leak through the gallery, token fallback or latest-price API."""
    assert (nfts := blockchain.get_module('nfts')) is not None
    db = blockchain.database
    hold_nfts_on_chain(db, {(identifier := f'_nft_{contract}_7'): ethereum_accounts[0]})
    nfts._save_held_nfts()
    with db.user_write() as cursor:
        db.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        cursor.execute(
            "UPDATE nfts SET last_price='7', last_price_asset='ETH', price_source='C' "
            'WHERE identifier=?', (identifier,),
        )
    token_id = f'eip155:1/erc721:{contract}/7'
    assert find_nft_token_prices(db, [token_id], A_USD) == {}
    assert nfts.get_nfts_with_price(identifier) == []
    with patch.object(Inquirer, 'find_prices', return_value={}) as rates:
        row, = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
        assert row['price_in_asset'] == ZERO
        rates.assert_not_called()
    nfts.add_nft_with_price(from_asset=Asset(identifier), to_asset=A_USD, price=Price(ONE))
    assert find_nft_token_prices(db, [token_id], A_USD)[token_id].price == ONE
    assert nfts.get_db_nft_balances(NFTFilterQuery.make())['entries'][0]['manually_input'] is True


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_shared_receipt_price_asset(
        blockchain: ChainsAggregator,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """A discarded ETH quote must not hide the rate needed by other gallery rows."""
    assert (nfts := blockchain.get_module('nfts')) is not None
    db = blockchain.database
    hold_nfts_on_chain(db, {
        (stale := f'_nft_{WITHDRAWAL_QUEUE}_1'): (owner := ethereum_accounts[0]),
        (manual := f'_nft_{FLUID_VAULT_FACTORY}_2'): owner,
        (ordinary := f'_nft_{make_evm_address()}_3'): owner,
    })
    nfts._save_held_nfts()
    with db.user_write() as cursor:
        db.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        cursor.execute("UPDATE nfts SET last_price='2', last_price_asset='ETH'")
        cursor.execute('UPDATE nfts SET manual_price=1 WHERE identifier=?', (manual,))
        for identifier in (manual, ordinary):  # use the row fallback, without a token price
            db.add_to_ignored_assets(cursor, Asset(identifier))

    with patch.object(Inquirer, 'find_prices', return_value={A_ETH: FVal(3)}) as rates:
        rows = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
        rates.assert_called_once_with(from_assets=[A_ETH], to_asset=A_USD)
    assert {x['id']: x['price'] for x in rows} == {stale: ZERO, manual: FVal(6), ordinary: FVal(6)}


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{
    (A_ETH, A_USD): FVal(2),
    (Asset(f'eip155:1/erc721:{WITHDRAWAL_QUEUE}/7'), A_USD): ZERO,
    (Asset(f'eip155:1/erc721:{FLUID_VAULT_FACTORY}/7'), A_USD): ZERO,
}])
@pytest.mark.parametrize(('contract', 'event_type', 'subtype', 'protocol'), [
    (WITHDRAWAL_QUEUE, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_LIDO),
    (FLUID_VAULT_FACTORY, HistoryEventType.MINT, HistoryEventSubType.NFT, CPT_FLUID),
])
def test_protocol_receipt_snapshot(
        rotkehlchen_instance: Rotkehlchen,
        ethereum_accounts: list[ChecksumEvmAddress],
        contract: ChecksumEvmAddress,
        event_type: HistoryEventType,
        subtype: HistoryEventSubType,
        protocol: str,
) -> None:
    """A stale collection floor must not add value alongside a separately priced balance."""
    rotki = rotkehlchen_instance
    assert rotki.set_settings(ModifiableDBSettings(
        active_modules=['nfts'],
        main_currency=A_USD.resolve_to_asset_with_oracles(),
    ))[0]
    db = rotki.data.db
    owner = ethereum_accounts[0]
    token = get_or_create_evm_token(
        userdb=db,
        evm_address=contract,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='7',
        name='Receipt',
        symbol='Receipt',
        decimals=0,
    )
    # A previous redemption makes the Lido account discoverable even on older versions.
    activity_token = get_or_create_evm_token(
        userdb=db,
        evm_address=WITHDRAWAL_QUEUE,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='6',
        name='Receipt',
        symbol='Receipt',
        decimals=0,
    ) if protocol == CPT_LIDO else token
    with db.user_write() as cursor:
        DBHistoryEvents(db).add_history_event(cursor, make_ethereum_event(
            index=1,
            location_label=owner,
            address=make_evm_address(),
            event_type=event_type,
            event_subtype=subtype,
            asset=activity_token,
            counterparty=protocol,
        ))
        db.save_tokens_for_address(cursor, owner, SupportedBlockchain.ETHEREUM, [token])
        db.add_asset_identifiers(cursor, [(identifier := f'_nft_{contract}_7')])
        cursor.execute(
            'INSERT INTO nfts(identifier, owner_address, last_price, last_price_asset, '
            "manual_price, is_lp, price_source) VALUES (?, ?, '7', 'USD', 0, 0, 'F')",
            (identifier, owner),
        )

    ethereum = rotki.chains_aggregator.ethereum
    with (
        patch('rotkehlchen.chain.evm.manager.CHAIN_TO_BALANCE_PROTOCOLS', {
            ChainID.ETHEREUM: (FluidBalances if protocol == CPT_FLUID else LidoBalances,),
        }),
        patch.object(ethereum.node_inquirer, 'get_multi_balance', return_value={owner: ZERO}),
        patch.object(ethereum.node_inquirer, 'multicall_2', return_value=[
            (True, encode(['address'], [owner])),
        ]),
        patch.object(LidoBalances, '_withdrawal_claims', return_value={
            owner: [ClaimEntry(amount=ONE, request_id='7', requested_at=Timestamp(1))],
        }),
        patch.object(FluidBalances, '_query_positions_and_dex_states', return_value=([
            (owner, (0,) * 9 + (10**18, 0), (
                0, False, False, (0,) * 8 + ((ETH_SPECIAL_ADDRESS, ZERO_ADDRESS),) * 2,
            )),
        ], {})),
    ):
        result = rotki.query_balances(requested_save_data=True, ignore_cache=True)

    assert result['assets'][token]['amount'] == ONE
    assert result['assets'][A_ETH]['value'] == FVal(2)
    assert result['assets'][token]['value'] == ZERO
    assert result['net_value'] == FVal(2)
    assert db.get_netvalue_data(Timestamp(0), include_nfts=True)[1] == ['2']
    assert db.get_netvalue_data(Timestamp(0), include_nfts=False)[1] == ['2']
