import logging
from collections import defaultdict
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.chain.ethereum.modules.compound.utils import is_compound_v2_share
from rotkehlchen.chain.ethereum.modules.yearn.constants import (
    CPT_YEARN_V1,
    CPT_YEARN_V2,
    CPT_YEARN_V3,
)
from rotkehlchen.chain.evm.decoding.balancer.constants import BALANCER_CACHE_TYPE_MAPPING
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V2, CPT_UNISWAP_V3
from rotkehlchen.chain.evm.decoding.uniswap.v3.utils import query_uniswap_v3_position_price
from rotkehlchen.chain.evm.decoding.velodrome.constants import CPT_AERODROME, CPT_VELODROME
from rotkehlchen.chain.evm.decoding.velodrome.utils import query_slipstream_position_price
from rotkehlchen.chain.evm.manual_price_nfts import is_manual_price_nft
from rotkehlchen.chain.evm.utils import (
    DailyPositionPrices,
    query_lp_price_from_uniswaplike_pool_contract,
)
from rotkehlchen.constants import DAY_IN_SECONDS, HOUR_IN_SECONDS, ONE, ZERO
from rotkehlchen.constants.assets import (
    A_ETH,
    A_ETH2,
    A_EUR,
    A_KFEE,
    A_USD,
)
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import TRANSIENT_FAILURE_CAUSES, FailureCause
from rotkehlchen.errors.defi import DefiPoolError
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.positions import (
    DAILY_POSITION_END,
    get_position_amounts,
    save_position_amounts,
)
from rotkehlchen.history.price_oracles.constants import COINBASE_FALLBACK_QUOTES
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import Price, Timestamp, TokenKind
from rotkehlchen.utils.misc import timestamp_to_daystart_timestamp, ts_now
from rotkehlchen.utils.mixins.penalizable_oracle import PenalizablePriceOracleMixin

from .types import (
    DAILY_GRANULARITY_ORACLES,
    HistoricalPrice,
    HistoricalPriceOracle,
    HistoricalPriceOracleInstance,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from rotkehlchen.chain.ethereum.oracles.onchain import OnchainPriceOracle
    from rotkehlchen.externalapis.alchemy import Alchemy
    from rotkehlchen.externalapis.birdeye import Birdeye
    from rotkehlchen.externalapis.coingecko import Coingecko
    from rotkehlchen.externalapis.cryptocompare import Cryptocompare
    from rotkehlchen.externalapis.defillama import Defillama, DefillamaHistoricalBatch
    from rotkehlchen.externalapis.moralis import Moralis
    from rotkehlchen.history.price_oracles.coinbase import CoinbaseHistoricalPriceOracle
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Don't cache historical price misses for timestamps newer than this age, so newly traded
# or not-yet-indexed tokens can be re-queried once indexers catch up.
PRICE_MISS_MIN_AGE_SECONDS: Final = DAY_IN_SECONDS

# These providers always quote in USD and convert other fiat currencies locally.
USD_PRICE_ORACLES: Final = {
    HistoricalPriceOracle.DEFILLAMA,
    HistoricalPriceOracle.ALCHEMY,
    HistoricalPriceOracle.MORALIS,
    HistoricalPriceOracle.BIRDEYE,
}

# Oracle conversions and LP valuation callbacks can re-enter the historian. They must
# inherit the backfill's UTC boundary without changing other concurrent price requests.
SAME_DAY_PRICES: Final[ContextVar[bool]] = ContextVar('same_day_prices', default=False)


def _fixed_price_component(asset: Asset) -> tuple[Asset, FVal] | None:
    if asset == A_ETH2:
        return A_ETH, ONE
    if asset == A_KFEE:
        return A_USD, FVal('0.01')
    if asset.identifier in Inquirer.eur_pegged_assets:
        return A_EUR, ONE

    return None


def _is_slipstream_position(token: EvmToken) -> bool:
    return (
        token.protocol in (CPT_AERODROME, CPT_VELODROME) and
        token.token_kind == TokenKind.ERC721
    )


def _requires_share_price(token: EvmToken) -> bool:
    """Composition weights don't give the historical exchange rate of these shares."""
    return (
        is_compound_v2_share(token) or
        token.protocol in BALANCER_CACHE_TYPE_MAPPING or
        token.protocol in (CPT_YEARN_V1, CPT_YEARN_V2, CPT_YEARN_V3)
    )


def _daily_price_components(
        asset: Asset,
        main_asset: str | None,
) -> list[tuple[Asset, FVal]] | None:
    """Return fixed legs once per asset, or None for positions whose amounts vary by day."""
    if (component := _fixed_price_component(asset)) is not None:
        return [component]

    if asset.is_evm_token():
        token = asset.resolve_to_evm_token()
        if token.protocol in (CPT_UNISWAP_V2, CPT_UNISWAP_V3) or _is_slipstream_position(token):
            return None
        if _requires_share_price(token):
            return []  # these positions need a cached quote for the position itself

        if token.underlying_tokens:
            return [
                (Asset(item.get_identifier(parent_chain=token.chain_id)), item.weight)
                for item in token.underlying_tokens
            ]

    if main_asset is not None and main_asset != asset.identifier:
        return [(Asset(main_asset), ONE)]

    return []


def _outage_flags(error: RemoteError) -> tuple[bool, bool]:
    """The rate_limited and remote_error flags for a price query that failed with `error`.

    They are raised only if a later retry may get past the failure. A rejection such as a
    401 for history beyond the plan or a 404 for a delisted id is final. A rate limit is
    known by its cause, since only some sources have a status code to report.
    """
    return (
        error.cause == FailureCause.RATE_LIMITED or
        error.error_code == HTTPStatus.TOO_MANY_REQUESTS
    ), error.cause in TRANSIENT_FAILURE_CAUSES


def _raise_on_outage(
        error: RemoteError | NoPriceForGivenTimestamp,
        from_asset: Asset,
        to_asset: Asset,
        timestamp: Timestamp,
) -> None:
    """Raise NoPriceForGivenTimestamp for `from_asset` if `error` says that a later retry
    may find its price, so that an outage is not taken for a missing price."""
    if isinstance(error, NoPriceForGivenTimestamp):
        rate_limited, remote_error = error.rate_limited, error.remote_error
    else:
        rate_limited, remote_error = _outage_flags(error)

    if rate_limited or remote_error:
        raise NoPriceForGivenTimestamp(
            from_asset=from_asset,
            to_asset=to_asset,
            time=timestamp,
            rate_limited=rate_limited,
            remote_error=remote_error,
        ) from error


def _price_or_miss(
        price: Price | None,
        from_asset: Asset,
        to_asset: Asset,
        timestamp: Timestamp,
) -> Price:
    """Return the price of a pool or position read from the chain. One that can't be read
    has no price, and the oracles don't price pool tokens or positions either, so it is a
    miss without asking them on every query."""
    if price is None:
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    return price


def query_price_or_use_default(
        asset: Asset,
        time: Timestamp,
        default_value: FVal,
        location: str,
) -> Price:
    """Query price in the user's main currency, or use default if unavailable"""
    main_currency = CachedSettings().main_currency
    try:
        price = PriceHistorian().query_historical_price(
            from_asset=asset,
            to_asset=main_currency,
            timestamp=time,
        )
    except (RemoteError, NoPriceForGivenTimestamp):
        log.error(
            f'Could not query price for {asset.identifier} and time {time} in {main_currency=} '
            f'when processing {location}. Assuming price of {default_value!s}',
        )
        price = Price(default_value)

    return price


@dataclass(slots=True)
class HistoricalPriceBatch:
    """Hints for one second of a sequential walk. Only the requested asset goes through
    the historian, so speculative quotes cannot change cache priority or trigger fallbacks.
    """
    timestamp: Timestamp
    target: Asset
    assets: set[Asset]
    defillama: DefillamaHistoricalBatch | None = None

    def uncached_assets(self, state: HistoricalOracleState) -> set[Asset]:
        """Resolve ordinary collection members and omit already priced or complex positions."""
        mains = AssetResolver.get_collection_main_assets({a.identifier for a in self.assets})
        candidates = set()
        for asset in self.assets:
            if is_manual_price_nft(asset.identifier):
                continue
            try:
                components = _daily_price_components(asset, mains.get(asset.identifier))
                if components is None or len(components) > 1:
                    continue
                candidate = components[0][0] if components else asset
                if candidate != self.target and not candidate.is_fiat():
                    candidates.add(candidate)
            except (UnknownAsset, WrongAssetType):
                continue  # Let the normal lookup handle the asset if it is needed.

        def exclude_cached(
                target: Asset,
                timestamp: Timestamp,
                sources: tuple[HistoricalPriceOracle, ...],
                distance: int,
        ) -> None:
            for quote in GlobalDBHandler.get_historical_prices(
                query_data=[(asset, target, timestamp) for asset in candidates],
                source=set(sources),
                max_seconds_distance=distance,
                same_day=SAME_DAY_PRICES.get(),
            ):
                if quote is not None:
                    candidates.discard(quote.from_asset)

        exclude_cached(self.target, self.timestamp, state.cache_sources, HOUR_IN_SECONDS)
        if daily_sources := state.daily_sources:
            exclude_cached(
                self.target, timestamp_to_daystart_timestamp(self.timestamp), daily_sources, 0,
            )
        oracle = state.oracles[0]
        if oracle in USD_PRICE_ORACLES and self.target != A_USD and self.target.is_fiat():
            exclude_cached(A_USD, self.timestamp, (oracle,), HOUR_IN_SECONDS)
        return {
            asset for asset in candidates if (oracle, self.timestamp) not in
            GlobalDBHandler.get_historical_price_misses(asset, (self.timestamp,))
        }


HISTORICAL_PRICE_BATCH: Final[ContextVar[HistoricalPriceBatch | None]] = ContextVar(
    'historical_price_batch', default=None,
)


class HistoricalOracleState(NamedTuple):
    """The oracle order and the matching oracle instances.

    Kept as a single immutable unit swapped with one attribute assignment so that
    concurrent history queries can never observe a new oracle list paired with the
    old instances (or vice versa) while set_oracles_order runs on another thread.
    """
    oracles: tuple[HistoricalPriceOracle, ...]
    instances: list[HistoricalPriceOracleInstance]

    @property
    def cache_sources(self) -> tuple[HistoricalPriceOracle, ...]:
        """Keep legacy CryptoCompare history available after its removal from the defaults."""
        sources = (HistoricalPriceOracle.MANUAL, HistoricalPriceOracle.XRATESCOM, *self.oracles)
        if HistoricalPriceOracle.CRYPTOCOMPARE not in self.oracles:
            return (*sources, HistoricalPriceOracle.CRYPTOCOMPARE)
        return sources

    @property
    def daily_sources(self) -> tuple[HistoricalPriceOracle, ...]:
        return tuple(source for source in self.oracles if source in DAILY_GRANULARITY_ORACLES)


class PriceHistorian:
    __instance: PriceHistorian | None = None
    _cryptocompare: Cryptocompare
    _coingecko: Coingecko
    _defillama: Defillama
    _alchemy: Alchemy
    _moralis: Moralis
    _birdeye: Birdeye
    _coinbase: CoinbaseHistoricalPriceOracle | None
    _onchain: OnchainPriceOracle
    _oracle_state: HistoricalOracleState | None = None

    def __new__(   # noqa: PYI034  # singleton is an exception
            cls,
            data_directory: Path | None = None,
            cryptocompare: Cryptocompare | None = None,
            coingecko: Coingecko | None = None,
            defillama: Defillama | None = None,
            alchemy: Alchemy | None = None,
            moralis: Moralis | None = None,
            birdeye: Birdeye | None = None,
            coinbase: CoinbaseHistoricalPriceOracle | None = None,
            onchain: OnchainPriceOracle | None = None,
    ) -> PriceHistorian:
        if PriceHistorian.__instance is not None:
            return PriceHistorian.__instance

        error_msg = 'arguments should be given at the first instantiation'
        assert data_directory, error_msg
        assert cryptocompare, error_msg
        assert coingecko, error_msg
        assert defillama, error_msg
        assert alchemy, error_msg
        assert moralis, error_msg
        assert birdeye, error_msg
        assert onchain, error_msg

        PriceHistorian.__instance = object.__new__(cls)
        PriceHistorian._cryptocompare = cryptocompare
        PriceHistorian._coingecko = coingecko
        PriceHistorian._defillama = defillama
        PriceHistorian._alchemy = alchemy
        PriceHistorian._moralis = moralis
        PriceHistorian._birdeye = birdeye
        PriceHistorian._coinbase = coinbase
        PriceHistorian._onchain = onchain

        return PriceHistorian.__instance

    @property
    def _oracles(self) -> tuple[HistoricalPriceOracle, ...] | None:
        """Convenience view into _oracle_state. Code needing the oracle/instance
        pairing must read _oracle_state once instead of combining these properties."""
        return state.oracles if (state := self._oracle_state) is not None else None

    @property
    def _oracle_instances(self) -> list[HistoricalPriceOracleInstance] | None:
        return state.instances if (state := self._oracle_state) is not None else None

    @staticmethod
    def set_oracles_order(oracles: Sequence[HistoricalPriceOracle]) -> None:
        assert len(oracles) != 0 and len(oracles) == len(set(oracles)), (
            "Oracles can't be empty or have repeated items"
        )
        instance = PriceHistorian()
        # Build both locally and publish them with a single _oracle_state assignment
        # so concurrent readers never observe a mismatched oracle/instance pairing
        new_oracles = tuple(
            oracle for oracle in oracles
            if (
                (
                    oracle != HistoricalPriceOracle.CRYPTOCOMPARE or
                    instance._cryptocompare.has_api_key()
                ) and (
                    oracle != HistoricalPriceOracle.COINBASE or
                    instance._coinbase is not None
                )
            )
        )
        instance._oracle_state = HistoricalOracleState(
            oracles=new_oracles,
            instances=[getattr(instance, f'_{oracle!s}') for oracle in new_oracles],
        )

    @staticmethod
    def _get_cached_price_or_query(
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            max_seconds_distance: int | None,
    ) -> Price | None:
        """Helper method to get price from cache if `max_seconds_distance`
        is given, otherwise query normally.
        """
        if from_asset == to_asset:
            return Price(ONE)

        if max_seconds_distance is not None:
            cached_price_entry = GlobalDBHandler.get_historical_price(
                from_asset=from_asset,
                to_asset=to_asset,
                timestamp=timestamp,
                max_seconds_distance=max_seconds_distance,
                include_current=False,
                same_day=from_asset.is_fiat() and to_asset.is_fiat(),
            )
            # we return None here by design to avoid making remote queries in cache-only mode
            return cached_price_entry.price if cached_price_entry is not None else None
        else:
            return PriceHistorian.query_historical_price(
                from_asset=from_asset,
                to_asset=to_asset,
                timestamp=timestamp,
            )

    @staticmethod
    def get_price_for_special_asset(
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            max_seconds_distance: int | None = None,
    ) -> Price | None:
        """
        Query the historical price on `timestamp` for `from_asset` in `to_asset`
        for the case where `from_asset` needs a special handling.

        Can return None if the from asset is not in the list of special cases

        Args:
            from_asset: The ticker symbol of the asset for which we want to know
                        the price.
            to_asset: The ticker symbol of the asset against which we want to
                      know the price.
            timestamp: The timestamp at which to query the price
            max_seconds_distance: Maximum time distance for cache lookups

        May raise:
        - NoPriceForGivenTimestamp if we can't find a price for the asset in the given
        timestamp from the external service.
        """
        if is_manual_price_nft(from_asset.identifier):
            if (manual := GlobalDBHandler.get_historical_price(
                from_asset=from_asset,
                to_asset=to_asset,
                timestamp=timestamp,
                max_seconds_distance=HOUR_IN_SECONDS if max_seconds_distance is None else max_seconds_distance,  # noqa: E501
                sources=(HistoricalPriceOracle.MANUAL,),
                same_day=SAME_DAY_PRICES.get(),
            )) is not None:
                return manual.price

            return ZERO_PRICE

        if (component := _fixed_price_component(from_asset)) is not None:
            base_asset, factor = component
            price = PriceHistorian._get_cached_price_or_query(
                from_asset=base_asset,
                to_asset=to_asset,
                timestamp=timestamp,
                max_seconds_distance=max_seconds_distance,
            )
            return Price(price * factor) if price is not None else None

        if from_asset.is_evm_token():
            evm_token = from_asset.resolve_to_evm_token()
            if (
                evm_token.protocol in (CPT_UNISWAP_V2, CPT_UNISWAP_V3) or
                _is_slipstream_position(evm_token)
            ):
                if max_seconds_distance is not None:
                    cached_price_entry = GlobalDBHandler.get_historical_price(
                        from_asset=from_asset,
                        to_asset=to_asset,
                        timestamp=timestamp,
                        max_seconds_distance=max_seconds_distance,
                        include_current=False,
                    )
                    return cached_price_entry.price if cached_price_entry is not None else None

                try:
                    position_price = PriceHistorian.query_uniswap_position_price(
                        pool_token=evm_token,
                        pool_token_amount=ONE,
                        to_asset=to_asset,
                        timestamp=timestamp,
                    )
                except (RemoteError, NoPriceForGivenTimestamp) as e:
                    _raise_on_outage(e, from_asset=from_asset, to_asset=to_asset, timestamp=timestamp)  # noqa: E501
                    log.error(
                        'Could not query liquidity position price',
                        asset=from_asset.identifier,
                        timestamp=timestamp,
                        error=str(e),
                    )
                    return None

                return _price_or_miss(position_price, from_asset, to_asset, timestamp)

            if _requires_share_price(evm_token):
                return None

            if len(evm_token.underlying_tokens) != 0:
                aggregated_price = ZERO
                for underlying_token in evm_token.underlying_tokens:
                    underlying_asset = EvmToken(underlying_token.get_identifier(parent_chain=evm_token.chain_id))  # noqa: E501
                    if (underlying_price := PriceHistorian._get_cached_price_or_query(
                        from_asset=underlying_asset,
                        to_asset=to_asset,
                        timestamp=timestamp,
                        max_seconds_distance=max_seconds_distance,
                    )) is None:
                        # if any underlying token can't be priced the aggregated price would be
                        # incomplete (too low), so treat the whole token as unpriced instead of
                        # returning a partial value the user would mistake for the real one.
                        return None

                    aggregated_price += FVal(underlying_price) * underlying_token.weight

                if aggregated_price != ZERO:
                    return Price(aggregated_price)

        # Prefer the collection's main asset so members with differing oracle mappings
        # still get the same price. If it has no price at this timestamp (for example,
        # before POL existed), fall through to the member's own cache and oracles.
        # If its sources were unreachable, the member's own price may be the wrong one
        # this redirect avoids, so raise and let a later retry ask the main asset again.
        # Mirrors Inquirer._maybe_replace_asset when the main asset can be priced.
        if (
            (main_asset_id := AssetResolver.get_collection_main_asset(from_asset.identifier)) is not None and  # noqa: E501
            main_asset_id != from_asset.identifier  # the main asset is a member of its own collection  # noqa: E501
        ):
            try:
                return PriceHistorian._get_cached_price_or_query(
                    from_asset=Asset(main_asset_id),
                    to_asset=to_asset,
                    timestamp=timestamp,
                    max_seconds_distance=max_seconds_distance,
                )
            except NoPriceForGivenTimestamp as e:
                if e.rate_limited or e.remote_error:
                    raise

        return None

    @staticmethod
    def query_historical_price(
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
    ) -> Price:
        """
        Query the historical price on `timestamp` for `from_asset` in `to_asset`.
        So how much `to_asset` does 1 unit of `from_asset` cost.

        Args:
            from_asset: The ticker symbol of the asset for which we want to know
                        the price.
            to_asset: The ticker symbol of the asset against which we want to
                        know the price.
            timestamp: The timestamp at which to query the price

        May raise:
        - NoPriceForGivenTimestamp if we can't find a price for the asset in the given
        timestamp from the external service.
        """
        log.debug(
            'Querying historical price',
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=timestamp,
        )
        if from_asset == to_asset:
            return Price(ONE)

        # A daily backfill and its recursive position legs must honor the same
        # manual overrides as a cache-only read, before any collection redirects.
        if (end := DAILY_POSITION_END.get()) is not None:
            pair = (from_asset, timestamp)
            if (cached := PriceHistorian.get_cached_daily_prices(
                assets_timestamp=[pair],
                target_asset=to_asset,
                max_seconds_distance=DAY_IN_SECONDS,
                to_timestamp=end,
            ).get(pair)) is not None:
                return cached

        special_asset_price = PriceHistorian().get_price_for_special_asset(
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=timestamp,
        )
        if special_asset_price is not None:
            return special_asset_price

        # Querying historical forex data is attempted first via the external apis
        # and then via any price oracle that has fiat to fiat.
        from_is_fiat = False
        to_is_fiat = False
        with suppress(UnknownAsset):
            from_is_fiat = from_asset.is_fiat()
            to_is_fiat = to_asset == A_USD or to_asset.is_fiat()

        rate_limited = False
        remote_error = False
        if from_is_fiat and to_is_fiat:
            with suppress(UnknownAsset, WrongAssetType):
                from_asset = from_asset.resolve_to_fiat_asset()
                to_asset = to_asset.resolve_to_fiat_asset()
                try:
                    price = Inquirer().query_historical_fiat_exchange_rates(
                        from_fiat_currency=from_asset,
                        to_fiat_currency=to_asset,
                        timestamp=timestamp,
                    )
                except RemoteError as e:  # an oracle may still have the rate
                    rate_limited, remote_error = _outage_flags(e)
                else:
                    if price is not None:
                        return price

        instance = PriceHistorian()
        # Read the state once: a concurrent set_oracles_order swaps it atomically, while
        # two separate attribute loads could pair oracles with mismatched instances
        state = instance._oracle_state
        assert state is not None, 'PriceHistorian should never be called before setting the oracles'  # noqa: E501
        oracles, oracle_instances = state.oracles, state.instances
        if (cached_price_entry := GlobalDBHandler.get_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=timestamp,
            max_seconds_distance=HOUR_IN_SECONDS,
            sources=state.cache_sources,
            same_day=SAME_DAY_PRICES.get() or (from_is_fiat and to_is_fiat),
        )) is not None:
            return cached_price_entry.price

        # Daily-granularity oracles have a single price per UTC day, cached at the
        # day-start timestamp, so any same-day query can reuse it without a remote call
        daystart_ts = timestamp_to_daystart_timestamp(timestamp)
        if (cached_price_entry := GlobalDBHandler.get_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=daystart_ts,
            max_seconds_distance=0,
            sources=state.daily_sources,
        )) is not None:
            return cached_price_entry.price

        # Point-in-time misses are keyed by the exact timestamp: absence at one moment does
        # not prove absence later in the same hour (e.g. before a token starts trading)
        cached_misses, miss_guard = GlobalDBHandler.get_historical_price_misses_and_guard(
            from_asset=from_asset,
            timestamps=(timestamp, daystart_ts),
        )
        now = ts_now()
        today_daystart_ts = timestamp_to_daystart_timestamp(now)
        candidate_misses: list[tuple[HistoricalPriceOracle, Timestamp]] = []
        # else cryptocompare also has historical fiat to fiat data
        for oracle, oracle_instance in zip(oracles, oracle_instances, strict=True):
            is_daily = oracle in DAILY_GRANULARITY_ORACLES
            oracle_ts = daystart_ts if is_daily else timestamp
            if (oracle, oracle_ts) in cached_misses:
                continue

            # Keep the native quote and the fiat leg separate. An ECB correction
            # can then change the conversion without refetching the crypto price.
            convert_usd = (
                not from_is_fiat and to_is_fiat and to_asset != A_USD and
                oracle in USD_PRICE_ORACLES
            )
            cached_usd = GlobalDBHandler.get_historical_price(
                from_asset=from_asset,
                to_asset=A_USD,
                timestamp=timestamp,
                max_seconds_distance=HOUR_IN_SECONDS,
                sources=(oracle,),
                same_day=SAME_DAY_PRICES.get(),
            ) if convert_usd else None
            try:
                if cached_usd is None and not oracle_instance.can_query_history(
                    from_asset=from_asset,
                    to_asset=to_asset,
                    timestamp=timestamp,
                ):
                    # An oracle set aside after repeated failures may answer once its penalty
                    # ends, and one skipped after a rate limit once the wait is over. Another
                    # oracle's miss doesn't settle it: no two oracles look up the same price point
                    if isinstance(oracle_instance, PenalizablePriceOracleMixin):
                        if oracle_instance.skipped_for_penalty(
                            from_asset=from_asset,
                            to_asset=to_asset,
                            timestamp=timestamp,
                        ):
                            remote_error = True
                        elif oracle_instance.skipped_for_rate_limit(
                            from_asset=from_asset,
                            to_asset=to_asset,
                            timestamp=timestamp,
                        ):
                            rate_limited = True
                    continue

                if cached_usd is not None:
                    price = cached_usd.price
                else:
                    quote_asset = A_USD if convert_usd else to_asset
                    price = oracle_instance.query_historical_price(
                        from_asset=from_asset,
                        to_asset=quote_asset,
                        timestamp=timestamp,
                    )
                    # Coinbase selects and caches its own native trading pair.
                    if oracle != HistoricalPriceOracle.COINBASE:
                        GlobalDBHandler.add_historical_prices([HistoricalPrice(
                            from_asset=from_asset,
                            to_asset=quote_asset,
                            source=oracle,
                            timestamp=oracle_ts,
                            price=price,
                        )])
                if convert_usd:
                    price = Price(price * instance.query_historical_price(
                        from_asset=A_USD,
                        to_asset=to_asset,
                        timestamp=timestamp,
                    ))
            except NoPriceForGivenTimestamp as e:
                if (
                    e.rate_limited is False and
                    e.remote_error is False and
                    e.cacheable_miss and
                    e.from_asset == from_asset and (
                        daystart_ts < today_daystart_ts if is_daily
                        else timestamp <= now - PRICE_MISS_MIN_AGE_SECONDS
                    )
                ):
                    candidate_misses.append((oracle, oracle_ts))
                else:
                    rate_limited = rate_limited or e.rate_limited
                    remote_error = remote_error or e.remote_error
                continue
            except (
                PriceQueryUnsupportedAsset,
                UnknownAsset,
                WrongAssetType,
            ):
                continue
            except RemoteError as e:
                error_rate_limited, error_remote_error = _outage_flags(e)
                rate_limited = rate_limited or error_rate_limited
                remote_error = remote_error or error_remote_error
                continue

            log.debug(
                f'Historical price oracle {oracle} got price',
                price=price,
                from_asset=from_asset,
                to_asset=to_asset,
                timestamp=timestamp,
            )
            # Persist daily-granularity misses even when a later point-in-time oracle
            # succeeds so later same-day queries don't keep hitting the daily oracle
            if len(daily_misses := [
                miss for miss in candidate_misses if miss[0] in DAILY_GRANULARITY_ORACLES
            ]) != 0:
                GlobalDBHandler.add_historical_price_misses(
                    from_asset=from_asset,
                    misses=daily_misses,
                    expected_guard=miss_guard,
                )
            return price

        # oracles price crypto in fiat but not fiat in crypto, so invert the crypto to fiat price.
        if from_is_fiat and not to_is_fiat:
            try:
                if (inverse_price := PriceHistorian.query_historical_price(
                    from_asset=to_asset,
                    to_asset=from_asset,
                    timestamp=timestamp,
                )) != ZERO:
                    return Price(ONE / inverse_price)
            except NoPriceForGivenTimestamp as e:
                rate_limited = rate_limited or e.rate_limited
                remote_error = remote_error or e.remote_error
        elif len(candidate_misses) != 0:
            GlobalDBHandler.add_historical_price_misses(
                from_asset=from_asset,
                misses=candidate_misses,
                expected_guard=miss_guard,
            )

        raise NoPriceForGivenTimestamp(
            from_asset=from_asset,
            to_asset=to_asset,
            time=timestamp,
            rate_limited=rate_limited,
            remote_error=remote_error,
        )

    @staticmethod
    def get_cached_prices(
            assets_timestamp: list[tuple[Asset, Timestamp]],
            target_asset: Asset,
            max_seconds_distance: int,
            *,
            same_day: bool = False,
    ) -> list[HistoricalPrice | None]:
        """Prefer direct prices, then convert cached native quotes without network lookups."""
        prices = GlobalDBHandler.get_historical_prices(
            query_data=[(asset, target_asset, ts) for asset, ts in assets_timestamp],
            max_seconds_distance=max_seconds_distance,
            include_current=False,
            same_day=same_day,
        )
        missing = []
        stale = []
        for idx, (asset, ts) in enumerate(assets_timestamp):
            if is_manual_price_nft(asset.identifier):
                if (row := prices[idx]) is not None and row.source != HistoricalPriceOracle.MANUAL:
                    stale.append(idx)
            elif prices[idx] is None and not asset.is_fiat():
                missing.append((idx, asset, ts))

        if stale:  # Older oracle quotes may be closer than the user's manual prices.
            manual = GlobalDBHandler.get_historical_prices(
                query_data=[(assets_timestamp[i][0], target_asset, assets_timestamp[i][1])
                            for i in stale],
                max_seconds_distance=max_seconds_distance,
                source=HistoricalPriceOracle.MANUAL,
                same_day=same_day,
            )
            for idx, manual_quote in zip(stale, manual, strict=True):
                prices[idx] = manual_quote

        if len(missing) == 0:
            return prices

        # Avoid rechecking every missing day for markets that were never cached.
        coinbase_pairs = GlobalDBHandler.get_historical_price_pairs(
            assets={asset for _, asset, _ in missing},
            quotes=COINBASE_FALLBACK_QUOTES,
            source=HistoricalPriceOracle.COINBASE,
        )
        for quote in COINBASE_FALLBACK_QUOTES:
            if len(missing) == 0:
                break
            if quote == target_asset:
                continue

            # Only Coinbase persists a non-USD fallback candle. Other providers'
            # unrelated trading pairs must not be used to synthesize a quote.
            use_usd = quote == A_USD and target_asset.is_fiat()
            candidates = [
                (idx, asset, ts) for idx, asset, ts in missing
                if use_usd or (asset.identifier, quote.identifier) in coinbase_pairs
            ]
            if not candidates:
                continue

            native_prices = GlobalDBHandler.get_historical_prices(
                query_data=[(asset, quote, ts) for _, asset, ts in candidates],
                max_seconds_distance=max_seconds_distance,
                same_day=same_day,
                source=(
                    USD_PRICE_ORACLES | {HistoricalPriceOracle.COINBASE}
                    if use_usd else HistoricalPriceOracle.COINBASE
                ),
            )
            conversions = [
                (idx, native)
                for (idx, _, _), native in zip(candidates, native_prices, strict=True)
                if native is not None
            ]
            if not conversions:
                continue

            rates = GlobalDBHandler.get_historical_prices(
                query_data=[(quote, target_asset, native.timestamp) for _, native in conversions],
                max_seconds_distance=max_seconds_distance,
                include_current=False,
                same_day=True,
            )
            for (idx, native), rate in zip(conversions, rates, strict=True):
                if rate is not None:
                    prices[idx] = native._replace(
                        to_asset=target_asset,
                        price=Price(native.price * rate.price),
                    )
            missing = [item for item in missing if prices[item[0]] is None]
        return prices

    @staticmethod
    def get_cached_daily_prices(
            assets_timestamp: list[tuple[Asset, Timestamp]],
            target_asset: Asset,
            max_seconds_distance: int,
            to_timestamp: Timestamp | None = None,
    ) -> dict[tuple[Asset, Timestamp], Price]:
        """Price the requested pairs and their components together, without network lookups."""
        components: dict[Asset, list[tuple[Asset, FVal]] | None] = {}
        positions: dict[tuple[Asset, Timestamp], list[tuple[Asset, FVal]]] = {}
        pairs = set(assets_timestamp)
        pending = pairs
        while pending:
            assets = {asset for asset, _ in pending if asset != target_asset} - components.keys()
            mains = AssetResolver.get_collection_main_assets({x.identifier for x in assets})
            for asset in assets:
                components[asset] = _daily_price_components(asset, mains.get(asset.identifier))

            positions.update(get_position_amounts(
                pairs=(pair for pair in pending if components.get(pair[0], ()) is None),
                to_timestamp=to_timestamp,
            ))
            pending = {
                (base, ts) for asset, ts in pending
                for base, _ in positions.get((asset, ts), components.get(asset)) or ()
            } - pairs
            pairs.update(pending)

        cached = {
            (row.from_asset, row.timestamp): row
            for row in PriceHistorian.get_cached_prices(
                assets_timestamp=[pair for pair in pairs if pair[0] != target_asset],
                target_asset=target_asset,
                max_seconds_distance=max_seconds_distance,
                same_day=True,
            ) if row is not None
        }
        resolved: dict[tuple[Asset, Timestamp], Price | None] = {}

        # Crypto prices are usually quoted in fiat. Group the reverse lookups by
        # currency so implicit legs (e.g. KFEE's USD) also get the USD conversion path.
        if not target_asset.is_fiat():
            inverse: dict[Asset, list[tuple[Asset, Timestamp]]] = defaultdict(list)
            fiats = {asset for asset in components if asset.is_fiat()}
            for asset, ts in pairs:
                if asset in fiats and (asset, ts) not in cached:
                    inverse[asset].append((target_asset, ts))

            for fiat, requests in inverse.items():
                for quote in PriceHistorian.get_cached_prices(
                        assets_timestamp=requests,
                        target_asset=fiat,
                        max_seconds_distance=max_seconds_distance,
                        same_day=True,
                ):
                    if quote is not None and quote.price > ZERO:
                        resolved[fiat, quote.timestamp] = Price(ONE / quote.price)

        def resolve(asset: Asset, ts: Timestamp) -> Price | None:
            if asset == target_asset:
                return Price(ONE)
            if (key := (asset, ts)) in resolved:
                return resolved[key]

            # Keep a direct quote as fallback for incomplete or cyclic compositions.
            direct = cached.get(key)
            resolved[key] = direct.price if direct is not None else None
            if direct is not None and direct.source == HistoricalPriceOracle.MANUAL:
                return direct.price

            if is_manual_price_nft(asset.identifier) or (key in positions and not positions[key]):
                resolved[key] = ZERO_PRICE
            elif legs := positions.get(key, components[asset]):
                total = ZERO
                for base, weight in legs:
                    if (value := resolve(base, ts)) is None:
                        return resolved[key]  # never report a partial sum
                    total += value * weight
                resolved[key] = Price(total)
            return resolved[key]

        return {
            (asset, ts): price for asset, ts in assets_timestamp
            if (price := resolve(asset, ts)) is not None
        }

    @staticmethod
    def query_multiple_prices(
            assets_timestamp: list[tuple[Asset, Timestamp]],
            target_asset: Asset,
            msg_aggregator: MessagesAggregator,
    ) -> Mapping[Asset, Mapping[Timestamp, Price]]:
        """Return the price of the assets at the given timestamps in the target
        asset currency.
        """
        log.debug(
            'Querying historical prices',
            target_asset=target_asset.identifier,
            assets_timestamp=assets_timestamp,
        )
        assets_price: defaultdict[Asset, defaultdict] = defaultdict(
            lambda: defaultdict(lambda: ZERO_PRICE),
        )
        unique_pairs = list(dict.fromkeys(assets_timestamp))
        send_ws_every_prices = msg_aggregator.how_many_events_per_ws(
            total_events=(total_events := len(unique_pairs)),
        )
        for idx, (asset, timestamp) in enumerate(unique_pairs):
            if idx % send_ws_every_prices == 0:
                msg_aggregator.add_message(
                    message_type=WSMessageType.PROGRESS_UPDATES,
                    data={
                        'total': total_events,
                        'processed': idx,
                        'subtype': str(ProgressUpdateSubType.MULTIPLE_PRICES_QUERY_STATUS),
                    },
                )

            try:
                assets_price[asset][timestamp] = PriceHistorian.query_historical_price(
                    from_asset=asset,
                    to_asset=target_asset,
                    timestamp=timestamp,
                )
            except (RemoteError, NoPriceForGivenTimestamp) as e:
                log.warning(
                    f'Could not query the historical {target_asset.identifier} price for '
                    f'{asset.identifier} at time {timestamp} due to: {e!s}. Skipping',
                )
                continue

        msg_aggregator.add_message(
            message_type=WSMessageType.PROGRESS_UPDATES,
            data={
                'total': total_events,
                'processed': total_events,
                'subtype': str(ProgressUpdateSubType.MULTIPLE_PRICES_QUERY_STATUS),
            },
        )

        return assets_price

    @staticmethod
    def query_uniswap_position_price(
            pool_token: EvmToken,
            pool_token_amount: FVal,
            to_asset: Asset,
            timestamp: Timestamp,
    ) -> Price | None:
        """Value Uniswap V2, V3 and Slipstream at the requested block.

        Daily balances are closing balances. Read the corresponding closing block but
        price its underlying amounts at the same UTC day key as all other assets.
        """
        def price(asset: Asset) -> Price:
            return PriceHistorian.query_historical_price(asset, to_asset, timestamp)

        block_ts = timestamp
        closing_prices = None
        if (end := DAILY_POSITION_END.get()) is not None:
            timestamp = timestamp_to_daystart_timestamp(timestamp)
            block_ts = min(Timestamp(timestamp + DAY_IN_SECONDS - 1), end)
            closing_prices = DailyPositionPrices(price)

        evm_inquirer = Inquirer.get_evm_manager(chain_id=pool_token.chain_id).node_inquirer
        block_number = evm_inquirer.get_blocknumber_by_time(block_ts)
        if pool_token.protocol == CPT_UNISWAP_V2:
            result = query_lp_price_from_uniswaplike_pool_contract(
                evm_inquirer=evm_inquirer,
                token=pool_token,
                price_func=closing_prices or price,
                block_identifier=block_number,
            )
            if result is not None:
                result = Price(pool_token_amount * result)
        elif _is_slipstream_position(pool_token):
            try:
                result = query_slipstream_position_price(
                    token=pool_token,
                    evm_inquirer=evm_inquirer,
                    block_identifier=block_number,
                    price_func=closing_prices or price,
                )
            except DefiPoolError as e:
                log.error('Failed to value Slipstream position', token=pool_token, error=str(e))
                return None
        else:
            result = query_uniswap_v3_position_price(
                token=pool_token,
                evm_inquirer=evm_inquirer,
                block_identifier=block_number,
                price_func=closing_prices or price,
            )

        if result is not None and closing_prices is not None:
            save_position_amounts(pool_token, block_ts, closing_prices.amounts)

        return result
