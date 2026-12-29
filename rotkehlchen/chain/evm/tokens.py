import logging
import sys
from abc import ABC
from collections import Counter, defaultdict, deque
from contextlib import ExitStack
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Final, overload

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.assets.asset import Asset, EvmToken, Nft
from rotkehlchen.assets.spam_assets import is_spam_contract
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    get_or_create_evm_token,
    token_normalized_value,
    token_normalized_value_decimals,
    token_raw_value_decimals,
)
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.ethereum.constants import EVM_INDEXERS_NODE_NAME
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3
from rotkehlchen.chain.evm.proxies_inquirer import ProxyType
from rotkehlchen.chain.evm.token_scanner import (
    MAX_LOCAL_SPLITS,
    MAX_SCAN_SIZE,
    MIN_SCAN_SIZE,
    ScanSizeError,
    TokenScan,
    next_scan_size,
)
from rotkehlchen.chain.evm.types import WeightedNode, asset_id_is_evm_token
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL, ONE, ZERO
from rotkehlchen.constants.resolver import evm_address_to_identifier, tokenid_to_collectible_id
from rotkehlchen.db.constants import EVM_ACCOUNTS_DETAILS_TOKENS
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    InputError,
    NotERC721Conformant,
    NotFoundError,
    RemoteError,
    RequestTooLargeError,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.observations import (
    ObservationSource,
    record_wallet_observations,
)
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    EVM_TOKEN_KINDS_TYPE,
    SPAM_PROTOCOL,
    ChainID,
    ChecksumEvmAddress,
    Price,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import combine_dicts, get_chunks, ts_now

from .constants import (
    CRYPTOPUNKS_ABI,
    CRYPTOPUNKS_ADDRESS,
    ERC1155_ABI,
    ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT,
    ZERO_ADDRESS,
)
from .contracts import EvmContract
from .decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from .interest_index import (
    IndexCallBatch,
    build_interest_index_batch,
    get_accruing_asset_flags,
)
from .nft_prices import find_nft_token_prices

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from rotkehlchen.assets.types import AssetFlag
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirerWithProxies
    from rotkehlchen.chain.structures import EvmTokenDetectionData
    from rotkehlchen.db.dbhandler import DBHandler

    from .node_inquirer import EvmNodeInquirer

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

TokenBalancesType = tuple[
    dict[ChecksumEvmAddress, dict[EvmToken, FVal]],
    dict[EvmToken, Price],
]

DetectedTokensType = dict[
    ChecksumEvmAddress,
    tuple[list[EvmToken] | None, Timestamp | None],
]
DetectedTokenBalanceAsset = Asset | EvmToken
DetectedTokenBalancesType = dict[ChecksumEvmAddress, dict[DetectedTokenBalanceAsset, FVal]]


@dataclass
class TokenChunkQueryResult:
    """Result of querying token balances for one address across chunked requests.

    Attributes:
    - balances: complete detected balances, or an empty dict if any chunk failed.
    - had_failures: True when at least one chunk could not be queried even after
      retry/split/indexer fallback handling. In that case results are considered
      unreliable for cache persistence.
    """
    balances: dict[DetectedTokenBalanceAsset, FVal]
    had_failures: bool

# 27/11/2024
# Etherscan has by far the fastest responding server if you use an API key
# The chunk length for Etherscan is limited though to 120 addresses due to the URI length.
# For all other nodes (ankr, cloudflare, flashbots) we have run some benchmarks
# with them being queried randomly with different chunk lengths.
# - They are for a single account
# - rotki knows of 5264 different ethereum tokens as of this writing
# - The code used is available in https://github.com/rotki/rotki/pull/8951
# chunk size, time, node, seed, comments
#
# 375, 5.452023983001709,  flashbots
# 375, 5.356801986694336,  flashbots , 42
# 375, 8.883646965026855,  cloudflare
# 375, 10.064039945602417, cloudflare
# 375, 6.45735502243042,   cloudflare
# 375, 5.277329921722412,  cloudflare, 80
# 375, 4.732897043228149,  ankr      , 90
# 500, 4.8045032024383545, ankr + flashbots, 90,  ankr and cloudlare had a single call out of gas
# 480, 5.05453896522522, ankr, 90, ankr had a single call out of gas. Cloudflare okey
# 460, 3.771683931350708, ankr + cloudflare, 90, only 1 request to ankr failed
# 460, 4.571718215942383, ankr + cloudflare, 90, only 1 request to ankr failed
# 460, 6.436861991882324, flashbots, 42
# 460, 3.726022243499756, flahbots + ankr, 80
# 460, 7.433700084686279, cloudflare + ankr, 460
#
# With this we have settled on a 460 chunk length since it was the highest round number that
# didn't hit any issue executing the query in the open nodes.


OTHER_MAX_TOKEN_CHUNK_LENGTH = 460

# this is a number of arguments that a pure tokensBalance contract occupies when is added
# to multicall. In total, it occupies (7 + number of tokens passed) arguments.
PURE_TOKENS_BALANCE_ARGUMENTS = 7

# max number of calls for NFTs with a token id batched in a single multicall
NFT_CALLS_CHUNK_SIZE: Final = 100

# Not filtered by address, since sqlite would then use the index of the address and go through
# all of its events instead of only the ones of the tokens that match the prefix.
TOKENS_IN_EVENTS_QUERY: Final = (
    'SELECT DISTINCT location_label, asset, '
    f"CASE WHEN type='{HistoryEventType.TRANSFER.serialize()}' THEN "
    '(SELECT address FROM chain_events_info WHERE identifier=history_events.identifier) END '
    'FROM history_events WHERE asset GLOB ? '
    "AND NOT EXISTS (SELECT 1 FROM multisettings WHERE name='ignored_asset' "
    'AND value=history_events.asset) ORDER BY asset'
)


def generate_multicall_chunks[T](
        chunk_length: int,
        addresses_to_tokens: Mapping[ChecksumEvmAddress, Sequence[T]],
) -> list[list[tuple[ChecksumEvmAddress, Sequence[T]]]]:
    """Generate appropriate num of chunks for multicall address->tokens, address->tokens query"""
    multicall_chunks = []
    free_space = chunk_length
    new_chunk = []
    for address, address_tokens in addresses_to_tokens.items():
        tokens = address_tokens
        while len(tokens) > 0:
            free_space -= PURE_TOKENS_BALANCE_ARGUMENTS
            if free_space > len(tokens):
                new_chunk.append((address, tokens))
                free_space -= len(tokens)
                tokens = []
            else:
                if free_space > 0:
                    new_chunk.append((address, tokens[:free_space]))
                    tokens = tokens[free_space:]
                multicall_chunks.append(new_chunk)
                new_chunk = []  # start new chunk
                free_space = chunk_length
    if new_chunk != []:
        multicall_chunks.append(new_chunk)
    return multicall_chunks


def get_rpc_first_chunk_size_call_order(
        evm_inquirer: EvmNodeInquirer,
        web3_node_chunk_size: int = OTHER_MAX_TOKEN_CHUNK_LENGTH,
) -> tuple[int, list[WeightedNode]]:
    """Return chunk size and RPC-first call order with indexer fallback.

    Behavior:
    - if any RPC node is connected, use RPC-only order with the web3 chunk size.
    - if no RPC node is connected but RPC nodes are configured, keep RPC nodes first and append
      the indexer as fallback, still using the web3 chunk size (lazy connect in `_query`).
    - if no RPC nodes are configured, use indexer-only order and inquirer indexer chunk size.
    """
    rpc_call_order = evm_inquirer.default_call_order(skip_indexers=True)
    if evm_inquirer.connected_to_any_node():
        return web3_node_chunk_size, rpc_call_order

    if len(rpc_call_order) == 0:
        return evm_inquirer.INDEXER_CHUNK_SIZE, [evm_inquirer.indexers_node]

    return web3_node_chunk_size, [*rpc_call_order, evm_inquirer.indexers_node]


@dataclass
class ERC721OwnershipResult:
    """Result of checking the current owner of (address, erc721 token) pairs via ownerOf.

    Attributes:
    - owned: pairs whose ownerOf call returned the paired address.
    - failed: pairs whose ownership could not be determined, because the query raised,
      the multicall returned fewer results than calls, or the ownerOf result was failed,
      empty or undecodable. They are neither owned nor not owned, so callers must not
      drop previously cached entries for them.
    - reverted: the pairs of failed whose own ownerOf call failed, was empty or
      undecodable, as happens for a burned or nonexistent token id. Unlike the rest of
      failed, the chain was reached and reported no valid owner for them.
    """
    owned: set[tuple[ChecksumEvmAddress, EvmToken]]
    failed: set[tuple[ChecksumEvmAddress, EvmToken]]
    reverted: set[tuple[ChecksumEvmAddress, EvmToken]]


def query_nft_calls(
        evm_inquirer: EvmNodeInquirer,
        calls: Sequence[tuple[ChecksumEvmAddress, str]],
        call_order: Sequence[WeightedNode] | None,
        chunk_size: int = NFT_CALLS_CHUNK_SIZE,
) -> list[tuple[bool, bytes] | None]:
    """Batch the given calls in multicalls and return a result for each of them, in order.

    A result is None if the chain was not reached for its call. A batch that needs too much gas
    is split, so that a contract that uses all of it does not fail the calls of the others. If
    it fails also on its own it counts as a failed call, since no retry can change it.
    """
    results: list[tuple[bool, bytes] | None] = []
    chunks = deque(get_chunks(calls, n=chunk_size))
    while len(chunks) != 0:
        chunk = chunks.popleft()
        try:
            outputs = evm_inquirer.multicall_2(
                calls=list(chunk),
                require_success=False,
                call_order=call_order,
            )
        except RequestTooLargeError as e:
            if len(chunk) == 1:
                log.error('NFT call to %s failed on its own due to %s', chunk[0][0], e)
                results.append((False, b''))
            else:
                half = len(chunk) // 2
                chunks.extendleft((chunk[half:], chunk[:half]))  # the first half ends up first
            continue
        except RemoteError as e:
            log.error('Failed to query %s NFT calls due to %s', len(chunk), e)
            outputs = []

        if (missing := len(chunk) - len(outputs)) > 0:
            log.error('Got no result for %s of %s NFT calls', missing, len(chunk))

        results.extend(outputs[:len(chunk)])
        results.extend([None] * missing)

    return results


def query_owned_erc721_tokens(
        evm_inquirer: EvmNodeInquirer,
        candidates: Sequence[tuple[ChecksumEvmAddress, EvmToken]],
        call_order: Sequence[WeightedNode] | None = None,
) -> ERC721OwnershipResult:
    """Check via ownerOf which of the given (address, erc721 token) pairs are currently owned.

    A positive collection-level balance does not prove ownership of a specific NFT, so each
    token id is checked individually. Tokens without a collectible id can't be checked and
    are in none of the returned sets.
    """
    erc721_contract = EvmContract(address=ZERO_ADDRESS, abi=evm_inquirer.contracts.erc721_abi)
    punks_contract = EvmContract(address=CRYPTOPUNKS_ADDRESS, abi=CRYPTOPUNKS_ABI)

    def owner_method(nft: EvmToken) -> tuple[EvmContract, str]:
        """The contract and its method that tells the owner of a token id"""
        if nft.evm_address == CRYPTOPUNKS_ADDRESS and nft.chain_id == ChainID.ETHEREUM:
            return punks_contract, 'punkIndexToAddress'
        return erc721_contract, 'ownerOf'

    checkable = [
        (address, token, int(raw_collectible_id))
        for address, token in candidates
        if (raw_collectible_id := tokenid_to_collectible_id(token.identifier)) is not None
    ]
    result = ERC721OwnershipResult(owned=set(), failed=set(), reverted=set())
    for (address, token, collectible_id), call_result in zip(checkable, query_nft_calls(
        evm_inquirer=evm_inquirer,
        calls=[
            (nft.evm_address, contract.encode(method, arguments=[nft_id]))
            for _, nft, nft_id in checkable
            for contract, method in (owner_method(nft),)
        ],
        call_order=call_order,
    ), strict=True):
        if call_result is None:
            result.failed.add((address, token))
            continue

        status, output = call_result
        if status is False or len(output) == 0:  # multicall can return success but with empty data when contract call fails  # noqa: E501
            # expected for a burned token id, such as a closed position or used option
            log.debug(
                'ownerOf call failed for token %s and address %s. '
                'The token id has no valid owner',
                token,
                address,
            )
            result.failed.add((address, token))
            result.reverted.add((address, token))
            continue

        contract, method = owner_method(token)
        try:
            owner = contract.decode(
                result=output,
                method_name=method,
                arguments=[collectible_id],
            )[0]
        except DeserializationError as e:
            log.error('Failed to read the owner of erc721 token %s due to %s', token, e)
            result.failed.add((address, token))
            result.reverted.add((address, token))
            continue

        if owner != address:
            log.debug('Address %s no longer owns erc721 token %s', address, token)
            continue

        result.owned.add((address, token))

    return result


@dataclass
class NftBalancesResult:
    """Result of querying the balance of (address, NFT) pairs, via balanceOf for ERC1155 and
    ownerOf for ERC721, whose balance is one or zero.

    Attributes:
    - balances: normalized balance of each pair whose balance is known, also if it is zero.
    - unknown: pairs for which the chain was not reached, because the query raised or the
      multicall returned fewer results than calls. Callers must not drop previously cached
      entries for them.

    Pairs whose own balanceOf call failed are in neither. The chain was reached, but the
    contract does not tell of any balance.
    """
    balances: dict[tuple[ChecksumEvmAddress, EvmToken], FVal]
    unknown: set[tuple[ChecksumEvmAddress, EvmToken]]


def query_erc1155_balances(
        evm_inquirer: EvmNodeInquirer,
        candidates: Sequence[tuple[ChecksumEvmAddress, EvmToken]],
        call_order: Sequence[WeightedNode] | None = None,
) -> NftBalancesResult:
    """Query the balance of the given (address, erc1155 token) pairs.

    The balanceOf of ERC1155 also takes the token id, so the balance scan contract used for
    ERC20 can't be used.
    """
    contract = EvmContract(address=ZERO_ADDRESS, abi=ERC1155_ABI)
    checkable = [
        (address, token, [address, int(raw_collectible_id)])
        for address, token in candidates
        if (raw_collectible_id := tokenid_to_collectible_id(token.identifier)) is not None
    ]
    result = NftBalancesResult(balances={}, unknown=set())
    for (address, token, arguments), call_result in zip(checkable, query_nft_calls(
        evm_inquirer=evm_inquirer,
        calls=[
            (token.evm_address, contract.encode('balanceOf', arguments=arguments))
            for _, token, arguments in checkable
        ],
        call_order=call_order,
    ), strict=True):
        if call_result is None:
            result.unknown.add((address, token))
            continue

        status, output = call_result
        if status is False or len(output) == 0:
            log.debug('balanceOf call failed for token %s and address %s', token, address)
            continue

        try:
            raw_balance = contract.decode(
                result=output,
                method_name='balanceOf',
                arguments=arguments,
            )[0]
        except DeserializationError as e:
            log.error('Failed to read the balance of erc1155 token %s due to %s', token, e)
            continue

        result.balances[address, token] = token_normalized_value(raw_balance, token)

    return result


class EvmTokens(ABC):  # noqa: B024
    INDEXER_CHUNK_SIZE = ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT

    def __init__(
            self,
            database: DBHandler,
            evm_inquirer: EvmNodeInquirer,
            token_exceptions: set[ChecksumEvmAddress] | None = None,
    ):
        self.db = database
        self.evm_inquirer = evm_inquirer
        self.token_exceptions = token_exceptions if token_exceptions is not None else set()
        self._detection_locks: dict[ChecksumEvmAddress, Lock] = {}
        self.INDEXER_CHUNK_SIZE = evm_inquirer.INDEXER_CHUNK_SIZE

    def get_token_balances(
            self,
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            call_order: Sequence[WeightedNode] | None,
            scan: TokenScan | None = None,
    ) -> dict[DetectedTokenBalanceAsset, FVal]:
        """Query multiple token balances for a wallet address.
        Returns Asset objects instead of EvmTokens for performance optimization since
        we avoid loading from the database extra information not used here.

        May raise:
        - RemoteError if an external service such as Etherscan is queried and
          there is a problem with its query.
        - BadFunctionCallOutput if a local node is used and the contract for the
          token has no code. That means the chain is not synced
        """
        log.debug(
            f'Querying {self.evm_inquirer.chain_name} for multi token address balances',
            address=address,
            tokens_num=len(tokens),
        )
        balances: dict[DetectedTokenBalanceAsset, FVal] = defaultdict(FVal)
        # RequestTooLargeError and RemoteError (its parent) are intentionally not caught here.
        # Callers reduce the chunk size and retry on the former, and mark the detection as failed
        # on the latter to avoid overwriting the cached tokens with a partial result.
        result = self.evm_inquirer.call_contract(
            contract_address=self.evm_inquirer.contract_scan.address,
            abi=self.evm_inquirer.contract_scan.abi,
            scan=scan if scan is not None else TokenScan(size=len(tokens)),
            method_name='tokens_balance',
            arguments=[address, [x.address for x in tokens]],
            call_order=call_order,
        )

        try:
            for token_balance, token in zip(result, tokens, strict=True):
                if token_balance == 0:
                    continue

                normalized_balance = token_normalized_value_decimals(
                    token_amount=token_balance,
                    token_decimals=token.decimals,
                )
                log.debug(
                    f'Found {self.evm_inquirer.chain_name} {token.identifier} '
                    f'token balance for {address} and balance {normalized_balance}',
                )
                balances[EvmToken(token.identifier)] += normalized_balance
        except ValueError as e:
            # A shorter response than the queried token list is a partial result, not an empty
            # balance. It must not be treated as successful coverage: the omitted tokens would
            # otherwise look like certified zeros, so fail this chunk and let the caller mark
            # the whole address as failed.
            log.error(
                f'{self.evm_inquirer.chain_name} tokensBalance returned different length '
                f'of results({len(result)}) to amount of tokens ({len(tokens)}).'
                f'{result=}.{tokens=}',
            )
            raise RemoteError(
                f'{self.evm_inquirer.chain_name} tokensBalance returned {len(result)} results '
                f'for {len(tokens)} tokens',
                cause=FailureCause.BAD_DATA,
            ) from e

        return balances

    def _decode_multicall_token_balances(
            self,
            chunk: list[tuple[ChecksumEvmAddress, Sequence[EvmToken]]],
            raw_results: Sequence[bytes],
            encode_arguments: list[list],
    ) -> dict[ChecksumEvmAddress, dict[EvmToken, FVal]]:
        balances: dict[ChecksumEvmAddress, dict[EvmToken, FVal]] = defaultdict(lambda: defaultdict(FVal))  # noqa: E501
        for (address, tokens), result, args in zip(chunk, raw_results, encode_arguments, strict=True):  # noqa: E501
            try:
                decoded_result = self.evm_inquirer.contract_scan.decode(
                    result=result,
                    method_name='tokens_balance',
                    arguments=args,
                )[0]
            except DeserializationError as e:
                raise RemoteError(
                    f'Invalid tokens_balance response for {address} on '
                    f'{self.evm_inquirer.chain_name}: {e}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            if len(decoded_result) != len(tokens):
                raise RemoteError(
                    f'tokens_balance returned {len(decoded_result)} balances for '
                    f'{len(tokens)} tokens at {address} on {self.evm_inquirer.chain_name}',
                    cause=FailureCause.BAD_DATA,
                )
            for token, token_balance in zip(tokens, decoded_result, strict=True):
                if token_balance == 0:
                    continue

                normalized_balance = token_normalized_value(token_balance, token)
                log.debug(
                    'Found %s %s(%s) token balance for %s and balance %s',
                    self.evm_inquirer.chain_name,
                    token.symbol,
                    token.evm_address,
                    address,
                    normalized_balance,
                )
                balances[address][token] += normalized_balance
        return balances

    def _split_and_query_multicall_balances_and_indices(
            self,
            chunk: list[tuple[ChecksumEvmAddress, Sequence[EvmToken]]],
            accruing_flags: Mapping[str, AssetFlag],
            call_order: Sequence[WeightedNode] | None,
            skip_if_no_indices: bool = False,
    ) -> tuple[
        dict[ChecksumEvmAddress, dict[EvmToken, FVal]],
        dict[ChecksumEvmAddress, dict[str, int]],
    ]:
        if len(chunk) > 1:
            mid = len(chunk) // 2
            split_chunks = (chunk[:mid], chunk[mid:])
        elif len(chunk) == 1 and len(chunk[0][1]) > 1:
            address, tokens = chunk[0]
            mid = len(tokens) // 2
            split_chunks = ([(address, tokens[:mid])], [(address, tokens[mid:])])
        else:
            raise RequestTooLargeError(
                f'{self.evm_inquirer.chain_name} accruing multicall_2 request too large '
                'for a single token chunk',
            )

        merged_balances: dict[ChecksumEvmAddress, dict[EvmToken, FVal]] = defaultdict(lambda: defaultdict(FVal))  # noqa: E501
        merged_indices: dict[ChecksumEvmAddress, dict[str, int]] = defaultdict(dict)
        for sub_chunk in split_chunks:
            sub_balances, sub_indices = self._get_multicall_token_balances_and_indices(
                chunk=sub_chunk,
                accruing_flags=accruing_flags,
                call_order=call_order,
                skip_if_no_indices=skip_if_no_indices,
            )
            for address, token_balances in sub_balances.items():
                for token, balance in token_balances.items():
                    merged_balances[address][token] += balance
            for address, indices in sub_indices.items():
                merged_indices[address].update(indices)
        return merged_balances, dict(merged_indices)

    def _get_multicall_token_balances_and_indices(
            self,
            chunk: list[tuple[ChecksumEvmAddress, Sequence[EvmToken]]],
            accruing_flags: Mapping[str, AssetFlag],
            call_order: Sequence[WeightedNode] | None = None,
            skip_if_no_indices: bool = False,
    ) -> tuple[
        dict[ChecksumEvmAddress, dict[EvmToken, FVal]],
        dict[ChecksumEvmAddress, dict[str, int]],
    ]:
        """Query token balances for a chunk and atomically capture reserve indices for accruing
        tokens in the same multicall block.

        When the chunk contains no accruing tokens with resolvable index calls, executes the
        standard ``multicall`` path with zero extra sub-calls (or returns empty immediately when
        ``skip_if_no_indices`` is True). Otherwise bundles balance calls and deduplicated reserve
        index calls into one ``multicall_2(require_success=False)`` so a reverted index call
        leaves ``observation_index`` unset without failing balance retrieval.

        May raise:
        - RemoteError if the multicall or any balance sub-call fails.
        """
        index_batch = (
            build_interest_index_batch(
                tokens=[token for _, tokens in chunk for token in tokens],
                accruing_flags=accruing_flags,
                evm_inquirer=self.evm_inquirer,
                call_order=call_order,
            )
            if len(accruing_flags) != 0
            else IndexCallBatch(raw_calls=[], token_to_call_idx={})
        )
        if len(index_batch.raw_calls) == 0:
            if skip_if_no_indices:
                return {}, {}
            return self._get_multicall_token_balances(chunk=chunk, call_order=call_order), {}

        balance_calls, encode_arguments = self._balance_calls(chunk)
        all_calls = [*balance_calls, *index_batch.raw_calls]
        # _query accepts the first successful outer response. Validate each provider's
        # required balances before accepting its indices or moving to the next provider.
        if call_order is None:
            call_order = self.evm_inquirer.default_call_order(skip_indexers=True)
        rpc_nodes = [node for node in call_order if node.node_info.name != EVM_INDEXERS_NODE_NAME]
        balance_count = len(balance_calls)
        split_required = False
        for node in [*rpc_nodes, self.evm_inquirer.indexers_node]:
            is_indexer = node.node_info.name == EVM_INDEXERS_NODE_NAME
            if is_indexer and split_required and (len(chunk) > 1 or len(chunk[0][1]) > 1):
                break  # retry smaller chunks on RPC nodes first
            try:
                outputs = self.evm_inquirer.multicall_2(
                    calls=all_calls,
                    require_success=False,
                    call_order=[node],
                )
                if len(outputs) < balance_count:
                    raise RemoteError(
                        f'{self.evm_inquirer.chain_name} returned {len(outputs)} results '
                        f'for {balance_count} balance calls',
                        cause=FailureCause.BAD_DATA,
                    )

                raw_balance_results_list: list[bytes] = []
                for status, raw_output in outputs[:balance_count]:
                    if status is False or len(raw_output) == 0:
                        raise RemoteError(
                            f'{self.evm_inquirer.chain_name} tokensBalance sub-call '
                            'failed in multicall_2',
                            cause=FailureCause.NETWORK,
                        )
                    raw_balance_results_list.append(raw_output)

                balances = self._decode_multicall_token_balances(
                    chunk=chunk,
                    raw_results=raw_balance_results_list,
                    encode_arguments=encode_arguments,
                )
            except RequestTooLargeError:
                split_required = True
                continue
            except RemoteError as e:
                if is_indexer:
                    raise
                log.warning('Failed balance batch on %s: %s', node.node_info.name, e)
                continue

            token_indices = index_batch.decode(outputs[balance_count:])
            observation_indices: dict[ChecksumEvmAddress, dict[str, int]] = {}
            for address, tokens in chunk:
                address_indices = {
                    token.identifier: token_index
                    for token in tokens
                    if (token_index := token_indices.get(token)) is not None
                }
                if len(address_indices) != 0:
                    observation_indices[address] = address_indices

            return balances, observation_indices

        return self._split_and_query_multicall_balances_and_indices(
            chunk=chunk,
            accruing_flags=accruing_flags,
            call_order=call_order,
            skip_if_no_indices=skip_if_no_indices,
        )

    def _get_multicall_token_balances(
            self,
            chunk: list[tuple[ChecksumEvmAddress, Sequence[EvmToken]]],
            call_order: Sequence[WeightedNode] | None = None,
    ) -> dict[ChecksumEvmAddress, dict[EvmToken, FVal]]:
        """Gets token balances from a chunk of address -> token address

        May raise:
        - RemoteError if no result is queried in multicall
        """
        calls, arguments = self._balance_calls(chunk)
        return self._decode_multicall_token_balances(
            chunk=chunk,
            raw_results=self.evm_inquirer.multicall(calls=calls, call_order=call_order),
            encode_arguments=arguments,
        )

    def _balance_calls(
            self,
            chunk: list[tuple[ChecksumEvmAddress, Sequence[EvmToken]]],
    ) -> tuple[list[tuple[ChecksumEvmAddress, str]], list[list]]:
        balance_calls: list[tuple[ChecksumEvmAddress, str]] = []
        encode_arguments: list[list] = []
        for address, tokens in chunk:
            args = [address, [token.evm_address for token in tokens]]
            encode_arguments.append(args)
            balance_calls.append(
                (
                    self.evm_inquirer.contract_scan.address,
                    self.evm_inquirer.contract_scan.encode(
                        method_name='tokens_balance',
                        arguments=args,
                    ),
                ),
            )

        return balance_calls, encode_arguments

    def _query_chunks(
            self,
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            chunk_size: int,
            call_order: list[WeightedNode],
    ) -> TokenChunkQueryResult:
        """Scan in order, retrying the same offset with a smaller budget on size errors.

        Only complete coverage is cacheable. Stop this address as soon as recovery
        is exhausted so a failed scan cannot publish partial balances or false zeros.
        """
        balances: dict[DetectedTokenBalanceAsset, FVal] = defaultdict(FVal)
        scan = TokenScan()
        initial_size = chunk_size
        order = call_order
        split_ends: list[int] = []
        local_splits = 0
        while scan.offset < len(tokens):
            checkpoint()
            maximum = chunk_size
            if order:
                maximum = min(maximum, self.evm_inquirer.token_scan_size(order, scan))
            end = split_ends[-1] if split_ends else len(tokens)
            scan.size = next_scan_size(end - scan.offset, maximum)
            exhausted_before = len(scan.exhausted)
            try:
                new_balances = self.get_token_balances(
                    address=address,
                    tokens=tokens[scan.offset:scan.offset + scan.size],
                    call_order=order,
                    scan=scan,
                )
            except ScanSizeError as e:
                if e.local_split and local_splits < MAX_LOCAL_SPLITS:
                    local_splits += 1
                    if end > scan.offset + scan.size:
                        split_ends.append(scan.offset + scan.size)
                    split_ends.append(scan.offset + e.retry_size)
                else:
                    split_ends.clear()
                    chunk_size = max(MIN_SCAN_SIZE, e.retry_size)
                continue

            except RequestTooLargeError:
                if scan.size > self.INDEXER_CHUNK_SIZE:
                    chunk_size = max(self.INDEXER_CHUNK_SIZE, scan.size // 2)
                    continue

                if self.evm_inquirer.indexers_node not in order:
                    order = [self.evm_inquirer.indexers_node]
                    if len(scan.exhausted) > exhausted_before:
                        # The RPC failed even at the floor. Use normal indexer chunks
                        # for the rest of this address instead of repeating that failure.
                        call_order = order
                        split_ends.clear()
                        chunk_size = self.INDEXER_CHUNK_SIZE
                    continue

                log.error(
                    'Indexer token scan too large for %s on %s',
                    address, self.evm_inquirer.chain_name,
                )
                return TokenChunkQueryResult(balances={}, had_failures=True)
            except RemoteError as e:
                log.error(
                    '%s tokensBalance call failed for address %s. Skipping cache update: %s',
                    self.evm_inquirer.chain_name, address, e,
                )
                return TokenChunkQueryResult(balances={}, had_failures=True)

            balances = combine_dicts(balances, new_balances)
            scan.offset += scan.size
            if len(scan.exhausted) > exhausted_before:
                split_ends.clear()
                chunk_size = initial_size
            elif split_ends and scan.offset == split_ends[-1]:
                split_ends.pop()
            order = call_order

        return TokenChunkQueryResult(balances=balances, had_failures=False)

    def _compute_detected_tokens_info(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            only_cache: bool = False,  # pylint: disable=unused-argument
    ) -> DetectedTokensType:
        """
        Generate a structure that contains information about the addresses that tokens
        were requested for.
        It generates a dictionary where key is an address and value is
        either a list of tokens or the timestamp of the last tokens query for that address.
        """
        addresses_info = {}
        token_exceptions = self._per_chain_token_exceptions()
        with self.db.conn.read_ctx() as cursor:
            for address in addresses:
                addresses_info[address] = self.db.get_tokens_for_address(
                    cursor=cursor,
                    address=address,
                    blockchain=self.evm_inquirer.blockchain,
                    token_exceptions=token_exceptions,
                )

        return addresses_info

    def _query_accruing_token_indices_for_detected(
            self,
            detected_erc20_tokens: dict[ChecksumEvmAddress, list[Asset]],
            detected_erc20_balances: DetectedTokenBalancesType,
            failed_detection_addresses: set[ChecksumEvmAddress],
    ) -> dict[ChecksumEvmAddress, dict[str, int]]:
        """Run an atomic balance + reserve index multicall for newly detected non-zero accruing
        tokens so detection observations carry a same-block ``(amount, index)`` pair.

        Failures are logged and degraded gracefully (keeping the original detected balance with
        no ``observation_index``) so token detection itself never fails.
        """
        if len(accruing_flags := get_accruing_asset_flags()) == 0:
            return {}

        accruing_by_address: dict[ChecksumEvmAddress, list[EvmToken]] = {}
        detected_assets: dict[tuple[ChecksumEvmAddress, str], DetectedTokenBalanceAsset] = {}
        for address, balances in detected_erc20_balances.items():
            if address in failed_detection_addresses:
                continue
            address_tokens: list[EvmToken] = []
            for asset, amount in balances.items():
                if amount <= ZERO or asset.identifier not in accruing_flags:
                    continue
                token = asset if isinstance(asset, EvmToken) else EvmToken(asset.identifier)
                address_tokens.append(token)
                detected_assets[address, token.identifier] = asset
            if len(address_tokens) != 0:
                accruing_by_address[address] = address_tokens

        if len(accruing_by_address) == 0:
            return {}

        chunk_size, call_order = self._get_token_detection_chunk_size_call_order()
        observation_indices: dict[ChecksumEvmAddress, dict[str, int]] = defaultdict(dict)
        for chunk in generate_multicall_chunks(
            chunk_length=chunk_size,
            addresses_to_tokens=accruing_by_address,
        ):
            try:
                refreshed_balances, chunk_indices = self._get_multicall_token_balances_and_indices(
                    chunk=chunk,
                    accruing_flags=accruing_flags,
                    call_order=call_order,
                    skip_if_no_indices=True,
                )
            except RemoteError as e:
                log.warning(
                    'Failed atomic balance and reserve index multicall during %s token detection: %s',  # noqa: E501
                    self.evm_inquirer.chain_name,
                    e,
                )
                continue

            for address, chunk_tokens in chunk:
                if not (address_indices := chunk_indices.get(address)):
                    continue

                address_refreshed = refreshed_balances.get(address, {})
                for token in chunk_tokens:
                    if (token_index := address_indices.get(token.identifier)) is None:
                        continue

                    asset = detected_assets[address, token.identifier]
                    refreshed_balance = address_refreshed.get(token, ZERO)
                    if refreshed_balance == ZERO:
                        detected_erc20_balances[address].pop(asset, None)
                        if address in detected_erc20_tokens:
                            detected_erc20_tokens[address] = [
                                detected for detected in detected_erc20_tokens[address]
                                if detected.identifier != token.identifier
                            ]
                    else:
                        detected_erc20_balances[address][asset] = refreshed_balance

                    observation_indices[address][token.identifier] = token_index

        return dict(observation_indices)

    def _query_new_tokens(self, addresses: Sequence[ChecksumEvmAddress]) -> None:
        """Lock each batch before taking its candidate snapshot, including proxy batches.

        Release the owner's locks before scanning proxies, which can be tracked themselves.
        """
        with ExitStack() as locks:
            for address in sorted(set(addresses)):
                locks.enter_context(self._detection_locks.setdefault(address, Lock()))
            self._detect_and_save_tokens(addresses)

    def _detect_and_save_tokens(self, addresses: Sequence[ChecksumEvmAddress]) -> None:
        """Run token detection and persist results for the given addresses.

        Cache-safety behavior:
        - ERC20 detection returns both detected tokens and addresses with failed detection.
        - Any address in the failed set is considered unreliable for this run and is not
          persisted to the token cache (even if partial tokens were detected).
        - NFT detection is executed only for addresses that did not fail ERC20 detection.

        This avoids destructive cache overwrites (e.g. replacing previously cached tokens with
        an empty/partial list after a failed detection query).
        """
        observed_at = ts_now()  # before the queries, so the observation never postdates them
        erc20_tokens, erc721_tokens = GlobalDBHandler.get_token_detection_data(
            chain_id=self.evm_inquirer.chain_id,
            exceptions=self._get_token_exceptions(),
        )
        detected_erc20_tokens, failed_detection_addresses, detected_balances = self._detect_tokens(
            addresses=addresses,
            tokens_to_check=erc20_tokens,
        )
        observation_indices_per_address = self._query_accruing_token_indices_for_detected(
            detected_erc20_tokens=detected_erc20_tokens,
            detected_erc20_balances=detected_balances,
            failed_detection_addresses=failed_detection_addresses,
        )
        nft_addresses = [x for x in addresses if x not in failed_detection_addresses]
        nft_module_candidates = self._get_nft_module_candidates(nft_addresses)
        detected_nfts, erc721_result = self._detect_erc721_tokens(
            addresses=nft_addresses,
            tokens_to_check=erc721_tokens,
            detected_tokens=detected_erc20_tokens,
            extra_candidates=nft_module_candidates,
        )
        all_detected_tokens, erc1155_result = self._detect_erc1155_tokens(
            addresses=nft_addresses,
            detected_tokens=detected_nfts,
            extra_candidates=nft_module_candidates,
        )
        queried_nfts: defaultdict[ChecksumEvmAddress, set[str]] = defaultdict(set)
        unknown_nfts: defaultdict[ChecksumEvmAddress, set[str]] = defaultdict(set)
        for result in (erc721_result, erc1155_result):
            for (address, token), balance in result.balances.items():
                queried_nfts[address].add(token.identifier)
                if balance != ZERO:
                    detected_balances.setdefault(address, {})[token] = balance

            for address, token in result.unknown:
                unknown_nfts[address].add(token.identifier)

        with self.db.user_write() as write_cursor:
            self.db.set_blockchain_detected_token_balances_cache(
                write_cursor=write_cursor,
                blockchain=self.evm_inquirer.blockchain,
                balances_per_address=detected_balances,
                failed_detection_addresses=failed_detection_addresses,
                queried_assets=tuple(token.identifier for token in erc20_tokens),
                queried_nfts=queried_nfts,
                unknown_nfts=unknown_nfts,
                observed_at=observed_at,
                observation_indices_per_address=observation_indices_per_address,
            )
            self.db.delete_balances_cache_if_chain_disabled(
                write_cursor=write_cursor,
                blockchain=self.evm_inquirer.blockchain,
            )
            for address, detected_tokens in all_detected_tokens.items():
                if address in failed_detection_addresses:
                    log.warning(
                        f'{self.evm_inquirer.chain_name} token detection failed '
                        f'for address {address}. '
                        'Skipping cache update to avoid persisting incomplete token results.',
                    )
                    continue

                self.db.save_tokens_for_address(
                    write_cursor=write_cursor,
                    address=address,
                    blockchain=self.evm_inquirer.blockchain,
                    tokens=detected_tokens,
                )

    def _detect_erc721_tokens(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            tokens_to_check: list[EvmTokenDetectionData],
            detected_tokens: dict[ChecksumEvmAddress, list[Asset]],
            extra_candidates: Mapping[ChecksumEvmAddress, Sequence[EvmToken]],
    ) -> tuple[dict[ChecksumEvmAddress, list[Asset]], NftBalancesResult]:
        """Add to the detected tokens the ERC-721 tokens that the given addresses own.

        The candidates of each address are the tokens it holds according to its events, and
        its `extra_candidates`, and previously detected Uniswap V3 positions. The chain
        tells which of them it owns.

        Returns the detected tokens and the result of the ownership queries of all addresses.
        """
        all_results = NftBalancesResult(balances={}, unknown=set())
        historical_balance_manager = HistoricalBalancesManager(self.db)
        assets_to_check = tuple(Asset(x.identifier) for x in tokens_to_check)
        chain_id = self.evm_inquirer.chain_id
        manager = UNISWAP_V3_NFT_MANAGER_ADDRESSES.get(chain_id)
        position_ids = {x.identifier for x in tokens_to_check if x.address == manager}
        for address in addresses:
            # a dict instead of a set to keep the order
            candidates = dict.fromkeys(
                token for token in extra_candidates.get(address, ())
                if token.token_kind == TokenKind.ERC721
            )
            if len(assets_to_check) != 0:
                try:
                    candidates |= dict.fromkeys(
                        historical_balance_manager.get_erc721_tokens_balances(
                            assets=assets_to_check,
                            address=address,
                        ),
                    )
                except NotFoundError:
                    pass  # Positions discovered on demand may have no local history.
                except DeserializationError as e:
                    log.error(
                        'Failed to get erc721 token balances for %s due to %s. Skipping.',
                        address,
                        e,
                    )

            # Append cache-only positions so a warm cache preserves the history multicall order.
            if manager is not None and position_ids:
                with self.db.conn.read_ctx() as cursor:
                    candidates.update(dict.fromkeys(
                        EvmToken(identifier) for (identifier,) in cursor.execute(
                            'SELECT value FROM evm_accounts_details WHERE account=? AND '
                            'chain_id=? AND key=? AND value GLOB ?',
                            self._position_cache_filter(address, manager),
                        ) if identifier in position_ids
                    ))

            if len(candidates) == 0:
                continue

            ownership = query_owned_erc721_tokens(
                evm_inquirer=self.evm_inquirer,
                candidates=[(address, token) for token in candidates],
            )
            # A reverted ownerOf is no unknown, the token id has no valid owner, so keeping it
            # would check it on every refresh.
            unknown = ownership.failed - ownership.reverted
            kept = {*ownership.owned, *((address, token) for token in self._get_cached_nfts(
                address=address,
                unknown=[token for _, token in unknown],
            ))}
            detected_tokens[address].extend(
                token for token in candidates if (address, token) in kept
            )
            all_results.unknown.update(unknown)
            all_results.balances.update({
                (address, token): ONE if (address, token) in ownership.owned else ZERO
                for token in candidates
                if (
                    (address, token) not in unknown and
                    tokenid_to_collectible_id(token.identifier) is not None
                )
            })

        return detected_tokens, all_results

    def _get_cached_nfts(
            self,
            address: ChecksumEvmAddress,
            unknown: list[EvmToken],
    ) -> list[EvmToken]:
        """Returns which of the given NFTs, for which the chain could not be reached, are already
        detected for the address. The cache gets replaced with the detected tokens, so they have
        to be kept instead of dropped."""
        if len(unknown) == 0:
            return []

        with self.db.conn.read_ctx() as cursor:
            cached_ids = self.db.get_cached_token_ids(
                cursor=cursor,
                address=address,
                chain_id=self.evm_inquirer.chain_id,
                token_ids=[token.identifier for token in unknown],
            )
        log.warning(
            'Could not check %s NFTs of %s in %s. '
            'Keeping the %s of them that were already detected.',
            len(unknown),
            address,
            self.evm_inquirer.chain_name,
            len(cached_ids),
        )
        return [token for token in unknown if token.identifier in cached_ids]

    def _detect_erc1155_tokens(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            detected_tokens: dict[ChecksumEvmAddress, list[Asset]],
            extra_candidates: Mapping[ChecksumEvmAddress, Sequence[EvmToken]],
    ) -> tuple[dict[ChecksumEvmAddress, list[Asset]], NftBalancesResult]:
        """Add to the detected tokens the ERC1155 tokens that the given addresses hold.

        All tokens that an address has events with are checked, and not only the ones with a
        positive balance in the events, since some transfers may be missing. Its
        `extra_candidates` are checked too. A transfer between tracked addresses has one
        event with the sender as its location label and the recipient as its address.

        Returns the detected tokens and the result of the balance queries of all addresses.
        """
        all_results = NftBalancesResult(balances={}, unknown=set())
        prefix = evm_address_to_identifier(
            address='',
            chain_id=self.evm_inquirer.chain_id,
            token_type=TokenKind.ERC1155,
        )
        identifiers: defaultdict[str | None, dict[str, None]] = defaultdict(dict)
        with self.db.conn.read_ctx() as cursor:
            for location_label, identifier, recipient in cursor.execute(
                TOKENS_IN_EVENTS_QUERY,
                (f'{prefix}*',),
            ):
                identifiers[location_label][identifier] = None
                if recipient is not None:
                    identifiers[recipient][identifier] = None

        for address in addresses:
            tokens = []
            for identifier in (known_ids := identifiers[address]):
                try:
                    tokens.append(EvmToken(identifier))
                except (UnknownAsset, WrongAssetType) as e:
                    log.error('Skipping the detection of erc1155 token %s due to %s', identifier, e)  # noqa: E501

            tokens.extend(
                token for token in extra_candidates.get(address, ())
                if token.token_kind == TokenKind.ERC1155 and token.identifier not in known_ids
            )
            result = query_erc1155_balances(
                evm_inquirer=self.evm_inquirer,
                candidates=[(address, token) for token in tokens],
            )
            detected_tokens[address].extend(
                token for (_, token), balance in result.balances.items() if balance != ZERO
            )
            detected_tokens[address].extend(self._get_cached_nfts(
                address=address,
                unknown=[token for _, token in result.unknown],
            ))
            all_results.balances.update(result.balances)
            all_results.unknown.update(result.unknown)

        return detected_tokens, all_results

    def _get_nft_module_candidates(
            self,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> dict[ChecksumEvmAddress, list[EvmToken]]:
        """Returns the tokens of the NFTs that the NFT module has stored for each address.

        The module can know of NFTs that no event has, but it may also be outdated. So these only
        tell which tokens to check on chain. Those that rotki does not know yet are created.
        An NFT that the user ignored in the module is checked too, so that it is still listed as
        ignored if it is held.
        """
        candidates: defaultdict[ChecksumEvmAddress, list[EvmToken]] = defaultdict(list)
        if self.evm_inquirer.chain_id != ChainID.ETHEREUM:  # the module only queries Ethereum
            return candidates

        with self.db.conn.read_ctx() as cursor:
            ignored_ids = self.db.get_ignored_asset_ids(cursor)
            rows = cursor.execute(
                'SELECT owner_address, identifier, name, collection_name FROM nfts '
                f'WHERE owner_address IN ({",".join("?" * len(addresses))}) ORDER BY identifier',
                tuple(addresses),
            ).fetchall()

        exceptions = self._per_chain_token_exceptions()
        for address, nft_id, name, collection_name in rows:
            if (
                (nft := Nft(nft_id)).evm_address in exceptions or
                (token_id := nft.to_token_identifier()) is None or
                token_id in ignored_ids
            ):
                continue

            token_kind: EVM_TOKEN_KINDS_TYPE = (
                TokenKind.ERC1155 if '/erc1155:' in token_id else TokenKind.ERC721
            )
            if is_spam_contract(
                address=nft.evm_address,
                chain_id=self.evm_inquirer.chain_id,
                token_kind=token_kind,
            ):
                continue

            fallback_name = collection_name or name or nft.evm_address
            try:
                token = get_or_create_evm_token(
                    userdb=self.db,
                    evm_address=nft.evm_address,
                    chain_id=self.evm_inquirer.chain_id,
                    token_kind=token_kind,
                    collectible_id=tokenid_to_collectible_id(token_id),
                    evm_inquirer=self.evm_inquirer,
                    # contracts such as the one of ENS have no name and symbol
                    fallback_name=fallback_name,
                    fallback_symbol=fallback_name,
                    fallback_decimals=0,
                    # the user already sees it in the NFTs, so it is not news
                    encounter=TokenEncounterInfo(should_notify=False),
                )
            except (NotERC721Conformant, InputError) as e:
                log.error('Skipping the detection of NFT %s due to %s', nft_id, e)
                continue

            if token.protocol != SPAM_PROTOCOL:
                candidates[address].append(token)

        return candidates

    def save_held_nft_module_tokens(self, addresses: Sequence[ChecksumEvmAddress]) -> None:
        """Checks on chain the NFTs of the NFT module that are not in the cached balances, and
        saves those that are held, so that they don't have to wait for a balance query.

        The detected tokens can't tell which ones to check. An NFT that was sold stays in them
        until the next token detection, so one that was bought back would be missed."""
        if len(module_tokens := self._get_nft_module_candidates(addresses)) == 0:
            return

        with self.db.conn.read_ctx() as cursor:
            cached = set(cursor.execute(
                'SELECT address, asset FROM blockchain_balances_cache WHERE blockchain=? '
                'AND category=?',
                (self.evm_inquirer.blockchain.serialize(), BalanceType.ASSET.serialize_for_db()),
            ))

        if len(candidates := [
            (address, token) for address, tokens in module_tokens.items() for token in tokens
            if (address, token.identifier) not in cached
        ]) == 0:
            return

        held: defaultdict[ChecksumEvmAddress, dict[EvmToken, FVal]] = defaultdict(dict)
        for address, token in query_owned_erc721_tokens(
            evm_inquirer=self.evm_inquirer,
            candidates=[x for x in candidates if x[1].token_kind == TokenKind.ERC721],
        ).owned:
            held[address][token] = ONE
        for (address, token), balance in query_erc1155_balances(
            evm_inquirer=self.evm_inquirer,
            candidates=[x for x in candidates if x[1].token_kind == TokenKind.ERC1155],
        ).balances.items():
            if balance != ZERO:
                held[address][token] = balance

        with self.db.conn.write_ctx() as write_cursor:
            for address, balances in held.items():
                self.db.add_tokens_for_address(
                    write_cursor=write_cursor,
                    address=address,
                    blockchain=self.evm_inquirer.blockchain,
                    tokens=balances,
                )
                write_cursor.executemany(
                    'INSERT OR REPLACE INTO blockchain_balances_cache('
                    'blockchain, address, asset, label, category, amount'
                    ') VALUES (?, ?, ?, ?, ?, ?)',
                    [(
                        self.evm_inquirer.blockchain.serialize(),
                        address,
                        token.identifier,
                        token.protocol or DEFAULT_BALANCE_LABEL,
                        BalanceType.ASSET.serialize_for_db(),
                        str(balance),
                    ) for token, balance in balances.items()],
                )
            self.db.delete_balances_cache_if_chain_disabled(
                write_cursor=write_cursor,
                blockchain=self.evm_inquirer.blockchain,
            )

    def _position_cache_filter(
            self,
            address: ChecksumEvmAddress,
            manager: ChecksumEvmAddress,
    ) -> tuple[ChecksumEvmAddress, int, str, str]:
        """Restrict the cache read or replacement to this owner's NFTs from one manager."""
        chain_id = self.evm_inquirer.chain_id
        return (
            address, chain_id.serialize_for_db(), EVM_ACCOUNTS_DETAILS_TOKENS,
            evm_address_to_identifier(manager, chain_id, TokenKind.ERC721, '*'),
        )

    def _query_uniswap_v3_positions(
            self,
            manager: EvmContract,
            address: ChecksumEvmAddress,
    ) -> list[int] | None:
        """Return None if the enumeration is incomplete or ownership changed during a scan."""
        count = manager.call(
            node_inquirer=self.evm_inquirer,
            method_name='balanceOf',
            arguments=[address],
        )
        if count > sys.maxsize:  # An invalid uint256 balance would overflow len(range(count)).
            return None

        position_ids: list[int] = []
        for indices in get_chunks(range(count), n=NFT_CALLS_CHUNK_SIZE):
            batch = self.evm_inquirer.multicall_specific(
                contract=manager,
                method_name='tokenOfOwnerByIndex',
                arguments=[[address, i] for i in indices],
            )
            if len(batch) != len(indices):
                return None

            position_ids.extend(entry[0] for entry in batch)

        if len(set(position_ids)) != count:
            return None

        # A transfer out followed by a transfer in can move an unseen position to an
        # index already read. Even a single multicall may be split across RPC requests.
        for ids in get_chunks(position_ids, n=NFT_CALLS_CHUNK_SIZE):
            checks = self.evm_inquirer.multicall(calls=[
                (manager.address, manager.encode('balanceOf', [address])),
                *((manager.address, manager.encode('ownerOf', [token_id])) for token_id in ids),
            ])
            if (
                len(checks) != 1 + len(ids) or
                manager.decode(checks[0], 'balanceOf', [address])[0] != count or
                any(
                    manager.decode(output, 'ownerOf', [token_id])[0] != address
                    for token_id, output in zip(ids, checks[1:], strict=True)
                )
            ):
                return None

        return position_ids

    def detect_uniswap_v3_positions(self, address: ChecksumEvmAddress) -> int:
        """Enumerate directly held position NFTs only on explicit request.

        Finish every batch before replacing this account's position candidates. An incomplete
        enumeration (including transfers between batches) must not clear known positions.
        """
        with self._detection_locks.setdefault(address, Lock()):
            return self._detect_uniswap_v3_positions(address)

    def _detect_uniswap_v3_positions(self, address: ChecksumEvmAddress) -> int:
        chain_id = self.evm_inquirer.chain_id
        manager = EvmContract(
            address=UNISWAP_V3_NFT_MANAGER_ADDRESSES[chain_id],
            abi=self.evm_inquirer.contracts.erc721_abi,
        )
        if (position_ids := self._query_uniswap_v3_positions(manager, address)) is None:
            raise RemoteError(
                f'Incomplete Uniswap V3 position list for {address}. Please retry.',
                cause=FailureCause.BAD_DATA,
            )

        disabled = CachedSettings().get_settings().disabled_chain_queries.get(
            self.evm_inquirer.blockchain,
        )
        if disabled is not None and (len(disabled) == 0 or address in disabled):
            raise InputError('Queries for this account were disabled during the position lookup.')

        positions = [get_or_create_evm_token(
            userdb=self.db,
            evm_address=manager.address,
            chain_id=chain_id,
            token_kind=TokenKind.ERC721,
            collectible_id=str(position_id),
            symbol=f'UNI-V3-POS-{position_id}',
            name=f'Uniswap V3 Positions #{position_id}',
            decimals=0,
            protocol=CPT_UNISWAP_V3,
            encounter=TokenEncounterInfo(should_notify=False),
        ) for position_id in position_ids]
        with self.db.user_write() as cursor:
            if (address, self.evm_inquirer.blockchain) not in self.db.get_blockchains_for_accounts(
                cursor=cursor,
                accounts=[address],
            ):
                raise InputError('The account was removed while looking up Uniswap V3 positions.')

            cursor.execute(
                'DELETE FROM evm_accounts_details WHERE account=? AND chain_id=? AND key=? '
                'AND value GLOB ?',
                self._position_cache_filter(address, manager.address),
            )
            self.db.add_tokens_for_address(
                write_cursor=cursor,
                address=address,
                blockchain=self.evm_inquirer.blockchain,
                tokens=positions,
            )

        return len(position_ids)

    def detect_tokens(
            self,
            only_cache: bool,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> DetectedTokensType:
        """
        Detect tokens for the given addresses.

        If only_cache is True, only tokens saved in the database are returned.
        Otherwise, tokens are re-detected.

        May raise:
        - RemoteError if an external service such as Etherscan is queried and
          there is a problem with its query.
        - BadFunctionCallOutput if a local node is used and the contract for the
          token has no code. That means the chain is not synced
        """
        if only_cache is False:
            self._query_new_tokens(addresses)

        return self._compute_detected_tokens_info(addresses, only_cache=only_cache)

    def _get_token_detection_chunk_size_call_order(self) -> tuple[int, list[WeightedNode]]:
        """Return chunk size and call order used by token detection queries.

        We always start with RPC nodes. If there is no connected node yet, we still build
        an RPC-first order (lazy connect in `_query`) and append indexers only as a final
        fallback.
        """
        return get_rpc_first_chunk_size_call_order(
            evm_inquirer=self.evm_inquirer,
            web3_node_chunk_size=OTHER_MAX_TOKEN_CHUNK_LENGTH,
        )

    def _detect_tokens(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            tokens_to_check: list[EvmTokenDetectionData],
    ) -> tuple[
        dict[ChecksumEvmAddress, list[Asset]],
        set[ChecksumEvmAddress],
        DetectedTokenBalancesType,
    ]:
        """Detect ERC20 tokens per address and track unreliable detection runs.

        Returns:
        - detected_tokens: address -> detected token list for successful detection runs.
        - failed_addresses: addresses where token querying had failures (see
          ``TokenChunkQueryResult.had_failures``).
        - detected_balances: address -> detected token balances for successful runs.

        For failed addresses, this method intentionally does not return partial token results,
        because callers treat failures as non-cacheable and must avoid destructive overwrites.

        May raise:
        - RemoteError if an external service such as Etherscan is queried and
          there is a problem with its query.
        - BadFunctionCallOutput if a local node is used and the contract for the
          token has no code. That means the chain is not synced
        """
        chunk_size, call_order = get_rpc_first_chunk_size_call_order(
            evm_inquirer=self.evm_inquirer,
            web3_node_chunk_size=MAX_SCAN_SIZE,
        )
        tokens_per_address: dict[ChecksumEvmAddress, list[Asset]] = defaultdict(list)
        balances_per_address: DetectedTokenBalancesType = {}
        failed_addresses: set[ChecksumEvmAddress] = set()
        for address in addresses:
            query_result = self._query_chunks(
                address=address,
                tokens=tokens_to_check,
                chunk_size=chunk_size,
                call_order=call_order,
            )
            if query_result.had_failures is True:
                failed_addresses.add(address)
                log.warning(
                    f'{self.evm_inquirer.chain_name} token detection encountered query failures '
                    f'for address {address}. Skipping token-cache update for this address.',
                )
                continue

            tokens_per_address[address] = list(query_result.balances.keys())
            balances_per_address[address] = query_result.balances

        return tokens_per_address, failed_addresses, balances_per_address

    @overload
    def query_tokens_for_addresses(
            self,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> TokenBalancesType: ...

    @overload
    def query_tokens_for_addresses(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            *,
            extra_assets_to_price: Sequence[Asset],
    ) -> tuple[dict[ChecksumEvmAddress, dict[EvmToken, FVal]], dict[Asset, Price]]: ...

    def query_tokens_for_addresses(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            *,
            extra_assets_to_price: Sequence[Asset] = (),
    ) -> TokenBalancesType | tuple[dict[ChecksumEvmAddress, dict[EvmToken, FVal]], dict[Asset, Price]]:  # noqa: E501
        """Queries token balances for a list of addresses
        Returns the token balances of each address and the usd prices of the tokens.

        May raise:
        - RemoteError if an external service such as Etherscan is queried and
          there is a problem with its query.
        - BadFunctionCallOutput if a local node is used and the contract for the
          token has no code. That means the chain is not synced
        """
        # Those that are not detected yet are checked along with the detected ones
        module_tokens = (
            self._get_nft_module_candidates(addresses)
            if 'nfts' in CachedSettings().get_settings().active_modules else {}
        )
        undetected_nfts: set[tuple[ChecksumEvmAddress, EvmToken]] = set()
        observed_at = ts_now()  # before the queries, so the observation never postdates them
        addresses_to_balances: dict[ChecksumEvmAddress, dict[EvmToken, FVal]] = defaultdict(dict)
        all_tokens: set[EvmToken] = set()
        addresses_to_tokens: dict[ChecksumEvmAddress, list[EvmToken]] = {}
        chunk_size, call_order = self._get_token_detection_chunk_size_call_order()
        token_exceptions = self._per_chain_token_exceptions()
        erc721_candidates: list[tuple[ChecksumEvmAddress, EvmToken]] = []
        erc1155_candidates: list[tuple[ChecksumEvmAddress, EvmToken]] = []

        with self.db.conn.read_ctx() as cursor:
            for address in addresses:
                saved_list, _ = self.db.get_tokens_for_address(
                    cursor=cursor,
                    address=address,
                    blockchain=self.evm_inquirer.blockchain,
                    token_exceptions=token_exceptions,
                )
                detected = dict.fromkeys(saved_list or ())  # a dict to keep the order
                undetected = [x for x in module_tokens.get(address, ()) if x not in detected]
                if saved_list is None and len(undetected) == 0:
                    continue  # Do not query if we know the address has no tokens

                undetected_nfts.update((address, token) for token in undetected)
                token_list = []
                for token in (*detected, *undetected):
                    if token.token_kind == TokenKind.ERC1155:
                        erc1155_candidates.append((address, token))
                    elif tokenid_to_collectible_id(token.identifier) is not None:
                        # balanceOf is the number of NFTs of the whole collection, so it
                        # can't tell whether this token id is owned
                        erc721_candidates.append((address, token))
                    else:
                        token_list.append(token)

                all_tokens.update(token_list)
                addresses_to_tokens[address] = token_list

        tokens_with_balance = set()
        ownership = query_owned_erc721_tokens(
            evm_inquirer=self.evm_inquirer,
            candidates=erc721_candidates,
            call_order=call_order,
        )
        if len(unknown := ownership.failed - ownership.reverted - undetected_nfts) != 0:
            # a reverted ownerOf means the token id has no valid owner, but for the rest the
            # chain wasn't reached, as when the balances multicall below raises. NFTs that are
            # not detected yet are in no balances, so those are just left for the next query.
            raise RemoteError(
                f'Could not check the ownership of {len(unknown)} erc721 tokens '
                f'in {self.evm_inquirer.chain_name}',
                cause=FailureCause.NETWORK,
            )

        erc1155_result = query_erc1155_balances(
            evm_inquirer=self.evm_inquirer,
            candidates=erc1155_candidates,
            call_order=call_order,
        )
        if len(unknown := erc1155_result.unknown - undetected_nfts) != 0:
            raise RemoteError(
                f'Could not query the balance of {len(unknown)} erc1155 tokens '
                f'in {self.evm_inquirer.chain_name}',
                cause=FailureCause.NETWORK,
            )

        for (address, token), balance in erc1155_result.balances.items():
            if balance != ZERO:
                tokens_with_balance.add(token)
                addresses_to_balances[address][token] = balance

        # (address, collection address) -> number of the collection's token ids it owns
        owned_token_ids: Counter[tuple[ChecksumEvmAddress, ChecksumEvmAddress]] = Counter()
        positions: set[Asset] = set()
        for address, token in ownership.owned:
            if token.protocol == CPT_UNISWAP_V3:
                positions.add(token)
            tokens_with_balance.add(token)
            addresses_to_balances[address][token] = ONE
            owned_token_ids[address, token.evm_address] += 1

        newly_detected: defaultdict[ChecksumEvmAddress, list[EvmToken]] = defaultdict(list)
        for address, token in undetected_nfts:
            if token in addresses_to_balances.get(address, {}):
                newly_detected[address].append(token)

        if len(newly_detected) != 0:
            with self.db.user_write() as write_cursor:
                for address, tokens in newly_detected.items():
                    self.db.add_tokens_for_address(
                        write_cursor=write_cursor,
                        address=address,
                        blockchain=self.evm_inquirer.blockchain,
                        tokens=tokens,
                    )

        multicall_chunks = generate_multicall_chunks(
            addresses_to_tokens=addresses_to_tokens,
            chunk_length=chunk_size,
        )
        accruing_flags = get_accruing_asset_flags()
        observation_indices_by_address: dict[ChecksumEvmAddress, dict[str, int]] = defaultdict(dict)  # noqa: E501
        for chunk in multicall_chunks:
            new_balances, chunk_indices = self._get_multicall_token_balances_and_indices(
                chunk=chunk,
                accruing_flags=accruing_flags,
                call_order=call_order,
            )
            for address, indices in chunk_indices.items():
                observation_indices_by_address[address].update(indices)

            for address, balances in new_balances.items():
                for token, balance in balances.items():
                    if balance == ZERO:
                        continue  # skip any zero balance tokens

                    if token.token_kind == TokenKind.ERC721:
                        # Only collection level tokens get here, for which the balance is the
                        # total number of nfts the user owns from this collection. The token
                        # ids already counted on their own are taken out of it, so it only
                        # counts while the user owns nfts of the collection that rotki has
                        # no token id for. The raw count is used since the decimals of an
                        # erc721 token are often a default of 18.
                        if token_raw_value_decimals(balance, token.decimals) <= owned_token_ids[address, token.evm_address]:  # noqa: E501
                            continue

                        addresses_to_balances[address][token] = ONE
                    else:
                        addresses_to_balances[address][token] = balance

                    tokens_with_balance.add(token)

        # Publish the queried token scope only now that every multicall chunk succeeded. The
        # queried list is the actual input of this query, so a token missing from the balances
        # was queried and found zero; a failed chunk would have raised above and written nothing.
        with self.db.user_write() as write_cursor:
            for address, queried_tokens in addresses_to_tokens.items():
                amounts = {token.identifier: ZERO for token in queried_tokens}
                amounts.update({
                    token.identifier: ZERO
                    for holder, token in erc1155_result.balances if holder == address
                })
                amounts.update({
                    token.identifier: balance
                    for token, balance in addresses_to_balances.get(address, {}).items()
                })
                record_wallet_observations(
                    write_cursor=write_cursor,
                    blockchain=self.evm_inquirer.blockchain,
                    address=address,
                    amounts=amounts,
                    observed_at=observed_at,
                    source=ObservationSource.BALANCE_QUERY,
                    observation_indices=observation_indices_by_address.get(address),
                )

        assets_to_price: list[Asset] = list(tokens_with_balance)
        if len(extra_assets_to_price) != 0:
            assets_to_price.extend(extra_assets_to_price)

        # A collection moves value from the position into the wallet. Refresh both together.
        if len(positions) != 0:
            Inquirer.remove_cache_prices_for_asset(positions, invalidate_inflight=True)

        token_price: dict[Asset, Price] = Inquirer.find_holding_prices(assets_to_price)
        # the price of the NFT module only fills in for a token without a price of its own, so
        # that a manual price set for the token is respected
        for identifier, nft_price in find_nft_token_prices(
            db=self.db,
            token_ids=[
                token.identifier for token in tokens_with_balance
                if token_price.get(token, ZERO) == ZERO
            ],
            to_asset=CachedSettings().main_currency,
        ).items():
            token_price[Asset(identifier)] = nft_price.price

        return dict(addresses_to_balances), token_price

    def _get_token_exceptions(self) -> set[ChecksumEvmAddress]:
        """Returns a list of token addresses for which balances will not be queried"""
        with self.db.conn.read_ctx() as cursor:
            ignored_asset_ids = self.db.get_ignored_asset_ids(cursor=cursor)

        # TODO: Shouldn't this query be filtered in the DB?
        exceptions = set()
        for asset_id in ignored_asset_ids:  # don't query for the ignored tokens
            if (evm_details := asset_id_is_evm_token(asset_id)) is not None and evm_details[0] == self.evm_inquirer.chain_id:  # noqa: E501
                exceptions.add(evm_details[1])

        return exceptions | self._per_chain_token_exceptions()

    # -- methods to be implemented by child classes

    def _per_chain_token_exceptions(self) -> set[ChecksumEvmAddress]:
        """
        Returns a list of token addresses that will not be taken into account
        when performing token detection.

        Each chain needs to implement any chain-specific exceptions here.
        """
        return self.token_exceptions


class EvmTokensWithProxies(EvmTokens, ABC):
    def __init__(
            self,
            database: DBHandler,
            evm_inquirer: EvmNodeInquirer,
            token_exceptions: set[ChecksumEvmAddress] | None = None,
    ):
        super().__init__(database=database, evm_inquirer=evm_inquirer, token_exceptions=token_exceptions)  # noqa: E501
        self.evm_inquirer: EvmNodeInquirerWithProxies  # set explicit type

    def _query_new_tokens(self, addresses: Sequence[ChecksumEvmAddress]) -> None:
        super()._query_new_tokens(addresses)
        self.maybe_detect_proxies_tokens(addresses)

    def maybe_detect_proxies_tokens(self, addresses: Sequence[ChecksumEvmAddress]) -> None:  # pylint: disable=unused-argument
        """Subclasses may implement this method to detect tokens for proxies"""
        return None

    def _compute_detected_tokens_info(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            only_cache: bool = False,
    ) -> DetectedTokensType:
        """
        Generate a structure that contains information about the addresses that tokens
        were requested for.
        It generates a dictionary where key is an address and value is
        either a list of tokens or the timestamp of the last tokens query for that address.

        This specific function also combines ds proxies balances with the balances of the owners of
        the proxies.
        """
        addresses_info_without_proxies = super()._compute_detected_tokens_info(addresses)
        proxies_mapping = self.evm_inquirer.proxies_inquirer.get_accounts_having_proxy(
            only_cache=only_cache,
        )

        addresses_info = {}
        token_exceptions = self._per_chain_token_exceptions()
        with self.db.conn.read_ctx() as cursor:
            for (
                address,
                (detected_tokens_without_proxies, last_queried_ts_without_proxies),
            ) in addresses_info_without_proxies.items():
                # Creating new variables because modifying loop variables is not good
                detected_tokens = detected_tokens_without_proxies
                last_queried_timestamp = last_queried_ts_without_proxies
                proxy_last_queried_timestamp = None
                for proxy_type in ProxyType:
                    proxy_detected_tokens: set[EvmToken] = set()
                    if (proxy_addresses := proxies_mapping.get(proxy_type, {}).get(address)) is not None:  # noqa: E501
                        for proxy_address in proxy_addresses:
                            single_proxy_detected_tokens, proxy_last_queried_timestamp = self.db.get_tokens_for_address(  # noqa: E501
                                cursor=cursor,
                                address=proxy_address,
                                blockchain=self.evm_inquirer.blockchain,
                                token_exceptions=token_exceptions,
                            )
                            if single_proxy_detected_tokens:
                                proxy_detected_tokens |= set(single_proxy_detected_tokens)

                    if len(proxy_detected_tokens) != 0:
                        if detected_tokens_without_proxies is None:
                            detected_tokens = list(proxy_detected_tokens)
                        else:
                            detected_tokens = list(set(detected_tokens_without_proxies) | proxy_detected_tokens)  # noqa: E501

                    if proxy_last_queried_timestamp is not None:
                        if last_queried_ts_without_proxies is None:
                            last_queried_timestamp = proxy_last_queried_timestamp
                        else:
                            last_queried_timestamp = min(last_queried_ts_without_proxies, proxy_last_queried_timestamp)  # noqa: E501

                addresses_info[address] = (detected_tokens, last_queried_timestamp)

        return addresses_info
