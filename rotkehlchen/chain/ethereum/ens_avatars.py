"""Avatars that the owners of ENS names, and of names in compatible systems, have set"""
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from ens.abis import PUBLIC_RESOLVER_2 as ENS_RESOLVER_ABI, UNIVERSAL_RESOLVER
from ens.constants import UNIVERSAL_RESOLVER_ADDR
from ens.utils import dns_encode_name, normal_name_to_hash
from web3 import Web3

from rotkehlchen.chain.ethereum.modules.gwei_names.constants import (
    GWEI_NAME_SUFFIX,
    GWEI_NAMES_ADDRESS,
)
from rotkehlchen.chain.evm.nft_links import fetch_image, normalize_nft_link
from rotkehlchen.chain.evm.nft_metadata import ENS_METADATA_URL, fetch_image_of_nft
from rotkehlchen.constants.resolver import EVM_CHAIN_DIRECTIVE
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.types import ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def try_download_ens_avatar(
        eth_inquirer: EthereumInquirer,
        avatars_dir: Path,
        ens_name: str,
) -> None:
    """
    Handles avatar downloading for ENS and other ENS-compatible naming systems (GNS).
    1. Checks whether given name has an avatar set
    2. If it does, downloads the avatar and saves it in `avatars_dir`
    3. Updates last avatar and checks timestamp for the given name

    May raise:
    - RemoteError if failed to query chain
    """
    if (is_gwei_name := ens_name.endswith(GWEI_NAME_SUFFIX)):
        # the GNS contract is an ENS-compatible resolver for all .gwei names
        resolver_addr: ChecksumEvmAddress | None = GWEI_NAMES_ADDRESS
        normal_name: str | None = ens_name
    else:
        resolver_addr, normal_name = eth_inquirer.get_ens_resolver_addr(ens_name)

    if resolver_addr is None or normal_name is None:
        log.error('Could not find ENS resolver address for %s', ens_name)
        return

    if is_gwei_name:
        avatar_url = eth_inquirer.call_contract(
            contract_address=resolver_addr,
            abi=ENS_RESOLVER_ABI,
            method_name='text',
            arguments=[normal_name_to_hash(normal_name), 'avatar'],
        )
    else:
        # Extended resolvers may only expose records through resolve(), not text().
        result, _ = eth_inquirer.call_contract(
            contract_address=UNIVERSAL_RESOLVER_ADDR,
            abi=UNIVERSAL_RESOLVER,
            method_name='resolve',
            arguments=[
                dns_encode_name(normal_name),
                Web3().eth.contract(abi=ENS_RESOLVER_ABI).encode_abi(
                    'text',
                    args=[normal_name_to_hash(normal_name), 'avatar'],
                ),
            ],
        )
        avatar_url = Web3().codec.decode(['string'], result)[0]
    with eth_inquirer.database.conn.write_ctx() as cursor:
        cursor.execute(  # Set timestamp of the last update of the avatar
            'UPDATE ens_mappings SET last_avatar_update=? WHERE ens_name=?',
            (ts_now(), ens_name),
        )
    if avatar_url == '':
        return  # Avatar is not set

    avatar = None
    if (is_nft := avatar_url.startswith(EVM_CHAIN_DIRECTIVE)) and not is_gwei_name:
        # the ENS app metadata service only knows ENS names
        try:  # Let's try first ENS app's own metadata
            avatar = fetch_image(f'{ENS_METADATA_URL}/avatar/{ens_name}')
        except RemoteError as e:
            log.error('Got error %s during querying ENS app for NFT avatar for %s. Trying the NFT itself', e, ens_name)  # noqa: E501

    if avatar is None:
        try:
            if is_nft:
                avatar = fetch_image_of_nft(eth_inquirer, avatar_url)
            elif (link := normalize_nft_link(avatar_url)) is not None:
                avatar = fetch_image(link)
            else:
                log.error('The avatar of %s is not a link that can be followed', ens_name)
                return
        except RemoteError as e:
            log.error('Got error %s while querying the avatar of %s', e, ens_name)
            return

    avatars_dir.mkdir(exist_ok=True)  # Ensure that the avatars directory exists
    Path(avatars_dir / f'{ens_name}.png').write_bytes(avatar)
