"""Approval and rollover checks for interacting sources of company inventory."""
from io import BytesIO
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from rotkehlchen.accounting.annual import engine, service
from rotkehlchen.accounting.annual.export import export_report
from rotkehlchen.accounting.annual.service import AnnualCloseConflict, approve_revision
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_EUR, A_WBTC, A_WETH
from rotkehlchen.constants.timing import BTC_BCH_FORK_TS
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_KRAKEN,
)
from rotkehlchen.tests.unit.accounting.test_annual_continuity import (
    _approve,
    _draft,
    _quote,
)
from rotkehlchen.tests.unit.accounting.test_annual_history import TEST_ADDR1, _event, _store
from rotkehlchen.tests.unit.accounting.test_annual_kusama import _HASH, _entry
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS
from rotkehlchen.types import BTCTxId, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = [
    *ANNUAL_CLOSE_MARKS,
    pytest.mark.parametrize('db_settings', [{'annual_close_enabled': True}]),
]

_BTC_OPENING: Final = {
    'positions_csv': 'location,address,asset,amount,eur cost basis\nkraken,acct,BTC,3,200',
    'costs_csv': 'asset,avg cost,original avg cost,amount,depreciated\nBTC,200,200,3,false',
}
_HEADER: Final = (
    'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason'
)


def _blocked(database: DBHandler, message: str, **kwargs: Any) -> None:
    draft = _draft(database, **kwargs)
    assert any(
        issue['blocking'] and message in issue['message'] for issue in draft['report']['issues']
    )
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])


def test_refunded_expense(database: DBHandler) -> None:
    _, refund = _store(database, *(HistoryEvent(
        group_identifier='rebate', sequence_index=i, location=LOCATION_KRAKEN,
        location_label='acct', timestamp=TimestampMS(1000), event_type=kind,
        event_subtype=subtype, asset=A_EUR, amount=FVal(40),
    ) for i, (kind, subtype) in enumerate((
        (HistoryEventType.SPEND, HistoryEventSubType.FEE),
        (HistoryEventType.RECEIVE, HistoryEventSubType.REFUND),
    ))))
    opening = {
        'positions_csv': 'location,address,asset,amount,eur cost basis\nkraken,acct,EUR,40,1',
        'costs_csv': 'asset,avg cost,original avg cost,amount,depreciated\nEUR,1,1,40,false',
    }
    _blocked(database, 'refund', **opening)
    fixed = _approve(database, **opening, overrides=[{
        'ref': f'rebate:1:{refund}', 'treatment': 'income', 'reason': 'Reverse the fee',
    }])
    assert fixed['total_pnl'] == '0'
    assert fixed['report']['positions'][0]['amount'] == '40'


@pytest.mark.parametrize('mirrored', [False, True])
def test_shared_bitcoin_payment(database: DBHandler, mirrored: bool) -> None:
    timestamp = BTC_BCH_FORK_TS - 1
    cash = 'bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a'
    _store(database, *(BitcoinEvent(
        tx_ref=BTCTxId('aa' * 32), sequence_index=0, timestamp=TimestampMS(timestamp * 1000),
        event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.PAYMENT,
        location=location, location_label=address, asset=asset, amount=FVal(3),
    ) for location, address, asset in (
        (LOCATION_BITCOIN, '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu', A_BTC),
        (LOCATION_BITCOIN_CASH, cash, A_BCH),
    ) if mirrored or asset == A_BCH))
    result = _approve(database, year=2017, prices=[_quote(timestamp, '200', 'BTC')])
    assert result['total_pnl'] == '600'
    assert {row['asset']: row['carry'] for row in result['report']['pools']} == (
        {'BTC': '600', 'BCH': '600'} if mirrored else {'BCH': '600'}
    )
    assert next(p for p in result['report']['positions'] if p['asset'] == 'BCH')['address'] == cash


def test_native_and_manual_split_credits(database: DBHandler) -> None:
    correction = f'{BTC_BCH_FORK_TS},kraken,acct,,BCH,3,in,200,split,neutral,Exchange credit'
    _blocked(database, 'chain split', year=2017, **_BTC_OPENING,
             adjustments_csv=f'{_HEADER}\n{correction}')
    separate = _approve(database, year=2017, **_BTC_OPENING,
                        adjustments_csv=f'{_HEADER},additional\n{correction},true')
    assert separate['report']['positions'][1]['amount'] == '6'

    identifier, = _store(database, HistoryEvent(
        group_identifier='split', sequence_index=0, location=LOCATION_KRAKEN,
        location_label='acct',
        timestamp=TimestampMS(BTC_BCH_FORK_TS * 1000), event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.AIRDROP, asset=A_BCH, amount=FVal(3),
    ))
    _blocked(database, 'chain split', year=2017, **_BTC_OPENING,
             prices=[_quote(BTC_BCH_FORK_TS, '200', 'BCH')])
    fixed = _approve(database, year=2017, **_BTC_OPENING, overrides=[{
        'ref': f'split:0:{identifier}', 'treatment': 'exclude', 'reason': 'Already inherited',
    }])
    child = _approve(database, year=2018, parent_id=fixed['identifier'])
    assert {row['asset']: row['amount'] for row in child['report']['pools']} == {
        'BTC': '3', 'BCH': '3', 'BSV': '3',
    }


def test_native_split_in_pooled_custody(database: DBHandler) -> None:
    mapping = [{'asset': 'BTC', 'pool': A_WBTC.identifier}]
    for pooled in (False, True):
        approved = _approve(
            database, year=2017, mappings=mapping, pool_custody=pooled, **_BTC_OPENING,
        )
        bch = next(row for row in approved['report']['pools'] if row['asset'] == 'BCH')
        assert bch['carry'] == '600'
    parent = _approve(database, year=2016, **_BTC_OPENING, mappings=mapping, pool_custody=True)
    _blocked(database, 'native BTC', year=2017, pool_custody=True, parent_id=parent['identifier'])


def test_outdated_opening_needs_reconciliation(database: DBHandler) -> None:
    with (
        patch.object(engine, 'HISTORY_VERSION', 3),
        patch.object(engine, 'pending_forks', return_value=[]),
    ):
        parent = _approve(database, year=2017, **_BTC_OPENING)
    assert service.get_revision(database, parent['identifier'])['approved']
    _blocked(database, 'older accounting rules', year=2018, parent_id=parent['identifier'])
    corrected = _approve(
        database, year=2018, parent_id=parent['identifier'],
        opening_change_reason='Restore the split from statements',
        positions_csv=_BTC_OPENING['positions_csv'] + '\nkraken,acct,BCH,3,200',
        costs_csv=_BTC_OPENING['costs_csv'] + '\nBCH,200,200,3,false',
    )
    child = _approve(database, year=2019, parent_id=corrected['identifier'])
    assert {row['asset'] for row in child['report']['positions']} == {'BTC', 'BCH', 'BSV'}


def test_overlapping_corrections(database: DBHandler) -> None:
    row = f'1,ethereum,{TEST_ADDR1},,ETH,2,in,2000,grant,income,Missing grant'
    _blocked(database, 'duplicates', adjustments_csv=f'{_HEADER}\n{row}\n{row}.')
    separate = _approve(database, adjustments_csv=f'{_HEADER},additional\n{row},\n{row}.,true')
    assert separate['total_pnl'] == '8000'
    with pytest.raises(InputError, match='additional posting'):
        _draft(database, adjustments_csv=f'{_HEADER},additional\n{row},true')
    _store(database, _event('grant', subtype=HistoryEventSubType.GRANT, amount='2', asset=A_WETH))
    _blocked(
        database, 'duplicates', pool_custody=True, prices=[_quote(1)],
        mappings=[{'asset': A_WETH.identifier, 'pool': 'ETH'}],
        adjustments_csv=f'{_HEADER}\n{row}',
    )


@pytest.mark.parametrize('alias', ['+TOKEN', "'TOKEN", '=TOKEN', '@TOKEN', '-TOKEN'])
def test_escaped_asset_rollover(database: DBHandler, alias: str) -> None:
    first = _approve(
        database, mappings=[{'asset': alias, 'pool': 'ETH'}],
        adjustments_csv=f'{_HEADER}\n1,ethereum,{TEST_ADDR1},,{alias},2,in,2000,grant,income,Gift',
    )
    with ZipFile(BytesIO(export_report(first))) as archive:
        second = _approve(
            database, year=1971, positions_csv=archive.read('location_sums.csv').decode(),
            costs_csv=archive.read('cost_data.csv').decode(),
        )
    assert second['report']['positions'] == first['report']['positions']


def test_exclude_personal_consolidation(database: DBHandler) -> None:
    event = _event(
        'consolidation', HistoryEventType.INFORMATIONAL, HistoryEventSubType.CONSOLIDATE,
        amount='0', counterparty='eth2',
    )
    event.extra_data = {'source_validator_index': 10, 'target_validator_index': 20}
    identifier, = _store(database, event)
    _blocked(database, 'Missing principal')
    entry, = _approve(database, overrides=[{
        'ref': f'consolidation:0:{identifier}', 'treatment': 'exclude', 'reason': 'Personal',
    }])['report']['journal']
    assert entry['amount'] == '0' and entry['treatment'] == 'exclude'


def test_linked_kusama_summary_and_reward(database: DBHandler) -> None:
    parent = _approve(
        database, kusama=[_entry(kind='grant', reference=_HASH, timestamp=31535999, index='7-1')],
        prices=[_quote(31535999, '20', 'KSM')], overrides=[{
            'ref': f'kusama:relay:grant:{_HASH}', 'treatment': 'income', 'reason': 'Payout',
        }],
    )
    _blocked(
        database, 'Already recognized', year=1971, parent_id=parent['identifier'],
        kusama=[_entry(timestamp=31536000)], prices=[_quote(31536000, '20', 'KSM')],
    )
    _approve(
        database, year=1971, parent_id=parent['identifier'],
        kusama=[_entry(timestamp=31536000, network='asset_hub')],
        prices=[_quote(31536000, '20', 'KSM')],
    )


@pytest.mark.parametrize('explicit_pool', [False, True])
def test_legacy_fork_requires_native_evidence(database: DBHandler, explicit_pool: bool) -> None:
    _blocked(
        database, 'native ETH', year=2016, pool_custody=True,
        mappings=[{'asset': 'legacy', 'pool': 'ETH'}],
        positions_csv=(
            'location,address,asset,amount,eur cost basis' + (',pool' if explicit_pool else '') +
            '\nkraken,A,legacy,3,200' + (',ETH' if explicit_pool else '')
        ),
        costs_csv='asset,avg cost,original avg cost,amount,depreciated\nETH,200,200,3,false',
    )


def test_negative_fork_constituent(database: DBHandler) -> None:
    _blocked(
        database, 'native holdings', year=2017, pool_custody=True, **_BTC_OPENING,
        mappings=[{'asset': A_WBTC.identifier, 'pool': 'BTC'}],
        adjustments_csv=(
            f'{_HEADER}\n1483228801,kraken,acct,,{A_WBTC.identifier},2,out,,cost,neutral,Debit'
        ),
    )


def test_manual_evm_custody_identity(database: DBHandler) -> None:
    row = f'1,ethereum,{TEST_ADDR1},,ETH,2,in,2000,grant,income,Grant'
    other = row.replace(TEST_ADDR1, str(TEST_ADDR1).lower())
    _blocked(database, 'duplicates', adjustments_csv=f'{_HEADER}\n{row}\n{other}')
    close = _approve(database, adjustments_csv=(
        f'{_HEADER}\n{row}\n{other}'.replace('ethereum', 'kraken')
    ))
    assert len(close['report']['positions']) == 2
