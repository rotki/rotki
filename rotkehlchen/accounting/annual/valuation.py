"""Price inputs and annual inventory valuation, independent of income recognition."""
from dataclasses import dataclass
from decimal import DecimalException, getcontext, localcontext
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.lots import serialize_quantity
from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_EUR
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.types import Timestamp

from .opening import csv_rows, number
from .quantities import adjust_units, value_at

if TYPE_CHECKING:
    from rotkehlchen.history.types import HistoricalPrice

    from .opening import PriorCost

_RELATIVE_TOLERANCE: Final = FVal('1e-70')


class Quote(NamedTuple):
    price: FVal | None
    source: str
    manual: bool = False


type Quotes = dict[tuple[str, int], Quote]


def manual_quotes(inputs: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep uploaded and individually entered quotes subject to the same duplicate checks."""
    prices = list(inputs.get('prices', []))
    if data := inputs.get('prices_csv'):
        for line, row in csv_rows(data, {'asset', 'timestamp', 'price', 'reason'}, 'prices'):
            if (
                not row['asset'] or not row['reason'] or
                not (timestamp := row['timestamp']).isascii() or not timestamp.isdigit() or
                len(timestamp) > 10
            ):
                raise InputError(f'Invalid asset, timestamp or reason in prices row {line}')
            prices.append({**row, 'timestamp': int(timestamp)})
    return prices


def load_quotes(keys: set[tuple[str, int]], prices: list[dict[str, Any]]) -> Quotes:
    """Freeze local historical quotes. No remote lookups or global price edits during replay."""
    quotes: Quotes = {}
    for entry in prices:
        key = (entry['asset'], entry['timestamp'])
        if key not in keys:
            raise InputError(f'Unused manual quote for {key[0]} at {key[1]}')
        if key in quotes or key[0] == A_EUR.identifier:
            raise InputError(f'Duplicate or invalid EUR quote for {key[0]} at {key[1]}')
        quotes[key] = Quote(
            number(entry['price'], 'price'), f'Manual: {entry["reason"]}', manual=True,
        )

    missing = []
    for key in sorted(keys.difference(quotes)):
        if key[0] == A_EUR.identifier:
            quotes[key] = Quote(ONE, 'EUR')
        else:
            missing.append(key)

    if missing:
        observations: dict[int, tuple[HistoricalPrice, ...]] = {}
        try:
            cached = PriceHistorian.get_cached_prices(
                assets_timestamp=[(Asset(asset), Timestamp(ts)) for asset, ts in missing],
                target_asset=A_EUR,
                max_seconds_distance=43200,
                observations=observations,
            )
        except UnknownAsset as e:
            raise InputError(
                f'Cannot price unknown asset {e.identifier}. Restore the asset or correct '
                f'the opening inventory before calculating the annual close.',
            ) from e
        except (DeserializationError, DecimalException) as e:
            raise InputError(
                'Invalid cached price. Correct the historical price or supply a manual quote.',
            ) from e
        for i, (key, price) in enumerate(zip(missing, cached, strict=True)):
            if price is not None and (
                    not price.price.num.is_finite() or abs(price.price.num.adjusted()) > 150 or
                    (len(observations[i]) > 1 and any(
                        not part.price.num.is_finite() or part.price <= ZERO or
                        abs(part.price.num.adjusted()) > 150 for part in observations[i]
                    ))
            ):
                raise InputError(
                    f'Invalid cached price for {key[0]} at {key[1]}. '
                    'Correct the historical price or supply a manual quote.',
                )
            if price is None or price.price <= ZERO:
                quotes[key] = Quote(None, '')
            else:
                source = f'{price.source.serialize()} at {price.timestamp}'
                if len(parts := observations[i]) == 2:
                    native, rate = parts
                    source = (
                        f'{source} ({native.price} {native.to_asset.identifier}) converted '
                        f'with {rate.source.serialize()} '
                        f'at {rate.timestamp} ({rate.price} EUR/{native.to_asset.identifier})'
                    )
                quotes[key] = Quote(price.price, source)
    return quotes


@dataclass(frozen=True)
class Valuation:
    """An opt-in lower-of-cost policy. Threshold is a fraction of current book value."""

    policy: str
    threshold: FVal

    def close(
            self,
            asset: str,
            amount: FVal,
            cost: FVal,
            outstanding: FVal,
            quote: Quote,
            prior: PriorCost | None = None,
    ) -> dict[str, Any]:
        loss = reversal = ZERO
        review: dict[str, str] = {}
        annual_reset = self.policy == 'annual_reset'
        if (
            self.policy in ('lower_of_cost', 'annual_reset') and
            amount > ZERO and
            quote.price is not None and
            asset != A_EUR.identifier
        ):
            difference = cost - value_at(amount, quote.price)
            if difference > ZERO and cost * self.threshold - difference <= cost * _RELATIVE_TOLERANCE:  # noqa: E501
                loss = difference
            elif difference < ZERO and not annual_reset:
                reversal = min(outstanding, -difference)
            elif (
                difference < ZERO and prior is not None and prior.depreciated and
                quote.price > prior.average
            ):
                recovered_rate = min(prior.original, quote.price)
                reversal = prior.amount * (recovered_rate - prior.average)
                # The prior-year formula weights new units at the current average. Its implied
                # carry and income can diverge after purchases or disposals. Never approve a gap.
                weighted = (
                    prior.amount * recovered_rate + (amount - prior.amount) * (cost / amount)
                )
                if (
                        abs(weighted - cost - reversal) > FVal('1e-18') or
                        reversal - outstanding > outstanding * _RELATIVE_TOLERANCE or
                        reversal + difference > cost * _RELATIVE_TOLERANCE
                ):
                    review = {
                        'weighted_carry': str(weighted),
                        'recovery_issue': (
                            f'{asset} prior-year recovery of {reversal} EUR implies a weighted '
                            f'carry of {weighted} EUR. Remaining write-down {outstanding} EUR, '
                            f'market increase {-difference} EUR. '
                            'Reconcile the change in holdings before approval.'
                        ),
                    }

        carry = cost if loss == reversal == ZERO else cost - loss + reversal
        remaining = loss if annual_reset else outstanding + loss - reversal
        original_cost = adjust_units(carry, remaining)
        return {
            **review,
            'asset': asset,
            'amount': serialize_quantity(amount),
            'cost': serialize_quantity(cost),
            'avg_cost': serialize_quantity(_unit_rate(carry, amount)),
            'original_avg_cost': serialize_quantity(_unit_rate(original_cost, amount)),
            'depreciated': remaining > ZERO,
            'outstanding': serialize_quantity(remaining),
            'price': serialize_quantity(quote.price) if quote.price is not None else None,
            'price_source': quote.source,
            'loss': str(loss),
            'reversal': str(reversal),
            'carry': serialize_quantity(carry),
        }


def _unit_rate(value: FVal, amount: FVal) -> FVal:
    """Keep enough digits for a surviving write-down smaller than the average's last place."""
    if amount == ZERO:
        return ZERO
    with localcontext(prec=max(getcontext().prec, len(value.num.as_tuple().digits))):
        return value / amount
