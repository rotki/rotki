"""Year-bounded replay. No profile settings, historical balances or live lots are modified."""
import json
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.lots import serialize_quantity
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.bitcoin.bch.utils import force_address_to_legacy_address
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_EUR
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.forks import ASSET_FORKS, AssetFork, is_prefork_bch, pending_forks
from rotkehlchen.locations.constants import LOCATION_BITCOIN_CASH
from rotkehlchen.types import TimestampMS

from .adjustments import adjustments, correction_conflicts, insert_adjustments, matches_split
from .decisions import Decisions
from .lots import AnnualLots
from .opening import Opening, check_rollover, number, read_opening
from .principal import Receipts
from .quantities import adjust_units, net_pnl, sum_units, value_at
from .reconciliation import compare_opening, roll_forward
from .types import Movement
from .valuation import Quote, Quotes, Valuation, load_quotes, manual_quotes

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.tasks.historical_balances import Bucket


HISTORY_VERSION: Final = 9


class _PendingSwap(NamedTuple):
    movement: Movement
    basis: FVal
    released: FVal
    journal_index: int
    manual: bool


class AnnualJournal:
    """Track actual custody separately from pooled, moving-average book values."""

    def __init__(
            self,
            opening: Opening,
            prices: Quotes,
            same_pool_swap: str = 'carry',
            pool_custody: bool = False,
    ) -> None:
        self.same_pool_swap = same_pool_swap
        self.pool_custody = pool_custody
        self.opening = opening
        self.receipts = Receipts(opening, pool_custody)
        self.prices = prices
        self.lots = AnnualLots()
        self.arrivals: dict[Bucket, tuple[int, FVal]] = {}
        self.positions: defaultdict[Bucket, FVal] = defaultdict(FVal)
        self.native_positions: defaultdict[Bucket, FVal] | None = None
        self.derived_postings: list[Movement] | None = None
        self.deferred_splits: list[dict[str, Any]] = []
        self.ignored_children: set[str] = set()
        self.split_credits: dict[tuple[Bucket, FVal], int] = {}
        self.cash_addresses: dict[str, str] = {}
        self.outstanding: defaultdict[str, FVal] = defaultdict(FVal)
        self.journal: list[dict[str, Any]] = []
        self.issues: list[dict[str, Any]] = []
        self.categories: defaultdict[str, FVal] = defaultdict(FVal)
        self.swaps: dict[str, _PendingSwap] = {}
        self.missing_prices: set[tuple[str, int]] = set()
        self.csv_prices: set[tuple[str, int]] = set()
        self.fixed_decisions: set[str] = set()
        self.confirmed_splits: set[str] = set()

    def issue(self, ref: str, message: str) -> None:
        self.issues.append({'ref': ref, 'message': message, 'blocking': True})

    def _custody_key(self, bucket: Bucket | None) -> Bucket | None:
        if self.pool_custody and bucket is not None:
            return bucket._replace(asset=self.opening.pool(bucket.asset))
        return bucket

    def seed(self, start: int) -> None:
        for message in self.opening.discrepancies:
            self.issue('opening', message)
        for message in self.opening.warnings:
            self.issues.append({'ref': 'opening', 'message': message, 'blocking': False})
        for pool, prior in self.opening.costs.items():
            if prior.outstanding is not None:
                self.outstanding[pool] = prior.outstanding
            elif prior.depreciated:
                self.outstanding[pool] = prior.amount * max(ZERO, prior.original - prior.average)

        last_by_pool = {}
        for idx, (bucket, (amount, rate)) in enumerate(self.opening.positions.items()):
            if bucket in self.opening.arrivals:
                account = self._custody_key(bucket)
                assert account is not None
                self.arrivals[account] = self.opening.arrivals[bucket], amount
            receipt = self.opening.receipts.get(bucket)
            self.apply(Movement(
                ref=f'opening:{idx}',
                timestamp=start,
                amount=amount,
                source=None,
                destination=bucket,
                category='opening',
                treatment='opening',
                wrapped_asset=receipt[0] if receipt else '',
                wrapped_amount=receipt[1] if receipt else None,
            ), quote=Quote(rate, 'Opening inventory'))
            last_by_pool[self.opening.pool(bucket.asset)] = self.journal[-1]

        for pool, entry in last_by_pool.items():
            if (prior_cost := self.opening.costs.get(pool)) is not None and prior_cost.carry is not None:  # noqa: E501
                self.lots.restore_acb_totals(pool, prior_cost.amount, prior_cost.carry)
                entry['cost'] = serialize_quantity(prior_cost.carry)

    def prepare_splits(
            self,
            forks: list[AssetFork],
            legs: list[Movement],
            confirmed: set[str],
            previous: dict[str, Any] | None,
    ) -> None:
        """Use native holdings at the split even if the journal groups custody by pool."""
        self.confirmed_splits = confirmed
        if self.pool_custody:
            self.native_positions = defaultdict(FVal)
        if self.opening.pooled_export is not False or (previous and previous.get('pool_custody')):
            held = {self.opening.pool(bucket.asset) for bucket in self.opening.positions}
            mappings = self.opening.effective_mappings()
            if previous:
                mappings.extend(previous.get('effective_mappings', ()))
            for fork in forks:
                if any(
                    fork.parent in (mapping['asset'], mapping['pool']) and mapping['pool'] in held
                    for mapping in mappings
                ):
                    self.issue(
                        'opening', f'Supply native {fork.parent} holdings before the split.',
                    )
        if any(fork.child == 'BCH' for fork in forks):
            for leg in legs:
                if leg.bucket.location == LOCATION_BITCOIN_CASH and (
                    address := leg.bucket.location_label
                ):
                    self.cash_addresses[force_address_to_legacy_address(address)] = address

    def inherit_fork(self, fork: AssetFork) -> None:
        """Inherit the parent's moving average before any activity at the split instant."""
        for idx, (bucket, (units, rate)) in enumerate(self.opening.deferred.items()):
            if bucket.asset == fork.parent:
                self._credit_split(
                    fork, f'deferred-{idx}', fork.destination(bucket), units, rate,
                )
        positions = self.positions if self.native_positions is None else self.native_positions
        parent_pool = self.opening.pool(fork.parent)
        known_assets = {fork.parent}
        for constituent, units in positions.items():
            if units == ZERO or self.opening.pool(constituent.asset) != parent_pool:
                continue
            if units < ZERO:
                self.issue(f'fork:{fork.child}', 'Reconcile native holdings before the split.')
                return
            if constituent.asset not in known_assets:
                try:
                    Asset(constituent.asset).check_existence(query_packaged_db=False)
                    known_assets.add(constituent.asset)
                except UnknownAsset:
                    self.issue(
                        'opening', f'Supply native {fork.parent} holdings before the split.',
                    )
                    return

        for index, (source, target) in enumerate(fork.destinations(positions)):
            if (amount := positions[source]) == ZERO:
                continue
            child = target
            if target.location == LOCATION_BITCOIN_CASH and target.location_label and (
                address := self.cash_addresses.get(target.location_label)
            ):
                child = target._replace(location_label=address)
            pool = self.opening.pool(source.asset)
            if (held := self.lots.amount_remaining(pool)) <= ZERO:
                self.issue(f'fork:{fork.child}', f'Missing {pool} basis at the chain split.')
                continue
            self._credit_split(
                fork, str(index), child, amount, self.lots.basis_remaining(pool) / held,
            )

    def _credit_split(
            self,
            fork: AssetFork,
            index: str,
            child: Bucket,
            amount: FVal,
            rate: FVal,
    ) -> None:
        if child.asset in self.ignored_children:
            # pending_forks retains ignored BCH solely for the following BSV split.
            self.deferred_splits.append({
                'bucket': child.serialize(), 'amount': serialize_quantity(amount),
                'rate': serialize_quantity(rate),
            })
            return
        bucket = self._custody_key(child)
        assert bucket is not None
        self.split_credits[bucket, amount] = fork.timestamp // 1000
        self.apply(Movement(
            ref=f'fork:{fork.child}:{index}',
            timestamp=fork.timestamp // 1000,
            amount=amount,
            source=None,
            destination=child,
            category='chain split',
            treatment='neutral',
        ), quote=Quote(rate, 'Fork basis'), generated=True)

    def _spend(self, movement: Movement, pool: str) -> tuple[FVal, FVal]:
        if (held := self.lots.amount_remaining(pool)) < movement.amount:
            self.issue(
                movement.ref,
                f'Insufficient {pool} inventory. Held {held}, required {movement.amount}.',
            )
            return ZERO, ZERO

        basis = self.lots.remove(bucket=pool, amount=movement.amount)
        # The still-recoverable write-down follows the same pooled units as carrying cost.
        released = (
            self.outstanding[pool] if movement.amount == held else
            self.outstanding[pool] * movement.amount / held
        )
        self.outstanding[pool] -= released
        return basis, released

    def _record_disposal(self, swap: _PendingSwap, sale: FVal, quote: Quote) -> None:
        """Use received consideration for both proceeds and the outgoing unit price."""
        disposal = self.journal[swap.journal_index]
        observed, source = disposal['price'], disposal['price_source']
        units = swap.movement.amount
        if (
            observed is not None and swap.manual and quote.manual and
            abs(value_at(units, FVal(observed)) - sale) >= FVal('0.005')
        ):
            self.issues.append({
                'ref': swap.movement.ref, 'blocking': False,
                'message': (
                    f'The outgoing quote of {observed} EUR per unit differs from '
                    f'the received consideration of {sale} EUR. Check both prices.'
                ),
            })
        disposal['price'] = serialize_quantity(sale / units)
        disposal['price_source'] = 'Received consideration'
        if observed is not None:
            disposal['price_source'] += f' (observed {observed} EUR via {source})'
        disposal['proceeds'] = serialize_quantity(sale)
        disposal['pnl'] = serialize_quantity(gain := sale - swap.basis)
        key = disposal['category']
        self.categories[key] = adjust_units(self.categories[key], gain)

    def apply(
            self,
            movement: Movement,
            override: dict[str, str] | None = None,
            quote: Quote | None = None,
            *,
            generated: bool = False,
    ) -> None:
        treatment = movement.treatment if override is None else override['treatment']
        category = movement.category if override is None else treatment
        source = self._custody_key(movement.source)
        destination = self._custody_key(movement.destination)
        pool = self.opening.pool(movement.bucket.asset)
        amount = movement.amount
        if (
            amount == ZERO and treatment != 'exclude' and
            movement.category == 'validator consolidation'
        ):
            assert source is not None
            if (amount := self.positions[source]) <= ZERO:
                self.issue(movement.ref, 'Missing principal for validator consolidation.')
                return
            movement = replace(movement, amount=amount)
        pnl = basis = proceeds = ZERO
        price_asset = _price_asset(movement, self.opening)
        price_key = price_asset, movement.timestamp
        if quote is None:
            quote = self.prices.get(price_key, Quote(None, ''))

        if movement.generated_profit and override is None:
            self.issue(movement.ref, movement.problem)
        receipt_change: dict[str, Any] = {}
        excess = ZERO
        if treatment in ('principal_in', 'principal_out') and movement.wrapped_asset and (
            self.opening.pool(movement.wrapped_asset) == pool
        ):
            receipt_change['mapped_receipt'] = True
            account = destination if treatment == 'principal_in' else source
            assert account is not None
            if not self.receipts.check_units(account, movement, quote.price):
                self.issue(movement.ref, 'Reconcile the mapped receipt units with the underlying.')

        if treatment == 'principal_out':
            assert source is not None
            if (principal := self.positions[source]) <= ZERO:
                self.issue(movement.ref, 'No recorded principal for this protocol withdrawal.')
            else:
                principal = self.receipts.redemption(source, movement, principal)
                if principal <= ZERO:
                    self.issue(movement.ref, 'Reconcile the principal for this receipt token.')
                elif principal < amount:
                    movement = replace(movement, amount=principal)
                    if self.derived_postings is not None:
                        self.derived_postings.append(movement)
                    excess = adjust_units(amount, principal, remove=True)
                    amount = principal

        if treatment == 'receipt_units':
            account, delta = self.receipts.adjust_shares(movement)
            if self.positions[account] == ZERO:
                self.receipts.close_empty(account)
            pool = movement.bucket.asset
            quote = Quote(None, '')
            receipt_change = {
                'receipt_protocol': account.protocol,
                'receipt_underlying': account.asset,
                'receipt_delta': serialize_quantity(delta),
            }
        elif treatment != 'exclude':
            if (
                self.split_credits and not generated and
                destination is not None and source is None and
                matches_split(movement, destination, self.split_credits) and
                not movement.additional and movement.ref not in self.confirmed_splits
            ):
                self.issue(
                    movement.ref, 'This credit matches a chain split. Exclude the duplicate or '
                    'confirm a separate credit with an explicit override or additional=true.',
                )
            if self.native_positions is not None:
                for native, debit in ((movement.source, True), (movement.destination, False)):
                    if native is not None:
                        self.native_positions[native] = adjust_units(
                            self.native_positions[native], amount, remove=debit,
                        )
            if movement.problem and not movement.generated_profit:
                self.issue(movement.ref, movement.problem)
            if treatment == 'review':
                self.issue(movement.ref, f'Classify unexplained {category} of {amount} {pool}.')
                if quote.price is not None:
                    self.issues[-1]['value_eur'] = serialize_quantity(
                        value_at(amount, quote.price),
                    )
            if override is not None and (
                    movement.pair or
                    (source is not None and destination is not None) or
                    (source is not None and treatment not in ('payment', 'expense', 'neutral')) or
                    (destination is not None and treatment in ('payment', 'expense'))
            ):
                raise InputError(f'Incompatible {treatment} override for {movement.ref}')

            if treatment != 'opening' and (
                    movement.wrapped_asset or treatment in ('principal_in', 'principal_out')
            ):
                account = destination if treatment == 'principal_in' or source is None else source
                assert account is not None
                if message := self.receipts.apply(
                        account=account,
                        leg=movement,
                        principal=self.positions[account],
                        unit=self.opening.pool(movement.wrapped_asset) == pool,
                ):
                    self.issue(movement.ref, message)

            if treatment not in ('opening', 'principal_in', 'principal_out'):
                for bucket, outgoing in ((source, True), (destination, False)):
                    if (
                        bucket is not None and bucket.protocol and
                        not self.receipts.correct_principal(bucket, movement, outgoing)
                    ):
                        self.issue(movement.ref, 'Identify the receipt adjustment via after_ref.')

            if source is not None:
                if (
                        movement.category == 'validator exit' and
                        movement.treatment == 'transfer' and
                        self.positions[source] != amount
                ):
                    self.issue(movement.ref, 'Reconcile the validator exit with its recorded principal.')  # noqa: E501
                self.positions[source] = adjust_units(self.positions[source], amount, remove=True)
                if self.positions[source] < ZERO:
                    self.issue(
                        movement.ref,
                        f'Negative {source.asset} position at {source.location} '
                        f'{source.location_label or ""} {source.protocol or ""}: '
                        f'{self.positions[source]}',
                    )
            if destination is not None:
                if (
                    destination.location == ASSET_MOVEMENT_TRANSIT_LOCATION and
                    movement.boundary_transfer and treatment == 'transfer' and
                    movement.arrival_timestamp is not None
                ):
                    self.arrivals[destination] = movement.arrival_timestamp, amount
                self.positions[destination] = adjust_units(self.positions[destination], amount)
            if source is not None and source.protocol and self.positions[source] == ZERO:
                self.receipts.close_empty(source)
            if source is not None and destination is not None:
                if self.opening.pool(source.asset) != self.opening.pool(destination.asset):
                    self.issue(movement.ref, 'Map both sides of this transfer to the same pool.')
            elif source is not None:
                basis, released = self._spend(movement, pool)
                if treatment == 'swap_out':
                    if movement.pair in self.swaps:
                        self.issue(movement.ref, 'Duplicate outgoing trade leg.')
                    self.swaps[movement.pair] = _PendingSwap(
                        movement, basis, released, len(self.journal), quote.manual,
                    )
                elif treatment == 'expense':
                    pnl = FVal(basis.num.copy_negate())
                elif treatment == 'payment':
                    if quote.price is None:
                        self.missing_prices.add(price_key)
                        self.issue(
                            movement.ref,
                            f'Missing EUR quote {price_asset} at {movement.timestamp}',
                        )
                    else:
                        proceeds = value_at(amount, quote.price)
                        pnl = proceeds - basis
            else:
                rate = quote.price
                consideration = None
                if treatment == 'swap_in':
                    if (swap := self.swaps.pop(movement.pair, None)) is None:
                        self.issue(movement.ref, 'No matching outgoing trade leg.')
                    elif swap.movement.bucket.asset == A_EUR.identifier:
                        if pool == A_EUR.identifier:
                            self.issue(movement.ref, 'EUR cash cannot be traded for EUR. Use a transfer and record any fees separately.')  # noqa: E501
                        else:
                            consideration = swap.movement.amount
                            self.journal[swap.journal_index]['proceeds'] = serialize_quantity(
                                consideration,
                            )
                            rate = consideration / amount
                            quote = Quote(rate, 'EUR consideration')
                    elif (
                        self.same_pool_swap == 'carry' and
                        self.opening.pool(swap.movement.bucket.asset) == pool
                    ):
                        consideration = swap.basis
                        rate = consideration / amount
                        quote = Quote(rate, 'Carried basis')
                        self.outstanding[pool] += swap.released
                    elif rate is not None:
                        self._record_disposal(swap, value_at(amount, rate), quote)
                elif treatment in ('income', 'grant', 'donation') and rate is not None:
                    pnl = proceeds = value_at(amount, rate)
                if rate is None:
                    self.missing_prices.add(price_key)
                    self.issue(
                        movement.ref, f'Missing EUR quote {price_asset} at {movement.timestamp}',
                    )
                else:
                    self.lots.acquire(
                        bucket=pool,
                        amount=amount,
                        rate=rate,
                        consideration=consideration,
                    )

        self.categories[category] = adjust_units(self.categories[category], pnl)
        self.journal.append({
            **receipt_change,
            'ref': movement.ref,
            'timestamp': movement.timestamp,
            'group': movement.group,
            'pair': movement.pair,
            'source_ids': list(movement.source_ids),
            **({'source_keys': list(movement.source_keys)} if movement.source_keys else {}),
            **({'source_details': [list(pair) for pair in movement.source_details]}
               if movement.source_details else {}),
            'original_category': movement.category,
            'original_treatment': movement.treatment,
            'matched_ref': movement.matched_ref,
            'wrapped_asset': movement.wrapped_asset,
            'wrapped_amount': (
                serialize_quantity(movement.wrapped_amount)
                if movement.wrapped_amount is not None else None
            ),
            'location': movement.bucket.location,
            'address': movement.bucket.location_label or '',
            'protocol': movement.bucket.protocol or '',
            'native_asset': movement.bucket.asset,
            'asset': pool,
            'amount': serialize_quantity(amount),
            'price': serialize_quantity(quote.price) if quote.price is not None else None,
            'price_source': quote.source,
            **({'price_asset': price_asset} if price_asset != pool else {}),
            'can_price': (
                price_asset != A_EUR.identifier and price_key not in self.csv_prices and
                self.prices.get(price_key) is quote
            ),
            'can_override': (
                treatment != 'opening' and
                not generated and
                movement.ref not in self.fixed_decisions
            ),
            'category': category,
            'treatment': treatment,
            'reason': override['reason'] if override else '',
            'notes': movement.notes,
            'pnl': serialize_quantity(pnl),
            'basis': serialize_quantity(basis),
            'proceeds': serialize_quantity(proceeds),
            'balance': serialize_quantity(self.lots.amount_remaining(pool)),
            'cost': serialize_quantity(self.lots.basis_remaining(pool)),
            'source': movement.source.serialize() if movement.source is not None else None,
            'destination': (
                movement.destination.serialize() if movement.destination is not None else None
            ),
        })

        if excess > ZERO:
            credit = replace(
                movement,
                ref=f'{movement.ref}:yield',
                amount=excess,
                source=None,
                treatment='income',
                category='protocol yield',
                matched_ref=movement.ref,
                wrapped_asset='',
                wrapped_amount=None,
            )
            if self.derived_postings is not None:
                self.derived_postings.append(replace(credit, ref=movement.ref))
            self.apply(credit, quote=quote, generated=True)

    def _position(self, bucket: Bucket, amount: FVal) -> dict[str, Any]:
        row: dict[str, Any] = {
            'location': bucket.location,
            'address': bucket.location_label or '',
            'asset': bucket.asset,
            'amount': serialize_quantity(amount),
            'protocol': bucket.protocol or '',
            'pool': self.opening.pool(bucket.asset),
        }
        if bucket in self.arrivals:
            row['arrival_timestamp'] = self.arrivals[bucket][0]
        if (receipt := self.receipts.balance(bucket)) is not None:
            row['receipt_asset'] = receipt[0]
            row['receipt_amount'] = (
                serialize_quantity(receipt[1]) if receipt[1] is not None else ''
            )
        return row

    def opening_changes(self, identifier: int, previous: dict[str, Any]) -> dict[str, Any]:
        """Use seeded quantities and exact carrying costs after any declared CSV rounding."""
        return compare_opening(
            identifier=identifier,
            previous=previous,
            mappings=self.opening.effective_mappings(),
            positions=[self._position(k, v) for k, v in self.positions.items() if v != ZERO],
            pools=[{
                'asset': pool,
                'amount': serialize_quantity(self.lots.amount_remaining(pool)),
                'carry': serialize_quantity(self.lots.basis_remaining(pool)),
                'outstanding': serialize_quantity(self.outstanding[pool]),
            } for pool in self.lots.buckets()],
        )

    def close(self, valuation: Valuation, end: int) -> dict[str, Any]:
        for swap in self.swaps.values():
            self.issue(swap.movement.ref, 'No matching incoming trade leg.')

        for account, gap in self.receipts.rounding.items():
            self.issues.append({
                'ref': f'close:{self.opening.pool(account.asset)}',
                'message': (
                    f'{account.protocol} {account.asset} at {account.location_label or ""}: '
                    f'mapped receipt rounding of {gap} EUR. Used underlying units.'
                ),
                'blocking': False,
            })

        positions, pools = [], []
        quantities: defaultdict[str, FVal] = defaultdict(FVal)
        for bucket, amount in self.positions.items():
            shares = self.receipts.outstanding(bucket)
            if not self.receipts.reconciled(bucket):
                self.issue(f'close:{bucket.asset}', 'Reconcile principal for each receipt token.')
            if amount == ZERO:
                if shares:
                    self.issue(f'close:{bucket.asset}', 'Receipt tokens remain without principal.')
                continue
            if shares is not None:
                if len(shares) == 0:
                    self.issue(f'close:{bucket.asset}', 'Check principal without receipt units.')
                elif len(shares) > 1:
                    self.issue(
                        f'close:{bucket.asset}',
                        f'Reconcile multiple receipt tokens for {bucket.asset} at '
                        f'{bucket.protocol} before rollover: {", ".join(sorted(shares))}.',
                    )
            if (
                bucket.location == ASSET_MOVEMENT_TRANSIT_LOCATION and
                ((pending := self.arrivals.get(bucket)) is None or
                 pending[0] < end or pending[1] != amount)
            ):
                self.issue('transfer', f'Unsettled transfer for {bucket.asset}: {amount}')
            asset = self.opening.pool(bucket.asset)
            quantities[asset] = adjust_units(quantities[asset], amount)
            positions.append(self._position(bucket, amount))

        loss = reversal = ZERO
        for pool in sorted(set(self.lots.buckets()) | quantities.keys()):
            held = self.lots.amount_remaining(pool)
            if pool == A_EUR.identifier and (
                    self.lots.basis_remaining(pool) != held or self.outstanding[pool] != ZERO
            ):
                self.issue(f'close:{pool}', 'EUR cash must close at face value.')
            if held != quantities[pool]:
                self.issue(f'close:{pool}', f'{pool} positions {quantities[pool]} differ from priced inventory {held}.')  # noqa: E501
            quote = self.prices.get((pool, end), Quote(None, ''))
            if held > ZERO and quote.price is None and valuation.policy != 'cost':
                self.missing_prices.add((pool, end))
                self.issue(f'close:{pool}', f'Missing closing EUR price for {pool} at {end}')

            row = valuation.close(
                asset=pool,
                amount=held,
                cost=self.lots.basis_remaining(pool),
                outstanding=self.outstanding[pool],
                quote=quote,
                prior=self.opening.costs.get(pool),
            )
            if reason := row.get('recovery_issue'):
                self.issue(f'close:{pool}', reason)
            row['can_price'] = pool != A_EUR.identifier and (pool, end) not in self.csv_prices
            pools.append(row)
            loss = adjust_units(loss, FVal(row['loss']))
            reversal = adjust_units(reversal, FVal(row['reversal']))

        event_pnl = sum_units(self.categories.values())
        roll_forward(self.journal, pools)
        self.issues.sort(key=lambda item: -FVal(item.get('value_eur', '0')))
        return {
            'pool_custody': self.pool_custody,
            'effective_mappings': self.opening.effective_mappings(),
            'event_pnl': serialize_quantity(event_pnl),
            'loss': serialize_quantity(loss),
            'reversal': serialize_quantity(reversal),
            'total_pnl': serialize_quantity(net_pnl(event_pnl, loss, reversal)),
            'opening_costs': [{
                'asset': pool,
                'amount': serialize_quantity(prior.amount),
                'avg_cost': serialize_quantity(prior.average),
                'original_avg_cost': serialize_quantity(prior.original),
                'depreciated': prior.depreciated,
            } for pool, prior in sorted(self.opening.costs.items())],
            'pools': pools,
            'positions': positions,
            'journal': self.journal,
            'issues': self.issues,
            'missing_prices': [
                {'asset': pool, 'timestamp': ts}
                for pool, ts in sorted(self.missing_prices)
            ],
            'categories': [
                {'category': category, 'pnl': serialize_quantity(value)}
                for category, value in self.categories.items()
            ],
        }


def _price_asset(leg: Movement, opening: Opening) -> str:
    if is_prefork_bch(leg.bucket.location, leg.bucket.asset, TimestampMS(leg.timestamp * 1000)):
        return opening.pool('BTC')
    return opening.pool(leg.bucket.asset)


def replay(
        opening: Opening,
        movements: Iterable[Movement],
        inputs: dict[str, Any],
        start: int,
        end: int,
        *,
        previous: dict[str, Any] | None = None,
        ignored_assets: set[str] | None = None,
) -> dict[str, Any]:
    """Freeze quotes before replay. Preserve native ordering within each timestamp."""
    if (threshold := number(inputs.get('threshold', '0.05'), 'threshold')) > ONE:
        raise InputError('Threshold cannot exceed one')
    valuation = Valuation(inputs.get('policy', 'cost'), threshold)
    decisions = Decisions(inputs)
    legs = list(movements)
    if payments := inputs.get('payments'):
        from .payments import confirmed_payments

        decisions.add_payments(confirmed_payments(legs=legs, entries=payments))
    corrections = (
        list(adjustments(data, opening)) if (data := inputs.get('adjustments_csv')) else []
    )
    imported_matches: dict[str, str] = {}
    if entries := inputs.get('kusama'):
        from .kusama import check_kusama_duplicates, kusama_movements

        imported = kusama_movements(entries=entries, start=start, end=end)
        imported_matches = check_kusama_duplicates(imported, legs + corrections)
        legs.extend(imported)
        if not corrections:
            legs.sort(key=lambda leg: leg.timestamp)
    if corrections:
        legs = insert_adjustments(legs, corrections)
    keys = {(pool, end) for pool, prior in opening.costs.items() if prior.amount != ZERO}
    keys.update((opening.pool(bucket.asset), end) for bucket in opening.positions)
    prices = manual_quotes(inputs)
    manual = {(entry['asset'], entry['timestamp']) for entry in prices}
    confirmed = set(decisions.overrides)
    resolved = []
    seen: set[str] = set()
    excluded: set[str] = set()
    sources: dict[str, int] = {}
    duplicates: set[str] = set()
    for leg in legs:
        if (
            leg.ref in seen or not start <= leg.timestamp < end or leg.amount < ZERO or
            (leg.amount == ZERO and leg.category != 'validator consolidation')
        ):
            raise InputError(f'Duplicate, out-of-period or non-positive movement {leg.ref}')
        seen.add(leg.ref)
        pool = opening.pool(leg.bucket.asset)
        quote_asset = _price_asset(leg, opening)
        resolved.append(decision := decisions.resolve(leg))
        treatment = leg.treatment if decision is None else decision['treatment']
        if treatment == 'exclude':
            excluded.add(leg.ref)
        else:
            # Split rewards and fees can share a native posting, distinct event IDs cannot.
            for key, identifier in zip(leg.source_keys, leg.source_ids, strict=True):
                if sources.setdefault(key, identifier) != identifier:
                    duplicates.add(leg.ref)
        # Keep manual observations even where a posting needs only carrying cost.
        if leg.manual_price is None and (
            (quote_asset, leg.timestamp) in manual or leg.ref in decisions.settlements or
            treatment not in ('expense', 'transfer', 'exclude', 'receipt_units', 'swap_out')
        ):
            keys.add((quote_asset, leg.timestamp))
        keys.add((pool, end))

    forks = [
        fork for fork in pending_forks(start * 1000, ignored_assets or set())
        if fork.timestamp < end * 1000
    ]
    if opening.deferred and not (
        ignored_assets and 'BCH' in ignored_assets and any(fork.child == 'BSV' for fork in forks)
    ):
        opening.discrepancies.append(
            'Deferred BCH holdings require a BSV split in this year with BCH ignored.',
        )
    for fork in forks:
        if (opening.pool(fork.parent), end) in keys or any(
            bucket.asset == fork.parent for bucket in opening.deferred
        ):
            keys.add((opening.pool(fork.child), end))

    book = AnnualJournal(
        opening=opening,
        prices=load_quotes(keys, prices),
        same_pool_swap=inputs.get('same_pool_swap', 'carry'),
        pool_custody=inputs.get('pool_custody', False),
    )
    book.ignored_children = ignored_assets or set()
    if corrections:
        book.derived_postings = []
    if forks:
        book.prepare_splits(
            forks, legs, confirmed, None if 'opening_change_reason' in inputs else previous,
        )
    book.fixed_decisions = decisions.fixed_refs | {
        ref for ref, settlement in decisions.settlements.items() if settlement['fee_booked']
    }
    book.csv_prices = {
        (entry['asset'], entry['timestamp']) for entry in prices[len(inputs.get('prices', [])):]
    }
    for ref in sorted(duplicates):
        book.issue(ref, 'Duplicate native posting. Exclude the duplicate event before approval.')
    book.seed(start)
    opening_changes = None
    if 'opening_change_reason' in inputs:
        if previous is None:
            raise InputError('An adjusted opening needs an approved prior close')
        opening_changes = book.opening_changes(inputs['parent_id'], previous)
    for movement, decision in zip(legs, resolved, strict=True):
        while forks and forks[0].timestamp <= movement.timestamp * 1000:
            book.inherit_fork(forks.pop(0))
            if not forks:
                book.native_positions = None
        checkpoint()
        leg = book.receipts.attribute(movement)
        if leg is not movement and book.derived_postings is not None:
            book.derived_postings.append(leg)
        if leg.manual_price is not None:
            quote = Quote(leg.manual_price, 'Adjustment', manual=True)
        else:
            quote = book.prices.get(
                (_price_asset(leg, opening), leg.timestamp), Quote(None, ''),
            )
        if leg.ref in decisions.settlements and quote.price is None:
            book.missing_prices.add((_price_asset(leg, opening), leg.timestamp))
            book.issue(leg.ref, 'Missing price for invoice settlement.')
        book.apply(leg, decisions.reconcile(leg, decision, quote.price), quote)

    for fork in forks:
        book.inherit_fork(fork)

    if corrections:
        # A non-adjacent redemption settles through a transit account. Match corrections
        # at the actual wallet using the underlying receipt as the anchor.
        assert book.derived_postings is not None
        if book.derived_postings:
            settlements = {
                leg.source: leg for leg in legs if leg.source is not None and
                leg.source.location == ASSET_MOVEMENT_TRANSIT_LOCATION
            }
            for posting in book.derived_postings:
                legs.append(posting)
                if posting.destination is not None and (
                    settlement := settlements.get(posting.destination)
                ) is not None:
                    legs.append(replace(
                        posting, ref=settlement.ref, source=None,
                        destination=settlement.destination,
                    ))
        for ref, message in correction_conflicts(
                legs, corrections, excluded, imported_matches, opening, book.pool_custody,
                book.split_credits,
        ):
            book.issue(ref, message)
    decisions.check_references()
    report = book.close(valuation, end)
    if book.deferred_splits:
        report['deferred_splits'] = book.deferred_splits
    if opening_changes is not None:
        report['opening_changes'] = opening_changes
    if not any(issue['blocking'] for issue in report['issues']):
        check_rollover(report)
    return report | {'settlements': decisions.invoices}


def year_bounds(year: int) -> tuple[int, int]:
    return (
        int(datetime(year, 1, 1, tzinfo=UTC).timestamp()),
        int(datetime(year + 1, 1, 1, tzinfo=UTC).timestamp()),
    )


def _digest(
        legs: Iterable[Movement],
        *,
        include_payments: bool = False,
        version: int = HISTORY_VERSION,
        start: int,
        end: int,
        ignored: set[str],
) -> str:
    """Include effective amounts, order, treatments and notes used by classification rules."""
    digest = sha256()
    for leg in legs:
        checkpoint()
        attributes = vars(leg).copy()
        if version < 3:
            attributes.pop('source_details')
            attributes.pop('arrival_timestamp')
            attributes.pop('additional')
            if leg.treatment == 'principal_out':
                # Earlier journals recorded the underlying key before the wrapped key.
                attributes['source_keys'] = leg.source_keys[::-1]
        if version == 1:
            attributes.pop('source_keys')
        if not include_payments:
            # Keep the original fingerprint for revisions without external receipt matches.
            attributes.pop('payment_tx', None)
        digest.update(json.dumps(attributes, default=serialize_quantity, sort_keys=True).encode())
    if version >= 8 and start * 1000 <= ASSET_FORKS[-1].timestamp:
        # A later child can require an otherwise ignored intermediate fork.
        digest.update(json.dumps([
            fork.child for fork in pending_forks(start * 1000, ignored)
            if fork.timestamp < end * 1000
        ]).encode())
    if version >= 4:
        # Even with no events, ignored children change which split positions are inherited.
        for fork in ASSET_FORKS:
            if start * 1000 <= fork.timestamp < end * 1000:
                digest.update(json.dumps(sorted(ignored & {fork.parent, fork.child})).encode())
    return digest.hexdigest()


def history_digest(
        database: DBHandler,
        year: int,
        principal_protocols: frozenset[str] = frozenset(),
        *,
        include_payments: bool = False,
        version: int = HISTORY_VERSION,
) -> str:
    from .history import iter_movements

    start, end = year_bounds(year)
    ignored: set[str] = set()
    return _digest(iter_movements(
        database, start, end, principal_protocols=principal_protocols, ignored_assets=ignored,
    ), include_payments=include_payments, version=version, start=start, end=end, ignored=ignored)


def calculate(
        database: DBHandler,
        inputs: dict[str, Any],
        previous: dict[str, Any] | None,
) -> dict[str, Any]:
    from .history import iter_movements

    start, end = year_bounds(inputs['year'])
    opening = read_opening(inputs, previous)
    ignored: set[str] = set()
    legs = list(iter_movements(
        database, start, end, ignored_assets=ignored,
        principal_protocols=frozenset(inputs.get('principal_protocols', [])),
    ))
    pools = {opening.pool(bucket.asset) for bucket in opening.positions}
    assets = pools | {bucket.asset for bucket in opening.positions}
    # A pooled rollover no longer identifies which native assets contributed to each balance.
    if opening.pooled_export is not False or (
        previous and previous.get('pool_custody') and 'opening_change_reason' not in inputs
    ):
        assets.update(asset for asset, pool in opening.pools.items() if pool in pools)
    assets.update(asset for asset, _ in opening.receipts.values())
    for asset in sorted(assets & ignored):
        opening.discrepancies.append(
            f'Opening inventory includes ignored asset {asset}. Unignore it before closing.',
        )
    report = replay(
        opening=opening,
        movements=legs,
        inputs=inputs,
        start=start,
        end=end,
        previous=previous,
        ignored_assets=ignored,
    )
    closing_pools = {row['pool'] for row in report['positions']}
    closing = closing_pools | {row['asset'] for row in report['positions']}
    if report['pool_custody']:
        closing.update(asset for asset, pool in opening.pools.items() if pool in closing_pools)
    closing.update(row['receipt_asset'] for row in report['positions'] if 'receipt_asset' in row)
    for asset in sorted((closing - assets) & ignored):
        report['issues'].append({
            'ref': f'close:{asset}', 'blocking': True,
            'message': f'Closing inventory includes ignored asset {asset}. Unignore it first.',
        })
    return report | {
        'opening_assets': sorted(assets | closing),
        'history_digest': _digest(
            legs, include_payments=bool(inputs.get('payments')), start=start, end=end,
            ignored=ignored, version=HISTORY_VERSION,
        ),
        'history_version': HISTORY_VERSION,
    }
