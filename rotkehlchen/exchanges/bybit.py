import json
import logging
import urllib.parse
from collections import defaultdict
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, Literal

import requests

from rotkehlchen.assets.converters import asset_from_bybit
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.constants.timing import DAY_IN_SECONDS, WEEK_IN_SECONDS
from rotkehlchen.data_import.utils import maybe_set_transaction_extra_data
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, cause_for_status, credential_check_cause_of
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.exchange import (
    ApiKeyCheck,
    ExchangeInterface,
    ExchangeQueryBalances,
    ExchangeWithRegion,
    HistoryEventQueue,
)
from rotkehlchen.exchanges.regions import BybitRegion
from rotkehlchen.exchanges.utils import SignatureGeneratorMixin
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import (
    AssetMovement,
    create_asset_movement_with_fee,
)
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.swap import (
    SwapEvent,
    create_swap_events_multi_fee,
    deserialize_trade_type_is_buy,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_BYBIT,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_fval, deserialize_timestamp
from rotkehlchen.types import (
    ApiKey,
    ApiSecret,
    AssetAmount,
    ExchangeAuthCredentials,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import combine_dicts, ts_ms_to_sec, ts_now, ts_now_in_ms, ts_sec_to_ms
from rotkehlchen.utils.mixins.lockable import protect_with_lock

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from rotkehlchen.assets.asset import AssetWithOracles
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.exchanges.data_structures import MarginPosition
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.user_messages import MessagesAggregator


PAGINATION_LIMIT: Final = 50
# RECEIVE_WINDOW specifies how long an HTTP request is valid.
# It is also used to prevent replay attacks. its unit in ms
# https://bybit-exchange.github.io/docs/v5/guide#parameters-for-authenticated-endpoints
RECEIVE_WINDOW: Final = '10000'
# Bybit launched in March 2018. Used as the floor when querying full deposit/withdrawal history.
BYBIT_LAUNCH_TS: Final = Timestamp(1520000000)
# The deposit/withdrawal API enforces a max 30-day window per request.
BYBIT_MAX_MOVEMENT_WINDOW: Final = DAY_IN_SECONDS * 30
logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

FOUR_LETTER_QUOTE_ASSETS: Final = {'USDT', 'USDC', 'USDE', 'USDQ', 'USDR', 'USD1', 'XUSD'}
FIVE_LETTER_QUOTE_ASSETS: Final = {'RLUSD'}


def bybit_symbol_to_base_quote(symbol: str) -> tuple[AssetWithOracles, AssetWithOracles]:
    """Turns a bybit symbol product into a base/quote asset tuple

    - Can raise UnknownAsset if any of the pair assets are not known to rotki
    """
    # bybit has special pairs with perpetuals/shorts of the tokens
    split_symbol = []
    if '2L' in symbol:
        split_symbol = symbol.split('2L')
    elif '2S' in symbol:
        split_symbol = symbol.split('2S')
    elif '3L' in symbol:
        split_symbol = symbol.split('3L')
    elif '3S' in symbol:
        split_symbol = symbol.split('3S')
    elif '2' in symbol:
        split_symbol = symbol.split('2')

    if len(split_symbol) == 2 and all(len(x) != 0 for x in split_symbol):
        return asset_from_bybit(split_symbol[0]), asset_from_bybit(split_symbol[1])

    if len(symbol) >= 5 and symbol[-5:] in FIVE_LETTER_QUOTE_ASSETS:
        quote_asset_offset = -5
    elif len(symbol) >= 4 and symbol[-4:] in FOUR_LETTER_QUOTE_ASSETS:
        quote_asset_offset = -4
    else:
        quote_asset_offset = -3

    return (
        asset_from_bybit(symbol[:quote_asset_offset].upper()),
        asset_from_bybit(symbol[quote_asset_offset:].upper()),
    )


def _history_windows(
        start_ts: Timestamp,
        end_ts: Timestamp,
        window_seconds: int,
) -> Iterator[tuple[int, int]]:
    """Convert inclusive whole seconds to disjoint, inclusive millisecond windows."""
    for start in range(start_ts, end_ts + 1, window_seconds):
        yield start * 1000, min(start + window_seconds, end_ts + 1) * 1000 - 1


class Bybit(ExchangeInterface, ExchangeWithRegion, SignatureGeneratorMixin):
    # Only mark complete seconds as queried. A later fill in the live second is still possible.
    history_query_delay_seconds = 1

    def __init__(
            self,
            name: str,
            api_key: ApiKey,
            secret: ApiSecret,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
            region: BybitRegion = BybitRegion.GLOBAL,
    ):
        """
        Interact with the bybit API.

        Bybit has support for two types of accounts: classic and unified. At some point in time
        bybit introduced the unified account type and accounts created before that time and didn't
        upgrade are of the classic type. The account type affects the endpoints that can be
        queried and the arguments used in api calls. We extract this information from the API key
        information endpoint when calling `first_connection`.
        """
        super().__init__(
            name=name,
            location=LOCATION_BYBIT,
            api_key=api_key,
            secret=secret,
            database=database,
            msg_aggregator=msg_aggregator,
        )
        self.region = region
        self.session.headers.update({
            'Content-Type': 'application/json',
            'X-BAPI-SIGN-TYPE': '2',
            'X-BAPI-RECV-WINDOW': RECEIVE_WINDOW,
            'X-BAPI-API-KEY': self.api_key,
        })
        self.authenticated_methods = {
            'account/wallet-balance',
            'account/transaction-log',
            'order/history',
            'user/query-api',
            'asset/deposit/query-record',
            'asset/withdraw/query-record',
            'asset/transfer/query-account-coins-balance',
        }
        self.is_unified_account = False
        self.history_events_db = DBHistoryEvents(self.db)

    def edit_exchange_credentials(self, credentials: ExchangeAuthCredentials) -> bool:
        changed = super().edit_exchange_credentials(credentials)
        if changed is True:
            self.session.headers.update({'X-BAPI-API-KEY': self.api_key})
            self.first_connection_made = False

        return changed

    def edit_exchange_extras(self, extras: dict) -> tuple[bool, str]:
        previous_region = self.region
        result = super().edit_exchange_extras(extras)
        if self.region != previous_region:
            self.first_connection_made = False

        return result

    def first_connection(self) -> None:
        if self.first_connection_made is True:
            return

        result = self._api_query(path='user/query-api')
        if (account_mode := result.get('uta')) not in (0, 1):
            raise RemoteError(
                'Bybit returned missing or invalid account mode (uta)',
                cause=FailureCause.BAD_DATA,
            )
        self.is_unified_account = account_mode == 1
        self.first_connection_made = True

    def _api_query(
            self,
            path: Literal[
                'account/wallet-balance',
                'account/transaction-log',
                'order/history',
                'user/query-api',
                'asset/deposit/query-record',
                'asset/withdraw/query-record',
                'asset/transfer/query-account-coins-balance',
                'market/tickers',
            ],
            options: dict | None = None,
    ) -> dict:
        """
        Query bybit endpoints.
        May raise:
        - RemoteError
        """
        url = f'{self.region.value}/{path}'
        timeout = CachedSettings().get_timeout_tuple()
        tries = CachedSettings().get_query_retry_limit()
        requires_auth = path in self.authenticated_methods
        headers = None

        while True:
            log.debug('Bybit API Query', url=url, options=options)
            if requires_auth:
                timestamp = ts_now_in_ms()
                # the order in this string is defined by the api
                param_str = str(timestamp) + self.api_key + RECEIVE_WINDOW
                if options is not None:
                    options = dict(sorted(options.items()))
                    param_str += '&'.join(  # params need to be sorted to be correctly validated
                        [
                            str(k) + '=' + urllib.parse.quote_plus(str(v))  # need to use the quoted string since cursors have `=` and it breaks signatures  # noqa: E501
                            for k, v in sorted(options.items())
                            if v is not None
                        ],
                    )

                signature = self.generate_hmac_signature(param_str)
                headers = {
                    'X-BAPI-TIMESTAMP': str(timestamp),
                    'X-BAPI-SIGN': signature,
                }

            try:
                response = self.session.request(
                    method='get',
                    url=url,
                    params=options,
                    timeout=timeout,
                    headers=headers,
                )
            except requests.exceptions.RequestException as e:
                raise RemoteError(
                    f'Bybit API request failed due to {e}',
                    cause=FailureCause.NETWORK,
                ) from e

            if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                if tries >= 1:
                    backoff_seconds = 10 / tries
                    log.debug(f'Got a 429 from Bybit. Backing off for {backoff_seconds}')
                    cancellable_sleep(backoff_seconds)
                    tries -= 1
                    continue

                # else
                raise RemoteError(
                    f'Bybit api request for {response.url} failed with HTTP '
                    f'status code {response.status_code} and response {response.text}',
                    cause=FailureCause.RATE_LIMITED,
                )

            if response.status_code != HTTPStatus.OK:
                raise RemoteError(
                    f'Bybit api request for {response.url} failed with HTTP status '
                    f'code {response.status_code} and response {response.text}',
                    cause=cause_for_status(response.status_code),
                )

            break  # else all good, we can break off the retry loop

        log.debug(f'ByBit api response: {response.text}')
        try:
            json_ret: dict[str, Any] = json.loads(response.text)
        except json.JSONDecodeError as e:
            raise RemoteError(
                'Bybit returned invalid JSON response',
                cause=FailureCause.BAD_DATA,
            ) from e

        if (result := json_ret.get('result')) is None:
            raise RemoteError(
                f'Remote response is missing expected field result: {json_ret}',
                cause=FailureCause.BAD_DATA,
            )

        if json_ret.get('retCode', 0) != 0 and json_ret.get('retMsg', 'OK') != 'OK':
            raise RemoteError(
                f'Bybit returned error in request {json_ret}',
                cause=FailureCause.REMOTE_REJECTED,
            )

        return result

    def _paginated_api_query(
            self,
            endpoint: Literal[
                'order/history',
                'asset/deposit/query-record',
                'asset/withdraw/query-record',
            ],
            options: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """
        Query endpoints that can return paginated data. At the moment this is used for asset
        movements and trades. We follow a different approach in each case. For asset movements
        we use cursor pagination since for any time range the api will return a valid response
        and we don't know when to stop querying. The cursor pagination uses the id of the last
        object in the last query to return the results of the next page.

        In the case of trades we query using the endTs/startTs since we can query up to two years
        in the past and this allows us more granularity if we need to query time periods since we
        don't need to skip objects until we reach the desired range.
        """
        if endpoint == 'order/history':
            result_key = 'list'
        else:
            result_key = 'rows'

        result = []
        # copy since we are modifying the dict and could affect other queries using
        # the same options
        query_options = options.copy()
        while True:
            output = self._api_query(path=endpoint, options=query_options)
            result.extend(output[result_key])
            next_cursor = output.get('nextPageCursor')
            if (
                len(output[result_key]) < int(query_options.get('limit', PAGINATION_LIMIT)) or
                not next_cursor
            ):
                break

            query_options['cursor'] = next_cursor

        return result

    def _deserialize_spot_fees(
            self,
            order: dict[str, Any],
            spend: AssetAmount,
            receive: AssetAmount,
    ) -> list[AssetAmount] | None:
        """Return signed fees, or None if the breakdown cannot safely replace stored fees."""
        details = order.get('cumFeeDetail')
        if details not in (None, '', {}):
            if not isinstance(details, dict) or not all(details):
                log.error('Invalid fee details for Bybit order %s: %s', order['orderId'], details)
                return None

            entries = sorted(details.items())
        elif (legacy_fee := order.get('cumExecFee')) not in (None, ''):
            entries = [(order.get('feeCurrency'), legacy_fee)]
        else:
            return [] if details == {} else None

        fees = []
        try:
            for symbol, value in entries:
                if not (amount := deserialize_fval(value)).num.is_finite():
                    raise DeserializationError(f'Invalid fee amount {value}')
                if amount == ZERO:
                    continue

                # Legacy spot orders charge the received coin and rebate the spent coin.
                if symbol in (None, ''):
                    asset = spend.asset if amount < ZERO else receive.asset
                else:
                    asset = asset_from_bybit(symbol)
                fees.append(AssetAmount(asset, amount))
        except UnknownAsset as e:
            self.send_unknown_asset_message(e.identifier, 'trade fee')
            return None
        except DeserializationError as e:
            log.error('Failed to read fee for Bybit order %s: %s', order['orderId'], e)
            return None

        return fees

    def _query_trades(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue | None = None,
    ) -> list[SwapEvent | HistoryEvent]:
        """Query finalized spot orders in windows of at most seven days."""
        events = []
        if self.is_unified_account is True:
            # unified account can query up to 2 years into the past
            earliest_query_start_ts = Timestamp(ts_now() - DAY_IN_SECONDS * 365 * 2)
        else:
            # classic accounts can query 180 days into the past
            earliest_query_start_ts = Timestamp(ts_now() - DAY_IN_SECONDS * 180)

        if end_ts <= earliest_query_start_ts:
            return []  # entire query out of range

        if start_ts <= earliest_query_start_ts:
            start_ts = Timestamp(earliest_query_start_ts + 60 * 5)  # 5 minutes safety margin

        for start_ms, end_ms in _history_windows(start_ts, end_ts, WEEK_IN_SECONDS):
            raw_data = self._paginated_api_query(
                endpoint='order/history',
                options={
                    'category': 'spot',
                    'startTime': str(start_ms),
                    'endTime': str(end_ms),
                    'limit': PAGINATION_LIMIT,
                },
            )
            page_events: list[SwapEvent | HistoryEvent] = []
            fee_counts: dict[str, int] = {}
            for raw_trade in raw_data:
                # A still-open partial fill can change before the order closes.
                if raw_trade.get('orderStatus') not in ('Filled', 'PartiallyFilledCanceled'):
                    continue

                try:
                    base_asset, quote_asset = bybit_symbol_to_base_quote(raw_trade['symbol'])
                    # Spot market buys may specify qty in the quote currency. Both execution
                    # totals are independent of marketUnit and include any price improvement.
                    base = AssetAmount(base_asset, deserialize_fval(raw_trade['cumExecQty']))
                    quote = AssetAmount(quote_asset, deserialize_fval(raw_trade['cumExecValue']))
                    if any(
                        not leg.amount.num.is_finite() or leg.amount <= ZERO
                        for leg in (base, quote)
                    ):
                        raise DeserializationError('Expected positive execution totals')

                    if not isinstance(side := raw_trade['side'], str):
                        raise DeserializationError(f'Invalid order side {side}')
                    if deserialize_trade_type_is_buy(side):
                        spend, receive = quote, base
                    else:
                        spend, receive = base, quote

                    timestamp = TimestampMS(deserialize_timestamp(raw_trade['updatedTime']))
                    group_id = create_group_identifier_from_unique_id(
                        location=self.location,
                        unique_id=raw_trade['orderId'],
                    )
                    if (fees := self._deserialize_spot_fees(raw_trade, spend, receive)) is None:
                        fees = []  # Refresh the trade legs without touching the stored fees.
                    else:
                        fee_counts[group_id] = len(fees)

                    swap = create_swap_events_multi_fee(
                        timestamp=timestamp,
                        location=self.location,
                        spend=spend,
                        receive=receive,
                        location_label=self.name,
                        group_identifier=group_id,
                        fees=[(fee, None, None) for fee in fees if fee.amount > ZERO],
                    )
                    page_events.extend(swap)
                    # Keep all swap fees contiguous for accounting, then credit any rebates.
                    for index, rebate in enumerate(
                        (fee for fee in fees if fee.amount < ZERO), start=len(swap),
                    ):
                        page_events.append(HistoryEvent(
                            group_identifier=group_id,
                            sequence_index=index,
                            timestamp=timestamp,
                            location=self.location,
                            location_label=self.name,
                            event_type=HistoryEventType.RECEIVE,
                            event_subtype=HistoryEventSubType.CASHBACK,
                            asset=rebate.asset,
                            amount=abs(rebate.amount),
                            notes='Bybit spot trading fee rebate',
                        ))
                except UnknownAsset as e:
                    self.send_unknown_asset_message(e.identifier, 'trade')
                except (DeserializationError, KeyError, TypeError) as e:
                    log.error('Failed to deserialize Bybit trade %s due to %s', raw_trade, e)

            if event_queue is None:
                events.extend(page_events)
            else:
                event_queue.flush(page_events, update_existing=True, swap_fee_counts=fee_counts)

        return events

    def validate_api_key(self) -> ApiKeyCheck:
        """Validates that the Bybit API key is good for usage in rotki"""
        try:
            self._api_query(path='user/query-api')
        except RemoteError as e:
            return ApiKeyCheck(False, str(e), credential_check_cause_of(e))
        else:
            return ApiKeyCheck(True)

    def _query_balances_or_error(
            self,
            path: Literal[
                'account/wallet-balance',
                'asset/transfer/query-account-coins-balance',
            ],
            options: dict[str, str],
    ) -> tuple[dict[str, Any], str | None, FailureCause | None]:
        """Auxiliary function to handle queries of balances to the api.
        Returns a tuple of the response with the balances, and if there was an error
        the string describing it and its cause.
        """
        try:
            return self._api_query(path=path, options=options), None, None
        except RemoteError as e:
            msg = f'Bybit request failed. Could not reach the exchange due to {e!s}'
            log.error(msg)
            return {}, msg, e.cause
        except KeyError as e:
            log.error('Could not query balances for bybit. Check logs for more details')
            return {}, f'Key {e} missing in response', FailureCause.BAD_DATA

    def _process_wallet_balances(
            self,
            entries: Sequence[dict[str, Any]],
    ) -> dict[AssetWithOracles, FVal]:
        """Common logic to process balance amounts from the funding and wallet endpoints
        May raise:
        - DeserializationError
        """
        amounts: defaultdict[AssetWithOracles, FVal] = defaultdict(FVal)
        for coin_data in entries:
            try:
                asset = asset_from_bybit(coin_data['coin'])
                if (amount := deserialize_fval(
                    value=coin_data['walletBalance'],
                    name=f'Bybit wallet balance for {asset}',
                    location='bybit',
                )) == ZERO:
                    continue

            except UnknownAsset as e:
                self.send_unknown_asset_message(
                    asset_identifier=e.identifier,
                    details='balance query',
                )
                continue

            except (DeserializationError, KeyError) as e:
                msg = str(e)
                if isinstance(e, KeyError):
                    msg = f'Missing key entry for {msg}.'
                raise DeserializationError(f'Error processing Bybit balance entry {coin_data}. {msg}') from e  # noqa: E501

            amounts[asset] += amount

        return amounts

    def _query_account_balances(
            self,
    ) -> tuple[dict[AssetWithOracles, FVal], str | None, FailureCause | None]:
        """
        Query balance amounts in wallet. It queries the unified and spot accounts.
        This call assumes that the first connection has been made to identify the account type.

        Returns a tuple of balance amounts, and if something went wrong a string message
        describing it and its cause.
        """
        asset_balances = {}
        response, error, cause = self._query_balances_or_error(
            path='account/wallet-balance',
            options={'accountType': 'UNIFIED' if self.is_unified_account else 'SPOT'},
        )

        if error is not None:
            return {}, error, cause

        for account in response.get('list', []):
            if (account_coin_data := account.get('coin')) is None:
                log.error(f'There is no information about coins for the bybit account {account}')
                continue

            try:
                asset_balances = self._process_wallet_balances(account_coin_data)
            except DeserializationError as e:
                return {}, str(e), FailureCause.BAD_DATA

        return asset_balances, None, None

    def _query_funding_balances(
            self,
    ) -> tuple[dict[AssetWithOracles, FVal], str | None, FailureCause | None]:
        """
        Query balance amounts in the funding wallet.
        This call assumes that the first connection has been made to identify the account type.

        Returns a tuple of balance amounts, and if something went wrong a string message
        describing it and its cause.
        """
        asset_balances: dict[AssetWithOracles, FVal] = {}
        response, error, cause = self._query_balances_or_error(
            path='asset/transfer/query-account-coins-balance',
            options={'accountType': 'FUND'},
        )
        if error is not None:
            return {}, error, cause

        try:
            asset_balances = self._process_wallet_balances(response.get('balance', []))
        except DeserializationError as e:
            return {}, str(e), FailureCause.BAD_DATA

        return asset_balances, None, None

    @protect_with_lock()
    def query_balances(self, **kwargs: Any) -> ExchangeQueryBalances:
        """
        Query balances at bybit.

        Known limitations:
        - It can't query balance deposited in bots. The API doesn't provide this information
        """
        try:
            self.first_connection()
        except RemoteError as e:
            return ExchangeQueryBalances(None, str(e), e.cause)

        account_assets_balance, err, cause = self._query_account_balances()
        if err is not None:
            return ExchangeQueryBalances(None, err, cause)

        account_funding_balance, err, cause = self._query_funding_balances()
        if err is not None:
            return ExchangeQueryBalances(None, err, cause)

        return ExchangeQueryBalances(
            dict(self.balances_from_amounts(
                combine_dicts(a=account_assets_balance, b=account_funding_balance),
            )),
            '',
        )

    def _query_deposits_withdrawals(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            query_for: Literal[HistoryEventType.DEPOSIT, HistoryEventType.WITHDRAWAL],
    ) -> list[AssetMovement]:
        """
        Process deposits/withdrawals from bybit. If any asset is unknown or we fail to
        deserialize an entry the error is logged and we skip the entry.

        The API enforces a max 30-day query window and defaults to the last 30 days when no
        time range is given, so we iterate in 30-day windows from max(start_ts, launch date)
        to end_ts.
        """
        log.debug(f'querying bybit online {query_for} with {start_ts=}-{end_ts=}')
        if query_for == HistoryEventType.DEPOSIT:
            endpoint = 'asset/deposit/query-record'
            timestamp_key = 'successAt'
            fee_key = 'depositFee'
            id_key = 'txID'
            movement_subtype: Literal[HistoryEventSubType.RECEIVE, HistoryEventSubType.SPEND] = HistoryEventSubType.RECEIVE  # noqa: E501
        else:
            endpoint = 'asset/withdraw/query-record'
            timestamp_key = 'updateTime'
            fee_key = 'withdrawFee'
            id_key = 'withdrawId'
            movement_subtype = HistoryEventSubType.SPEND

        # The API enforces a max 30-day window per request and defaults to the last 30 days
        # when no time range is given. Iterate in 30-day windows from the floor to end_ts.
        raw_data = []
        for start_ms, end_ms in _history_windows(
            max(start_ts, BYBIT_LAUNCH_TS), end_ts, BYBIT_MAX_MOVEMENT_WINDOW,
        ):
            raw_data.extend(self._paginated_api_query(
                endpoint=endpoint,  # type: ignore  # mypy doesn't detect that the string is assigned once
                options={
                    'limit': PAGINATION_LIMIT,
                    'startTime': start_ms,
                    'endTime': end_ms,
                },
            ))

        movements = []
        for movement in raw_data:
            if (timestamp_raw := movement.get(timestamp_key)) is not None:
                timestamp = ts_ms_to_sec(TimestampMS(int(timestamp_raw)))
            else:
                continue  # skip missing timestamp

            try:
                coin = asset_from_bybit(movement['coin'])
            except UnknownAsset:
                log.error(f'Could not read assets from trade pair {movement["coin"]}')
                continue

            try:
                movements.extend(create_asset_movement_with_fee(
                    timestamp=ts_sec_to_ms(timestamp),
                    location=LOCATION_BYBIT,
                    location_label=self.name,
                    event_subtype=movement_subtype,
                    asset=coin,
                    amount=deserialize_fval(movement['amount']),
                    fee=AssetAmount(
                        asset=coin,
                        amount=deserialize_fval(movement[fee_key]),
                    ) if len(movement[fee_key]) != 0 else None,
                    unique_id=movement[id_key],
                    extra_data=maybe_set_transaction_extra_data(
                        address=None,
                        transaction_id=movement['txID'],
                    ),
                ))
            except (DeserializationError, KeyError) as e:
                msg = str(e)
                if isinstance(e, KeyError):
                    msg = f'Missing key {msg}'

                log.error(f'{e} when reading movement for bybit deposit {movement}')
                continue

        return movements

    def query_online_history_events(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            force_refresh: bool = False,
            event_queue: HistoryEventQueue | None = None,
    ) -> tuple[Sequence[HistoryBaseEntry], Timestamp]:
        """Query movements and spot orders for the same inclusive range."""
        self.first_connection()
        events: list[HistoryBaseEntry] = []
        for event_type in (HistoryEventType.DEPOSIT, HistoryEventType.WITHDRAWAL):
            source_events = self._query_deposits_withdrawals(
                start_ts=start_ts,
                end_ts=end_ts,
                query_for=event_type,
            )
            if event_queue is None:
                events.extend(source_events)
            else:
                event_queue.flush(source_events)

        events.extend(self._query_trades(
            start_ts=start_ts,
            end_ts=end_ts,
            event_queue=event_queue,
        ))
        return events, end_ts

    def query_online_history_events_into_queue(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue,
    ) -> Timestamp:
        _, actual_end_ts = self.query_online_history_events(
            start_ts=start_ts,
            end_ts=end_ts,
            event_queue=event_queue,
        )
        return actual_end_ts

    def query_online_margin_history(
            self,
            start_ts: Timestamp,  # pylint: disable=unused-argument
            end_ts: Timestamp,
    ) -> list[MarginPosition]:
        return []  # noop for bybit
