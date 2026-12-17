import logging
import threading
from typing import TYPE_CHECKING

from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.errors.defi import DefiPoolError
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.price import PriceQueryUnsupportedAsset
from rotkehlchen.globaldb.handler import GlobalDBHandler, price_asset_key
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.interfaces import CurrentPriceOracleInterface
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import Price
from rotkehlchen.utils.interfaces import DBSetterMixin

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset, AssetWithOracles
    from rotkehlchen.db.dbhandler import DBHandler


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class ManualCurrentOracle(CurrentPriceOracleInterface, DBSetterMixin):

    def __init__(self) -> None:
        super().__init__(oracle_name='manual current price oracle')
        self.db: DBHandler | None = None
        self._processing_pairs_local = threading.local()

    @property
    def processing_pairs(self) -> set[tuple[Asset, Asset]]:
        """Per-thread set of currently-evaluating pairs to guard against recursion safely."""
        pairs: set[tuple[Asset, Asset]] | None = getattr(self._processing_pairs_local, 'pairs', None)  # noqa: E501
        if pairs is None:
            pairs = set()
            self._processing_pairs_local.pairs = pairs
        return pairs

    def _get_name(self) -> str:
        return self.name

    def rate_limited_in_last(self, seconds: int | None = None) -> bool:
        return False

    def query_current_price(
            self,
            from_asset: AssetWithOracles,
            to_asset: AssetWithOracles,
    ) -> Price:
        """Searches for a manually specified current price for the `from_asset`.
        If found, converts it to a price in `to_asset` and returns it.
        Avoids recursion by skipping already processing asset pairs.
        """
        return self.query_multiple_current_prices(
            from_assets=[from_asset],
            to_asset=to_asset,
        ).get(from_asset, ZERO_PRICE)

    def query_multiple_current_prices(
            self,
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
    ) -> dict[AssetWithOracles, Price]:
        """Read manual prices in one query and reuse denomination conversions."""
        manual_prices = GlobalDBHandler.get_manual_current_prices(list(set(from_assets)))
        if len(manual_prices) == 0:
            return {}

        manual_prices_by_key = {
            price_asset_key(asset.identifier): manual_price
            for asset, manual_price in manual_prices.items()
        }
        processing_pairs = self.processing_pairs
        prices, conversion_prices = {}, {}
        for from_asset in from_assets:
            pair = from_asset, to_asset
            if pair in processing_pairs:
                log.warning(
                    'Recursive price query detected for from_asset=%s -> to_asset=%s. Skipping.',
                    from_asset,
                    to_asset,
                )
                continue
            if (manual_price := manual_prices_by_key.get(price_asset_key(from_asset.identifier))) is None:  # noqa: E501
                continue

            processing_pairs.add(pair)
            try:
                current_to_asset, current_price = manual_price
                if current_to_asset not in conversion_prices:
                    conversion_prices[current_to_asset] = Inquirer.find_price(
                        from_asset=current_to_asset,
                        to_asset=to_asset,
                    )
                prices[from_asset] = Price(current_price * conversion_prices[current_to_asset])
            except (DefiPoolError, PriceQueryUnsupportedAsset, RemoteError) as e:
                log.debug(
                    'Skipping manual price of %s to %s due to %s',
                    from_asset,
                    to_asset,
                    e,
                )
            finally:
                processing_pairs.remove(pair)

        return prices
