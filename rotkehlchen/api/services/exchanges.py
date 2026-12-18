from __future__ import annotations

from collections import defaultdict
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.api.result import ApiResult, FailResult, OkResult
from rotkehlchen.concurrency import result_of, spawn, wait
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError, alternatives_cause, cause_of
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.regions import (
    ExchangeRegion,
    RawExchangeRegion,
    resolve_exchange_region,
)
from rotkehlchen.utils.misc import combine_dicts, ts_now

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rotkehlchen.accounting.structures.balance import Balance
    from rotkehlchen.assets.asset import AssetWithOracles
    from rotkehlchen.exchanges.exchange import ExchangeInterface
    from rotkehlchen.exchanges.kraken import KrakenAccountType
    from rotkehlchen.fval import FVal
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.types import ApiKey, ApiSecret, Timestamp


def _filter_by_value(
        balances: dict[AssetWithOracles, Balance],
        value_threshold: FVal | None,
) -> dict[AssetWithOracles, Balance]:
    """Keep the balances above the threshold in a new dict"""
    if value_threshold is None:
        return balances

    return {asset: balance for asset, balance in balances.items() if balance.value > value_threshold}  # noqa: E501


class ExchangesService:
    def __init__(self, rotkehlchen: Rotkehlchen) -> None:
        self.rotkehlchen = rotkehlchen

    def get_exchanges(self) -> list[dict[str, Any]]:
        return self.rotkehlchen.exchange_manager.get_connected_exchanges_info()

    def setup_exchange(
            self,
            name: str,
            connector: str,
            api_key: ApiKey,
            api_secret: ApiSecret | None,
            passphrase: str | None,
            kraken_account_type: KrakenAccountType | None,
            kraken_futures_api_key: ApiKey | None,
            kraken_futures_api_secret: ApiSecret | None,
            binance_markets: list[str] | None,
            binance_history_start_ts: Timestamp | None,
            region: ExchangeRegion | None,
    ) -> ApiResult:
        """Returns the identifier of the new connection"""
        identifier, msg, cause = self.rotkehlchen.setup_exchange(
            name=name,
            connector=connector,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
            kraken_account_type=kraken_account_type,
            kraken_futures_api_key=kraken_futures_api_key,
            kraken_futures_api_secret=kraken_futures_api_secret,
            binance_selected_trade_pairs=binance_markets,
            binance_history_start_ts=binance_history_start_ts,
            region=region,
        )
        if identifier is None:
            return FailResult(msg, HTTPStatus.CONFLICT, cause or FailureCause.INTERNAL)
        return OkResult({'identifier': identifier}, message=msg)

    def get_binance_history_start_timestamp(self) -> Timestamp:
        """Return the inclusive API start timestamp suggested for a new Binance key."""
        now = ts_now()
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if (timestamp := self.rotkehlchen.data.db.get_latest_binance_csv_import_timestamp(
                    cursor,
            )) is None:
                return now

        return min(timestamp, now)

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
            binance_markets: list[str] | None,
            region: ExchangeRegion | RawExchangeRegion | None,
    ) -> ApiResult:
        resolved_region: ExchangeRegion | None
        if isinstance(region, RawExchangeRegion):
            if (exchange := self.rotkehlchen.exchange_manager.get_exchange(identifier)) is None:
                return FailResult(
                    f'Could not find exchange connection {identifier} for editing',
                    HTTPStatus.CONFLICT,
                    FailureCause.NOT_FOUND,
                )
            try:
                resolved_region = resolve_exchange_region(
                    connector=exchange.location,
                    region=region.region,
                    gate_region=region.gate_region,
                    okx_region=region.okx_region,
                )
            except InputError as e:
                return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)
        else:
            resolved_region = region

        edited, msg, cause = self.rotkehlchen.exchange_manager.edit_exchange(
            identifier=identifier,
            new_name=new_name,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
            kraken_account_type=kraken_account_type,
            kraken_futures_api_key=kraken_futures_api_key,
            kraken_futures_api_secret=kraken_futures_api_secret,
            binance_selected_trade_pairs=binance_markets,
            region=resolved_region,
        )
        if not edited:
            return FailResult(msg, HTTPStatus.CONFLICT, cause or FailureCause.INTERNAL)
        return OkResult(True, message=msg)

    def remove_exchange(self, identifier: str) -> ApiResult:
        result, message = self.rotkehlchen.exchange_manager.delete_exchange(identifier)
        if not result:
            return FailResult(message, HTTPStatus.CONFLICT, FailureCause.CONFLICT)
        return OkResult(True, message=message)

    def query_exchange_history_events(
            self,
            location: LocationIdentifier | None,
            identifier: str | None,
    ) -> ApiResult:
        try:
            self.rotkehlchen.exchange_manager.query_exchange_history_events(
                location=location,
                identifier=identifier,
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        return OkResult(True)

    def query_exchange_history_events_in_range(
            self,
            identifier: str,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> ApiResult:
        try:
            total_events, stored_events, skipped_events, actual_end_ts = (
                self.rotkehlchen.exchange_manager.requery_exchange_history_events(
                    identifier=identifier,
                    start_ts=start_ts,
                    end_ts=end_ts,
                )
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)
        except DeserializationError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.BAD_DATA)
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.CONFLICT)

        result = {
            'queried_events': total_events,
            'stored_events': stored_events,
            'skipped_events': skipped_events,
            'actual_end_ts': actual_end_ts,
        }
        return OkResult(result)

    def query_exchange_balances(
            self,
            location: LocationIdentifier | None,
            ignore_cache: bool,
            value_threshold: FVal | None = None,
    ) -> ApiResult:
        """Return the balances of each exchange connection and the totals of each location.

        Connections are keyed by their identifier, since it survives renames and clients
        rewrite the keys of a response, which would alter a name but not an identifier.
        A connection whose query fails is left out of per_account and totals and listed in
        failed_accounts instead. The query only fails if no connection could be queried.

        The value threshold only applies to the totals. Each connection reports all its
        holdings, so the value of an account is complete even when it holds assets that are
        worth less than the threshold on their own.
        """
        manager = self.rotkehlchen.exchange_manager
        exchanges: Iterable[ExchangeInterface]
        if location is None:
            exchanges = manager.iterate_exchanges()
        elif (location_exchanges := manager.connected_exchanges.get(location)) is None:
            return FailResult(
                f'Could not query balances for {location!s} since it is not registered',
                HTTPStatus.CONFLICT,
                FailureCause.NOT_FOUND,
            )
        else:
            exchanges = location_exchanges

        exchanges_by_location: defaultdict[LocationIdentifier, list[ExchangeInterface]] = defaultdict(list)  # noqa: E501
        for exchange in exchanges:
            exchanges_by_location[exchange.data_location].append(exchange)

        def _query_location_exchanges(
                location_exchanges: list[ExchangeInterface],
        ) -> list[tuple[ExchangeInterface, dict[AssetWithOracles, Balance] | None, str, FailureCause | None]]:  # noqa: E501
            location_results = []
            for exchange in location_exchanges:
                try:
                    balances, msg, cause = exchange.query_balances(ignore_cache=ignore_cache)
                except (RemoteError, KeyError, DeserializationError) as e:
                    balances, msg = None, f'{exchange.name} balance query failed: {e!s}'
                    cause = cause_of(e, FailureCause.BAD_DATA)
                location_results.append((exchange, balances, msg, cause))
            return location_results

        # Query distinct exchange providers concurrently since each talks to its own remote API,
        # while keeping multiple connections of the same provider sequential to avoid tripping
        # shared per-exchange/IP rate limits.
        location_groups = list(exchanges_by_location.values())
        if len(location_groups) == 0:
            grouped_results: list[list[tuple[ExchangeInterface, dict[AssetWithOracles, Balance] | None, str, FailureCause | None]]] = []  # noqa: E501
        elif len(location_groups) == 1:
            grouped_results = [_query_location_exchanges(location_groups[0])]
        else:
            tasks = [
                spawn(_query_location_exchanges, group)
                for group in location_groups
            ]
            wait(tasks)
            grouped_results = [result_of(task) for task in tasks]

        per_account: dict[str, dict[str, dict[AssetWithOracles, Balance]]] = {}
        totals: dict[str, dict[AssetWithOracles, Balance]] = {}
        failed_accounts: dict[str, dict[str, dict[str, str]]] = {}
        failure_causes: set[FailureCause] = set()
        errors: list[str] = []
        for location_results in grouped_results:
            for exchange, balances, msg, cause in location_results:
                location_str = str(exchange.data_location)
                if balances is None:
                    failure_causes.add(cause := cause or FailureCause.INTERNAL)
                    failed_accounts.setdefault(location_str, {})[exchange.connection_identifier] = {  # noqa: E501
                        'message': msg,
                        'cause': cause,
                    }
                    errors.append(msg)
                    continue

                per_account.setdefault(location_str, {})[exchange.connection_identifier] = balances
                totals[location_str] = combine_dicts(totals.get(location_str, {}), balances)

        if len(failure_causes) == 0 and len(per_account) == 0:
            return FailResult(
                'No exchange is connected',
                HTTPStatus.CONFLICT,
                FailureCause.NOT_FOUND,
            )
        if len(per_account) == 0:
            return FailResult(
                ' '.join(errors),
                HTTPStatus.CONFLICT,
                alternatives_cause(failure_causes),  # a retry queries every account again
            )

        result: dict[str, Any] = {
            'per_account': per_account,
            'totals': {
                location_str: _filter_by_value(balances, value_threshold)
                for location_str, balances in totals.items()
            },
        }
        if len(failed_accounts) != 0:
            result['failed_accounts'] = failed_accounts

        return OkResult(result, message=' '.join(errors))
