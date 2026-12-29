from functools import lru_cache
from typing import TYPE_CHECKING, Final

from eth_abi import decode, encode
from eth_abi.exceptions import DecodingError
from eth_utils import function_signature_to_4byte_selector, is_checksum_address
from web3.exceptions import InvalidAddress

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress

_TOKENS_BALANCE_SELECTOR: Final = function_signature_to_4byte_selector(
    'tokens_balance(address,address[])',
)


@lru_cache(maxsize=16384)
def _validate_token_address(address: ChecksumEvmAddress) -> None:
    """Cache only the checksum check of token contracts shared across wallet scans."""
    if not is_checksum_address(address):
        raise InvalidAddress('Invalid token address', address)


def encode_tokens_balance(
        owner: ChecksumEvmAddress,
        tokens: list[ChecksumEvmAddress],
) -> bytes:
    """eth_abi accepts non-checksummed addresses, unlike Web3's contract caller."""
    if not is_checksum_address(owner):
        raise InvalidAddress('Invalid owner address', owner)
    for token in tokens:
        _validate_token_address(token)

    return _TOKENS_BALANCE_SELECTOR + encode(('address', 'address[]'), (owner, tokens))


def decode_tokens_balance(data: bytes | str, count: int) -> tuple[int, ...]:
    """Require one offset, one length word and exactly one balance per requested token."""
    try:
        if isinstance(data, str):
            if not data.startswith('0x') or len(data) != 2 + 64 * (count + 2):
                raise ValueError(f'expected hex-encoded balances for {count} tokens')
            data = bytes.fromhex(data[2:])

        if not isinstance(data, bytes) or len(data) != 32 * (count + 2):
            raise ValueError(f'expected encoded balances for {count} tokens')
        if len(balances := decode(('uint256[]',), data)[0]) != count:
            raise ValueError(f'expected {count} balances, got {len(balances)}')
    except (DecodingError, ValueError) as e:
        raise RemoteError(
            f'Invalid tokens_balance response: {e}',
            cause=FailureCause.BAD_DATA,
        ) from e

    return balances
