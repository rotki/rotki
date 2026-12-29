import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import requests

from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.morpho.constants import (
    MORPHO_VAULT_ABI,
    VAULT_V1_FACTORIES,
    VAULT_V2_FACTORIES,
)
from rotkehlchen.chain.evm.decoding.utils import get_vault_price
from rotkehlchen.constants import EXP18_INT
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import CacheType, ChainID, ChecksumEvmAddress, Price
from rotkehlchen.utils.misc import address_to_bytes32, bytes_to_address

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.inquirer import Inquirer

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

MORPHO_REWARDS_API: Final = 'https://rewards.morpho.org/v1/programs'


def query_morpho_vault_asset(
        evm_inquirer: EvmNodeInquirer,
        address: ChecksumEvmAddress,
        is_v2: bool,
) -> ChecksumEvmAddress | None:
    """Return the underlying asset only for a vault deployed by an official factory.
    Raise RemoteError on an inconclusive check so the caller can retry.
    """
    factories: tuple[ChecksumEvmAddress, ...]
    if is_v2:
        if (factory := VAULT_V2_FACTORIES.get(evm_inquirer.chain_id)) is None:
            return None

        factories = (factory,)
        selector = '0x5edec50d'  # isVaultV2(address)
    else:
        factories = VAULT_V1_FACTORIES[evm_inquirer.chain_id]
        selector = '0x29b5352c'  # isMetaMorpho(address)

    calldata = selector + address_to_bytes32(address).hex()
    calls = [(factory, calldata) for factory in factories]
    calls.append((address, '0x38d52e0f'))  # asset()
    results = evm_inquirer.multicall_2(calls=calls, require_success=False)
    if len(results) != len(factories) + 1:
        raise RemoteError('Unexpected Morpho result count', cause=FailureCause.BAD_DATA)

    *checks, (success, asset) = results
    if all(ok and value == bytes(32) for ok, value in checks):
        return None  # The candidate need not implement asset().

    if not any(ok and value == (1).to_bytes(32) for ok, value in checks):
        raise RemoteError('Invalid Morpho factory result', cause=FailureCause.BAD_DATA)

    if (
        not success or len(asset) != 32 or asset[:12] != bytes(12) or
        (underlying := bytes_to_address(asset)) in (ZERO_ADDRESS, address)
    ):
        raise RemoteError('Invalid Morpho vault asset', cause=FailureCause.BAD_DATA)

    return underlying


def query_morpho_reward_distributors(chain_id: ChainID) -> bool:
    """Cache reward distributors and report whether the request succeeded, even if empty."""
    try:
        response = requests.get(
            url=f'{MORPHO_REWARDS_API}?chains={chain_id.value}',
            timeout=CachedSettings().get_timeout_tuple(),
        )
        response_data = response.json()['data']
    except (requests.RequestException, KeyError, TypeError) as e:
        log.error(f'Failed to retrieve morpho reward distributors from api due to {e!s}')
        return False

    if response.status_code != HTTPStatus.OK or not isinstance(response_data, list):
        log.error('Invalid Morpho rewards response', chain=chain_id, status=response.status_code)
        return False

    if len(response_data) == 0:
        return True

    distributors = set()
    for item in response_data:
        try:
            distributors.add(deserialize_evm_address(item['distributor']['address']))
        except (DeserializationError, TypeError, KeyError) as e:
            error = f'missing key {e!s}' if isinstance(e, KeyError) else f'{e!s}'
            log.error(f'Failed to deserialize morpho reward distributor entry from api due to {error}')  # noqa: E501

    if len(distributors) == 0:
        return False

    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.MORPHO_REWARD_DISTRIBUTORS, str(chain_id)),
            values=distributors,
        )
    return True


def get_morpho_vault_token_price(
        inquirer: Inquirer,
        vault_token: EvmToken,
        evm_inquirer: EvmNodeInquirer,
) -> Price:
    """Gets the token price for a Morpho vault."""
    return get_vault_price(
        inquirer=inquirer,
        vault_token=vault_token,
        evm_inquirer=evm_inquirer,
        display_name='Morpho',
        vault_abi=MORPHO_VAULT_ABI,
        pps_method='convertToAssets',
        pps_method_args=[EXP18_INT],  # 1 share with 18 decimals
    )
