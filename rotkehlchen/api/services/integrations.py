import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from rotkehlchen.api.result import ApiResult, FailResult, OkResult
from rotkehlchen.api.websockets.typedefs import BackgroundTaskKind
from rotkehlchen.chain.evm.types import ChainID
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.calendar import CalendarEntry, CalendarFilterQuery, DBCalendar, ReminderEntry
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError, cause_of
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.gnosispay import (
    fetch_gnosis_pay_siwe_nonce,
    init_gnosis_pay,
    verify_gnosis_pay_siwe_signature as external_verify_gnosis_pay_siwe_signature,
)
from rotkehlchen.externalapis.google_calendar import (
    GoogleCalendarAPI,
    GoogleCalendarSyncInProgressError,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.premium.premium import (
    ASSET_MOVEMENT_MATCHING_CAPABILITY,
    has_premium_capability,
)
from rotkehlchen.tasks.bridges import process_bridge_transactions
from rotkehlchen.types import ApiKey, ExternalService, ExternalServiceApiCredentials

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from rotkehlchen.rotkehlchen import Rotkehlchen

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class IntegrationsService:
    def __init__(self, rotkehlchen: Rotkehlchen) -> None:
        self.rotkehlchen = rotkehlchen

    def create_calendar_entry(self, calendar: CalendarEntry) -> ApiResult:
        try:
            calendar_event_id = DBCalendar(self.rotkehlchen.data.db).create_calendar_entry(
                calendar=calendar,
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)

        return OkResult({'entry_id': calendar_event_id})

    def delete_calendar_entry(self, identifier: int) -> ApiResult:
        try:
            DBCalendar(self.rotkehlchen.data.db).delete_entry(
                identifier=identifier,
                entry_type='calendar',
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)

        return OkResult(True)

    def query_calendar(self, filter_query: CalendarFilterQuery) -> ApiResult:
        result = DBCalendar(self.rotkehlchen.data.db).query_calendar_entry(
            filter_query=filter_query,
        )
        return OkResult(result)

    def update_calendar_entry(self, calendar: CalendarEntry) -> ApiResult:
        try:
            calendar_event_id = DBCalendar(self.rotkehlchen.data.db).update_calendar_entry(
                calendar=calendar,
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)

        return OkResult({'entry_id': calendar_event_id})

    def create_calendar_reminder(self, reminders: list[ReminderEntry]) -> ApiResult:
        success, failed = DBCalendar(self.rotkehlchen.data.db).create_reminder_entries(
            reminders=reminders,
        )
        result: dict[str, Any] = {'success': success}
        if len(failed):
            result['failed'] = failed

        return OkResult(result)

    def delete_reminder_entry(self, identifier: int) -> ApiResult:
        try:
            DBCalendar(self.rotkehlchen.data.db).delete_entry(
                identifier=identifier,
                entry_type='calendar_reminders',
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)

        return OkResult(True)

    def update_reminder_entry(self, reminder: ReminderEntry) -> ApiResult:
        try:
            calendar_event_id = DBCalendar(self.rotkehlchen.data.db).update_reminder_entry(
                reminder=reminder,
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)

        return OkResult({'entry_id': calendar_event_id})

    def query_reminders(self, event_id: int) -> ApiResult:
        result = DBCalendar(self.rotkehlchen.data.db).query_reminder_entry(event_id=event_id)
        return OkResult(result)

    def get_google_calendar_status(self) -> ApiResult:
        try:
            google_calendar = GoogleCalendarAPI(self.rotkehlchen.data.db)
            is_authenticated = google_calendar.is_authenticated()

            user_email = None
            if is_authenticated:
                user_email = google_calendar.get_connected_user_email()

        except Exception as e:
            return FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                cause_of(e, FailureCause.INTERNAL),
            )
        return OkResult({
            'authenticated': is_authenticated,
            'user_email': user_email,
        })

    def sync_google_calendar(
            self,
            calendar_id: str | None = None,
            adopted_events: Mapping[str, Mapping[str, str]] | None = None,
            dismissed_sync_ids: Collection[str] | None = None,
    ) -> ApiResult:
        if (adopted_events or dismissed_sync_ids) and not (
            isinstance(calendar_id, str) and calendar_id.strip()
        ):
            return FailResult(
                'calendar_id is required when confirming or dismissing legacy calendar events',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            )
        try:
            google_calendar = GoogleCalendarAPI(self.rotkehlchen.data.db)
            result = google_calendar.sync_events(
                wait_for_lock=False,
                expected_calendar_id=calendar_id,
                adopted_events=adopted_events,
                dismissed_legacy_sync_ids=dismissed_sync_ids,
            )
        except InputError as e:
            return FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            )
        except GoogleCalendarSyncInProgressError as e:
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            )
        except Exception as e:
            return FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                cause_of(e, FailureCause.INTERNAL),
            )
        return OkResult(result)

    def disconnect_google_calendar(self) -> ApiResult:
        try:
            google_calendar = GoogleCalendarAPI(self.rotkehlchen.data.db)
            success = google_calendar.disconnect()
            if success.get('success') is not True:
                return FailResult(
                    'Failed to disconnect Google Calendar',
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.REMOTE_REJECTED,
                )
        except Exception as e:
            return FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                cause_of(e, FailureCause.INTERNAL),
            )
        return OkResult({'success': True})

    def complete_google_calendar_oauth(
            self,
            access_token: str,
            refresh_token: str,
    ) -> ApiResult:
        try:
            google_calendar = GoogleCalendarAPI(self.rotkehlchen.data.db)
            result = google_calendar.complete_oauth_with_token(access_token, refresh_token)
        except Exception as e:
            return FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                cause_of(e, FailureCause.INTERNAL),
            )
        return OkResult(result)

    def get_monerium_status(self) -> ApiResult:
        assert self.rotkehlchen.monerium is not None, 'Monerium should be initialized after login'
        return OkResult(self.rotkehlchen.monerium.oauth_client.get_status())

    def complete_monerium_oauth(
            self,
            access_token: str,
            refresh_token: str,
            expires_in: int,
    ) -> ApiResult:
        assert self.rotkehlchen.monerium is not None, 'Monerium should be initialized after login'
        try:
            result = self.rotkehlchen.monerium.oauth_client.complete_oauth(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_in=expires_in,
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, e.cause)

        # track through the supervisor: this endpoint is synchronous, so a raw
        # spawn() would inherit no cancellation token and the task would keep
        # writing to the DB through logout, uncancellable and invisible
        self.rotkehlchen.task_supervisor.spawn_and_track(
            after_seconds=None,
            task_name='Query monerium orders after oauth',
            exception_is_error=True,
            kind=BackgroundTaskKind.MONERIUM_ORDERS,
            method=self._query_monerium_orders,
        )
        return OkResult(result)

    def _query_monerium_orders(self) -> None:
        """Process all monerium orders and match any bridge legs the run creates.

        Decoding, and the bridge matching that follows it, have both already happened by
        the time credentials are (re)authorized here, so the chain to chain legs this run
        creates would otherwise sit unmatched until something else moved history events.
        """
        assert self.rotkehlchen.monerium is not None, 'Monerium should be initialized after login'
        if self.rotkehlchen.monerium.get_and_process_orders() is False:
            return

        process_bridge_transactions(
            database=self.rotkehlchen.data.db,
            history_processing_coordinator=self.rotkehlchen.history_processing_coordinator,
            should_auto_match=has_premium_capability(
                premium=self.rotkehlchen.premium,
                capability_name=ASSET_MOVEMENT_MATCHING_CAPABILITY,
            ),
        )

    def disconnect_monerium(self) -> ApiResult:
        assert self.rotkehlchen.monerium is not None, 'Monerium should be initialized after login'
        self.rotkehlchen.monerium.oauth_client.clear_credentials()
        # Forget that the user had connected, so that a later request to sign in is worded
        # as connecting and not as an expired session. Credentials cleared because the
        # session expired keep it.
        with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name=?',
                (DBCacheStatic.LAST_MONERIUM_QUERY_TS.value,),
            )
        return OkResult(True)

    def get_gnosis_pay_safe_admin_addresses(self) -> ApiResult:
        if not (tracked_addresses := self.rotkehlchen.chains_aggregator.accounts.gnosis):
            return OkResult({})

        gnosis_manager = self.rotkehlchen.chains_aggregator.get_evm_manager(ChainID.GNOSIS)
        try:
            addresses_with_admins = gnosis_manager.node_inquirer.get_safe_admins_for_addresses(tracked_addresses)  # type: ignore  # mypy doesn't identify the inquirer as GnosisInquirer  # noqa: E501
        except (RemoteError, DeserializationError) as e:
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                cause_of(e, FailureCause.BAD_DATA),
            )

        return OkResult(addresses_with_admins)

    def get_gnosis_pay_safe_migration(self) -> ApiResult:
        if (gnosis_pay := init_gnosis_pay(self.rotkehlchen.data.db)) is None:
            return FailResult(
                'Gnosis Pay credentials are not configured',
                HTTPStatus.CONFLICT,
                FailureCause.AUTH,
            )

        try:
            result = gnosis_pay.get_safe_migration_data()
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, e.cause)

        return OkResult(result)

    def fetch_gnosis_pay_nonce(self) -> ApiResult:
        try:
            nonce = fetch_gnosis_pay_siwe_nonce()
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, e.cause)

        return OkResult(nonce)

    def verify_gnosis_pay_siwe_signature(
            self,
            message: str,
            signature: str,
    ) -> ApiResult:
        try:
            token = external_verify_gnosis_pay_siwe_signature(
                message=message,
                signature=signature,
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, e.cause)

        log.debug('Got a valid token from gnosis pay. Saving it in credentials')
        with self.rotkehlchen.data.db.user_write() as write_cursor:
            self.rotkehlchen.data.db.add_external_service_credentials(
                write_cursor=write_cursor,
                credentials=[ExternalServiceApiCredentials(
                    service=ExternalService.GNOSIS_PAY,
                    api_key=ApiKey(token),
                )],
            )

        chain_manager = self.rotkehlchen.chains_aggregator.get_evm_manager(ChainID.GNOSIS)
        gnosispay_decoder = chain_manager.transactions_decoder.decoders.get('GnosisPay')
        if gnosispay_decoder is not None:
            gnosispay_decoder.reload_data()  # type: ignore
            if gnosispay_decoder.gnosispay_api is not None:  # type: ignore
                # track through the supervisor: a raw spawn() would share the
                # spawning api task's token, which is never cancelled once that
                # task finishes, so the backfill would survive logout untracked
                self.rotkehlchen.task_supervisor.spawn_and_track(
                    after_seconds=None,
                    task_name='Backfill gnosis pay events',
                    exception_is_error=True,
                    kind=BackgroundTaskKind.GNOSIS_PAY_EVENTS,
                    method=gnosispay_decoder.gnosispay_api.backfill_missing_events,  # type: ignore
                )

        return OkResult(True)
