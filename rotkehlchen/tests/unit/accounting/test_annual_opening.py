from typing import Final

import pytest

from rotkehlchen.accounting.annual.opening import number, read_opening
from rotkehlchen.constants.assets import A_WETH
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS

pytestmark = ANNUAL_CLOSE_MARKS

POSITIONS: Final = (
    'location,address,asset,amount,eur cost basis\r\n'
    'ethereum,0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c_aave-v3,ETH,2,4\r\n'
    'kraken,"A, B",ETH,1,4\r\n'
)
COSTS: Final = 'asset,avg cost,original avg cost,amount,depreciated\nETH,4,10,3,true\n'


def test_opening_controls(globaldb) -> None:
    opening = read_opening({'positions_csv': '\ufeff' + POSITIONS, 'costs_csv': COSTS}, None)
    assert opening.discrepancies == []
    assert opening.costs['ETH'].original == 10
    assert opening.costs['ETH'].depreciated is True
    assert opening.positions == {
        Bucket('ethereum', '0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c', 'aave-v3', 'ETH'): (
            FVal(2), FVal(4),
        ),
        Bucket('kraken', 'A, B', None, 'ETH'): (FVal(1), FVal(4)),
    }


@pytest.mark.parametrize(('identifier', 'native'), [
    (A_WETH.identifier, A_WETH.identifier),
    (A_WETH.identifier.lower(), A_WETH.identifier),
    ('legacy-wrapped-ether-symbol', 'legacy-wrapped-ether-symbol'),
])
def test_five_column_opening_preserves_native_custody(
        globaldb,
        identifier: str,
        native: str,
) -> None:
    opening = read_opening({
        'positions_csv': (
            'location,address,asset,amount,eur cost basis\n'
            f'ethereum,A,{identifier},3,4'
        ),
        'costs_csv': COSTS,
        'mappings': [{'asset': identifier, 'pool': 'ETH'}],
    }, None)
    assert not opening.discrepancies
    assert opening.positions == {Bucket('ethereum', 'A', None, native): (FVal(3), FVal(4))}
    assert opening.pool(native) == 'ETH'


@pytest.mark.parametrize('currency', ['EUR', 'eur', 'EuR'])
def test_cash_cannot_be_mapped_through_an_alias(globaldb, currency: str) -> None:
    """Mappings must be canonical before either an opening or a correction uses them."""
    for data in ({}, {
        'positions_csv': (
            'location,address,asset,amount,eur cost basis,pool\n'
            f'kraken,desk,{currency},3,4,ETH'
        ),
        'costs_csv': COSTS,
    }):
        with pytest.raises(InputError, match='EUR cash must remain separate'):
            read_opening(data | {'mappings': [{'asset': currency, 'pool': 'ETH'}]}, None)


def test_known_asset_mapping_applies_to_the_native_identifier(globaldb) -> None:
    opening = read_opening({
        'mappings': [{'asset': A_WETH.identifier.lower(), 'pool': 'ETH'}],
    }, None)
    assert opening.identifier(A_WETH.identifier.lower()) == A_WETH.identifier
    assert opening.pool(A_WETH.identifier) == 'ETH'
    with pytest.raises(InputError, match='Conflicting pools'):
        read_opening({'mappings': [
            {'asset': A_WETH.identifier.lower(), 'pool': 'ETH'},
            {'asset': A_WETH.identifier, 'pool': 'BTC'},
        ]}, None)


def test_opening_discrepancies(globaldb) -> None:
    assert read_opening({
        'positions_csv': POSITIONS,
        'costs_csv': COSTS.replace('3,true', '4,true'),
    }, None).discrepancies == [
        'ETH opening quantities differ: positions 3, schedule 4',
        'ETH opening values differ: positions 12, schedule 16 EUR',
    ]
    assert read_opening({
        'positions_csv': POSITIONS, 'costs_csv': COSTS.replace('ETH,4', 'ETH,5'),
    }, None).discrepancies == ['ETH opening values differ: positions 12, schedule 15 EUR']


@pytest.mark.parametrize('mapping_first', [True, False])
@pytest.mark.parametrize('other', [
    'ethereum,B,BTC,0,4,,ETH,,',
    'ethereum,B,ETH,1,4,vault,ETH,BTC,',
])
def test_receipt_shares_cannot_be_remapped_as_units(
        globaldb,
        mapping_first: bool,
        other: str,
) -> None:
    """Resolve mappings from every position before trusting any independent receipt amount."""
    shares = 'ethereum,A,ETH,2,4,vault,ETH,BTC,3'
    with pytest.raises(InputError, match='separate share count'):
        read_opening({
            'positions_csv': (
                'location,address,asset,amount,eur cost basis,protocol,pool,receipt_asset,'
                'receipt_amount\n' +
                '\n'.join((other, shares) if mapping_first else (shares, other))
            ),
            'costs_csv': COSTS,
        }, None)


@pytest.mark.parametrize('bad', [
    '-1', 'Infinity', 'NaN', '1e100000', '0.5x', '1_2', '1e-500', '', '0e200',
])
def test_opening_invalid_number(bad: str) -> None:
    with pytest.raises(InputError, match='non-negative decimal'):
        number(bad, 'quantity')


@pytest.mark.parametrize(('positions', 'costs', 'error'), [
    (POSITIONS, '', 'both opening files'),
    (POSITIONS + 'kraken,"A, B",ETH,1,4', COSTS, 'Duplicate opening position'),
    (POSITIONS, COSTS + 'ETH,4,10,3,true', 'Duplicate pool'),
    (POSITIONS, COSTS.replace('true', 'yes'), 'depreciation flag'),
    (POSITIONS, COSTS.replace('asset', 'symbol'), 'Missing columns'),
    (POSITIONS + 'kraken,"', COSTS, 'Invalid positions CSV'),
    (POSITIONS, COSTS.replace('ETH,', 'made-up-asset,'), 'Unknown opening asset'),
])
def test_invalid_opening(globaldb, positions: str, costs: str, error: str) -> None:
    with pytest.raises(InputError, match=error):
        read_opening({'positions_csv': positions, 'costs_csv': costs}, None)


def test_invalid_cash_and_cost_flags(globaldb) -> None:
    assert 'EUR cash must have unit cost one' in read_opening({
        'positions_csv': POSITIONS.replace('ETH', 'EUR'),
        'costs_csv': COSTS.replace('ETH', 'EUR'),
    }, None).discrepancies
    assert 'ETH depreciation flag and cost values disagree' in read_opening({
        'positions_csv': POSITIONS,
        'costs_csv': COSTS.replace('true', 'false'),
        'allow_opening_rounding': True,
    }, None).discrepancies


@pytest.mark.parametrize(('quantity', 'average', 'accepted'), [
    ('3.000001', '4', True),
    ('3.000004', '4', False),
    ('3', '4.001', True),
    ('3', '4.002', False),
    ('3', '4.000000000000001', True),
])
def test_rounding_is_opt_in_and_bounded(
        globaldb,
        quantity: str,
        average: str,
        accepted: bool,
) -> None:
    inputs = {
        'positions_csv': POSITIONS,
        'costs_csv': COSTS.replace('4,10,3,true', f'{average},10,{quantity},true'),
    }
    assert read_opening(inputs, None).discrepancies
    result = read_opening({**inputs, 'allow_opening_rounding': True}, None)
    if accepted:
        assert not result.discrepancies
        assert len(result.warnings) == 1
        assert 'Using positions 3 units, 12 EUR' in result.warnings[0]
        assert result.costs['ETH'].amount == 3
        assert result.costs['ETH'].average == 4
        assert result.costs['ETH'].original == 10
    else:
        assert result.discrepancies
        assert not result.warnings


def test_rounding_preserves_the_prior_flag(globaldb) -> None:
    assert read_opening({
        'positions_csv': POSITIONS,
        'costs_csv': COSTS.replace('4,10,3,true', '4,4.000000001,3,false'),
        'allow_opening_rounding': True,
    }, None).costs['ETH'].original == 4


def test_cost_mapping_row_cannot_drop_inventory(globaldb) -> None:
    with pytest.raises(InputError, match='Expected only asset and mapped to'):
        read_opening({
            'positions_csv': POSITIONS,
            'costs_csv': (
                'asset,avg cost,original avg cost,amount,depreciated,mapped to\n'
                'BTC,10,10,1,false,ETH'
            ),
        }, None)
