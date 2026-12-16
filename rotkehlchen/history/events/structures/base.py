import json
import logging
from abc import ABC, abstractmethod
from enum import auto
from typing import TYPE_CHECKING, Any, TypedDict, TypeVar

from rotkehlchen.accounting.constants import DEFAULT, EVENT_CATEGORY_MAPPINGS, EXCHANGE
from rotkehlchen.accounting.mixins.event import AccountingEventMixin, AccountingEventType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.constants import SHAPPELA_TIMESTAMP
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.constants.assets import A_ETH2
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.constants import ALL_SUPPORTED_EXCHANGES
from rotkehlchen.history.events.structures.auto_notes import (
    KRAKEN_STAKING_FEE_TEMPLATE,
    KRAKEN_STAKING_REWARD_TEMPLATE,
)
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.constants import (
    LOCATION_KRAKEN,
)
from rotkehlchen.locations.types import LocationIdentifier, deserialize_location_identifier
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_fval,
    deserialize_optional,
    deserialize_timestamp,
)
from rotkehlchen.types import Timestamp, TimestampMS
from rotkehlchen.utils.misc import timestamp_to_date, ts_ms_to_sec
from rotkehlchen.utils.mixins.enums import DBIntEnumMixIn

if TYPE_CHECKING:
    from more_itertools import peekable

    from rotkehlchen.accounting.pot import AccountingPot
    from rotkehlchen.accounting.types import EventAccountingRuleStatus
    from rotkehlchen.db.constants import HistoryMappingState
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.asset_movement import AssetMovementExtraData


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def get_event_direction(
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        location: LocationIdentifier | None = None,
        for_balance_tracking: bool = False,
        for_movement_matching: bool = False,
) -> EventDirection | None:
    """
    Get direction based on type, subtype.

    If the combination of type/subtype is invalid return `None`.

    If for_balance_tracking or for_movement_matching is True, certain NEUTRAL events that
    affect location-specific balances/matching return IN or OUT instead.

    for_balance_tracking special cases:
    - EXCHANGE_ADJUSTMENT/SPEND & EXCHANGE_ADJUSTMENT/RECEIVE -> NEUTRAL
    - DEPOSIT/DEPOSIT_ASSET -> IN
    - WITHDRAWAL/REMOVE_ASSET -> OUT
    - DEPOSIT/DEPOSIT_TO_PROTOCOL -> OUT
    - WITHDRAWAL/WITHDRAW_FROM_PROTOCOL -> IN
    - TRANSFER/NONE -> OUT
    - EXCHANGE_TRANSFER/SPEND -> OUT
    - EXCHANGE_TRANSFER/RECEIVE -> IN
    - EXCHANGE_TRANSFER/FEE -> OUT

    for_movement_matching special cases:
    - DEPOSIT/DEPOSIT_ASSET -> OUT
    - WITHDRAWAL/REMOVE_ASSET -> IN
    - all other cases handled the same as for_balance_tracking
    """
    if event_type == HistoryEventType.INFORMATIONAL:
        return EventDirection.NEUTRAL

    try:
        category_mapping = EVENT_CATEGORY_MAPPINGS[event_type][event_subtype]
    except KeyError:
        return None

    if (
        location is not None and
        EXCHANGE in category_mapping and
        location in ALL_SUPPORTED_EXCHANGES
    ):
        direction = category_mapping[EXCHANGE].direction
    else:
        direction = category_mapping[DEFAULT].direction

    if for_balance_tracking or for_movement_matching:
        if event_type == HistoryEventType.EXCHANGE_ADJUSTMENT:
            # The movement amounts already properly indicate the actual balance. These adjustment
            # events are only for accounting.
            return EventDirection.NEUTRAL

        if direction == EventDirection.NEUTRAL:
            if (event_type, event_subtype) == (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_ASSET):  # noqa: E501
                return EventDirection.OUT if for_movement_matching else EventDirection.IN
            if (event_type, event_subtype) == (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REMOVE_ASSET):  # noqa: E501
                return EventDirection.IN if for_movement_matching else EventDirection.OUT
            if (event_type, event_subtype) == (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL):  # noqa: E501
                return EventDirection.OUT
            if (event_type, event_subtype) == (HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL):  # noqa: E501
                return EventDirection.IN
            if (event_type, event_subtype) == (HistoryEventType.TRANSFER, HistoryEventSubType.NONE):  # noqa: E501
                return EventDirection.OUT

            if event_type == HistoryEventType.EXCHANGE_TRANSFER:
                if event_subtype == HistoryEventSubType.SPEND:
                    return EventDirection.OUT
                if event_subtype == HistoryEventSubType.RECEIVE:
                    return EventDirection.IN
                if event_subtype == HistoryEventSubType.FEE:
                    return EventDirection.OUT

    return direction


def is_protocol_liquidation_debt_settlement(event: HistoryBaseEntry) -> bool:
    """Return True for Compound v3 protocol-settled liquidation debt rows.

    Compound v3 has no ERC-20 debt token; ``AbsorbDebt`` synthesizes a base-token
    ``SPEND/PAYBACK_DEBT`` event tagged with ``extra_data={'is_liquidation': True}`` even though
    the protocol settles the debt from seized collateral rather than transferring the base token
    out of the borrower's wallet. Legacy Compound v3 liquidation rows decoded before
    ``extra_data`` was populated are matched via their notes suffix.

    Aave v1/v2/v3 also tag liquidation ``SPEND/PAYBACK_DEBT`` events with
    ``extra_data={'is_liquidation': True}``, but those mutate real on-chain ERC-20 outflows of
    wallet-held aTokens or debt tokens and must continue updating wallet balances and lots.
    """
    if (
        event.event_type != HistoryEventType.SPEND or
        event.event_subtype != HistoryEventSubType.PAYBACK_DEBT
    ):
        return False

    is_legacy_compound_v3_note = (
        event.notes is not None and
        event.notes.endswith('in a Compound v3 liquidation')
    )
    if hasattr(event, 'counterparty'):
        return (
            event.counterparty == CPT_COMPOUND_V3 and (
                (event.extra_data or {}).get('is_liquidation') is True or
                is_legacy_compound_v3_note
            )
        )

    return is_legacy_compound_v3_note


HISTORY_EVENT_DB_TUPLE_WRITE = tuple[
    int,            # entry type
    str,            # group_identifier
    int,            # sequence_index
    int,            # timestamp
    str,            # location
    str | None,     # location label
    str,            # asset
    str,            # amount
    str | None,     # notes
    str,            # type
    str,            # subtype
    str | None,     # extra_data
]


class HistoryBaseEntryType(DBIntEnumMixIn):
    """Type of a history entry. Value(int) is written/read into/from the DB

    Order matters here as the value is written in the DB, and the value is an int.
    """
    HISTORY_EVENT = auto()
    EVM_EVENT = auto()
    ETH_WITHDRAWAL_EVENT = auto()
    ETH_BLOCK_EVENT = auto()
    ETH_DEPOSIT_EVENT = auto()
    ASSET_MOVEMENT_EVENT = auto()
    SWAP_EVENT = auto()
    EVM_SWAP_EVENT = auto()
    SOLANA_EVENT = auto()
    SOLANA_SWAP_EVENT = auto()
    BITCOIN_EVENT = auto()
    BANK_TRANSACTION_EVENT = auto()


T = TypeVar('T', bound='HistoryBaseEntry')
ExtraDataType = TypeVar('ExtraDataType', bound='dict[str, Any] | AssetMovementExtraData | None')


class HistoryBaseEntryData[
        ExtraDataType: 'dict[str, Any] | AssetMovementExtraData | None',
](TypedDict):
    group_identifier: str
    sequence_index: int
    timestamp: TimestampMS
    location: LocationIdentifier
    event_type: HistoryEventType
    event_subtype: HistoryEventSubType
    asset: Asset
    amount: FVal
    location_label: str | None
    notes: str | None
    identifier: int | None
    extra_data: ExtraDataType | None


class HistoryBaseEntry[
        ExtraDataType: 'dict[str, Any] | AssetMovementExtraData | None',
](AccountingEventMixin, ABC):
    """
    Intended to be the base class for all types of event. All trades, deposits,
    swaps etc. are going to be made up of multiple such entries.
    """

    def __init__(
            self,
            group_identifier: str,
            sequence_index: int,
            timestamp: TimestampMS,
            location: LocationIdentifier,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            asset: Asset,
            amount: FVal,
            location_label: str | None = None,
            notes: str | None = None,
            identifier: int | None = None,
            extra_data: ExtraDataType | None = None,
    ) -> None:
        """
        - `group_identifier`: the identifier shared between related events
        - `sequence_index`: When this event is executed relative to other related events
        - `location_label`: a string field that allows to provide more information about
           the location. When we use this structure in blockchains, it is used to specify
           user address. For exchange events it's the exchange name assigned by the user
        - `extra_data`: Contains event specific extra data. Optional, only for events that
           need to keep extra information such as the CDP ID of a makerdao vault etc.
        """
        self.group_identifier = group_identifier
        self.sequence_index = sequence_index
        self.timestamp = timestamp
        self.location = location
        self.event_type = event_type
        self.event_subtype = event_subtype
        self.asset = asset
        self.amount = amount
        self.location_label = location_label
        self.notes = notes
        self.identifier = identifier
        self.extra_data = extra_data

        # Check that the received event type and subtype is a valid combination
        if __debug__:  # noqa: SIM102
            if (
                (std_mapping := EVENT_CATEGORY_MAPPINGS.get(self.event_type)) is None or
                std_mapping.get(self.event_subtype) is None
            ):
                raise AssertionError(
                    f'Unexpected event type and subtype pair provided: '
                    f'{self.event_type}, {self.event_subtype}',
                )

    def __eq__(self, other: object) -> bool:
        """Base equality check. for all HistoryBaseEntry and their subclasses

        We use type() check and not isinstance() since we want to be sure the class of the
        object is also correct and different subclasses with same other attributes are not equal.
        """
        if self is other:
            return True

        if type(self) is not type(other):  # pylint: disable=unidiomatic-typecheck
            return False

        return (
            self.group_identifier == other.group_identifier and
            self.sequence_index == other.sequence_index and
            self.timestamp == other.timestamp and
            self.location == other.location and
            self.event_type == other.event_type and
            self.event_subtype == other.event_subtype and
            self.asset == other.asset and
            self.amount == other.amount and
            self.location_label == other.location_label and
            self.notes == other.notes and
            self.identifier == other.identifier and
            self.extra_data == other.extra_data
        )

    def _history_base_entry_repr_fields(self) -> list[str]:
        """Returns a list of printable fields"""
        return [
            f'{self.group_identifier=}',
            f'{self.sequence_index=}',
            f'{self.timestamp=}',
            f'{self.location=}',
            f'{self.event_type=}',
            f'{self.event_subtype=}',
            f'{self.asset=}',
            f'{self.amount=}',
            f'{self.location_label=}',
            f'{self.notes=}',
            f'{self.identifier=}',
            f'{self.extra_data=}',
        ]

    def _serialize_base_tuple_for_db(self) -> tuple[str, str, HISTORY_EVENT_DB_TUPLE_WRITE]:
        return (
            (
                'history_events(entry_type, group_identifier, sequence_index,'
                'timestamp, location, location_label, asset, amount, notes,'
                'type, subtype, extra_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
            ), (
                'UPDATE history_events SET entry_type=?, group_identifier=?, '
                'sequence_index=?, timestamp=?, location=?, location_label=?, asset=?, '
                'amount=?, notes=?, type=?, subtype=?, extra_data=?'
            ), (
                self.entry_type.value,
                self.group_identifier,
                self.sequence_index,
                self.timestamp,
                self.location,
                self.location_label,
                self.asset.identifier,
                str(self.amount),
                self._notes_for_db(),
                self.event_type.serialize(),
                self.event_subtype.serialize(),
                json.dumps(self.extra_data) if self.extra_data else None,
            ))

    @staticmethod
    def deserialize_extra_data(entry: tuple, extra_data: str | None) -> ExtraDataType | None:
        """Deserialize a history event's extra_data json from the db.
        Args:
            entry (tuple): event entry from the db to be logged on error
            extra_data (str | None): extra data to be deserialized
        Returns the extra data in a dict or None on error."""
        if extra_data is None:
            return None

        try:
            return json.loads(extra_data)
        except json.JSONDecodeError as e:
            log.error(
                f'Failed to read extra_data when reading history entry '
                f'{entry} from the DB due to {e!s}. Setting it to null',
            )
            return None

    @staticmethod
    def deserialize_asset(
            asset_id: str,
            asset_cache: dict[str, Asset] | None = None,
    ) -> Asset:
        """Resolve and validate an asset identifier, reusing a per-query cache when provided."""
        if asset_cache is not None and (cached := asset_cache.get(asset_id)) is not None:
            return cached

        asset = Asset(asset_id).check_existence()
        if asset_cache is not None:
            asset_cache[asset_id] = asset
        return asset

    @abstractmethod
    def serialize_for_db(self) -> tuple:
        """Serialize the event for writing to DB.
        May contain multiple tuples, one for each DB table

        Each tuple is comprised of three entries. The insert sqlite
        statement, the update sqlie statement and the binding data."""

    @classmethod
    @abstractmethod
    def deserialize_from_db(
            cls: type[T],
            entry: tuple,
            asset_cache: dict[str, Asset] | None = None,
    ) -> T:
        """
        Deserialize a DB tuple to a proper class object.

        May raise:
        - DeserializationError
        - UnknownAsset
        """

    @property
    @abstractmethod
    def entry_type(self) -> HistoryBaseEntryType:
        """The event category for this event"""

    def get_type_identifier(self, **kwargs: Any) -> int:  # pylint: disable=unused-argument
        """Get the type identifier for this event. Subclasses may accept additional arguments"""
        return get_event_type_identifier(
            event_type=self.event_type,
            event_subtype=self.event_subtype,
        )

    def get_accounting_rule_key(self) -> int:
        """Returns the unique key used for event-specific accounting rules."""
        return hash(self.identifier)

    def serialize(self) -> dict[str, Any]:
        """Serialize the event alone for api"""
        serialized_data = {
            'timestamp': self.timestamp,
            'event_type': self.event_type.serialize(),
            'event_subtype': self.event_subtype.serialize_or_none(),
            'location': str(self.location),
            'location_label': self.location_label,
            'asset': self.asset.identifier,
            'amount': str(self.amount),
            'identifier': self.identifier,
            'entry_type': self.entry_type.serialize(),
            'group_identifier': self.group_identifier,
            'sequence_index': self.sequence_index,
            'extra_data': self.extra_data,
        }
        if (auto_notes := self.auto_notes()) is not None:
            serialized_data['auto_notes'] = auto_notes
        if (user_notes := self._user_notes(auto_notes)) is not None:
            serialized_data['user_notes'] = user_notes
        return serialized_data

    def auto_notes(self) -> str | None:
        """The notes rotki can regenerate for this event from its other fields, or None if
        the event kind has none. Subclasses extend this with their kinds, see auto_notes.py.

        Such notes are not stored. They are rebuilt at serialization, and an event whose
        notes equal them is written to the DB with a NULL notes column. The frontend shows
        the stored notes when present and falls back to these.

        May raise UnknownAsset for an event whose asset does not exist, since the symbol is
        part of most templates.
        """
        return None

    def notes_or_auto(self) -> str | None:
        """The stored notes, falling back to the auto generated ones"""
        return self.notes if self.notes is not None else self.auto_notes()

    def _user_notes(self, auto_notes: str | None) -> str | None:
        """The notes that are not the given auto generated ones: user edited or extended by a
        decoder. Those are the only notes stored in the DB and shown as user notes, so an
        event serializes the same whether it was decoded in memory or read from the DB.
        """
        return None if self.notes == auto_notes else self.notes

    def _notes_for_db(self) -> str | None:
        """Notes as written to the DB: NULL when they equal the auto generated ones, since
        those are rebuilt on demand. An asset that does not exist keeps the notes as is, and
        the write itself then fails on the foreign key as it always did.
        """
        if self.notes is None:
            return None

        try:
            auto_notes = self.auto_notes()
        except UnknownAsset:
            return self.notes

        return self._user_notes(auto_notes)

    def serialize_for_csv(
            self,
            fiat_value: FVal,
            settings: DBSettings,
            location_path: str,
    ) -> dict[str, Any]:
        """Serialize event data for CSV export.

        This method serializes event data, adding 'amount' and 'fiat_value'
        right after the 'asset' and the display path of the location right after
        'location' in the serialized dictionary. Note that 'fiat_value' is not in USD
        but in the user-selected currency.
        """
        new_dict: dict[str, Any] = {}
        entry = self.serialize()
        entry['timestamp'] = timestamp_to_date(
            ts_ms_to_sec(entry['timestamp']),
            formatstr=settings.date_display_format,
            treat_as_local=settings.display_date_in_localtime,
        )
        for key, value in entry.items():
            new_dict[key] = value
            if key == 'asset':
                new_dict['asset_symbol'] = self.asset.symbol_or_name()
                new_dict['amount'] = entry['amount']
                new_dict['fiat_value'] = fiat_value

            if key == 'sequence_index':
                new_dict['direction'] = self.maybe_get_direction()

            if key == 'location':
                new_dict['location_path'] = location_path

        return new_dict

    def serialize_for_api(
            self,
            mapping_states: dict[int, list[HistoryMappingState]],
            ignored_ids: set[str],
            hidden_event_ids: set[int],
            event_accounting_rule_status: EventAccountingRuleStatus,
            grouped_events_num: int | None = None,
            has_ignored_assets: bool = False,
    ) -> dict[str, Any]:
        """Serialize event and extra flags for api"""
        result: dict[str, Any] = {'entry': self.serialize()}
        if self.should_ignore(ignored_ids=ignored_ids):
            result['ignored_in_accounting'] = True
        if (
            self.identifier is not None and
            (event_states := mapping_states.get(self.identifier)) is not None
        ):
            result['states'] = [x.serialize() for x in event_states]
        if self.identifier in hidden_event_ids:
            result['hidden'] = True
        if grouped_events_num is not None:
            result['grouped_events_num'] = grouped_events_num
        if has_ignored_assets:
            result['has_ignored_assets'] = True

        result['event_accounting_rule_status'] = event_accounting_rule_status.serialize()

        return result

    def maybe_get_direction(
            self,
            for_balance_tracking: bool = False,
            for_movement_matching: bool = False,
    ) -> EventDirection | None:
        return get_event_direction(
            event_type=self.event_type,
            event_subtype=self.event_subtype,
            location=self.location,
            for_balance_tracking=for_balance_tracking,
            for_movement_matching=for_movement_matching,
        )

    @classmethod
    def _deserialize_base_history_data(cls, data: dict[str, Any]) -> HistoryBaseEntryData:
        """Deserializes the base history event data to a typed dict

        May raise:
            - DeserializationError
            - UnknownAsset
        """
        try:
            return HistoryBaseEntryData(
                group_identifier=data['group_identifier'],
                sequence_index=data['sequence_index'],
                timestamp=TimestampMS(deserialize_timestamp(data['timestamp'])),
                location=deserialize_location_identifier(data['location']),
                event_type=HistoryEventType.deserialize(data['event_type']),
                event_subtype=HistoryEventSubType.deserialize(data['event_subtype']) if data['event_subtype'] is not None else HistoryEventSubType.NONE,  # noqa: E501
                location_label=deserialize_optional(data['location_label'], str),
                notes=deserialize_optional(data.get('user_notes'), str),
                identifier=deserialize_optional(data['identifier'], int),
                asset=Asset(data['asset']).check_existence(),
                amount=deserialize_fval(
                    value=data['amount'],
                    name='balance amount',
                    location='history base entry',
                ),
                extra_data=data['extra_data'],
            )
        except KeyError as e:
            raise DeserializationError(f'Did not find key {e!s} in event data') from e

    @classmethod
    @abstractmethod
    def deserialize(cls: type[T], data: dict[str, Any]) -> T:
        """Deserializes a dict history base entry to the specific event object.

        May raise:
            - DeserializationError
            - KeyError
            - UnknownAsset
        """

    def __str__(self) -> str:
        return (
            f'{self.event_type} / {self.event_subtype} event at {self.location} and time '
            f'{timestamp_to_date(ts_ms_to_sec(self.timestamp))} using {self.asset}'
        )

    def get_timestamp_in_sec(self) -> Timestamp:
        return ts_ms_to_sec(self.timestamp)

    # -- Methods of AccountingEventMixin
    def should_ignore(self, ignored_ids: set[str]) -> bool:
        return self.group_identifier in ignored_ids

    def get_timestamp(self) -> Timestamp:
        return self.get_timestamp_in_sec()

    def get_identifier(self) -> str:
        assert self.identifier is not None, 'Should never be called without identifier'
        return str(self.identifier)

    def get_assets(self) -> list[Asset]:
        return [self.asset]

    def __hash__(self) -> int:
        if self.identifier is not None:
            return hash(self.identifier)

        return hash((self.group_identifier, self.sequence_index))


class HistoryEvent(HistoryBaseEntry):
    """General history events such as exchange events"""

    def __init__(
            self,
            group_identifier: str,
            sequence_index: int,
            timestamp: TimestampMS,
            location: LocationIdentifier,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            asset: Asset,
            amount: FVal,
            location_label: str | None = None,
            notes: str | None = None,
            identifier: int | None = None,
            extra_data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            group_identifier=group_identifier,
            sequence_index=sequence_index,
            timestamp=timestamp,
            location=location,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=amount,
            location_label=location_label,
            notes=notes,
            identifier=identifier,
            extra_data=extra_data,
        )

    @property
    def entry_type(self) -> HistoryBaseEntryType:
        return HistoryBaseEntryType.HISTORY_EVENT

    def auto_notes(self) -> str | None:
        if self.location == LOCATION_KRAKEN and self.event_type == HistoryEventType.STAKING:
            if self.event_subtype == HistoryEventSubType.REWARD:
                return KRAKEN_STAKING_REWARD_TEMPLATE.format(amount=self.amount, symbol=self.asset.symbol_or_name())  # noqa: E501
            if self.event_subtype == HistoryEventSubType.FEE:
                return KRAKEN_STAKING_FEE_TEMPLATE.format(amount=self.amount, symbol=self.asset.symbol_or_name())  # noqa: E501

        return super().auto_notes()

    def __repr__(self) -> str:
        return f'HistoryEvent({", ".join(self._history_base_entry_repr_fields())})'

    def serialize_for_db(self) -> tuple[tuple[str, str, HISTORY_EVENT_DB_TUPLE_WRITE]]:
        return (self._serialize_base_tuple_for_db(),)

    @classmethod
    def deserialize_from_db(
            cls: type[HistoryEvent],
            entry: tuple,
            asset_cache: dict[str, Asset] | None = None,
    ) -> HistoryEvent:
        """
        May raise:
        - DeserializationError
        - UnknownAsset
        """
        amount = deserialize_fval(entry[7], 'amount', 'history event')
        return cls(
            identifier=entry[0],
            group_identifier=entry[1],
            sequence_index=entry[2],
            timestamp=TimestampMS(entry[3]),
            location=LocationIdentifier(entry[4]),
            location_label=entry[5],
            asset=cls.deserialize_asset(entry[6], asset_cache),
            amount=amount,
            notes=entry[8],
            event_type=HistoryEventType.deserialize(entry[9]),
            event_subtype=HistoryEventSubType.deserialize(entry[10]),
            extra_data=cls.deserialize_extra_data(entry=entry, extra_data=entry[11]),
        )

    @classmethod
    def deserialize(cls: type[HistoryEvent], data: dict[str, Any]) -> HistoryEvent:
        return cls(**cls._deserialize_base_history_data(data))

    # -- Methods of AccountingEventMixin

    @staticmethod
    def get_accounting_event_type() -> AccountingEventType:
        return AccountingEventType.HISTORY_EVENT

    def process(
            self,
            accounting: AccountingPot,
            events_iterator: peekable[AccountingEventMixin],  # pylint: disable=unused-argument
    ) -> int:
        if self.location == LOCATION_KRAKEN and self.event_type == HistoryEventType.STAKING:
            if self.event_subtype != HistoryEventSubType.REWARD:
                return 1  # ignore asset movements between spot and staking

            timestamp = self.get_timestamp_in_sec()
            # This omits every acquisition event of `ETH2` if `eth_staking_taxable_after_withdrawal_enabled`  # noqa: E501
            # setting is set to `True` until ETH2 withdrawals were enabled
            if self.asset == A_ETH2 and accounting.settings.eth_staking_taxable_after_withdrawal_enabled is True and timestamp < SHAPPELA_TIMESTAMP:  # noqa: E501
                return 1

            # otherwise it's kraken staking
            accounting.add_in_event(
                event_type=AccountingEventType.STAKING,
                notes=f'Kraken {self.asset.resolve_to_asset_with_symbol().symbol} staking',
                location=self.location,
                timestamp=timestamp,
                asset=self.asset,
                amount=self.amount,
                taxable=True,
            )
            return 1

        # else let the common logic process the events
        return accounting.events_accountant.process(event=self, events_iterator=events_iterator)


def get_event_type_identifier(
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        counterparty: str | None = None,
        event_id: int | None = None,
) -> int:
    """Returns a unique hash identifier for an event type combination.

    If event_id is provided, uses that directly. Otherwise, combines
    event type, subtype, and counterparty.
    """
    if event_id is not None:
        return hash(event_id)

    key = f'{event_type.serialize()}{event_subtype.serialize()}'
    if counterparty is not None:
        key += counterparty

    return hash(key)
