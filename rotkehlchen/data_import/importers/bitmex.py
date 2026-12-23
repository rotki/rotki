import csv
import logging
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BTC
from rotkehlchen.data_import.utils import (
    BaseExchangeImporter,
    UnsupportedCSVEntry,
    maybe_set_transaction_extra_data,
)
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.exchanges.margin import margin_events
from rotkehlchen.exchanges.utils import deserialize_asset_movement_address, get_key_if_has_val
from rotkehlchen.history.events.structures.asset_movement import (
    AssetMovement,
    create_asset_movement_with_fee,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType
from rotkehlchen.locations.constants import (
    LOCATION_BITMEX,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_fval,
    deserialize_fval_force_positive,
    deserialize_timestamp_from_date,
)
from rotkehlchen.types import DEFAULT_TIMEZONE, AssetAmount, Timezone
from rotkehlchen.utils.misc import satoshis_to_btc, ts_sec_to_ms

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class BitMEXImporter(BaseExchangeImporter):
    """BitMEX CSV importer"""

    def __init__(self, db: DBHandler) -> None:
        super().__init__(db=db, name='BitMEX')

    @staticmethod
    def _consume_realised_pnl(
            csv_row: dict[str, Any], timestamp_format: str = '%m/%d/%Y, %H:%M:%S %p',
            timezone: Timezone = DEFAULT_TIMEZONE,
    ) -> MarginPosition:
        """
        Use entries resulting from Realised PnL to generate a MarginPosition object.
        May raise:
        - KeyError
        - DeserializationError
        """
        close_time = deserialize_timestamp_from_date(
            date=csv_row['transactTime'],
            formatstr=timestamp_format,
            location='Bitmex Wallet History Import',
            timezone_name=timezone,
        )
        realised_pnl = satoshis_to_btc(deserialize_fval(csv_row['amount']))
        fee = ZERO if csv_row['fee'] == 'null' else satoshis_to_btc(deserialize_fval(csv_row['fee']))  # noqa: E501
        notes = f"PnL from trade on {csv_row['address']}"
        log.debug(
            'Processing Bitmex Realised PnL',
            timestamp=close_time,
            profit_loss=realised_pnl,
            fee=fee,
            notes=notes,
        )
        return MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=close_time,
            profit_loss=realised_pnl,
            pl_currency=A_BTC,
            fee=fee,
            fee_currency=A_BTC,
            notes=notes,
            link=f'Imported from BitMEX CSV file. Transact Type: {csv_row["transactType"]}',
        )

    @staticmethod
    def _consume_deposits_or_withdrawals(
            csv_row: dict[str, Any],
            timestamp_format: str = '%m/%d/%Y, %H:%M:%S %p',
            timezone: Timezone = DEFAULT_TIMEZONE,
    ) -> list[AssetMovement]:
        """
        Use Deposit and Withdrawal entries to generate an AssetMovement object.
        May raise:
        - KeyError
        - DeserializationError
        """
        asset = A_BTC.resolve_to_asset_with_oracles()
        amount = deserialize_fval_force_positive(csv_row['amount'])
        transact_type = csv_row['transactType']
        event_subtype: Final = (
            HistoryEventSubType.RECEIVE
            if transact_type == 'Deposit' else
            HistoryEventSubType.SPEND
        )
        amount = satoshis_to_btc(amount)  # bitmex stores amounts in satoshis
        ts = deserialize_timestamp_from_date(
            date=csv_row['transactTime'],
            formatstr=timestamp_format,
            location='Bitmex Wallet History Import',
            timezone_name=timezone,
        )
        return create_asset_movement_with_fee(
            timestamp=ts_sec_to_ms(ts),
            location=LOCATION_BITMEX,
            asset=asset,
            amount=amount,
            unique_id=(transaction_id := get_key_if_has_val(csv_row, 'tx')),
            extra_data=maybe_set_transaction_extra_data(
                address=deserialize_asset_movement_address(csv_row, 'address', asset),
                transaction_id=transaction_id,
            ),
            event_subtype=event_subtype,
            fee=AssetAmount(
                asset=asset,
                amount=satoshis_to_btc(deserialize_fval(csv_row['fee'])),
            ) if csv_row['fee'] != 'null' else None,
        )

    def _import_csv(self, write_cursor: DBCursor, filepath: Path, **kwargs: Any) -> None:
        """
        Import deposits, withdrawals and realised pnl events from BitMEX.
        May raise:
        - UnsupportedCSVEntry if operation not supported
        - InputError if a column we need is missing
        """
        with open(filepath, encoding='utf-8-sig') as csvfile:
            for index, row in enumerate(csv.DictReader(csvfile), start=1):
                try:
                    self.total_entries += 1
                    if row['transactType'] == 'RealisedPNL':
                        if row['transactStatus'] == 'Completed':
                            self.add_history_events(
                                write_cursor, margin_events(self._consume_realised_pnl(row, **kwargs)),  # noqa: E501
                            )
                    elif row['transactType'] in {'Deposit', 'Withdrawal'}:
                        if row['transactStatus'] == 'Completed':
                            self.add_history_events(
                                write_cursor, self._consume_deposits_or_withdrawals(row, **kwargs),
                            )
                    else:
                        raise UnsupportedCSVEntry(
                            f'transactType {row["transactType"]} is not currently supported',
                        )
                    self.imported_entries += 1
                except DeserializationError as e:
                    self.send_message(
                        row_index=index,
                        csv_row=row,
                        msg=f'Deserialization error: {e!s}.',
                        is_error=True,
                    )
                except UnsupportedCSVEntry as e:
                    self.send_message(
                        row_index=index,
                        csv_row=row,
                        msg=str(e),
                        is_error=True,
                    )
                except KeyError as e:
                    raise InputError(f'Could not find key {e!s} in csv row {row!s}') from e
