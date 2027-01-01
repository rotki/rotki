# Good kraken and python resource:
# https://github.com/zertrin/clikraken/tree/master/src/clikraken
import base64
import hashlib
import itertools
import json
import logging
import operator
import threading
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import urlencode

import requests
from requests import Response

from rotkehlchen.accounting.structures.balance import Balance
from rotkehlchen.api.websockets.typedefs import (
    HistoryEventsStep,
    UserMessageEntry,
    UserMessageRecord,
)
from rotkehlchen.assets.converters import asset_from_kraken
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.connections.types import connection_range_name
from rotkehlchen.constants import (
    KRAKEN_API_VERSION,
    KRAKEN_BASE_URL,
    KRAKEN_FUTURES_API_VERSION,
    KRAKEN_FUTURES_BASE_URL,
    ZERO,
)
from rotkehlchen.constants.assets import A_ETH2, A_KFEE, A_USD
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    KRAKEN_ACCOUNT_TYPE_KEY,
    KRAKEN_FUTURES_API_KEY_KEY,
    KRAKEN_FUTURES_API_SECRET_KEY,
    SQL_VARIABLE_CHUNK_SIZE,
    HistoryMappingState,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.ranges import DBQueryRanges
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    RemoteError,
    cause_for_status,
    credential_check_cause_of,
    required_cause,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.exchange import (
    ApiKeyCheck,
    ExchangeInterface,
    ExchangeQueryBalances,
    ExchangeWithExtras,
    HistoryEventQueue,
)
from rotkehlchen.exchanges.kraken_futures import KrakenFuturesAccountLogProcessor
from rotkehlchen.exchanges.utils import SignatureGeneratorMixin
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import (
    AssetMovement,
    create_asset_movement_with_fee,
)
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntry,
    HistoryBaseEntryType,
    HistoryEvent,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.events.structures.swap import (
    SwapEvent,
    create_swap_events,
    create_swap_events_multi_fee,
)
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_KRAKEN,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_fval
from rotkehlchen.types import (
    ApiKey,
    ApiSecret,
    AssetAmount,
    ExchangeAuthCredentials,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.user_messages import BadData, LocalDbProblem, NetworkFailure
from rotkehlchen.utils.misc import (
    combine_dicts,
    get_chunks,
    pairwise,
    timestamp_to_date,
    ts_ms_to_sec,
    ts_now,
    ts_now_in_ms,
    ts_sec_to_ms,
)
from rotkehlchen.utils.mixins.cacheable import cache_response_timewise
from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin
from rotkehlchen.utils.mixins.lockable import protect_with_lock
from rotkehlchen.utils.serialization import jsonloads_dict

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from rotkehlchen.assets.asset import Asset, AssetWithOracles
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.exchanges.data_structures import MarginPosition
    from rotkehlchen.user_messages import MessagesAggregator


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

KrakenApiMethod = Literal[
    'Balance', 'TradesHistory', 'QueryTrades', 'Ledgers', 'Assets', 'AssetPairs', 'accounts',
    'account-log',
]
KRAKEN_PUBLIC_METHODS: Final = {'Assets', 'AssetPairs'}

KRAKEN_QUERY_TRIES = 8
KRAKEN_BACKOFF_DIVIDEND = 15
MAX_CALL_COUNTER_INCREASE = 2  # Trades and Ledger produce the max increase
KRAKEN_FUTURES_ACCOUNT_LOG_PAGE_SIZE = 500
KRAKEN_FUTURES_SPOT_LEDGER_TYPES = {
    'derivativescrossexchangetransfer',
    'derivativesflexconversion',
    'derivativesfuturestrade',
}
KRAKEN_FUTURES_TRANSFER_DIRECTION = '_rotki_futures_transfer_direction'


def _get_futures_spot_transfer_key(
        entry: dict[str, Any],
) -> tuple[str, FVal, FVal] | None:
    """Return the fields shared by the spot and derivatives sides of a wallet transfer."""
    if not isinstance(asset_symbol := entry.get('asset'), str):
        return None

    try:
        return (
            asset_symbol,
            deserialize_fval(entry['time'], 'time', 'kraken futures transfer matching'),
            deserialize_fval(entry['amount'], 'amount', 'kraken futures transfer matching'),
        )
    except (DeserializationError, KeyError):
        return None


def kraken_ledger_entry_type_to_ours(value: str) -> tuple[HistoryEventType, HistoryEventSubType]:
    """Turns a kraken ledger entry to our history event type, subtype combination

    Though they are very similar to our current event types we keep this mapping function
    since there is some minor differences and if we ever want to change our types we
    can do so without breaking kraken.

    Docs: https://support.kraken.com/hc/en-us/articles/360001169383-How-to-interpret-Ledger-history-fields

    Note that as of 2025-12-10 the following types are included, but we have not seen real-world
    examples of them yet, so may need further adjustment to actually be handled properly:
    reward, conversion, credit, dividend, sale, nfttrade, nftcreatorfee, nftrebate, custodytransfer

    Returns Informational type for any kraken event that we don't know how to process
    """
    event_type = HistoryEventType.INFORMATIONAL  # returned for kraken's unknown events
    event_subtype = HistoryEventSubType.NONE  # may be further edited down out of this function
    if value in ('trade', 'conversion', 'sale', 'nfttrade'):
        event_type = HistoryEventType.TRADE
    elif value == 'staking':
        event_type = HistoryEventType.STAKING
    elif value == 'deposit':
        event_type = HistoryEventType.DEPOSIT
    elif value == 'withdrawal':
        event_type = HistoryEventType.WITHDRAWAL
    elif value in ('spend', 'nftcreatorfee'):
        event_type = HistoryEventType.SPEND
    elif value in ('receive', 'credit', 'nftrebate'):
        event_type = HistoryEventType.RECEIVE
    elif value in ('transfer', 'custodytransfer'):
        event_type = HistoryEventType.TRANSFER
    elif value == 'adjustment':
        event_type = HistoryEventType.ADJUSTMENT
    elif value in ('invite bonus', 'reward', 'dividend'):
        event_type = HistoryEventType.RECEIVE
        event_subtype = HistoryEventSubType.REWARD
    elif value in ('margin', 'rollover', 'settled'):
        event_type = HistoryEventType.MARGIN

    return event_type, event_subtype


def _remove_canceling_ledger_legs(event_set: list[tuple[int, HistoryEvent]]) -> None:
    """Remove spend/receive leg pairs of the same asset and amount that cancel out.

    Kraken reports trades of tokenized assets (aclass: tokenized_asset) as 4 ledger
    entries sharing the same refid: the tokenized asset spend, the fiat receive and two
    internal USD settlement legs (a spend and a receive of the same asset and amount)
    that cancel each other out. Removing the settlement legs leaves the actual trade
    pair. Only called for groups containing a tokenized_asset leg so that normal
    kraken history is not affected. https://github.com/rotki/rotki/issues/12564
    """
    for spend_entry in [x for x in event_set if x[1].event_type == HistoryEventType.SPEND]:
        for receive_entry in event_set:
            if (
                    receive_entry[1].event_type == HistoryEventType.RECEIVE and
                    receive_entry[1].asset == spend_entry[1].asset and
                    receive_entry[1].amount == spend_entry[1].amount
            ):
                log.debug(
                    'Removing kraken internal settlement legs that cancel each other '
                    'out: %s and %s',
                    spend_entry[1],
                    receive_entry[1],
                )
                event_set.remove(spend_entry)
                event_set.remove(receive_entry)
                break


KRAKEN_KEY_REJECTED_ERRORS: Final = ('EAPI:Invalid key', 'EGeneral:Permission denied')


def _check_and_get_response(
        response: Response,
        method: KrakenApiMethod,
) -> str | dict:
    """Checks the kraken response and if it's successful returns the result.

    If there is recoverable error a string is returned explaining the error
    May raise:
    - RemoteError if there is an unrecoverable/unexpected remote error
    """
    if response.status_code in {520, 525, 504}:
        log.debug(f'Kraken returned status code {response.status_code}')
        return 'Usual kraken 5xx shenanigans'
    if response.status_code != 200:
        raise RemoteError(
            f'Kraken API request {response.url} for {method} failed with HTTP status '
            f'code: {response.status_code}',
            cause=cause_for_status(response.status_code),
        )

    try:
        decoded_json = jsonloads_dict(response.text)
    except json.decoder.JSONDecodeError as e:
        raise RemoteError(
            f'Invalid JSON in Kraken response. {e}',
            cause=FailureCause.BAD_DATA,
        ) from e

    error = decoded_json.get('error', None)
    if error:
        if isinstance(error, list) and len(error) != 0:
            error = error[0]

        if 'Rate limit exceeded' in error:
            log.debug(f'Kraken: Got rate limit exceeded error: {error}')
            return 'Rate limited exceeded'

        # else
        raise RemoteError(
            error,
            cause=FailureCause.AUTH if error in KRAKEN_KEY_REJECTED_ERRORS else FailureCause.REMOTE_REJECTED,  # noqa: E501
        )

    return decoded_json


class KrakenAccountType(SerializableEnumNameMixin):
    STARTER = 0
    INTERMEDIATE = 1
    PRO = 2


DEFAULT_KRAKEN_ACCOUNT_TYPE = KrakenAccountType.STARTER


class Kraken(ExchangeInterface, ExchangeWithExtras, SignatureGeneratorMixin):
    def __init__(
            self,
            name: str,
            api_key: ApiKey,
            secret: ApiSecret,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
            kraken_account_type: KrakenAccountType | None = None,
            kraken_futures_api_key: ApiKey | None = None,
            kraken_futures_api_secret: ApiSecret | None = None,
    ):
        super().__init__(
            name=name,
            location=LOCATION_KRAKEN,
            api_key=api_key,
            secret=secret,
            database=database,
            msg_aggregator=msg_aggregator,
        )
        # Kraken provides base64-encoded secrets, decode it for use with mixin methods
        self.secret = ApiSecret(base64.b64decode(self.secret))
        self.session.headers.update({'API-Key': self.api_key})
        self.set_account_type(kraken_account_type)
        # Held across nonce generation + the signed request (as the other exchanges'
        # nonce locks are) so concurrent queries can't send equal/reordered nonces and
        # fail with EAPI:Invalid nonce. Also guards the call_counter read-modify-writes.
        self.nonce_lock = threading.Lock()
        self.call_counter = 0
        self.last_query_ts = 0
        self.history_events_db = DBHistoryEvents(self.db)
        self.futures_api_key = kraken_futures_api_key
        self.futures_api_secret = ApiSecret(base64.b64decode(kraken_futures_api_secret)) if kraken_futures_api_secret is not None else None  # noqa: E501

    def set_futures_api_key(self, api_key: ApiKey, api_secret: ApiSecret) -> None:
        self.futures_api_key = api_key
        self.futures_api_secret = ApiSecret(base64.b64decode(api_secret))

    def set_account_type(self, account_type: KrakenAccountType | None) -> None:
        if account_type is None:
            account_type = DEFAULT_KRAKEN_ACCOUNT_TYPE

        self.account_type = account_type
        if self.account_type == KrakenAccountType.STARTER:
            self.call_limit = 15
            self.reduction_every_secs = 3
        elif self.account_type == KrakenAccountType.INTERMEDIATE:
            self.call_limit = 20
            self.reduction_every_secs = 2
        else:  # Pro
            self.call_limit = 20
            self.reduction_every_secs = 1

    def edit_exchange_credentials(self, credentials: ExchangeAuthCredentials) -> bool:
        changed = super().edit_exchange_credentials(credentials)
        if credentials.api_key is not None:
            self.session.headers.update({'API-Key': self.api_key})
        if changed and credentials.api_secret is not None:
            # Decode the new base64 secret
            self.secret = ApiSecret(base64.b64decode(self.secret))

        return changed

    def edit_exchange_extras(self, extras: dict) -> tuple[bool, str]:
        account_type = extras.get(KRAKEN_ACCOUNT_TYPE_KEY)
        if account_type is not None:
            self.set_account_type(account_type)

        if ((futures_api_key := extras.get(KRAKEN_FUTURES_API_KEY_KEY)) is not None
             and (futures_api_secret := extras.get(KRAKEN_FUTURES_API_SECRET_KEY)) is not None):
            self.set_futures_api_key(futures_api_key, futures_api_secret)

        return True, ''

    def validate_api_key(self) -> ApiKeyCheck:
        """Validates that the Kraken API Key is good for usage in Rotkehlchen

        Makes sure that the following permission are given to the key:
        - Ability to query funds
        - Ability to query open/closed trades
        - Ability to query ledgers
        """
        if not (check := self._validate_single_api_key_action('Balance')).valid:
            return check
        if not (check := self._validate_single_api_key_action(
            method_str='TradesHistory',
            req={'start': 0, 'end': 0},
        )).valid:
            return check
        if not (check := self._validate_single_api_key_action(
            method_str='Ledgers',
            req={'start': 0, 'end': 0, 'type': 'deposit'},
        )).valid:
            return check

        if (
            self._has_futures_keys() and
            not (check := self._validate_single_api_key_action('accounts')).valid
        ):
            return check

        return ApiKeyCheck(True)

    def _validate_single_api_key_action(
            self,
            method_str: Literal['Balance', 'TradesHistory', 'Ledgers', 'accounts'],
            req: dict[str, Any] | None = None,
    ) -> ApiKeyCheck:
        try:
            self.api_query(method_str, req)
        except (RemoteError, ValueError) as e:
            error = str(e)
            if 'Incorrect padding' in error:
                return ApiKeyCheck(
                    False,
                    'Provided API Key or secret is invalid',
                    FailureCause.AUTH,
                )
            if 'EAPI:Invalid key' in error:
                return ApiKeyCheck(False, 'Provided API Key is invalid', FailureCause.AUTH)
            if 'EGeneral:Permission denied' in error:
                msg = (
                    'Provided API Key does not have appropriate permissions. Make '
                    'sure that the "Query Funds", "Query Open/Closed Order and Trades"'
                    'and "Query Ledger Entries" actions are allowed for your Kraken API Key.'
                )
                return ApiKeyCheck(False, msg, FailureCause.AUTH)

            # else
            log.error('Kraken API key validation error: %s', e)
            msg = (
                'Unknown error at Kraken API key validation. Perhaps API Key/Secret combination invalid?'  # noqa: E501
            )
            return ApiKeyCheck(
                False,
                msg,
                # a ValueError comes from decoding the secret
                credential_check_cause_of(e) if isinstance(e, RemoteError) else FailureCause.AUTH,
            )
        return ApiKeyCheck(True)

    def first_connection(self) -> None:
        self.first_connection_made = True

    def _manage_call_counter(
            self,
            method: KrakenApiMethod,
    ) -> None:
        with self.nonce_lock:  # += from concurrent queries would lose increments
            self.last_query_ts = ts_now()
            if method in {'Ledgers', 'TradesHistory'}:
                self.call_counter += 2
            else:
                self.call_counter += 1

    def api_query(
            self,
            method: KrakenApiMethod,
            req: dict | None = None,
    ) -> dict:
        tries = KRAKEN_QUERY_TRIES
        while tries > 0:
            with self.nonce_lock:  # the counter reduction is a read-modify-write
                if (at_limit := self.call_counter + MAX_CALL_COUNTER_INCREASE > self.call_limit):
                    # If we are close to the limit, check how much our call counter reduced
                    # https://www.kraken.com/features/api#api-call-rate-limit
                    secs_since_last_call = ts_now() - self.last_query_ts
                    self.call_counter = max(
                        0,
                        self.call_counter - int(secs_since_last_call / self.reduction_every_secs),
                    )
                    at_limit = self.call_counter + MAX_CALL_COUNTER_INCREASE > self.call_limit

            if at_limit:
                # still at limit, sleep for an amount big enough for smallest tier reduction
                backoff_in_seconds = self.reduction_every_secs * 2
                log.debug(
                    'Doing a Kraken API call would now exceed our call counter limit. '
                    'Backing off for %s seconds',
                    backoff_in_seconds,
                    call_counter=self.call_counter,
                )
                tries -= 1
                cancellable_sleep(backoff_in_seconds)
                continue

            log.debug(
                'Kraken API query',
                method=method,
                data=req if req is None or 'cursor' not in req else dict(req, cursor='[redacted]'),
                call_counter=self.call_counter,
            )

            if method in ['accounts', 'account-log']:
                result = self._query_futures_api_method(method, req)
            elif method in KRAKEN_PUBLIC_METHODS:
                result = self._query_public(method, req)
            else:
                result = self._query_private(method, req)
            if isinstance(result, str):
                # Got a recoverable error
                backoff_in_seconds = int(KRAKEN_BACKOFF_DIVIDEND / tries)
                log.debug(
                    f'Got recoverable error {result} in a Kraken query of {method}. Will backoff '
                    f'for {backoff_in_seconds} seconds',
                )
                tries -= 1
                cancellable_sleep(backoff_in_seconds)
                continue

            # else success
            return result

        raise RemoteError(
            f'After {KRAKEN_QUERY_TRIES} kraken queries for {method} could still not be completed',
            cause=FailureCause.NETWORK,
        )

    def _query_public(
            self,
            method: KrakenApiMethod,
            req: dict | None = None,
    ) -> dict | str:
        """API queries of the public endpoints that need no authentication.

        Returns the result on success and a string describing a recoverable error otherwise.
        May raise RemoteError for unrecoverable errors.
        """
        try:
            response = self.session.get(
                f'{KRAKEN_BASE_URL}/{KRAKEN_API_VERSION}/public/{method}',
                params=req,
                timeout=CachedSettings().get_timeout_tuple(),
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Kraken API request failed due to {e!s}',
                cause=FailureCause.NETWORK,
            ) from e

        if isinstance(decoded_json := _check_and_get_response(response, method), str):
            return decoded_json

        if (result := decoded_json.get('result')) is None:
            raise RemoteError(
                f'Missing result in kraken response for {method}',
                cause=FailureCause.BAD_DATA,
            )

        return result

    def _query_private(
            self,
            method: KrakenApiMethod,
            req: dict | None = None,
    ) -> dict | str:
        """API queries that require a valid key/secret pair.

        Arguments:
        method -- API method name (string, no default)
        req    -- additional API request parameters (default: {})

        """
        if req is None:
            req = {}

        urlpath = '/' + KRAKEN_API_VERSION + '/private/' + method
        with self.nonce_lock:  # hold across nonce generation + send so nonces reach kraken in order  # noqa: E501
            req['nonce'] = ts_now_in_ms()
            post_data = urlencode(req)
            # any unicode strings must be turned to bytes
            hashable = (str(req['nonce']) + post_data).encode()
            message = urlpath.encode() + hashlib.sha256(hashable).digest()
            signature = self.generate_hmac_b64_signature(
                message=message,
                digest_algorithm=hashlib.sha512,
            )
            try:
                response = self.session.post(
                    KRAKEN_BASE_URL + urlpath,
                    data=post_data.encode(),
                    timeout=CachedSettings().get_timeout_tuple(),
                    headers={'APIKey': self.api_key, 'API-Sign': signature},
                )
            except requests.exceptions.RequestException as e:
                raise RemoteError(
                    f'Kraken API request failed due to {e!s}',
                    cause=FailureCause.NETWORK,
                ) from e
        self._manage_call_counter(method)

        decoded_json = _check_and_get_response(response, method)

        if isinstance(decoded_json, str):
            return decoded_json

        result = decoded_json.get('result', None)
        if result is None:
            if method == 'Balance':
                return {}

            raise RemoteError(
                f'Missing result in kraken response for {method}',
                cause=FailureCause.BAD_DATA,
            )

        return result

    # ---- General exchanges interface ----
    @protect_with_lock()
    @cache_response_timewise()
    def query_balances(self) -> ExchangeQueryBalances:
        spot_balances, spot_msg, spot_cause = self.query_balances_method('Balance')
        if spot_balances is not None:
            spot_balances, spot_msg = self.deserialize_kraken_balance(spot_balances)

        if not self._has_futures_keys():
            log.debug('Kraken Futures keys are not set, returning only spot balances')
            return ExchangeQueryBalances(spot_balances, spot_msg, spot_cause)

        futures_balances, futures_msg, futures_cause = self.query_futures_balances()
        if spot_balances is None or futures_balances is None:  # half would understate it
            return ExchangeQueryBalances(
                None,
                spot_msg + futures_msg,
                required_cause({x for x in (spot_cause, futures_cause) if x is not None}),
            )

        return ExchangeQueryBalances(
            combine_dicts(futures_balances, spot_balances),
            spot_msg + futures_msg,
        )

    def query_balances_method(
            self,
            method: Literal['Balance', 'TradesHistory', 'Ledgers', 'accounts'],
    ) -> tuple[dict | None, str, FailureCause | None]:
        """The raw balances of the given method, or None with the reason and cause it failed"""
        try:
            kraken_balances = self.api_query(method, req={})
        except RemoteError as e:
            if "Missing key: 'result'" in str(e):
                # handle https://github.com/rotki/rotki/issues/946
                kraken_balances = {}
            else:
                msg = (
                    'Kraken API request failed. Could not reach kraken due '
                    f'to {e}'
                )
                log.error(msg)
                return None, msg, e.cause

        return kraken_balances, '', None

    def deserialize_kraken_balance(self, kraken_balances: dict) -> tuple[dict, str]:
        kfee_amount = ZERO
        amounts: defaultdict[AssetWithOracles, FVal] = defaultdict(FVal)
        for kraken_name, amount_ in kraken_balances.items():
            log.debug(
                f'deserializing kraken balance for {kraken_name} with amount: {amount_}')
            try:
                amount = deserialize_fval(amount_)
                if amount == ZERO:
                    continue

                our_asset = asset_from_kraken(kraken_name)
            except UnknownAsset as e:
                self.send_unknown_asset_message(
                    asset_identifier=e.identifier,
                    details='balance query',
                )
                continue
            except DeserializationError as e:
                msg = str(e)
                self.add_classified_error(
                    f'Error processing kraken balance for {kraken_name}. Check logs '
                    f'for details. Ignoring it.',
                    BadData(record=UserMessageRecord.BALANCE, error=msg),
                )
                log.error(
                    'Error processing kraken balance',
                    kraken_name=kraken_name,
                    amount=amount_,
                    error=msg,
                )
                continue

            if our_asset.identifier == 'KFEE':
                kfee_amount += amount  # There is no price value for KFEE
            else:
                amounts[our_asset] += amount

        assets_balance = self.balances_from_amounts(amounts)
        if kfee_amount != ZERO:
            assets_balance[asset_from_kraken('KFEE')] += Balance(amount=kfee_amount)

        return dict(assets_balance), ''

    def _query_ledgers(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return ledger entries and whether pagination failed after the first page.

        Kraken no longer reports a reliable total on full pages. Follow cursor.next
        until it is absent, keeping the time range fixed across requests.
        https://docs.kraken.com/api-reference/account-data/get-ledgers-info

        Pages run newest first, so when paging stops early the last page fetched may hold
        a trade whose older entries were on the page that was not fetched. Processing such
        a trade alone gives a swap with a zero side, so an early stop also drops every
        entry of the refids on the last page fetched.

        A page or cursor rotki can't read would stop every later query at the same place,
        so the user is told about it. A failed request is only logged, since it may well
        succeed on the next query.
        """
        entries: list[dict[str, Any]] = []
        page: list[dict[str, Any]] = []
        params: dict[str, int | str] = {'start': start_ts, 'end': end_ts, 'with_cursor': 'true'}
        seen_cursors: set[str] = set()
        stop_reason: str | None = None
        while True:
            try:
                response = self.api_query('Ledgers', params.copy())
            except RemoteError as e:
                if len(seen_cursors) == 0:
                    raise

                log.error('Failed to fetch the next Kraken ledger page: %s', e)
                break

            if (
                    not isinstance(response, dict) or
                    not isinstance(ledger := response.get('ledger'), dict) or
                    any(
                        not isinstance(entry, dict) or
                        not isinstance(entry.get('refid'), str) or
                        entry.get('time') is None
                        for entry in ledger.values()
                    )
            ):
                if len(seen_cursors) == 0:
                    raise RemoteError(
                        'Invalid ledger page in Kraken response',
                        cause=FailureCause.BAD_DATA,
                    )

                log.error('Invalid ledger page in Kraken response')
                stop_reason = 'Kraken returned a ledger page that rotki could not read'
                break

            if ledger:
                entries.extend(page := list(ledger.values()))
            if (cursor := response.get('cursor')) is None:
                return entries, False

            if not isinstance(cursor, dict):
                log.error('Invalid cursor in Kraken ledger response')
                stop_reason = 'Kraken returned a ledger cursor that rotki could not follow'
                break

            if (token := cursor.get('next')) is None:
                return entries, False

            if not isinstance(token, str) or token == '' or token in seen_cursors:
                log.error('Invalid or repeated next cursor in Kraken ledger response')
                stop_reason = 'Kraken returned a ledger cursor that rotki could not follow'
                break

            seen_cursors.add(token)
            params['cursor'] = token

        if stop_reason is not None:
            self.add_classified_error(
                f'Failed to query all Kraken ledger entries between '
                f'{timestamp_to_date(start_ts)} and {timestamp_to_date(end_ts)}. '
                f'{stop_reason}. The next sync will retry this period.',
                BadData(record=UserMessageRecord.HISTORY_EVENT, error=stop_reason),
            )

        split_refids = {entry['refid'] for entry in page}
        return [entry for entry in entries if entry['refid'] not in split_refids], True

    def query_online_margin_history(
            self,
            start_ts: Timestamp,  # pylint: disable=unused-argument
            end_ts: Timestamp,
    ) -> list[MarginPosition]:
        return []  # noop for kraken

    def _query_orphan_trade_counterpart(self, refid: str, known_asset: Asset) -> Asset | None:
        """Find the other asset of a trade whose ledger has a single leg.

        Kraken rounds the fiat side of a trade to 4 decimals and writes no ledger entry
        at all when that rounds to zero, so the ledger alone can't say what the trade was
        against. The trade record still names the pair, so query it and resolve the pair
        to its base/quote assets. Returns None if the counterpart can't be determined.
        """
        try:
            if (trade := self.api_query('QueryTrades', req={'txid': refid}).get(refid)) is None:
                log.warning('Kraken trade with a single ledger leg has no trade record', refid=refid)  # noqa: E501
                return None

            pair_info = self.api_query('AssetPairs', req={'pair': (pair := trade['pair'])})[pair]
            candidates = {
                asset_from_kraken(pair_info['base']),
                asset_from_kraken(pair_info['quote']),
            }
        except (RemoteError, KeyError, UnknownAsset, DeserializationError) as e:
            log.warning(
                'Failed to resolve the counterpart asset of a kraken trade with a single ledger leg',  # noqa: E501
                refid=refid,
                error=str(e),
            )
            return None

        candidates.discard(known_asset)
        if len(candidates) != 1:
            log.warning(
                'Kraken trade with a single ledger leg resolved to unexpected pair assets',
                refid=refid,
                known_asset=known_asset,
                candidates=candidates,
            )
            return None

        return candidates.pop()

    def process_kraken_events_for_trade(
            self,
            trade_parts: list[HistoryEvent],
    ) -> Sequence[SwapEvent | HistoryEvent]:
        """Process trade parts into swaps, preserving same-side receive/spend groups."""
        event_id = trade_parts[0].group_identifier
        is_spend_receive = False
        receive_spend_types: list[HistoryEventType] = []
        trade_assets = []
        spend_part, receive_part, fee_parts, kfee_part = None, None, [], None

        for trade_part in trade_parts:
            if trade_part.event_type == HistoryEventType.RECEIVE:
                is_spend_receive = True
                receive_spend_types.append(trade_part.event_type)
                receive_part = trade_part
            elif trade_part.event_type == HistoryEventType.SPEND:
                if trade_part.event_subtype == HistoryEventSubType.FEE:
                    fee_parts.append(trade_part)
                else:
                    is_spend_receive = True
                    receive_spend_types.append(trade_part.event_type)
                    spend_part = trade_part
            elif trade_part.event_type == HistoryEventType.TRADE:
                if trade_part.event_subtype == HistoryEventSubType.FEE:
                    fee_parts.append(trade_part)
                elif trade_part.event_subtype == HistoryEventSubType.SPEND:
                    spend_part = trade_part
                elif trade_part.asset == A_KFEE:
                    kfee_part = trade_part
                else:
                    receive_part = trade_part

            if (
                trade_part.amount != ZERO and
                trade_part.event_subtype != HistoryEventSubType.FEE
            ):
                trade_assets.append(trade_part.asset)

        if len(receive_spend_types) > 1 and len(set(receive_spend_types)) == 1:
            return trade_parts

        if is_spend_receive and len(trade_parts) < 2:
            log.warning(
                f'Found kraken spend/receive events {event_id} with '
                f'less than 2 parts. {trade_parts}',
            )
            self.add_classified_warning(
                f'Found kraken spend/receive events {event_id} with '
                f'less than 2 parts. Skipping...',
                BadData(record=UserMessageRecord.TRADE, error='Less than 2 spend/receive parts'),
            )
            return []

        exchange_uuid = (
            str(event_id) +
            str(timestamp := trade_parts[0].timestamp)
        )
        if len(trade_assets) != 2:
            # This can happen some times (for lefteris 5 times since start of kraken usage)
            # when the other part of a trade is so small it's 0. So it's either a
            # receive event with no counterpart or a spend event with no counterpart.
            # This happens for really really small amounts. So we add rate 0 trades
            # against the pair's other asset, or USD if that can't be determined.
            if spend_part is not None:
                spend_asset = spend_part.asset
                spend_amount = spend_part.amount
                receive_asset = self._query_orphan_trade_counterpart(
                    refid=event_id,
                    known_asset=spend_asset,
                ) or A_USD
                receive_amount = ZERO
            elif receive_part is not None:
                receive_asset = receive_part.asset
                receive_amount = receive_part.amount
                spend_asset = self._query_orphan_trade_counterpart(
                    refid=event_id,
                    known_asset=receive_asset,
                ) or A_USD
                spend_amount = ZERO
            else:
                log.warning(f'Found historic trade entries with no counterpart {trade_parts}')
                return []

            return create_swap_events(
                timestamp=timestamp,
                location=LOCATION_KRAKEN,
                spend=AssetAmount(asset=spend_asset, amount=spend_amount),
                receive=AssetAmount(asset=receive_asset, amount=receive_amount),
                group_identifier=create_group_identifier_from_unique_id(
                    location=self.location,
                    unique_id=exchange_uuid,
                ),
                location_label=self.name,
            )

        if spend_part is None or receive_part is None:
            log.error(
                f"Failed to process {event_id}. Couldn't find "
                f'spend/receive parts {trade_parts}',
            )
            self.add_classified_error(
                f'Failed to read trades for event {event_id}. '
                f'More details are available at the logs',
                BadData(record=UserMessageRecord.TRADE, error='Missing spend or receive part'),
            )
            return []

        fees = [
            (AssetAmount(asset=fee_part.asset, amount=fee_part.amount), None, None)
            for fee_part in fee_parts
        ]
        if kfee_part is not None:
            fees.append((AssetAmount(asset=A_KFEE, amount=kfee_part.amount), None, None))

        return create_swap_events_multi_fee(
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            spend=AssetAmount(asset=spend_part.asset, amount=spend_part.amount),
            receive=AssetAmount(asset=receive_part.asset, amount=receive_part.amount),
            fees=fees,
            group_identifier=create_group_identifier_from_unique_id(
                location=self.location,
                unique_id=exchange_uuid,
            ),
            location_label=self.name,
        )

    def process_kraken_trades(
            self,
            trade_events: list[HistoryEvent],
            adjustments: list[HistoryEvent],
    ) -> tuple[list[SwapEvent | HistoryEvent], Timestamp]:
        """Process history events converting them into SwapEvents.
        `trade_events` contains Trade, Receive, and Spend events.
        `adjustments` contains Adjustment events.

        A pair of receive and spend events can be a trade and kraken uses this kind of event
        for instant trades and trades made from the phone app. What we do in order to verify
        that it is a trade is to check if we can find a pair with the same event id.

        Also in some rare occasions Kraken may forcibly adjust something for you.
        Example would be delisting of DAO token and forcible exchange to ETH.

        Returns:
        - The list of SwapEvents and any adjustment events that were not converted.
        - The biggest timestamp of all the trades processed

        May raise:
        - RemoteError if the pairs couldn't be correctly queried
        """
        swap_events: list[SwapEvent | HistoryEvent] = []
        max_ts = 0
        get_attr = operator.attrgetter('group_identifier')
        # Create a list of lists where each sublist has the events for the same group identifier
        grouped_events = [list(g) for k, g in itertools.groupby(sorted(trade_events, key=get_attr), get_attr)]  # noqa: E501
        for trade_parts in grouped_events:
            if len(events := self.process_kraken_events_for_trade(trade_parts)) == 0:
                continue

            swap_events.extend(events)
            max_ts = max(max_ts, ts_ms_to_sec(events[0].timestamp))

        adjustments.sort(key=lambda x: x.timestamp)
        # Collect the adjustments that aren't converted into SwapEvents in a new list instead of
        # removing them from `adjustments` while iterating it. pairwise() iterates a single shared
        # iterator, so mutating the list mid-iteration shifts the indices and skips pairs.
        unconverted_adjustments: list[HistoryEvent] = adjustments
        if len(adjustments) % 2 == 0:
            unconverted_adjustments = []
            for a1, a2 in pairwise(adjustments):
                if a1.event_subtype is None or a2.event_subtype is None:
                    log.warning(
                        f'Found two kraken adjustment entries without a subtype: {a1} {a2}',
                    )
                    unconverted_adjustments.extend((a1, a2))
                    continue

                if a1.event_subtype == HistoryEventSubType.SPEND and a2.event_subtype == HistoryEventSubType.RECEIVE:  # noqa: E501
                    spend_event = a1
                    receive_event = a2
                elif a2.event_subtype == HistoryEventSubType.SPEND and a1.event_subtype == HistoryEventSubType.RECEIVE:  # noqa: E501
                    spend_event = a2
                    receive_event = a1
                else:
                    log.warning(
                        f'Found two kraken adjustment with unmatching subtype {a1} {a2}',
                    )
                    unconverted_adjustments.extend((a1, a2))
                    continue

                swap_events.extend(create_swap_events(
                    timestamp=a1.timestamp,
                    location=LOCATION_KRAKEN,
                    spend=AssetAmount(asset=spend_event.asset, amount=spend_event.amount),
                    receive=AssetAmount(asset=receive_event.asset, amount=receive_event.amount),
                    group_identifier=create_group_identifier_from_unique_id(
                        location=self.location,
                        unique_id='adjustment' + a1.group_identifier + a2.group_identifier,
                    ),
                    location_label=self.name,
                ))

        else:
            log.warning(
                f'Got odd number of kraken adjustment historic entries. '
                f'Skipping reading them. {adjustments}',
            )

        return swap_events + unconverted_adjustments, Timestamp(max_ts)

    def _save_ledger_events(
            self,
            event_queue: HistoryEventQueue,
            events: list[HistoryBaseEntry],
            trade_events: list[HistoryEvent],
    ) -> None:
        """Replace partial swaps in the same transaction that saves the full ledger.

        A swap ID uses the refid and the timestamp of the earliest known leg. A lost
        page can change the ID or leave a zero side under the correct ID. A genuine
        dust trade still has a zero side after a complete fetch and needs no repair.
        """
        sides = (HistoryEventSubType.SPEND, HistoryEventSubType.RECEIVE)
        complete: set[str] = set()
        zero_sided: set[str] = set()
        for event in events:
            if isinstance(event, SwapEvent):
                complete.add(event.group_identifier)
                if event.amount == ZERO and event.event_subtype in sides:
                    zero_sided.add(event.group_identifier)

        if len(complete := complete - zero_sided) == 0:
            event_queue.flush(events)
            return

        timestamps_by_refid: defaultdict[str, set[TimestampMS]] = defaultdict(set)
        for trade_event in trade_events:
            timestamps_by_refid[trade_event.group_identifier].add(trade_event.timestamp)

        replacements: dict[str, str] = {}
        for refid, timestamps in timestamps_by_refid.items():
            identifiers = {
                create_group_identifier_from_unique_id(
                    location=self.location,
                    unique_id=f'{refid}{timestamp}',
                ) for timestamp in timestamps
            }
            if len(matches := identifiers & complete) == 1:
                replacement, = matches
                replacements.update(dict.fromkeys(identifiers, replacement))

        protected: set[str] = set()
        incomplete: set[str] = set()
        with self.db.user_write() as write_cursor:
            for chunk in get_chunks(list(replacements), n=SQL_VARIABLE_CHUNK_SIZE):
                for group_id, has_zero_side, customized in write_cursor.execute(
                    'SELECT he.group_identifier, MAX(he.subtype IN (?, ?) AND he.amount=?), '
                    'MAX(hem.parent_identifier IS NOT NULL) FROM history_events he '
                    'LEFT JOIN history_events_mappings hem ON hem.parent_identifier=he.identifier '
                    'AND hem.name=? AND hem.value=? '
                    f'WHERE he.group_identifier IN ({",".join("?" * len(chunk))}) '
                    'GROUP BY he.group_identifier HAVING MIN(he.entry_type=? AND he.location=? '
                    'AND he.location_label IS ?)',
                    (
                        *(side.serialize() for side in sides), str(ZERO),
                        HISTORY_MAPPING_KEY_STATE,
                        HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                        *chunk, HistoryBaseEntryType.SWAP_EVENT.serialize_for_db(),
                        self.location, self.name,
                    ),
                ):
                    if group_id == (replacement := replacements[group_id]) and not has_zero_side:
                        continue
                    if customized:
                        protected.add(replacement)
                    else:
                        incomplete.add(group_id)

            for chunk in get_chunks([
                group_id for group_id in incomplete if replacements[group_id] not in protected
            ], n=SQL_VARIABLE_CHUNK_SIZE):
                self.history_events_db.delete_events_and_track(
                    write_cursor=write_cursor,
                    where_clause=f'WHERE group_identifier IN ({",".join("?" * len(chunk))})',
                    where_bindings=tuple(chunk),
                )

            # flush nests a savepoint. A failed insert must roll back the preceding deletion.
            event_queue.flush([
                event for event in events if event.group_identifier not in protected
            ] if protected else events)

        if protected:
            self.add_classified_warning(
                f'Kraken sync kept customized swaps for {self.name} and skipped their '
                f'replacements. Review the affected trades in history ({len(protected)}).',
                LocalDbProblem(entry=UserMessageEntry.HISTORY_EVENT),
            )

    def process_kraken_raw_events(
            self,
            events: list[dict[str, Any]],
            events_source: str,
            save_skipped_events: bool,
    ) -> tuple[list[HistoryEvent | AssetMovement], set[str]]:
        """Run through a list of raw kraken events with different refids and process them.

        Returns a list of the newly created rotki events and a set of all processed refids
        """
        if self._has_futures_keys():
            events = self._prepare_futures_spot_ledger_events(events)

        # Group related events
        raw_events_grouped = defaultdict(list)
        processed_refids = set()
        for raw_event in events:
            raw_events_grouped[raw_event['refid']].append(raw_event)

        new_events = []
        for raw_events in raw_events_grouped.values():
            try:
                events = sorted(
                    raw_events,
                    key=lambda x: deserialize_fval(x['time'], 'time', 'kraken ledgers') * 1000,
                )
            except DeserializationError as e:
                self.add_classified_error(
                    f'Failed to read timestamp in kraken event group '
                    f'due to {e!s}. For more information read the logs. Skipping event',
                    BadData(record=UserMessageRecord.HISTORY_EVENT, error=str(e)),
                )
                log.error(f'Failed to read timestamp for {raw_events} from {events_source}')
                continue

            group_events, skipped, found_unknown_event = self.history_event_from_kraken(
                events=events,
                save_skipped_events=save_skipped_events,
            )
            if found_unknown_event:
                for event in group_events:
                    event.event_type = HistoryEventType.INFORMATIONAL
            if not skipped:
                processed_refids.add(events[0]['refid'])
            new_events.extend(group_events)

        return new_events, processed_refids

    @staticmethod
    def _prepare_futures_spot_ledger_events(
            events: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Remove Futures duplicates and mark their matching spot-side wallet transfers."""
        spot_transfers: defaultdict[
            tuple[str, FVal, FVal],
            list[dict[str, Any]],
        ] = defaultdict(list)
        for raw_event in events:
            if (
                    raw_event.get('type') == 'transfer' and
                    raw_event.get('subtype') == '' and
                    (transfer_key := _get_futures_spot_transfer_key(raw_event)) is not None
            ):
                spot_transfers[transfer_key].append(raw_event)

        matched_directions: dict[int, Literal['from_futures', 'to_futures']] = {}
        for raw_event in events:
            if (
                    raw_event.get('type') != 'derivativescrossexchangetransfer' or
                    (derivatives_key := _get_futures_spot_transfer_key(raw_event)) is None
            ):
                continue

            asset_symbol, timestamp, amount = derivatives_key
            candidates = spot_transfers.get((asset_symbol, timestamp, -amount))
            if not candidates:
                continue

            spot_event = candidates.pop()
            matched_directions[id(spot_event)] = (
                'to_futures' if amount > ZERO else 'from_futures'
            )

        prepared_events: list[dict[str, Any]] = []
        for raw_event in events:
            if raw_event.get('type') in KRAKEN_FUTURES_SPOT_LEDGER_TYPES:
                continue  # The Futures account-log is the canonical source for these rows.

            if (direction := matched_directions.get(id(raw_event))) is not None:
                prepared_event = raw_event.copy()
                prepared_event[KRAKEN_FUTURES_TRANSFER_DIRECTION] = direction
                prepared_events.append(prepared_event)
            else:
                prepared_events.append(raw_event)

        return prepared_events

    @protect_with_lock()
    def query_online_history_events(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            force_refresh: bool = False,
            event_queue: HistoryEventQueue | None = None,
    ) -> tuple[Sequence[HistoryBaseEntry], Timestamp]:
        """Query Kraken's ledger to retrieve events and transform them to our
        internal representation of history events.

        May raise:
        - RemoteError if request to kraken fails for whatever reason

        Return pending events and the last successfully queried timestamp. With a queue,
        flush batches requiring swap repairs atomically and omit them from the result.
        """
        log.debug(f'Querying kraken ledger entries from {start_ts} to {end_ts}')
        spot_events: list[HistoryBaseEntry] = []
        try:
            response, spot_with_errors = self._query_ledgers(start_ts=start_ts, end_ts=end_ts)
            new_events, _ = self.process_kraken_raw_events(
                events=response,
                events_source=f'{start_ts} to {end_ts}',
                save_skipped_events=True,
            )

            trade_events: list[HistoryEvent] = []
            adjustment_events: list[HistoryEvent] = []
            for event in new_events:
                if event.event_type in {
                    HistoryEventType.TRADE,
                    HistoryEventType.RECEIVE,
                    HistoryEventType.SPEND,
                }:
                    trade_events.append(event)  # type: ignore[arg-type]  # will not be AssetMovement due to event_type check
                elif event.event_type == HistoryEventType.ADJUSTMENT:
                    adjustment_events.append(event)  # type: ignore[arg-type]  # will not be AssetMovement due to event_type check
                else:
                    spot_events.append(event)

            swap_events, _ = self.process_kraken_trades(
                trade_events=trade_events,
                # Adjustments pair across refids, so a partial ledger can split a pair.
                adjustments=[] if spot_with_errors else adjustment_events,
            )
            spot_events.extend(swap_events)
            if event_queue is not None and trade_events:
                self._save_ledger_events(event_queue, spot_events, trade_events)
                spot_events = []
        except RemoteError as e:
            if (
                    "('Connection aborted.', "
                    "ConnectionResetError(104, 'Connection reset by peer'))"
                    not in str(e)
            ):
                self.add_classified_error(
                    f'Failed to query kraken ledger between {timestamp_to_date(start_ts)} and '
                    f'{timestamp_to_date(end_ts)}. {e!s}',
                    (BadData if e.cause == FailureCause.BAD_DATA else NetworkFailure)(
                        record=UserMessageRecord.HISTORY_EVENT, error=str(e),
                    ),
                )
            spot_with_errors = True

        if spot_with_errors:
            return spot_events, start_ts

        return spot_events, end_ts

    def query_futures_history(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> tuple[list[HistoryBaseEntry], bool]:
        """Query Kraken Futures history using account-log"""
        all_events: list[HistoryBaseEntry] = []
        with_errors = False

        try:
            raw_logs, account_uid = self._query_futures_account_log(start_ts, end_ts)
            processed_logs, skipped_logs = self.process_futures_account_log(
                logs=raw_logs,
                account_uid=account_uid,
            )
            all_events.extend(processed_logs)
            if skipped_logs:
                with self.db.user_write() as write_cursor:
                    for skipped_log in skipped_logs:
                        self.db.add_skipped_external_event(
                            write_cursor=write_cursor,
                            location=LOCATION_KRAKEN,
                            data=skipped_log,
                            extra_data={
                                'location_label': self.name,
                                'source': 'futures_account_log',
                                'account_uid': account_uid,
                            },
                        )
        except RemoteError as e:
            log.error('Failed to query kraken futures account-log: %s', e)
            with_errors = True

        return all_events, with_errors

    def query_futures_history_into_queue(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue,
    ) -> Timestamp:
        events, with_errors = self.query_futures_history(start_ts=start_ts, end_ts=end_ts)
        event_queue.flush(events)
        return start_ts if with_errors else end_ts

    def _query_and_save_history_event_ranges(
            self,
            location_string: str,
            query_method: Callable[[Timestamp, Timestamp, HistoryEventQueue], Timestamp],
    ) -> None:
        with self.db.conn.read_ctx() as cursor:
            ranges_to_query = DBQueryRanges(self.db).get_location_query_ranges(
                cursor=cursor,
                location_string=location_string,
                start_ts=Timestamp(0),
                end_ts=ts_now(),
            )

        for query_start_ts, query_end_ts in ranges_to_query:
            self.send_history_events_status_msg(
                step=HistoryEventsStep.QUERYING_EVENTS_STATUS_UPDATE,
                period=[query_start_ts, query_end_ts],
            )
            event_queue = HistoryEventQueue(
                database=self.db,
                location_string=location_string,
                query_start_ts=query_start_ts,
            )
            actual_end_ts: Timestamp | None = None
            try:
                actual_end_ts = query_method(query_start_ts, query_end_ts, event_queue)
            finally:
                event_queue.flush(queried_until_ts=actual_end_ts)

            if actual_end_ts != query_end_ts:
                log.error(
                    'Failed to query all %s history events between %s and %s. '
                    'Last successfully queried timestamp: %s',
                    self.name,
                    query_start_ts,
                    query_end_ts,
                    actual_end_ts,
                )
                break

    @protect_with_lock()
    def query_history_events(self) -> None:
        """Query and save spot and futures history using independent ranges."""
        self.send_history_events_status_msg(step=HistoryEventsStep.QUERYING_EVENTS_STARTED)
        try:
            self._query_and_save_history_event_ranges(
                location_string=connection_range_name(self.connection_identifier, 'history_events'),  # noqa: E501
                query_method=self.query_online_history_events_into_queue,
            )
            if self._has_futures_keys():
                self._query_and_save_history_event_ranges(
                    location_string=connection_range_name(self.connection_identifier, 'history_events_futures'),  # noqa: E501
                    query_method=self.query_futures_history_into_queue,
                )
        finally:
            self.send_history_events_status_msg(step=HistoryEventsStep.QUERYING_EVENTS_FINISHED)

    def _query_futures_account_log(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> tuple[list[dict[str, Any]], str]:
        """Query Futures account-log without duplicating its inclusive ID boundary."""
        all_logs: list[dict[str, Any]] = []
        seen_booking_uids: set[str] = set()
        account_uid: str | None = None
        params: dict[str, Any] = {
            'before': ts_sec_to_ms(end_ts),
            'count': KRAKEN_FUTURES_ACCOUNT_LOG_PAGE_SIZE,
            'since': ts_sec_to_ms(start_ts),
            'sort': 'desc',
        }
        log.debug(
            'Querying futures account-log with params %s from %s to %s',
            params,
            start_ts,
            end_ts,
        )
        while True:
            response = self.api_query('account-log', params.copy())
            logs = response.get('logs', [])
            if not isinstance(logs, list):
                raise RemoteError(
                    'Kraken Futures account-log response contains invalid logs',
                    cause=FailureCause.BAD_DATA,
                )
            if (
                    not isinstance(page_account_uid := response.get('accountUid'), str) or
                    page_account_uid == ''
            ):
                raise RemoteError(
                    'Kraken Futures account-log response is missing accountUid',
                    cause=FailureCause.BAD_DATA,
                )
            if account_uid is None:
                account_uid = page_account_uid
            elif account_uid != page_account_uid:
                raise RemoteError(
                    'Kraken Futures account-log accountUid changed while paginating',
                    cause=FailureCause.BAD_DATA,
                )

            log.debug('Got %s logs from account-log', len(logs))
            if not logs:
                break

            for raw_log in logs:
                if not isinstance(raw_log, dict):
                    raise RemoteError(
                        'Kraken Futures account-log response contains an invalid row',
                        cause=FailureCause.BAD_DATA,
                    )
                if (
                        not isinstance(booking_uid := raw_log.get('booking_uid'), str) or
                        booking_uid == ''
                ):
                    raise RemoteError(
                        'Kraken Futures account-log row is missing booking_uid',
                        cause=FailureCause.BAD_DATA,
                    )
                if booking_uid not in seen_booking_uids:
                    seen_booking_uids.add(booking_uid)
                    all_logs.append(raw_log)

            if len(logs) < KRAKEN_FUTURES_ACCOUNT_LOG_PAGE_SIZE:
                break

            try:
                earliest_log_id = min(raw_log['id'] for raw_log in logs)
            except (KeyError, TypeError) as e:
                raise RemoteError(
                    'Kraken Futures account-log row is missing a valid id',
                    cause=FailureCause.BAD_DATA,
                ) from e
            if (
                    not isinstance(earliest_log_id, int) or
                    isinstance(earliest_log_id, bool) or
                    earliest_log_id < 1
            ):
                raise RemoteError(
                    'Kraken Futures account-log row contains an invalid id',
                    cause=FailureCause.BAD_DATA,
                )
            if earliest_log_id == 1:
                break

            next_to = earliest_log_id - 1
            if (previous_to := params.get('to')) is not None and next_to >= previous_to:
                raise RemoteError(
                    'Kraken Futures account-log pagination did not advance',
                    cause=FailureCause.BAD_DATA,
                )
            params['to'] = next_to

        return all_logs, account_uid

    def process_futures_account_log(
            self,
            logs: list[dict[str, Any]],
            account_uid: str,
    ) -> tuple[list[HistoryEvent | SwapEvent], list[dict[str, Any]]]:
        """Delegate Futures account-log interpretation to the dedicated processor."""
        return KrakenFuturesAccountLogProcessor(
            account_uid=account_uid,
            location_label=self.name,
        ).process(logs)

    def query_online_history_events_into_queue(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue,
    ) -> Timestamp:
        events, actual_end_ts = self.query_online_history_events(
            start_ts=start_ts,
            end_ts=end_ts,
            event_queue=event_queue,
        )
        event_queue.flush(events)
        return actual_end_ts

    def history_event_from_kraken(
            self,
            events: list[dict[str, Any]],
            save_skipped_events: bool,
    ) -> tuple[list[HistoryEvent | AssetMovement], bool, bool]:
        """
        This function gets raw data from kraken and creates a list of related history events
        to be used in the app. All events passed to this function have same refid.

        It returns a list of events, a boolean indicating events are skipped
        and a boolean in the case that an unknown type is found.

        If `save_skipped_events` is True then any events that are skipped are saved
        in the DB for processing later.

        Information on how to interpret Kraken ledger type field: https://support.kraken.com/hc/en-us/articles/360001169383-How-to-interpret-Ledger-history-fields
        """
        group_events: list[tuple[int, HistoryEvent | AssetMovement]] = []
        skipped = False
        # for receive/spend events they could be airdrops but they could also be instant swaps.
        # the only way to know if it was a trade is by finding a pair of receive/spend events.
        # This is why we collect them instead of directly pushing to group_events
        receive_spend_events: dict[str, list[tuple[int, HistoryEvent]]] = defaultdict(list)
        found_unknown_event = False
        current_fee_index = len(events)

        for idx, raw_event in enumerate(events):
            try:
                if skipped:  # bad: Using exception for control flow. This function needs refactor
                    raise DeserializationError('Hit a skipped event')

                identifier = raw_event['refid']
                timestamp = TimestampMS((deserialize_fval(
                    value=raw_event['time'], name='time', location='kraken ledger processing',
                ) * 1000).to_int(exact=False))

                event_type, event_subtype = kraken_ledger_entry_type_to_ours(raw_event['type'])
                asset = asset_from_kraken(raw_event['asset'])
                notes = None
                raw_amount = deserialize_fval(
                    raw_event['amount'],
                    name='event amount',
                    location='kraken ledger processing',
                )

                # If we don't know how to handle an event atm or we find an unsupported
                # event type the logic will be to store it as unknown and if in the future
                # we need some information from it we can take actions to process them
                if event_type == HistoryEventType.TRANSFER:
                    if (direction := raw_event.get(KRAKEN_FUTURES_TRANSFER_DIRECTION)) is not None:
                        notes = (
                            'Transfer from Kraken spot to Futures wallet'
                            if direction == 'to_futures' else
                            'Transfer from Kraken Futures wallet to spot'
                        )
                    elif raw_event['subtype'] == '':  # Internal kraken events
                        # Lefteris has seen it in: Crediting airdrops/fork coins
                        # such as ETC, BCH, BSV. OR the XXLM airdrop. Also for forced
                        # removal of a coin due to delisting(negative amount), which is followed
                        # by another similar transfer with positive amount. Also OTC
                        # or other private deals seem to have this type
                        event_type = HistoryEventType.ADJUSTMENT
                        event_subtype = HistoryEventSubType.SPEND if raw_amount < ZERO else HistoryEventSubType.RECEIVE  # noqa: E501
                    elif raw_event['subtype'] == 'spottostaking':
                        event_type = HistoryEventType.STAKING
                        event_subtype = HistoryEventSubType.DEPOSIT_ASSET
                    elif raw_event['subtype'] == 'stakingfromspot':
                        continue  # no need to have an event here. Covered by deposit_asset
                    elif raw_event['subtype'] == 'stakingtospot':
                        event_type = HistoryEventType.STAKING
                        event_subtype = HistoryEventSubType.REMOVE_ASSET
                    elif raw_event['subtype'] == 'spotfromstaking':
                        continue  # no need to have an event here - covered by remove_asset
                    elif raw_event['subtype'] == 'spotfromfutures':
                        # at least for lefteris the credit of ETHW is this type
                        event_type = HistoryEventType.ADJUSTMENT
                        event_subtype = HistoryEventSubType.RECEIVE

                elif event_type in (HistoryEventType.ADJUSTMENT, HistoryEventType.TRADE):
                    event_subtype = HistoryEventSubType.SPEND if raw_amount < ZERO else HistoryEventSubType.RECEIVE  # noqa: E501
                elif event_type == HistoryEventType.STAKING:
                    # in the case of ETH.S after the activation of withdrawals rewards no longer
                    # compound unlike what happens with other assets and a virtual event with
                    # negative amount is created
                    if asset == A_ETH2 and raw_amount < ZERO:
                        event_type = HistoryEventType.INFORMATIONAL
                        notes = 'Automatic virtual conversion of staked ETH rewards to ETH'
                    else:
                        event_subtype = HistoryEventSubType.REWARD
                elif event_type == HistoryEventType.MARGIN:
                    event_subtype = HistoryEventSubType.PROFIT if raw_amount > ZERO else HistoryEventSubType.LOSS  # noqa: E501
                    notes = (
                        'Margin trade' if (raw_type := raw_event['type']) == 'margin' else
                        'Margin rollover' if raw_type == 'rollover' else
                        'Margin settlement' if raw_type == 'settled' else None
                    )
                elif event_type == HistoryEventType.INFORMATIONAL:
                    found_unknown_event = True
                    notes = raw_event['type']
                    log.warning(
                        f'Encountered kraken historic event type we do not process. {raw_event}',
                    )

                fee_amount = deserialize_fval(raw_event['fee'])
                # Check for failed events that cancel each other out, like failed withdrawals.
                # Trades are excluded because equal absolute amounts in different assets can be a
                # valid trade (e.g. buy 100 ONDO for 100 USD). Do not add an asset equality check
                # here: Kraken staking transfer pairs can cancel out with different asset symbols,
                # and the skipped-event reprocessing flow relies on keeping that behavior.
                if (  # Compare the raw pair since either entry may not generate a group event.
                        len(events) == 2 and idx == 1 and
                        event_type != HistoryEventType.TRADE and
                        events[0]['type'] == events[1]['type'] and
                        events[0]['subtype'] == events[1]['subtype'] and
                        raw_amount == -deserialize_fval(events[0]['amount']) and
                        fee_amount == -deserialize_fval(events[0]['fee'])
                ):
                    log.info(f'Skipping failed kraken events that cancel each other out: {events}')
                    return [], skipped, False

                # Make sure to not generate an event for KFEES that is not of type FEE
                if asset != A_KFEE:
                    # Process asset movements - there are no KFEE deposit/withdrawal events
                    if event_type in {HistoryEventType.DEPOSIT, HistoryEventType.WITHDRAWAL}:
                        if event_type == HistoryEventType.DEPOSIT:
                            movement_subtype: Literal[
                                HistoryEventSubType.RECEIVE,
                                HistoryEventSubType.SPEND,
                            ] = HistoryEventSubType.RECEIVE
                        else:
                            movement_subtype = HistoryEventSubType.SPEND
                        group_events.extend(
                            (idx, event) for event in create_asset_movement_with_fee(
                                timestamp=timestamp,
                                location=self.location,
                                location_label=self.name,
                                event_subtype=movement_subtype,
                                asset=asset,
                                amount=abs(raw_amount),
                                fee=AssetAmount(asset=asset, amount=abs(fee_amount)),
                                unique_id=identifier,
                            )
                        )
                        continue

                    if raw_amount != ZERO or event_type == HistoryEventType.INFORMATIONAL:  # only allow zero amount informational events  # noqa: E501
                        history_event = HistoryEvent(
                            group_identifier=identifier,
                            sequence_index=idx,
                            timestamp=timestamp,
                            location=LOCATION_KRAKEN,
                            location_label=self.name,
                            asset=asset,
                            amount=abs(raw_amount),  # amount sign was used above to determine types now enforce positive  # noqa: E501
                            notes=notes,
                            event_type=event_type,
                            event_subtype=event_subtype,
                        )
                        if history_event.event_type in (HistoryEventType.RECEIVE, HistoryEventType.SPEND):  # noqa: E501
                            receive_spend_events[history_event.group_identifier].append((idx, history_event))  # noqa: E501
                        else:
                            group_events.append((idx, history_event))
                if event_type != HistoryEventType.INFORMATIONAL and fee_amount != ZERO:  # avoid processing ignored events with fees that were converted to informational  # noqa: E501
                    group_events.append((idx, HistoryEvent(
                        group_identifier=identifier,
                        sequence_index=current_fee_index,
                        timestamp=timestamp,
                        location=LOCATION_KRAKEN,
                        location_label=self.name,
                        asset=asset,
                        amount=abs(fee_amount),
                        notes=notes,
                        event_type=event_type if event_type != HistoryEventType.RECEIVE else HistoryEventType.SPEND,  # in instant swaps @tewshi found that fees can also be in the receive part  # noqa: E501
                        event_subtype=HistoryEventSubType.FEE,
                    )))
                    # Increase the fee index to not have duplicates in the case of having a normal
                    # fee and KFEE
                    current_fee_index += 1
            except (DeserializationError, KeyError, UnknownAsset) as e:
                skipped = True
                if isinstance(e, UnknownAsset):
                    self.send_unknown_asset_message(
                        asset_identifier=e.identifier,
                        details='ledger event',
                    )
                else:
                    msg = f'Missing key: {e!s}' if isinstance(e, KeyError) else str(e)
                    self.add_classified_error(
                        f'Failed to read ledger event from kraken {raw_event} due to {msg}',
                        BadData(record=UserMessageRecord.HISTORY_EVENT, error=msg),
                    )
                if save_skipped_events:
                    with self.db.user_write() as write_cursor:
                        self.db.add_skipped_external_event(
                            write_cursor=write_cursor,
                            location=LOCATION_KRAKEN,
                            data=raw_event,
                            extra_data={'location_label': self.name},
                        )
                continue

        for event_set in receive_spend_events.values():
            if (  # tokenized asset trades come with extra settlement legs
                    len(event_set) > 2 and
                    any(x.get('aclass') == 'tokenized_asset' for x in events)
            ):
                _remove_canceling_ledger_legs(event_set)
            if len(event_set) == 2 and {
                event.event_type for _, event in event_set
            } == {HistoryEventType.RECEIVE, HistoryEventType.SPEND}:
                for _, history_event in event_set:
                    history_event.event_subtype = HistoryEventSubType.RECEIVE if history_event.event_type == HistoryEventType.RECEIVE else HistoryEventSubType.SPEND  # noqa: E501
                    history_event.event_type = HistoryEventType.TRADE

            # make sure to add all the events to group_events
            group_events.extend(event_set)

        returned_events = []
        for raw_event_idx, event in group_events:
            if skipped:  # add it also to skipped events if another event with same refid had to be skipped  # noqa: E501
                with self.db.user_write() as write_cursor:
                    self.db.add_skipped_external_event(
                        write_cursor=write_cursor,
                        location=LOCATION_KRAKEN,
                        data=events[raw_event_idx],
                        extra_data={'location_label': self.name},
                    )
                continue
            if event.event_type == HistoryEventType.TRADE and event.event_subtype == HistoryEventSubType.SPEND:  # noqa: E501
                event.sequence_index = 0
            elif event.event_type == HistoryEventType.TRADE and event.event_subtype == HistoryEventSubType.RECEIVE:  # noqa: E501
                event.sequence_index = 1

            returned_events.append(event)

        return returned_events, skipped, found_unknown_event

    def _query_futures_api_method(
            self,
            method: KrakenApiMethod,
            req: dict | None = None,
    ) -> dict | str:
        """API queries that require a valid key/secret pair.

        Arguments:
        method -- API method name (string, no default)
        req    -- additional API request parameters (default: {})
        """
        if req is None:
            req = {}

        if method == 'accounts':
            urlpath: str = '/derivatives/api/' + KRAKEN_FUTURES_API_VERSION + '/' + method
        else:
            urlpath = '/api/history/' + KRAKEN_FUTURES_API_VERSION + '/' + method

        urlpath_without_prefix = urlpath.removeprefix('/derivatives')
        with self.nonce_lock:  # hold across nonce generation + send so nonces reach kraken in order  # noqa: E501
            nonce = str(ts_now_in_ms())
            post_data = urlencode(req)

            # any unicode strings must be turned to bytes
            hashable = (post_data + nonce + urlpath_without_prefix).encode()
            message = hashlib.sha256(hashable).digest()
            signature = self.generate_hmac_b64_signature(
                secret=self.futures_api_secret,
                message=message,
                digest_algorithm=hashlib.sha512,
            )
            full_url = KRAKEN_FUTURES_BASE_URL + urlpath + (f'?{post_data}' if post_data else '')
            log.debug(
                'Querying Kraken Futures',
                method=method,
                nonce=nonce,
                url=full_url,
            )
            try:
                response = self.session.get(
                    full_url,
                    timeout=CachedSettings().get_timeout_tuple(),
                    headers={
                        'APIKey': self.futures_api_key,
                        'Nonce': nonce,
                        'Authent': signature,
                    },
                )
                log.debug('Raw response from Kraken for API method %s = %s', method, response)
            except requests.exceptions.RequestException as e:
                raise RemoteError(
                    f'Kraken API request failed due to {e!s}',
                    cause=FailureCause.NETWORK,
                ) from e

        self._manage_call_counter(method)
        return _check_and_get_response(response, method)

    def query_futures_balances(self, **kwargs: Any) -> ExchangeQueryBalances:
        log.debug(f'querying futures balances for {self.location} with kwargs {kwargs}...')
        raw_balances, msg, cause = self.query_balances_method('accounts')
        log.debug(f'got Kraken Futures raw balances = {raw_balances}')
        if raw_balances is None:
            return ExchangeQueryBalances(None, msg, cause)

        try:
            accounts: dict = raw_balances['accounts']
            cash: dict = accounts['cash']
            cash_balances: dict = cash['balances']
            flex: dict = accounts['flex']
            flex_currencies: dict = flex['currencies']
        except KeyError as e:
            return ExchangeQueryBalances(
                None,
                f'Error parsing Kraken Futures response: {e!s}',
                FailureCause.BAD_DATA,
            )

        cash_balances_deserialized, msg = self.deserialize_kraken_balance(
            {k.upper(): v for k, v in cash_balances.items()},
        )
        single_collateral_balances = self._parse_single_collateral_futures_margin(accounts)
        single_collateral_deserialized, msg = self.deserialize_kraken_balance(
            {k.upper(): v for k, v in single_collateral_balances.items()},
        )
        flex_balances: defaultdict = defaultdict(float)
        for currency, flex_collateral in flex_currencies.items():
            flex_balances[currency] += flex_collateral.get('quantity', ZERO)
        flex_deserialized, msg = self.deserialize_kraken_balance(flex_balances)

        total_futures_balances = {
            currency: cash_balances_deserialized.get(currency, Balance())
                    + single_collateral_deserialized.get(currency, Balance())
                    + flex_deserialized.get(currency, Balance())
            for currency in cash_balances_deserialized |
                            single_collateral_deserialized | flex_deserialized
        }

        log.debug(f'done querying futures balances for {self.location}')
        log.debug(f'total Kraken Futures balances = {total_futures_balances}')
        return ExchangeQueryBalances(total_futures_balances, '')

    @staticmethod
    def _parse_single_collateral_futures_margin(
            accounts: dict[str, dict],
    ) -> defaultdict[str, float]:
        parsed_balances: defaultdict[str, float] = defaultdict(float)
        for account, collateral in accounts.items():
            if not account.startswith('fi_'):
                continue
            if (
                    (currency := collateral.get('currency'))
                    and (balances := collateral.get('balances'))
                    and (amount := balances.get(currency))
            ):
                parsed_balances[currency] += amount
        return parsed_balances

    def _has_futures_keys(self) -> ApiKey | ApiSecret | None:
        return self.futures_api_key and self.futures_api_secret
