"""Map history buckets to the same acquisition pools for materialization and report queries."""
from typing import TYPE_CHECKING, Final

from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN
from rotkehlchen.chain.bitcoin.bch.utils import (
    force_address_to_legacy_address,
    legacy_to_cash_address,
)
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.locations.constants import LOCATION_BITCOIN_CASH
from rotkehlchen.tasks.historical_balances import HYPERCORE_BUCKET_PROTOCOL, Bucket

if TYPE_CHECKING:
    from collections.abc import Callable

ASSET_MOVEMENT_TRANSIT_LOCATION: Final = 'asset_movement_match'
BASIS_TRANSFER_TRANSIT_LOCATION: Final = 'basis_transfer'
_GLOBAL_LOCATION: Final = ''
_WALLET_PROTOCOLS: Final = (None, HYPERCORE_BUCKET_PROTOCOL)


def aave_reserve(bucket: Bucket) -> Bucket:
    """The native gateway supplies and redeems the chain's wrapped reserve."""
    chain = location_to_chain(bucket.location)
    if (
        bucket.asset == chain.get_native_token_id() and
        (wrapped := CHAIN_TO_WRAPPED_TOKEN.get(chain)) is not None
    ):
        return bucket._replace(asset=wrapped.identifier)
    return bucket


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
