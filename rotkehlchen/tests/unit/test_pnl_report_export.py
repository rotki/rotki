import csv
import io
import json
import zipfile
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.export import (
    StaleCostBasisError,
    _CostBasisEventRow,
    _resolve_spend_pnl_flags,
    export_pnl_report,
)
from rotkehlchen.accounting.cost_basis.report import PnlExportFile, query_pnl_report_summary
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants.assets import A_BTC, A_ETH, A_EUR, A_USD
from rotkehlchen.db.accounting_rules import DBAccountingRules, RuleInformation
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType, HistoryEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_KRAKEN
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    AddressbookEntry,
    CostBasisMethod,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash

pytestmark = pytest.mark.accounting_update

DAY: Final = 86_400
JAN_01_2024: Final = Timestamp(1_704_067_200)  # 2024-01-01T00:00:00Z
DEC_31_2024: Final = Timestamp(1_735_689_599)  # 2024-12-31T23:59:59Z
JAN_10_2024: Final = Timestamp(JAN_01_2024 + 9 * DAY)
FEB_15_2024: Final = Timestamp(JAN_01_2024 + 45 * DAY)
MAR_20_2024: Final = Timestamp(JAN_01_2024 + 79 * DAY)
JUN_01_2024: Final = Timestamp(JAN_01_2024 + 152 * DAY)


def _evm_event(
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


def _add_rule(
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


def _run_cost_basis(
        database: DBHandler,
        events: list[HistoryBaseEntry],
        price_map: dict[tuple[Asset, Timestamp], int | str | None],
        method: CostBasisMethod = CostBasisMethod.FIFO,
        **settings: Any,
) -> list[int]:
    settings.setdefault('main_currency', A_USD)
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor,
            ModifiableDBSettings(cost_basis_method=method, **settings),
        )
        ids = []
        for event in events:
            eid = DBHistoryEvents(database).add_history_event(
                write_cursor=write_cursor,
                event=event,
            )
            assert eid is not None
            ids.append(eid)

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        val = price_map.get((from_asset, timestamp))
        if val is None:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        return Price(FVal(val))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    return ids


def _parse_csv(content: str, delimiter: str = ',') -> tuple[list[str], list[dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(content), delimiter=delimiter)
    assert reader.fieldnames is not None
    return list(reader.fieldnames), list(reader)


def _assert_no_formulas(rows: list[dict[str, str]]) -> None:
    for row in rows:
        for col, val in row.items():
            assert not val.startswith('='), f'Found spreadsheet formula in column {col}: {val!r}'


def test_export_all_five_csvs_columns_values_and_enrichment(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Verify exact headers, enriched metadata, explorer URLs, formula-free numbers, and
    row-count parity across all 5 exported CSV files."""
    _add_rule(database, HistoryEventType.SPEND)
    _add_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    _add_rule(
        database,
        HistoryEventType.STAKING,
        HistoryEventSubType.REWARD,
        taxable=True,
        count_cost_basis_pnl=False,
    )
    _add_rule(
        database,
        HistoryEventType.RECEIVE,
        HistoryEventSubType.AIRDROP,
        taxable=True,
        count_cost_basis_pnl=False,
    )

    with database.user_write() as write_cursor:
        DBAddressbook(database).add_or_update_addressbook_entries(
            write_cursor=write_cursor,
            entries=[AddressbookEntry(
                address=TEST_ADDR1,
                name='Ledger',
                blockchain=SupportedBlockchain.ETHEREUM,
            )],
        )

    tx_buy = make_evm_tx_hash()
    tx_sell = make_evm_tx_hash()
    tx_fee = make_evm_tx_hash()
    tx_stake = make_evm_tx_hash()
    tx_airdrop = make_evm_tx_hash()

    buy_ev = _evm_event(
        timestamp=JAN_10_2024,
        event_type=HistoryEventType.RECEIVE,
        amount='2',
        tx_ref=tx_buy,
        notes='Initial purchase',
    )
    sell_ev = _evm_event(
        timestamp=FEB_15_2024,
        event_type=HistoryEventType.SPEND,
        amount='1.5',
        counterparty='uniswap-v3',
        tx_ref=tx_sell,
        notes='Swap on Uniswap',
    )
    fee_ev = _evm_event(
        timestamp=MAR_20_2024,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        amount='0.1',
        tx_ref=tx_fee,
        notes='Gas fee',
    )
    stake_ev = _evm_event(
        timestamp=Timestamp(MAR_20_2024 + 60),
        event_type=HistoryEventType.STAKING,
        event_subtype=HistoryEventSubType.REWARD,
        amount='0.25',
        tx_ref=tx_stake,
        notes='Validator reward',
    )
    unpriced_airdrop_ev = _evm_event(
        timestamp=JUN_01_2024,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.AIRDROP,
        asset=A_BTC,
        amount='0.01',
        tx_ref=tx_airdrop,
        notes='Unpriced airdrop',
    )

    buy_id, sell_id, fee_id, stake_id, airdrop_id = _run_cost_basis(
        database=database,
        events=[buy_ev, sell_ev, fee_ev, stake_ev, unpriced_airdrop_ev],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2500',
            (A_ETH, MAR_20_2024): '3000',
            (A_ETH, Timestamp(MAR_20_2024 + 60)): '3200',
            (A_BTC, JUN_01_2024): None,
        },
        frontend_settings=json.dumps({
            'explorers': {
                SupportedBlockchain.ETHEREUM.serialize(): {
                    'transaction': 'https://custom.etherscan.example/tx/',
                },
            },
        }),
    )

    filter_query = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    result = export_pnl_report(
        database=database,
        filter_query=filter_query,
        files=set(PnlExportFile),
        directory_path=tmp_path,
    )
    assert result.download_path is None
    assert [p.name for p in result.paths] == [
        'pnl_events.csv',
        'lot_disposals.csv',
        'summary.csv',
        'rules_and_settings.csv',
        'acquisitions_and_transfers.csv',
    ]

    # 1. pnl_events.csv
    pnl_headers, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    assert pnl_headers == [
        'event_id', 'group_id', 'timestamp_utc', 'date', 'category', 'event_type',
        'event_subtype', 'counterparty', 'location', 'location_path', 'account_label',
        'protocol', 'asset_symbol', 'asset_id', 'direction', 'amount', 'unit_price_usd',
        'proceeds_usd', 'cost_basis_usd', 'taxable_pnl_usd', 'taxfree_pnl_usd',
        'total_pnl_usd', 'tax_status', 'lots_count', 'basis_source', 'rule_applied',
        'tx_hash', 'explorer_url', 'notes',
    ]
    _assert_no_formulas(pnl_rows)
    assert len(pnl_rows) == 4
    assert len(pnl_rows) == summary['export_counts']['pnl_events']

    by_id = {row['event_id']: row for row in pnl_rows}
    sell_row = by_id[str(sell_id)]
    assert sell_row['category'] == 'disposal'
    assert sell_row['timestamp_utc'] == '2024-02-15T00:00:00Z'
    assert sell_row['date'] == '2024-02-15'
    assert sell_row['location'] == 'ethereum'
    assert sell_row['location_path'] == 'Blockchains > EVM Chains > Ethereum Mainnet'
    assert sell_row['account_label'] == f'{TEST_ADDR1} [Ledger]'
    assert sell_row['asset_symbol'] == 'ETH'
    assert sell_row['amount'] == '1.5'
    assert sell_row['unit_price_usd'] == '2500'
    assert sell_row['proceeds_usd'] == '3750'
    assert sell_row['cost_basis_usd'] == '1500'
    assert sell_row['taxable_pnl_usd'] == '2250'
    assert sell_row['taxfree_pnl_usd'] == '0'
    assert sell_row['total_pnl_usd'] == '2250'
    assert sell_row['tax_status'] == 'taxable'
    assert sell_row['lots_count'] == '1'
    assert sell_row['basis_source'] == ''
    assert sell_row['tx_hash'] == str(tx_sell)
    assert sell_row['explorer_url'] == f'https://custom.etherscan.example/tx/{tx_sell}'
    assert sell_row['notes'] == 'Swap on Uniswap'  # clean, no URL prepended

    fee_row = by_id[str(fee_id)]
    assert fee_row['category'] == 'fee'
    assert fee_row['proceeds_usd'] == '300'
    assert fee_row['cost_basis_usd'] == '100'
    assert fee_row['taxable_pnl_usd'] == '-100'
    assert fee_row['total_pnl_usd'] == '-100'

    stake_row = by_id[str(stake_id)]
    assert stake_row['category'] == 'staking_reward'
    assert stake_row['direction'] == 'receive'
    assert stake_row['unit_price_usd'] == '3200'
    assert stake_row['proceeds_usd'] == '800'
    assert stake_row['cost_basis_usd'] == '0'
    assert stake_row['taxable_pnl_usd'] == '800'
    assert stake_row['basis_source'] == 'price_oracle'
    assert stake_row['lots_count'] == '0'

    airdrop_row = by_id[str(airdrop_id)]
    assert airdrop_row['category'] == 'income'
    assert airdrop_row['tax_status'] == 'unpriced'
    assert airdrop_row['unit_price_usd'] == ''
    assert airdrop_row['proceeds_usd'] == ''
    assert airdrop_row['taxable_pnl_usd'] == ''
    assert airdrop_row['taxfree_pnl_usd'] == ''
    assert airdrop_row['total_pnl_usd'] == ''

    # 2. lot_disposals.csv
    lot_headers, lot_rows = _parse_csv(
        (tmp_path / 'lot_disposals.csv').read_text(encoding='utf-8'),
    )
    assert lot_headers == [
        'disposal_event_id', 'group_id', 'disposal_timestamp_utc', 'disposal_date',
        'location', 'account_label', 'protocol', 'asset_symbol', 'asset_id',
        'amount_disposed', 'acquired_event_id', 'acquired_timestamp_utc', 'acquired_date',
        'acquired_location', 'acquired_account_label', 'holding_days', 'term',
        'basis_per_unit_usd', 'cost_basis_usd', 'proceeds_usd', 'realized_pnl_usd',
        'taxable', 'method',
    ]
    _assert_no_formulas(lot_rows)
    assert len(lot_rows) == 2
    assert len(lot_rows) == summary['export_counts']['lot_disposals']

    lot_by_disp = {row['disposal_event_id']: row for row in lot_rows}
    sell_lot = lot_by_disp[str(sell_id)]
    assert sell_lot['acquired_event_id'] == str(buy_id)
    assert sell_lot['acquired_date'] == '2024-01-10'
    assert sell_lot['acquired_location'] == 'ethereum'
    assert sell_lot['acquired_account_label'] == f'{TEST_ADDR1} [Ledger]'
    assert sell_lot['holding_days'] == '36'
    assert sell_lot['term'] == 'taxable'
    assert sell_lot['basis_per_unit_usd'] == '1000'
    assert sell_lot['cost_basis_usd'] == '1500'
    assert sell_lot['proceeds_usd'] == '3750'
    assert sell_lot['realized_pnl_usd'] == '2250'
    assert sell_lot['taxable'] == 'true'
    assert sell_lot['method'] == 'fifo'

    # Fee spend lot reconciles exactly with fee row total_pnl (-100)
    fee_lot = lot_by_disp[str(fee_id)]
    assert fee_lot['realized_pnl_usd'] == '-100'
    assert fee_lot['cost_basis_usd'] == '100'
    assert fee_lot['proceeds_usd'] == '300'

    # 3. summary.csv
    sum_headers, sum_rows = _parse_csv((tmp_path / 'summary.csv').read_text(encoding='utf-8'))
    assert sum_headers == [
        'section', 'key', 'events', 'unpriced_events', 'proceeds_usd',
        'cost_basis_usd', 'taxable_pnl_usd', 'taxfree_pnl_usd', 'total_pnl_usd',
    ]
    _assert_no_formulas(sum_rows)
    assert len(sum_rows) == summary['export_counts']['summary']
    grand = [row for row in sum_rows if row['section'] == 'grand_total']
    assert len(grand) == 1
    assert grand[0]['key'] == 'total'
    assert grand[0]['total_pnl_usd'] == summary['totals']['total_pnl']
    assert grand[0]['taxable_pnl_usd'] == summary['totals']['taxable_pnl']
    assert grand[0]['proceeds_usd'] == summary['totals']['proceeds']
    assert grand[0]['cost_basis_usd'] == summary['totals']['basis_removed']

    # 4. rules_and_settings.csv
    rs_headers, rs_rows = _parse_csv(
        (tmp_path / 'rules_and_settings.csv').read_text(encoding='utf-8'),
    )
    assert rs_headers == [
        'section', 'key', 'value', 'scope', 'matched_events', 'pnl_impact_usd', 'notes',
    ]
    _assert_no_formulas(rs_rows)
    meta_keys = {row['key'] for row in rs_rows if row['section'] == 'metadata'}
    assert meta_keys == {
        'period_start_utc', 'period_end_utc', 'exported_at_utc',
        'rotki_version', 'profit_currency',
    }
    setting_keys = {row['key'] for row in rs_rows if row['section'] == 'setting'}
    assert setting_keys == set(COST_BASIS_SETTINGS)
    health_keys = {row['key'] for row in rs_rows if row['section'] == 'data_health'}
    assert health_keys == {'stale', 'unpriced_events', 'open_data_issues', 'unruled_events'}
    rule_rows = [row for row in rs_rows if row['section'] == 'rule']
    assert len(rule_rows) == len(summary['applied_rules'])
    assert len(rs_rows) == summary['export_counts']['rules_and_settings']
    assert all(row['scope'] in {'type', 'protocol', 'event_override'} for row in rule_rows)

    # 5. acquisitions_and_transfers.csv
    acq_headers, acq_rows = _parse_csv(
        (tmp_path / 'acquisitions_and_transfers.csv').read_text(encoding='utf-8'),
    )
    assert acq_headers == [
        'event_id', 'group_id', 'timestamp_utc', 'date', 'event_type', 'event_subtype',
        'counterparty', 'location', 'location_path', 'account_label', 'protocol',
        'asset_symbol', 'asset_id', 'direction', 'amount', 'basis_per_unit_usd',
        'total_basis_usd', 'basis_source', 'lot_ids', 'tx_hash', 'explorer_url', 'notes',
    ]
    _assert_no_formulas(acq_rows)
    assert len(acq_rows) == 1
    assert len(acq_rows) == summary['export_counts']['acquisitions_and_transfers']
    assert acq_rows[0]['event_id'] == str(buy_id)
    assert acq_rows[0]['basis_per_unit_usd'] == '1000'
    assert acq_rows[0]['total_basis_usd'] == '2000'
    assert acq_rows[0]['basis_source'] == 'price_oracle'
    assert acq_rows[0]['lot_ids'] == str(buy_id)


@pytest.mark.parametrize(('method', 'expected_lot_order', 'expected_cost_basis', 'expected_pnl'), [
    (CostBasisMethod.FIFO, [0, 1], ['1000', '1500'], ['3000', '500']),
    (CostBasisMethod.LIFO, [2, 1], ['2000', '1500'], ['2000', '500']),
    (CostBasisMethod.HIFO, [1, 2], ['3000', '1000'], ['1000', '1000']),
])
def test_multi_lot_split_fifo_lifo_hifo_reconciles(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
        expected_lot_order: list[int],
        expected_cost_basis: list[str],
        expected_pnl: list[str],
) -> None:
    """Multi-lot disposal under FIFO, LIFO, and HIFO emits exact lot rows reconciling with pnl_events."""  # noqa: E501
    _add_rule(database, HistoryEventType.SPEND)
    t1 = JAN_10_2024
    t2 = Timestamp(JAN_10_2024 + 10 * DAY)
    t3 = Timestamp(JAN_10_2024 + 20 * DAY)
    t_sell = Timestamp(JAN_10_2024 + 30 * DAY)

    ids = _run_cost_basis(
        database=database,
        events=[
            _evm_event(t1, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(t2, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(t3, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(t_sell, HistoryEventType.SPEND, amount='1.5'),
        ],
        price_map={
            (A_ETH, t1): '1000',
            (A_ETH, t2): '3000',
            (A_ETH, t3): '2000',
            (A_ETH, t_sell): '4000',
        },
        method=method,
    )

    export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
        directory_path=tmp_path,
    )
    _, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    _, lot_rows = _parse_csv((tmp_path / 'lot_disposals.csv').read_text(encoding='utf-8'))

    assert len(pnl_rows) == 1
    assert len(lot_rows) == 2
    assert [row['acquired_event_id'] for row in lot_rows] == [
        str(ids[idx]) for idx in expected_lot_order
    ]
    assert [row['cost_basis_usd'] for row in lot_rows] == expected_cost_basis
    assert [row['realized_pnl_usd'] for row in lot_rows] == expected_pnl
    assert all(row['method'] == method.serialize() for row in lot_rows)

    # Exact reconciliation with pnl_events.csv
    assert sum(FVal(r['amount_disposed']) for r in lot_rows) == FVal(pnl_rows[0]['amount'])
    assert sum(FVal(r['proceeds_usd']) for r in lot_rows) == FVal(pnl_rows[0]['proceeds_usd'])
    assert sum(FVal(r['cost_basis_usd']) for r in lot_rows) == FVal(pnl_rows[0]['cost_basis_usd'])
    assert sum(FVal(r['realized_pnl_usd']) for r in lot_rows) == FVal(pnl_rows[0]['total_pnl_usd'])


def test_missing_lot_remainder_reconciles_with_pnl_events(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """When spend exceeds available lots, emit explicit missing_lot row so sums match 100%."""
    _add_rule(database, HistoryEventType.SPEND)
    t_buy = JAN_10_2024
    t_sell = FEB_15_2024
    t_naked_sell = MAR_20_2024

    buy_id, sell_id, naked_id = _run_cost_basis(
        database=database,
        events=[
            _evm_event(t_buy, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(t_sell, HistoryEventType.SPEND, amount='2.5'),
            _evm_event(t_naked_sell, HistoryEventType.SPEND, amount='0.5'),
        ],
        price_map={
            (A_ETH, t_buy): '1000',
            (A_ETH, t_sell): '2000',
            (A_ETH, t_naked_sell): '3000',
        },
    )

    export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
        directory_path=tmp_path,
    )
    _, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    _, lot_rows = _parse_csv((tmp_path / 'lot_disposals.csv').read_text(encoding='utf-8'))

    sell_lots = [r for r in lot_rows if r['disposal_event_id'] == str(sell_id)]
    assert len(sell_lots) == 2
    assert sell_lots[0]['acquired_event_id'] == str(buy_id)
    assert sell_lots[0]['amount_disposed'] == '1'
    assert sell_lots[0]['term'] == 'taxable'
    assert sell_lots[0]['cost_basis_usd'] == '1000'
    assert sell_lots[0]['proceeds_usd'] == '2000'
    assert sell_lots[0]['realized_pnl_usd'] == '1000'

    missing = sell_lots[1]
    assert missing['acquired_event_id'] == 'missing_lot'
    assert missing['acquired_timestamp_utc'] == ''
    assert missing['acquired_date'] == ''
    assert missing['acquired_location'] == ''
    assert missing['acquired_account_label'] == ''
    assert missing['holding_days'] == ''
    assert missing['term'] == 'missing_basis'
    assert missing['basis_per_unit_usd'] == '0'
    assert missing['cost_basis_usd'] == '0'
    assert missing['amount_disposed'] == '1.5'
    assert missing['proceeds_usd'] == '3000'
    assert missing['realized_pnl_usd'] == '3000'
    assert missing['taxable'] == 'true'

    naked_lots = [r for r in lot_rows if r['disposal_event_id'] == str(naked_id)]
    assert len(naked_lots) == 1
    assert naked_lots[0]['acquired_event_id'] == 'missing_lot'
    assert naked_lots[0]['proceeds_usd'] == '1500'
    assert naked_lots[0]['realized_pnl_usd'] == '1500'

    # Full file reconciliation
    assert sum(FVal(r['proceeds_usd']) for r in lot_rows) == sum(
        FVal(r['proceeds_usd']) for r in pnl_rows
    )
    assert sum(FVal(r['cost_basis_usd']) for r in lot_rows) == sum(
        FVal(r['cost_basis_usd']) for r in pnl_rows
    )
    assert sum(FVal(r['realized_pnl_usd']) for r in lot_rows) == sum(
        FVal(r['total_pnl_usd']) for r in pnl_rows
    )


def test_acb_method_and_taxfree_split(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """ACB uses average basis per unit, leaves holding_days empty, and preserves tax-free split."""
    _add_rule(database, HistoryEventType.SPEND)
    t_old = Timestamp(JAN_01_2024 - 400 * DAY)  # > 365 days before disposal
    t_recent = Timestamp(JAN_01_2024 - 30 * DAY)
    t_sell = JAN_10_2024

    _run_cost_basis(
        database=database,
        events=[
            _evm_event(t_old, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(t_recent, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(t_sell, HistoryEventType.SPEND, amount='1.5'),
        ],
        price_map={
            (A_ETH, t_old): '1000',
            (A_ETH, t_recent): '3000',
            (A_ETH, t_sell): '4000',
        },
        method=CostBasisMethod.ACB,
        taxfree_after_period=365 * DAY,
    )

    export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024),
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
        directory_path=tmp_path,
    )
    _, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    _, lot_rows = _parse_csv((tmp_path / 'lot_disposals.csv').read_text(encoding='utf-8'))

    assert len(pnl_rows) == 1
    assert pnl_rows[0]['tax_status'] == 'mixed'
    assert pnl_rows[0]['taxfree_pnl_usd'] == '2000'
    assert pnl_rows[0]['taxable_pnl_usd'] == '1000'
    assert pnl_rows[0]['total_pnl_usd'] == '3000'

    assert len(lot_rows) == 2
    assert all(r['method'] == 'acb' for r in lot_rows)
    assert all(r['holding_days'] == '' for r in lot_rows)
    assert all(r['basis_per_unit_usd'] == '2000' for r in lot_rows)
    assert lot_rows[0]['term'] == 'tax_free'
    assert lot_rows[0]['taxable'] == 'false'
    assert lot_rows[0]['realized_pnl_usd'] == '2000'
    assert lot_rows[1]['term'] == 'taxable'
    assert lot_rows[1]['taxable'] == 'true'
    assert lot_rows[1]['realized_pnl_usd'] == '1000'


def test_internal_transfer_excluded_from_lot_disposals_and_preserves_origin(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Internal wallet-to-wallet transfers belong in acquisitions_and_transfers.csv, not
    lot_disposals.csv, and subsequent disposal retains original acquired_location."""
    _add_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(address=TEST_ADDR1, chain=SupportedBlockchain.ETHEREUM),
                BlockchainAccountData(address=TEST_ADDR2, chain=SupportedBlockchain.ETHEREUM),
            ],
        )

    t_buy = JAN_10_2024
    t_transfer = FEB_15_2024
    t_sell = MAR_20_2024

    buy_ev = _evm_event(t_buy, HistoryEventType.RECEIVE, amount='1', location_label=TEST_ADDR1)
    transfer_ev = _evm_event(
        t_transfer,
        HistoryEventType.TRANSFER,
        amount='1',
        location_label=TEST_ADDR1,
        address=TEST_ADDR2,
    )
    sell_ev = _evm_event(t_sell, HistoryEventType.SPEND, amount='1', location_label=TEST_ADDR2)

    buy_id, transfer_id, sell_id = _run_cost_basis(
        database=database,
        events=[buy_ev, transfer_ev, sell_ev],
        price_map={
            (A_ETH, t_buy): '1000',
            (A_ETH, t_transfer): '2000',
            (A_ETH, t_sell): '3000',
        },
    )

    export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files={
            PnlExportFile.PNL_EVENTS,
            PnlExportFile.LOT_DISPOSALS,
            PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
        },
        directory_path=tmp_path,
    )
    _, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    _, lot_rows = _parse_csv((tmp_path / 'lot_disposals.csv').read_text(encoding='utf-8'))
    _, acq_rows = _parse_csv(
        (tmp_path / 'acquisitions_and_transfers.csv').read_text(encoding='utf-8'),
    )

    assert [r['event_id'] for r in pnl_rows] == [str(sell_id)]
    assert len(lot_rows) == 1
    assert lot_rows[0]['disposal_event_id'] == str(sell_id)
    assert lot_rows[0]['acquired_event_id'] == str(buy_id)
    assert lot_rows[0]['acquired_account_label'] == TEST_ADDR1
    assert lot_rows[0]['account_label'] == TEST_ADDR2

    # Transfer appears (spend + receive) along with initial acquisition
    acq_event_dirs = [(r['event_id'], r['direction']) for r in acq_rows]
    assert (str(buy_id), 'receive') in acq_event_dirs
    assert (str(transfer_id), 'spend') in acq_event_dirs
    assert (str(transfer_id), 'receive') in acq_event_dirs


def test_custom_delimiter_rfc4180_quoting_and_currency_suffix(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Honor csv_export_delimiter, RFC 4180 quoting, and lowercase profit currency suffix."""
    _add_rule(database, HistoryEventType.SPEND)
    tricky_note = 'Sold "ETH"; split, across\n2 lines'
    _run_cost_basis(
        database=database,
        events=[
            _evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1', notes=tricky_note),
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '1800',
        },
        csv_export_delimiter=';',
        main_currency=A_EUR,
    )

    export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY},
        directory_path=tmp_path,
    )
    raw = (tmp_path / 'pnl_events.csv').read_text(encoding='utf-8')
    headers, rows = _parse_csv(raw, delimiter=';')
    assert 'proceeds_eur' in headers
    assert 'total_pnl_eur' in headers
    assert rows[0]['notes'] == tricky_note


def test_single_file_vs_zip_packaging_and_filenames(database: DBHandler) -> None:
    """Web mode returns single .csv for 1 file and rotki_pnl_<period>_<ccy>_<method>.zip for >1."""
    _add_rule(database, HistoryEventType.SPEND)
    _run_cost_basis(
        database=database,
        events=[
            _evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
        },
    )

    # Single file
    single = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024),
        files={PnlExportFile.PNL_EVENTS},
        directory_path=None,
    )
    assert single.download_path is not None
    assert single.download_path.exists()
    assert single.download_name == 'pnl_events.csv'
    assert single.mimetype == 'text/csv'
    single.download_path.unlink()
    single.download_path.parent.rmdir()

    # Multiple files (full year period slug)
    bundle = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024),
        files=None,  # default 4 core files
        directory_path=None,
    )
    assert bundle.download_path is not None
    assert bundle.download_path.exists()
    assert bundle.download_name == 'rotki_pnl_2024_usd_fifo.zip'
    assert bundle.mimetype == 'application/zip'
    with zipfile.ZipFile(bundle.download_path, 'r') as zf:
        assert zf.namelist() == [
            'pnl_events.csv',
            'lot_disposals.csv',
            'summary.csv',
            'rules_and_settings.csv',
        ]
    bundle.download_path.unlink()
    bundle.download_path.parent.rmdir()


def test_export_errors_on_empty_files_or_stale_cost_basis(database: DBHandler) -> None:
    """Empty file selection raises InputError; stale cost basis raises StaleCostBasisError."""
    with pytest.raises(InputError, match='At least one file'):
        export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
            files=set(),
        )

    # Never processed -> stale
    with pytest.raises(StaleCostBasisError, match='stale'):
        export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
        )

    assert process_cost_basis(database, database.msg_aggregator) is True
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value='0',
        )
    with pytest.raises(StaleCostBasisError, match='stale'):
        export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
        )


def test_fiat_fee_does_not_emit_missing_lot_in_lot_disposals(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Taxable fiat fee appears in pnl_events.csv without emitting a phantom missing_lot row."""
    _add_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    fiat_fee = HistoryEvent(
        group_identifier='kraken_usd_fee',
        sequence_index=0,
        timestamp=TimestampMS(JAN_10_2024 * 1000),
        location=LOCATION_KRAKEN,
        location_label='kraken',
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('12.5'),
        notes='Exchange fee',
    )
    _run_cost_basis(
        database=database,
        events=[fiat_fee],
        price_map={},
    )
    filter_query = HistoryEventFilterQuery.make()
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    export_pnl_report(
        database=database,
        filter_query=filter_query,
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
        directory_path=tmp_path,
    )
    _, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    _, lot_rows = _parse_csv((tmp_path / 'lot_disposals.csv').read_text(encoding='utf-8'))

    assert len(pnl_rows) == 1
    assert pnl_rows[0]['category'] == 'fee'
    assert pnl_rows[0]['total_pnl_usd'] == '-12.5'
    assert lot_rows == []
    assert summary['export_counts']['lot_disposals'] == 0


def test_mixed_receive_proceeds_matches_summary_grand_total(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Priced taxable receive with blended basis (e.g. mixed ETH2 exit) uses realized_pnl as
    proceeds so pnl_events.csv agrees with summary.csv grand_total."""
    _run_cost_basis(database=database, events=[], price_map={})
    with database.user_write() as write_cursor:
        ev_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=JAN_10_2024,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.REMOVE_ASSET,
                amount='33',
            ),
        )
        assert ev_id is not None
        # Mixed principal (32 ETH @ 1000) + excess reward (1 ETH @ 2000):
        # blended basis_per_unit = 34000 / 33, taxable reward realized_pnl = 2000.
        write_cursor.execute(
            'INSERT INTO event_cost_basis ('
            'event_identifier, location, location_label, protocol, asset, timestamp, '
            'sequence_index, direction, lot_created_id, basis_per_unit, basis_source, '
            'lots_consumed_json, proceeds, realized_pnl, taxfree_pnl, basis_removed, '
            'post_spend_basis_remaining, is_taxable, method'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                ev_id,
                LOCATION_ETHEREUM,
                TEST_ADDR1,
                None,
                A_ETH.identifier,
                JAN_10_2024 * 1000,
                0,
                'receive',
                str(ev_id),
                str(FVal('34000') / FVal('33')),
                'price_oracle',
                None,
                None,
                '2000',
                '0',
                None,
                None,
                1,
                'fifo',
            ),
        )
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )

    export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY},
        directory_path=tmp_path,
    )
    _, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    _, sum_rows = _parse_csv((tmp_path / 'summary.csv').read_text(encoding='utf-8'))
    grand = next(row for row in sum_rows if row['section'] == 'grand_total')

    assert len(pnl_rows) == 1
    assert pnl_rows[0]['proceeds_usd'] == '2000'
    assert pnl_rows[0]['proceeds_usd'] == grand['proceeds_usd']


def test_resolve_spend_pnl_flags_prefers_rule_over_coincidental_algebra() -> None:
    """When event_basis == 2 * event_proceeds under an expense-only rule, preserve (False, True)."""  # noqa: E501
    row = _CostBasisEventRow(
        event_identifier=1,
        group_identifier='g1',
        timestamp_ms=JAN_10_2024 * 1000,
        entry_type=HistoryBaseEntryType.EVM_EVENT,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        counterparty=None,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset_id=A_ETH.identifier,
        amount=FVal('2'),
        direction='spend',
        lot_created_id=None,
        basis_per_unit=None,
        basis_source=None,
        lots_consumed=[],
        proceeds='100',
        realized_pnl='-100',
        taxfree_pnl='0',
        basis_removed='200',
        is_taxable=1,
        method='fifo',
        tx_ref=None,
        extra_data=None,
        notes=None,
    )
    expense_only_rule = RuleInformation(
        identifier=1,
        is_event_specific=False,
        event_ids=None,
        event_key=(HistoryEventType.SPEND, HistoryEventSubType.FEE, None),
        rule=BaseEventSettings(
            taxable=True,
            count_cost_basis_pnl=False,
            count_entire_amount_spend=True,
        ),
        links={},
    )
    assert _resolve_spend_pnl_flags(row, expense_only_rule) == (False, True)


def test_expense_only_crypto_spend_with_partial_lots_matches_export_counts(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Expense-only crypto spend (count_cost_basis_pnl=False) with partial lots is excluded
    from lot_disposals.csv and matches summary export_counts['lot_disposals']."""
    _add_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.PAYMENT,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )
    _run_cost_basis(
        database=database,
        events=[
            _evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='0.5'),
            _evm_event(
                FEB_15_2024,
                HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.PAYMENT,
                amount='1',
            ),
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
        },
    )

    filter_query = HistoryEventFilterQuery.make()
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    export_pnl_report(
        database=database,
        filter_query=filter_query,
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
        directory_path=tmp_path,
    )
    _, pnl_rows = _parse_csv((tmp_path / 'pnl_events.csv').read_text(encoding='utf-8'))
    _, lot_rows = _parse_csv((tmp_path / 'lot_disposals.csv').read_text(encoding='utf-8'))

    assert len(pnl_rows) == 1
    assert pnl_rows[0]['total_pnl_usd'] == '-2000'
    assert lot_rows == []
    assert summary['export_counts']['lot_disposals'] == 0


def test_export_uses_single_read_transaction(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """All summary, event, acquisition, and settings reads execute in one read transaction."""
    _add_rule(database, HistoryEventType.SPEND)
    _run_cost_basis(
        database=database,
        events=[
            _evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            _evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
        },
    )

    read_ctx_calls = 0
    original_read_ctx = database.conn.read_ctx

    def counting_read_ctx() -> Any:
        nonlocal read_ctx_calls
        read_ctx_calls += 1
        return original_read_ctx()

    with patch.object(database.conn, 'read_ctx', side_effect=counting_read_ctx):
        export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
            files=set(PnlExportFile),
            directory_path=tmp_path,
        )

    assert read_ctx_calls == 1
