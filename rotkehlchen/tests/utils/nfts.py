from typing import TYPE_CHECKING

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.assets.asset import Nft
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.constants import ONE
from rotkehlchen.constants.misc import DEFAULT_BALANCE_LABEL
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.types import ChainID, SupportedBlockchain, TokenKind

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal
    from rotkehlchen.types import ChecksumEvmAddress


def hold_nfts_on_chain(
        db: DBHandler,
        nfts: Mapping[str, ChecksumEvmAddress],
        amount: FVal = ONE,
) -> None:
    """Save the tokens of the given NFTs (identifier in the nfts table -> owner) in the cached
    balances, as a balance query that finds the owners holding them does"""
    for nft_id in nfts:
        nft = Nft(nft_id)
        assert (token_id := nft.to_token_identifier()) is not None
        get_or_create_evm_token(
            userdb=db,
            evm_address=nft.evm_address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC1155 if '/erc1155:' in token_id else TokenKind.ERC721,
            collectible_id=tokenid_to_collectible_id(token_id),
        )

    with db.user_write() as write_cursor:
        for nft_id, owner in nfts.items():
            assert (token_id := Nft(nft_id).to_token_identifier()) is not None
            write_cursor.execute(
                'INSERT OR REPLACE INTO blockchain_balances_cache('
                'blockchain, address, asset, label, category, amount) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (
                    SupportedBlockchain.ETHEREUM.serialize(),
                    owner,
                    token_id,
                    DEFAULT_BALANCE_LABEL,
                    BalanceType.ASSET.serialize_for_db(),
                    str(amount),
                ),
            )
