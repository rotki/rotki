import csv
from typing import TYPE_CHECKING, Any

from rotkehlchen.assets.converters import asset_from_uphold
from rotkehlchen.constants import ZERO
from rotkehlchen.data_import.utils import BaseExchangeImporter, SkippedCSVEntry, hash_csv_row
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.swap import create_swap_events
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_UPHOLD,
)
from rotkehlchen.serialization.deserialize import (
    deserialize_fval,
    deserialize_fval_or_zero,
    deserialize_timestamp_from_date,
)
from rotkehlchen.types import DEFAULT_TIMEZONE, AssetAmount, TimestampMS, Timezone
from rotkehlchen.utils.misc import ts_sec_to_ms

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor


UPHOLD_PREFIX = 'UPH_'


class UpholdTransactionsImporter(BaseExchangeImporter):
    """Uphold CSV importer"""

    def __init__(self, db: DBHandler) -> None:
        super().__init__(db=db, name='Uphold')

    def _consume_uphold_transaction(
            self,
            write_cursor: DBCursor,
            csv_row: dict[str, Any],
            timestamp_format: str = '%a %b %d %Y %H:%M:%S %Z%z',
            timezone: Timezone = DEFAULT_TIMEZONE,
    ) -> None:
        """
        Consume the file containing both trades and transactions from uphold.
        This method can raise:
        - UnknownAsset
        - DeserializationError
        - KeyError
        """
        if (status := csv_row.get('Status', 'completed')).lower() != 'completed':
            raise SkippedCSVEntry(f'Uphold transaction status is {status}.')  # e.g. failed

        timestamp = deserialize_timestamp_from_date(
            date=csv_row['Date'],
            formatstr=timestamp_format,
            location='uphold',
            timezone_name=timezone,
        )
        destination = csv_row['Destination']
        destination_asset = asset_from_uphold(csv_row['Destination Currency'])
        destination_amount = deserialize_fval(csv_row['Destination Amount'])
        origin = csv_row['Origin']
        origin_asset = asset_from_uphold(csv_row['Origin Currency'])
        origin_amount = deserialize_fval(csv_row['Origin Amount'])
        if csv_row['Fee Amount'] == '':
            fee = FVal(ZERO)
        else:
            fee = deserialize_fval_or_zero(csv_row['Fee Amount'])
        fee_asset = asset_from_uphold(csv_row['Fee Currency'] or csv_row['Origin Currency'])
        transaction_type = csv_row['Type']
        notes = f"""
Activity from uphold with uphold transaction id:
 {csv_row['Id']}, origin: {csv_row['Origin']},
 and destination: {csv_row['Destination']}.
  Type: {csv_row['Type']}.
  Status: {csv_row['Status']}.
"""
        if origin == destination == 'uphold':  # On exchange Transfers / Trades
            if origin_asset == destination_asset and origin_amount == destination_amount:
                if transaction_type == 'in':
                    event_type = HistoryEventType.RECEIVE
                elif transaction_type == 'out':
                    event_type = HistoryEventType.SPEND
                else:
                    raise SkippedCSVEntry(f'Uncaught transaction type: {transaction_type}.')
                event = HistoryEvent(
                    group_identifier=f'{UPHOLD_PREFIX}{hash_csv_row(csv_row)}',
                    sequence_index=0,
                    timestamp=ts_sec_to_ms(timestamp),
                    location=LOCATION_UPHOLD,
                    event_type=event_type,
                    event_subtype=HistoryEventSubType.NONE,
                    amount=destination_amount,
                    asset=destination_asset,
                    notes=notes,
                )
                self.add_history_events(write_cursor, [event])
            else:  # Assets or amounts differ (Trades)
                # in uphold UI the exchanged amount includes the fee.
                if fee_asset == destination_asset:
                    destination_amount += fee
                if destination_amount > 0:
                    self.add_history_events(
                        write_cursor=write_cursor,
                        history_events=create_swap_events(
                            timestamp=ts_sec_to_ms(timestamp),
                            location=LOCATION_UPHOLD,
                            spend=AssetAmount(asset=origin_asset, amount=origin_amount),
                            receive=AssetAmount(asset=destination_asset, amount=destination_amount),  # noqa: E501
                            fee=AssetAmount(asset=fee_asset, amount=fee),
                            spend_notes=notes,
                            group_identifier=f'{UPHOLD_PREFIX}{hash_csv_row(csv_row)}',
                        ),
                    )
                else:
                    raise SkippedCSVEntry(f'Trade destination amount is {destination_amount}.')
        elif origin == 'uphold' and transaction_type == 'out':
            if origin_asset == destination_asset:  # Withdrawals
                events = [AssetMovement(
                    location=LOCATION_UPHOLD,
                    event_subtype=HistoryEventSubType.SPEND,
                    timestamp=ts_sec_to_ms(timestamp),
                    asset=origin_asset,
                    amount=origin_amount,
                )]
                if fee != ZERO:
                    events.append(AssetMovement(
                        group_identifier=events[0].group_identifier,
                        location=LOCATION_UPHOLD,
                        timestamp=ts_sec_to_ms(timestamp),
                        asset=fee_asset,
                        amount=fee,
                        event_subtype=HistoryEventSubType.FEE,
                    ))
                self.add_history_events(write_cursor, events)
            elif origin_amount > 0:  # Converted on the way out: a trade, then a withdrawal
                self.add_history_events(
                    write_cursor=write_cursor,
                    history_events=create_swap_events(
                        timestamp=ts_sec_to_ms(timestamp),
                        location=LOCATION_UPHOLD,
                        spend=AssetAmount(asset=origin_asset, amount=origin_amount),
                        receive=AssetAmount(asset=destination_asset, amount=destination_amount),
                        fee=AssetAmount(asset=fee_asset, amount=fee),
                        spend_notes=notes,
                        group_identifier=f'{UPHOLD_PREFIX}{hash_csv_row(csv_row)}',
                    ),
                )
                # 1ms after the trade so the withdrawal is ordered after it
                self.add_history_events(write_cursor, [AssetMovement(
                    location=LOCATION_UPHOLD,
                    event_subtype=HistoryEventSubType.SPEND,
                    timestamp=TimestampMS(ts_sec_to_ms(timestamp) + 1),
                    asset=destination_asset,
                    amount=destination_amount,
                )])
            else:
                raise SkippedCSVEntry(f'Trade origin amount is {origin_amount}.')

        elif destination == 'uphold' and transaction_type == 'in':
            if origin_asset == destination_asset:  # Deposits
                events = [AssetMovement(
                    location=LOCATION_UPHOLD,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=ts_sec_to_ms(timestamp),
                    asset=origin_asset,
                    amount=origin_amount,
                )]
                if fee != ZERO:
                    events.append(AssetMovement(
                        group_identifier=events[0].group_identifier,
                        location=LOCATION_UPHOLD,
                        timestamp=ts_sec_to_ms(timestamp),
                        asset=fee_asset,
                        amount=fee,
                        event_subtype=HistoryEventSubType.FEE,
                    ))
                self.add_history_events(write_cursor, events)
            elif destination_amount > 0:  # Trades (buy)
                self.add_history_events(
                    write_cursor=write_cursor,
                    history_events=create_swap_events(
                        timestamp=ts_sec_to_ms(timestamp),
                        location=LOCATION_UPHOLD,
                        spend=AssetAmount(asset=origin_asset, amount=origin_amount),
                        receive=AssetAmount(asset=destination_asset, amount=destination_amount),
                        fee=AssetAmount(asset=fee_asset, amount=fee),
                        spend_notes=notes,
                        group_identifier=f'{UPHOLD_PREFIX}{hash_csv_row(csv_row)}',
                    ),
                )
            else:
                raise SkippedCSVEntry(f'Trade destination amount is {destination_amount}.')

    def _import_csv(self, write_cursor: DBCursor, filepath: Path, **kwargs: Any) -> None:
        """
        Information for the values that the columns can have has been obtained from sample CSVs
        """
        with open(filepath, encoding='utf-8-sig') as csvfile:
            for index, row in enumerate(csv.DictReader(csvfile), start=1):
                try:
                    self.total_entries += 1
                    self._consume_uphold_transaction(write_cursor, row, **kwargs)
                    self.imported_entries += 1
                except UnknownAsset as e:
                    self.send_message(
                        row_index=index,
                        csv_row=row,
                        msg=f'Unknown asset {e.identifier}.',
                        is_error=True,
                    )
                except DeserializationError as e:
                    self.send_message(
                        row_index=index,
                        csv_row=row,
                        msg=f'Deserialization error: {e!s}.',
                        is_error=True,
                    )
                except SkippedCSVEntry as e:
                    self.send_message(
                        row_index=index,
                        csv_row=row,
                        msg=str(e),
                        is_error=False,
                    )
                except KeyError as e:
                    raise InputError(f'Could not find key {e!s} in csv row {row!s}') from e
