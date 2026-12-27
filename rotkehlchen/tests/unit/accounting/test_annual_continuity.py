import csv
from io import BytesIO, StringIO
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from rotkehlchen.accounting.annual import engine
from rotkehlchen.accounting.annual.export import export_report
from rotkehlchen.accounting.annual.service import (
    AnnualCloseConflict,
    approve_revision,
    calculate_revision,
)
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.api.v1.schemas import AnnualCloseCalculateSchema
from rotkehlchen.constants.assets import A_WETH
from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.unit.accounting.test_annual_history import TEST_ADDR1, _event, _link, _store
from rotkehlchen.tests.unit.accounting.test_annual_kusama import _entry
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = [
    *ANNUAL_CLOSE_MARKS,
    pytest.mark.parametrize('db_settings', [{
        'annual_close_enabled': True, 'auto_create_profit_events': True,
    }]),
]


def _quote(timestamp: int, price: str = '2000', asset: str = 'ETH') -> dict[str, Any]:
    return {'timestamp': timestamp, 'price': price, 'asset': asset, 'reason': 'Statement'}


def _opening(amount: int, protocol: str = '', address: str = TEST_ADDR1) -> dict[str, str]:
    return {
        'positions_csv': (
            'location,address,protocol,asset,amount,eur cost basis\n'
            f'ethereum,{address},{protocol},ETH,{amount},1000'
        ),
        'costs_csv': (
            'asset,avg cost,original avg cost,amount,depreciated\n'
            f'ETH,1000,1000,{amount},false'
        ),
    }


def _draft(database: DBHandler, **kwargs: Any) -> dict[str, Any]:
    inputs = AnnualCloseCalculateSchema().load({'year': 1970, **kwargs})
    del inputs['async_query']
    return calculate_revision(database, inputs)


def _approve(database: DBHandler, **kwargs: Any) -> dict[str, Any]:
    draft = _draft(database, **kwargs)
    assert draft['report']['issues'] == []
    return approve_revision(database, draft['identifier'])


def test_generated_profit_requires_reconciliation(database: DBHandler) -> None:
    identifier, = _store(database, _event(
        'return', HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
        amount='5', counterparty='liquity',
    ))
    inputs = {'prices': [_quote(1)], 'principal_protocols': ['liquity'], **_opening(5, 'liquity')}
    assert _approve(database, **inputs)['total_pnl'] == '0'
    process_historical_balances(database, database.msg_aggregator)
    draft = _draft(database, **inputs)
    assert draft['total_pnl'] == '0'
    assert 'generated profit' in draft['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])

    corrected = _approve(database, **inputs, overrides=[{
        'ref': f'return:0:{identifier}', 'reason': 'Principal', 'treatment': 'exclude',
    }], adjustments_csv=(
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,'
        'reason,to_location,to_address\n'
        f'1,ethereum,{TEST_ADDR1},liquity,ETH,5,transfer,,return,transfer,Principal,'
        f'ethereum,{TEST_ADDR1}'
    ))
    position, = corrected['report']['positions']
    assert position['amount'] == '5' and position['protocol'] == ''


def test_validator_consolidation_invalidates_draft(database: DBHandler) -> None:
    opening = _opening(32, 'eth2', 'validator:10')
    draft = _draft(database, **opening)
    event = _event(
        'consolidation', HistoryEventType.INFORMATIONAL, HistoryEventSubType.CONSOLIDATE,
        amount='0', counterparty='eth2',
    )
    event.extra_data = {'source_validator_index': 10, 'target_validator_index': 20}
    _store(database, event)
    with pytest.raises(AnnualCloseConflict, match='History has changed'):
        approve_revision(database, draft['identifier'])

    parent = _approve(database, **opening)
    child = _approve(database, year=1971, parent_id=parent['identifier'])
    position, = child['report']['positions']
    assert position['address'] == 'validator:20' and position['amount'] == '32'
    assert child['total_pnl'] == '0'


@pytest.mark.parametrize('imported', [False, True])
def test_duplicate_recognition_across_years(database: DBHandler, imported: bool) -> None:
    if imported:
        parent = _approve(
            database, kusama=[_entry(timestamp=31535999)], prices=[_quote(31535999, '20', 'KSM')],
        )
        child = _draft(
            database, year=1971, parent_id=parent['identifier'],
            kusama=[_entry(timestamp=31536001)], prices=[_quote(31536001, '20', 'KSM')],
        )
    else:
        identifier, = _store(database, _event(
            'grant', subtype=HistoryEventSubType.GRANT, amount='5', at=31535999000,
        ))
        parent = _approve(database, prices=[_quote(31535999)])
        with database.user_write() as cursor:
            cursor.execute(
                'UPDATE history_events SET timestamp=? WHERE identifier=?',
                (31536001000, identifier),
            )
        child = _draft(
            database, year=1971, parent_id=parent['identifier'], prices=[_quote(31536001)],
        )
    assert 'Already recognized' in child['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, child['identifier'])


@pytest.mark.parametrize('csv_override', [False, True])
def test_revised_override_requires_confirmation(database: DBHandler, csv_override: bool) -> None:
    identifier, = _store(database, _event(' invoice', subtype=HistoryEventSubType.PAYMENT))
    ref = f' invoice:0:{identifier}'
    inputs: dict[str, Any] = {'prices': [_quote(1)]}
    if csv_override:
        inputs['overrides_csv'] = f'ref,treatment,reason\n{ref},invoiced,Booked'
    else:
        inputs['overrides'] = [{'ref': ref, 'reason': 'Booked', 'treatment': 'invoiced'}]
    first = _approve(database, **inputs)
    with database.user_write() as cursor:
        cursor.execute(
            "UPDATE history_events SET subtype='grant', notes='Grant' WHERE identifier=?",
            (identifier,),
        )
    second = _draft(database, compare_to=first['identifier'], **inputs)
    assert second['report']['comparison']['first_change'] == ref
    assert second['report']['journal'][0]['original_category'] == 'grant'
    for draft in (second, _draft(database, compare_to=second['identifier'], **inputs)):
        assert 'Source event changed' in draft['report']['issues'][0]['message']
        with pytest.raises(AnnualCloseConflict, match='blocking'):
            approve_revision(database, draft['identifier'])

    assert _approve(
        database, prices=[_quote(1)], compare_to=second['identifier'],
    )['total_pnl'] == '2000'


def test_settlement_comparison(database: DBHandler) -> None:
    identifier, = _store(database, _event(' receipt', subtype=HistoryEventSubType.PAYMENT))
    settlement = {
        'invoice': 'A', 'ref': f' receipt:0:{identifier}', 'date': '1970-01-01',
        'currency': 'EUR', 'amount': '2000', 'booked_eur': '2000', 'fee_booked': False,
    }
    first = _approve(database, prices=[_quote(1)], settlements=[settlement])
    second = _approve(
        database, prices=[_quote(1)], compare_to=first['identifier'],
        settlements=[settlement | {'invoice': 'B', 'amount': '20', 'booked_eur': '20'}],
    )
    change, = second['report']['comparison']['settlements']
    assert change['before_invoice'] == 'A' and change['after_invoice'] == 'B'
    assert change['before_difference'] == '0' and change['after_difference'] == '1980'
    with ZipFile(BytesIO(export_report(second))) as archive:
        row, = csv.DictReader(StringIO(archive.read('settlement_changes.csv').decode()))
        assert row['before_booked_eur'] == '2000' and row['after_booked_eur'] == '20'


def test_csv_pool_mapping_survives_rollover(database: DBHandler) -> None:
    opening = _opening(1)
    opening['positions_csv'] = (
        'location,address,protocol,asset,amount,eur cost basis,pool\n'
        f'ethereum,{TEST_ADDR1},,{A_WETH.identifier},1,1000,ETH'
    )
    _store(
        database,
        _event('grant', subtype=HistoryEventSubType.GRANT, asset=A_WETH, at=31536001000),
        _event('pay', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT, at=31536002000),
    )
    parent = _approve(database, pool_custody=True, **opening)
    child = _approve(
        database, pool_custody=True, year=1971, parent_id=parent['identifier'],
        prices=[_quote(31536001), _quote(31536002, '3000')],
    )
    assert child['report']['journal'][-1]['pnl'] == '1500'
    pool, = child['report']['pools']
    assert pool['carry'] == '1500'


def test_bridge_in_transit(database: DBHandler) -> None:
    outgoing, incoming = _store(
        database,
        _event('out', HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE, at=31535999000),
        _event('in', HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE,
               location=LOCATION_ARBITRUM_ONE, at=31536001000),
    )
    _link(database, HistoryEventLinkType.BRIDGE_MATCH, outgoing, incoming)
    parent = _approve(database, **_opening(1))
    assert parent['report']['positions'][0]['location'] == ASSET_MOVEMENT_TRANSIT_LOCATION
    child = _approve(database, year=1971, parent_id=parent['identifier'])
    assert parent['total_pnl'] == child['total_pnl'] == '0'
    assert child['report']['pools'][0]['carry'] == '1000'
    position, = child['report']['positions']
    assert position['location'] == 'arbitrum one' and position['amount'] == '1'


def test_approval_checks_changes_outside_writer(database: DBHandler) -> None:
    draft = _draft(database)
    original = engine.history_digest

    def change_after_snapshot(**kwargs: Any) -> str:
        assert database.conn.write_task_ident is None
        digest = original(**kwargs)
        _store(database, _event('late', subtype=HistoryEventSubType.GRANT))
        return digest

    with (
        patch.object(engine, 'history_digest', side_effect=change_after_snapshot),
        pytest.raises(AnnualCloseConflict, match='Retry approval'),
    ):
        approve_revision(database, draft['identifier'])


def test_posting_moved_back_into_closed_year(database: DBHandler) -> None:
    identifier, = _store(database, _event(
        'grant', subtype=HistoryEventSubType.GRANT, amount='5', at=31536001000,
    ))
    parent = _approve(database)
    child = _approve(
        database, year=1971, parent_id=parent['identifier'], prices=[_quote(31536001)],
    )
    with database.user_write() as cursor:
        cursor.execute(
            'UPDATE history_events SET timestamp=? WHERE identifier=?', (31535999000, identifier),
        )
    for _ in range(2):
        child = _draft(
            database, year=1971, parent_id=parent['identifier'], compare_to=child['identifier'],
        )
        assert 'moved before this year' in child['report']['issues'][0]['message']
        with pytest.raises(AnnualCloseConflict, match='blocking'):
            approve_revision(database, child['identifier'])

    corrected = _approve(database, prices=[_quote(31535999)])
    reopened = _approve(
        database, year=1971, parent_id=corrected['identifier'], compare_to=child['identifier'],
    )
    assert reopened['report']['positions'][0]['amount'] == '5'
