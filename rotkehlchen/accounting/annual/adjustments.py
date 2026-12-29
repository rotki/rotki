"""Book-only additions. Corrections can replace excluded legs without editing shared history."""
import json
from collections import defaultdict
from hashlib import sha256
from typing import TYPE_CHECKING, Final

from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.errors.misc import InputError
from rotkehlchen.locations.types import deserialize_location_identifier
from rotkehlchen.tasks.historical_balances import Bucket

from .opening import csv_rows, custody_label, number
from .types import Movement

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.fval import FVal

    from .opening import Opening

_TREATMENTS: Final = {
    'in': ('income', 'neutral', 'swap_in'),
    'out': ('expense', 'payment', 'neutral', 'swap_out'),
    'transfer': ('transfer',),
}


def adjustments(data: str, opening: Opening) -> Iterator[Movement]:
    """Keep provenance for cash corrections, transfers and explicitly paired trades."""
    pairs: dict[str, int] = {}
    complete: set[str] = set()
    for line, row in csv_rows(data, {
        'timestamp', 'location', 'address', 'protocol', 'asset', 'amount',
        'direction', 'price', 'category', 'treatment', 'reason',
    }, 'adjustments'):
        digest = sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
        ref = f'adjustment:{digest}'
        direction, treatment = row['direction'], row['treatment']
        if (
            treatment not in _TREATMENTS.get(direction, ()) or
            not row['timestamp'].isascii() or not row['timestamp'].isdigit() or
            len(row['timestamp']) > 10 or
            not row['reason'] or not row['category'] or not row['location'] or
            (amount := number(row['amount'], ref)) == ZERO
        ):
            raise InputError(f'Invalid movement or missing reason in adjustments row {line}')

        timestamp = int(row['timestamp'])
        pair = row.get('pair', '')
        if bool(pair) != (treatment in ('swap_in', 'swap_out')) or pair in complete:
            raise InputError(f'Invalid trade pair in adjustments row {line}')
        if treatment == 'swap_out':
            if pair in pairs:
                raise InputError(f'Duplicate outgoing trade in adjustments row {line}')
            pairs[pair] = timestamp
        elif treatment == 'swap_in':
            if pairs.pop(pair, None) != timestamp:
                raise InputError(f'Expected an outgoing trade at the same time in adjustments row {line}')  # noqa: E501
            complete.add(pair)

        asset = opening.identifier(row['asset'])
        price = number(row['price'], ref) if row['price'] else None
        if opening.pool(asset) == 'EUR' and price is not None and price != ONE:
            raise InputError(f'Invalid EUR price in adjustments row {line}')
        bucket = Bucket(
            location=(location := deserialize_location_identifier(row['location'])),
            location_label=custody_label(location, row['address']),
            protocol=row['protocol'] or None,
            asset=asset,
        )
        destination = bucket if direction == 'in' else None
        if direction == 'transfer':
            if not row.get('to_location') or price is not None:
                raise InputError(f'Expected a destination and no price in adjustments row {line}')
            destination = Bucket(
                location=(location := deserialize_location_identifier(row['to_location'])),
                location_label=custody_label(location, row.get('to_address')),
                protocol=row.get('to_protocol') or None,
                asset=opening.identifier(row.get('to_asset') or asset),
            )
            if destination == bucket or opening.pool(destination.asset) != opening.pool(asset):
                raise InputError(f'Invalid transfer in adjustments row {line}')
        elif any(row.get(key) for key in ('to_asset', 'to_address', 'to_location', 'to_protocol')):
            raise InputError(f'Unexpected transfer fields in adjustments row {line}')
        if row.get('additional', '') not in ('', 'true', 'false'):
            raise InputError(f'Invalid additional flag in adjustments row {line}')
        yield Movement(
            ref=ref,
            additional=row.get('additional') == 'true',
            timestamp=timestamp,
            amount=amount,
            source=None if direction == 'in' else bucket,
            destination=destination,
            category=row['category'],
            treatment=treatment,
            notes=row['reason'],
            pair=f'adjustment-pair:{pair}' if pair else '',
            matched_ref=row.get('after_ref', ''),
            manual_price=price,
        )

    if pairs:
        raise InputError(f'Missing incoming trades for {", ".join(sorted(pairs))}')


def matches_split(
        leg: Movement,
        bucket: Bucket,
        split_credits: dict[tuple[Bucket, FVal], int],
) -> bool:
    """An exchange can distribute the forked asset after the split instant."""
    if (timestamp := split_credits.get((bucket, leg.amount))) is None:
        return False
    return leg.timestamp == timestamp or (
        leg.timestamp > timestamp and
        leg.category.casefold() in ('airdrop', 'split', 'chain split')
    )


def correction_conflicts(
        legs: list[Movement],
        corrections: list[Movement],
        excluded: set[str],
        imported: dict[str, str],
        opening: Opening,
        pool_custody: bool,
        split_credits: dict[tuple[Bucket, FVal], int],
) -> Iterator[tuple[str, str]]:
    """Index each posting once, even when many equal fills share the same second."""
    type Effect = tuple[int, Bucket, FVal, bool]

    def effects(leg: Movement) -> Iterator[Effect]:
        for outgoing, bucket in ((True, leg.source), (False, leg.destination)):
            if bucket is not None:
                yield (
                    leg.timestamp,
                    bucket._replace(asset=opening.pool(bucket.asset)) if pool_custody else bucket,
                    leg.amount, outgoing,
                )

    manual = {leg.ref for leg in corrections}
    effective = {leg.ref: leg for leg in legs if leg.ref in manual}
    corrections = [effective.get(leg.ref, leg) for leg in corrections]
    matches: dict[Effect, dict[str, None]] = {
        effect: {} for correction in corrections for effect in effects(correction)
    }
    for leg in legs:
        if leg.ref in manual:
            continue
        for effect in effects(leg):
            if (group := matches.get(effect)) is not None:
                group[leg.ref] = None

    replaced: set[str] = set()
    posted: dict[Effect, str] = {}
    for leg in corrections:
        if leg.ref in excluded:
            continue
        anchor = leg.matched_ref
        groups: list[dict[str, None]] = []
        matched = False
        for key in effects(leg):
            if group := matches[key]:
                groups.append(group)
                continue
            prior = posted.setdefault(key, leg.ref)
            if prior != leg.ref:
                if not matched and not leg.additional:
                    yield leg.ref, (
                        f'Correction duplicates {prior}. Remove it or confirm a separate '
                        'posting with additional=true.'
                    )
                matched = True
            elif leg.source is None and matches_split(leg, key[1], split_credits):
                matched = True
        if leg.ref in imported:
            groups.append({imported[leg.ref]: None})
        if groups:
            if leg.additional:
                if not all(anchor in group for group in groups):
                    raise InputError('An additional posting needs an exact match via after_ref.')
                continue
            candidate = anchor if anchor in groups[0] else next(iter(groups[0]))
            if (
                candidate in excluded and candidate not in replaced and
                (not anchor or anchor == candidate) and
                all(candidate in group and (anchor != '' or len(group) == 1) for group in groups)
            ):
                replaced.add(candidate)
            else:
                yield leg.ref, (
                    f'Correction duplicates {candidate}. Exclude one entry or '
                    'confirm a separate posting with after_ref and additional=true.'
                )
            continue

        if leg.additional and not matched:
            raise InputError('An additional posting needs a matching entry.')


def insert_adjustments(legs: list[Movement], corrections: list[Movement]) -> list[Movement]:
    """Follow a named leg or, without an anchor, the final leg of the same second."""
    anchors = {leg.ref: leg.timestamp for leg in legs}
    after: defaultdict[str, list[Movement]] = defaultdict(list)
    for entry in corrections:
        if entry.matched_ref and anchors.get(entry.matched_ref) != entry.timestamp:
            raise InputError(f'Unknown or mistimed adjustment anchor {entry.matched_ref}')
        after[entry.matched_ref].append(entry)

    merged = []
    for leg in legs:
        merged.append(leg)
        if linked := after.get(leg.ref):
            merged.extend(linked)
    merged.extend(after[''])
    merged.sort(key=lambda leg: leg.timestamp)
    return merged
