import csv
from io import BytesIO, StringIO
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from rotkehlchen.accounting.annual import engine, service
from rotkehlchen.accounting.annual.export import export_report
from rotkehlchen.accounting.annual.imports import preview
from rotkehlchen.accounting.annual.service import (
    AnnualCloseConflict,
    approve_revision,
    calculate_revision,
)
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.api.v1.schemas import AnnualCloseCalculateSchema
from rotkehlchen.banks.normalization import (
    BankTransaction,
    BankTransactionKind,
    BankTransactionSide,
    bank_transaction_to_event,
)
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_CETH, A_ETH, A_EUR, A_KSM, A_WETH
from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.db.drivers.sqlite import REDACT_SQL_BINDINGS
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE, LOCATION_BANKS, LOCATION_KUSAMA
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.unit.accounting.test_annual_history import TEST_ADDR1, _event, _link, _store
from rotkehlchen.tests.unit.accounting.test_annual_kusama import _entry
from rotkehlchen.tests.unit.accounting.test_annual_payments import EVM_TX, _selection
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import TimestampMS, deserialize_evm_tx_hash

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.bank_transaction import BankTransactionEvent

pytestmark = [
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
    for draft in (
        second, _draft(database, **inputs),
        _draft(database, compare_to=second['identifier'], **inputs),
    ):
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
    with ZipFile(BytesIO(export_report(parent))) as archive:
        files = {
            'positions_csv': archive.read('location_sums.csv').decode(),
            'costs_csv': archive.read('cost_data.csv').decode(),
        }
    for option in ({}, {'parent_id': parent['identifier'], 'opening_change_reason': 'Verify'}):
        imported = _approve(
            database, pool_custody=True, year=1971, **option, **files,
            prices=[_quote(31536001), _quote(31536002, '3000')],
        )
        assert imported['total_pnl'] == child['total_pnl'] == '3500'
        assert imported['report']['pools'] == child['report']['pools']

    adjusted = _approve(
        database, year=1971, parent_id=parent['identifier'], opening_change_reason='Legacy files',
        prices=[_quote(31536001), _quote(31536002, '3000')], pool_custody=True, **_opening(1),
    )
    assert adjusted['total_pnl'] == '3500'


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

    changed = False

    def change_after_snapshot(**kwargs: Any) -> str:
        nonlocal changed
        if database.conn.write_task_ident is not None or changed:
            return original(**kwargs)
        digest = original(**kwargs)
        changed = True
        _store(database, _event('late', subtype=HistoryEventSubType.GRANT))
        return digest

    with (
        patch.object(engine, 'history_digest', side_effect=change_after_snapshot),
        pytest.raises(AnnualCloseConflict, match='History has changed'),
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


def test_reimport_across_years(database: DBHandler) -> None:
    grant = _event('grant', subtype=HistoryEventSubType.GRANT, amount='5', at=31535999000)
    identifier, = _store(database, grant)
    parent = _approve(database, prices=[_quote(31535999)])
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM history_events WHERE identifier=?', (identifier,))
    new_id, = _store(database, _event(
        'reimport', subtype=HistoryEventSubType.GRANT, amount='5', at=31536001000,
        tx_ref=grant.tx_ref,
    ))
    assert new_id != identifier
    child = _draft(database, year=1971, parent_id=parent['identifier'], prices=[_quote(31536001)])
    assert 'Already recognized' in child['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, child['identifier'])


def test_late_posting_in_linked_history(database: DBHandler) -> None:
    parent = _approve(database)
    child = _approve(database, year=1971, parent_id=parent['identifier'])
    draft = _draft(database, year=1972, parent_id=child['identifier'])
    _store(database, _event('late', subtype=HistoryEventSubType.GRANT, at=31535999000))
    with pytest.raises(AnnualCloseConflict, match='History has changed for 1970'):
        approve_revision(database, draft['identifier'])
    blocked = _draft(database, year=1971, parent_id=parent['identifier'])
    assert '1970' in blocked['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, blocked['identifier'])


@pytest.mark.parametrize('native', [True, False])
def test_reward_identity_uses_network_and_event(database: DBHandler, native: bool) -> None:
    if native:
        _store(database, HistoryEvent(
            group_identifier='ksm7-1?event=7-02', location=LOCATION_KUSAMA, sequence_index=0,
            timestamp=TimestampMS(31535999000), asset=A_KSM, amount=ONE,
            event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.REWARD,
        ))
    parent = _approve(
        database, prices=[_quote(31535999, '20', 'KSM')],
        kusama=[] if native else [_entry(timestamp=31535999)],
    )
    for network in ('relay', 'asset_hub'):
        draft = _draft(
            database, year=1971, parent_id=parent['identifier'],
            kusama=[_entry(timestamp=31536001, network=network, reference='7-3?event=7-2')],
            prices=[_quote(31536001, '20', 'KSM')],
        )
        if network == 'relay':
            assert 'Already recognized' in draft['report']['issues'][0]['message']
        else:
            assert draft['report']['issues'] == []


def test_ignored_opening_assets(database: DBHandler) -> None:
    parent = _approve(database, **_opening(1))
    draft = _draft(database, year=1971, parent_id=parent['identifier'])
    with database.user_write() as cursor:
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_ETH)
    with pytest.raises(AnnualCloseConflict, match='ignored asset'):
        approve_revision(database, draft['identifier'])
    _store(database, _event(
        'pay', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT, at=31536002000,
    ))
    blocked = _draft(database, year=1971, parent_id=parent['identifier'])
    assert 'ignored asset ETH' in blocked['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, blocked['identifier'])


def test_confirm_corrected_payment(database: DBHandler) -> None:
    event = _event('funds', subtype=HistoryEventSubType.PAYMENT)
    identifier, = _store(database, event)

    def selection() -> dict[str, Any]:
        return _selection(preview(database, {
            'year': 1970, 'payments_csv': f'External ID\nethereum:{event.tx_ref}',
        })['payments'][0])

    first = _approve(database, payments=[(original := selection())], prices=[_quote(1)])
    with database.user_write() as cursor:
        event.identifier = identifier
        event.address = TEST_ADDR2
        DBHistoryEvents(database).edit_history_event(cursor, event, mapping_state=None)
    with pytest.raises(InputError, match='no longer matches'):
        _draft(database, payments=[original], prices=[_quote(1)])
    assert selection() != original
    for field, value in (
        ('event_subtype', HistoryEventSubType.NONE), ('notes', 'New evidence'),
    ):
        copied = selection()
        setattr(event, field, value)
        with database.user_write() as cursor:
            DBHistoryEvents(database).edit_history_event(cursor, event, mapping_state=None)
        with pytest.raises(InputError, match='no longer matches'):
            _draft(database, payments=[copied], prices=[_quote(1)])
    with database.user_write() as cursor:
        cursor.execute('UPDATE history_events SET amount=? WHERE identifier=?', ('2', identifier))
    revised = _approve(
        database, compare_to=first['identifier'], payments=[selection()], prices=[_quote(1)],
    )
    assert revised['report']['pools'][0]['amount'] == '2'
    assert revised['total_pnl'] == '0'


def test_manual_invoice_tracks_transaction(database: DBHandler) -> None:
    event = _event('fixed', subtype=HistoryEventSubType.PAYMENT)
    identifier, = _store(database, event)
    settlement = {
        'invoice': 'Invoice X', 'date': '1970-01-02', 'amount': '2000', 'booked_eur': '2000',
        'currency': 'EUR', 'fee_booked': False, 'ref': f'fixed:0:{identifier}',
    }
    draft = _draft(database, settlements=[settlement], prices=[_quote(1)])
    with database.user_write() as cursor:
        event.identifier = identifier
        event.tx_ref = deserialize_evm_tx_hash(EVM_TX)
        DBHistoryEvents(database).edit_history_event(cursor, event, mapping_state=None)
    with pytest.raises(AnnualCloseConflict, match='History has changed'):
        approve_revision(database, draft['identifier'])
    revision = _draft(
        database, compare_to=draft['identifier'], settlements=[settlement], prices=[_quote(1)],
    )
    assert revision['report']['comparison']['first_change'] == settlement['ref']
    assert 'Source event changed' in revision['report']['issues'][0]['message']


def test_pool_change_after_full_disposal(database: DBHandler) -> None:
    _store(database, _event('pay', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT))
    first = _approve(database, **_opening(1), prices=[_quote(1)])
    revised = _approve(
        database, **_opening(1), compare_to=first['identifier'], prices=[_quote(1, '3000')],
    )
    comparison = revised['report']['comparison']
    assert comparison['changed_pools'] == 1
    assert comparison['changes'][0]['event_pnl'] == '1000'
    with ZipFile(BytesIO(export_report(revised))) as archive:
        assert next(csv.DictReader(StringIO(
            archive.read('changes.csv').decode(),
        )))['event_pnl'] == '1000'


def test_approval_after_unrelated_write(database: DBHandler) -> None:
    draft = _draft(database, **_opening(1))
    original = engine.history_digest

    scans = []

    def change_display_setting(**kwargs: Any) -> str:
        digest = original(**kwargs)
        scans.append(database.conn.write_task_ident)
        with database.user_write() as cursor:
            database.set_settings(
                write_cursor=cursor, settings=ModifiableDBSettings(ui_floating_precision=6),
            )
        return digest

    with patch.object(engine, 'history_digest', side_effect=change_display_setting):
        assert approve_revision(database, draft['identifier'])['approved']
    assert scans == [None, None]


def test_mappings_without_open_inventory(database: DBHandler) -> None:
    mappings = [{'asset': '=legacy', 'pool': 'ETH'}]
    parent = _approve(database, mappings=mappings)
    with ZipFile(BytesIO(export_report(parent))) as archive:
        costs = archive.read('cost_data.csv').decode()
        assert "'=legacy" in costs
        draft = _approve(
            database, year=1971, costs_csv=costs,
            positions_csv=archive.read('location_sums.csv').decode(),
        )
    assert draft['report']['effective_mappings'] == mappings
    assert draft['report']['positions'] == []
    amended = _approve(database, compare_to=parent['identifier'])
    assert amended['report']['comparison']['mappings'] == [
        {'asset': '=legacy', 'before': 'ETH', 'after': '=legacy'},
    ]


def test_approval_with_active_shared_reader(database: DBHandler) -> None:
    draft = _draft(database, **_opening(1))
    original = service._verify_history

    def change_setting(db: DBHandler, checks: list[service.HistoryCheck]) -> None:
        original(db, checks)
        with db.user_write() as cursor:
            cursor.execute("INSERT OR REPLACE INTO settings VALUES('ui_floating_precision', '6')")

    database.conn.disable_read_pool()
    with database.conn.read_ctx() as reader, patch.object(
        service, '_verify_history', side_effect=change_setting,
    ):
        reader.execute('SELECT a.name FROM settings a CROSS JOIN settings b CROSS JOIN settings c')
        assert reader.fetchone() is not None
        assert approve_revision(database, draft['identifier'])['approved']
        assert reader.fetchone() is not None
        assert not database.conn.change_observers


def test_triggered_history_write_during_approval(database: DBHandler) -> None:
    """Discounting a preference save must not discount its trigger's history changes."""
    identifier, = _store(database, _event('grant', subtype=HistoryEventSubType.GRANT))
    draft = _draft(database, prices=[_quote(1)])
    with database.user_write() as cursor:
        cursor.execute(
            "CREATE TEMP TRIGGER edit_history AFTER INSERT ON settings "
            "WHEN NEW.name='ui_floating_precision' BEGIN "
            f"UPDATE history_events SET amount='2' WHERE identifier={identifier}; END",
        )
    original = service._verify_history
    calls = 0

    def change_setting(db: DBHandler, checks: list[service.HistoryCheck]) -> None:
        nonlocal calls
        original(db, checks)
        calls += 1
        with db.user_write() as cursor:
            cursor.execute(
                'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
                ('ui_floating_precision' if calls == 2 else 'last_write_ts', '6'),
            )

    with (
        patch.object(service, '_verify_history', side_effect=change_setting),
        pytest.raises(AnnualCloseConflict, match='History has changed'),
    ):
        approve_revision(database, draft['identifier'])
    assert not database.conn.change_observers
    assert not service.get_revision(database, draft['identifier'])['approved']


def test_new_approval_requires_refreshing_later_draft(database: DBHandler) -> None:
    earlier = _draft(database)
    later = _draft(database)
    approve_revision(database, earlier['identifier'])
    with pytest.raises(AnnualCloseConflict, match='different close was approved'):
        approve_revision(database, later['identifier'])


def test_duplicate_native_posting_with_different_groups(database: DBHandler) -> None:
    first = _event('first', subtype=HistoryEventSubType.GRANT, amount='5')
    _, second = _store(database, first, _event(
        'copy', subtype=HistoryEventSubType.GRANT, amount='5', tx_ref=first.tx_ref,
    ))
    draft = _draft(database, prices=[_quote(1)])
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])
    assert 'Duplicate' in draft['report']['issues'][0]['message']
    fixed = _approve(database, prices=[_quote(1)], overrides=[{
        'ref': f'copy:0:{second}', 'reason': 'Duplicate import', 'treatment': 'exclude',
    }])
    assert fixed['total_pnl'] == '10000'
    assert fixed['report']['positions'][0]['amount'] == '5'


def test_adjustment_freezes_reconciled_history(database: DBHandler) -> None:
    parent = _approve(database, **_opening(1))
    inputs = {
        'year': 1971, 'parent_id': parent['identifier'],
        'opening_change_reason': 'Restore statement', **_opening(1),
    }
    draft = _draft(database, **inputs)
    _store(database, _event('late', subtype=HistoryEventSubType.GRANT, at=31535999000))
    with pytest.raises(AnnualCloseConflict, match='History has changed for 1970'):
        approve_revision(database, draft['identifier'])

    corrected = _approve(database, **inputs)
    child = _approve(database, year=1972, parent_id=corrected['identifier'])
    _store(database, _event('later', subtype=HistoryEventSubType.GRANT, at=31535998000))
    draft = _draft(database, year=1973, parent_id=child['identifier'])
    assert '1970' in draft['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])


def test_edit_recipient_after_review(database: DBHandler) -> None:
    event = _event('out', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT, address=TEST_ADDR2)
    event.notes = 'Vendor payment'
    identifier, = _store(database, event)
    inputs = {**_opening(1), 'overrides': [{
        'ref': f'out:0:{identifier}', 'reason': 'Vendor A', 'treatment': 'expense',
    }]}
    _approve(database, **inputs)
    draft = _draft(database, **inputs)
    with database.user_write() as cursor:
        event.identifier = identifier
        event.address = None
        DBHistoryEvents(database).edit_history_event(cursor, event, mapping_state=None)
    with pytest.raises(AnnualCloseConflict, match='History has changed'):
        approve_revision(database, draft['identifier'])
    assert _draft(database, **inputs)['report']['journal'][-1]['stale_decision']


@pytest.mark.parametrize('compare', [False, True])
def test_reconfirm_outgoing_invoice(database: DBHandler, compare: bool) -> None:
    event = _event('out', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT)
    identifier, = _store(database, event)
    settlement = {
        'invoice': 'Invoice X', 'date': '1970-01-02', 'amount': '2000', 'booked_eur': '2000',
        'currency': 'EUR', 'fee_booked': False, 'ref': f'out:0:{identifier}',
    }
    inputs = {**_opening(1), 'prices': [_quote(1)], 'settlements': [settlement]}
    prior = _approve(database, **inputs)
    with database.user_write() as cursor:
        event.identifier = identifier
        event.tx_ref = deserialize_evm_tx_hash(EVM_TX)
        DBHistoryEvents(database).edit_history_event(cursor, event, mapping_state=None)
    draft = _draft(database, **inputs, **({'compare_to': prior['identifier']} if compare else {}))
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])
    assert 'invoice' in draft['report']['issues'][0]['message']
    settlement['review_reason'] = 'Matched corrected receipt'
    fixed = _approve(database, **inputs, compare_to=draft['identifier'])
    assert fixed['report']['settlements'][0]['difference'] == '0'


def test_transit_through_empty_year(database: DBHandler) -> None:
    outgoing, incoming = _store(
        database,
        _event('out', HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE, at=31535999000),
        _event('in', HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE,
               location=LOCATION_ARBITRUM_ONE, at=63072001000),
    )
    _link(database, HistoryEventLinkType.BRIDGE_MATCH, outgoing, incoming)
    parent = _approve(database, **_opening(1))
    child = _approve(database, year=1971, parent_id=parent['identifier'])
    assert child['report']['positions'] == parent['report']['positions']
    arrival = _approve(database, year=1972, parent_id=child['identifier'])
    assert arrival['report']['positions'][0]['location'] == 'arbitrum one'
    assert arrival['report']['pools'][0]['carry'] == '1000'
    with database.user_write() as cursor:
        cursor.execute(
            'UPDATE history_events SET timestamp=timestamp+86400000 WHERE identifier=?',
            (incoming,),
        )
    changed = _draft(database, **_opening(1), compare_to=parent['identifier'])
    comparison = changed['report']['comparison']
    assert comparison['changed_positions'] == comparison['changed_pools'] == 1
    with ZipFile(BytesIO(export_report(changed))) as archive:
        row, = csv.DictReader(StringIO(archive.read('position_changes.csv').decode()))
        assert row['before_arrival_timestamp'] == '63072001'
        assert row['after_arrival_timestamp'] == '63158401'
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM history_events WHERE identifier=?', (incoming,))
    assert '1970' in _draft(
        database, year=1971, parent_id=parent['identifier'],
    )['report']['issues'][0]['message']


def test_kusama_replacement_requires_exclusion(database: DBHandler) -> None:
    reward = _entry(timestamp=1)
    ref = 'kusama:relay:reward:7-1?event=7-2'
    inputs = {
        'kusama': [reward], 'prices': [_quote(1, '20', 'KSM')],
        'adjustments_csv': (
            'timestamp,location,address,protocol,asset,amount,direction,price,category,'
            'treatment,reason,after_ref\n'
            f'1,kusama,{reward["address"]},,KSM,1,in,20,corrected,income,Reclassify,{ref}'
        ),
    }
    draft = _draft(database, **inputs)
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])
    fixed = _approve(database, **inputs, overrides=[{
        'ref': ref, 'treatment': 'exclude', 'reason': 'Replaced by correction',
    }])
    assert fixed['total_pnl'] == '20'
    assert fixed['report']['positions'][0]['amount'] == '1'


def test_native_correction_overlap(database: DBHandler) -> None:
    correction = (
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,'
        'reason,after_ref,additional\n'
        f'1,ethereum,{TEST_ADDR1},,ETH,2,in,2000,grant,income,Missing grant,'
    )
    first = _approve(database, adjustments_csv=correction + ',')
    identifier, = _store(database, _event('grant', subtype=HistoryEventSubType.GRANT, amount='2'))
    inputs = {'compare_to': first['identifier'], 'prices': [_quote(1)]}
    duplicate = _draft(database, adjustments_csv=correction + ',', **inputs)
    assert 'Correction duplicates' in duplicate['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, duplicate['identifier'])

    ref = f'grant:0:{identifier}'
    replacement = _approve(database, adjustments_csv=correction + ',', overrides=[{
        'ref': ref, 'treatment': 'exclude', 'reason': 'Replaced by statement',
    }], **inputs)
    assert replacement['total_pnl'] == first['total_pnl'] == '4000'
    assert _approve(
        database, adjustments_csv=f'{correction}{ref},true', **inputs,
    )['total_pnl'] == '8000'


def test_split_inventory_across_empty_years(database: DBHandler) -> None:
    parent = _approve(
        database, year=2017,
        positions_csv='location,address,asset,amount,eur cost basis\nkraken,acct,BTC,3,200',
        costs_csv='asset,avg cost,original avg cost,amount,depreciated\nBTC,200,200,3,false',
    )
    assert {row['asset'] for row in parent['report']['positions']} == {'BTC', 'BCH'}
    child = _approve(database, year=2018, parent_id=parent['identifier'])
    assert {row['asset']: row['carry'] for row in child['report']['pools']} == {
        'BTC': '600', 'BCH': '600', 'BSV': '600',
    }
    assert parent['total_pnl'] == child['total_pnl'] == '0'


def test_partial_vault_redemption_yield(database: DBHandler) -> None:
    for group, at, amount, shares in (
            ('deposit', 1000, '100', '10'), ('partial', 2000, '60', '5'),
            ('rest', 31536001000, '60', '5'),
    ):
        deposit = group == 'deposit'
        _store(database, _event(
            group, HistoryEventType.DEPOSIT if deposit else HistoryEventType.SPEND,
            HistoryEventSubType.DEPOSIT_FOR_WRAPPED if deposit else HistoryEventSubType.RETURN_WRAPPED,  # noqa: E501
            asset=A_ETH if deposit else A_CETH, amount=amount if deposit else shares,
            at=at, tx_ref=(tx_hash := make_evm_tx_hash()), counterparty='lender',
        ), _event(
            group, HistoryEventType.RECEIVE if deposit else HistoryEventType.WITHDRAWAL,
            HistoryEventSubType.RECEIVE_WRAPPED if deposit else HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_CETH if deposit else A_ETH, amount=shares if deposit else amount,
            at=at, tx_ref=tx_hash, counterparty='lender', index=1,
        ))
    first = _approve(
        database, **_opening(100), principal_protocols=['lender'], prices=[_quote(2, '1000')],
    )
    assert first['total_pnl'] == '10000'
    assert first['report']['positions'][1]['amount'] == '50'
    assert first['report']['positions'][1]['receipt_amount'] == '5'
    duplicate = _draft(
        database, **_opening(100), principal_protocols=['lender'], prices=[_quote(2, '1000')],
        adjustments_csv=(
            'timestamp,location,address,protocol,asset,amount,direction,price,category,'
            f'treatment,reason\n2,ethereum,{TEST_ADDR1},,ETH,10,in,1000,interest,income,yield'
        ),
    )
    assert any(
        issue['blocking'] and 'Correction duplicates partial' in issue['message']
        for issue in duplicate['report']['issues']
    )
    second = _approve(
        database, year=1971, parent_id=first['identifier'], principal_protocols=['lender'],
        prices=[_quote(31536001)],
    )
    assert second['total_pnl'] == '20000'
    assert second['report']['positions'][0]['amount'] == '120'


def test_ignored_closing_pool(database: DBHandler) -> None:
    _store(database, _event('grant', subtype=HistoryEventSubType.GRANT, asset=A_WETH))
    inputs = {'prices': [_quote(1)], 'mappings': [{'asset': A_WETH.identifier, 'pool': 'ETH'}]}
    first = _draft(database, **inputs)
    with database.user_write() as cursor:
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_ETH)
    with pytest.raises(AnnualCloseConflict, match='ignored asset'):
        approve_revision(database, first['identifier'])
    issue, = _draft(database, **inputs)['report']['issues']
    assert issue['blocking'] and 'Closing inventory includes ignored asset ETH' in issue['message']


def _bank_event(account: str, fee: bool = False) -> BankTransactionEvent:
    return bank_transaction_to_event(
        transaction=BankTransaction(
            source_id=f'source-{account}', account_id=account,
            timestamp=TimestampMS(2000 if fee else 1000),
            asset=A_EUR.resolve_to_asset_with_oracles(), amount=FVal(100),
            side=BankTransactionSide.DEBIT if fee else BankTransactionSide.CREDIT,
            kind=BankTransactionKind.FEE if fee else BankTransactionKind.TRANSFER,
            counterparty_account='IBAN-A', counterparty_name='Private payer', reference='ABC',
        ),
        location=LOCATION_BANKS, location_label='Operating', source_label='Test',
        connection_identifier='connection',
    )


def test_separate_bank_custody(database: DBHandler) -> None:
    identifier, _ = _store(database, (event := _bank_event('A')), _bank_event('B', fee=True))
    draft = _draft(database, overrides=[{
        'ref': f'{event.group_identifier}:0:{identifier}',
        'reason': 'Grant', 'treatment': 'income',
    }])
    assert 'Negative EUR position' in draft['report']['issues'][0]['message']
    assert {p['amount'] for p in draft['report']['positions']} == {'100', '-100'}
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])


def test_bank_invoice_evidence(database: DBHandler) -> None:
    identifier, = _store(database, (event := _bank_event('A')))
    settlement = {
        'invoice': 'ABC', 'ref': f'{event.group_identifier}:0:{identifier}',
        'date': '1970-01-01', 'currency': 'EUR', 'amount': '100', 'booked_eur': '100',
        'fee_booked': False,
    }
    first = _approve(database, settlements=[settlement])
    assert 'IBAN-A' not in str(first['report'])
    assert _approve(database, year=1971, parent_id=first['identifier'])['report']['positions'] == (
        first['report']['positions']
    )
    draft = _draft(database, settlements=[settlement])
    with database.user_write() as cursor:
        cursor.execute(
            "UPDATE history_events SET extra_data=json_set(extra_data, "
            "'$.counterparty_account', 'IBAN-B') WHERE identifier=?", (identifier,),
        )
    with pytest.raises(AnnualCloseConflict, match='History has changed'):
        approve_revision(database, draft['identifier'])
    issue, = _draft(database, settlements=[settlement])['report']['issues']
    assert issue['blocking'] and 'invoice review reason' in issue['message']
    _approve(database, settlements=[settlement | {'review_reason': 'Verified payer'}])


def test_private_deserialization_error(
        database: DBHandler,
        caplog: pytest.LogCaptureFixture,
) -> None:
    identifier, = _store(database, _event('badrow'))
    with database.user_write() as cursor:
        cursor.execute(
            "UPDATE history_events SET amount='bad', notes='CONFIDENTIAL-MARKER' "
            "WHERE identifier=?", (identifier,),
        )
    with REDACT_SQL_BINDINGS.set(True), pytest.raises(InputError):
        _draft(database)
    assert 'Failed to deserialize history event' in caplog.text
    assert 'CONFIDENTIAL-MARKER' not in caplog.text


def test_real_history_change_during_settings_retry(database: DBHandler) -> None:
    draft = _draft(database)
    original = engine.history_digest
    calls = 0

    def change_after_snapshot(**kwargs: Any) -> str:
        nonlocal calls
        digest = original(**kwargs)
        calls += 1
        with database.user_write() as cursor:
            cursor.execute("INSERT OR REPLACE INTO settings VALUES('ui_floating_precision', '6')")
        if calls == 2:
            _store(database, _event('late', subtype=HistoryEventSubType.GRANT))
        return digest

    with (
        patch.object(engine, 'history_digest', side_effect=change_after_snapshot),
        pytest.raises(AnnualCloseConflict, match='History has changed'),
    ):
        approve_revision(database, draft['identifier'])
    assert calls == 3
    with database.conn.cursor() as cursor:
        assert cursor.execute(
            "SELECT name FROM sqlite_temp_master WHERE name LIKE 'annual_writes_%'",
        ).fetchone() is None


def test_opening_vault_needs_share_evidence(database: DBHandler) -> None:
    _store(database, _event(
        'redeem', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        asset=A_CETH, amount='5', tx_ref=(tx_hash := make_evm_tx_hash()), counterparty='lender',
    ), _event(
        'redeem', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        amount='100', tx_ref=tx_hash, counterparty='lender', index=1,
    ))
    inputs = _opening(100, 'lender')
    blocked = _draft(
        database, **inputs, principal_protocols=['lender'], prices=[_quote(1, '1000')],
    )
    assert 'Missing opening receipt quantity' in blocked['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, blocked['identifier'])

    inputs['positions_csv'] = inputs['positions_csv'].replace(
        'basis\n', 'basis,receipt_asset,receipt_amount\n',
    ) + f',{A_CETH.identifier},10'
    close = _approve(
        database, **inputs, principal_protocols=['lender'], prices=[_quote(1, '1000')],
    )
    assert close['total_pnl'] == '50000'
    assert close['report']['pools'][0]['amount'] == '150'


def test_pooled_schedule_cannot_establish_fork_entitlement(database: DBHandler) -> None:
    parent = _approve(
        database, year=2015, pool_custody=True, mappings=[{'asset': 'legacy', 'pool': 'ETH'}],
        positions_csv=(
            'location,address,asset,amount,eur cost basis,pool\nkraken,A,legacy,3,200,ETH'
        ),
        costs_csv='asset,avg cost,original avg cost,amount,depreciated\nETH,200,200,3,false',
    )
    with ZipFile(BytesIO(export_report(parent))) as archive:
        files = {
            'positions_csv': archive.read('location_sums.csv').decode(),
            'costs_csv': archive.read('cost_data.csv').decode(),
        }
    legacy = files | {
        'positions_csv': files['positions_csv'].replace(',pooled', '').replace(',true', ''),
    }
    for opening in ({'parent_id': parent['identifier']}, files, legacy):
        draft = _draft(database, year=2016, pool_custody=True, **opening)
        assert any(
            issue['blocking'] and 'native ETH' in issue['message']
            for issue in draft['report']['issues']
        )


def test_disposal_price_and_evidence(database: DBHandler) -> None:
    _store(database, _event(
        'sale', HistoryEventType.TRADE, HistoryEventSubType.SPEND,
    ), _event(
        'sale', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE,
        asset=A_CETH, amount='10', index=1,
    ))
    prices = [_quote(1), _quote(1, '100', A_CETH.identifier)]
    draft = _draft(database, **_opening(1), prices=prices)
    sale = draft['report']['journal'][1]
    assert sale['price'] == sale['proceeds'] == '1000'
    assert '2000' in sale['price_source']
    assert draft['total_pnl'] == '0'
    assert any('outgoing quote' in issue['message'] for issue in draft['report']['issues'])
    prices[0]['reason'] = 'Desk'
    revised = _draft(database, **_opening(1), prices=prices, compare_to=draft['identifier'])
    comparison = revised['report']['comparison']
    assert comparison['first_change'] is None
    assert comparison['first_evidence_change'] == sale['ref']


def test_unchanged_ancestors_are_verified_once(database: DBHandler) -> None:
    with patch.object(engine, 'history_digest', wraps=engine.history_digest) as digest:
        first = _approve(database)
        second = _approve(database, year=1971, parent_id=first['identifier'])
        third = _approve(database, year=1972, parent_id=second['identifier'])
        assert [call.kwargs['year'] for call in digest.call_args_list] == [1970, 1971, 1972]

    draft = _draft(database, year=1973, parent_id=third['identifier'])
    _store(database, _event('late', subtype=HistoryEventSubType.REWARD))
    with pytest.raises(AnnualCloseConflict, match='History has changed for 1970'):
        approve_revision(database, draft['identifier'])
    stale = _draft(database, year=1973, parent_id=third['identifier'])
    assert any(
        issue['blocking'] and '1970' in issue['message'] for issue in stale['report']['issues']
    )


def test_annual_access_tracks_profile_toggle(database: DBHandler) -> None:
    for enabled in (False, True):
        previous = database.annual_close_access
        with database.user_write() as cursor:
            database.set_settings(cursor, ModifiableDBSettings(annual_close_enabled=enabled))
        assert database.annual_close_access is not previous


@pytest.mark.parametrize('price', ['1100', '1200'])
def test_closing_quote_evidence(database: DBHandler, price: str) -> None:
    first = _approve(
        database, **_opening(1), policy='lower_of_cost', prices=[_quote(31536000, '1100')],
    )
    changed = _draft(
        database, **_opening(1), policy='lower_of_cost', compare_to=first['identifier'],
        prices=[_quote(31536000, price) | {'reason': 'Desk'}],
    )
    comparison = changed['report']['comparison']
    assert comparison['total_pnl'] == '0' and comparison['changed_pools'] == 1
    with ZipFile(BytesIO(export_report(changed))) as archive:
        row, = csv.DictReader(StringIO(archive.read('changes.csv').decode()))
        assert row['before_price'] == '1100' and row['after_price'] == price
        assert row['before_price_source'] == 'Manual: Statement'
        assert row['after_price_source'] == 'Manual: Desk'


@pytest.mark.parametrize('fee', [False, True])
@pytest.mark.parametrize('lowercase', [False, True])
@pytest.mark.parametrize('amount', [10, 50, 60])
def test_redemption_credit_identity(
        database: DBHandler,
        fee: bool,
        lowercase: bool,
        amount: int,
) -> None:
    events = [_event(
        'redeem', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        asset=A_CETH, amount='5', tx_ref=(tx_hash := make_evm_tx_hash()), counterparty='lender',
    )]
    if fee:
        events.append(_event(
            'redeem', HistoryEventType.SPEND, HistoryEventSubType.FEE,
            amount='0.1', index=1, tx_ref=tx_hash,
        ))
    events.append(_event(
        'redeem', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        amount='60', tx_ref=tx_hash, counterparty='lender', index=len(events),
    ))
    _store(database, *events)
    inputs = {
        'principal_protocols': ['lender'], 'prices': [_quote(1, '1000')],
        'positions_csv': (
            'location,address,protocol,asset,amount,eur cost basis,receipt_asset,receipt_amount\n'
            f'ethereum,{str(TEST_ADDR1).lower()},lender,ETH,100,1000,{A_CETH.identifier},10\n'
            f'ethereum,{TEST_ADDR1},,ETH,1,1000,,'
        ),
        'costs_csv': _opening(101)['costs_csv'],
    }
    clean = _approve(database, **inputs)
    assert clean['total_pnl'] == ('9900' if fee else '10000')
    address = str(TEST_ADDR1).lower() if lowercase else TEST_ADDR1
    duplicate = _draft(database, **inputs, adjustments_csv=(
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason\n'
        f'1,ethereum,{address},,ETH,{amount},in,1000,interest,income,yield'
    ))
    assert 'Correction duplicates redeem' in duplicate['report']['issues'][0]['message']
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, duplicate['identifier'])


@pytest.mark.parametrize('excluded', [False, True])
def test_bank_export_omits_personal_notes(database: DBHandler, excluded: bool) -> None:
    identifier, = _store(database, (event := _bank_event('A')))
    detail = _approve(database, overrides=[{
        'ref': f'{event.group_identifier}:0:{identifier}',
        'reason': 'Reviewed', 'treatment': 'exclude' if excluded else 'income',
    }])
    assert 'Private payer' in detail['report']['journal'][0]['notes']
    for wide in (False, True):
        with ZipFile(BytesIO(export_report(detail, wide=wide))) as archive:
            row, = csv.DictReader(StringIO(archive.read('main.csv').decode()))
            assert row['notes'] == '' and row['address'].startswith('bank-')
            assert all(b'Private payer' not in archive.read(name) for name in archive.namelist())


def test_large_journal_roundtrip(database: DBHandler) -> None:
    draft = _draft(database, adjustments_csv=(
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason'
        + ''.join(f'\n{i},kraken,acct,,EUR,1,in,1,reward,income,Recorded' for i in range(1, 501))
    ))
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT length(report_json) FROM annual_close_revisions',
        ).fetchone()[0] < 100000
    assert service.get_revision(database, draft['identifier']) == draft
    assert approve_revision(database, draft['identifier'])['total_pnl'] == '500'
    child = _approve(database, year=1971, parent_id=draft['identifier'])
    assert child['report']['positions'][0]['amount'] == '500'


def test_comparison_includes_offsetting_movements(database: DBHandler) -> None:
    first = _approve(database, **_opening(1))
    revised = _approve(
        database, **_opening(1), compare_to=first['identifier'], adjustments_csv=(
            'timestamp,location,address,protocol,asset,amount,direction,price,category,'
            'treatment,reason\n'
            f'1,ethereum,{TEST_ADDR1},,ETH,1,in,1000,transfer,neutral,correct in\n'
            f'2,ethereum,{TEST_ADDR1},,ETH,1,out,,transfer,neutral,correct out'
        ),
    )
    comparison = revised['report']['comparison']
    assert comparison['changed_pools'] == 1
    assert comparison['total_pnl'] == '0' and comparison['changed_positions'] == 0
    with ZipFile(BytesIO(export_report(revised))) as archive:
        exported = next(csv.DictReader(StringIO(archive.read('changes.csv').decode())))
    for row in (comparison['changes'][0], exported):
        assert row['name'] == 'ETH' and row['opening_cost'] == '0'
        assert row['acquired_cost'] == row['disposed_cost'] == '1000'
        assert row['acquired_amount'] == row['disposed_amount'] == '1'
