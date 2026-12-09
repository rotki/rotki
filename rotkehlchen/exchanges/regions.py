from typing import Final, NamedTuple

from rotkehlchen.db.constants import BYBIT_REGION_KEY, GATE_LOCATION_KEY, OKX_LOCATION_KEY
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.locations.constants import LOCATION_BYBIT, LOCATION_GATE, LOCATION_OKX
from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin

# Name of the region in the API, in the exchange extras and in the exchange constructors
REGION_KEY: Final = 'region'
LEGACY_REGION_FIELDS: Final[dict[str, str]] = {
    LOCATION_GATE: GATE_LOCATION_KEY,
    LOCATION_OKX: OKX_LOCATION_KEY,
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


class RawExchangeRegion(NamedTuple):
    """Unresolved region fields from an edit request whose connector is looked up by identifier."""
    region: str | None
    gate_region: GateRegion | None
    okx_region: OkxRegion | None


EXCHANGE_REGIONS: Final[dict[str, RegionSetting]] = {
    LOCATION_BYBIT: RegionSetting(regions=BybitRegion, db_key=BYBIT_REGION_KEY),
    LOCATION_GATE: RegionSetting(regions=GateRegion, db_key=GATE_LOCATION_KEY),
    LOCATION_OKX: RegionSetting(regions=OkxRegion, db_key=OKX_LOCATION_KEY),
}


def resolve_exchange_region(
        connector: str,
        region: str | None,
        gate_region: GateRegion | None,
        okx_region: OkxRegion | None,
) -> ExchangeRegion | None:
    """Resolve and validate the exchange region for a connector.

    May raise InputError if the connector does not support regions, the region is invalid,
    or legacy and generic region fields conflict.
    """
    legacy_region: ExchangeRegion | None = (
        gate_region if connector == LOCATION_GATE else (
            okx_region if connector == LOCATION_OKX else None
        )
    )
    if region is None:
        return legacy_region

    if (region_setting := EXCHANGE_REGIONS.get(connector)) is None:
        raise InputError(f'{connector.title()} does not support selecting a region')

    try:
        resolved = region_setting.regions.deserialize(region)
    except DeserializationError as e:
        raise InputError(f'Invalid region {region} for {connector.title()}') from e

    if legacy_region is not None and legacy_region != resolved:
        raise InputError('Conflicting region values')

    return resolved
