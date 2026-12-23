import logging
from collections import defaultdict
from http import HTTPStatus
from json.decoder import JSONDecodeError
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple
from urllib.parse import urlencode

import requests

from rotkehlchen.assets.converters import asset_from_bitget
from rotkehlchen.connections.types import connection_range_name
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.data_import.utils import maybe_set_transaction_extra_data
from rotkehlchen.db.ranges import DBQueryRanges
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, UnsupportedAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    RemoteError,
    cause_for_status,
    cause_for_undecodable_body,
    credential_check_cause_of,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.exchanges.exchange import (
    ApiKeyCheck,
    ExchangeInterface,
    ExchangeQueryBalances,
    HistoryEventQueue,
)
from rotkehlchen.exchanges.margin import (
    MARGIN_GROUP_PREFIX,
    margin_events,
    margin_group_identifier,
)
from rotkehlchen.exchanges.utils import SignatureGeneratorMixin
from rotkehlchen.fval import FVal
from rotkehlchen.history.deserialization import deserialize_price
from rotkehlchen.history.events.structures.asset_movement import (
    AssetMovement,
    create_asset_movement_with_fee,
)
from rotkehlchen.history.events.structures.swap import (
    SwapEvent,
    create_swap_events,
    deserialize_trade_type_is_buy,
    get_swap_spend_receive,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import LOCATION_BITGET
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
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now, ts_now_in_ms, ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.assets.asset import AssetWithOracles
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

BITGET_BASE_URL: Final = 'https://api.bitget.com'
BITGET_LAUNCH_TS: Final = Timestamp(1530403200)  # July 2018
BITGET_MAX_HISTORY_WINDOW: Final = 90 * DAY_IN_SECONDS
BITGET_MAX_RESULTS: Final = 100
BITGET_PRODUCT_TYPES: Final = ('USDT-FUTURES', 'COIN-FUTURES', 'USDC-FUTURES')
BITGET_FUTURES_UNAVAILABLE_CODES: Final = ('40014', '40807', '45019')

BitgetEndpoint = Literal[
    '/api/v2/spot/account/assets',
    '/api/v2/spot/account/bills',
    '/api/v2/spot/public/symbols',
    '/api/v2/spot/trade/fills',
    '/api/v2/spot/wallet/deposit-records',
    '/api/v2/spot/wallet/withdrawal-records',
    '/api/v2/mix/account/accounts',
    '/api/v2/mix/position/history-position',
]


class BitgetAPIError(RemoteError):
    def __init__(self, message: str, code: str, cause: FailureCause) -> None:
        self.code = code
        super().__init__(message, cause=cause)


def _is_futures_access_rejection(error: RemoteError) -> bool:
    """Whether Bitget refused a futures request rather than failing to answer it.

    A key with only spot read permission, or an account that never opened futures, gets
    its futures requests refused while spot requests succeed. Those refusals must not throw
    away spot balances or block spot and wallet history. Network, rate limit and malformed
    response failures still propagate so a partial result is never reported as complete.
    """
    return (
        isinstance(error, BitgetAPIError) and
        error.code in BITGET_FUTURES_UNAVAILABLE_CODES
    )


class BitgetSymbol(NamedTuple):
    """The coins of a spot trading pair as Bitget names them."""
    base_coin: str
    quote_coin: str


class Bitget(ExchangeInterface, SignatureGeneratorMixin):
    """Bitget classic account integration using its v2 read-only REST API."""

    def __init__(
            self,
            name: str,
            api_key: ApiKey,
            secret: ApiSecret,
            passphrase: str,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
    ):
        super().__init__(
            name=name,
            location=LOCATION_BITGET,
            api_key=api_key,
            secret=secret,
            database=database,
            msg_aggregator=msg_aggregator,
        )
        self.passphrase = passphrase
        self.base_uri = BITGET_BASE_URL
        self.session.headers.update({
            'ACCESS-KEY': self.api_key,
            'ACCESS-PASSPHRASE': self.passphrase,
            'Content-Type': 'application/json',
            'locale': 'en-US',
        })

    def edit_exchange_credentials(self, credentials: ExchangeAuthCredentials) -> bool:
        changed = super().edit_exchange_credentials(credentials)
        if credentials.api_key is not None:
            self.session.headers.update({'ACCESS-KEY': self.api_key})
        if credentials.passphrase is not None:
            self.passphrase = credentials.passphrase
            self.session.headers.update({'ACCESS-PASSPHRASE': self.passphrase})
        return changed

    def _generate_signature(self, timestamp: str, request_path: str) -> str:
        return self.generate_hmac_b64_signature(f'{timestamp}GET{request_path}')

    def _api_query(
            self,
            endpoint: BitgetEndpoint,
            options: dict[str, Any] | None = None,
    ) -> Any:
        options = options or {}
        request_path: str = endpoint
        if len(query_string := urlencode(options)) != 0:
            request_path = f'{request_path}?{query_string}'

        request_url = f'{self.base_uri}{endpoint}'
        timestamp = str(ts_now_in_ms())
        log.debug('Bitget API request', endpoint=endpoint, options=options)
        try:
            response = self.session.get(
                url=request_url,
                params=options,
                headers={
                    'ACCESS-SIGN': self._generate_signature(timestamp, request_path),
                    'ACCESS-TIMESTAMP': timestamp,
                },
                timeout=CachedSettings().get_timeout_tuple(),
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Bitget request at {request_url} failed due to {e!s}',
                cause=FailureCause.NETWORK,
            ) from e

        try:
            response_data = response.json()
        except JSONDecodeError as e:
            raise RemoteError(
                f'Bitget request at {request_url} returned invalid JSON with HTTP status '
                f'{response.status_code}',
                cause=cause_for_undecodable_body(response.status_code),
            ) from e

        if not isinstance(response_data, dict):
            raise RemoteError(
                f'Bitget request at {request_url} returned unexpected JSON {response_data}',
                cause=FailureCause.BAD_DATA,
            )
        response_code = response_data.get('code')
        if response.status_code != HTTPStatus.OK:
            msg = (
                f'Bitget request at {request_url} failed with HTTP status '
                f'{response.status_code}: {response_data.get("msg", response.text)}'
            )
            if response_code is not None:
                raise BitgetAPIError(
                    msg,
                    code=str(response_code),
                    cause=cause_for_status(response.status_code),
                )
            raise RemoteError(msg, cause=cause_for_status(response.status_code))
        if response_code != '00000':
            raise BitgetAPIError(
                f'Bitget request at {request_url} failed with error code '
                f'{response_code}: {response_data.get("msg")}',
                code=str(response_code),
                cause=FailureCause.REMOTE_REJECTED,
            )
        if 'data' not in response_data:
            raise RemoteError(
                f'Bitget request at {request_url} returned no data',
                cause=FailureCause.BAD_DATA,
            )
        return response_data['data']

    def first_connection(self) -> None:
        self.first_connection_made = True

    @staticmethod
    def _validate_list_response(
            data: Any,
            endpoint: BitgetEndpoint,
            none_is_empty: bool = False,
    ) -> list[dict[str, Any]]:
        if data is None and none_is_empty:
            return []
        if not isinstance(data, list) or not all(isinstance(entry, dict) for entry in data):
            raise RemoteError(
                f'Bitget request at {endpoint} returned unexpected data {data}',
                cause=FailureCause.BAD_DATA,
            )
        return data

    def _query_symbols(self) -> dict[str, BitgetSymbol]:
        """Query the listed spot pairs.

        Queried on every history sync rather than cached for the session, since a fill in a
        pair listed after the first query would otherwise be skipped while its range is
        still marked as queried. Assets are resolved per fill, so a pair with a coin rotki
        does not know is kept and its fills report the unknown asset to the user.
        """
        symbols = {}
        endpoint: BitgetEndpoint = '/api/v2/spot/public/symbols'
        for entry in self._validate_list_response(self._api_query(endpoint), endpoint):
            try:
                symbols[entry['symbol']] = BitgetSymbol(
                    base_coin=entry['baseCoin'],
                    quote_coin=entry['quoteCoin'],
                )
            except KeyError as e:
                log.error(
                    'Skipping Bitget spot symbol with missing key',
                    entry=entry,
                    error=str(e),
                )
        return symbols

    def validate_api_key(self) -> ApiKeyCheck:
        try:
            self._api_query('/api/v2/spot/account/assets')
        except RemoteError as e:
            return ApiKeyCheck(False, str(e), credential_check_cause_of(e))
        return ApiKeyCheck(True)

    def _add_balance_entries(
            self,
            amounts: defaultdict[AssetWithOracles, FVal],
            entries: Sequence[dict[str, Any]],
            amount_keys: tuple[str, ...],
    ) -> None:
        for entry in entries:
            try:
                asset = asset_from_bitget(entry['coin'])
                amount = sum(
                    (deserialize_fval(entry.get(key, '0')) for key in amount_keys),
                    start=ZERO,
                )
            except UnknownAsset as e:
                self.send_unknown_asset_message(e.identifier, 'balance query')
                continue
            except (DeserializationError, KeyError, TypeError, UnsupportedAsset) as e:
                log.error('Failed to deserialize Bitget balance %s due to %s', entry, e)
                continue
            if amount != ZERO:
                amounts[asset] += amount

    def query_balances(self, **kwargs: Any) -> ExchangeQueryBalances:
        amounts: defaultdict[AssetWithOracles, FVal] = defaultdict(FVal)
        try:
            spot_endpoint: BitgetEndpoint = '/api/v2/spot/account/assets'
            self._add_balance_entries(
                amounts=amounts,
                entries=self._validate_list_response(
                    self._api_query(spot_endpoint),
                    spot_endpoint,
                ),
                amount_keys=('available', 'frozen', 'locked'),
            )
            for product_type in BITGET_PRODUCT_TYPES:
                futures_endpoint: BitgetEndpoint = '/api/v2/mix/account/accounts'
                try:
                    futures_accounts = self._validate_list_response(
                        self._api_query(
                            futures_endpoint,
                            {'productType': product_type},
                        ),
                        futures_endpoint,
                    )
                except RemoteError as e:
                    if not _is_futures_access_rejection(e):
                        raise
                    log.warning(
                        'Skipping Bitget futures balances since the request was rejected',
                        product_type=product_type,
                        error=str(e),
                    )
                    continue
                for account in futures_accounts:
                    if account.get('assetMode') == 'union':
                        self._add_balance_entries(
                            amounts=amounts,
                            entries=self._validate_list_response(
                                account.get('assetList'),
                                futures_endpoint,
                                none_is_empty=True,
                            ),
                            amount_keys=('balance',),
                        )
                    else:
                        self._add_balance_entries(
                            amounts=amounts,
                            entries=[{'coin': account.get('marginCoin'), 'equity': account.get('accountEquity', '0')}],  # noqa: E501
                            amount_keys=('equity',),
                        )
        except RemoteError as e:
            msg = f'Bitget balance query failed due to {e!s}'
            log.error(msg)
            return ExchangeQueryBalances(None, msg, e.cause)

        return ExchangeQueryBalances(dict(self.balances_from_amounts(amounts)), '')

    def _paginated_query(
            self,
            endpoint: BitgetEndpoint,
            options: dict[str, Any],
            id_key: str,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        query_options = {**options, 'limit': BITGET_MAX_RESULTS}
        while True:
            page = self._api_query(endpoint, query_options)
            if isinstance(page, dict):
                entries = self._validate_list_response(
                    page.get('list'),
                    endpoint,
                    none_is_empty=True,
                )
                next_id = page.get('endId')
            elif isinstance(page, list) or page is None:
                entries = self._validate_list_response(page, endpoint, none_is_empty=True)
                next_id = entries[-1].get(id_key) if len(entries) != 0 else None
            else:
                raise RemoteError(
                    f'Bitget request at {endpoint} returned unexpected data {page}',
                    cause=FailureCause.BAD_DATA,
                )
            results.extend(entries)
            if (
                    len(entries) < BITGET_MAX_RESULTS or
                    next_id is None or
                    next_id == query_options.get('idLessThan')
            ):
                break
            query_options['idLessThan'] = next_id
        return results

    def _query_traded_symbols(
            self,
            symbols: dict[str, BitgetSymbol],
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> list[str]:
        """Return the spot symbols the account may have traded between the given timestamps.

        Bitget's classic fills endpoint requires a symbol, and querying every listed pair
        would cost hundreds of requests per sync. The trade entries of the account bills
        name every coin whose balance a fill changed, so only pairs of those coins can
        have fills in the range.
        """
        traded_coins = {
            entry['coin'] for entry in self._paginated_query(
                '/api/v2/spot/account/bills',
                {
                    'groupType': 'transaction',
                    'startTime': ts_sec_to_ms(start_ts),
                    'endTime': ts_sec_to_ms(end_ts),
                },
                'billId',
            ) if 'coin' in entry
        }
        return [
            symbol for symbol, info in symbols.items()
            if info.base_coin in traded_coins and info.quote_coin in traded_coins
        ]

    def _deserialize_spot_trade(
            self,
            entry: dict[str, Any],
            symbol_info: BitgetSymbol,
    ) -> list[SwapEvent]:
        """May raise DeserializationError, KeyError, UnknownAsset, UnsupportedAsset, ValueError."""
        spend, receive = get_swap_spend_receive(
            is_buy=deserialize_trade_type_is_buy(entry['side']),
            base_asset=asset_from_bitget(symbol_info.base_coin),
            quote_asset=asset_from_bitget(symbol_info.quote_coin),
            amount=deserialize_fval(entry['size']),
            rate=deserialize_price(entry['priceAvg']),
        )
        fee_data = entry.get('feeDetail') or {}
        fee_amount = abs(deserialize_fval(fee_data.get('totalFee', '0')))
        return create_swap_events(
            timestamp=TimestampMS(int(entry['cTime'])),
            location=self.location,
            location_label=self.name,
            spend=spend,
            receive=receive,
            fee=AssetAmount(
                asset=asset_from_bitget(fee_data['feeCoin']),
                amount=fee_amount,
            ) if fee_amount != ZERO else None,
            group_identifier=create_group_identifier_from_unique_id(
                location=self.location,
                unique_id=entry['tradeId'],
            ),
        )

    def _query_spot_trades(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue | None,
    ) -> list[SwapEvent]:
        symbols = self._query_symbols()
        events: list[SwapEvent] = []
        for window_start, window_end in self._history_windows(
                Timestamp(max(start_ts, ts_now() - BITGET_MAX_HISTORY_WINDOW)), end_ts,
        ):
            page_events: list[SwapEvent] = []
            for symbol in self._query_traded_symbols(symbols, window_start, window_end):
                for entry in self._paginated_query(
                        '/api/v2/spot/trade/fills',
                        {
                            'symbol': symbol,
                            'startTime': ts_sec_to_ms(window_start),
                            'endTime': ts_sec_to_ms(window_end),
                        },
                        'tradeId',
                ):
                    try:
                        page_events.extend(self._deserialize_spot_trade(entry, symbols[symbol]))
                    except UnknownAsset as e:
                        self.send_unknown_asset_message(e.identifier, 'trade')
                    except (
                        DeserializationError,
                        KeyError,
                        TypeError,
                        UnsupportedAsset,
                        ValueError,
                    ) as e:
                        log.error('Failed to deserialize Bitget trade %s due to %s', entry, e)
            if event_queue is None:
                events.extend(page_events)
            else:
                event_queue.flush(page_events)
        return events

    @staticmethod
    def _history_windows(
            start_ts: Timestamp,
            end_ts: Timestamp,
            window_size: int = BITGET_MAX_HISTORY_WINDOW,
    ) -> list[tuple[Timestamp, Timestamp]]:
        windows = []
        window_start = Timestamp(max(start_ts, BITGET_LAUNCH_TS))
        while window_start < end_ts:
            window_end = Timestamp(min(window_start + window_size, end_ts))
            windows.append((window_start, window_end))
            window_start = window_end
        return windows

    def _query_movements(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_type: HistoryEventType,
    ) -> list[AssetMovement]:
        is_deposit = event_type == HistoryEventType.DEPOSIT
        endpoint: BitgetEndpoint = (
            '/api/v2/spot/wallet/deposit-records' if is_deposit else
            '/api/v2/spot/wallet/withdrawal-records'
        )
        events = []
        for window_start, window_end in self._history_windows(start_ts, end_ts):
            for entry in self._paginated_query(
                    endpoint,
                    {
                        'startTime': ts_sec_to_ms(window_start),
                        'endTime': ts_sec_to_ms(window_end),
                    },
                    'orderId',
            ):
                if entry.get('status') != 'success':
                    continue
                try:
                    asset = asset_from_bitget(entry['coin'])
                    fee_amount = ZERO if is_deposit else abs(
                        deserialize_fval(entry.get('fee', '0')),
                    )
                    events.extend(create_asset_movement_with_fee(
                        timestamp=TimestampMS(int(entry['uTime'])),
                        location=self.location,
                        location_label=self.name,
                        event_subtype=(
                            HistoryEventSubType.RECEIVE if is_deposit else
                            HistoryEventSubType.SPEND
                        ),
                        asset=asset,
                        amount=deserialize_fval(entry['size']) - fee_amount,
                        fee=None if is_deposit else AssetAmount(
                            asset=asset,
                            amount=fee_amount,
                        ),
                        unique_id=entry['orderId'],
                        extra_data=maybe_set_transaction_extra_data(
                            address=entry.get('toAddress'),
                            transaction_id=entry.get('tradeId'),
                        ),
                    ))
                except UnknownAsset as e:
                    self.send_unknown_asset_message(e.identifier, 'asset movement')
                except (
                    DeserializationError,
                    KeyError,
                    TypeError,
                    UnsupportedAsset,
                    ValueError,
                ) as e:
                    log.error('Failed to deserialize Bitget movement %s due to %s', entry, e)
        return events

    def query_online_history_events(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            force_refresh: bool = False,
            event_queue: HistoryEventQueue | None = None,
    ) -> tuple[Sequence[HistoryBaseEntry], Timestamp]:
        events: list[AssetMovement | SwapEvent] = []
        for event_type in (HistoryEventType.DEPOSIT, HistoryEventType.WITHDRAWAL):
            source_events = self._query_movements(start_ts, end_ts, event_type)
            if event_queue is None:
                events.extend(source_events)
            else:
                event_queue.flush(source_events)
        events.extend(self._query_spot_trades(start_ts, end_ts, event_queue))
        return events, end_ts

    def query_online_history_events_into_queue(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue,
    ) -> Timestamp:
        self.query_online_history_events(start_ts, end_ts, event_queue=event_queue)
        return end_ts

    def query_history_events(self) -> None:
        super().query_history_events()
        # Positions have an independent sync range, including for pre-migration users.
        location_string = connection_range_name(self.connection_identifier, 'margins')
        with self.db.conn.read_ctx() as cursor:
            ranges = DBQueryRanges(self.db).get_location_query_ranges(
                cursor=cursor,
                location_string=location_string,
                start_ts=Timestamp(0),
                end_ts=ts_now(),
            )

        for start_ts, end_ts in ranges:
            queue = HistoryEventQueue(self.db, location_string, start_ts)
            # The saved range is in seconds, while Bitget closes positions in milliseconds.
            self._query_margin_events(
                Timestamp(max(0, start_ts - 1)), end_ts, queue, save_progress=True,
            )

    def requery_online_history_events_into_queue(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue,
    ) -> Timestamp:
        self.query_online_history_events_into_queue(start_ts, end_ts, event_queue)
        self._query_margin_events(start_ts, end_ts, event_queue, save_progress=False)
        return end_ts

    def _query_margin_events(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            queue: HistoryEventQueue,
            save_progress: bool,
    ) -> None:
        positions = self.query_online_margin_history(start_ts, end_ts)
        with self.db.conn.read_ctx() as cursor:
            for position in positions:
                # Legacy rows have no account id. Reuse an unclaimed group on the first
                # matching sync, keeping independent connections distinct thereafter.
                group = margin_group_identifier(position)
                row = cursor.execute(
                    'SELECT location_label FROM history_events WHERE group_identifier=?',
                    (group,),
                ).fetchone()
                if row is None or row[0] not in (None, self.name):
                    group = MARGIN_GROUP_PREFIX + create_group_identifier_from_unique_id(
                        self.location, f'{self.connection_identifier}:{position.identifier}',
                    )
                queue.events.extend(margin_events(position, self.name, group))

        queue.flush(queried_until_ts=end_ts if save_progress else None, update_existing=True)

    def query_online_margin_history(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> list[MarginPosition]:
        positions: list[MarginPosition] = []
        now = ts_now()
        effective_end_ts = Timestamp(min(end_ts, now))
        earliest_ts = Timestamp(max(start_ts, now - BITGET_MAX_HISTORY_WINDOW))
        if earliest_ts >= effective_end_ts:
            return positions

        for product_type in BITGET_PRODUCT_TYPES:
            try:
                entries = self._paginated_query(
                    '/api/v2/mix/position/history-position',
                    {
                        'productType': product_type,
                        'startTime': ts_sec_to_ms(earliest_ts),
                        'endTime': ts_sec_to_ms(effective_end_ts),
                    },
                    'positionId',
                )
            except RemoteError as e:
                if not _is_futures_access_rejection(e):
                    raise
                log.warning(
                    'Skipping Bitget futures position history since the request was rejected',
                    product_type=product_type,
                    error=str(e),
                )
                continue
            for entry in entries:
                try:
                    fee = abs(deserialize_fval(entry.get('openFee', '0'))) + abs(
                        deserialize_fval(entry.get('closeFee', '0')),
                    )
                    positions.append(MarginPosition(
                        location=self.location,
                        open_time=ts_ms_to_sec(TimestampMS(int(entry['ctime']))),
                        close_time=ts_ms_to_sec(close_ms := TimestampMS(int(entry['utime']))),
                        close_time_ms=close_ms,
                        profit_loss=deserialize_fval(entry['pnl']) + deserialize_fval(
                            entry.get('totalFunding', '0'),
                        ),
                        pl_currency=(asset := asset_from_bitget(entry['marginCoin'])),
                        fee=fee,
                        fee_currency=asset,
                        link=entry['positionId'],
                        notes=(
                            f'{entry.get("holdSide", "").capitalize()} {entry["symbol"]} '
                            f'{entry.get("marginMode", "")} futures position'
                        ),
                    ))
                except UnknownAsset as e:
                    self.send_unknown_asset_message(e.identifier, 'margin position')
                except (
                    DeserializationError,
                    KeyError,
                    TypeError,
                    UnsupportedAsset,
                    ValueError,
                ) as e:
                    log.error(
                        'Failed to deserialize Bitget margin position %s due to %s', entry, e,
                    )
        return positions
