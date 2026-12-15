from decimal import Decimal, DefaultContext, InvalidOperation, setcontext
from math import ceil, log10
from typing import Any, Final, Union

from rotkehlchen.errors.serialization import ConversionError

# Here even though we got __future__ annotations using FVal does not seem to work
AcceptableFValInitInput = Union[float, bytes, Decimal, int, str, 'FVal']
AcceptableFValOtherInput = Union[int, 'FVal']

DefaultContext.prec = ceil(log10(2 ** 256))  # support up to uint256 max value
setcontext(DefaultContext)

_ZERO_DECIMAL: Final = Decimal(0)
_DEFAULT_IS_CLOSE_MAX_DIFF: Final = Decimal('1e-6')
# Operators inline operand unwrapping (exact FVal/int checks before _evaluate_input) and
# object.__new__(FVal) allocation instead of calling _evaluate_input() / _from_decimal():
# those extra Python frame hops dominated FVal arithmetic hot paths.
_new_fval: Final = object.__new__


class FVal:
    """A value to represent numbers for financial applications. At the moment
    we use the python Decimal library but the abstraction will help us change the
    underlying implementation if needed.

    At the moment we do not allow any operations against floating points. Even though
    floating points could be converted to Decimals before each operation we will
    use this restriction to make sure floating point numbers are rooted from the codebase first.
    """

    __slots__ = ('num',)
    num: Decimal

    def __init__(self, data: AcceptableFValInitInput = 0):
        t = type(data)
        try:
            if t is str:
                self.num = _ZERO_DECIMAL if data == '0' else Decimal(data)  # type: ignore[arg-type]
            elif t is int:
                self.num = _ZERO_DECIMAL if data == 0 else Decimal(data)  # type: ignore[arg-type]
            elif t is Decimal:
                self.num = data  # type: ignore[assignment]
            elif t is FVal:
                self.num = data.num  # type: ignore[union-attr]
            elif t is float:
                self.num = Decimal(str(data))
            elif t is bytes:
                # assume it's an ascii string and try to decode the bytes to one
                self.num = Decimal(data.decode())  # type: ignore[union-attr]
            elif t is bool:
                # This elif has to come before the isinstance(int) check due to
                # https://stackoverflow.com/questions/37888620/comparing-boolean-and-int-using-isinstance
                raise ValueError('Invalid type bool for data given to FVal constructor')
            elif isinstance(data, float):
                self.num = Decimal(str(data))
            elif isinstance(data, bytes):
                self.num = Decimal(data.decode())
            elif isinstance(data, Decimal | int | str):
                self.num = Decimal(data)
            elif isinstance(data, FVal):
                self.num = data.num
            else:
                raise ValueError(f'Invalid type {t} of data given to FVal constructor')

        except InvalidOperation as e:
            raise ValueError(
                'Expected string, int, float, or Decimal to initialize an FVal.'
                f'Found {t}.',
            ) from e

    @classmethod
    def _from_decimal(cls, num: Decimal) -> FVal:
        """Wrap an already-final Decimal without re-running __init__'s type dispatch and
        its redundant Decimal() copy. The arithmetic operators below all produce a finished
        Decimal, so this is a safe, byte-identical fast path."""
        instance = _new_fval(cls)
        instance.num = num
        return instance

    def __str__(self) -> str:
        s = format(self.num.normalize(), 'f')
        return '0' if s == '-0' else s

    def __repr__(self) -> str:
        return f'FVal({self.num!s})'

    def __hash__(self) -> int:
        return hash(self.num)

    def __gt__(self, other: AcceptableFValOtherInput) -> bool:
        return self.num > (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501

    def __lt__(self, other: AcceptableFValOtherInput) -> bool:
        return self.num < (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501

    def __le__(self, other: AcceptableFValOtherInput) -> bool:
        return self.num <= (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501

    def __ge__(self, other: AcceptableFValOtherInput) -> bool:
        return self.num >= (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501

    def __eq__(self, other: object) -> bool:
        if type(other) is FVal:
            return self.num == other.num
        if type(other) is int:
            return self.num == other
        if isinstance(other, FVal):
            return self.num == other.num
        if isinstance(other, int):  # note: bool is an int subclass, matching prior behavior
            return self.num == other
        return False

    def __add__(self, other: AcceptableFValOtherInput) -> FVal:
        num = self.num + (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __sub__(self, other: AcceptableFValOtherInput) -> FVal:
        num = self.num - (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __mul__(self, other: AcceptableFValOtherInput) -> FVal:
        num = self.num * (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __truediv__(self, other: AcceptableFValOtherInput) -> FVal:
        num = self.num / (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __floordiv__(self, other: AcceptableFValOtherInput) -> FVal:
        num = self.num // (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __pow__(self, other: AcceptableFValOtherInput) -> FVal:
        num = self.num ** (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __radd__(self, other: AcceptableFValOtherInput) -> FVal:
        num = (other if type(other) is int else _evaluate_input(other)) + self.num
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __rsub__(self, other: AcceptableFValOtherInput) -> FVal:
        num = (other if type(other) is int else _evaluate_input(other)) - self.num
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __rmul__(self, other: AcceptableFValOtherInput) -> FVal:
        num = (other if type(other) is int else _evaluate_input(other)) * self.num
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __rtruediv__(self, other: AcceptableFValOtherInput) -> FVal:
        num = (other if type(other) is int else _evaluate_input(other)) / self.num
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __rfloordiv__(self, other: AcceptableFValOtherInput) -> FVal:
        num = (other if type(other) is int else _evaluate_input(other)) // self.num
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __mod__(self, other: AcceptableFValOtherInput) -> FVal:
        num = self.num % (other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other))  # noqa: E501
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __rmod__(self, other: AcceptableFValOtherInput) -> FVal:
        num = (other if type(other) is int else _evaluate_input(other)) % self.num
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __round__(self, ndigits: int) -> FVal:
        num = round(self.num, ndigits)
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def __float__(self) -> float:
        return float(self.num)

    # --- Unary operands

    def __neg__(self) -> FVal:
        instance = _new_fval(FVal)
        instance.num = -self.num
        return instance

    def __abs__(self) -> FVal:
        instance = _new_fval(FVal)
        instance.num = self.num.copy_abs()
        return instance

    # --- Other operations

    def fma(self, other: AcceptableFValOtherInput, third: AcceptableFValOtherInput) -> FVal:
        """
        Fused multiply-add. Return self*other+third with no rounding of the
        intermediate product self*other
        """
        evaluated_other = other.num if type(other) is FVal else other if type(other) is int else _evaluate_input(other)  # noqa: E501
        evaluated_third = third.num if type(third) is FVal else third if type(third) is int else _evaluate_input(third)  # noqa: E501
        num = self.num.fma(evaluated_other, evaluated_third)
        instance = _new_fval(FVal)
        instance.num = num
        return instance

    def to_percentage(self, precision: int = 4, with_perc_sign: bool = True) -> str:
        return f'{self.num * 100:.{precision}f}{"%" if with_perc_sign else ""}'

    def to_int(self, exact: bool) -> int:
        """
        Tries to convert to int, If `exact` is true then it will convert only if
        it is a whole decimal number; i.e.: if it has got nothing after the decimal point

        Raises:
            ConversionError: If exact was True but the FVal is actually not an exact integer.
        """
        if exact and self.num.to_integral_exact() != self.num:
            raise ConversionError(f'Tried to ask for exact int from {self.num}')
        return int(self.num)

    def is_close(self, other: AcceptableFValInitInput, max_diff: str = '1e-6') -> bool:
        max_diff_num = _DEFAULT_IS_CLOSE_MAX_DIFF if max_diff == '1e-6' else FVal(max_diff).num
        other_num = other.num if type(other) is FVal else FVal(other).num
        return (self.num - other_num).copy_abs() <= max_diff_num


def _evaluate_input(other: Any) -> Decimal | int:
    """Evaluate 'other' and return its Decimal representation"""
    if isinstance(other, FVal):
        return other.num
    if not isinstance(other, int):
        raise NotImplementedError(f'Expected either FVal or int. Got {type(other)}: {other}')
    # else
    return other
