"""Read the two independent controls on an annual opening without creating history events."""
import csv
import re
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, field
from io import StringIO
from typing import TYPE_CHECKING, Any, Final

from eth_utils import is_hex_address, to_checksum_address

from rotkehlchen.accounting.annual.quantities import adjust_units
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.assets.asset import Asset
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_EUR
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.locations.chains import is_evm_or_evmlike_location
from rotkehlchen.locations.types import deserialize_location_identifier
from rotkehlchen.tasks.historical_balances import Bucket

from .export import COST_HEADER, POSITION_HEADER, unescape_csv_text

if TYPE_CHECKING:
    from collections.abc import Iterator


_HALF_CENT: Final = FVal('0.005')
_MAX_UNIT_GAP: Final = FVal('0.0001')
_RELATIVE_UNIT_GAP: Final = FVal('0.000001')


def custody_label(location: str, label: str | None) -> str | None:
    """Compare EVM addresses by identity, leaving exchange labels and other chains opaque."""
    if label and is_evm_or_evmlike_location(location) and is_hex_address(label):
        return to_checksum_address(label)
    return label or None


def number(value: str, name: str) -> FVal:
    """Bound precision and exponent before formatting a user-provided decimal."""
    if len(value) <= 160 and re.fullmatch(r'[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?', value):  # noqa: E501
        result = FVal(value)
        if isinstance(exponent := result.num.as_tuple().exponent, int) and (
                abs(exponent) <= 150 and result.num.adjusted() <= 150
        ):
            return result

    raise InputError(f'Expected a finite non-negative decimal for {name}')


def check_rollover(report: dict[str, Any]) -> None:
    """Keep approved totals representable under the opening CSV decimal limits."""
    for pool in report['pools']:
        for field_name in ('amount', 'avg_cost', 'original_avg_cost', 'carry', 'outstanding'):
            number(pool[field_name], f'{pool["asset"]} closing {field_name}')
    for snapshot in report.get('deferred_splits', ()):
        number(snapshot['amount'], 'deferred split amount')
        number(snapshot['rate'], 'deferred split rate')
    for position in report['positions']:
        number(position['amount'], 'closing position')
        if amount := position.get('receipt_amount'):
            number(amount, 'closing receipt amount')
    if (opening := read_opening({'pool_custody': report['pool_custody']}, report)).discrepancies:
        raise InputError(f'Cannot reopen the closing schedule: {opening.discrepancies[0]}')


_OPTIONAL_COLUMNS: Final = {
    'positions': {'protocol', 'pool', 'receipt_asset', 'receipt_amount', 'pooled', 'deferred_for'},
    'costs': {'carry', 'outstanding', 'mapped to'},
    'adjustments': {
        'pair', 'to_location', 'to_address', 'to_protocol', 'to_asset', 'after_ref', 'additional',
    },
}


def csv_rows(data: str, required: set[str], name: str) -> Iterator[tuple[int, dict[str, str]]]:
    try:
        reader = csv.DictReader(StringIO(data.removeprefix('\ufeff'), newline=''), strict=True)
        if not required.issubset(headers := reader.fieldnames or []):
            raise InputError(f'Missing columns in {name}: {", ".join(sorted(required.difference(headers)))}')  # noqa: E501
        if len(set(headers)) != len(headers):
            raise InputError(f'Duplicate columns in {name}')

        if name != 'Kusama' and set(headers) - required - _OPTIONAL_COLUMNS.get(name, set()):
            raise InputError(f'Unexpected columns in {name}. Remove unrelated data before saving.')

        for row in reader:
            checkpoint()
            if None in row or any(value is None for value in row.values()):
                raise InputError(f'Unexpected field count in {name} row {reader.line_num}')
            yield reader.line_num, {
                key: unescape_csv_text(value) if (
                    name == 'positions' and 'pool' in row and key in (
                        'address', 'protocol', 'asset', 'pool', 'receipt_asset',
                    )
                ) else value if key in ('ref', 'after_ref') else value.strip()
                for key, value in row.items()
            }
    except csv.Error as e:
        raise InputError(f'Invalid {name} CSV: {e}') from e


@dataclass(frozen=True)
class PriorCost:
    amount: FVal
    average: FVal
    original: FVal
    depreciated: bool
    carry: FVal | None = None
    outstanding: FVal | None = None


@dataclass
class Opening:
    positions: dict[Bucket, tuple[FVal, FVal]] = field(default_factory=dict)
    deferred: dict[Bucket, tuple[FVal, FVal]] = field(default_factory=dict)
    costs: dict[str, PriorCost] = field(default_factory=dict)
    pools: dict[str, str] = field(default_factory=dict)
    receipts: dict[Bucket, tuple[str, FVal | None]] = field(default_factory=dict)
    arrivals: dict[Bucket, int] = field(default_factory=dict)
    discrepancies: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    pooled_export: bool | None = False  # None for legacy schedules with ambiguous custody.

    def bind(self, asset: str, pool: str) -> None:
        if asset != pool and A_EUR.identifier in (asset.upper(), pool.upper()):
            raise InputError('EUR cash must remain separate from crypto assets')
        if self.pools.setdefault(asset, pool) != pool:
            raise InputError(f'Conflicting pools for {asset}')
        if self.pools.setdefault(pool, pool) != pool:
            raise InputError(f'Pool {pool} cannot itself be remapped')

    def pool(self, asset: str) -> str:
        return self.pools.get(asset, asset)

    def identifier(self, asset: str) -> str:
        if not asset:
            raise InputError('Asset identifier cannot be empty')
        if asset in self.pools:
            return asset
        try:
            return Asset(asset).check_existence(query_packaged_db=False).identifier
        except UnknownAsset as e:
            raise InputError(f'Unknown opening asset "{asset}". Map it to an asset identifier.') from e  # noqa: E501

    def _receipt(self, bucket: Bucket, asset: str, amount: str) -> None:
        """A missing share count on a named receipt denotes a mapped, rebasing unit."""
        if not asset and not amount:
            return
        if (
            not asset or not bucket.protocol or
            asset == bucket.asset or bucket not in self.positions
        ):
            raise InputError('Receipts need a distinct asset and an open protocol position')
        pool = self.pool(bucket.asset)
        if amount:
            if (shares := number(amount, 'receipt amount')) == ZERO:
                raise InputError('Non-unit receipt tokens need a positive, separate share count')
            self.receipts[bucket] = asset, shares
        else:
            self.bind(asset, pool)
            self.receipts[bucket] = asset, None

    def inherit_mappings(self, previous: dict[str, Any]) -> None:
        if (mappings := previous.get('effective_mappings')) is None:
            # Older pooled journals kept native identifiers on the opening entries.
            mappings = [
                {'asset': row['native_asset'], 'pool': row['asset']}
                for row in previous.get('journal', ())
                if row.get('treatment') == 'opening' and row.get('native_asset') != row['asset']
            ]
        for mapping in mappings:
            if mapping['asset'] not in self.pools:
                self.bind(mapping['asset'], mapping['pool'])

    def map_asset(self, asset: str, pool: str) -> None:
        try:
            pool = Asset(pool).check_existence(query_packaged_db=False).identifier
        except UnknownAsset as e:
            raise InputError(f'Unknown pool identifier {pool}') from e
        with suppress(UnknownAsset):  # A legacy CSV symbol can have no native identifier.
            asset = Asset(asset).check_existence(query_packaged_db=False).identifier
        self.bind(asset, pool)

    def effective_mappings(self) -> list[dict[str, str]]:
        return [
            {'asset': asset, 'pool': pool}
            for asset, pool in sorted(self.pools.items()) if asset != pool
        ]

    def _from_csv(self, positions: str, costs: str) -> None:
        has_mappings = False
        for index, row in csv_rows(
            costs, {'asset', 'avg cost', 'original avg cost', 'amount', 'depreciated'}, 'costs',
        ):
            if target := row.get('mapped to'):
                if not row['asset'] or any(
                    value for field, value in row.items() if field not in ('asset', 'mapped to')
                ):
                    raise InputError(f'Expected only asset and mapped to in costs row {index}')
                self.map_asset(unescape_csv_text(row['asset']), unescape_csv_text(target))
                has_mappings = True
                continue
            asset = self.identifier(
                unescape_csv_text(row['asset']) if 'carry' in row else row['asset'],
            )
            amount = number(row['amount'], f'costs row {index} amount')
            # A closed pool in an exported schedule keeps its historical name even if the
            # asset now maps to a different pool for new activity.
            pool = asset if amount == ZERO and 'carry' in row else self.pool(asset)
            if pool in self.costs or row['depreciated'].lower() not in ('true', 'false'):
                raise InputError(f'Duplicate pool or bad depreciation flag in costs row {index}')
            if ('carry' in row) != ('outstanding' in row):
                raise InputError('Supply both carry and outstanding in the closing schedule')
            self.costs[pool] = PriorCost(
                amount=amount,
                average=number(row['avg cost'], f'costs row {index} average'),
                original=number(row['original avg cost'], f'costs row {index} original average'),
                depreciated=row['depreciated'].lower() == 'true',
                carry=number(row['carry'], f'costs row {index} carry') if 'carry' in row else None,
                outstanding=(
                    number(row['outstanding'], f'costs row {index} outstanding')
                    if 'outstanding' in row else None
                ),
            )

        for index, row in csv_rows(
            positions, {'location', 'address', 'asset', 'amount', 'eur cost basis'}, 'positions',
        ):
            if row.get('pooled', '') not in ('', 'true', 'false'):
                raise InputError(f'Invalid pooled custody flag in positions row {index}')
            if row.get('pooled') == 'true':
                self.pooled_export = True
            elif (
                not row.get('pooled') and has_mappings and 'receipt_amount' in row and
                row.get('pool') == row['asset'] and self.pooled_export is False
            ):
                self.pooled_export = None
            if not row['location']:
                raise InputError(f'Missing location in positions row {index}')
            address, protocol = row['address'], row.get('protocol', '')
            if 'protocol' not in row and re.fullmatch(r'0x[0-9a-fA-F]{40}_.+', address):
                address, protocol = address.split('_', 1)

            asset = self.identifier(row['asset'])
            if row.get('pool'):
                self.bind(asset, self.identifier(row['pool']))

            location = (
                ASSET_MOVEMENT_TRANSIT_LOCATION
                if row['location'] == ASSET_MOVEMENT_TRANSIT_LOCATION else
                deserialize_location_identifier(row['location'])
            )
            bucket = Bucket(
                location=location,
                location_label=custody_label(location, address),
                protocol=protocol or None,
                asset=asset,
            )
            if bucket in self.positions or bucket in self.deferred:
                raise InputError(f'Duplicate opening position in row {index}')
            if child := row.get('deferred_for'):
                if (
                    (asset, child) != ('BCH', 'BSV') or row.get('pool') or
                    row.get('receipt_asset') or row.get('receipt_amount') or
                    (amount := number(row['amount'], 'deferred split amount')) == ZERO
                ):
                    raise InputError(f'Invalid deferred split in positions row {index}')
                self.deferred[bucket] = amount, number(row['eur cost basis'], 'split rate')
                continue
            if (amount := number(row['amount'], f'positions row {index} amount')) != ZERO:
                self.positions[bucket] = (
                    amount, number(row['eur cost basis'], f'positions row {index} unit cost'),
                )
            self._receipt(
                bucket,
                self.identifier(receipt) if (receipt := row.get('receipt_asset')) else '',
                row.get('receipt_amount', ''),
            )

        if not (self.positions or self.deferred or self.costs or has_mappings) and not (
            positions.removeprefix('\ufeff').strip() == POSITION_HEADER and
            costs.removeprefix('\ufeff').strip() == COST_HEADER
        ):
            raise InputError('Empty opening files. Omit both files for a zero opening.')

    def _from_previous(self, previous: dict[str, Any]) -> None:
        # Match cost_data.csv even for fully disposed pools. Only positions seed inventory.
        for row in previous['pools']:
            self.costs[row['asset']] = PriorCost(
                amount=FVal(row['amount']),
                average=FVal(row['avg_cost']),
                original=FVal(row['original_avg_cost']),
                depreciated=row['depreciated'],
                carry=FVal(row['carry']),
                outstanding=FVal(row['outstanding']),
            )

        for snapshot in previous.get('deferred_splits', ()):
            self.deferred[Bucket(**snapshot['bucket'])] = (
                FVal(snapshot['amount']), FVal(snapshot['rate']),
            )
        for row in previous['positions']:
            self.bind(row['asset'], row['pool'])
            bucket = Bucket(
                row['location'], custody_label(row['location'], row['address']),
                row['protocol'] or None, row['asset'],
            )
            self.positions[bucket] = (FVal(row['amount']), self.costs[row['pool']].average)
            if bucket.location == ASSET_MOVEMENT_TRANSIT_LOCATION and 'arrival_timestamp' in row:
                self.arrivals[bucket] = row['arrival_timestamp']
            self._receipt(bucket, row.get('receipt_asset', ''), row.get('receipt_amount', ''))

    def reconcile(self, allow_rounding: bool = False) -> None:
        # A later position can bind a previously independent receipt, even with zero units.
        for bucket, (asset, shares) in self.receipts.items():
            if shares is not None and self.pool(asset) == self.pool(bucket.asset):
                raise InputError('Non-unit receipt tokens need a positive, separate share count')

        quantities: defaultdict[str, FVal] = defaultdict(FVal)
        values: defaultdict[str, FVal] = defaultdict(FVal)
        for bucket, (amount, rate) in self.positions.items():
            if self.pool(bucket.asset) == A_EUR.identifier and rate != ONE:
                self.discrepancies.append('EUR cash must have unit cost one')
            pool = self.pool(bucket.asset)
            quantities[pool] = adjust_units(quantities[pool], amount)
            values[pool] += amount * rate

        for pool in sorted(quantities.keys() | self.costs.keys()):
            if (cost := self.costs.get(pool)) is None:
                self.discrepancies.append(f'Missing opening cost schedule for {pool}')
                continue
            unit_gap = abs(quantities[pool] - cost.amount)
            value_gap = abs(values[pool] - cost.amount * cost.average)
            if cost.carry is not None and cost.outstanding is not None and (
                unit_gap != ZERO or
                abs(cost.carry - values[pool]) > FVal('1e-18') or
                abs(cost.carry - cost.amount * cost.average) > FVal('1e-18') or
                abs(cost.carry + cost.outstanding - cost.amount * cost.original) > FVal('1e-18') or
                cost.depreciated != (cost.outstanding > ZERO)
            ):
                raise InputError(f'Exact closing totals disagree with the opening for {pool}')
            if (
                allow_rounding and cost.carry is None and pool != A_EUR.identifier and
                cost.amount > ZERO and
                unit_gap <= min(_MAX_UNIT_GAP, cost.amount * _RELATIVE_UNIT_GAP) and
                unit_gap * max(cost.average, cost.original) < _HALF_CENT and
                value_gap < _HALF_CENT and
                (cost.depreciated or abs(cost.original - cost.average) * cost.amount < _HALF_CENT)
            ) and (unit_gap != ZERO or value_gap > FVal('1e-18') or (
                not cost.depreciated and cost.original != cost.average
            )):
                self.warnings.append(
                    f'{pool} opening rounding accepted. Using positions {quantities[pool]} '
                    f'units, {values[pool]} EUR. Schedule {cost.amount} units, '
                    f'{cost.amount * cost.average} EUR, original average {cost.original}.',
                )
                average = values[pool] / quantities[pool]
                self.costs[pool] = cost = PriorCost(
                    amount=quantities[pool],
                    average=average,
                    original=cost.original if cost.depreciated else average,
                    depreciated=cost.depreciated,
                )
            if quantities[pool] != cost.amount:
                self.discrepancies.append(
                    f'{pool} opening quantities differ: positions {quantities[pool]}, schedule {cost.amount}',  # noqa: E501
                )
            if abs(values[pool] - cost.amount * cost.average) > FVal('1e-18'):
                self.discrepancies.append(
                    f'{pool} opening values differ: positions {values[pool]}, schedule {cost.amount * cost.average} EUR',  # noqa: E501
                )
            if pool == A_EUR.identifier and (cost.average != ONE or cost.original != ONE) and (
                    cost.amount != ZERO or cost.average != ZERO or cost.original != ZERO
            ):
                self.discrepancies.append('EUR cash cannot be written down or revalued')
            if cost.original < cost.average or cost.depreciated != (cost.original > cost.average):
                self.discrepancies.append(f'{pool} depreciation flag and cost values disagree')


def read_opening(inputs: dict[str, Any], previous: dict[str, Any] | None) -> Opening:
    opening = Opening()
    for item in inputs.get('mappings', []):
        opening.map_asset(item['asset'], item['pool'])
    if previous is not None:
        opening.inherit_mappings(previous)

    positions, costs = inputs.get('positions_csv'), inputs.get('costs_csv')
    if 'opening_change_reason' in inputs:
        reason = inputs['opening_change_reason']
        if (
            previous is None or 'parent_id' not in inputs or not positions or not costs or
            not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
        ):
            raise InputError('An adjusted opening needs a prior close, both files and a reason')
        opening._from_csv(positions, costs)
    elif previous is not None:
        if positions or costs:
            raise InputError('Cannot combine a prior close with opening files')
        if previous.get('pool_custody') and not inputs.get('pool_custody'):
            raise InputError('To split pooled positions back into native assets, import both opening files with native asset quantities.')  # noqa: E501
        opening._from_previous(previous)
    elif positions or costs:
        if not positions or not costs:
            raise InputError('Provide both opening files')
        opening._from_csv(positions, costs)

    if opening.pooled_export and not inputs.get('pool_custody'):
        raise InputError('Enable pooled custody or supply native quantities in the opening files.')
    opening.reconcile(allow_rounding=bool(positions and inputs.get('allow_opening_rounding')))
    return opening
