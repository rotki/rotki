from typing import Final, NamedTuple

from rotkehlchen.db.constants import BYBIT_REGION_KEY, GATE_LOCATION_KEY, OKX_LOCATION_KEY
from rotkehlchen.types import Location
from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin

# Name of the region in the API, in the exchange extras and in the exchange constructors
REGION_KEY: Final = 'region'
LEGACY_REGION_FIELDS: Final = {
    Location.GATE: GATE_LOCATION_KEY,
    Location.OKX: OKX_LOCATION_KEY,
}


class ExchangeRegion(SerializableEnumNameMixin):
    """Base of the regional entities an exchange serves through different API base URLs.

    Each member's value is that region's API base URL. Members serialize by name, so a URL
    can change without touching what is stored in the DB.
    """


class BybitRegion(ExchangeRegion):
    GLOBAL = 'https://api.bybit.com/v5'
    EEA = 'https://api.bybit.eu/v5'


class GateRegion(ExchangeRegion):
    GLOBAL = 'https://api.gateio.ws/api/v4'
    EUROPE = 'https://api.gateeu.com/api/v4'
    US = 'https://api.gate.us/api/v4'


class OkxRegion(ExchangeRegion):
    GLOBAL = 'https://www.okx.com/'
    EEA = 'https://my.okx.com/'
    US = 'https://app.okx.com/'


class RegionSetting(NamedTuple):
    regions: type[ExchangeRegion]
    db_key: str  # setting name in user_credentials_mappings. Per exchange for historical reasons


EXCHANGE_REGIONS: Final[dict[Location, RegionSetting]] = {
    Location.BYBIT: RegionSetting(regions=BybitRegion, db_key=BYBIT_REGION_KEY),
    Location.GATE: RegionSetting(regions=GateRegion, db_key=GATE_LOCATION_KEY),
    Location.OKX: RegionSetting(regions=OkxRegion, db_key=OKX_LOCATION_KEY),
}
