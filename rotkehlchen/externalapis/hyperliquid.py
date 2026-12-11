import hashlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from http import HTTPStatus
from threading import Lock
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, TypedDict, get_args

import requests

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import symbol_to_asset_or_token
from rotkehlchen.chain.evm.constants import ZERO_32_BYTES_HEX
from rotkehlchen.chain.hyperliquid.constants import CPT_HYPER
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants.assets import A_HYPE
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, UnknownCounterpartyMapping, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    RecoverableRemoteError,
    RemoteError,
    remote_error_for_status,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.counterparty_mappings import get_asset_id_by_counterparty
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryBaseEntry, HistoryEvent
from rotkehlchen.history.events.structures.swap import create_swap_events
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_HYPERLIQUID,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_fval,
    deserialize_int_from_str,
    deserialize_timestamp_ms_from_intms,
)
from rotkehlchen.types import (
    AssetAmount,
    ChecksumEvmAddress,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import ts_sec_to_ms
from rotkehlchen.utils.network import create_session
from rotkehlchen.utils.rate_limiter import TokenBucket

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def counterparty_for_notes(value: Any) -> str:
    """Return an address of a hyperliquid entry checksummed, for use in an event's notes.

    Hyperliquid returns addresses lowercase. A value that is not an address is returned
    as is, since it is only informational and must not fail the event.
    """
    try:
        return deserialize_evm_address(str(value))
    except DeserializationError:
        return str(value)


def asset_from_hyperliquid(symbol: str) -> Asset:
    """Fetch asset from hyperliquid location

    May raise:
    - UnsupportedAsset
    - UnknownAsset
    - UnknownCounterpartyMapping
    """
    try:
        return symbol_to_asset_or_token(
            get_asset_id_by_counterparty(
                symbol=symbol,
                counterparty=CPT_HYPER,
            ),
        )
    except UnknownCounterpartyMapping:
        # Perp markets use canonical symbols (e.g. BTC/ETH/SOL) which may not have
        # explicit Hyperliquid counterparty mappings.
        return symbol_to_asset_or_token(symbol)


# Time range responses hold at most 500 entries per the docs. Observed caps are 500 for
# funding and 2000 for fills and ledger updates, so a page shorter than this was not cut off.
HYPERLIQUID_MIN_PAGE_CAP: Final = 500
# The REST weight limit is per minute, so keep retrying rate limited requests for that long.
HYPERLIQUID_RATE_LIMIT_WINDOW: Final = 60
# All `/info` requests share one allowance of 1200 weight per minute per IP. Pace them at 900
# per minute (15 per second) and allow a burst of 120, so that even the first minute stays
# at 1020, leaving room for requests from elsewhere and for the extra weight of long pages.
# https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits
HYPERLIQUID_WEIGHT_PER_SECOND: Final = 15
HYPERLIQUID_WEIGHT_BURST: Final = 120
HYPERLIQUID_DEFAULT_REQUEST_WEIGHT: Final = 20
HYPERLIQUID_REQUEST_WEIGHTS: Final = {
    'l2Book': 2,
    'allMids': 2,
    'clearinghouseState': 2,
    'spotClearinghouseState': 2,
    'orderStatus': 2,
    'exchangeStatus': 2,
    'userRole': 60,
}
# Time range queries cost 1 extra weight for every this many items returned. That is only known
# from the response, so only the base weight is acquired before sending and the extra is charged
# afterwards, without waiting.
HYPERLIQUID_ITEMS_PER_EXTRA_WEIGHT: Final = 20
# Roles of accounts whose balances and history can be queried in Core
HYPERLIQUID_CORE_ACCOUNT_ROLES: Final = ('user', 'vault', 'subAccount')
# `agent` wallets only sign for another account, and `missing` has never been seen by Core
HYPERLIQUID_CORE_NON_ACCOUNT_ROLES: Final = ('agent', 'missing')
USDC_SYMBOL: Final = 'USDC'
HYPE_SYMBOL: Final = 'HYPE'
HistoryQueryType = Literal['userFunding', 'userNonFundingLedgerUpdates', 'userFillsByTime']
HYPERLIQUID_LISTING_QUERIES: Final = frozenset(get_args(HistoryQueryType))


class FundingDelta(TypedDict):
    usdc: str


class FundingEntry(TypedDict, total=False):
    time: int | str
    hash: str
    oid: str
    delta: FundingDelta


class LedgerDelta(TypedDict, total=False):
    type: str
    usdc: str
    amount: str
    coin: str
    token: str
    user: str
    destination: str
    fee: str
    nativeTokenFee: str
    feeToken: str


class LedgerEntry(TypedDict, total=False):
    time: int | str
    hash: str
    oid: str
    delta: LedgerDelta


class FillEntry(TypedDict):
    coin: str
    px: str
    sz: str
    time: int | str
    hash: NotRequired[str]
    oid: NotRequired[str]
    fee: NotRequired[str]
    feeToken: NotRequired[str]
    side: NotRequired[str]
    dir: NotRequired[str]
    liquidation: NotRequired[bool]
    closedPnl: NotRequired[str]


@dataclass(frozen=True)
class StakingSummary:
    """The HYPE of a user's Hyperliquid core staking account, split by state."""

    delegated: FVal
    undelegated: FVal
    pending_withdrawal: FVal

    @property
    def total(self) -> FVal:
        return self.delegated + self.undelegated + self.pending_withdrawal


@dataclass(frozen=True)
class EntryContext:
    """Normalized metadata shared by all events derived from one raw API entry."""

    entry: dict[str, Any]
    timestamp: TimestampMS
    unique_id: str
    group_identifier: str


@dataclass(frozen=True)
class ParsedFundingEntry:
    context: EntryContext
    amount: FVal


@dataclass(frozen=True)
class ParsedLedgerEntry:
    context: EntryContext
    entry_type: str | None
    amount: FVal
    asset: Asset


@dataclass(frozen=True)
class ParsedFillEntry:
    context: EntryContext
    raw_coin: str
    is_spot_fill: bool
    fee_amount: FVal
    fee_asset: Asset
    direction: str
    extra_data: dict[str, Any]
    spend: AssetAmount | None = None
    receive: AssetAmount | None = None
    closed_pnl: FVal = ZERO
    settlement_asset: Asset | None = None


def create_weight_limiter() -> TokenBucket:
    """Create a limiter for the weight of Hyperliquid `/info` requests, where one token
    is one unit of weight."""
    return TokenBucket(
        rps=HYPERLIQUID_WEIGHT_PER_SECOND,
        capacity=HYPERLIQUID_WEIGHT_BURST,
    )


class HyperliquidAPI:
    """Client for Hyperliquid `info` endpoint balances and user history APIs."""

    def __init__(
            self,
            session: requests.Session | None = None,
            rate_limiter: TokenBucket | None = None,
            listing_lock: Lock | None = None,
    ) -> None:
        """The session, weight limiter and listing lock can be shared between clients to reuse
        the connection and to account all requests against the same allowance. The metadata
        caches are always per client so a long lived owner does not hold on to stale
        market/DEX metadata."""
        self.base_url = 'https://api.hyperliquid.xyz'
        self.session = session if session is not None else create_session()
        self.rate_limiter = rate_limiter if rate_limiter is not None else create_weight_limiter()
        self.listing_lock = listing_lock if listing_lock is not None else Lock()
        self.arb_usdc = Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831')
        self._spot_market_to_base_symbol: dict[int, str] | None = None
        self._discovered_dex_names: list[str] | None = None

    def _discover_available_dex_names(self) -> list[str]:
        """Discover available HIP-3 perp DEX names from Hyperliquid's `perpDexs`.

        References:
        - https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals
        - https://hyperliquid.gitbook.io/hyperliquid-docs/hyperliquid-improvement-proposals-hips/hip-3-builder-deployed-perpetuals
        """
        if self._discovered_dex_names is not None:
            return self._discovered_dex_names

        try:
            data = self._query_list(payload={'type': 'perpDexs'}, query_name='perpDexs')
        except RemoteError as e:
            # Not cached so that a later call can recover from a temporary failure
            log.debug(f'Failed to auto-discover Hyperliquid DEXs due to {e}')
            return []

        discovered_names: set[str] = set()
        for entry in data:
            if isinstance((dex_name := entry.get('name')), str):
                discovered_names.add(dex_name)

        self._discovered_dex_names = sorted(discovered_names)
        if len(self._discovered_dex_names) == 0:
            log.info('Hyperliquid DEX discovery found only main DEX')
        else:
            log.info(
                f"Hyperliquid DEX discovery found main DEX and HIP-3 DEXs: "
                f"{', '.join(self._discovered_dex_names)}",
            )

        return self._discovered_dex_names

    def _post_info(self, payload: dict[str, Any], wait_for_rate_limit: bool = False) -> Any:
        """Query hyperliquid info endpoint. Queries whose weight depends on the number of
        items returned go one at a time, since their weight is only charged once the response
        arrives, and overlapping ones could together owe more than the limiter has accounted.

        May raise:
            - RemoteError
        """
        if payload.get('type') not in HYPERLIQUID_LISTING_QUERIES:
            return self._send_info(payload=payload, wait_for_rate_limit=wait_for_rate_limit)

        with self.listing_lock:
            return self._send_info(payload=payload, wait_for_rate_limit=wait_for_rate_limit)

    def _send_info(self, payload: dict[str, Any], wait_for_rate_limit: bool) -> Any:
        """Send a single info request, paced by the weight limiter.

        A rate limited request is retried with a growing backoff up to the configured query
        retry limit. With `wait_for_rate_limit` it keeps retrying for at least the length of
        the rate limit window, so that the queries of a long history can wait for the window
        to free up instead of failing the whole range. Paging a large account easily goes
        over the per minute weight limit, since history queries also cost per item returned.
        https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits

        May raise:
            - RemoteError
        """
        base_weight = HYPERLIQUID_REQUEST_WEIGHTS.get(
            str(payload.get('type')),
            HYPERLIQUID_DEFAULT_REQUEST_WEIGHT,
        )
        cached_settings = CachedSettings()
        timeout = cached_settings.get_timeout_tuple()
        min_attempts = max(1, cached_settings.get_query_retry_limit())
        backoff = slept = attempts = 0
        while True:
            self.rate_limiter.acquire(base_weight)  # every request, retries included
            try:
                response = self.session.post(
                    url=f'{self.base_url}/info',
                    json=payload,
                    timeout=timeout,
                )
            except requests.exceptions.RequestException as e:
                raise RecoverableRemoteError(
                    f'Failed to query hyperliquid info due to {e}',
                    cause=FailureCause.NETWORK,
                ) from e

            if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                attempts += 1
                if attempts >= min_attempts and (
                    not wait_for_rate_limit or slept >= HYPERLIQUID_RATE_LIMIT_WINDOW
                ):
                    raise RecoverableRemoteError(
                        f'Hyperliquid API request {response.url} failed with HTTP status code '
                        f'{response.status_code} and text {response.text} after waiting '
                        f'{slept} seconds for the rate limit for payload {payload}',
                        cause=FailureCause.RATE_LIMITED,
                    )

                backoff = max(1, backoff * 2)
                try:
                    sleep_seconds = max(1, int(response.headers['retry-after']))
                except (KeyError, ValueError):
                    sleep_seconds = backoff

                log.debug(
                    f'Hyperliquid API request {response.url} got rate limited. Sleeping for '
                    f'{sleep_seconds} seconds after {slept} seconds already waited.',
                )
                cancellable_sleep(sleep_seconds)
                slept += sleep_seconds
                continue

            if response.status_code != HTTPStatus.OK:
                raise remote_error_for_status(
                    response.status_code,
                    f'Failed to query hyperliquid info with status code '
                    f'{response.status_code} and text {response.text}',
                )

            try:
                data = response.json()
            except json.JSONDecodeError as e:
                raise RemoteError(
                    f'Failed to decode hyperliquid JSON response: {response.text[:200]}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            if isinstance(data, list):
                # Charge the weight for the items returned without waiting, so that the
                # next request is the one that gets paced by it.
                self.rate_limiter.charge(len(data) // HYPERLIQUID_ITEMS_PER_EXTRA_WEIGHT)

            return data

    def _query_dict(self, payload: dict[str, Any], query_name: str) -> dict[str, Any]:
        """Query `/info` and enforce a dictionary response.

        May raise:
            - RemoteError
        """
        if not isinstance((result := self._post_info(payload)), dict):
            raise RemoteError(
                f'Hyperliquid {query_name} returned malformed response type '
                f'{type(result).__name__}: {result!s}',
                cause=FailureCause.BAD_DATA,
            )

        return result

    def _query_list(
            self,
            payload: dict[str, Any],
            query_name: str,
            wait_for_rate_limit: bool = False,
    ) -> list[dict[str, Any]]:
        """Query `/info` and enforce a list response of dictionaries.

        May raise:
            - RemoteError
        """
        if not isinstance(
            (result := self._post_info(payload, wait_for_rate_limit=wait_for_rate_limit)),
            list,
        ):
            raise RemoteError(
                f'Hyperliquid {query_name} returned malformed response type '
                f'{type(result).__name__}: {result!s}',
                cause=FailureCause.BAD_DATA,
            )

        return [entry for entry in result if isinstance(entry, dict)]

    def _query(
            self,
            address: ChecksumEvmAddress,
            account_type: Literal['clearinghouseState', 'spotClearinghouseState'],
            dex_name: str | None = None,
    ) -> dict[str, Any]:
        """Query one Hyperliquid balance endpoint for a user and optional DEX context.

        May raise:
            - RemoteError
        """
        log.debug(f'Querying hyperliquid balances at {self.base_url}/info with {account_type=}, {address=} and {dex_name=}')  # noqa: E501
        payload: dict[str, Any] = {'type': account_type, 'user': address}
        if dex_name is not None:
            payload['dex'] = dex_name

        return self._query_dict(payload=payload, query_name=account_type)

    def has_core_activity(self, address: ChecksumEvmAddress) -> bool:
        """Check whether the address is a queryable account in Hyperliquid Core.

        The `userRole` info query returns the role `missing` for addresses that have never
        interacted with Hyperliquid Core. The roles `user`, `vault` and `subAccount` are
        accounts whose balances and history can be queried. The role `agent` is an API/signing
        wallet whose trading account is another address, so querying it returns nothing and
        it does not count as active.

        Example request and responses:
        POST https://api.hyperliquid.xyz/info {"type": "userRole", "user": "<address>"}
        - Known user:    {"role": "user"}
        - Known vault:   {"role": "vault"}
        - Agent wallet:  {"role": "agent", "data": {"user": "<trading account address>"}}
        - Unknown:       {"role": "missing"}

        Note that Hyperliquid creates a Core account for any address that has received funds,
        so an address that only received a transfer is reported as active.

        `userRole` has a weight of 60, which the shared request weight limiter accounts for.
        https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#query-a-users-role
        https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits

        May raise:
            - RemoteError
        """
        result = self._query_dict(
            payload={'type': 'userRole', 'user': address},
            query_name='userRole',
        )
        if (role := result.get('role')) in HYPERLIQUID_CORE_ACCOUNT_ROLES:
            return True
        if role in HYPERLIQUID_CORE_NON_ACCOUNT_ROLES:
            return False

        raise RemoteError(
            f'Hyperliquid userRole returned unexpected role {role!r} for {address}',
            cause=FailureCause.BAD_DATA,
        )

    def query_balances(
            self,
            address: ChecksumEvmAddress,
            include_discovered_dexs: bool = True,
    ) -> dict[Asset, FVal]:
        """Query Hyperliquid Core balances for one user address.

        Aggregates balances from `spotClearinghouseState` and `clearinghouseState`.
        When enabled, discovered HIP-3 DEX contexts are queried as well.

        https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/spot#retrieve-a-users-token-balances
        https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals#retrieve-users-perpetuals-account-summary
        """
        balances: defaultdict[Asset, FVal] = defaultdict(FVal)
        self._query_balances_for_dex(
            address=address,
            dex_name=None,
            include_spot=True,
            balances=balances,
        )

        if include_discovered_dexs is True:
            # Hyperliquid spot balances are global for the user and may be repeated
            # when querying with a HIP-3 dex context. Query spot once (main context),
            # then aggregate only per-dex perp balances.
            for dex_name in self._discover_available_dex_names():
                self._query_balances_for_dex(
                    address=address,
                    dex_name=dex_name,
                    include_spot=False,
                    balances=balances,
                )

        return balances

    def _query_balances_for_dex(
            self,
            address: ChecksumEvmAddress,
            dex_name: str | None,
            include_spot: bool,
            balances: defaultdict[Asset, FVal],
    ) -> None:
        """Query spot and perp balances for one Hyperliquid DEX context."""
        dex_display = dex_name if dex_name is not None else 'main'
        spot_usdc_hold = ZERO
        if include_spot is True:
            spot_usdc_hold = self._query_spot_balances_for_dex(
                address=address,
                dex_name=dex_name,
                dex_display=dex_display,
                balances=balances,
            )

        try:
            perp_data = self._query(
                address=address,
                account_type='clearinghouseState',
                dex_name=dex_name,
            )
        except RemoteError as e:
            log.error(
                f'Skipping clearinghouseState hyperliquid balances '
                f'of {address=} and dex={dex_display} due to {e}',
            )
        else:
            try:
                perp_summary = perp_data.get('crossMarginSummary', {})
                perp_account_value = deserialize_fval(
                    value=perp_summary.get('accountValue', 0),
                    name='clearinghouseState total balances',
                    location='hyperliquid',
                )
                perp_margin_used = deserialize_fval(
                    value=perp_summary.get('totalMarginUsed', 0),
                    name='clearinghouseState total margin used',
                    location='hyperliquid',
                )
            except DeserializationError as e:
                log.error(
                    f'Failed to read hyperliquid crossMarginSummary '
                    f'for dex={dex_display} due to {e}',
                )
            else:
                if (duplicated_spot_margin := min(spot_usdc_hold, perp_margin_used)) > ZERO:
                    balances[self.arb_usdc] -= duplicated_spot_margin

                balances[self.arb_usdc] += perp_account_value

    def _query_spot_balances_for_dex(
            self,
            address: ChecksumEvmAddress,
            dex_name: str | None,
            dex_display: str,
            balances: defaultdict[Asset, FVal],
    ) -> FVal:
        """Query and aggregate spot balances for one Hyperliquid DEX context."""
        try:
            data = self._query(
                address=address,
                account_type='spotClearinghouseState',
                dex_name=dex_name,
            )
        except RemoteError as e:
            log.error(
                f'Skipping spotClearinghouseState balances in hyperliquid '
                f'for {address} and dex={dex_display} due to {e}',
            )
            return ZERO

        usdc_hold = ZERO
        for asset_entry in data.get('balances', []):
            try:
                if (
                    balance := deserialize_fval(
                        value=asset_entry['total'],
                        name='spotClearinghouseState total balances',
                        location='hyperliquid',
                    )
                ) == ZERO:
                    continue

                asset = asset_from_hyperliquid(asset_entry['coin'])
            except (
                DeserializationError,
                UnknownAsset,
                WrongAssetType,
                KeyError,
                UnknownCounterpartyMapping,
            ) as e:
                log.error(
                    f'Failed to read balance {asset_entry} from hyperliquid '
                    f'for dex={dex_display} due to {e}. Skipping',
                )
                continue

            balances[asset] += balance
            if asset == self.arb_usdc:
                try:
                    usdc_hold += deserialize_fval(
                        value=asset_entry.get('hold', 0),
                        name='spotClearinghouseState held USDC balance',
                        location='hyperliquid',
                    )
                except DeserializationError as e:
                    log.error(
                        'Failed to read held USDC balance %s from hyperliquid '
                        'for dex=%s due to %s. Skipping hold deduction',
                        asset_entry,
                        dex_display,
                        e,
                    )

        return usdc_hold

    def query_staking_summary(self, address: ChecksumEvmAddress) -> StakingSummary:
        """Query the HYPE held in the user's Hyperliquid core staking account by state.

        This is the HYPE delegated to validators, the HYPE in the staking account that
        is not delegated and the HYPE queued for withdrawal back to spot. None of it is
        part of the spot balances.

        https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint

        May raise:
            - RemoteError
        """
        data = self._query_dict(
            payload={'type': 'delegatorSummary', 'user': address},
            query_name='delegatorSummary',
        )
        try:
            return StakingSummary(
                delegated=self._deserialize_amount(data['delegated'], 'delegatorSummary delegated'),  # noqa: E501
                undelegated=self._deserialize_amount(data['undelegated'], 'delegatorSummary undelegated'),  # noqa: E501
                pending_withdrawal=self._deserialize_amount(data['totalPendingWithdrawal'], 'delegatorSummary totalPendingWithdrawal'),  # noqa: E501
            )
        except (KeyError, DeserializationError) as e:
            raise RemoteError(
                f'Hyperliquid delegatorSummary returned malformed response {data}: {e}',
                cause=FailureCause.BAD_DATA,
            ) from e

    def query_staking_balance(self, address: ChecksumEvmAddress) -> FVal:
        """Query the total HYPE in the user's Hyperliquid core staking account.

        May raise:
            - RemoteError
        """
        return self.query_staking_summary(address=address).total

    @staticmethod
    def _entry_strict_unique_id(
            entry: dict[str, Any],
            address: ChecksumEvmAddress,
    ) -> str | None:
        """Return the identifier of an entry of the given user, or None if missing.

        Per Hyperliquid API docs:
        - Fills include a `tid` (trade id) that is unique per fill
        - Funding / non-funding-ledger entries always include a `hash`
        - `oid` (order id) is shared across partial fills of the same order,
          so it must NOT be used alone for per-fill uniqueness
        - https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint

        Funding entries are not transactions and all have the zero hash. A
        user gets one funding payment per coin at a time, and every user gets
        them at the same times, so they are identified by the user, time and coin.

        Returns None only when the entry has none of these, which is not
        expected for the endpoints we consume.
        """
        if isinstance((tid := entry.get('tid')), int | str):
            return str(tid)

        entry_hash = entry.get('hash')
        if not isinstance(entry_hash, str) or entry_hash == ZERO_32_BYTES_HEX:
            entry_hash = None

        delta = entry.get('delta')
        if isinstance(delta, dict) and delta.get('type') == 'send' and entry_hash is not None:
            # The sender and the recipient of a `send` are served the same ledger entry, and
            # a group holds one event per sequence index, so the hash alone made the events
            # of the second account a duplicate of the first one's and dropped them. Keep the
            # two apart by account, as the funding payments that every account receives at
            # the same times are.
            return f'send_{address}_{entry_hash}'

        if entry_hash is not None:
            return entry_hash

        if (
            isinstance(delta, dict) and
            delta.get('type') == 'funding' and
            isinstance((coin := delta.get('coin')), str)
        ):
            return f'funding_{address}_{entry.get("time")}_{coin}'
        return None

    @staticmethod
    def _entry_content_id(entry: dict[str, Any]) -> str:
        """Stable identifier derived from the whole content of an entry"""
        return hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode()).hexdigest()

    @classmethod
    def _entry_unique_id(cls, entry: dict[str, Any], address: ChecksumEvmAddress) -> str:
        """Return a stable per-entry identifier for grouping.

        Uses `_entry_strict_unique_id` when the API provides one; otherwise
        falls back to the address, the entry `time` and a digest of the
        entry content so that consumers always get a non-empty string. The fallback is
        defensive and not expected in practice for the endpoints we consume. The address
        and the content are included so that distinct entries, of the same or of different
        tracked addresses, at the same time don't share a group identifier.
        """
        return cls._entry_strict_unique_id(entry=entry, address=address) or (
            f'{address}_{entry.get("time")}_{cls._entry_content_id(entry)}'
        )

    @staticmethod
    def _entry_group_identifier(unique_id: str) -> str:
        """Create the rotki group identifier used for events from one entry."""
        return create_group_identifier_from_unique_id(
            location=LOCATION_HYPERLIQUID,
            unique_id=unique_id,
        )

    def _entry_context(
            self,
            entry: dict[str, Any],
            address: ChecksumEvmAddress,
            entry_time: int | None = None,
    ) -> EntryContext | None:
        """Build normalized context for a raw hyperliquid history entry."""
        if entry_time is None:
            try:
                entry_time = deserialize_timestamp_ms_from_intms(entry.get('time'))
            except DeserializationError:
                return None

        unique_id = self._entry_unique_id(entry=entry, address=address)
        return EntryContext(
            entry=entry,
            timestamp=TimestampMS(entry_time),
            unique_id=unique_id,
            group_identifier=self._entry_group_identifier(unique_id),
        )

    def _make_history_event(
            self,
            context: EntryContext,
            sequence_index: int,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            asset: Asset,
            amount: FVal,
            location_label: ChecksumEvmAddress,
            notes: str,
            extra_data: dict[str, Any] | None = None,
    ) -> HistoryEvent:
        """Create a normalized history event for Hyperliquid Core activity."""
        return HistoryEvent(
            group_identifier=context.group_identifier,
            sequence_index=sequence_index,
            timestamp=context.timestamp,
            location=LOCATION_HYPERLIQUID,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=amount,
            location_label=location_label,
            notes=notes,
            extra_data=extra_data,
        )

    def _make_asset_movement(
            self,
            context: EntryContext,
            event_subtype: Literal[
            HistoryEventSubType.RECEIVE,
            HistoryEventSubType.SPEND,
        ],
            asset: Asset,
            amount: FVal,
            location_label: ChecksumEvmAddress,
    ) -> AssetMovement:
        """Create a deposit or withdrawal asset movement from ledger activity."""
        return AssetMovement(
            timestamp=context.timestamp,
            location=LOCATION_HYPERLIQUID,
            event_subtype=event_subtype,
            asset=asset,
            amount=amount,
            unique_id=context.unique_id,
            location_label=location_label,
        )

    def _populate_spot_market_cache(self) -> None:
        """Populate the in-memory spot market id to base symbol cache from `spotMeta`.

        This stays as a lazy in-memory cache on purpose: the metadata is only needed
        when parsing spot fills, and keeping constructor setup free of API calls avoids
        network I/O when a caller only needs balances or DEX discovery.

        Nothing is cached on failure, since without it spot fills can't be resolved.

        May raise:
            - RemoteError
        """
        if self._spot_market_to_base_symbol is not None:
            return

        data = self._query_dict(payload={'type': 'spotMeta'}, query_name='spotMeta')
        token_index_to_symbol: dict[int, str] = {}
        for entry in data.get('tokens', []):
            try:
                token_index_to_symbol[int(entry['index'])] = str(entry['name'])
            except (KeyError, ValueError, TypeError) as e:
                log.error(f'Failed to read hyperliquid spot token entry {entry} due to {e}')
                continue

        market_to_base_symbol: dict[int, str] = {}
        for entry in data.get('universe', []):
            try:
                market_index = int(entry['index'])
                base_token = int(entry['tokens'][0])
            except (KeyError, ValueError, TypeError, IndexError) as e:
                log.error(f'Failed to read hyperliquid spot market entry {entry} due to {e}')
                continue

            if (base_symbol := token_index_to_symbol.get(base_token)) is not None:
                market_to_base_symbol[market_index] = base_symbol
                continue

            if isinstance((market_name := entry.get('name')), str):
                market_to_base_symbol[market_index] = market_name.split('/')[0]

        self._spot_market_to_base_symbol = market_to_base_symbol

    def _asset_from_hyperliquid_token(
            self,
            token: Any,
            prefer_spot_metadata: bool = False,
    ) -> Asset:
        """Resolve a Hyperliquid token name into a rotki asset.

        May raise if rotki does not know how to resolve this token yet. Callers should
        skip such entries instead of creating history events with unsavable assets.
        """
        token_name = str(token)
        if prefer_spot_metadata:
            try:
                return symbol_to_asset_or_token(get_asset_id_by_counterparty(
                    symbol=token_name,
                    counterparty=CPT_HYPER,
                ))
            except UnknownCounterpartyMapping:
                pass

        return asset_from_hyperliquid(token_name)

    def _get_spot_market_base_symbol(self, market: int) -> str | None:
        """Return a spot market base symbol, populating the metadata cache if needed.

        May raise:
            - RemoteError
        """
        self._populate_spot_market_cache()
        if self._spot_market_to_base_symbol is None:
            return None

        return self._spot_market_to_base_symbol.get(market)

    def _resolve_fill_coin(self, coin: str) -> str | None:
        """Resolve Hyperliquid fill market notation to the underlying asset symbol."""
        if coin.startswith('@'):
            try:
                market = deserialize_int_from_str(coin[1:], 'hyperliquid fill coin')
            except DeserializationError:
                return None
            return self._get_spot_market_base_symbol(market)

        return coin

    def _deserialize_amount(self, value: Any, name: str) -> FVal:
        """Deserialize a numeric value coming from Hyperliquid payloads."""
        return deserialize_fval(value=value, name=name, location='hyperliquid')

    def _query_history_page(
            self,
            query_type: HistoryQueryType,
            address: ChecksumEvmAddress,
            start_ms: int,
            end_ms: int,
    ) -> list[tuple[TimestampMS, dict[str, Any]]]:
        """Query one page of a user history endpoint and return its entries with their time.

        Both `startTime` and `endTime` are inclusive.

        May raise:
            - RemoteError: If the query fails, an entry is outside of the requested range, or
            an entry has an unreadable time. Skipping such an entry would shrink a capped page
            below the cap, so it would be taken for the last page and the rest of the range
            would never be queried.
        """
        page: list[tuple[TimestampMS, dict[str, Any]]] = []
        for entry in self._query_list(
            payload={'type': query_type, 'user': address, 'startTime': start_ms, 'endTime': end_ms},  # noqa: E501
            query_name=query_type,
            wait_for_rate_limit=True,
        ):
            try:
                entry_time = deserialize_timestamp_ms_from_intms(entry['time'])
            except (DeserializationError, KeyError) as e:
                raise RemoteError(
                    f'Hyperliquid {query_type} for {address} returned an entry with an '
                    f'unreadable time: {entry}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            if not start_ms <= entry_time <= end_ms:
                raise RemoteError(
                    f'Hyperliquid {query_type} for {address} returned an entry at '
                    f'{entry_time} outside of the requested range {start_ms}-{end_ms}',
                    cause=FailureCause.BAD_DATA,
                )
            page.append((entry_time, entry))

        return page

    def _ensure_nothing_before_first_page(
            self,
            query_type: HistoryQueryType,
            address: ChecksumEvmAddress,
            range_start: int,
            oldest: int,
    ) -> None:
        """Check that a first page that may have been cut off holds the oldest entries.

        Paging forward relies on the API returning the oldest entries of a range. If it ever
        returned the newest ones instead, the history before the first page would be missed.

        May raise:
            - RemoteError: If there are entries in the range before the first page.
        """
        if len(self._query_history_page(
            query_type=query_type,
            address=address,
            start_ms=range_start,
            end_ms=oldest - 1,
        )) != 0:
            raise RemoteError(
                f'Hyperliquid {query_type} for {address} did not return the oldest entries '
                f'from {range_start}. Paging forward would miss history',
                cause=FailureCause.BAD_DATA,
            )

    def _iter_entry_pages(
            self,
            query_type: HistoryQueryType,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> Iterator[list[EntryContext]]:
        """Query a user history endpoint in pages and iterate the new entries of each page.

        The API caps each response and returns the oldest entries of the requested range,
        with no parameter to change the order. As the docs say, the next page starts at the
        newest timestamp of the previous one. That millisecond is queried again since the
        cap may have cut it in the middle, and the entries already seen are dropped. The
        order of the entries inside a page is not relied upon.

        A page shorter than the smallest cap was not cut off, so it is the last one and no
        further request is made. A full page that is all in one millisecond can't be paged
        further, since the API has no cursor within a millisecond. Then we move past it and
        warn that entries may be missing. Either way `startTime` grows with every page, so the
        loop ends.

        If the first page may have been cut off, check that nothing older than it exists in
        the range. That would mean the API returns the newest entries of a range, so paging
        forward would miss history.

        The range covers the whole `end_ts` second, since the next queried range starts at
        the second after it.

        A single request covers the first perp dex, all HIP-3 builder-deployed perp
        dexs, and spot: Hyperliquid's history endpoints do not accept a `dex` param
        and return mixed results (HIP-3 entries use `{dex}:{coin}` notation, spot
        uses `@{index}`). See:
        - https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#pagination
        - https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#retrieve-a-users-fills-by-time
        - https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals#retrieve-a-users-funding-history-or-non-funding-ledger-updates

        May raise:
            - RemoteError
        """
        cursor: int = (range_start := ts_sec_to_ms(start_ts))
        end_ms = ts_sec_to_ms(Timestamp(end_ts + 1)) - 1
        # Keys of the entries already yielded. Only entries at the cursor millisecond can be
        # returned again, so the others are dropped after every page.
        seen: set[tuple[TimestampMS, str]] = set()
        while cursor <= end_ms:
            if len(page := self._query_history_page(
                query_type=query_type,
                address=address,
                start_ms=cursor,
                end_ms=end_ms,
            )) == 0:
                break

            oldest = min(entry_time for entry_time, _ in page)
            newest = max(entry_time for entry_time, _ in page)
            may_be_cut = len(page) >= HYPERLIQUID_MIN_PAGE_CAP
            if may_be_cut and cursor == range_start and oldest > range_start:
                self._ensure_nothing_before_first_page(
                    query_type=query_type,
                    address=address,
                    range_start=range_start,
                    oldest=oldest,
                )

            contexts: list[EntryContext] = []
            for entry_time, entry in page:
                # Prefer the stable per-entry identifier (tid for fills, hash otherwise) so
                # that partial fills of the same order at the same time, which share `oid`
                # but have distinct `tid`s, are not collapsed. Fall back to the whole entry
                # only when the API omits both (defensive, not expected in practice).
                key = (entry_time, self._entry_strict_unique_id(entry=entry, address=address) or self._entry_content_id(entry))  # noqa: E501
                if key in seen:
                    continue

                seen.add(key)
                if (context := self._entry_context(entry=entry, address=address, entry_time=entry_time)) is not None:  # noqa: E501
                    contexts.append(context)

            if len(contexts) != 0:
                yield contexts

            if not may_be_cut:
                break

            if newest > cursor:
                cursor = newest
            else:
                log.warning(
                    'Hyperliquid %s for %s returned a full page of entries at %sms. Some '
                    'entries at that millisecond may be missing from this sync.',
                    query_type, address, cursor,
                )
                cursor += 1

            seen = {key for key in seen if key[0] == cursor}

    def _parse_funding_entry(self, context: EntryContext) -> ParsedFundingEntry | None:
        """Parse a `userFunding` entry into a normalized funding payload."""
        try:
            delta = context.entry.get('delta', {})
            if not isinstance(delta, dict):
                return None

            amount = self._deserialize_amount(delta['usdc'], 'funding usdc')
        except (KeyError, DeserializationError) as e:
            log.error(f'Failed to parse hyperliquid funding entry {context.entry} due to {e}')
            return None

        if amount == ZERO:
            return None
        return ParsedFundingEntry(context=context, amount=amount)

    def _parse_ledger_entry(self, context: EntryContext) -> ParsedLedgerEntry | None:
        """Parse a `userNonFundingLedgerUpdates` entry into a normalized payload."""
        delta = context.entry.get('delta', {})
        if not isinstance(delta, dict):
            return None

        entry_type = delta.get('type')
        raw_amount = delta.get('usdc') or delta.get('amount')
        if raw_amount is None:
            return None

        try:
            # a zero `send` can still have paid a fee, so it is kept for the fee events
            if (amount := self._deserialize_amount(value=raw_amount, name=f'ledger {entry_type}')) == ZERO and entry_type != 'send':  # noqa: E501
                return None
            if (token := delta.get('token')) is not None:
                asset = self._asset_from_hyperliquid_token(token=token, prefer_spot_metadata=True)
            else:
                asset = self._asset_from_hyperliquid_token(token=delta.get('coin') or USDC_SYMBOL)
        except UnknownAsset as e:
            log.warning(
                'Failed to parse hyperliquid ledger entry %s due to unknown asset %s. Skipping',
                context.entry,
                e.identifier,
            )
            return None
        except (
            DeserializationError,
            UnknownCounterpartyMapping,
            WrongAssetType,
        ) as e:
            log.error(f'Failed to parse hyperliquid ledger entry {context.entry} due to {e}. Skipping')  # noqa: E501
            return None

        return ParsedLedgerEntry(
            context=context,
            entry_type=entry_type,
            amount=amount,
            asset=asset,
        )

    def _parse_fill_entry(self, context: EntryContext) -> ParsedFillEntry | None:
        """Parse a `userFillsByTime` entry into swap or perp margin data."""
        try:
            if not isinstance((raw_coin := context.entry.get('coin')), str):
                return None

            is_spot_fill = raw_coin.startswith('@') or '/' in raw_coin
            dex_prefix: str | None = None
            coin: str | None = None
            quote_symbol: str | None = None
            if raw_coin.startswith('@'):
                coin = self._resolve_fill_coin(raw_coin)
                if coin is None:
                    return None
            elif '/' in raw_coin:
                # Spot pairs without `@<index>` notation (notably spot market 0, `PURR/USDC`)
                # encode the pair directly as `{base}/{quote}`.
                coin, quote_symbol = raw_coin.split('/', maxsplit=1)
                if not coin or not quote_symbol:
                    return None
            elif ':' in raw_coin:
                # HIP-3 builder-deployed perps encode the dex name in the coin
                # field as {dex}:{coin}. Surface the originating dex in extra_data.
                dex_prefix, _ = raw_coin.split(':', maxsplit=1)

            price = self._deserialize_amount(context.entry['px'], 'fill price')
            size = self._deserialize_amount(context.entry['sz'], 'fill size')
            if size == ZERO:
                return None

            # Per Hyperliquid API, `side` is always present on fills ("A" for
            # ask/sell, "B" for bid/buy). A missing/empty value indicates
            # malformed data we cannot interpret, so skip the entry rather than
            # silently defaulting to sell.
            # https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#retrieve-a-users-fills-by-time
            if not isinstance((raw_side := context.entry.get('side')), str) or raw_side == '':
                log.error(
                    f'Skipping hyperliquid fill entry {context.entry} with missing side',
                )
                return None

            # `side` from Hyperliquid is always "A" (ask/sell) or "B" (bid/buy)
            # per the API spec (see Side literal in the official python SDK
            # https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/utils/types.py).
            # `.lower()` is a cheap defense against any future casing drift.
            is_buy = raw_side.lower() == 'b'
            notional = price * size
            fee_amount = self._deserialize_amount(context.entry.get('fee', '0'), 'fill fee')
            fee_token = context.entry.get('feeToken')
            spend: AssetAmount | None = None
            receive: AssetAmount | None = None
            closed_pnl = ZERO
            settlement_asset: Asset | None = None
            if is_spot_fill:
                assert coin is not None
                base_asset = asset_from_hyperliquid(coin)
                quote_asset = (
                    self.arb_usdc
                    if quote_symbol in (None, USDC_SYMBOL)
                    else asset_from_hyperliquid(quote_symbol)
                )
                if is_buy:
                    spend = AssetAmount(quote_asset, notional)
                    receive = AssetAmount(base_asset, size)
                else:
                    spend = AssetAmount(base_asset, size)
                    receive = AssetAmount(quote_asset, notional)
                if fee_token in (None, USDC_SYMBOL) or fee_amount == ZERO:
                    fee_asset = self.arb_usdc
                else:
                    fee_asset = asset_from_hyperliquid(str(fee_token))
            else:
                closed_pnl = self._deserialize_amount(
                    context.entry.get('closedPnl', '0'),
                    'fill closedPnl',
                )
                if fee_token in (None, USDC_SYMBOL) or (closed_pnl == ZERO and fee_amount == ZERO):
                    settlement_asset = self.arb_usdc
                else:
                    settlement_asset = asset_from_hyperliquid(str(fee_token))
                fee_asset = settlement_asset
            direction = str(context.entry.get('dir') or ('Buy' if is_buy else 'Sell'))
            extra_data: dict[str, Any] = {
                'market': raw_coin,
                'side': raw_side.upper(),
                'direction': direction,
            }
            if not is_spot_fill:
                extra_data['price'] = str(price)
                extra_data['size'] = str(size)
                extra_data['notional'] = str(notional)
            if dex_prefix is not None:
                extra_data['dex'] = dex_prefix
            if 'liquidation' in context.entry:
                extra_data['liquidation'] = bool(context.entry['liquidation'])
            if (raw_closed_pnl := context.entry.get('closedPnl')) is not None:
                extra_data['closed_pnl'] = str(raw_closed_pnl)
        except (
            KeyError,
            DeserializationError,
            UnknownCounterpartyMapping,
            UnknownAsset,
            WrongAssetType,
        ) as e:
            log.error(f'Failed to parse hyperliquid fill entry {context.entry} due to {e}')
            return None

        return ParsedFillEntry(
            context=context,
            raw_coin=raw_coin,
            is_spot_fill=is_spot_fill,
            spend=spend,
            receive=receive,
            closed_pnl=closed_pnl,
            settlement_asset=settlement_asset,
            fee_amount=fee_amount,
            fee_asset=fee_asset,
            direction=direction,
            extra_data=extra_data,
        )

    def _create_funding_events(
            self,
            address: ChecksumEvmAddress,
            contexts: list[EntryContext],
    ) -> list[HistoryBaseEntry]:
        """Convert a page of funding entries to rotki history events."""
        events: list[HistoryBaseEntry] = []
        for context in contexts:
            if (parsed := self._parse_funding_entry(context)) is None:
                continue

            event_type = HistoryEventType.RECEIVE if parsed.amount > ZERO else HistoryEventType.SPEND  # noqa: E501
            events.append(
                self._make_history_event(
                    context=parsed.context,
                    sequence_index=0,
                    event_type=event_type,
                    event_subtype=HistoryEventSubType.INTEREST if event_type == HistoryEventType.RECEIVE else HistoryEventSubType.NONE,  # noqa: E501
                    asset=self.arb_usdc,
                    amount=abs(parsed.amount),
                    location_label=address,
                    notes='Hyperliquid funding payment',
                ),
            )

        return events

    def _create_ledger_events(
            self,
            address: ChecksumEvmAddress,
            contexts: list[EntryContext],
            tracked_addresses: Collection[ChecksumEvmAddress] = (),
    ) -> list[HistoryBaseEntry]:
        """Convert a page of ledger updates to rotki events."""
        events: list[HistoryBaseEntry] = []
        tracked = {tracked_address.lower() for tracked_address in tracked_addresses}
        for context in contexts:
            if (parsed := self._parse_ledger_entry(context)) is None:
                continue

            if parsed.entry_type == 'deposit':
                events.append(
                    self._make_asset_movement(
                        context=parsed.context,
                        event_subtype=HistoryEventSubType.RECEIVE,
                        asset=parsed.asset,
                        amount=abs(parsed.amount),
                        location_label=address,
                    ),
                )
            elif parsed.entry_type == 'withdraw':
                events.append(
                    self._make_asset_movement(
                        context=parsed.context,
                        event_subtype=HistoryEventSubType.SPEND,
                        asset=parsed.asset,
                        amount=abs(parsed.amount),
                        location_label=address,
                    ),
                )
            elif parsed.entry_type in {
                'accountClassTransfer',
                'spotTransfer',
                'internalTransfer',
                'subAccountTransfer',
            }:
                delta = parsed.context.entry['delta']
                event_type = HistoryEventType.TRANSFER
                extra_data: dict[str, Any] = {'hypercore_ledger_type': parsed.entry_type}
                if isinstance(delta, dict):
                    lower_address = address.lower()
                    is_sender = str(delta.get('user', '')).lower() == lower_address
                    is_recipient = str(delta.get('destination', '')).lower() == lower_address
                    if parsed.entry_type == 'spotTransfer':
                        if is_recipient:
                            event_type = HistoryEventType.RECEIVE
                        elif is_sender:
                            event_type = HistoryEventType.SPEND
                    elif parsed.entry_type == 'accountClassTransfer' or (is_sender and is_recipient):  # noqa: E501
                        extra_data['transfer_direction'] = 'self'
                    elif is_recipient:
                        extra_data['transfer_direction'] = 'in'
                    elif is_sender:
                        extra_data['transfer_direction'] = 'out'

                events.append(
                    self._make_history_event(
                        context=parsed.context,
                        sequence_index=0,
                        event_type=event_type,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=parsed.asset,
                        amount=abs(parsed.amount),
                        location_label=address,
                        notes='Hyperliquid internal transfer',
                        extra_data=extra_data,
                    ),
                )
            elif parsed.entry_type == 'cStakingTransfer':
                continue  # spot <-> staking transfers come from iter_staking_history_event_batches
            elif parsed.entry_type == 'liquidation':
                events.append(
                    self._make_history_event(
                        context=parsed.context,
                        sequence_index=0,
                        event_type=HistoryEventType.LOSS,
                        event_subtype=HistoryEventSubType.LIQUIDATE,
                        asset=parsed.asset,
                        amount=abs(parsed.amount),
                        location_label=address,
                        notes='Hyperliquid liquidation',
                    ),
                )
            elif parsed.entry_type == 'send':
                # A `send` moves spot tokens between two Core accounts, so it never touches
                # HyperEVM and only shows up in the Core ledger. The recipient is sent the
                # amount as is, while the sender also pays the fee, so the fee is only
                # reported for the sender. When the other side is also tracked (or it is a
                # send to oneself across dexes) the amount is a transfer, but the fee is
                # still spent, so it is always its own event.
                delta = parsed.context.entry['delta']
                lower_address = address.lower()
                is_sender = str(delta.get('user', '')).lower() == lower_address
                is_recipient = str(delta.get('destination', '')).lower() == lower_address
                if not is_sender and not is_recipient:
                    log.error(
                        'Hyperliquid send entry %s is neither from nor to %s. Skipping.',
                        parsed.context.entry,
                        address,
                    )
                    continue

                counterparty = delta.get('destination') if is_sender else delta.get('user')
                is_self_send = is_sender and is_recipient
                is_internal = is_self_send or str(counterparty).lower() in tracked
                if parsed.amount != ZERO:
                    send_extra_data: dict[str, Any] = {'hypercore_ledger_type': 'send'}
                    if is_sender:
                        event_type = HistoryEventType.TRANSFER if is_internal else HistoryEventType.SPEND  # noqa: E501
                        direction = 'to'
                        if is_internal:
                            send_extra_data['transfer_direction'] = 'self' if is_self_send else 'out'  # noqa: E501
                    else:
                        event_type = HistoryEventType.TRANSFER if is_internal else HistoryEventType.RECEIVE  # noqa: E501
                        direction = 'from'
                        if is_internal:
                            send_extra_data['transfer_direction'] = 'in'
                    events.append(
                        self._make_history_event(
                            context=parsed.context,
                            sequence_index=0,
                            event_type=event_type,
                            event_subtype=HistoryEventSubType.NONE,
                            asset=parsed.asset,
                            amount=abs(parsed.amount),
                            location_label=address,
                            notes=f'Hyperliquid spot send {direction} {counterparty_for_notes(counterparty)}',  # noqa: E501
                            extra_data=send_extra_data,
                        ),
                    )

                if is_sender:
                    events.extend(self._create_send_fee_events(
                        address=address,
                        context=parsed.context,
                    ))
            else:
                log.warning(
                    f'Unknown hyperliquid ledger event type {parsed.entry_type!r} '
                    f'in entry {parsed.context.entry}. '
                    f'Skipping. This may indicate a new event type that needs handling.',
                )

        return events

    def _create_send_fee_events(
            self,
            address: ChecksumEvmAddress,
            context: EntryContext,
    ) -> list[HistoryBaseEntry]:
        """Create the fee events paid by the sender of a spot `send` entry.

        The fee is charged in `feeToken`, USDC unless it says otherwise, or in HYPE via
        `nativeTokenFee`, so only one of the two is paid. A fee that can't be read or
        resolved is skipped with a warning instead of dropping the send itself.
        """
        delta = context.entry['delta']
        events: list[HistoryBaseEntry] = []
        for sequence_index, (fee_key, fee_token) in enumerate(
                (('fee', delta.get('feeToken') or USDC_SYMBOL), ('nativeTokenFee', HYPE_SYMBOL)),
                start=1,
        ):
            try:
                if (fee_amount := self._deserialize_amount(
                    value=delta.get(fee_key, '0'),
                    name=f'send {fee_key}',
                )) == ZERO:
                    continue
                fee_asset = self._asset_from_hyperliquid_token(
                    token=fee_token,
                    prefer_spot_metadata=True,
                )
            except (
                DeserializationError,
                UnknownAsset,
                UnknownCounterpartyMapping,
                WrongAssetType,
            ) as e:
                log.warning(
                    'Failed to parse the %s of hyperliquid send entry %s due to %s. Skipping',
                    fee_key,
                    context.entry,
                    e,
                )
                continue

            events.append(
                self._make_history_event(
                    context=context,
                    sequence_index=sequence_index,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.FEE,
                    asset=fee_asset,
                    amount=fee_amount,
                    location_label=address,
                    notes='Hyperliquid spot send fee',
                ),
            )

        return events

    def _create_fill_events(
            self,
            address: ChecksumEvmAddress,
            contexts: list[EntryContext],
    ) -> list[HistoryBaseEntry]:
        """Convert a page of fill entries to swap or trade events."""
        events: list[HistoryBaseEntry] = []
        for context in contexts:
            if (parsed := self._parse_fill_entry(context)) is None:
                continue

            if parsed.is_spot_fill:
                assert parsed.spend is not None and parsed.receive is not None
                fee = None
                if parsed.fee_amount > ZERO:
                    fee = AssetAmount(parsed.fee_asset, parsed.fee_amount)
                events.extend(
                    create_swap_events(
                        timestamp=parsed.context.timestamp,
                        location=LOCATION_HYPERLIQUID,
                        spend=parsed.spend,
                        receive=parsed.receive,
                        fee=fee,
                        group_identifier=parsed.context.group_identifier,
                        location_label=address,
                    ),
                )
                if parsed.fee_amount < ZERO:
                    # Hyperliquid fee can be negative for maker fills (rebate paid to trader).
                    # References:
                    # - https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees#maker-rebates
                    events.append(
                        self._make_history_event(
                            context=parsed.context,
                            sequence_index=2,
                            event_type=HistoryEventType.RECEIVE,
                            event_subtype=HistoryEventSubType.CASHBACK,
                            asset=parsed.fee_asset,
                            amount=abs(parsed.fee_amount),
                            location_label=address,
                            notes='Hyperliquid maker rebate',
                            extra_data=parsed.extra_data,
                        ),
                    )
                continue

            # Perpetual fills are cash-settled in collateral (USDC), so only realized PnL and
            # fees/rebates affect balances — never invent spot legs for the underlying contract.
            perp_events: list[HistoryBaseEntry] = []
            if parsed.closed_pnl != ZERO:
                assert parsed.settlement_asset is not None
                perp_events.append(
                    self._make_history_event(
                        context=parsed.context,
                        sequence_index=len(perp_events),
                        event_type=HistoryEventType.MARGIN,
                        event_subtype=(
                            HistoryEventSubType.PROFIT
                            if parsed.closed_pnl > ZERO else HistoryEventSubType.LOSS
                        ),
                        asset=parsed.settlement_asset,
                        amount=abs(parsed.closed_pnl),
                        location_label=address,
                        notes=f'Hyperliquid perp realized PnL for {parsed.raw_coin} ({parsed.direction})',  # noqa: E501
                        extra_data=parsed.extra_data,
                    ),
                )

            if parsed.fee_amount > ZERO:
                perp_events.append(
                    self._make_history_event(
                        context=parsed.context,
                        sequence_index=len(perp_events),
                        event_type=HistoryEventType.SPEND,
                        event_subtype=HistoryEventSubType.FEE,
                        asset=parsed.fee_asset,
                        amount=abs(parsed.fee_amount),
                        location_label=address,
                        notes=f'Hyperliquid perp fee for {parsed.raw_coin} ({parsed.direction})',
                        extra_data=parsed.extra_data,
                    ),
                )
            elif parsed.fee_amount < ZERO:
                # Hyperliquid maker rebates are represented as negative fee amounts.
                # We map this as incoming cashback instead of outgoing fee.
                # References:
                # - https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees#maker-rebates
                perp_events.append(
                    self._make_history_event(
                        context=parsed.context,
                        sequence_index=len(perp_events),
                        event_type=HistoryEventType.RECEIVE,
                        event_subtype=HistoryEventSubType.CASHBACK,
                        asset=parsed.fee_asset,
                        amount=abs(parsed.fee_amount),
                        location_label=address,
                        notes='Hyperliquid maker rebate',
                        extra_data=parsed.extra_data,
                    ),
                )

            events.extend(perp_events)

        return events

    def _query_staking_entries(
            self,
            query_type: Literal['delegatorHistory', 'delegatorRewards'],
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> list[EntryContext]:
        """Query a staking history endpoint and return the entries in the given range.

        These endpoints return the full history of the user in one response and ignore
        `startTime`/`endTime`, so the range is applied here, including the whole end second
        since the next queried range starts at the second after it. Their entries have no unique
        identifier: rewards have no hash and finalized withdrawals share the zero hash.
        The unique id is built from the address, the time and the hash or reward source instead,
        prefixed so it can't collide with ids of the other history endpoints. Entries that would
        still share an id get the number of earlier entries with it appended.

        May raise:
            - RemoteError
        """
        start_ms, end_ms = ts_sec_to_ms(start_ts), ts_sec_to_ms(Timestamp(end_ts + 1)) - 1
        id_occurrences: defaultdict[str, int] = defaultdict(int)
        contexts: list[EntryContext] = []
        for entry in self._query_list(
            payload={'type': query_type, 'user': address},
            query_name=query_type,
            wait_for_rate_limit=True,
        ):
            try:
                entry_time = deserialize_timestamp_ms_from_intms(entry['time'])
            except (DeserializationError, KeyError) as e:
                log.error('Skipping hyperliquid %s entry %s due to %s', query_type, entry, e)
                continue

            entry_id = entry.get('hash') or entry.get('source') or self._entry_content_id(entry)
            unique_id = base_id = f'{query_type}_{address}_{entry_time}_{entry_id}'
            if (occurrence := id_occurrences[base_id]) != 0:
                unique_id = f'{base_id}_{occurrence}'
            id_occurrences[base_id] += 1

            if start_ms <= entry_time <= end_ms:
                contexts.append(EntryContext(
                    entry=entry,
                    timestamp=entry_time,
                    unique_id=unique_id,
                    group_identifier=self._entry_group_identifier(unique_id),
                ))

        return contexts

    def _create_staking_reward_events(
            self,
            address: ChecksumEvmAddress,
            contexts: list[EntryContext],
    ) -> list[HistoryBaseEntry]:
        """Convert `delegatorRewards` entries to staking reward events.

        The `commission` source is the commission a validator earns from its delegators.
        """
        events: list[HistoryBaseEntry] = []
        for context in contexts:
            try:
                amount = self._deserialize_amount(
                    value=context.entry['totalAmount'],
                    name='staking reward',
                )
            except (KeyError, DeserializationError) as e:
                log.error('Failed to parse hyperliquid staking reward %s due to %s', context.entry, e)  # noqa: E501
                continue

            if amount == ZERO:
                continue

            reward_name = 'validator commission' if context.entry.get('source') == 'commission' else 'staking reward'  # noqa: E501
            events.append(self._make_history_event(
                context=context,
                sequence_index=0,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.REWARD,
                asset=A_HYPE,
                amount=amount,
                location_label=address,
                notes=f'Receive {amount} HYPE as Hyperliquid {reward_name}',
            ))

        return events

    def _create_staking_history_events(
            self,
            address: ChecksumEvmAddress,
            contexts: list[EntryContext],
    ) -> list[HistoryBaseEntry]:
        """Convert `delegatorHistory` entries to rotki events.

        Moving HYPE between spot and the staking account keeps it with the user, so it is
        a staking deposit/removal (as for Kraken) and not a spend/receive. Delegations,
        undelegations and withdrawal requests only move HYPE inside the staking account
        and are informational.
        """
        events: list[HistoryBaseEntry] = []
        for context in contexts:
            delta = context.entry.get('delta')
            if not isinstance(delta, dict) or len(delta) != 1:
                log.error('Skipping hyperliquid staking entry %s with malformed delta', context.entry)  # noqa: E501
                continue

            (action, details), = delta.items()
            try:
                amount = self._deserialize_amount(value=details['amount'], name=f'staking {action}')  # noqa: E501
                validator = deserialize_evm_address(details['validator']) if action == 'delegate' else None  # noqa: E501
            except (KeyError, TypeError, DeserializationError) as e:
                log.error('Failed to parse hyperliquid staking entry %s due to %s', context.entry, e)  # noqa: E501
                continue

            extra_data = None
            if action == 'cDeposit':
                event_type, event_subtype = HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET  # noqa: E501
                notes = f'Deposit {amount} HYPE to Hyperliquid staking'
            elif action == 'withdrawal' and details.get('phase') == 'initiated':
                event_type, event_subtype = HistoryEventType.INFORMATIONAL, HistoryEventSubType.NONE  # noqa: E501
                notes = f'Request withdrawal of {amount} HYPE from Hyperliquid staking'
            elif action == 'withdrawal' and details.get('phase') == 'finalized':
                event_type, event_subtype = HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET  # noqa: E501
                notes = f'Withdraw {amount} HYPE from Hyperliquid staking'
            elif action == 'delegate':
                event_type, event_subtype = HistoryEventType.INFORMATIONAL, HistoryEventSubType.DELEGATE  # noqa: E501
                notes = (
                    f'Undelegate {amount} HYPE from validator {validator}'
                    if details.get('isUndelegate') is True else
                    f'Delegate {amount} HYPE to validator {validator}'
                )
                extra_data = {'validator': validator}
            else:
                log.warning(
                    'Unknown hyperliquid staking entry %s. Skipping. '
                    'This may indicate a new staking action that needs handling.',
                    context.entry,
                )
                continue

            events.append(self._make_history_event(
                context=context,
                sequence_index=0,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=A_HYPE,
                amount=amount,
                location_label=address,
                notes=notes,
                extra_data=extra_data,
            ))

        return events

    def iter_staking_history_event_batches(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> Iterator[list[HistoryBaseEntry]]:
        """Query Hyperliquid core staking history and yield the rotki events of each response.

        Includes transfers between spot and the staking account, delegations,
        undelegations, withdrawal requests and staking rewards.

        https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint

        May raise:
            - RemoteError
        """
        yield self._create_staking_history_events(
            address=address,
            contexts=self._query_staking_entries(
                query_type='delegatorHistory',
                address=address,
                start_ts=start_ts,
                end_ts=end_ts,
            ),
        )
        yield self._create_staking_reward_events(
            address=address,
            contexts=self._query_staking_entries(
                query_type='delegatorRewards',
                address=address,
                start_ts=start_ts,
                end_ts=end_ts,
            ),
        )

    def iter_ledger_event_batches(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            tracked_addresses: Collection[ChecksumEvmAddress] = (),
    ) -> Iterator[list[HistoryBaseEntry]]:
        """Query only `userNonFundingLedgerUpdates` and yield the decoded events per page."""
        for contexts in self._iter_entry_pages(
            query_type='userNonFundingLedgerUpdates',
            address=address,
            start_ts=start_ts,
            end_ts=end_ts,
        ):
            yield self._create_ledger_events(
                address=address,
                contexts=contexts,
                tracked_addresses=tracked_addresses,
            )

    def iter_history_event_batches(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            tracked_addresses: Collection[ChecksumEvmAddress] = (),
    ) -> Iterator[list[HistoryBaseEntry]]:
        """Query Hyperliquid Core history entries and yield the rotki events of each page.

        Includes ledger updates, funding payments, and fills. A single request
        per endpoint covers the first perp dex, all HIP-3 builder-deployed perp
        dexs, and spot — Hyperliquid's history endpoints (`userFillsByTime`,
        `userFunding`, `userNonFundingLedgerUpdates`) do not accept a `dex`
        parameter and return mixed results where HIP-3 entries use
        `{dex}:{coin}` notation and spot uses `@{index}`.

        References:
        - https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#retrieve-a-users-fills-by-time
        - https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals#retrieve-a-users-funding-history-or-non-funding-ledger-updates

        May raise:
            - RemoteError
        """
        yield from self.iter_ledger_event_batches(
            address=address,
            start_ts=start_ts,
            end_ts=end_ts,
            tracked_addresses=tracked_addresses,
        )
        query_type: HistoryQueryType
        for query_type, create_events in (
            ('userFunding', self._create_funding_events),
            ('userFillsByTime', self._create_fill_events),
        ):
            for contexts in self._iter_entry_pages(
                query_type=query_type,
                address=address,
                start_ts=start_ts,
                end_ts=end_ts,
            ):
                yield create_events(address=address, contexts=contexts)
