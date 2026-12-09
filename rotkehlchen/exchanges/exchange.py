import logging
from abc import abstractmethod
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.client import RemoteDisconnected
from threading import Event, RLock, Semaphore
from typing import TYPE_CHECKING, Any, NamedTuple

import requests

from rotkehlchen.accounting.structures.balance import Balance
from rotkehlchen.api.websockets.typedefs import (
    HistoryEventsQueryType,
    HistoryEventsStep,
    WSMessageType,
)
from rotkehlchen.connections.types import (
    ConnectionIdentifier,
    connection_range_name,
    new_connection_identifier,
)
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.db.connections import DBConnections
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.ranges import DBQueryRanges
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.exchanges.regions import REGION_KEY, ExchangeRegion
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    ApiKey,
    ApiSecret,
    ExchangeAuthCredentials,
    T_ApiKey,
    T_ApiSecret,
    Timestamp,
)
from rotkehlchen.utils.misc import set_user_agent, ts_now
from rotkehlchen.utils.mixins.cacheable import CacheableMixIn
from rotkehlchen.utils.mixins.lockable import LockableQueryMixIn, protect_with_lock
from rotkehlchen.utils.network import create_session

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import AssetWithOracles
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.errors.cause import FailureCause
    from rotkehlchen.exchanges.data_structures import MarginPosition
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.user_messages import MessageClassification, MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class ExchangeQueryBalances(NamedTuple):
    """What a balance query found. On failure balances is None and cause says why."""
    balances: dict[AssetWithOracles, Balance] | None
    message: str
    cause: FailureCause | None = None


class ApiKeyCheck(NamedTuple):
    """Whether the exchange accepted the credentials. If not, cause says why."""
    valid: bool
    message: str = ''
    cause: FailureCause | None = None


ExchangeHistoryFailCallback = Callable[[str], None]
ExchangeHistoryNewStepCallback = Callable[[str], None]
HistoryQueryProgressUpdate = Callable[['DBCursor'], None]


@dataclass
class HistoryEventQueue:
    database: DBHandler
    location_string: str
    query_start_ts: Timestamp
    events: list[HistoryBaseEntry] = field(default_factory=list)
    queried_events: int = 0
    saved_events: int = 0

    def flush(
            self,
            events: Sequence[HistoryBaseEntry] = (),
            cursor_update: HistoryQueryProgressUpdate | None = None,
            queried_until_ts: Timestamp | None = None,
            update_existing: bool = False,
    ) -> None:
        """Atomically persist queued events, cursor progress and a safe range boundary.

        Callers that flush events must not also return the flushed events to the queue owner.
        """
        self.events.extend(events)
        if len(self.events) == 0 and cursor_update is None and queried_until_ts is None:
            return

        events_to_write, self.events = self.events, []
        saved_events = 0
        with self.database.user_write() as write_cursor:
            if len(events_to_write) != 0:
                saved_events = DBHistoryEvents(self.database).add_history_events(
                    write_cursor=write_cursor,
                    history=events_to_write,
                    update_existing=update_existing,
                )
            if cursor_update is not None:
                cursor_update(write_cursor)
            if queried_until_ts is not None and queried_until_ts > self.query_start_ts:
                DBQueryRanges(self.database).update_used_query_range(
                    write_cursor=write_cursor,
                    location_string=self.location_string,
                    queried_ranges=[(self.query_start_ts, queried_until_ts)],
                )

        self.queried_events += len(events_to_write)
        self.saved_events += saved_events
        if queried_until_ts is not None and queried_until_ts > self.query_start_ts:
            self.query_start_ts = queried_until_ts


class RecoveringExchangeSession(requests.Session):
    """Session wrapper that retries once after recoverable keep-alive disconnects."""

    def __init__(self, exchange: ExchangeWithoutApiSecret) -> None:
        super().__init__()
        self.exchange = exchange
        self._recovery_lock = Semaphore()
        self._session_state_lock = RLock()
        self._session_reset_gate = RLock()
        self._session_reset_ready = Event()
        self._session_reset_ready.set()
        self._session_inflight_requests = 0

    def _register_request_start(self) -> None:
        """Mark request start and update reset-readiness state.

        A reset is only safe once there are no other in-flight requests using
        this session. As soon as concurrency appears (`inflight > 1`), clear
        `_session_reset_ready` so the resetter waits before closing session.
        """
        with self._session_state_lock:
            self._session_inflight_requests += 1
            if self._session_inflight_requests > 1:
                self._session_reset_ready.clear()

    def _register_request_end(self) -> None:
        """Mark request end and signal when reset becomes safe again."""
        with self._session_state_lock:
            self._session_inflight_requests -= 1
            if self._session_inflight_requests <= 1:
                self._session_reset_ready.set()

    def _reset_exchange_session(self) -> None:
        """Reset exchange session once no other request uses this session.

        We acquire `_session_reset_gate` to block new request registration,
        wait for `_session_reset_ready` if another request is still in flight,
        and then swap the exchange session.
        """
        with self._session_reset_gate:
            with self._session_state_lock:
                should_wait = self._session_inflight_requests > 1
            if should_wait:
                self._session_reset_ready.wait()

            old_headers = dict(self.exchange.session.headers)
            self.exchange.session.close()
            self.exchange.session = self.exchange._create_session(headers=old_headers)

    @staticmethod
    def _is_recoverable_connection_error(error: requests.RequestException) -> bool:
        """Return whether a connection error comes from `RemoteDisconnected`.

        We only retry `requests.ConnectionError` failures caused by the remote end
        closing a keep-alive socket without sending a response.

        In requests/urllib3 this can appear either directly in `error.args` or
        wrapped one level deeper (for example inside `urllib3.ProtocolError`).
        """
        if not isinstance(error, requests.ConnectionError):
            return False

        for arg in error.args:
            if isinstance(arg, RemoteDisconnected):
                return True
            if isinstance(arg, BaseException) and any(
                isinstance(inner, RemoteDisconnected) for inner in arg.args
            ):
                return True

        return False

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:
        with self._session_reset_gate:
            self._register_request_start()
        try:
            return super().request(*args, **kwargs)
        except requests.RequestException as e:
            if not self._is_recoverable_connection_error(e):
                raise

            # Use the semaphore to ensure only one greenlet performs recovery.
            # If another greenlet is already recovering, wait for it to finish
            # and then retry with the new session.
            if not self._recovery_lock.acquire(blocking=False):
                # Another greenlet is recovering; wait for it to finish
                self._recovery_lock.acquire(blocking=True)
                self._recovery_lock.release()
                # Retry with the session that was reset by the other greenlet
                return self.exchange.session.request(*args, **kwargs)

            try:
                # Retry once with a fresh session after stale keep-alive disconnects.
                # Subsequent failures in this chain bubble up.
                self._reset_exchange_session()
                return self.exchange.session.request(*args, **kwargs)
            finally:
                self._recovery_lock.release()
        finally:
            self._register_request_end()


class ExchangeWithExtras:
    """
    An interface for exchanges that have extra properties that can be edited.
    Note: it should be used only together with ExchangeInterface to have db, name and location.
    """
    db: DBHandler
    name: str
    location: LocationIdentifier
    connection_identifier: ConnectionIdentifier

    @abstractmethod
    def edit_exchange_extras(self, extras: dict) -> tuple[bool, str]:
        """
        Subclasses implement this method to accept extra properties such as kraken account type.
        """

    def reset_to_db_extras(self) -> None:
        """Resets the exchange extras to the ones saved in the DB"""
        extras = self.db.get_exchange_credentials_extras(self.connection_identifier)
        self.edit_exchange_extras(extras)


class ExchangeWithRegion(ExchangeWithExtras):
    """An exchange whose regional entities are served by different API base URLs.

    The region is its only extra property. Its value is the base URL to query.
    """
    region: ExchangeRegion

    def edit_exchange_extras(self, extras: dict) -> tuple[bool, str]:
        if (region := extras.get(REGION_KEY)) is not None:
            self.region = region

        return True, ''


class ExchangeWithoutApiSecret(CacheableMixIn, LockableQueryMixIn):
    """Base class for exchanges that don't necessarily require a secret key."""

    def __init__(
            self,
            name: str,
            location: LocationIdentifier,
            api_key: ApiKey,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
    ):
        assert isinstance(api_key, T_ApiKey), (
            f'api key for {name} should be a string'
        )
        super().__init__()
        self.name = name
        self.location = location
        # The manager replaces this with the identifier of the saved connection. An exchange
        # object that is never saved (a setup being validated, a test) gets its own.
        self.connection_identifier = new_connection_identifier()
        self.db = database
        self.api_key = api_key
        self.msg_aggregator = msg_aggregator
        self.first_connection_made = False
        self.session = self._create_session()
        log.info(f'Initialized {location!s} exchange {name}')

    def _create_session(self, headers: dict[str, str | bytes] | None = None) -> requests.Session:
        """Special create session that uses RecoveringExchangeSession to recover
        on RemoteDisconnected errors
        """
        session = create_session(session=RecoveringExchangeSession(self))
        set_user_agent(session)
        if headers is not None:
            session.headers.update(headers)
        return session

    def reset_to_db_credentials(self) -> None:
        """Resets the exchange credentials to the ones saved in the DB"""
        with self.db.conn.read_ctx() as cursor:
            credentials = DBConnections.get(cursor, self.connection_identifier)
        assert credentials is not None, 'only reset for a connection that is saved'
        self.edit_exchange_credentials(ExchangeAuthCredentials(
            api_key=credentials.api_key,
            api_secret=credentials.api_secret,
            passphrase=credentials.passphrase,
        ))

    @property
    def data_location(self) -> LocationIdentifier:
        """The location of the events, balances and snapshots this connection produces"""
        return self.location

    @property
    def status_location(self) -> str:
        """The location clients identify this connection's sync progress by"""
        return str(self.location)

    def edit_exchange_credentials(self, credentials: ExchangeAuthCredentials) -> bool:
        """Edits the exchange object with new credentials given from the API
        Returns true if an edit happened and false otherwise.

        Needs to be implemented for each subclass
        """
        if credentials.api_key is not None:
            self.api_key = credentials.api_key

        return credentials.api_key is not None or credentials.passphrase is not None

    def query_balances(self, **kwargs: Any) -> ExchangeQueryBalances:
        """Returns the balances held in the exchange in the following format:

        Successful response:
        ExchangeQueryBalances(
            {  # dict can be empty
                'name' : Balance(amount=1337, usd_value=42),
                'ICN': Balance(amount=42, usd_value=1337)
            },
            '',  # empty string
        )

        Unsuccessful response:
        ExchangeQueryBalances(
            None,
            'The reason of the failure',  # non-empty string
            FailureCause.NETWORK,  # why it failed
        )

        The name must be the canonical name used by rotkehlchen
        """
        raise NotImplementedError('query_balances should only be implemented by subclasses')

    @staticmethod
    def balances_from_amounts(
            amounts: dict[AssetWithOracles, FVal],
    ) -> defaultdict[AssetWithOracles, Balance]:
        """Price all the given asset amounts in the user's main currency with a single
        batched query and return the corresponding balances mapping.

        Using one batched query instead of a per-asset one lets the inquirer serve
        already-cached assets from the cache and query all the remaining ones from each
        oracle in a single request. Assets for which no price could be found get a zero
        value (price errors are logged by the inquirer).
        """
        prices = Inquirer.find_main_currency_prices(list(amounts))
        balances: defaultdict[AssetWithOracles, Balance] = defaultdict(Balance)
        for asset, amount in amounts.items():
            balances[asset] = Balance(
                amount=amount,
                value=amount * prices.get(asset, ZERO_PRICE),
            )

        return balances

    def query_exchange_specific_history(
            self,
            start_ts: Timestamp,  # pylint: disable=unused-argument
            end_ts: Timestamp,  # pylint: disable=unused-argument
    ) -> Any | None:
        """Has to be implemented by exchanges if they have anything exchange specific


        For example poloniex loans
        """
        return None

    def first_connection(self) -> None:
        """Performs actions that should be done in the first time coming online
        and attempting to query data from an exchange.
        """
        raise NotImplementedError('first_connection() should only be implemented by subclasses')

    def validate_api_key(self) -> ApiKeyCheck:
        """Tries to make the simplest private api query to the exchange in order to
        verify the api key's validity"""
        raise NotImplementedError('validate_api_key() should only be implemented by subclasses')

    def query_online_margin_history(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> list[MarginPosition]:
        """Queries the exchange's API for the margin positions history of the user

        Should be implemented by subclasses if the exchange can return margin position history in
        any form.
        """
        raise NotImplementedError(
            'query_online_margin_history() should only be implemented by subclasses',
        )

    def query_online_history_events(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            force_refresh: bool = False,
    ) -> tuple[Sequence[HistoryBaseEntry], Timestamp]:
        """Queries the exchange's API for history events of the user

        Should be implemented in subclasses, unless query_history_events is reimplemented with
        custom logic.

        If force_refresh is True, implementations should bypass any caching mechanisms
        and re-fetch all data within the specified range.

        Returns a tuple of HistoryBaseEntry events (HistoryEvent, AssetMovement, etc.) and the
        last successfully queried timestamp. The timestamp should only differ from end_ts if
        an error occurred preventing the full range from being queried.
        """
        return [], end_ts

    def query_online_history_events_into_queue(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue,
    ) -> Timestamp:
        """Query events into the explicit queue and return the safely covered timestamp."""
        events, actual_end_ts = self.query_online_history_events(
            start_ts=start_ts,
            end_ts=end_ts,
        )
        event_queue.events.extend(events)
        return actual_end_ts

    def requery_online_history_events_into_queue(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            event_queue: HistoryEventQueue,
    ) -> Timestamp:
        """Force requery events into the explicit queue without recording range progress.

        The default implementation cannot honor force_refresh because
        query_online_history_events_into_queue() does not accept it. Any exchange whose
        query_online_history_events() uses force_refresh must override this method.
        """
        return self.query_online_history_events_into_queue(
            start_ts=start_ts,
            end_ts=end_ts,
            event_queue=event_queue,
        )

    def query_margin_history(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> list[MarginPosition]:
        """
        Queries the local DB and the remote exchange for the margin positions history of the user
        """
        log.debug(f'Querying margin history for {self.name} exchange')
        with self.db.conn.read_ctx() as cursor:
            margin_positions = self.db.get_margin_positions(
                cursor=cursor,
                from_ts=start_ts,
                to_ts=end_ts,
                location=self.location,
            )
            ranges = DBQueryRanges(self.db)
            location_string = connection_range_name(self.connection_identifier, 'margins')
            ranges_to_query = ranges.get_location_query_ranges(
                cursor=cursor,
                location_string=location_string,
                start_ts=start_ts,
                end_ts=end_ts,
            )

        for query_start_ts, query_end_ts in ranges_to_query:
            log.debug(
                f'Querying online margin history for {self.name} between '
                f'{query_start_ts} and {query_end_ts}',
            )
            new_positions = self.query_online_margin_history(
                start_ts=query_start_ts,
                end_ts=query_end_ts,
            )

            # make sure to add them to the DB
            with self.db.user_write() as write_cursor:
                if len(new_positions) != 0:
                    self.db.add_margin_positions(write_cursor, new_positions)

                # and also set the last queried timestamp for the exchange
                ranges.update_used_query_range(
                    write_cursor=write_cursor,
                    location_string=location_string,
                    queried_ranges=[(query_start_ts, query_end_ts)],
                )
            # finally append them to the already returned DB margin positions
            margin_positions.extend(new_positions)

        return margin_positions

    def send_history_events_status_msg(
            self,
            step: HistoryEventsStep,
            period: list[Timestamp] | None = None,
            name: str | None = None,
    ) -> None:
        """Send history events status WS message.
        Args:
            step (HistoryEventsStep): Current query step
            period (list[Timestamp] | None): from/to timestamps of the range being queried
            name (str | None): Used to identify multiple portfolios on the same exchange, in
                coinbaseprime for example. Defaults to self.name when None.
        """
        data: dict[str, Any] = {
            'status': str(step),
            'location': self.status_location,
            'event_type': str(HistoryEventsQueryType.HISTORY_QUERY),
            'name': name or self.name,
        }
        if period is not None:
            data['period'] = period

        self.msg_aggregator.add_message(
            message_type=WSMessageType.HISTORY_EVENTS_STATUS,
            data=data,
        )

    @protect_with_lock()
    def query_history_events(self) -> None:
        """Queries the exchange for new history events and saves them to the database."""
        self.send_history_events_status_msg(step=HistoryEventsStep.QUERYING_EVENTS_STARTED)
        location_string = connection_range_name(self.connection_identifier, 'history_events')
        with self.db.conn.read_ctx() as cursor:
            ranges_to_query = DBQueryRanges(self.db).get_location_query_ranges(
                cursor=cursor,
                location_string=location_string,
                start_ts=Timestamp(0),
                end_ts=ts_now(),
            )

        try:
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
                    actual_end_ts = self.query_online_history_events_into_queue(
                        start_ts=query_start_ts,
                        end_ts=query_end_ts,
                        event_queue=event_queue,
                    )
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
        finally:
            self.send_history_events_status_msg(step=HistoryEventsStep.QUERYING_EVENTS_FINISHED)

    def query_history_with_callbacks(
            self,
            start_ts: Timestamp,
            end_ts: Timestamp,
            fail_callback: ExchangeHistoryFailCallback,
            new_step_data: tuple[ExchangeHistoryNewStepCallback, str] | None = None,
    ) -> None:
        """Queries the historical event endpoints for this exchange and performs actions.
        The results are saved in the DB.
        In case of failure passes the error to failure_callback

        `new_step_data` argument contains callback and exchange name to be used for steps.
        """
        new_step_callback, exchange_name = None, None
        if new_step_data is not None:
            new_step_callback, exchange_name = new_step_data
            new_step_callback(f'Querying {exchange_name} margin history')

        try:
            self.query_margin_history(
                start_ts=start_ts,
                end_ts=end_ts,
            )
            if new_step_callback is not None:
                new_step_callback(f'Querying {exchange_name} events history')
            self.query_history_events()
            # No new step for exchange_specific_history since it is not used in any exchange atm.
            self.query_exchange_specific_history(
                start_ts=start_ts,
                end_ts=end_ts,
            )
        except RemoteError as e:
            fail_callback(str(e))

    def _send_unknown_asset_message(
            self,
            asset_identifier: str,
            details: str,
            location: LocationIdentifier,
    ) -> None:
        """Log warning and send WS message to notify user of unknown asset found on an exchange.
        Args:
            asset_identifier (str): Asset identifier of the unknown asset.
            details (str): Details about what type of event was being processed
                when the unknown asset was encountered.
            location: Location of the exchange where the unknown asset was found.
        """
        log.warning(
            'Found unknown %s %s asset %s in %s.',
            self.location, self.name, asset_identifier, details,
        )
        self.msg_aggregator.add_message(
            message_type=WSMessageType.EXCHANGE_UNKNOWN_ASSET,
            data={
                'location': location,
                'name': self.name,
                'identifier': asset_identifier,
                'details': details,
            },
        )

    def send_unknown_asset_message(
            self,
            asset_identifier: str,
            details: str,
    ) -> None:
        """Wrapper for _send_unknown_asset_message that uses self.location as location."""
        self._send_unknown_asset_message(
            asset_identifier=asset_identifier,
            details=details,
            location=self.location,
        )

    def add_classified_error(self, msg: str, classification: MessageClassification) -> None:
        """Send a classified error about this exchange, with its location as the subject.

        The subject keeps failures of different exchanges from collapsing into one row, so
        it is filled in here rather than left for each emitter to remember. It is the
        location and not the instance name: unreadable data or an unreachable remote is the
        same problem for every instance of an exchange.
        """
        self.msg_aggregator.add_error(msg, classification=classification, subject=self.location)

    def add_classified_warning(self, msg: str, classification: MessageClassification) -> None:
        """The warning counterpart of add_classified_error, with the same subject."""
        self.msg_aggregator.add_warning(msg, classification=classification, subject=self.location)


class ExchangeInterface(ExchangeWithoutApiSecret):
    """Exchange interface for exchanges that require a secret key."""

    def __init__(
            self,
            name: str,
            location: LocationIdentifier,
            api_key: ApiKey,
            secret: ApiSecret,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
    ):
        super().__init__(
            name=name,
            location=location,
            api_key=api_key,
            database=database,
            msg_aggregator=msg_aggregator,
        )
        assert isinstance(secret, T_ApiSecret), (
            f'secret for {name} should be a bytestring'
        )
        self.secret = secret

    def edit_exchange_credentials(self, credentials: ExchangeAuthCredentials) -> bool:
        """Edits the exchange object with new credentials given from the API
        Returns true if an edit happened and false otherwise.

        Needs to be implemented for each subclass
        """
        if credentials.api_key is not None:
            self.api_key = credentials.api_key
        if credentials.api_secret is not None:
            self.secret = credentials.api_secret

        return credentials.api_key is not None or credentials.api_secret is not None or credentials.passphrase is not None  # noqa: E501
