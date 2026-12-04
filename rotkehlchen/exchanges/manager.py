import logging
import threading
import time
from collections import defaultdict
from contextlib import ExitStack, nullcontext
from importlib import import_module
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.api.websockets.typedefs import HistoryEventsStep
from rotkehlchen.concurrency import CancellationToken, Task, result_of
from rotkehlchen.db.constants import (
    BINANCE_MARKETS_KEY,
    KRAKEN_ACCOUNT_TYPE_KEY,
    KRAKEN_FUTURES_API_KEY_KEY,
    KRAKEN_FUTURES_API_SECRET_KEY,
)
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.exchanges.binance import BINANCE_BASE_URL, BINANCEUS_BASE_URL
from rotkehlchen.exchanges.exchange import (
    ExchangeInterface,
    ExchangeWithExtras,
    ExchangeWithRegion,
    HistoryEventQueue,
)
from rotkehlchen.exchanges.regions import LEGACY_REGION_FIELDS, REGION_KEY
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    ApiKey,
    ApiSecret,
    ExchangeApiCredentials,
    ExchangeAuthCredentials,
    Location,
    Timestamp,
)
from rotkehlchen.utils.mixins.common import function_sig_key

from .constants import EXCHANGES_WITHOUT_API_SECRET, SUPPORTED_EXCHANGES

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.exchanges.kraken import KrakenAccountType
    from rotkehlchen.exchanges.regions import ExchangeRegion
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# How long an edit waits for a running balance or history query of a regional exchange
# before giving up. A history query can run for minutes, far longer than an API request.
REGIONAL_EDIT_LOCK_TIMEOUT: Final = 5
# Leave time to return the result before the frontend's 30-second request timeout.
REGIONAL_EDIT_TIMEOUT: Final = 25
REGIONAL_EDIT_TIMEOUT_MESSAGE: Final = 'Exchange edit timed out. Try again.'


class ExchangeManager:

    def __init__(self, msg_aggregator: MessagesAggregator) -> None:
        self.connected_exchanges: dict[Location, list[ExchangeInterface]] = defaultdict(list)
        self.msg_aggregator = msg_aggregator
        # Serializes compound mutations of connected_exchanges (check-then-append,
        # check-then-rebind) together with their DB persistence: concurrent api
        # requests adding/removing exchanges could otherwise lose each other's
        # update -- resurrecting a deleted exchange, registering a duplicate whose
        # balances get double-counted, or persisting credentials the registry no
        # longer holds. Never held across network calls.
        self.registry_lock = threading.Lock()

    @staticmethod
    def _get_exchange_module_name(location: Location) -> str:
        if location == Location.BINANCEUS:
            return str(Location.BINANCE)

        return str(location)

    def connected_and_syncing_exchanges_num(self) -> int:
        return sum(1 for _ in self.iterate_exchanges())

    def get_exchange(self, name: str, location: Location) -> ExchangeInterface | None:
        """Get the exchange object for an exchange with a given name and location

        Returns None if it can not be found
        """
        exchanges_list = self.connected_exchanges.get(location)
        if exchanges_list is None:
            return None

        for exchange in exchanges_list:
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
                if exchange.location_id() not in excluded:
                    yield exchange

    def edit_exchange(
            self,
            name: str,
            location: Location,
            new_name: str | None,
            api_key: ApiKey | None,
            api_secret: ApiSecret | None,
            passphrase: str | None,
            kraken_account_type: KrakenAccountType | None,
            kraken_futures_api_key: ApiKey | None,
            kraken_futures_api_secret: ApiSecret | None,
            binance_selected_trade_pairs: list[str] | None,
            region: ExchangeRegion | None,
    ) -> tuple[bool, str]:
        """Edits both the exchange object and the database entry

        Returns True if an entry was found and edited and false otherwise
        """
        exchangeobj = self.get_exchange(name=name, location=location)
        if not exchangeobj:
            return False, f'Could not find {location!s} exchange {name} for editing'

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
                            f'{location!s} exchange {name} is being queried. '
                            'Try again once the query finishes'
                        )
                    locks.callback(lock.release)

            if self.get_exchange(name=name, location=location) is not exchangeobj:
                return False, f'Could not find {location!s} exchange {name} for editing'

            credentials = ExchangeAuthCredentials(
                api_key=api_key,
                api_secret=api_secret,
                passphrase=passphrase,
            )
            if isinstance(exchangeobj, ExchangeWithRegion):
                assert deadline is not None
                valid, msg = self._validate_regional_exchange_edit(
                    exchangeobj, credentials, region, deadline,
                )
                if not valid:
                    return False, msg
            else:
                if exchangeobj.edit_exchange_credentials(credentials):
                    valid = False
                    try:
                        valid, msg = exchangeobj.validate_api_key()
                    except (RemoteError, ValueError) as e:
                        msg = str(e)
                    finally:
                        if not valid:
                            exchangeobj.reset_to_db_credentials()
                    if not valid:
                        return False, f'New credentials are invalid. {msg}'

                if isinstance(exchangeobj, ExchangeWithExtras):
                    success, msg = exchangeobj.edit_exchange_extras({
                        KRAKEN_ACCOUNT_TYPE_KEY: kraken_account_type,
                        KRAKEN_FUTURES_API_KEY_KEY: kraken_futures_api_key,
                        KRAKEN_FUTURES_API_SECRET_KEY: kraken_futures_api_secret,
                        BINANCE_MARKETS_KEY: binance_selected_trade_pairs,
                    })
                    if not success:
                        exchangeobj.reset_to_db_credentials()
                        return False, f'Failed to edit exchange extras. {msg}'

            with self.registry_lock:
                if self.get_exchange(name=name, location=location) is not exchangeobj:
                    return False, f'Could not find {location!s} exchange {name} for editing'
                try:
                    with self.database.user_write() as cursor:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise InputError(REGIONAL_EDIT_TIMEOUT_MESSAGE)
                        self.database.edit_exchange(
                            cursor,
                            name=name,
                            location=location,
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
                    return False, f"Couldn't update exchange properties in the DB. {e!s}"

                if isinstance(exchangeobj, ExchangeWithRegion):
                    exchangeobj.edit_exchange_credentials(credentials)
                    exchangeobj.edit_exchange_extras({REGION_KEY: region})
                if new_name is not None:
                    exchangeobj.name = new_name

        return True, ''

    def _validate_regional_exchange_edit(
            self,
            exchange: ExchangeWithRegion,
            credentials: ExchangeAuthCredentials,
            region: ExchangeRegion | None,
            deadline: float,
    ) -> tuple[bool, str]:
        effective_region = exchange.region if region is None else region
        if effective_region == exchange.region and all(value is None for value in credentials):
            return True, ''

        assert isinstance(exchange, ExchangeInterface)
        # A separate connection keeps the live endpoint and credentials intact until commit.
        candidate = self.initialize_exchange(
            module=self._get_exchange_module(exchange.location),
            credentials=ExchangeApiCredentials(
                name=exchange.name,
                location=exchange.location,
                api_key=exchange.api_key if credentials.api_key is None else credentials.api_key,
                api_secret=exchange.secret if credentials.api_secret is None else credentials.api_secret,  # noqa: E501
                passphrase=(
                    getattr(exchange, 'passphrase', None) if credentials.passphrase is None
                    else credentials.passphrase
                ),
            ),
            database=self.database,
            reuse_existing=False,
            region=effective_region,
        )

        def validate() -> tuple[bool, str]:
            try:
                return candidate.validate_api_key()
            except (RemoteError, ValueError) as e:
                return False, str(e)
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
            return False, REGIONAL_EDIT_TIMEOUT_MESSAGE

        valid, msg = result_of(validation)
        return (True, '') if valid else (False, f'New credentials are invalid. {msg}')

    def delete_exchange(self, name: str, location: Location) -> tuple[bool, str]:
        """
        Deletes an exchange with the specified name + location from both connected_exchanges
        and the DB.
        """
        with self.registry_lock:
            if self.get_exchange(name=name, location=location) is None:
                return False, f'{location!s} exchange {name} is not registered'

            exchanges_list = self.connected_exchanges.get(location)
            if exchanges_list is None:
                return False, f'{location!s} exchange {name} is not registered'

            if len(exchanges_list) == 1:  # if is last exchange of this location
                self.connected_exchanges.pop(location)
            else:
                self.connected_exchanges[location] = [x for x in exchanges_list if x.name != name]

            # remove from the db under the same lock: setup_exchange persists under
            # it too, so its DB write cannot interleave with this removal and leave
            # credentials in the DB for an exchange the registry no longer holds
            with self.database.user_write() as write_cursor:
                self.database.remove_exchange(write_cursor=write_cursor, name=name, location=location)  # noqa: E501
                self.database.delete_used_query_range_for_exchange(
                    write_cursor=write_cursor,
                    location=location,
                    exchange_name=name,
                )
        return True, ''

    def delete_all_exchanges(self) -> None:
        """Deletes all exchanges from the manager. Not from the DB"""
        self.connected_exchanges.clear()

    def get_connected_exchanges_info(self) -> list[dict[str, Any]]:
        exchange_info = []
        # snapshot since api threads add/remove exchanges concurrently
        for location, exchanges in list(self.connected_exchanges.items()):
            for exchangeobj in exchanges:
                data = {'location': str(location), 'name': exchangeobj.name}
                if location == Location.KRAKEN:  # ignore type since we know this is kraken here
                    data[KRAKEN_ACCOUNT_TYPE_KEY] = str(exchangeobj.account_type)  # type: ignore
                elif isinstance(exchangeobj, ExchangeWithRegion):
                    data[REGION_KEY] = exchangeobj.region.serialize()
                    if (legacy_field := LEGACY_REGION_FIELDS.get(location)) is not None:
                        data[legacy_field] = data[REGION_KEY]

                exchange_info.append(data)

        return exchange_info

    def _get_exchange_module(self, location: Location) -> ModuleType:
        module_name = self._get_exchange_module_name(location)
        try:
            module = import_module(f'rotkehlchen.exchanges.{module_name}')
        except ModuleNotFoundError:
            # This should never happen
            raise AssertionError(
                f'Tried to initialize unknown exchange {location!s}. Should not happen',
            ) from None

        return module

    def setup_exchange(
            self,
            name: str,
            location: Location,
            api_key: ApiKey,
            api_secret: ApiSecret | None,
            database: DBHandler,
            passphrase: str | None = None,
            kraken_account_type: KrakenAccountType | None = None,
            binance_history_start_ts: Timestamp | None = None,
            **kwargs: Any,
    ) -> tuple[bool, str]:
        """
        Setup a new exchange with an api key, an api secret and register it in
        both connected_exchanges and the DB.

        For some exchanges there is more attributes to add
        """
        if location not in SUPPORTED_EXCHANGES:  # also checked via marshmallow
            return False, f'Attempted to register unsupported exchange {name}'

        if self.get_exchange(name=name, location=location) is not None:
            return False, f'{location!s} exchange {name} is already registered'

        api_credentials = ExchangeApiCredentials(
            name=name,
            location=location,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
        )
        exchange: ExchangeInterface = self.initialize_exchange(
            module=self._get_exchange_module(location),
            credentials=api_credentials,
            database=database,
            **kwargs,
        )
        try:
            result, message = exchange.validate_api_key()
        except Exception as e:  # pylint: disable=broad-except
            result = False
            message = str(e)

        if not result:
            log.error(
                f'Failed to validate API key for {location!s} exchange {name}'
                f' due to {message}',
            )
            return False, message

        with self.registry_lock:
            # re-check under the lock: a concurrent setup of the same exchange may
            # have registered it while this one validated the credentials remotely
            if self.get_exchange(name=name, location=location) is not None:
                return False, f'{location!s} exchange {name} is already registered'
            # persist under the same lock as the registry append: delete_exchange
            # serializes on it too, so a concurrent delete cannot slip between the
            # two and leave orphaned credentials in the DB that would resurrect
            # the exchange on the next login. DB first, so that a failed write
            # registers nothing.
            database.add_exchange(
                name=name,
                location=location,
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
                    location in (Location.BINANCE, Location.BINANCEUS) and
                    isinstance(exchange, ExchangeWithExtras)
            ):
                exchange.reset_to_db_extras()
            self.connected_exchanges[location].append(exchange)
        return True, ''

    def initialize_exchange(
            self,
            module: ModuleType,
            credentials: ExchangeApiCredentials,
            database: DBHandler,
            *,
            reuse_existing: bool = True,
            **kwargs: Any,
    ) -> ExchangeInterface:
        if reuse_existing and (exchange := self.get_exchange(
            name=credentials.name,
            location=credentials.location,
        )) is not None:
            return exchange

        module_name = module.__name__.split('.')[-1]
        exchange_ctor = getattr(module, module_name.capitalize())
        if credentials.passphrase is not None:
            kwargs['passphrase'] = credentials.passphrase
        elif credentials.location == Location.BINANCE:
            kwargs['uri'] = BINANCE_BASE_URL
        elif credentials.location == Location.BINANCEUS:
            kwargs['uri'] = BINANCEUS_BASE_URL

        params = {
            'name': credentials.name,
            'api_key': credentials.api_key,
            'database': database,
            'msg_aggregator': self.msg_aggregator,
            # remove all empty kwargs
            **{k: v for k, v in kwargs.items() if v is not None},
        }
        if credentials.location not in EXCHANGES_WITHOUT_API_SECRET:
            params['secret'] = credentials.api_secret

        return exchange_ctor(**params)

    def initialize_exchanges(
            self,
            exchange_credentials: dict[Location, list[ExchangeApiCredentials]],
            database: DBHandler,
    ) -> None:
        log.debug('Initializing exchanges')
        self.database = database
        # initialize exchanges for which we have keys and are not already initialized
        for location, credentials_list in exchange_credentials.items():
            if location not in SUPPORTED_EXCHANGES:  # in case a no longer supported exchange key is in the DB  # noqa: E501
                continue

            module = self._get_exchange_module(location)
            for credentials in credentials_list:
                extras = database.get_exchange_credentials_extras(
                    name=credentials.name,
                    location=credentials.location,
                )
                exchange_obj = self.initialize_exchange(
                    module=module,
                    credentials=credentials,
                    database=database,
                    **extras,
                )
                with self.registry_lock:
                    self.connected_exchanges[location].append(exchange_obj)
        log.debug('Initialized exchanges')

    def get_user_binance_pairs(self, name: str, location: Location) -> list[str]:
        is_connected = location in self.connected_exchanges
        if is_connected:
            return self.database.get_binance_pairs(name, location)
        return []

    def query_exchange_history_events(self, location: Location, name: str | None) -> None:
        """Queries new history events for the specified exchange.

        May raise:
        - RemoteError if one or more exchange queries fail
        - InputError if the specified exchange's query input is invalid
        """
        with self.database.conn.read_ctx() as cursor:
            excluded = self.database.get_settings(cursor).non_syncing_exchanges
        exchanges_list = []
        if name is not None:
            if (exchange := self.get_exchange(name=name, location=location)) is None:
                log.error(
                    'Failed to query history events for unknown exchange. '
                    f'Location: {location!s}, Name: {name}',
                )
                return
            exchanges_list.append(exchange)
        else:
            if (exchanges := self.connected_exchanges.get(location)) is None:
                log.error(
                    'Unable to query history events with no connected exchanges '
                    f'for location: {location!s}',
                )
                return
            exchanges_list.extend(exchanges)

        errors: list[str] = []
        for exchange in exchanges_list:
            if exchange.location_id() in excluded:
                log.info(
                    'Skipping history events query for disabled syncing exchange. '
                    f'Location: {exchange.location!s}, Name: {exchange.name}',
                )
                continue
            try:
                exchange.query_history_events()
            except (InputError, RemoteError) as e:
                if name is not None and isinstance(e, InputError):
                    raise

                log.error(
                    'Failed to query history events for %s exchange %s due to %s',
                    exchange.location,
                    exchange.name,
                    e,
                )
                errors.append(f'{exchange.name}: {e!s}')

        if len(errors) != 0:
            raise RemoteError(
                f'Failed to query {location!s} history events for {", ".join(errors)}',
            )

    def requery_exchange_history_events(
            self,
            location: Location,
            name: str,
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
        if (exchange := self.get_exchange(name=name, location=location)) is None:
            raise InputError(f'{location!s} exchange {name} is not registered')
        with self.database.conn.read_ctx() as cursor:
            excluded = self.database.get_settings(cursor).non_syncing_exchanges
        if exchange.location_id() in excluded:
            raise InputError(f'Syncing for {location!s} exchange {name} is disabled')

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
                location_string=f'{exchange.location!s}_history_events_{exchange.name}',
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
