"""Map history buckets to the same acquisition pools for materialization and report queries."""
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.cost_basis.claims import CLAIM_PREFIX
from rotkehlchen.chain.bitcoin.bch.utils import (
    force_address_to_legacy_address,
    legacy_to_cash_address,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import CPT_EIGENLAYER
from rotkehlchen.chain.evm.decoding.extrafi.constants import CPT_EXTRAFI
from rotkehlchen.locations.constants import LOCATION_BITCOIN_CASH
from rotkehlchen.tasks.historical_balances import HYPERCORE_BUCKET_PROTOCOL, Bucket

if TYPE_CHECKING:
    from collections.abc import Callable

ASSET_MOVEMENT_TRANSIT_LOCATION: Final = 'asset_movement_match'
BASIS_TRANSFER_TRANSIT_LOCATION: Final = 'basis_transfer'
_GLOBAL_LOCATION: Final = ''
_WALLET_PROTOCOLS: Final = (None, HYPERCORE_BUCKET_PROTOCOL)
_CLAIM_PREFIXES: Final = (CLAIM_PREFIX, f'{CPT_EIGENLAYER}:delayed:', f'{CPT_EXTRAFI}:')


def is_shared_property(bucket: Bucket) -> bool:
    """Distinct reserve claims and delayed withdrawal requests carry their own basis."""
    return (
        bucket.location not in (
            ASSET_MOVEMENT_TRANSIT_LOCATION, BASIS_TRANSFER_TRANSIT_LOCATION,
        ) and
        bucket.protocol not in (CPT_EIGENLAYER, CPT_EXTRAFI) and
        (bucket.protocol is None or not bucket.protocol.startswith(_CLAIM_PREFIXES))
    )


def owner_pool(bucket: Bucket) -> Bucket:
    """Group shared property under its asset for the report's upstream price lookup."""
    if is_shared_property(bucket):
        return Bucket(_GLOBAL_LOCATION, None, None, bucket.asset)
    return bucket


def owner_pool_filter(pool: Bucket) -> tuple[str, tuple[str | None, ...]]:
    """Internal reserve/queue names are written on public rows under the protocol name."""
    if not is_shared_property(pool):
        return pool_filter(pool)

    return (
        'asset = ? AND (protocol IS NULL OR (protocol NOT IN (?, ?) AND protocol NOT GLOB ?))',
        (pool.asset, CPT_EIGENLAYER, CPT_EXTRAFI, f'{CLAIM_PREFIX}*'),
    )


def wallet_pool(bucket: Bucket) -> Bucket:
    """Keep per-wallet pools separate while normalizing BCH CashAddr and legacy aliases."""
    if bucket.location == LOCATION_BITCOIN_CASH and bucket.location_label:
        return bucket._replace(
            location_label=force_address_to_legacy_address(bucket.location_label),
        )
    return bucket


def _global_pool(bucket: Bucket) -> Bucket:
    """Pool wallets by asset. Keep protocol principal and in-flight transfers separate."""
    if (
        bucket.protocol not in _WALLET_PROTOCOLS or
        bucket.location in (ASSET_MOVEMENT_TRANSIT_LOCATION, BASIS_TRANSFER_TRANSIT_LOCATION)
    ):
        return bucket

    return Bucket(_GLOBAL_LOCATION, None, None, bucket.asset)


def pool_key_for(wallet_based: bool) -> Callable[[Bucket], Bucket]:
    return wallet_pool if wallet_based else _global_pool


def pool_filter(pool: Bucket) -> tuple[str, tuple[str | None, ...]]:
    """Match original row labels for a normalized pool. Transit buckets have no history rows."""
    if pool.location == _GLOBAL_LOCATION:
        return (
            'asset = ? AND (protocol IS ? OR protocol IS ?)',
            (pool.asset, *_WALLET_PROTOCOLS),
        )

    if (
        pool.location == LOCATION_BITCOIN_CASH and pool.location_label and
        (cash_address := legacy_to_cash_address(pool.location_label)) is not None
    ):
        cash = str(cash_address)
        payload = cash.split(':', 1)[1]
        return (
            'location = ? AND location_label IN (?, ?, ?, ?, ?) AND protocol IS ? AND asset = ?',
            (
                pool.location, pool.location_label, cash, cash.upper(), payload, payload.upper(),
                pool.protocol, pool.asset,
            ),
        )

    return 'location = ? AND location_label IS ? AND protocol IS ? AND asset = ?', pool
