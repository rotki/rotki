import json
from dataclasses import replace
from hashlib import sha256
from typing import Any, Final
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.annual.adjustments import correction_conflicts
from rotkehlchen.accounting.annual.engine import calculate, history_digest, replay
from rotkehlchen.accounting.annual.imports import preview
from rotkehlchen.accounting.annual.opening import Opening, read_opening
from rotkehlchen.accounting.annual.types import Movement
from rotkehlchen.chain.substrate.ss58 import ss58_encode
from rotkehlchen.chain.substrate.utils import KUSAMA_SS58_FORMAT
from rotkehlchen.constants import ONE
from rotkehlchen.errors.misc import InputError
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS

pytestmark = ANNUAL_CLOSE_MARKS

_RECEIPT: Final = Movement(
    'receipt', 1704067202, ONE, None, Bucket('ethereum', 'A', None, 'ETH'),
    'receive', 'review', payment_tx='0x' + 'ab' * 32,
)
_PAYMENT: Final = {
    'source_digest': sha256(json.dumps(((), 'receive', 'review', '')).encode()).hexdigest(),
    'ref': 'receipt', 'timestamp': 1704067202, 'amount': '1', 'asset': 'ETH',
    'address': 'A', 'location': 'ethereum', 'tx_hash': _RECEIPT.payment_tx,
}


def test_repeated_fills_have_independent_replacements() -> None:
    legs = [replace(_RECEIPT, ref=f'fill:{idx}') for idx in range(1500)]
    corrections = [
        replace(leg, ref=f'replace:{leg.ref}', matched_ref=leg.ref) for leg in legs
    ]
    corrections.append(replace(corrections[0], ref='second replacement'))
    assert list(correction_conflicts(
        legs, corrections, {leg.ref for leg in legs}, {}, Opening(), False, set(),
    )) == [(
        'second replacement',
        ('Correction duplicates fill:0. Exclude one entry or confirm a separate posting '
        'with after_ref and additional=true.'),
    )]


def test_invalid_or_unrelated_rows_skip_history(database) -> None:
    """Without a valid reference the preview must not materialize even one movement."""
    with patch('rotkehlchen.accounting.annual.history.iter_movements') as history:
        history.return_value.__iter__.side_effect = AssertionError('Unnecessary history read')
        with pytest.raises(InputError, match='missing the selected column'):
            preview(database, {'year': 2024, 'payments_csv': 'Other\ntext'})
        assert preview(database, {
            'year': 2024, 'payments_csv': 'External ID\nnonchain\nethereum:0xbad',
        }) == {'payments': [], 'skipped': 1, 'invalid': 1}


def test_review_and_confirm_annual_evidence(database) -> None:
    """Keep unknown columns out of the report, replay both sources and carry only balances."""
    with patch('rotkehlchen.accounting.annual.history.iter_movements', return_value=[_RECEIPT]):
        payments = preview(database, {
            'year': 2024,
            'payment_column': 'link',
            'payments_csv': f'customer,link\nprivate,ethereum:{_RECEIPT.payment_tx}',
        })
        assert payments['payments'][0]['candidates'] == [{
            'source_digest': _PAYMENT['source_digest'],
            'ref': 'receipt', 'timestamp': 1704067202, 'amount': '1',
            'asset': 'ETH', 'address': 'A',
        }]
        rewards = preview(database, {
            'year': 2024,
            'kusama_files': [{'kind': 'relay', 'csv': (
                'Event Index,Era,Date,Block,Extrinsic Index,Value,Action,Stash\n'
                f'12-4,9,2024-01-01 00:00:01,12,12-3,2,Staking(Rewarded),{"ab" * 32}'
            )}],
        })
        assert len(rewards['kusama']) == 1
        report = calculate(database, {
            'year': 2024,
            'payments': [_PAYMENT],
            'kusama': rewards['kusama'],
            'prices': [
                {'asset': asset, 'timestamp': ts, 'price': price, 'reason': 'statement'}
                for asset, price, time in (('ETH', '17', 1704067202), ('KSM', '3', 1704067201))
                for ts in (time, 1735689600)
            ],
        }, None)
        assert not report['issues']
        assert 'private' not in json.dumps([payments, report])
        assert report['history_digest'] == history_digest(database, 2024, include_payments=True)
        original = {key: val for key, val in vars(_RECEIPT).items() if key != 'payment_tx'}
        assert history_digest(database, 2024) == sha256(
            json.dumps(original, sort_keys=True, default=str).encode(),
        ).hexdigest() != report['history_digest']

    reward, payment = report['journal']
    assert reward['treatment'] == 'income' and reward['pnl'] == report['total_pnl'] == '6'
    assert payment['treatment'] == 'invoiced' and payment['pnl'] == '0'
    assert payment['can_override'] is False
    assert _RECEIPT.payment_tx in payment['reason']
    assert {pool['asset']: pool['carry'] for pool in report['pools']} == {'ETH': '17', 'KSM': '6'}
    opening = read_opening({}, report)
    assert len(opening.positions) == 2
    assert opening.costs['ETH'].amount == ONE


@pytest.mark.parametrize('conflict', [
    {'overrides': [{'ref': 'receipt', 'treatment': 'grant', 'reason': 'different'}]},
    {'overrides_csv': 'ref,treatment,reason\nreceipt,exclude,overlap'},
    {'settlements': [{'ref': 'receipt'}]},
])
def test_payment_conflicting_decision(conflict: dict[str, Any]) -> None:
    with pytest.raises(InputError, match='conflicts with an override or settlement'):
        replay(Opening(), [_RECEIPT], {'payments': [_PAYMENT], **conflict}, 1, 1735689600)


def test_adjustment_to_imported_leg(globaldb) -> None:
    """An identical extra expense requires a matching anchor and explicit confirmation."""
    address = ss58_encode(b'\xab' * 32, KUSAMA_SS58_FORMAT)
    inputs = {
        'kusama': [{
            'network': 'relay', 'kind': 'fee', 'address': address, 'extrinsic_index': '12-4',
            'reference': (reference := '0x' + 'aa' * 32), 'timestamp': 2, 'amount': '1',
        }],
        'adjustments_csv': (csv := (
            'timestamp,location,address,protocol,asset,amount,direction,price,category,'
            'treatment,reason,after_ref\n'
            f'1,kusama,{address},,KSM,3,in,2,purchase,neutral,statement,\n'
            f'2,kusama,{address},,KSM,1,out,2,correction,expense,second charge,'
        )),
        'prices': [
            {'asset': 'KSM', 'timestamp': ts, 'price': '2', 'reason': 'statement'} for ts in (2, 3)
        ],
    }
    with pytest.raises(InputError, match='overlaps'):
        replay(Opening(), [], inputs, 1, 3)
    inputs['adjustments_csv'] = csv + (ref := f'kusama:relay:fee:{reference}')
    issue, = replay(Opening(), [], inputs, 1, 3)['issues']
    assert issue['blocking'] and 'duplicates' in issue['message']
    inputs['adjustments_csv'] = csv.replace('after_ref', 'after_ref,additional').replace(
        'statement,', 'statement,,',
    ) + f'{ref},true'
    report = replay(Opening(), [], inputs, 1, 3)
    assert not report['issues']
    assert [row['category'] for row in report['journal']] == ['purchase', 'fee', 'correction']
    assert report['journal'][2]['matched_ref'] == ref
    assert report['pools'][0]['amount'] == '1'
