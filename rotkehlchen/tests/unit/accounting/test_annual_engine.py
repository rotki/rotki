from typing import TYPE_CHECKING, Final
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.annual.engine import replay
from rotkehlchen.accounting.annual.opening import Opening, PriorCost, read_opening
from rotkehlchen.accounting.annual.types import Movement
from rotkehlchen.accounting.annual.valuation import load_quotes
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_EUR, A_USD, A_USDC
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.types import Price, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset

WALLET: Final = Bucket('ethereum', 'A', None, 'ETH')
OTHER: Final = Bucket('ethereum', 'B', None, 'ETH')
CASH: Final = Bucket('kraken', 'exchange', None, 'EUR')


def _price(timestamp: int, price: str) -> dict[str, str | int]:
    return {'timestamp': timestamp, 'asset': 'ETH', 'price': price, 'reason': 'statement'}


def test_moving_average_and_rollover(globaldb) -> None:
    report = replay(
        opening=Opening(positions={WALLET: (FVal(2), FVal(4))}),
        movements=[
            Movement('a', 1, ONE, None, OTHER, 'purchase', 'neutral'),
            Movement('b', 2, ONE, WALLET, WALLET._replace(protocol='aave-v3'), 'move', 'transfer'),
            Movement('c', 3, ONE, OTHER, None, 'payment', 'payment'),
            Movement('d', 4, ONE, None, OTHER, 'purchase', 'neutral'),
        ],
        inputs={
            'prices': [_price(1, '22'), _price(3, '30'), _price(4, '34'), _price(5, '16')],
            'policy': 'lower_of_cost',
        },
        start=1,
        end=5,
    )
    assert report['issues'] == []
    assert [row['basis'] for row in report['journal']] == ['0', '0', '0', '10', '0']
    assert report['event_pnl'] == '20'
    assert report['loss'] == '6'
    assert report['total_pnl'] == '14'
    assert report['pools'][0]['carry'] == '48'
    assert report['pools'][0]['original_avg_cost'] == '18'
    assert len(report['positions']) == 3
    following = replay(
        opening=read_opening({}, report),
        movements=[],
        inputs={'policy': 'lower_of_cost', 'prices': [_price(7, '20')]},
        start=5,
        end=7,
    )
    assert following['event_pnl'] == '0'
    assert following['reversal'] == '6'
    assert following['pools'][0]['carry'] == '54'
    assert following['pools'][0]['depreciated'] is False
    assert following['positions'] == report['positions']


@pytest.mark.parametrize('bucket', [WALLET, CASH])
def test_annual_precision_across_cancellation_and_rollover(globaldb, bucket: Bucket) -> None:
    """The last small slice must survive a much larger debit and the next year's opening."""
    dust = FVal('1e-80')
    expected = '1.' + '0' * 79 + '1'
    report = replay(
        opening=Opening(),
        movements=[
            Movement('first', 1, ONE, None, bucket, 'purchase', 'neutral'),
            Movement('second', 2, dust, None, bucket, 'purchase', 'neutral'),
        ],
        inputs={'prices': [_price(t, '1') for t in (1, 2, 3)] if bucket == WALLET else []},
        start=1,
        end=3,
    )
    assert not report['issues']
    assert report['positions'][0]['amount'] == report['pools'][0]['amount'] == expected
    assert report['journal'][-1]['balance'] == expected
    assert report['pools'][0]['acquired_amount'] == expected
    following = replay(
        opening=read_opening({}, report),
        movements=[Movement('sale', 4, ONE, bucket, None, 'payment', 'payment')],
        inputs={'prices': [_price(t, '1') for t in (4, 5)] if bucket == WALLET else []},
        start=3,
        end=5,
    )
    assert not following['issues']
    assert following['positions'][0]['amount'] == str(dust)
    assert following['pools'][0]['carry'] == str(dust)


@pytest.mark.parametrize('treatment', ['payment', 'expense'])
def test_eur_face_value_survives_cancellation(treatment: str) -> None:
    """Cash paid at par cannot realize PnL, including the final digits of a wide balance."""
    amount = '1.' + '0' * 77 + '1'
    report = replay(
        opening=Opening(),
        movements=[
            Movement('cash', 1, FVal(amount), None, CASH, 'deposit', 'neutral'),
            Movement('used', 2, FVal(amount), CASH, None, 'settlement', treatment),
        ],
        inputs={},
        start=1,
        end=3,
    )
    assert not report['issues']
    entry = report['journal'][-1]
    assert report['event_pnl'] == report['total_pnl'] == (
        '0' if treatment == 'payment' else f'-{amount}'
    )
    assert entry['basis'] == amount
    assert entry['proceeds'] == (amount if treatment == 'payment' else '0')
    assert entry['pnl'] == report['pools'][0]['event_pnl'] == report['event_pnl']
    assert report['pools'][0]['acquired_cost'] == report['pools'][0]['disposed_cost'] == amount


@pytest.mark.parametrize('units', [1, 3])
def test_rollover_preserves_small_remaining_write_down(globaldb, units: int) -> None:
    """Do not lose the distinction between the two rates on the next opening."""
    rate = '100.' + '0' * 79 + '1'
    report = replay(
        opening=Opening(
            positions={WALLET: (FVal(units), FVal(100))},
            costs={'ETH': PriorCost(FVal(units), FVal(100), FVal(rate), True)},
        ),
        movements=[],
        inputs={'prices': [_price(2, '100')]},
        start=1,
        end=2,
    )
    assert not report['issues']
    assert report['pools'][0]['original_avg_cost'] == rate
    assert report['opening_costs'][0]['original_avg_cost'] == rate
    assert not (opening := read_opening({}, report)).discrepancies
    assert opening.costs['ETH'].outstanding == units * FVal('1e-80')


def test_parent_carries_exact_non_terminating_average() -> None:
    report = replay(
        opening=Opening(positions={WALLET: (ONE, ONE), OTHER: (FVal(2), FVal(0))}),
        movements=[],
        inputs={'prices': [_price(2, '10')]},
        start=1,
        end=2,
    )
    assert FVal(report['pools'][0]['avg_cost']) * 3 != ONE
    for year in range(2, 5):
        report = replay(
            opening=read_opening({}, report),
            movements=[],
            inputs={'prices': [_price(year + 1, '10')]},
            start=year,
            end=year + 1,
        )
        assert report['pools'][0]['carry'] == '1'
        assert report['journal'][-1]['cost'] == '1'
        assert report['event_pnl'] == '0'
        assert report['issues'] == []


@pytest.mark.parametrize(('quantity', 'reversal', 'carry'), [('1', '2', '22'), ('2', '0', '12')])
def test_recovery_after_sale(globaldb, quantity: str, reversal: str, carry: str) -> None:
    report = replay(
        opening=Opening(
            positions={WALLET: (FVal(2), FVal(8))},
            costs={'ETH': PriorCost(FVal(2), FVal(8), FVal(10), True)},
        ),
        movements=[
            Movement('a', 1, FVal(quantity), WALLET, None, 'sale', 'payment'),
            Movement('b', 2, ONE, None, WALLET, 'purchase', 'neutral'),
        ],
        inputs={'prices': [_price(1, '11'), _price(2, '12'), _price(3, '20')],
                'policy': 'lower_of_cost'},
        start=1,
        end=3,
    )
    assert report['reversal'] == reversal
    assert report['pools'][0]['carry'] == carry
    assert report['pools'][0]['depreciated'] is False


@pytest.mark.parametrize(('price', 'loss'), [('95', '5'), ('95.01', '0'), ('0', '100')])
def test_threshold_and_zero_price(price: str, loss: str) -> None:
    report = replay(
        opening=Opening(positions={WALLET: (ONE, FVal(100))}),
        movements=[],
        inputs={'policy': 'lower_of_cost', 'prices': [_price(2, price)]},
        start=1,
        end=2,
    )
    assert report['issues'] == []
    assert report['loss'] == loss
    assert report['pools'][0]['price'] == price


@pytest.mark.parametrize('policy', ['lower_of_cost', 'annual_reset'])
def test_purchase_at_exact_threshold(policy: str) -> None:
    report = replay(
        opening=Opening(positions={CASH: (cash := FVal(400000), ONE)}),
        movements=[
            Movement('a', 1, cash, CASH, None, 'swap', 'swap_out', pair='trade'),
            Movement('b', 1, FVal(19), None, WALLET, 'swap', 'swap_in', pair='trade'),
        ],
        inputs={'policy': policy, 'prices': [_price(1, '22000'), _price(2, '20000')]},
        start=1,
        end=2,
    )
    assert report['issues'] == []
    assert report['journal'][-1]['cost'] == '400000'
    assert report['journal'][-1]['can_price'] is False
    assert report['loss'] == '20000'
    assert report['pools'][0]['carry'] == '380000'


@pytest.mark.parametrize(('policy', 'original', 'outstanding', 'recovery'), [
    ('annual_reset', '60', '20', '20'),
    ('lower_of_cost', '100', '60', '40'),
])
def test_consecutive_write_downs(
        policy: str,
        original: str,
        outstanding: str,
        recovery: str,
) -> None:
    first = replay(
        Opening(
            positions={WALLET: (ONE, FVal(60))},
            costs={'ETH': PriorCost(ONE, FVal(60), FVal(100), True)},
        ), [], {'policy': policy, 'prices': [_price(2, '40')]}, 1, 2,
    )
    assert first['loss'] == '20'
    assert first['pools'][0]['carry'] == '40'
    assert first['pools'][0]['outstanding'] == outstanding
    assert first['pools'][0]['original_avg_cost'] == original
    second = replay(
        read_opening({}, first), [], {'policy': policy, 'prices': [_price(3, '80')]}, 2, 3,
    )
    assert second['issues'] == []
    assert second['reversal'] == recovery
    assert second['pools'][0]['depreciated'] is (policy == 'lower_of_cost')


@pytest.mark.parametrize('purchase', [True, False])
def test_annual_reset_unbalanced_recovery(purchase: bool) -> None:
    leg = (
        Movement('a', 1, ONE, None, WALLET, 'purchase', 'neutral') if purchase else
        Movement('a', 1, ONE, WALLET, None, 'sale', 'payment')
    )
    report = replay(
        Opening(
            positions={WALLET: (FVal(2), FVal(5))},
            costs={'ETH': PriorCost(FVal(2), FVal(5), FVal(10), True)},
        ), [leg], {'policy': 'annual_reset', 'prices': [_price(1, '11'), _price(2, '10')]}, 1, 2,
    )
    assert report['reversal'] == '10'
    assert report['issues'][0]['blocking']
    assert 'Reconcile the change in holdings' in report['issues'][0]['message']


def test_same_timestamp_swap_and_fee() -> None:
    report = replay(
        opening=Opening(positions={WALLET: (ONE, FVal(10))}),
        movements=[
            Movement('a', 1, ONE, None, WALLET, 'interest', 'income'),
            Movement('b', 1, ONE, WALLET, None, 'swap', 'swap_out', pair='t'),
            Movement('c', 1, FVal(40), None, CASH, 'swap', 'swap_in', pair='t'),
            Movement('d', 1, ONE, CASH, None, 'fee', 'expense'),
        ],
        inputs={'prices': [_price(1, '30'), _price(2, '10')]},
        start=1,
        end=2,
    )
    assert report['issues'] == []
    assert [row['pnl'] for row in report['journal']] == ['0', '30', '20', '0', '-1']
    assert report['total_pnl'] == '49'
    assert report['loss'] == '0'
    assert [(row['asset'], row['carry']) for row in report['pools']] == [
        ('ETH', '20'), ('EUR', '39'),
    ]


def test_decisions_change_income_without_repricing() -> None:
    legs = [Movement('receipt', 1, ONE, None, CASH, 'receipt', 'review')]
    assert replay(Opening(), legs, {}, 1, 2)['issues'] == [{
        'ref': 'receipt', 'message': 'Classify unexplained receipt of 1 EUR.', 'blocking': True,
        'value_eur': '1',
    }]
    for treatment, expected in (('grant', '1'), ('invoiced', '0')):
        report = replay(Opening(), legs, {'overrides': [
            {'ref': 'receipt', 'treatment': treatment, 'reason': 'payment advice'},
        ]}, 1, 2)
        assert report['issues'] == []
        assert report['journal'][0]['reason'] == 'payment advice'
        assert report['event_pnl'] == expected
        assert report['pools'][0]['carry'] == '1'

    with pytest.raises(InputError, match='Unknown event references'):
        replay(Opening(), legs, {'overrides': [{'ref': 'missing'}]}, 1, 2)


def test_unexplained_receipts_ranked_and_roll_forward() -> None:
    report = replay(
        opening=Opening(positions={WALLET: (ONE, FVal(20))}),
        movements=[
            Movement('first', 1, ONE, None, WALLET, 'receipt', 'review'),
            Movement('second', 2, FVal(3), None, WALLET, 'receipt', 'review'),
            Movement('spend', 2, ONE, WALLET, None, 'fee', 'expense'),
        ],
        inputs={'prices': [_price(1, '10'), _price(2, '5'), _price(3, '4')]},
        start=1,
        end=3,
    )
    assert [(item['ref'], item['value_eur']) for item in report['issues']] == [
        ('second', '15'), ('first', '10'),
    ]
    assert report['event_pnl'] == '-9'
    assert [report['pools'][0][field] for field in (
        'opening_amount', 'opening_cost', 'acquired_amount', 'acquired_cost',
        'disposed_amount', 'disposed_cost', 'amount', 'carry', 'event_pnl',
    )] == ['1', '20', '4', '25', '1', '9', '4', '36', '-9']


@pytest.mark.parametrize(('currency', 'oracle'), [
    (A_USD, HistoricalPriceOracle.DEFILLAMA),
    (A_USDC, HistoricalPriceOracle.COINBASE),
])
def test_cached_price_evidence_uses_observation_times(
        globaldb,
        currency: Asset,
        oracle: HistoricalPriceOracle,
) -> None:
    """Direct and cross rates retain the source timestamps within the event's price window."""
    ts = Timestamp(1704067200)
    key = ('ETH', ts)
    globaldb.add_historical_prices([
        HistoricalPrice(
            A_ETH, currency, oracle,
            Timestamp(ts + 11 * 3600), Price(FVal(20)),
        ),
        HistoricalPrice(
            currency, A_EUR, HistoricalPriceOracle.MANUAL,
            Timestamp(ts + 22 * 3600), Price(FVal('0.8')),
        ),
    ])
    assert load_quotes({key}, [])[key].price is None
    globaldb.add_historical_prices([HistoricalPrice(
        currency, A_EUR, HistoricalPriceOracle.MANUAL, Timestamp(ts + 60), Price(FVal('0.9')),
    )])
    quote = load_quotes({key}, [])[key]
    assert quote.price == FVal(18)
    assert f'{oracle.serialize()} at {ts + 11 * 3600} (20 {currency.identifier})' in quote.source
    assert f'manual at {ts + 60} (0.9 EUR/{currency.identifier})' in quote.source
    globaldb.add_historical_prices([HistoricalPrice(
        A_ETH, A_EUR, HistoricalPriceOracle.MANUAL, Timestamp(ts - 60), Price(FVal(19)),
    )])
    quote = load_quotes({key}, [])[key]
    assert quote.price == FVal(19) and quote.source == f'manual at {ts - 60}'
    assert quote.manual is False  # A cached manual oracle is not a user-supplied annual quote.
    assert (direct := PriceHistorian.get_cached_prices([(A_ETH, ts)], A_EUR, 43200)[0])
    assert direct.timestamp == ts


@pytest.mark.parametrize('price', ['Infinity', 'NaN', 'not-a-price'])
def test_bad_cache_does_not_pollute_annual_closing_prices(globaldb, price: str) -> None:
    """Bad cache entries fail explicitly and a valid annual quote bypasses them."""
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT INTO price_history(from_asset, to_asset, source_type, timestamp, price) '
            'VALUES(?, ?, ?, ?, ?)',
            ('ETH', 'EUR', HistoricalPriceOracle.MANUAL.serialize_for_db(), 2, price),
        )
    with pytest.raises(InputError, match='Invalid cached price'):
        replay(Opening(positions={WALLET: (ONE, ONE)}), [], {}, 1, 2)
    assert load_quotes({('ETH', 2)}, [_price(2, '4')])['ETH', 2].price == FVal(4)


def test_deleted_asset_in_saved_opening(globaldb) -> None:
    """An unavailable historical asset should not cause an internal error during rollover."""
    with pytest.raises(InputError, match='Restore the asset'):
        replay(
            Opening(positions={WALLET._replace(asset='deleted-custom-asset'): (ONE, ONE)}),
            [], {}, 1, 2,
        )


def test_missing_prices_and_shortfall() -> None:
    with patch('rotkehlchen.history.price.PriceHistorian.get_cached_prices', return_value=[
        None, None,
    ]):
        report = replay(Opening(), [
            Movement('gift', 1, ONE, None, WALLET, 'grant', 'income'),
            Movement('fee', 1, FVal(2), WALLET, None, 'fee', 'expense'),
        ], {}, 1, 2)
    assert report['journal'][0]['price'] is None
    assert 'Missing EUR quote' in report['issues'][0]['message']
    assert 'Negative ETH position' in report['issues'][1]['message']
    assert 'Insufficient ETH inventory' in report['issues'][2]['message']
    assert all(issue['blocking'] for issue in report['issues'])


def test_invoice_link_rules_and_overrides() -> None:
    invoice = {
        'invoice': 'test-1', 'date': '2024-01-02', 'currency': 'USD',
        'amount': '11', 'booked_eur': '9', 'fee_booked': False,
    }
    legs = [
        Movement(ref, 1, FVal(10), None, CASH, 'receipt', 'review', notes='Subscription')
        for ref in ('a', 'b')
    ]
    rule = {'category': 'receipt', 'contains': 'subscription',
            'treatment': 'invoiced', 'reason': 'Booked separately'}
    result = replay(Opening(), legs, {
        'rules': [rule],
        'overrides': [{'ref': 'b', 'treatment': 'donation', 'reason': 'Gift'}],
        'settlements': [invoice | {'ref': 'a'}],
    }, 1, 2)
    assert result['settlements'] == [{
        **invoice, 'ref': 'a', 'settlement_eur': '10', 'difference': '1',
    }]
    assert result['issues'] == []
    assert result['event_pnl'] == '10'
    assert result['pools'][0]['amount'] == '20'
    with pytest.raises(InputError, match='Overlapping rules for a'):
        replay(Opening(), legs, {'rules': [rule, rule]}, 1, 2)


def test_already_booked_fee() -> None:
    report = replay(
        opening=Opening(positions={WALLET: (ONE, FVal(8))}),
        movements=[Movement('a', 1, ONE, WALLET, None, 'fee', 'expense')],
        inputs={
            'prices': [_price(1, '10'), _price(2, '12')],
            'settlements': [{
                'invoice': 'test-2', 'ref': 'a', 'date': '2024-01-02',
                'currency': 'EUR', 'amount': '10', 'booked_eur': '10', 'fee_booked': True,
            }],
        },
        start=1,
        end=2,
    )
    assert report['event_pnl'] == '2'
    assert report['positions'] == []
    assert report['journal'][-1]['reason'] == 'Fee booked via test-2'


def test_adjustment_order_and_explicit_replacement(globaldb) -> None:
    corrections = (
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason\n'
        '1,ethereum,A,,ETH,1,in,4,refund,neutral,Corrected amount\n'
        '1,ethereum,A,,ETH,1,out,6,payment,payment,Invoice\n'
    )
    report = replay(
        opening=Opening(),
        movements=[Movement('a', 1, FVal(10), None, WALLET, 'receipt', 'review')],
        inputs={
            'prices': [_price(1, '10'), _price(2, '12')],
            'overrides': [{'ref': 'a', 'treatment': 'exclude', 'reason': 'Replaced'}],
            'adjustments_csv': corrections,
        },
        start=1,
        end=2,
    )
    assert report['issues'] == []
    assert report['positions'] == []
    assert report['event_pnl'] == '2'
    assert [row['category'] for row in report['journal']] == ['exclude', 'refund', 'payment']
    assert report['journal'][1]['ref'].startswith('adjustment:')
    assert report['journal'][1]['can_price'] is False
    with pytest.raises(InputError, match='Unused manual quote'):
        replay(Opening(), [], {'adjustments_csv': corrections, 'prices': [_price(1, '90')]}, 1, 2)
    with pytest.raises(InputError, match='Invalid movement'):
        replay(Opening(), [], {'adjustments_csv': corrections.replace('Invoice', '')}, 1, 2)


def test_incompatible_and_out_of_period() -> None:
    with pytest.raises(InputError, match='out-of-period'):
        replay(Opening(), [Movement('x', 2, ONE, CASH, None, 'fee', 'expense')], {}, 1, 2)
    with pytest.raises(InputError, match='Incompatible'):
        replay(Opening(), [Movement('x', 1, ONE, CASH, None, 'fee', 'expense')], {
            'overrides': [{'ref': 'x', 'treatment': 'grant', 'reason': 'wrong direction'}],
        }, 1, 2)


def test_euro_purchase_and_sale() -> None:
    report = replay(
        opening=Opening(positions={CASH: (FVal(100), ONE)}),
        movements=[
            Movement('a', 1, FVal(100), CASH, None, 'swap', 'swap_out', pair='t'),
            Movement('b', 1, ONE, None, WALLET, 'swap', 'swap_in', pair='t'),
            Movement('c', 2, ONE, WALLET, None, 'swap', 'swap_out', pair='s'),
            Movement('d', 2, FVal(120), None, CASH, 'swap', 'swap_in', pair='s'),
        ],
        inputs={'prices': [_price(1, '130'), _price(2, '131'), _price(3, '132')]},
        start=1,
        end=3,
    )
    payment, purchase = report['journal'][1:3]
    assert payment['basis'] == payment['proceeds'] == '100'
    assert purchase['basis'] == purchase['proceeds'] == '0'
    assert purchase['price'] == purchase['cost'] == '100'
    assert purchase['pnl'] == '0'
    assert report['journal'][-1]['pnl'] == '0'
    assert report['journal'][-2]['pnl'] == '20'
    assert report['journal'][-2]['proceeds'] == '120'
    assert {row['asset']: row['event_pnl'] for row in report['pools']} == {'ETH': '20', 'EUR': '0'}
    assert report['event_pnl'] == '20'


def test_linked_income_already_booked() -> None:
    report = replay(
        opening=Opening(),
        movements=[Movement('a', 1, ONE, None, WALLET, 'payment received', 'income')],
        inputs={
            'prices': [_price(1, '130'), _price(2, '120')],
            'settlements': [{
                'invoice': 'test-3', 'ref': 'a', 'date': '2024-01-02',
                'currency': 'EUR', 'amount': '100', 'booked_eur': '100', 'fee_booked': False,
            }],
        },
        start=1,
        end=2,
    )
    assert report['event_pnl'] == '0'
    assert report['settlements'][0]['difference'] == '30'
    assert report['journal'][0]['price'] == '130'
    assert report['journal'][0]['treatment'] == 'invoiced'


def test_unused_quote() -> None:
    with pytest.raises(InputError, match='Unused manual quote'):
        replay(Opening(), [Movement('a', 1, ONE, None, WALLET, 'grant', 'income')], {
            'prices': [_price(2, '90')],
        }, 1, 3)


def test_fully_disposed_pool_needs_no_quote() -> None:
    opening = Opening(costs={'ETH': PriorCost(ZERO, ZERO, ZERO, False, ZERO, ZERO)})
    with patch.object(PriceHistorian, 'get_cached_prices', side_effect=AssertionError):
        assert replay(opening, [], {}, 1, 2)['pools'] == []
    with pytest.raises(InputError, match='Unused manual quote for ETH at 2'):
        replay(opening, [], {'prices': [_price(2, '90')]}, 1, 2)

    report = replay(opening, [Movement('a', 1, ONE, None, WALLET, 'grant', 'income')], {
        'prices': [_price(1, '100'), _price(2, '90')], 'policy': 'lower_of_cost',
    }, 1, 2)
    assert report['loss'] == '10'
    assert report['total_pnl'] == '90'


def test_adjustment_identity_survives_reordering(globaldb) -> None:
    header = (
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason\n'
    )
    a = '1,kraken,A,,EUR,25,in,1,grant,income,First\n'
    b = '1,kraken,A,,EUR,40,in,1,grant,income,Second\n'
    initial = replay(Opening(), [], {'adjustments_csv': header + a + b}, 1, 2)
    result = replay(Opening(), [], {
        'adjustments_csv': header + b + a,
        'overrides': [{
            'ref': initial['journal'][0]['ref'], 'treatment': 'exclude', 'reason': 'Duplicate',
        }],
    }, 1, 2)
    assert result['event_pnl'] == '40'


@pytest.mark.parametrize(('policy', 'carry'), [('carry', '10'), ('market', '12')])
def test_same_pool_swap_policy(policy: str, carry: str) -> None:
    report = replay(
        opening=Opening(positions={WALLET: (ONE, FVal(10))}, pools={'wrapped': 'ETH'}),
        movements=[
            Movement('a', 1, ONE, WALLET, None, 'swap', 'swap_out', pair='t'),
            Movement('b', 1, FVal(2), None, OTHER._replace(asset='wrapped'), 'swap', 'swap_in',
                     pair='t'),
        ],
        inputs={'same_pool_swap': policy, 'prices': [_price(1, '6'), _price(2, '7')]},
        start=1,
        end=2,
    )
    assert report['event_pnl'] == ('2' if policy == 'market' else '0')
    if policy == 'market':
        warning, = report['issues']
        assert not warning['blocking'] and 'received consideration' in warning['message']
    else:
        assert report['issues'] == []
    assert report['pools'][0]['carry'] == carry


def test_protocol_principal_and_yield() -> None:
    vault = WALLET._replace(protocol='lender')
    report = replay(
        opening=Opening(
            positions={WALLET: (FVal(2), FVal(4)), vault: (ONE, FVal(4))},
            receipts={vault: ('shares', FVal('0.4'))},
        ),
        movements=[
            Movement(
                'in', 1, ONE, WALLET, vault, 'deposit', 'principal_in',
                wrapped_asset='shares', wrapped_amount=FVal('0.4'),
            ),
            Movement(
                'out', 2, FVal('2.5'), vault, WALLET, 'redeem', 'principal_out',
                wrapped_asset='shares', wrapped_amount=FVal('0.8'),
            ),
        ],
        inputs={'prices': [_price(2, '10')]},
        start=1,
        end=3,
    )
    assert report['issues'] == []
    assert [(row['ref'], row['amount'], row['wrapped_amount']) for row in report['journal']] == [
        ('opening:0', '2', None), ('opening:1', '1', '0.4'), ('in', '1', '0.4'),
        ('out', '2', '0.8'), ('out:yield', '0.5', None),
    ]
    assert report['event_pnl'] == '5'
    assert report['journal'][-1]['can_override'] is False
    assert report['journal'][-1]['can_price'] is True
    assert report['pools'][0]['carry'] == '17'
    assert report['positions'][0]['amount'] == '3.5'
    assert len(report['positions']) == 1


def test_protocol_withdrawal_without_principal() -> None:
    report = replay(
        opening=Opening(),
        movements=[Movement(
            'out', 1, ONE, WALLET._replace(protocol='vault'), WALLET, 'return', 'principal_out',
        )],
        inputs={'prices': [_price(1, '10')]},
        start=1,
        end=2,
    )
    assert report['event_pnl'] == '0'
    assert report['issues'][0]['message'] == 'No recorded principal for this protocol withdrawal.'


def test_mapped_interest_and_payment_from_lender() -> None:
    vault = WALLET._replace(protocol='vault')
    receipt = WALLET._replace(asset='receipt')
    report = replay(
        opening=Opening(
            positions={WALLET: (ONE, FVal(8))},
            pools={'receipt': 'ETH'},
        ),
        movements=[
            Movement(
                'in', 1, ONE, WALLET, vault, 'deposit', 'principal_in',
                wrapped_asset='receipt', wrapped_amount=ONE,
            ),
            Movement('bonus', 2, ONE, None, receipt, 'interest', 'income'),
            Movement('buy', 3, FVal(2), receipt, None, 'payment', 'payment'),
        ],
        inputs={'prices': [_price(2, '10'), _price(3, '12')]},
        start=1,
        end=4,
    )
    assert report['positions'] == []
    assert report['issues'] == []
    assert report['journal'][-1]['wrapped_asset'] == 'receipt'
    assert report['journal'][-2]['protocol'] == 'vault'
    assert report['event_pnl'] == '16'


@pytest.mark.parametrize(('quantity', 'receipt', 'error'), [
    ('80', '10', 'unrecovered principal'),
    ('110', '11', 'exceeds the recorded'),
    ('110', '9', ''),
    ('79', '8', 'unrecovered share'),
    ('80', '8', ''),
    ('110', '10', ''),
])
def test_vault_share_rollover(quantity: str, receipt: str, error: str) -> None:
    first = replay(
        opening=Opening(positions={WALLET: (FVal(100), ONE)}),
        movements=[Movement(
            'deposit', 1, FVal(100), WALLET, (vault := WALLET._replace(protocol='vault')),
            'deposit', 'principal_in', wrapped_asset='shares', wrapped_amount=FVal(10),
        )],
        inputs={'prices': [_price(1, '1'), _price(2, '1')]},
        start=1,
        end=2,
    )
    assert first['issues'] == []
    assert first['positions'][0]['receipt_amount'] == '10'
    second = replay(
        opening=read_opening({}, first),
        movements=[Movement(
            'withdraw', 2, FVal(quantity), vault, WALLET, 'redeem', 'principal_out',
            wrapped_asset='shares', wrapped_amount=FVal(receipt),
        )],
        inputs={'prices': [_price(2, '1'), _price(3, '1')]},
        start=2,
        end=3,
    )
    if error:
        assert error in second['issues'][0]['message']
        assert second['issues'][0]['blocking']
    else:
        assert second['issues'] == []
        if receipt == '9':
            assert second['positions'][0]['receipt_amount'] == '1'
            assert second['positions'][0]['amount'] == '10'
            assert second['event_pnl'] == '20'
        elif receipt == '8':
            assert second['positions'][0]['receipt_amount'] == '2'
            assert second['positions'][0]['amount'] == '20'
        else:
            assert len(second['positions']) == 1
            assert second['event_pnl'] == '10'


def test_lender_interest_carries_custody_to_next_year() -> None:
    first = replay(
        opening=Opening(positions={WALLET: (ONE, ONE)}, pools={'receipt': 'ETH'}),
        movements=[Movement(
            'deposit', 1, ONE, WALLET, WALLET._replace(protocol='vault'),
            'deposit', 'principal_in', wrapped_asset='receipt', wrapped_amount=ONE,
        )],
        inputs={'prices': [_price(1, '1'), _price(2, '1')]},
        start=1,
        end=2,
    )
    second = replay(
        opening=read_opening({}, first),
        movements=[Movement(
            'bonus', 2, ONE, None, WALLET._replace(asset='receipt'), 'interest', 'income',
        )],
        inputs={'prices': [_price(2, '2'), _price(3, '1')]},
        start=2,
        end=3,
    )
    assert second['issues'] == []
    assert second['event_pnl'] == '2'
    assert second['positions'] == [{**first['positions'][0], 'amount': '2'}]
    assert second['positions'][0]['protocol'] == 'vault'


def test_validator_exit_excess_principal() -> None:
    report = replay(
        opening=Opening(positions={(validator := WALLET._replace(protocol='eth2')): (FVal(33), ONE)}),  # noqa: E501
        movements=[Movement('exit', 1, FVal(32), validator, WALLET, 'validator exit', 'transfer')],
        inputs={'prices': [_price(1, '10'), _price(2, '10')]},
        start=1,
        end=2,
    )
    assert report['issues'] == [{
        'ref': 'exit', 'blocking': True,
        'message': 'Reconcile the validator exit with its recorded principal.',
    }]


def test_cash_adjustment_cannot_revalue_eur(globaldb) -> None:
    report = replay(
        opening=Opening(positions={CASH: (FVal(100), ONE)}),
        movements=[],
        inputs={'adjustments_csv': (
            'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,'
            'reason,pair\n'
            '1,kraken,exchange,,EUR,100,out,,sale,swap_out,Sold,deal\n'
            '1,kraken,exchange,,EUR,80,in,,sale,swap_in,Sold,deal\n'
        )},
        start=1,
        end=2,
    )
    assert 'EUR cash cannot be traded' in report['issues'][0]['message']
    assert report['issues'][0]['blocking']
    assert report['pools'][0]['avg_cost'] == '1'


def test_bulk_price_inputs() -> None:
    legs = [Movement('bonus', 1, ONE, None, WALLET, 'bonus', 'income')]
    inputs = {
        'prices_csv': 'asset,timestamp,price,reason\nETH,1,7.22,Payment receipt',
        'policy': 'lower_of_cost',
    }
    with patch('rotkehlchen.accounting.annual.valuation.PriceHistorian.get_cached_prices',
               return_value=[None]):
        report = replay(Opening(), legs, inputs, 1, 2)
    assert report['missing_prices'] == [{'asset': 'ETH', 'timestamp': 2}]
    assert report['event_pnl'] == '7.22'
    assert report['journal'][0]['price_source'] == 'Manual: Payment receipt'
    assert report['journal'][0]['can_price'] is False
    assert report['pools'][0]['can_price'] is True
    with pytest.raises(InputError, match='Duplicate or invalid'):
        replay(Opening(), legs, {**inputs, 'prices': [_price(1, '8')]}, 1, 2)
    with pytest.raises(InputError, match='reason in prices row 2'):
        replay(Opening(), legs, {'prices_csv': 'asset,timestamp,price,reason\nETH,1,0,'}, 1, 2)


def test_grouped_positions_keep_account_and_native_evidence() -> None:
    opening = Opening(positions={WALLET: (ONE, FVal(5))}, pools={'wrapped': 'ETH'})
    leg = Movement('out', 1, ONE, WALLET._replace(asset='wrapped'), None, 'fee', 'expense')
    inputs = {'prices': [_price(1, '12'), _price(2, '10')]}
    assert 'Negative wrapped' in replay(opening, [leg], inputs, 1, 2)['issues'][0]['message']
    report = replay(opening, [leg], {**inputs, 'pool_custody': True}, 1, 2)
    assert report['issues'] == []
    assert report['positions'] == []
    assert report['journal'][-1]['source']['asset'] == 'wrapped'
    assert report['event_pnl'] == '-5'
    with pytest.raises(InputError, match='split pooled positions'):
        read_opening({}, report)
    assert read_opening({'pool_custody': True}, report).positions == {}
    other = Movement('out', 1, ONE, OTHER._replace(asset='wrapped'), None, 'fee', 'expense')
    assert replay(opening, [other], {**inputs, 'pool_custody': True}, 1, 2)['issues']


def test_bulk_decisions_require_unique_references() -> None:
    movements = [Movement('x', 1, ONE, None, CASH, 'receipt', 'review')]
    inputs = {'overrides_csv': 'ref,treatment,reason\nx,invoiced,Already booked'}
    result = replay(Opening(), movements, inputs, 1, 2)
    assert not result['issues']
    assert result['journal'][0]['reason'] == 'Already booked'
    assert result['journal'][0]['can_override'] is False
    assert result['event_pnl'] == '0'
    with pytest.raises(InputError, match='Duplicate reference'):
        replay(Opening(), movements, {
            **inputs,
            'overrides': [{'ref': 'x', 'treatment': 'grant', 'reason': 'Conflicting claim'}],
        }, 1, 2)
    with pytest.raises(InputError, match='overrides row 2'):
        replay(Opening(), movements, {'overrides_csv': 'ref,treatment,reason\nx,none,'}, 1, 2)


def test_anchored_corrections_and_transfer(globaldb) -> None:
    movements = [
        Movement('old', 1, ONE, WALLET, None, 'conversion', 'review'),
        Movement('later', 1, ONE, CASH, None, 'fee', 'expense'),
    ]
    adjustments = (
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason,'
        'pair,after_ref,to_location,to_address,to_protocol,to_asset\n'
        '1,ethereum,A,vault,ETH,1,transfer,,exit,transfer,Redeem,,old,ethereum,A,,ETH\n'
        '1,ethereum,A,,ETH,1,out,,sale,swap_out,Sold,deal,old,,,,\n'
        '1,kraken,exchange,,EUR,8,in,,sale,swap_in,Sold,deal,old,,,,\n'
    )
    inputs = {
        'overrides_csv': 'ref,treatment,reason\nold,exclude,Replaced trade',
        'adjustments_csv': adjustments,
        'prices': [_price(1, '10'), _price(2, '12')],
    }
    opening = Opening(positions={WALLET._replace(protocol='vault'): (ONE, FVal(4))})
    report = replay(opening, movements, inputs, 1, 2)
    assert report['issues'] == []
    assert report['event_pnl'] == '3'
    assert report['positions'][0]['amount'] == '7'
    assert [row['treatment'] for row in report['journal']] == [
        'opening', 'exclude', 'transfer', 'swap_out', 'swap_in', 'expense',
    ]
    for before, after, issue in (
            ('deal,old', 'deal,unknown', 'mistimed'),
            ('swap_in,Sold,deal', 'swap_in,Sold,second', 'Expected an outgoing'),
            ('old,ethereum,A,,ETH', 'old,ethereum,A,,BTC', 'Invalid transfer'),
    ):
        with pytest.raises(InputError, match=issue):
            replay(opening, movements, {
                **inputs, 'adjustments_csv': adjustments.replace(before, after),
            }, 1, 2)


def test_crypto_disposal_belongs_to_outgoing_pool() -> None:
    report = replay(
        opening=Opening(positions={WALLET: (ONE, FVal(1000))}),
        movements=[
            Movement('a', 1, ONE, WALLET, None, 'sale', 'swap_out', pair='trade'),
            Movement('b', 1, FVal(2), None, OTHER._replace(asset='BTC'), 'buy', 'swap_in',
                     pair='trade'),
        ],
        inputs={'prices': [_price(1, '1500') | {'asset': 'BTC'}]},
        start=1,
        end=2,
    )
    assert report['issues'] == []
    _, sale, purchase = report['journal']
    assert sale['pair'] == purchase['pair'] == 'trade'
    assert sale['proceeds'] == purchase['cost'] == '3000'
    assert sale['pnl'] == report['total_pnl'] == '2000'
    assert purchase['pnl'] == purchase['basis'] == '0'


def test_basis_only_expenses_skip_market_queries() -> None:
    with patch.object(PriceHistorian, 'get_cached_prices') as cached:
        report = replay(
            opening=Opening(positions={WALLET: (FVal(3), FVal(20))}),
            movements=[
                Movement('fee', 1, ONE, WALLET, None, 'fee', 'expense'),
                Movement('other', 2, ONE, WALLET, None, 'unknown', 'review'),
                Movement('manual', 3, ONE, WALLET, None, 'fee', 'expense'),
            ],
            inputs={
                'overrides': [{'ref': 'other', 'treatment': 'expense', 'reason': 'Expense'}],
                'prices': [_price(3, '42'), _price(4, '100')],
            },
            start=1,
            end=4,
        )
    cached.assert_not_called()
    assert report['total_pnl'] == '-60'
    assert report['journal'][-1]['price'] == '42'
    assert report['issues'] == []


def test_invalid_conversion_components(globaldb) -> None:
    with globaldb.conn.write_ctx() as cursor:
        cursor.executemany(
            'INSERT INTO price_history(from_asset, to_asset, source_type, timestamp, price) '
            'VALUES(?, ?, ?, ?, ?)',
            [
                ('ETH', 'USD', HistoricalPriceOracle.DEFILLAMA.serialize_for_db(), 1, '-100'),
                ('USD', 'EUR', HistoricalPriceOracle.MANUAL.serialize_for_db(), 1, '-0.9'),
            ],
        )
    with pytest.raises(InputError, match='Invalid cached price'):
        load_quotes({('ETH', 1)}, [])
    assert load_quotes({('ETH', 1)}, [_price(1, '0')])['ETH', 1].price == ZERO
