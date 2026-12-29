"""Tests for the metadata of NFTs: what is fetched, when, and how it ends up in the NFTs"""
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.ethereum.modules.ens.constants import ENS_BASE_REGISTRAR_IMPLEMENTATION
from rotkehlchen.chain.ethereum.modules.nft.structures import NftCollectionHolding
from rotkehlchen.chain.ethereum.modules.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER
from rotkehlchen.chain.evm.constants import CRYPTOPUNKS_ADDRESS, CRYPTOPUNKS_DATA_ADDRESS
from rotkehlchen.chain.evm.nft_metadata import (
    MAX_FAILURES_OF_HOST,
    NftMetadata,
    NftMetadataStatus,
    get_nft_metadata,
    update_nft_metadata,
)
from rotkehlchen.chain.evm.tokens import NftBalancesResult
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.concurrency import wait
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.db.filtering import NFTFilterQuery
from rotkehlchen.db.queried_addresses import QueriedAddresses
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import APIKeyNotAvailable, ContractReverted, InputError, RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.tests.utils.nfts import hold_nfts_on_chain
from rotkehlchen.types import SPAM_PROTOCOL, ChainID, Price, TokenKind
from rotkehlchen.utils.guarded_http import GuardedResponse, LinkNotAllowedError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.tasks.manager import TaskManager

CID = 'QmPbxeGcXhYQQNgsC6a36dDyYUcHgMLnGKnF8pVFmGsvqi'
TEST_ACC1 = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
TEST_ACC2 = string_to_evm_address('0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12')


def _create_token(
        database: DBHandler,
        collectible_id: str = '1',
        token_kind: Any = TokenKind.ERC721,
        **kwargs: Any,
) -> EvmToken:
    kwargs.setdefault('evm_address', make_evm_address())
    return get_or_create_evm_token(
        userdb=database,
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        collectible_id=collectible_id,
        symbol='APE',
        name=kwargs.pop('name', 'Apes'),
        decimals=0,
        **kwargs,
    )


class FakeChain:
    """Answers the calls for the metadata links with the ones in `links`. A value that is an
    exception is raised, and None is a call that reverts."""

    def __init__(self, links: dict[EvmToken, Any]) -> None:
        self.links = {
            (
                # the images of CryptoPunks are in another contract
                CRYPTOPUNKS_DATA_ADDRESS if token.evm_address == CRYPTOPUNKS_ADDRESS else token.evm_address,  # noqa: E501
                int(tokenid_to_collectible_id(token.identifier) or 0),
            ): link
            for token, link in links.items()
        }
        self.calls = 0

    def call_contract(self, contract_address: Any, arguments: list[int], **_: Any) -> Any:
        link = self.links.get((contract_address, arguments[0]))
        if isinstance(link, Exception):
            raise link
        if link is None:
            raise ContractReverted('reverted')
        return link

    def multicall_2(self, calls: list[tuple[Any, str]], **_: Any) -> list[tuple[bool, bytes]]:
        self.calls += len(calls)
        outputs = []
        for address, data in calls:
            link = self.links.get((address, int(data[-64:], 16)))
            if isinstance(link, str):
                encoded = link.encode()
                padded = encoded + b'\0' * (-len(encoded) % 32)
                outputs.append((True, (32).to_bytes(32) + len(encoded).to_bytes(32) + padded))
            else:
                outputs.append((False, b''))
        return outputs


@pytest.fixture(name='files')
def fixture_files():
    """What the servers have. The requests that were made to them are in files['requested']"""
    files: dict[str, Any] = {'requested': []}

    def mock_get(
            url: str,
            is_allowed: Callable[[str], bool],
            max_size: int,  # pylint: disable=unused-argument
            trusted_host: str | None = None,  # pylint: disable=unused-argument
    ) -> GuardedResponse:
        if not is_allowed(url):
            raise LinkNotAllowedError(url)

        files['requested'].append(url)
        if isinstance(content := files.get(url.rsplit('/ipfs/', maxsplit=1)[-1]), Exception):
            raise content
        if content is None:
            raise RemoteError('not found', cause=FailureCause.NOT_FOUND, error_code=404)
        return GuardedResponse(json.dumps(content).encode(), 'application/json')

    with (
        patch('rotkehlchen.chain.evm.nft_links.guarded_get', mock_get),
        patch('rotkehlchen.externalapis.ipfs.guarded_get', mock_get),
    ):
        yield files


def _update(
        links: dict[EvmToken, Any],
        images_dir: Path,
        limit: int = 50,
        **kwargs: Any,
) -> dict[EvmToken, NftMetadata]:
    update_nft_metadata(
        evm_inquirer=FakeChain(links),  # type: ignore[arg-type]
        tokens=links,
        images_dir=images_dir,
        limit=limit,
        **kwargs,
    )
    saved = get_nft_metadata([x.identifier for x in links])
    return {token: saved[token.identifier] for token in links if token.identifier in saved}


def _statuses(result: dict[EvmToken, NftMetadata]) -> list[str]:
    return [x.status.name for x in result.values()]


def test_metadata_is_read(database: DBHandler, files: dict[str, Any], tmp_path: Path) -> None:
    """Test each of the places in which NFTs have their metadata and image"""
    files[f'{CID}/1'] = {'name': 'Ape\u202e\n  #1 ', 'image': f'ipfs://{CID}/1.png'}
    files[f'{CID}/{5:064x}.json'] = {'name': 'Five', 'image': f'ipfs://{CID}/{{id}}.png'}
    files[f'{CID}/3'] = {'name': 'Claim $5000 at free-ape.com', 'image': {'not': 'a link'}}
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><text>50% #1</text></svg>'
    on_chain = json.dumps({'name': 'Loot', 'image_data': svg})
    result = _update(links={
        (ipfs := _create_token(database)): f'ipfs://{CID}/1',
        (erc1155 := _create_token(database, '5', TokenKind.ERC1155)): f'ipfs://{CID}/{{id}}.json',
        (spam_name := _create_token(database)): f'https://some.gateway/ipfs/{CID}/3',
        (loot := _create_token(database)): f'data:application/json,{on_chain}',
        (no_link := _create_token(database)): None,
        (not_found := _create_token(database)): f'ipfs://{CID}/nothing',
        (local_file := _create_token(database)): 'file:///etc/passwd',
        (unreachable := _create_token(database)): RemoteError('down', cause=FailureCause.NETWORK),
    }, images_dir=tmp_path)

    assert (result[ipfs].name, result[ipfs].image_url) == ('Ape #1', f'ipfs://{CID}/1.png')
    assert (result[erc1155].name, result[erc1155].image_url) == ('Five', f'ipfs://{CID}/{5:064x}.png')
    assert (result[spam_name].name, result[spam_name].image_url) == (None, None)
    assert result[spam_name].status == NftMetadataStatus.FETCHED
    assert result[loot].name == 'Loot'
    assert (stored := result[loot].image_url) is not None
    assert stored.startswith('stored:') and stored.endswith('.svg')
    assert (tmp_path / stored.removeprefix('stored:')).read_text() == svg
    assert all(result[x].status == NftMetadataStatus.MISSING for x in (no_link, not_found, local_file))  # noqa: E501
    assert (result[unreachable].status, result[unreachable].failures) == (NftMetadataStatus.FAILED, 1)  # noqa: E501
    assert not any('some.gateway' in x for x in files['requested'])


def test_contracts_without_metadata_links(database: DBHandler, tmp_path: Path) -> None:
    """Test that CryptoPunks and ENS names, which are older than the standard, have metadata"""
    CachedSettings().update_entry('nft_media_policy', 'whitelisted')
    punk = _create_token(database, '7804', evm_address=CRYPTOPUNKS_ADDRESS)
    ens_name = _create_token(database, '7', evm_address=ENS_BASE_REGISTRAR_IMPLEMENTATION)
    result = _update(
        links={punk: 'data:image/svg+xml;utf8,<svg/>', ens_name: None},
        images_dir=tmp_path,
    )
    assert result[punk].name == 'CryptoPunk #7804'
    assert (tmp_path / str(result[punk].image_url).removeprefix('stored:')).read_text() == '<svg/>'
    assert result[ens_name].blocked_host == 'metadata.ens.domains'


def test_blocked_domain(database: DBHandler, files: dict[str, Any], tmp_path: Path) -> None:
    """Test that nothing is sent to a domain until the user allows it, and then it is at once"""
    CachedSettings().update_entry('nft_media_policy', 'whitelisted')
    CachedSettings().update_entry('nft_media_whitelist', ())
    files[url := 'https://api.apes.example/1'] = {'name': 'Ape', 'image': 'https://i.example/1'}
    links = {(token := _create_token(database)): url}
    for _ in range(2):
        result = _update(links, tmp_path)
        assert result[token].status == NftMetadataStatus.BLOCKED
        assert result[token].blocked_host == 'api.apes.example'
        assert files['requested'] == []

    CachedSettings().update_entry('nft_media_whitelist', ('apes.example',))
    result = _update(links, tmp_path)
    assert result[token][:4] == (NftMetadataStatus.FETCHED, 'Ape', 'https://i.example/1', None)


def test_unsupported_scheme(database: DBHandler, files: dict[str, Any], tmp_path: Path) -> None:
    """Test that a link that is never followed does not wait for its domain to be allowed, since
    then it would take the place of others in each run. A https link can still be allowed."""
    files['https://apes.example/2'] = LinkNotAllowedError('https://other.example/2')
    links = {
        (http := _create_token(database)): 'http://apes.example/1',
        (redirected := _create_token(database)): 'https://apes.example/2',
    }
    for policy in ('whitelisted', 'all'):
        CachedSettings().update_entry('nft_media_policy', policy)
        result = _update(links, tmp_path)
        assert result[http][:4] == (NftMetadataStatus.MISSING, None, None, None)

    assert result[redirected].blocked_host == 'other.example', 'https ones can be allowed'
    chain = FakeChain({http: links[http]})
    update_nft_metadata(chain, [http], tmp_path, limit=50)  # type: ignore[arg-type]
    assert chain.calls == 0, 'it is not due again'
    CachedSettings().update_entry('nft_media_policy', 'whitelisted')


def test_when_metadata_is_updated(
        database: DBHandler,
        files: dict[str, Any],
        tmp_path: Path,
        freezer: Any,
) -> None:
    """Test that a failed query is repeated later each time, and what is saved after a month"""
    freezer.move_to('2026-01-01 00:00:00')
    files[f'{CID}/1'] = RemoteError('timeout', cause=FailureCause.NETWORK)
    links: dict[EvmToken, Any] = {(token := _create_token(database)): f'ipfs://{CID}/1'}

    def requests_at(time: str, **kwargs: Any) -> int:
        freezer.move_to(time)
        files['requested'].clear()
        _update(links, tmp_path, **kwargs)
        return len({x.rsplit('/ipfs/', maxsplit=1)[1] for x in files['requested']})

    assert requests_at('2026-01-01 00:00:00') == 1
    assert requests_at('2026-01-01 00:59:00') == 0
    assert requests_at('2026-01-01 01:01:00') == 1
    assert requests_at('2026-01-01 02:10:00') == 0, 'the second wait is of two hours'
    assert requests_at('2026-01-01 02:10:00', retry_now=True) == 1
    assert get_nft_metadata([token.identifier])[token.identifier].failures == 3

    files[f'{CID}/1'] = {'name': 'Ape', 'image': f'ipfs://{CID}/1.png'}
    assert requests_at('2026-01-02 00:00:00') == 0
    assert requests_at('2026-01-02 00:00:00', retry_now=True) == 1
    assert requests_at('2026-01-03 00:00:00', retry_now=True) == 0
    files[f'{CID}/1'] = RemoteError('timeout', cause=FailureCause.NETWORK)
    assert requests_at('2026-02-05 00:00:00') == 1
    metadata = get_nft_metadata([token.identifier])[token.identifier]
    assert metadata[:3] == (NftMetadataStatus.FAILED, 'Ape', f'ipfs://{CID}/1.png'), 'what was known is kept'  # noqa: E501
    assert metadata.failures == 1


def test_missing_requires_retry(database: DBHandler, tmp_path: Path, freezer: Any) -> None:
    token = _create_token(database)
    chain = FakeChain({token: None})
    for date, retry, calls in (
        ('2026-01-01', False, 1),
        ('2026-03-01', False, 1),
        ('2026-03-01', True, 2),
    ):
        freezer.move_to(date)
        update_nft_metadata(chain, [token], tmp_path, limit=1, retry_now=retry)  # type: ignore[arg-type]
        assert chain.calls == calls


def test_limits(database: DBHandler, files: dict[str, Any], tmp_path: Path) -> None:
    """Test that few NFTs are updated in a run, the new ones first, and that a server that is down
    does not hold back the ones of others"""
    CachedSettings().update_entry('nft_media_policy', 'all')
    files[f'{CID}/1'] = {'name': 'Ape'}
    links: dict[EvmToken, Any] = {_create_token(database): f'ipfs://{CID}/1' for _ in range(5)}
    assert len(_update(links, tmp_path, limit=3)) == 3
    assert len(_update(links, tmp_path, limit=3)) == 5

    files['requested'].clear()
    links = {}
    for idx in range(MAX_FAILURES_OF_HOST + 2):
        links[_create_token(database)] = (url := f'https://down.example/{idx}')
        files[url] = RemoteError('down', cause=FailureCause.NETWORK)
    links[working := _create_token(database)] = f'ipfs://{CID}/1'
    result = _update(links, tmp_path)
    assert result[working].name == 'Ape'
    assert _statuses(result).count('FAILED') == MAX_FAILURES_OF_HOST
    CachedSettings().update_entry('nft_media_policy', 'whitelisted')


def test_chain_without_answer(
        database: DBHandler,
        files: dict[str, Any],
        tmp_path: Path,
        freezer: Any,
) -> None:
    """Test that NFTs whose link can't be read from the chain wait like for any other failure, so
    that the rest have their turn"""
    freezer.move_to('2026-01-01 00:00:00')
    files[f'{CID}/1'] = {'name': 'Ape'}
    down = RemoteError('down', cause=FailureCause.NETWORK)
    links: dict[EvmToken, Any] = {_create_token(database): f'ipfs://{CID}/1' for _ in range(2)}
    links[punk := _create_token(database, '1', evm_address=CRYPTOPUNKS_ADDRESS)] = down
    with patch.object(FakeChain, 'multicall_2', side_effect=down):
        seen = [set(_update(links, tmp_path, limit=1)) for _ in range(3)]
        assert [len(x) for x in seen] == [1, 2, 3]
        assert _statuses(result := _update(links, tmp_path)) == ['FAILED'] * 3
        assert {x.failures for x in result.values()} == {1}, 'none is tried again before an hour'

    freezer.move_to('2026-01-01 01:01:00')
    result = _update(links, tmp_path)
    assert result.pop(punk).failures == 2
    assert _statuses(result) == ['FETCHED'] * 2


def test_metadata_is_deleted_with_the_asset(database: DBHandler, tmp_path: Path) -> None:
    links = {(token := _create_token(database)): None}
    assert len(_update(links, tmp_path)) == 1
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        write_cursor.execute('DELETE FROM assets WHERE identifier=?', (token.identifier,))
    assert get_nft_metadata([token.identifier]) == {}


def _nft_id(token: EvmToken, owner: str | None = None) -> str:
    parts = [f'_nft_{token.evm_address}', tokenid_to_collectible_id(token.identifier)]
    return '_'.join(str(x) for x in [*parts, *([owner] if owner is not None else [])])


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
def test_nfts_without_opensea(
        blockchain: ChainsAggregator,
        files: dict[str, Any],
        inquirer: Any,  # pylint: disable=unused-argument
) -> None:
    """Test that without a key for OpenSea the NFTs held on chain are in the gallery and balances,
    that nothing is fetched for spam and ignored ones, and that manual prices are kept"""
    database = blockchain.database
    ape = _create_token(database, '7')
    unnamed = _create_token(database, '123456789012345')
    shared = _create_token(database, '3', TokenKind.ERC1155)
    ignored = _create_token(database, '4')
    ignored_as_nft = _create_token(database, '5')
    spam = _create_token(database, '6', protocol=SPAM_PROTOCOL)
    position = _create_token(database, '8', evm_address=UNISWAP_V3_NFT_MANAGER)
    hold_nfts_on_chain(database, {
        _nft_id(ape): TEST_ACC1,
        _nft_id(unnamed): TEST_ACC1,
        _nft_id(shared, TEST_ACC1): TEST_ACC1,
        _nft_id(shared, TEST_ACC2): TEST_ACC2,
        _nft_id(ignored): TEST_ACC1,
        _nft_id(ignored_as_nft): TEST_ACC1,
        _nft_id(spam): TEST_ACC1,
        _nft_id(position): TEST_ACC1,
    })
    with database.user_write() as write_cursor:
        database.add_asset_identifiers(write_cursor, [_nft_id(ignored_as_nft)])
        database.add_to_ignored_assets(write_cursor, ignored)
        database.add_to_ignored_assets(write_cursor, Asset(_nft_id(ignored_as_nft)))

    CachedSettings().update_entry('nft_media_policy', 'whitelisted')
    files[f'{CID}/7'] = {'name': 'Bored Ape', 'image': f'ipfs://{CID}/7.png'}
    chain = FakeChain({
        ape: f'ipfs://{CID}/7',
        unnamed: 'https://apes.example/1',
        **{x: f'ipfs://{CID}/{x.evm_address}' for x in (ignored, ignored_as_nft, spam, position)},
    })
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    with (
        patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2),
        patch.object(nfts.ethereum, 'call_contract', chain.call_contract),
        patch.object(nfts, '_get_all_nft_data', side_effect=APIKeyNotAvailable('no key')),
    ):
        nfts.query_balances([TEST_ACC1, TEST_ACC2])
        result = nfts.get_all_info([TEST_ACC1, TEST_ACC2])
        assert chain.calls == 3, 'only for the ape, the unnamed and the shared one'
        assert [x.rsplit('/', maxsplit=1)[1] for x in files['requested']] == ['7']
        assert result.entries_found == 4
        shown = {x.token_identifier: x for entries in result.addresses.values() for x in entries}
        assert {x: (y.name, y.image_url, y.blocked_domain) for x, y in shown.items()} == {
            _nft_id(ape): ('Bored Ape', f'ipfs://{CID}/7.png', None),
            _nft_id(unnamed): ('Apes #123456...2345', None, 'apes.example'),
            _nft_id(shared, TEST_ACC1): ('Apes #3', None, None),
            _nft_id(shared, TEST_ACC2): ('Apes #3', None, None),
        }
        assert shown[_nft_id(ape)].collection_name == 'Apes'

        nfts.add_nft_with_price(
            from_asset=Asset(_nft_id(ape)),
            to_asset=A_ETH,
            price=Price(FVal(2)),
        )
        nfts.query_balances([TEST_ACC1, TEST_ACC2])
        balances = {x['id']: x for x in nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']}
        assert balances[_nft_id(ape)]['price_in_asset'] == FVal(2)
        assert balances[_nft_id(ape)]['manually_input'] is True
        assert balances[_nft_id(ape)]['amount'] == ONE
        assert set(shown) <= set(balances)

        # the gallery has the manual price too, and values the collections at their NFTs
        result = nfts.get_all_info([TEST_ACC1, TEST_ACC2])
        gallery_ape = next(x for x in result.addresses[TEST_ACC1] if x.token_identifier == _nft_id(ape))  # noqa: E501
        assert (gallery_ape.price_in_asset, gallery_ape.price_asset) == (FVal(2), A_ETH)
        assert gallery_ape.price == FVal(2) * Inquirer.find_price(A_ETH, CachedSettings().main_currency)  # noqa: E501
        for holding in result.collections:
            assert holding.value == sum(
                (x.price * x.amount for x in result.addresses[holding.owner] if x.collection_address == holding.address),  # noqa: E501
                start=FVal(0),
            )

        nfts.premium = None
        with patch('rotkehlchen.chain.ethereum.modules.nft.nfts.FREE_NFT_LIMIT', 2):
            result = nfts.get_all_info([TEST_ACC1, TEST_ACC2])
        assert sum(len(x) for x in result.addresses.values()) == 2
        assert (result.entries_found, result.entries_limit) == (4, 2)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
def test_gallery_collections_and_free_limit(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
) -> None:
    """Test that with premium the gallery has every NFT, valued with its amount, that without it
    has the most valuable ones, and that the collections count and value all of them either way"""
    database = blockchain.database
    apes = make_evm_address()
    cheap, unpriced, best, other_owner = (_create_token(database, x, evm_address=apes) for x in '1234')  # noqa: E501
    items = _create_token(database, '5', TokenKind.ERC1155, name='Items')
    hold_nfts_on_chain(database, {
        _nft_id(cheap): TEST_ACC1,
        _nft_id(unpriced): TEST_ACC1,
        _nft_id(best): TEST_ACC1,
        _nft_id(other_owner): TEST_ACC2,
    })
    hold_nfts_on_chain(database, {_nft_id(items, TEST_ACC1): TEST_ACC1}, amount=FVal(3))
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    chain = FakeChain({})
    with (
        patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2),
        patch.object(nfts.ethereum, 'call_contract', chain.call_contract),
    ):
        nfts._save_held_nfts()
        for token, owner, price in (
                (cheap, None, '1'),
                (best, None, '5'),
                (other_owner, None, '2'),
                (items, TEST_ACC1, '0.5'),  # 3 of them, so worth more than the cheap one
        ):
            nfts.add_nft_with_price(
                from_asset=Asset(_nft_id(token, owner)),
                to_asset=A_ETH,
                price=Price(FVal(price)),
            )

        with patch('rotkehlchen.chain.ethereum.modules.nft.nfts.FREE_NFT_LIMIT', 3):
            result = nfts.get_all_info([TEST_ACC1, TEST_ACC2])
        shown = {x.token_identifier: x for entries in result.addresses.values() for x in entries}
        assert shown[_nft_id(items, TEST_ACC1)].amount == FVal(3)
        assert shown[_nft_id(items, TEST_ACC1)].collection_address == items.evm_address
        assert shown[_nft_id(best)].collection_address == apes
        # premium has no limit, so every NFT is shown and the collections hide none
        assert (len(shown), result.entries_found) == (5, 5)
        premium_collections = result.collections

        nfts.premium = None
        with patch('rotkehlchen.chain.ethereum.modules.nft.nfts.FREE_NFT_LIMIT', 3):
            result = nfts.get_all_info([TEST_ACC1, TEST_ACC2])

    assert (result.entries_found, result.entries_limit) == (5, 3)
    assert [x.token_identifier for x in result.addresses[TEST_ACC1]] == [
        _nft_id(best),
        _nft_id(items, TEST_ACC1),
    ]
    assert [x.token_identifier for x in result.addresses[TEST_ACC2]] == [_nft_id(other_owner)]
    rate = Inquirer.find_price(A_ETH, CachedSettings().main_currency)
    assert sorted(result.collections) == sorted([
        NftCollectionHolding(apes, 'Apes', TEST_ACC1, nfts=3, shown=1, value=6 * rate),
        NftCollectionHolding(apes, 'Apes', TEST_ACC2, nfts=1, shown=1, value=2 * rate),
        NftCollectionHolding(items.evm_address, 'Items', TEST_ACC1, nfts=1, shown=1, value=FVal('1.5') * rate),  # noqa: E501
    ])
    # the plan changes only what is shown, never what the collections count and value
    assert sorted(premium_collections) == sorted(x._replace(shown=x.nfts) for x in result.collections)  # noqa: E501


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('start_with_valid_premium', [False])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
def test_gallery_excludes_assets_before_ranking(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
) -> None:
    """Excluding a token or one owner's NFT leaves the other owner's units in the gallery."""
    database = blockchain.database
    excluded = _create_token(database)
    shared = _create_token(database, '2', TokenKind.ERC1155, name='Prints')
    first, second = _nft_id(shared, TEST_ACC1), _nft_id(shared, TEST_ACC2)
    hold_nfts_on_chain(database, {_nft_id(excluded): TEST_ACC1})
    hold_nfts_on_chain(database, {first: TEST_ACC1}, amount=FVal(3))
    hold_nfts_on_chain(database, {second: TEST_ACC2}, amount=FVal(2))
    assert (nfts := blockchain.get_module('nfts')) is not None
    nfts._save_held_nfts()
    nfts.add_nft_with_price(Asset(_nft_id(excluded)), A_ETH, Price(FVal(4)))
    nfts.add_nft_with_price(Asset(first), A_ETH, Price(ONE))
    with database.user_write() as write_cursor:
        database.add_valuation_excluded_assets(write_cursor, [excluded.identifier, first])

    with (
        patch.object(nfts, 'update_metadata'),
        patch('rotkehlchen.chain.ethereum.modules.nft.nfts.FREE_NFT_LIMIT', 1),
    ):
        result = nfts.get_all_info([TEST_ACC1, TEST_ACC2])

    assert result.entries_found == 1
    assert [x.token_identifier for x in result.addresses[TEST_ACC2]] == [second]
    assert result.collections == [NftCollectionHolding(
        shared.evm_address, 'Prints', TEST_ACC2, nfts=1, shown=1,
        value=2 * Inquirer.find_main_currency_price(A_ETH),
    )]


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_gallery_skips_a_row_deleted_while_it_loads(blockchain: ChainsAggregator) -> None:
    """Test that an NFT whose row is deleted between the two reads of the gallery is left out,
    instead of failing the whole query"""
    database = blockchain.database
    kept, deleted = (_create_token(database, x) for x in '12')
    hold_nfts_on_chain(database, {_nft_id(kept): TEST_ACC1, _nft_id(deleted): TEST_ACC1})
    nfts = blockchain.get_module('nfts')
    assert nfts is not None

    def delete_row(**_: Any) -> None:
        with database.user_write() as write_cursor:
            write_cursor.execute('DELETE FROM nfts WHERE identifier=?', (_nft_id(deleted),))

    chain = FakeChain({})
    with (
        patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2),
        patch.object(nfts.ethereum, 'call_contract', chain.call_contract),
    ):
        nfts._save_held_nfts()
        with (
            patch.object(nfts, 'update_metadata', side_effect=delete_row),
            patch.object(nfts, '_save_held_nfts'),
        ):
            result = nfts.get_all_info([TEST_ACC1])

    assert [x.token_identifier for x in result.addresses[TEST_ACC1]] == [_nft_id(kept)]


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_accounts_left_out_of_the_module(
        blockchain: ChainsAggregator,
        files: dict[str, Any],
) -> None:
    """Test that nothing is fetched for the NFTs of accounts that the module does not query, also
    if they were saved before the user left the account out"""
    database = blockchain.database
    kept, left_out = _create_token(database, '7'), _create_token(database, '8')
    shared = _create_token(database, '3', TokenKind.ERC1155)
    left_out_erc1155 = _create_token(database, '4', TokenKind.ERC1155)
    hold_nfts_on_chain(database, {
        _nft_id(kept): TEST_ACC1,
        _nft_id(left_out): TEST_ACC2,
        _nft_id(shared, TEST_ACC1): TEST_ACC1,
        _nft_id(shared, TEST_ACC2): TEST_ACC2,
        _nft_id(left_out_erc1155, TEST_ACC2): TEST_ACC2,
    })
    links = {
        token: f'ipfs://{CID}/{tokenid_to_collectible_id(token.identifier)}'
        for token in (kept, left_out, shared, left_out_erc1155)
    }
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    assert nfts.get_db_nft_balances(NFTFilterQuery.make())['entries_total'] == 5  # saves them all
    QueriedAddresses(database).add_queried_address_for_module('nfts', TEST_ACC1)
    chain = FakeChain(links)
    with patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2):
        nfts.update_metadata()

    assert chain.calls == 2
    assert {x.rsplit('/', maxsplit=1)[1] for x in files['requested']} == {'7', '3'}
    assert set(get_nft_metadata([x.identifier for x in links])) == {kept.identifier, shared.identifier}  # noqa: E501
    balances = nfts.get_db_nft_balances(NFTFilterQuery.make())
    assert {x['id'] for x in balances['entries']} == {_nft_id(kept), _nft_id(shared, TEST_ACC1)}
    assert (balances['entries_found'], balances['entries_total']) == (2, 2)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_removed_from_metadata(
        blockchain: ChainsAggregator,
        files: dict[str, Any],
        freezer: Any,
) -> None:
    """Test that a name and image that the metadata no longer has are not shown for ever, while
    those that only OpenSea has are kept"""
    freezer.move_to('2026-01-01 00:00:00')
    database = blockchain.database
    renamed, emptied, of_opensea = (_create_token(database, x) for x in '789')
    hold_nfts_on_chain(database, {_nft_id(x): TEST_ACC1 for x in (renamed, emptied, of_opensea)})
    for idx in '78':
        files[f'{CID}/{idx}'] = {'name': f'Ape {idx}', 'image': f'ipfs://{CID}/{idx}.png'}
    files[f'{CID}/9'] = {}
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    nfts._save_held_nfts()
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE nfts SET opensea_name=?, opensea_image_url=? WHERE identifier=?',
            ('Sea Ape', 'https://opensea.example/9.png', _nft_id(of_opensea)),
        )

    def shown() -> dict[str, tuple[str | None, str | None]]:
        with patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2):
            nfts.update_metadata()
        entries = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
        return {x['id']: (x['name'], x['image_url']) for x in entries}

    chain = FakeChain({
        x: f'ipfs://{CID}/{tokenid_to_collectible_id(x.identifier)}'
        for x in (renamed, emptied, of_opensea)
    })
    opensea_entry = {_nft_id(of_opensea): ('Sea Ape', 'https://opensea.example/9.png')}
    assert shown() == opensea_entry | {
        _nft_id(renamed): ('Ape 7', f'ipfs://{CID}/7.png'),
        _nft_id(emptied): ('Ape 8', f'ipfs://{CID}/8.png'),
    }
    freezer.move_to('2026-02-05 00:00:00')
    files[f'{CID}/7'], files[f'{CID}/8'] = {'name': 'New Ape'}, {}
    assert shown() == opensea_entry | {
        _nft_id(renamed): ('New Ape', None),
        _nft_id(emptied): ('Apes #8', None),
    }


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_opensea_values_kept_apart(
        blockchain: ChainsAggregator,
        files: dict[str, Any],
        freezer: Any,
) -> None:
    """Test that the metadata wins over OpenSea while it has a name and image, and that those of
    OpenSea are shown as soon as the metadata no longer has them, without asking OpenSea again"""
    freezer.move_to('2026-01-01 00:00:00')
    database = blockchain.database
    token = _create_token(database, '7')
    hold_nfts_on_chain(database, {_nft_id(token): TEST_ACC1})
    files[f'{CID}/7'] = {'name': 'Ape 7', 'image': f'ipfs://{CID}/7.png'}
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    chain = FakeChain({token: f'ipfs://{CID}/7'})

    def shown() -> tuple[str | None, str | None]:
        entries = nfts.get_db_nft_balances(NFTFilterQuery.make())['entries']
        return next((x['name'], x['image_url']) for x in entries if x['id'] == _nft_id(token))

    of_opensea = Mock(
        token_identifier=_nft_id(token),
        collection=None,
        price_in_asset=ONE,
        price_asset=A_ETH,
        image_url='https://opensea.example/7.png',
    )
    of_opensea.name = 'Sea Ape'
    with database.conn.read_ctx() as cursor:
        last_write = database.get_setting(cursor, 'last_write_ts')

    freezer.tick(60)
    with patch.object(nfts, '_get_all_nft_data', return_value=({TEST_ACC1: [of_opensea]}, 1)):
        nfts.query_balances([TEST_ACC1])
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') == last_write

    assert shown() == ('Sea Ape', 'https://opensea.example/7.png')  # no metadata yet

    with patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2):
        nfts.update_metadata()
    assert shown() == ('Ape 7', f'ipfs://{CID}/7.png')
    with patch.object(nfts, '_get_all_nft_data', return_value=({TEST_ACC1: [of_opensea]}, 1)):
        nfts.query_balances([TEST_ACC1])
    assert shown() == ('Ape 7', f'ipfs://{CID}/7.png')  # a new query of OpenSea doesn't win

    freezer.move_to('2026-02-05 00:00:00')
    files[f'{CID}/7'] = {}
    with patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2):
        nfts.update_metadata()
    assert shown() == ('Sea Ape', 'https://opensea.example/7.png')


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('updated', [0, 1])
def test_gallery_rereads_the_nfts_only_after_new_metadata(
        blockchain: ChainsAggregator,
        updated: int,
) -> None:
    """Test that showing the gallery reads the held NFTs again after fetching the metadata only
    if some of it changed, since each time reads all of them"""
    database = blockchain.database
    hold_nfts_on_chain(database, {_nft_id(_create_token(database, '7')): TEST_ACC1})
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    with (
        patch('rotkehlchen.chain.ethereum.modules.nft.nfts.update_nft_metadata', return_value=updated),  # noqa: E501
        patch.object(nfts, '_save_held_nfts', wraps=nfts._save_held_nfts) as save,
    ):
        nfts.get_all_info([TEST_ACC1])

    assert save.call_count == 2 + updated


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
@pytest.mark.parametrize(('opensea_knows_recipient', 'cached_recipient'), [
    (False, True), (True, True), (True, False),
])
def test_manual_price_follows_erc1155_transfer(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
        opensea_knows_recipient: bool,
        cached_recipient: bool,
) -> None:
    """A transfer between tracked accounts keeps the user's price for the token."""
    database = blockchain.database
    token = _create_token(database, '3', TokenKind.ERC1155)
    first, second = _nft_id(token, TEST_ACC1), _nft_id(token, TEST_ACC2)
    hold_nfts_on_chain(database, {first: TEST_ACC1}, amount=FVal(2))
    assert (nfts := blockchain.get_module('nfts')) is not None
    nfts._save_held_nfts()
    nfts.add_nft_with_price(Asset(first), A_ETH, Price(FVal(5)))

    hold_nfts_on_chain(database, {first: TEST_ACC1}, amount=FVal(0))
    if cached_recipient:
        hold_nfts_on_chain(database, {second: TEST_ACC2}, amount=FVal(2))
    sale = Mock(
        token_identifier=second, collection=None, price_in_asset=ONE,
        price_asset=A_ETH, image_url=None, is_floor_price=False,
    )
    sale.name = 'Ape'
    fresh = {TEST_ACC2: [sale]} if opensea_knows_recipient else {}
    with patch.object(nfts, '_get_all_nft_data', return_value=(fresh, len(fresh))):
        nfts.query_balances([TEST_ACC1, TEST_ACC2])

    if not cached_recipient:
        # A forced refresh checks new OpenSea entries on chain after saving them.
        with patch(
            'rotkehlchen.chain.evm.tokens.query_erc1155_balances',
            return_value=NftBalancesResult(balances={(TEST_ACC2, token): FVal(2)}, unknown=set()),
        ):
            blockchain.ethereum.tokens.save_held_nft_module_tokens([TEST_ACC1, TEST_ACC2])

    balances = nfts.get_db_nft_balances(NFTFilterQuery.make())
    assert [(x['id'], x['price_in_asset'], x['manually_input']) for x in balances['entries']] == [
        (second, FVal(5), True),
    ]
    assert balances['total_value'] == 10 * Inquirer.find_main_currency_price(A_ETH)
    assert [x['asset'] for x in nfts.get_nfts_with_price(only_with_manual_prices=True)] == [second]
    assert nfts.delete_price_for_nft(Asset(second)) is True


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
@pytest.mark.parametrize('ignore_first', [False, True])
def test_legacy_erc1155_prices_after_transfer(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
        ignore_first: bool,
) -> None:
    """Keep the lowest eligible quote from older profiles with different prices per owner."""
    database = blockchain.database
    token = _create_token(database, '3', TokenKind.ERC1155)
    first, second = _nft_id(token, TEST_ACC1), _nft_id(token, TEST_ACC2)
    hold_nfts_on_chain(database, {first: TEST_ACC1, second: TEST_ACC2})
    assert (nfts := blockchain.get_module('nfts')) is not None
    nfts._save_held_nfts()
    nfts.add_nft_with_price(Asset(first), A_ETH, Price(FVal(5)))
    with database.user_write() as cursor:
        cursor.execute("UPDATE nfts SET last_price='2' WHERE identifier=?", (first,))
        if ignore_first:
            database.add_to_ignored_assets(cursor, Asset(first))

    hold_nfts_on_chain(database, {first: TEST_ACC1}, amount=FVal(0))
    hold_nfts_on_chain(database, {second: TEST_ACC2}, amount=FVal(2))
    with patch.object(nfts, '_get_all_nft_data', return_value=({}, 0)):
        nfts.query_balances([TEST_ACC1, TEST_ACC2])
        balances = nfts.get_db_nft_balances(NFTFilterQuery.make())
        assert balances['total_value'] == (10 if ignore_first else 4) * Inquirer.find_main_currency_price(A_ETH)  # noqa: E501

        hold_nfts_on_chain(database, {second: TEST_ACC2}, amount=FVal(0))
        nfts.query_balances([TEST_ACC1, TEST_ACC2])
        assert nfts.get_nfts_with_price(only_with_manual_prices=True) == []


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('mocked_current_prices', [{A_ETH: 2000}])
def test_manual_price_if_opensea_knows_some_owners(
        blockchain: ChainsAggregator,
        inquirer: Any,  # pylint: disable=unused-argument
) -> None:
    """Test that if OpenSea only has one of the owners of an ERC1155 token, the NFT of the other
    one and its manual price stay"""
    database = blockchain.database
    shared = _create_token(database, '3', TokenKind.ERC1155)
    first, second = _nft_id(shared, TEST_ACC1), _nft_id(shared, TEST_ACC2)
    hold_nfts_on_chain(database, {first: TEST_ACC1})
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    nfts._save_held_nfts()
    nfts.add_nft_with_price(from_asset=Asset(first), to_asset=A_ETH, price=Price(FVal(2)))

    hold_nfts_on_chain(database, {first: TEST_ACC1, second: TEST_ACC2})
    known_to_opensea = Mock(
        token_identifier=second,
        collection=None,
        price_in_asset=ONE,
        price_asset=A_ETH,
        image_url=None,
    )
    known_to_opensea.name = 'Ape'
    with patch.object(nfts, '_get_all_nft_data', return_value=({TEST_ACC2: [known_to_opensea]}, 1)):  # noqa: E501
        nfts.query_balances([TEST_ACC1, TEST_ACC2])

    with database.conn.read_ctx() as cursor:
        assert dict(cursor.execute('SELECT identifier, manual_price FROM nfts')) == {first: 1, second: 0}  # noqa: E501
        assert cursor.execute(
            'SELECT last_price FROM nfts WHERE identifier=?', (first,),
        ).fetchone() == ('2',)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_failure_of_opensea(blockchain: ChainsAggregator) -> None:
    """Test that the user is told that the prices are old, and that no NFT is lost"""
    hold_nfts_on_chain(blockchain.database, {
        _nft_id(_create_token(blockchain.database, '7')): TEST_ACC1,
    })
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    nfts.msg_aggregator = Mock()
    with patch.object(nfts, '_get_all_nft_data', side_effect=RemoteError(
        'too many requests',
        cause=FailureCause.RATE_LIMITED,
    )):
        nfts.query_balances([TEST_ACC1])
    nfts.msg_aggregator.add_warning.assert_called_once()
    assert nfts.get_db_nft_balances(NFTFilterQuery.make())['entries_found'] == 1


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
def test_nft_metadata_preserves_last_write(
        blockchain: ChainsAggregator,
        freezer: Any,
) -> None:
    """Refreshing a cached name must not make an older profile win a premium sync."""
    freezer.move_to('2026-01-01 00:00:00')
    database = blockchain.database
    token = _create_token(database)
    hold_nfts_on_chain(database, {(nft_id := _nft_id(token)): TEST_ACC1})
    assert (nfts := blockchain.get_module('nfts')) is not None
    nfts._save_held_nfts()
    with database.conn.read_ctx() as cursor:
        last_write = database.get_setting(cursor, 'last_write_ts')

    freezer.move_to('2026-01-01 02:00:00')
    chain = FakeChain({token: 'data:application/json,{"name":"Cardinal"}'})
    with patch.object(nfts.ethereum, 'multicall_2', chain.multicall_2):
        nfts.update_metadata()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT name FROM nfts').fetchone() == ('Cardinal',)
        assert database.get_setting(cursor, 'last_write_ts') == last_write

    nfts.add_nft_with_price(Asset(nft_id), A_ETH, Price(ONE))
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') > last_write


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1]])
@pytest.mark.parametrize('ethereum_modules', [['nfts'], []])
@pytest.mark.parametrize('max_tasks_num', [5])
def test_metadata_task(task_manager: TaskManager, ethereum_modules: list[str]) -> None:
    """Test that the metadata is updated periodically if the module of the NFTs is active, but not
    while history is queried"""
    get_task = task_manager._maybe_update_nft_metadata
    with task_manager.history_processing_coordinator.history_fetch():
        assert get_task() is None

    if len(ethereum_modules) == 0:
        assert get_task() is None
        return

    with patch('rotkehlchen.chain.ethereum.modules.nft.nfts.Nfts.update_metadata') as update:
        assert (tasks := get_task()) is not None
        wait(tasks)
    update.assert_called_once()
    assert get_task() is None, 'it just ran'


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ACC1, TEST_ACC2]])
@pytest.mark.parametrize('ethereum_modules', [['nfts']])
@pytest.mark.parametrize('ignore', [True, False])
def test_queued_metadata_retry_rechecks_eligibility(blockchain: ChainsAggregator, ignore: bool) -> None:  # noqa: E501
    """While a retry waits for the previous batch, its owner can be excluded or the NFT ignored."""
    db = blockchain.database
    token = _create_token(db, '7', TokenKind.ERC1155)
    identifier = _nft_id(token, TEST_ACC2)
    hold_nfts_on_chain(db, {identifier: TEST_ACC2, _nft_id(token, TEST_ACC1): TEST_ACC1})
    nfts = blockchain.get_module('nfts')
    assert nfts is not None
    nfts._save_held_nfts()

    def change_preferences() -> None:
        if ignore:
            with db.user_write() as cursor:
                db.add_to_ignored_assets(cursor, Asset(identifier))
        else:
            QueriedAddresses(db).add_queried_address_for_module('nfts', TEST_ACC1)

    with (
        patch.object(nfts, '_metadata_lock') as lock,
        patch('rotkehlchen.chain.ethereum.modules.nft.nfts.update_nft_metadata') as fetch,
    ):
        lock.__enter__.side_effect = change_preferences
        with pytest.raises(InputError, match='not held by a queried account or is ignored'):
            nfts.update_metadata(retry_identifier=identifier)
        fetch.assert_not_called()
