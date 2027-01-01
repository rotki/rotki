import json
import logging
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, Literal

import requests

from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_USD
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.timing import HOUR_IN_SECONDS
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, UnsupportedAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, cause_for_status
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.interface import ExternalServiceWithApiKeyOptionalDB
from rotkehlchen.fval import FVal
from rotkehlchen.history.deserialization import deserialize_price
from rotkehlchen.history.price import HISTORICAL_PRICE_BATCH, PriceHistorian
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.interfaces import HistoricalPriceOracleInterface
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import ApiKey, ChainID, ExternalService, Price, Timestamp, TokenKind
from rotkehlchen.utils.data_structures import LRUCacheWithRemove
from rotkehlchen.utils.misc import get_chunks, set_user_agent, ts_now
from rotkehlchen.utils.mixins.penalizable_oracle import (
    ORACLE_PROBE_TIMEOUT,
    PenalizablePriceOracleMixin,
)
from rotkehlchen.utils.network import create_session, redact_secret
from rotkehlchen.utils.rate_limiter import TokenBucket

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset, AssetWithOracles
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)
MIN_DEFILLAMA_CONFIDENCE = FVal('0.20')
# manual testing showed the api can handle around 258 tokens in ethereum:0x format,
# but we're using 150 to stay comfortably under the limit and avoid hitting 413/414 errors
DEFILLAMA_CHUNK_SIZE = 150
# Defillama's free coins endpoint has no documented hard limit; community guidance
# converges on a few req/s. Stay conservative; pro keys can be lifted via a
# settings override in a follow-up.
DEFILLAMA_RATE_LIMIT_RPS: Final = 1.5
DEFILLAMA_RATE_LIMIT_BURST: Final = 10
# Defillama has no probe endpoint and no public per-tier rate sheet, but
# configuring an api key routes traffic to pro-api.llama.fi which has a
# substantially higher ceiling. Bump the bucket conservatively when we see a
# key; 429-driven shrink narrows it if we overshoot.
DEFILLAMA_PRO_RATE_LIMIT_RPS: Final = 10.0
DEFILLAMA_PRO_RATE_LIMIT_BURST: Final = 50
DEFILLAMA_MISSING_PRICE_CACHE_SECS: Final = 300
DEFILLAMA_MISSING_PRICE_CACHE_SIZE: Final = 2048
DEFILLAMA_FIRST_PRICE_TS_CACHE_SIZE: Final = 2048
# /prices/historical can return the first sample up to six hours before its timestamp.
DEFILLAMA_HISTORY_WINDOW: Final = 6 * HOUR_IN_SECONDS
DEFILLAMA_UNTRACKED_HISTORY_CACHE_SECS: Final = 3600


@dataclass(slots=True)
class DefillamaHistoricalBatch:
    """Fetch chunks on demand and share the raw responses for normal per-coin validation."""
    pending: list[str]
    responses: dict[str, dict[str, Any]] = field(default_factory=dict)


class Defillama(
        ExternalServiceWithApiKeyOptionalDB,
        HistoricalPriceOracleInterface,
        PenalizablePriceOracleMixin,
):

    def __init__(
            self,
            database: DBHandler | None,
            msg_aggregator: MessagesAggregator | None = None,
    ) -> None:
        ExternalServiceWithApiKeyOptionalDB.__init__(
            self,
            database=database,
            service_name=ExternalService.DEFILLAMA,
        )
        HistoricalPriceOracleInterface.__init__(self, oracle_name='defillama')
        PenalizablePriceOracleMixin.__init__(self, msg_aggregator=msg_aggregator)
        self.session = create_session(retry_policy='no_read_retries')
        set_user_agent(self.session)
        self.db: DBHandler | None  # type: ignore  # "solve" the self.db discrepancy
        self._rate_limiter = TokenBucket(
            rps=DEFILLAMA_RATE_LIMIT_RPS,
            capacity=DEFILLAMA_RATE_LIMIT_BURST,
        )
        self._missing_price_cache: LRUCacheWithRemove[str, Timestamp] = LRUCacheWithRemove(
            maxsize=DEFILLAMA_MISSING_PRICE_CACHE_SIZE,
        )
        # Maps coin_id -> (earliest_timestamp, cached_at). earliest_timestamp is None when
        # Defillama confirmed via /prices/first that it does not track the coin.
        self._first_price_ts_cache: LRUCacheWithRemove[
            str,
            tuple[Timestamp | None, Timestamp],
        ] = LRUCacheWithRemove(maxsize=DEFILLAMA_FIRST_PRICE_TS_CACHE_SIZE)
        self._probed = False

    def _maybe_probe(self) -> None:
        """Defillama has no probe endpoint. Use key presence as the tier signal."""
        if self._probed:
            return
        self._probed = True
        if self._get_api_key() is not None:
            self._rate_limiter.widen(
                observed_rps=DEFILLAMA_PRO_RATE_LIMIT_RPS,
                observed_capacity=DEFILLAMA_PRO_RATE_LIMIT_BURST,
            )

    def on_api_key_changed(self) -> None:
        self.api_key = None
        self.last_rate_limit = 0
        self._rate_limiter.reset(
            rps=DEFILLAMA_RATE_LIMIT_RPS,
            capacity=DEFILLAMA_RATE_LIMIT_BURST,
        )
        self._missing_price_cache.clear()
        self._first_price_ts_cache.clear()
        self._probed = False

    @staticmethod
    def _base_url(api_key: ApiKey | None) -> str:
        if api_key is not None:
            return f'https://pro-api.llama.fi/{api_key}/coins/'
        return 'https://coins.llama.fi/'

    def probe_availability(self) -> bool:
        api_key = self._get_api_key()
        try:
            response = self.session.get(
                url=f'{self._base_url(api_key)}prices/current/coingecko:bitcoin',
                timeout=(ORACLE_PROBE_TIMEOUT, ORACLE_PROBE_TIMEOUT),
            )
        except requests.RequestException as e:
            log.debug(
                'Defillama availability probe failed due to %s',
                redact_secret(str(e), api_key),
            )
            return False
        return response.status_code == HTTPStatus.OK

    def _query(
            self,
            module: str,
            subpath: str | None = None,
            options: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Performs a defillama query

        May raise:
        - RemoteError if there is a problem querying defillama
        """
        if options is None:
            options = {}
        api_key = self._get_api_key()
        url = self._base_url(api_key) + f'{module}/{subpath or ""}'
        log.debug('Querying defillama: %s with options=%s', redact_secret(url, api_key), options)
        self._maybe_probe()
        self._rate_limiter.acquire()
        try:
            response = self.session.get(
                url=url,
                params=options,
                timeout=CachedSettings().get_timeout_tuple(),
            )
        except requests.exceptions.RequestException as e:
            self.note_request_failure(e)
            raise RemoteError(
                f'Defillama API request failed due to {redact_secret(str(e), api_key)}',
                cause=FailureCause.NETWORK,
            ) from e

        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            self.last_rate_limit = ts_now()
            self._rate_limiter.shrink_after_429()
            msg = f'Got rate limited by Defillama querying {redact_secret(url, api_key)}'
            log.warning(msg)
            raise RemoteError(
                message=msg, error_code=HTTPStatus.TOO_MANY_REQUESTS,
                cause=FailureCause.RATE_LIMITED,
            )

        if response.status_code != 200:
            msg = (
                f'Defillama API request {redact_secret(response.url, api_key)} failed with '
                f'HTTP status code: {response.status_code}'
            )
            raise RemoteError(msg, cause=cause_for_status(response.status_code))

        try:
            decoded_json = json.loads(response.text)
        except json.decoder.JSONDecodeError as e:
            msg = f'Invalid JSON in Defillama response. {e}'
            raise RemoteError(msg, cause=FailureCause.BAD_DATA) from e

        self._rate_limiter.note_success()
        return decoded_json

    def _get_asset_id(self, asset: AssetWithOracles) -> str:
        """
        Create the id to be used in Defillama.
        May raise:
        - UnsupportedAsset
        """
        if asset.is_evm_token() is True:
            resolved_token = asset.resolve_to_evm_token()
            if resolved_token.has_coingecko():
                return f'coingecko:{resolved_token.to_coingecko()}'

            if resolved_token.token_kind != TokenKind.ERC20:
                # defillama prices fungible tokens by contract, so it can't price an NFT
                raise UnsupportedAsset(resolved_token.identifier)

            # The evm names for chains that we give don't match what defillama
            # uses in all the cases
            if resolved_token.chain_id == ChainID.POLYGON_POS:
                chain_name = 'polygon'
            elif resolved_token.chain_id == ChainID.ARBITRUM_ONE:
                chain_name = 'arbitrum'
            elif resolved_token.chain_id == ChainID.BINANCE_SC:
                chain_name = 'bsc'
            elif resolved_token.chain_id == ChainID.AVALANCHE:
                chain_name = 'avax'
            elif resolved_token.chain_id == ChainID.ZKSYNC_ERA:
                chain_name = 'era'
            else:
                chain_name = str(resolved_token.chain_id)

            return f'{chain_name}:{resolved_token.evm_address}'
        elif asset.is_solana_token():
            return f'solana:{asset.resolve_to_solana_token().mint_address}'

        return f'coingecko:{asset.to_coingecko()}'

    @staticmethod
    def _deserialize_prices(
            result: dict[str, Any],
            coin_id_mapping: dict[str, AssetWithOracles],
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
            price_type: Literal['current', 'historical'] = 'current',
    ) -> tuple[dict[AssetWithOracles, Price], set[AssetWithOracles]]:
        """
        Reads the response from defillama and returns `(prices, confirmed_no_data)`.
        `prices` maps assets to deserialized usd prices. `confirmed_no_data` contains assets
        for which the response was well-formed and confirmed no usable price (absent from
        `coins`, below `MIN_DEFILLAMA_CONFIDENCE`, or explicitly zero). Malformed responses
        or entries are excluded from `confirmed_no_data`.
        """
        if not isinstance(result, dict) or not isinstance(coins_result := result.get('coins'), dict):  # noqa: E501
            log.warning(
                'Defillama %s price response is missing its coins',
                price_type,
                from_assets=[x.identifier for x in from_assets],
                to_asset=to_asset.identifier,
                result=result,
            )
            return {}, set()

        prices: dict[AssetWithOracles, Price] = {}
        confirmed_no_data: set[AssetWithOracles] = set()
        for coin_id, from_asset in coin_id_mapping.items():
            if (coin_result_raw := coins_result.get(coin_id)) is None:
                # defillama leaves out the coins it has no price for. Common for small tokens
                log.debug(
                    'Defillama has no %s price for asset',
                    price_type,
                    from_asset=from_asset.identifier,
                    to_asset=to_asset.identifier,
                )
                confirmed_no_data.add(from_asset)
                continue

            if not isinstance(coin_result_raw, dict):
                log.warning(
                    'Queried Defillama price from %s to %s. Unexpected non-dict coin entry: %s',
                    from_asset.identifier,
                    to_asset.identifier,
                    coin_result_raw,
                )
                continue

            try:
                if (
                    'confidence' in coin_result_raw and
                    FVal(coin_result_raw['confidence']) < MIN_DEFILLAMA_CONFIDENCE
                ):
                    # Defillama provides a confidence value ranking how good their confidence in
                    # reported price is. When their confidence in the price is lower than 20%
                    # ignore it. Probably a spam token
                    confirmed_no_data.add(from_asset)
                    continue
                price = deserialize_price(coin_result_raw['price'])
                if price == ZERO_PRICE:
                    confirmed_no_data.add(from_asset)
                prices[from_asset] = price
            except (KeyError, TypeError, ValueError, DeserializationError) as e:
                error_msg = f'Missing key in defillama response: {e!s}.' if isinstance(e, KeyError) else str(e)  # noqa: E501
                log.warning(
                    'Queried Defillama %s price from %s to %s. But got key error for %s '
                    'when processing the result.',
                    price_type,
                    from_asset.identifier,
                    to_asset.identifier,
                    error_msg,
                )
                continue

        return prices, confirmed_no_data

    def query_current_price(
            self,
            from_asset: AssetWithOracles,
            to_asset: AssetWithOracles,
    ) -> Price:
        """Wrapper for query_multiple_current_price when only querying a single price.
        Returns the asset price from defillama or ZERO_PRICE if no price is found.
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
        return self._query_multiple_current_prices(
            from_assets=from_assets,
            to_asset=to_asset,
            ignore_cache=False,
        )

    def query_multiple_current_prices_uncached(
            self,
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
    ) -> dict[AssetWithOracles, Price]:
        return self._query_multiple_current_prices(
            from_assets=from_assets,
            to_asset=to_asset,
            ignore_cache=True,
        )

    def _query_multiple_current_prices(
            self,
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
            ignore_cache: bool,
    ) -> dict[AssetWithOracles, Price]:
        """Queries simple prices for from_assets to to_asset in Defillama.
        Returns a dict mapping assets to prices found. Assets for which no price was found
        are not included in the dict.

        May raise:
        - RemoteError if there is a problem querying defillama.
        """
        coin_id_mapping: dict[str, AssetWithOracles] = {}
        now = ts_now()
        for from_asset in from_assets:
            try:
                coin_id = self._get_asset_id(from_asset)
            except UnsupportedAsset:  # other oracles are tried next, so this is no problem
                log.debug(
                    'Skipping Defillama current price of an asset it does not support',
                    from_asset=from_asset.identifier,
                    to_asset=to_asset.identifier,
                )
                continue

            if (
                ignore_cache is False and
                (missing_since := self._missing_price_cache.get(coin_id)) is not None
            ):
                if now - missing_since <= DEFILLAMA_MISSING_PRICE_CACHE_SECS:
                    continue
                self._missing_price_cache.remove(coin_id)

            coin_id_mapping[coin_id] = from_asset

        if len(coin_id_mapping) == 0:
            return {}

        # Split coin IDs into chunks to avoid "413 content too large" errors
        all_usd_prices: dict[AssetWithOracles, Price] = {}
        for chunk_coin_ids in get_chunks(list(coin_id_mapping), DEFILLAMA_CHUNK_SIZE):
            chunk_mapping = {coin_id: coin_id_mapping[coin_id] for coin_id in chunk_coin_ids}

            try:
                result = self._query(
                    module='prices',
                    subpath=f'current/{",".join(chunk_coin_ids)}',
                )
                if (
                    isinstance(result, dict) and
                    isinstance(coins_result := result.get('coins'), dict)
                ):
                    for coin_id in chunk_coin_ids:
                        if coin_id in coins_result:
                            self._missing_price_cache.remove(coin_id)
                        else:
                            self._missing_price_cache.add(coin_id, now)

                chunk_prices, _ = self._deserialize_prices(
                    result=result,
                    coin_id_mapping=chunk_mapping,
                    from_assets=[chunk_mapping[coin_id] for coin_id in chunk_coin_ids],
                    to_asset=to_asset,
                )
                all_usd_prices.update(chunk_prices)
            except RemoteError as e:
                log.debug(f'Defillama failed to query price chunk {chunk_coin_ids}: {e}. Skipping chunk.')  # noqa: E501
                if self.is_penalized():  # the remaining chunks would only stall the same way
                    log.debug('Defillama got penalized. Skipping the remaining price chunks')
                    break
                continue

        # Prices from defillama are usd prices, so get rate from usd to to_asset
        rate_price = Inquirer.find_price(from_asset=A_USD, to_asset=to_asset) if to_asset != A_USD else ONE  # noqa: E501
        return {
            asset: Price(usd_price * rate_price)
            for asset, usd_price in all_usd_prices.items() if usd_price != ZERO_PRICE
        }

    def supports_history_of(
            self,
            from_asset: AssetWithOracles,
            to_asset: AssetWithOracles,
            timestamp: Timestamp,
    ) -> bool:
        """Defillama prices the tokens it covers, in USD, and converts to the target"""
        self._get_asset_id(from_asset)
        return self.covers_token(from_asset)

    def can_query_history(
            self,
            from_asset: Asset,  # pylint: disable=unused-argument
            to_asset: Asset,
            timestamp: Timestamp,
            seconds: int | None = None,
    ) -> bool:
        return not self.is_penalized()

    def _has_no_history_at(self, coin_id: str, timestamp: Timestamp) -> bool:
        """Return True if cached `/prices/first` data proves Defillama has no price
        for `coin_id` at `timestamp`."""
        if (cached := self._first_price_ts_cache.get(coin_id)) is None:
            return False

        first_ts, cached_at = cached
        if first_ts is None:
            if ts_now() - cached_at <= DEFILLAMA_UNTRACKED_HISTORY_CACHE_SECS:
                return True
            self._first_price_ts_cache.remove(coin_id)
            return False

        return timestamp < first_ts - DEFILLAMA_HISTORY_WINDOW

    def _cache_first_price_timestamp(self, coin_id: str) -> None:
        """Query `/prices/first/{coin_id}` once after a confirmed historical miss and
        cache the earliest available timestamp (or None if Defillama does not track it).
        Transient errors or malformed responses are ignored so no bound is cached."""
        if self._first_price_ts_cache.get(coin_id) is not None:
            return

        try:
            result = self._query(module='prices', subpath=f'first/{coin_id}')
        except RemoteError as e:
            log.debug(
                'Defillama failed to query earliest price timestamp for %s: %s',
                coin_id,
                e,
            )
            return

        if not isinstance(result, dict) or not isinstance(coins_result := result.get('coins'), dict):  # noqa: E501
            log.debug(
                'Defillama earliest price response is missing its coins',
                coin_id=coin_id,
                result=result,
            )
            return

        now = ts_now()
        if coin_id not in coins_result:
            self._first_price_ts_cache.add(coin_id, (None, now))
            return

        if (
            isinstance(coin_entry := coins_result[coin_id], dict) and
            isinstance(raw_ts := coin_entry.get('timestamp'), int) and
            not isinstance(raw_ts, bool) and
            0 < raw_ts <= now
        ):
            self._first_price_ts_cache.add(coin_id, (Timestamp(raw_ts), now))

    def _query_historical_coins(self, coin_id: str, timestamp: Timestamp) -> dict[str, Any]:
        """Share a same-second request when Defillama is first in the oracle order.
        Keep the response local until each coin actually reaches this oracle, including
        through collection redirects. A missing coin still takes the usual fallback path.
        """
        if (
            (batch := HISTORICAL_PRICE_BATCH.get()) is None or batch.timestamp != timestamp or
            (state := PriceHistorian()._oracle_state) is None or
            not state.oracles or state.oracles[0] != HistoricalPriceOracle.DEFILLAMA
        ):
            return self._query(module='prices', subpath=f'historical/{timestamp}/{coin_id}')

        if (quotes := batch.defillama) is None:
            pending = set()
            for asset in batch.uncached_assets(state):
                try:
                    other = self._get_asset_id(asset.resolve_to_asset_with_oracles())
                except (UnsupportedAsset, UnknownAsset, WrongAssetType):
                    continue
                if not self._has_no_history_at(other, timestamp):
                    pending.add(other)
            batch.defillama = quotes = DefillamaHistoricalBatch(sorted(pending, reverse=True))
        elif coin_id in quotes.responses:
            return quotes.responses[coin_id]

        ids = [coin_id]
        while quotes.pending and len(ids) < DEFILLAMA_CHUNK_SIZE:
            if (other := quotes.pending.pop()) != coin_id and other not in quotes.responses:
                ids.append(other)

        try:
            result = self._query(
                module='prices', subpath=f'historical/{timestamp}/{",".join(ids)}',
            )
        except RemoteError as e:
            if len(ids) == 1 or e.cause != FailureCause.REMOTE_REJECTED:
                raise
            # A rejected URL (e.g. too long) says nothing about an individual price.
            quotes.pending.clear()
            return self._query(module='prices', subpath=f'historical/{timestamp}/{coin_id}')

        if len(ids) > 1 and isinstance(result, dict) and isinstance(result.get('coins'), dict):
            quotes.responses.update(dict.fromkeys(ids, result))
        return result

    def query_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
    ) -> Price:
        """
        May raise:
        - PriceQueryUnsupportedAsset if either from_asset or to_asset are not supported
        - NoPriceForGivenTimestamp if no price could be found
        """
        try:
            from_asset = from_asset.resolve_to_asset_with_oracles()
            to_asset = to_asset.resolve_to_asset_with_oracles()
        except UnknownAsset as e:
            raise PriceQueryUnsupportedAsset(e.identifier) from e

        try:
            coin_id = self._get_asset_id(from_asset)
        except UnsupportedAsset as e:  # other oracles are tried next, so this is no problem
            log.debug(
                'Skipping Defillama historical price of an asset it does not support',
                from_asset=from_asset.identifier,
                to_asset=to_asset.identifier,
                timestamp=timestamp,
            )
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=False,
            ) from e

        if self._has_no_history_at(coin_id=coin_id, timestamp=timestamp):
            log.debug(
                'Skipping Defillama historical price query before earliest known timestamp',
                from_asset=from_asset.identifier,
                to_asset=to_asset.identifier,
                timestamp=timestamp,
            )
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=False,
                cacheable_miss=True,
            )

        result = self._query_historical_coins(coin_id, timestamp)

        prices, confirmed_no_data = self._deserialize_prices(
            result=result,
            coin_id_mapping={coin_id: from_asset},
            from_assets=[from_asset],
            to_asset=to_asset,
            price_type='historical',
        )
        if (usd_price := prices.get(from_asset, ZERO_PRICE)) == ZERO_PRICE:
            if (
                isinstance(result, dict) and
                isinstance(coins_result := result.get('coins'), dict) and
                coin_id not in coins_result
            ):
                self._cache_first_price_timestamp(coin_id)
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=False,
                cacheable_miss=from_asset in confirmed_no_data,
            )

        if to_asset != A_USD:
            # We need to query intermediate price in this case. Let the error propagate if
            # any happens in this subcall
            to_asset_price = PriceHistorian().query_historical_price(
                from_asset=A_USD,
                to_asset=to_asset,
                timestamp=timestamp,
            )
            price = Price(usd_price * to_asset_price)
        else:
            price = usd_price

        return price
