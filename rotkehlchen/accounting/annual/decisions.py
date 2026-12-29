"""Resolve book-specific choices independently of history event classification."""
from typing import TYPE_CHECKING, Any

from rotkehlchen.accounting.cost_basis.lots import serialize_quantity
from rotkehlchen.errors.misc import InputError

from .opening import csv_rows, number
from .quantities import adjust_units, value_at
from .types import OVERRIDE_TREATMENTS

if TYPE_CHECKING:
    from rotkehlchen.fval import FVal

    from .types import Movement


class Decisions:
    """Explicit decisions take precedence. Overlapping rules require a decision."""

    def __init__(self, inputs: dict[str, Any]) -> None:
        self.rules = inputs.get('rules', [])
        if any(rule['treatment'] == 'receipt_units' for rule in self.rules):
            raise InputError('Receipt units need an explicit event override')
        self.overrides = {entry['ref']: entry for entry in inputs.get('overrides', [])}
        self.fixed_refs: set[str] = set()
        if data := inputs.get('overrides_csv'):
            for line, row in csv_rows(data, {'ref', 'treatment', 'reason'}, 'overrides'):
                if (
                        not row['ref'].strip() or not row['reason'] or
                        row['treatment'] not in OVERRIDE_TREATMENTS
                ):
                    raise InputError(f'Invalid reference, treatment or reason in overrides row {line}')  # noqa: E501
                if row['ref'] in self.overrides:
                    raise InputError(f'Duplicate reference in overrides row {line}')
                self.overrides[row['ref']] = row
                self.fixed_refs.add(row['ref'])
        self.settlements = {entry['ref']: entry for entry in inputs.get('settlements', [])}
        self.invoices: list[dict[str, Any]] = []

    def add_payments(self, payments: dict[str, str]) -> None:
        """A matched receipt has exactly one source for its invoiced treatment."""
        for ref, reason in payments.items():
            if ref in self.overrides or ref in self.settlements:
                raise InputError(f'Payment {ref} conflicts with an override or settlement')
            self.overrides[ref] = {'treatment': 'invoiced', 'reason': reason}
            self.fixed_refs.add(ref)

    def resolve(self, leg: Movement) -> dict[str, str] | None:
        if (override := self.overrides.pop(leg.ref, None)) is not None:
            return override
        if leg.generated_profit or leg.category == 'provisional stream':
            return None  # Synthetic balances need an event-specific decision.
        matches = [
            rule for rule in self.rules if (
                rule['category'].casefold() == leg.category.casefold() and
                rule['contains'].casefold() in leg.notes.casefold()
            )
        ]
        if len(matches) > 1:
            raise InputError(f'Overlapping rules for {leg.ref}. Add an explicit decision.')
        return matches[0] if matches else None

    def reconcile(
            self,
            leg: Movement,
            decision: dict[str, str] | None,
            price: FVal | None,
    ) -> dict[str, str] | None:
        if (entry := self.settlements.pop(leg.ref, None)) is None:
            return decision
        if (
            leg.pair or
            (leg.source is not None and leg.destination is not None) or
            (decision is not None and decision['treatment'] in ('exclude', 'receipt_units'))
        ):
            raise InputError(f'Cannot attach an invoice to a transfer, trade or excluded leg {leg.ref}')  # noqa: E501
        booked = number(entry['booked_eur'], 'invoice EUR value')
        number(entry['amount'], 'invoice amount')
        if 'allocated_eur' in entry:
            if leg.destination is None:
                raise InputError('Only incoming payments can allocate part of an invoice.')
            booked = number(entry['allocated_eur'], 'invoice allocation')
        value = value_at(leg.amount, price) if price is not None else None
        self.invoices.append({
            **entry,
            'settlement_eur': serialize_quantity(value) if value is not None else None,
            'difference': (
                serialize_quantity(adjust_units(value, booked, remove=True))
                if value is not None else None
            ),
        })
        if leg.destination is not None:
            if entry['fee_booked'] or (
                decision is not None and decision['treatment'] not in ('invoiced', 'neutral')
            ):
                raise InputError(f'Incompatible treatment for invoiced receipt {leg.ref}')
            return decision or {'treatment': 'invoiced', 'reason': f'Invoice {entry["invoice"]}'}
        if entry['fee_booked']:
            if leg.category != 'fee' or leg.source is None or decision is not None:
                raise InputError(f'Expected an outgoing fee with no other decision for {leg.ref}')
            # The invoice already includes the expense. Preserve the disposal gain or loss.
            return {'treatment': 'payment', 'reason': f'Fee booked via {entry["invoice"]}'}
        return decision

    def check_references(self) -> None:
        if unmatched := self.overrides.keys() | self.settlements.keys():
            raise InputError(f'Unknown event references: {", ".join(sorted(unmatched))}')
