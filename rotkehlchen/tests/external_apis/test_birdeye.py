from typing import TYPE_CHECKING, Final

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_USD
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.errors.asset import UnsupportedAsset
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.externalapis.birdeye import Birdeye
from rotkehlchen.externalapis.moralis import Moralis
from rotkehlchen.fval import FVal
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import EVM_TOKEN_KINDS_TYPE, ChainID, Timestamp, TokenKind

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

A_SOLANA_USDC: Final = Asset('solana/token:EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')
A_BONK: Final = Asset('solana/token:DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263')
# A timestamp for which Birdeye should have Solana USDC price data (2023-11-14).
USDC_TIMESTAMP: Final = Timestamp(1700000000)


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_birdeye_current_prices(birdeye: Birdeye) -> None:
    """Query Birdeye for current prices of Solana and Ethereum tokens in one call. The
    tokens are grouped per chain and queried one token at a time, the free Standard
    package path. The batched probe is skipped because a free key answers it with a
    401, which the cassette recorder drops, so on replay the request would be unmatched."""
    birdeye._batching_supported = False
    prices = birdeye.query_multiple_current_prices(
        from_assets=[
            (usdc := A_SOLANA_USDC.resolve_to_asset_with_oracles()),
            (bonk := A_BONK.resolve_to_asset_with_oracles()),
            (dai := A_DAI.resolve_to_asset_with_oracles()),
        ],
        to_asset=A_USD.resolve_to_asset_with_oracles(),
    )
    assert FVal('0.9') < prices[usdc] < FVal('1.1'), f'unexpected Solana USDC price {prices[usdc]}'
    assert FVal('0.9') < prices[dai] < FVal('1.1'), f'unexpected DAI price {prices[dai]}'
    assert ZERO_PRICE < prices[bonk] < FVal('0.01'), f'unexpected BONK price {prices[bonk]}'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_birdeye_historical_price(birdeye: Birdeye) -> None:
    """Query Birdeye for a historical Solana USDC/USD price (a USD stablecoin, so the
    value should sit close to 1)."""
    price = birdeye.query_historical_price(
        from_asset=A_SOLANA_USDC,
        to_asset=A_USD,
        timestamp=USDC_TIMESTAMP,
    )
    assert FVal('0.9') < price < FVal('1.1'), f'unexpected Solana USDC historical price {price}'


def test_birdeye_unsupported_asset(birdeye: Birdeye) -> None:
    """Native ETH is neither a Solana nor an EVM token, so Birdeye cannot price it. This
    is resolved locally before any network call."""
    eth = A_ETH.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()

    assert birdeye.query_current_price(from_asset=eth, to_asset=usd) == ZERO_PRICE
    assert birdeye.query_multiple_current_prices(from_assets=[eth], to_asset=usd) == {}
    with pytest.raises(NoPriceForGivenTimestamp):
        birdeye.query_historical_price(
            from_asset=eth,
            to_asset=usd,
            timestamp=USDC_TIMESTAMP,
        )


@pytest.mark.parametrize('token_kind', [TokenKind.ERC20, TokenKind.ERC721, TokenKind.ERC1155])
def test_prices_by_contract_skip_nfts(
        database: DBHandler,
        token_kind: EVM_TOKEN_KINDS_TYPE,
) -> None:
    """Birdeye and Moralis only know the contract. Multiplying the amount of an NFT with the price
    of its contract would show a made up value."""
    token = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=token_kind,
        collectible_id=None if token_kind == TokenKind.ERC20 else '1',
    )
    for get_chain in (Birdeye._get_chain_and_address, Moralis._get_moralis_chain):
        if token_kind == TokenKind.ERC20:
            get_chain(token)
        else:
            with pytest.raises(UnsupportedAsset):
                get_chain(token)
