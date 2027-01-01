from contextlib import ExitStack
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.aggregator import ChainsAggregator
from rotkehlchen.chain.evm.manual_price_nfts import CIRCLES_HUB, GNOSIS_POAP, is_manual_price_nft
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_USD
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.price import HistoricalPriceBatch, PriceHistorian
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.types import ChainID, Price, Timestamp, TokenKind

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


def test_manual_price_collection_scope() -> None:
    assert not is_manual_price_nft(f'eip155:1/erc721:{GNOSIS_POAP}/1')
    assert not is_manual_price_nft(f'eip155:100/erc1155:{GNOSIS_POAP}/1')
    assert not is_manual_price_nft(f'eip155:100/erc20:{CIRCLES_HUB}')
    assert not is_manual_price_nft(f'eip155:100/erc721:{GNOSIS_POAP}')


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_manual_price_nfts(database: DBHandler, price_historian: PriceHistorian) -> None:
    """A full review queue of badges and personal currencies must never reach an oracle."""
    tokens = [
        get_or_create_evm_token(
            userdb=database, chain_id=ChainID.GNOSIS, evm_address=address,
            token_kind=TokenKind.ERC721 if address == GNOSIS_POAP else TokenKind.ERC1155,
            collectible_id=str(idx), name=symbol, symbol=symbol, decimals=decimals,
        )
        for address, symbol, decimals in (
            (GNOSIS_POAP, 'POAP', 0),
            (CIRCLES_HUB, 'CRC', 18),
        )
        for idx in range(250)
    ]
    assert (state := price_historian._oracle_state) is not None
    with ExitStack() as stack:
        current = stack.enter_context(patch.object(Inquirer, '_query_oracle_instances'))
        history = [
            stack.enter_context(patch.object(oracle, 'can_query_history', return_value=False))
            for oracle in state.instances
        ]
        assert Inquirer.find_prices_and_oracles(tokens, A_USD) == dict.fromkeys(
            tokens, (ZERO_PRICE, CurrentPriceOracle.DEFAULT),
        )
        batch = HistoricalPriceBatch(Timestamp(1700000000), A_USD, set(tokens))
        assert not batch.uncached_assets(state)
        for token in tokens:
            assert price_historian.query_historical_price(token, A_USD, batch.timestamp) == ZERO_PRICE  # noqa: E501

        poap, circles = tokens[0], tokens[-1]
        GlobalDBHandler.add_manual_latest_price(poap, A_USD, Price(ONE))
        assert Inquirer.find_prices([poap, circles], A_USD, ignore_cache=True) == {
            poap: ONE, circles: ZERO_PRICE,
        }
        assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
            from_asset=circles, to_asset=A_USD, timestamp=batch.timestamp,
            source=HistoricalPriceOracle.MANUAL, price=Price(ONE),
        ))
        assert price_historian.query_historical_price(circles, A_USD, batch.timestamp) == ONE
        assert price_historian.get_cached_daily_prices(
            [(poap, batch.timestamp), (circles, batch.timestamp)], A_USD, DAY_IN_SECONDS,
        ) == {(poap, batch.timestamp): ZERO_PRICE, (circles, batch.timestamp): ONE}
        current.assert_not_called()
        for query in history:
            query.assert_not_called()


def test_cached_nft_balance_prices(database: DBHandler) -> None:
    token = get_or_create_evm_token(
        userdb=database, chain_id=ChainID.GNOSIS, evm_address=GNOSIS_POAP,
        token_kind=TokenKind.ERC721, collectible_id='7', name='POAP', symbol='POAP', decimals=0,
    )
    assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
        from_asset=token, to_asset=A_USD, timestamp=(ts := Timestamp(1700000000)),
        source=HistoricalPriceOracle.DEFILLAMA, price=Price(ONE),
    ))
    assert ChainsAggregator.get_price_for_cached_balances(
        asset=token, timestamp=ts, main_currency=A_USD, price_cache={},
        manual_current_prices={}, only_cache=True,
    ) == ZERO_PRICE

    assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
        from_asset=token, to_asset=A_USD, timestamp=Timestamp(ts + 1),
        source=HistoricalPriceOracle.MANUAL, price=Price(FVal(2)),
    ))
    assert ChainsAggregator.get_price_for_cached_balances(
        asset=token, timestamp=ts, main_currency=A_USD, price_cache={},
        manual_current_prices={}, only_cache=True,
    ) == 2
    assert ChainsAggregator.get_price_for_cached_balances(
        asset=token, timestamp=ts, main_currency=A_USD, price_cache={},
        manual_current_prices={token.identifier: (A_USD, Price(ONE))}, only_cache=True,
    ) == ONE
