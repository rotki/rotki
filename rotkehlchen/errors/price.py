from typing import TYPE_CHECKING

from rotkehlchen.utils.misc import timestamp_to_date

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.types import Timestamp


class NoPriceForGivenTimestamp(Exception):
    def __init__(
            self,
            from_asset: Asset,
            to_asset: Asset,
            time: Timestamp,
            rate_limited: bool = False,
            cacheable_miss: bool = False,
            remote_error: bool = False,
    ) -> None:
        self.from_asset = from_asset
        self.to_asset = to_asset
        self.time = time
        self.rate_limited = rate_limited
        self.cacheable_miss = cacheable_miss
        self.remote_error = remote_error
        date_format = '%d/%m/%Y, %H:%M:%S'
        try:
            date = timestamp_to_date(ts=time, formatstr=date_format, treat_as_local=True)
        except OSError:
            date = timestamp_to_date(ts=time, formatstr=f'{date_format} UTC')

        super().__init__(
            f'Unable to query a historical price for "{from_asset.identifier}" '
            f'to "{to_asset.identifier}" at {date}',
        )


class PriceQueryUnsupportedAsset(Exception):
    def __init__(self, asset_name: str) -> None:
        self.asset_name = asset_name
        super().__init__(
            f'Unable to query historical price for unknown asset: "{self.asset_name}"')
