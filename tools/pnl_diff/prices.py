"""One price per (asset, currency, second), including a recorded absence of a price."""
import json
from typing import TYPE_CHECKING, Final

from rotkehlchen.constants import DAY_IN_SECONDS, HOUR_IN_SECONDS, ONE
from rotkehlchen.constants.assets import A_KFEE, A_USD
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.price import USD_PRICE_ORACLES, PriceHistorian
from rotkehlchen.history.types import DAILY_GRANULARITY_ORACLES, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.types import Price, Timestamp
from rotkehlchen.utils.misc import timestamp_to_daystart_timestamp

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.assets.asset import Asset

USD_SOURCES: Final = tuple(
    source for source in HistoricalPriceOracle
    if source in USD_PRICE_ORACLES or source == HistoricalPriceOracle.COINBASE
)


def _fiat_rate(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price | None:
    entry = GlobalDBHandler.get_historical_price(
        from_asset, to_asset, timestamp, max_seconds_distance=DAY_IN_SECONDS,
        same_day=True, include_current=False,
    )
    return None if entry is None else entry.price


def _cached_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price | None:
    if from_asset == to_asset:
        return Price(ONE)
    if (to_fiat := to_asset.is_fiat()) and from_asset.is_fiat():
        return _fiat_rate(from_asset, to_asset, timestamp)

    # KFEE and EURe resolve to a fiat pair. Other special assets still need hourly quotes.
    fiat_pair = to_fiat and (
        from_asset == A_KFEE or from_asset.identifier in Inquirer.eur_pegged_assets
    )
    if (special := PriceHistorian.get_price_for_special_asset(
        from_asset, to_asset, timestamp,
        max_seconds_distance=DAY_IN_SECONDS if fiat_pair else HOUR_IN_SECONDS,
    )) is not None:
        return special

    direct = GlobalDBHandler.get_historical_price(
        from_asset, to_asset, timestamp, max_seconds_distance=HOUR_IN_SECONDS,
        include_current=False,
    )
    if direct is None:
        direct = GlobalDBHandler.get_historical_price(
            from_asset, to_asset, timestamp_to_daystart_timestamp(timestamp),
            max_seconds_distance=0, sources=tuple(DAILY_GRANULARITY_ORACLES),
        )
    if direct is not None:
        return direct.price

    # A nearby USD quote can fall across midnight. The trade determines the UTC rate day.
    if to_fiat and to_asset != A_USD and (native := GlobalDBHandler.get_historical_price(
        from_asset, A_USD, timestamp, max_seconds_distance=HOUR_IN_SECONDS, sources=USD_SOURCES,
    )) is not None and (rate := _fiat_rate(A_USD, to_asset, timestamp)) is not None:
        return Price(native.price * rate)

    return None


class FrozenPrices:
    """Reuse the baseline's exact quotes. Resolve new requests only from the frozen global DB."""

    def __init__(self, path: Path) -> None:
        self.quotes: dict[tuple[str, str, Timestamp], str | None] = {}
        if path.exists():
            with path.open(encoding='utf8') as source:
                self.quotes = {
                    (asset, currency, ts): price
                    for asset, currency, ts, price in json.load(source)
                }
        self.requested: set[tuple[str, str, Timestamp]] = set()
        self.misses: set[tuple[str, str, Timestamp]] = set()

    def query_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
    ) -> Price:
        key = (from_asset.identifier, to_asset.identifier, timestamp)
        self.requested.add(key)
        if key not in self.quotes:
            try:
                price = _cached_price(from_asset, to_asset, timestamp)
            except (UnknownAsset, WrongAssetType):
                price = None
            self.quotes[key] = None if price is None else str(price)

        if (value := self.quotes[key]) is None:
            self.misses.add(key)
            raise NoPriceForGivenTimestamp(from_asset, to_asset, timestamp)
        return Price(FVal(value))

    def save(self, path: Path) -> None:
        with path.open('w', encoding='utf8') as output:
            json.dump([(*key, value) for key, value in self.quotes.items()], output)
