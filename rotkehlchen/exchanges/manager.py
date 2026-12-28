import base64
import binascii
import logging
import threading
import time
from collections import defaultdict
from contextlib import ExitStack, nullcontext
from importlib import import_module
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.api.websockets.typedefs import HistoryEventsStep
from rotkehlchen.concurrency import CancellationToken, Task, result_of
from rotkehlchen.connections.types import (
    ConnectionIdentifier,
    ConnectorIdentifier,
    IntegrationConnection,
    connection_range_name,
)
from rotkehlchen.db.constants import (
    BINANCE_MARKETS_KEY,
    KRAKEN_ACCOUNT_TYPE_KEY,
    KRAKEN_FUTURES_API_KEY_KEY,
    KRAKEN_FUTURES_API_SECRET_KEY,
)
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError, cause_of, combined_cause
from rotkehlchen.exchanges.binance import BINANCE_BASE_URL, BINANCEUS_BASE_URL
from rotkehlchen.exchanges.exchange import (
    ApiKeyCheck,
    ExchangeInterface,
    ExchangeWithExtras,
    ExchangeWithRegion,
    HistoryEventQueue,
)
from rotkehlchen.exchanges.regions import LEGACY_REGION_FIELDS, REGION_KEY
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BINANCEUS,
    LOCATION_BIT2ME,
    LOCATION_BITCOINDE,
    LOCATION_BITFINEX,
    LOCATION_BITGET,
    LOCATION_BITPANDA,
    LOCATION_BITSTAMP,
    LOCATION_BITVAVO,
    LOCATION_BYBIT,
    LOCATION_COINBASE,
    LOCATION_COINBASEPRIME,
    LOCATION_COINEX,
    LOCATION_CRYPTOCOM,
    LOCATION_GATE,
    LOCATION_GEMINI,
    LOCATION_HTX,
    LOCATION_ICONOMI,
    LOCATION_INDEPENDENTRESERVE,
    LOCATION_KRAKEN,
    LOCATION_KUCOIN,
    LOCATION_OKX,
    LOCATION_POLONIEX,
    LOCATION_WOO,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    ApiKey,
    ApiSecret,
    ExchangeAuthCredentials,
    Timestamp,
)
from rotkehlchen.utils.mixins.common import function_sig_key

from .constants import EXCHANGES_WITHOUT_API_SECRET, SUPPORTED_EXCHANGES

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.exchanges.kraken import KrakenAccountType
    from rotkehlchen.exchanges.regions import ExchangeRegion
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# The module and class implementing every exchange connector
EXCHANGE_CONNECTOR_CLASSES: Final[dict[str, tuple[str, str]]] = {
    LOCATION_BINANCE: ('rotkehlchen.exchanges.binance', 'Binance'),
    LOCATION_BINANCEUS: ('rotkehlchen.exchanges.binance', 'Binance'),
    LOCATION_BIT2ME: ('rotkehlchen.exchanges.bit2me', 'Bit2me'),
    LOCATION_BITGET: ('rotkehlchen.exchanges.bitget', 'Bitget'),
    LOCATION_BITCOINDE: ('rotkehlchen.exchanges.bitcoinde', 'Bitcoinde'),
    LOCATION_BITFINEX: ('rotkehlchen.exchanges.bitfinex', 'Bitfinex'),
    LOCATION_BITPANDA: ('rotkehlchen.exchanges.bitpanda', 'Bitpanda'),
    LOCATION_BITSTAMP: ('rotkehlchen.exchanges.bitstamp', 'Bitstamp'),
    LOCATION_BITVAVO: ('rotkehlchen.exchanges.bitvavo', 'Bitvavo'),
    LOCATION_BYBIT: ('rotkehlchen.exchanges.bybit', 'Bybit'),
    LOCATION_COINBASE: ('rotkehlchen.exchanges.coinbase', 'Coinbase'),
    LOCATION_COINBASEPRIME: ('rotkehlchen.exchanges.coinbaseprime', 'Coinbaseprime'),
    LOCATION_COINEX: ('rotkehlchen.exchanges.coinex', 'Coinex'),
    LOCATION_CRYPTOCOM: ('rotkehlchen.exchanges.cryptocom', 'Cryptocom'),
    LOCATION_GATE: ('rotkehlchen.exchanges.gate', 'Gate'),
    LOCATION_GEMINI: ('rotkehlchen.exchanges.gemini', 'Gemini'),
    LOCATION_HTX: ('rotkehlchen.exchanges.htx', 'Htx'),
    LOCATION_ICONOMI: ('rotkehlchen.exchanges.iconomi', 'Iconomi'),
    LOCATION_INDEPENDENTRESERVE: ('rotkehlchen.exchanges.independentreserve', 'Independentreserve'),  # noqa: E501
    LOCATION_KRAKEN: ('rotkehlchen.exchanges.kraken', 'Kraken'),
    LOCATION_KUCOIN: ('rotkehlchen.exchanges.kucoin', 'Kucoin'),
    LOCATION_OKX: ('rotkehlchen.exchanges.okx', 'Okx'),
    LOCATION_POLONIEX: ('rotkehlchen.exchanges.poloniex', 'Poloniex'),
    LOCATION_WOO: ('rotkehlchen.exchanges.woo', 'Woo'),
}

# How long an edit waits for a running balance or history query of a regional exchange
# before giving up. A history query can run for minutes, far longer than an API request.
REGIONAL_EDIT_LOCK_TIMEOUT: Final = 5
# Leave time to return the result before the frontend's 30-second request timeout.
REGIONAL_EDIT_TIMEOUT: Final = 25
REGIONAL_EDIT_TIMEOUT_MESSAGE: Final = 'Exchange edit timed out. Try again.'


def exchange_connector_class(connector: str) -> type[ExchangeInterface]:
    """May raise KeyError for a connector that is not a supported exchange"""
    module_name, class_name = EXCHANGE_CONNECTOR_CLASSES[connector]
    return getattr(import_module(module_name), class_name)


def _validate_kraken_secrets(
        connector: str,
        secret: ApiSecret | None,
        futures_secret: ApiSecret | None,
) -> str | None:
    """Check both secrets before constructing Kraken or changing a live connection."""
    if connector != LOCATION_KRAKEN:
        return None

    for name, value in (('Kraken', secret), ('Kraken Futures', futures_secret)):
        if value is None:
            continue
        if not value:
            return f'The {name} API secret cannot be empty.'
        try:
            base64.b64decode(value, validate=True)
        except binascii.Error:
            return f'Invalid base64 encoding for the {name} API secret.'

    return None


def _checked_api_key(exchange: ExchangeInterface) -> ApiKeyCheck:
    """Validate an exchange's credentials, reporting anything it raises as a failed check"""
    try:
        return exchange.validate_api_key()
    except Exception as e:  # pylint: disable=broad-except
        return ApiKeyCheck(False, str(e), cause_of(e, FailureCause.INTERNAL))


class ExchangeManager:

    def __init__(self, msg_aggregator: MessagesAggregator) -> None:
        # the connected exchanges of every connector
        self.connected_exchanges: dict[str, list[ExchangeInterface]] = defaultdict(list)
        self.msg_aggregator = msg_aggregator
        # Serializes compound mutations of connected_exchanges (check-then-append,
        # check-then-rebind) together with their DB persistence: concurrent api
        # requests adding/removing exchanges could otherwise lose each other's
        # update -- resurrecting a deleted exchange, registering a duplicate whose
        # balances get double-counted, or persisting credentials the registry no
        # longer holds. Never held across network calls.
        self.registry_lock = threading.Lock()

    def connected_and_syncing_exchanges_num(self) -> int:
        return sum(1 for _ in self.iterate_exchanges())

    def get_exchange(self, identifier: str) -> ExchangeInterface | None:
        """Get the exchange object of a connection. Returns None if it is not connected."""
        for exchanges in list(self.connected_exchanges.values()):
            for exchange in exchanges:
                if exchange.connection_identifier == identifier:
                    return exchange

        return None

    def get_exchange_by_name(self, connector: str, name: str) -> ExchangeInterface | None:
        for exchange in self.connected_exchanges.get(connector, ()):
            if exchange.name == name:
                return exchange

        return None

    def iterate_exchanges(self) -> Iterator[ExchangeInterface]:
        """Iterate all connected and syncing exchanges"""
        # non_syncing_exchanges is a cached setting kept in sync on every write, so read it
        # from the in-memory cache instead of doing a full settings DB read on every call.
        excluded = CachedSettings().get_settings().non_syncing_exchanges
        # iterate a snapshot: api threads add/remove exchanges concurrently and a dict
        # mutated mid-iteration would raise RuntimeError, killing the scheduler
        for exchanges in list(self.connected_exchanges.values()):
            for exchange in exchanges:
                # We are not yielding excluded exchanges
                if exchange.connection_identifier not in excluded:
                    yield exchange

    def edit_exchange(
            self,
            identifier: str,
            new_name: str | None,
            api_key: ApiKey | None,
            api_secret: ApiSecret | None,
            passphrase: str | None,
            kraken_account_type: KrakenAccountType | None,
            kraken_futures_api_key: ApiKey | None,
            kraken_futures_api_secret: ApiSecret | None,
            binance_selected_trade_pairs: list[str] | None,
            region: ExchangeRegion | None,
    ) -> tuple[bool, str, FailureCause | None]:
        """Edits both the exchange object and the database entry

        Returns True if an entry was found and edited and false otherwise, with the reason
        and the cause of the failure
        """
        exchangeobj = self.get_exchange(identifier)
        if not exchangeobj:
            return (
                False,
                f'Could not find exchange connection {identifier} for editing',
                FailureCause.NOT_FOUND,
            )
        if (
                new_name is not None and new_name != exchangeobj.name and
                self.get_exchange_by_name(connector=exchangeobj.location, name=new_name) is not None  # noqa: E501
        ):
            return (
                False,
                f'{exchangeobj.location!s} exchange {new_name} is already registered',
                FailureCause.CONFLICT,
            )

        if (error := _validate_kraken_secrets(
            exchangeobj.location, api_secret, kraken_futures_api_secret,
        )) is not None:
            return False, error, FailureCause.INVALID_INPUT

        deadline = None
        # Keep a regional edit from switching endpoints during a balance or history query.
        with ExitStack() as locks:
            if isinstance(exchangeobj, ExchangeWithRegion):
                start = time.monotonic()
                deadline = start + REGIONAL_EDIT_TIMEOUT
                lock_deadline = min(deadline, start + REGIONAL_EDIT_LOCK_TIMEOUT)
                for query in ('query_history_events', 'requery_exchange_history_events', 'query_balances'):  # noqa: E501
                    lock = exchangeobj.get_query_lock(function_sig_key(query, False, False))
                    if not lock.acquire(timeout=max(0, lock_deadline - time.monotonic())):
                        return False, (
                            f'{exchangeobj.location!s} exchange {exchangeobj.name} is being queried. '  # noqa: E501
                            'Try again once the query finishes'
                        ), FailureCause.CONFLICT
                    locks.callback(lock.release)

            if self.get_exchange(identifier) is not exchangeobj:
                return (
                    False,
                    f'Could not find exchange connection {identifier} for editing',
                    FailureCause.NOT_FOUND,
                )

            credentials = ExchangeAuthCredentials(
                api_key=api_key,
                api_secret=api_secret,
                passphrase=passphrase,
            )
            if isinstance(exchangeobj, ExchangeWithRegion):
                assert deadline is not None
                valid, msg, cause = self._validate_regional_exchange_edit(
                    exchangeobj, credentials, region, deadline,
                )
                if not valid:
                    return False, msg, cause
            else:
                if exchangeobj.edit_exchange_credentials(credentials):
                    check = _checked_api_key(exchangeobj)
                    if check.valid is False:
                        exchangeobj.reset_to_db_credentials()
                        return False, f'New credentials are invalid. {check.message}', check.cause

                if isinstance(exchangeobj, ExchangeWithExtras):
                    success, msg = exchangeobj.edit_exchange_extras({
                        KRAKEN_ACCOUNT_TYPE_KEY: kraken_account_type,
                        KRAKEN_FUTURES_API_KEY_KEY: kraken_futures_api_key,
                        KRAKEN_FUTURES_API_SECRET_KEY: kraken_futures_api_secret,
                        BINANCE_MARKETS_KEY: binance_selected_trade_pairs,
                    })
                    if not success:
                        exchangeobj.reset_to_db_credentials()
                        return False, f'Failed to edit exchange extras. {msg}', FailureCause.INVALID_INPUT  # noqa: E501

            with self.registry_lock:
                if self.get_exchange(identifier) is not exchangeobj:
                    return (
                        False,
                        f'Could not find exchange connection {identifier} for editing',
                        FailureCause.NOT_FOUND,
                    )
                try:
                    with self.database.user_write() as cursor:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise InputError(REGIONAL_EDIT_TIMEOUT_MESSAGE)
                        self.database.edit_exchange(
                            cursor,
                            identifier=exchangeobj.connection_identifier,
                            new_name=new_name,
                            api_key=api_key,
                            api_secret=api_secret,
                            passphrase=passphrase,
                            kraken_account_type=kraken_account_type,
                            kraken_futures_api_key=kraken_futures_api_key,
                            kraken_futures_api_secret=kraken_futures_api_secret,
                            binance_selected_trade_pairs=binance_selected_trade_pairs,
                            region=region,
                        )
                        if deadline is not None and time.monotonic() >= deadline:
                            raise InputError(REGIONAL_EDIT_TIMEOUT_MESSAGE)
                except InputError as e:
                    if not isinstance(exchangeobj, ExchangeWithRegion):
                        exchangeobj.reset_to_db_credentials()
                        if isinstance(exchangeobj, ExchangeWithExtras):
                            exchangeobj.reset_to_db_extras()
                    return False, f"Couldn't update exchange properties in the DB. {e!s}", FailureCause.CONFLICT  # noqa: E501

                if isinstance(exchangeobj, ExchangeWithRegion):
                    exchangeobj.edit_exchange_credentials(credentials)
                    exchangeobj.edit_exchange_extras({REGION_KEY: region})
                if new_name is not None:
                    exchangeobj.name = new_name

        return True, '', None

    def _validate_regional_exchange_edit(
            self,
            exchange: ExchangeWithRegion,
            credentials: ExchangeAuthCredentials,
            region: ExchangeRegion | None,
            deadline: float,
    ) -> tuple[bool, str, FailureCause | None]:
        effective_region = exchange.region if region is None else region
        if effective_region == exchange.region and all(value is None for value in credentials):
            return True, '', None

        assert isinstance(exchange, ExchangeInterface)
        # A separate connection keeps the live endpoint and credentials intact until commit.
        candidate = self.initialize_exchange(
            connector=exchange.location,
            name=exchange.name,
            api_key=exchange.api_key if credentials.api_key is None else credentials.api_key,
            api_secret=exchange.secret if credentials.api_secret is None else credentials.api_secret,  # noqa: E501
            passphrase=(
                getattr(exchange, 'passphrase', None) if credentials.passphrase is None
                else credentials.passphrase
            ),
            database=self.database,
            region=effective_region,
        )

        def validate() -> ApiKeyCheck:
            try:
                return _checked_api_key(candidate)
            finally:
                candidate.session.close()

        # Only the caller can persist the edit. A request still blocked in network I/O
        # after the deadline can finish on the candidate without touching the live exchange.
        validation = Task(
            name='validate_regional_exchange_edit',
            target=validate,
            token=CancellationToken(),
        ).start()
        validation.join(timeout=max(0, deadline - time.monotonic()))
        if not validation.dead or time.monotonic() >= deadline:
            validation.request_cancellation(REGIONAL_EDIT_TIMEOUT_MESSAGE)
            return False, REGIONAL_EDIT_TIMEOUT_MESSAGE, FailureCause.CONFLICT

        check = result_of(validation)
        return (True, '', None) if check.valid else (False, f'New credentials are invalid. {check.message}', check.cause)  # noqa: E501

    def delete_exchange(self, identifier: str) -> tuple[bool, str]:
        """Deletes an exchange connection from both connected_exchanges and the DB"""
        with self.registry_lock:
            if (exchange := self.get_exchange(identifier)) is None:
                return False, f'Exchange connection {identifier} is not registered'

            connector = exchange.location
            if len(remaining := [x for x in self.connected_exchanges[connector] if x is not exchange]) == 0:  # noqa: E501
                self.connected_exchanges.pop(connector)
            else:
                self.connected_exchanges[connector] = remaining

            # remove from the db under the same lock: setup_exchange persists under
            # it too, so its DB write cannot interleave with this removal and leave
            # credentials in the DB for an exchange the registry no longer holds
            with self.database.user_write() as write_cursor:
                self.database.remove_exchange(write_cursor=write_cursor, identifier=exchange.connection_identifier)  # noqa: E501
        return True, ''

    def delete_all_exchanges(self) -> None:
        """Deletes all exchanges from the manager. Not from the DB"""
        self.connected_exchanges.clear()

    def get_connected_exchanges_info(self) -> list[dict[str, Any]]:
        exchange_info = []
        # snapshot since api threads add/remove exchanges concurrently
        for connector, exchanges in list(self.connected_exchanges.items()):
            for exchangeobj in exchanges:
                data = {
                    'identifier': exchangeobj.connection_identifier,
                    'name': exchangeobj.name,
                    'connector': str(connector),
                    'location': str(exchangeobj.data_location),
                }
                if connector == LOCATION_KRAKEN:  # ignore type since we know this is kraken here
                    data[KRAKEN_ACCOUNT_TYPE_KEY] = str(exchangeobj.account_type)  # type: ignore
                elif isinstance(exchangeobj, ExchangeWithRegion):
                    data[REGION_KEY] = exchangeobj.region.serialize()
                    if (legacy_field := LEGACY_REGION_FIELDS.get(connector)) is not None:
                        data[legacy_field] = data[REGION_KEY]

                exchange_info.append(data)

        return exchange_info

    def setup_exchange(
            self,
            name: str,
            connector: str,
            api_key: ApiKey,
            api_secret: ApiSecret | None,
            database: DBHandler,
            passphrase: str | None = None,
            kraken_account_type: KrakenAccountType | None = None,
            binance_history_start_ts: Timestamp | None = None,
            **kwargs: Any,
    ) -> tuple[ConnectionIdentifier | None, str, FailureCause | None]:
        """
        Setup a new exchange connection with an api key, an api secret and register it in
        both connected_exchanges and the DB. Returns the identifier of the new connection,
        or None with the reason and the cause of the failure.

        For some exchanges there is more attributes to add
        """
        if connector not in SUPPORTED_EXCHANGES:  # also checked via marshmallow
            return None, f'Attempted to register unsupported exchange {name}', FailureCause.UNSUPPORTED  # noqa: E501

        if self.get_exchange_by_name(connector=connector, name=name) is not None:
            return None, f'{connector!s} exchange {name} is already registered', FailureCause.CONFLICT  # noqa: E501

        if (error := _validate_kraken_secrets(
            connector, api_secret, kwargs.get(KRAKEN_FUTURES_API_SECRET_KEY),
        )) is not None:
            return None, error, FailureCause.INVALID_INPUT

        exchange: ExchangeInterface = self.initialize_exchange(
            connector=connector,
            name=name,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
            database=database,
            **kwargs,
        )
        check = _checked_api_key(exchange)
        if not check.valid:
            log.error(
                'Failed to validate API key for %s exchange %s due to %s',
                connector, name, check.message,
            )
            return None, check.message, check.cause

        with self.registry_lock:
            # re-check under the lock: a concurrent setup of the same exchange may
            # have registered it while this one validated the credentials remotely
            if self.get_exchange_by_name(connector=connector, name=name) is not None:
                return None, f'{connector!s} exchange {name} is already registered', FailureCause.CONFLICT  # noqa: E501
            # persist under the same lock as the registry append: delete_exchange
            # serializes on it too, so a concurrent delete cannot slip between the
            # two and leave orphaned credentials in the DB that would resurrect
            # the exchange on the next login. DB first, so that a failed write
            # registers nothing.
            exchange.connection_identifier = database.add_exchange(
                name=name,
                connector=ConnectorIdentifier(connector),
                api_key=api_key,
                api_secret=api_secret,
                passphrase=passphrase,
                kraken_account_type=kraken_account_type,
                kraken_futures_api_key=kwargs.get('kraken_futures_api_key'),
                kraken_futures_api_secret=kwargs.get('kraken_futures_api_secret'),
                binance_selected_trade_pairs=kwargs.get('binance_selected_trade_pairs'),
                binance_history_start_ts=binance_history_start_ts,
                region=kwargs.get(REGION_KEY),
            )
            if (
                    connector in (LOCATION_BINANCE, LOCATION_BINANCEUS) and
                    isinstance(exchange, ExchangeWithExtras)
            ):
                exchange.reset_to_db_extras()
            self.connected_exchanges[connector].append(exchange)
        return exchange.connection_identifier, '', None

    def initialize_exchange(
            self,
            connector: str,
            name: str,
            api_key: ApiKey,
            api_secret: ApiSecret | None,
            passphrase: str | None,
            database: DBHandler,
            **kwargs: Any,
    ) -> ExchangeInterface:
        """Create the exchange object of a connection. It gets the connection's identifier
        only once the connection is saved."""
        if passphrase is not None:
            kwargs['passphrase'] = passphrase
        elif connector == LOCATION_BINANCE:
            kwargs['uri'] = BINANCE_BASE_URL
        elif connector == LOCATION_BINANCEUS:
            kwargs['uri'] = BINANCEUS_BASE_URL

        params = {
            'name': name,
            'api_key': api_key,
            'database': database,
            'msg_aggregator': self.msg_aggregator,
            # remove all empty kwargs
            **{k: v for k, v in kwargs.items() if v is not None},
        }
        if connector not in EXCHANGES_WITHOUT_API_SECRET:
            params['secret'] = api_secret

        return exchange_connector_class(connector)(**params)

    def initialize_exchanges(
            self,
            connections: list[IntegrationConnection],
            database: DBHandler,
    ) -> None:
        log.debug('Initializing exchanges')
        self.database = database
        for connection in connections:
            if connection.connector not in SUPPORTED_EXCHANGES:  # banks or a no longer supported exchange  # noqa: E501
                continue
            if self.get_exchange(connection.identifier) is not None:
                continue  # already initialized

            exchange_obj = self.initialize_exchange(
                connector=connection.connector,
                name=connection.name,
                api_key=connection.api_key,
                api_secret=connection.api_secret,
                passphrase=connection.passphrase,
                database=database,
                **database.get_exchange_credentials_extras(connection.identifier),
            )
            exchange_obj.connection_identifier = connection.identifier
            with self.registry_lock:
                self.connected_exchanges[connection.connector].append(exchange_obj)
        log.debug('Initialized exchanges')

    def get_user_binance_pairs(self, identifier: str) -> list[str]:
        if (exchange := self.get_exchange(identifier)) is not None:
            return self.database.get_binance_pairs(exchange.connection_identifier)
        return []

    def query_exchange_history_events(
            self,
            location: str | None,
            identifier: str | None,
    ) -> None:
        """Queries new history events of one exchange connection, or of every connection of
        the given exchange.

        May raise:
        - RemoteError if one or more exchange queries fail
        - InputError if the specified exchange's query input is invalid
        """
        with self.database.conn.read_ctx() as cursor:
            excluded = self.database.get_settings(cursor).non_syncing_exchanges
        exchanges_list = []
        if identifier is not None:
            if (exchange := self.get_exchange(identifier)) is None:
                log.error(
                    'Failed to query history events for unknown exchange connection %s',
                    identifier,
                )
                return
            exchanges_list.append(exchange)
        else:
            assert location is not None, 'the API asks for a connection or a location'
            if (exchanges := self.connected_exchanges.get(location)) is None:
                log.error(
                    'Unable to query history events with no connected exchanges '
                    f'for location: {location!s}',
                )
                return
            exchanges_list.extend(exchanges)

        errors: list[str] = []
        causes: set[FailureCause] = set()
        for exchange in exchanges_list:
            if exchange.connection_identifier in excluded:
                log.info(
                    'Skipping history events query for disabled syncing exchange. '
                    f'Location: {exchange.location!s}, Name: {exchange.name}',
                )
                continue
            try:
                exchange.query_history_events()
            except (InputError, RemoteError) as e:
                if identifier is not None and isinstance(e, InputError):
                    raise

                log.error(
                    'Failed to query history events for %s exchange %s due to %s',
                    exchange.location,
                    exchange.name,
                    e,
                )
                errors.append(f'{exchange.name}: {e!s}')
                causes.add(cause_of(e, FailureCause.INVALID_INPUT))

        if len(errors) != 0:
            raise RemoteError(
                f'Failed to query {location!s} history events for {", ".join(errors)}',
                cause=combined_cause(causes),
            )

    def requery_exchange_history_events(
            self,
            identifier: str,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> tuple[int, int, int, Timestamp]:
        """Query an exchange instance for certain range of time measured in seconds

        May raise:
            - InputError: if the exchange instance can't be found.
            - RemoteError: if the exchange's remote query fails.
            - DeserializationError
            - IntegrityError
        """
        if (exchange := self.get_exchange(identifier)) is None:
            raise InputError(f'Exchange connection {identifier} is not registered')
        with self.database.conn.read_ctx() as cursor:
            excluded = self.database.get_settings(cursor).non_syncing_exchanges
        if exchange.connection_identifier in excluded:
            raise InputError(f'Syncing for {exchange.location!s} exchange {exchange.name} is disabled')  # noqa: E501

        with (
            exchange.get_query_lock(function_sig_key('requery_exchange_history_events', False, False))  # noqa: E501
            if isinstance(exchange, ExchangeWithRegion) else nullcontext()
        ):
            exchange.send_history_events_status_msg(
                step=HistoryEventsStep.QUERYING_EVENTS_STARTED,
            )
            exchange.send_history_events_status_msg(
                step=HistoryEventsStep.QUERYING_EVENTS_STATUS_UPDATE,
                period=[start_ts, end_ts],
            )
            event_queue = HistoryEventQueue(
                database=self.database,
                location_string=connection_range_name(exchange.connection_identifier, 'history_events'),  # noqa: E501
                query_start_ts=start_ts,
            )
            try:
                actual_end_ts = exchange.requery_online_history_events_into_queue(
                    start_ts=start_ts,
                    end_ts=end_ts,
                    event_queue=event_queue,
                )
            finally:
                try:
                    event_queue.flush()
                finally:
                    exchange.send_history_events_status_msg(
                        step=HistoryEventsStep.QUERYING_EVENTS_FINISHED,
                    )

            if (total_events := event_queue.queried_events) == 0:
                return 0, 0, 0, actual_end_ts

            skipped_events = total_events - event_queue.saved_events
            return total_events, event_queue.saved_events, skipped_events, actual_end_ts
