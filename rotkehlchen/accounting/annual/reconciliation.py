"""Reconcile frozen journal balances and compare independent revisions of a year."""
from collections import defaultdict
from itertools import zip_longest
from typing import Any, Final

from rotkehlchen.accounting.annual.quantities import adjust_units
from rotkehlchen.accounting.cost_basis.lots import serialize_quantity
from rotkehlchen.constants import ZERO
from rotkehlchen.fval import FVal

ROLL_FORWARD_FIELDS: Final = (
    'opening_amount', 'opening_cost', 'acquired_amount', 'acquired_cost',
    'disposed_amount', 'disposed_cost', 'event_pnl',
)
POOL_CHANGE_FIELDS: Final = (
    'amount', 'cost', 'loss', 'reversal', 'carry', 'outstanding', *ROLL_FORWARD_FIELDS,
)
OPENING_CHANGE_FIELDS: Final = ('amount', 'carry', 'outstanding')
POSITION_FIELDS: Final = ('pool', 'location', 'address', 'protocol', 'asset')
POSITION_VALUES: Final = ('amount', 'receipt_asset', 'receipt_amount', 'arrival_timestamp')
QUOTE_FIELDS: Final = ('price', 'price_source')
_ENTRY_FIELDS: Final = (
    'ref', 'timestamp', 'asset', 'source', 'destination', 'amount', 'category', 'treatment',
    'original_category', 'original_treatment', 'pair', 'stale_decision', 'source_keys',
    'source_details',
    'matched_ref', 'wrapped_asset', 'wrapped_amount', 'price', 'basis', 'proceeds', 'pnl',
    'balance', 'cost', 'mapped_receipt', 'receipt_protocol', 'receipt_underlying', 'receipt_delta',
)


def roll_forward(
        journal: list[dict[str, Any]],
        pools: list[dict[str, Any]],
) -> None:
    """Split changes in priced inventory by direction, preserving exact total consideration."""
    balances: dict[str, tuple[FVal, FVal]] = {}
    totals: defaultdict[str, dict[str, FVal]] = defaultdict(
        lambda: dict.fromkeys(ROLL_FORWARD_FIELDS, ZERO),
    )
    for row in journal:
        asset = row['asset']
        prior_amount, prior_cost = balances.get(asset, (ZERO, ZERO))
        amount, cost = FVal(row['balance']), FVal(row['cost'])
        balances[asset] = amount, cost
        summary = totals[asset]
        summary['event_pnl'] = adjust_units(summary['event_pnl'], FVal(row['pnl']))
        if row['treatment'] == 'opening':
            summary['opening_amount'] = amount
            summary['opening_cost'] = cost
        elif amount > prior_amount:
            summary['acquired_amount'] = adjust_units(
                summary['acquired_amount'], adjust_units(amount, prior_amount, remove=True),
            )
            summary['acquired_cost'] = adjust_units(
                summary['acquired_cost'], adjust_units(cost, prior_cost, remove=True),
            )
        elif amount < prior_amount:
            summary['disposed_amount'] = adjust_units(
                summary['disposed_amount'], adjust_units(prior_amount, amount, remove=True),
            )
            summary['disposed_cost'] = adjust_units(
                summary['disposed_cost'], adjust_units(prior_cost, cost, remove=True),
            )

    for pool in pools:
        pool.update({
            key: serialize_quantity(value) for key, value in totals[pool['asset']].items()
        })


def _first_change(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> str | None:
    """Compare in replay order, including insertions and deletions at either end."""
    for old, new in zip_longest(before, after):
        if old is None:
            assert new is not None
            return new['ref']
        if new is None or old['timestamp'] < new['timestamp']:
            return old['ref']
        if (
            old['timestamp'] == new['timestamp'] and old['ref'] != new['ref'] and
            all(item['ref'] != old['ref'] for item in after)
        ):
            return old['ref']
        if any(old.get(field) != new.get(field) for field in _ENTRY_FIELDS):
            return new['ref']
    return None


def _positions(rows: list[dict[str, Any]]) -> dict[tuple[str, ...], dict[str, str]]:
    return {
        tuple(row[key] for key in POSITION_FIELDS): {
            key: str(row.get(key, '')) for key in POSITION_VALUES
            if key != 'arrival_timestamp' or key in row
        } for row in rows
    }


def _position_changes(
        before: list[dict[str, Any]],
        after: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], set[str]]:
    earlier = _positions(before)
    later = _positions(after)
    positions = []
    affected = set()
    for identity in sorted(earlier.keys() | later.keys()):
        if earlier.get(identity) == later.get(identity):
            continue
        affected.add(identity[0])
        positions.append({
            **dict(zip(POSITION_FIELDS, identity, strict=True)),
            **{f'before_{k}': v for k, v in earlier.get(identity, {}).items()},
            **{f'after_{k}': v for k, v in later.get(identity, {}).items()},
        })

    return positions, affected


def _changes(
        before: list[dict[str, Any]],
        after: list[dict[str, Any]],
        key: str,
        fields: tuple[str, ...],
        affected: set[str],
) -> list[dict[str, str]]:
    old = {row[key]: row for row in before}
    new = {row[key]: row for row in after}
    changes = []
    for name in sorted(old.keys() | new.keys()):
        previous, current = old.get(name, {}), new.get(name, {})
        delta = {
            field: adjust_units(
                FVal(current.get(field, '0')), FVal(previous.get(field, '0')), remove=True,
            ) for field in fields
        }
        quotes = {}
        if fields == POOL_CHANGE_FIELDS and any(
            previous.get(key) != current.get(key) for key in QUOTE_FIELDS
        ):
            quotes = {
                f'{side}_{key}': entry.get(key) or ''
                for side, entry in (('before', previous), ('after', current))
                for key in QUOTE_FIELDS
            }
        if (
            previous and current and name not in affected and len(quotes) == 0 and
            all(value == ZERO for value in delta.values())
        ):
            continue
        changes.append({
            'kind': key,
            'name': name,
            'change': 'removed' if not current else 'added' if not previous else 'updated',
            **quotes,
            **{field: serialize_quantity(value) for field, value in delta.items()},
        })
    return changes


def _mapping_changes(
        before: dict[str, Any],
        mappings: list[dict[str, str]],
) -> dict[str, Any]:
    old = {item['asset']: item['pool'] for item in before.get('effective_mappings', ())}
    new = {item['asset']: item['pool'] for item in mappings}
    changes = [
        {'asset': name, 'before': old.get(name, name), 'after': new.get(name, name)}
        for name in sorted(old.keys() | new.keys()) if old.get(name) != new.get(name)
    ]
    return {'mappings': changes} if changes else {}


def compare_opening(
        identifier: int,
        previous: dict[str, Any],
        mappings: list[dict[str, str]],
        positions: list[dict[str, Any]],
        pools: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare the replacement inventory with the approved carry before current-year activity."""
    changes, affected = _position_changes(previous['positions'], positions)
    pool_changes = _changes(
        [pool for pool in previous['pools'] if FVal(pool['amount']) != ZERO],
        pools, 'asset', OPENING_CHANGE_FIELDS, affected,
    )
    carry = ZERO
    for row in pool_changes:
        carry = adjust_units(carry, FVal(row['carry']))
    return {
        'revision_id': identifier,
        **_mapping_changes(previous, mappings),
        'changed_pools': len(pool_changes),
        'changed_positions': len(changes),
        'changes': pool_changes,
        'positions': changes,
        'carry': serialize_quantity(carry),
    }


def _settlement_changes(
        before: dict[str, Any],
        after: dict[str, Any],
) -> list[dict[str, Any]]:
    old = {row['ref']: row for row in before.get('settlements', ())}
    new = {row['ref']: row for row in after.get('settlements', ())}
    return [
        {'ref': ref, **{
            f'{side}_{key}': value
            for side, entries in (('before', old), ('after', new))
            for key, value in entries.get(ref, {}).items() if key != 'ref'
        }}
        for ref in sorted(old.keys() | new.keys()) if old.get(ref) != new.get(ref)
    ]


def compare_revisions(
        identifier: int,
        before: dict[str, Any],
        after: dict[str, Any],
) -> dict[str, Any]:
    """Report signed changes to the earlier revision, including pools closed to zero."""
    positions, affected = _position_changes(before['positions'], after['positions'])
    pools = _changes(before['pools'], after['pools'], 'asset', POOL_CHANGE_FIELDS, affected)
    categories = _changes(before['categories'], after['categories'], 'category', ('pnl',), set())

    previous = {row['ref']: row for row in before['journal']}
    evidence = next((
        row['ref'] for row in after['journal']
        if (prior := previous.get(row['ref'])) is not None and any(
            row.get(key) != prior.get(key) for key in ('reason', 'notes', 'price_source')
        )
    ), None)
    return {
        'revision_id': identifier,
        **_mapping_changes(before, after.get('effective_mappings', [])),
        'first_change': _first_change(before['journal'], after['journal']),
        **({'first_evidence_change': evidence} if evidence else {}),
        **({'settlements': changes} if (changes := _settlement_changes(before, after)) else {}),
        'changed_pools': len(pools),
        'changed_categories': len(categories),
        'changed_positions': len(positions),
        'positions': positions,
        'changes': pools + categories,
        **{
            key: serialize_quantity(adjust_units(FVal(after[key]), FVal(before[key]), remove=True))
            for key in ('event_pnl', 'loss', 'reversal', 'total_pnl')
        },
    }
