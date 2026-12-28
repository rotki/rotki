import csv
from copy import deepcopy
from io import BytesIO, StringIO
from typing import Final
from zipfile import ZipFile

import pytest

from rotkehlchen.accounting.annual.engine import replay
from rotkehlchen.accounting.annual.export import export_report
from rotkehlchen.accounting.annual.opening import Opening, read_opening
from rotkehlchen.accounting.annual.service import AnnualCloseConflict, _check_journal
from rotkehlchen.accounting.annual.types import Movement
from rotkehlchen.constants import ONE
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS

pytestmark = ANNUAL_CLOSE_MARKS

_WALLET: Final = Bucket('ethereum', 'A', None, 'ETH')
_VAULT: Final = _WALLET._replace(protocol='lender')
_RECEIPT: Final = _WALLET._replace(asset='BTC')
_START: Final = 1704067200
_OVERRIDE: Final = {'ref': 'share', 'treatment': 'receipt_units', 'reason': 'Wallet statement'}


def _opening() -> Opening:
    return Opening(
        positions={_VAULT: (FVal(100), ONE), _WALLET: (FVal(50), ONE)},
        receipts={_VAULT: ('BTC', FVal(10))},
    )


def test_frozen_receipt_units_and_pooled_principal(globaldb) -> None:
    """Two distinct receipt tokens can represent principal in one pool during the year."""
    inputs = {
        'year': 2024,
        'pool_custody': True,
        'prices': [{'asset': 'ETH', 'timestamp': _START + 3, 'price': '1', 'reason': 'Sale'}],
        'overrides_csv': (
            'ref,treatment,reason\nshare,receipt_units,Spent shares\n'
            'refund,receipt_units,Partial refund'
        ),
        'adjustments_csv': (
            'timestamp,location,address,protocol,asset,amount,direction,price,category,'
            'treatment,reason,after_ref,to_location,to_address\n'
            f'{_START + 1},ethereum,A,lender,ETH,20,transfer,,release,transfer,'
            'Principal on statement,share,ethereum,A'
        ),
    }
    report = replay(_opening(), [
        Movement('deposit', _START, FVal(50), _WALLET, _VAULT, 'deposit', 'principal_in',
                 wrapped_asset='DAI', wrapped_amount=FVal(4)),
        Movement('share', _START + 1, FVal(2), _RECEIPT, None, 'payment', 'payment'),
        Movement('refund', _START + 2, FVal('0.5'), None, _RECEIPT, 'refund', 'neutral'),
        Movement('return', _START + 3, FVal(60), _VAULT, _WALLET, 'redeem', 'principal_out',
                 wrapped_asset='DAI', wrapped_amount=FVal(4)),
    ], inputs, _START, _START + 4)
    assert not [issue for issue in report['issues'] if issue['blocking']]
    assert report['event_pnl'] == report['total_pnl'] == '10'
    assert report['positions'][0]['receipt_amount'] == '8.5'
    assert report['positions'][0]['receipt_asset'] == 'BTC'
    assert report['positions'][0]['amount'] == '80'
    assert report['positions'][1]['amount'] == '80'
    assert read_opening({'pool_custody': True}, report).receipts == {_VAULT: ('BTC', FVal('8.5'))}
    _check_journal(report, 'cost', 2024)
    rows = [r for r in report['journal'] if r['treatment'] == 'receipt_units']
    assert [
        (r['receipt_protocol'], r['receipt_underlying'], r['receipt_delta']) for r in rows
    ] == [('lender', 'ETH', '-2'), ('lender', 'ETH', '0.5')]
    for field, value in (
            ('receipt_delta', '2'), ('receipt_protocol', 'other'), ('receipt_underlying', 'BTC'),
    ):
        damaged = deepcopy(report)
        next(r for r in damaged['journal'] if r['ref'] == 'share')[field] = value
        with pytest.raises(AnnualCloseConflict, match='receipt'):
            _check_journal(damaged, 'cost', 2024)

    with ZipFile(BytesIO(export_report({
        'identifier': 1, 'created_at': 1, 'year': 2024, 'approved': False,
        'parent_id': None, 'policy': 'cost', 'issue_count': len(report['issues']),
        'inputs': inputs, 'report': report | {'history_digest': 'test'},
    }))) as archive:
        journal = list(csv.DictReader(StringIO(archive.read('main.csv').decode())))
        assert [r['receipt_delta'] for r in journal if r['receipt_delta']] == ['-2', '0.5']
        files = {
            'positions_csv': archive.read('location_sums.csv').decode(),
            'costs_csv': archive.read('cost_data.csv').decode(),
        }
        with pytest.raises(InputError, match='Enable pooled custody'):
            read_opening(files, None)
        opening = read_opening(files | {'pool_custody': True}, None)
        assert opening.receipts == {_VAULT: ('BTC', FVal('8.5'))}


@pytest.mark.parametrize(('bucket', 'amount'), [
    (_RECEIPT, '11'),
    (_RECEIPT._replace(location_label='B'), '1'),
    (_RECEIPT._replace(asset='LTC'), '1'),
])
def test_share_overrides_need_available_units(globaldb, bucket: Bucket, amount: str) -> None:
    with pytest.raises(InputError, match=r'(recorded receipt|known receipt)'):
        replay(_opening(), [
            Movement('share', 1, FVal(amount), bucket, None, 'payment', 'payment'),
        ], {'overrides': [_OVERRIDE]}, 1, 2)


def test_share_override_cannot_replace_both_sides_of_a_deposit(globaldb) -> None:
    with pytest.raises(InputError, match='one-sided receipt'):
        replay(_opening(), [
            Movement('share', 1, ONE, _WALLET, _VAULT, 'deposit', 'principal_in',
                     wrapped_asset='BTC', wrapped_amount=ONE),
        ], {'overrides': [_OVERRIDE]}, 1, 2)


def test_last_share_requires_corresponding_principal_reconciliation(globaldb) -> None:
    report = replay(_opening(), [
        Movement('share', 1, FVal(10), _RECEIPT, None, 'payment', 'payment'),
    ], {'overrides': [_OVERRIDE]}, 1, 2)
    assert any(i['blocking'] and 'principal' in i['message'] for i in report['issues'])


def test_reviewed_conversion_and_refund_restore_receipt_units(globaldb) -> None:
    report = replay(_opening(), [
        Movement('share', _START, FVal(10), _RECEIPT, None, 'conversion', 'review',
                 problem='Expected a one-to-one conversion in this group.'),
        Movement('refund', _START + 1, ONE, None, _RECEIPT, 'refund', 'neutral'),
    ], {'overrides': [_OVERRIDE, _OVERRIDE | {'ref': 'refund'}]}, _START, _START + 2)
    assert not report['issues']
    assert report['positions'][0]['receipt_amount'] == '1'
    assert report['positions'][0]['amount'] == '100'
    _check_journal(report, 'cost', 2024)
    for field in ('receipt_amount', 'receipt_asset'):
        report['positions'][0].pop(field)
    with pytest.raises(AnnualCloseConflict, match='receipt quantities'):
        _check_journal(report, 'cost', 2024)


@pytest.mark.parametrize(('ref', 'problem'), [
    ('adjustment:test', ''),
    ('kusama:test', ''),
    ('share', 'History event has a negative amount.'),
    ('share', 'Check lending pair assets, protocol, account, location and timestamp.'),
])
def test_share_overrides_need_native_unambiguous_amounts(globaldb, ref: str, problem: str) -> None:
    with pytest.raises(InputError, match='one-sided receipt'):
        replay(_opening(), [
            Movement(ref, 1, ONE, _RECEIPT, None, 'conversion', 'review', problem=problem),
        ], {'overrides': [_OVERRIDE | {'ref': ref}]}, 1, 2)


def test_receipt_units_cannot_be_applied_by_rule_or_combined_with_invoices(globaldb) -> None:
    movement = Movement('share', 1, ONE, _RECEIPT, None, 'payment', 'payment')
    with pytest.raises(InputError, match='explicit event override'):
        replay(_opening(), [movement], {
            'rules': [{'category': 'payment', 'contains': '', 'treatment': 'receipt_units'}],
        }, 1, 2)
    with pytest.raises(InputError, match='Cannot attach an invoice'):
        replay(_opening(), [movement], {
            'overrides': [_OVERRIDE], 'settlements': [{'ref': 'share', 'fee_booked': False}],
        }, 1, 2)


def _redeem() -> Movement:
    return Movement(
        'return', _START, FVal(100), _VAULT, _WALLET, 'redeem', 'principal_out',
        wrapped_asset='BTC', wrapped_amount=FVal(10),
    )


def test_refund_cannot_reassign_another_tokens_principal(globaldb) -> None:
    """Closing a position ends its eligibility for one-sided receipt overrides."""
    events = [
        _redeem(),
        Movement('deposit', _START, FVal(50), _WALLET, _VAULT, 'deposit', 'principal_in',
                 wrapped_asset='LTC', wrapped_amount=FVal(4)),
        Movement('share', _START, FVal(2), None, _RECEIPT, 'refund', 'neutral'),
        Movement('spend', _START, FVal(4), _WALLET._replace(asset='LTC'), None, 'fee', 'expense'),
    ]
    with pytest.raises(InputError, match='receipt'):
        replay(_opening(), events, {
            'overrides': [_OVERRIDE, _OVERRIDE | {'ref': 'spend'}],
        }, _START, _START + 1)

    report = replay(_opening(), events[:2], {}, _START, _START + 1)
    _check_journal(report, 'cost', 2024)
    report['journal'].extend([
        {**report['journal'][0], 'ref': ref, 'category': 'opening', 'treatment': 'receipt_units',
         'source': source, 'destination': target, 'wrapped_asset': '', 'wrapped_amount': None,
         'asset': asset, 'native_asset': asset, 'amount': amount, 'balance': '0', 'cost': '0',
         'receipt_protocol': 'lender', 'receipt_underlying': 'ETH', 'receipt_delta': delta}
        for ref, asset, source, target, amount, delta in (
            ('refund', 'BTC', None, _RECEIPT.serialize(), '2', '2'),
            ('debit', 'LTC', _WALLET._replace(asset='LTC').serialize(), None, '4', '-4'),
        )
    ])
    position = next(row for row in report['positions'] if row['protocol'])
    position.update(receipt_asset='BTC', receipt_amount='2')
    with pytest.raises(AnnualCloseConflict, match='receipt'):
        _check_journal(report, 'cost', 2024)


@pytest.mark.parametrize('pooled', [False, True])
def test_receipt_override_preserves_native_identity(globaldb, pooled: bool) -> None:
    opening = _opening()
    opening.bind('BTC', 'LTC')
    opening.positions[_WALLET._replace(asset='LTC')] = (ONE, ONE)
    report = replay(opening, [
        Movement('share', _START, ONE, _RECEIPT, None, 'fee', 'expense'),
    ], {'overrides': [_OVERRIDE], 'pool_custody': pooled}, _START, _START + 1)
    row = report['journal'][-1]
    assert row['asset'] == row['native_asset'] == 'BTC'
    assert row['balance'] == row['cost'] == '0'
    assert row['can_price'] is False
    assert report['positions'][0]['receipt_amount'] == '9'
    _check_journal(report, 'cost', 2024)
    row.update(asset='LTC', balance='1', cost='1')
    with pytest.raises(AnnualCloseConflict, match='receipt'):
        _check_journal(report, 'cost', 2024)


@pytest.mark.parametrize('wrapped', ['', 'DAI'])
def test_closed_shares_allow_a_new_deposit(globaldb, wrapped: str) -> None:
    opening = _opening()
    if wrapped:
        opening.bind(wrapped, 'ETH')
    report = replay(opening, [
        _redeem(),
        Movement('deposit', _START, ONE, _WALLET, _VAULT, 'deposit', 'principal_in',
                 wrapped_asset=wrapped, wrapped_amount=ONE if wrapped else None),
    ], {}, _START, _START + 1)
    assert report['issues'] == []
    assert report['positions'][0].get('receipt_asset', '') == wrapped
    _check_journal(report, 'cost', 2024)
    assert read_opening({}, report).receipts == ({_VAULT: (wrapped, None)} if wrapped else {})


@pytest.mark.parametrize('pooled', [False, True])
@pytest.mark.parametrize('wrapped', ['', 'LTC'])
@pytest.mark.parametrize('principal_first', [False, True])
def test_full_manual_release_in_either_order(
        globaldb,
        pooled: bool,
        wrapped: str,
        principal_first: bool,
) -> None:
    opening = _opening()
    if wrapped:
        opening.bind(wrapped, 'ETH')
    principal = Movement('return', _START, FVal(100), _VAULT, _WALLET, 'release', 'transfer')
    debit = Movement('share', _START, FVal(10), _RECEIPT, None, 'fee', 'expense')
    report = replay(opening, [
        *((principal, debit) if principal_first else (debit, principal)),
        Movement('deposit', _START, ONE, _WALLET, _VAULT, 'deposit', 'principal_in',
                 wrapped_asset=wrapped, wrapped_amount=ONE if wrapped else None),
    ], {'overrides': [_OVERRIDE], 'pool_custody': pooled}, _START, _START + 1)
    assert not report['issues']
    _check_journal(report, 'cost', 2024)
    assert read_opening({'pool_custody': pooled}, report).receipts == (
        {_VAULT: (wrapped, None)} if wrapped else {}
    )


@pytest.mark.parametrize(('group', 'direction', 'error'), [
    (False, 'principal_in', 'receipt token'),
    (True, 'principal_in', 'multiple receipt'),
    (True, 'principal_out', 'receipt token'),
])
def test_multiple_receipts_never_hide_units_at_close(
        globaldb,
        group: bool,
        direction: str,
        error: str,
) -> None:
    source, target = (_WALLET, _VAULT) if direction == 'principal_in' else (_VAULT, _WALLET)
    report = replay(_opening(), [
        Movement('vault', 1, ONE, source, target, 'vault', direction,
                 wrapped_asset='DAI', wrapped_amount=ONE),
    ], {'pool_custody': group}, 1, 2)
    assert any(i['blocking'] and error in i['message'] for i in report['issues'])


@pytest.mark.parametrize('other_first', [False, True])
def test_redemption_uses_only_its_receipt_principal(globaldb, other_first: bool) -> None:
    """An independent deposit before redemption must not absorb the redeemed vault's gain."""
    deposit = Movement(
        'deposit', _START, FVal(50), _WALLET, _VAULT, 'deposit', 'principal_in',
        wrapped_asset='DAI', wrapped_amount=FVal(5),
    )
    other = Movement(
        'other', _START + (1 if other_first else 3), FVal(100), _WALLET, _VAULT,
        'deposit', 'principal_in', wrapped_asset='BTC', wrapped_amount=FVal(10),
    )
    redemption = Movement(
        'redeem', _START + 2, FVal(60), _VAULT, _WALLET, 'redeem', 'principal_out',
        wrapped_asset='DAI', wrapped_amount=FVal(5),
    )
    report = replay(
        opening=Opening(positions={_WALLET: (FVal(150), ONE)}),
        movements=[deposit, other, redemption] if other_first else [deposit, redemption, other],
        inputs={'pool_custody': True, 'prices': [{
            'asset': 'ETH', 'timestamp': _START + 2, 'price': '1000', 'reason': 'Statement',
        }]},
        start=_START, end=_START + 4,
    )
    assert report['issues'] == []
    assert report['total_pnl'] == '10000'
    assert read_opening({'pool_custody': True}, report).receipts == {_VAULT: ('BTC', FVal(10))}
    assert next(row for row in report['positions'] if row['protocol'])['amount'] == '100'
    _check_journal(report, 'cost', 2024)
