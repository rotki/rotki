import math
from decimal import Decimal, InvalidOperation
from enum import IntEnum, StrEnum

import pytest

from rotkehlchen.constants import ZERO
from rotkehlchen.errors.serialization import ConversionError
from rotkehlchen.fval import FVal
from rotkehlchen.utils.serialization import rlk_jsondumps


def test_simple_arithmetic():
    a = FVal(5.21)
    b = FVal(2.12)
    c = FVal(-23.124)
    d = FVal(5006337207657766294397)
    e = ZERO
    f = FVal('1.49298E+12')
    g = FVal('5.23267356186572e+8')
    FVal(b'0')

    assert a + b == FVal('7.33')
    assert a - b == FVal('3.09')
    assert a * b == FVal('11.0452')
    assert a / b == FVal('2.45754716981132075471698113207547169811320754716981132075471698113207547169811')  # noqa: E501
    assert a ** 3 == FVal('141.420761')
    assert a.fma(b, FVal('3.14')) == FVal('14.1852')
    assert c // b == FVal('-10')
    assert -a == FVal('-5.21')
    assert abs(a) == FVal('5.21')
    assert abs(c) == FVal('23.124')
    assert d == FVal('5006337207657766294397')
    assert e == FVal('0.0')
    assert f == FVal('1492980000000')
    assert g == FVal('523267356.186572')

    a += b
    assert a == FVal('7.33')

    # For the moment not allowing operations against floats
    with pytest.raises(NotImplementedError):
        _ = a + 5.23


def test_arithmetic_with_int():
    a = FVal(5.21)

    assert a - 2 == FVal('3.21')
    assert a + 2 == FVal('7.21')
    assert a * 2 == FVal('10.42')
    assert a / 2 == FVal('2.605')
    assert a ** 3 == FVal('141.420761')
    assert a // 2 == FVal('2')

    # and now the reverse operations
    assert 2 + a == FVal('7.21')
    assert 2 - a == FVal('-3.21')
    assert 2 * a == FVal('10.42')
    assert 2 / a == FVal('0.383877159309021113243761996161228406909788867562380038387715930902111324376200')  # noqa: E501
    assert 2 // a == FVal('0')


def test_comparison():
    a = FVal('1.348938409')
    b = FVal('0.123432434')
    c = FVal('1.348938410')
    d = FVal('1.348938409')

    assert a > b
    assert a >= b
    assert b < a
    assert b <= a
    assert c > a
    assert c >= a
    assert a < c
    assert a <= c
    assert a == d
    assert a <= d
    assert a >= d


def test_int_comparison():
    a = FVal('1.348938409')
    b = 1
    c = FVal('3.0')
    d = FVal('3')
    e = 3

    assert a > b
    assert a >= b
    assert b < a
    assert b <= a

    assert c >= d
    assert c <= d
    assert d <= c
    assert d >= c
    assert d == c

    assert c >= e
    assert c <= e
    assert e <= c
    assert e >= c
    assert e == c


def test_operators_preserve_decimal_value():
    """The arithmetic/unary operators wrap the result via the _from_decimal fast path.
    Pin that every result still equals the underlying raw Decimal operation, so the fast
    path can never silently diverge from constructing FVal from the Decimal result."""
    a, b = FVal('12.3456789'), FVal('0.98765')
    assert (a + b).num == a.num + b.num
    assert (a - b).num == a.num - b.num
    assert (a * b).num == a.num * b.num
    assert (a / b).num == a.num / b.num
    assert (a // b).num == a.num // b.num
    assert (a % b).num == a.num % b.num
    assert (a ** 2).num == a.num ** 2
    assert (-a).num == -a.num
    assert abs(-a).num == a.num
    assert round(a, 3).num == round(a.num, 3)
    # reflected operators
    assert (2 + b).num == 2 + b.num
    assert (2 - b).num == 2 - b.num
    assert (2 * b).num == 2 * b.num
    assert isinstance(a + b, FVal)  # results are real FVal instances


def test_comparisons_match_decimal():
    """The native comparisons must match the Decimal semantics they replaced."""
    a, b = FVal('1.0'), FVal('1.00')
    assert a == b  # numerically equal despite different scale
    assert a <= b
    assert a >= b
    assert not a < b
    assert not a > b
    assert FVal('2') > FVal('1')
    assert FVal('1') < FVal('2')
    assert FVal('2') == 2
    assert FVal('2') != 3
    assert FVal('2') != 'foo'  # non-numeric -> not equal, must not raise


def test_nan_comparison_contract():
    """A NaN never arises in practice (the decimal context traps the operations that would
    produce one, and nothing constructs FVal('nan')), but pin the contract anyway: equality
    returns False (standard IEEE behavior, and safe for dict/set membership), while ordering
    raises InvalidOperation exactly like the previous compare_signal-based implementation."""
    nan = FVal('nan')
    assert nan.num.is_nan()
    assert (nan == FVal(1)) is False
    assert (nan == 1) is False
    assert (FVal(1) == nan) is False
    for bad in (lambda: nan > FVal(1), lambda: nan < FVal(1), lambda: nan >= FVal(1)):
        with pytest.raises(InvalidOperation):
            bad()


def test_representation():
    a = FVal(2.01)
    b = FVal('2.01')
    assert a == b

    a = FVal(2.00)
    b = FVal('2.0')
    c = FVal(2)
    assert a == b
    assert b == c


def test_encoding():
    data = {'a': math.pi, 'b': 5, 'c': 'foo', 'd': '5.42323143', 'e': {'u1': '3.221'},
            'f': [2.1, 'boo', 3, '4.2324']}
    strdata = rlk_jsondumps(data)
    # stupid test, as it will fail if different python version is used. Should just
    # have used decoding again to make sure they are the same but was lazy
    assert strdata == (
        '{"a": 3.141592653589793, "b": 5, "c": "foo", "d": "5.42323143", '
        '"e": {"u1": "3.221"}, "f": [2.1, "boo", 3, "4.2324"]}'
    )


def test_conversion():
    a = 2.0123
    b = FVal('2.0123')
    c = float(b)
    d = FVal('3.0')
    assert a == c
    assert d.to_int(exact=True) == 3
    with pytest.raises(ConversionError):
        b.to_int(exact=True)


def test_to_percentage():
    assert FVal('0.5').to_percentage() == '50.0000%'
    assert FVal('0.5').to_percentage(with_perc_sign=False) == '50.0000'
    assert FVal('0.2345').to_percentage() == '23.4500%'
    assert FVal('0.2345').to_percentage(precision=2) == '23.45%'
    assert FVal('0.2345').to_percentage(precision=0) == '23%'
    assert FVal('0.5324').to_percentage(precision=1, with_perc_sign=False) == '53.2'
    assert FVal('0.2345').to_percentage(precision=0, with_perc_sign=False) == '23'
    assert FVal('1.5321').to_percentage() == '153.2100%'


def test_initialize_with_bool_fails():
    """
    Test that initializing with a bool fails

    Essentially due to the following:
    https://stackoverflow.com/questions/37888620/comparing-boolean-and-int-using-isinstance

    I realized isinstance(True, int) == True which lead to fval being also initializable
    with booleans. This test is here to make sure this does not happen anymore
    """

    with pytest.raises(ValueError):
        FVal(True)
    with pytest.raises(ValueError):
        FVal(False)


def test_calculations_with_large_values():
    assert str(
        FVal(115792089237316195423570985008687907853269984665640564034996606767801203425279) /
        FVal(10) ** 18,
    ) == '115792089237316195423570985008687907853269984665640564034996.606767801203425279'
    assert str(FVal(2) ** 256) == '115792089237316195423570985008687907853269984665640564039457584007913129639936'  # noqa: E501
    assert FVal(
        115792089237316195423570985008687907853269984665640564039457584007913129639936,
    ) + 1 == FVal(115792089237316195423570985008687907853269984665640564039457584007913129639937)


def test_fval_subclasses_bool_and_edge_cases():
    """Verify fast-path dispatch preserves subclass, bool, str, fma, and is_close semantics."""
    class MyIntEnum(IntEnum):
        TWO = 2

    class MyDecimal(Decimal):
        pass

    class MyStrEnum(StrEnum):
        TWO_FIVE = '2.5'

    class MyFloat(float):
        pass

    class MyBytes(bytes):
        pass

    assert FVal() == ZERO
    assert FVal(0) == ZERO
    assert FVal('0') == ZERO
    assert FVal(Decimal('1.25')) == FVal('1.25')
    assert FVal(FVal('1.25')) == FVal('1.25')

    # Subclasses fall through to isinstance branches
    assert FVal(MyIntEnum.TWO) == FVal(2)
    dec_val = FVal(MyDecimal('1.5'))
    assert dec_val == FVal('1.5')
    assert type(dec_val.num) is Decimal
    assert FVal(MyStrEnum.TWO_FIVE) == FVal('2.5')
    assert FVal(MyFloat(1.25)) == FVal('1.25')
    assert FVal(MyBytes(b'3.5')) == FVal('3.5')

    # IntEnum in arithmetic and comparisons
    assert FVal(1) + MyIntEnum.TWO == FVal(3)
    assert MyIntEnum.TWO + FVal(1) == FVal(3)
    assert FVal(2) == MyIntEnum.TWO
    assert FVal(3) > MyIntEnum.TWO

    # bool equality preserved (while bool construction remains rejected)
    assert FVal(1) == True  # noqa: E712
    assert FVal(0) == False  # noqa: E712
    assert FVal(2) != True  # noqa: E712

    # __str__ zero fast path and negative subnormal underflow
    for val in (FVal(0), FVal('-0'), FVal('0.000'), FVal('-0.000'), FVal('-1E-10000000')):
        assert str(val) == '0'

    # fma returns an FVal instance and works with FVal and int inputs
    fma_res = FVal('2.5').fma(FVal('4'), 1)
    assert type(fma_res) is FVal
    assert fma_res == FVal('11')
    with pytest.raises(NotImplementedError):
        FVal('2.5').fma(1.5, 1)

    # is_close default and custom tolerance
    assert FVal('1.0000005').is_close(FVal('1.0'))
    assert not FVal('1.000002').is_close(FVal('1.0'))
    assert FVal('1.005').is_close('1.0', max_diff='1e-2')
    assert FVal('1.0000005').is_close(1)
