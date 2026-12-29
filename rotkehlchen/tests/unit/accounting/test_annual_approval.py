"""Approval and rollover checks for interacting sources of company inventory."""
from io import BytesIO
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from rotkehlchen.accounting.annual import engine, service
from rotkehlchen.accounting.annual.export import export_report
from rotkehlchen.accounting.annual.service import AnnualCloseConflict, approve_revision
from rotkehlchen.assets.asset import Asset, EvmToken
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_ETH, A_EUR, A_WBTC, A_WETH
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
    _opening,
    _quote,
)
from rotkehlchen.tests.unit.accounting.test_annual_history import TEST_ADDR1, _event, _store
from rotkehlchen.tests.unit.accounting.test_annual_kusama import _HASH, _entry
from rotkehlchen.tests.unit.accounting.test_superfluid import _flow, _index, _replay, _setup
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import BTCTxId, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = [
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
    if not mirrored:
        report = _draft(database, year=2017)['report']
        assert report['missing_prices'] == [{'asset': 'BTC', 'timestamp': timestamp}]
        row, = report['journal']
        assert row['can_price'] and row['price_asset'] == 'BTC' and row['asset'] == 'BCH'
        csv = _draft(
            database, year=2017,
            prices_csv=f'asset,timestamp,price,reason\nBTC,{timestamp},200,Settlement',
        )
        assert csv['report']['journal'][0]['can_price'] is False
    result = _approve(database, year=2017, prices=[_quote(timestamp, '200', 'BTC')])
    assert result['total_pnl'] == '600'
    assert {row['asset']: row['carry'] for row in result['report']['pools']} == (
        {'BTC': '600', 'BCH': '600'} if mirrored else {'BCH': '600'}
    )
    assert next(p for p in result['report']['positions'] if p['asset'] == 'BCH')['address'] == cash


@pytest.mark.parametrize('delay', [0, 1, 86400])
def test_native_and_manual_split_credits(database: DBHandler, delay: int) -> None:
    correction = f'{(ts := BTC_BCH_FORK_TS + delay)},kraken,acct,,BCH,3,in,200,split,neutral,Exchange credit'  # noqa: E501
    _blocked(database, 'chain split', year=2017, **_BTC_OPENING,
             adjustments_csv=f'{_HEADER}\n{correction}')
    separate = _approve(database, year=2017, **_BTC_OPENING,
                        adjustments_csv=f'{_HEADER},additional\n{correction},true')
    assert separate['report']['positions'][1]['amount'] == '6'

    identifier, = _store(database, HistoryEvent(
        group_identifier='split', sequence_index=0, location=LOCATION_KRAKEN,
        location_label='acct',
        timestamp=TimestampMS(ts * 1000), event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.AIRDROP, asset=A_BCH, amount=FVal(3),
    ))
    _blocked(database, 'chain split', year=2017, **_BTC_OPENING,
             prices=[_quote(ts, '200', 'BCH')])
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


def test_fork_plan_changes_after_draft(database: DBHandler) -> None:
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_BCH)
        database.add_to_ignored_assets(cursor, (bsv := Asset('BSV')))
    stale = _draft(database, year=2017, **_BTC_OPENING)
    with database.user_write() as cursor:
        database.remove_from_ignored_assets(cursor, bsv)
    with pytest.raises(AnnualCloseConflict, match='History has changed'):
        approve_revision(database, stale['identifier'])
    parent = _approve(database, year=2017, **_BTC_OPENING)
    assert [row['asset'] for row in parent['report']['positions']] == ['BTC']
    args = {
        'year': 2018, 'policy': 'lower_of_cost',
        'prices': [_quote(1546300800, '150', asset) for asset in ('BTC', 'BSV')],
    }
    child = _approve(database, parent_id=parent['identifier'], **args)
    with ZipFile(BytesIO(export_report(parent))) as archive:
        files = {
            'positions_csv': archive.read('location_sums.csv').decode(),
            'costs_csv': archive.read('cost_data.csv').decode(),
        }
    restored = _approve(database, **files, **args)
    assert restored['report']['pools'] == child['report']['pools']
    _blocked(database, 'Deferred BCH', year=2019, **files)
    assert {row['asset']: row['carry'] for row in child['report']['pools']} == {
        'BTC': '450', 'BSV': '450',
    }


def test_empty_schedules_can_replace_a_linked_opening(database: DBHandler) -> None:
    with ZipFile(BytesIO(export_report(_approve(database)))) as archive:
        files = {
            'positions_csv': archive.read('location_sums.csv').decode(),
            'costs_csv': archive.read('cost_data.csv').decode(),
        }
    assert _approve(database, **files)['report']['positions'] == []
    parent = _approve(database, **_opening(1))
    child = _approve(
        database, year=1971, parent_id=parent['identifier'], **files,
        opening_change_reason='Remove personal holdings',
    )
    assert child['report']['opening_changes']['carry'] == '-1000'
    assert child['report']['positions'] == []


def test_kusama_extrinsic_identity_across_revisions(database: DBHandler) -> None:
    inputs = {
        'prices': [_quote(1, '100', 'KSM')],
        'overrides': [{'ref': (ref := f'kusama:relay:grant:{_HASH}'), 'treatment': 'income',
                       'reason': 'Reviewed grant'}],
    }
    grant = _entry(kind='grant', reference=_HASH, timestamp=1)
    first = _approve(database, **inputs, kusama=[grant])
    changed = _draft(
        database, **inputs, compare_to=first['identifier'],
        kusama=[grant | {'extrinsic_index': '10-1'}],
    )
    assert changed['report']['comparison']['first_change'] == ref
    assert changed['report']['journal'][0]['stale_decision'] is True
    _blocked(
        database, 'Already recognized', year=1971, parent_id=first['identifier'],
        kusama=[_entry(
            kind='fee', reference=_HASH, index='10-1', timestamp=31536001, amount='0.01',
        )],
    )


@pytest.mark.parametrize('policy', ['market', 'carry'])
@pytest.mark.parametrize('price', ['500', '2000'])
def test_swap_cumulative_gain(database: DBHandler, policy: str, price: str) -> None:
    _store(database, _event('swap', HistoryEventType.TRADE, HistoryEventSubType.SPEND), _event(
        'swap', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, asset=A_WETH, index=1,
    ), _event(
        'sale', HistoryEventType.TRADE, HistoryEventSubType.SPEND, asset=A_WETH, at=31536001000,
    ), _event(
        'sale', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE,
        asset=A_EUR, amount='3000', at=31536001000, index=1,
    ))
    parent = _approve(
        database, **_opening(1), same_pool_swap=policy, prices=[_quote(1, price)],
        mappings=[{'asset': A_WETH.identifier, 'pool': 'ETH'}],
    )
    child = _approve(database, year=1971, parent_id=parent['identifier'])
    assert FVal(parent['total_pnl']) + FVal(child['total_pnl']) == 2000


def test_mapped_interest_correction(database: DBHandler) -> None:
    _store(database, _event(
        'deposit', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        counterparty='lender', tx_ref=(tx_hash := make_evm_tx_hash()),
    ), _event(
        'deposit', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
        asset=A_WETH, index=1, counterparty='lender', tx_ref=tx_hash,
    ), _event(
        'bonus', subtype=HistoryEventSubType.INTEREST, asset=A_WETH, amount='0.1',
        at=2000, counterparty='lender',
    ))
    inputs = {
        **_opening(1), 'mappings': [{'asset': A_WETH.identifier, 'pool': 'ETH'}],
        'principal_protocols': ['lender'], 'prices': [_quote(2)],
    }
    assert _approve(database, **inputs)['total_pnl'] == '200'
    _blocked(database, 'duplicates bonus', **inputs, adjustments_csv=(
        f'{_HEADER}\n2,ethereum,{TEST_ADDR1},lender,ETH,0.1,in,2000,interest,income,Duplicate'
    ))


@pytest.mark.parametrize('native_first', [False, True])
def test_aave_gateway_across_years(database: DBHandler, native_first: bool) -> None:
    token = EvmToken('eip155:1/erc20:0x030bA81f1c18d280636F32af80b9AAd02Cf0854e')
    supplied, redeemed = (A_ETH, A_WETH) if native_first else (A_WETH, A_ETH)
    _store(database, _event(
        'grant', subtype=HistoryEventSubType.GRANT, asset=supplied,
    ), _event(
        'deposit', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=supplied, at=2000, counterparty='aave-v2', tx_ref=(tx_hash := make_evm_tx_hash()),
    ), _event(
        'deposit', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
        index=1, asset=token, at=2000, counterparty='aave-v2', tx_ref=tx_hash,
    ), _event(
        'redeem', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        asset=token, counterparty='aave-v2', at=31536001000,
        tx_ref=(tx_hash := make_evm_tx_hash()),
    ), _event(
        'redeem', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        index=1, asset=redeemed, at=31536001000, counterparty='aave-v2', tx_ref=tx_hash,
    ))
    parent = _approve(
        database, principal_protocols=['aave-v2'], prices=[_quote(1)],
        mappings=[{'asset': asset.identifier, 'pool': 'ETH'} for asset in (A_WETH, token)],
    )
    child = _approve(
        database, principal_protocols=['aave-v2'], year=1971, parent_id=parent['identifier'],
    )
    position, = child['report']['positions']
    assert position['asset'] == redeemed.identifier and position['protocol'] == ''
    assert child['total_pnl'] == '0'


def test_invoice_allocation_across_years(database: DBHandler) -> None:
    ids = _store(database, *(
        _event(f'p{i}', subtype=HistoryEventSubType.PAYMENT, at=ts)
        for i, ts in enumerate((1000, 2000, 31536001000))
    ))
    first, second, third = [{
        'ref': f'p{i}:0:{identifier}', 'date': '1970-01-01', 'invoice': 'ACME-1',
        'currency': 'EUR', 'amount': '2000', 'booked_eur': '2000', 'fee_booked': False,
    } for i, identifier in enumerate(ids)]
    prices = [_quote(1), _quote(2)]
    _blocked(database, 'allocations', prices=prices, settlements=[first, second])
    parent = _approve(
        database, prices=prices, settlements=[first | {'allocated_eur': '1250'}],
    )
    assert parent['report']['settlements'][0]['difference'] == '750'
    args = {'year': 1971, 'parent_id': parent['identifier'], 'prices': [_quote(31536001)]}
    _blocked(database, 'allocations', **args, settlements=[third])
    _blocked(database, 'allocations', **args, settlements=[third | {'allocated_eur': '750.01'}])
    child = _approve(database, **args, settlements=[third | {'allocated_eur': '750'}])
    assert child['report']['settlements'][0]['difference'] == '1250'


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_provisional_stream_needs_review(database: DBHandler) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    _store(database, start)
    _index(database, TEST_ADDR2, [
        opening, {'block': 1700000100, 'timestamp': 1700000100, 'logs': []},
    ])
    _replay(database)
    prices = [_quote(1700000100, '2', token.identifier)]
    draft = _draft(database, year=2023, prices=prices)
    row, = draft['report']['journal']
    assert row['treatment'] == 'review' and draft['total_pnl'] == '0'
    assert draft['report']['positions'][0]['amount'] == '100'
    with pytest.raises(AnnualCloseConflict, match='blocking'):
        approve_revision(database, draft['identifier'])
    assert _approve(database, year=2023, prices=prices, overrides=[{
        'ref': row['ref'], 'treatment': 'neutral', 'reason': 'Unsettled stream',
    }])['total_pnl'] == '0'


@pytest.mark.parametrize('transfer_first', [True, False])
def test_replacement_transfer_duplicate_debit(database: DBHandler, transfer_first: bool) -> None:
    identifier, = _store(database, _event('grant', subtype=HistoryEventSubType.GRANT))
    transfer = f'1,ethereum,{TEST_ADDR2},,ETH,1,transfer,,move,transfer,fix,ethereum,{TEST_ADDR1},'
    expense = f'1,ethereum,{TEST_ADDR2},,ETH,1,out,,fee,expense,fee,,,'
    rows = (transfer, expense) if transfer_first else (expense, transfer)
    inputs: dict[str, Any] = {
        **_opening(2, address=TEST_ADDR2),
        'overrides': [{
            'ref': f'grant:0:{identifier}', 'reason': 'Replaced', 'treatment': 'exclude',
        }],
        'adjustments_csv': f'{_HEADER},to_location,to_address,additional\n{rows[0]}\n{rows[1]}',
    }
    _blocked(database, 'duplicates', **inputs)
    if transfer_first:
        inputs['adjustments_csv'] += 'true'
        assert _approve(database, **inputs)['total_pnl'] == '-1000'


def test_fee_checks_invoice_identity_without_consuming_allocation(database: DBHandler) -> None:
    receipt, fee = _store(
        database, _event('in', subtype=HistoryEventSubType.PAYMENT),
        _event('out', HistoryEventType.SPEND, HistoryEventSubType.FEE, at=31536001000),
    )
    invoice = {
        'invoice': 'X', 'date': '1970-01-01', 'currency': 'EUR', 'amount': '1000',
        'booked_eur': '1000', 'fee_booked': False, 'ref': f'in:0:{receipt}',
    }
    parent = _approve(database, prices=[_quote(1, '1000')], settlements=[invoice])
    outgoing = invoice | {'ref': f'out:0:{fee}', 'fee_booked': True}
    inputs = {'year': 1971, 'parent_id': parent['identifier'], 'prices': [_quote(31536001)]}
    _blocked(database, 'invoice', **inputs, settlements=[outgoing | {'currency': 'USD'}])
    _approve(database, **inputs, settlements=[outgoing])


def test_unused_ignored_mapping(database: DBHandler) -> None:
    with database.user_write() as cursor:
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_WETH)
    parent = _approve(
        database, **_opening(1), mappings=[{'asset': A_WETH.identifier, 'pool': 'ETH'}],
    )
    assert parent['report']['opening_assets'] == ['ETH']
    _approve(database, year=1971, parent_id=parent['identifier'])


def test_duplicate_transfer_has_one_issue(database: DBHandler) -> None:
    row = f'1,ethereum,{TEST_ADDR1},,ETH,1,transfer,,move,transfer,fix,ethereum,{TEST_ADDR2}'
    draft = _draft(
        database, **_opening(2), adjustments_csv=(
            f'{_HEADER},to_location,to_address\n{row}\n{row.replace("fix", "duplicate")}'
        ),
    )
    issue, = draft['report']['issues']
    assert issue['blocking'] and 'Correction duplicates' in issue['message']
