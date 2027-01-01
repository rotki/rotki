from enum import auto

from rotkehlchen.types import OracleSource


class CurrentPriceOracle(OracleSource):
    """Supported oracles for querying current prices"""
    COINGECKO = auto()
    CRYPTOCOMPARE = auto()
    ONCHAIN = auto()
    MANUALCURRENT = auto()
    BLOCKCHAIN = auto()
    FIAT = auto()
    DEFILLAMA = auto()
    KRAKEN = auto()
    ALCHEMY = auto()
    MORALIS = auto()
    BIRDEYE = auto()
    DEFAULT = auto()  # Intentional zero for assets only priced manually.


DEFAULT_CURRENT_PRICE_ORACLES_ORDER = (
    CurrentPriceOracle.KRAKEN,
    CurrentPriceOracle.DEFILLAMA,
    CurrentPriceOracle.COINGECKO,
    CurrentPriceOracle.ONCHAIN,
)

SETTABLE_CURRENT_PRICE_ORACLES = {  # only these oracles should be configurable and settable via the api  # noqa: E501
    CurrentPriceOracle.DEFILLAMA,
    CurrentPriceOracle.CRYPTOCOMPARE,
    CurrentPriceOracle.COINGECKO,
    CurrentPriceOracle.KRAKEN,
    CurrentPriceOracle.ONCHAIN,
    CurrentPriceOracle.ALCHEMY,
    CurrentPriceOracle.MORALIS,
    CurrentPriceOracle.BIRDEYE,
}
