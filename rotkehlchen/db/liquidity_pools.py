from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

from eth_utils import to_checksum_address

from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.constants import LP_PROFIT_STALE_FLAG
from rotkehlchen.errors.misc import InputError
from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION
from rotkehlchen.types import ChainID, ChecksumEvmAddress, Timestamp
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor


@dataclass(frozen=True, slots=True)
class UserLiquidityPool:
    chain_id: ChainID
    address: ChecksumEvmAddress
    label: str | None
    created_at: Timestamp
    lp_token_address: ChecksumEvmAddress | None = None

    @property
    def share_token_address(self) -> ChecksumEvmAddress:
        return self.lp_token_address or self.address

    @property
    def lp_token_identifier(self) -> str:
        return f'eip155:{self.chain_id.value}/erc20:{self.share_token_address}'

    def serialize(self) -> dict[str, int | str | None]:
        return {
            'chain_id': self.chain_id.value,
            'address': self.address,
            'lp_token_address': self.lp_token_address,
            'label': self.label,
            'created_at': self.created_at,
        }


def mark_lp_profit_stale(write_cursor: DBCursor) -> None:
    """Advance the pending revision so processing can detect concurrent invalidations."""
    write_cursor.execute(
        'INSERT INTO key_value_cache(name, value) VALUES (?, 1) '
        'ON CONFLICT(name) DO UPDATE SET value=value+1',
        (LP_PROFIT_STALE_FLAG,),
    )


def _checksum(address: ChecksumEvmAddress, kind: str = 'pool') -> ChecksumEvmAddress:
    try:
        return to_checksum_address(address)
    except (TypeError, ValueError) as e:
        raise InputError(f'Invalid {kind} address {address}') from e


def _invalidate_pool_events(
        write_cursor: DBCursor,
        chain_id: ChainID,
        address: ChecksumEvmAddress,
        lp_token_address: ChecksumEvmAddress | None = None,
) -> None:
    if (location := EVM_CHAIN_ID_TO_LOCATION.get(chain_id)) is None:
        return

    share_address = lp_token_address or address
    lp_asset_identifier = f'eip155:{chain_id.value}/erc20:{share_address}'
    min_ts = write_cursor.execute(
        'SELECT MIN(he.timestamp) FROM history_events he '
        'LEFT JOIN chain_events_info cei ON cei.identifier=he.identifier '
        'WHERE he.location=? AND (cei.address=? OR he.asset=?)',
        (location, address, lp_asset_identifier),
    ).fetchone()[0]
    if min_ts is not None:
        mark_stale_from_ts(write_cursor=write_cursor, from_ts=min_ts, include_balances=True)
        mark_lp_profit_stale(write_cursor)


class DBLiquidityPools:
    def __init__(self, db_handler: DBHandler) -> None:
        self.db = db_handler

    def get_pools(
            self,
            cursor: DBCursor | None = None,
            chain_id: ChainID | None = None,
    ) -> list[UserLiquidityPool]:
        query = (
            'SELECT chain_id, address, lp_token_address, label, created_at '
            'FROM user_liquidity_pools'
        )
        if chain_id is not None:
            query += ' WHERE chain_id=?'

        with self.db.conn.read_ctx() if cursor is None else nullcontext(cursor) as read_cursor:
            return [
                UserLiquidityPool(
                    ChainID.deserialize_from_db(chain),
                    address,
                    label,
                    created_at,
                    lp_token_address=lp_token_address,
                )
                for chain, address, lp_token_address, label, created_at in read_cursor.execute(
                    query + ' ORDER BY chain_id, address',
                    () if chain_id is None else (chain_id.value,),
                )
            ]

    def get_pool_addresses(
            self,
            cursor: DBCursor | None = None,
    ) -> set[tuple[int, ChecksumEvmAddress]]:
        with self.db.conn.read_ctx() if cursor is None else nullcontext(cursor) as read_cursor:
            return set(read_cursor.execute('SELECT chain_id, address FROM user_liquidity_pools'))

    def get_pool_share_tokens(
            self,
            cursor: DBCursor | None = None,
    ) -> dict[tuple[int, ChecksumEvmAddress], ChecksumEvmAddress]:
        """Map each `(chain_id, pool_address)` to its share token address."""
        with self.db.conn.read_ctx() if cursor is None else nullcontext(cursor) as read_cursor:
            return {
                (chain_id, address): lp_token_address or address
                for chain_id, address, lp_token_address in read_cursor.execute(
                    'SELECT chain_id, address, lp_token_address FROM user_liquidity_pools',
                )
            }

    def is_user_pool(
            self,
            chain_id: ChainID,
            address: ChecksumEvmAddress,
            cursor: DBCursor | None = None,
    ) -> bool:
        with self.db.conn.read_ctx() if cursor is None else nullcontext(cursor) as read_cursor:
            return read_cursor.execute(
                'SELECT 1 FROM user_liquidity_pools WHERE chain_id=? AND address=?',
                (chain_id.value, _checksum(address)),
            ).fetchone() is not None

    def add_pool(
            self,
            chain_id: ChainID,
            address: ChecksumEvmAddress,
            label: str | None = None,
            lp_token_address: ChecksumEvmAddress | None = None,
    ) -> UserLiquidityPool:
        address = _checksum(address)
        checked_lp_token = (
            _checksum(lp_token_address, kind='LP token')
            if lp_token_address is not None
            else None
        )
        pool = UserLiquidityPool(
            chain_id=chain_id,
            address=address,
            label=label,
            created_at=ts_now(),
            lp_token_address=checked_lp_token,
        )
        with self.db.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT INTO user_liquidity_pools('
                'chain_id, address, lp_token_address, label, created_at) '
                'VALUES (?, ?, ?, ?, ?) ON CONFLICT(chain_id, address) DO NOTHING',
                (chain_id.value, address, checked_lp_token, label, pool.created_at),
            )
            if write_cursor.rowcount == 0:
                raise InputError(f'Liquidity pool {address} already exists on {chain_id}')

            _invalidate_pool_events(write_cursor, chain_id, address, checked_lp_token)
        return pool

    def remove_pool(self, chain_id: ChainID, address: ChecksumEvmAddress) -> bool:
        address = _checksum(address)
        with self.db.user_write() as write_cursor:
            row = write_cursor.execute(
                'SELECT lp_token_address FROM user_liquidity_pools WHERE chain_id=? AND address=?',
                (chain_id.value, address),
            ).fetchone()
            if row is None:
                raise InputError(f'Liquidity pool {address} not found on {chain_id}')

            write_cursor.execute(
                'DELETE FROM user_liquidity_pools WHERE chain_id=? AND address=?',
                (chain_id.value, address),
            )
            _invalidate_pool_events(write_cursor, chain_id, address, row[0])
        return True
