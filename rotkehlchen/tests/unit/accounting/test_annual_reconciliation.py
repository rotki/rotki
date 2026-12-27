from typing import Final

import pytest

from rotkehlchen.accounting.annual.engine import replay
from rotkehlchen.accounting.annual.opening import Opening, PriorCost, read_opening
from rotkehlchen.accounting.annual.reconciliation import compare_revisions
from rotkehlchen.accounting.annual.types import Movement
from rotkehlchen.constants import ONE
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS

pytestmark = ANNUAL_CLOSE_MARKS

_WALLET: Final = Bucket('ethereum', 'wallet', None, 'ETH')
_VAULT: Final = _WALLET._replace(protocol='vault')
_CASH: Final = Bucket('kraken', 'exchange', None, 'EUR')
_RECEIPT: Final = _WALLET._replace(asset='receipt')


def _quotes(*values: str) -> list[dict[str, str | int]]:
    return [
        {'asset': 'ETH', 'price': rate, 'reason': 'test price', 'timestamp': ts}
        for ts, rate in enumerate(values, start=1)
    ]


def test_linked_opening_measures_changes_before_activity(globaldb) -> None:
    previous = replay(
        opening=Opening(
            positions={_VAULT: (FVal(2), FVal(10)), _CASH: (FVal(8), ONE)},
            receipts={_VAULT: ('BTC', FVal(3))},
        ),
        movements=[],
        inputs={'policy': 'lower_of_cost', 'prices': _quotes('6')},
        start=0,
        end=1,
    )
    inputs = {
        'parent_id': 9,
        'positions_csv': 'location,address,asset,amount,eur cost basis,protocol\n'
                         'ethereum,wallet,ETH,2,7,vault',
        'costs_csv': 'asset,avg cost,original avg cost,amount,depreciated\nETH,7,9,2,true',
        'prices': _quotes('10', '12'),
    }
    with pytest.raises(InputError, match='Cannot combine'):
        read_opening(inputs, previous)
    for reason in ('', ' ', 'x' * 2001):
        with pytest.raises(InputError, match='both files and a reason'):
            read_opening({**inputs, 'opening_change_reason': reason}, previous)
    inputs['opening_change_reason'] = 'Corrected schedule'
    with pytest.raises(InputError, match='prior close'):
        read_opening(inputs, None)

    report = replay(
        opening=read_opening(inputs, previous),
        movements=[Movement('income', 1, ONE, None, _WALLET, 'gift', 'income')],
        inputs=inputs,
        start=1,
        end=2,
        previous=previous,
    )
    assert not report['issues']
    assert report['event_pnl'] == report['total_pnl'] == '10'
    assert (changes := report['opening_changes'])['revision_id'] == 9
    assert changes['carry'] == '-6'
    assert changes['changed_pools'] == changes['changed_positions'] == 2
    assert changes['changes'] == [{
        'kind': 'asset', 'name': 'ETH', 'change': 'updated',
        'amount': '0', 'carry': '2', 'outstanding': '-4',
    }, {
        'kind': 'asset', 'name': 'EUR', 'change': 'removed',
        'amount': '-8', 'carry': '-8', 'outstanding': '0',
    }]
    assert changes['positions'][0]['before_receipt_asset'] == 'BTC'
    assert changes['positions'][0]['after_receipt_asset'] == ''
    assert 'after_amount' not in changes['positions'][1]
    assert previous['positions'][0]['receipt_amount'] == '3'
    assert read_opening({}, previous).receipts == {_VAULT: ('BTC', FVal(3))}


def test_partial_sale_at_threshold_and_eur_at_face_value() -> None:
    report = replay(
        opening=Opening(positions={_WALLET: (FVal(7), FVal(20)), _CASH: (FVal(3), ONE)}),
        movements=[
            Movement('sell', 1, FVal(4), _WALLET, None, 'payment', 'payment'),
            Movement('fee', 1, FVal(2), _CASH, None, 'fee', 'expense'),
        ],
        inputs={'policy': 'annual_reset', 'prices': _quotes('20', '19')},
        start=1,
        end=2,
    )
    assert report['issues'] == []
    assert report['event_pnl'] == '-2'
    assert report['loss'] == '3'
    assert [(row['cost'], row['carry']) for row in report['pools']] == [('60', '57'), ('1', '1')]


def test_annual_recovery_cannot_exceed_market() -> None:
    report = replay(
        opening=Opening(
            positions={_WALLET: (FVal(2), FVal(5))},
            costs={'ETH': PriorCost(FVal(2), FVal(5), FVal(10), True)},
        ),
        movements=[Movement('sell', 1, ONE, _WALLET, None, 'sale', 'payment')],
        inputs={'policy': 'annual_reset', 'prices': _quotes('5', '7.5')},
        start=1,
        end=2,
    )
    assert report['issues'][0]['blocking']
    assert 'market increase 2.5 EUR' in report['issues'][0]['message']


def test_pooled_custody_carries_opening_shares() -> None:
    wrapped = _VAULT._replace(asset='wrapped')
    other = _VAULT._replace(asset='other')
    opening = Opening(
        positions={wrapped: (FVal(60), ONE), other: (FVal(40), ONE)},
        pools={'wrapped': 'ETH', 'other': 'ETH'},
        receipts={wrapped: ('shares', FVal(6)), other: ('shares', FVal(4))},
    )
    report = replay(
        opening=opening,
        movements=[Movement(
            'withdraw', 1, FVal(80), _VAULT, _WALLET, 'redeem', 'principal_out',
            wrapped_asset='shares', wrapped_amount=FVal(10),
        )],
        inputs={'prices': _quotes('1', '2'), 'pool_custody': True},
        start=1,
        end=2,
    )
    assert report['issues'][0]['blocking']
    assert 'unrecovered principal' in report['issues'][0]['message']
    opening.receipts[other] = 'different', FVal(4)
    with pytest.raises(InputError, match='Conflicting receipt tokens'):
        replay(opening, [], {'pool_custody': True}, 1, 2)
    del opening.receipts[other]
    with pytest.raises(InputError, match='Incomplete opening receipt'):
        replay(opening, [], {'pool_custody': True}, 1, 2)


@pytest.mark.parametrize(('returned', 'blocking'), [('80', True), ('99.999999', False)])
def test_mapped_redemption_difference(returned: str, blocking: bool) -> None:
    report = replay(
        opening=Opening(positions={_WALLET: (FVal(100), ONE)}, pools={'receipt': 'ETH'}),
        movements=[
            Movement(
                'in', 1, FVal(100), _WALLET, _VAULT, 'deposit', 'principal_in',
                wrapped_asset='receipt', wrapped_amount=FVal(100),
            ), Movement(
                'out', 2, FVal(returned), _VAULT, _WALLET, 'redeem', 'principal_out',
                wrapped_asset='receipt', wrapped_amount=FVal(100),
            ),
        ],
        inputs={'prices': _quotes('1', '1', '2')},
        start=1,
        end=3,
    )
    assert report['issues'][0]['blocking'] is blocking
    assert 'mapped receipt' in report['issues'][0]['message']


def test_same_wallet_and_effective_history_required_for_receipt_attribution() -> None:
    movements = [
        Movement('early', 1, ONE, None, _RECEIPT, 'interest', 'income'),
        Movement(
            'deposit', 2, ONE, _WALLET, _VAULT, 'deposit', 'principal_in',
            wrapped_asset='receipt', wrapped_amount=ONE,
        ),
        Movement('later', 3, ONE, None, _RECEIPT, 'interest', 'income'),
        Movement('other', 3, ONE, None, _RECEIPT._replace(location_label='second'),
                 'interest', 'income'),
    ]
    opening = Opening(positions={_WALLET: (ONE, ONE)}, pools={'receipt': 'ETH'})
    quotes = _quotes('1', '1', '1', '2')
    for exclude in (True, False):
        overrides = [
            {'ref': 'deposit', 'treatment': 'exclude', 'reason': 'omit'},
        ] if exclude else []
        report = replay(opening, movements, {'prices': quotes, 'overrides': overrides}, 1, 4)
        assert not report['issues']
        assert [leg['protocol'] for leg in report['journal'] if leg['category'] == 'interest'] == [
            '', '' if exclude else 'vault', '',
        ]


def test_first_change_includes_opening_receipts_and_same_time_deletions() -> None:
    def with_receipts(shares: int) -> Opening:
        return Opening(
            positions={_VAULT: (FVal(100), ONE)},
            receipts={_VAULT: ('shares', FVal(shares))},
        )

    prior = replay(with_receipts(10), [], {}, 1, 2)
    current = replay(with_receipts(50), [], {}, 1, 2)
    comparison = compare_revisions(1, prior, current)
    assert comparison['first_change'] == 'opening:0'
    assert comparison['changed_pools'] == comparison['changed_positions'] == 1
    assert comparison['positions'][0]['before_receipt_amount'] == '10'
    assert comparison['positions'][0]['after_receipt_amount'] == '50'

    legs = [Movement(ref, 1, ONE, None, _CASH, 'grant', 'income') for ref in ('old', 'keep')]
    comparison = compare_revisions(
        1, replay(Opening(), legs, {}, 1, 2), replay(Opening(), legs[1:], {}, 1, 2),
    )
    assert comparison['first_change'] == 'old'
    assert comparison['total_pnl'] == '-1'


def test_closing_totals_must_fit_opening_precision() -> None:
    with pytest.raises(InputError, match='closing carry'):
        replay(Opening(positions={_WALLET: (FVal('1e100'), FVal('1e100'))}), [], {}, 1, 2)
