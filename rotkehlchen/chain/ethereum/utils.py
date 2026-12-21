import logging
from typing import TYPE_CHECKING

from eth_utils import to_checksum_address
from web3 import Web3

from rotkehlchen.constants.timing import ETH_PROTOCOLS_CACHE_REFRESH, HOUR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.globaldb.cache import (
    globaldb_get_general_cache_last_queried_ts_by_key,
    globaldb_get_unique_cache_last_queried_ts_by_key,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import UNIQUE_CACHE_KEYS, CacheType, ChecksumEvmAddress, Timestamp
from rotkehlchen.utils.hexbytes import hexstring_to_bytes
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.dbhandler import DBHandler


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

MULTICALL_CHUNKS = 20


def generate_address_via_create2(
        address: str,
        salt: str,
        init_code: str,
        is_init_code_hashed: bool = False,
) -> ChecksumEvmAddress:
    """
    Python implementation of CREATE2 opcode.

    Given an address (deployer), a salt and an init code (contract creation
    bytecode), returns the expected contract address once it is deployed.

    If `is_init_code_hashed` is True, keccak hashing is not performed on `init_code`.

    Pseudocode:
        keccak256(0xff ++ address ++ salt ++ keccak256(init_code))[12:]

    EIP-1014:
    https://github.com/ethereum/EIPs/blob/master/EIPS/eip-1014.md

    May raise:
    - DeserializationError
    """
    computed_init_code = hexstring_to_bytes(init_code) if is_init_code_hashed is True else Web3.keccak(hexstring_to_bytes(init_code))  # noqa: E501
    contract_address = Web3.keccak(
        hexstring_to_bytes('0xff') +
        hexstring_to_bytes(address) +
        hexstring_to_bytes(salt) +
        computed_init_code,
    )[12:].hex()
    return to_checksum_address(contract_address)


def should_update_protocol_cache(
        userdb: DBHandler,
        cache_key: CacheType,
        args: Sequence[str] | None = None,
) -> bool:
    """
    Checks if the last time the cache_key was queried is far enough to trigger
    the process of querying it again.
    """
    args = args if args is not None else []
    now = ts_now()
    with GlobalDBHandler().conn.read_ctx() as cursor:
        if cache_key in UNIQUE_CACHE_KEYS:
            last_update_ts = globaldb_get_unique_cache_last_queried_ts_by_key(
                cursor=cursor,
                key_parts=(cache_key, *args),
            )
        else:
            last_update_ts = globaldb_get_general_cache_last_queried_ts_by_key(
                cursor=cursor,
                key_parts=(cache_key, *args),  # type: ignore  # cache_key needs type specification here
            )

    if last_update_ts == Timestamp(0):
        return True  # Update new protocols regardless of whether we just had a db upgrade.

    with userdb.conn.read_ctx() as cursor:
        if (
            (last_upgrade_ts := userdb.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.LAST_DB_UPGRADE,
            )) is not None and
            (now - last_upgrade_ts) < HOUR_IN_SECONDS * 3
        ):
            return False  # if we had recent DB upgrade don't refresh

    return now - last_update_ts >= ETH_PROTOCOLS_CACHE_REFRESH
