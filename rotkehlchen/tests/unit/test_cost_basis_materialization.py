import csv
import itertools
import json
import tempfile
import threading
from dataclasses import replace
from decimal import localcontext
from typing import TYPE_CHECKING, Any, Final, Literal
from unittest.mock import MagicMock, patch

import pytest
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.cost_basis.eth2 import validator_eth2_bucket
from rotkehlchen.accounting.cost_basis.export import export_pnl_report
from rotkehlchen.accounting.cost_basis.liquidity_pools import (
    allocate_proportional_total,
    group_liquidity_pool_operations,
)
from rotkehlchen.accounting.cost_basis.lots import BasisSource, BucketLots
from rotkehlchen.accounting.cost_basis.matched_transfers import (
    _MATCH_CACHE,
    get_collections_stale_from_ts,
    get_global_collections_revision,
    load_asset_movement_matches,
)
from rotkehlchen.accounting.cost_basis.pnl import (
    get_unprocessed_from_ts,
    query_events_cost_basis,
    query_realized_pnl,
)
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    PnlExportFile,
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.cost_basis.swap_lookahead import (
    IgnoredAwarePairLookup,
    can_start_pair,
)
from rotkehlchen.api.rest import RestAPI
from rotkehlchen.api.services.assets import AssetsService
from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset, CryptoAsset, EvmToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.spam_assets import update_spam_assets
from rotkehlchen.assets.types import AssetType
from rotkehlchen.assets.utils import get_or_create_evm_token, get_or_create_solana_token
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.constants import SHAPPELA_TIMESTAMP
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import CPT_EIGENLAYER
from rotkehlchen.chain.ethereum.modules.ens.constants import CPT_ENS
from rotkehlchen.chain.ethereum.modules.eth2.constants import CPT_ETH2
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorDetails, ValidatorType
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import (
    CPT_HARVEST_FINANCE,
    FARM_TOKEN_ID,
    HARVEST_AUTO_STAKE,
)
from rotkehlchen.chain.ethereum.modules.liquity.constants import CPT_LIQUITY, LIQUITY_TROVE_OWNER
from rotkehlchen.chain.ethereum.modules.makerdao.constants import CPT_VAULT
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.evm.manual_price_nfts import CIRCLES_HUB, GNOSIS_POAP
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.concurrency import TaskCancelledError
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import (
    A_BTC,
    A_DAI,
    A_ETH,
    A_ETH2,
    A_EUR,
    A_GRT,
    A_GRT_ARB,
    A_MKR,
    A_SAI,
    A_USD,
    A_USDC,
    A_USDT,
    A_WETH,
    A_XDAI,
)
from rotkehlchen.constants.timing import DAY_IN_SECONDS, SAI_DAI_MIGRATION_TS
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.connections import DBConnections
from rotkehlchen.db.constants import (
    COST_BASIS_CALCULATION_VERSION,
    HISTORICAL_BALANCES_CALCULATION_VERSION,
    HISTORY_MAPPING_KEY_STATE,
    HistoryEventLinkType,
    HistoryMappingState,
    UpdateType,
)
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.liquidity_pools import DBLiquidityPools
from rotkehlchen.db.settings import DBSettings, ModifiableDBSettings
from rotkehlchen.db.updates import RotkiDataUpdater
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, StaleHistoryError, remote_error_for_status
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.externalapis.hyperliquid import HyperliquidAPI
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import MANUAL_PRICE_CHANGES_RETENTION_MS, GlobalDBHandler
from rotkehlchen.globaldb.utils import set_token_spam_protocol
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.diagnostics import get_accounting_health, trace_bucket
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.types import DataIssueFilters
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import HistoricalOracleState, PriceHistorian
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BINANCE,
    LOCATION_BITCOIN,
    LOCATION_COINBASE,
    LOCATION_ETHEREUM,
    LOCATION_GNOSIS,
    LOCATION_HYPERLIQUID,
    LOCATION_KRAKEN,
    LOCATION_OPTIMISM,
)
from rotkehlchen.rotkehlchen import Rotkehlchen
from rotkehlchen.tasks.cost_basis import (
    COST_BASIS_PROCESSING_RETRY,
    COST_BASIS_RATE_LIMIT_RETRY,
    _CostBasisPass,
    _partition_group_slices,
    _PreparedEvents,
    _process_cost_basis,
    _Rules,
    get_cost_basis_stalled_info,
    process_balances_and_cost_basis,
    process_cost_basis,
)
from rotkehlchen.tasks.events import (
    MANUALLY_MATCHABLE_ASSET_MAP,
    MATCHED_ASSET_MOVEMENT_KEY,
    SKY_ASSET,
    _get_assets_in_collection,
    update_asset_movement_matched_event,
)
from rotkehlchen.tasks.historical_balances import Bucket, process_historical_balances
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.tests.utils.cost_basis_report import (
    make_evm_event,
    process_event_batches,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
    make_solana_address,
)
from rotkehlchen.tests.utils.hyperliquid import query_history_events
from rotkehlchen.types import (
    ApiKey,
    ApiSecret,
    CacheType,
    ChainID,
    CostBasisMethod,
    Eth2PubKey,
    ExchangeAuthCredentials,
    LiquidityPoolProfitCalculationMethod,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.asset_movement import AssetMovementExtraData
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash


# Base timestamp well above 86400 so Windows datetime.fromtimestamp(ts).astimezone()
# does not fail with EINVAL (python/cpython#107078).
BASE_TS: Final = 1_700_000_000
# The price of ETH at each second offset from BASE_TS the tests place an event at.
ETH_PRICES: Final = {
    BASE_TS + second: price
    for second, price in {
        1: 1000, 2: 3000, 3: 2000, 4: 4000, 5: 5000, 6: 1200, 7: 1500, 8: 1700,
    }.items()
}
ROW_COLUMNS: Final = (
    'event_identifier, location_label, asset, direction, lot_created_id, basis_per_unit, '
    'basis_source, lots_consumed_json, realized_pnl, basis_removed, post_spend_basis_remaining, '
    'method'
)


def _ts(at: int) -> Timestamp:
    return Timestamp(BASE_TS + at)


def _ts_ms(at: int) -> TimestampMS:
    return TimestampMS((BASE_TS + at) * 1000)


@pytest.fixture(name='queried_prices')
def fixture_queried_prices() -> Iterator[list[tuple[str, Timestamp]]]:
    """Price ETH by ETH_PRICES, DAI and USD at 1, nothing else. Yields the queries made."""
    queried: list[tuple[str, Timestamp]] = []

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        queried.append((from_asset.identifier, timestamp))
        if from_asset == A_ETH:
            return Price(FVal(ETH_PRICES[timestamp]))
        if from_asset in (A_DAI, A_USD):
            return Price(FVal(1))
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        yield queried


def _event(
        at: int,
        amount: str,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        location_label: ChecksumEvmAddress = TEST_ADDR1,
        asset: Asset = A_ETH,
        tx_ref: EVMTxHash | None = None,
        sequence_index: int = 0,
        address: ChecksumEvmAddress | None = None,
        counterparty: str | None = None,
        location: LocationIdentifier = LOCATION_ETHEREUM,
) -> EvmEvent:
    return EvmEvent(
        tx_ref=make_evm_tx_hash() if tx_ref is None else tx_ref,
        sequence_index=sequence_index,
        timestamp=_ts_ms(at),
        location=location,
        event_type=event_type,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
        location_label=location_label,
        address=address,
        counterparty=counterparty,
    )


def _asset_movement(
        unique_id: str,
        at: int | None = None,
        *,
        timestamp: TimestampMS | None = None,
        location: LocationIdentifier = LOCATION_KRAKEN,
        location_label: str | None = None,
        event_subtype: Literal[
            HistoryEventSubType.RECEIVE,
            HistoryEventSubType.SPEND,
            HistoryEventSubType.FEE,
        ] = HistoryEventSubType.SPEND,
        asset: Asset = A_ETH,
        amount: str | int = 1,
        extra_data: AssetMovementExtraData | None = None,
) -> AssetMovement:
    assert (at is not None) ^ (timestamp is not None)
    return AssetMovement(
        unique_id=unique_id,
        timestamp=_ts_ms(at) if at is not None else timestamp,  # type: ignore[arg-type]
        location=location,
        location_label=location.capitalize() if location_label is None else location_label,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
        extra_data=extra_data,
    )


def _match(
        database: DBHandler,
        movement_id: int | str,
        other_id: int | str,
        *,
        is_deposit: bool,
) -> dict[int, HistoryBaseEntry]:
    """Load persisted events and link `movement_id` to `other_id` as a matched transfer."""
    events_db = DBHistoryEvents(database)
    with database.conn.read_ctx() as cursor:
        loaded = {
            ev.identifier: ev
            for ev in events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(),
            )
            if ev.identifier is not None
        }
    movement = loaded[int(movement_id)]
    assert isinstance(movement, AssetMovement)
    update_asset_movement_matched_event(
        events_db=events_db,
        asset_movement=movement,
        fee_event=None,
        matched_event=loaded[int(other_id)],
        is_deposit=is_deposit,
    )
    return loaded


def _add_rule(
        database: DBHandler,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        counterparty: str | None = None,
        taxable: bool = True,
        count_entire_amount_spend: bool = False,
        count_cost_basis_pnl: bool = True,
        accounting_treatment: TxAccountingTreatment | None = None,
        event_ids: list[int] | None = None,
) -> None:
    DBAccountingRules(database).add_accounting_rule(
        event_type=event_type,
        event_subtype=event_subtype,
        counterparty=counterparty,
        rule=BaseEventSettings(
            taxable=taxable,
            count_entire_amount_spend=count_entire_amount_spend,
            count_cost_basis_pnl=count_cost_basis_pnl,
            accounting_treatment=accounting_treatment,
        ),
        links={},
        event_ids=event_ids,
    )


def _process(
        database: DBHandler,
        events: Sequence[HistoryBaseEntry],
        method: CostBasisMethod,
        **settings: Any,
) -> list[str]:
    """Add the events and process the cost basis.

    Plain spends realize the difference to their basis and trades are swaps, as by the rules
    that rotki ships. Returns the identifiers of the events, as the lots they create are named.
    """
    _add_rule(database, HistoryEventType.SPEND)
    _add_rule(
        database=database,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor,
            ModifiableDBSettings(cost_basis_method=method, **settings),
        )
        identifiers = [
            str(DBHistoryEvents(database).add_history_event(write_cursor=write_cursor, event=event))  # noqa: E501
            for event in events
        ]

    assert process_cost_basis(database, database.msg_aggregator) is True
    return identifiers


def _rows(database: DBHandler, columns: str = ROW_COLUMNS) -> list[tuple[Any, ...]]:
    with database.conn.read_ctx() as cursor:
        return cursor.execute(
            f'SELECT {columns} FROM event_cost_basis ORDER BY timestamp, sequence_index, id',
        ).fetchall()


def _spend_row(
        database: DBHandler,
        identifier: str,
) -> tuple[list[tuple[str, FVal]], FVal, FVal, FVal]:
    """The (lot, amount) pairs a spend consumed, its PnL, and the basis removed and remaining."""
    with database.conn.read_ctx() as cursor:
        lots, pnl, removed, remaining = cursor.execute(
            'SELECT lots_consumed_json, realized_pnl, basis_removed, post_spend_basis_remaining '
            'FROM event_cost_basis WHERE event_identifier=? AND direction=?',
            (identifier, 'spend'),
        ).fetchone()

    return (
        [
            (lot['lot_id'], FVal(lot['amount_consumed']))
            for lot in json.loads(lots)
            if 'lot_id' in lot
        ],
        FVal(pnl),
        FVal(removed),
        FVal(remaining),
    )


def _three_lots_and_a_spend() -> list[EvmEvent | HistoryEvent]:
    """Lots of 1 ETH bought at 1000, 3000 and 2000, and then 1.5 ETH spent at 4000."""
    return [
        _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=3, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=4, amount='1.5', event_type=HistoryEventType.SPEND),
    ]


@pytest.mark.parametrize(('method', 'consumed', 'pnl', 'removed', 'remaining'), [
    (CostBasisMethod.FIFO, [(0, '1'), (1, '0.5')], 3500, 2500, 3500),
    (CostBasisMethod.LIFO, [(2, '1'), (1, '0.5')], 2500, 3500, 2500),
    (CostBasisMethod.HIFO, [(1, '1'), (2, '0.5')], 2000, 4000, 2000),
    (CostBasisMethod.ACB, [(0, '1'), (1, '0.5')], 3000, 3000, 3000),
])
@pytest.mark.usefixtures('queried_prices')
def test_spend_consumes_lots_in_method_order(
        database: DBHandler,
        method: CostBasisMethod,
        consumed: list[tuple[int, str]],
        pnl: int,
        removed: int,
        remaining: int,
) -> None:
    identifiers = _process(database=database, method=method, events=_three_lots_and_a_spend())
    assert _rows(database)[:3] == [(
        int(identifier), TEST_ADDR1, 'ETH', 'receive', identifier, price, 'price_oracle',
        None, None, None, None, method.serialize(),
    ) for identifier, price in zip(identifiers[:3], ('1000', '3000', '2000'), strict=True)]
    assert _spend_row(database, identifiers[3]) == (
        [(identifiers[idx], FVal(amount)) for idx, amount in consumed],
        FVal(pnl),
        FVal(removed),
        FVal(remaining),
    )


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize(('location_label', 'address', 'counterparty'), [
    (TEST_ADDR1, TEST_ADDR2, None),
    (TEST_ADDR2, TEST_ADDR1, CPT_EIGENLAYER),
])
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_transfer_between_owned_accounts_keeps_the_lot(
        database: DBHandler,
        method: CostBasisMethod,
        location_label: ChecksumEvmAddress,
        address: ChecksumEvmAddress,
        counterparty: str | None,
) -> None:
    received, transferred, spent = _process(database=database, method=method, events=[
        _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
        _event(
            at=6,
            amount='2',
            event_type=HistoryEventType.TRANSFER,
            location_label=location_label,
            address=address,
            counterparty=counterparty,
        ),
        _event(at=7, amount='1', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2),
    ])
    assert _spend_row(database, transferred) == (
        [(received, FVal(2))],
        FVal(0),  # moving the asset realizes nothing
        FVal(2000),
        FVal(2000 if method in (
            CostBasisMethod.FRANCE, CostBasisMethod.CANADA, CostBasisMethod.UK,
        ) else 0),
    )
    assert _rows(
        database=database,
        columns='location_label, direction, lot_created_id, basis_per_unit, basis_source',
    )[2] == (TEST_ADDR2, 'receive', received, '1000', 'transfer_in')
    assert _spend_row(database, spent) == ([(received, FVal(1))], FVal(500), FVal(1000), FVal(1000))  # noqa: E501


@pytest.mark.parametrize(('method', 'expected_basis'), [
    (CostBasisMethod.FIFO, 1000),
    (CostBasisMethod.LIFO, 3000),
    (CostBasisMethod.HIFO, 3000),
    (CostBasisMethod.ACB, 2000),
])
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize(('sold', 'received'), [('1', '1'), ('0.5', '0.99'), ('1', '0.99')])
def test_global_sale_during_matched_transfer(
        database: DBHandler,
        method: CostBasisMethod,
        expected_basis: int,
        sold: str,
        received: str,
) -> None:
    """A fee on arrival reduces quantity without hiding lots during the transfer."""
    events = _init_cost_basis_db(database, method=method)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        _add_evm_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE)
        move = _add_asset_movement(cursor, events, at=3, event_subtype=HistoryEventSubType.SPEND)
        sale = _add_evm_event(
            cursor, events, at=4, event_type=HistoryEventType.SPEND, amount=sold,
        )
        arrival = _add_evm_event(
            cursor, events, at=5, event_type=HistoryEventType.RECEIVE, amount=received,
        )
        remainder = None
        if FVal(sold) < FVal(received):
            remainder = _add_evm_event(
                cursor, events, at=6, event_type=HistoryEventType.SPEND,
                amount=str(FVal(received) - FVal(sold)),
            )
        last = _add_evm_event(
            cursor, events, at=7, event_type=HistoryEventType.SPEND,
            amount=received if sold == '1' else '1',
        )

    update_asset_movement_matched_event(
        events_db=events, asset_movement=move, fee_event=None, matched_event=arrival,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator)
    first_basis = FVal(expected_basis) * FVal(sold)
    assert _spend_row(database, str(sale.identifier))[2] == first_basis
    total = first_basis
    if remainder is not None:
        remainder_basis = _spend_row(database, str(remainder.identifier))[2]
        if method != CostBasisMethod.ACB:
            assert remainder_basis.is_close(FVal(expected_basis) - first_basis)
        total += remainder_basis
    _, _, removed, remaining = _spend_row(database, str(last.identifier))
    assert (total + removed).is_close(FVal(4000))
    assert remaining == ZERO
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize(('replacement', 'denied'), [(False, '0'), (True, '12')])
def test_canada_matched_transfer_at_window_end(
        database: DBHandler,
        replacement: bool,
        denied: str,
) -> None:
    """A transfer between accounts neither buys a replacement nor reduces ownership in transit."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.CANADA)
    with database.user_write() as cursor:
        _add_exchange_event(
            cursor, events, at=-60 * DAY_IN_SECONDS, event_type=HistoryEventType.RECEIVE,
            amount='10',
        )
        sale = _add_evm_event(cursor, events, at=0, event_type=HistoryEventType.SPEND, amount='5')
        if replacement:
            _add_exchange_event(
                cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount='3',
            )
        move = _add_asset_movement(
            cursor, events, at=30 * DAY_IN_SECONDS, event_subtype=HistoryEventSubType.SPEND,
            amount='8' if replacement else '5',
        )
        receipt = _add_evm_event(
            cursor, events, at=31 * DAY_IN_SECONDS if replacement else 30 * DAY_IN_SECONDS + 1,
            event_type=HistoryEventType.RECEIVE, amount='8' if replacement else '5',
        )

    update_asset_movement_matched_event(
        events_db=events, asset_movement=move, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    run_cost_basis(database, price_map={
        (A_ETH, _ts(-60 * DAY_IN_SECONDS)): 10, (A_ETH, _ts(0)): 6, (A_ETH, _ts(1)): 10,
    })
    assert sale.identifier is not None
    row = query_events_cost_basis(database, [sale.identifier])['entries'][str(sale.identifier)][0]
    assert row['superficial_loss'] == denied
    assert row['realized_pnl'] == str(FVal(denied) - 20)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
def test_global_blocked_destination_replays_withdrawal(
        database: DBHandler,
        checkpoint_interval: int,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding or removing a block in transit changes which lot the next sale consumes."""
    monkeypatch.setattr(
        'rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval,
    )
    events = _init_cost_basis_db(database)
    with database.user_write() as cursor:
        first = _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        second = _add_evm_event(
            cursor, events, at=2, event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2,
        )
        withdrawal = _add_asset_movement(
            cursor, events, at=3, event_subtype=HistoryEventSubType.SPEND,
        )
        receipt = _add_evm_event(cursor, events, at=5, event_type=HistoryEventType.RECEIVE)
        sale = _add_evm_event(
            cursor, events, at=6, event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
        )
    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator)
    original = _rows(database)
    assert _spend_row(database, str(sale.identifier))[0] == [(str(first), FVal(1))]

    with database.user_write() as cursor:
        invalid = _add_evm_event(
            cursor, events, at=4, event_type=HistoryEventType.SPEND, amount='-1',
        )
    assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(sale.identifier)) == (
        [(str(second.identifier), FVal(1))], FVal(-1800), FVal(3000), ZERO,
    )
    assert _rows(database) == _full_rebuild_rows(database)
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM history_events WHERE identifier=?', (invalid.identifier,))
        mark_stale_from_ts(cursor, from_ts=invalid.timestamp, include_balances=False)
    assert process_cost_basis(database, database.msg_aggregator)
    assert _rows(database) == original


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
def test_batch_blocked_destination(
        database: DBHandler,
        monkeypatch: pytest.MonkeyPatch,
        checkpoint_interval: int,
) -> None:
    """A single block invalidates all pending previews, leaving completed matches intact."""
    monkeypatch.setattr(
        'rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval,
    )
    events = _init_cost_basis_db(database)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount='21')
        matches = [(
            _add_asset_movement(cursor, events, at=2, event_subtype=HistoryEventSubType.SPEND),
            _add_evm_event(
                cursor, events, at=3 if i == 0 else 5, event_type=HistoryEventType.RECEIVE,
            ),
        ) for i in range(21)]
        _add_evm_event(cursor, events, at=4, event_type=HistoryEventType.SPEND, amount='-1')
        sale = _add_evm_event(
            cursor, events, at=6, event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
        )
    for withdrawal, receipt in matches:
        update_asset_movement_matched_event(
            events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
            is_deposit=False,
        )
    with patch(
        'rotkehlchen.tasks.cost_basis._process_cost_basis', wraps=_process_cost_basis,
    ) as run:
        assert process_cost_basis(database, database.msg_aggregator)
        assert run.call_count == 2
    assert _spend_row(database, str(sale.identifier))[2:] == (FVal(1000), ZERO)
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_split_transfer_fee_checkpoint(database: DBHandler, method: CostBasisMethod) -> None:
    """A second receipt cannot shrink the first receipt's repriced units after replay."""
    events = _init_cost_basis_db(database, method=method)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount='2')
        withdrawal = _add_asset_movement(
            cursor, events, at=2, event_subtype=HistoryEventSubType.SPEND, amount='2',
        )
        assert withdrawal.identifier is not None
        for at in (3, 4):
            receipt = _add_evm_event(
                cursor, events, at=at, event_type=HistoryEventType.RECEIVE, amount='0.9',
            )
            assert receipt.identifier is not None
            _link_match(cursor, withdrawal.identifier, receipt.identifier)
        sale = _add_evm_event(cursor, events, at=5, event_type=HistoryEventType.SPEND, amount='0.9')  # noqa: E501

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(sale.identifier))[2].is_close(FVal(1000))
    original = _rows(database)
    with database.user_write() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp=?', (_ts_ms(4),),
        ).fetchone() == (None if method == CostBasisMethod.UK else (1,))
        mark_stale_from_ts(cursor, from_ts=_ts_ms(4), include_balances=False)
    assert process_cost_basis(database, database.msg_aggregator)
    assert _rows(database) == original


def test_uk_transfer_fee_with_direct_matches(database: DBHandler) -> None:
    """Charge the missing units once, leaving the full cost of the old holding."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.UK)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=-86400, event_type=HistoryEventType.RECEIVE)
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount='2')
        withdrawal = _add_asset_movement(
            cursor, events, at=2, event_subtype=HistoryEventSubType.SPEND, amount='3',
        )
        receipt = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.RECEIVE, amount='2.9',
        )
        assert withdrawal.identifier is not None and receipt.identifier is not None
        _link_match(cursor, withdrawal.identifier, receipt.identifier)
        matched = _add_evm_event(
            cursor, events, at=4, event_type=HistoryEventType.SPEND, amount='2',
        )
        pooled = _add_evm_event(
            cursor, events, at=86400, event_type=HistoryEventType.SPEND, amount='0.9',
        )
    run_cost_basis(database, price_map={
        (A_ETH, _ts(-86400)): 5, (A_ETH, _ts(1)): 12,
        (A_ETH, _ts(4)): 20, (A_ETH, _ts(86400)): 20,
    })
    assert _spend_row(database, str(matched.identifier))[2:] == (24, 5)
    assert _spend_row(database, str(pooled.identifier))[2:] == (5, ZERO)


def _add_uk_transfer_and_sales(
        cursor: DBCursor,
        events: DBHistoryEvents,
        sales: tuple[str, ...],
) -> list[EvmEvent]:
    _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
    withdrawal = _add_asset_movement(
        cursor, events, at=2, event_subtype=HistoryEventSubType.SPEND,
    )
    receipt = _add_evm_event(
        cursor, events, at=3, event_type=HistoryEventType.RECEIVE, amount='0.99',
    )
    assert withdrawal.identifier is not None and receipt.identifier is not None
    _link_match(cursor, withdrawal.identifier, receipt.identifier)
    return [
        _add_evm_event(cursor, events, at=i, event_type=HistoryEventType.SPEND, amount=qty)
        for i, qty in enumerate(sales, start=4)
    ]


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('days_before', [3, 30, 31])
@pytest.mark.parametrize('sales', [('0.99',), ('0.33', '0.66')])
def test_uk_transfer_fee_exhausts_pool(
        database: DBHandler,
        interval: int,
        days_before: int,
        sales: tuple[str, ...],
) -> None:
    """A 30-day match leaves 0.01 ETH in Section 104, exactly the implicit fee.
    Its cost still belongs to the direct matches sold after the transfer.
    """
    events = _init_cost_basis_db(database, method=CostBasisMethod.UK, main_currency=A_GBP)
    opening, prior = -60 * DAY_IN_SECONDS, -days_before * DAY_IN_SECONDS
    prices = {
        (A_ETH, _ts(opening)): 1000, (A_ETH, _ts(prior)): 1700,
        (A_ETH, _ts(1)): 1200, (A_ETH, _ts(4)): 2000, (A_ETH, _ts(5)): 2000,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        with database.user_write() as cursor:
            _add_exchange_event(cursor, events, at=opening, event_type=HistoryEventType.RECEIVE)
            first = _add_exchange_event(
                cursor, events, at=prior, event_type=HistoryEventType.SPEND,
            )
        run_cost_basis(database, price_map=prices)
        assert _spend_row(database, str(first))[2:] == (1000, ZERO)

        with database.user_write() as cursor:
            sold = _add_uk_transfer_and_sales(cursor, events, sales)
        run_cost_basis(database, price_map=prices)
        first_cost = 1002 if days_before <= 30 else 1000
        assert _spend_row(database, str(first))[2] == first_cost
        for event in sold:
            _, _, cost, _ = _spend_row(database, str(event.identifier))
            assert cost.is_close((2200 - first_cost) * event.amount / FVal('0.99'))
        assert _spend_row(database, str(sold[-1].identifier))[3] == ZERO
        report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
        assert report['report_readiness']['ready']
        assert FVal(report['total_realized_pnl']).is_close(1480)
        incremental = _rows(database)
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert _rows(database) == incremental


@pytest.mark.parametrize('days_before', [3, 31])
def test_uk_transfer_fee_price_impact(
        database: DBHandler,
        tmp_path: Path,
        days_before: int,
) -> None:
    """Only a fee paid from the opening holding carries its missing quote to the next sale."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.UK, main_currency=A_GBP)
    opening, prior = -60 * DAY_IN_SECONDS, -days_before * DAY_IN_SECONDS
    with database.user_write() as cursor:
        bought = _add_exchange_event(
            cursor, events, at=opening, event_type=HistoryEventType.RECEIVE,
        )
        _add_exchange_event(cursor, events, at=prior, event_type=HistoryEventType.SPEND)
        sale, = _add_uk_transfer_and_sales(cursor, events, ('0.99',))

    run_cost_basis(database, price_map={
        (A_ETH, _ts(opening)): None, (A_ETH, _ts(prior)): 1700,
        (A_ETH, _ts(1)): 1200, (A_ETH, _ts(4)): 2000,
    })
    query = HistoryEventFilterQuery.make(from_ts=_ts(4))
    dependencies = PnlPriceDependencies()
    issues = query_pnl_report_open_issue_ids(database, query, price_dependencies=dependencies)
    affected = days_before <= 30
    assert len(issues) == int(affected)
    assert dependencies.impact(bought) == ({
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale.identifier],
    } if affected else None)
    exported = export_pnl_report(
        database=database, filter_query=query, directory_path=tmp_path,
        files=(PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
    )
    assert len(exported.paths) == 2
    for path in exported.paths:
        with path.open(encoding='utf-8') as file:
            assert {row['basis_status'] for row in csv.DictReader(file)} == {
                'provisional_pool' if affected else '',
            }


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('wallet_based', [False, True])
def test_reverse_cross_asset_sale_before_future_purchase(
        database: DBHandler,
        method: CostBasisMethod,
        wallet_based: bool,
) -> None:
    events = _init_cost_basis_db(database, method=method, wallet_based_cost_tracking=wallet_based)
    with database.user_write() as cursor:
        buy = _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE, asset=A_SAI)  # noqa: E501
        receipt = _add_evm_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE, asset=A_DAI)  # noqa: E501
        sale = _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.SPEND, asset=A_DAI)
        later_buy = _add_exchange_event(
            cursor, events, at=4, event_type=HistoryEventType.RECEIVE, asset=A_DAI,
        )
        withdrawal = _add_asset_movement(
            cursor, events, at=5, event_subtype=HistoryEventSubType.SPEND, asset=A_SAI,
        )

    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    run_cost_basis(database, price_map={(A_SAI, _ts(1)): 1, (A_DAI, _ts(3)): 2, (A_DAI, _ts(4)): 3})  # noqa: E501
    if method == CostBasisMethod.UK:
        # Only the later purchase is a DAI acquisition. The receipt is an internal transfer.
        assert _spend_row(database, str(sale.identifier)) == (
            [(str(later_buy), FVal(1))], FVal(-1), FVal(3), FVal(1),
        )
        return

    assert _spend_row(database, str(sale.identifier)) == (
        [(str(buy), FVal(1))], FVal(1), FVal(1), ZERO,
    )


@pytest.mark.parametrize('future_buy', [True, False])
def test_french_reverse_match_preserves_portfolio_order(
        database: DBHandler,
        future_buy: bool,
) -> None:
    """Replaying the sale after a delayed withdrawal must not include a later purchase."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.FRANCE, main_currency=A_EUR)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE, asset=A_SAI)
        receipt = _add_evm_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE, asset=A_DAI)  # noqa: E501
        sale = _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.SPEND, asset=A_DAI)
        if future_buy:
            _add_exchange_event(cursor, events, at=4, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, events, at=5, event_subtype=HistoryEventSubType.SPEND, asset=A_SAI,
        )
    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    run_cost_basis(database, price_map={
        (A_SAI, _ts(1)): 1, (A_DAI, _ts(3)): 2, (A_ETH, _ts(3)): 2, (A_ETH, _ts(4)): 3,
    })
    assert sale.identifier is not None
    entry, = query_events_cost_basis(database, [sale.identifier])['entries'][str(sale.identifier)]
    assert entry['portfolio_value'] == '2'
    assert entry['basis_removed'] == entry['realized_pnl'] == '1'


@pytest.mark.parametrize('mkr_first', [True, False])
def test_french_mixed_unit_transfer_in_transit(database: DBHandler, mkr_first: bool) -> None:
    """The match normalizes both outgoing legs to SKY before the exchange receives them."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.FRANCE, main_currency=A_EUR)
    outgoing = [(A_MKR, '0.5'), (SKY_ASSET, '12000')]
    if not mkr_first:
        outgoing.reverse()
    with database.user_write() as cursor:
        for i, (asset, amount) in enumerate(outgoing, start=1):
            _add_evm_event(
                cursor, events, at=i, event_type=HistoryEventType.RECEIVE,
                asset=asset, amount=amount,
            )
        _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)
        spends = [
            _add_evm_event(
                cursor, events, at=i, event_type=HistoryEventType.SPEND,
                asset=asset, amount=amount,
            ) for i, (asset, amount) in enumerate(outgoing, start=4)
        ]
        sale = _add_evm_event(cursor, events, at=6, event_type=HistoryEventType.SPEND)
        arrival = _add_asset_movement(
            cursor, events, at=7, event_subtype=HistoryEventSubType.RECEIVE, asset=SKY_ASSET,
            amount='24000', location=LOCATION_COINBASE, location_label='coinbase',
        )
        assert arrival.identifier is not None
        for spend in spends:
            assert spend.identifier is not None
            _link_match(cursor, arrival.identifier, spend.identifier)

    run_cost_basis(database, price_map={
        (asset, _ts(i)): price for asset, price in (
            (A_MKR, '2400'), (SKY_ASSET, '0.1'), (A_ETH, '2400'),
        ) for i in (1, 2, 3, 6)
    })
    assert sale.identifier is not None
    entry, = query_events_cost_basis(database, [sale.identifier])['entries'][str(sale.identifier)]
    assert entry['portfolio_value'] == '4800'
    assert entry['basis_removed'] == '2400'
    assert entry['realized_pnl'] == '0'


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('has_future_buy', [True, False])
@pytest.mark.usefixtures('queried_prices')
def test_global_reverse_dated_match_keeps_disposal_before_future_purchase(
        database: DBHandler,
        method: CostBasisMethod,
        has_future_buy: bool,
) -> None:
    """In global mode a reverse-dated match keeps disposals in chronological order so a sale
    cannot consume a later acquisition, and the delayed OUT leg does not report a false deficit."""
    events = _init_cost_basis_db(database, method=method)
    with database.user_write() as cursor:
        first_buy = _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        arrival = _add_evm_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE)
        sale = _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.SPEND)
        if has_future_buy:
            _add_exchange_event(cursor, events, at=4, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, events, at=5, event_subtype=HistoryEventSubType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=events,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=arrival,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator)
    # UK uses both same-day acquisitions at their common rate.
    basis = FVal(2500 if method == CostBasisMethod.UK and has_future_buy else 1000)
    assert _spend_row(database, str(sale.identifier)) == (
        [(str(first_buy), FVal(1))],
        2000 - basis,
        basis,
        ZERO,
    )
    assert withdrawal.identifier is not None and arrival.identifier is not None
    assert _spend_row(database, str(withdrawal.identifier))[:3] == (
        [(str(first_buy), FVal(1))],
        ZERO,
        basis,
    )
    assert _spend_row(database, str(withdrawal.identifier))[3] == (
        5000 - basis if has_future_buy else ZERO
    )
    assert _rows_by_id(database, 'lot_created_id, basis_per_unit, basis_source')[
        arrival.identifier
    ] == (str(first_buy), str(basis), 'transfer_in')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.usefixtures('queried_prices')
def test_reverse_transfer_fee_keeps_purchase_order(database: DBHandler, method: CostBasisMethod) -> None:  # noqa: E501
    events = _init_cost_basis_db(database, method=method)
    with database.user_write() as cursor:
        buy = _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        receipt = _add_evm_event(
            cursor, events, at=2, event_type=HistoryEventType.RECEIVE, amount='0.99',
        )
        sale = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.SPEND, amount='0.99',
        )
        _add_exchange_event(cursor, events, at=4, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, events, at=5, event_subtype=HistoryEventSubType.SPEND,
        )
        last = _add_exchange_event(cursor, events, at=6, event_type=HistoryEventType.SPEND)

    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator)
    consumed, pnl, basis, remaining = _spend_row(database, str(sale.identifier))
    assert consumed == [(str(buy), FVal('0.99'))]
    first_basis = FVal(2500 if method == CostBasisMethod.UK else 1000)
    assert pnl.is_close(1980 - first_basis)
    assert basis.is_close(first_basis)
    assert remaining == ZERO
    assert _spend_row(database, str(last))[2:] == (5000 - first_basis, ZERO)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('covered', [False, True])
@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
def test_reverse_split_fee_excludes_earlier_receipt(
        database: DBHandler,
        covered: bool,
        method: CostBasisMethod,
) -> None:
    """The first net receipt cannot fund its sibling, including when it has zero basis."""
    events = _init_cost_basis_db(database, method=method)
    with database.user_write() as cursor:
        if covered:
            _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        first = _add_evm_event(
            cursor, events, at=2, event_type=HistoryEventType.RECEIVE, amount='0.9',
        )
        buy = _add_exchange_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)
        second = _add_evm_event(
            cursor, events, at=4, event_type=HistoryEventType.RECEIVE, amount='0.9',
        )
        withdrawal = _add_asset_movement(
            cursor, events, at=5, event_subtype=HistoryEventSubType.SPEND, amount='2',
        )
        assert withdrawal.identifier is not None
        assert first.identifier is not None and second.identifier is not None
        _link_match(cursor, withdrawal.identifier, first.identifier)
        _link_match(cursor, withdrawal.identifier, second.identifier)
        sale = _add_evm_event(
            cursor, events, at=6, event_type=HistoryEventType.SPEND, amount='0.9',
        )

    assert process_cost_basis(database, database.msg_aggregator)
    assert _rows_by_id(database, 'lot_created_id')[second.identifier] == (str(buy),)
    _, _, removed, remaining = _spend_row(database, str(sale.identifier))
    if method == CostBasisMethod.ACB:
        assert removed.is_close(FVal(1500 if covered else 1000))
        assert remaining.is_close(removed)
    else:
        assert removed.is_close(FVal(1000 if covered else 0))
        assert remaining.is_close(FVal(2000))


@pytest.mark.usefixtures('queried_prices')
def test_pooled_checkpoint_with_uncovered_first_withdrawal(database: DBHandler) -> None:
    events = _init_cost_basis_db(database)
    with database.user_write() as cursor:
        first = _add_evm_event(cursor, events, at=1, event_type=HistoryEventType.SPEND)
        _add_exchange_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE, amount='2')
        deposit = _add_asset_movement(
            cursor, events, at=3, event_subtype=HistoryEventSubType.RECEIVE, amount='2',
        )
        second = _add_evm_event(cursor, events, at=4, event_type=HistoryEventType.SPEND)
        _add_exchange_event(cursor, events, at=5, event_type=HistoryEventType.RECEIVE)
        sale = _add_exchange_event(cursor, events, at=6, event_type=HistoryEventType.SPEND, amount='3')  # noqa: E501
        assert deposit.identifier is not None
        assert first.identifier is not None and second.identifier is not None
        _link_match(cursor, deposit.identifier, first.identifier)
        _link_match(cursor, deposit.identifier, second.identifier)

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(sale))[2:] == (FVal(6000), FVal(5000))
    original = _rows(database)
    with database.user_write() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp=?', (_ts_ms(3),),
        ).fetchone() is not None
        mark_stale_from_ts(write_cursor=cursor, from_ts=_ts_ms(3), include_balances=False)
    assert process_cost_basis(database, database.msg_aggregator)
    assert _rows(database) == original
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
def test_reverse_pooled_blocked_source_receives_once(database: DBHandler) -> None:
    events = _init_cost_basis_db(database)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.SPEND, amount='-1')
        receipt = _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, events, at=4, event_subtype=HistoryEventSubType.SPEND,
        )
        sale = _add_evm_event(cursor, events, at=5, event_type=HistoryEventType.SPEND)

    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(sale.identifier))[1:] == (FVal(3000), FVal(2000), ZERO)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('blocked_first', [False, True])
@pytest.mark.parametrize('wallet_based', [False, True])
def test_reverse_match_with_blocked_sibling(
        database: DBHandler,
        blocked_first: bool,
        wallet_based: bool,
) -> None:
    events = _init_cost_basis_db(database, wallet_based_cost_tracking=wallet_based)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        _add_evm_event(
            cursor, events, at=2, event_type=HistoryEventType.SPEND, amount='-1',
            location_label=TEST_ADDR2,
        )
        tx = make_evm_tx_hash()
        healthy = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.RECEIVE, amount='0.5',
            tx_ref=tx, sequence_index=int(blocked_first),
        )
        blocked = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.RECEIVE, amount='0.5',
            tx_ref=tx, sequence_index=int(not blocked_first), location_label=TEST_ADDR2,
        )
        withdrawal = _add_asset_movement(
            cursor, events, at=4, event_subtype=HistoryEventSubType.SPEND,
        )
        assert withdrawal.identifier is not None
        assert healthy.identifier is not None and blocked.identifier is not None
        _link_match(cursor, withdrawal.identifier, healthy.identifier)
        _link_match(cursor, withdrawal.identifier, blocked.identifier)
        sale = _add_evm_event(cursor, events, at=5, event_type=HistoryEventType.SPEND, amount='0.5')  # noqa: E501

    assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(sale.identifier)) == (
        [(str(healthy.identifier), FVal('0.5'))], FVal(1500), FVal(1000), ZERO,
    )


@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.parametrize(('intervening_sale', 'early_out'), [
    (False, False), (True, False), (False, True),
])
def test_reverse_match_sibling_blocked_between_receipts(
        database: DBHandler,
        checkpoint_interval: int,
        wallet_based: bool,
        intervening_sale: bool,
        early_out: bool,
) -> None:
    """A later block makes the healthy receipt standalone at its original position."""
    method = CostBasisMethod.LIFO if intervening_sale else CostBasisMethod.FIFO
    events = _init_cost_basis_db(database, method=method, wallet_based_cost_tracking=wallet_based)
    with database.user_write() as cursor:
        buy = _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        healthy = _add_evm_event(
            cursor, events, at=2, event_type=HistoryEventType.RECEIVE, amount='0.5',
        )
        sale = _add_evm_event(
            cursor, events, at=3 if intervening_sale else 7,
            event_type=HistoryEventType.SPEND, amount='0.5',
        )
        _add_evm_event(
            cursor, events, at=4, event_type=HistoryEventType.SPEND, amount='-1',
            location_label=TEST_ADDR2,
        )
        blocked = _add_evm_event(
            cursor, events, at=5, event_type=HistoryEventType.RECEIVE, amount='0.5',
            location_label=TEST_ADDR2,
        )
        withdrawal = _add_asset_movement(
            cursor, events, at=3 if early_out else 6, event_subtype=HistoryEventSubType.SPEND,
        )
        assert withdrawal.identifier is not None
        assert healthy.identifier is not None and blocked.identifier is not None
        _link_match(cursor, withdrawal.identifier, healthy.identifier)
        _link_match(cursor, withdrawal.identifier, blocked.identifier)

    prices: dict[tuple[Asset, Timestamp], int] = {
        (A_ETH, _ts(1)): 1000, (A_ETH, _ts(2)): 2000, (A_ETH, _ts(3)): 5000,
        (A_ETH, _ts(6)): 3000, (A_ETH, _ts(7)): 5000,
    }
    with (
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 1),
    ):
        run_cost_basis(database, price_map=prices)
        original = _rows(database)
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, from_ts=_ts_ms(4), include_balances=False)
        run_cost_basis(database, price_map=prices)
        assert _rows(database) == original

    assert sale.identifier is not None
    assert _rows_by_id(database, 'basis_source')[healthy.identifier] == ('price_oracle',)
    assert _spend_row(database, str(sale.identifier))[:3] == (
        [(str(healthy.identifier), FVal('0.5'))], FVal(1500), FVal(1000),
    )
    assert _spend_row(database, str(withdrawal.identifier))[0] == [(str(buy), FVal(1))]
    assert _rows_by_id(database, 'post_spend_basis_remaining')[
        withdrawal.identifier if intervening_sale else sale.identifier
    ] == ('0',)
    _assert_no_transit_buckets(database, terminal_only=True)

    # Removing the invalid event must also undo the standalone fallback on replay.
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM history_events WHERE timestamp=?', (_ts_ms(4),))
        mark_stale_from_ts(cursor, from_ts=_ts_ms(4), include_balances=False)
    run_cost_basis(database, price_map=prices)
    assert _rows_by_id(database, 'basis_source')[healthy.identifier] == ('transfer_in',)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('drain', [True, False])
def test_reverse_pooled_acb_shortfall_at_arrival(database: DBHandler, drain: bool) -> None:
    events = _init_cost_basis_db(database, method=CostBasisMethod.ACB)
    with database.user_write() as cursor:
        _add_exchange_event(
            cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount='0.5',
        )
        receipt = _add_evm_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE)
        sale = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.SPEND,
            amount='1' if drain else '0.5',
        )
        withdrawal = _add_asset_movement(
            cursor, events, at=4, event_subtype=HistoryEventSubType.SPEND,
        )
        _add_exchange_event(cursor, events, at=5, event_type=HistoryEventType.RECEIVE)
        _add_exchange_event(cursor, events, at=6, event_type=HistoryEventType.SPEND)

    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(sale.identifier))[2] == FVal(500 if drain else 250)
    for at, expected in ((3, 1), (6, 0 if drain else 1)):
        summary = query_pnl_report_summary(
            database, HistoryEventFilterQuery.make(from_ts=_ts(at), to_ts=_ts(at)),
        )
        assert summary['health']['open_data_issues']['total'] == expected


@pytest.mark.parametrize('missing_at', [1, 3])
def test_reverse_pooled_acb_price_inputs_stop_at_arrival(database: DBHandler, missing_at: int) -> None:  # noqa: E501
    events = _init_cost_basis_db(database, method=CostBasisMethod.ACB)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        receipt = _add_evm_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE)
        _add_exchange_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, events, at=4, event_subtype=HistoryEventSubType.SPEND,
        )
    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=receipt,
        is_deposit=False,
    )
    run_cost_basis(database, price_map={(A_ETH, _ts(4 - missing_at)): 1000})
    for at in (2, 4):
        issues = query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(from_ts=_ts(at), to_ts=_ts(at)),
        )
        assert len(issues) == (1 if missing_at == 1 else 0)


@pytest.mark.parametrize('mixed', [False, True])
def test_reverse_acb_withdrawal_after_drain(database: DBHandler, mixed: bool) -> None:
    """The preclaimed half still depends on the drained average. New lots use the new pool."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.ACB)
    with database.user_write() as cursor:
        _add_exchange_event(cursor, events, at=1, event_type=HistoryEventType.RECEIVE)
        _add_exchange_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE)
        early = _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)
        _add_evm_event(cursor, events, at=4, event_type=HistoryEventType.SPEND, amount='2')
        if mixed:
            _add_exchange_event(cursor, events, at=5, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, events, at=6, event_subtype=HistoryEventSubType.SPEND,
            amount='2' if mixed else '1',
        )
        assert withdrawal.identifier is not None and early.identifier is not None
        _link_match(cursor, withdrawal.identifier, early.identifier)
        if mixed:
            late = _add_evm_event(cursor, events, at=7, event_type=HistoryEventType.RECEIVE)
            assert late.identifier is not None
            _link_match(cursor, withdrawal.identifier, late.identifier)

    run_cost_basis(database, price_map={(A_ETH, _ts(1)): 1000, (A_ETH, _ts(4)): 2000})
    assert _spend_row(database, str(withdrawal.identifier))[2] == FVal(500)
    issues = query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=_ts(6), to_ts=_ts(6)),
    )
    assert len(issues) == (2 if mixed else 1)


@pytest.mark.parametrize('transfer_kind', ['owned_transfer', 'matched_transfer'])
@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.usefixtures('queried_prices')
def test_global_uncovered_transfer_creates_zero_cost_lot_and_surfaces_issue(
        database: DBHandler,
        transfer_kind: Literal['owned_transfer', 'matched_transfer'],
        wallet_based: bool,
) -> None:
    """Uncovered transfers in global mode create a zero-cost lot for the shortfall, preserve
    FIFO acquisition order, and link the sale-only report to the missing-cost-basis issue."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.FIFO)
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            wallet_based_cost_tracking=wallet_based,
        ))
        if transfer_kind == 'owned_transfer':
            transfer_event = _event(
                at=1, amount='1', event_type=HistoryEventType.TRANSFER, address=TEST_ADDR2,
            )
            missing_id = events.add_history_event(cursor, transfer_event)
            zero_lot_id = missing_id
        else:
            withdrawal = _add_asset_movement(
                cursor, events, at=1, event_subtype=HistoryEventSubType.SPEND,
            )
            arrival = _add_evm_event(
                cursor, events, at=2, event_type=HistoryEventType.RECEIVE,
                location_label=TEST_ADDR2,
            )
            missing_id = withdrawal.identifier
            zero_lot_id = arrival.identifier
        _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2,
        )
        sale = _add_evm_event(
            cursor, events, at=4, event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
        )

    if transfer_kind == 'matched_transfer':
        update_asset_movement_matched_event(
            events_db=events,
            asset_movement=withdrawal,
            fee_event=None,
            matched_event=arrival,
            is_deposit=False,
        )

    assert process_cost_basis(database, database.msg_aggregator)
    assert zero_lot_id is not None and missing_id is not None
    # Sale at 4,000 consumes the earlier zero-cost lot (0 basis, +4,000 PnL), leaving the
    # later 2,000 lot untouched in the pool.
    assert _spend_row(database, str(sale.identifier)) == (
        [(str(zero_lot_id), FVal(1))],
        FVal(4000),
        ZERO,
        FVal(2000),
    )
    sale_only_summary = query_pnl_report_summary(
        database,
        HistoryEventFilterQuery.make(from_ts=_ts(4)),
    )
    assert sale_only_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 1},
    }


@pytest.mark.usefixtures('queried_prices')
def test_global_partial_uncovered_transfer_keeps_covered_lot_once(database: DBHandler) -> None:
    """In global mode a partially covered transfer keeps the covered quantity in the pool once
    and adds a zero-cost lot only for the uncovered remainder."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.FIFO)
    with database.user_write() as cursor:
        first_buy = _add_exchange_event(
            cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount='0.4',
        )
        withdrawal = _add_asset_movement(
            cursor, events, at=2, event_subtype=HistoryEventSubType.SPEND, amount='1',
        )
        arrival = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.RECEIVE, amount='1',
        )
        second_buy = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.RECEIVE, amount='1',
            tx_ref=arrival.tx_ref, sequence_index=1,
        )
        sale = _add_evm_event(
            cursor, events, at=4, event_type=HistoryEventType.SPEND, amount='1',
        )

    update_asset_movement_matched_event(
        events_db=events,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=arrival,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator)
    assert arrival.identifier is not None and second_buy.identifier is not None
    assert _spend_row(database, str(sale.identifier)) == (
        [(str(first_buy), FVal('0.4')), (str(arrival.identifier), FVal('0.6'))],
        FVal(3600),  # 4,000 proceeds - 400 basis
        FVal(400),
        FVal(2000),  # only second_buy (1 ETH @ 2,000) remains
    )


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize(('method', 'initial_amount', 'removed', 'remaining'), [
    (CostBasisMethod.ACB, '0', 1000, 1000),
    (CostBasisMethod.ACB, '0.4', 1200, 1200),
    (CostBasisMethod.FIFO, '0.4', 400, 2000),
    (CostBasisMethod.LIFO, '0.4', 2000, 400),
    (CostBasisMethod.HIFO, '0.4', 2000, 400),
])
def test_global_split_receipts_before_withdrawal(
        database: DBHandler,
        method: CostBasisMethod,
        initial_amount: str,
        removed: int,
        remaining: int,
) -> None:
    """A shortfall on the first receipt must not consume the second receipt's covered lots."""
    events = _init_cost_basis_db(database, method=method)
    with database.user_write() as cursor:
        first_lots = []
        if initial_amount != '0':
            first_lots.append(str(_add_exchange_event(
                cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount=initial_amount,
            )))
        first = _add_evm_event(cursor, events, at=2, event_type=HistoryEventType.RECEIVE)
        purchase = _add_exchange_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)
        second = _add_evm_event(cursor, events, at=4, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, events, at=5, event_subtype=HistoryEventSubType.SPEND, amount='2',
        )
        assert withdrawal.identifier is not None
        assert first.identifier is not None and second.identifier is not None
        _link_match(cursor, withdrawal.identifier, first.identifier)
        _link_match(cursor, withdrawal.identifier, second.identifier)
        sale = _add_evm_event(cursor, events, at=6, event_type=HistoryEventType.SPEND)

    assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(sale.identifier))[2:] == (FVal(removed), FVal(remaining))
    receipts = _rows_by_id(database, 'lot_created_id, basis_per_unit')
    first_lots.append(str(first.identifier))  # The uncovered part is a zero-cost lot.
    assert receipts[first.identifier] == (
        ','.join(first_lots), '0' if initial_amount == '0' else '400',
    )
    assert receipts[second.identifier] == (
        str(purchase), str(removed) if method == CostBasisMethod.ACB else '2000',
    )


@pytest.mark.usefixtures('queried_prices')
def test_global_multi_out_matched_transfer_allocates_distinct_lots(database: DBHandler) -> None:
    """Sibling OUT legs of a pooled many-to-one match must claim distinct lots in preview."""
    events = _init_cost_basis_db(database, method=CostBasisMethod.FIFO)
    with database.user_write() as cursor:
        buy1 = _add_evm_event(
            cursor, events, at=1, event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR1,
        )
        buy2 = _add_evm_event(
            cursor, events, at=2, event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2,
        )
        shared_tx = make_evm_tx_hash()
        out1 = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1,
            tx_ref=shared_tx, sequence_index=0,
        )
        out2 = _add_evm_event(
            cursor, events, at=3, event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
            tx_ref=shared_tx, sequence_index=1,
        )
        deposit = _add_asset_movement(
            cursor, events, at=4, amount='2', event_subtype=HistoryEventSubType.RECEIVE,
        )
        sale = _add_exchange_event(
            cursor, events, at=5, amount='2', event_type=HistoryEventType.SPEND,
        )
        assert (
            buy1.identifier is not None and buy2.identifier is not None and
            out1.identifier is not None and out2.identifier is not None and
            deposit.identifier is not None
        )
        _link_match(cursor, deposit.identifier, out1.identifier)
        _link_match(cursor, deposit.identifier, out2.identifier)

    assert process_cost_basis(database, database.msg_aggregator)
    assert _spend_row(database, str(out1.identifier))[:3] == (
        [(str(buy1.identifier), FVal(1))],
        ZERO,
        FVal(1000),
    )
    assert _spend_row(database, str(out2.identifier))[:3] == (
        [(str(buy2.identifier), FVal(1))],
        ZERO,
        FVal(3000),
    )
    assert _rows_by_id(database, 'lot_created_id, basis_per_unit, basis_source')[
        deposit.identifier
    ] == (f'{buy1.identifier},{buy2.identifier}', '2000', 'transfer_in')
    # The shared pool still holds both lots for the later disposal.
    assert _spend_row(database, str(sale)) == (
        [(str(buy1.identifier), FVal(1)), (str(buy2.identifier), FVal(1))],
        FVal(6000),  # 2 * 5,000 - (1,000 + 3,000)
        FVal(4000),
        ZERO,
    )


@pytest.mark.usefixtures('queried_prices')
def test_wallet_tracking_switch_rebuilds_matched_transfer_lots(database: DBHandler) -> None:
    """Global FIFO sells both old units. Per-wallet FIFO leaves the transferred one untouched."""
    events = _init_cost_basis_db(database, taxfree_after_period=4)
    with database.user_write() as cursor:
        assert database.get_settings(cursor).wallet_based_cost_tracking is False
        first = _add_exchange_event(
            cursor, events, at=1, event_type=HistoryEventType.RECEIVE, amount='2',
        )
        move = _add_asset_movement(cursor, events, at=2, event_subtype=HistoryEventSubType.SPEND)
        arrival = _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)
        second = _add_exchange_event(cursor, events, at=4, event_type=HistoryEventType.RECEIVE)
        sale = _add_exchange_event(
            cursor, events, at=7, event_type=HistoryEventType.SPEND, amount='2',
        )
        wallet_sale = _add_evm_event(cursor, events, at=8, event_type=HistoryEventType.SPEND)

    update_asset_movement_matched_event(
        events_db=events, asset_movement=move, fee_event=None, matched_event=arrival,
        is_deposit=False,
    )
    for enabled in (False, True, False):
        with database.user_write() as cursor:
            database.set_settings(cursor, ModifiableDBSettings(wallet_based_cost_tracking=enabled))
        assert _rows(database) == []
        assert process_cost_basis(database, database.msg_aggregator)
        assert _spend_row(database, str(sale))[2] == FVal(5000 if enabled else 2000)
        assert wallet_sale.identifier is not None
        assert _spend_row(database, str(wallet_sale.identifier))[0] == [
            (str(first if enabled else second), FVal(1)),
        ]
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT location_label, realized_pnl, taxfree_pnl FROM event_cost_basis '
                'WHERE event_identifier=?', (sale,),
            ).fetchone() == (('kraken', '-2500', '500') if enabled else ('kraken', '0', '1000'))


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.usefixtures('queried_prices')
def test_forwarded_liquity_withdrawal_keeps_basis(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """The collateral lot moves to the wallet paid by the borrower's proxy."""
    withdrawal = _event(
        at=3, amount='3', event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
        location_label=TEST_ADDR2, counterparty=CPT_LIQUITY,
    )
    withdrawal.extra_data = {LIQUITY_TROVE_OWNER: TEST_ADDR1}
    received, _, released, spent = _process(database=database, method=method, events=[
        _event(at=1, amount='8', event_type=HistoryEventType.RECEIVE),
        _event(
            at=2, amount='8', event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL, counterparty=CPT_LIQUITY,
        ),
        withdrawal,
        _event(at=7, amount='1', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2),
    ])
    assert _spend_row(database, released) == (
        [(received, FVal(3))], ZERO, FVal(3000), FVal(5000),
    )
    assert _spend_row(database, spent) == (
        [(received, FVal(1))], FVal(500), FVal(1000),
        FVal(7000 if method in (CostBasisMethod.FRANCE, CostBasisMethod.UK) else 2000),
    )

    result = _rows(database)
    with database.user_write() as cursor:
        mark_stale_from_ts(write_cursor=cursor, from_ts=withdrawal.timestamp)
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == result


@pytest.mark.parametrize(('method', 'consumed_lot', 'pnl'), [
    (CostBasisMethod.FIFO, 0, 3000),  # the lot received at 1 is the first one acquired
    (CostBasisMethod.LIFO, 1, 1000),
])
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [
    {'wallet_based_cost_tracking': False},
    {'wallet_based_cost_tracking': True},
])
def test_transferred_lot_keeps_its_acquisition_order(
        database: DBHandler,
        method: CostBasisMethod,
        consumed_lot: int,
        pnl: int,
) -> None:
    """A lot moved into a bucket that already holds lots is consumed by when it was acquired,
    not by when it arrived, and a spend lists only the lots it took something from."""
    identifiers = _process(database=database, method=method, events=[
        _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2),
        _event(at=3, amount='1', event_type=HistoryEventType.TRANSFER, address=TEST_ADDR2),
        _event(at=4, amount='1', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2),
    ])
    assert _spend_row(database, identifiers[3])[:2] == (
        [(identifiers[consumed_lot], FVal(1))],
        FVal(pnl),
    )


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize(('include_crypto2crypto', 'pnl'), [(True, 500), (False, 0)])
@pytest.mark.usefixtures('queried_prices')
def test_swap_writes_both_directions(
        database: DBHandler,
        method: CostBasisMethod,
        include_crypto2crypto: bool,
        pnl: int,
) -> None:
    acquired, spent, received, _, bought = _process(
        database=database,
        method=method,
        include_crypto2crypto=include_crypto2crypto,
        events=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(
                at=7,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ), _event(
                at=7,
                amount='2000',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                tx_ref=tx_ref,
                sequence_index=1,
            ), HistoryEvent(
                group_identifier='fiat_buy',
                sequence_index=0,
                timestamp=_ts_ms(7),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_USD,
                amount=FVal('3200'),
                location_label='kraken',
            ), HistoryEvent(
                group_identifier='fiat_buy',
                sequence_index=1,
                timestamp=_ts_ms(7),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=FVal('2'),
                location_label='kraken',
            ),
        ],
    )
    deferred = method == CostBasisMethod.FRANCE
    if method == CostBasisMethod.UK and include_crypto2crypto:
        # The proceeds are the value of the DAI. All three ETH are bought on the same day.
        assert _spend_row(database, spent) == ([(acquired, FVal(1))], FVal(600), FVal(1400), ZERO)
    else:
        assert _spend_row(database, spent) == (
            [(acquired, FVal(1))], ZERO if deferred else FVal(pnl), FVal(1000), FVal(0),
        )
    receives = _rows(database, 'event_identifier, direction, basis_per_unit, basis_source')[2:]
    assert set(receives) == {
        (int(received), 'receive', '0.5' if deferred else '0.75',
         'transfer_in' if deferred else 'price_oracle'),
        (int(bought), 'receive', '1600', 'event_amount'),
    }


@pytest.mark.usefixtures('queried_prices')
def test_swap_skips_whole_group_when_receive_is_ignored(
        database: DBHandler,
) -> None:
    """Option 2 legacy parity: an ignored receive leg skips the entire swap group and emits
    an INCOMPLETE_SWAP issue; confirming `dismiss_as_standalone` processes surviving legs."""
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)

    acquired, _spent, _received, _fee, later_spend = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_crypto2crypto=False,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(
                at=7,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ), _event(
                at=7,
                amount='1500',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                tx_ref=tx_ref,
                sequence_index=1,
            ), _event(
                at=7,
                amount='0.1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=tx_ref,
                sequence_index=2,
            ),
            _event(at=8, amount='2', event_type=HistoryEventType.SPEND),
        ],
    )
    assert [row[0] for row in _rows(database, 'event_identifier')] == [
        int(acquired),
        int(later_spend),
    ]
    assert _spend_row(database, later_spend) == (
        [(acquired, FVal(2))], FVal(1400), FVal(2000), FVal(0),
    )


@pytest.mark.usefixtures('queried_prices')
def test_malformed_swap_does_not_pair_a_spend_with_a_fee_when_receive_is_missing(
        database: DBHandler,
) -> None:
    acquired, spent, fee = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_crypto2crypto=False,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(
                at=7,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ), _event(
                at=7,
                amount='0.1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=tx_ref,
                sequence_index=1,
            ),
        ],
    )
    assert _spend_row(database, spent) == (
        [(acquired, FVal(1))], FVal(500), FVal(1000), FVal(1000),
    )
    assert _spend_row(database, fee) == ([(acquired, FVal('0.1'))], FVal(0), FVal(100), FVal(900))


@pytest.mark.usefixtures('queried_prices')
def test_swap_does_not_pair_a_spend_with_a_fee_when_the_receive_is_ignored(
        database: DBHandler,
) -> None:
    """Option 2 legacy parity: an ignored receive leg skips the entire swap group and emits
    an INCOMPLETE_SWAP issue; confirming `dismiss_as_standalone` processes surviving legs."""
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)

    acquired, spent, _, fee = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_crypto2crypto=False,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(
                at=7,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ), _event(
                at=7,
                amount='1500',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                tx_ref=tx_ref,
                sequence_index=1,
            ), _event(
                at=7,
                amount='0.1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=tx_ref,
                sequence_index=2,
            ),
        ],
    )
    assert _rows(database, 'event_identifier, realized_pnl') == [(int(acquired), None)]
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues) == 1
    assert issues[0].payload['missing_or_excluded_reason'] == 'ignored_asset'
    assert issues[0].payload['excluded_assets'] == [A_DAI.identifier]

    # Confirming dismiss_as_standalone marks cost basis stale and processes surviving legs.
    manager.resolve_manually(issues[0].id, disposition='dismiss_as_standalone')
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, spent) == (
        [(acquired, FVal(1))], FVal(500), FVal(1000), FVal(1000),
    )
    assert _spend_row(database, fee) == ([(acquired, FVal('0.1'))], FVal(0), FVal(100), FVal(900))
    assert manager.get_issue(issues[0].id).state == IssueState.RESOLVED


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.usefixtures('price_historian')
@pytest.mark.parametrize('paid_in_circles', [False, True])
def test_poap_receipt_and_sale(database: DBHandler, paid_in_circles: bool) -> None:
    """Free badges need no price, but a subsequent sale must use the payment received."""
    poap = get_or_create_evm_token(
        userdb=database, chain_id=ChainID.GNOSIS, evm_address=GNOSIS_POAP,
        token_kind=TokenKind.ERC721, collectible_id='7', name='POAP', symbol='POAP', decimals=0,
    )
    payment: Asset
    if paid_in_circles:
        payment = get_or_create_evm_token(
            userdb=database, chain_id=ChainID.GNOSIS, evm_address=CIRCLES_HUB,
            token_kind=TokenKind.ERC1155, collectible_id='1', name='Circles', symbol='CRC',
            decimals=18,
        )
    else:
        payment = A_XDAI
        assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
            from_asset=A_DAI, to_asset=A_EUR, source=HistoricalPriceOracle.MANUAL,
            timestamp=_ts(2), price=Price(FVal(1)),
        ))

    with patch('requests.sessions.Session.send', side_effect=AssertionError('unexpected query')):
        _process(database=database, method=CostBasisMethod.FIFO, main_currency=A_EUR, events=[
            _event(
                at=1, amount='1', asset=poap, event_type=HistoryEventType.RECEIVE,
                location=LOCATION_GNOSIS,
            ),
            _event(
                at=2, amount='1', asset=poap, event_type=HistoryEventType.TRADE,
                location=LOCATION_GNOSIS,
                event_subtype=HistoryEventSubType.SPEND, tx_ref=(tx := make_evm_tx_hash()),
            ),
            _event(
                at=2, amount='30', asset=payment, event_type=HistoryEventType.TRADE,
                location=LOCATION_GNOSIS,
                event_subtype=HistoryEventSubType.RECEIVE, tx_ref=tx, sequence_index=1,
            ),
        ])
    assert _rows(database, 'basis_per_unit, basis_source, realized_pnl') == [
        ('0', 'free_acquisition', None),
        (None, None, '0' if paid_in_circles else '30'),
        ('0', 'free_acquisition', None) if paid_in_circles else ('1', 'price_oracle', None),
    ]
    assert DataIssuesManager(database).list_issues(DataIssueFilters(kind=IssueKind.MISSING_PRICE)) == []  # noqa: E501


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.usefixtures('queried_prices')
def test_receive_without_price_has_zero_cost(database: DBHandler, method: CostBasisMethod) -> None:
    _process(database=database, method=method, events=[_event(
        at=1,
        amount='1',
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.AIRDROP,
        asset=asset,
        sequence_index=sequence_index,
    ) for sequence_index, asset in enumerate((A_ETH, A_BTC))])
    assert _rows(database, 'asset, basis_per_unit, basis_source') == [
        ('ETH', '1000', 'price_oracle'),
        ('BTC', '0', 'zero_cost'),
    ]


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('from_ts', [0, _ts_ms(3), _ts_ms(5)])
@pytest.mark.usefixtures('queried_prices')
def test_reprocessing_is_idempotent(
        database: DBHandler,
        method: CostBasisMethod,
        from_ts: int,
) -> None:
    _process(database=database, method=method, events=[
        _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=3, amount='1.5', event_type=HistoryEventType.TRANSFER, address=TEST_ADDR2),
        _event(at=4, amount='1', event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2),
        _event(at=5, amount='2', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2),
        _event(at=6, amount='0.5', event_type=HistoryEventType.SPEND),
    ])
    assert len(rows := _rows(database)) == 7

    with database.user_write() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO key_value_cache(name, value) VALUES (?, ?)',
            [
                (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value, str(from_ts)),
                (DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value, '1'),
            ],
        )

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == rows


@pytest.mark.parametrize(('method', 'consumed', 'pnl'), [
    (CostBasisMethod.FIFO, [(1, '0.5'), (2, '1')], 4000),
    (CostBasisMethod.LIFO, [(1, '0.5'), (0, '1')], 5000),
    (CostBasisMethod.HIFO, [(2, '0.5'), (0, '1')], 5500),
    (CostBasisMethod.ACB, [(1, '0.5'), (2, '1')], 4500),
])
def test_resume_from_stale_marker(
        database: DBHandler,
        queried_prices: list[tuple[str, Timestamp]],
        method: CostBasisMethod,
        consumed: list[tuple[int, str]],
        pnl: int,
) -> None:
    identifiers = _process(database=database, method=method, events=_three_lots_and_a_spend())
    rows_before = _rows(database, f'id, {ROW_COLUMNS}')
    with database.conn.read_ctx() as cursor:
        assert database.get_static_caches(cursor=cursor, names=(
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
        )) == (None, None)
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        ) is not None

    queried_prices.clear()
    with database.user_write() as write_cursor:
        spent = str(DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_event(at=5, amount='1.5', event_type=HistoryEventType.SPEND),
        ))

    # Adding an event marks both pipelines. The balances were not processed here, so their
    # marker is still at the first event, while the cost basis one starts at the new event.
    with database.conn.read_ctx() as cursor:
        assert database.get_static_caches(cursor=cursor, names=(
            DBCacheStatic.STALE_BALANCES_FROM_TS,
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        )) == (str(_ts_ms(1)), str(_ts_ms(5)))

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert queried_prices == [('ETH', _ts(5))]  # the basis of the earlier lots comes from their rows  # noqa: E501
    assert _rows(database, f'id, {ROW_COLUMNS}')[:-1] == rows_before
    assert _spend_row(database, spent)[:2] == (
        [(identifiers[idx], FVal(amount)) for idx, amount in consumed],
        FVal(pnl),
    )
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) is None


@pytest.mark.usefixtures('queried_prices')
def test_rate_limited_prices_keep_the_pass_stale(database: DBHandler) -> None:
    def rate_limited_at_two(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == _ts(2):
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=True,
            )
        return Price(FVal(1000))

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        # as on a first pass over events that were there before the markers existed
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = rate_limited_at_two
        assert process_cost_basis(database, database.msg_aggregator) is False

    assert len(_rows(database)) == 1
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(2))
    assert process_cost_basis(database, database.msg_aggregator) is True  # prices are back
    assert len(_rows(database)) == 2


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('delete_flushed', [False, True])
def test_unfinished_pass_keeps_progress_until_events_change(
        database: DBHandler,
        delete_flushed: bool,
) -> None:
    def unprocessed_from_ts() -> TimestampMS | None:
        with database.conn.read_ctx() as cursor:
            return get_unprocessed_from_ts(cursor=cursor, database=database)

    with database.user_write() as write_cursor:
        identifiers = [identifier for at in (1, 2, 3, 4) if (identifier := DBHistoryEvents(
            database,
        ).add_history_event(
            write_cursor=write_cursor,
            event=_event(at=at, amount='1', event_type=HistoryEventType.RECEIVE),
        )) is not None]

    apply = _CostBasisPass.apply

    def apply_until_three(
            self: _CostBasisPass,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry | None,
            treat_eth2_as_eth: bool,
            swap_fee_events: Sequence[HistoryBaseEntry] = (),
    ) -> None:
        if event.timestamp == _ts_ms(3):
            raise AssertionError('the pass dies at the third event')
        apply(
            self,
            event=event,
            next_event=next_event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swap_fee_events=swap_fee_events,
        )

    with (
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 1),
        patch.object(_CostBasisPass, 'apply', apply_until_three),
        pytest.raises(AssertionError),
    ):
        process_cost_basis(database, database.msg_aggregator)

    assert unprocessed_from_ts() == _ts_ms(3)
    assert _rows(database, 'event_identifier') == [(identifier,) for identifier in identifiers[:2]]

    with database.user_write() as write_cursor:  # a change may make what the pass wrote outdated
        if delete_flushed:
            write_cursor.execute(
                'DELETE FROM history_events WHERE identifier=?', (identifiers[0],),
            )
        else:
            DBHistoryEvents(database).add_history_event(
                write_cursor=write_cursor,
                event=_event(at=5, amount='1', event_type=HistoryEventType.RECEIVE),
            )
    assert unprocessed_from_ts() == 0

    _set_method(database, CostBasisMethod.LIFO)  # also before any pass finished
    assert _rows(database) == []

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert unprocessed_from_ts() is None
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM key_value_cache WHERE name LIKE ?',
            ('cost_basis_pass_%',),
        ).fetchone()[0] == 0


@pytest.mark.parametrize(('rule', 'pnl'), [
    (None, 0),  # an event without a rule only moves lots
    ({'taxable': False}, 0),
    ({}, 3000),  # worth 4000 with a basis of 1000
    ({'count_cost_basis_pnl': False, 'count_entire_amount_spend': True}, -4000),
    ({'count_entire_amount_spend': True}, -1000),
])
@pytest.mark.usefixtures('queried_prices')
def test_spend_realizes_what_its_rule_says(
        database: DBHandler,
        rule: dict[str, bool] | None,
        pnl: int,
) -> None:
    if rule is not None:
        _add_rule(
            database=database,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            taxable=rule.get('taxable', True),
            count_entire_amount_spend=rule.get('count_entire_amount_spend', False),
            count_cost_basis_pnl=rule.get('count_cost_basis_pnl', True),
        )

    acquired, spent = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=4, amount='1', event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE),  # noqa: E501
    ])
    assert _spend_row(database, spent) == ([(acquired, FVal(1))], FVal(pnl), FVal(1000), FVal(0))


@pytest.mark.usefixtures('queried_prices')
def test_rule_of_an_event_overrides_and_reprocesses(database: DBHandler) -> None:
    _add_rule(database, HistoryEventType.SPEND, HistoryEventSubType.FEE, taxable=False)
    _, spent = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=4, amount='1', event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE),  # noqa: E501
    ])
    assert _spend_row(database, spent)[1] == FVal(0)

    _add_rule(database, HistoryEventType.SPEND, HistoryEventSubType.FEE, event_ids=[int(spent)])
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, spent)[1] == FVal(3000)
    assert len(_rows(database)) == 2


@pytest.mark.usefixtures('queried_prices')
def test_reassigned_event_rule_does_not_become_generic(database: DBHandler) -> None:
    _, first_fee, second_fee = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
        _event(at=4, amount='1', event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE),  # noqa: E501
        _event(at=5, amount='1', event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE),  # noqa: E501
    ])
    _add_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        event_ids=[int(first_fee)],
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, first_fee)[1] == FVal(3000)

    _add_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        taxable=False,
        event_ids=[int(first_fee)],
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, first_fee)[1] == FVal(0)
    assert _spend_row(database, second_fee)[1] == FVal(0)


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('received_asset', [A_DAI, A_ETH2])
@pytest.mark.usefixtures('queried_prices')
def test_basis_transfer_carries_the_lots_across_asset_conversion(
        database: DBHandler,
        method: CostBasisMethod,
        received_asset: Asset,
) -> None:
    _add_rule(
        database=database,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    spend_asset = A_DAI if received_asset == A_DAI else A_ETH
    acquired, wrapped, received, spent = _process(
        database=database,
        method=method,
        treat_eth2_as_eth=True,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(
                at=6,
                amount='2',
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ), _event(
                at=6,
                amount='4',
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=received_asset,
                tx_ref=tx_ref,
                sequence_index=1,
            ),
            _event(at=7, amount='1', event_type=HistoryEventType.SPEND, asset=spend_asset),
        ],
    )
    assert _spend_row(database, wrapped) == ([(acquired, FVal(2))], FVal(0), FVal(2000), FVal(0))
    assert _rows(
        database=database,
        columns='event_identifier, asset, direction, lot_created_id, basis_per_unit, basis_source',
    )[2] == (int(received), spend_asset.identifier, 'receive', acquired, '500', 'transfer_in')
    assert _spend_row(database, spent) == (
        [(acquired, FVal(1))],
        FVal(-499 if spend_asset == A_DAI else 1000),
        FVal(500),
        FVal(1500),
    )


@pytest.mark.usefixtures('queried_prices')
def test_basis_transfer_records_missing_cost_basis_when_source_is_short(
        database: DBHandler,
) -> None:
    """A basis transfer whose source bucket holds fewer units than the outgoing leg records
    an open `MISSING_COST_BASIS` issue on that outgoing leg."""
    _add_rule(
        database=database,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    _acquired, wrapped, _received = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(
                at=6,
                amount='2',
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ),
            _event(
                at=6,
                amount='4',
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_DAI,
                tx_ref=tx_ref,
                sequence_index=1,
            ),
        ],
    )
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS, state=IssueState.OPEN),
    )
    assert len(issues) == 1
    issue = issues[0]
    assert issue.event_identifier == int(wrapped)
    assert issue.payload['requested_amount'] == '2'
    assert issue.payload['covered_amount'] == '1'
    assert issue.payload['uncovered_amount'] == '1'
    assert issue.payload['fallback_basis'] == '0'


def _set_method(database: DBHandler, method: CostBasisMethod) -> None:
    with database.user_write() as write_cursor:
        database.set_settings(write_cursor, ModifiableDBSettings(cost_basis_method=method))


@pytest.mark.usefixtures('queried_prices')
def test_method_switch_wipes_and_reprocesses_only_the_cost_basis(database: DBHandler) -> None:
    def balance_state() -> list[tuple[Any, ...]]:
        with database.conn.read_ctx() as cursor:
            return cursor.execute(
                'SELECT name, value FROM key_value_cache WHERE name LIKE ? '
                'UNION ALL SELECT metric_key, metric_value FROM event_metrics',
                ('stale_balances_%',),
            ).fetchall()

    _process(database=database, method=CostBasisMethod.FIFO, events=_three_lots_and_a_spend())
    process_historical_balances(database, database.msg_aggregator)
    fifo_rows, balances = _rows(database), balance_state()
    assert sorted(key for key, _ in balances) == ['balance'] * 4 + [
        DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value,
    ]

    _set_method(database, CostBasisMethod.FIFO)  # setting the same method changes nothing
    assert _rows(database) == fifo_rows

    _set_method(database, CostBasisMethod.LIFO)
    assert _rows(database) == []
    with database.conn.read_ctx() as cursor:
        stale_from_ts, modification_ts = database.get_static_caches(cursor=cursor, names=(
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
        ))
    assert stale_from_ts == '0'
    assert modification_ts is not None

    assert process_cost_basis(database, database.msg_aggregator) is True
    lifo_rows = _rows(database)
    assert {row[-1] for row in lifo_rows} == {'lifo'}
    assert len(lifo_rows) == len(fifo_rows)

    # back and forth before the next pass ends up at the method that is set last
    _set_method(database, CostBasisMethod.HIFO)
    _set_method(database, CostBasisMethod.FIFO)
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == fifo_rows
    assert balance_state() == balances


@pytest.mark.usefixtures('queried_prices')
def test_spend_separates_the_gain_on_lots_held_past_the_taxfree_period(
        database: DBHandler,
) -> None:
    acquired = _process(database=database, method=CostBasisMethod.FIFO, taxfree_after_period=2, events=[  # noqa: E501
        _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=3, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(at=5, amount='2.5', event_type=HistoryEventType.SPEND),
    ])[:3]
    lots, proceeds, realized_pnl, taxfree_pnl = _rows(
        database=database,
        columns='lots_consumed_json, proceeds, realized_pnl, taxfree_pnl',
    )[-1]
    # at 5 the lots of 1 and 2 were held for more than 2 seconds, the one of 3 was not
    assert [(lot['lot_id'], lot['acquired_at'], lot['taxable']) for lot in json.loads(lots)] == [
        (acquired[0], _ts(1), False),
        (acquired[1], _ts(2), False),
        (acquired[2], _ts(3), True),
    ]
    assert proceeds == '12500'
    assert realized_pnl == '1500'  # half a unit worth 2500 that was bought for 1000
    assert taxfree_pnl == '6000'  # two units worth 10000 that were bought for 4000


def _mixed_history() -> list[EvmEvent | HistoryEvent]:
    """A receive, a swap, a transfer to TEST_ADDR2 and spends from both accounts."""
    tx_ref = make_evm_tx_hash()
    return [
        _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
        _event(
            at=2,
            amount='0.5',
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            tx_ref=tx_ref,
        ),
        _event(
            at=2,
            amount='1500',
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_DAI,
            tx_ref=tx_ref,
            sequence_index=1,
        ),
        _event(at=3, amount='1', event_type=HistoryEventType.TRANSFER, address=TEST_ADDR2),
        _event(at=4, amount='1', event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2),
        _event(at=5, amount='1.5', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2),
        _event(at=6, amount='0.25', event_type=HistoryEventType.SPEND),
    ]


@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_crashed_pass_resumes_from_committed_progress(
        database: DBHandler,
        queried_prices: list[tuple[str, Timestamp]],
        method: CostBasisMethod,
) -> None:
    events = _mixed_history()
    _add_rule(database, HistoryEventType.SPEND)
    _add_rule(
        database=database,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    with database.user_write() as write_cursor:
        database.set_settings(write_cursor, ModifiableDBSettings(cost_basis_method=method))
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=events)

    apply = _CostBasisPass.apply

    def crash_at_five(
            self: _CostBasisPass,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry | None,
            treat_eth2_as_eth: bool,
            swap_fee_events: Sequence[HistoryBaseEntry] = (),
    ) -> None:
        if event.timestamp == _ts_ms(5) and self.uk_plan is None:
            raise RuntimeError('deterministic crash after committed batches')
        apply(
            self,
            event=event,
            next_event=next_event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swap_fee_events=swap_fee_events,
        )

    with (
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 2),
        patch.object(_CostBasisPass, 'apply', crash_at_five),
        pytest.raises(RuntimeError, match='deterministic crash after committed batches'),
    ):
        process_cost_basis(database, database.msg_aggregator)

    committed_rows = _rows(database, f'id, {ROW_COLUMNS}')
    assert len(committed_rows) == 5
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        ) is not None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
        ) == '0'

    queried_prices.clear()
    assert process_cost_basis(database, database.msg_aggregator) is True
    if method == CostBasisMethod.UK:
        # All events are on the same day. Recompute the daily average, sharing prices
        # between the planning and writing passes, including both quotes for the swap.
        assert queried_prices == [
            ('ETH', _ts(1)), ('ETH', _ts(2)), (A_DAI.identifier, _ts(2)),
            ('ETH', _ts(4)), ('ETH', _ts(5)), ('ETH', _ts(6)),
        ]
    else:
        assert queried_prices == (
            [('ETH', _ts(4)), ('ETH', _ts(5)), (A_DAI.identifier, _ts(5)),
             ('ETH', _ts(6)), (A_DAI.identifier, _ts(6))]
            if method == CostBasisMethod.FRANCE
            else [('ETH', _ts(4)), ('ETH', _ts(5)), ('ETH', _ts(6))]
        )
    resumed_rows_with_ids = _rows(database, f'id, {ROW_COLUMNS}')
    if method != CostBasisMethod.UK:
        assert resumed_rows_with_ids[:len(committed_rows)] == committed_rows
    resumed_rows = _rows(database)

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        ) is not None

    # Compare against an uninterrupted pass from scratch.
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM event_cost_basis')
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?)',
            (
                DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS.value,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
            ),
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == resumed_rows


def _checkpoint_timestamps(database: DBHandler) -> list[int]:
    with database.conn.read_ctx() as cursor:
        return [row[0] for row in cursor.execute(
            'SELECT timestamp FROM cost_basis_checkpoints ORDER BY timestamp',
        )]


def _process_counting_applied(database: DBHandler) -> list[int]:
    """Process the cost basis and return the timestamps of the events the pass applied."""
    applied: list[int] = []
    apply = _CostBasisPass.apply

    def counting_apply(
            self: _CostBasisPass,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry | None,
            treat_eth2_as_eth: bool,
            swap_fee_events: Sequence[HistoryBaseEntry] = (),
    ) -> None:
        applied.append(event.timestamp)
        apply(
            self,
            event=event,
            next_event=next_event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swap_fee_events=swap_fee_events,
        )

    with patch.object(_CostBasisPass, 'apply', counting_apply):
        assert process_cost_basis(database, database.msg_aggregator) is True

    return applied


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.usefixtures('queried_prices')
def test_pass_resumes_from_the_last_checkpoint_before_the_stale_events(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        identifiers = _process(database=database, method=method, events=_mixed_history())
        # No checkpoint splits a swap or a UK day. The last one follows the last event.
        uk = method == CostBasisMethod.UK
        intraday = [] if uk else [_ts_ms(at) for at in range(2, 7)]
        assert _checkpoint_timestamps(database) == [*intraday, _ts_ms(6) + 1]

        with database.user_write() as write_cursor:
            DBHistoryEvents(database).add_history_event(
                write_cursor=write_cursor,
                event=_event(at=7, amount='0.25', event_type=HistoryEventType.SPEND),
            )
        # UK plans and then applies the complete day, even for an append.
        full_pass = [_ts_ms(at) for at in (1, 2, 2, 3, 4, 5, 6, 7)] * (2 if uk else 1)
        if uk:
            expected = full_pass
        elif method == CostBasisMethod.CANADA:
            expected = [_ts_ms(6), _ts_ms(7)]  # The append changes the loss at 6.
        else:
            expected = [_ts_ms(7)]
        assert _process_counting_applied(database) == expected

        with database.user_write() as write_cursor:
            write_cursor.execute(
                'UPDATE history_events SET amount = ? WHERE identifier = ?',
                ('2', int(identifiers[4])),
            )
            write_cursor.executemany(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                [
                    (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value, str(_ts_ms(4))),
                    (DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value, '1'),
                ],
            )
        assert _process_counting_applied(database) == (full_pass if uk else full_pass[4:])
        if not uk:
            intraday.append(_ts_ms(7))
        assert _checkpoint_timestamps(database) == [*intraday, _ts_ms(7) + 1]
        resumed_rows = _rows(database)

        with database.user_write() as write_cursor:  # compare against a pass from scratch
            write_cursor.execute('DELETE FROM event_cost_basis')
            write_cursor.execute('DELETE FROM cost_basis_checkpoints')
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name = ?',
                (DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS.value,),
            )
        assert _process_counting_applied(database) == full_pass
        assert _rows(database) == resumed_rows


@pytest.mark.usefixtures('queried_prices')
def test_rule_change_marks_the_cost_basis_stale_from_the_first_event_it_affects(
        database: DBHandler,
) -> None:
    def stale_from_ts() -> str | None:
        with database.conn.read_ctx() as cursor:
            return database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            )

    _, first_fee, second_fee = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
        _event(at=4, amount='1', event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE),  # noqa: E501
        _event(at=5, amount='1', event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE),  # noqa: E501
    ])
    assert stale_from_ts() is None
    _add_rule(database, HistoryEventType.SPEND, HistoryEventSubType.FEE, event_ids=[int(second_fee)])  # noqa: E501
    assert stale_from_ts() == str(_ts_ms(5))
    _add_rule(database, HistoryEventType.SPEND, HistoryEventSubType.FEE)
    assert stale_from_ts() == str(_ts_ms(4))

    assert process_cost_basis(database, database.msg_aggregator) is True
    _add_rule(database, HistoryEventType.DEPOSIT)  # no event of the type, so nothing is stale
    assert stale_from_ts() is None
    assert _spend_row(database, first_fee)[1] == FVal(3000)


def test_spend_with_invalid_amount_includes_event_details_in_error(
        database: DBHandler,
) -> None:
    with database.conn.read_ctx() as cursor:
        settings = database.get_settings(cursor)
    lots = BucketLots[Bucket](settings)
    bucket = Bucket(
        location=str(LOCATION_ETHEREUM),
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_ETH.identifier,
    )
    lots.obtain(
        bucket=bucket,
        lot_id='1',
        amount=FVal('1'),
        basis_per_unit=FVal('1000'),
        timestamp=_ts(1),
    )
    spend_event = _event(at=2, amount='-0.5', event_type=HistoryEventType.SPEND)
    with pytest.raises(
        AssertionError,
        match=f'Used amount must be in the interval \\[0, 1\\] but it was -0\\.5 for {spend_event!s}',  # noqa: E501
    ):
        lots.spend(
            bucket=bucket,
            asset=A_ETH,
            amount=spend_event.amount,
            timestamp=_ts(2),
            event=spend_event,
        )


@pytest.mark.usefixtures('queried_prices')
def test_negative_amount_event_records_data_issue_and_blocks_only_its_bucket(
        database: DBHandler,
) -> None:
    identifiers = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR1),  # noqa: E501
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2),  # noqa: E501
            _event(at=2, amount='-0.5', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1),  # noqa: E501
            _event(at=3, amount='1', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2),
            _event(at=4, amount='0.5', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1),  # noqa: E501
        ],
    )
    assert sorted(_rows(database, 'event_identifier, location_label, direction')) == [
        (int(identifiers[0]), TEST_ADDR1, 'receive'),
        (int(identifiers[1]), TEST_ADDR2, 'receive'),
        (int(identifiers[3]), TEST_ADDR2, 'spend'),
    ]
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INVALID_EVENT_AMOUNT),
    )
    assert len(issues) == 1
    assert issues[0].state == IssueState.OPEN
    assert issues[0].location == str(LOCATION_ETHEREUM)
    assert issues[0].location_label == TEST_ADDR1
    assert issues[0].asset == A_ETH.identifier
    assert issues[0].payload == {
        'event_identifier': int(identifiers[2]),
        'amount': '-0.5',
    }
    with database.conn.read_ctx() as cursor:
        assert database.get_static_caches(cursor=cursor, names=(
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        )) == (None, None)
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        ) is not None

    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE history_events SET amount = ? WHERE identifier = ?',
            ('0.5', int(identifiers[2])),
        )
        write_cursor.executemany(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
            [
                (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value, str(_ts_ms(2))),
                (DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value, '1'),
            ],
        )

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert sorted(_rows(database, 'event_identifier, location_label, direction')) == [
        (int(identifiers[0]), TEST_ADDR1, 'receive'),
        (int(identifiers[1]), TEST_ADDR2, 'receive'),
        (int(identifiers[2]), TEST_ADDR1, 'spend'),
        (int(identifiers[3]), TEST_ADDR2, 'spend'),
        (int(identifiers[4]), TEST_ADDR1, 'spend'),
    ]
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INVALID_EVENT_AMOUNT),
    )
    assert len(issues) == 1
    assert issues[0].state == IssueState.RESOLVED


@pytest.mark.usefixtures('queried_prices')
def test_setting_and_rule_changes_during_startup_keep_stale_marker(
        database: DBHandler,
) -> None:
    """A setting or rule change after startup reads inputs must not be cleared on completion."""
    _add_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor,
            ModifiableDBSettings(cost_basis_method=CostBasisMethod.FIFO),
        )
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=_three_lots_and_a_spend(),
        )

    # Synchronized method change between get_settings() (which already read FIFO) and _Rules().
    entered_rules = threading.Event()
    method_changed = threading.Event()
    original_rules_init = _Rules.__init__

    def paused_rules_init(
            self: _Rules,
            database: DBHandler,
            cursor: DBCursor | None = None,
    ) -> None:
        entered_rules.set()
        assert method_changed.wait(timeout=5)
        original_rules_init(self, database, cursor=cursor)

    def switch_method_concurrently() -> None:
        assert entered_rules.wait(timeout=5)
        _set_method(database, CostBasisMethod.LIFO)
        method_changed.set()

    worker = threading.Thread(target=switch_method_concurrently)
    worker.start()
    try:
        with patch.object(_Rules, '__init__', paused_rules_init):
            assert process_cost_basis(database, database.msg_aggregator) is True
    finally:
        worker.join(timeout=5)
    assert not worker.is_alive()

    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == 0

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert {row[-1] for row in _rows(database)} == {'lifo'}
    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) is None

    # Synchronized rule change between _Rules() (which already read old rules) and reading events.
    with database.user_write() as write_cursor:
        fee_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=5,
                amount='0.5',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
            ),
        )
    assert fee_id is not None

    entered_events = threading.Event()
    rule_changed = threading.Event()
    original_get_events = DBHistoryEvents.get_history_events_internal

    def paused_get_events(
            self: DBHistoryEvents,
            cursor: DBCursor,
            filter_query: Any,
    ) -> list[HistoryBaseEntry]:
        entered_events.set()
        assert rule_changed.wait(timeout=5)
        return original_get_events(self, cursor=cursor, filter_query=filter_query)

    def add_rule_concurrently() -> None:
        assert entered_events.wait(timeout=5)
        _add_rule(
            database=database,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            event_ids=[fee_id],
        )
        rule_changed.set()

    worker = threading.Thread(target=add_rule_concurrently)
    worker.start()
    try:
        with patch.object(DBHistoryEvents, 'get_history_events_internal', paused_get_events):
            assert process_cost_basis(database, database.msg_aggregator) is True
    finally:
        worker.join(timeout=5)
    assert not worker.is_alive()

    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == _ts_ms(5)

    assert process_cost_basis(database, database.msg_aggregator) is True
    # LIFO consumed 1 ETH @ 2000 and 0.5 ETH @ 3000 at t=4, leaving 0.5 ETH @ 3000 for t=5 @ 5000.
    assert _spend_row(database, str(fee_id))[1] == FVal(1000)


@pytest.mark.usefixtures('queried_prices')
def test_edit_history_event_invalidates_cost_basis_on_all_consumed_fields(
        database: DBHandler,
) -> None:
    events_db = DBHistoryEvents(database)
    evm_event = _event(
        at=3,
        amount='1',
        event_type=HistoryEventType.TRANSFER,
        address=TEST_ADDR2,
    )
    btc_event = HistoryEvent(
        group_identifier='btc_tx',
        sequence_index=0,
        timestamp=_ts_ms(4),
        location=LOCATION_BITCOIN,
        location_label='bc1q000000000000000000000000000000000000000',
        asset=A_BTC,
        amount=FVal('1'),
        notes='Transfer 1 BTC to 1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa',
        event_type=HistoryEventType.TRANSFER,
        event_subtype=HistoryEventSubType.NONE,
    )
    evm_id_str, btc_id_str = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[evm_event, btc_event],
    )
    evm_event.identifier = int(evm_id_str)
    btc_event.identifier = int(btc_id_str)

    def stale_from_ts() -> str | None:
        with database.conn.read_ctx() as cursor:
            return database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            )

    def edit_and_assert_stale(
            event: EvmEvent | HistoryEvent,
            expected_from_ts: str | None,
    ) -> None:
        with database.user_write() as write_cursor:
            events_db.edit_history_event(
                write_cursor=write_cursor,
                event=event,
                mapping_state=HistoryMappingState.CUSTOMIZED,
            )
        assert stale_from_ts() == expected_from_ts
        if expected_from_ts is not None:
            assert process_cost_basis(database, database.msg_aggregator) is True
            assert stale_from_ts() is None

    # Non-Bitcoin notes-only edit does not invalidate.
    evm_event.notes = 'plain memo'
    edit_and_assert_stale(evm_event, None)

    # Counterparty-only edit invalidates.
    evm_event.counterparty = 'uniswap-v3'
    edit_and_assert_stale(evm_event, str(_ts_ms(3)))

    # Address-only edit invalidates.
    evm_event.address = TEST_ADDR1
    edit_and_assert_stale(evm_event, str(_ts_ms(3)))

    # Location-only edit invalidates.
    evm_event.location = LOCATION_OPTIMISM
    edit_and_assert_stale(evm_event, str(_ts_ms(3)))

    # Group identifier-only edit invalidates.
    evm_event.group_identifier = 'edited_group'
    edit_and_assert_stale(evm_event, str(_ts_ms(3)))

    # Sequence index-only edit invalidates.
    evm_event.sequence_index = 2
    edit_and_assert_stale(evm_event, str(_ts_ms(3)))

    # Moving timestamp forward still marks stale from the minimum of old and new timestamps.
    evm_event.timestamp = _ts_ms(6)
    edit_and_assert_stale(evm_event, str(_ts_ms(3)))

    # Moving timestamp backward marks stale from the new earlier timestamp.
    evm_event.timestamp = _ts_ms(2)
    edit_and_assert_stale(evm_event, str(_ts_ms(2)))

    # Bitcoin notes edit can change counterparty address extraction and invalidates.
    btc_event.notes = 'Transfer 1 BTC to 1BoatSLRHtKNngkdXEeobR76b53LETtpyT'
    edit_and_assert_stale(btc_event, str(_ts_ms(4)))

    # ETH2 consolidation source/target validator index edits in extra_data invalidate.
    consolidate_event = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=_ts_ms(5),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.CONSOLIDATE,
        asset=A_ETH,
        amount=ZERO,
        counterparty=CPT_ETH2,
        extra_data={'source_validator_index': 10, 'target_validator_index': 20},
    )
    with database.user_write() as write_cursor:
        consolidate_event.identifier = events_db.add_history_event(
            write_cursor=write_cursor,
            event=consolidate_event,
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert stale_from_ts() is None

    consolidate_event.extra_data = {'source_validator_index': 11, 'target_validator_index': 20}
    edit_and_assert_stale(consolidate_event, str(_ts_ms(5)))

    consolidate_event.extra_data = {'source_validator_index': 11, 'target_validator_index': 21}
    edit_and_assert_stale(consolidate_event, str(_ts_ms(5)))


def test_swap_fee_partition_reads_each_slice_once(database: DBHandler) -> None:
    """A fee in an early swap should not require visiting every later swap again."""
    _init_cost_basis_db(database, swap_rule=True)
    tx_ref = make_evm_tx_hash()
    events: list[EvmEvent] = []
    for _ in range(25):
        for subtype, asset in (
            (HistoryEventSubType.SPEND, A_ETH),
            (HistoryEventSubType.RECEIVE, A_DAI),
            (HistoryEventSubType.FEE, A_ETH),
        ):
            event = _event(
                1, '1', HistoryEventType.TRADE, subtype, asset=asset,
                tx_ref=tx_ref, sequence_index=len(events),
            )
            event.identifier = len(events) + 1
            events.append(event)

    group = MagicMock(spec=list)
    group.__iter__.side_effect = lambda: iter(events)
    group.__len__.return_value = len(events)
    group.__getitem__.side_effect = events.__getitem__
    assert _partition_group_slices(
        group_events=group, rules=_Rules(database), ignored_asset_ids=set(),
        treat_eth2_as_eth=False, standalone_ids=set(),
    ) == ([events[i:i + 3] for i in range(0, len(events), 3)], [], [], [])
    assert group.__getitem__.call_count < 4 * len(events)


@pytest.mark.usefixtures('queried_prices')
def test_swap_fees_follow_include_fees_in_cost_basis(database: DBHandler) -> None:
    """Swap fee legs fold into acquired basis when include_fees_in_cost_basis is enabled, and
    are realized as standalone fee spends when disabled."""
    tx_crypto = make_evm_tx_hash()
    tx_fiat = make_evm_tx_hash()
    acquired, spent, received, fee, fiat_spent, _, fiat_fee = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_crypto2crypto=True,
        include_fees_in_cost_basis=True,
        events=[
            _event(at=1, amount='3', event_type=HistoryEventType.RECEIVE),
            _event(
                at=3,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_crypto,
            ),
            _event(
                at=3,
                amount='2000',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                tx_ref=tx_crypto,
                sequence_index=1,
            ),
            _event(
                at=3,
                amount='0.1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=tx_crypto,
                sequence_index=2,
            ),
            _event(
                at=4,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_fiat,
            ),
            _event(
                at=4,
                amount='4000',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USD,
                tx_ref=tx_fiat,
                sequence_index=1,
            ),
            _event(
                at=4,
                amount='0.1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=tx_fiat,
                sequence_index=2,
            ),
        ],
    )
    # 1 ETH ($2000) -> 2000 DAI with 0.1 ETH ($200) fee => $2200 DAI lot (1.1/DAI).
    assert _spend_row(database, spent) == ([(acquired, FVal(1))], FVal(1000), FVal(1000), FVal(2000))  # noqa: E501
    assert _rows(database, 'event_identifier, basis_per_unit, basis_source')[2] == (
        int(received), '1.1', 'price_oracle',
    )
    assert _spend_row(database, fee) == (
        [(acquired, FVal('0.1'))], FVal(0), FVal(100), FVal(1900),
    )
    # Selling 1 ETH for $4000 USD with 0.1 ETH ($400) fee => $3600 proceeds, $2600 realized PnL.
    assert _spend_row(database, fiat_spent) == (
        [(acquired, FVal(1))], FVal(2600), FVal(1000), FVal(900),
    )
    assert _spend_row(database, fiat_fee) == (
        [(acquired, FVal('0.1'))], FVal(0), FVal(100), FVal(800),
    )

    # Toggling include_fees_in_cost_basis wipes and invalidates the materialized rows.
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor,
            ModifiableDBSettings(include_fees_in_cost_basis=False),
        )
    assert _rows(database) == []
    assert process_cost_basis(database, database.msg_aggregator) is True

    # DAI lot is now $2000 (1/DAI), and fees realize expense (-value) + gain (value - basis).
    assert _rows(database, 'event_identifier, basis_per_unit, basis_source')[2] == (
        int(received), '1', 'price_oracle',
    )
    assert _spend_row(database, fee) == (
        [(acquired, FVal('0.1'))], FVal(-100), FVal(100), FVal(1900),
    )
    assert _spend_row(database, fiat_spent) == (
        [(acquired, FVal(1))], FVal(3000), FVal(1000), FVal(900),
    )
    assert _spend_row(database, fiat_fee) == (
        [(acquired, FVal('0.1'))], FVal(-100), FVal(100), FVal(800),
    )


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_eth2_pre_shapella_staking_reward_follows_withdrawal_setting(
        database: DBHandler,
) -> None:
    """Pre-Shapella Kraken ETH2 staking rewards are skipped when withdrawal-time taxation is
    enabled (matching legacy HistoryEvent.process), while non-Kraken rewards, post-Shapella
    rewards, and ETH withdrawals still create lots."""
    t_pre = Timestamp(SHAPPELA_TIMESTAMP - 1000)
    t_post_reward = Timestamp(SHAPPELA_TIMESTAMP + 500)
    t_withdrawal = Timestamp(SHAPPELA_TIMESTAMP + 1000)
    t_spend = Timestamp(SHAPPELA_TIMESTAMP + 2000)
    staking_prices = {
        t_pre: Price(FVal(1000)),
        t_post_reward: Price(FVal(1500)),
        t_withdrawal: Price(FVal(2000)),
        t_spend: Price(FVal(3000)),
    }

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset in (A_ETH, A_ETH2):
            return staking_prices[timestamp]
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=TEST_ADDR1,
            )],
        )

    events: list[Any] = [
        HistoryEvent(
            group_identifier='pre_shapella_eth2_reward',
            sequence_index=0,
            timestamp=TimestampMS(t_pre * 1000),
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR2,
            asset=A_ETH2,
            amount=FVal('1'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
        ),
        HistoryEvent(
            group_identifier='kraken_pre_shapella_reward',
            sequence_index=0,
            timestamp=TimestampMS(t_pre * 1000),
            location=LOCATION_KRAKEN,
            location_label='kraken',
            asset=A_ETH2,
            amount=FVal('1'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
        ),
        HistoryEvent(
            group_identifier='kraken_post_shapella_reward',
            sequence_index=0,
            timestamp=TimestampMS(t_post_reward * 1000),
            location=LOCATION_KRAKEN,
            location_label='kraken',
            asset=A_ETH2,
            amount=FVal('1'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
        ),
        EthWithdrawalEvent(
            validator_index=42,
            timestamp=TimestampMS(t_withdrawal * 1000),
            amount=FVal('1'),
            withdrawal_address=TEST_ADDR1,
            is_exit=False,
        ),
        HistoryEvent(
            group_identifier='kraken_spend',
            sequence_index=0,
            timestamp=TimestampMS(t_spend * 1000),
            location=LOCATION_KRAKEN,
            location_label='kraken',
            asset=A_ETH2,
            amount=FVal('1'),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
        ),
        EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(t_spend * 1000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('1'),
            location_label=TEST_ADDR1,
        ),
    ]

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        (
            pre_eth_reward,
            pre_kraken_reward,
            post_kraken_reward,
            withdrawal,
            kraken_spend,
            eth_spend,
        ) = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            treat_eth2_as_eth=True,
            taxfree_after_period=2500,
            eth_staking_taxable_after_withdrawal_enabled=True,
            events=events,
        )

        # Pre-Shapella Kraken reward is omitted; non-Kraken, post-Shapella, and withdrawal remain.
        assert _rows(database, 'event_identifier, direction, basis_per_unit') == [
            (int(pre_eth_reward), 'receive', '1000'),
            (int(post_kraken_reward), 'receive', '1500'),
            (int(withdrawal), 'receive', '2000'),
            (int(eth_spend), 'spend', None),
            (int(kraken_spend), 'spend', None),
        ]
        rows_by_id = {
            row[0]: row[1:]
            for row in _rows(
                database,
                'event_identifier, lots_consumed_json, realized_pnl, taxfree_pnl',
            )
        }
        # Kraken spend consumes post-Shapella lot (held 1500s < 2500s => taxable $1500 gain).
        lots, realized_pnl, taxfree_pnl = rows_by_id[int(kraken_spend)]
        assert [
            (lot['lot_id'], lot['acquired_at'], lot['taxable']) for lot in json.loads(lots)
        ] == [(post_kraken_reward, t_post_reward, True)]
        assert (realized_pnl, taxfree_pnl) == ('1500', '0')
        # Withdrawal lot was held 1000s (< 2500s), so the gain is taxable against its $2000 basis.
        lots, realized_pnl, taxfree_pnl = rows_by_id[int(eth_spend)]
        assert [
            (lot['lot_id'], lot['acquired_at'], lot['taxable']) for lot in json.loads(lots)
        ] == [(withdrawal, t_withdrawal, True)]
        assert (realized_pnl, taxfree_pnl) == ('1000', '0')

        # Disabling the setting invalidates existing rows and materializes pre-Shapella Kraken.
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor,
                ModifiableDBSettings(eth_staking_taxable_after_withdrawal_enabled=False),
            )
        assert _rows(database) == []
        assert process_cost_basis(database, database.msg_aggregator) is True

        assert _rows(database, 'event_identifier, direction, basis_per_unit') == [
            (int(pre_kraken_reward), 'receive', '1000'),
            (int(pre_eth_reward), 'receive', '1000'),
            (int(post_kraken_reward), 'receive', '1500'),
            (int(withdrawal), 'receive', '2000'),
            (int(eth_spend), 'spend', None),
            (int(kraken_spend), 'spend', None),
        ]
        rows_by_id = {
            row[0]: row[1:]
            for row in _rows(
                database,
                'event_identifier, lots_consumed_json, realized_pnl, taxfree_pnl',
            )
        }
        # Pre-Shapella Kraken lot was held 3000s (> 2500s), so the $2000 gain is tax-free.
        lots, realized_pnl, taxfree_pnl = rows_by_id[int(kraken_spend)]
        assert [
            (lot['lot_id'], lot['acquired_at'], lot['taxable']) for lot in json.loads(lots)
        ] == [(pre_kraken_reward, t_pre, False)]
        assert (realized_pnl, taxfree_pnl) == ('0', '2000')


def test_mark_stale_from_ts_advances_modification_markers_monotonically(
        database: DBHandler,
) -> None:
    """Repeated invalidations within the same millisecond still advance both modification markers,
    while from_ts only moves backward."""
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?, ?)',
            (
                DBCacheStatic.STALE_BALANCES_FROM_TS.value,
                DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
            ),
        )

    with patch('rotkehlchen.db.cache.ts_now_in_ms', return_value=1000):
        with database.user_write() as write_cursor:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=5000)
        with database.user_write() as write_cursor:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=7000)
        with database.user_write() as write_cursor:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=3000, include_balances=False)

    with database.conn.read_ctx() as cursor:
        assert database.get_static_caches(
            cursor=cursor,
            names=(
                DBCacheStatic.STALE_BALANCES_FROM_TS,
                DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
            ),
        ) == ('5000', '1001', '3000', '1002')


def test_repeated_append_only_passes_keep_bounded_checkpoints(database: DBHandler) -> None:
    """Repeated incremental append-only passes replace the terminal checkpoint instead of
    accumulating a snapshot per pass, while still keeping periodic interval checkpoints."""
    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal(1000 + int(timestamp)))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[_event(at=1, amount='1', event_type=HistoryEventType.RECEIVE)],
        )
        assert _checkpoint_timestamps(database) == [_ts_ms(1) + 1]

        # With the default 10_000 interval, repeated single-event appends keep 1 checkpoint.
        for second in range(2, 11):
            with database.user_write() as write_cursor:
                DBHistoryEvents(database).add_history_event(
                    write_cursor=write_cursor,
                    event=_event(at=second, amount='1', event_type=HistoryEventType.RECEIVE),
                )
            assert _process_counting_applied(database) == [_ts_ms(second)]
            assert _checkpoint_timestamps(database) == [_ts_ms(second) + 1]

        # With a small interval of 3, checkpoints stay bounded to floor(N / 3) + 1.
        with database.user_write() as write_cursor:
            write_cursor.execute('DELETE FROM event_cost_basis')
            write_cursor.execute('DELETE FROM cost_basis_checkpoints')
            write_cursor.execute('DELETE FROM history_events')
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name IN (?, ?, ?)',
                (
                    DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS.value,
                    DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                    DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
                ),
            )

        with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 3):
            for second in range(1, 11):
                with database.user_write() as write_cursor:
                    DBHistoryEvents(database).add_history_event(
                        write_cursor=write_cursor,
                        event=_event(at=second, amount='1', event_type=HistoryEventType.RECEIVE),
                    )
                assert _process_counting_applied(database) == [_ts_ms(second)]
                assert len(_checkpoint_timestamps(database)) <= second // 3 + 1

            assert _checkpoint_timestamps(database) == [
                _ts_ms(3) + 1, _ts_ms(6) + 1, _ts_ms(9) + 1, _ts_ms(10) + 1,
            ]
            incremental_rows = _rows(database)

            with database.user_write() as write_cursor:
                write_cursor.execute('DELETE FROM event_cost_basis')
                write_cursor.execute('DELETE FROM cost_basis_checkpoints')
                write_cursor.execute(
                    'DELETE FROM key_value_cache WHERE name = ?',
                    (DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS.value,),
                )
            assert process_cost_basis(database, database.msg_aggregator) is True
            assert _rows(database) == incremental_rows


def test_reset_accounting_rules_invalidates_event_specific_and_custom_rules(
        database: DBHandler,
        queried_prices: list[tuple[str, Timestamp]],
) -> None:
    """Resetting accounting rules marks the whole cost basis stale so events whose deleted
    event-specific or custom type rules are not restored by defaults are reprocessed."""
    _add_rule(database, HistoryEventType.LOSS, HistoryEventSubType.NONE, taxable=True)
    acquired, spend_specific, custom_loss = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.SPEND),
            _event(at=4, amount='1', event_type=HistoryEventType.LOSS),
        ],
    )
    # Attach an event-specific override making the spend non-taxable and rematerialize.
    _add_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.NONE,
        taxable=False,
        event_ids=[int(spend_specific)],
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(acquired), None),
        (int(spend_specific), '0'),
        (int(custom_loss), '3000'),
    ]

    # Reset rules to defaults that only include a generic SPEND rule (no LOSS rule and no
    # event-specific rule). Both previously customized events must become stale and update.
    updater = RotkiDataUpdater(msg_aggregator=database.msg_aggregator, user_db=database)
    default_rules = {
        UpdateType.ACCOUNTING_RULES.value: [{
            'event_type': HistoryEventType.SPEND.serialize(),
            'event_subtype': HistoryEventSubType.NONE.serialize(),
            'counterparty': None,
            'taxable': True,
            'count_entire_amount_spend': False,
            'count_cost_basis_pnl': True,
            'accounting_treatment': None,
        }],
    }
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        )
    with (
        patch.object(
            updater,
            '_get_remote_info_json',
            return_value={UpdateType.ACCOUNTING_RULES.value: {'latest': 1, 'limits': {}}},
        ),
        patch('rotkehlchen.db.updates.query_file', return_value=default_rules),
    ):
        updater.reset_accounting_rules()

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == '0'
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) is None

    assert process_cost_basis(database, database.msg_aggregator) is True
    # Event-specific non-taxable override is gone (SPEND now realizes 2000 from default rule);
    # custom LOSS rule is gone (LOSS now has no rule and realizes 0).
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(acquired), None),
        (int(spend_specific), '2000'),
        (int(custom_loss), '0'),
    ]


def test_ignored_actions_excluded_and_invalidated_on_toggle(
        database: DBHandler,
        queried_prices: list[tuple[str, Timestamp]],
) -> None:
    """Events whose group_identifier is in ignored_actions are excluded from lot tracking and
    realized PnL, and toggling ignored_actions marks cost basis stale from the group's first
    event."""
    ev1 = _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE)
    ev2 = _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE)
    ev3 = _event(at=4, amount='1', event_type=HistoryEventType.SPEND)
    lot1, lot2, spend = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[ev1, ev2, ev3],
    )
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(lot1), None),
        (int(lot2), None),
        (int(spend), '3000'),
    ]

    # Ignoring the first acquisition drops its row and shifts the spend onto lot2.
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        )
        database.add_to_ignored_action_ids(write_cursor, [ev1.group_identifier])

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(1))
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) is None

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(lot2), None),
        (int(spend), '1000'),
    ]

    # Ignoring the spend removes its row altogether.
    with database.user_write() as write_cursor:
        database.add_to_ignored_action_ids(write_cursor, [ev3.group_identifier])
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(4))
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'event_identifier, realized_pnl') == [(int(lot2), None)]

    # Un-ignoring both restores the original lots and realized PnL.
    with database.user_write() as write_cursor:
        database.remove_from_ignored_action_ids(
            write_cursor,
            [ev1.group_identifier, ev3.group_identifier],
        )
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(1))
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(lot1), None),
        (int(lot2), None),
        (int(spend), '3000'),
    ]


@pytest.fixture(name='spam_candidate')
def fixture_spam_candidate(database: DBHandler) -> EvmToken:
    """An ordinary token with no price that is flagged after its events have been saved."""
    return get_or_create_evm_token(
        userdb=database, chain_id=ChainID.ETHEREUM, evm_address=make_evm_address(),
        name='Example', symbol='TEST', decimals=8,
    )


@pytest.mark.parametrize('path', ['cost_basis', 'balances', 'restore'])
def test_spam_accounting_sync(
        database: DBHandler,
        spam_candidate: EvmToken,
        queried_prices: list[tuple[str, Timestamp]],
        path: str,
) -> None:
    """Global spam flags must reach the profile before either pass, including after a restore."""
    solana_token = get_or_create_solana_token(
        userdb=database, address=make_solana_address(), token_kind=TokenKind.SPL_TOKEN,
        name='Example', symbol='TEST', decimals=6,
    )
    events = _init_cost_basis_db(database)
    with database.user_write() as cursor:
        _add_evm_event(
            cursor, events, at=1, event_type=HistoryEventType.SPEND, asset=spam_candidate,
        )
        _add_evm_event(
            cursor, events, at=2, event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.BRIDGE, asset=spam_candidate,
        )
        _add_evm_event(cursor, events, at=3, event_type=HistoryEventType.RECEIVE)

    database.sync_spam_assets()  # warm the cache before the global classification changes
    with GlobalDBHandler().conn.write_ctx() as cursor:
        for asset in (spam_candidate, solana_token):
            set_token_spam_protocol(write_cursor=cursor, token=asset, is_spam=True)

    if path == 'restore':
        _check_cost_basis_on_login_or_restore(database, via_backup=True)
    elif path == 'balances':
        assert process_historical_balances(database, database.msg_aggregator)
    else:
        assert process_cost_basis(database, database.msg_aggregator)
        assert _rows(database, 'asset') == [(A_ETH.identifier,)]
        assert queried_prices == [(A_ETH.identifier, _ts(3))]

    with database.conn.read_ctx() as cursor:
        assert {
            spam_candidate.identifier, solana_token.identifier,
        } <= database.get_ignored_asset_ids(cursor)
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE asset=? AND ignored=1',
            (spam_candidate.identifier,),
        ).fetchone() == (2,)
    assert DataIssuesManager(database).list_issues() == []


def test_interrupted_spam_list_update(database: DBHandler) -> None:
    """A lookup after a rolled-back batch must finish mirroring the newly published token."""
    with (
        patch.object(database, 'ignore_multiple_assets', side_effect=TaskCancelledError),
        pytest.raises(TaskCancelledError),
    ):
        update_spam_assets(database, [{'address': (address := make_evm_address())}])

    token = get_or_create_evm_token(database, address, ChainID.ETHEREUM)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM assets WHERE identifier=?', (token.identifier,),
        ).fetchone() == (1,)
        assert token.identifier in database.get_ignored_asset_ids(cursor)


def test_spam_list_update_clears_accounting(
        database: DBHandler,
        spam_candidate: EvmToken,
        queried_prices: list[tuple[str, Timestamp]],
) -> None:
    """Updating a known token must remove both warnings and invalidate already processed lots."""
    manager = DataIssuesManager(database)
    _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='1', event_type=HistoryEventType.SPEND, asset=spam_candidate),
    ])
    assert {issue.kind for issue in manager.list_issues()} == {
        IssueKind.MISSING_PRICE, IssueKind.MISSING_COST_BASIS,
    }
    assert _rows(database, 'asset') == [(spam_candidate.identifier,)]
    with patch.object(database.msg_aggregator, 'add_message') as notify:
        assert update_spam_assets(database, [{'address': spam_candidate.evm_address}]) == 1
        assert manager.list_issues() == []
        assert update_spam_assets(database, [{'address': spam_candidate.evm_address}]) == 0
        notify.assert_called_once_with(
            message_type=WSMessageType.DATA_ISSUES_REMOVED,
            data={'assets': [spam_candidate.identifier]},
        )

    updated = EvmToken(spam_candidate.identifier)
    assert (updated.name, updated.symbol, updated.decimals) == ('Example', 'TEST', 8)
    queried_prices.clear()
    assert process_cost_basis(database, database.msg_aggregator)
    assert queried_prices == []
    assert _rows(database) == []
    assert manager.list_issues() == []


@pytest.mark.parametrize('before_flush', [True, False])
def test_spam_marked_before_balance_commit(
        database: DBHandler,
        spam_candidate: EvmToken,
        before_flush: bool,
) -> None:
    """An in-flight pass cannot commit stale metrics or settle a stop for newly ignored spam."""
    from rotkehlchen.tasks import historical_balances

    events = _init_cost_basis_db(database)
    with database.user_write() as cursor:
        _add_evm_event(
            cursor, events, at=1, asset=spam_candidate,
            event_type=HistoryEventType.RECEIVE if before_flush else HistoryEventType.SPEND,
        )

    target = '_flush_metrics_batch' if before_flush else '_finalize_processing'
    commit = getattr(historical_balances, target)

    def ignore_before_commit(**kwargs: Any) -> bool | None:
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, spam_candidate)
        return commit(**kwargs)

    with patch.object(historical_balances, target, side_effect=ignore_before_commit):
        assert process_historical_balances(database, database.msg_aggregator) is False

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM bucket_processing_stops').fetchone() == (0,)
        if before_flush:
            assert cursor.execute('SELECT COUNT(*) FROM event_metrics').fetchone() == (0,)
    assert process_historical_balances(database, database.msg_aggregator)
    assert DataIssuesManager(database).list_issues() == []


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('balances', [False, True])
def test_spam_marked_during_accounting(
        database: DBHandler,
        spam_candidate: EvmToken,
        balances: bool,
) -> None:
    """A pass cannot republish pending issues after ignoring the asset cleared its issues."""
    events = _init_cost_basis_db(database)
    with database.user_write() as cursor:
        _add_evm_event(
            cursor, events, at=1, event_type=HistoryEventType.SPEND, asset=spam_candidate,
        )

    write = DataIssuesManager.write_issue

    def ignore_before_write(manager: DataIssuesManager, *args: Any, **kwargs: Any) -> int:
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, spam_candidate)
        return write(manager, *args, **kwargs)

    with patch.object(
        DataIssuesManager, 'write_issue', autospec=True, side_effect=ignore_before_write,
    ) as writer:
        if balances:
            assert process_historical_balances(database, database.msg_aggregator) is False
            assert process_historical_balances(database, database.msg_aggregator)
        else:
            assert process_cost_basis(database, database.msg_aggregator)
        assert writer.call_count == 1
    assert DataIssuesManager(database).list_issues() == []
    assert _rows(database) == []


def test_ignored_assets_invalidate_cost_basis_and_swap_pairing(
        database: DBHandler,
        queried_prices: list[tuple[str, Timestamp]],
) -> None:
    """Ignoring or un-ignoring an asset via add/remove/ignore_multiple marks cost basis stale
    from the affected groups so dropped rows and changed swap pairing are recomputed."""
    swap_tx = make_evm_tx_hash()
    # With include_crypto2crypto=False:
    # - Paired as a swap: ETH spend realizes 0 (crypto-to-crypto excluded), DAI row created.
    # - With DAI ignored: the entire swap group is skipped, so neither ETH spend nor DAI row stays.
    acquired, swap_out, swap_in = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_crypto2crypto=False,
        events=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(
                at=2,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=swap_tx,
                sequence_index=0,
            ),
            _event(
                at=2,
                amount='2000',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=swap_tx,
                sequence_index=1,
            ),
        ],
    )
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(acquired), None),
        (int(swap_out), '0'),
        (int(swap_in), None),
    ]

    # Ignoring DAI marks cost basis stale from t=2, skips the full swap group (Option 2 legacy
    # parity), and emits an INCOMPLETE_SWAP issue.
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(2))
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(acquired), None),
    ]
    manager = DataIssuesManager(database)
    swap_issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(swap_issues) == 1
    assert swap_issues[0].state == IssueState.OPEN
    assert swap_issues[0].payload['excluded_assets'] == [A_DAI.identifier]

    # Un-ignoring DAI marks cost basis stale from t=2, restores the swap pairing, and auto-resolves
    # the INCOMPLETE_SWAP issue.
    with database.user_write() as write_cursor:
        database.remove_from_ignored_assets(write_cursor, A_DAI)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(2))
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(acquired), None),
        (int(swap_out), '0'),
        (int(swap_in), None),
    ]
    assert manager.get_issue(swap_issues[0].id).state == IssueState.RESOLVED

    # Bulk-ignoring DAI via ignore_multiple_assets also marks cost basis stale and skips the group.
    with database.user_write() as write_cursor:
        database.ignore_multiple_assets(write_cursor, [A_DAI.identifier])
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(2))
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'event_identifier, realized_pnl') == [
        (int(acquired), None),
    ]
    assert manager.get_issue(swap_issues[0].id).state == IssueState.OPEN


def test_process_balances_and_cost_basis_completion_message_on_skip_balances(
        database: DBHandler,
) -> None:
    """`process_balances_and_cost_basis(skip_balances=True)` sends the completion message in a
    finally whenever the pass ran (even on exception), and omits it when another pass is
    running."""
    completed_type = WSMessageType.HISTORICAL_BALANCE_PROCESSING_COMPLETED

    with patch.object(database.msg_aggregator, 'add_message') as add_message:
        def completed_count() -> int:
            count = sum(
                1 for call in add_message.call_args_list
                if call.kwargs.get('message_type') == completed_type
            )
            add_message.reset_mock()
            return count

        # Exception in cost-basis-only pass still emits completion so frontend clears phase.
        with (
            patch(
                'rotkehlchen.tasks.cost_basis.process_cost_basis',
                side_effect=RuntimeError('boom'),
            ),
            pytest.raises(RuntimeError, match='boom'),
        ):
            process_balances_and_cost_basis(
                database=database,
                msg_aggregator=database.msg_aggregator,
                skip_balances=True,
            )
        assert completed_count() == 1

        # Already-running cost-basis-only pass returns None and does NOT emit completion.
        with patch('rotkehlchen.tasks.cost_basis.process_cost_basis', return_value=None):
            assert process_balances_and_cost_basis(
                database=database,
                msg_aggregator=database.msg_aggregator,
                skip_balances=True,
            ) is None
        assert completed_count() == 0

        # Interrupted (rate-limited) cost-basis-only pass returns False and emits completion.
        with patch('rotkehlchen.tasks.cost_basis.process_cost_basis', return_value=False):
            assert process_balances_and_cost_basis(
                database=database,
                msg_aggregator=database.msg_aggregator,
                skip_balances=True,
            ) is False
        assert completed_count() == 1

        # Exception in historical balances pass also emits completion, while None does not.
        with (
            patch(
                'rotkehlchen.tasks.cost_basis.process_historical_balances',
                side_effect=RuntimeError('balance boom'),
            ),
            pytest.raises(RuntimeError, match='balance boom'),
        ):
            process_balances_and_cost_basis(
                database=database,
                msg_aggregator=database.msg_aggregator,
                skip_balances=False,
            )
        assert completed_count() == 1

        with patch('rotkehlchen.tasks.cost_basis.process_historical_balances', return_value=None):
            assert process_balances_and_cost_basis(
                database=database,
                msg_aggregator=database.msg_aggregator,
                skip_balances=False,
            ) is None
        assert completed_count() == 0


@pytest.mark.parametrize('transient_error', ['remote_error', 'no_price_remote_error'])
@pytest.mark.usefixtures('queried_prices')
def test_transient_oracle_failure_keeps_pass_stale_until_recovery(
        database: DBHandler,
        transient_error: str,
) -> None:
    """Transient oracle failures (direct RemoteError or NoPriceForGivenTimestamp with
    remote_error=True) stop the pass and keep the range stale instead of storing zero_cost,
    and a subsequent pass after recovery materializes the real price."""
    def fail_at_two(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == _ts(2):
            if transient_error == 'remote_error':
                raise RemoteError('oracle timeout', cause=FailureCause.NETWORK)
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=False,
                remote_error=True,
            )
        return Price(FVal(1000))

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = fail_at_two
        assert process_cost_basis(database, database.msg_aggregator) is False

    assert _rows(database, 'timestamp, basis_per_unit, basis_source') == [
        (_ts_ms(1), '1000', 'price_oracle'),
    ]
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(2))
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_REASON,
        ) == FailureCause.NETWORK.value
        stalled_since = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
        )
        assert stalled_since is not None
        assert stalled_since > 0
        stalled = get_cost_basis_stalled_info(cursor=cursor, database=database)
        assert stalled == {
            'reason': FailureCause.NETWORK.value,
            'since': stalled_since,
            'retry_at': stalled_since + COST_BASIS_PROCESSING_RETRY,
        }

    # After oracle recovery, the next pass materializes the real price instead of zero_cost.
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'timestamp, basis_per_unit, basis_source') == [
        (_ts_ms(1), '1000', 'price_oracle'),
        (_ts_ms(2), '3000', 'price_oracle'),
    ]
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_REASON,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
        ) is None
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is None


@pytest.mark.parametrize('rate_limit_error', ['no_price_rate_limited', 'remote_rate_limited'])
@pytest.mark.usefixtures('queried_prices')
def test_rate_limit_persists_stalled_info_and_clears_on_wipe(
        database: DBHandler,
        rate_limit_error: str,
) -> None:
    """Rate-limited oracle errors persist COST_BASIS_STALLED_REASON and COST_BASIS_STALLED_SINCE,
    emit an empty completion WS payload, and clear both keys on cost-basis wipe."""
    def fail_at_two(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == _ts(2):
            if rate_limit_error == 'remote_rate_limited':
                raise RemoteError('too many requests', cause=FailureCause.RATE_LIMITED, error_code=429)  # noqa: E501
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=True,
                remote_error=False,
            )
        return Price(FVal(1000))

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch.object(database.msg_aggregator, 'add_message') as add_message,
    ):
        historian.return_value.query_historical_price = fail_at_two
        assert process_balances_and_cost_basis(
            database=database,
            msg_aggregator=database.msg_aggregator,
            skip_balances=True,
        ) is False

        completed_calls = [
            call for call in add_message.call_args_list
            if call.kwargs.get('message_type') == WSMessageType.HISTORICAL_BALANCE_PROCESSING_COMPLETED  # noqa: E501
        ]
        assert len(completed_calls) == 1
        assert completed_calls[0].kwargs['data'] == {}

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_REASON,
        ) == FailureCause.RATE_LIMITED.value
        stalled_since = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
        )
        assert stalled_since is not None
        assert stalled_since > 0
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) == {
            'reason': FailureCause.RATE_LIMITED.value,
            'since': stalled_since,
            'retry_at': stalled_since + COST_BASIS_RATE_LIMIT_RETRY,
        }

    # A completed balance pass must not mask the interrupted cost basis pass.
    process_historical_balances(database=database, msg_aggregator=database.msg_aggregator)
    health = get_accounting_health(database)
    assert health['status'] == 'processing_pending'
    assert health['processing']['cost_basis_stalled_reason'] == FailureCause.RATE_LIMITED.value

    # Wiping cost basis clears both persisted stall keys.
    with database.user_write() as write_cursor:
        database.wipe_cost_basis(write_cursor)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_REASON,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
        ) is None
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is None


@pytest.mark.usefixtures('queried_prices')
def test_cost_basis_stalled_since_preserved_across_retries_and_reset_on_recovery(
        database: DBHandler,
) -> None:
    """Retrying a stalled pass keeps the original COST_BASIS_STALLED_SINCE instead of
    overwriting it with LAST_COST_BASIS_PROCESSING_TS, while a recovery followed by a new
    stall records the new start timestamp."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    def fail_at_two(cause: FailureCause) -> Any:
        def _query(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
            if timestamp >= _ts(2):
                raise RemoteError('transient', cause=cause)
            return Price(FVal(1000))
        return _query

    first_stall_ts = Timestamp(1_700_000_000)
    retry_stall_ts = Timestamp(1_700_000_300)
    recovery_ts = Timestamp(1_700_000_600)
    second_stall_ts = Timestamp(1_700_000_900)

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.ts_now', return_value=first_stall_ts),
    ):
        historian.return_value.query_historical_price = fail_at_two(FailureCause.RATE_LIMITED)
        assert process_cost_basis(database, database.msg_aggregator) is False

    with database.conn.read_ctx() as cursor:
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) == {
            'reason': FailureCause.RATE_LIMITED.value,
            'since': first_stall_ts,
            'retry_at': first_stall_ts + COST_BASIS_RATE_LIMIT_RETRY,
        }

    # A second stalled pass updates LAST_COST_BASIS_PROCESSING_TS and reason, but preserves since.
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.ts_now', return_value=retry_stall_ts),
    ):
        historian.return_value.query_historical_price = fail_at_two(FailureCause.NETWORK)
        assert process_cost_basis(database, database.msg_aggregator) is False

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        ) == retry_stall_ts
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
        ) == first_stall_ts
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) == {
            'reason': FailureCause.NETWORK.value,
            'since': first_stall_ts,
            'retry_at': retry_stall_ts + COST_BASIS_PROCESSING_RETRY,
        }

    # Recovery clears the stall state; a subsequent stall starts with a fresh since timestamp.
    with patch('rotkehlchen.tasks.cost_basis.ts_now', return_value=recovery_ts):
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is None

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=3, amount='1', event_type=HistoryEventType.RECEIVE),
        ])

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.ts_now', return_value=second_stall_ts),
    ):
        historian.return_value.query_historical_price = fail_at_two(FailureCause.RATE_LIMITED)
        assert process_cost_basis(database, database.msg_aggregator) is False

    with database.conn.read_ctx() as cursor:
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) == {
            'reason': FailureCause.RATE_LIMITED.value,
            'since': second_stall_ts,
            'retry_at': second_stall_ts + COST_BASIS_RATE_LIMIT_RETRY,
        }


@pytest.mark.usefixtures('queried_prices')
def test_cost_basis_stalled_cleared_on_hard_failure(database: DBHandler) -> None:
    """A non-transient exception after a transient stall clears COST_BASIS_STALLED_REASON and
    COST_BASIS_STALLED_SINCE so get_cost_basis_stalled_info() returns None."""
    def fail_transiently(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == _ts(2):
            raise RemoteError('rate limited', cause=FailureCause.RATE_LIMITED, error_code=429)
        return Price(FVal(1000))

    def fail_hard(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        raise RuntimeError('unexpected failure')

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = fail_transiently
        assert process_cost_basis(database, database.msg_aggregator) is False

    with database.conn.read_ctx() as cursor:
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is not None

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = fail_hard
        with pytest.raises(RuntimeError, match='unexpected failure'):
            process_cost_basis(database, database.msg_aggregator)

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_REASON,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_SINCE,
        ) is None
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is None


@pytest.mark.parametrize(('status', 'transient'), [(401, False), (404, False), (503, True)])
def test_price_historian_sets_remote_error_only_for_transient_oracle_failures(
        status: int,
        transient: bool,
) -> None:
    """PriceHistorian.query_historical_price sets remote_error=True on NoPriceForGivenTimestamp
    only when an oracle fails in a way a retry may get past, including through the
    fiat-to-crypto inverse path. A rejection such as a 401 or a 404 is final."""
    failing_oracle = MagicMock()
    # Real oracles price crypto in fiat, not fiat in crypto; skipping the outer fiat->crypto
    # loop ensures the inverse path is what propagates remote_error.
    failing_oracle.can_query_history.side_effect = (
        lambda from_asset, to_asset, timestamp: from_asset == A_ETH
    )
    failing_oracle.query_historical_price.side_effect = remote_error_for_status(
        status_code=status,
        message=f'upstream {status}',
    )

    fake_historian = MagicMock()
    fake_historian.get_price_for_special_asset.return_value = None
    fake_historian._oracle_state = HistoricalOracleState(
        oracles=(HistoricalPriceOracle.COINGECKO,),
        instances=[failing_oracle],
    )

    with (
        patch.object(PriceHistorian, '__new__', return_value=fake_historian),
        patch('rotkehlchen.history.price.GlobalDBHandler.get_historical_price', return_value=None),
        patch(
            'rotkehlchen.history.price.GlobalDBHandler.get_historical_price_misses_and_guard',
            return_value=(set(), 0),
        ),
    ):
        with pytest.raises(NoPriceForGivenTimestamp) as direct_exc:
            PriceHistorian.query_historical_price(
                from_asset=A_ETH,
                to_asset=A_USD,
                timestamp=_ts(1000),
            )
        assert direct_exc.value.rate_limited is False
        assert direct_exc.value.remote_error is transient

        with pytest.raises(NoPriceForGivenTimestamp) as inverse_exc:
            PriceHistorian.query_historical_price(
                from_asset=A_USD,
                to_asset=A_ETH,
                timestamp=_ts(1000),
            )
        assert inverse_exc.value.rate_limited is False
        assert inverse_exc.value.remote_error is transient


@pytest.mark.parametrize(('status', 'transient'), [(401, False), (404, False), (503, True)])
def test_oracle_rejection_stores_zero_cost_while_outage_stops_pass(
        database: DBHandler,
        status: int,
        transient: bool,
) -> None:
    """An oracle rejecting a price query (a 401 for old history, a 404 for a delisted id)
    lets the pass finish with a zero cost lot, as no retry would get a price. An outage (503)
    stops the pass and keeps the range stale to be retried."""
    def query_oracle(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == _ts(2):
            raise remote_error_for_status(status_code=status, message=f'upstream {status}')
        return Price(FVal(1000))

    oracle = MagicMock()
    oracle.can_query_history.return_value = True
    oracle.query_historical_price.side_effect = query_oracle
    fake_historian = MagicMock()
    fake_historian.get_price_for_special_asset.return_value = None
    fake_historian.query_historical_price = PriceHistorian.query_historical_price
    fake_historian._oracle_state = HistoricalOracleState(
        oracles=(HistoricalPriceOracle.COINGECKO,),
        instances=[oracle],
    )
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with (
        patch.object(PriceHistorian, '__new__', return_value=fake_historian),
        patch('rotkehlchen.history.price.GlobalDBHandler.get_historical_price', return_value=None),
        patch('rotkehlchen.history.price.GlobalDBHandler.add_historical_prices'),
        patch(
            'rotkehlchen.history.price.GlobalDBHandler.get_historical_price_misses_and_guard',
            return_value=(set(), 0),
        ),
    ):
        assert process_cost_basis(database, database.msg_aggregator) is not transient

    expected_rows = [(_ts_ms(1), '1000', 'price_oracle')]
    if not transient:
        expected_rows.append((_ts_ms(2), '0', 'zero_cost'))
    assert _rows(database, 'timestamp, basis_per_unit, basis_source') == expected_rows
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == (str(_ts_ms(2)) if transient else None)


def test_price_query_rejection_raised_directly_stores_zero_cost(database: DBHandler) -> None:
    """A RemoteError that the price query raises directly, e.g. from a node pricing an LP
    token, only stops the pass if a retry may get past it."""
    def reject_at_two(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == _ts(2):
            raise RemoteError('rejected', cause=FailureCause.REMOTE_REJECTED, error_code=404)
        return Price(FVal(1000))

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = reject_at_two
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert _rows(database, 'timestamp, basis_per_unit, basis_source') == [
        (_ts_ms(1), '1000', 'price_oracle'),
        (_ts_ms(2), '0', 'zero_cost'),
    ]


def _stale_cost_basis_from_ts(database: DBHandler) -> str | None:
    with database.conn.read_ctx() as cursor:
        return database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        )


def _clear_stale_cost_basis_markers(database: DBHandler) -> None:
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))


def test_manual_price_change_of_another_profile_marks_cost_basis_stale(
        database: DBHandler,
) -> None:
    """Manual prices are shared by every profile of the data directory. A change made while
    this profile was not logged in marks its cost basis stale when it applies the recorded
    changes at login, and each change is applied only once."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        ])

    DBHistoryEvents(database).apply_manual_price_changes()  # what the profile saw so far
    _clear_stale_cost_basis_markers(database)
    price = HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_USD,
        source=HistoricalPriceOracle.MANUAL,
        timestamp=_ts(1),
        price=Price(FVal(1500)),
    )
    # Another profile adds the price: only the global DB changes
    assert GlobalDBHandler.add_single_historical_price(price) is True
    assert _stale_cost_basis_from_ts(database) is None

    DBHistoryEvents(database).apply_manual_price_changes()  # this profile logs in
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(1))

    _clear_stale_cost_basis_markers(database)
    DBHistoryEvents(database).apply_manual_price_changes()  # and logs in again
    assert _stale_cost_basis_from_ts(database) is None

    assert GlobalDBHandler.edit_manual_price(price._replace(price=Price(FVal(1600)))) is True
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(1))

    _clear_stale_cost_basis_markers(database)
    assert GlobalDBHandler.delete_historical_price(
        from_asset=A_ETH,
        to_asset=A_USD,
        timestamp=_ts(1),
        source_type=HistoricalPriceOracle.MANUAL,
    ) is True
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(1))


def test_manual_prices_turned_historical_mark_cost_basis_stale(database: DBHandler) -> None:
    """Replacing a manual current price keeps the old one as a manual historical price, and
    saving a balance snapshot stores the manual current prices as historical ones. Both add
    prices the cost basis may use, so both mark it stale, but only for prices actually added."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        ])

    DBHistoryEvents(database).apply_manual_price_changes()
    _clear_stale_cost_basis_markers(database)
    with patch('rotkehlchen.globaldb.handler.ts_now', return_value=_ts(1)):
        GlobalDBHandler.add_manual_latest_price(
            from_asset=A_ETH,
            to_asset=A_USD,
            price=Price(FVal(1500)),
        )
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) is None  # a current price is not historical

    with patch('rotkehlchen.globaldb.handler.ts_now', return_value=_ts(5000)):
        GlobalDBHandler.add_manual_latest_price(  # keeps the price at 1 as a historical one
            from_asset=A_ETH,
            to_asset=A_USD,
            price=Price(FVal(1600)),
        )
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(1))

    _clear_stale_cost_basis_markers(database)
    snapshot: dict[str, Any] = {'assets': {A_ETH: {}}, 'liabilities': {}}
    with patch('rotkehlchen.rotkehlchen.ts_now', return_value=_ts(2)):
        Rotkehlchen._save_manual_prices_as_historical(snapshot)
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(1))

    _clear_stale_cost_basis_markers(database)
    with patch('rotkehlchen.rotkehlchen.ts_now', return_value=_ts(2)):
        Rotkehlchen._save_manual_prices_as_historical(snapshot)  # the price is already stored
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) is None


def test_old_manual_price_changes_are_pruned(database: DBHandler) -> None:
    """Only the recent manual price changes stay recorded. A profile that applied the removed
    ones keeps applying just the newer changes, while one that missed a removed change marks
    its whole cost basis stale once, since it can't know which prices it missed."""
    def add_price(recorded_at: int, timestamp: int) -> None:
        with patch('rotkehlchen.globaldb.handler.ts_now_in_ms', return_value=recorded_at):
            assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
                from_asset=A_ETH,
                to_asset=A_USD,
                source=HistoricalPriceOracle.MANUAL,
                timestamp=_ts(timestamp),
                price=Price(FVal(1500)),
            )) is True

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=10_000, amount='1', event_type=HistoryEventType.RECEIVE),
        ])

    DBHistoryEvents(database).apply_manual_price_changes()
    add_price(recorded_at=(first_id := 1_700_000_000_000), timestamp=10_000)
    DBHistoryEvents(database).apply_manual_price_changes()
    _clear_stale_cost_basis_markers(database)

    add_price(recorded_at=first_id + MANUAL_PRICE_CHANGES_RETENTION_MS + 1, timestamp=10_001)
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM general_cache WHERE key=?',
            (CacheType.MANUAL_PRICE_CHANGES.serialize(),),
        ).fetchone()[0] == 1  # the first change was removed

    DBHistoryEvents(database).apply_manual_price_changes()  # applied the removed change
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(10_000))  # only from the new price

    _clear_stale_cost_basis_markers(database)
    with database.user_write() as write_cursor:  # a profile that never saw the first change
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_MANUAL_PRICE_CHANGE_ID,
            value=str(first_id - 1),
        )
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(1))  # from its first event

    _clear_stale_cost_basis_markers(database)
    DBHistoryEvents(database).apply_manual_price_changes()
    assert _stale_cost_basis_from_ts(database) is None


@pytest.mark.parametrize('missing_exc', ['no_price', 'unsupported_asset'])
@pytest.mark.parametrize(('count_cost_basis_pnl', 'count_entire_amount_spend'), [
    (True, False),
    (False, True),
    (True, True),
])
def test_unpriced_taxable_spend_leaves_pnl_null_while_consuming_lots(
        database: DBHandler,
        missing_exc: str,
        count_cost_basis_pnl: bool,
        count_entire_amount_spend: bool,
) -> None:
    """When a rule-counted taxable spend has no market price, proceeds, realized_pnl, and
    taxfree_pnl are stored as NULL rather than booking a phantom loss, while lots are still
    consumed so subsequent spends stay accurate."""
    def missing_price_at_two(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == _ts(2):
            if missing_exc == 'no_price':
                raise NoPriceForGivenTimestamp(
                    from_asset=from_asset,
                    to_asset=to_asset,
                    time=timestamp,
                    rate_limited=False,
                )
            raise PriceQueryUnsupportedAsset(from_asset.identifier)
        return Price(FVal(ETH_PRICES[timestamp]))

    _add_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=count_cost_basis_pnl,
        count_entire_amount_spend=count_entire_amount_spend,
    )
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = missing_price_at_two
        acquired, unpriced_spend, later_spend = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
                _event(
                    at=2,
                    amount='1',
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.FEE,
                ),
                _event(at=4, amount='1', event_type=HistoryEventType.SPEND),
            ],
        )

    rows = _rows(
        database=database,
        columns=(
            'event_identifier, lots_consumed_json, proceeds, realized_pnl, taxfree_pnl, '
            'basis_removed, post_spend_basis_remaining'
        ),
    )
    unpriced_row = rows[1]
    assert unpriced_row[0] == int(unpriced_spend)
    assert [(lot['lot_id'], FVal(lot['amount_consumed'])) for lot in json.loads(unpriced_row[1])] == [  # noqa: E501
        (acquired, FVal(1)),
    ]
    assert unpriced_row[2:] == (None, None, None, '1000', '1000')

    # Subsequent priced spend consumes the remaining 1 ETH lot accurately.
    later_row = rows[2]
    assert later_row[0] == int(later_spend)
    assert [(lot['lot_id'], FVal(lot['amount_consumed'])) for lot in json.loads(later_row[1])] == [
        (acquired, FVal(1)),
    ]
    assert later_row[2:] == ('4000', '3000', '0', '1000', '0')


@pytest.mark.parametrize('with_priced_fee', [False, True])
def test_unpriced_swap_leaves_pnl_null_while_consuming_lots(
        database: DBHandler,
        with_priced_fee: bool,
) -> None:
    """A crypto-to-crypto swap with no price for either side stores no proceeds or PnL for
    the spent side instead of a loss of its whole basis, even if a priced fee leg is folded
    into the received side's basis. The lots are still consumed."""
    def no_price_at_two(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_DAI:
            return Price(FVal(1))
        if from_asset == A_ETH and timestamp != _ts(2):
            return Price(FVal(ETH_PRICES[timestamp]))
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    tx_ref = make_evm_tx_hash()
    fee_events: list[EvmEvent | HistoryEvent] = [
        _event(at=1, amount='10', event_type=HistoryEventType.RECEIVE, asset=A_DAI),
        _event(
            at=2,
            amount='10',
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_DAI,
            tx_ref=tx_ref,
            sequence_index=2,
        ),
    ] if with_priced_fee else []
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = no_price_at_two
        identifiers = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
                _event(
                    at=2,
                    amount='1',
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.SPEND,
                    tx_ref=tx_ref,
                ),
                _event(
                    at=2,
                    amount='5',
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_BTC,
                    tx_ref=tx_ref,
                    sequence_index=1,
                ),
                _event(at=4, amount='1', event_type=HistoryEventType.SPEND),
                *fee_events,
            ],
        )

    acquired, swapped, later_spend = identifiers[0], identifiers[1], identifiers[3]
    with database.conn.read_ctx() as cursor:
        rows = {
            str(identifier): (
                [(lot['lot_id'], FVal(lot['amount_consumed'])) for lot in json.loads(lots)],
                *rest,
            )
            for identifier, lots, *rest in cursor.execute(
                'SELECT event_identifier, lots_consumed_json, proceeds, realized_pnl, '
                'taxfree_pnl, basis_removed, post_spend_basis_remaining FROM event_cost_basis '
                "WHERE asset='ETH' AND direction='spend'",
            )
        }

    assert rows == {
        swapped: (
            [(acquired, FVal(1))],
            None, None, None, '1000', '1000',
        ),
        later_spend: (
            [(acquired, FVal(1))],
            '4000', '3000', '0', '1000', '0',
        ),
    }


def test_missing_price_issue_lifecycle_and_incremental_preservation(database: DBHandler) -> None:
    """MISSING_PRICE is emitted for unpriced spends/receives, preserved before `from_ts` on
    incremental passes, and auto-resolved once prices become available."""
    available: set[Timestamp] = {_ts(1), _ts(4)}

    def price_fn(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_ETH and timestamp in available:
            return Price(FVal(ETH_PRICES[timestamp]))
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price_fn
        _acquired, unpriced_spend, priced_spend = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='3', event_type=HistoryEventType.RECEIVE),
                _event(at=2, amount='1', event_type=HistoryEventType.SPEND),
                _event(at=4, amount='1', event_type=HistoryEventType.SPEND),
            ],
        )

    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.MISSING_PRICE))
    assert len(issues) == 1
    assert issues[0].event_identifier == int(unpriced_spend)
    assert issues[0].payload['direction'] == 'spend'
    assert issues[0].payload['amount'] == '1'
    assert issues[0].state == IssueState.OPEN

    # Incremental pass starting at t=4 must NOT falsely resolve the earlier t=2 issue.
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value=str(_ts_ms(4)),
        )
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price_fn
        assert process_cost_basis(database, database.msg_aggregator) is True
    assert manager.get_issue(issues[0].id).state == IssueState.OPEN

    # Once t=2 becomes priced and cost basis reruns from t=2, the issue auto-resolves.
    available.add(_ts(2))
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value=str(_ts_ms(2)),
        )
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price_fn
        assert process_cost_basis(database, database.msg_aggregator) is True
    assert manager.get_issue(issues[0].id).state == IssueState.RESOLVED
    assert int(priced_spend) > 0


@pytest.mark.usefixtures('queried_prices')
def test_missing_cost_basis_confirm_zero_basis_and_reopen_on_change(database: DBHandler) -> None:
    """MISSING_COST_BASIS persists manual `confirm_zero_basis` across reruns when unchanged,
    reopens if the uncovered amount changes, and auto-resolves once full coverage exists."""
    acquired, spend = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='3', event_type=HistoryEventType.SPEND),
        ],
    )
    assert int(acquired) > 0
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS))
    assert len(issues) == 1
    issue = issues[0]
    assert issue.event_identifier == int(spend)
    assert issue.payload['requested_amount'] == '3'
    assert issue.payload['covered_amount'] == '1'
    assert issue.payload['uncovered_amount'] == '2'
    assert issue.payload['fallback_basis'] == '0'

    # Confirm zero basis manually: rerun with unchanged uncovered amount keeps RESOLVED.
    manager.resolve_manually(issue.id, note='airdrop', disposition='confirm_zero_basis')
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value='0',
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert manager.get_issue(issue.id).state == IssueState.RESOLVED

    # Adding partial coverage (1 more ETH) changes uncovered_amount from 2 -> 1 and reopens it.
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[_event(at=1, amount='1', event_type=HistoryEventType.RECEIVE)],
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    reopened = manager.get_issue(issue.id)
    assert reopened.state == IssueState.OPEN
    assert reopened.payload['uncovered_amount'] == '1'

    # Adding the final missing 1 ETH auto-resolves the issue.
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[_event(at=1, amount='1', event_type=HistoryEventType.RECEIVE)],
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert manager.get_issue(issue.id).state == IssueState.RESOLVED


@pytest.mark.usefixtures('queried_prices')
def test_incomplete_swap_missing_counterpart_leg(database: DBHandler) -> None:
    """A TRADE spend with no receive leg in its group emits INCOMPLETE_SWAP."""
    _acquired, orphan_spend = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(
                at=2,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
            ),
        ],
    )
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues) == 1
    assert issues[0].event_identifier == int(orphan_spend)
    assert issues[0].payload['missing_or_excluded_reason'] == 'missing_counterpart_leg'
    assert issues[0].payload['excluded_assets'] == []


@pytest.mark.usefixtures('queried_prices')
def test_zero_amount_swap_counterpart_leg_does_not_emit_incomplete_swap(
        database: DBHandler,
) -> None:
    """A swap group with a zero-amount opposite-direction counterpart leg (e.g. Kraken 0-receive
    or Paraswap 0-spend) must not emit a false `INCOMPLETE_SWAP` (`missing_counterpart_leg`),
    whereas same-direction or fee-only zero-amount events still do."""
    tx_zero_recv = make_evm_tx_hash()
    tx_zero_spend = make_evm_tx_hash()
    tx_same_dir_zero = make_evm_tx_hash()
    tx_zero_fee_only = make_evm_tx_hash()
    ids = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='5', event_type=HistoryEventType.RECEIVE),
            # 1) Kraken-style: non-zero TRADE/SPEND + zero-amount TRADE/RECEIVE -> no issue
            _event(
                at=2,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_zero_recv,
                sequence_index=0,
            ),
            _event(
                at=2,
                amount='0',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=tx_zero_recv,
                sequence_index=1,
            ),
            # 2) Paraswap-style: zero-amount TRADE/SPEND + non-zero TRADE/RECEIVE -> no issue
            _event(
                at=3,
                amount='0',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_zero_spend,
                sequence_index=0,
            ),
            _event(
                at=3,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=tx_zero_spend,
                sequence_index=1,
            ),
            # 3) Negative control: same-direction zero-amount spend -> still INCOMPLETE_SWAP
            _event(
                at=4,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_same_dir_zero,
                sequence_index=0,
            ),
            _event(
                at=4,
                amount='0',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_same_dir_zero,
                sequence_index=1,
            ),
            # 4) Negative control: zero-amount fee only -> still INCOMPLETE_SWAP
            _event(
                at=5,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=tx_zero_fee_only,
                sequence_index=0,
            ),
            _event(
                at=5,
                amount='0',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=tx_zero_fee_only,
                sequence_index=1,
            ),
        ],
    )
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert {issue.event_identifier for issue in issues} == {int(ids[5]), int(ids[7])}
    assert all(
        issue.payload['missing_or_excluded_reason'] == 'missing_counterpart_leg'
        for issue in issues
    )


@pytest.mark.usefixtures('queried_prices')
def test_ens_migration_skips_incomplete_swap(
        database: DBHandler,
) -> None:
    """ENS v2 `MIGRATE/SPEND` migrations (`counterparty='ens'`) must not emit false
    `INCOMPLETE_SWAP` issues, while non-ENS unpaired `MIGRATE/SPEND` events and unpaired
    `WITHDRAWAL/REMOVE_ASSET` events with SWAP treatment (e.g. a vault withdrawal whose burn leg
    was not decoded) still do."""
    _add_rule(
        database=database,
        event_type=HistoryEventType.MIGRATE,
        event_subtype=HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    _add_rule(
        database=database,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REMOVE_ASSET,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    tx_ens = make_evm_tx_hash()
    tx_vault_withdraw = make_evm_tx_hash()
    tx_other_migrate = make_evm_tx_hash()
    ids = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='5', event_type=HistoryEventType.RECEIVE),
            # 1) ENS v2 migration (+ gas fee): no INCOMPLETE_SWAP
            _event(
                at=2,
                amount='1',
                event_type=HistoryEventType.MIGRATE,
                event_subtype=HistoryEventSubType.SPEND,
                counterparty=CPT_ENS,
                tx_ref=tx_ens,
                sequence_index=0,
            ),
            _event(
                at=2,
                amount='0.001',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                counterparty=CPT_GAS,
                tx_ref=tx_ens,
                sequence_index=1,
            ),
            # 2) Negative control: SWAP-treated WITHDRAWAL/REMOVE_ASSET with no outgoing spend leg
            #    (e.g. vault/LP withdrawal with undecoded burn leg) -> still INCOMPLETE_SWAP
            _event(
                at=3,
                amount='10',
                asset=A_DAI,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.REMOVE_ASSET,
                counterparty='yearn-v2',
                tx_ref=tx_vault_withdraw,
                sequence_index=0,
            ),
            _event(
                at=3,
                amount='0.0001',
                asset=A_ETH,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                counterparty=CPT_GAS,
                tx_ref=tx_vault_withdraw,
                sequence_index=1,
            ),
            # 3) Negative control: non-ENS unpaired MIGRATE/SPEND -> still INCOMPLETE_SWAP
            _event(
                at=4,
                amount='1',
                event_type=HistoryEventType.MIGRATE,
                event_subtype=HistoryEventSubType.SPEND,
                counterparty='polygon',
                tx_ref=tx_other_migrate,
                sequence_index=0,
            ),
        ],
    )
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert {issue.event_identifier for issue in issues} == {int(ids[3]), int(ids[5])}
    assert all(
        issue.payload['missing_or_excluded_reason'] == 'missing_counterpart_leg'
        for issue in issues
    )


@pytest.mark.parametrize(
    ('supplied', 'redeemed', 'legacy_checkpoint'),
    [(A_ETH, A_WETH, False), (A_WETH, A_ETH, False), (A_WETH, A_ETH, True)],
    ids=['gateway-deposit', 'gateway-withdrawal', 'legacy-gateway-withdrawal'],
)
def test_aave_v2_native_reserve(
        database: DBHandler,
        supplied: Asset,
        redeemed: Asset,
        legacy_checkpoint: bool,
) -> None:
    """Gateway and direct redemptions share principal, but wallet lots use the asset moved."""
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.return_value = Price(FVal(1))
        ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
            _event(at=1, amount='100', asset=supplied, event_type=HistoryEventType.RECEIVE),
            _event(
                at=2, amount='100', asset=supplied, counterparty=CPT_AAVE_V2,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            ),
            _event(
                at=3, amount='40', asset=redeemed, counterparty=CPT_AAVE_V2,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            ),
        ])
        with database.user_write() as cursor:
            if legacy_checkpoint:
                # The old wallet key missed the ETH redemption and still held all 100 WETH.
                old_bucket = Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, A_WETH.identifier)
                cursor.execute(
                    "UPDATE cost_basis_checkpoints SET state=json_set("
                    "json_remove(state, '$.receipt_positions'), '$.aave_supply', json(?))",
                    (json.dumps([[old_bucket, '100']]),),
                )
                assert cursor.rowcount == 1

            history = DBHistoryEvents(database)
            withdrawal = _event(
                at=4, amount='80', asset=redeemed, counterparty=CPT_AAVE_V2,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            )
            sale = _event(at=5, amount='120', asset=redeemed, event_type=HistoryEventType.SPEND)
            ids.extend(str(history.add_history_event(cursor, e)) for e in (withdrawal, sale))
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert _rows(database) == _full_rebuild_rows(database)

    assert _rows(database, 'asset, realized_pnl')[2:4] == [
        (redeemed.identifier, None), (redeemed.identifier, '20'),
    ]
    assert _spend_row(database, ids[1])[0] == [(ids[0], FVal(100))]
    assert _spend_row(database, ids[4]) == (
        [(ids[2], FVal(40)), (ids[3], FVal(80))], ZERO, FVal(120), ZERO,
    )


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('legacy_checkpoint', [False, True])
def test_aave_v2_supply_replay(database: DBHandler, legacy_checkpoint: bool) -> None:
    """Only withdrawals above the same wallet's remaining supply earn interest."""
    def withdraw(at: int, amount: str, account: ChecksumEvmAddress = TEST_ADDR1) -> EvmEvent:
        return _event(
            at=at, amount=amount, asset=A_DAI, counterparty=CPT_AAVE_V2, location_label=account,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        )

    _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='100', asset=A_DAI, event_type=HistoryEventType.RECEIVE),
        _event(
            at=2, amount='100', asset=A_DAI, counterparty=CPT_AAVE_V2,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        ),
        withdraw(3, '40'), withdraw(4, '90', TEST_ADDR2),
    ])
    with database.user_write() as cursor:
        if legacy_checkpoint:
            cursor.execute(
                "UPDATE cost_basis_checkpoints "
                "SET state=json_remove(state, '$.receipt_positions')",
            )
            assert cursor.rowcount == 1

        history = DBHistoryEvents(database)
        withdrawal_id = history.add_history_event(cursor, withdraw(5, '65'))
        assert withdrawal_id is not None
        history.add_history_event(cursor, withdraw(6, '2'))

    assert process_balances_and_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'realized_pnl')[-4:] == [(None,), (None,), ('5',), ('2',)]
    assert query_pnl_report_summary(
        database, HistoryEventFilterQuery.make(),
    )['totals']['total_pnl'] == '7'
    assert _rows(database) == _full_rebuild_rows(database)

    _add_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        counterparty=CPT_AAVE_V2, taxable=False, event_ids=[withdrawal_id],
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database, 'realized_pnl')[-2:] == [(None,), ('2',)]


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('protocol', [CPT_AAVE_V2, CPT_VAULT])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_borrowing_expense_replay(database: DBHandler, protocol: str) -> None:
    """Principal survives checkpoints, further draws and wallet transfers."""
    def debt(at: int, amount: str, borrow: bool, vault: int = 1) -> EvmEvent:
        event = _event(
            at=at, amount=amount, asset=A_DAI, counterparty=protocol,
            event_type=(
                HistoryEventType.WITHDRAWAL if protocol == CPT_VAULT else HistoryEventType.RECEIVE
            ) if borrow else HistoryEventType.SPEND,
            event_subtype=(
                HistoryEventSubType.GENERATE_DEBT if borrow else HistoryEventSubType.PAYBACK_DEBT
            ),
        )
        if protocol == CPT_VAULT:
            event.extra_data = {'cdp_id': vault if borrow else str(vault)}
        return event

    other = debt(2, '90', True, vault=2)
    if protocol == CPT_AAVE_V2:
        other.location_label = TEST_ADDR2
    events = [
        debt(1, '100', True), other, debt(3, '40', False), debt(4, '20', True),
        _event(at=5, amount='12', asset=A_DAI, event_type=HistoryEventType.RECEIVE),
        _event(
            at=6, amount='3', asset=A_DAI, event_type=HistoryEventType.TRANSFER,
            address=TEST_ADDR2,
        ),
    ]
    ids = _process(
        database=database, method=CostBasisMethod.FIFO, events=events,
        auto_create_profit_events=True,
    )
    assert _spend_row(database, ids[2])[1] == ZERO
    assert query_pnl_report_summary(
        database, HistoryEventFilterQuery.make(identifiers=[int(ids[2])]),
    )['spending'] == {'assets': [], 'value': '0', 'priced': 0, 'unpriced': 0}
    with database.user_write() as cursor:
        payment_id = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor, event=(payment := debt(7, '85', False)),
        )

    assert process_balances_and_cost_basis(database, database.msg_aggregator) is True
    remaining = FVal(94 if protocol == CPT_VAULT else 4)
    assert _spend_row(database, str(payment_id))[1:] == (FVal(-5), FVal(85), remaining)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE event_identifier=?', (payment_id,),
        ).fetchone() == (str(remaining),)
        assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone() == (7,)

    rows = _rows(database)
    assert len(rows) == 8  # transfer debits and credits separate wallets
    process_balances_and_cost_basis(database, database.msg_aggregator)
    assert _rows(database) == rows
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == rows

    # Editing only the debt identity has to invalidate the previously inferred interest.
    payment.identifier = payment_id
    if protocol == CPT_VAULT:
        payment.extra_data = {'cdp_id': 2}
    else:
        payment.notes = f'Repay 85 DAI on AAVE v2 for {TEST_ADDR2}'
    with database.user_write() as cursor:
        DBHistoryEvents(database).edit_history_event(cursor, payment, mapping_state=None)
    assert process_balances_and_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, str(payment_id))[1:] == (ZERO, FVal(85), remaining)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('protocol', [CPT_AAVE_V2, CPT_VAULT])
@pytest.mark.parametrize('first_payment', ['100', '102'])
def test_split_borrowing_expense(
        database: DBHandler,
        protocol: str,
        first_payment: str,
) -> None:
    """Interest can be paid in installments after observed principal reaches zero."""
    def payment(at: int, amount: str) -> EvmEvent:
        event = _event(
            at=at, amount=amount, asset=A_DAI, counterparty=protocol,
            event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        )
        if protocol == CPT_VAULT:
            event.extra_data = {'cdp_id': 1}
        return event

    draw = _event(
        at=2, amount='100', asset=A_DAI, counterparty=protocol,
        event_type=(
            HistoryEventType.WITHDRAWAL if protocol == CPT_VAULT else HistoryEventType.RECEIVE
        ),
        event_subtype=HistoryEventSubType.GENERATE_DEBT,
    )
    if protocol == CPT_VAULT:
        draw.extra_data = {'cdp_id': 1}
    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='10', asset=A_DAI, event_type=HistoryEventType.RECEIVE),
        draw, payment(3, first_payment),
    ])
    assert _checkpoint_timestamps(database) == [_ts_ms(3) + 1]
    with database.user_write() as cursor:
        last_id = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor, event=payment(4, str(105 - int(first_payment))),
        )
    assert last_id is not None
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, ids[2])[1] + _spend_row(database, str(last_id))[1] == FVal(-5)

    assert query_pnl_report_summary(database, HistoryEventFilterQuery.make())['spending'] == {
        'assets': [{'asset': A_DAI.identifier, 'amount': '5'}],
        'value': '5',
        'priced': 1 if first_payment == '100' else 2,
        'unpriced': 0,
    }

    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.PAYBACK_DEBT, protocol,
        taxable=False, event_ids=[last_id],
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, str(last_id))[1] == ZERO
    assert _spend_row(database, ids[2])[1] == FVal(100 - int(first_payment))


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize(('protocol', 'delegated_draw'), [
    (CPT_VAULT, False), (CPT_AAVE_V2, False), (CPT_AAVE_V2, True),
])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_borrowing_across_wallets(
        database: DBHandler,
        protocol: str,
        delegated_draw: bool,
) -> None:
    """The debt follows the vault or borrower, while wallet lots follow the transfers."""
    vault = protocol == CPT_VAULT
    draw_type = HistoryEventType.WITHDRAWAL if vault else HistoryEventType.RECEIVE
    draw = _event(
        at=2, amount='500', asset=A_DAI, counterparty=protocol,
        event_type=draw_type, event_subtype=HistoryEventSubType.GENERATE_DEBT,
        location_label=TEST_ADDR2 if delegated_draw else TEST_ADDR1,
    )
    payment = _event(
        at=3, amount='525', asset=A_DAI, counterparty=protocol,
        event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        location_label=TEST_ADDR1 if delegated_draw else TEST_ADDR2,
    )
    redraw = _event(
        at=4, amount='100', asset=A_DAI, counterparty=protocol,
        event_type=draw_type, event_subtype=HistoryEventSubType.GENERATE_DEBT,
    )
    final = _event(
        at=5, amount='110', asset=A_DAI, counterparty=protocol,
        event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.PAYBACK_DEBT,
    )
    if vault:
        for event in (draw, payment, redraw, final):
            event.extra_data = {'cdp_id': 1}
    elif delegated_draw:
        draw.notes = (
            f'Borrow 500 DAI from AAVE v2 with variable APY 2.00% on behalf of {TEST_ADDR1}'
        )
    else:
        payment.notes = f'Repay 525 DAI on AAVE v2 for {TEST_ADDR1}'

    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(
            at=1, amount='540', asset=A_DAI, event_type=HistoryEventType.RECEIVE,
            location_label=TEST_ADDR1 if delegated_draw else TEST_ADDR2,
        ),
        draw, payment, redraw, final,
    ])
    assert _spend_row(database, ids[2])[1:] == (FVal(-25), FVal(525), FVal(15))
    assert _spend_row(database, ids[4])[1:] == (
        FVal(-10), FVal(110), FVal(5 if delegated_draw else 490),
    )


@pytest.mark.usefixtures('queried_prices')
def test_borrowing_invalid_delegation(database: DBHandler) -> None:
    """An unreadable debt owner must not consume the payer's own principal."""
    payment = _event(
        at=2, amount='50', asset=A_DAI, event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
    )
    payment.notes = 'Repay 50 DAI on AAVE v2 for 0xinvalid'
    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(
            at=1, amount='100', asset=A_DAI, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
        ),
        payment,
        _event(at=3, amount='55', asset=A_DAI, event_type=HistoryEventType.RECEIVE),
        _event(
            at=4, amount='105', asset=A_DAI, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
        ),
    ])
    assert _spend_row(database, ids[3])[1] == FVal(-5)


@pytest.mark.usefixtures('queried_prices')
def test_borrowing_interest_after_liquidation(database: DBHandler) -> None:
    """Liquidating the remaining principal leaves later interest payments recognizable."""
    debt = Asset('eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf')
    liquidation = _event(
        at=5, amount='15', asset=debt, event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
    )
    liquidation.extra_data = {'is_liquidation': True}
    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='15', asset=debt, event_type=HistoryEventType.RECEIVE),
        _event(at=2, amount='5', event_type=HistoryEventType.RECEIVE),
        _event(
            at=3, amount='100', event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
        ), _event(
            at=4, amount='90', event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
        ),
        liquidation,
        _event(
            at=6, amount='15', event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
        ),
    ])
    assert [_spend_row(database, identifier)[1] for identifier in ids[3:]] == [
        ZERO, ZERO, FVal(-18000),
    ]


@pytest.mark.usefixtures('queried_prices')
def test_borrowing_debt_tokens(database: DBHandler) -> None:
    """The reserve payment alone realizes expense, even with another open reserve."""
    debt = Asset('eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf')
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
        taxable=False, accounting_treatment=TxAccountingTreatment.SWAP,
    )
    draw, repay = make_evm_tx_hash(), make_evm_tx_hash()
    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
        _event(
            at=2, amount='10', asset=debt, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED, counterparty=CPT_AAVE_V2,
            tx_ref=draw,
        ), _event(
            at=2, amount='10', event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
            tx_ref=draw, sequence_index=1,
        ), _event(
            at=3, amount='100', asset=A_DAI, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
        ), _event(
            at=4, amount='10', asset=debt, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED, counterparty=CPT_AAVE_V2,
            tx_ref=repay,
        ), _event(
            at=4, amount='11', event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
            tx_ref=repay, sequence_index=1,
        ),
    ])
    assert _spend_row(database, ids[4])[1] == ZERO
    assert _spend_row(database, ids[5]) == (
        [(ids[0], FVal(2)), (ids[2], FVal(9))], FVal(-4000), FVal(29000), FVal(3000),
    )


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize(('fee', 'taxable', 'expense', 'fee_pnl'), [
    ('1', True, ZERO, FVal(-1200)),
    ('0.1', True, FVal(-1200), FVal(-120)),
    ('1', False, FVal(-1200), ZERO),
])
@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.UK])
def test_borrowing_liquidation_and_interest(
        database: DBHandler,
        method: CostBasisMethod,
        fee: str,
        taxable: bool,
        expense: FVal,
        fee_pnl: FVal,
) -> None:
    """A debt burn settles principal, and a separate interest fee is expensed only once."""
    debt = Asset('eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf')
    liquidation = _event(
        at=3, amount='40', asset=debt, event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
    )
    liquidation.extra_data = {'is_liquidation': True}
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.FEE, CPT_AAVE_V2,
        taxable=taxable, count_entire_amount_spend=True, count_cost_basis_pnl=False,
    )
    tx = make_evm_tx_hash()
    ids = _process(database=database, method=method, events=[
        _event(at=1, amount='40', asset=debt, event_type=HistoryEventType.RECEIVE),
        _event(
            at=2, amount='100', event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
        ),
        liquidation,
        _event(
            at=4, amount='62', event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
        ), _event(
            at=5, amount='10', event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
        ), _event(
            at=6, amount='11', event_type=HistoryEventType.SPEND, tx_ref=tx,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
        ), _event(
            at=6, amount=fee, event_type=HistoryEventType.SPEND, tx_ref=tx, sequence_index=1,
            event_subtype=HistoryEventSubType.FEE, counterparty=CPT_AAVE_V2,
        ), _event(
            at=6, amount='1', event_type=HistoryEventType.SPEND, tx_ref=tx, sequence_index=2,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
        ), _event(
            at=7, amount='3', event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V2,
        ),
    ])
    assert [_spend_row(database, ids[idx])[1] for idx in (2, 3, 5, 6, 7, 8)] == [
        ZERO, FVal(-8000), expense, fee_pnl, FVal(-1200), ZERO,
    ]


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize(('debt_symbol', 'repaid', 'matched'), [
    ('variableDebtEthUSDT', A_USDT, True),  # newly discovered, no underlying metadata
    ('variableDebtEthUSDT', A_USDC, False),
    ('variableDebtEthUSDC', A_USDC, True),
    ('variableDebtEthUSDC', A_USDT, False),
    ('variableDebtWETH', A_ETH, True),
    ('variableDebtWETH', A_WETH, True),
])
def test_debt_repayment_burn(
        database: DBHandler,
        debt_symbol: str,
        repaid: Asset,
        matched: bool,
) -> None:
    """Only a repayment of the debt's underlying can exempt the burn, even with interest."""
    counterparty = CPT_AAVE_V3
    if debt_symbol == 'variableDebtWETH':
        counterparty = CPT_AAVE_V2
        debt = Asset('eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf')
    elif debt_symbol == 'variableDebtEthUSDC':
        debt = Asset('eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004')
    else:
        debt = get_or_create_evm_token(
            userdb=database,
            evm_address=string_to_evm_address('0x6df1C1E379bC5a00a7b4C6e67A203333772f45A8'),
            chain_id=ChainID.ETHEREUM,
            name='Aave Ethereum Variable Debt USDT',
            symbol=debt_symbol,
            decimals=6,
        )

    _add_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        counterparty=counterparty,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    tx = make_evm_tx_hash()
    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='1000', asset=debt, event_type=HistoryEventType.RECEIVE),
        _event(at=1, amount='1000', asset=repaid, event_type=HistoryEventType.RECEIVE),
        _event(
            at=2, amount='963.303688', asset=debt, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED, counterparty=counterparty,
            tx_ref=tx,
        ), _event(
            at=2, amount='970.538612', asset=repaid, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=counterparty,
            tx_ref=tx, sequence_index=1,
        ),
    ])
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert [issue.event_identifier for issue in issues] == ([] if matched else [int(ids[2])])


@pytest.mark.usefixtures('queried_prices')
def test_debt_interest_is_not_a_swap(database: DBHandler) -> None:
    """A repayment below accrued interest also generates debt between the burn and payment."""
    _add_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        counterparty=CPT_AAVE_V3,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    debt = Asset('eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004')
    tx = make_evm_tx_hash()
    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='1000', asset=debt, event_type=HistoryEventType.RECEIVE),
        _event(at=1, amount='1000', asset=A_USDC, event_type=HistoryEventType.RECEIVE),
        _event(
            at=2, amount='588.643488', asset=debt, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED, counterparty=CPT_AAVE_V3,
            tx_ref=tx, sequence_index=439,
        ), _event(
            at=2, amount='615.635328', asset=debt, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V3,
            tx_ref=tx, sequence_index=440,
        ), _event(
            at=2, amount='588.643489', asset=A_USDC, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V3,
            tx_ref=tx, sequence_index=442,
        ),
    ])
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert issues == []
    assert dict(_rows(database, 'event_identifier, lots_consumed_json'))[int(ids[3])] is None


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('extra_burn', [
    Asset('eip155:1/erc20:0x98C23E9d8f34FEFb1B7BD6a91B7FF122F4e16F5c'),  # collateral
    Asset('eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004'),  # second debt burn
])
def test_debt_repayment_only_exempts_one_burn(database: DBHandler, extra_burn: Asset) -> None:
    """A second burn stays incomplete both alongside the repayment and in isolation."""
    _add_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        counterparty=CPT_AAVE_V3,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    debt = Asset('eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004')
    tx = make_evm_tx_hash()
    ids = _process(database=database, method=CostBasisMethod.FIFO, events=[
        _event(at=1, amount='1000', asset=debt, event_type=HistoryEventType.RECEIVE),
        _event(at=1, amount='1000', asset=extra_burn, event_type=HistoryEventType.RECEIVE),
        _event(at=1, amount='1000', asset=A_USDC, event_type=HistoryEventType.RECEIVE),
        _event(
            at=2, amount='50', asset=debt, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED, counterparty=CPT_AAVE_V3,
            tx_ref=tx,
        ), _event(
            at=2, amount='51', asset=A_USDC, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT, counterparty=CPT_AAVE_V3,
            tx_ref=tx, sequence_index=1,
        ), _event(
            at=2, amount='25', asset=extra_burn, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED, counterparty=CPT_AAVE_V3,
            tx_ref=tx, sequence_index=2,
        ), _event(
            at=3, amount='25', asset=extra_burn, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED, counterparty=CPT_AAVE_V3,
        ),
    ])
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert {issue.event_identifier for issue in issues} == {int(ids[5]), int(ids[6])}
    assert all(
        issue.payload['missing_or_excluded_reason'] == 'missing_counterpart_leg'
        for issue in issues
    )


@pytest.mark.usefixtures('queried_prices')
def test_matched_asset_movement_carryover_clock_skew_checkpoint_and_unmatched_issue(
        database: DBHandler,
) -> None:
    """Matched exchange transfers carry original lots & basis across CEX<->wallet and CEX<->CEX
    (including clock skew and checkpoint resume), while unmatched movements emit and auto-resolve
    UNMATCHED_EXCHANGE_TRANSFER."""
    # 1) Buy 2 ETH on Kraken at t=1 ($1000/ETH), withdraw 2 ETH at t=2, deposit to wallet at t=3
    #    (price $3000), spend 1 ETH from wallet at t=4 ($4000).
    #    Unmatched initially -> emits UNMATCHED_EXCHANGE_TRANSFER.
    kraken_buy = HistoryEvent(
        group_identifier='kraken-buy',
        sequence_index=0,
        timestamp=_ts_ms(1),
        location=LOCATION_KRAKEN,
        location_label='Kraken',
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(2),
    )
    kraken_wd = _asset_movement(
        'kraken-wd-1',
        at=2,
        amount=2,
        extra_data={'transaction_id': '0xabc', 'address': TEST_ADDR1},
    )
    wallet_dep = _event(
        at=3,
        amount='2',
        event_type=HistoryEventType.RECEIVE,
        location_label=TEST_ADDR1,
    )
    wallet_spend = _event(
        at=4,
        amount='1',
        event_type=HistoryEventType.SPEND,
        location_label=TEST_ADDR1,
    )
    # 2) Clock-skewed CEX<->CEX transfer: Binance receive at t=5 BEFORE Kraken spend at t=6!
    binance_dep = _asset_movement(
        'binance-dep-1',
        at=5,
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.RECEIVE,
    )
    wallet_to_binance_wd = _event(
        at=6,
        amount='1',
        event_type=HistoryEventType.SPEND,
        location_label=TEST_ADDR1,
    )
    binance_spend = HistoryEvent(
        group_identifier='binance-spend',
        sequence_index=0,
        timestamp=_ts_ms(7),
        location=LOCATION_BINANCE,
        location_label='Binance',
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(1),
    )
    _buy_id, wd_id, dep_id, spend_id, binance_dep_id, skewed_wd_id, binance_spend_id = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            kraken_buy,
            kraken_wd,
            wallet_dep,
            wallet_spend,
            binance_dep,
            wallet_to_binance_wd,
            binance_spend,
        ],
    )

    manager = DataIssuesManager(database)
    unmatched = manager.list_issues(DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER))
    assert {issue.event_identifier for issue in unmatched} == {int(wd_id), int(binance_dep_id)}
    wd_issue = next(i for i in unmatched if i.event_identifier == int(wd_id))
    assert wd_issue.payload['subtype'] == 'spend'
    assert wd_issue.payload['tx_ref'] == '0xabc'
    assert wd_issue.payload['address'] == TEST_ADDR1

    # Match both movements via update_asset_movement_matched_event (this also marks stale from
    # min(spend, receive) via DBHistoryEvents.edit_history_event).
    _match(database, wd_id, dep_id, is_deposit=False)
    _match(database, binance_dep_id, skewed_wd_id, is_deposit=True)
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(2))

    assert process_cost_basis(database, database.msg_aggregator) is True

    # Both UNMATCHED_EXCHANGE_TRANSFER issues auto-resolved!
    for issue in unmatched:
        assert manager.get_issue(issue.id).state == IssueState.RESOLVED

    # Original $1000 basis from kraken_buy carried to wallet_spend ($4000 - $1000 = $3000)
    # AND across the clock-skewed wallet->Binance transfer to binance_spend ($1500 - $1000 = $500).
    assert _spend_row(database, spend_id)[1] == FVal(3000)
    assert _spend_row(database, binance_spend_id)[1] == FVal(500)

    # Checkpoint resume between spend (t=2) and receive (t=3) preserves pending_matched_transfers.
    with (
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
        database.user_write() as write_cursor,
    ):
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value='0',
        )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value=str(_ts_ms(3)),
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, spend_id)[1] == FVal(3000)
    assert _spend_row(database, binance_spend_id)[1] == FVal(500)


@pytest.mark.usefixtures('queried_prices')
def test_query_realized_pnl_readiness_gate_and_unruled_events(database: DBHandler) -> None:
    """query_realized_pnl reports readiness over open issues with ts_start <= end_ts, treats
    manual: true confirmations as non-blocking, and counts unruled lot-affecting events."""
    # Only SPEND/NONE has a rule; RECEIVE/NONE and SPEND/REWARD are unruled!
    DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
        ),
        links={},
    )
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
                _event(at=2, amount='2', event_type=HistoryEventType.SPEND),  # uncovered=1
                _event(
                    at=3,
                    amount='1',
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.REWARD,
                ),
            ],
        )
    assert process_cost_basis(database, database.msg_aggregator) is True

    # Window [t=3, t=4] still blocked by pre-window MISSING_COST_BASIS at t=2 (ts_start <= end_ts).
    res = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=_ts(3), to_ts=_ts(4)),
        group_by=None,
    )
    assert res['num_unruled_events'] == 1  # RECEIVE/REWARD at t=3 has no rule
    readiness = res['report_readiness']
    assert readiness['ready'] is False
    assert readiness['stale'] is False
    assert readiness['open_issues_count'] == 1
    assert readiness['open_issues_by_kind'] == {IssueKind.MISSING_COST_BASIS.value: 1}
    # Second-precision to_ts covers the entire second up to .999 ms inclusive
    assert readiness['evaluated_through_ts'] == _ts_ms(4) + 999

    # Window ending at t=1 (before the t=2 issue) is ready!
    early = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=_ts(0), to_ts=_ts(1)),
        group_by=None,
    )
    assert early['report_readiness']['ready'] is True
    assert early['report_readiness']['open_issues_count'] == 0
    assert early['report_readiness']['evaluated_through_ts'] == _ts_ms(1) + 999

    # Confirming the t=2 issue manually makes [t=3, t=4] ready even with num_unruled_events=1.
    manager = DataIssuesManager(database)
    issue = manager.list_issues(DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS))[0]
    manager.resolve_manually(issue.id, disposition='confirm_zero_basis')
    after = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=_ts(3), to_ts=_ts(4)),
        group_by=None,
    )
    assert after['num_unruled_events'] == 1
    assert after['report_readiness']['ready'] is True
    assert after['report_readiness']['open_issues_count'] == 0

    # Sub-second boundary: an open issue at .999 of the ending second blocks readiness,
    # whereas an issue at the very first ms (.000) of the next second does NOT.
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        subsec_in_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='subsec-in',
                sequence_index=0,
                timestamp=TimestampMS(_ts_ms(4) + 999),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal(1),
                location_label=TEST_ADDR1,
            ),
            skip_tracking=True,
        )
        subsec_out_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='subsec-out',
                sequence_index=0,
                timestamp=_ts_ms(5),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal(1),
                location_label=TEST_ADDR1,
            ),
            skip_tracking=True,
        )
    assert subsec_in_id is not None and subsec_out_id is not None
    manager.write_issue(
        IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_ETH.identifier,
        payload={
            'event_identifier': subsec_in_id,
            'group_identifier': 'subsec-in',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'spend',
        },
        ts_start=_ts_ms(4) + 999,
        ts_end=_ts_ms(4) + 999,
    )
    manager.write_issue(
        IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_ETH.identifier,
        payload={
            'event_identifier': subsec_out_id,
            'group_identifier': 'subsec-out',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'spend',
        },
        ts_start=_ts_ms(5),
        ts_end=_ts_ms(5),
    )
    boundary = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=_ts(3), to_ts=_ts(4)),
        group_by=None,
    )
    assert boundary['report_readiness']['ready'] is False
    assert boundary['report_readiness']['open_issues_count'] == 1
    assert boundary['report_readiness']['open_issues_by_kind'] == {
        IssueKind.MISSING_PRICE.value: 1,
    }
    assert boundary['report_readiness']['evaluated_through_ts'] == _ts_ms(4) + 999


@pytest.mark.usefixtures('queried_prices')
def test_clock_skewed_match_checkpoints_and_incremental_replay(database: DBHandler) -> None:
    """Clock-skewed matched transfers (`receive` at t=4, `spend` at t=6, plus another event at
    t=5) must only write checkpoints at strict chronological cuts, store terminal checkpoint at
    `max_seen_ts + 1`, and never replay the moved spend twice on incremental passes."""
    # Order in DB: buy(1), binance_in(4), other_spend(5), wallet_out(6) [matched to binance_in(4)].
    # After skew reordering: buy(1), wallet_out(6), binance_in(4), other_spend(5).
    # Notice events[-1] is other_spend(5), while max_seen_ts is 6!
    _buy, binance_in, other_spend, wallet_out = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='3', event_type=HistoryEventType.RECEIVE),
            _asset_movement(
                'binance-skew-in',
                at=4,
                location=LOCATION_BINANCE,
                event_subtype=HistoryEventSubType.RECEIVE,
            ),
            _event(at=5, amount='1', event_type=HistoryEventType.SPEND),
            _event(at=6, amount='1', event_type=HistoryEventType.SPEND),
        ],
    )
    events_db = DBHistoryEvents(database)
    _match(database, binance_in, wallet_out, is_deposit=True)

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        checkpoint_timestamps = [
            row[0] for row in cursor.execute(
                'SELECT timestamp FROM cost_basis_checkpoints ORDER BY timestamp',
            )
        ]
    # Must NOT have written a broken checkpoint at t=6 or t=5 between the skewed pair,
    # and terminal checkpoint must be max_seen_ts + 1 = _ts_ms(6) + 1 (not _ts_ms(5) + 1).
    assert _ts_ms(5) not in checkpoint_timestamps
    assert _ts_ms(6) not in checkpoint_timestamps
    assert checkpoint_timestamps[-1] == _ts_ms(6) + 1

    # Appending a new spend at t=7 resumes incrementally from terminal checkpoint without
    # re-replaying wallet_out(6) or corrupting Binance's carried-over lot.
    with database.user_write() as write_cursor:
        binance_sell_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='binance-skew-sell',
                sequence_index=0,
                timestamp=_ts_ms(7),
                location=LOCATION_BINANCE,
                location_label='Binance',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal(1),
            ),
        )
    assert binance_sell_id is not None
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, str(other_spend))[1] == FVal(4000)
    assert _spend_row(database, str(binance_sell_id))[1] == FVal(500)


@pytest.mark.usefixtures('queried_prices')
def test_query_realized_pnl_filtered_swap_receive_not_counted_unruled(database: DBHandler) -> None:
    """Filtering query_realized_pnl by the received asset of a ruled swap must not count
    TRADE/RECEIVE as unruled when the SWAP rule is attached to TRADE/SPEND."""
    tx_ref = make_evm_tx_hash()
    _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(
                at=2,
                amount='1',
                asset=A_ETH,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_ref,
                sequence_index=0,
            ),
            _event(
                at=2,
                amount='2000',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=tx_ref,
                sequence_index=1,
            ),
        ],
    )
    filtered = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(assets=(A_DAI,)),
        group_by=None,
    )
    assert filtered['num_unruled_events'] == 0


@pytest.mark.usefixtures('queried_prices')
def test_unmatched_exchange_transfer_skips_fiat_and_auto_ignored_movements(
        database: DBHandler,
) -> None:
    """Fiat and auto-ignored exchange movements (e.g. Coinbase Pro, unsupported chains) must
    not emit UNMATCHED_EXCHANGE_TRANSFER issues or block report readiness."""
    from rotkehlchen.locations.constants import LOCATION_COINBASEPRO

    fiat_dep = _asset_movement(
        'kraken-eur-dep',
        at=1,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=1000,
    )
    fiat_wd = _asset_movement('kraken-usd-wd', at=2, asset=A_USD, amount=500)
    cbpro_dep = _asset_movement(
        'cbpro-eth-dep',
        at=3,
        location=LOCATION_COINBASEPRO,
        location_label='Coinbase Pro',
        event_subtype=HistoryEventSubType.RECEIVE,
    )
    unsupported_chain_dep = _asset_movement(
        'kraken-unsupported-dep',
        at=4,
        event_subtype=HistoryEventSubType.RECEIVE,
        extra_data={'blockchain': 'unsupported_chain_xyz'},
    )
    _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[fiat_dep, fiat_wd, cbpro_dep, unsupported_chain_dep],
    )
    manager = DataIssuesManager(database)
    assert manager.list_issues(DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER)) == []
    readiness = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        group_by=None,
    )['report_readiness']
    assert readiness['ready'] is True

    # A real unmatched crypto movement on Kraken still emits UNMATCHED_EXCHANGE_TRANSFER.
    with database.user_write() as write_cursor:
        crypto_dep_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_asset_movement(
                'kraken-eth-dep',
                at=5,
                event_subtype=HistoryEventSubType.RECEIVE,
            ),
        )
    assert crypto_dep_id is not None
    assert process_cost_basis(database, database.msg_aggregator) is True
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER))
    assert [issue.event_identifier for issue in issues] == [crypto_dep_id]


@pytest.mark.usefixtures('queried_prices')
def test_all_ignored_assets_swap_skips_silently_without_incomplete_swap_issue(
        database: DBHandler,
) -> None:
    """When every leg of a swap uses an ignored asset, the swap is skipped silently without
    creating an OPEN INCOMPLETE_SWAP issue on an ignored asset."""
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_ETH)
        database.add_to_ignored_assets(write_cursor, A_DAI)

    tx_ref = make_evm_tx_hash()
    _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(
                at=2,
                amount='1',
                asset=A_ETH,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_ref,
                sequence_index=0,
            ),
            _event(
                at=2,
                amount='2000',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=tx_ref,
                sequence_index=1,
            ),
        ],
    )
    assert _rows(database, 'event_identifier') == []
    manager = DataIssuesManager(database)
    assert manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP)) == []
    readiness = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        group_by=None,
    )['report_readiness']
    assert readiness['ready'] is True


@pytest.mark.usefixtures('queried_prices')
def test_eth2_slashed_exit_missing_cost_basis_emits_single_combined_issue_and_keeps_confirmation(
        database: DBHandler,
) -> None:
    """An ETH2 exit with both slashing loss and principal return on an underfunded validator
    must emit a single combined MISSING_COST_BASIS issue so manual confirm_zero_basis survives
    subsequent cost basis reruns."""
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=TEST_ADDR1,
            )],
        )
        DBEth2(database).add_or_update_validators(
            write_cursor=write_cursor,
            validators=[ValidatorDetails(
                validator_index=42,
                public_key=Eth2PubKey(f'0x{42:096x}'),
                validator_type=ValidatorType.DISTRIBUTING,
                ownership_proportion=FVal(1),
                withdrawal_address=TEST_ADDR1,
                activation_timestamp=Timestamp(SHAPPELA_TIMESTAMP - 10_000),
            )],
        )

    _buy, _dep, exit_id = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='5', event_type=HistoryEventType.RECEIVE),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=42,
                sequence_index=0,
                timestamp=_ts_ms(2),
                amount=FVal('5'),
                depositor=TEST_ADDR1,
            ),
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=_ts_ms(3),
                amount=FVal('30'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
                group_identifier='eth2_slashed_exit_42',
            ),
        ],
    )
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS))
    assert len(issues) == 1
    issue = issues[0]
    assert issue.event_identifier == int(exit_id)
    assert issue.payload['requested_amount'] == '32'
    assert issue.payload['covered_amount'] == '5'
    assert issue.payload['uncovered_amount'] == '27'

    # Confirming zero basis must remain RESOLVED across a full rerun (no conflicting double write).
    manager.resolve_manually(issue.id, disposition='confirm_zero_basis')
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value='0',
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    refreshed = manager.get_issue(issue.id)
    assert refreshed.state == IssueState.RESOLVED
    assert refreshed.payload['requested_amount'] == '32'
    assert refreshed.payload['uncovered_amount'] == '27'


@pytest.mark.usefixtures('queried_prices')
def test_purge_matched_onchain_event_marks_surviving_movement_stale(
        database: DBHandler,
) -> None:
    """Purging a matched onchain event must mark balances and cost basis stale from its
    surviving earlier AssetMovement's timestamp even though the movement has no backup row."""
    kraken_buy = HistoryEvent(
        group_identifier='purge-kraken-buy',
        sequence_index=0,
        timestamp=_ts_ms(1),
        location=LOCATION_KRAKEN,
        location_label='Kraken',
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(1),
    )
    kraken_wd = _asset_movement('purge-kraken-wd', at=2)
    wallet_dep = _event(
        at=5,
        amount='1',
        event_type=HistoryEventType.RECEIVE,
        location_label=TEST_ADDR1,
    )
    _buy_id, wd_id, dep_id = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[kraken_buy, kraken_wd, wallet_dep],
    )
    events_db = DBHistoryEvents(database)
    _match(database, wd_id, dep_id, is_deposit=False)
    assert process_cost_basis(database, database.msg_aggregator) is True
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        )

    # Purge only the later onchain event (t=5); surviving kraken_wd (t=2) has no backup row.
    with database.user_write() as write_cursor:
        events_db.restore_matched_events_before_purge(
            write_cursor=write_cursor,
            identifiers={int(dep_id)},
        )
        events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE identifier = ?',
            where_bindings=(int(dep_id),),
        )

    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(2))
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor, DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) == str(_ts_ms(2))

    assert process_cost_basis(database, database.msg_aggregator) is True
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER),
    )
    assert [issue.event_identifier for issue in issues] == [int(wd_id)]
    assert issues[0].state == IssueState.OPEN


@pytest.mark.usefixtures('queried_prices')
def test_ignored_swap_and_basis_transfer_keep_evm_gas_fee_and_unrelated_events(
        database: DBHandler,
) -> None:
    """EVM SPEND/FEE gas events and unrelated same-tx events must stay out of ignored swap
    and basis-transfer skipping and INCOMPLETE_SWAP anchoring (#12.1)."""
    _add_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_entire_amount_spend=True,
        count_cost_basis_pnl=True,
    )
    _add_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)

    multicall_tx = make_evm_tx_hash()
    wrap_tx = make_evm_tx_hash()
    acquired, gas_swap, valid_spend, valid_recv, ignored_spend, _ignored_recv, gas_wrap, _wrap_out, _wrap_in = _process(  # noqa: E501
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='5', event_type=HistoryEventType.RECEIVE),
            # Multicall tx: gas fee (seq 0) + valid swap ETH->USDC (seq 1,2) + ignored swap ETH->DAI (seq 3,4)  # noqa: E501
            _event(
                at=2,
                amount='0.1',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=multicall_tx,
                sequence_index=0,
                counterparty=CPT_GAS,
            ),
            _event(
                at=2,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=multicall_tx,
                sequence_index=1,
            ),
            _event(
                at=2,
                amount='3000',
                asset=A_USDC,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=multicall_tx,
                sequence_index=2,
            ),
            _event(
                at=2,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=multicall_tx,
                sequence_index=3,
            ),
            _event(
                at=2,
                amount='3000',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=multicall_tx,
                sequence_index=4,
            ),
            # Basis transfer tx: gas fee (seq 0) + basis transfer ETH -> DAI (ignored)
            _event(
                at=3,
                amount='0.2',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=wrap_tx,
                sequence_index=0,
                counterparty=CPT_GAS,
            ),
            _event(
                at=3,
                amount='1',
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                tx_ref=wrap_tx,
                sequence_index=1,
            ),
            _event(
                at=3,
                amount='1',
                asset=A_DAI,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                tx_ref=wrap_tx,
                sequence_index=2,
            ),
        ],
    )
    materialized_ids = [row[0] for row in _rows(database, 'event_identifier')]
    assert materialized_ids == [
        int(acquired),
        int(gas_swap),
        int(valid_spend),
        int(valid_recv),
        int(gas_wrap),
    ]
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues) == 1
    assert issues[0].event_identifier == int(ignored_spend)
    assert [leg['event_identifier'] for leg in issues[0].payload['present_legs']] == [
        int(ignored_spend),
    ]
    assert int(gas_swap) not in issues[0].payload['event_identifiers']
    assert int(valid_spend) not in issues[0].payload['event_identifiers']


@pytest.mark.usefixtures('queried_prices')
def test_all_ignored_swap_and_unpaired_swap_with_evm_gas_fee(database: DBHandler) -> None:
    """When all swap legs are ignored in an EVM tx, the ETH gas fee still materializes without
    creating a false INCOMPLETE_SWAP; when a swap leg is unpaired, INCOMPLETE_SWAP anchors on
    the swap leg rather than the gas fee (#12.1)."""
    _add_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_entire_amount_spend=True,
        count_cost_basis_pnl=True,
    )
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)
        database.add_to_ignored_assets(write_cursor, A_USDC)

    all_ignored_tx = make_evm_tx_hash()
    acquired, gas_ignored, _scam_out, _scam_in = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(
                at=2,
                amount='0.1',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=all_ignored_tx,
                sequence_index=0,
                counterparty=CPT_GAS,
            ),
            _event(
                at=2,
                amount='100',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=all_ignored_tx,
                sequence_index=1,
            ),
            _event(
                at=2,
                amount='100',
                asset=A_USDC,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=all_ignored_tx,
                sequence_index=2,
            ),
        ],
    )
    assert [row[0] for row in _rows(database, 'event_identifier')] == [
        int(acquired),
        int(gas_ignored),
    ]
    manager = DataIssuesManager(database)
    assert manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP)) == []
    readiness = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        group_by=None,
    )['report_readiness']
    assert readiness['ready'] is True

    # Now add an unpaired swap leg sharing a tx with an ETH gas fee (lowest identifier).
    unpaired_tx = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        events_db = DBHistoryEvents(database)
        gas_unpaired = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=3,
                amount='0.1',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                tx_ref=unpaired_tx,
                sequence_index=0,
                counterparty=CPT_GAS,
            ),
        )
        unpaired_leg = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=3,
                amount='0.5',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=unpaired_tx,
                sequence_index=1,
            ),
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues) == 1
    assert issues[0].event_identifier == unpaired_leg
    assert issues[0].payload['missing_or_excluded_reason'] == 'missing_counterpart_leg'
    assert [leg['event_identifier'] for leg in issues[0].payload['present_legs']] == [unpaired_leg]
    assert gas_unpaired not in issues[0].payload['event_identifiers']


def test_mid_pass_interruption_and_cancel_resolve_earlier_fixed_issues(
        database: DBHandler,
) -> None:
    """Fixed issues before an interruption or batch-flush cancellation must be resolved
    for the committed prefix instead of stranded as OPEN (#12.2)."""
    btc_priced = False
    eth_t5_rate_limited = False

    def query_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_BTC:
            if btc_priced:
                return Price(FVal(20_000))
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        if from_asset == A_ETH:
            if timestamp == _ts(5) and eth_t5_rate_limited:
                raise NoPriceForGivenTimestamp(
                    from_asset=from_asset,
                    to_asset=to_asset,
                    time=timestamp,
                    rate_limited=True,
                )
            return Price(FVal(ETH_PRICES[timestamp]))
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_price
        e1_id, e2_id = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='1', asset=A_BTC, event_type=HistoryEventType.RECEIVE),
                _event(at=5, amount='1', asset=A_ETH, event_type=HistoryEventType.RECEIVE),
            ],
        )
        manager = DataIssuesManager(database)
        mp_issues = manager.list_issues(DataIssueFilters(kind=IssueKind.MISSING_PRICE))
        assert [issue.event_identifier for issue in mp_issues] == [int(e1_id)]
        assert mp_issues[0].state == IssueState.OPEN

        # Fix E1's price, mark stale at t=1, and interrupt at E2 (t=5).
        btc_priced = True
        eth_t5_rate_limited = True
        with database.user_write() as write_cursor:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(1))
        assert process_cost_basis(database, database.msg_aggregator) is False
        assert manager.get_issue(mp_issues[0].id).state == IssueState.RESOLVED

        # Resume once rate limit clears; stale clears and no OPEN issues remain.
        eth_t5_rate_limited = False
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert manager.list_issues(DataIssueFilters(state=IssueState.OPEN)) == []

        # Part 2: batch flush + TaskCancelledError after E1 resolves E1 while leaving E2 OPEN.
        e1_issue_id = manager.write_issue(
            kind=IssueKind.MISSING_PRICE,
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            protocol=None,
            asset=A_BTC.identifier,
            payload={
                'event_identifier': int(e1_id),
                'group_identifier': 'g1',
                'to_asset': 'USD',
                'amount': '1',
                'direction': 'receive',
            },
            ts_start=_ts_ms(1),
            ts_end=_ts_ms(1),
        )
        e2_issue_id = manager.write_issue(
            kind=IssueKind.MISSING_PRICE,
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            protocol=None,
            asset=A_ETH.identifier,
            payload={
                'event_identifier': int(e2_id),
                'group_identifier': 'g2',
                'to_asset': 'USD',
                'amount': '1',
                'direction': 'receive',
            },
            ts_start=_ts_ms(5),
            ts_end=_ts_ms(5),
        )
        with database.user_write() as write_cursor:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(1))
        with (
            patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 1),
            patch(
                'rotkehlchen.tasks.cost_basis.checkpoint',
                side_effect=TaskCancelledError('cancelled after batch 1'),
            ),
            pytest.raises(TaskCancelledError),
        ):
            process_cost_basis(database, database.msg_aggregator)

        assert manager.get_issue(e1_issue_id).state == IssueState.RESOLVED
        assert manager.get_issue(e2_issue_id).state == IssueState.OPEN


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_matched_transfer_edit_delete_ignore_unignore_invalidates_counterpart(
        database: DBHandler,
) -> None:
    """Editing, deleting, ignoring, or un-ignoring one leg of a matched transfer must
    invalidate cost basis back to the linked counterpart's timestamp (#12.3)."""
    # Case A: Clock-skewed edit — wallet_receive(t=2) matched to kraken_spend(t=4), wallet_sell(t=3).  # noqa: E501
    kraken_buy = HistoryEvent(
        group_identifier='skew-kraken-buy',
        sequence_index=0,
        timestamp=_ts_ms(1),
        location=LOCATION_KRAKEN,
        location_label='Kraken',
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(2),
    )
    wallet_receive = _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE)
    wallet_sell = _event(at=3, amount='1', event_type=HistoryEventType.SPEND)
    kraken_spend = _asset_movement('skew-kraken-wd', at=4)
    _buy_id, recv_id, sell_id, spend_id = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[kraken_buy, wallet_receive, wallet_sell, kraken_spend],
    )
    events_db = DBHistoryEvents(database)
    loaded = _match(database, spend_id, recv_id, is_deposit=False)
    assert process_cost_basis(database, database.msg_aggregator) is True

    # Edit kraken_spend (t=4) amount: 1 -> 0.5; must mark stale back to wallet_receive (t=2).
    edited_spend = loaded[int(spend_id)]
    edited_spend.amount = FVal('0.5')
    with database.user_write() as write_cursor:
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=edited_spend,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(2))
    assert process_cost_basis(database, database.msg_aggregator) is True
    # wallet_receive now received 0.5 ETH basis (500) across 1 ETH -> basis_per_unit = 500,
    # so wallet_sell at t=3 (price 2000) realizes 2000 - 500 = 1500.
    assert _spend_row(database, sell_id)[1] == FVal(1500)

    # Case B: Normal-order kraken_spend(t=5) -> wallet_receive(t=8) with intermediate checkpoint at t=7.  # noqa: E501
    kraken_spend2 = _asset_movement('norm-kraken-wd', at=5, amount='0.5')
    filler = _event(at=6, amount='0.1', event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2)  # noqa: E501
    recv2_tx = make_evm_tx_hash()
    wallet_receive2 = _event(
        at=8,
        amount='0.5',
        event_type=HistoryEventType.RECEIVE,
        tx_ref=recv2_tx,
        sequence_index=1,
    )
    wallet_receive2_sibling = _event(
        at=8,
        amount='0.01',
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        tx_ref=recv2_tx,
        sequence_index=0,
    )
    with database.user_write() as write_cursor:
        spend2_id = events_db.add_history_event(write_cursor=write_cursor, event=kraken_spend2)
        events_db.add_history_event(write_cursor=write_cursor, event=filler)
        events_db.add_history_event(write_cursor=write_cursor, event=wallet_receive2_sibling)
        recv2_id = events_db.add_history_event(write_cursor=write_cursor, event=wallet_receive2)
    assert spend2_id is not None and recv2_id is not None
    _match(database, spend2_id, recv2_id, is_deposit=False)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    # Ignore wallet_receive2's group -> must mark stale at kraken_spend2 (t=5) & drop pending.
    with database.user_write() as write_cursor:
        database.add_to_ignored_action_ids(write_cursor, [wallet_receive2.group_identifier])
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(5))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        latest_cp = cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()
    assert latest_cp is not None
    assert all(
        bucket[0] != 'asset_movement_match'
        for bucket, _ in json.loads(latest_cp[0])['buckets']
    )

    # Un-ignore wallet_receive2's group -> must mark stale at t=5 and restore transfer_in basis.
    with database.user_write() as write_cursor:
        database.remove_from_ignored_action_ids(write_cursor, [wallet_receive2.group_identifier])
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(5))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        basis_source = cursor.execute(
            'SELECT basis_source FROM event_cost_basis WHERE event_identifier = ?',
            (recv2_id,),
        ).fetchone()
    assert basis_source == ('transfer_in',)

    # Direct delete of wallet_receive2 (t=8) -> must mark stale at kraken_spend2 (t=5).
    assert events_db.delete_history_events_by_identifier([recv2_id]) is None
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(5))
    assert process_cost_basis(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        latest_cp2 = cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()
    assert latest_cp2 is not None
    assert all(
        bucket[0] != 'asset_movement_match'
        for bucket, _ in json.loads(latest_cp2[0])['buckets']
    )


@pytest.mark.usefixtures('queried_prices')
def test_edited_dismiss_as_standalone_swap_reopens_and_skips_in_same_pass(
        database: DBHandler,
) -> None:
    """Editing a surviving leg of a `dismiss_as_standalone` incomplete swap must both reopen
    the issue and skip materializing standalone rows in the very same pass (#12.4)."""

    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)

    tx_ref = make_evm_tx_hash()
    acquired, spent, _ignored_recv = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
            _event(
                at=2,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_ref,
                sequence_index=0,
            ),
            _event(
                at=2,
                amount='3000',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=tx_ref,
                sequence_index=1,
            ),
        ],
    )
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues) == 1
    manager.resolve_manually(issues[0].id, disposition='dismiss_as_standalone')
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert [row[0] for row in _rows(database, 'event_identifier')] == [int(acquired), int(spent)]

    # Edit surviving ETH spend leg amount: 1 -> 0.5.
    events_db = DBHistoryEvents(database)
    with database.conn.read_ctx() as cursor:
        spent_ev = next(
            ev for ev in events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(),
            )
            if ev.identifier == int(spent)
        )
    spent_ev.amount = FVal('0.5')
    with database.user_write() as write_cursor:
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=spent_ev,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    assert process_cost_basis(database, database.msg_aggregator) is True
    # Surviving leg must NOT be materialized standalone, issue must be OPEN, and stale cleared.
    assert [row[0] for row in _rows(database, 'event_identifier')] == [int(acquired)]
    reopened = manager.get_issue(issues[0].id)
    assert reopened.state == IssueState.OPEN
    assert 'resolution' not in reopened.payload
    assert reopened.payload['present_legs'][0]['amount'] == '0.5'
    assert _stale_cost_basis_from_ts(database) is None


@pytest.mark.usefixtures('queried_prices')
def test_editing_event_asset_or_location_label_resolves_zombie_issue(database: DBHandler) -> None:
    """Editing an event's location_label or asset while it still triggers the same issue kind
    must auto-resolve the superseded natural-key row instead of leaving a zombie OPEN issue (#12.5)."""  # noqa: E501
    from rotkehlchen.constants.assets import A_SOL

    (ev_id,) = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(
                at=1,
                amount='1',
                asset=A_BTC,
                event_type=HistoryEventType.RECEIVE,
                location_label=TEST_ADDR1,
            ),
        ],
    )
    manager = DataIssuesManager(database)
    open_issues = manager.list_issues(
        DataIssueFilters(kind=IssueKind.MISSING_PRICE, state=IssueState.OPEN),
    )
    assert len(open_issues) == 1
    first_issue_id = open_issues[0].id
    assert open_issues[0].location_label == TEST_ADDR1
    assert open_issues[0].asset == A_BTC.identifier

    # Edit location_label from TEST_ADDR1 -> TEST_ADDR2 (still unpriced BTC).
    events_db = DBHistoryEvents(database)
    with database.conn.read_ctx() as cursor:
        event = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )[0]
    event.location_label = TEST_ADDR2
    with database.user_write() as write_cursor:
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    assert process_cost_basis(database, database.msg_aggregator) is True

    assert manager.get_issue(first_issue_id).state == IssueState.RESOLVED
    open_after_label = manager.list_issues(
        DataIssueFilters(kind=IssueKind.MISSING_PRICE, state=IssueState.OPEN),
    )
    assert len(open_after_label) == 1
    second_issue_id = open_after_label[0].id
    assert open_after_label[0].event_identifier == int(ev_id)
    assert open_after_label[0].location_label == TEST_ADDR2

    # Now edit asset from BTC -> SOL (also unpriced in queried_prices).
    event.asset = A_SOL
    with database.user_write() as write_cursor:
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    assert process_cost_basis(database, database.msg_aggregator) is True

    assert manager.get_issue(second_issue_id).state == IssueState.RESOLVED
    open_after_asset = manager.list_issues(
        DataIssueFilters(kind=IssueKind.MISSING_PRICE, state=IssueState.OPEN),
    )
    assert len(open_after_asset) == 1
    assert open_after_asset[0].event_identifier == int(ev_id)
    assert open_after_asset[0].asset == A_SOL.identifier


@pytest.mark.usefixtures('queried_prices')
def test_blocked_destination_matched_transfer_does_not_leak_pending_state(
        database: DBHandler,
) -> None:
    """When a matched transfer's receive leg lands on a blocked destination bucket, its
    `_pending_matched_transfers` entry must still be consumed rather than leaking into every
    later checkpoint."""
    kraken_buy = HistoryEvent(
        group_identifier='blocked-dest-kraken-buy',
        sequence_index=0,
        timestamp=_ts_ms(1),
        location=LOCATION_KRAKEN,
        location_label='Kraken',
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(2),
    )
    # Negative amount on wallet TEST_ADDR1 blocks that destination bucket before the transfer.
    bad_wallet_ev = _event(at=2, amount='-1', event_type=HistoryEventType.RECEIVE)
    kraken_wd = _asset_movement('blocked-dest-kraken-wd', at=3, amount=1)
    wallet_dep = _event(at=4, amount='1', event_type=HistoryEventType.RECEIVE)
    later_other_ev = _event(
        at=5,
        amount='1',
        event_type=HistoryEventType.RECEIVE,
        location_label=TEST_ADDR2,
    )
    _buy_id, _bad_id, wd_id, dep_id, other_id = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[kraken_buy, bad_wallet_ev, kraken_wd, wallet_dep, later_other_ev],
    )
    _match(database, wd_id, dep_id, is_deposit=False)

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    # Source SPEND row and unrelated TEST_ADDR2 row materialized; blocked destination RECEIVE did not.  # noqa: E501
    materialized_ids = {row[0] for row in _rows(database, 'event_identifier')}
    assert int(wd_id) in materialized_ids
    assert int(other_id) in materialized_ids
    assert int(dep_id) not in materialized_ids

    # Checkpoint after wallet_dep (t=4) and terminal checkpoint must not leak the pending transfer.
    with database.conn.read_ctx() as cursor:
        checkpoints = cursor.execute(
            'SELECT timestamp, state FROM cost_basis_checkpoints ORDER BY timestamp',
        ).fetchall()
    assert len(checkpoints) > 0
    for cp_ts, cp_state in checkpoints:
        if cp_ts > _ts_ms(4):
            assert all(
                bucket[0] != 'asset_movement_match'
                for bucket, _ in json.loads(cp_state)['buckets']
            )


@pytest.mark.usefixtures('queried_prices')
def test_unmatched_exchange_transfer_uses_movement_match_window(database: DBHandler) -> None:
    """`_detect_unmatched_exchange_transfer_issues` must use `_get_movement_match_window` so
    Krak transfers and legacy pre-2018 movements share the matcher's longer windows instead of
    raising premature issues."""
    from rotkehlchen.locations.constants import LOCATION_KRAK
    from rotkehlchen.tasks.events import KRAK_TRANSFER_MATCH_WINDOW, LEGACY_EXCHANGE_MATCH_WINDOW

    with database.user_write() as write_cursor:
        database.set_settings(
            settings=ModifiableDBSettings(asset_movement_time_range=60),
            write_cursor=write_cursor,
        )

    krak_ts = _ts(1)
    # 1) Krak transfer (900s window) vs regular Kraken movement (60s default window), both at t=1.
    krak_move = _asset_movement(
        'krak-window-wd',
        at=1,
        location=LOCATION_KRAK,
        location_label='Krak',
        extra_data={'krak_transfer': True},
    )
    kraken_move = _asset_movement('kraken-window-wd', at=1)

    # At now = krak_ts + 300s (past 60s default, inside 900s Krak window):
    # only the regular Kraken movement should emit UNMATCHED_EXCHANGE_TRANSFER.
    with patch('rotkehlchen.tasks.cost_basis.ts_now', return_value=Timestamp(krak_ts + 300)):
        krak_id, kraken_id = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[krak_move, kraken_move],
        )
    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER))
    assert [issue.event_identifier for issue in issues] == [int(kraken_id)]

    # No history change is needed when the Krak window expires.
    with patch(
        'rotkehlchen.tasks.cost_basis.ts_now',
        return_value=Timestamp(krak_ts + KRAK_TRANSFER_MATCH_WINDOW),
    ):
        assert process_cost_basis(database, database.msg_aggregator) is True
    issues_after = manager.list_issues(
        DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER),
    )
    assert {issue.event_identifier for issue in issues_after} == {int(krak_id), int(kraken_id)}

    # 2) Legacy pre-2018 movement gets LEGACY_EXCHANGE_MATCH_WINDOW (100h) instead of 60s.
    legacy_ts = Timestamp(1_500_000_000)  # 2017-07-14
    with database.user_write() as write_cursor:
        legacy_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_asset_movement(
                'legacy-2017-wd',
                timestamp=TimestampMS(legacy_ts * 1000),
            ),
        )
    assert legacy_id is not None
    with patch(
        'rotkehlchen.tasks.cost_basis.ts_now',
        return_value=Timestamp(legacy_ts + LEGACY_EXCHANGE_MATCH_WINDOW - 10),
    ):
        assert process_cost_basis(database, database.msg_aggregator) is True
    assert legacy_id not in {
        issue.event_identifier
        for issue in manager.list_issues(
            DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER, state=IssueState.OPEN),
        )
    }


@pytest.mark.usefixtures('queried_prices')
def test_swap_with_earliest_leg_before_from_ts_auto_resolves_on_incremental_pass(
        database: DBHandler,
) -> None:
    """Multi-timestamp swaps whose earliest leg precedes `from_ts` must still roll back `from_ts`,
    materialize both legs, and auto-resolve their `INCOMPLETE_SWAP` issue (whose `ts_start` is the
    earliest leg)."""
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)

    # Case A: Swap with ETH spend at t=2 and ignored DAI receive at t=4, plus filler at t=3
    # so a checkpoint exists between the two legs.
    swap_a_group = 'multi-ts-swap-a'
    _buy, spend_a, _filler, recv_a = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            _event(at=1, amount='5', event_type=HistoryEventType.RECEIVE),
            HistoryEvent(
                group_identifier=swap_a_group,
                sequence_index=0,
                timestamp=_ts_ms(2),
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal(1),
            ),
            _event(at=3, amount='0.5', event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2),  # noqa: E501
            HistoryEvent(
                group_identifier=swap_a_group,
                sequence_index=1,
                timestamp=_ts_ms(4),
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                amount=FVal(3000),
            ),
        ],
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        with database.user_write() as write_cursor:
            mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(1))
        assert process_cost_basis(database, database.msg_aggregator) is True

    manager = DataIssuesManager(database)
    issues_a = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues_a) == 1
    assert issues_a[0].ts_start == _ts_ms(2)
    assert issues_a[0].ts_end == _ts_ms(4)

    # Edit only the later leg (t=4) from ignored DAI -> active USDC.
    # edit_history_event sets STALE_COST_BASIS_FROM_TS = _ts_ms(4) (> ts_start = _ts_ms(2)).
    events_db = DBHistoryEvents(database)
    with database.conn.read_ctx() as cursor:
        recv_a_ev = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(identifiers=[int(recv_a)]),
        )[0]
    recv_a_ev.asset = A_USDC
    with database.user_write() as write_cursor:
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=recv_a_ev,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(2))
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert manager.get_issue(issues_a[0].id).state == IssueState.RESOLVED
    assert {int(spend_a), int(recv_a)}.issubset({row[0] for row in _rows(database, 'event_identifier')})  # noqa: E501

    # Case B: Unpaired ETH spend at t=5 (ts_start=ts_end=t=5), later fixed by adding its
    # receive leg in the same group at t=7 (which marks stale at t=7 > t=5).
    swap_b_group = 'multi-ts-swap-b'
    with database.user_write() as write_cursor:
        spend_b_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier=swap_b_group,
                sequence_index=0,
                timestamp=_ts_ms(5),
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal(1),
            ),
        )
    assert spend_b_id is not None
    assert process_cost_basis(database, database.msg_aggregator) is True
    open_b = manager.list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP, state=IssueState.OPEN),
    )
    assert [issue.event_identifier for issue in open_b] == [spend_b_id]
    assert open_b[0].ts_start == _ts_ms(5)

    with database.user_write() as write_cursor:
        recv_b_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier=swap_b_group,
                sequence_index=1,
                timestamp=_ts_ms(7),
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDC,
                amount=FVal(5000),
            ),
        )
    assert recv_b_id is not None
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(5))
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert manager.get_issue(open_b[0].id).state == IssueState.RESOLVED
    assert manager.list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP, state=IssueState.OPEN),
    ) == []


@pytest.mark.usefixtures('queried_prices')
def test_process_cost_basis_filters_standalone_ignored_assets_in_sql(
        database: DBHandler,
) -> None:
    """Standalone ignored-asset events must be filtered out in SQL rather than loaded into Python,
    while ignored swap legs sharing a group with an active event are still fetched so
    `INCOMPLETE_SWAP` detection stays intact."""
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)

    swap_tx = make_evm_tx_hash()
    loaded_ids: list[int] = []
    original_get_internal = DBHistoryEvents.get_history_events_internal

    def spy_get_internal(
            self: DBHistoryEvents,
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery,
            **kwargs: Any,
    ) -> list[HistoryBaseEntry]:
        result = original_get_internal(self, cursor=cursor, filter_query=filter_query, **kwargs)
        loaded_ids.extend(ev.identifier for ev in result if ev.identifier is not None)
        return result

    with patch.object(DBHistoryEvents, 'get_history_events_internal', spy_get_internal):
        eth_buy, spam_1, spam_2, swap_eth, swap_dai = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='2', event_type=HistoryEventType.RECEIVE),
                _event(at=2, amount='100', asset=A_DAI, event_type=HistoryEventType.RECEIVE),
                _event(at=3, amount='200', asset=A_DAI, event_type=HistoryEventType.RECEIVE),
                _event(
                    at=4,
                    amount='1',
                    asset=A_ETH,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.SPEND,
                    tx_ref=swap_tx,
                    sequence_index=0,
                ),
                _event(
                    at=4,
                    amount='4000',
                    asset=A_DAI,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    tx_ref=swap_tx,
                    sequence_index=1,
                ),
            ],
        )

    assert int(spam_1) not in loaded_ids
    assert int(spam_2) not in loaded_ids
    assert {int(eth_buy), int(swap_eth), int(swap_dai)}.issubset(loaded_ids)

    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert len(issues) == 1
    assert issues[0].event_identifier == int(swap_eth)
    assert issues[0].payload['missing_or_excluded_reason'] == 'ignored_asset'
    assert issues[0].payload['excluded_assets'] == [A_DAI.identifier]


_GROUP_COUNTER = itertools.count(1)


def _init_cost_basis_db(
        database: DBHandler,
        method: CostBasisMethod = CostBasisMethod.FIFO,
        *,
        swap_rule: bool = False,
        **settings: Any,
) -> DBHistoryEvents:
    """Configure spend (and optional swap) rules and cost-basis settings for a test."""
    _add_rule(database, HistoryEventType.SPEND)
    if swap_rule:
        _add_rule(
            database=database,
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            accounting_treatment=TxAccountingTreatment.SWAP,
        )
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor,
            ModifiableDBSettings(cost_basis_method=method, **settings),
        )
    return DBHistoryEvents(database)


def _add_exchange_event(
        write_cursor: DBCursor,
        dbevents: DBHistoryEvents,
        *,
        event_type: HistoryEventType,
        at: int | None = None,
        timestamp_ms: TimestampMS | None = None,
        amount: str = '1',
        asset: Asset = A_ETH,
        location: LocationIdentifier = LOCATION_KRAKEN,
        location_label: str | None = 'kraken',
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        group_identifier: str | None = None,
        sequence_index: int = 0,
) -> int:
    """Add a generic exchange HistoryEvent and return its non-null identifier."""
    ts_value = timestamp_ms if timestamp_ms is not None else _ts_ms(0 if at is None else at)
    event = HistoryEvent(
        group_identifier=(
            f'{location_label}-{next(_GROUP_COUNTER)}'
            if group_identifier is None else group_identifier
        ),
        sequence_index=sequence_index,
        timestamp=ts_value,
        location=location,
        location_label=location_label,
        event_type=event_type,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
    )
    identifier = dbevents.add_history_event(write_cursor=write_cursor, event=event)
    assert identifier is not None
    return identifier


def _add_asset_movement(
        write_cursor: DBCursor,
        dbevents: DBHistoryEvents,
        *,
        event_subtype: Literal[
            HistoryEventSubType.RECEIVE,
            HistoryEventSubType.SPEND,
            HistoryEventSubType.FEE,
        ],
        at: int | None = None,
        timestamp_ms: TimestampMS | None = None,
        amount: str = '1',
        asset: Asset = A_ETH,
        location: LocationIdentifier = LOCATION_KRAKEN,
        location_label: str = 'kraken',
        group_identifier: str | None = None,
) -> AssetMovement:
    """Add an AssetMovement, populate its identifier, and return it."""
    ts_value = timestamp_ms if timestamp_ms is not None else _ts_ms(0 if at is None else at)
    movement = AssetMovement(
        timestamp=ts_value,
        location=location,
        location_label=location_label,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
        group_identifier=(
            f'{location_label}-am-{next(_GROUP_COUNTER)}'
            if group_identifier is None else group_identifier
        ),
    )
    movement.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=movement)
    assert movement.identifier is not None
    return movement


def _add_evm_event(
        write_cursor: DBCursor,
        dbevents: DBHistoryEvents,
        *,
        event_type: HistoryEventType,
        at: int | None = None,
        timestamp_ms: TimestampMS | None = None,
        amount: str = '1',
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        location_label: ChecksumEvmAddress = TEST_ADDR1,
        asset: Asset = A_ETH,
        tx_ref: EVMTxHash | None = None,
        sequence_index: int = 0,
        address: ChecksumEvmAddress | None = None,
) -> EvmEvent:
    """Add an EvmEvent, populate its identifier, and return it."""
    event = _event(
        at=0 if at is None else at,
        amount=amount,
        event_type=event_type,
        event_subtype=event_subtype,
        location_label=location_label,
        asset=asset,
        tx_ref=tx_ref,
        sequence_index=sequence_index,
        address=address,
    )
    if timestamp_ms is not None:
        event.timestamp = timestamp_ms
    event.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=event)
    assert event.identifier is not None
    return event


def _link_match(write_cursor: DBCursor, left_id: int, right_id: int) -> None:
    """Insert a raw ASSET_MOVEMENT_MATCH link between two event identifiers."""
    write_cursor.execute(
        'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
        'VALUES (?, ?, ?)',
        (left_id, right_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
    )


def _unlink_via_rest(database: DBHandler, identifier: int) -> None:
    """Unlink a matched asset movement through the real RestAPI handler."""
    fake_rest = MagicMock()
    fake_rest.rotkehlchen.data.db = database
    with patch('rotkehlchen.api.rest.api_response') as mock_api_response:
        RestAPI.unlink_matched_asset_movements(fake_rest, identifier=identifier)
    mock_api_response.assert_called_once()
    assert mock_api_response.call_args.args[0].result is True


def _assert_no_transit_buckets(database: DBHandler, *, terminal_only: bool = False) -> None:
    """Assert no checkpoint (or only the terminal one) retains an orphaned transit bucket."""
    query = (
        'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1'
        if terminal_only else
        'SELECT state FROM cost_basis_checkpoints'
    )
    with database.conn.read_ctx() as cursor:
        rows = cursor.execute(query).fetchall()
    assert len(rows) != 0
    for (state_json,) in rows:
        state = json.loads(state_json)
        assert all(bucket[0] != 'asset_movement_match' for bucket, _ in state['buckets'])
        assert all(bucket[0] != 'asset_movement_match' for bucket in state['blocked_buckets'])


def _rows_by_id(database: DBHandler, columns: str) -> dict[int, tuple[Any, ...]]:
    """Query `event_cost_basis` keyed by `event_identifier` using explicit column names."""
    return {
        row[0]: row[1:]
        for row in _rows(database, f'event_identifier, {columns}')
    }


def _full_rebuild_rows(database: DBHandler) -> list[tuple[Any, ...]]:
    """The rows a pass computes from scratch, to compare an incremental pass against."""
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM event_cost_basis')
        write_cursor.execute('DELETE FROM cost_basis_checkpoints')
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=0, include_balances=False)
    assert process_cost_basis(database, database.msg_aggregator) is True
    return _rows(database)


@pytest.mark.parametrize(
    ('scenario', 'method', 'checkpoint_interval'),
    [
        ('forward_wallet', CostBasisMethod.FIFO, 1),
        ('forward_wallet', CostBasisMethod.LIFO, 1),
        ('forward_wallet', CostBasisMethod.HIFO, 1),
        ('forward_wallet', CostBasisMethod.ACB, 1),
        ('reverse_deposit_no_checkpoint', CostBasisMethod.FIFO, 10_000),
        ('forward_exchange_to_exchange', CostBasisMethod.FIFO, 10_000),
    ],
)
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_asset_movement_retroactive_match_and_incremental_replay(
        database: DBHandler,
        scenario: str,
        method: CostBasisMethod,
        checkpoint_interval: int,
) -> None:
    """Retroactively matching already-materialized movements marks cost basis stale immediately,
    steps back across checkpoints or reverse timestamps, and replays incrementally."""
    dbevents = _init_cost_basis_db(database, method=method)
    with database.user_write() as write_cursor:
        if scenario == 'forward_wallet':
            buy_id: int | None = _add_exchange_event(
                write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE, amount='2',
            )
            movement = _add_asset_movement(
                write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            )
            counterpart: HistoryBaseEntry = _add_evm_event(
                write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            )
            sell_id = _add_evm_event(
                write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
            ).identifier
            is_deposit = False
            expected_stale_ts = _ts_ms(2)
        elif scenario == 'reverse_deposit_no_checkpoint':
            buy_id = _add_evm_event(
                write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            ).identifier
            # Exchange deposit (t=2) precedes wallet send (t=3) due to clock skew
            movement = _add_asset_movement(
                write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.RECEIVE,
            )
            counterpart = _add_evm_event(
                write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND,
            )
            sell_id = _add_exchange_event(
                write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
            )
            is_deposit = True
            expected_stale_ts = _ts_ms(2)
        else:  # forward_exchange_to_exchange
            buy_id = _add_exchange_event(
                write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            )
            movement = _add_asset_movement(
                write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            )
            counterpart = _add_asset_movement(
                write_cursor,
                dbevents,
                at=3,
                event_subtype=HistoryEventSubType.RECEIVE,
                location=LOCATION_COINBASE,
                location_label='coinbase',
            )
            sell_id = _add_exchange_event(
                write_cursor,
                dbevents,
                at=4,
                event_type=HistoryEventType.SPEND,
                location=LOCATION_COINBASE,
                location_label='coinbase',
            )
            is_deposit = False
            expected_stale_ts = _ts_ms(2)

    assert buy_id is not None and sell_id is not None
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True

    if scenario == 'forward_exchange_to_exchange':
        assert _spend_row(database, str(sell_id)) == (
            [(str(counterpart.identifier), FVal(1))], FVal(2000), FVal(2000), FVal(0),
        )

    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=movement,
        fee_event=None,
        matched_event=counterpart,
        is_deposit=is_deposit,
    )
    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == expected_stale_ts

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True

    expected_rows = _rows(database)
    assert _spend_row(database, str(sell_id)) == (
        [(str(buy_id), FVal(1))],
        FVal(3000),  # sold at 4000 with carried 1000 basis
        FVal(1000),
        FVal(0),
    )
    if scenario == 'reverse_deposit_no_checkpoint':
        rows = _rows_by_id(database, 'direction, lot_created_id, basis_per_unit, basis_source')
        assert movement.identifier is not None
        assert rows[movement.identifier] == ('receive', str(buy_id), '1000', 'transfer_in')
    elif scenario == 'forward_wallet':
        # Incremental replay at t=3 (transit in checkpoint) and t=4 must stay identical.
        for replay_from in (_ts_ms(3), _ts_ms(4)):
            with database.user_write() as write_cursor:
                mark_stale_from_ts(
                    write_cursor=write_cursor,
                    from_ts=replay_from,
                    include_balances=False,
                )
            assert process_cost_basis(database, database.msg_aggregator) is True
            assert _rows(database) == expected_rows
    assert expected_rows == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_asset_movement_match_reverse_timestamp_and_uncovered_remainder(
        database: DBHandler,
) -> None:
    """Matched pairs with IN timestamp < OUT timestamp and uncovered source remainders
    carry over available lots, zero-basis the remainder, and replay cleanly."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE, amount='0.4',
        )
        # Wallet receive (t=2) is earlier than exchange withdrawal (t=3)
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=3, event_subtype=HistoryEventSubType.SPEND,
        )
        wallet_spend = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    expected_rows = _rows(database)
    # 0.4 ETH carried at 1000 ($400 basis) + 0.6 ETH remainder at $0 -> sell @ 4000 = +3600
    assert _spend_row(database, str(wallet_spend.identifier)) == (
        [(str(buy_id), FVal('0.4')), (str(wallet_receive.identifier), FVal('0.6'))],
        FVal(3600),
        FVal(400),
        FVal(0),
    )

    with database.user_write() as write_cursor:
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(3), include_balances=False)
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == expected_rows


@pytest.mark.parametrize(
    'blocked_side',
    ['source', 'destination_before', 'destination_between', 'destination_reverse'],
)
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_asset_movement_match_blocked_bucket_falls_back_on_healthy_side(
        database: DBHandler,
        blocked_side: str,
) -> None:
    """A blocked endpoint skips only transit carryover: the blocked bucket stays frozen, the
    healthy side still applies normally (receive or spend), and no transit bucket leaks."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        kraken_buy2_id = _add_exchange_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE, sequence_index=1,
        )
        if blocked_side == 'source':
            _add_exchange_event(
                write_cursor, dbevents, at=1, event_type=HistoryEventType.SPEND, amount='-1',
            )
        elif blocked_side in ('destination_before', 'destination_reverse'):
            _add_evm_event(
                write_cursor, dbevents, at=1, amount='-1', event_type=HistoryEventType.SPEND,
            )

        wd_at = 4 if blocked_side == 'destination_reverse' else 2
        recv_at = 3 if blocked_side == 'destination_reverse' else 4
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=wd_at, event_subtype=HistoryEventSubType.SPEND,
        )
        if blocked_side == 'destination_between':
            _add_evm_event(
                write_cursor, dbevents, at=3, amount='-1', event_type=HistoryEventType.SPEND,
            )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=recv_at, event_type=HistoryEventType.RECEIVE,
        )
        wallet_spend = _add_evm_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
        )
        kraken_spend_id = _add_exchange_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True

    row_ids = {row[0] for row in _rows(database, 'event_identifier')}
    if blocked_side == 'source':
        assert withdrawal.identifier not in row_ids
        assert wallet_receive.identifier in row_ids
        assert _spend_row(database, str(wallet_spend.identifier)) == (
            [(str(wallet_receive.identifier), FVal(1))], FVal(1000), FVal(4000), FVal(0),
        )
    else:
        assert wallet_receive.identifier not in row_ids
        assert withdrawal.identifier in row_ids
        assert _spend_row(database, str(kraken_spend_id)) == (
            [(str(kraken_buy2_id), FVal(1))], FVal(2000), FVal(3000), FVal(0),
        )
    _assert_no_transit_buckets(database, terminal_only=True)


@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_one_to_many_repeating_ratio_has_no_dust_or_spurious_lot(
        database: DBHandler,
) -> None:
    """1-to-many unequal-total match with a repeating ratio (1 -> 3x0.3) drains transit cleanly
    with zero rounding dust and no spurious zero-basis remainder lot."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        assert withdrawal.identifier is not None
        receive_ids: list[int] = []
        for idx in range(3):
            recv = _add_evm_event(
                write_cursor,
                dbevents,
                at=3,
                amount='0.3',
                event_type=HistoryEventType.EXCHANGE_TRANSFER,
                event_subtype=HistoryEventSubType.RECEIVE,
                sequence_index=idx,
            )
            assert recv.identifier is not None
            receive_ids.append(recv.identifier)
            _link_match(write_cursor, withdrawal.identifier, recv.identifier)
        spend = _add_evm_event(
            write_cursor, dbevents, at=4, amount='0.9', event_type=HistoryEventType.SPEND,
        )

    assert process_cost_basis(database, database.msg_aggregator) is True

    rows = _rows_by_id(database, 'lot_created_id, basis_source')
    for recv_id in receive_ids:
        assert rows[recv_id] == (str(buy_id), 'transfer_in')

    # Spending 0.9 ETH consumes total carried basis of 1000 -> 0.9 * 4000 - 1000 = 2600
    consumed, pnl, removed, remaining = _spend_row(database, str(spend.identifier))
    assert all(lot_id == str(buy_id) for lot_id, _ in consumed)
    assert pnl.is_close(FVal('2600'))
    assert removed.is_close(FVal('1000'))
    assert remaining == FVal('0')
    _assert_no_transit_buckets(database, terminal_only=True)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('wallet_based', [False, True])
def test_matched_receipts_in_block_order_restore_checkpoint(
        database: DBHandler,
        wallet_based: bool,
) -> None:
    """The last receipt in block order must drain transit even when its hash sorts first."""
    history = _init_cost_basis_db(database, wallet_based_cost_tracking=wallet_based)
    txs = [replace(
        make_ethereum_transaction(tx_hash=prefix * 32, timestamp=_ts(3)),
        block_number=block, chain_id=ChainID.ARBITRUM_ONE,
    ) for prefix, block in ((b'Z', 10), (b'A', 11))]
    with database.user_write() as cursor:
        _add_exchange_event(cursor, history, at=1, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            cursor, history, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        assert withdrawal.identifier is not None
        DBEvmTx(database).add_transactions(cursor, txs, relevant_address=TEST_ADDR1)
        for tx in txs:
            receipt_id = history.add_history_event(cursor, make_evm_event(
                _ts(3), HistoryEventType.EXCHANGE_TRANSFER, '0.5', HistoryEventSubType.RECEIVE,
                location=LOCATION_ARBITRUM_ONE, tx_ref=tx.tx_hash,
            ))
            assert receipt_id is not None
            _link_match(cursor, withdrawal.identifier, receipt_id)

    assert process_cost_basis(database, database.msg_aggregator)
    _assert_no_transit_buckets(database, terminal_only=True)
    with database.user_write() as cursor:
        sale_id = history.add_history_event(cursor, make_evm_event(
            _ts(4), HistoryEventType.SPEND, location=LOCATION_ARBITRUM_ONE,
        ))

    restored: list[TimestampMS] = []
    assert process_cost_basis(
        database, database.msg_aggregator, on_checkpoint_restored=restored.append,
    )
    assert restored == [_ts_ms(3) + 1]
    assert _spend_row(database, str(sale_id))[1:] == (FVal(3000), FVal(1000), ZERO)


@pytest.mark.parametrize('ignored_leg', ['out', 'in'])
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_asset_movement_match_skips_component_when_leg_action_is_ignored(
        database: DBHandler,
        ignored_leg: str,
) -> None:
    """Ignoring either leg's action via `ignored_actions` disables the match component so lots
    are neither stranded in transit nor fabricated at zero basis."""
    dbevents = _init_cost_basis_db(database, holding_period_enabled=True, taxfree_after_period=-1)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
        )
        wallet_spend = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )
    ignored_group = (
        withdrawal.group_identifier if ignored_leg == 'out' else wallet_receive.group_identifier
    )
    with database.user_write() as write_cursor:
        database.add_to_ignored_action_ids(write_cursor=write_cursor, identifiers=[ignored_group])

    assert process_cost_basis(database, database.msg_aggregator) is True

    if ignored_leg == 'out':
        assert wallet_receive.identifier is not None and wallet_spend.identifier is not None
        detail = query_events_cost_basis(database, [wallet_spend.identifier])['entries']
        assert detail[str(wallet_spend.identifier)][0]['lots'][0]['holding_period'] == 'unclassified'  # noqa: E501
        rows = _rows_by_id(database, 'basis_per_unit, basis_source')
        assert rows[wallet_receive.identifier] == ('2000', 'price_oracle')
        assert _spend_row(database, str(wallet_spend.identifier)) == (
            [(str(wallet_receive.identifier), FVal(1))], FVal(2000), FVal(2000), FVal(0),
        )
    else:
        assert _spend_row(database, str(wallet_spend.identifier)) == (
            [], FVal(4000), FVal(0), FVal(0),
        )
    _assert_no_transit_buckets(database)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('wallet_based', [False, True])
def test_asset_movement_match_adding_or_removing_leg_invalidates_spanning_checkpoint(
        database: DBHandler,
        wallet_based: bool,
) -> None:
    """Adding or removing a second OUT leg on an existing many-to-1 match (without changing
    min(component)) changes the transit bucket key and steps back past spanning checkpoints."""
    dbevents = _init_cost_basis_db(database, wallet_based_cost_tracking=wallet_based)
    with database.user_write() as write_cursor:
        buy1 = _add_evm_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            location_label=TEST_ADDR1,
        )
        buy2 = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
            location_label=TEST_ADDR2,
        )
        out1 = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND,
            location_label=TEST_ADDR1,
        )
        out2 = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
            location_label=TEST_ADDR2,
        )
        exchange_deposit = _add_asset_movement(
            write_cursor, dbevents, at=6, amount='2', event_subtype=HistoryEventSubType.RECEIVE,
        )
        kraken_spend_id = _add_exchange_event(
            write_cursor, dbevents, at=7, amount='2', event_type=HistoryEventType.SPEND,
        )

    assert exchange_deposit.identifier is not None and out2.identifier is not None
    # Only out1 is matched. In global FIFO the standalone out2 spends buy1 before arrival.
    # Per-wallet tracking spends buy2 instead. Neither mode stretches 1 ETH into 2 ETH.
    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=exchange_deposit,
        fee_event=None,
        matched_event=out1,
        is_deposit=True,
        allow_adding_adjustments=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    single_match = (
        [(str(buy1.identifier if wallet_based else buy2.identifier), FVal(1))],
        FVal(2000) if wallet_based else ZERO,
        FVal(1000 if wallet_based else 3000),
        ZERO,
    )
    assert _spend_row(database, str(kraken_spend_id)) == single_match

    # Pass 2: add (exchange_deposit, out2) while marking only t=6 stale; min(component) is
    # unchanged, so only the full-membership transit key forces stepping back past t=6.
    with database.user_write() as write_cursor:
        _link_match(write_cursor, exchange_deposit.identifier, out2.identifier)
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(6), include_balances=False)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert _spend_row(database, str(kraken_spend_id)) == (
        [(str(buy1.identifier), FVal(1)), (str(buy2.identifier), FVal(1))],
        FVal(-1000),  # 2 * 1500 - (1000 + 3000)
        FVal(4000),
        FVal(0),
    )

    # Pass 3: unlink out2 while marking only t=6 stale; must not leak out2's lots from checkpoint.
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM history_event_links WHERE right_event_id = ? AND link_type = ?',
            (out2.identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
        )
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(6), include_balances=False)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert _spend_row(database, str(kraken_spend_id)) == single_match
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_asset_movement_match_reverse_one_to_many_blocked_sibling_falls_back_cleanly(
        database: DBHandler,
) -> None:
    """In a reverse-ordered 1-to-many match where a sibling IN bucket is already blocked,
    the healthy IN leg falls back to oracle receive, the blocked IN stays frozen, and the
    healthy future OUT still spends its withdrawn lots without leaking transit."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        buy2_id = _add_exchange_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE, sequence_index=1,
        )
        _add_evm_event(
            write_cursor, dbevents, at=1, amount='-1', event_type=HistoryEventType.SPEND,
            location_label=TEST_ADDR2,
        )
        in1 = _add_evm_event(
            write_cursor, dbevents, at=2, amount='0.5',
            event_type=HistoryEventType.EXCHANGE_TRANSFER,
            event_subtype=HistoryEventSubType.RECEIVE,
            location_label=TEST_ADDR1, sequence_index=0,
        )
        in2 = _add_evm_event(
            write_cursor, dbevents, at=2, amount='0.5',
            event_type=HistoryEventType.EXCHANGE_TRANSFER,
            event_subtype=HistoryEventSubType.RECEIVE,
            location_label=TEST_ADDR2, sequence_index=1,
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=3, event_subtype=HistoryEventSubType.SPEND,
        )
        assert withdrawal.identifier is not None
        assert in1.identifier is not None and in2.identifier is not None
        for recv_id in (in1.identifier, in2.identifier):
            _link_match(write_cursor, withdrawal.identifier, recv_id)
        kraken_spend_id = _add_exchange_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
        )

    assert process_cost_basis(database, database.msg_aggregator) is True

    rows = _rows_by_id(database, 'basis_per_unit, basis_source')
    assert rows[in1.identifier] == ('3000', 'price_oracle')
    assert in2.identifier not in rows
    assert withdrawal.identifier in rows
    assert _spend_row(database, str(kraken_spend_id)) == (
        [(str(buy2_id), FVal(1))], FVal(1000), FVal(3000), FVal(0),
    )
    _assert_no_transit_buckets(database, terminal_only=True)


@pytest.mark.parametrize(
    ('order', 'mutation', 'checkpoint_interval'),
    [
        ('forward', 'ignore', 10_000),
        ('reverse', 'ignore', 10_000),
        ('forward', 'delete', 10_000),
        ('reverse', 'delete', 10_000),
        ('forward', 'edit', 10_000),
        ('reverse', 'edit', 10_000),
        ('forward', 'unlink', 1),
        ('forward', 'unlink', 10_000),
        ('reverse', 'unlink', 10_000),
    ],
)
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_matched_leg_mutation_marks_earlier_leg_stale_and_rewrites(
        database: DBHandler,
        order: str,
        mutation: str,
        checkpoint_interval: int,
) -> None:
    """Mutating (ignore, delete, edit, unlink) a later matched leg immediately marks the
    earlier matched leg stale, rewrites rows identically to a full rebuild, and drops any
    orphaned transit buckets from checkpoints."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        wd_at, recv_at = (2, 4) if order == 'forward' else (4, 2)
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=wd_at, event_subtype=HistoryEventSubType.SPEND,
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=recv_at, event_type=HistoryEventType.RECEIVE,
        )
        wallet_spend = _add_evm_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
        )

    assert withdrawal.identifier is not None and wallet_receive.identifier is not None
    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True

    # While matched, wallet spend consumes the carried Kraken lot (5000 - 1000 = 4000)
    assert _spend_row(database, str(wallet_spend.identifier)) == (
        [(str(buy_id), FVal(1))], FVal(4000), FVal(1000), FVal(0),
    )

    earlier_leg = withdrawal if order == 'forward' else wallet_receive
    later_leg = wallet_receive if order == 'forward' else withdrawal
    assert earlier_leg.identifier is not None and later_leg.identifier is not None
    assert query_events_cost_basis(database, [earlier_leg.identifier])['stale'] == []

    if mutation == 'ignore':
        with database.user_write() as write_cursor:
            database.add_to_ignored_action_ids(
                write_cursor=write_cursor,
                identifiers=[later_leg.group_identifier],
            )
    elif mutation == 'delete':
        assert dbevents.delete_history_events_by_identifier(
            identifiers=[later_leg.identifier],
            force_delete=True,
        ) is None
    elif mutation == 'edit':
        later_leg.amount = FVal('0.8')
        with database.user_write() as write_cursor:
            dbevents.edit_history_event(
                write_cursor=write_cursor,
                event=later_leg,
                mapping_state=None,
            )
    else:  # unlink
        _unlink_via_rest(database, withdrawal.identifier)

    # Earlier matched leg is marked stale immediately before reprocessing
    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == _ts_ms(2)
    assert earlier_leg.identifier in query_events_cost_basis(
        database, [earlier_leg.identifier],
    )['stale']

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert query_events_cost_basis(database, [earlier_leg.identifier])['stale'] == []
    if mutation == 'unlink':
        oracle_basis = FVal(4000) if order == 'forward' else FVal(3000)
        assert _spend_row(database, str(wallet_spend.identifier)) == (
            [(str(wallet_receive.identifier), FVal(1))],
            FVal(5000) - oracle_basis,
            oracle_basis,
            FVal(0),
        )
    elif mutation in ('ignore', 'delete'):
        if order == 'forward':
            assert _spend_row(database, str(wallet_spend.identifier)) == (
                [], FVal(5000), FVal(0), FVal(0),
            )
        else:
            assert _spend_row(database, str(wallet_spend.identifier)) == (
                [(str(wallet_receive.identifier), FVal(1))], FVal(2000), FVal(3000), FVal(0),
            )
    elif order == 'forward':
        # 1 ETH @ 1000 carried onto 0.8 ETH -> 1250/ETH; spending 1 ETH uses 0.8 (basis 1000)
        assert _rows_by_id(database, 'basis_per_unit, basis_source')[
            wallet_receive.identifier
        ] == ('1250', 'transfer_in')
        assert _spend_row(database, str(wallet_spend.identifier)) == (
            [(str(buy_id), FVal('0.8'))], FVal(4000), FVal(1000), FVal(0),
        )
    else:
        # 0.8 ETH out (basis 800) -> 1 ETH in (not stretched): 0.8 ETH @ 1000 carried
        assert _spend_row(database, str(wallet_spend.identifier)) == (
            [(str(buy_id), FVal('0.8'))], FVal(4200), FVal(800), FVal(0),
        )

    _assert_no_transit_buckets(database)
    incremental_rows = _rows(database)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert incremental_rows == _full_rebuild_rows(database)


@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_reverse_timestamp_keeps_source_and_destination_order(
        database: DBHandler,
        checkpoint_interval: int,
) -> None:
    """When both source and destination have intervening activity between a reverse-timestamp
    receipt and withdrawal, source events keep their lots, destination events consume the
    lot actually transferred at the withdrawal, and mid-match replay stays identical."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        first_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        kraken_sell_id = _add_exchange_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND,
        )
        wallet_sell = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND,
        )
        second_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.SPEND,
        )
        later_wallet_sell = _add_evm_event(
            write_cursor, dbevents, at=6, event_type=HistoryEventType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert wallet_receive.identifier is not None
    assert _spend_row(database, str(kraken_sell_id)) == (
        [(str(first_buy_id), FVal(1))], FVal(1000), FVal(1000), FVal(0),
    )
    assert _rows_by_id(database, 'lot_created_id, basis_per_unit, basis_source')[
        wallet_receive.identifier
    ] == (str(second_buy_id), '4000', 'transfer_in')
    assert _spend_row(database, str(wallet_sell.identifier)) == (
        [(str(second_buy_id), FVal(1))], FVal(-2000), FVal(4000), FVal(0),
    )
    # Wallet inventory was already consumed at t=3, so no leftover ETH remains at t=6
    assert _spend_row(database, str(later_wallet_sell.identifier)) == (
        [], FVal(1200), FVal(0), FVal(0),
    )

    expected_rows = _rows(database)
    with database.user_write() as write_cursor:  # replay from between the two legs
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(3), include_balances=False)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == expected_rows


@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_amount_edit_resplits_across_checkpoint(
        database: DBHandler,
) -> None:
    """Editing the amount of one receipt of a 1-to-many match changes the share of every
    receipt, also of those before a checkpoint taken in between."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        assert withdrawal.identifier is not None
        receipts = []
        for at, location_label in ((3, TEST_ADDR1), (4, TEST_ADDR2)):
            receipt = _add_evm_event(
                write_cursor, dbevents, at=at, amount='0.5',
                event_type=HistoryEventType.RECEIVE, location_label=location_label,
            )
            assert receipt.identifier is not None
            _link_match(write_cursor, withdrawal.identifier, receipt.identifier)
            receipts.append(receipt)

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp = ?',
                (_ts_ms(4),),
            ).fetchone() is not None

        receipts[1].amount = FVal('1')
        with database.user_write() as write_cursor:
            dbevents.edit_history_event(
                write_cursor=write_cursor,
                event=receipts[1],
                mapping_state=None,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True

    incremental_rows = _rows(database)
    # 1000 basis split 0.5 : 1.0 -> receipt0 gets 1000/3 basis across 0.5 ETH = 1000/1.5 per unit
    assert receipts[0].identifier is not None and receipts[1].identifier is not None
    rows = _rows_by_id(database, 'basis_per_unit, basis_source')
    assert rows[receipts[0].identifier][1] == 'transfer_in'
    assert FVal(rows[receipts[0].identifier][0]).is_close(FVal(1000) / FVal('1.5'))
    assert rows[receipts[1].identifier][1] == 'transfer_in'
    assert FVal(rows[receipts[1].identifier][0]).is_close(FVal(1000) / FVal('1.5'))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert incremental_rows == _full_rebuild_rows(database)


@pytest.mark.parametrize(
    'case',
    [
        'same_group_approve_between_legs',
        'same_group_airdrop_between_legs',
        'same_group_approve_before_fee',
        'same_group_approve_before_ignored_fee',
        'cross_group_between_legs',
        'cross_group_between_legs_and_fee',
    ],
)
@pytest.mark.usefixtures('queried_prices')
def test_swap_pairing_and_fees_across_ignored_events(
        database: DBHandler,
        case: str,
) -> None:
    """Unrelated ignored-asset events sorting between swap legs (same-group approvals/airdrops or
    cross-group events) do not disrupt pairing or fee collection, while an ignored TRADE/FEE
    still skips the whole swap group."""
    if case.startswith('cross_group'):
        dbevents = _init_cost_basis_db(database, swap_rule=True, include_fees_in_cost_basis=True)
        with database.user_write() as write_cursor:
            database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DAI)
            _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
            swap_spend_id = _add_exchange_event(
                write_cursor, dbevents, at=2, event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND, group_identifier='swap-g',
                sequence_index=0,
            )
            # Ignored DAI event from another group sorts between spend (t=2) and receive (t=4)
            _add_evm_event(
                write_cursor, dbevents, at=3, amount='10',
                event_type=HistoryEventType.RECEIVE, asset=A_DAI,
            )
            _add_exchange_event(
                write_cursor, dbevents, at=4, amount='2500', asset=A_USD,
                event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.RECEIVE,
                group_identifier='swap-g', sequence_index=1,
            )
            if case == 'cross_group_between_legs_and_fee':
                _add_evm_event(
                    write_cursor, dbevents, at=5, amount='20',
                    event_type=HistoryEventType.RECEIVE, asset=A_DAI,
                )
                _add_exchange_event(
                    write_cursor, dbevents, at=6, amount='150', asset=A_USD,
                    event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.FEE,
                    group_identifier='swap-g', sequence_index=2,
                )
        assert process_cost_basis(database, database.msg_aggregator) is True
        expected_pnl = FVal(1350) if case == 'cross_group_between_legs_and_fee' else FVal(1500)
        assert _spend_row(database, str(swap_spend_id))[1] == expected_pnl
        return

    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_BTC)

    tx_ref = make_evm_tx_hash()
    if case == 'same_group_approve_between_legs':
        acquired, spent, _ignored, received = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
                _event(
                    at=7, amount='1', event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.SPEND, tx_ref=tx_ref, sequence_index=0,
                ),
                _event(
                    at=7, amount='5', event_type=HistoryEventType.INFORMATIONAL,
                    event_subtype=HistoryEventSubType.APPROVE, asset=A_BTC,
                    tx_ref=tx_ref, sequence_index=1,
                ),
                _event(
                    at=7, amount='2000', event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.RECEIVE, asset=A_DAI,
                    tx_ref=tx_ref, sequence_index=2,
                ),
            ],
        )
        assert _spend_row(database, spent) == (
            [(acquired, FVal(1))], FVal(500), FVal(1000), FVal(0),
        )
        assert _rows_by_id(database, 'direction, basis_per_unit, basis_source')[int(received)] == (
            'receive', '0.75', 'price_oracle',
        )
        return

    events: list[EvmEvent | HistoryEvent]
    if case == 'same_group_airdrop_between_legs':
        middle = _event(
            at=5, amount='5', event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.AIRDROP, asset=A_BTC,
            tx_ref=tx_ref, sequence_index=1,
        )
        events = [
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(
                at=5, amount='1', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND, tx_ref=tx_ref, sequence_index=0,
            ),
            middle,
            _event(
                at=5, amount='5000', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD,
                tx_ref=tx_ref, sequence_index=2,
            ),
            _event(
                at=5, amount='150', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE, asset=A_USD,
                tx_ref=tx_ref, sequence_index=3,
            ),
        ]
    else:
        fee_asset = A_BTC if case == 'same_group_approve_before_ignored_fee' else A_USD
        fee_amount = '0.1' if fee_asset == A_BTC else '150'
        events = [
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(
                at=5, amount='1', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND, tx_ref=tx_ref, sequence_index=0,
            ),
            _event(
                at=5, amount='5000', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD,
                tx_ref=tx_ref, sequence_index=1,
            ),
            _event(
                at=5, amount='5', event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.APPROVE, asset=A_BTC,
                tx_ref=tx_ref, sequence_index=2,
            ),
            _event(
                at=5, amount=fee_amount, event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE, asset=fee_asset,
                tx_ref=tx_ref, sequence_index=3,
            ),
        ]

    acquired, spent, *_rest = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_fees_in_cost_basis=True,
        events=events,
    )
    if case == 'same_group_approve_before_ignored_fee':
        row_ids = {row[0] for row in _rows(database, 'event_identifier')}
        assert int(spent) not in row_ids
        assert int(acquired) in row_ids
    else:
        assert _spend_row(database, spent) == (
            [(acquired, FVal(1))], FVal(3850), FVal(1000), FVal(0),
        )
        assert DataIssuesManager(database).list_issues(
            DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP, state=IssueState.OPEN),
        ) == []


def _check_cost_basis_on_login_or_restore(database: DBHandler, via_backup: bool) -> None:
    if not via_backup:
        database.invalidate_outdated_cost_basis()
        return

    with tempfile.NamedTemporaryFile(delete=False) as tempdbfile:
        exported_path = database.export_unencrypted(tempdbfile)
    try:
        backup_bytes = exported_path.read_bytes()
    finally:
        exported_path.unlink(missing_ok=True)
    database.import_unencrypted(backup_bytes)


@pytest.mark.parametrize('via_backup', [False, True], ids=['login', 'backup_restore'])
@pytest.mark.parametrize('protocol', [CPT_AAVE_V2, CPT_AAVE_V3])
@pytest.mark.parametrize('db_settings', [
    {'wallet_based_cost_tracking': False},
    {'wallet_based_cost_tracking': True},
])
def test_aave_v2_supply_upgrade_without_new_events(
        database: DBHandler,
        via_backup: bool,
        protocol: str,
) -> None:
    """Recalculate previously missed interest once, even with no stale history or checkpoint."""
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.return_value = Price(FVal(1))
        with patch.object(_CostBasisPass, '_withdrawal_interest', return_value=ZERO):
            _process(database=database, method=CostBasisMethod.FIFO, events=[
                _event(at=1, amount='100', asset=A_ETH, event_type=HistoryEventType.RECEIVE),
                _event(
                    at=2, amount='100', asset=A_ETH, counterparty=protocol,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                ),
                _event(
                    at=3, amount='120', asset=A_WETH, counterparty=protocol,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
                ),
            ])

        with database.conn.write_ctx() as cursor:
            database.set_static_cache(
                write_cursor=cursor,
                name=DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
                value=str(COST_BASIS_CALCULATION_VERSION),
            )
            cursor.execute(
                'DELETE FROM key_value_cache WHERE name=?',
                (DBCacheStatic.AAVE_V2_SUPPLY_MIGRATION_TS.value,),
            )
            # Reserve tracking was already checked before the principal split was stored.
            cursor.execute(
                "INSERT OR REPLACE INTO key_value_cache(name, value) "
                "VALUES('aave_v2_supply_migration_ts', '1')",
            )
            if via_backup:
                cursor.execute('DELETE FROM cost_basis_checkpoints')
            else:
                cursor.execute(
                    "UPDATE cost_basis_checkpoints "
                    "SET state=json_remove(state, '$.receipt_positions')",
                )
                assert cursor.rowcount == 1
            assert get_unprocessed_from_ts(cursor=cursor, database=database) is None

        previous_rows = _rows(database)
        assert query_pnl_report_summary(
            database, HistoryEventFilterQuery.make(),
        )['totals']['total_pnl'] == '0'
        _check_cost_basis_on_login_or_restore(database, via_backup)
        with database.conn.read_ctx() as cursor:
            assert database.get_static_cache(
                cursor, DBCacheStatic.AAVE_V2_SUPPLY_MIGRATION_TS,
            ) is not None

        if protocol == CPT_AAVE_V3:
            assert _rows(database) == previous_rows
            assert _process_counting_applied(database) == []
            return

        assert _rows(database) == []
        assert _checkpoint_timestamps(database) == []
        assert _process_counting_applied(database) == [_ts_ms(1), _ts_ms(2), _ts_ms(3)]
        assert query_pnl_report_summary(
            database, HistoryEventFilterQuery.make(),
        )['totals']['total_pnl'] == '20'
        rebuilt = _rows(database)
        database.invalidate_outdated_cost_basis()
        assert _rows(database) == rebuilt
        assert _process_counting_applied(database) == []


@pytest.mark.parametrize('via_backup', [False, True], ids=['direct', 'backup_restore'])
@pytest.mark.usefixtures('queried_prices')
def test_outdated_calculation_version_wipes_cost_basis(
        database: DBHandler,
        via_backup: bool,
) -> None:
    """Rows materialized by an older calculation version are wiped on login or backup restore
    and recomputed, while rows of the current version are kept on subsequent checks."""
    event_ids = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        events=_three_lots_and_a_spend(),
    )
    expected_rows = _rows(database)
    assert len(expected_rows) != 0

    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'UPDATE key_value_cache SET value = ? WHERE name = ?',
            (
                str(COST_BASIS_CALCULATION_VERSION - 1),
                DBCacheStatic.COST_BASIS_CALCULATION_VERSION.value,
            ),
        )

    _check_cost_basis_on_login_or_restore(database, via_backup)

    assert _rows(database) == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM cost_basis_checkpoints').fetchone()[0] == 0
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == 0
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
        ) == str(COST_BASIS_CALCULATION_VERSION)
    queried = query_events_cost_basis(database, [int(event_ids[-1])])
    assert queried['entries'] == {}
    assert queried['stale'] == [int(event_ids[-1])]

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == expected_rows

    # Current version recorded -> subsequent invalidation check preserves materialized rows.
    database.invalidate_outdated_cost_basis()
    assert _rows(database) == expected_rows


@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_bucket_edit_rewinds_across_checkpoint(
        database: DBHandler,
) -> None:
    """Editing the address of one receipt in a 1-to-many match to an already-blocked wallet
    changes the match signature and rewinds past an intervening checkpoint so the earlier
    receipt is recomputed with standalone basis just like a full rebuild."""
    blocked_addr = string_to_evm_address('0x0000000000000000000000000000000000000003')
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        _add_evm_event(
            write_cursor, dbevents, at=1, amount='-1',
            event_type=HistoryEventType.SPEND, location_label=blocked_addr,
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        receipt1 = _add_evm_event(
            write_cursor, dbevents, at=3, amount='0.5',
            event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR1,
        )
        receipt2 = _add_evm_event(
            write_cursor, dbevents, at=4, amount='0.5',
            event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2,
        )
        assert withdrawal.identifier is not None
        assert receipt1.identifier is not None and receipt2.identifier is not None
        for receipt in (receipt1, receipt2):
            assert receipt.identifier is not None
            _link_match(write_cursor, withdrawal.identifier, receipt.identifier)
        addr1_sell = _add_evm_event(
            write_cursor, dbevents, at=5, amount='0.5',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1,
        )

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp = ?',
                (_ts_ms(4),),
            ).fetchone() is not None
        assert _spend_row(database, str(addr1_sell.identifier))[1] == FVal(2000)

        receipt2.location_label = blocked_addr
        with database.user_write() as write_cursor:
            dbevents.edit_history_event(
                write_cursor=write_cursor,
                event=receipt2,
                mapping_state=None,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert _spend_row(database, str(addr1_sell.identifier))[1] == FVal(1500)
    incremental_rows = _rows(database)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert incremental_rows == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
def test_reverse_match_batch_flush_caps_progress_at_deferred_receipt(
        database: DBHandler,
) -> None:
    """A row-count batch flush while a reverse-timestamp receipt still waits for its withdrawal
    must cap persisted progress at the receipt's timestamp so API queries report it as stale."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        _add_exchange_event(write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND)
        _add_exchange_event(write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.SPEND,
        )

    assert wallet_receive.identifier is not None
    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )

    flushes = 0

    def cancel_during_wait() -> None:
        nonlocal flushes
        flushes += 1
        if flushes == 2:
            raise TaskCancelledError

    with (
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 1),
        patch('rotkehlchen.tasks.cost_basis.checkpoint', cancel_during_wait),
        pytest.raises(TaskCancelledError),
    ):
        process_cost_basis(database, database.msg_aggregator)

    with database.conn.read_ctx() as cursor:
        unprocessed = get_unprocessed_from_ts(cursor=cursor, database=database)
        assert unprocessed is not None and unprocessed <= wallet_receive.timestamp

    result = query_events_cost_basis(database, [wallet_receive.identifier])
    assert wallet_receive.identifier in result['stale']

    assert process_cost_basis(database, database.msg_aggregator) is True
    resumed = query_events_cost_basis(database, [wallet_receive.identifier])
    assert resumed['stale'] == []
    assert resumed['entries'][str(wallet_receive.identifier)][0]['basis_source'] == 'transfer_in'


@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
@pytest.mark.usefixtures('queried_prices')
def test_reverse_match_intersecting_deferrals_keep_chronological_order(
        database: DBHandler,
        checkpoint_interval: int,
) -> None:
    """Resolving the first of two intersecting reverse-timestamp matches must not re-defer an
    earlier ETH receive behind a later ETH->DAI swap that still waits on the second match."""
    dbevents = _init_cost_basis_db(database, swap_rule=True, include_crypto2crypto=True)
    with database.user_write() as write_cursor:
        kraken_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        coinbase_dai_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, amount='100', asset=A_DAI,
            location=LOCATION_COINBASE, location_label='coinbase',
            event_type=HistoryEventType.RECEIVE,
        )
        eth_receive = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        dai_receive = _add_evm_event(
            write_cursor, dbevents, at=3, amount='100',
            event_type=HistoryEventType.RECEIVE, asset=A_DAI,
        )
        plain_recv = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
        )
        swap_tx = make_evm_tx_hash()
        swap_out = _add_evm_event(
            write_cursor, dbevents, at=5, amount='2', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, tx_ref=swap_tx, sequence_index=0,
        )
        swap_in = _add_evm_event(
            write_cursor, dbevents, at=5, amount='10000', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE, asset=A_DAI, tx_ref=swap_tx,
            sequence_index=1,
        )
        kraken_wd = _add_asset_movement(
            write_cursor, dbevents, at=6, event_subtype=HistoryEventSubType.SPEND,
        )
        later_eth_spend = _add_evm_event(
            write_cursor, dbevents, at=7, event_type=HistoryEventType.SPEND,
        )
        coinbase_wd = _add_asset_movement(
            write_cursor, dbevents, at=8, amount='100', asset=A_DAI,
            location=LOCATION_COINBASE, location_label='coinbase',
            event_subtype=HistoryEventSubType.SPEND,
        )
        later_dai_spend = _add_evm_event(
            write_cursor, dbevents, at=8, amount='150',
            event_type=HistoryEventType.SPEND, asset=A_DAI, sequence_index=1,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=eth_receive, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=coinbase_wd, fee_event=None,
        matched_event=dai_receive, is_deposit=False,
    )

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert _spend_row(database, str(swap_out.identifier)) == (
        [(str(kraken_buy_id), FVal(1)), (str(plain_recv.identifier), FVal(1))],
        FVal(5000), FVal(5000), FVal(0),
    )
    assert _spend_row(database, str(later_eth_spend.identifier)) == (
        [], FVal(1500), FVal(0), FVal(0),
    )
    assert _spend_row(database, str(later_dai_spend.identifier)) == (
        [(str(coinbase_dai_buy_id), FVal(100)), (str(swap_in.identifier), FVal(50))],
        FVal(0), FVal(150), FVal(9950),
    )

    expected_rows = _rows(database)
    with database.user_write() as write_cursor:
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(4), include_balances=False)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == expected_rows
    assert expected_rows == _full_rebuild_rows(database)


@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_reverse_match_nested_chained_resumes_preserve_tail_order(
        database: DBHandler,
        checkpoint_interval: int,
) -> None:
    """When replaying deferred events for M1 applies the OUT leg of a second reverse match M2,
    the nested resume of M2 completes cleanly without dropping or reordering later events."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        kraken_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        addr1_receive = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        coinbase_deposit = _add_asset_movement(
            write_cursor, dbevents, at=3, location=LOCATION_COINBASE, location_label='coinbase',
            event_subtype=HistoryEventSubType.RECEIVE,
        )
        coinbase_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=4, location=LOCATION_COINBASE, location_label='coinbase',
            event_type=HistoryEventType.RECEIVE,
        )
        addr1_out_m2 = _add_evm_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
        )
        addr1_later_recv = _add_evm_event(
            write_cursor, dbevents, at=6, event_type=HistoryEventType.RECEIVE,
        )
        coinbase_sell_id = _add_exchange_event(
            write_cursor, dbevents, at=6, amount='1.5', location=LOCATION_COINBASE,
            location_label='coinbase', event_type=HistoryEventType.SPEND, sequence_index=1,
        )
        kraken_wd = _add_asset_movement(
            write_cursor, dbevents, at=7, event_subtype=HistoryEventSubType.SPEND,
        )
        addr1_sell = _add_evm_event(
            write_cursor, dbevents, at=8, event_type=HistoryEventType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=addr1_receive, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=coinbase_deposit, fee_event=None,
        matched_event=addr1_out_m2, is_deposit=True,
    )

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert _spend_row(database, str(coinbase_sell_id)) == (
        [(str(kraken_buy_id), FVal(1)), (str(coinbase_buy_id), FVal('0.5'))],
        FVal(-1200), FVal(3000), FVal(2000),
    )
    assert _spend_row(database, str(addr1_sell.identifier)) == (
        [(str(addr1_later_recv.identifier), FVal(1))], FVal(500), FVal(1200), FVal(0),
    )

    expected_rows = _rows(database)
    with database.user_write() as write_cursor:
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(4), include_balances=False)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval):
        assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == expected_rows
    assert expected_rows == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_reverse_match_nested_one_to_many_completes_earlier_in_before_later_in(
        database: DBHandler,
) -> None:
    """When a deferred OUT leg unlocks a 1-to-many reverse match whose second IN leg is also
    in the same deferred list, the waiting earlier IN leg pulls from transit before the later
    IN leg runs and drops the transit bucket."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        kraken_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        addr1_receive = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        m2_in1 = _add_evm_event(
            write_cursor, dbevents, at=3, amount='0.5',
            event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2,
        )
        m2_out = _add_evm_event(
            write_cursor, dbevents, at=4, amount='1', event_type=HistoryEventType.SPEND,
        )
        m2_in2 = _add_evm_event(
            write_cursor, dbevents, at=5, amount='0.5', event_type=HistoryEventType.RECEIVE,
        )
        assert m2_out.identifier is not None
        assert m2_in1.identifier is not None and m2_in2.identifier is not None
        for in_id in (m2_in1.identifier, m2_in2.identifier):
            _link_match(write_cursor, m2_out.identifier, in_id)
        kraken_wd = _add_asset_movement(
            write_cursor, dbevents, at=6, event_subtype=HistoryEventSubType.SPEND,
        )
        addr2_sell = _add_evm_event(
            write_cursor, dbevents, at=7, amount='0.5',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
        )
        addr1_sell = _add_evm_event(
            write_cursor, dbevents, at=7, amount='0.5', event_type=HistoryEventType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=addr1_receive, is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True

    for sell in (addr2_sell, addr1_sell):
        assert _spend_row(database, str(sell.identifier)) == (
            [(str(kraken_buy_id), FVal('0.5'))], FVal(250), FVal(500), FVal(0),
        )
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.parametrize('action', ['unlink', 'purge'])
@pytest.mark.usefixtures('queried_prices')
def test_one_to_many_reverse_match_unlink_or_purge_marks_earlier_receipt_stale(
        database: DBHandler,
        action: str,
) -> None:
    """Unlinking or purging the later receipt in a 1-to-2 reverse-timestamp match marks cost basis
    stale from the earlier sibling immediately, restores sibling backup/state on unlink, and
    recomputes exact standalone basis."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        receipt1 = _add_evm_event(
            write_cursor, dbevents, at=2, amount='0.5',
            event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR1,
        )
        receipt2 = _add_evm_event(
            write_cursor, dbevents, at=3, amount='0.5',
            event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2,
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=4, event_subtype=HistoryEventSubType.SPEND,
        )
        addr1_sell = _add_evm_event(
            write_cursor, dbevents, at=5, amount='0.5',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1,
        )

    assert receipt1.identifier is not None and receipt2.identifier is not None
    for receipt in (receipt1, receipt2):
        update_asset_movement_matched_event(
            events_db=dbevents, asset_movement=withdrawal, fee_event=None,
            matched_event=receipt, is_deposit=False,
        )

    assert process_cost_basis(database, database.msg_aggregator) is True
    before = query_events_cost_basis(database, [receipt1.identifier])
    assert before['stale'] == []
    assert before['entries'][str(receipt1.identifier)][0]['basis_source'] == 'transfer_in'
    assert _spend_row(database, str(addr1_sell.identifier))[1] == FVal(2000)

    if action == 'unlink':
        # Both receipts are EXCHANGE_TRANSFER with MATCHED mapping state prior to unlink
        with database.conn.read_ctx() as cursor:
            states = {
                row[0]: row[1]
                for row in cursor.execute(
                    'SELECT identifier, type FROM history_events WHERE identifier IN (?, ?)',
                    (receipt1.identifier, receipt2.identifier),
                )
            }
            assert states[receipt1.identifier] == HistoryEventType.EXCHANGE_TRANSFER.serialize()
            matched_rows = cursor.execute(
                'SELECT parent_identifier FROM history_events_mappings '
                'WHERE parent_identifier IN (?, ?) AND name = ? AND value = ?',
                (
                    receipt1.identifier,
                    receipt2.identifier,
                    HISTORY_MAPPING_KEY_STATE,
                    HistoryMappingState.MATCHED.serialize_for_db(),
                ),
            ).fetchall()
            assert {row[0] for row in matched_rows} == {receipt1.identifier, receipt2.identifier}

        _unlink_via_rest(database, receipt2.identifier)

        # Unlinking by right-side ID restores BOTH sibling right-side legs and clears MATCHED state
        with database.conn.read_ctx() as cursor:
            restored_types = {
                row[0]: row[1]
                for row in cursor.execute(
                    'SELECT identifier, type FROM history_events WHERE identifier IN (?, ?)',
                    (receipt1.identifier, receipt2.identifier),
                )
            }
            assert restored_types == {
                receipt1.identifier: HistoryEventType.RECEIVE.serialize(),
                receipt2.identifier: HistoryEventType.RECEIVE.serialize(),
            }
            remaining_matched = cursor.execute(
                'SELECT parent_identifier FROM history_events_mappings '
                'WHERE parent_identifier IN (?, ?) AND name = ? AND value = ?',
                (
                    receipt1.identifier,
                    receipt2.identifier,
                    HISTORY_MAPPING_KEY_STATE,
                    HistoryMappingState.MATCHED.serialize_for_db(),
                ),
            ).fetchall()
            assert remaining_matched == []
    else:
        with database.user_write() as write_cursor:
            dbevents.restore_matched_events_before_purge(
                write_cursor=write_cursor,
                identifiers={receipt2.identifier},
            )
            dbevents.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause='WHERE identifier=?',
                where_bindings=(receipt2.identifier,),
            )

    with database.conn.read_ctx() as cursor:
        unprocessed = get_unprocessed_from_ts(cursor=cursor, database=database)
        assert unprocessed is not None and unprocessed <= receipt1.timestamp
    assert receipt1.identifier in query_events_cost_basis(
        database, [receipt1.identifier],
    )['stale']

    assert process_cost_basis(database, database.msg_aggregator) is True
    after = query_events_cost_basis(database, [receipt1.identifier])
    assert after['stale'] == []
    if action == 'unlink':
        assert after['entries'][str(receipt1.identifier)][0]['basis_source'] == 'price_oracle'
        assert _spend_row(database, str(addr1_sell.identifier))[1] == FVal(1000)
    else:
        # Purging receipt2 unlinks only receipt2; receipt1 (0.5 ETH) stays matched to withdrawal
        # (1 ETH @ 1000) and inherits the full 1000 basis -> sell @ 2500 realizes 1500.
        assert after['entries'][str(receipt1.identifier)][0]['basis_source'] == 'transfer_in'
        assert _spend_row(database, str(addr1_sell.identifier))[1] == FVal(1500)
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_spanning_match_pullback_clamps_to_checkpoint_start_ts(
        database: DBHandler,
) -> None:
    """When a 2-to-1 mixed forward+reverse match has an earlier OUT leg before `start_ts`
    (already checkpointed in transit) and a later OUT leg at/after `from_ts`, pullback clamps
    to `start_ts` so the waiting IN leg and deferred destination events are rewritten."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, amount='0.5', event_type=HistoryEventType.RECEIVE,
        )
        _add_exchange_event(
            write_cursor, dbevents, at=1, amount='0.5', location=LOCATION_COINBASE,
            location_label='coinbase', event_type=HistoryEventType.RECEIVE, sequence_index=1,
        )
        out1 = _add_asset_movement(
            write_cursor, dbevents, at=2, amount='0.5', event_subtype=HistoryEventSubType.SPEND,
        )
        in1 = _add_evm_event(
            write_cursor, dbevents, at=3, amount='1', event_type=HistoryEventType.RECEIVE,
        )
        wallet_sell = _add_evm_event(
            write_cursor, dbevents, at=4, amount='1', event_type=HistoryEventType.SPEND,
        )
        out2 = _add_asset_movement(
            write_cursor, dbevents, at=6, amount='0.5', location=LOCATION_COINBASE,
            location_label='coinbase', event_subtype=HistoryEventSubType.SPEND,
        )
        assert in1.identifier is not None
        assert out1.identifier is not None and out2.identifier is not None
        for out_event in (out1, out2):
            assert out_event.identifier is not None
            _link_match(write_cursor, in1.identifier, out_event.identifier)

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp = ?',
                (_ts_ms(3),),
            ).fetchone() is not None
        assert _spend_row(database, str(wallet_sell.identifier))[1:3] == (FVal(3000), FVal(1000))

        with database.user_write() as write_cursor:
            _add_exchange_event(
                write_cursor, dbevents, at=5, amount='0.5', location=LOCATION_COINBASE,
                location_label='coinbase', event_type=HistoryEventType.SPEND,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert _rows_by_id(database, 'basis_per_unit')[in1.identifier] == ('500',)
    assert _spend_row(database, str(wallet_sell.identifier))[1:3] == (FVal(3500), FVal(500))
    incremental_rows = _rows(database)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert incremental_rows == _full_rebuild_rows(database)


@pytest.mark.parametrize('out_order', ['healthy_first', 'blocked_first'])
@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_blocked_sibling_out_falls_back_symmetrically(
        database: DBHandler,
        out_order: str,
) -> None:
    """In a 2-to-1 match where one OUT bucket is already blocked, a healthy sibling OUT falls
    back to a normal spend regardless of whether it precedes or follows the blocked OUT."""
    dbevents = _init_cost_basis_db(database)
    healthy_at, blocked_at = (2, 3) if out_order == 'healthy_first' else (3, 2)
    with database.user_write() as write_cursor:
        buy1 = _add_evm_event(
            write_cursor, dbevents, at=1, amount='0.5',
            event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR1,
        )
        _add_evm_event(
            write_cursor, dbevents, at=1, amount='-1',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
        )
        out1 = _add_evm_event(
            write_cursor, dbevents, at=healthy_at, amount='0.5',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1,
        )
        out2 = _add_evm_event(
            write_cursor, dbevents, at=blocked_at, amount='0.5',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
        )
        exchange_deposit = _add_asset_movement(
            write_cursor, dbevents, at=4, event_subtype=HistoryEventSubType.RECEIVE,
        )
        assert exchange_deposit.identifier is not None
        assert out1.identifier is not None and out2.identifier is not None
        for out_event in (out1, out2):
            assert out_event.identifier is not None
            _link_match(write_cursor, exchange_deposit.identifier, out_event.identifier)

    assert process_cost_basis(database, database.msg_aggregator) is True

    rows = _rows_by_id(database, 'basis_per_unit, basis_source')
    assert out2.identifier not in rows
    assert rows[exchange_deposit.identifier] == ('4000', 'price_oracle')
    expected_pnl = FVal(1000) if out_order == 'healthy_first' else FVal(500)
    assert _spend_row(database, str(out1.identifier)) == (
        [(str(buy1.identifier), FVal('0.5'))], expected_pnl, FVal(500), FVal(0),
    )
    _assert_no_transit_buckets(database, terminal_only=True)


@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_sibling_out_blocked_after_carryover_keeps_transit(
        database: DBHandler,
) -> None:
    """In a 2-to-1 match, a sibling OUT bucket that gets blocked only after its OUT already
    moved lots into transit does not make the later OUT fall back, so the IN receives the
    carried basis of both OUT legs."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        for location_label in (TEST_ADDR1, TEST_ADDR2):
            _add_evm_event(
                write_cursor, dbevents, at=1, amount='0.5',
                event_type=HistoryEventType.RECEIVE, location_label=location_label,
            )
        out1 = _add_evm_event(
            write_cursor, dbevents, at=2, amount='0.5',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1,
        )
        _add_evm_event(  # blocks TEST_ADDR1 after out1 moved its lot into transit
            write_cursor, dbevents, at=3, amount='-1',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1,
        )
        out2 = _add_evm_event(
            write_cursor, dbevents, at=4, amount='0.5',
            event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2,
        )
        exchange_deposit = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.RECEIVE,
        )
        assert exchange_deposit.identifier is not None
        for out_event in (out1, out2):
            assert out_event.identifier is not None
            _link_match(write_cursor, exchange_deposit.identifier, out_event.identifier)

    assert process_cost_basis(database, database.msg_aggregator) is True

    assert _rows_by_id(database, 'basis_per_unit, basis_source')[exchange_deposit.identifier] == (
        '1000', 'transfer_in',
    )
    for out_event in (out1, out2):
        assert _spend_row(database, str(out_event.identifier))[1:3] == (FVal(0), FVal(500))


@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_rejects_dual_bucket_protocol_endpoint(
        database: DBHandler,
) -> None:
    """Editing a matched IN leg into a dual-bucket protocol withdrawal invalidates the match
    component cleanly, drops carried basis, and leaves no transit bucket in checkpoints."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        kraken_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
        )
        wallet_spend = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=withdrawal, fee_event=None,
        matched_event=wallet_receive, is_deposit=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert _spend_row(database, str(wallet_spend.identifier)) == (
            [(str(kraken_buy_id), FVal(1))], FVal(3000), FVal(1000), FVal(0),
        )

        # Edit matched IN event into a dual-bucket protocol withdrawal while keeping the link
        wallet_receive.event_type = HistoryEventType.WITHDRAWAL
        wallet_receive.event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
        wallet_receive.counterparty = 'aave'
        with database.user_write() as write_cursor:
            dbevents.edit_history_event(
                write_cursor=write_cursor,
                event=wallet_receive,
                mapping_state=None,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True

    _assert_no_transit_buckets(database)
    # Match invalidated: protocol withdrawal has no deposited lots in aave, so wallet spend no
    # longer carries kraken_buy_id's 1000 basis (4000 proceeds - 0 basis = 4000 PnL).
    assert _spend_row(database, str(wallet_spend.identifier)) == (
        [(str(wallet_receive.identifier), FVal(1))], FVal(4000), FVal(0), FVal(0),
    )
    incremental_rows = _rows(database)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert incremental_rows == _full_rebuild_rows(database)


@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_consolidation_moves_every_source_lot(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """A validator consolidation moves the whole inventory even if its total rounds down."""
    with database.conn.read_ctx() as cursor:
        accounting = _CostBasisPass(
            settings=DBSettings(cost_basis_method=method),
            rules=_Rules(database=database, cursor=cursor),
            from_ts=None,
            prepared=_PreparedEvents(),
            validator_types={10: ValidatorType.DISTRIBUTING, 20: ValidatorType.ACCUMULATING},
        )
    source, target = validator_eth2_bucket(10), validator_eth2_bucket(20)
    accounting.lots.obtain(
        source, '1', FVal(32), FVal(10), Timestamp(1),
        order=2 if method == CostBasisMethod.LIFO else 0,
    )
    accounting.lots.obtain(source, '2', FVal('1e-80'), FVal(2), Timestamp(2), order=1)
    event = make_evm_event(
        timestamp=Timestamp(3),
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.CONSOLIDATE,
        amount='0',
        counterparty=CPT_ETH2,
    )
    event.identifier = 3
    event.extra_data = {'source_validator_index': 10, 'target_validator_index': 20}
    assert accounting.eth2.handle_informational_event(event, is_stale=True)
    assert accounting.lots.amount_remaining(source) == ZERO
    assert accounting.lots.basis_remaining(source) == ZERO
    assert accounting.lots.basis_remaining(target) == FVal(320)
    assert accounting.restore_checkpoint(accounting.serialize_checkpoint()) is not None
    accounting.lots.spend(target, A_ETH, FVal(32), Timestamp(4))
    assert accounting.lots.amount_remaining(target) == FVal('1e-80')


@pytest.mark.usefixtures('queried_prices')
def test_reverse_match_defers_eth2_consolidate_after_deposit(
        database: DBHandler,
) -> None:
    """A `CPT_ETH2` `INFORMATIONAL/CONSOLIDATE` between a deferred `EthDepositEvent` and a
    reverse-timestamp match's `OUT` leg is deferred so principal and lots move to the target
    validator instead of stranding in the source validator."""
    dbevents = _init_cost_basis_db(database)
    _add_rule(database, HistoryEventType.STAKING, HistoryEventSubType.REWARD)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=TEST_ADDR1,
            )],
        )
        DBEth2(database).add_or_update_validators(
            write_cursor=write_cursor,
            validators=[
                ValidatorDetails(
                    validator_index=idx,
                    public_key=Eth2PubKey(f'0x{idx:096x}'),
                    validator_type=ValidatorType.ACCUMULATING,
                    ownership_proportion=FVal(1),
                    withdrawal_address=TEST_ADDR1,
                    activation_timestamp=Timestamp(SHAPPELA_TIMESTAMP - 10_000),
                )
                for idx in (10, 20)
            ],
        )
        kraken_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, amount='32', event_type=HistoryEventType.RECEIVE,
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=2, amount='32', event_type=HistoryEventType.RECEIVE,
        )
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=10,
                sequence_index=0,
                timestamp=_ts_ms(3),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
        )
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=_ts_ms(4),
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.CONSOLIDATE,
                asset=A_ETH,
                amount=ZERO,
                counterparty=CPT_ETH2,
                extra_data={'source_validator_index': 10, 'target_validator_index': 20},
            ),
        )
        kraken_wd = _add_asset_movement(
            write_cursor, dbevents, at=5, amount='32', event_subtype=HistoryEventSubType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=wallet_receive, is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True

    # Exiting validator 20 with 33 ETH returns the 32 ETH carried principal plus 1 ETH reward
    with database.user_write() as write_cursor:
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=EthWithdrawalEvent(
                validator_index=20,
                timestamp=_ts_ms(6),
                amount=FVal('33'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
        )
        wallet_sell = _add_evm_event(
            write_cursor, dbevents, at=7, amount='32', event_type=HistoryEventType.SPEND,
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, str(wallet_sell.identifier)) == (
        [(str(kraken_buy_id), FVal('32'))],
        FVal(16000),  # 32 * 1500 - 32 * 1000
        FVal(32000),
        FVal(1200),  # 1 ETH staking reward @ t=6 price 1200 remains
    )
    assert _rows(database) == _full_rebuild_rows(database)


def test_ignore_unignore_matched_leg_marks_earlier_leg_stale_immediately(
        database: DBHandler,
) -> None:
    """Ignoring or unignoring a later matched leg by action or compatible cross-asset (ETH->WETH)
    immediately marks the earlier matched leg stale and switches carried vs standalone basis."""
    dbevents = _init_cost_basis_db(database)
    prices = {
        (A_ETH.identifier, _ts(1)): FVal('1000'),
        (A_ETH.identifier, _ts(2)): FVal('3000'),
        (A_ETH.identifier, _ts(4)): FVal('4000'),
        (A_WETH.identifier, _ts(5)): FVal('5000'),
    }

    def fake_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if (price := prices.get((from_asset.identifier, timestamp))) is not None:
            return Price(price)
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, amount='2', event_type=HistoryEventType.RECEIVE,
        )
        wd_action = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        recv_action = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
        )
        # Compatible cross-asset pair: ETH withdrawal (t=2) -> WETH receipt (t=5)
        wd_asset = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        recv_weth = _add_evm_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.RECEIVE, asset=A_WETH,
        )

    assert wd_action.identifier is not None and wd_asset.identifier is not None
    assert recv_action.identifier is not None and recv_weth.identifier is not None
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_action, fee_event=None,
        matched_event=recv_action, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_asset, fee_event=None,
        matched_event=recv_weth, is_deposit=False,
    )

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = fake_price

        assert process_cost_basis(database, database.msg_aggregator) is True
        assert query_events_cost_basis(database, [wd_action.identifier])['stale'] == []
        assert query_events_cost_basis(database, [wd_asset.identifier])['stale'] == []
        assert _rows_by_id(database, 'basis_per_unit, basis_source')[recv_weth.identifier] == (
            '1000', 'transfer_in',
        )

        # 1-2. Ignore then unignore later action -> marks wd_action stale immediately
        for add in (True, False):
            with database.user_write() as write_cursor:
                if add:
                    database.add_to_ignored_action_ids(
                        write_cursor=write_cursor, identifiers=[recv_action.group_identifier],
                    )
                else:
                    database.remove_from_ignored_action_ids(
                        write_cursor=write_cursor, identifiers=[recv_action.group_identifier],
                    )
            with database.conn.read_ctx() as cursor:
                assert get_unprocessed_from_ts(cursor=cursor, database=database) == _ts_ms(2)
            assert wd_action.identifier in query_events_cost_basis(
                database, [wd_action.identifier],
            )['stale']
            assert process_cost_basis(database, database.msg_aggregator) is True
            assert query_events_cost_basis(database, [wd_action.identifier])['stale'] == []
            rows = _rows_by_id(database, 'basis_per_unit, basis_source')
            if add:
                assert recv_action.identifier not in rows
            else:
                assert rows[recv_action.identifier] == ('1000', 'transfer_in')

        # 3-4. Ignore then unignore WETH -> marks earlier ETH leg stale & toggles transfer_in
        for add in (True, False):
            with database.user_write() as write_cursor:
                if add:
                    database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_WETH)
                else:
                    database.remove_from_ignored_assets(write_cursor=write_cursor, asset=A_WETH)
            with database.conn.read_ctx() as cursor:
                assert get_unprocessed_from_ts(cursor=cursor, database=database) == _ts_ms(2)
            assert wd_asset.identifier in query_events_cost_basis(
                database, [wd_asset.identifier],
            )['stale']
            assert process_cost_basis(database, database.msg_aggregator) is True
            assert query_events_cost_basis(database, [wd_asset.identifier])['stale'] == []
            rows = _rows_by_id(database, 'basis_per_unit, basis_source')
            if add:
                assert recv_weth.identifier not in rows
            else:
                assert rows[recv_weth.identifier] == ('1000', 'transfer_in')

        assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.parametrize(
    ('method', 'expected_basis_removed', 'expected_pnl'),
    [
        (CostBasisMethod.FIFO, FVal(2000), FVal(-500)),
        (CostBasisMethod.LIFO, FVal(4000), FVal(-2500)),
    ],
)
@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_reverse_timestamp_deferred_replay_preserves_acquisition_order(
        database: DBHandler,
        method: CostBasisMethod,
        expected_basis_removed: FVal,
        expected_pnl: FVal,
) -> None:
    """Deferred wallet acquisitions keep their original lot priority relative to independent
    acquisitions on other buckets, including across subsequent transfers and checkpoints."""
    dbevents = _init_cost_basis_db(database, method=method)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        t2_tx = make_evm_tx_hash()
        wallet_in_kraken = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
            tx_ref=t2_tx, sequence_index=0,
        )
        _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.SPEND,
            tx_ref=t2_tx, sequence_index=1,
        )
        _add_evm_event(write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE)
        _add_exchange_event(
            write_cursor, dbevents, at=4, location=LOCATION_COINBASE, location_label='coinbase',
            event_type=HistoryEventType.RECEIVE,
        )
        kraken_out = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.SPEND,
        )
        coinbase_out = _add_asset_movement(
            write_cursor, dbevents, at=6, location=LOCATION_COINBASE, location_label='coinbase',
            event_subtype=HistoryEventSubType.SPEND,
        )
        wallet_in_coinbase = _add_evm_event(
            write_cursor, dbevents, at=6, event_type=HistoryEventType.RECEIVE, sequence_index=1,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_out, fee_event=None,
        matched_event=wallet_in_kraken, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=coinbase_out, fee_event=None,
        matched_event=wallet_in_coinbase, is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True

    with database.user_write() as write_cursor:
        sale = _add_evm_event(write_cursor, dbevents, at=7, event_type=HistoryEventType.SPEND)

    assert process_cost_basis(database, database.msg_aggregator) is True
    _consumed, pnl, removed, _remaining = _spend_row(database, str(sale.identifier))
    assert removed == expected_basis_removed
    assert pnl == expected_pnl
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.parametrize(
    (
        'out_asset',
        'in_asset',
        'out_amount',
        'in_amount',
        'out_buy_price',
        'in_oracle_price',
        'sale_price',
        'base_sec',
        'expected_basis_per_unit',
        'expected_source',
        'expected_sale_pnl',
    ),
    [
        pytest.param(
            A_ETH, A_DAI, '1', '1', '1000', '1', '1',
            BASE_TS + 2, '1', 'price_oracle', FVal(0),
            id='eth_to_dai_rejected',
        ),
        pytest.param(
            A_ETH, A_WETH, '1', '1', '1000', '2000', '2500',
            BASE_TS + 2, '1000', 'transfer_in', FVal(1500),
            id='eth_to_weth_collection_accepted',
        ),
        pytest.param(
            A_MKR, SKY_ASSET, '1', '24', '1200', '75', '100',
            BASE_TS + 2, '50', 'transfer_in', FVal(1200),
            id='mkr_to_sky_manual_pair_accepted',
        ),
        pytest.param(
            A_DAI, A_SAI, '10', '10', '1', '2', '3',
            SAI_DAI_MIGRATION_TS - 10, '2', 'price_oracle', FVal(10),
            id='dai_to_sai_pre_migration_rejected',
        ),
        pytest.param(
            A_DAI, A_SAI, '10', '10', '1', '2', '3',
            SAI_DAI_MIGRATION_TS + 10, '1', 'transfer_in', FVal(20),
            id='dai_to_sai_post_migration_accepted',
        ),
    ],
)
def test_matched_transfer_asset_compatibility_rules(
        database: DBHandler,
        out_asset: Asset,
        in_asset: Asset,
        out_amount: str,
        in_amount: str,
        out_buy_price: str,
        in_oracle_price: str,
        sale_price: str,
        base_sec: int,
        expected_basis_per_unit: str,
        expected_source: str,
        expected_sale_pnl: FVal,
) -> None:
    """Incompatible matched assets (ETH->DAI, pre-migration DAI->SAI) fall back to standalone
    oracle basis, while same-collection (ETH->WETH) and supported manual pairs (MKR->SKY,
    post-migration DAI->SAI) carry cost basis."""
    dbevents = _init_cost_basis_db(database)
    buy_sec = Timestamp(base_sec - 1)
    out_sec = Timestamp(base_sec)
    in_sec = Timestamp(base_sec + 1)
    sell_sec = Timestamp(base_sec + 2)
    prices: dict[tuple[str, Timestamp], FVal] = {
        (out_asset.identifier, buy_sec): FVal(out_buy_price),
        (out_asset.identifier, out_sec): FVal(out_buy_price),
        (in_asset.identifier, in_sec): FVal(in_oracle_price),
        (in_asset.identifier, sell_sec): FVal(sale_price),
    }

    def fake_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if (price := prices.get((from_asset.identifier, timestamp))) is not None:
            return Price(price)
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, timestamp_ms=TimestampMS(buy_sec * 1000),
            event_type=HistoryEventType.RECEIVE, asset=out_asset, amount=out_amount,
        )
        out_ev = _add_asset_movement(
            write_cursor, dbevents, timestamp_ms=TimestampMS(out_sec * 1000),
            event_subtype=HistoryEventSubType.SPEND, asset=out_asset, amount=out_amount,
        )
        in_ev = _add_evm_event(
            write_cursor, dbevents, timestamp_ms=TimestampMS(in_sec * 1000),
            event_type=HistoryEventType.RECEIVE, asset=in_asset, amount=in_amount,
        )
        sale_ev = _add_evm_event(
            write_cursor, dbevents, timestamp_ms=TimestampMS(sell_sec * 1000),
            event_type=HistoryEventType.SPEND, asset=in_asset, amount=in_amount,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=out_ev, fee_event=None,
        matched_event=in_ev, is_deposit=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = fake_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert in_ev.identifier is not None
    assert _rows_by_id(database, 'basis_per_unit, basis_source')[in_ev.identifier] == (
        expected_basis_per_unit, expected_source,
    )
    assert _spend_row(database, str(sale_ev.identifier))[1] == expected_sale_pnl


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('add_upgrade', [True, False])
@pytest.mark.parametrize('refresh', ['login', 'update', 'reset'])
def test_asset_upgrade_without_matched_transfers(
        database: DBHandler,
        add_upgrade: bool,
        refresh: Literal['login', 'update', 'reset'],
) -> None:
    """Correcting an intermediate upgrade also affects ordinary acquisitions and sales."""
    events = _init_cost_basis_db(database)
    for identifier, target in (
        ('current', None), ('intermediate', None if add_upgrade else 'current'),
        ('original', 'intermediate'),
    ):
        GlobalDBHandler.add_asset(CryptoAsset.initialize(
            identifier=identifier,
            name=identifier,
            symbol=identifier,
            asset_type=AssetType.OWN_CHAIN,
            swapped_for=CryptoAsset(target) if target is not None else None,
        ))

    database.invalidate_outdated_historical_balances()
    with database.user_write() as cursor:
        database.add_asset_identifiers(cursor, ['original', 'intermediate', 'current'])
        _add_exchange_event(
            cursor, events, at=1, event_type=HistoryEventType.RECEIVE, asset=Asset('original'),
        )
        sale = _add_exchange_event(
            cursor, events, at=2, event_type=HistoryEventType.SPEND, asset=Asset('current'),
        )

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.side_effect = (
            lambda from_asset, to_asset, timestamp: Price(
                FVal(1000 if timestamp == _ts(1) else 1500),
            )
        )
        assert process_balances_and_cost_basis(database, database.msg_aggregator)
        assert _spend_row(database, str(sale))[1] == (1500 if add_upgrade else 500)
        with GlobalDBHandler().conn.write_ctx() as cursor:
            cursor.execute(
                "UPDATE common_asset_details SET swapped_for=? WHERE identifier='intermediate'",
                ('current' if add_upgrade else None,),
            )
        AssetResolver.clean_memory_cache(identifier='intermediate')
        if refresh == 'login':
            database.invalidate_outdated_historical_balances()
        else:
            rest = MagicMock()
            rest.rotkehlchen.data.db = database
            rest.rotkehlchen.user_is_logged_in = True
            if refresh == 'update':
                rest.rotkehlchen.assets_updater.perform_update.return_value = None
                AssetsService(rest.rotkehlchen).perform_assets_updates(
                    up_to_version=None, conflicts=None,
                )
            else:
                with (
                    patch.object(
                        GlobalDBHandler, 'soft_reset_assets_list', return_value=(True, ''),
                    ),
                    patch('rotkehlchen.api.rest.api_response') as response,
                ):
                    RestAPI.rebuild_assets_information(rest, reset='soft', ignore_warnings=False)
                assert response.call_args.args[0].result is True

        with database.conn.read_ctx() as cursor:
            assert get_unprocessed_from_ts(cursor, database) == 0
            assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) == '0'
        assert process_balances_and_cost_basis(database, database.msg_aggregator)
        assert _spend_row(database, str(sale))[1] == (500 if add_upgrade else 1500)
        database.invalidate_outdated_historical_balances()
        with database.conn.read_ctx() as cursor:
            assert get_unprocessed_from_ts(cursor, database) is None
            assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is None


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('later_upgrade', [False, True])
@pytest.mark.parametrize('compatible', ['original', 'current', 'unrelated'])
def test_matched_transfer_after_asset_upgrades(
        database: DBHandler,
        later_upgrade: bool,
        compatible: str,
) -> None:
    """A transfer matched on the original assets still carries basis into the current bucket."""
    dbevents = _init_cost_basis_db(database)
    for identifier, target in (
        ('version-three', None),
        ('version-two', None if later_upgrade else 'version-three'),
        ('version-one', 'version-two'),
        ('other-network', None),
    ):
        GlobalDBHandler.add_asset(CryptoAsset.initialize(
            identifier=identifier,
            name=identifier,
            symbol=identifier,
            asset_type=AssetType.OWN_CHAIN,
            swapped_for=CryptoAsset(target) if target is not None else None,
        ))

    with database.user_write() as write_cursor:
        database.add_asset_identifiers(write_cursor, [
            'version-one', 'version-two', 'version-three', 'other-network',
        ])
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=(source := Asset('version-one')),
        )
        movement = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND, asset=source,
        )
        receipt = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=(destination := Asset('other-network')),
        )
        sale = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND, asset=destination,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=movement, fee_event=None,
        matched_event=receipt, is_deposit=False,
    )
    pair = (
        {source, Asset('version-two'), destination} if compatible == 'original' else
        {Asset('version-three'), destination} if compatible == 'current' else set()
    )
    with (
        patch.dict(MANUALLY_MATCHABLE_ASSET_MAP, dict.fromkeys(pair, pair)),
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
    ):
        historian.return_value.query_historical_price.side_effect = (
            lambda from_asset, to_asset, timestamp: Price(FVal({
                _ts(1): 5, _ts(2): 5, _ts(3): 8, _ts(4): 10,
            }[timestamp]))
        )
        if later_upgrade:
            assert process_historical_balances(database, database.msg_aggregator) is True
            assert process_cost_basis(database, database.msg_aggregator) is True
            with GlobalDBHandler().conn.write_ctx() as cursor:
                cursor.execute(
                    "UPDATE common_asset_details SET swapped_for='version-three' "
                    "WHERE identifier='version-two'",
                )
            AssetResolver.clean_memory_cache(identifier='version-two')

        assert process_historical_balances(database, database.msg_aggregator) is True
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        snapshot = database.get_static_cache(cursor, DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT)
        assert snapshot is not None
        if compatible == 'unrelated':
            assert json.loads(snapshot) == {}
        else:
            assert 'version-three' in snapshot and 'version-two' not in snapshot

    assert receipt.identifier is not None and movement.identifier is not None
    rows = _rows_by_id(database, 'asset, basis_per_unit, basis_source')
    assert rows[movement.identifier][0] == 'version-three'
    assert rows[receipt.identifier] == (
        'other-network',
        '8' if compatible == 'unrelated' else '5',
        'price_oracle' if compatible == 'unrelated' else 'transfer_in',
    )
    assert _spend_row(database, str(sale.identifier))[1] == FVal(2 if compatible == 'unrelated' else 5)  # noqa: E501


@pytest.mark.usefixtures('queried_prices')
def test_reverse_timestamp_defers_configured_swap_with_receive_none_leg(
        database: DBHandler,
) -> None:
    """When `_apply` pairs a configured `TRADE/SPEND` swap with a same-group `RECEIVE/NONE`,
    deferral behind a reverse-timestamp receipt must defer both legs together so the receive leg
    uses the swap basis rather than running early at oracle basis."""
    dbevents = _init_cost_basis_db(database, swap_rule=True, include_crypto2crypto=True)
    swap_tx_ref = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        wallet_in = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        swap_spend = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, tx_ref=swap_tx_ref, sequence_index=0,
        )
        swap_receive = _add_evm_event(
            write_cursor, dbevents, at=3, amount='1000', event_type=HistoryEventType.RECEIVE,
            asset=A_DAI, tx_ref=swap_tx_ref, sequence_index=1,
        )
        kraken_out = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.SPEND,
        )
        dai_sale = _add_evm_event(
            write_cursor, dbevents, at=6, amount='1000',
            event_type=HistoryEventType.SPEND, asset=A_DAI,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_out, fee_event=None,
        matched_event=wallet_in, is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert swap_receive.identifier is not None
    assert _spend_row(database, str(swap_spend.identifier))[1] == FVal(1000)
    assert _rows_by_id(database, 'basis_per_unit')[swap_receive.identifier] == ('2',)
    assert _spend_row(database, str(dai_sale.identifier))[1] == FVal(-1000)
    assert _rows(database) == _full_rebuild_rows(database)


def test_ignored_suffix_lookahead_scales_linearly(database: DBHandler) -> None:
    """Pair lookahead skips ignored approvals in O(1), stops at same-role OUT barriers, and
    reuses `_pair_scan_cache` across repeated queries in deterministically linear steps."""
    _add_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    with database.conn.read_ctx() as cursor:
        rules = _Rules(database=database, cursor=cursor)

    # 1. Long run of ignored APPROVAL events is skipped without scanning per-group candidates.
    tx_ref = make_evm_tx_hash()
    n_ignored = 300
    events: list[HistoryBaseEntry] = [
        _event(
            at=2, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, tx_ref=tx_ref, sequence_index=0,
        ),
    ]
    events[0].identifier = 1
    for seq in range(1, n_ignored + 1):
        ev = _event(
            at=2, amount='1', event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE, asset=A_DAI,
            tx_ref=tx_ref, sequence_index=seq,
        )
        ev.identifier = seq + 1
        events.append(ev)
    recv = _event(
        at=2, amount='2500', event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD,
        tx_ref=tx_ref, sequence_index=n_ignored + 1,
    )
    recv.identifier = n_ignored + 2
    events.append(recv)

    lookup = IgnoredAwarePairLookup(
        events=events, ignored_asset_ids={A_DAI.identifier}, treat_eth2_as_eth=False,
    )
    pair_indices = [
        lookup.pair_candidate_idx(idx, treatment=treatment)
        if (treatment := can_start_pair(ev, rules=rules, treat_eth2_as_eth=False)) is not None
        else None
        for idx, ev in enumerate(events)
    ]
    assert pair_indices[0] == n_ignored + 1
    assert all(p is None for p in pair_indices[1:])

    # 2. Repeated SPEND/FEE queries before a run of non-matching ignored INFORMATIONAL/NONE events
    # genuinely reuse `_pair_scan_cache` (scanning the 200-event suffix only once, not 100*200).
    tx_ref2 = make_evm_tx_hash()
    n_queries = 100
    n_suffix = 200
    cached_events: list[HistoryBaseEntry] = []
    for seq in range(n_queries):
        ev = _event(
            at=2, amount='1', event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE, asset=A_DAI,
            tx_ref=tx_ref2, sequence_index=seq,
        )
        ev.identifier = seq + 1
        cached_events.append(ev)
    for seq in range(n_queries, n_queries + n_suffix):
        ev = _event(
            at=2, amount='1', event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE, asset=A_DAI,
            tx_ref=tx_ref2, sequence_index=seq,
        )
        ev.identifier = seq + 1
        cached_events.append(ev)
    tail = _event(
        at=2, amount='2500', event_type=HistoryEventType.RECEIVE,
        asset=A_USD, tx_ref=tx_ref2, sequence_index=n_queries + n_suffix,
    )
    tail.identifier = n_queries + n_suffix + 1
    cached_events.append(tail)

    from rotkehlchen.accounting.cost_basis import swap_lookahead as lookahead_module

    scan_calls = 0
    orig_is_receive = lookahead_module.is_pair_receive_leg

    def counting_is_receive(
            out_event: HistoryBaseEntry,
            candidate: HistoryBaseEntry,
            treatment: TxAccountingTreatment,
            candidate_buckets: Sequence[tuple[Bucket, Any]],
    ) -> bool:
        nonlocal scan_calls
        scan_calls += 1
        return orig_is_receive(out_event, candidate, treatment, candidate_buckets)

    lookup_cached = IgnoredAwarePairLookup(
        events=cached_events, ignored_asset_ids={A_DAI.identifier}, treat_eth2_as_eth=False,
    )
    with patch.object(
        lookahead_module, 'is_pair_receive_leg', side_effect=counting_is_receive,
    ):
        cached_results = [
            lookup_cached.pair_candidate_idx(idx, treatment=TxAccountingTreatment.SWAP)
            for idx in range(n_queries)
        ]
    assert cached_results == [n_queries + n_suffix] * n_queries
    assert scan_calls == n_suffix  # scanned once at idx=0, cached for idx=1..99

    # 3. Repeated ignored TRADE/SPEND events before ignored INFORMATIONAL/NONE hit the OUT barrier
    # in O(1) each and scan the suffix only once on the final TRADE/SPEND.
    tx_ref3 = make_evm_tx_hash()
    barrier_events: list[HistoryBaseEntry] = []
    for seq in range(n_queries):
        ev = _event(
            at=2, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, asset=A_DAI,
            tx_ref=tx_ref3, sequence_index=seq,
        )
        ev.identifier = seq + 1
        barrier_events.append(ev)
    for seq in range(n_queries, n_queries + n_suffix):
        ev = _event(
            at=2, amount='1', event_type=HistoryEventType.INFORMATIONAL,
            asset=A_DAI, tx_ref=tx_ref3, sequence_index=seq,
        )
        ev.identifier = seq + 1
        barrier_events.append(ev)
    final_recv = _event(
        at=2, amount='2500', event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD,
        tx_ref=tx_ref3, sequence_index=n_queries + n_suffix,
    )
    final_recv.identifier = n_queries + n_suffix + 1
    barrier_events.append(final_recv)

    barrier_scans = 0

    def counting_barrier_receive(
            out_event: HistoryBaseEntry,
            candidate: HistoryBaseEntry,
            treatment: TxAccountingTreatment,
            candidate_buckets: Sequence[tuple[Bucket, Any]],
    ) -> bool:
        nonlocal barrier_scans
        barrier_scans += 1
        return orig_is_receive(out_event, candidate, treatment, candidate_buckets)

    lookup_barrier = IgnoredAwarePairLookup(
        events=barrier_events, ignored_asset_ids={A_DAI.identifier}, treat_eth2_as_eth=False,
    )
    with patch.object(
        lookahead_module, 'is_pair_receive_leg', side_effect=counting_barrier_receive,
    ):
        barrier_results = [
            lookup_barrier.pair_candidate_idx(idx, treatment=TxAccountingTreatment.SWAP)
            for idx in range(n_queries)
        ]
    assert barrier_results[:-1] == list(range(1, n_queries))
    assert barrier_results[-1] == n_queries + n_suffix
    assert barrier_scans == n_suffix


@pytest.mark.parametrize(
    'cache_key',
    [
        DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS,
        DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT,
    ],
)
def test_outdated_calculation_version_wipes_empty_tables_with_cache_markers(
        database: DBHandler,
        cache_key: DBCacheStatic,
) -> None:
    """`invalidate_outdated_cost_basis` still wipes stale pass/backoff/snapshot markers and marks
    cost basis stale from 0 even when `event_cost_basis` and `cost_basis_checkpoints` are empty."""
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.COST_BASIS_CALCULATION_VERSION.value,),
        )
        database.set_static_cache(write_cursor=write_cursor, name=cache_key, value='12345')

    database.invalidate_outdated_cost_basis()

    with database.conn.read_ctx() as cursor:
        if cache_key != DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS:
            assert database.get_static_cache(cursor=cursor, name=cache_key) is None
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == 0
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
        ) == str(COST_BASIS_CALCULATION_VERSION)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_displaced_asset_movement_match_marks_earlier_leg_stale_immediately(
        database: DBHandler,
) -> None:
    """Re-matching a right-side event to a newer AssetMovement (`INSERT OR REPLACE`) marks the
    displaced earlier match's leg stale immediately before `process_cost_basis` runs."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        buy1_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        wd_old = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        buy2_id = _add_exchange_event(
            write_cursor, dbevents, at=3, location=LOCATION_COINBASE, location_label='coinbase',
            event_type=HistoryEventType.RECEIVE,
        )
        wd_new = _add_asset_movement(
            write_cursor, dbevents, at=3, location=LOCATION_COINBASE, location_label='coinbase',
            event_subtype=HistoryEventSubType.SPEND,
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
        )
        wallet_spend = _add_evm_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
        )

    assert wd_old.identifier is not None
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_old, fee_event=None,
        matched_event=wallet_receive, is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _spend_row(database, str(wallet_spend.identifier)) == (
        [(str(buy1_id), FVal(1))], FVal(4000), FVal(1000), FVal(0),
    )

    # Matching wd_new (t=3) to the same wallet_receive (t=4) displaces wd_old (t=2)
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_new, fee_event=None,
        matched_event=wallet_receive, is_deposit=False,
    )
    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == _ts_ms(2)
    assert wd_old.identifier in query_events_cost_basis(database, [wd_old.identifier])['stale']

    assert process_cost_basis(database, database.msg_aggregator) is True
    # Wallet spend now carries Coinbase's t=3 lot (basis 2000 -> 5000 - 2000 = 3000)
    assert _spend_row(database, str(wallet_spend.identifier)) == (
        [(str(buy2_id), FVal(1))], FVal(3000), FVal(2000), FVal(0),
    )
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.parametrize('mutation_path', ['update_events_and_track', 'add_history_events_update'])
@pytest.mark.usefixtures('queried_prices')
def test_bulk_update_later_matched_leg_marks_earlier_leg_stale_immediately(
        database: DBHandler,
        mutation_path: str,
) -> None:
    """`update_events_and_track` (e.g. connection rename) and `add_history_events(...,
    update_existing=True)` on a later matched leg mark the earlier leg stale immediately."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        deposit = _add_asset_movement(
            write_cursor, dbevents, at=4, location=LOCATION_COINBASE, location_label='coinbase',
            event_subtype=HistoryEventSubType.RECEIVE,
        )

    assert withdrawal.identifier is not None and deposit.identifier is not None
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=withdrawal, fee_event=None,
        matched_event=deposit, is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert query_events_cost_basis(database, [withdrawal.identifier])['stale'] == []

    if mutation_path == 'update_events_and_track':
        with database.user_write() as write_cursor:
            updated = dbevents.update_events_and_track(
                write_cursor=write_cursor,
                where_clause='WHERE identifier=?',
                where_bindings=(deposit.identifier,),
                set_clause='SET location_label=?',
                set_bindings=('coinbase-renamed',),
            )
            assert updated == 1
    else:
        deposit.amount = FVal('0.8')
        with database.user_write() as write_cursor:
            dbevents.add_history_events(
                write_cursor=write_cursor,
                history=[deposit],
                update_existing=True,
            )

    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == _ts_ms(2)
    assert withdrawal.identifier in query_events_cost_basis(
        database, [withdrawal.identifier],
    )['stale']

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == _full_rebuild_rows(database)


def test_get_assets_in_collection_mixed_pre_and_post_migration_dai_sai() -> None:
    """Sharing `assets_in_collection_cache` across pre- and post-migration DAI movements does not
    poison timestamp-dependent DAI/SAI compatibility in either order."""
    pre_move = AssetMovement(
        timestamp=TimestampMS((SAI_DAI_MIGRATION_TS - 10) * 1000),
        location=LOCATION_KRAKEN,
        location_label='kraken',
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_DAI,
        amount=FVal('10'),
        group_identifier='dai-pre-mig',
    )
    post_move = AssetMovement(
        timestamp=TimestampMS((SAI_DAI_MIGRATION_TS + 10) * 1000),
        location=LOCATION_KRAKEN,
        location_label='kraken',
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_DAI,
        amount=FVal('10'),
        group_identifier='dai-post-mig',
    )

    for order in ((pre_move, post_move), (post_move, pre_move)):
        cache: dict[str, tuple[Asset, ...]] = {}
        results = {
            move.group_identifier: _get_assets_in_collection(move, cache)
            for move in order
        }
        assert A_SAI not in results['dai-pre-mig']
        assert A_SAI in results['dai-post-mig']


@pytest.mark.parametrize(
    'method',
    [CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.ACB],
)
@pytest.mark.parametrize('taxfree_after_period', [-1, 365 * 86_400])
def test_same_asset_matched_transfer_in_gt_out_does_not_stretch_lot(
        database: DBHandler,
        method: CostBasisMethod,
        taxfree_after_period: int,
) -> None:
    """Matching 1 ETH out -> 2 ETH in without adjustment does not stretch the 1 ETH lot to 2 ETH:
    selling the 1st ETH consumes the carried lot with its original holding period, and selling
    the 2nd ETH hits missing acquisition (always taxable, zero basis)."""
    t_buy = Timestamp(BASE_TS)
    t_move = Timestamp(BASE_TS + 300 * 86_400)
    t_arrive = Timestamp(t_move + 60)
    t_sell1 = Timestamp(BASE_TS + 400 * 86_400)
    t_sell2 = Timestamp(BASE_TS + 401 * 86_400)
    prices = {
        t_buy: FVal('1000'),
        t_move: FVal('1500'),
        t_arrive: FVal('1500'),
        t_sell1: FVal('2000'),
        t_sell2: FVal('2000'),
    }

    def fake_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_ETH and timestamp in prices:
            return Price(prices[timestamp])
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    dbevents = _init_cost_basis_db(
        database, method=method, taxfree_after_period=taxfree_after_period,
    )
    with database.user_write() as write_cursor:
        buy_id = _add_exchange_event(
            write_cursor, dbevents, timestamp_ms=TimestampMS(t_buy * 1000),
            event_type=HistoryEventType.RECEIVE, amount='1',
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, timestamp_ms=TimestampMS(t_move * 1000),
            event_subtype=HistoryEventSubType.SPEND, amount='1',
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, timestamp_ms=TimestampMS(t_arrive * 1000),
            event_type=HistoryEventType.RECEIVE, amount='2',
        )
        sell1 = _add_evm_event(
            write_cursor, dbevents, timestamp_ms=TimestampMS(t_sell1 * 1000),
            event_type=HistoryEventType.SPEND, amount='1',
        )
        sell2 = _add_evm_event(
            write_cursor, dbevents, timestamp_ms=TimestampMS(t_sell2 * 1000),
            event_type=HistoryEventType.SPEND, amount='1',
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=withdrawal, fee_event=None,
        matched_event=wallet_receive, is_deposit=False, allow_adding_adjustments=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = fake_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert sell1.identifier is not None and sell2.identifier is not None
    pnl_rows = _rows_by_id(database, 'realized_pnl, taxfree_pnl')
    consumed1, _pnl1, removed1, remaining1 = _spend_row(database, str(sell1.identifier))
    assert (consumed1, removed1, remaining1) == ([(str(buy_id), FVal(1))], FVal(1000), FVal(0))
    if taxfree_after_period == -1:
        assert pnl_rows[sell1.identifier] == ('1000', '0')
    else:
        assert pnl_rows[sell1.identifier] == ('0', '1000')

    assert _spend_row(database, str(sell2.identifier)) == ([], FVal(2000), FVal(0), FVal(0))
    assert pnl_rows[sell2.identifier] == ('2000', '0')


def test_intervening_ignored_non_spend_out_does_not_steal_claimed_receive(
        database: DBHandler,
) -> None:
    """An intervening ignored pair-starting OUT leg between a non-ignored `DEPOSIT_FOR_WRAPPED`
    and its claimed `RECEIVE_WRAPPED` leg must not steal/skip the receive leg or leave
    `has_pending_pair` stuck across checkpoints."""
    dbevents = _init_cost_basis_db(database)
    _add_rule(
        database=database,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        taxable=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    _add_rule(
        database=database,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        taxable=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    prices = {
        (A_ETH.identifier, _ts(1)): FVal('1000'),
        (A_WETH.identifier, _ts(2)): FVal('3000'),
        (A_WETH.identifier, _ts(3)): FVal('4000'),
    }

    def fake_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if (price := prices.get((from_asset.identifier, timestamp))) is not None:
            return Price(price)
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    tx_ref = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DAI)
        buy_eth = _add_evm_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
        )
        _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED, asset=A_ETH,
            tx_ref=tx_ref, sequence_index=0,
        )
        # Intervening ignored non-SPEND OUT whose pair_candidate_idx also resolves to recv_weth
        _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL, asset=A_DAI,
            tx_ref=tx_ref, sequence_index=1,
        )
        recv_weth = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED, asset=A_WETH,
            tx_ref=tx_ref, sequence_index=2,
        )
        sell_weth = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND, asset=A_WETH,
        )

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        historian.return_value.query_historical_price = fake_price
        assert process_cost_basis(database, database.msg_aggregator) is True

        assert recv_weth.identifier is not None
        assert _rows_by_id(database, 'basis_per_unit, basis_source')[recv_weth.identifier] == (
            '1000', 'transfer_in',
        )
        assert _spend_row(database, str(sell_weth.identifier)) == (
            [(str(buy_eth.identifier), FVal(1))], FVal(3000), FVal(1000), FVal(0),
        )
        # Checkpoint after the wrap group confirms has_pending_pair was not stuck True
        assert _checkpoint_timestamps(database) != []

        expected_rows = _rows(database)
        with database.user_write() as write_cursor:
            mark_stale_from_ts(
                write_cursor=write_cursor, from_ts=_ts_ms(3), include_balances=False,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert _rows(database) == expected_rows


@pytest.mark.parametrize('ignored_leg', ['fee', 'receive'])
def test_configured_swap_with_receive_none_and_ignored_leg_skips_whole_group(
        database: DBHandler,
        queried_prices: list[tuple[str, Timestamp]],
        ignored_leg: Literal['fee', 'receive'],
) -> None:
    """A configured `TRADE/SPEND` + `RECEIVE/NONE` swap with either an ignored `RECEIVE/NONE` or
    an ignored `TRADE/FEE` skips the entire swap group without consuming the ETH lot or pricing
    the ignored asset."""
    ignored_asset = A_BTC if ignored_leg == 'fee' else A_DAI
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, ignored_asset)

    tx_ref = make_evm_tx_hash()
    events: list[EvmEvent | HistoryEvent] = [
        _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        _event(
            at=5, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, tx_ref=tx_ref, sequence_index=0,
        ),
        _event(
            at=5, amount='5000', event_type=HistoryEventType.RECEIVE,
            asset=A_DAI if ignored_leg == 'receive' else A_USD,
            tx_ref=tx_ref, sequence_index=1,
        ),
    ]
    if ignored_leg == 'fee':
        events.append(_event(
            at=5, amount='0.1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.FEE, asset=A_BTC,
            tx_ref=tx_ref, sequence_index=2,
        ))
    events.append(_event(at=6, amount='1', event_type=HistoryEventType.SPEND))

    ids = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_fees_in_cost_basis=True,
        events=events,
    )
    acquired, later_spend = ids[0], ids[-1]
    assert [row[0] for row in _rows(database, 'event_identifier')] == [
        int(acquired), int(later_spend),
    ]
    assert _spend_row(database, later_spend) == (
        [(acquired, FVal(1))], FVal(200), FVal(1000), FVal(0),
    )
    assert all(asset_id != ignored_asset.identifier for asset_id, _ts in queried_prices)


@pytest.mark.usefixtures('queried_prices')
def test_asset_movement_match_with_untracked_withdrawal_falls_back_to_oracle(
        database: DBHandler,
) -> None:
    """An `ASSET_MOVEMENT_MATCH` referencing an untracked `EthWithdrawalEvent` is invalidated so
    the healthy IN leg falls back to standalone oracle basis instead of zero-basis transfer_in."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        # TEST_ADDR2 is NOT in blockchain_accounts -> EthWithdrawalEvent is excluded as untracked
        untracked_wd = EthWithdrawalEvent(
            validator_index=10,
            timestamp=_ts_ms(2),
            amount=FVal('1'),
            withdrawal_address=TEST_ADDR2,
            is_exit=False,
        )
        untracked_wd.identifier = dbevents.add_history_event(
            write_cursor=write_cursor,
            event=untracked_wd,
        )
        exchange_deposit = _add_asset_movement(
            write_cursor, dbevents, at=3, event_subtype=HistoryEventSubType.RECEIVE,
        )
        kraken_sell_id = _add_exchange_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
        )
        assert untracked_wd.identifier is not None and exchange_deposit.identifier is not None
        _link_match(write_cursor, exchange_deposit.identifier, untracked_wd.identifier)

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows_by_id(database, 'basis_per_unit, basis_source')[exchange_deposit.identifier] == (
        '2000', 'price_oracle',
    )
    assert _spend_row(database, str(kraken_sell_id)) == (
        [(str(exchange_deposit.identifier), FVal(1))], FVal(2000), FVal(2000), FVal(0),
    )
    _assert_no_transit_buckets(database)


@pytest.mark.usefixtures('queried_prices')
def test_deferred_eth_withdrawal_lifo_order_with_uncovered_principal_and_excess(
        database: DBHandler,
) -> None:
    """A deferred `EthWithdrawalEvent` with both uncovered principal remainder and `excess_eth`
    reserves consecutive lot orders so LIFO consumes the excess reward lot before the zero-basis
    uncovered principal lot."""
    dbevents = _init_cost_basis_db(database, method=CostBasisMethod.LIFO)
    _add_rule(database, HistoryEventType.STAKING, HistoryEventSubType.REWARD)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=TEST_ADDR1,
            )],
        )
        DBEth2(database).add_or_update_validators(
            write_cursor=write_cursor,
            validators=[
                ValidatorDetails(
                    validator_index=10,
                    public_key=Eth2PubKey(f'0x{10:096x}'),
                    validator_type=ValidatorType.ACCUMULATING,
                    ownership_proportion=FVal(1),
                    withdrawal_address=TEST_ADDR1,
                    activation_timestamp=Timestamp(SHAPPELA_TIMESTAMP - 10_000),
                ),
            ],
        )
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        # t=2: reverse-matched receive defers TEST_ADDR1 until Kraken OUT at t=6
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
        )
        # t=3: 32 ETH deposit with only 1 ETH in wallet -> validator has 1 ETH lot + 31 uncovered
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=10,
                sequence_index=0,
                timestamp=_ts_ms(3),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
        )
        # t=4: deferred exit of 33 ETH -> 32 principal (31 uncovered @ 0) + 1 excess @ 4000
        exit_ev = EthWithdrawalEvent(
            validator_index=10,
            timestamp=_ts_ms(4),
            amount=FVal('33'),
            withdrawal_address=TEST_ADDR1,
            is_exit=True,
        )
        exit_ev.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=exit_ev)
        # t=5: sell 1 ETH @ 5000 under LIFO -> must consume excess (@ 4000), not uncovered (@ 0)
        wallet_sell = _add_evm_event(
            write_cursor, dbevents, at=5, amount='1', event_type=HistoryEventType.SPEND,
        )
        kraken_wd = _add_asset_movement(
            write_cursor, dbevents, at=6, event_subtype=HistoryEventSubType.SPEND,
        )

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=wallet_receive, is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True

    consumed, pnl, removed, _remaining = _spend_row(database, str(wallet_sell.identifier))
    assert consumed == [(str(exit_ev.identifier), FVal(1))]
    assert removed == FVal(4000)
    assert pnl == FVal(1000)  # 5000 - 4000 (not 5000 - 0)
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
def test_skipped_matched_last_in_leg_drops_transit_bucket_cleanly(
        database: DBHandler,
) -> None:
    """When a matched `last_in_id` is skipped during `apply()` (e.g. suppressed as the receive leg
    of an ignored-asset swap), its `asset_movement_match` transit bucket is dropped cleanly and
    never leaks into the terminal checkpoint."""
    dbevents = _init_cost_basis_db(database, swap_rule=True)
    swap_tx = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)
        _add_exchange_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
        )
        # Ignored BTC TRADE/SPEND pairs with wallet_receive (TRADE/RECEIVE) and skips it
        _add_evm_event(
            write_cursor, dbevents, at=3, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, asset=A_BTC,
            tx_ref=swap_tx, sequence_index=0,
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=3, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE, asset=A_ETH,
            tx_ref=swap_tx, sequence_index=1,
        )
        assert withdrawal.identifier is not None and wallet_receive.identifier is not None
        _link_match(write_cursor, withdrawal.identifier, wallet_receive.identifier)

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert wallet_receive.identifier not in _rows_by_id(database, 'basis_source')
    _assert_no_transit_buckets(database, terminal_only=True)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize(
    ('late_leg', 'use_batch'),
    [
        ('receive', False),
        ('receive', True),
        ('fee', False),
    ],
)
def test_late_arriving_ignored_swap_leg_rewinds_past_spend(
        database: DBHandler,
        late_leg: Literal['receive', 'fee'],
        use_batch: bool,
) -> None:
    """Adding an ignored receive or fee leg at a later timestamp into an existing swap group
    invalidates from the earlier `TRADE/SPEND`, so incremental replay rewinds past checkpoints
    taken after the spend and matches a full rebuild."""
    dbevents = _init_cost_basis_db(database, swap_rule=True)
    swap_tx = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DAI)
        acquired = _add_evm_event(
            write_cursor, dbevents, at=1, amount='1', event_type=HistoryEventType.RECEIVE,
        )
        spent = _add_evm_event(
            write_cursor, dbevents, at=2, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, tx_ref=swap_tx, sequence_index=0,
        )
        if late_leg == 'fee':
            _add_evm_event(
                write_cursor, dbevents, at=2, amount='2000', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD,
                tx_ref=swap_tx, sequence_index=1,
            )

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True
    assert spent.identifier in _rows_by_id(database, 'realized_pnl')
    assert any(ts > _ts_ms(2) for ts in _checkpoint_timestamps(database))

    late_event = _event(
        at=5,
        amount='2000' if late_leg == 'receive' else '10',
        event_type=HistoryEventType.TRADE,
        event_subtype=(
            HistoryEventSubType.RECEIVE if late_leg == 'receive' else HistoryEventSubType.FEE
        ),
        asset=A_DAI,
        tx_ref=swap_tx,
        sequence_index=1 if late_leg == 'receive' else 2,
    )
    later_sale = _event(at=6, amount='1', event_type=HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        if use_batch:
            dbevents.add_history_events(
                write_cursor=write_cursor,
                history=[late_event, later_sale],
            )
            later_sale_id = write_cursor.execute(
                'SELECT identifier FROM history_events WHERE group_identifier = ?',
                (later_sale.group_identifier,),
            ).fetchone()[0]
        else:
            dbevents.add_history_event(write_cursor=write_cursor, event=late_event)
            later_sale_id = dbevents.add_history_event(write_cursor=write_cursor, event=later_sale)
    assert later_sale_id is not None

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert spent.identifier not in _rows_by_id(database, 'realized_pnl')
    assert _spend_row(database, str(later_sale_id)) == (
        [(str(acquired.identifier), FVal(1))], FVal(200), FVal(1000), FVal(0),
    )
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
def test_unlink_sibling_preserves_other_surviving_match(database: DBHandler) -> None:
    """Unlinking one leg of a 1-to-many match whose sibling Coinbase deposit is also matched to
    a separate wallet send restores the sibling's pre-Kraken backup without cascading the
    surviving Coinbase-to-wallet link or corrupting the wallet send's matched state."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(write_cursor, dbevents, at=1, amount='2', event_type=HistoryEventType.RECEIVE)  # noqa: E501
        kraken_wd = _add_asset_movement(
            write_cursor, dbevents, at=2, amount='2',
            event_subtype=HistoryEventSubType.SPEND, location=LOCATION_KRAKEN,
        )
        wallet_in = _add_evm_event(
            write_cursor, dbevents, at=3, amount='1', event_type=HistoryEventType.RECEIVE,
        )
        cb_dep = _add_asset_movement(
            write_cursor, dbevents, at=4, amount='1',
            event_subtype=HistoryEventSubType.RECEIVE, location=LOCATION_COINBASE,
        )
        _add_evm_event(
            write_cursor, dbevents, at=1, amount='1', event_type=HistoryEventType.RECEIVE,
            address=TEST_ADDR2,
        )
        wallet_out = _add_evm_event(
            write_cursor, dbevents, at=5, amount='1', event_type=HistoryEventType.SPEND,
            address=TEST_ADDR2,
        )
        cb_sell_id = _add_exchange_event(
            write_cursor, dbevents, at=6, amount='1', event_type=HistoryEventType.SPEND,
            location=LOCATION_COINBASE,
        )

    assert kraken_wd.identifier is not None and wallet_in.identifier is not None
    assert cb_dep.identifier is not None and wallet_out.identifier is not None
    # Match Kraken withdrawal to both wallet receipt and Coinbase deposit, then match Coinbase
    # deposit to wallet_out (separate surviving match).
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=wallet_in, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=cb_dep, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=cb_dep, fee_event=None,
        matched_event=wallet_out, is_deposit=True,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True

    _unlink_via_rest(database, wallet_in.identifier)

    link_type = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
    matched_db = HistoryMappingState.MATCHED.serialize_for_db()
    with database.conn.read_ctx() as cursor:
        remaining_links = cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links '
            'WHERE link_type = ? ORDER BY left_event_id, right_event_id',
            (link_type,),
        ).fetchall()
        matched_ids = {
            row[0] for row in cursor.execute(
                'SELECT parent_identifier FROM history_events_mappings '
                'WHERE name = ? AND value = ?',
                (HISTORY_MAPPING_KEY_STATE, matched_db),
            )
        }
        cb_extra = cursor.execute(
            'SELECT extra_data FROM history_events WHERE identifier = ?',
            (cb_dep.identifier,),
        ).fetchone()[0]
        wallet_out_row = cursor.execute(
            'SELECT type, subtype, extra_data FROM history_events WHERE identifier = ?',
            (wallet_out.identifier,),
        ).fetchone()

    assert remaining_links == [(cb_dep.identifier, wallet_out.identifier)]
    assert matched_ids == {wallet_out.identifier}
    assert cb_extra is None  # stale Kraken matched_asset_movement metadata cleared
    assert wallet_out_row[0] == HistoryEventType.EXCHANGE_TRANSFER.serialize()
    assert wallet_out_row[1] == HistoryEventSubType.SPEND.serialize()
    assert json.loads(wallet_out_row[2])['matched_asset_movement']['group_identifier'] == cb_dep.group_identifier  # noqa: E501

    # Incremental pass carries basis through the surviving wallet_out -> cb_dep match and matches
    # a full rebuild.
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert _rows(database) == _full_rebuild_rows(database)
    assert _rows_by_id(database, 'basis_source')[cb_dep.identifier] == ('transfer_in',)
    assert _spend_row(database, str(cb_sell_id))[2] == FVal(1000)

    # The surviving match can still be cleanly unlinked later.
    _unlink_via_rest(database, wallet_out.identifier)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type = ?',
            (link_type,),
        ).fetchall() == []


def test_match_invalidation_queries_use_endpoint_indexes(database: DBHandler) -> None:
    """Both match-invalidation queries traverse mixed-direction multi-hop components and use
    endpoint indexes rather than scanning all links by `link_type` prefix."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        e1 = _add_evm_event(write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE)
        e2 = _add_evm_event(write_cursor, dbevents, at=2, event_type=HistoryEventType.SPEND)
        e3 = _add_evm_event(write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE)
        e4 = _add_evm_event(write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND)
        unlinked = _add_evm_event(write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND)
        assert e1.identifier is not None and e2.identifier is not None
        assert e3.identifier is not None and e4.identifier is not None
        assert unlinked.identifier is not None
        # Mixed directions: e2 -> e1, e2 -> e3, e3 -> e4 (connected component spanning t=1..4)
        _link_match(write_cursor, e2.identifier, e1.identifier)
        _link_match(write_cursor, e2.identifier, e3.identifier)
        _link_match(write_cursor, e3.identifier, e4.identifier)

        captured_cte_queries: list[tuple[str, tuple[Any, ...]]] = []
        orig_execute = write_cursor.execute

        def recording_execute(statement: str, *bindings: Any) -> Any:
            if 'WITH RECURSIVE' in statement:
                captured_cte_queries.append((statement, bindings))
            return orig_execute(statement, *bindings)

        with patch.object(write_cursor, 'execute', side_effect=recording_execute):
            # Verify multi-hop resolution from both ends and None for unlinked targets.
            assert dbevents.get_earliest_matched_component_ts(
                cursor=write_cursor,
                event_ids=[e4.identifier],
            ) == _ts_ms(1)
            assert dbevents.get_earliest_matched_component_ts(
                cursor=write_cursor,
                event_ids=[unlinked.identifier],
            ) is None

            # Deleting e4 marks cost basis stale back to e1 (t=1) across 3 hops.
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name IN (?, ?)',
                (
                    DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                    DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
                ),
            )
            assert dbevents.delete_events_and_track(
                write_cursor=write_cursor,
                where_clause='WHERE identifier = ?',
                where_bindings=(e4.identifier,),
            ) == 1

        assert database.get_static_cache(
            cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(_ts_ms(1))

        # Verify EXPLAIN QUERY PLAN for the actual production CTEs uses endpoint indexes.
        assert len(captured_cte_queries) == 3
        for statement, bindings in (captured_cte_queries[0], captured_cte_queries[2]):
            plan_lines = [
                row[3] for row in write_cursor.execute(
                    f'EXPLAIN QUERY PLAN {statement}',
                    *bindings,
                ).fetchall()
            ]
            assert any('left_event_id=?' in line for line in plan_lines), plan_lines
            assert any('right_event_id=?' in line for line in plan_lines), plan_lines
            assert not any('(link_type=?)' in line for line in plan_lines), plan_lines


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.UK])
def test_skipped_reverse_matched_in_blocks_later_out_and_cleans_transit(
        database: DBHandler,
        method: CostBasisMethod,
        queried_prices: list[tuple[str, Timestamp]],
) -> None:
    """When a reverse-timestamp matched `last_in_id` is skipped before its `OUT` leg runs
    (e.g. suppressed by an ignored-asset swap), `transit` stays blocked until `OUT` runs so
    `OUT` falls back to `spend`, any deferred sibling `IN` falls back to standalone oracle
    basis, and no transit bucket leaks into checkpoints."""
    dbevents = _init_cost_basis_db(database, method, swap_rule=True)
    swap_tx = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)
        _add_exchange_event(
            write_cursor, dbevents, at=1, amount='2', event_type=HistoryEventType.RECEIVE,
        )
        # IN1 at t=2 is deferred behind OUT at t=5
        in1 = _add_evm_event(
            write_cursor, dbevents, at=2, amount='1', event_type=HistoryEventType.RECEIVE,
        )
        # IN2 (= last_in_id) on TEST_ADDR2 at t=3 is skipped as the receive leg of an ignored BTC
        # swap BEFORE OUT runs at t=5 (different bucket from IN1 so it is not deferred behind IN1).
        _add_evm_event(
            write_cursor, dbevents, at=3, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND, asset=A_BTC,
            tx_ref=swap_tx, sequence_index=0, location_label=TEST_ADDR2,
        )
        in2 = _add_evm_event(
            write_cursor, dbevents, at=3, amount='1', event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE, asset=A_ETH,
            tx_ref=swap_tx, sequence_index=1, location_label=TEST_ADDR2,
        )
        sale = _add_exchange_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
        ) if method == CostBasisMethod.UK else None
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=5, amount='2', event_subtype=HistoryEventSubType.SPEND,
        )
        assert in1.identifier is not None and in2.identifier is not None
        assert withdrawal.identifier is not None
        _link_match(write_cursor, withdrawal.identifier, in1.identifier)
        _link_match(write_cursor, withdrawal.identifier, in2.identifier)

    assert process_cost_basis(database, database.msg_aggregator) is True
    basis_sources = _rows_by_id(database, 'basis_source')
    assert in2.identifier not in basis_sources
    # IN1 fell back to standalone oracle receive (not transfer_in from a half-drained transit).
    assert basis_sources[in1.identifier] == ('price_oracle',)
    if sale is not None:
        # Missing the skipped endpoint during planning forces a second pass and price lookup.
        assert queried_prices.count((A_ETH.identifier, _ts(1))) == 1
        assert _spend_row(database, str(sale))[2].is_close(FVal(5000) / 3)
    # OUT consumed its lots cleanly and no transit bucket leaked into the checkpoint.
    assert _rows_by_id(database, 'post_spend_basis_remaining')[withdrawal.identifier] == ('0',)
    _assert_no_transit_buckets(database, terminal_only=True)
    assert _rows(database) == _full_rebuild_rows(database)


@pytest.mark.usefixtures('queried_prices')
def test_purge_csv_preserves_sibling_surviving_match_and_adjustment(
        database: DBHandler,
) -> None:
    """Purging CSV-imported Kraken events linked to a Coinbase deposit that also has a surviving
    match to a wallet send keeps the surviving Coinbase-to-wallet link and its adjustment."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        kraken_wd = _add_asset_movement(
            write_cursor, dbevents, at=2, amount='1',
            event_subtype=HistoryEventSubType.SPEND, location=LOCATION_KRAKEN,
        )
        assert kraken_wd.identifier is not None
        dbevents.set_event_mapping_state(
            write_cursor=write_cursor,
            event=kraken_wd,
            mapping_state=HistoryMappingState.IMPORTED_FROM_CSV,
        )
        cb_dep = _add_asset_movement(
            write_cursor, dbevents, at=3, amount='1',
            event_subtype=HistoryEventSubType.RECEIVE, location=LOCATION_COINBASE,
        )
        wallet_out = _add_evm_event(
            write_cursor, dbevents, at=4, amount='1', event_type=HistoryEventType.SPEND,
            address=TEST_ADDR2,
        )
        # Adjustment event owned by Coinbase deposit's group (from its surviving wallet_out match)
        cb_adj = HistoryEvent(
            group_identifier=cb_dep.group_identifier,
            sequence_index=5,
            timestamp=_ts_ms(3),
            location=LOCATION_COINBASE,
            event_type=HistoryEventType.EXCHANGE_ADJUSTMENT,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.01'),
        )
        cb_adj.identifier = dbevents.add_history_event(
            write_cursor=write_cursor,
            event=cb_adj,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.MATCHED},
        )

    assert cb_dep.identifier is not None and wallet_out.identifier is not None
    assert cb_adj.identifier is not None
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=cb_dep, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=cb_dep, fee_event=None,
        matched_event=wallet_out, is_deposit=True,
    )

    assert dbevents.purge_csv_imported_events(location=LOCATION_KRAKEN) == 1

    link_type = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type = ?',
            (link_type,),
        ).fetchall() == [(cb_dep.identifier, wallet_out.identifier)]
        assert cursor.execute(
            'SELECT 1 FROM history_events WHERE identifier = ?',
            (cb_adj.identifier,),
        ).fetchone() is not None


def test_backup_restore_preserves_event_specific_rules_and_eth_staking_info(
        database: DBHandler,
) -> None:
    """In-place backup restoration does not cascade-delete `eth_staking_events_info` or
    `accounting_rule_events` rows referencing the restored event."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        wd = EthWithdrawalEvent(
            validator_index=42,
            timestamp=_ts_ms(2),
            amount=FVal('1'),
            withdrawal_address=TEST_ADDR1,
            is_exit=False,
        )
        wd.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=wd)
    assert wd.identifier is not None
    _add_rule(
        database=database,
        event_type=HistoryEventType.STAKING,
        event_subtype=HistoryEventSubType.REMOVE_ASSET,
        taxable=True,
        event_ids=[wd.identifier],
    )
    with database.user_write() as write_cursor:
        wd.notes = 'edited before restore'
        dbevents.edit_history_event(
            write_cursor=write_cursor,
            event=wd,
            mapping_state=HistoryMappingState.MATCHED,
            save_backup=True,
        )
        DBHistoryEvents.maybe_restore_history_events_from_backup(
            write_cursor=write_cursor,
            identifiers=[wd.identifier],
        )
        assert write_cursor.execute(
            'SELECT validator_index FROM eth_staking_events_info WHERE identifier = ?',
            (wd.identifier,),
        ).fetchone() == (42,)
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM accounting_rule_events WHERE event_id = ?',
            (wd.identifier,),
        ).fetchone() == (1,)


@pytest.mark.usefixtures('queried_prices')
def test_process_cost_basis_excludes_fully_ignored_groups_in_sql(
        database: DBHandler,
) -> None:
    """`process_cost_basis` filters out standalone and all-ignored groups in SQL so they
    never enter `_CostBasisPass.apply`, while still loading mixed-group ignored legs so
    mixed swaps involving an ignored asset are skipped as a whole."""
    dbevents = _init_cost_basis_db(database, swap_rule=True)
    ignored_asset = A_DAI
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=ignored_asset)
        buy_eth_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='2', group_identifier='buy-eth',
        )
        # Standalone ignored airdrop and all-ignored group: must never reach _CostBasisPass.apply
        _add_exchange_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.AIRDROP,
            asset=ignored_asset, amount='50', group_identifier='spam-airdrop',
        )
        _add_exchange_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=ignored_asset, amount='10', group_identifier='spam-swap', sequence_index=0,
        )
        _add_exchange_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=ignored_asset, amount='10', group_identifier='spam-swap', sequence_index=1,
        )
        # Mixed swap (ETH -> ignored_asset): both legs must load and the whole swap must skip
        mixed_spend_id = _add_exchange_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', group_identifier='mixed-swap', sequence_index=0,
        )
        _add_exchange_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=ignored_asset, amount='100', group_identifier='mixed-swap', sequence_index=1,
        )
        # Subsequent spend of all 2 ETH succeeds only because mixed-swap was skipped
        sell_eth_id = _add_exchange_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
            asset=A_ETH, amount='2', group_identifier='sell-all-eth',
        )

    seen_groups: list[str] = []
    original_apply = _CostBasisPass.apply

    def _spy_apply(self: _CostBasisPass, event: HistoryBaseEntry, *args: Any, **kwargs: Any) -> None:  # noqa: E501
        seen_groups.append(event.group_identifier)
        original_apply(self, event, *args, **kwargs)

    with patch.object(_CostBasisPass, 'apply', _spy_apply):
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert 'spam-airdrop' not in seen_groups
    assert 'spam-swap' not in seen_groups
    assert seen_groups.count('mixed-swap') == 2
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM event_cost_basis WHERE event_identifier = ?',
            (str(mixed_spend_id),),
        ).fetchone() is None
    assert _spend_row(database, str(sell_eth_id)) == (
        [(str(buy_eth_id), FVal(2))],
        FVal(8000),
        FVal(2000),
        FVal(0),
    )


def test_fully_ignored_groups_filter_uses_correlated_exists_for_bounded_replay(
        database: DBHandler,
) -> None:
    """Bounded replays use the correlated `EXISTS` predicate (keeping SQLite driven by the
    timestamp index and finding non-ignored siblings before `from_ts`), while unbounded queries
    keep the `IN` predicate."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DAI)
        # Mixed group spanning the checkpoint: non-ignored leg at t=1, ignored leg at t=5.
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', group_identifier='split-mixed', sequence_index=0,
        )
        _add_exchange_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_DAI, amount='100', group_identifier='split-mixed', sequence_index=1,
        )
        # Standalone ignored event at t=5: must still be excluded.
        _add_exchange_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.AIRDROP,
            asset=A_DAI, amount='50', group_identifier='standalone-ignored', sequence_index=0,
        )

    unbounded = HistoryEventFilterQuery.make(
        exclude_ignored_assets=False,
        exclude_fully_ignored_groups=True,
    )
    unbounded_sql, _ = unbounded.prepare()
    assert 'group_identifier IN (SELECT group_identifier FROM history_events WHERE ignored = 0)' in unbounded_sql  # noqa: E501

    bounded = HistoryEventFilterQuery.make(
        order_by_rules=[
            ('timestamp', True),
            ('group_identifier', True),
            ('sequence_index', True),
            ('history_events_identifier', True),
        ],
        exclude_ignored_assets=False,
        exclude_fully_ignored_groups=True,
        exclude_ignored_actions=True,
        exclude_untracked_withdrawals=True,
    )
    bounded.timestamp_filter.from_ts = Timestamp(_ts_ms(4))
    bounded.timestamp_filter.scaling_factor = None
    bounded_sql, bounded_bindings = bounded.prepare()
    assert 'EXISTS' in bounded_sql
    assert '+members.ignored = 0' in bounded_sql

    with database.conn.read_ctx() as cursor:
        events = dbevents.get_history_events_internal(cursor=cursor, filter_query=bounded)
        assert [ev.group_identifier for ev in events] == ['split-mixed']

        plan_rows = cursor.execute(
            f'EXPLAIN QUERY PLAN SELECT {bounded.get_columns()} {bounded.get_join_query()} '
            f'{bounded_sql}',
            bounded_bindings,
        ).fetchall()
        plan_text = '\n'.join(str(row[3]) for row in plan_rows)
        assert 'idx_history_events_timestamp' in plan_text


@pytest.mark.usefixtures('queried_prices')
def test_rematching_exchange_deposit_drops_displaced_reverse_edge(
        database: DBHandler,
) -> None:
    """Rematching an exchange deposit to a new withdrawal removes the displaced reverse edge
    and `load_asset_movement_matches` ignores any obsolete one-way reverse edge already stored."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        # Two Kraken lots: 1 ETH @ 1,000 (at=1) and 1 ETH @ 3,000 (at=3).
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        _add_exchange_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_a = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_b = _add_asset_movement(
            write_cursor, dbevents, at=4, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        deposit = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_COINBASE, location_label='coinbase',
        )
        sell_id = _add_exchange_event(
            write_cursor, dbevents, at=6, event_type=HistoryEventType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_COINBASE, location_label='coinbase',
        )

    assert wd_a.identifier is not None and wd_b.identifier is not None
    assert deposit.identifier is not None

    # Match withdrawal A -> deposit, then rematch withdrawal B -> same deposit.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_a, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_b, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=False,
    )

    link_type_db = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
    with database.conn.read_ctx() as cursor:
        edges = set(cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type = ?',
            (link_type_db,),
        ).fetchall())
    assert edges == {(wd_b.identifier, deposit.identifier), (deposit.identifier, wd_b.identifier)}

    assert process_cost_basis(database, database.msg_aggregator) is True
    # Only withdrawal B (which carried the 2,000 lot at=3 after A spent the 1,000 lot at=1) funds
    # the Coinbase deposit; if A's reverse edge survived, Coinbase would carry 3,000 of basis.
    _consumed, _pnl, basis_removed, _rem = _spend_row(database, str(sell_id))
    assert basis_removed == FVal(2000)

    # Also verify obsolete one-way reverse edges already stored in older DBs are ignored.
    with database.user_write() as write_cursor:
        _link_match(write_cursor, deposit.identifier, wd_a.identifier)
        database.wipe_cost_basis(write_cursor)
    assert process_cost_basis(database, database.msg_aggregator) is True
    _consumed2, _pnl2, basis_removed2, _rem2 = _spend_row(database, str(sell_id))
    assert basis_removed2 == FVal(2000)


@pytest.mark.usefixtures('queried_prices')
def test_unrelated_insert_between_swap_legs_preserves_ignored_group_skip(
        database: DBHandler,
) -> None:
    """Inserting an unrelated non-ignored event between an ETH spend and its ignored DAI receive
    must not alter pairing on either incremental replay or full rebuild."""
    dbevents = _init_cost_basis_db(database, swap_rule=True)
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DAI)
        buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', group_identifier='buy-eth',
        )
        spend_id = _add_exchange_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', group_identifier='swap-ignored-dai', sequence_index=0,
        )
        _add_exchange_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_DAI, amount='2000', group_identifier='swap-ignored-dai', sequence_index=1,
        )
        later_sell_id = _add_exchange_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
            asset=A_ETH, amount='1', group_identifier='sell-eth',
        )

    assert process_cost_basis(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM event_cost_basis WHERE event_identifier = ?',
            (str(spend_id),),
        ).fetchone() is None

    # Insert an unrelated non-ignored USD receive at t=3 between the spend (t=2) and receive (t=4).
    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=A_USD, amount='100', group_identifier='unrelated-usd',
        )
    assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        incremental_rows = cursor.execute(
            'SELECT event_identifier, direction, basis_per_unit, realized_pnl, basis_removed '
            'FROM event_cost_basis ORDER BY timestamp, event_identifier',
        ).fetchall()

    # Full rebuild must produce the exact same rows as the incremental replay.
    with database.user_write() as write_cursor:
        database.wipe_cost_basis(write_cursor)
    assert process_cost_basis(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        full_rebuild_rows = cursor.execute(
            'SELECT event_identifier, direction, basis_per_unit, realized_pnl, basis_removed '
            'FROM event_cost_basis ORDER BY timestamp, event_identifier',
        ).fetchall()

    assert incremental_rows == full_rebuild_rows
    assert all(row[0] != str(spend_id) for row in full_rebuild_rows)
    assert _spend_row(database, str(later_sell_id)) == (
        [(str(buy_id), FVal(1))],
        FVal(4000),
        FVal(1000),
        FVal(0),
    )


def test_mixed_asset_multi_in_match_normalizes_mkr_sky_and_falls_back_post_penalty(
        database: DBHandler,
) -> None:
    """A 1 MKR withdrawal (basis 2,400) split into 0.5 MKR + 12,000 SKY allocates 1,200 basis to
    each receipt pre-penalty, and falls back to standalone treatment after the upgrade penalty."""
    dbevents = _init_cost_basis_db(database)

    def _mock_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_MKR:
            return Price(FVal(2400))
        if from_asset == SKY_ASSET:
            return Price(FVal('0.1'))
        return Price(FVal(1))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.side_effect = _mock_price
        # 1. Pre-penalty timestamps (1970 / well before 2025-09-18): 1 MKR = 24,000 SKY.
        with database.user_write() as write_cursor:
            _add_exchange_event(
                write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
                asset=A_MKR, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
            )
            wd = _add_asset_movement(
                write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
                asset=A_MKR, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
            )
            mkr_recv = _add_evm_event(
                write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
                asset=A_MKR, amount='0.5',
            )
            sky_recv = _add_evm_event(
                write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
                asset=SKY_ASSET, amount='12000',
            )
            assert wd.identifier is not None
            assert mkr_recv.identifier is not None and sky_recv.identifier is not None
            _link_match(write_cursor, wd.identifier, mkr_recv.identifier)
            _link_match(write_cursor, wd.identifier, sky_recv.identifier)

        assert process_cost_basis(database, database.msg_aggregator) is True
        with database.conn.read_ctx() as cursor:
            mkr_row = cursor.execute(
                'SELECT basis_per_unit, basis_source FROM event_cost_basis '
                'WHERE event_identifier = ?',
                (str(mkr_recv.identifier),),
            ).fetchone()
            sky_row = cursor.execute(
                'SELECT basis_per_unit, basis_source FROM event_cost_basis '
                'WHERE event_identifier = ?',
                (str(sky_recv.identifier),),
            ).fetchone()
        assert mkr_row == ('2400', BasisSource.TRANSFER_IN.value)
        assert sky_row == ('0.1', BasisSource.TRANSFER_IN.value)

        # 2. Post-penalty timestamp (>= 2025-09-18): fixed 24,000 rate is unreliable, so the
        # component falls back to standalone treatment (not TRANSFER_IN).
        post_penalty_base = 1760000000  # 2025-10-09 UTC
        with database.user_write() as write_cursor:
            wd2 = _add_asset_movement(
                write_cursor, dbevents, timestamp_ms=TimestampMS(post_penalty_base * 1000),
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_MKR, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
            )
            mkr_recv2 = _add_evm_event(
                write_cursor, dbevents, timestamp_ms=TimestampMS((post_penalty_base + 10) * 1000),
                event_type=HistoryEventType.RECEIVE,
                asset=A_MKR, amount='0.5',
            )
            sky_recv2 = _add_evm_event(
                write_cursor, dbevents, timestamp_ms=TimestampMS((post_penalty_base + 20) * 1000),
                event_type=HistoryEventType.RECEIVE,
                asset=SKY_ASSET, amount='12000',
            )
            assert wd2.identifier is not None
            assert mkr_recv2.identifier is not None and sky_recv2.identifier is not None
            _link_match(write_cursor, wd2.identifier, mkr_recv2.identifier)
            _link_match(write_cursor, wd2.identifier, sky_recv2.identifier)
            mark_stale_from_ts(
                write_cursor=write_cursor,
                from_ts=TimestampMS(post_penalty_base * 1000),
                include_balances=False,
            )

        assert process_cost_basis(database, database.msg_aggregator) is True
        with database.conn.read_ctx() as cursor:
            mkr_row2 = cursor.execute(
                'SELECT basis_source FROM event_cost_basis WHERE event_identifier = ?',
                (str(mkr_recv2.identifier),),
            ).fetchone()
            sky_row2 = cursor.execute(
                'SELECT basis_source FROM event_cost_basis WHERE event_identifier = ?',
                (str(sky_recv2.identifier),),
            ).fetchone()
        assert mkr_row2 == (BasisSource.PRICE_ORACLE.value,)
        assert sky_row2 == (BasisSource.PRICE_ORACLE.value,)


@pytest.mark.usefixtures('queried_prices')
def test_incremental_pass_reuses_cached_matches_and_invalidates_on_changes(
        database: DBHandler,
) -> None:
    """An incremental pass appending a new event reuses cached validated match components without
    reloading endpoints, while link changes, endpoint edits, and eligibility changes invalidate."""
    from rotkehlchen.accounting.cost_basis import matched_transfers as mt_module

    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='2', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        recv = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1',
        )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd, fee_event=None,
        matched_event=recv, is_deposit=False, allow_adding_adjustments=False,
    )

    with patch.object(
        mt_module,
        'load_asset_movement_matches',
        wraps=mt_module.load_asset_movement_matches,
    ) as spy_load:
        # Pass 1: cold cache loads matches once.
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert spy_load.call_count == 1

        # Pass 2: appending a new unrelated event hits the match cache (no reload).
        with database.user_write() as write_cursor:
            _add_exchange_event(
                write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
                asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert spy_load.call_count == 1

        # Pass 3: editing a matched endpoint invalidates the cache.
        recv.amount = FVal('0.9')
        with database.user_write() as write_cursor:
            dbevents.edit_history_event(write_cursor=write_cursor, event=recv, mapping_state=None)
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert spy_load.call_count == 2

        # Pass 4: changing match eligibility (ignored actions) invalidates the cache.
        with database.user_write() as write_cursor:
            database.add_to_ignored_action_ids(
                write_cursor=write_cursor,
                identifiers=[recv.group_identifier],
            )
            mark_stale_from_ts(
                write_cursor=write_cursor,
                from_ts=_ts_ms(1),
                include_balances=False,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert spy_load.call_count == 3

        # Pass 5: bulk updates via `update_events_and_track` invalidate the cache.
        assert recv.identifier is not None
        with database.user_write() as write_cursor:
            dbevents.update_events_and_track(
                write_cursor=write_cursor,
                where_clause='WHERE identifier = ?',
                where_bindings=(recv.identifier,),
                set_clause='SET amount = ?',
                set_bindings=('0.8',),
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert spy_load.call_count == 4

        # Pass 6: replacing `database.conn` (as `import_unencrypted` does) invalidates the cache.
        database.disconnect()
        database._connect()
        with database.user_write() as write_cursor:
            mark_stale_from_ts(
                write_cursor=write_cursor,
                from_ts=_ts_ms(4),
                include_balances=False,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert spy_load.call_count == 5

        # Pass 7: unlinking invalidates the cache.
        assert wd.identifier is not None
        _unlink_via_rest(database, wd.identifier)
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert spy_load.call_count == 6


@pytest.mark.usefixtures('queried_prices')
def test_add_history_events_update_existing_invalidates_match_cache(
        database: DBHandler,
) -> None:
    """Refreshing a matched endpoint via `add_history_events(..., update_existing=True)` bumps
    the match cache version so incremental replay recalculates the split and matches a cold
    cache full rebuild."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        recv1 = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='0.5',
        )
        recv2 = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='0.5',
        )
        assert wd.identifier is not None
        assert recv1.identifier is not None and recv2.identifier is not None
        _link_match(write_cursor, wd.identifier, recv1.identifier)
        _link_match(write_cursor, wd.identifier, recv2.identifier)

    # Initial pass: 1 ETH (basis 1,000) split equally across two 0.5 ETH receipts -> 1,000/ETH.
    assert process_cost_basis(database, database.msg_aggregator) is True
    assert FVal(_rows_by_id(database, 'basis_per_unit')[recv1.identifier][0]) == FVal(1000)

    # Refresh recv2 from 0.5 ETH to 1 ETH in place while the in-memory match cache is warm.
    recv2.amount = FVal('1')
    with database.user_write() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[recv2],
            update_existing=True,
        )

    assert process_cost_basis(database, database.msg_aggregator) is True
    replayed_rows = _rows(database)
    # 1,000 basis split 0.5 / 1.5 = 1/3 to recv1 -> (1000/3) / 0.5 = 2000/3 (~666.67) per ETH.
    recv1_basis = FVal(_rows_by_id(database, 'basis_per_unit')[recv1.identifier][0])
    assert abs(recv1_basis - FVal(1000) / FVal('1.5')) < FVal('1e-10')

    # Compare incremental replay against a full rebuild on a fresh connection (cold match cache).
    database.disconnect()
    database._connect()
    assert replayed_rows == _full_rebuild_rows(database)


def test_basis_transfer_holds_lots_in_transit_until_receiving_leg(
        database: DBHandler,
) -> None:
    """A basis transfer debits the source at its outgoing leg and holds the lots in transit
    until its receiving leg runs, so an unrelated spend on the destination bucket between the
    two legs cannot consume basis from the future receipt."""
    dbevents = _init_cost_basis_db(database)
    _add_rule(
        database=database,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        taxable=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    prices = {
        (A_ETH.identifier, _ts(1)): FVal('1000'),
        (A_DAI.identifier, _ts(3)): FVal('1'),
        (A_DAI.identifier, _ts(5)): FVal('2'),
    }

    def fake_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if (price := prices.get((from_asset.identifier, timestamp))) is not None:
            return Price(price)
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    tx_bt = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        buy_eth = _add_evm_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1',
        )
        # Basis transfer: ETH OUT at t=2, DAI IN at t=4 (same group_identifier).
        _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_ETH, amount='1', tx_ref=tx_bt, sequence_index=0,
        )
        # Intervening unrelated DAI spend at t=3 before the DAI receive at t=4.
        intervening_dai_sell = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND,
            asset=A_DAI, amount='1000',
        )
        dai_recv = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_DAI, amount='1000', tx_ref=tx_bt, sequence_index=1,
        )
        later_dai_sell = _add_evm_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.SPEND,
            asset=A_DAI, amount='1000',
        )

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        historian.return_value.query_historical_price = fake_price
        assert process_cost_basis(database, database.msg_aggregator) is True

        assert buy_eth.identifier is not None
        assert intervening_dai_sell.identifier is not None
        assert dai_recv.identifier is not None
        assert later_dai_sell.identifier is not None

        # Intervening DAI sale at t=3 must consume zero basis (not the future t=4 receipt).
        assert _spend_row(database, str(intervening_dai_sell.identifier)) == (
            [], FVal(1000), FVal(0), FVal(0),
        )
        assert _rows_by_id(database, 'basis_per_unit, basis_source')[dai_recv.identifier] == (
            '1', BasisSource.TRANSFER_IN.value,
        )
        # Later DAI sale at t=5 consumes the carried ETH lot (1,000 DAI) with 1,000 basis.
        assert _spend_row(database, str(later_dai_sell.identifier)) == (
            [(str(buy_eth.identifier), FVal(1000))], FVal(1000), FVal(1000), FVal(0),
        )

        # Incremental replay from t=3 (between the OUT and IN legs) must match full rebuild.
        expected_rows = _rows(database)
        with database.user_write() as write_cursor:
            mark_stale_from_ts(
                write_cursor=write_cursor, from_ts=_ts_ms(3), include_balances=False,
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert _rows(database) == expected_rows


def test_mixed_asset_multi_out_single_in_normalizes_mkr_sky_and_falls_back_post_penalty(
        database: DBHandler,
) -> None:
    """A mixed-asset multi-OUT component (0.5 MKR + 12,000 SKY) into a single 24,000 SKY receipt
    normalizes outgoing lots into a common unit before pooling pre-penalty, and falls back to
    standalone treatment after the upgrade penalty."""
    dbevents = _init_cost_basis_db(database)

    def _mock_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        del to_asset
        if from_asset == A_MKR:
            return Price(FVal(2400))
        if from_asset == SKY_ASSET:
            if timestamp == _ts(6):
                return Price(FVal('0.25'))
            return Price(FVal('0.2'))
        return Price(FVal(1))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.side_effect = _mock_price
        # 1. Pre-penalty: 0.5 MKR (basis 1,200) + 12,000 SKY (basis 2,400) -> 24,000 SKY deposit.
        with database.user_write() as write_cursor:
            buy_mkr = _add_evm_event(
                write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
                asset=A_MKR, amount='0.5',
            )
            buy_sky = _add_evm_event(
                write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE,
                asset=SKY_ASSET, amount='12000',
            )
            send_mkr = _add_evm_event(
                write_cursor, dbevents, at=3, event_type=HistoryEventType.SPEND,
                asset=A_MKR, amount='0.5',
            )
            send_sky = _add_evm_event(
                write_cursor, dbevents, at=4, event_type=HistoryEventType.SPEND,
                asset=SKY_ASSET, amount='12000',
            )
            dep_sky = _add_asset_movement(
                write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.RECEIVE,
                asset=SKY_ASSET, amount='24000',
                location=LOCATION_COINBASE, location_label='coinbase',
            )
            sell_first_half = _add_exchange_event(
                write_cursor, dbevents, at=6, event_type=HistoryEventType.SPEND,
                asset=SKY_ASSET, amount='12000',
                location=LOCATION_COINBASE, location_label='coinbase',
            )
            sell_second_half = _add_exchange_event(
                write_cursor, dbevents, at=7, event_type=HistoryEventType.SPEND,
                asset=SKY_ASSET, amount='12000',
                location=LOCATION_COINBASE, location_label='coinbase',
            )
            assert buy_mkr.identifier is not None and buy_sky.identifier is not None
            assert send_mkr.identifier is not None and send_sky.identifier is not None
            assert dep_sky.identifier is not None
            _link_match(write_cursor, dep_sky.identifier, send_mkr.identifier)
            _link_match(write_cursor, dep_sky.identifier, send_sky.identifier)

        assert process_cost_basis(database, database.msg_aggregator) is True
        # FIFO: first 12,000 SKY comes from the normalized 0.5 MKR lot (basis 1,200, not 2,399.95).
        assert _spend_row(database, str(sell_first_half)) == (
            [(str(buy_mkr.identifier), FVal(12000))], FVal(1800), FVal(1200), FVal(2400),
        )
        assert _spend_row(database, str(sell_second_half)) == (
            [(str(buy_sky.identifier), FVal(12000))], FVal(0), FVal(2400), FVal(0),
        )

        # 2. Post-penalty: mixed-unit OUTs into one receipt fall back to standalone oracle basis.
        post_penalty_base = 1760000000
        with database.user_write() as write_cursor:
            send_mkr2 = _add_evm_event(
                write_cursor, dbevents, timestamp_ms=TimestampMS(post_penalty_base * 1000),
                event_type=HistoryEventType.SPEND,
                asset=A_MKR, amount='0.5',
            )
            send_sky2 = _add_evm_event(
                write_cursor, dbevents, timestamp_ms=TimestampMS((post_penalty_base + 10) * 1000),
                event_type=HistoryEventType.SPEND,
                asset=SKY_ASSET, amount='12000',
            )
            dep_sky2 = _add_asset_movement(
                write_cursor, dbevents, timestamp_ms=TimestampMS((post_penalty_base + 20) * 1000),
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=SKY_ASSET, amount='24000',
                location=LOCATION_COINBASE, location_label='coinbase',
            )
            assert send_mkr2.identifier is not None and send_sky2.identifier is not None
            assert dep_sky2.identifier is not None
            _link_match(write_cursor, dep_sky2.identifier, send_mkr2.identifier)
            _link_match(write_cursor, dep_sky2.identifier, send_sky2.identifier)
            mark_stale_from_ts(
                write_cursor=write_cursor,
                from_ts=TimestampMS(post_penalty_base * 1000),
                include_balances=False,
            )

        assert process_cost_basis(database, database.msg_aggregator) is True
        assert _rows_by_id(database, 'basis_source')[dep_sky2.identifier] == (
            BasisSource.PRICE_ORACLE.value,
        )


def test_rematching_cleans_up_displaced_movement_metadata_and_adjustment(
        database: DBHandler,
) -> None:
    """Rematching a deposit from withdrawal A (1 ETH) to withdrawal B (1.1 ETH) restores A's
    matched metadata and deletes A's obsolete 0.1 ETH adjustment in the rematch transaction,
    while preserving any surviving match on a displaced endpoint."""
    dbevents = _init_cost_basis_db(database)
    matched_db = HistoryMappingState.MATCHED.serialize_for_db()
    adj_type_db = HistoryEventType.EXCHANGE_ADJUSTMENT.serialize()
    link_type_db = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()

    with database.user_write() as write_cursor:
        wd_a = _add_asset_movement(
            write_cursor, dbevents, at=1, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_b = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1.1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        deposit = _add_asset_movement(
            write_cursor, dbevents, at=3, event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH, amount='1.1', location=LOCATION_COINBASE, location_label='coinbase',
        )

    assert wd_a.identifier is not None and wd_b.identifier is not None
    assert deposit.identifier is not None

    # 1. Match withdrawal A (1 ETH) to deposit (1.1 ETH) -> creates 0.1 ETH adjustment in A's group
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_a, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT amount FROM history_events WHERE group_identifier=? AND type=?',
            (wd_a.group_identifier, adj_type_db),
        ).fetchall() == [('0.1',)]

    # 2. Rematch deposit (1.1 ETH) to withdrawal B (1.1 ETH) -> A must be restored & cleaned up.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_b, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        # A's synthetic 0.1 ETH adjustment is removed.
        assert cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=? AND type=?',
            (wd_a.group_identifier, adj_type_db),
        ).fetchall() == []
        # A's matched metadata and MATCHED mapping state are cleared.
        extra_raw = cursor.execute(
            'SELECT extra_data FROM history_events WHERE identifier=?',
            (wd_a.identifier,),
        ).fetchone()[0]
        assert MATCHED_ASSET_MOVEMENT_KEY not in (json.loads(extra_raw) if extra_raw else {})
        assert cursor.execute(
            'SELECT 1 FROM history_events_mappings WHERE parent_identifier=? AND name=? AND value=?',  # noqa: E501
            (wd_a.identifier, HISTORY_MAPPING_KEY_STATE, matched_db),
        ).fetchone() is None

    # 3. Unlinking B leaves A, B, and deposit all clean with no orphaned adjustments or metadata.
    _unlink_via_rest(database, wd_b.identifier)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events WHERE type=?',
            (adj_type_db,),
        ).fetchall() == []
        assert cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (link_type_db,),
        ).fetchall() == []

    # 4. Surviving match preservation: A matched to both wallet W and deposit D2; rematching D2
    # to B removes A<->D2 metadata/link while keeping A->W and A's surviving left-side state intact
    with database.user_write() as write_cursor:
        wallet_recv = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1',
        )
        deposit2 = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH, amount='1.1', location=LOCATION_COINBASE, location_label='coinbase',
        )
    assert wallet_recv.identifier is not None and deposit2.identifier is not None

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_a, fee_event=None,
        matched_event=wallet_recv, is_deposit=False, allow_adding_adjustments=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_a, fee_event=None,
        matched_event=deposit2, is_deposit=False, allow_adding_adjustments=True,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_b, fee_event=None,
        matched_event=deposit2, is_deposit=False, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        surviving_edges = set(cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (link_type_db,),
        ).fetchall())
        assert surviving_edges == {
            (wd_a.identifier, wallet_recv.identifier),
            (wd_b.identifier, deposit2.identifier),
            (deposit2.identifier, wd_b.identifier),
        }
        # Right-side metadata from D2 was restored on A, while A->W link survived.
        extra_raw_a = cursor.execute(
            'SELECT extra_data FROM history_events WHERE identifier=?',
            (wd_a.identifier,),
        ).fetchone()[0]
        assert MATCHED_ASSET_MOVEMENT_KEY not in (json.loads(extra_raw_a) if extra_raw_a else {})


def test_global_collection_change_invalidates_match_cache_and_rewinds_materialized_rows(
        database: DBHandler,
) -> None:
    """Changing `multiasset_mappings` in GlobalDB invalidates the match cache and triggers a
    rewind both when an unrelated event is appended and when nothing in the user DB is stale."""
    dbevents = _init_cost_basis_db(database)

    def _mock_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        del to_asset, timestamp
        if from_asset == A_ETH:
            return Price(FVal(1000))
        if from_asset == A_WETH:
            return Price(FVal(2500))
        return Price(FVal(1))

    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        weth_recv = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=A_WETH, amount='1',
        )
        assert wd.identifier is not None and weth_recv.identifier is not None
        _link_match(write_cursor, wd.identifier, weth_recv.identifier)

    with GlobalDBHandler().conn.read_ctx() as gcursor:
        saved_mappings = gcursor.execute(
            'SELECT collection_id, asset FROM multiasset_mappings WHERE asset = ?',
            (A_WETH.identifier,),
        ).fetchall()
    assert len(saved_mappings) != 0

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.side_effect = _mock_price
        # Initial pass: ETH -> WETH is valid because both belong to ETH's collection.
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert _rows_by_id(database, 'basis_per_unit, basis_source')[weth_recv.identifier] == (
            '1000', BasisSource.TRANSFER_IN.value,
        )

        try:
            # 1. Remove WETH from its collection and append an unrelated event: incremental replay
            # must invalidate the match cache, rewind to t=2, and give WETH standalone basis.
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.execute(
                    'DELETE FROM multiasset_mappings WHERE asset = ?',
                    (A_WETH.identifier,),
                )
            with database.user_write() as write_cursor:
                _add_exchange_event(
                    write_cursor, dbevents, at=5, event_type=HistoryEventType.RECEIVE,
                    asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
                )
            assert process_cost_basis(database, database.msg_aggregator) is True
            incremental_rows = _rows(database)
            assert _rows_by_id(database, 'basis_per_unit, basis_source')[weth_recv.identifier] == (
                '2500', BasisSource.PRICE_ORACLE.value,
            )
            database.disconnect()
            database._connect()
            assert incremental_rows == _full_rebuild_rows(database)

            # 2. Restore WETH to its collection WITHOUT touching the user DB (nothing stale in
            # user DB): freshness checks and process_cost_basis must detect the collection
            # revision change and restore TRANSFER_IN.
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.executemany(
                    'INSERT OR IGNORE INTO multiasset_mappings(collection_id, asset) VALUES (?, ?)',  # noqa: E501
                    saved_mappings,
                )
            with database.conn.read_ctx() as cursor:
                assert database.get_static_cache(
                    cursor=cursor,
                    name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                ) is None
                assert get_unprocessed_from_ts(cursor=cursor, database=database) == wd.timestamp

            assert process_cost_basis(database, database.msg_aggregator) is True
            restored_rows = _rows(database)
            assert _rows_by_id(database, 'basis_per_unit, basis_source')[weth_recv.identifier] == (
                '1000', BasisSource.TRANSFER_IN.value,
            )
            database.disconnect()
            database._connect()
            assert restored_rows == _full_rebuild_rows(database)
        finally:
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.executemany(
                    'INSERT OR IGNORE INTO multiasset_mappings(collection_id, asset) VALUES (?, ?)',  # noqa: E501
                    saved_mappings,
                )


@pytest.mark.parametrize('case', ['ignored_receive_preserves_lot', 'non_ignored_swap_and_fee'])
@pytest.mark.usefixtures('queried_prices')
def test_non_ignored_approval_transparent_to_swap_lookahead_and_fees(
        database: DBHandler,
        case: str,
) -> None:
    """A non-ignored zero-amount approval between a swap's spend and ignored receive leg stays
    transparent so the ignored swap group is skipped and preserves the ETH lot for a later sale.
    Non-ignored approvals between swap legs and fees also remain transparent for non-ignored swaps."""  # noqa: E501
    if case == 'ignored_receive_preserves_lot':
        with database.user_write() as write_cursor:
            database.add_to_ignored_assets(write_cursor, A_DAI)

        tx_ignored_swap = make_evm_tx_hash()
        acquired, ignored_swap_spend, _approve, _ignored_dai, later_sale = _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
                _event(
                    at=2, amount='1', event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.SPEND,
                    tx_ref=tx_ignored_swap, sequence_index=0,
                ),
                _event(
                    at=2, amount='0', event_type=HistoryEventType.INFORMATIONAL,
                    event_subtype=HistoryEventSubType.APPROVE, asset=A_WETH,
                    tx_ref=tx_ignored_swap, sequence_index=1,
                ),
                _event(
                    at=2, amount='3000', event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.RECEIVE, asset=A_DAI,
                    tx_ref=tx_ignored_swap, sequence_index=2,
                ),
                _event(at=4, amount='1', event_type=HistoryEventType.SPEND),
            ],
        )
        row_ids = {row[0] for row in _rows(database, 'event_identifier')}
        assert int(ignored_swap_spend) not in row_ids
        assert _spend_row(database, later_sale) == (
            [(acquired, FVal(1))], FVal(3000), FVal(1000), FVal(0),
        )
        return

    tx_fee_swap = make_evm_tx_hash()
    acquired, swap_spend, *_rest = _process(
        database=database,
        method=CostBasisMethod.FIFO,
        include_fees_in_cost_basis=True,
        events=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(
                at=5, amount='1', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND, tx_ref=tx_fee_swap, sequence_index=0,
            ),
            _event(
                at=5, amount='0', event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.APPROVE, asset=A_WETH,
                tx_ref=tx_fee_swap, sequence_index=1,
            ),
            _event(
                at=5, amount='5000', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD,
                tx_ref=tx_fee_swap, sequence_index=2,
            ),
            _event(
                at=5, amount='0', event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.APPROVE, asset=A_WETH,
                tx_ref=tx_fee_swap, sequence_index=3,
            ),
            _event(
                at=5, amount='150', event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE, asset=A_USD,
                tx_ref=tx_fee_swap, sequence_index=4,
            ),
        ],
    )
    assert _spend_row(database, swap_spend) == (
        [(acquired, FVal(1))], FVal(3850), FVal(1000), FVal(0),
    )


def test_global_collection_change_marks_cost_basis_queries_stale_until_reprocessed(
        database: DBHandler,
) -> None:
    """Removing a matched asset from its GlobalDB collection while the user DB is otherwise
    current must immediately surface in `get_unprocessed_from_ts`, `query_events_cost_basis`,
    and `query_realized_pnl`, whereas unrelated collection changes must not mark rows stale.
    """
    dbevents = _init_cost_basis_db(database)

    def _mock_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        del to_asset, timestamp
        if from_asset == A_ETH:
            return Price(FVal(1000))
        if from_asset == A_WETH:
            return Price(FVal(2500))
        return Price(FVal(1))

    with database.user_write() as write_cursor:
        eth_buy_id = _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        weth_recv = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=A_WETH, amount='1',
        )
        assert wd.identifier is not None and weth_recv.identifier is not None
        _link_match(write_cursor, wd.identifier, weth_recv.identifier)

    all_ids = [eth_buy_id, wd.identifier, weth_recv.identifier]
    with GlobalDBHandler().conn.read_ctx() as gcursor:
        saved_weth_mappings = gcursor.execute(
            'SELECT collection_id, asset FROM multiasset_mappings WHERE asset = ?',
            (A_WETH.identifier,),
        ).fetchall()
        saved_btc_mappings = gcursor.execute(
            'SELECT collection_id, asset FROM multiasset_mappings WHERE asset = ?',
            (A_BTC.identifier,),
        ).fetchall()
    assert len(saved_weth_mappings) != 0 and len(saved_btc_mappings) != 0

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.side_effect = _mock_price
        assert process_cost_basis(database, database.msg_aggregator) is True

        initial_events = query_events_cost_basis(database=database, event_identifiers=all_ids)
        assert initial_events['stale'] == []
        assert initial_events['entries'][str(weth_recv.identifier)][0]['basis_source'] == (
            BasisSource.TRANSFER_IN.value
        )
        assert query_realized_pnl(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
            group_by=None,
        )['stale'] is False

        try:
            # An unrelated collection edit (BTC) leaves the ETH->WETH profile fresh.
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.execute(
                    'DELETE FROM multiasset_mappings WHERE asset = ?',
                    (A_BTC.identifier,),
                )
            with database.conn.read_ctx() as cursor:
                assert get_unprocessed_from_ts(cursor=cursor, database=database) is None
            assert query_events_cost_basis(
                database=database,
                event_identifiers=all_ids,
            )['stale'] == []
            assert query_realized_pnl(
                database=database,
                filter_query=HistoryEventFilterQuery.make(),
                group_by=None,
            )['stale'] is False

            # Removing WETH from its collection without touching the user DB marks events from
            # the affected match (t=2) onward stale and hides the old TRANSFER_IN row.
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.execute(
                    'DELETE FROM multiasset_mappings WHERE asset = ?',
                    (A_WETH.identifier,),
                )
            with database.conn.read_ctx() as cursor:
                assert database.get_static_cache(
                    cursor=cursor,
                    name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                ) is None
                assert get_unprocessed_from_ts(cursor=cursor, database=database) == wd.timestamp

            stale_events = query_events_cost_basis(database=database, event_identifiers=all_ids)
            assert stale_events['stale'] == sorted([wd.identifier, weth_recv.identifier])
            assert str(eth_buy_id) in stale_events['entries']
            assert str(wd.identifier) not in stale_events['entries']
            assert str(weth_recv.identifier) not in stale_events['entries']
            assert query_realized_pnl(
                database=database,
                filter_query=HistoryEventFilterQuery.make(),
                group_by=None,
            )['stale'] is True

            # Simulating an out-of-band reopen / reconnect still detects the collection change.
            database.disconnect()
            database._connect()
            reopened_events = query_events_cost_basis(database=database, event_identifiers=all_ids)
            assert reopened_events['stale'] == sorted([wd.identifier, weth_recv.identifier])
            assert str(weth_recv.identifier) not in reopened_events['entries']

            # Running the pass rewrites WETH with standalone basis and clears staleness.
            assert process_cost_basis(database, database.msg_aggregator) is True
            refreshed_events = query_events_cost_basis(
                database=database,
                event_identifiers=all_ids,
            )
            assert refreshed_events['stale'] == []
            assert refreshed_events['entries'][str(weth_recv.identifier)][0]['basis_per_unit'] == (
                '2500'
            )
            assert refreshed_events['entries'][str(weth_recv.identifier)][0]['basis_source'] == (
                BasisSource.PRICE_ORACLE.value
            )
            assert query_realized_pnl(
                database=database,
                filter_query=HistoryEventFilterQuery.make(),
                group_by=None,
            )['stale'] is False
            with database.conn.read_ctx() as cursor:
                assert get_unprocessed_from_ts(cursor=cursor, database=database) is None
        finally:
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.executemany(
                    'INSERT OR IGNORE INTO multiasset_mappings(collection_id, asset) VALUES (?, ?)',  # noqa: E501
                    [*saved_weth_mappings, *saved_btc_mappings],
                )


def test_rematching_preserves_user_edits_on_displaced_endpoint(
        database: DBHandler,
) -> None:
    """Restoring a displaced (or explicitly unlinked) match endpoint undoes only match-modified
    fields while preserving later user edits to amount, timestamp, notes, location_label,
    non-match extra_data keys, and onchain address."""
    dbevents = _init_cost_basis_db(database)
    matched_db = HistoryMappingState.MATCHED.serialize_for_db()
    customized_db = HistoryMappingState.CUSTOMIZED.serialize_for_db()

    with database.user_write() as write_cursor:
        wd_a = _add_asset_movement(
            write_cursor, dbevents, at=1, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        deposit = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_COINBASE, location_label='coinbase',
        )
        wd_b = _add_asset_movement(
            write_cursor, dbevents, at=3, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
    assert wd_a.identifier is not None and wd_b.identifier is not None
    assert deposit.identifier is not None

    # 1. Match withdrawal A to deposit, then edit A through the history editor path.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_a, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=False,
    )
    edited_ts = _ts_ms(10)
    wd_a.amount = FVal('1.25')
    wd_a.timestamp = edited_ts
    wd_a.location_label = 'kraken-edited'
    wd_a.notes = 'user edited withdrawal note'
    wd_a.extra_data = {'reference': 'custom-ref'}
    with database.user_write() as write_cursor:
        dbevents.edit_history_event(
            write_cursor=write_cursor,
            event=wd_a,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    # 2. Rematch deposit to withdrawal B -> A is displaced and restored.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_b, is_deposit=True, allow_adding_adjustments=False,
    )
    with database.conn.read_ctx() as cursor:
        row = cursor.execute(
            'SELECT amount, timestamp, location_label, notes, type, subtype, extra_data '
            'FROM history_events WHERE identifier = ?',
            (wd_a.identifier,),
        ).fetchone()
        assert row[:6] == (
            '1.25',
            edited_ts,
            'kraken-edited',
            'user edited withdrawal note',
            HistoryEventType.EXCHANGE_TRANSFER.serialize(),
            HistoryEventSubType.SPEND.serialize(),
        )
        assert json.loads(row[6]) == {'reference': 'custom-ref'}
        mappings = {
            r[0] for r in cursor.execute(
                'SELECT value FROM history_events_mappings WHERE parent_identifier = ? AND name = ?',  # noqa: E501
                (wd_a.identifier, HISTORY_MAPPING_KEY_STATE),
            )
        }
        assert mappings == {customized_db}
        assert matched_db not in mappings
        assert cursor.execute(
            'SELECT 1 FROM history_events_backup WHERE identifier = ?',
            (wd_a.identifier,),
        ).fetchone() is None

    # 3. Explicit unlink also preserves user edits on an onchain EvmEvent while restoring
    # match-modified fields (type, subtype, counterparty, notes, and matched_asset_movement).
    with database.user_write() as write_cursor:
        wd_c = _add_asset_movement(
            write_cursor, dbevents, at=4, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        onchain_recv = _add_evm_event(
            write_cursor, dbevents, at=5, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location_label=TEST_ADDR1,
        )
    assert wd_c.identifier is not None and onchain_recv.identifier is not None
    original_onchain_notes = onchain_recv.notes

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_c, fee_event=None,
        matched_event=onchain_recv, is_deposit=False, allow_adding_adjustments=False,
    )
    onchain_edited_ts = _ts_ms(12)
    onchain_recv.amount = FVal('1.5')
    onchain_recv.timestamp = onchain_edited_ts
    onchain_recv.location_label = TEST_ADDR2
    onchain_recv.address = TEST_ADDR2
    with database.user_write() as write_cursor:
        dbevents.edit_history_event(
            write_cursor=write_cursor,
            event=onchain_recv,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    _unlink_via_rest(database, wd_c.identifier)
    with database.conn.read_ctx() as cursor:
        ev_row = cursor.execute(
            'SELECT h.amount, h.timestamp, h.location_label, h.notes, h.type, h.subtype, '
            'h.extra_data, c.counterparty, c.address '
            'FROM history_events h '
            'JOIN chain_events_info c ON c.identifier = h.identifier '
            'WHERE h.identifier = ?',
            (onchain_recv.identifier,),
        ).fetchone()
        assert ev_row == (
            '1.5',
            onchain_edited_ts,
            TEST_ADDR2,
            original_onchain_notes,
            HistoryEventType.RECEIVE.serialize(),
            HistoryEventSubType.NONE.serialize(),
            None,
            None,
            TEST_ADDR2,
        )


def test_rematching_reconciles_obsolete_adjustments_on_retained_movement(
        database: DBHandler,
) -> None:
    """Rematching a retained movement to an exact match, opposite-direction unequal match,
    or multi-match reconciles and removes obsolete synthetic EXCHANGE_ADJUSTMENT rows from the
    retained movement's group while preserving customized adjustments."""
    dbevents = _init_cost_basis_db(database)
    adj_type_db = HistoryEventType.EXCHANGE_ADJUSTMENT.serialize()
    receive_db = HistoryEventSubType.RECEIVE.serialize()
    spend_db = HistoryEventSubType.SPEND.serialize()

    with database.user_write() as write_cursor:
        deposit = _add_asset_movement(
            write_cursor, dbevents, at=1, event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH, amount='1.1', location=LOCATION_COINBASE, location_label='coinbase',
        )
        wd_unequal = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_exact = _add_asset_movement(
            write_cursor, dbevents, at=3, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1.1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_larger = _add_asset_movement(
            write_cursor, dbevents, at=4, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1.2', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_partial = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='0.5', location=LOCATION_KRAKEN, location_label='kraken',
        )
    assert deposit.identifier is not None and wd_unequal.identifier is not None
    assert wd_exact.identifier is not None and wd_larger.identifier is not None
    assert wd_partial.identifier is not None

    # 1. Match 1.1 ETH deposit (primary) to 1 ETH withdrawal -> 0.1 ETH RECEIVE adjustment
    # in the deposit group, then rematch deposit (primary) to exact 1.1 ETH withdrawal.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_unequal, is_deposit=True, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT amount, subtype FROM history_events WHERE group_identifier=? AND type=?',
            (deposit.group_identifier, adj_type_db),
        ).fetchall() == [('0.1', receive_db)]

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_exact, is_deposit=True, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events WHERE type=?',
            (adj_type_db,),
        ).fetchall() == []

    # 2. Match deposit (primary) to 1 ETH withdrawal again, then rematch with exact 1.1 ETH
    # withdrawal as primary (deposit is now matched_event) -> adjustment in deposit group cleared.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_unequal, is_deposit=True, allow_adding_adjustments=True,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_exact, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events WHERE type=?',
            (adj_type_db,),
        ).fetchall() == []

    # 3. Rematching to an unequal withdrawal with the same 0.1 ETH diff in the opposite direction
    # replaces the old RECEIVE adjustment with a SPEND adjustment.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_unequal, is_deposit=True, allow_adding_adjustments=True,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_larger, is_deposit=True, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT amount, subtype FROM history_events WHERE group_identifier=? AND type=?',
            (deposit.group_identifier, adj_type_db),
        ).fetchall() == [('0.1', spend_db)]

    # 4. Multi-match replacement (`allow_adding_adjustments=False`) also clears the obsolete
    # synthetic adjustment on the retained deposit.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_partial, is_deposit=True, allow_adding_adjustments=False,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events WHERE type=?',
            (adj_type_db,),
        ).fetchall() == []

    # 5. A user-customized adjustment in the retained movement's group is preserved on rematch.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_unequal, is_deposit=True, allow_adding_adjustments=True,
    )
    with database.user_write() as write_cursor:
        adj_id = write_cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=? AND type=?',
            (deposit.group_identifier, adj_type_db),
        ).fetchone()[0]
        write_cursor.execute(
            'INSERT OR IGNORE INTO history_events_mappings(parent_identifier, name, value) '
            'VALUES(?, ?, ?)',
            (adj_id, HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db()),
        )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=deposit, fee_event=None,
        matched_event=wd_exact, is_deposit=True, allow_adding_adjustments=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=? AND type=?',
            (deposit.group_identifier, adj_type_db),
        ).fetchall() == [(adj_id,)]


@pytest.mark.usefixtures('queried_prices')
def test_restoring_displaced_event_recomputes_ignored_from_current_settings(
        database: DBHandler,
) -> None:
    """Restoring a matched event from backup derives `ignored` from the restored event's asset
    and current `ignored_asset` settings in the same transaction, handling both newly-unignored
    and newly-ignored assets."""
    dbevents = _init_cost_basis_db(database)

    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_a = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        _add_exchange_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        wd_b = _add_asset_movement(
            write_cursor, dbevents, at=4, event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        deposit = _add_asset_movement(
            write_cursor, dbevents, at=5, event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH, amount='1', location=LOCATION_COINBASE, location_label='coinbase',
        )
        sell_id = _add_exchange_event(
            write_cursor, dbevents, at=6, event_type=HistoryEventType.SPEND,
            asset=A_ETH, amount='1', location=LOCATION_COINBASE, location_label='coinbase',
        )
        # Ignore both ETH and DAI before matching wd_a so its backup stores ignored=1.
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_ETH)
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DAI)
    assert wd_a.identifier is not None and wd_b.identifier is not None
    assert deposit.identifier is not None

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_a, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=False,
    )
    # Unignore ETH while leaving DAI ignored.
    with database.user_write() as write_cursor:
        database.remove_from_ignored_assets(write_cursor=write_cursor, asset=A_ETH)

    # Displace wd_a by rematching deposit to wd_b -> wd_a must keep ignored=0.
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=wd_b, fee_event=None,
        matched_event=deposit, is_deposit=False, allow_adding_adjustments=False,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT ignored FROM history_events WHERE identifier = ?',
            (wd_a.identifier,),
        ).fetchone() == (0,)

    assert process_cost_basis(database, database.msg_aggregator) is True
    # wd_a stays visible in cost-basis replay and consumes the 1,000 lot at=1, so wd_b carries
    # the 2,000 lot at=3 to deposit and the Coinbase sale removes 2,000 basis.
    _consumed_a, _pnl_a, basis_removed_a, _rem_a = _spend_row(database, str(wd_a.identifier))
    assert basis_removed_a == FVal(1000)
    _consumed_sell, _pnl_sell, basis_removed_sell, _rem_sell = _spend_row(database, str(sell_id))
    assert basis_removed_sell == FVal(2000)
    incremental_rows = _rows(database)
    assert incremental_rows == _full_rebuild_rows(database)

    # Reverse direction: match a BTC withdrawal while BTC is NOT ignored (backup has ignored=0),
    # ignore BTC, then displace the withdrawal -> restored row must have ignored=1.
    with database.user_write() as write_cursor:
        btc_wd_a = _add_asset_movement(
            write_cursor, dbevents, at=7, event_subtype=HistoryEventSubType.SPEND,
            asset=A_BTC, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        btc_wd_b = _add_asset_movement(
            write_cursor, dbevents, at=8, event_subtype=HistoryEventSubType.SPEND,
            asset=A_BTC, amount='1', location=LOCATION_KRAKEN, location_label='kraken',
        )
        btc_dep = _add_asset_movement(
            write_cursor, dbevents, at=9, event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC, amount='1', location=LOCATION_COINBASE, location_label='coinbase',
        )
    assert btc_wd_a.identifier is not None and btc_wd_b.identifier is not None
    assert btc_dep.identifier is not None

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=btc_wd_a, fee_event=None,
        matched_event=btc_dep, is_deposit=False, allow_adding_adjustments=False,
    )
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)

    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=btc_wd_b, fee_event=None,
        matched_event=btc_dep, is_deposit=False, allow_adding_adjustments=False,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT ignored FROM history_events WHERE identifier = ?',
            (btc_wd_a.identifier,),
        ).fetchone() == (1,)

    # INSERT OR IGNORE fallback path (row missing from history_events, present in backup)
    # also derives `ignored` from current `ignored_asset` settings rather than stale backup data.
    with database.user_write() as write_cursor:
        dbevents.save_history_event_backup(
            write_cursor=write_cursor,
            identifier=btc_wd_a.identifier,
        )
        database.remove_from_ignored_assets(write_cursor=write_cursor, asset=A_BTC)
        write_cursor.execute(
            'DELETE FROM history_events WHERE identifier = ?',
            (btc_wd_a.identifier,),
        )
        DBHistoryEvents.maybe_restore_history_events_from_backup(
            write_cursor=write_cursor,
            identifiers=[btc_wd_a.identifier],
        )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT ignored FROM history_events WHERE identifier = ?',
            (btc_wd_a.identifier,),
        ).fetchone() == (0,)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_matched_transfer_uncovered_out_records_missing_cost_basis(
        database: DBHandler,
) -> None:
    """Uncovered or partially covered matched transfer OUT legs record MISSING_COST_BASIS."""
    dbevents = _init_cost_basis_db(database)
    with database.user_write() as write_cursor:
        _add_evm_event(
            write_cursor, dbevents, at=2, event_type=HistoryEventType.RECEIVE, amount='0.4',
        )
        withdrawal = _add_asset_movement(
            write_cursor, dbevents, at=3, event_subtype=HistoryEventSubType.SPEND, amount='1',
        )
        wallet_receive = _add_evm_event(
            write_cursor, dbevents, at=4, event_type=HistoryEventType.RECEIVE, amount='1',
        )
    assert withdrawal.identifier is not None

    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )
    assert process_cost_basis(database, database.msg_aggregator) is True

    manager = DataIssuesManager(database)
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS))
    assert len(issues) == 1
    assert issues[0].state == IssueState.OPEN
    assert issues[0].event_identifier == withdrawal.identifier
    assert issues[0].payload['requested_amount'] == '1'
    assert issues[0].payload['covered_amount'] == '0'
    assert issues[0].payload['uncovered_amount'] == '1'
    assert issues[0].payload['fallback_basis'] == '0'

    # Partially covering the exchange source updates the shortfall to the uncovered 0.6 ETH.
    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE, amount='0.4',
        )
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=_ts_ms(1), include_balances=False)
    assert process_cost_basis(database, database.msg_aggregator) is True

    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS))
    assert len(issues) == 1
    assert issues[0].state == IssueState.OPEN
    assert issues[0].event_identifier == withdrawal.identifier
    assert issues[0].payload['requested_amount'] == '1'
    assert issues[0].payload['covered_amount'] == '0.4'
    assert issues[0].payload['uncovered_amount'] == '0.6'
    assert issues[0].payload['fallback_basis'] == '0'


def test_hyperliquid_perp_fills_cost_basis_and_pnl(database: DBHandler) -> None:
    """Real Hyperliquid perp fills (ETH Open/Close Long and HIP-3 xyz:NVDA Open/Close Short)
    run cleanly through historical balances and the new cost basis engine with zero negative
    balance or missing cost basis issues, and record the expected realized PnL and fees.
    """
    dbevents = _init_cost_basis_db(database)
    _add_rule(
        database=database,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        taxable=False,
    )
    _add_rule(
        database=database,
        event_type=HistoryEventType.MARGIN,
        event_subtype=HistoryEventSubType.LOSS,
        taxable=True,
        count_entire_amount_spend=True,
    )
    _add_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        taxable=True,
        count_entire_amount_spend=True,
    )
    api = HyperliquidAPI()
    address = string_to_evm_address('0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF')
    real_perp_fills = [
        {
            'coin': 'ETH',
            'px': '2285.4',
            'sz': '0.0048',
            'side': 'B',
            'time': 1741258961046,
            'startPosition': '0.0',
            'dir': 'Open Long',
            'closedPnl': '0.0',
            'hash': '0xe4f746be228b6e4ab1fd041f03c68602018c007b21061331f5e2cf27a3dd00a8',
            'oid': 77626911659,
            'crossed': True,
            'fee': '0.003839',
            'tid': 446910572146,
            'feeToken': 'USDC',
            'twapId': None,
        },
        {
            'coin': 'ETH',
            'px': '2182.9',
            'sz': '0.0048',
            'side': 'A',
            'time': 1741283210806,
            'startPosition': '0.0048',
            'dir': 'Close Long',
            'closedPnl': '-0.492',
            'hash': '0x959e067d1ac58cbc4d97041f0865ef019800370b0f0a6392412d7bd308ebadb6',
            'oid': 77717927503,
            'crossed': True,
            'fee': '0.003667',
            'tid': 365659553804116,
            'feeToken': 'USDC',
            'twapId': None,
        },
        {
            'coin': 'xyz:NVDA',
            'px': '166.16',
            'sz': '0.092',
            'side': 'A',
            'time': 1795450963455,
            'startPosition': '0.0',
            'dir': 'Open Short',
            'closedPnl': '0.0',
            'hash': '0xe3ea953bf1a53b34e56404496f47560202d400218ca85a0687b3408eb0a9151f',
            'oid': 614203989402,
            'crossed': True,
            'fee': '0.001375',
            'tid': 813816139882594,
            'feeToken': 'USDC',
            'twapId': None,
        },
        {
            'coin': 'xyz:NVDA',
            'px': '166.27',
            'sz': '0.092',
            'side': 'B',
            'time': 1795450985001,
            'startPosition': '-0.092',
            'dir': 'Close Short',
            'closedPnl': '-0.01012',
            'hash': '0x995440dbd82765bc9acd04496f488a02047800c1732a848e3d1cec2e972b3fa7',
            'oid': 614204375686,
            'crossed': True,
            'fee': '0.001376',
            'tid': 616544737123083,
            'feeToken': 'USDC',
            'twapId': None,
        },
    ]

    def fake_post_info(payload: dict[str, object], wait_for_rate_limit: bool = True) -> object:
        if payload.get('type') == 'userFillsByTime':
            return real_perp_fills
        return []

    with (
        patch.object(api, '_populate_spot_market_cache'),
        patch.object(api, '_post_info', side_effect=fake_post_info),
    ):
        perp_events = query_history_events(
            api=api,
            address=address,
            start_ts=Timestamp(1741250000),
            end_ts=Timestamp(1795460000),
        )

    deposit = HistoryEvent(
        group_identifier='hl_usdc_deposit',
        sequence_index=0,
        timestamp=TimestampMS(1741250000000),
        location=LOCATION_HYPERLIQUID,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=api.arb_usdc,
        amount=FVal('100'),
        location_label=address,
    )
    with database.user_write() as write_cursor:
        dbevents.add_history_events(write_cursor=write_cursor, history=[deposit, *perp_events])

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == api.arb_usdc:
            return Price(FVal(1))
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_balances_and_cost_basis(database, database.msg_aggregator) is True

    manager = DataIssuesManager(database)
    assert manager.list_issues(DataIssueFilters()) == []

    # Verify cost basis rows were materialized for every perp event, consuming the exact loss
    # and fee amounts from the USDC lot (100 - 0.512377 = 99.487623 remaining).
    with database.conn.read_ctx() as cursor:
        rows = cursor.execute(
            'SELECT h.type, h.subtype, h.amount, cb.direction, cb.basis_removed, '
            'cb.realized_pnl, cb.post_spend_basis_remaining '
            'FROM event_cost_basis cb '
            'INNER JOIN history_events h ON h.identifier = cb.event_identifier '
            'WHERE h.type IN (?, ?) '
            'ORDER BY h.timestamp, h.sequence_index',
            ('margin', 'spend'),
        ).fetchall()

    assert [
        (row[0], row[1], FVal(row[2]), row[3], FVal(row[4]), FVal(row[5]))
        for row in rows
    ] == [
        ('spend', 'fee', FVal('0.003839'), 'spend', FVal('0.003839'), FVal('-0.003839')),
        ('margin', 'loss', FVal('0.492'), 'spend', FVal('0.492'), FVal('-0.492')),
        ('spend', 'fee', FVal('0.003667'), 'spend', FVal('0.003667'), FVal('-0.003667')),
        ('spend', 'fee', FVal('0.001375'), 'spend', FVal('0.001375'), FVal('-0.001375')),
        ('margin', 'loss', FVal('0.01012'), 'spend', FVal('0.01012'), FVal('-0.01012')),
        ('spend', 'fee', FVal('0.001376'), 'spend', FVal('0.001376'), FVal('-0.001376')),
    ]
    assert FVal(rows[-1][6]) == FVal('99.487623')

    pnl = query_realized_pnl(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            from_ts=Timestamp(1741250000),
            to_ts=Timestamp(1795460000),
        ),
        group_by=None,
    )
    assert pnl['num_unruled_events'] == 0
    assert pnl['report_readiness']['ready'] is True


def _insert_history_event_with_identifier(
        cursor: DBCursor,
        event: HistoryBaseEntry,
        identifier: int,
) -> int:
    """Explicitly insert a history event with a chosen identifier to simulate manual ID reuse."""
    for idx, (insertquery, _, bindings) in enumerate(event.serialize_for_db()):
        if idx == 0:
            query = insertquery.replace(
                'history_events(', 'history_events(identifier, ', 1,
            ).replace(
                'VALUES(', 'VALUES(?, ', 1,
            ).replace(
                'VALUES (', 'VALUES (?, ', 1,
            )
            cursor.execute(f'INSERT INTO {query}', (identifier, *bindings))
        else:
            cursor.execute(f'INSERT INTO {insertquery}', (identifier, *bindings))
    return identifier


@pytest.mark.usefixtures('queried_prices')
def test_raw_deletion_invalidates_materialized_history(database: DBHandler) -> None:
    """Reusing a deleted rowid must not hide a change, and a rollback must undo invalidation."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        events_db.add_history_events(cursor, [
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=3, amount='1', event_type=HistoryEventType.SPEND),
        ])
        identifier = events_db.add_history_event(
            cursor, _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        )
    assert identifier is not None
    assert process_balances_and_cost_basis(database, database.msg_aggregator) is True
    with database.conn.savepoint_ctx() as cursor:
        version = database.get_static_cache(cursor, DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION)
        cursor.execute('DELETE FROM history_events')
        database.conn.rollback_savepoint()

    with database.user_write() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is None
        assert get_unprocessed_from_ts(cursor=cursor, database=database) is None
        assert database.get_static_cache(
            cursor, DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION,
        ) == version
        cursor.execute('DELETE FROM history_events WHERE identifier=?', (identifier,))
        # Explicitly reuse the deleted identifier (e.g. restoration/manual insert) without
        # triggering add_history_event tracking, verifying the DELETE trigger still invalidates.
        assert _insert_history_event_with_identifier(
            cursor,
            _event(at=4, amount='1', event_type=HistoryEventType.RECEIVE),
            identifier,
        ) == identifier

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor, DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) == str(_ts_ms(1))
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == _ts_ms(1)
        assert int(database.get_static_cache(
            cursor, DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION,
        ) or 0) > int(version or 0)
    assert process_balances_and_cost_basis(database, database.msg_aggregator, from_ts=_ts_ms(1))
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE timestamp=?', (_ts_ms(3),),
        ).fetchone() == ('0',)
        assert cursor.execute(
            "SELECT basis_removed FROM event_cost_basis WHERE direction='spend'",
        ).fetchone() == ('3000',)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('during_balances', [True, False], ids=['balances', 'cost_basis'])
def test_raw_deletion_retries_both_passes(database: DBHandler, during_balances: bool) -> None:
    """Either pass can discover an untracked deletion after the other has committed."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        events_db.add_history_events(cursor, [
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=3, amount='1', event_type=HistoryEventType.SPEND),
        ])
    assert process_historical_balances(database, database.msg_aggregator) is True
    if during_balances:
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        loaded = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[('timestamp', True)]),
        )
        version = database.get_static_cache(cursor, DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION)
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM history_events WHERE timestamp=?', (_ts_ms(1),))

    with patch.object(DBHistoryEvents, 'get_history_events_internal', return_value=loaded):
        process = process_balances_and_cost_basis if during_balances else process_cost_basis
        assert process(database, database.msg_aggregator) is False

    with database.conn.read_ctx() as cursor:
        stale, new_version = database.get_static_caches(
            cursor=cursor,
            names=(
                DBCacheStatic.STALE_BALANCES_FROM_TS,
                DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION,
            ),
        )
    assert process_balances_and_cost_basis(
        database=database,
        msg_aggregator=database.msg_aggregator,
        from_ts=TimestampMS(int(stale)) if stale is not None else None,
        skip_balances=stale is None,
    ) is True
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE timestamp=?', (_ts_ms(3),),
        ).fetchone() == ('0',)
        assert cursor.execute(
            "SELECT basis_removed FROM event_cost_basis WHERE direction='spend'",
        ).fetchone() == ('3000',)
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is None
        assert get_unprocessed_from_ts(cursor=cursor, database=database) is None
    assert int(new_version or 0) > int(version or 0)


@pytest.mark.parametrize('raw_delete', [False, True])
def test_concurrent_event_deletion_aborts_cleanly_and_resumes_to_clean_state(
        database: DBHandler,
        raw_delete: bool,
) -> None:
    """Deleting a loaded, not-yet-flushed event mid-pass aborts cleanly as stale instead of
    crashing with IntegrityError, and resuming matches a clean run on the final events."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.SPEND),
        ])

    def price_lookup(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_ETH:
            return Price(FVal(ETH_PRICES[timestamp]))
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    # Complete an initial pass so a terminal checkpoint exists before the incremental events.
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price_lookup
        assert process_cost_basis(database, database.msg_aggregator) is True

    # Add 4 more events; deleting at=3 mid-pass changes the lot basis consumed by at=5 (from
    # 2000 to 4000), proving simply skipping the missing row would leave wrong basis downstream.
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            _event(at=3, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=4, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=5, amount='1', event_type=HistoryEventType.SPEND),
            _event(at=6, amount='1', event_type=HistoryEventType.SPEND),
        ])
        id_at_3 = write_cursor.execute(
            'SELECT identifier FROM history_events WHERE timestamp = ?',
            (_ts_ms(3),),
        ).fetchone()[0]

    deleted = False

    def price_lookup_deleting_at_3(
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
    ) -> Price:
        nonlocal deleted
        # Trigger deletion once at=4 is being priced (at=3 is already loaded and applied into
        # in-memory lots, and at=5 will consume at=3's lot before the batch flushes).
        if not deleted and timestamp == _ts(4):
            deleted = True
            if raw_delete:
                with database.user_write() as write_cursor:
                    write_cursor.execute(
                        'DELETE FROM history_events WHERE identifier = ?',
                        (id_at_3,),
                    )
            else:
                assert events_db.delete_history_events_by_identifier(
                    identifiers=[id_at_3],
                    force_delete=True,
                ) is None
        return price_lookup(from_asset, to_asset, timestamp)

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 10),
    ):
        historian.return_value.query_historical_price = price_lookup_deleting_at_3
        assert process_cost_basis(database, database.msg_aggregator) is False

    assert deleted is True
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        ) is None
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS,
        ) is None
        stale_from_ts = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        )
        mod_ts = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
        )
        assert stale_from_ts is not None
        assert int(stale_from_ts) <= _ts_ms(3)
        assert mod_ts is not None
        assert int(mod_ts) > 0

    # Resume and verify it completes cleanly and matches a fresh run on the final events.
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price_lookup
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) is None
        resumed_rows = cursor.execute(
            f'SELECT {ROW_COLUMNS} FROM event_cost_basis ORDER BY timestamp, event_identifier',
        ).fetchall()
        resumed_checkpoints = cursor.execute(
            'SELECT timestamp, state FROM cost_basis_checkpoints ORDER BY timestamp',
        ).fetchall()

    # Wipe derived state and run cleanly from scratch on the same final events.
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM event_cost_basis')
        write_cursor.execute('DELETE FROM cost_basis_checkpoints')
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?)',
            (
                DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS.value,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
            ),
        )

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price_lookup
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        clean_rows = cursor.execute(
            f'SELECT {ROW_COLUMNS} FROM event_cost_basis ORDER BY timestamp, event_identifier',
        ).fetchall()
        clean_checkpoints = cursor.execute(
            'SELECT timestamp, state FROM cost_basis_checkpoints ORDER BY timestamp',
        ).fetchall()

    assert resumed_rows == clean_rows
    assert resumed_checkpoints == clean_checkpoints
    # at=5 must consume the lot from at=4 (basis 4000), not the deleted at=3 lot (basis 2000).
    spend_rows = [row for row in resumed_rows if row[3] == 'spend']
    assert spend_rows[1][9] == '4000'


def test_concurrent_event_deletion_after_earlier_batch_and_checkpoint_resumes_cleanly(
        database: DBHandler,
) -> None:
    """Deleting a loaded event in a later batch during an initial pass with committed batches and
    checkpoints aborts cleanly and resumes to the exact same state as a clean run."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=3, amount='1', event_type=HistoryEventType.SPEND),
            _event(at=4, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=5, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=6, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        id_at_5 = write_cursor.execute(
            'SELECT identifier FROM history_events WHERE timestamp = ?',
            (_ts_ms(5),),
        ).fetchone()[0]

    deleted = False

    def price_lookup(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        nonlocal deleted
        # Batch 1 flushes [at=1, at=2] + checkpoint; Batch 2 flushes [at=3, at=4] + checkpoint;
        # while building Batch 3 ([at=5, at=6]), delete at=5 before Batch 3 flushes.
        if not deleted and timestamp == _ts(6):
            deleted = True
            assert events_db.delete_history_events_by_identifier(
                identifiers=[id_at_5],
                force_delete=True,
            ) is None
        if from_asset == A_ETH:
            return Price(FVal(ETH_PRICES[timestamp]))
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)

    # Batch size 2 and checkpoint interval 2 commit earlier batches + checkpoints before failing
    # on the later batch containing [at=5, at=6].
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 2),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 2),
    ):
        historian.return_value.query_historical_price = price_lookup
        assert process_cost_basis(database, database.msg_aggregator) is False

    assert deleted is True
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        ) is None
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is None
        assert get_unprocessed_from_ts(cursor=cursor, database=database) == TimestampMS(0)

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 2),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 2),
    ):
        historian.return_value.query_historical_price = price_lookup
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        resumed_rows = cursor.execute(
            f'SELECT {ROW_COLUMNS} FROM event_cost_basis ORDER BY timestamp, event_identifier',
        ).fetchall()

    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM event_cost_basis')
        write_cursor.execute('DELETE FROM cost_basis_checkpoints')
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?)',
            (
                DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS.value,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,
            ),
        )

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_BATCH_SIZE', 2),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 2),
    ):
        historian.return_value.query_historical_price = price_lookup
        assert process_cost_basis(database, database.msg_aggregator) is True

    with database.conn.read_ctx() as cursor:
        clean_rows = cursor.execute(
            f'SELECT {ROW_COLUMNS} FROM event_cost_basis ORDER BY timestamp, event_identifier',
        ).fetchall()

    assert resumed_rows == clean_rows


@pytest.mark.usefixtures('queried_prices')
def test_non_missing_event_integrity_error_still_fails(database: DBHandler) -> None:
    """An IntegrityError when all batch events still exist is re-raised and recorded as failed."""
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
        ])

    with (
        patch(
            'rotkehlchen.tasks.cost_basis._write_rows',
            side_effect=sqlcipher.IntegrityError('CHECK constraint failed: method'),  # pylint: disable=no-member
        ),
        pytest.raises(sqlcipher.IntegrityError, match='CHECK constraint failed'),  # pylint: disable=no-member
    ):
        process_cost_basis(database, database.msg_aggregator)

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        ) is not None


@pytest.mark.usefixtures('queried_prices')
def test_cost_basis_other_constraint_with_deleted_event(database: DBHandler) -> None:
    """A missing event elsewhere in the batch must not mask a different constraint failure."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        events_db.add_history_events(cursor, [
            _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
            _event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        ])
        cursor.execute(
            'CREATE TRIGGER reject_basis BEFORE INSERT ON event_cost_basis '
            "BEGIN SELECT RAISE(ABORT, 'unexpected basis row'); END",
        )

    def load_then_delete(
            cursor: DBCursor,
            filter_query: HistoryEventFilterQuery,
    ) -> list[HistoryBaseEntry]:
        events = events_db.get_history_events_internal(cursor=cursor, filter_query=filter_query)
        with database.user_write() as write_cursor:
            write_cursor.execute(
                'DELETE FROM history_events WHERE identifier=?', (events[-1].identifier,),
            )
        return events

    with patch('rotkehlchen.tasks.cost_basis.DBHistoryEvents') as db:
        db.return_value.get_history_events_internal.side_effect = load_then_delete
        with pytest.raises(sqlcipher.IntegrityError, match='unexpected basis row'):  # pylint: disable=no-member
            process_cost_basis(database, database.msg_aggregator)

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        ) is not None


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('ignored_leg', ['receive', 'fee', 'wrapped_deposit'])
def test_price_batch_excludes_ignored_pairs(
        database: DBHandler,
        price_historian: PriceHistorian,
        ignored_leg: str,
) -> None:
    """Batch gas with the active swap, excluding the ignored pair and the fallback asset."""
    price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.FEE,
        taxable=True, count_entire_amount_spend=True, count_cost_basis_pnl=True,
    )
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_USDC)

    tx_ref = make_evm_tx_hash()
    legs = [(A_ETH, HistoryEventType.SPEND, HistoryEventSubType.FEE)]
    if ignored_leg == 'wrapped_deposit':
        legs.extend([
            (A_USDC, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
            (A_DAI, HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED),
        ])
    else:
        received = A_USDC if ignored_leg == 'receive' else A_USDT
        legs.extend([
            (A_DAI, HistoryEventType.TRADE, HistoryEventSubType.SPEND),
            (received, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE),
        ])
        if ignored_leg == 'fee':
            legs.append((A_USDC, HistoryEventType.TRADE, HistoryEventSubType.FEE))
    legs.extend([
        (A_BTC, HistoryEventType.TRADE, HistoryEventSubType.SPEND),
        (A_MKR, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE),
    ])
    with patch.object(price_historian._defillama, '_query', return_value={'coins': {
        'coingecko:ethereum': {'price': '2000'},
        'coingecko:bitcoin': {'price': '40000'},
    }}) as query:
        _process(
            database=database,
            method=CostBasisMethod.FIFO,
            main_currency=A_USD,
            events=[
                _event(
                    at=1, amount='1', asset=asset, event_type=event_type, event_subtype=subtype,
                    tx_ref=tx_ref, sequence_index=idx, counterparty=CPT_GAS if idx == 0 else None,
                ) for idx, (asset, event_type, subtype) in enumerate(legs)
            ],
        )

    assert _rows(database, 'asset, direction') == [
        ('ETH', 'spend'), ('BTC', 'spend'), (A_MKR.identifier, 'receive'),
    ]
    query.assert_called_once_with(
        module='prices', subpath=f'historical/{_ts(1)}/coingecko:ethereum,coingecko:bitcoin',
    )


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('llama_first', [True, False])
def test_cost_basis_batches_defillama_prices(
        database: DBHandler,
        price_historian: PriceHistorian,
        llama_first: bool,
) -> None:
    """Only combine same-second misses when Defillama has priority. The preferred
    oracle, manual quotes, and the USD to EUR conversion still apply per asset.
    """
    sources = [HistoricalPriceOracle.DEFILLAMA, HistoricalPriceOracle.COINGECKO]
    price_historian.set_oracles_order(sources if llama_first else sources[::-1])
    ts = _ts(1)
    tx_ref = make_evm_tx_hash()
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(
            from_asset=asset, to_asset=A_EUR, price=Price(FVal(price)),
            timestamp=ts, source=HistoricalPriceOracle.MANUAL,
        ) for asset, price in ((A_USD, '0.8'), (A_BTC, '40000'))
    ])
    with (
        patch.object(price_historian._defillama, '_query', return_value={'coins': {
            'coingecko:ethereum': {'price': '2000'},
            'coingecko:dai': {'price': '1'},
        }}) as query,
        patch.object(price_historian._coingecko, 'can_query_history', return_value=True),
        patch.object(
            price_historian._coingecko, 'query_historical_price', return_value=Price(FVal(2)),
        ) as coingecko,
    ):
        _process(
            database=database,
            method=CostBasisMethod.FIFO,
            main_currency=A_EUR,
            events=[
                _event(
                    at=1, amount='1', asset=asset, event_type=HistoryEventType.RECEIVE,
                    tx_ref=tx_ref, sequence_index=idx,
                ) for idx, asset in enumerate((A_ETH, A_DAI, A_BTC))
            ],
        )

    if llama_first:
        query.assert_called_once_with(
            module='prices', subpath=f'historical/{ts}/coingecko:ethereum,coingecko:dai',
        )
        coingecko.assert_not_called()
        assert _rows(database, 'basis_per_unit') == [('1600',), ('0.8',), ('40000',)]
    else:
        query.assert_not_called()
        assert [call.kwargs['from_asset'] for call in coingecko.call_args_list] == [A_ETH, A_DAI]
        assert _rows(database, 'basis_per_unit') == [('2',), ('2',), ('40000',)]


def test_price_swap_evaluates_legs_lazily(database: DBHandler) -> None:
    """Cost-basis swap pricing only queries the preferred leg and skips the unused leg."""
    swap1_tx = make_evm_tx_hash()
    swap2_tx = make_evm_tx_hash()
    swap3_tx = make_evm_tx_hash()
    queried_pairs: list[tuple[Asset, Timestamp]] = []

    def fake_query(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        queried_pairs.append((from_asset, timestamp))
        if from_asset == A_ETH and timestamp == _ts(3):
            # Must never be reached because USD (fiat in-leg) wins priority!
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=True,
            )
        if from_asset == A_BTC and timestamp == _ts(2):
            # Must never be reached because ETH (out-leg) succeeds at t=2!
            raise AssertionError('unexpected secondary leg query for BTC')
        if from_asset == A_DAI and timestamp == _ts(4):
            # Must never be reached because USD (fiat out-leg) succeeds at t=4!
            raise AssertionError('unexpected secondary leg query for DAI')
        if from_asset == A_USD:
            return Price(FVal('0.9'))
        return Price(FVal('2000'))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = fake_query
        _process(
            database=database,
            method=CostBasisMethod.FIFO,
            events=[
                _event(at=1, amount='2', asset=A_ETH, event_type=HistoryEventType.RECEIVE),
                # Crypto -> crypto: out (ETH) preferred, in (BTC) must not be queried
                _event(
                    at=2, amount='1', asset=A_ETH,
                    event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.SPEND,
                    tx_ref=swap1_tx, sequence_index=0,
                ),
                _event(
                    at=2, amount='2000', asset=A_BTC,
                    event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.RECEIVE,
                    tx_ref=swap1_tx, sequence_index=1,
                ),
                # Crypto -> fiat: in (USD) preferred, out (ETH) must not be queried
                _event(
                    at=3, amount='1', asset=A_ETH,
                    event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.SPEND,
                    tx_ref=swap2_tx, sequence_index=0,
                ),
                _event(
                    at=3, amount='3000', asset=A_USD,
                    event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.RECEIVE,
                    tx_ref=swap2_tx, sequence_index=1,
                ),
                # Fiat -> crypto: out (USD) preferred, in (DAI) must not be queried
                _event(
                    at=4, amount='1000', asset=A_USD,
                    event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.SPEND,
                    tx_ref=swap3_tx, sequence_index=0,
                ),
                _event(
                    at=4, amount='1000', asset=A_DAI,
                    event_type=HistoryEventType.TRADE, event_subtype=HistoryEventSubType.RECEIVE,
                    tx_ref=swap3_tx, sequence_index=1,
                ),
            ],
        )

    assert queried_pairs == [
        (A_ETH, _ts(1)),
        (A_ETH, _ts(2)),
        (A_USD, _ts(3)),
        (A_USD, _ts(4)),
    ]


@pytest.mark.usefixtures('queried_prices')
def test_rename_exchange_reassigns_unlabeled_history(database: DBHandler) -> None:
    """A rename can leave a single exchange label even if no event had the old name."""
    events = _init_cost_basis_db(database, wallet_based_cost_tracking=True)
    _add_rule(database, HistoryEventType.RECEIVE, taxable=False)
    identifier = database.add_exchange(
        name='other',
        connector=LOCATION_KRAKEN,
        api_key=ApiKey('key'),
        api_secret=ApiSecret(b'secret'),
    )
    with database.user_write() as cursor:
        _add_exchange_event(
            cursor, events, at=1, event_type=HistoryEventType.RECEIVE,
            amount='2', location_label=None,
        )
        sale = _add_exchange_event(
            cursor, events, at=2, event_type=HistoryEventType.SPEND, location_label='imported',
        )

    process_historical_balances(database, database.msg_aggregator)
    assert process_cost_basis(database, database.msg_aggregator)
    assert _rows_by_id(database, 'realized_pnl, basis_removed')[sale] == ('3000', '0')
    with database.user_write() as cursor:
        DBConnections(database).edit(
            write_cursor=cursor,
            identifier=identifier,
            new_name='imported',
            credentials=ExchangeAuthCredentials(None, None, None),
        )
        stale = database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS)

    assert process_cost_basis(database, database.msg_aggregator)
    assert _rows_by_id(database, 'realized_pnl, basis_removed')[sale] == ('2000', '1000')
    assert stale == str(_ts_ms(1))
    process_historical_balances(database, database.msg_aggregator, from_ts=TimestampMS(int(stale)))
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT location_label, metric_value FROM event_metrics WHERE event_identifier=?',
            (sale,),
        ).fetchone() == ('imported', '1')


def test_collections_revision_memoized_and_match_cache_key_consistent(
        database: DBHandler,
) -> None:
    """GlobalDB collections revision is memoized between writes and get_collections_stale_from_ts
    populates _MATCH_CACHE with the same single_exchange_labels key as process_cost_basis."""
    globaldb = GlobalDBHandler()
    first_rev = get_global_collections_revision()
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert get_global_collections_revision() == first_rev
        read_spy.assert_not_called()

    # Verify a direct GlobalDB write to multiasset_mappings invalidates the memoized revision
    with globaldb.conn.read_ctx() as cursor:
        row = cursor.execute(
            'SELECT collection_id, asset FROM multiasset_mappings LIMIT 1',
        ).fetchone()
    assert row is not None
    collection_id, asset_id = row
    try:
        with globaldb.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'DELETE FROM multiasset_mappings WHERE collection_id = ? AND asset = ?',
                (collection_id, asset_id),
            )
        changed_rev = get_global_collections_revision()
        assert changed_rev != first_rev
    finally:
        with globaldb.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'INSERT OR IGNORE INTO multiasset_mappings(collection_id, asset) VALUES (?, ?)',
                (collection_id, asset_id),
            )
    assert get_global_collections_revision() == first_rev

    # Verify get_collections_stale_from_ts does not thrash _MATCH_CACHE when a single exchange
    # account is connected (i.e. single_exchange_labels is non-empty).
    dbevents = _init_cost_basis_db(database)
    database.add_exchange(
        name='Kraken1',
        connector=LOCATION_KRAKEN,
        api_key=ApiKey('key'),
        api_secret=ApiSecret(b'secret'),
    )
    with database.user_write() as write_cursor:
        _add_exchange_event(
            write_cursor, dbevents, at=1, event_type=HistoryEventType.RECEIVE, amount='1',
            location_label='Kraken1',
        )
        wd = _add_asset_movement(
            write_cursor, dbevents, at=2, event_subtype=HistoryEventSubType.SPEND, amount='1',
            location_label='Kraken1',
        )
        recv = _add_evm_event(
            write_cursor, dbevents, at=3, event_type=HistoryEventType.RECEIVE, amount='1',
        )
    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=wd,
        fee_event=None,
        matched_event=recv,
        is_deposit=False,
    )
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = lambda *_, **__: Price(FVal('1000'))
        assert process_cost_basis(database, database.msg_aggregator) is True

    # Simulate a collection revision mismatch so get_collections_stale_from_ts enters slow path
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION,
            value='stale-revision',
        )

    _MATCH_CACHE.pop(database.conn, None)
    with (
        patch(
            'rotkehlchen.accounting.cost_basis.matched_transfers.load_asset_movement_matches',
            wraps=load_asset_movement_matches,
        ) as load_spy,
        database.conn.read_ctx() as cursor,
    ):
        assert get_collections_stale_from_ts(cursor=cursor, database=database) is None
        assert load_spy.call_count == 1
        cached_entry = _MATCH_CACHE.get(database.conn)
        assert cached_entry is not None
        assert cached_entry.cache_key[-1] == (('kraken', 'Kraken1'),)


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('issue_case', ['pending_issue', 'unmatched_exchange_transfer'])
def test_concurrent_deletion_before_cost_basis_write_issue_aborts_stale(
        database: DBHandler,
        issue_case: str,
) -> None:
    """Deleting an event between issue detection and DataIssuesManager.write_issue() in cost basis
    aborts the pass as stale (not a hard failure) and retrying succeeds cleanly."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        if issue_case == 'pending_issue':
            # Unfunded spend emits MISSING_COST_BASIS in pending_issues.
            target_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=_event(at=1, amount='1', event_type=HistoryEventType.SPEND),
            )
        else:
            # Unmatched exchange withdrawal emits UNMATCHED_EXCHANGE_TRANSFER after the loop.
            events_db.add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    group_identifier='kraken-buy-concurrent',
                    sequence_index=0,
                    timestamp=_ts_ms(1),
                    location=LOCATION_KRAKEN,
                    location_label='Kraken',
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal(2),
                ),
            )
            target_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=_asset_movement(
                    'kraken-wd-concurrent',
                    at=2,
                    amount=1,
                    location=LOCATION_KRAKEN,
                    event_subtype=HistoryEventSubType.SPEND,
                ),
            )
    assert target_id is not None

    original_write = DataIssuesManager.write_issue_with_state
    deleted = False

    def delete_before_write(
            self: DataIssuesManager,
            *args: Any,
            **kwargs: Any,
    ) -> tuple[int, str | IssueState]:
        nonlocal deleted
        payload = kwargs.get('payload')
        if not deleted and isinstance(payload, dict) and payload.get('event_identifier') == target_id:  # noqa: E501
            deleted = True
            with database.user_write() as cursor:
                cursor.execute('DELETE FROM history_events WHERE identifier = ?', (target_id,))
        return original_write(self, *args, **kwargs)

    with patch.object(DataIssuesManager, 'write_issue_with_state', delete_before_write):
        assert process_cost_basis(database, database.msg_aggregator) is False

    assert deleted is True
    assert DataIssuesManager(database).list_issues() == []
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        ) is None
        assert get_cost_basis_stalled_info(cursor=cursor, database=database) is None
        assert get_unprocessed_from_ts(cursor=cursor, database=database) is not None

    assert process_cost_basis(database, database.msg_aggregator) is True
    assert DataIssuesManager(database).list_issues() == []
    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) is None


@pytest.mark.parametrize('original_exc', [
    RuntimeError('price backend unavailable'),
    TaskCancelledError('cost basis cancelled'),
])
def test_record_failure_stale_issue_flush_does_not_mask_original_exception(
        database: DBHandler,
        original_exc: BaseException,
) -> None:
    """When _record_failure() flushes pending cost basis issues and hits StaleHistoryError from a
    concurrently deleted event, it discards stale pass progress without masking the original
    exception or cancellation."""
    events_db = DBHistoryEvents(database)
    _add_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        first_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(at=1, amount='1', event_type=HistoryEventType.SPEND),
        )
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(at=2, amount='1', event_type=HistoryEventType.RECEIVE),
        )
    assert first_id is not None

    deleted = False
    stale_issue_writes = 0
    original_write = DataIssuesManager.write_issue_with_state

    def spy_write(
            self: DataIssuesManager,
            *args: Any,
            **kwargs: Any,
    ) -> tuple[int, str | IssueState]:
        nonlocal stale_issue_writes
        try:
            return original_write(self, *args, **kwargs)
        except StaleHistoryError:
            stale_issue_writes += 1
            raise

    def price_lookup(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        nonlocal deleted
        if timestamp == _ts(1):
            return Price(FVal(ETH_PRICES[timestamp]))
        if not deleted and timestamp == _ts(2):
            deleted = True
            with database.user_write() as cursor:
                cursor.execute('DELETE FROM history_events WHERE identifier = ?', (first_id,))
            raise original_exc
        return Price(FVal(ETH_PRICES[timestamp]))

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch.object(DataIssuesManager, 'write_issue_with_state', spy_write),
    ):
        historian.return_value.query_historical_price = price_lookup
        with pytest.raises(type(original_exc), match=str(original_exc)):
            process_cost_basis(database, database.msg_aggregator)

    assert deleted is True
    assert stale_issue_writes == (0 if isinstance(original_exc, TaskCancelledError) else 1)
    assert DataIssuesManager(database).list_issues() == []
    with database.conn.read_ctx() as cursor:
        failure_ts = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
        )
        if isinstance(original_exc, TaskCancelledError):
            assert failure_ts is None
        else:
            assert failure_ts is not None
            assert get_unprocessed_from_ts(cursor=cursor, database=database) == TimestampMS(0)
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS,
        ) is None

    # Retrying after the failure succeeds cleanly on the remaining event.
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price_lookup
        assert process_cost_basis(database, database.msg_aggregator) is True
    with database.conn.read_ctx() as cursor:
        assert get_unprocessed_from_ts(cursor=cursor, database=database) is None


@pytest.mark.usefixtures('queried_prices')
@pytest.mark.parametrize('raw_delete', [False, True])
def test_incomplete_swap_multileg_deletion_cascade_and_autoincrement(
        database: DBHandler,
        raw_delete: bool,
) -> None:
    """For a multi-leg INCOMPLETE_SWAP:
    - Deleting a non-anchor present leg leaves the issue open until reprocessing updates or
      resolves it, and AUTOINCREMENT prevents a newly inserted event from aliasing the deleted
      leg's ID in `present_legs`.
    - Deleting the anchor leg cascades the issue immediately, and reprocessing recreates a fresh
      issue (with strictly greater id) anchored on the remaining leg."""
    events_db = DBHistoryEvents(database)
    manager = DataIssuesManager(database)
    _add_rule(
        database=database,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    # Part 1: non-anchor leg deletion + AUTOINCREMENT non-aliasing + resolution on completion.
    tx_non_anchor = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(at=1, amount='5', event_type=HistoryEventType.RECEIVE),
        )
        anchor_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=2,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_non_anchor,
                sequence_index=0,
            ),
        )
        non_anchor_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=2,
                amount='0.5',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_non_anchor,
                sequence_index=1,
            ),
        )
    assert anchor_id is not None and non_anchor_id is not None
    assert anchor_id < non_anchor_id

    assert process_cost_basis(database, database.msg_aggregator) is True
    issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues) == 1
    assert issues[0].event_identifier == anchor_id
    assert {leg['event_identifier'] for leg in issues[0].payload['present_legs']} == {
        anchor_id,
        non_anchor_id,
    }

    # Delete the non-anchor present leg: issue stays open until reprocessing, and a newly added
    # event receives a strictly greater identifier (never aliasing `non_anchor_id`).
    assert events_db.delete_history_events_by_identifier(
        [non_anchor_id],
        force_delete=True,
    ) is None
    issues_after_non_anchor_delete = manager.list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert len(issues_after_non_anchor_delete) == 1
    assert issues_after_non_anchor_delete[0].state == IssueState.OPEN
    assert issues_after_non_anchor_delete[0].event_identifier == anchor_id

    with database.user_write() as write_cursor:
        unrelated_new_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(at=3, amount='1', event_type=HistoryEventType.RECEIVE),
        )
    assert unrelated_new_id is not None
    assert unrelated_new_id > non_anchor_id

    assert process_cost_basis(database, database.msg_aggregator) is True
    issues_after_reprocess = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(issues_after_reprocess) == 1
    assert issues_after_reprocess[0].state == IssueState.OPEN
    assert issues_after_reprocess[0].event_identifier == anchor_id
    assert [leg['event_identifier'] for leg in issues_after_reprocess[0].payload['present_legs']] == [  # noqa: E501
        anchor_id,
    ]

    # Completing the swap with a counterpart receive leg resolves the issue.
    with database.user_write() as write_cursor:
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=2,
                amount='2000',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                tx_ref=tx_non_anchor,
                sequence_index=2,
            ),
        )
    assert process_cost_basis(database, database.msg_aggregator) is True
    resolved_issues = manager.list_issues(DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP))
    assert len(resolved_issues) == 1
    assert resolved_issues[0].state == IssueState.RESOLVED

    # Part 2: deleting the anchor leg cascades the issue immediately; reprocessing creates a new
    # issue anchored on the surviving leg with strictly greater id.
    tx_anchor_del = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        anchor_2_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=4,
                amount='1',
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_anchor_del,
                sequence_index=0,
            ),
        )
        # The lowest ID anchors the issue even when another leg happened earlier.
        survivor_2_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_event(
                at=3,
                amount='10',
                asset=A_DAI,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_anchor_del,
                sequence_index=1,
            ),
        )
    assert anchor_2_id is not None and survivor_2_id is not None

    assert process_cost_basis(database, database.msg_aggregator) is True
    open_swap_issues = manager.list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP, state=IssueState.OPEN),
    )
    assert len(open_swap_issues) == 1
    cascaded_issue_id = open_swap_issues[0].id
    assert open_swap_issues[0].event_identifier == anchor_2_id
    assert {leg['event_identifier'] for leg in open_swap_issues[0].payload['present_legs']} == {
        anchor_2_id,
        survivor_2_id,
    }

    assert _stale_cost_basis_from_ts(database) is None
    if raw_delete:
        # Clearing the issue alone must not invalidate an unchanged group.
        with database.conn.savepoint_ctx() as cursor:
            cursor.execute('DELETE FROM data_issues WHERE id=?', (cascaded_issue_id,))
            assert database.get_static_cache(
                cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            ) is None
            database.conn.rollback_savepoint()

        with database.user_write() as write_cursor:
            write_cursor.execute('DELETE FROM history_events WHERE identifier=?', (anchor_2_id,))
    else:
        assert events_db.delete_history_events_by_identifier(
            [anchor_2_id], force_delete=True,
        ) is None
    assert _stale_cost_basis_from_ts(database) == str(_ts_ms(3))
    assert manager.list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP, state=IssueState.OPEN),
    ) == []

    assert process_cost_basis(database, database.msg_aggregator) is True
    recreated_issues = manager.list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP, state=IssueState.OPEN),
    )
    assert len(recreated_issues) == 1
    assert recreated_issues[0].id > cascaded_issue_id
    assert recreated_issues[0].event_identifier == survivor_2_id
    assert [leg['event_identifier'] for leg in recreated_issues[0].payload['present_legs']] == [
        survivor_2_id,
    ]


_BALANCER_OUTPUTS: Final = (
    (Asset('eip155:10/erc20:0x1F32b1c2345538c0c6f582fCB022739c4A194Ebb'), '0.01661801596818251'),
    (Asset('eip155:10/erc20:0x484c2D6e3cDd945a8B2DF735e079178C1036578c'), '0.028407083337401437'),
    (Asset('eip155:10/erc20:0x9Bcef72be871e61ED4fBbc7630889beE758eb81D'), '0.138851419135030181'),
)
_BPT_AMOUNT: Final = '0.202344056915967066'
_WST_DUST: Final = '0.000056839658536464'
_WST_SPEND: Final = '0.016674855626718974'
_CURVE_PAYOUTS: Final = ('60.465287202498825578', '59.795436', '179.965609014044623103')
_CURVE_SHARES: Final = '300.026346456492463417'


def run_balancer_exit(
        database: DBHandler,
        order: tuple[int, ...] = (0, 1, 2),
        treatment: TxAccountingTreatment | None = TxAccountingTreatment.SWAP,
        protocol: str = 'balancer-v2',
        taxable: bool = False,
) -> list[int]:
    """Replay the Optimism quantities with stable event IDs and permuted sequence indexes."""
    bpt = get_or_create_evm_token(
        userdb=database, chain_id=ChainID.OPTIMISM, decimals=18, symbol='bpt-ethtri',
        name='Balancer ETH Tri',
        evm_address=string_to_evm_address('0x5F8893506Ddc4C271837187d14A9C87964a074Dc'),
    )
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    if treatment != TxAccountingTreatment.SWAP:
        _add_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            counterparty=protocol, taxable=treatment is not None, accounting_treatment=treatment,
        )
    _add_rule(database, HistoryEventType.SPEND, count_entire_amount_spend=True)
    wst = _BALANCER_OUTPUTS[0][0]
    assert FVal(_WST_SPEND) == FVal(_WST_DUST) + FVal(_BALANCER_OUTPUTS[0][1])
    tx = make_evm_tx_hash()
    events = [
        make_evm_event(_ts(1), HistoryEventType.RECEIVE, _BPT_AMOUNT, asset=bpt,
                       location=LOCATION_OPTIMISM),
        make_evm_event(_ts(0), HistoryEventType.RECEIVE, _WST_DUST, asset=wst,
                       location=LOCATION_OPTIMISM),
        make_evm_event(
            _ts(3), HistoryEventType.SPEND, _BPT_AMOUNT, HistoryEventSubType.RETURN_WRAPPED,
            asset=bpt, location=LOCATION_OPTIMISM, tx_ref=tx, counterparty=protocol,
        ),
        *(
            make_evm_event(
                _ts(3), HistoryEventType.WITHDRAWAL, amount, HistoryEventSubType.REDEEM_WRAPPED,
                asset=asset, location=LOCATION_OPTIMISM, tx_ref=tx, counterparty=protocol,
                sequence_index=order.index(i) + 1,
            ) for i, (asset, amount) in enumerate(_BALANCER_OUTPUTS)
        ),
        make_evm_event(_ts(4), HistoryEventType.SPEND, _WST_SPEND, asset=wst,
                       location=LOCATION_OPTIMISM),
    ]
    # Guard digits keep the seeded lot exactly EUR 450 after multiplying by its quantity.
    with localcontext(prec=90):
        seed = FVal(450) / FVal(_BPT_AMOUNT)
    return run_cost_basis(
        database, events, method=CostBasisMethod.FIFO, main_currency=A_EUR,
        taxfree_after_period=-1, include_crypto2crypto=taxable,
        lp_profit_calculation_method=LiquidityPoolProfitCalculationMethod.HYBRID,
        price_map={
            (bpt, _ts(1)): seed, (wst, _ts(0)): FVal(1) / FVal(_WST_DUST),
            (bpt, _ts(3)): FVal(600) / FVal(_BPT_AMOUNT), (wst, _ts(4)): 5000,
            **{(asset, _ts(3)): FVal(i * 100) / FVal(amount)
               for i, (asset, amount) in enumerate(_BALANCER_OUTPUTS, start=1)},
        },
    )


@pytest.mark.parametrize('order', list(itertools.permutations(range(3))))
@pytest.mark.parametrize(('protocol', 'treatment', 'taxable', 'unit'), [
    ('balancer-v2', TxAccountingTreatment.SWAP, False, 100),
    ('balancer-v2', TxAccountingTreatment.BASIS_TRANSFER, False, 75),
    ('balancer-v2', TxAccountingTreatment.LIQUIDITY_POOL, False, 75),
    ('balancer-v2', TxAccountingTreatment.LIQUIDITY_POOL, True, 100),
    ('curve', None, False, 100),
    ('curve', TxAccountingTreatment.SWAP, False, 100),
])
def test_balancer_curve_multi_asset_exit(
        database: DBHandler,
        order: tuple[int, ...],
        protocol: str,
        treatment: TxAccountingTreatment | None,
        taxable: bool,
        unit: int,
) -> None:
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        ids = run_balancer_exit(database, order, treatment, protocol, taxable)
    rows = _rows_by_id(
        database, 'asset, basis_per_unit, lot_created_id, realized_pnl, taxfree_pnl, is_taxable',
    )
    assert rows[ids[2]][3:] == (
        '150' if taxable else '0', None if unit == 75 else '0', int(taxable),
    )
    with database.conn.read_ctx() as cursor:
        state = json.loads(cursor.execute(
            'SELECT state FROM cost_basis_checkpoints WHERE timestamp=?', (_ts_ms(4),),
        ).fetchone()[0])
    metadata = _rows_by_id(database, 'lots_consumed_json')
    for receipt_id in ids[3:6]:
        if treatment is None:
            assert metadata[receipt_id] == (None,)
        else:
            fields = json.loads(metadata[receipt_id][0])
            assert fields['basis_dependency_event_ids'] == [ids[2]]
            if unit == 100:
                assert fields['swap_out_event_id'] == ids[2]
    lots = {bucket[3]: data['lots'] for bucket, data in state['buckets']}
    total = ZERO
    for i, (asset, amount) in enumerate(_BALANCER_OUTPUTS, start=1):
        origin = str(ids[0] if unit == 75 else ids[2 + i])
        rate = FVal(i * unit) / FVal(amount)
        assert rows[ids[2 + i]] == (asset.identifier, str(rate), origin, None, None, 0)
        lot = next(lot for lot in lots[asset.identifier] if lot[0] == origin)
        assert (lot[1], lot[4], lot[5]) == (_ts(1 if unit == 75 else 3), amount, str(rate))
        total += FVal(lot[4]) * FVal(lot[5])
    assert total == 6 * unit
    assert rows[ids[-1]][3:] == (str(-unit - 1), '0', 1)
    assert _spend_row(database, str(ids[-1])) == (
        [
            (str(ids[1]), FVal(_WST_DUST)),
            (str(ids[0 if unit == 75 else 3]), FVal(_BALANCER_OUTPUTS[0][1])),
        ],
        FVal(-unit - 1), FVal(unit + 1), ZERO,
    )
    assert not DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )


def run_curve_lifecycle(database: DBHandler) -> list[int]:
    pool = get_or_create_evm_token(
        userdb=database, chain_id=ChainID.GNOSIS, decimals=18,
        symbol='crv3pool', name='Curve 3pool',
        evm_address=string_to_evm_address('0x14875ba4DD25d985876074C5ca6F9DcbCa20C80e'),
    )
    tokens = (
        Asset('eip155:100/erc20:0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d'),
        Asset('eip155:100/erc20:0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83'),
        Asset('eip155:100/erc20:0xaBEf652195F98A91E490f047A5006B71c85f058d'),
    )
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        _add_rule(
            database, kind, subtype, 'curve', accounting_treatment=TxAccountingTreatment.SWAP,
        )

    first, second, exit_ts = Timestamp(1735516800), Timestamp(1738022400), Timestamp(1745193600)
    events = [
        make_evm_event(
            Timestamp(first - 1), HistoryEventType.RECEIVE, amount, asset=asset,
            location=LOCATION_GNOSIS,
        ) for asset, amount in zip(tokens, ('100', '100.026235', '100'), strict=True)
    ]
    for ts, deposits, mint in (
        (first, [(token, '100') for token in tokens], '300'),
        (second, [(tokens[1], '0.026235')], '0.026346456492463417'),
    ):
        tx = make_evm_tx_hash()
        for i, (asset, amount) in enumerate(deposits):
            events.append(make_evm_event(
                ts, HistoryEventType.DEPOSIT, amount, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=asset, location=LOCATION_GNOSIS, counterparty='curve', tx_ref=tx,
                sequence_index=i,
            ))
        events.append(make_evm_event(
            ts, HistoryEventType.RECEIVE, mint, HistoryEventSubType.RECEIVE_WRAPPED, asset=pool,
            location=LOCATION_GNOSIS, counterparty='curve',
            tx_ref=tx, sequence_index=len(deposits),
        ))
    tx = make_evm_tx_hash()
    for i, (asset, amount) in enumerate(zip(tokens, _CURVE_PAYOUTS, strict=True)):
        events.append(make_evm_event(
            exit_ts, HistoryEventType.WITHDRAWAL, amount, HistoryEventSubType.REDEEM_WRAPPED,
            asset=asset, location=LOCATION_GNOSIS, counterparty='curve',
            tx_ref=tx, sequence_index=i,
        ))
    events.append(make_evm_event(
        exit_ts, HistoryEventType.SPEND, _CURVE_SHARES, HistoryEventSubType.RETURN_WRAPPED,
        asset=pool, location=LOCATION_GNOSIS, counterparty='curve',
            tx_ref=tx, sequence_index=3,
    ))
    return run_cost_basis(
        database, events, main_currency=A_EUR, method=CostBasisMethod.FIFO,
        include_crypto2crypto=True, taxfree_after_period=-1,
        price_map={(token, ts): 1 for token in tokens for ts in (
            Timestamp(first - 1), first, second, exit_ts,
        )},
    )


def test_curve_three_pool_cross_year(database: DBHandler) -> None:
    ids = run_curve_lifecycle(database)
    assert _spend_row(database, str(ids[-1])) == (
        [(str(ids[6]), FVal(300)), (str(ids[8]), FVal('0.026346456492463417'))],
        FVal('0.200097216543448681'), FVal('300.026235'), ZERO,
    )
    payouts = sum(map(FVal, _CURVE_PAYOUTS), start=ZERO)
    assert payouts - FVal('300.026235') == FVal('0.200097216543448681')
    with database.conn.read_ctx() as cursor:
        state = json.loads(cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()[0])
    assert [data['lots'] for bucket, data in state['buckets'] if (
        bucket[3] == 'eip155:100/erc20:0x14875ba4DD25d985876074C5ca6F9DcbCa20C80e'
    )] == [[]]
    summary = query_pnl_report_summary(
        database, HistoryEventFilterQuery.make(from_ts=Timestamp(1735689600)),
    )
    assert summary['totals']['total_pnl'] == '0.200097216543448681'
    assert summary['health']['open_data_issues']['total'] == 0


def _lp_exit(
        at: int,
        burn: str = '1',
        payouts: tuple[tuple[Asset, str], ...] = ((A_DAI, '1'), (A_USDC, '2')),
) -> list[EvmEvent]:
    tx = make_evm_tx_hash()
    return [
        _event(
            at, burn, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            tx_ref=tx, counterparty='curve',
        ),
        *(
            _event(
                at, amount, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
                asset=asset, tx_ref=tx, counterparty='curve', sequence_index=i,
            ) for i, (asset, amount) in enumerate(payouts, start=1)
        ),
    ]


def _lp_exit_rule(database: DBHandler, treatment: TxAccountingTreatment) -> None:
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        accounting_treatment=treatment,
    )


@pytest.mark.parametrize(('treatment', 'taxable', 'is_purchase'), [
    (TxAccountingTreatment.SWAP, True, True),
    (TxAccountingTreatment.LIQUIDITY_POOL, True, True),
    (TxAccountingTreatment.LIQUIDITY_POOL, False, False),
    (TxAccountingTreatment.BASIS_TRANSFER, True, False),
])
@pytest.mark.parametrize('before_sale', [True, False])
def test_canada_liquidity_payout(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        taxable: bool,
        is_purchase: bool,
        before_sale: bool,
) -> None:
    """A taxable payout acquires fresh units. A basis transfer only moves existing units."""
    _lp_exit_rule(database, treatment)
    _add_rule(database, HistoryEventType.SPEND)
    _add_rule(database, HistoryEventType.RECEIVE, taxable=False)
    buy, mint, exit_at, sale, final = (
        day * DAY_IN_SECONDS for day in (-90, -80, 5, 10 if before_sale else 0, 60)
    )
    prices = {
        (A_DAI, _ts(buy)): 10, (A_ETH, _ts(mint)): 100, (A_ETH, _ts(exit_at)): 100,
        (A_DAI, _ts(exit_at)): 8, (A_USDC, _ts(exit_at)): 20, (A_ETH, _ts(exit_at + 1)): 1,
        (A_DAI, _ts(sale)): 6, (A_DAI, _ts(final)): 15,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            _event(buy, '10', HistoryEventType.RECEIVE, asset=A_DAI),
            _event(mint, '1', HistoryEventType.RECEIVE),
            *_lp_exit(exit_at, payouts=((A_DAI, '10'), (A_USDC, '1'))),
            _event(exit_at + 1, '1', HistoryEventType.RECEIVE),
        ], price_map=prices, method=CostBasisMethod.CANADA, include_crypto2crypto=taxable)
        sale_id, final_id = run_cost_basis(database, [
            _event(sale, '10', HistoryEventType.SPEND, asset=A_DAI),
            _event(final, '10', HistoryEventType.SPEND, asset=A_DAI),
        ], price_map=prices)

    incremental = query_events_cost_basis(database, [sale_id, final_id])['entries']
    loss = 30 if before_sale else 40
    assert incremental[str(sale_id)][0]['superficial_loss'] == (str(loss) if is_purchase else '0')
    assert incremental[str(sale_id)][0]['realized_pnl'] == ('0' if is_purchase else str(-loss))
    assert incremental[str(final_id)][0]['basis_removed'] == (
        '120' if is_purchase else '90' if before_sale else '80'
    )
    with database.user_write() as cursor:
        database.set_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS, '0')
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [sale_id, final_id])['entries'] == incremental


@pytest.mark.parametrize('checkpoint_interval', [1, 10_000, None])
@pytest.mark.parametrize('exit_day', [-5, 5])
@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.SWAP,
])
def test_canada_unpriced_pool_exit(
        database: DBHandler,
        checkpoint_interval: int | None,
        exit_day: int,
        treatment: TxAccountingTreatment,
) -> None:
    """A missing payout quote prevents both receipts from entering closing inventory."""
    _lp_exit_rule(database, treatment)
    _add_rule(database, HistoryEventType.SPEND)
    _add_rule(database, HistoryEventType.RECEIVE, taxable=False)
    buy, mint, recent, exit_at = (day * DAY_IN_SECONDS for day in (-90, -80, -15, exit_day))
    prices = {
        (A_DAI, _ts(buy)): 10, (A_ETH, _ts(mint)): 20, (A_ETH, _ts(exit_at)): 20,
        (A_DAI, _ts(recent)): 10, (A_DAI, _ts(exit_at)): 10, (A_DAI, _ts(0)): 6,
    }
    with patch(
        'rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval or 1,
    ):
        *_, dai, usdc = run_cost_basis(database, [
            _event(buy, '1', HistoryEventType.RECEIVE, asset=A_DAI),
            _event(mint, '1', HistoryEventType.RECEIVE),
            _event(recent, '1', HistoryEventType.RECEIVE, asset=A_DAI),
            *_lp_exit(exit_at, payouts=((A_DAI, '1'), (A_USDC, '1'))),
        ], price_map=prices, method=CostBasisMethod.CANADA)
        if checkpoint_interval is None:
            # Replay retained rows without either repricing them or loading their closing lots.
            with database.user_write() as cursor:
                cursor.execute('DELETE FROM cost_basis_checkpoints')
        sale, = run_cost_basis(database, [
            _event(0, '2', HistoryEventType.SPEND, asset=A_DAI),
        ], price_map=prices)
        ids = [sale, dai, usdc]
        incremental = query_events_cost_basis(database, ids)['entries']
        with database.user_write() as cursor:
            database.wipe_cost_basis(cursor)
        run_cost_basis(database, price_map=prices)
        rebuilt = query_events_cost_basis(database, ids)['entries']
        assert rebuilt == incremental
        assert set(rebuilt) == {str(sale)}
        assert rebuilt[str(sale)][0]['superficial_loss'] == '0'
        assert rebuilt[str(sale)][0]['realized_pnl'] == '-8'

        # Once the missing price is supplied both units exist, but only one DAI remains.
        prices[A_USDC, _ts(exit_at)] = 10
        with database.user_write() as cursor:
            database.set_static_cache(
                cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS, str(_ts_ms(exit_at)),
            )
        run_cost_basis(database, price_map=prices)
        resolved = query_events_cost_basis(database, ids)['entries']
        assert set(resolved) == set(map(str, ids))
        assert resolved[str(sale)][0]['superficial_loss'] == '4'
        assert resolved[str(sale)][0]['realized_pnl'] == '-4'


def test_canada_pool_exit_retries_before_recording_sale(database: DBHandler) -> None:
    """A transient failure in the lookahead must leave the preceding loss unprocessed."""
    _lp_exit_rule(database, TxAccountingTreatment.BASIS_TRANSFER)
    _add_rule(database, HistoryEventType.SPEND)
    _add_rule(database, HistoryEventType.RECEIVE, taxable=False)
    events = [
        _event(-90 * DAY_IN_SECONDS, '1', HistoryEventType.RECEIVE, asset=A_DAI),
        _event(-80 * DAY_IN_SECONDS, '2', HistoryEventType.RECEIVE),
        _event(-15 * DAY_IN_SECONDS, '1', HistoryEventType.RECEIVE, asset=A_DAI),
        _event(0, '2', HistoryEventType.SPEND, asset=A_DAI),
        *_lp_exit(5 * DAY_IN_SECONDS, '2', ((A_DAI, '1'), (A_USDC, '1'))),
    ]
    with database.user_write() as cursor:
        database.set_settings(
            cursor, ModifiableDBSettings(cost_basis_method=CostBasisMethod.CANADA),
        )
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=events)

    limited = True
    requested = []

    def price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        requested.append((from_asset, timestamp))
        if from_asset == A_USDC and limited:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset, to_asset=to_asset, time=timestamp, rate_limited=True,
            )
        return Price(FVal(6 if timestamp == _ts(0) else 10))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price
        assert process_cost_basis(database, database.msg_aggregator) is False
        with database.conn.read_ctx() as cursor:
            assert database.get_static_cache(
                cursor, DBCacheStatic.COST_BASIS_STALLED_REASON,
            ) == FailureCause.RATE_LIMITED.value
            assert cursor.execute('SELECT COUNT(*) FROM event_cost_basis').fetchone()[0] == 0
        limited = False
        requested.clear()
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert requested.count((A_USDC, _ts(5 * DAY_IN_SECONDS))) == 1
        with database.conn.read_ctx() as cursor:
            assert get_unprocessed_from_ts(cursor=cursor, database=database) is None
            assert cursor.execute(
                'SELECT realized_pnl FROM event_cost_basis WHERE timestamp = ?', (_ts_ms(0),),
            ).fetchone() == ('-4',)


def test_lp_group_identity_and_exclusions() -> None:
    tx = make_evm_tx_hash()
    legs = []
    for owner, log, pool in (
        (TEST_ADDR1, 'log:8', 'pool1'),
        (TEST_ADDR1, 'log:9', 'pool2'),
        (TEST_ADDR2, 'log:8', 'pool1'),
    ):
        for ev in _lp_exit(1):
            ev.tx_ref = tx
            ev.group_identifier = 'one transaction'
            ev.location_label = owner
            ev.extra_data = {'lp_operation': {
                'operation_type': 'exit', 'operation_id': log, 'pool_id': pool,
                'lp_token': A_ETH.identifier,
            }}
            legs.append(ev)
    for event_type, subtype, protocol in (
        (HistoryEventType.SPEND, HistoryEventSubType.FEE, CPT_GAS),
        (HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, 'curve'),
        (HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, 'curve'),
        (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, 'curve'),
        (HistoryEventType.TRANSFER, HistoryEventSubType.NONE, 'curve'),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL, 'curve'),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL, 'curve'),
        (HistoryEventType.RECEIVE, HistoryEventSubType.NONE, 'curve'),
    ):
        ev = _event(1, '1', event_type, subtype, counterparty=protocol, tx_ref=tx)
        ev.group_identifier = 'one transaction'
        ev.extra_data = dict(legs[0].extra_data or {})
        if subtype == HistoryEventSubType.NONE:
            ev.extra_data['lp_profit'] = {'task_id': 'lp', 'exit_event_id': 1}
        legs.append(ev)
    grouped = group_liquidity_pool_operations(legs, set())
    assert set(grouped) == set(range(9))
    assert len({id(op) for op in grouped.values()}) == 3
    for start in (0, 3, 6):
        assert grouped[start].is_complete
        assert grouped[start].legs == tuple(legs[start:start + 3])
        assert grouped[start].pool_id == ('pool2' if start == 3 else 'pool1')


def test_lp_user_contract_and_residual() -> None:
    tx = make_evm_tx_hash()
    pool = A_DAI.resolve_to_evm_token().evm_address
    events = [
        _event(1, '1', HistoryEventType.SPEND, asset=A_DAI, tx_ref=tx),
        _event(1, '2', HistoryEventType.RECEIVE, address=pool, tx_ref=tx, sequence_index=1),
        _event(1, '1', HistoryEventType.RECEIVE, address=pool, tx_ref=tx, sequence_index=2),
    ]
    assert not group_liquidity_pool_operations(events, set(), {(10, pool)})
    operation = group_liquidity_pool_operations(events, set(), {(1, pool)})[0]
    assert operation.is_complete and operation.operation_type == 'exit'
    assert operation.pool_address == pool and operation.lp_token == A_DAI.identifier
    assert operation.in_events == tuple(events[1:])
    swap = [
        _event(1, '1', HistoryEventType.SPEND, address=pool, tx_ref=tx),
        _event(1, '2', HistoryEventType.RECEIVE, asset=A_USDC, address=pool, tx_ref=tx),
    ]
    assert not group_liquidity_pool_operations(swap, set(), {(1, pool)})
    keys = [('ETH', 1), ('ETH', 0), ('USDC', 0)]
    for order in itertools.permutations(keys):
        values = allocate_proportional_total(FVal(1), [(key, FVal(1)) for key in order])
        assert sum(values, start=ZERO) == 1
        assert values[order.index(('ETH', 0))] > FVal(1) / 3
        unequal = dict(zip(keys, (FVal(1), FVal(3), FVal(13)), strict=True))
        values = allocate_proportional_total(FVal(1), [(key, unequal[key]) for key in order])
        assert sum(values, start=ZERO) == 1


@pytest.mark.parametrize('order', list(itertools.permutations(range(3))))
@pytest.mark.parametrize('treatment', list(TxAccountingTreatment))
def test_lp_multi_asset_join(
        database: DBHandler,
        order: tuple[int, ...],
        treatment: TxAccountingTreatment,
) -> None:
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=treatment,
    )
    assets = (A_DAI, A_USDC, A_DAI)
    tx = make_evm_tx_hash()
    swap = treatment == TxAccountingTreatment.SWAP
    prices = {(A_DAI, _ts(1)): 2, (A_USDC, _ts(2)): 5}
    if swap:
        prices.update({(A_DAI, _ts(3)): 1, (A_USDC, _ts(3)): 1})
    ids = run_cost_basis(
        database, events=[
            _event(1, '4', HistoryEventType.RECEIVE, asset=A_DAI),
            _event(2, '2', HistoryEventType.RECEIVE, asset=A_USDC),
            *(
                _event(
                    3, str(i + 1), HistoryEventType.DEPOSIT,
                    HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                    asset=assets[i], tx_ref=tx, sequence_index=order.index(i),
                    counterparty='curve',
                ) for i in range(3)
            ),
            _event(
                3, '18', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                tx_ref=tx, sequence_index=3, counterparty='curve',
            ),
            _event(4, '18', HistoryEventType.SPEND),
        ], price_map=prices, include_crypto2crypto=False,
    )
    row = _rows_by_id(database, 'basis_per_unit, lots_consumed_json')[ids[5]]
    assert sorted(json.loads(row[1])['basis_dependency_event_ids']) == sorted(ids[2:5])
    assert FVal(row[0]) * 18 == (6 if swap else 18)
    consumed, _, removed, remaining = _spend_row(database, str(ids[-1]))
    assert removed == (6 if swap else 18) and remaining == ZERO
    if not swap:
        assert sorted(consumed) == sorted([
            (str(ids[0]), FVal(2)), (str(ids[0]), FVal(6)), (str(ids[1]), FVal(10)),
        ])
    assert not DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )


@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.SWAP, TxAccountingTreatment.BASIS_TRANSFER,
])
@pytest.mark.parametrize('gap', ['ignored', 'missing', 'incomplete'])
def test_lp_incomplete_and_unpriced(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        gap: str,
) -> None:
    _lp_exit_rule(database, treatment)
    if gap == 'ignored':
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, A_USDC)
    legs = _lp_exit(2)
    if gap == 'incomplete':
        legs = [legs[0], _event(
            2, '1', HistoryEventType.RECEIVE, asset=A_DAI, tx_ref=legs[0].tx_ref, sequence_index=1,
        )]
    ids = run_cost_basis(
        database, [_event(1, '1', HistoryEventType.RECEIVE), *legs],
        price_map={(A_ETH, _ts(1)): 12, (A_ETH, _ts(2)): 30, (A_DAI, _ts(2)): 1},
    )
    rows = _rows_by_id(database, 'basis_per_unit')
    kind = IssueKind.MISSING_PRICE if gap == 'missing' else IssueKind.INCOMPLETE_SWAP
    issues = DataIssuesManager(database).list_issues(DataIssueFilters(kind=kind))
    assert [issue.event_identifier for issue in issues] == [ids[3 if gap == 'missing' else 1]]
    if gap == 'incomplete':
        assert rows[ids[2]] == ('1',)
    else:
        assert not set(ids[2:]) & rows.keys()


@pytest.mark.parametrize('capitalized', [False, True])
def test_lp_exit_fees_and_duplicate_asset(database: DBHandler, capitalized: bool) -> None:
    _lp_exit_rule(database, TxAccountingTreatment.SWAP)
    legs = _lp_exit(2, payouts=((A_DAI, '2'), (A_DAI, '1')))
    fee = _event(
        2, '1', HistoryEventType.SPEND, HistoryEventSubType.FEE, asset=A_USDC,
        tx_ref=legs[0].tx_ref, counterparty='curve', sequence_index=3,
    )
    ids = run_cost_basis(
        database, [
            _event(1, '1', HistoryEventType.RECEIVE),
            _event(1, '1', HistoryEventType.RECEIVE, asset=A_USDC), *legs, fee,
        ], price_map={
            (A_ETH, _ts(1)): 12, (A_ETH, _ts(2)): 30, (A_DAI, _ts(2)): 1,
            (A_USDC, _ts(1)): 2, (A_USDC, _ts(2)): 2,
        }, include_fees_in_cost_basis=capitalized, include_crypto2crypto=True,
    )
    rows = _rows_by_id(database, 'realized_pnl, basis_per_unit')
    assert rows[ids[2]][0] == ('16' if capitalized else '18')
    assert rows[ids[3]] == rows[ids[4]] == (None, '10')
    assert rows[ids[5]][0] == ('0' if capitalized else '-2')


def test_lp_partial_exits_transit_and_replay(database: DBHandler) -> None:
    _lp_exit_rule(database, TxAccountingTreatment.BASIS_TRANSFER)
    first = _lp_exit(2)
    first[2].timestamp = _ts_ms(4)
    events = [
        _event(1, '3', HistoryEventType.RECEIVE), *first,
        _event(3, '1', HistoryEventType.SPEND, asset=A_USDC),
        *_lp_exit(5, '2', ((A_DAI, '4'),)),
        _event(6, '5', HistoryEventType.SPEND, asset=A_DAI),
    ]
    prices = {(A_ETH, _ts(1)): 12, (A_DAI, _ts(2)): 1, (A_USDC, _ts(4)): 1}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        ids = run_cost_basis(database, events, price_map=prices)
        assert _checkpoint_timestamps(database)[0:2] == [_ts_ms(2), _ts_ms(5)]
        assert _spend_row(database, str(ids[1]))[2:] == (FVal(12), FVal(24))
        assert _spend_row(database, str(ids[4]))[0] == []
        assert _spend_row(database, str(ids[5]))[2:] == (FVal(24), ZERO)
        assert _spend_row(database, str(ids[-1]))[2:] == (FVal(28), ZERO)
        columns = (
            ROW_COLUMNS + ', proceeds, taxfree_pnl, is_taxable, location, protocol, '
            'timestamp, sequence_index'
        )
        expected = _rows(database, columns)
        with database.user_write() as cursor:
            cursor.execute('DELETE FROM cost_basis_checkpoints WHERE timestamp>?', (_ts_ms(2),))
            mark_stale_from_ts(cursor, from_ts=_ts_ms(5), include_balances=False)
        run_cost_basis(database)
        assert _rows(database, columns) == expected
        run_cost_basis(database)
        assert _rows(database, columns) == expected
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, from_ts=0, include_balances=False)
        run_cost_basis(database, price_map=prices)
        assert _rows(database, columns) == expected


def test_lp_tiny_lot_allocation_order() -> None:
    """Retain tiny lot quantities without changing the rounding of monetary amounts."""
    weights = [
        (('A', 0), FVal(2)), (('A', 1), FVal(2)),
        (('B', 0), FVal('1e-12')), (('B', 1), FVal('1e-12')),
    ]
    with localcontext(prec=8):
        for order in itertools.permutations(weights):
            units = allocate_proportional_total(FVal(1), order, as_units=True)
            assert sum(units, start=ZERO) == 1
            assert dict(zip((key for key, _ in order), units, strict=True)) == {
                ('A', 0): FVal('0.4999998'), ('A', 1): FVal('0.5'),
                ('B', 0): FVal('1e-7'), ('B', 1): FVal('1e-7'),
            }
        assert allocate_proportional_total(FVal(1), weights) == [
            FVal('0.5'), FVal('0.5'), ZERO, ZERO,
        ]


def test_lp_allocation_reserves_units_for_every_positive_lot() -> None:
    """One donor can run out of spare units before the last tiny lot is reached."""
    weights = [
        *((('A', i), FVal(1)) for i in range(4000)),
        *((('B', i), FVal('1e-12')) for i in range(2501)),
    ]
    with localcontext(prec=8):
        units = allocate_proportional_total(FVal(1), weights, as_units=True)
        assert min(units) > ZERO
        assert units[::-1] == allocate_proportional_total(FVal(1), weights[::-1], as_units=True)
    assert sum(units, start=ZERO) == 1


@pytest.mark.parametrize('total', ['0.99999998', '0.99999999'])
def test_lp_outer_join_preserves_tiny_leg(database: DBHandler, total: str) -> None:
    """Even a whole input leg below the common scale must contribute a positive lot."""
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    with localcontext(prec=8):
        ids = run_cost_basis(
            database, [
                _event(1, '3', HistoryEventType.RECEIVE, asset=A_DAI),
                _event(2, '1', HistoryEventType.RECEIVE, asset=A_USDC),
                _event(
                    3, '3', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                    asset=A_DAI, tx_ref=(tx := make_evm_tx_hash()), counterparty='curve',
                ),
                _event(
                    3, '1', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                    asset=A_USDC, tx_ref=tx, sequence_index=1, counterparty='curve',
                ),
                _event(
                    3, total, HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                    tx_ref=tx, sequence_index=2, counterparty='curve',
                ),
                _event(4, total, HistoryEventType.SPEND),
            ], price_map={(A_DAI, _ts(1)): 1, (A_USDC, _ts(2)): '1e-8'},
        )
        consumed, _, basis, remaining = _spend_row(database, str(ids[-1]))
        assert consumed == [
            (str(ids[0]), FVal(total) - (unit := FVal('1e-8'))), (str(ids[1]), unit),
        ]
        assert basis == 3 and remaining == ZERO


@pytest.mark.parametrize('partial', [False, True])
def test_lp_interleaved_sale_consumes_last_lot(database: DBHandler, partial: bool) -> None:
    """Subtract across leg scales without dropping the final cost-bearing lot."""
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    _add_rule(database, HistoryEventType.SPEND)
    prices = {
        (A_DAI, _ts(1)): 1, (A_USDC, _ts(2)): 27,
        (A_DAI, _ts(3)): 30_000_000, (A_ETH, _ts(5)): 30, (A_ETH, _ts(6)): 30,
    }
    with (
        localcontext(prec=8),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        ids = run_cost_basis(
            database, [
                _event(1, '3', HistoryEventType.RECEIVE, asset=A_DAI),
                _event(2, '2', HistoryEventType.RECEIVE, asset=A_USDC),
                _event(3, '1e-7', HistoryEventType.RECEIVE, asset=A_DAI),
                _event(
                    4, '3.0000001', HistoryEventType.DEPOSIT,
                    HistoryEventSubType.DEPOSIT_FOR_WRAPPED, asset=A_DAI,
                    tx_ref=(tx := make_evm_tx_hash()), counterparty='curve',
                ),
                _event(
                    4, '2', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                    asset=A_USDC, tx_ref=tx, sequence_index=1, counterparty='curve',
                ),
                _event(
                    4, '2', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                    tx_ref=tx, sequence_index=2, counterparty='curve',
                ),
                *([_event(5, '0.2', HistoryEventType.SPEND)] if partial else []),
                _event(6, '1.8' if partial else '2', HistoryEventType.SPEND),
            ], price_map=prices,
        )
        expected = ([
            (str(ids[1]), FVal('1.79999999')),
            (str(ids[2]), FVal('1e-8')),
        ], FVal(-3), FVal(57), ZERO) if partial else ([
            (str(ids[0]), FVal('0.19999999')),
            (str(ids[1]), FVal('1.8')),
            (str(ids[2]), FVal('1e-8')),
        ], ZERO, FVal(60), ZERO)
        assert _spend_row(database, str(ids[-1])) == expected
        for stale_from in (_ts_ms(6), _ts_ms(5), _ts_ms(4), _ts_ms(1)):
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, from_ts=stale_from, include_balances=False)
            run_cost_basis(database, price_map=prices)
            assert _spend_row(database, str(ids[-1])) == expected


def test_lp_join_preserves_tiny_lot_cost(database: DBHandler) -> None:
    """A small part of a deposit can carry substantial cost into a multi-asset mint."""
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    with localcontext(prec=8):
        ids = run_cost_basis(
            database, [
                _event(1, '3', HistoryEventType.RECEIVE, asset=A_DAI),
                _event(2, '0.0000001', HistoryEventType.RECEIVE, asset=A_DAI),
                _event(3, '2', HistoryEventType.RECEIVE, asset=A_USDC),
                _event(
                    4, '3.0000001', HistoryEventType.DEPOSIT,
                    HistoryEventSubType.DEPOSIT_FOR_WRAPPED, asset=A_DAI,
                    tx_ref=(tx := make_evm_tx_hash()), counterparty='curve',
                ),
                _event(
                    4, '2', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                    asset=A_USDC, tx_ref=tx, sequence_index=1, counterparty='curve',
                ),
                _event(
                    4, '2', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                    tx_ref=tx, sequence_index=2, counterparty='curve',
                ),
                _event(5, '2', HistoryEventType.SPEND),
            ], price_map={(A_DAI, _ts(1)): 1, (A_DAI, _ts(2)): 30_000_000, (A_USDC, _ts(3)): 3},
        )
        consumed, _, basis, remaining = _spend_row(database, str(ids[-1]))
        assert consumed == [
            (str(ids[0]), FVal('0.9999999')),
            (str(ids[1]), FVal('0.0000001')),
            (str(ids[2]), FVal(1)),
        ]
        assert basis == 12 and remaining == ZERO


@pytest.mark.parametrize('price', [None, 3])
def test_lp_exit_preserves_tiny_lots(database: DBHandler, price: int | None) -> None:
    """A positive source lot smaller than one unit of payout precision still carries its cost."""
    _lp_exit_rule(database, TxAccountingTreatment.BASIS_TRANSFER)
    with localcontext(prec=8):
        ids = run_cost_basis(
            database, [
                _event(1, '3', HistoryEventType.RECEIVE),
                _event(2, '0.0000001', HistoryEventType.RECEIVE),
                *_lp_exit(3, burn='3.0000001'),
                _event(4, '1', HistoryEventType.SPEND, asset=A_DAI),
                _event(4, '2', HistoryEventType.SPEND, asset=A_USDC),
            ], price_map={
                (A_ETH, _ts(1)): 4, (A_ETH, _ts(2)): price,
                (A_DAI, _ts(3)): 1, (A_USDC, _ts(3)): 1,
            },
        )
        for i in (1, 2):
            consumed, _, basis, remaining = _spend_row(database, str(ids[i + 4]))
            assert consumed == [
                (str(ids[0]), FVal(i) - (unit := FVal('0.0000001'))),
                (str(ids[1]), unit),
            ]
            assert basis == i * (FVal(4) + (unit if price is not None else ZERO))
            assert remaining == ZERO


def test_lp_uncovered_burn(database: DBHandler) -> None:
    _lp_exit_rule(database, TxAccountingTreatment.BASIS_TRANSFER)
    ids = run_cost_basis(
        database, [
            _event(1, '1', HistoryEventType.RECEIVE), *_lp_exit(2, burn='2'),
            _event(3, '1', HistoryEventType.SPEND, asset=A_DAI),
            _event(3, '2', HistoryEventType.SPEND, asset=A_USDC),
        ], price_map={(A_ETH, _ts(1)): 12, (A_DAI, _ts(2)): 1, (A_USDC, _ts(2)): 1},
    )
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS),
    )
    assert [issue.event_identifier for issue in issues] == [ids[1]]
    for i in (1, 2):
        consumed, _, basis, remaining = _spend_row(database, str(ids[i + 3]))
        assert consumed == [(str(ids[0]), FVal(i) / 2), (str(ids[i + 1]), FVal(i) / 2)]
        assert basis == i * 4 and remaining == ZERO


@pytest.mark.parametrize(('treatment', 'taxable', 'realizes', 'carried'), [
    (TxAccountingTreatment.SWAP, True, True, False),
    (TxAccountingTreatment.SWAP, False, False, False),
    (TxAccountingTreatment.BASIS_TRANSFER, True, False, True),
    (TxAccountingTreatment.LIQUIDITY_POOL, False, False, True),
    (TxAccountingTreatment.LIQUIDITY_POOL, True, True, False),
    (None, False, False, False),
])
@pytest.mark.parametrize('loss', [False, True])
def test_lp_profit_adjustment(
        database: DBHandler,
        treatment: TxAccountingTreatment | None,
        taxable: bool,
        realizes: bool,
        carried: bool,
        loss: bool,
) -> None:
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        taxable=treatment is not None, accounting_treatment=treatment,
    )
    kind = HistoryEventType.LOSS if loss else HistoryEventType.RECEIVE
    subtype = HistoryEventSubType.LIQUIDITY_PROVISION_LOSS if loss else HistoryEventSubType.REWARD
    _add_rule(database, kind, subtype)
    _add_rule(database, HistoryEventType.SPEND)
    gain = -10 if loss else 10
    price = (100 + gain) // 2
    assets = (A_DAI, A_USDC)
    prices = {
        (A_ETH, _ts(1)): 100, (A_ETH, _ts(2)): 100 + gain, (A_DAI, _ts(3)): 1,
        **{(asset, _ts(at)): price for asset in assets for at in (2, 4)},
    }
    exit_events = _lp_exit(2, payouts=((A_DAI, '1'), (A_USDC, '1')))
    ids = run_cost_basis(
        database, [
            _event(1, '1', HistoryEventType.RECEIVE),
            *exit_events,
        ], price_map=prices, include_crypto2crypto=taxable, main_currency=A_EUR,
    )
    adjustment = _event(
        3, '10', kind, subtype, asset=A_DAI, counterparty='curve',
        tx_ref=exit_events[0].tx_ref, sequence_index=10,
    )
    adjustment.extra_data = {'lp_profit': {'task_id': 'lp', 'exit_event_id': ids[1]}}
    profit, *sales = run_cost_basis(
        database, [adjustment, *(
            _event(4, '1', HistoryEventType.SPEND, asset=asset) for asset in assets
        )], price_map=prices,
    )
    incremental = _rows(database)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=0, include_balances=False)
    run_cost_basis(database, price_map=prices)
    assert _rows(database) == incremental
    rows = _rows_by_id(database, 'realized_pnl, lot_created_id, basis_removed')
    assert rows[ids[1]][0] == (str(gain) if realizes else '0')
    if realizes or carried:
        assert profit not in rows
    else:
        assert rows[profit] == (str(gain), None, None)
    for i, sale in enumerate(sales):
        assert _spend_row(database, str(sale)) == (
            [(str(ids[0 if carried else i + 2]), FVal(1))],
            FVal(gain // 2 if carried else 0), FVal(50 if carried else price), ZERO,
        )
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == str(gain)
    assert summary['export_counts']['lot_disposals'] == (3 if realizes else 2)


def test_lp_expense_only_exit_replay(database: DBHandler) -> None:
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        count_entire_amount_spend=True, count_cost_basis_pnl=False,
    )
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    prices = {
        (A_ETH, _ts(1)): 100, (A_ETH, _ts(2)): 110, (A_DAI, _ts(2)): 10,
        (A_USDC, _ts(2)): 50, (A_DAI, _ts(3)): 1,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        exit_events = _lp_exit(2)
        ids = run_cost_basis(
            database, [_event(1, '1', HistoryEventType.RECEIVE), *exit_events], price_map=prices,
        )
        adjustment = _event(
            3, '10', HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, asset=A_DAI,
            tx_ref=exit_events[0].tx_ref, sequence_index=10,
        )
        adjustment.extra_data = {'lp_profit': {'task_id': 'lp', 'exit_event_id': ids[1]}}
        profit, = run_cost_basis(database, [adjustment], price_map=prices)
    incremental = _rows(database)
    rows = _rows_by_id(database, 'realized_pnl')
    assert rows[ids[1]] == ('-110',)
    assert rows[profit] == ('10',)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=0, include_balances=False)
    run_cost_basis(database, price_map=prices)
    assert _rows(database) == incremental


@pytest.mark.parametrize('metadata', [
    {'protocol': 'curve'}, {'exit_event_id': 1}, {'task_id': 'lp', 'exit_event_id': '1'},
])
def test_lp_manual_metadata(database: DBHandler, metadata: dict[str, Any]) -> None:
    receipt = _event(1, '1', HistoryEventType.RECEIVE)
    receipt.extra_data = {'lp_profit': metadata}
    receipt_id, sale = run_cost_basis(
        database, [receipt, _event(2, '1', HistoryEventType.SPEND)],
        price_map={(A_ETH, _ts(1)): 7},
    )
    assert _spend_row(database, str(sale))[0] == [(str(receipt_id), FVal(1))]
    assert _spend_row(database, str(sale))[2] == 7
    legs = _lp_exit(3)
    legs[0].extra_data = receipt.extra_data
    assert group_liquidity_pool_operations(legs, set())[0].is_complete


def test_lp_swap_join_override_and_fees(database: DBHandler) -> None:
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    tx = make_evm_tx_hash()
    prices = {
        (A_DAI, _ts(1)): 1, (A_USDC, _ts(1)): 1,
        (A_DAI, _ts(2)): 2, (A_USDC, _ts(2)): 3,
    }
    ids = run_cost_basis(
        database, [
            _event(1, '2', HistoryEventType.RECEIVE, asset=A_DAI),
            _event(1, '1', HistoryEventType.RECEIVE, asset=A_USDC),
            *(
                _event(
                    2, '1', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                    asset=asset, tx_ref=tx, sequence_index=i,
                ) for i, asset in enumerate((A_DAI, A_USDC))
            ),
            _event(
                2, '1', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                tx_ref=tx, sequence_index=2,
            ),
            _event(
                2, '1', HistoryEventType.SPEND, HistoryEventSubType.FEE, asset=A_DAI,
                tx_ref=tx, sequence_index=3,
            ),
        ], price_map=prices, include_fees_in_cost_basis=True,
    )
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.SWAP, event_ids=[ids[3]],
    )
    run_cost_basis(database, price_map=prices)
    rate, metadata = _rows_by_id(database, 'basis_per_unit, lots_consumed_json')[ids[4]]
    assert rate == '7'
    assert set(json.loads(metadata)['basis_dependency_event_ids']) == {ids[2], ids[3], ids[5]}


def test_lp_ordinary_single_output_control(database: DBHandler) -> None:
    _add_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    tx = make_evm_tx_hash()
    ids = run_cost_basis(
        database, [
            _event(1, '1', HistoryEventType.RECEIVE),
            _event(2, '1', HistoryEventType.TRADE, HistoryEventSubType.SPEND, tx_ref=tx),
            _event(
                2, '3', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE,
                tx_ref=tx, sequence_index=1, asset=A_DAI,
            ),
        ], price_map={(A_ETH, _ts(1)): 12, (A_ETH, _ts(2)): 30, (A_DAI, _ts(2)): 1},
        include_crypto2crypto=True,
    )
    assert _spend_row(database, str(ids[1]))[1] == 18
    assert _rows_by_id(database, 'basis_per_unit')[ids[2]] == ('10',)


def test_lp_two_interleaved_exits_and_early_profit(database: DBHandler) -> None:
    _lp_exit_rule(database, TxAccountingTreatment.SWAP)
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    tx = make_evm_tx_hash()
    db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        for asset in (A_ETH, A_WETH):
            db.add_history_event(cursor, _event(1, '1', HistoryEventType.RECEIVE, asset=asset))
        for index, asset in enumerate((A_ETH, A_WETH)):
            burn, dai, usdc = _lp_exit(2)
            burn.asset = asset
            for i, ev in enumerate((burn, dai, usdc)):
                ev.tx_ref = tx
                ev.group_identifier = burn._calculate_group_identifier(tx, LOCATION_ETHEREUM)
                ev.sequence_index = 1 + index + 2 * i
                ev.extra_data = {'lp_operation': {
                    'operation_type': 'exit', 'operation_id': f'log:{index}',
                    'lp_token': asset.identifier,
                }}
            burn_id = db.add_history_event(cursor, burn)
            db.add_history_event(cursor, dai)
            db.add_history_event(cursor, usdc)
        reward = _event(
            2, '5', HistoryEventType.RECEIVE, HistoryEventSubType.REWARD,
            asset=A_DAI, tx_ref=tx, counterparty='curve',
        )
        reward.extra_data = {'lp_profit': {'task_id': 'lp', 'exit_event_id': burn_id}}
        reward_id = db.add_history_event(cursor, reward)
    run_cost_basis(database, price_map={
        (A_ETH, _ts(1)): 1, (A_WETH, _ts(1)): 1,
        (A_ETH, _ts(2)): 12, (A_WETH, _ts(2)): 30,
        (A_DAI, _ts(2)): 1, (A_USDC, _ts(2)): 1,
    }, include_crypto2crypto=True)
    assert reward_id not in _rows_by_id(database, 'lot_created_id')
    assert [row[0] for row in _rows(database, 'basis_per_unit')][-4:] == ['4', '10', '4', '10']
    assert not DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )


def test_lp_user_marked_contract_materialization(database: DBHandler) -> None:
    pool = A_DAI.resolve_to_evm_token().evm_address
    DBLiquidityPools(database).add_pool(ChainID.ETHEREUM, pool)
    _add_rule(
        database, HistoryEventType.SPEND,
        accounting_treatment=TxAccountingTreatment.LIQUIDITY_POOL,
    )
    tx = make_evm_tx_hash()
    ids = run_cost_basis(
        database, [
            _event(1, '1', HistoryEventType.RECEIVE),
            _event(1, '2', HistoryEventType.RECEIVE, asset=A_USDC),
            _event(2, '1', HistoryEventType.SPEND, address=pool, tx_ref=tx),
            _event(
                2, '2', HistoryEventType.SPEND, asset=A_USDC,
                address=pool, tx_ref=tx, sequence_index=1,
            ),
            _event(
                2, '3', HistoryEventType.RECEIVE, asset=A_DAI, tx_ref=tx, sequence_index=2,
            ),
        ], price_map={(A_ETH, _ts(1)): 10, (A_USDC, _ts(1)): 1},
        include_crypto2crypto=False,
    )
    rate, origins = _rows_by_id(database, 'basis_per_unit, lot_created_id')[ids[-1]]
    assert rate == '4'
    assert set(origins.split(',')) == {str(ids[0]), str(ids[1])}
    assert not DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )

    burn_tx, swap_tx = make_evm_tx_hash(), make_evm_tx_hash()
    burn, payout, swap, receipt = run_cost_basis(
        database, [
            _event(3, '3', HistoryEventType.SPEND, asset=A_DAI, tx_ref=burn_tx),
            _event(
                3, '1', HistoryEventType.RECEIVE, address=pool, tx_ref=burn_tx, sequence_index=1,
            ),
            _event(4, '1', HistoryEventType.SPEND, address=pool, tx_ref=swap_tx),
            _event(
                4, '2', HistoryEventType.RECEIVE, address=pool, asset=A_USDC,
                tx_ref=swap_tx, sequence_index=1,
            ),
        ], price_map={(A_USDC, _ts(4)): 9, (A_ETH, _ts(4)): 18},
    )
    rows = _rows_by_id(database, 'basis_per_unit, lot_created_id')
    assert rows[payout][0] == '12'
    assert _spend_row(database, str(burn))[2] == _spend_row(database, str(swap))[2] == 12
    assert rows[receipt] == ('9', str(receipt))


@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.LIQUIDITY_POOL,
])
@pytest.mark.parametrize('exit_pool', [False, True])
def test_lp_carry_fees(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        exit_pool: bool,
) -> None:
    prices = {
        (A_ETH, _ts(1)): 100, (A_DAI, _ts(1)): 40, (A_USDC, _ts(1)): 60,
        (A_DAI, _ts(2)): 40, (A_USDC, _ts(2)): 60,
        (A_WETH, _ts(1)): 2, (A_WETH, _ts(2)): 2,
    }
    if exit_pool:
        _lp_exit_rule(database, treatment)
        legs = _lp_exit(2, payouts=((A_DAI, '1'), (A_USDC, '1')))
        expected = [FVal('40.8'), FVal('61.2')]
    else:
        _add_rule(
            database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            accounting_treatment=treatment,
        )
        tx = make_evm_tx_hash()
        legs = [
            _event(
                2, '1', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=asset, tx_ref=tx, counterparty='curve', sequence_index=i,
            ) for i, asset in enumerate((A_DAI, A_USDC))
        ]
        legs.append(_event(
            2, '1', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
            tx_ref=tx, counterparty='curve', sequence_index=2,
        ))
        expected = [FVal(102)]
    inputs = legs[:-len(expected)]
    outputs = legs[-len(expected):]
    fee = _event(
        2, '1', HistoryEventType.SPEND, HistoryEventSubType.FEE, asset=A_WETH,
        tx_ref=legs[0].tx_ref, counterparty='curve', sequence_index=3,
    )
    ids = run_cost_basis(
        database, [
            *(_event(1, '1', HistoryEventType.RECEIVE, asset=ev.asset) for ev in (*inputs, fee)),
            *legs, fee,
        ], price_map=prices, include_crypto2crypto=False, include_fees_in_cost_basis=True,
        main_currency=A_EUR,
    )
    rows = _rows_by_id(database, 'basis_per_unit, lots_consumed_json, is_taxable')
    assert rows[ids[-1]][2] == 0
    for receipt, basis in zip(ids[-len(outputs) - 1:-1], expected, strict=True):
        rate, raw_data, _ = rows[receipt]
        assert FVal(rate) == basis
        assert ids[-1] in json.loads(raw_data)['basis_dependency_event_ids']

    # Force reconstruction from stored weights without access to historical fee prices.
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM cost_basis_checkpoints')
    sales = run_cost_basis(database, [
        _event(3, '1', HistoryEventType.SPEND, asset=ev.asset) for ev in outputs
    ])
    assert [_spend_row(database, str(sale))[2] for sale in sales] == expected


@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.SWAP, TxAccountingTreatment.BASIS_TRANSFER,
])
def test_lp_incomplete_balancer_payout(
        database: DBHandler,
        treatment: TxAccountingTreatment,
) -> None:
    _lp_exit_rule(database, treatment)
    legs = _lp_exit(2, payouts=((A_DAI, '1'),))
    for leg in legs:
        leg.counterparty = 'balancer-v2'
        leg.extra_data = {'lp_operation': {
            'operation_type': 'exit', 'operation_id': 'log:3', 'lp_token': A_ETH.identifier,
            'incomplete': True,
        }}
    operation = group_liquidity_pool_operations(legs, set())[0]
    assert not operation.is_complete and operation.missing_reason == 'missing_counterpart_leg'
    ids = run_cost_basis(
        database, [_event(1, '1', HistoryEventType.RECEIVE), *legs],
        price_map={(A_ETH, _ts(1)): 100, (A_ETH, _ts(2)): 110, (A_DAI, _ts(2)): 40},
    )
    assert _rows_by_id(database, 'basis_per_unit')[ids[2]] == ('40',)
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert [issue.event_identifier for issue in issues] == [ids[1]]


def test_lp_aave_deposit_pairs(database: DBHandler) -> None:
    _add_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        counterparty=CPT_AAVE_V3, accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    tx = make_evm_tx_hash()
    legs = []
    for i, (asset, wrapped) in enumerate(((A_DAI, A_WETH), (A_USDC, A_ETH))):
        legs.extend([
            _event(
                2, '1', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=asset, tx_ref=tx, counterparty=CPT_AAVE_V3, sequence_index=i * 2,
            ), _event(
                2, '1', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                asset=wrapped, tx_ref=tx, counterparty=CPT_AAVE_V3, sequence_index=i * 2 + 1,
            ),
        ])
    assert not group_liquidity_pool_operations(legs, set())
    ids = run_cost_basis(
        database, [
            _event(1, '1', HistoryEventType.RECEIVE, asset=A_DAI),
            _event(1, '1', HistoryEventType.RECEIVE, asset=A_USDC), *legs,
        ], price_map={(A_DAI, _ts(1)): 40, (A_USDC, _ts(1)): 60},
    )
    rows = _rows_by_id(database, 'basis_per_unit, lot_created_id, basis_source')
    assert rows[ids[3]] == ('40', str(ids[0]), 'transfer_in')
    assert rows[ids[5]] == ('60', str(ids[1]), 'transfer_in')
    assert not DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )


def test_lp_deleted_exit_removes_or_suppresses_orphaned_adjustment(database: DBHandler) -> None:
    """Deleting an exit must not leave uncustomized LP profit taxable while keeping overrides."""
    from unittest.mock import Mock

    from rotkehlchen.constants.misc import ONE
    from rotkehlchen.tasks.liquidity_pool_profit import process_liquidity_pool_profits

    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, taxable=True)
    db_events = DBHistoryEvents(database)
    historian = Mock()
    historian.query_historical_price.return_value = ONE
    prices = {(asset, _ts(t)): 1 for asset in (A_DAI, A_EUR) for t in range(1, 8)}

    def _seed_round_trip(offset: int) -> tuple[int, int]:
        join_tx, exit_tx = make_evm_tx_hash(), make_evm_tx_hash()
        join_meta = {'lp_operation': {
            'operation_type': 'join', 'operation_id': f'log:{offset}',
            'pool_id': f'pool-{offset}', 'lp_token': A_WETH.identifier,
        }}
        exit_meta = {'lp_operation': {
            'operation_type': 'exit', 'operation_id': f'log:{offset + 1}',
            'pool_id': f'pool-{offset}', 'lp_token': A_WETH.identifier,
        }}
        with database.user_write() as cursor:
            join_dai = _event(
                offset, '100', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=A_DAI, tx_ref=join_tx, counterparty='curve', sequence_index=0,
            )
            join_dai.extra_data = join_meta
            join_lp = _event(
                offset, '10', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_WETH, tx_ref=join_tx, counterparty='curve', sequence_index=1,
            )
            join_lp.extra_data = join_meta
            burn = _event(
                offset + 1, '10', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
                asset=A_WETH, tx_ref=exit_tx, counterparty='curve', sequence_index=0,
            )
            burn.extra_data = exit_meta
            withdraw = _event(
                offset + 1, '110', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
                asset=A_DAI, tx_ref=exit_tx, counterparty='curve', sequence_index=1,
            )
            withdraw.extra_data = exit_meta
            db_events.add_history_event(cursor, join_dai)
            db_events.add_history_event(cursor, join_lp)
            burn_id = db_events.add_history_event(cursor, burn)
            db_events.add_history_event(cursor, withdraw)
        assert burn_id is not None
        generated = process_liquidity_pool_profits(database, historian).generated_events
        reward = next(
            ev for ev in generated
            if (ev.extra_data or {})['lp_profit']['exit_event_id'] == burn_id
        )
        assert reward.identifier is not None
        return burn_id, reward.identifier

    # 1. Control: with burn present, generated reward is taxable for 10.
    burn_id, reward_id = _seed_round_trip(1)
    run_cost_basis(database, price_map=prices, main_currency=A_EUR)
    assert _rows_by_id(database, 'is_taxable, realized_pnl')[reward_id] == (1, '10')

    # 2. Deleting the burn via DBHistoryEvents removes the uncustomized generated reward.
    assert db_events.delete_history_events_by_identifier([burn_id]) is None
    run_cost_basis(database, price_map=prices, main_currency=A_EUR)
    assert reward_id not in _rows_by_id(database, 'is_taxable, realized_pnl')

    # 3. Even if the burn is removed directly in SQL (leaving the reward row), cost basis
    # suppresses the orphaned uncustomized adjustment.
    burn_id_sql, reward_id_sql = _seed_round_trip(3)
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM history_events WHERE identifier=?', (burn_id_sql,))
        mark_stale_from_ts(cursor, from_ts=0, include_balances=False)
    run_cost_basis(database, price_map=prices, main_currency=A_EUR)
    assert reward_id_sql not in _rows_by_id(database, 'is_taxable, realized_pnl')

    # 4. Explicit user override (CUSTOMIZED) survives deletion of the exit.
    burn_id_custom, reward_id_custom = _seed_round_trip(5)
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) VALUES (?, ?, ?)',
            (
                reward_id_custom,
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            ),
        )
    assert db_events.delete_history_events_by_identifier([burn_id_custom]) is None
    run_cost_basis(database, price_map=prices, main_currency=A_EUR)
    assert _rows_by_id(database, 'is_taxable, realized_pnl')[reward_id_custom] == (1, '10')


def test_lp_pre_checkpoint_exit_and_mismatched_owner_adjustment(database: DBHandler) -> None:
    """An exit before the replay checkpoint still attributes its reward, whereas a reward
    whose owner or transaction does not match its source exit is suppressed."""
    _add_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        count_entire_amount_spend=True, count_cost_basis_pnl=False,
    )
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, taxable=True)
    prices = {
        (A_ETH, _ts(1)): 100, (A_ETH, _ts(2)): 110, (A_DAI, _ts(2)): 10,
        (A_USDC, _ts(2)): 50, (A_DAI, _ts(3)): 1, (A_DAI, _ts(4)): 1,
    }
    exit_events = _lp_exit(2)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        # Event at t=3 advances the checkpoint past t=2 so the exit is genuinely before start_ts.
        ids = run_cost_basis(
            database,
            [
                _event(1, '1', HistoryEventType.RECEIVE),
                *exit_events,
                _event(3, '1', HistoryEventType.RECEIVE, asset=A_DAI),
            ],
            price_map=prices,
        )
        valid_adj = _event(
            4, '10', HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, asset=A_DAI,
            tx_ref=exit_events[0].tx_ref, sequence_index=10,
        )
        valid_adj.extra_data = {'lp_profit': {'task_id': 'lp', 'exit_event_id': ids[1]}}
        wrong_owner_adj = _event(
            4, '10', HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, asset=A_DAI,
            tx_ref=exit_events[0].tx_ref, sequence_index=11,
        )
        wrong_owner_adj.location_label = TEST_ADDR2
        wrong_owner_adj.extra_data = {'lp_profit': {'task_id': 'lp', 'exit_event_id': ids[1]}}
        valid_id, wrong_owner_id = run_cost_basis(
            database, [valid_adj, wrong_owner_adj], price_map=prices,
        )
    rows = _rows_by_id(database, 'is_taxable, realized_pnl')
    assert rows[valid_id] == (1, '10')
    assert wrong_owner_id not in rows


def test_lp_user_pool_ordinary_share_transfers_and_decoded_burn(database: DBHandler) -> None:
    """Ordinary NONE share transfers on a user pool must not emit INCOMPLETE_SWAP,
    while explicitly decoded burns without payouts still do."""
    pool = A_DAI.resolve_to_evm_token().evm_address
    other_wallet = make_evm_address()
    DBLiquidityPools(database).add_pool(ChainID.ETHEREUM, pool)
    tx1, tx2 = make_evm_tx_hash(), make_evm_tx_hash()
    run_cost_basis(
        database,
        [
            _event(
                1, '2', HistoryEventType.RECEIVE, asset=A_DAI, address=other_wallet, tx_ref=tx1,
            ),
            _event(2, '1', HistoryEventType.SPEND, asset=A_DAI, address=other_wallet, tx_ref=tx2),
        ],
        price_map={(A_DAI, _ts(1)): 1, (A_DAI, _ts(2)): 1},
    )
    assert not DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )

    # An explicitly decoded burn (RETURN_WRAPPED) with no payout still emits INCOMPLETE_SWAP.
    burn_id, = run_cost_basis(
        database,
        [_event(
            3, '1', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            asset=A_DAI, address=pool, tx_ref=make_evm_tx_hash(),
        )],
        price_map={(A_DAI, _ts(1)): 1, (A_DAI, _ts(2)): 1, (A_DAI, _ts(3)): 1},
    )
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert [issue.event_identifier for issue in issues] == [burn_id]


def test_lp_user_pool_separate_share_contract_cost_basis(database: DBHandler) -> None:
    """A user-marked pool with a separate share token contract groups joins and exits."""
    from rotkehlchen.chain.evm.constants import ZERO_ADDRESS

    pool = make_evm_address()
    share_address = A_USDC.resolve_to_evm_token().evm_address
    DBLiquidityPools(database).add_pool(
        ChainID.ETHEREUM, pool, lp_token_address=share_address,
    )
    _add_rule(
        database, HistoryEventType.SPEND,
        accounting_treatment=TxAccountingTreatment.LIQUIDITY_POOL,
    )
    join_tx, exit_tx = make_evm_tx_hash(), make_evm_tx_hash()
    ids = run_cost_basis(
        database,
        [
            _event(1, '100', HistoryEventType.RECEIVE, asset=A_DAI),
            _event(2, '100', HistoryEventType.SPEND, asset=A_DAI, address=pool, tx_ref=join_tx),
            _event(
                2, '10', HistoryEventType.RECEIVE, asset=A_USDC, address=ZERO_ADDRESS,
                tx_ref=join_tx, sequence_index=1,
            ),
            _event(
                3, '10', HistoryEventType.SPEND, asset=A_USDC, address=ZERO_ADDRESS,
                tx_ref=exit_tx,
            ),
            _event(
                3, '110', HistoryEventType.RECEIVE, asset=A_DAI, address=pool,
                tx_ref=exit_tx, sequence_index=1,
            ),
        ],
        price_map={(A_DAI, _ts(1)): 1, (A_DAI, _ts(2)): 1, (A_DAI, _ts(3)): 1},
        include_crypto2crypto=True,
    )
    assert _rows_by_id(database, 'basis_per_unit')[ids[2]] == ('10',)
    assert _rows_by_id(database, 'realized_pnl')[ids[3]] == ('10',)
    assert not DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )


def _assert_non_taxable_graph_rewards(database: DBHandler, replay_from: TimestampMS) -> None:
    """The protocol override applies both after a rule change and on incremental replay."""
    _add_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD,
        counterparty=CPT_THEGRAPH, taxable=False,
    )
    for start in (None, replay_from):
        if start is not None:
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, start)
            assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        assert process_cost_basis(database, database.msg_aggregator)
        report = query_realized_pnl(database, HistoryEventFilterQuery.make(), group_by=None)
        assert not report['stale']
        assert report['num_unpriced_events'] == 0
        assert FVal(report['total_realized_pnl']) == FVal(report['total_taxfree_pnl']) == ZERO
        assert all(taxable == 0 for taxable, in _rows(database, 'is_taxable'))


def _harvest_stake(at: int, amount: int, previous: int = 0) -> EvmEvent:
    """A synthetic 1:1 AutoStake deposit with its before and after share counts."""
    event = _event(
        at, str(amount), HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET,
        asset=Asset(FARM_TOKEN_ID), counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE,
    )
    event.extra_data = {
        'harvest_shares_before': str(previous * 10**18),
        'harvest_shares_after': str((previous + amount) * 10**18),
    }
    return event


@pytest.mark.parametrize('auto_create', [False, True])
@pytest.mark.parametrize('case', [
    'missing_first', 'missing_middle', 'no_evidence', 'invalid', 'plain_stake', 'plain_exit',
])
def test_harvest_unverified_stake(database: DBHandler, auto_create: bool, case: str) -> None:
    """A missing deposit must not turn its principal into a reward on full or scoped replay."""
    farm = Asset(FARM_TOKEN_ID)
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    events = [_event(1, '6', HistoryEventType.RECEIVE, asset=farm)]
    if case in ('plain_stake', 'plain_exit'):
        events.append(_harvest_stake(2, 3))
        stake = _event(
            4, '3', HistoryEventType.SPEND if case == 'plain_stake' else HistoryEventType.RECEIVE,
            asset=farm, address=HARVEST_AUTO_STAKE,
        )
    else:
        stake = _harvest_stake(4, 3, previous=3)
        if case == 'no_evidence':
            stake.extra_data = None
        elif case == 'invalid':
            stake.extra_data = {'harvest_shares_before': '0', 'harvest_shares_after': 'invalid'}
        elif case == 'missing_middle':
            events.append(_harvest_stake(2, 1))
    events.extend((
        stake,
        _event(5, '8', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
               asset=farm, counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE),
    ))
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=auto_create))
        DBHistoryEvents(database).add_history_events(cursor, events)

    for start in (None, _ts_ms(5)):
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        with database.conn.read_ctx() as cursor:
            assert list(cursor.execute(
                'SELECT type, subtype, amount FROM history_events WHERE timestamp>=?',
                (_ts_ms(5),),
            )) == [('staking', 'remove asset', '8')]
            assert cursor.execute(
                'SELECT COUNT(*) FROM data_issues WHERE kind=?',
                (IssueKind.NEGATIVE_BALANCE.value,),
            ).fetchone() == (1,)

    trace = trace_bucket(
        database, Bucket(LOCATION_ETHEREUM, TEST_ADDR1, CPT_HARVEST_FINANCE, FARM_TOKEN_ID),
    )
    assert trace['rows'][-1]['status'] == 'stop'

    run_cost_basis(database, price_map={(farm, _ts(1)): 2, (farm, _ts(5)): 5})
    assert _rows(database, 'timestamp, direction, basis_source, is_taxable')[-1] == (
        _ts_ms(5), 'receive', 'transfer_in', 0,
    )


@pytest.mark.parametrize('auto_create', [False, True])
@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_harvest_profit_sharing_exit(
        database: DBHandler,
        auto_create: bool,
        method: CostBasisMethod,
) -> None:
    """A full FARM exit returns both deposits and prices only the increase."""
    farm = Asset(FARM_TOKEN_ID)
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    events = [
        _event(1, '3', HistoryEventType.RECEIVE, asset=farm),
        _harvest_stake(2, 3),
        _event(3, '3', HistoryEventType.RECEIVE, asset=farm),
        _harvest_stake(4, 3, previous=3),
        _event(5, '8', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
               asset=farm, counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE),
        _event(6, '8', HistoryEventType.SPEND, asset=farm),
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            auto_create_profit_events=auto_create, cost_basis_method=method,
        ))
        events_db = DBHistoryEvents(database)
        ids = [events_db.add_history_event(cursor, event) for event in events]

    def price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal({_ts(1): 2, _ts(3): 4, _ts(5): 5, _ts(6): 7}[timestamp]))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price
        for start in (None, _ts_ms(5)):
            if start is not None:
                with database.user_write() as cursor:
                    mark_stale_from_ts(write_cursor=cursor, from_ts=start)
            assert process_balances_and_cost_basis(
                database, database.msg_aggregator, from_ts=start,
            )
            with database.conn.read_ctx() as cursor:
                assert cursor.execute(
                    'SELECT amount FROM history_events WHERE identifier=?', (ids[4],),
                ).fetchone() == ('6' if auto_create else '8',)
                assert cursor.execute(
                    'SELECT realized_pnl FROM event_cost_basis WHERE is_taxable=1',
                ).fetchall() == [('10',)]
                assert cursor.execute(
                    'SELECT COUNT(*) FROM data_issues WHERE kind IN (?, ?)',
                    (IssueKind.NEGATIVE_BALANCE.value, IssueKind.MISSING_COST_BASIS.value),
                ).fetchone() == (0,)
            assert _spend_row(database, str(ids[-1]))[2] == FVal(28)  # 3 * 2 + 3 * 4 + 2 * 5

    trace = trace_bucket(
        database, Bucket(LOCATION_ETHEREUM, TEST_ADDR1, CPT_HARVEST_FINANCE, FARM_TOKEN_ID),
    )
    assert trace['rows'][-1]['balance_after'] == '0'
    assert trace['summary']['stored_balance_mismatches'] == 0


@pytest.mark.parametrize('counterparty', [None, CPT_HARVEST_FINANCE])
@pytest.mark.parametrize('action', ['add', 'edit', 'remove'])
def test_harvest_reward_rule_change(
        database: DBHandler,
        counterparty: str | None,
        action: Literal['add', 'edit', 'remove'],
) -> None:
    """Without a separate reward event the exit itself depends on the reward rule."""
    farm = Asset(FARM_TOKEN_ID)
    prices = {(farm, _ts(1)): 2, (farm, _ts(3)): 5}
    rules = DBAccountingRules(database)
    if action != 'add':
        rule_id = rules.add_accounting_rule(
            event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.REWARD,
            counterparty=counterparty, rule=BaseEventSettings(True, False, False), links={},
        )
    run_cost_basis(database, [
        _event(1, '3', HistoryEventType.RECEIVE, asset=farm),
        _harvest_stake(2, 3),
        _event(3, '5', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
               asset=farm, counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE),
    ], prices, auto_create_profit_events=False)

    def check_income(expected: str) -> None:
        report = query_realized_pnl(database, HistoryEventFilterQuery.make(), group_by=None)
        assert not report['stale']
        assert report['total_realized_pnl'] == expected

    check_income('0' if action == 'add' else '10')
    if action == 'add':
        _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, counterparty)
    elif action == 'edit':
        rules.update_accounting_rule(
            identifier=rule_id, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD, counterparty=counterparty,
            rule=BaseEventSettings(False, False, False), links={},
        )
    else:
        rules.remove_accounting_rule(rule_id)
    run_cost_basis(database, price_map=prices)
    check_income('10' if action == 'add' else '0')


@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_harvest_full_exit_rounding(database: DBHandler, method: CostBasisMethod) -> None:
    """A rounded full exit moves all the basis even when the transfer is one wei short."""
    farm = Asset(FARM_TOKEN_ID)
    _, _, payout, sale = run_cost_basis(database, [
        _event(1, '3', HistoryEventType.RECEIVE, asset=farm),
        _harvest_stake(2, 3),
        _event(3, (amount := '2.999999999999999999'), HistoryEventType.STAKING,
               HistoryEventSubType.REMOVE_ASSET, asset=farm, counterparty=CPT_HARVEST_FINANCE,
               address=HARVEST_AUTO_STAKE),
        _event(4, amount, HistoryEventType.SPEND, asset=farm),
    ], {(farm, _ts(1)): 2, (farm, _ts(4)): 4}, method=method)
    assert _spend_row(database, str(payout))[2:] == (FVal(6), ZERO)
    assert _spend_row(database, str(sale))[2].is_close(FVal(6), max_diff='1e-70')

    assert process_historical_balances(database, database.msg_aggregator)
    trace = trace_bucket(
        database, Bucket(LOCATION_ETHEREUM, TEST_ADDR1, CPT_HARVEST_FINANCE, FARM_TOKEN_ID),
    )
    assert trace['rows'][-1]['balance_after'] == '0'
    assert trace['summary']['stored_balance_mismatches'] == 0


def test_harvest_missing_reward_price(database: DBHandler) -> None:
    """Missing FARM prices affect only the earned units, including on incremental recalculation."""
    farm = Asset(FARM_TOKEN_ID)
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    prices = {(farm, _ts(1)): 2, (farm, _ts(4)): 7}
    _, _, payout, sale = run_cost_basis(database, [
        _event(1, '6', HistoryEventType.RECEIVE, asset=farm),
        _harvest_stake(2, 6),
        _event(3, '8', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
               asset=farm, counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE),
        _event(4, '8', HistoryEventType.SPEND, asset=farm),
    ], prices, auto_create_profit_events=False)
    manager = DataIssuesManager(database)
    filters = DataIssueFilters(kind=IssueKind.MISSING_PRICE, state=IssueState.OPEN)
    assert [(issue.event_identifier, issue.payload['amount']) for issue in manager.list_issues(
        filters,
    )] == [(payout, '2')]
    assert _spend_row(database, str(sale))[2] == FVal(12)

    with database.user_write() as cursor:
        mark_stale_from_ts(write_cursor=cursor, from_ts=_ts_ms(3))
    prices[farm, _ts(3)] = 5
    run_cost_basis(database, price_map=prices)
    assert manager.list_issues(filters) == []
    assert _spend_row(database, str(sale))[2] == FVal(22)


@pytest.mark.parametrize('auto_create', [False, True])
@pytest.mark.parametrize('case', ['missing', 'other_account', 'already_exited', 'rounding'])
def test_harvest_exit_without_stake(
        database: DBHandler,
        auto_create: bool,
        case: str,
) -> None:
    """The contract burns every share on exit. A later exit needs another deposit."""
    farm = Asset(FARM_TOKEN_ID)
    events: list[EvmEvent] = []
    if case != 'missing':
        events.extend((
            _event(1, '3', HistoryEventType.RECEIVE, asset=farm),
            _harvest_stake(2, 3),
        ))
        if case in ('already_exited', 'rounding'):
            events.append(_event(
                3, '2.999999999999999999' if case == 'rounding' else '3',
                HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
                asset=farm, counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE,
            ))

    events.append(_event(
        4, '4', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
        asset=farm, counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE,
        location_label=TEST_ADDR2 if case == 'other_account' else TEST_ADDR1,
    ))
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=auto_create))
        DBHistoryEvents(database).add_history_events(cursor, events)

    assert process_historical_balances(database, database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT type, subtype, amount FROM history_events ORDER BY timestamp DESC LIMIT 1',
        ).fetchone() == ('staking', 'remove asset', '4')
        assert cursor.execute(
            'SELECT COUNT(*) FROM data_issues WHERE kind=?', (IssueKind.NEGATIVE_BALANCE.value,),
        ).fetchone() == (1,)


@pytest.mark.parametrize('auto_create', [False, True])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_thegraph_partial_withdrawal(database: DBHandler, auto_create: bool) -> None:
    """Only the final excess is income. Preserve principal basis and isolate other accounts."""
    events_db = DBHistoryEvents(database)
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    events = [
        _event(1, '10', HistoryEventType.RECEIVE, asset=A_GRT),
        _event(2, '10', HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET,
               asset=A_GRT, counterparty=CPT_THEGRAPH),
        _event(3, '4', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
               asset=A_GRT, counterparty=CPT_THEGRAPH),
        _event(4, '3', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
               asset=A_GRT, counterparty=CPT_THEGRAPH, location_label=TEST_ADDR2),
        _event(5, '8', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
               asset=A_GRT, counterparty=CPT_THEGRAPH),
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=auto_create))
        ids = [events_db.add_history_event(cursor, event) for event in events]

    def price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal({_ts(1): 2, _ts(5): 5}[timestamp]))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price
        for run in ('initial', 'upgrade', 'partial'):
            if run == 'upgrade':
                with database.user_write() as cursor:
                    database.set_static_cache(
                        cursor, DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION,
                        str(HISTORICAL_BALANCES_CALCULATION_VERSION - 1),
                    )
                    database.set_static_cache(
                        cursor, DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
                        str(COST_BASIS_CALCULATION_VERSION - 1),
                    )
                database.invalidate_outdated_historical_balances()
                database.invalidate_outdated_cost_basis()
                assert _rows(database) == []
            elif run == 'partial':
                with database.user_write() as cursor:
                    mark_stale_from_ts(write_cursor=cursor, from_ts=_ts_ms(5))
            assert process_balances_and_cost_basis(
                database, database.msg_aggregator, from_ts=_ts_ms(5) if run == 'partial' else None,
            )
            with database.conn.read_ctx() as cursor:
                assert database.get_settings(cursor).auto_create_profit_events is auto_create
                assert cursor.execute(
                    'SELECT protocol, metric_value FROM event_metrics WHERE event_identifier=? '
                    'ORDER BY protocol', (ids[-1],),
                ).fetchall() == [(None, '12'), (CPT_THEGRAPH, '0')]
                assert cursor.execute(
                    'SELECT amount FROM history_events WHERE identifier=?', (ids[-1],),
                ).fetchone() == ('6' if auto_create else '8',)
                assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone() == (
                    6 if auto_create else 5,
                )
                assert cursor.execute(
                    'SELECT location_label, realized_pnl FROM event_cost_basis WHERE is_taxable=1',
                ).fetchall() == [(TEST_ADDR1, '10')]
                assert cursor.execute(
                    'SELECT amount FROM history_events WHERE identifier=? AND subtype=?',
                    (ids[3], HistoryEventSubType.REMOVE_ASSET.serialize()),
                ).fetchone() == ('3',)

        with database.user_write() as cursor:
            spend_id = events_db.add_history_event(cursor, _event(
                6, '12', HistoryEventType.SPEND, asset=A_GRT,
            ))
        assert process_balances_and_cost_basis(database, database.msg_aggregator)
        assert _spend_row(database, str(spend_id))[2] == FVal(30)  # 10 * 2 + 2 * 5

        _assert_non_taxable_graph_rewards(database, _ts_ms(5))
        assert _spend_row(database, str(spend_id))[2] == FVal(30)


@pytest.mark.parametrize('auto_create', [False, True])
@pytest.mark.parametrize('incremental', [False, True], ids=['clean', 'incremental'])
@pytest.mark.parametrize(('principal', 'expected_basis'), [
    ('1000', 2050), ('900', 2250), (None, 50),
])
def test_thegraph_migrated_principal(
        database: DBHandler,
        auto_create: bool,
        incremental: bool,
        principal: str | None,
        expected_basis: int,
) -> None:
    """L1 principal and its original basis travel to the L2 delegator, even across accounts."""
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    migration = _event(
        3, '1000', HistoryEventType.INFORMATIONAL, asset=A_GRT, counterparty=CPT_THEGRAPH,
    )
    migration.extra_data = {'delegator_l2': TEST_ADDR2}
    events = [] if principal is None else [
        _event(1, principal, HistoryEventType.RECEIVE, asset=A_GRT),
        _event(2, principal, HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET,
               asset=A_GRT, counterparty=CPT_THEGRAPH),
    ]
    events += [
        migration,
        make_evm_event(_ts(4), HistoryEventType.RECEIVE, '10', asset=A_GRT_ARB,
                       location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2),
        make_evm_event(_ts(5), HistoryEventType.STAKING, '10', HistoryEventSubType.DEPOSIT_ASSET,
                       A_GRT_ARB, LOCATION_ARBITRUM_ONE, TEST_ADDR2, CPT_THEGRAPH),
        make_evm_event(_ts(6), HistoryEventType.STAKING, '1015', HistoryEventSubType.REMOVE_ASSET,
                       A_GRT_ARB, LOCATION_ARBITRUM_ONE, TEST_ADDR2, CPT_THEGRAPH),
        make_evm_event(_ts(7), HistoryEventType.SPEND, '1015', asset=A_GRT_ARB,
                       location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2),
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=auto_create))

    def price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal({_ts(1): 2, _ts(3): 4, _ts(4): 3, _ts(6): 4}[timestamp]))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = price
        process_event_batches(database, events, incremental)
    income = [(_ts_ms(6), '20')]
    if principal == '900':
        income.insert(0, (_ts_ms(3), '400'))
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, realized_pnl FROM event_cost_basis WHERE is_taxable=1 '
            'ORDER BY timestamp',
        ).fetchall() == income
        assert cursor.execute(
            'SELECT kind FROM data_issues WHERE kind IN (?, ?)',
            (IssueKind.NEGATIVE_BALANCE.value, IssueKind.MISSING_COST_BASIS.value),
        ).fetchall() == []
        if principal is None:
            assert cursor.execute(
                'SELECT basis_per_unit FROM event_cost_basis WHERE event_identifier=?',
                (migration.identifier,),
            ).fetchall() == [('0',)]
    assert _spend_row(database, str(events[-1].identifier))[2] == FVal(expected_basis)
    if principal == '900':
        with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
            historian.return_value.query_historical_price = price
            _assert_non_taxable_graph_rewards(database, _ts_ms(3))

    for bucket, expected in (
        (Bucket(LOCATION_ETHEREUM, TEST_ADDR1, CPT_THEGRAPH, A_GRT.identifier),
         [] if principal is None else [principal, '0']),
        (Bucket(LOCATION_ARBITRUM_ONE, TEST_ADDR2, CPT_THEGRAPH, A_GRT_ARB.identifier),
         ['1000', '1010', '0']),
    ):
        trace = trace_bucket(database, bucket)
        assert [row['balance_after'] for row in trace['rows']] == expected
        assert [row['stored_balance'] for row in trace['rows']] == expected


@pytest.mark.parametrize('auto_create', [False, True])
def test_thegraph_exhausted_delegation(database: DBHandler, auto_create: bool) -> None:
    """A later reward can be all profit only after a known delegation was returned."""
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    events = [
        _event(1, '100', HistoryEventType.RECEIVE, asset=A_GRT),
        _event(2, '100', HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET,
               asset=A_GRT, counterparty=CPT_THEGRAPH),
        *(_event(at, amount, HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
                 asset=A_GRT, counterparty=CPT_THEGRAPH)
          for at, amount in ((3, '60'), (4, '45'), (5, '5'))),
        _event(2, '0', HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET,
               asset=A_GRT, counterparty=CPT_THEGRAPH, location_label=TEST_ADDR2),
        *(_event(at, '5', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
                 asset=A_GRT, counterparty=CPT_THEGRAPH, location_label=TEST_ADDR2)
          for at in (6, 7)),
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=auto_create))
        DBHistoryEvents(database).add_history_events(cursor, events)

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.return_value = Price(FVal(2))
        for from_ts in (None, _ts_ms(5)):
            if from_ts is not None:
                with database.user_write() as cursor:
                    mark_stale_from_ts(write_cursor=cursor, from_ts=from_ts)
            assert process_balances_and_cost_basis(
                database, database.msg_aggregator, from_ts=from_ts,
            )
            with database.conn.read_ctx() as cursor:
                assert cursor.execute(
                    'SELECT location_label, realized_pnl FROM event_cost_basis WHERE is_taxable=1',
                ).fetchall() == [(TEST_ADDR1, '10')] * 2
                assert cursor.execute(
                    'SELECT DISTINCT location_label, kind FROM data_issues WHERE kind IN (?, ?) '
                    'ORDER BY kind',
                    (IssueKind.NEGATIVE_BALANCE.value, IssueKind.MISSING_COST_BASIS.value),
                ).fetchall() == [
                    (TEST_ADDR2, IssueKind.MISSING_COST_BASIS.value),
                    (TEST_ADDR2, IssueKind.NEGATIVE_BALANCE.value),
                ]


def test_thegraph_reward_trace(database: DBHandler) -> None:
    events = [
        _event(1, '100', HistoryEventType.RECEIVE, asset=A_GRT),
        *(_event(at, amount, HistoryEventType.STAKING, subtype, asset=A_GRT,
                 counterparty=CPT_THEGRAPH) for at, amount, subtype in (
            (2, '100', HistoryEventSubType.DEPOSIT_ASSET),
            (3, '105', HistoryEventSubType.REMOVE_ASSET),
            (4, '50', HistoryEventSubType.DEPOSIT_ASSET),
            (5, '20', HistoryEventSubType.REMOVE_ASSET),
        )),
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=False))
        DBHistoryEvents(database).add_history_events(cursor, events)
    assert process_historical_balances(database, database.msg_aggregator)
    trace = trace_bucket(
        database, Bucket(LOCATION_ETHEREUM, TEST_ADDR1, CPT_THEGRAPH, A_GRT.identifier),
    )
    assert [
        (row['signed_amount'], row['balance_after'], row['status']) for row in trace['rows']
    ] == [
        ('100', '100', 'applied'), ('-100', '0', 'applied'),
        ('50', '50', 'applied'), ('-20', '30', 'applied'),
    ]
    assert trace['summary']['stored_balance_mismatches'] == 0


@pytest.mark.parametrize('corrupt_all', [False, True], ids=['step-back', 'full-replay'])
def test_inconsistent_acb_checkpoint_replays_from_valid_state(
        database: DBHandler,
        corrupt_all: bool,
) -> None:
    """Rejecting a pre-fix ACB checkpoint (surviving lot with acb=['0', '0']) steps back to a
    valid checkpoint or replays from scratch so the surviving lot keeps its pooled rate."""
    prices = {
        _ts(1): Price(FVal(2)),
        _ts(2): Price(FVal(5)),
        _ts(3): Price(FVal(2)),
        _ts(4): Price(FVal(10)),
    }

    def query_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return prices[timestamp]

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        historian.return_value.query_historical_price = query_price
        _, tiny_id, _ = _process(
            database=database,
            method=CostBasisMethod.ACB,
            wallet_based_cost_tracking=True,
            events=[
                _event(at=1, amount='1', event_type=HistoryEventType.RECEIVE),
                _event(at=2, amount='1e-80', event_type=HistoryEventType.RECEIVE),
                _event(at=3, amount='1', event_type=HistoryEventType.TRANSFER, address=TEST_ADDR2),
            ],
        )

        # Rewrite the post-transfer terminal checkpoint to match the pre-fix bug:
        # source bucket still holds the 1e-80 lot, but serialized acb totals are ['0', '0'].
        with database.user_write() as write_cursor:
            row = write_cursor.execute(
                'SELECT timestamp, state FROM cost_basis_checkpoints '
                'ORDER BY timestamp DESC LIMIT 1',
            ).fetchone()
            assert row is not None
            terminal_ts, raw_state = row
            state = json.loads(raw_state)
            mutated = False
            for bucket_key, bucket_state in state['buckets']:
                if bucket_key == [LOCATION_ETHEREUM, TEST_ADDR1, None, A_ETH.identifier]:
                    assert len(bucket_state['lots']) == 1
                    bucket_state['acb'] = ['0', '0']
                    mutated = True
            assert mutated is True
            write_cursor.execute(
                'UPDATE cost_basis_checkpoints SET state = ? WHERE timestamp = ?',
                (json.dumps(state, separators=(',', ':')), terminal_ts),
            )
            if corrupt_all:
                write_cursor.execute(
                    'DELETE FROM cost_basis_checkpoints WHERE timestamp < ?',
                    (terminal_ts,),
                )
            spend_id = str(DBHistoryEvents(database).add_history_event(
                write_cursor=write_cursor,
                event=_event(at=4, amount='1e-80', event_type=HistoryEventType.SPEND),
            ))

        applied = _process_counting_applied(database)
        if corrupt_all:
            assert applied == [_ts_ms(1), _ts_ms(2), _ts_ms(3), _ts_ms(4)]
        else:
            assert applied == [_ts_ms(3), _ts_ms(4)]

    # Surviving 1e-80 lot must be fully covered at the pooled rate of 2 (basis 2e-80, not 5e-80).
    assert _spend_row(database, spend_id) == (
        [(tiny_id, FVal('1e-80'))],
        FVal('8e-80'),
        FVal('2e-80'),
        ZERO,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM data_issues WHERE kind = ?',
            (IssueKind.MISSING_COST_BASIS.value,),
        ).fetchone()[0] == 0
        # Every stored checkpoint must now restore cleanly.
        settings = database.get_settings(cursor)
        for (raw_checkpoint,) in cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp',
        ):
            parsed = json.loads(raw_checkpoint)
            lots: BucketLots[tuple[Any, ...]] = BucketLots(settings)
            lots.restore_state(
                parsed['next_order'],
                [(tuple(k), v) for k, v in parsed['buckets']],
            )
