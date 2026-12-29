from dataclasses import dataclass, field
from functools import lru_cache
from math import ceil
from time import monotonic
from typing import TYPE_CHECKING, Final, Literal

import requests
from eth_abi import decode, encode
from eth_abi.exceptions import DecodingError
from eth_utils import function_signature_to_4byte_selector, is_checksum_address
from web3.exceptions import InvalidAddress

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import GAS_LIMIT_ERROR_PATTERNS, RemoteError, RequestTooLargeError

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress

INITIAL_SCAN_SIZE: Final = 460
MAX_SCAN_SIZE: Final = 920
# Keep a single small rejection from turning every wallet into thousands of calls.
MIN_SCAN_SIZE: Final = 25
MAX_LOCAL_SPLITS: Final = 8
SCAN_LIMIT_TTL: Final = 1800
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


def next_scan_size(remaining: int, maximum: int) -> int:
    """Balance the remaining tokens over the fewest calls within the current limit."""
    return ceil(remaining / ceil(remaining / maximum))


class ScanSizeError(RequestTooLargeError):
    """Retry advice from an actual rejected request or an undersized fallback."""

    def __init__(self, retry_size: int, *, local_split: bool = False) -> None:
        super().__init__(f'Retry token scan with at most {retry_size} tokens')
        self.retry_size = retry_size
        self.local_split = local_split


@dataclass(eq=False)
class ScanLimit:
    """One endpoint's scanner budget, accessed under the inquirer's nodes lock.

    Gas depends on the token contracts as well as the node. Keep a reduced ceiling
    temporarily and let the next scan after expiry start conservatively again.
    """
    size: int = INITIAL_SCAN_SIZE
    best: int = 0
    expires: float | None = None

    def success(self, count: int) -> None:
        # Small tails tell us little about the endpoint. A concurrent rejection may
        # also have lowered the limit while this call was in flight.
        if self.size // 2 <= count <= self.size:
            if count >= MIN_SCAN_SIZE:
                self.best = max(self.best, count)
            if self.expires is None:
                self.size = min(MAX_SCAN_SIZE, self.size + INITIAL_SCAN_SIZE // 2)


@dataclass
class TokenScan:
    """One address's ordered scan. Endpoint identities expire with their ScanLimit."""
    size: int = 0
    offset: int = 0
    exhausted: set[ScanLimit] = field(default_factory=set)
    gas_ends: dict[ScanLimit, int] = field(default_factory=dict)

    def rejected(
            self,
            limit: ScanLimit,
            indexer_size: int,
            *,
            gas: bool = False,
    ) -> ScanSizeError | None:
        """Learn under the nodes lock, even if a later fallback serves this chunk."""
        if self.size > limit.size:
            return ScanSizeError(limit.size)  # superseded by a concurrent rejection
        if self.size <= MIN_SCAN_SIZE:
            self.exhausted.add(limit)
            return None

        if gas:
            # Nested failures may all involve the same expensive token. Only a
            # disjoint failing range corroborates a drop below a working size.
            previous_end = self.gas_ends.get(limit)
            self.gas_ends[limit] = self.offset + self.size
            if (
                (previous_end is None or self.offset < previous_end) and
                (limit.best == 0 or self.size <= limit.best)
            ):
                return ScanSizeError(self.size // 2, local_split=True)

        limit.expires = monotonic() + SCAN_LIMIT_TTL
        if 0 < limit.best < self.size:
            limit.size = limit.best
        else:
            floor = indexer_size if self.size > indexer_size else MIN_SCAN_SIZE
            limit.size = max(floor, self.size // 2)
            limit.best = 0
        return ScanSizeError(limit.size)


def scan_size_failure(error: Exception) -> Literal['gas', 'payload'] | None:
    """Only explicit request size and gas failures justify learning a smaller budget."""
    if isinstance(error, requests.HTTPError):
        if error.response is not None and error.response.status_code in (413, 414):
            return 'payload'
        return None
    if isinstance(error, requests.RequestException | RemoteError):
        return None

    message = str(error).lower()
    if any(pattern in message for pattern in (
        *GAS_LIMIT_ERROR_PATTERNS, 'gas required exceeds allowance',
    )):
        return 'gas'
    if any(pattern in message for pattern in (
        'request entity too large', 'request body too large', 'payload too large',
        'request too large',
    )):
        return 'payload'
    return None
