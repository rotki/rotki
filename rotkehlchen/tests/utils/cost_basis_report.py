"""Shared test builders for history-based PnL report summary and export tests."""
from itertools import groupby
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from rotkehlchen.accounting.cost_basis.report import (
    load_cost_basis_event_rows,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorDetails, ValidatorType
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueSeverity, IssueState
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    CostBasisMethod,
    Eth2PubKey,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash


def make_evm_event(
        timestamp: Timestamp,
        event_type: HistoryEventType,
        amount: str = '1',
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        asset: Asset = A_ETH,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: ChecksumEvmAddress = TEST_ADDR1,
        counterparty: str | None = None,
        notes: str | None = None,
        tx_ref: EVMTxHash | None = None,
        sequence_index: int = 0,
        address: ChecksumEvmAddress | None = None,
) -> EvmEvent:
    """Create an `EvmEvent` with sensible defaults for cost-basis report tests."""
    return EvmEvent(
        tx_ref=make_evm_tx_hash() if tx_ref is None else tx_ref,
        sequence_index=sequence_index,
        timestamp=TimestampMS(timestamp * 1000),
        location=location,
        event_type=event_type,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
        location_label=location_label,
        counterparty=counterparty,
        notes=notes,
        address=address,
    )


def make_swap_events(
        timestamp: Timestamp,
        *,
        spend: tuple[Asset, str],
        receive: tuple[Asset, str],
        fee: tuple[Asset, str] | None = None,
        event_type: HistoryEventType = HistoryEventType.TRADE,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: ChecksumEvmAddress = TEST_ADDR1,
        counterparty: str | None = None,
        tx_ref: EVMTxHash | None = None,
        sequence_start: int = 0,
) -> list[EvmEvent]:
    """Create a 2- or 3-leg EVM swap event group sharing a single `tx_ref`."""
    resolved_tx_ref = make_evm_tx_hash() if tx_ref is None else tx_ref
    legs: list[tuple[HistoryEventSubType, Asset, str]] = [
        (HistoryEventSubType.SPEND, *spend),
        (HistoryEventSubType.RECEIVE, *receive),
    ]
    if fee is not None:
        legs.append((HistoryEventSubType.FEE, *fee))
    return [
        make_evm_event(
            timestamp=timestamp,
            event_type=event_type,
            event_subtype=subtype,
            amount=amount,
            asset=asset,
            location=location,
            location_label=location_label,
            counterparty=counterparty,
            tx_ref=resolved_tx_ref,
            sequence_index=sequence_start + offset,
        )
        for offset, (subtype, asset, amount) in enumerate(legs)
    ]


def add_accounting_rule(
        database: DBHandler,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        counterparty: str | None = None,
        taxable: bool = True,
        count_cost_basis_pnl: bool = True,
        count_entire_amount_spend: bool = False,
        accounting_treatment: TxAccountingTreatment | None = None,
        event_ids: list[int] | None = None,
) -> int:
    """Insert an accounting rule with no linked settings and return its rule id."""
    return DBAccountingRules(database).add_accounting_rule(
        event_type=event_type,
        event_subtype=event_subtype,
        counterparty=counterparty,
        event_ids=event_ids,
        rule=BaseEventSettings(
            taxable=taxable,
            count_cost_basis_pnl=count_cost_basis_pnl,
            count_entire_amount_spend=count_entire_amount_spend,
            accounting_treatment=accounting_treatment,
        ),
        links={},
    )


def add_nontaxable_receive_rule(database: DBHandler) -> int:
    """Insert a default non-taxable `RECEIVE/NONE` rule and return its rule id."""
    return add_accounting_rule(
        database=database,
        event_type=HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )


def insert_data_issue(
        database: DBHandler,
        *,
        kind: IssueKind,
        location: str,
        ts_start: Timestamp,
        location_label: str = '',
        protocol: str = '',
        asset: str = '',
        event_identifier: int | None = None,
        state: IssueState = IssueState.OPEN,
        severity: IssueSeverity = IssueSeverity.WARNING,
        ts_end: Timestamp | None = None,
        payload_json: str = '{}',
) -> None:
    """Insert a `data_issues` row with `ts_end` defaulting to `ts_start`."""
    resolved_ts_end = ts_start if ts_end is None else ts_end
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO data_issues('
            'kind, location, location_label, protocol, asset, event_identifier, '
            'ts_start, ts_end, severity, state, payload_json, created_at'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                kind.value,
                location,
                location_label,
                protocol,
                asset,
                event_identifier,
                ts_start * 1000,
                resolved_ts_end * 1000,
                severity.value,
                state.value,
                payload_json,
                ts_start,
            ),
        )


def add_eth2_validators(
        database: DBHandler,
        *,
        validator_indices: Sequence[int] = (42,),
        withdrawal_address: ChecksumEvmAddress = TEST_ADDR1,
        validator_type: ValidatorType = ValidatorType.DISTRIBUTING,
        ownership_proportion: FVal = ONE,
        activation_timestamp: Timestamp | None = None,
        add_account: bool = True,
) -> None:
    """Register ETH2 validators via `DBEth2` and optionally track their withdrawal address."""
    validators = [
        ValidatorDetails(
            validator_index=validator_index,
            public_key=Eth2PubKey(f'0x{validator_index:096x}'),
            validator_type=validator_type,
            ownership_proportion=ownership_proportion,
            withdrawal_address=withdrawal_address,
            activation_timestamp=activation_timestamp,
        )
        for validator_index in validator_indices
    ]
    with database.user_write() as write_cursor:
        if add_account:
            database.add_blockchain_accounts(
                write_cursor=write_cursor,
                account_data=[
                    BlockchainAccountData(
                        chain=SupportedBlockchain.ETHEREUM,
                        address=withdrawal_address,
                    ),
                ],
            )
        DBEth2(database).add_or_update_validators(
            write_cursor=write_cursor,
            validators=validators,
        )


def assert_preloaded_parity(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        summary: dict[str, Any],
        *,
        unprocessed_from_ts: TimestampMS | None = None,
) -> None:
    """Verify `query_pnl_report_summary` with preloaded rows/settings/rules matches `summary`."""
    with database.conn.read_snapshot_ctx() as cursor:
        preloaded = query_pnl_report_summary(
            database=database,
            filter_query=filter_query,
            cursor=cursor,
            settings=database.get_settings(cursor),
            rule_resolver=CostBasisRules(database, cursor=cursor),
            rows=load_cost_basis_event_rows(cursor=cursor, filter_query=filter_query),
            unprocessed_from_ts=unprocessed_from_ts,
        )
    assert preloaded == summary


def process_event_batches(
        database: DBHandler,
        events: Sequence[HistoryBaseEntry],
        incremental: bool,
) -> None:
    """Insert chronological events together or resume from a checkpoint after each timestamp."""
    writer = DBHistoryEvents(database)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        batches = groupby(events, key=lambda e: e.timestamp if incremental else None)
        for timestamp, batch in batches:
            with database.user_write() as cursor:
                for event in batch:
                    event.identifier = writer.add_history_event(cursor, event)
            assert process_historical_balances(
                database, database.msg_aggregator, from_ts=timestamp,
            )
            assert process_cost_basis(database, database.msg_aggregator)


def run_cost_basis(
        database: DBHandler,
        events: Sequence[HistoryBaseEntry] = (),
        price_map: (
            Mapping[tuple[Asset, Timestamp], int | str | FVal | None] |
            Callable[[Asset, Asset, Timestamp], Price] |
            None
        ) = None,
        method: CostBasisMethod | None = None,
        *,
        on_checkpoint_restored: Callable[[TimestampMS], None] | None = None,
        **settings: Any,
) -> list[int]:
    """Optionally update settings, insert `events`, and run cost basis with mocked prices.

    `price_map` may be either a `(asset, timestamp) -> price | None` mapping (where missing/`None`
    raises `NoPriceForGivenTimestamp`) or a direct `query_historical_price` callable.
    Settings are updated only when `method` or `**settings` are provided.
    """
    if method is not None:
        settings['cost_basis_method'] = method

    ids: list[int] = []
    if len(settings) > 0 or len(events) > 0:
        with database.user_write() as write_cursor:
            if len(settings) > 0:
                database.set_settings(write_cursor, ModifiableDBSettings(**settings))
            events_db = DBHistoryEvents(database)
            for event in events:
                eid = events_db.add_history_event(write_cursor=write_cursor, event=event)
                assert eid is not None
                ids.append(eid)

    if callable(price_map):
        def query_historical_price(
                from_asset: Asset,
                to_asset: Asset,
                timestamp: Timestamp,
        ) -> Price:
            return price_map(from_asset, to_asset, timestamp)
    else:
        prices = {} if price_map is None else dict(price_map)

        def query_historical_price(
                from_asset: Asset,
                to_asset: Asset,
                timestamp: Timestamp,
        ) -> Price:
            val = prices.get((from_asset, timestamp))
            if val is None:
                raise NoPriceForGivenTimestamp(
                    from_asset=from_asset,
                    to_asset=to_asset,
                    time=timestamp,
                )
            return Price(FVal(val))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(
            database, database.msg_aggregator, on_checkpoint_restored=on_checkpoint_restored,
        ) is True

    return ids
