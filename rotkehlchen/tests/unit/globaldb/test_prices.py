from contextlib import closing
from typing import TYPE_CHECKING

import pytest
import rsqlite

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import DAY_IN_SECONDS, ONE
from rotkehlchen.constants.assets import (
    A_BAL,
    A_BTC,
    A_CDAI,
    A_DAI,
    A_ETH,
    A_USD,
    A_USDC,
    A_USDT,
    A_WETH_ARB,
)
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.schema import DB_SCRIPT_CREATE_TABLES
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.tests.utils.constants import A_EUR
from rotkehlchen.types import Price, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.globaldb.handler import GlobalDBHandler


def test_create_globaldb_from_scratch() -> None:
    with closing(rsqlite.connect(':memory:')) as conn:
        conn.executescript(DB_SCRIPT_CREATE_TABLES)
        assert conn.execute(
            "SELECT seq FROM price_history_source_types WHERE type='M'",
        ).fetchone() == (HistoricalPriceOracle.ECB.value,)


def test_get_historical_price_range(globaldb, historical_price_test_data):  # pylint: disable=unused-argument
    assert globaldb.get_historical_price_range(
        from_asset=A_ETH,
        to_asset=A_EUR,
    ) == (Timestamp(1439048640), Timestamp(1618481196))
    assert globaldb.get_historical_price_range(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
    ) == (Timestamp(1439048640), Timestamp(1539713117))
    assert globaldb.get_historical_price_range(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
    ) == (Timestamp(1511626622), Timestamp(1618481196))
    assert globaldb.get_historical_price_range(
        from_asset=A_BTC,
        to_asset=A_EUR,
    ) == (Timestamp(1428994442), Timestamp(1618481102))

    # Also test that price not found returns None
    assert globaldb.get_historical_price_range(
        from_asset=A_BAL,
        to_asset=A_EUR,
    ) is None
    assert globaldb.get_historical_price_range(
        from_asset=A_ETH,
        to_asset=A_USD,
    ) is None
    assert globaldb.get_historical_price_range(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.MANUAL,
    ) is None


def test_get_historical_price_data(globaldb, historical_price_test_data):  # pylint: disable=unused-argument
    data = globaldb.get_historical_price_data(source=HistoricalPriceOracle.CRYPTOCOMPARE)
    assert data == [{
        'from_asset': 'BTC',
        'to_asset': 'EUR',
        'from_timestamp': 1428994442,
        'to_timestamp': 1539713117,
    }, {
        'from_asset': 'ETH',
        'to_asset': 'EUR',
        'from_timestamp': 1439048640,
        'to_timestamp': 1539713117,
    }]


def test_get_historical_price(globaldb, historical_price_test_data):  # pylint: disable=unused-argument
    # test normal operation, multiple arguments
    expected_entry = HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=Timestamp(1511626623),
        price=Price(FVal(396.56)),
    )
    price_entry = globaldb.get_historical_price(
        from_asset=A_ETH,
        to_asset=A_EUR,
        timestamp=1511627623,
        max_seconds_distance=3600,
    )
    assert expected_entry == price_entry
    price_entry = globaldb.get_historical_price(
        from_asset=A_ETH,
        to_asset=A_EUR,
        timestamp=1511627623,
        max_seconds_distance=3600,
        sources=(HistoricalPriceOracle.CRYPTOCOMPARE,),
    )
    assert expected_entry == price_entry
    price_entry = globaldb.get_historical_price(
        from_asset=A_ETH,
        to_asset=A_EUR,
        timestamp=1511627623,
        max_seconds_distance=3600,
        sources=(HistoricalPriceOracle.MANUAL,),
    )
    assert price_entry is None

    price_entry = globaldb.get_historical_price(
        from_asset=A_ETH,
        to_asset=A_EUR,
        timestamp=1511627623,
        max_seconds_distance=3600,
        sources=(HistoricalPriceOracle.CRYPTOCOMPARE, HistoricalPriceOracle.MANUAL),
    )
    assert expected_entry == price_entry

    # nothing in a small distance
    price_entry = globaldb.get_historical_price(
        from_asset=A_ETH,
        to_asset=A_EUR,
        timestamp=1511627623,
        max_seconds_distance=10,
    )
    assert price_entry is None
    # multiple possible entries, make sure closest is returned
    expected_entry = HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1618481101),
        price=Price(FVal(2049.76)),
    )
    price_entry = globaldb.get_historical_price(
        from_asset=A_ETH,
        to_asset=A_EUR,
        timestamp=1618481099,
        max_seconds_distance=3600,
    )
    assert expected_entry == price_entry

    # missing from asset
    price_entry = globaldb.get_historical_price(
        from_asset=A_BAL,
        to_asset=A_EUR,
        timestamp=1618481099,
        max_seconds_distance=3600,
    )
    assert price_entry is None

    # missing to asset
    price_entry = globaldb.get_historical_price(
        from_asset=A_ETH,
        to_asset=A_USD,
        timestamp=1618481099,
        max_seconds_distance=3600,
    )
    assert price_entry is None


@pytest.mark.parametrize('offset', [-60, 60])
def test_historical_lookups_exclude_current_overrides(
        globaldb: GlobalDBHandler,
        offset: int,
) -> None:
    """Match the historical lookup on both sides of a current-only override."""
    current = HistoricalPrice(
        A_CDAI, A_USD, HistoricalPriceOracle.MANUAL_CURRENT,
        (now := Timestamp(100)), Price(FVal('0.025')),
    )
    historical = HistoricalPrice(
        A_CDAI, A_USD, HistoricalPriceOracle.MANUAL,
        Timestamp(now + offset), Price(FVal('0.02')),
    )
    globaldb.add_historical_prices([historical, current])
    queries = [(A_CDAI, A_USD, now)]
    assert PriceHistorian.get_cached_prices([(A_CDAI, now)], A_USD, 60) == [
        historical._replace(timestamp=now),
    ]
    assert PriceHistorian.get_cached_prices([(A_CDAI, now)], A_USD, 59) == [None]
    assert globaldb.get_historical_price(
        A_CDAI, A_USD, now, 60, include_current=False,
    ) == historical
    assert globaldb.get_historical_price(A_CDAI, A_USD, now, 59, include_current=False) is None
    assert globaldb.get_historical_prices(queries, 60) == [current]
    assert globaldb.get_historical_price(A_CDAI, A_USD, now, 60) == current
    assert globaldb.get_historical_prices(queries, 0, current.source) == [current]
    assert globaldb.get_historical_price(A_CDAI, A_USD, now, 0, (current.source,)) == current


@pytest.mark.parametrize('offset', [-60, 0, 60])
@pytest.mark.parametrize('source', [
    HistoricalPriceOracle.DEFILLAMA,
    HistoricalPriceOracle.COINBASE,
])
def test_cached_conversion_uses_eligible_usd_price(
        globaldb: GlobalDBHandler,
        offset: int,
        source: HistoricalPriceOracle,
) -> None:
    """Another oracle's USD quote must not hide a usable native quote in the cache window."""
    ts = Timestamp(1704153600)
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, A_USD, source, Timestamp(ts + offset), Price(FVal(120))),
        HistoricalPrice(A_USD, A_EUR, HistoricalPriceOracle.ECB, ts, Price(FVal('0.75'))),
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.COINGECKO, ts, Price(FVal(150))),
    ])
    query = [(A_ETH, ts)]
    assert PriceHistorian.get_cached_prices(query, A_EUR, 60) == [
        HistoricalPrice(A_ETH, A_EUR, source, ts, Price(FVal(90))),
    ]
    assert PriceHistorian.get_cached_prices(query, A_EUR, 60, same_day=True) == [
        HistoricalPrice(A_ETH, A_EUR, source, ts, Price(FVal(90))) if offset >= 0 else None,
    ]
    if offset != 0:
        assert PriceHistorian.get_cached_prices(query, A_EUR, 59) == [None]


@pytest.mark.usefixtures('inquirer')
@pytest.mark.parametrize(('quote', 'target'), [(A_USDC, A_EUR), (A_USDT, A_USD), (A_EUR, A_USD)])
def test_daily_coinbase_fallback(globaldb: GlobalDBHandler, quote: Asset, target: Asset) -> None:
    """Rebuild the underlying price from the cached candle and that day's conversion."""
    ts = Timestamp(1704153600)
    pairs = [(A_ETH, ts), (A_WETH_ARB, ts)]
    rate = HistoricalPrice(quote, target, HistoricalPriceOracle.MANUAL, ts, Price(FVal('0.92')))
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, quote, HistoricalPriceOracle.COINBASE, ts, Price(FVal(2500))),
        HistoricalPrice(
            A_WETH_ARB, target, HistoricalPriceOracle.COINGECKO, ts, Price(FVal(2000)),
        ),
        rate._replace(timestamp=Timestamp(ts - 1)),
    ])
    assert PriceHistorian.get_cached_daily_prices(pairs, target, DAY_IN_SECONDS) == {
        (A_WETH_ARB, ts): FVal(2000),
    }
    globaldb.add_historical_prices([rate])
    assert PriceHistorian.get_cached_daily_prices(pairs, target, DAY_IN_SECONDS) == {
        (A_ETH, ts): FVal(2300), (A_WETH_ARB, ts): FVal(2300),
    }


@pytest.mark.parametrize('bad_entry', [False, True])
def test_compound_share_cache_changes(globaldb: GlobalDBHandler, bad_entry: bool) -> None:
    """Track only newly cached share prices, including the per-row retry of a bad batch."""
    entries = [
        HistoricalPrice(
            A_CDAI, A_USD, HistoricalPriceOracle.DEFILLAMA, Timestamp(300), Price(FVal('0.02')),
        ),
        HistoricalPrice(
            A_CDAI, A_USD, HistoricalPriceOracle.DEFILLAMA, Timestamp(200), Price(FVal('0.018')),
        ),
        HistoricalPrice(
            A_CDAI, A_USD, HistoricalPriceOracle.MANUAL_CURRENT, Timestamp(100), Price(ONE),
        ),
        HistoricalPrice(A_DAI, A_USD, HistoricalPriceOracle.DEFILLAMA, Timestamp(200), Price(ONE)),
    ]
    if bad_entry:
        entries.append(entries[0]._replace(from_asset=Asset('unknown-asset')))

    globaldb.add_historical_prices(entries)
    changes, _ = globaldb.get_manual_price_changes(-1)
    assert len(changes) == 1
    assert changes[0][1:] == (A_CDAI.identifier, A_USD.identifier, 200)
    globaldb.add_historical_prices(entries)
    assert globaldb.get_manual_price_changes(changes[0][0])[0] == []


def test_historical_price_lookup_uses_pair_timestamp_index(globaldb) -> None:
    """The lookup must narrow by pair and timestamp instead of scanning a pair's full history."""
    with globaldb.conn.read_ctx() as cursor:
        query_plan = cursor.execute(
            'EXPLAIN QUERY PLAN SELECT from_asset, to_asset, source_type, timestamp, price '
            'FROM price_history WHERE from_asset=? AND to_asset=? AND timestamp BETWEEN ? AND ? '
            'ORDER BY ABS(timestamp - ?), CASE WHEN source_type=? THEN 0 ELSE 1 END',
            (A_ETH.identifier, A_EUR.identifier, 1511624023, 1511631223, 1511627623, 'A'),
        ).fetchall()

    assert any(
        'idx_price_history_pair_timestamp' in row[-1]
        and 'timestamp>? AND timestamp<?' in row[-1]
        for row in query_plan
    )


def test_get_historical_price_same_day(globaldb) -> None:
    """same_day restricts lookups to the UTC day containing timestamp."""
    daystart = Timestamp(1704067200)  # 2024-01-01 00:00:00 UTC
    entry = HistoricalPrice(
        from_asset=A_EUR,
        to_asset=A_USD,
        source=HistoricalPriceOracle.XRATESCOM,
        timestamp=daystart,
        price=Price(FVal('1.1')),
    )
    globaldb.add_historical_prices([entry])

    assert globaldb.get_historical_price(
        from_asset=A_EUR,
        to_asset=A_USD,
        timestamp=Timestamp(daystart + DAY_IN_SECONDS - 1),
        max_seconds_distance=DAY_IN_SECONDS,
        same_day=True,
    ) == entry
    assert globaldb.get_historical_price(
        from_asset=A_EUR,
        to_asset=A_USD,
        timestamp=Timestamp(daystart + DAY_IN_SECONDS),
        max_seconds_distance=DAY_IN_SECONDS,
        same_day=True,
    ) is None
    assert globaldb.get_historical_price(
        from_asset=A_EUR,
        to_asset=A_USD,
        timestamp=Timestamp(daystart - 1),
        max_seconds_distance=DAY_IN_SECONDS,
        same_day=True,
    ) is None
    assert globaldb.get_historical_price(
        from_asset=A_EUR,
        to_asset=A_USD,
        timestamp=Timestamp(daystart + DAY_IN_SECONDS),
        max_seconds_distance=DAY_IN_SECONDS,
        same_day=False,
    ) == entry
