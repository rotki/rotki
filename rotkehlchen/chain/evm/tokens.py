import logging
from abc import ABC
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, overload

from rotkehlchen.assets.asset import Asset, EvmToken, Nft
from rotkehlchen.assets.utils import (
    token_normalized_value,
    token_normalized_value_decimals,
    token_raw_value_decimals,
)
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.evm.proxies_inquirer import ProxyType
from rotkehlchen.chain.evm.types import WeightedNode, asset_id_is_evm_token
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.resolver import evm_address_to_identifier, tokenid_to_collectible_id
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import NotFoundError, RemoteError, RequestTooLargeError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.feature_flags import is_accounting_update_enabled
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.observations import (
    ObservationSource,
    record_wallet_observations,
)
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    ChecksumEvmAddress,
    Price,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import combine_dicts, get_chunks, ts_now

from .constants import ERC1155_ABI, ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT, ZERO_ADDRESS
from .contracts import EvmContract

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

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
    - balances: accumulated detected balances across successful chunk queries.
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
    'SELECT DISTINCT location_label, asset FROM history_events WHERE asset GLOB ? '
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


def _query_nft_calls(
        evm_inquirer: EvmNodeInquirer,
        calls: Sequence[tuple[ChecksumEvmAddress, str]],
        call_order: Sequence[WeightedNode] | None,
) -> list[tuple[bool, bytes] | None]:
    """Batch the given calls in multicalls and return a result for each of them, in order.

    A result is None if the chain was not reached for its call. A batch that needs too much gas
    is split, so that a contract that uses all of it does not fail the calls of the others. If
    it fails also on its own it counts as a failed call, since no retry can change it.
    """
    results: list[tuple[bool, bytes] | None] = []
    chunks = deque(get_chunks(calls, n=NFT_CALLS_CHUNK_SIZE))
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
    checkable = [
        (address, token, int(raw_collectible_id))
        for address, token in candidates
        if (raw_collectible_id := tokenid_to_collectible_id(token.identifier)) is not None
    ]
    result = ERC721OwnershipResult(owned=set(), failed=set(), reverted=set())
    for (address, token, collectible_id), call_result in zip(checkable, _query_nft_calls(
        evm_inquirer=evm_inquirer,
        calls=[
            (token.evm_address, erc721_contract.encode('ownerOf', arguments=[collectible_id]))
            for _, token, collectible_id in checkable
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

        try:
            owner = erc721_contract.decode(
                result=output,
                method_name='ownerOf',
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
class ERC1155BalancesResult:
    """Result of querying the balance of (address, erc1155 token) pairs via balanceOf.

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
) -> ERC1155BalancesResult:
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
    result = ERC1155BalancesResult(balances={}, unknown=set())
    for (address, token, arguments), call_result in zip(checkable, _query_nft_calls(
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
        self.INDEXER_CHUNK_SIZE = evm_inquirer.INDEXER_CHUNK_SIZE

    def get_token_balances(
            self,
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            call_order: Sequence[WeightedNode] | None,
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
        result = self.evm_inquirer.contract_scan.call(
            node_inquirer=self.evm_inquirer,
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

    def _get_multicall_token_balances(
            self,
            chunk: list[tuple[ChecksumEvmAddress, Sequence[EvmToken]]],
            call_order: Sequence[WeightedNode] | None = None,
    ) -> dict[ChecksumEvmAddress, dict[EvmToken, FVal]]:
        """Gets token balances from a chunk of address -> token address

        May raise:
        - RemoteError if no result is queried in multicall
        """
        calls: list[tuple[ChecksumEvmAddress, str]] = []
        encode_arguments: list[list] = []
        for address, tokens in chunk:
            tokens_addrs = [token.evm_address for token in tokens]
            args = [address, tokens_addrs]
            encode_arguments.append(args)
            calls.append(
                (
                    self.evm_inquirer.contract_scan.address,
                    self.evm_inquirer.contract_scan.encode(
                        method_name='tokens_balance',
                        arguments=args,
                    ),
                ),
            )
        results = self.evm_inquirer.multicall(
            calls=calls,
            call_order=call_order,
        )
        balances: dict[ChecksumEvmAddress, dict[EvmToken, FVal]] = defaultdict(lambda: defaultdict(FVal))  # noqa: E501
        for (address, tokens), result, args in zip(chunk, results, encode_arguments, strict=True):
            decoded_result = self.evm_inquirer.contract_scan.decode(
                result=result,
                method_name='tokens_balance',
                arguments=args,
            )[0]
            for token, token_balance in zip(tokens, decoded_result, strict=True):
                if token_balance == 0:
                    continue

                normalized_balance = token_normalized_value(token_balance, token)
                log.debug(
                    f'Found {self.evm_inquirer.chain_name} {token.symbol}({token.evm_address}) '
                    f'token balance for {address} and balance {normalized_balance}',
                )
                balances[address][token] += normalized_balance
        return balances

    def _query_chunks(
            self,
            address: ChecksumEvmAddress,
            tokens: list[EvmTokenDetectionData],
            chunk_size: int,
            call_order: list[WeightedNode],
    ) -> TokenChunkQueryResult:
        """Processes token balance queries in batches of chunk_size to avoid hitting gas limits.
        Uses Asset objects directly instead of EvmToken to minimize database queries.

        Starts with the given `call_order` and chunk size. If a chunk is too large, it retries
        smaller chunks first using the same call order (preserving RPC-first behavior). Once a
        chunk is at or below `INDEXER_CHUNK_SIZE`, request-size failures are retried with
        indexer-only calls chunked by `INDEXER_CHUNK_SIZE`.
        """
        total_token_balances: dict[DetectedTokenBalanceAsset, FVal] = defaultdict(FVal)
        had_failures = False
        chunks_to_process: deque[tuple[list[EvmTokenDetectionData], bool]] = deque(
            (chunk, False) for chunk in get_chunks(tokens, n=chunk_size)
        )
        while len(chunks_to_process) > 0:
            chunk, use_indexer_only = chunks_to_process.popleft()
            try:
                new_token_balances = self.get_token_balances(
                    address=address,
                    tokens=chunk,
                    call_order=[self.evm_inquirer.indexers_node] if use_indexer_only else call_order,  # noqa: E501
                )
            except RequestTooLargeError:
                if use_indexer_only is False and len(chunk) <= self.INDEXER_CHUNK_SIZE:
                    log.warning(
                        f'{self.evm_inquirer.chain_name} tokensBalance chunk too large '
                        f'for address {address}. Retrying with indexer-only calls in '
                        f'chunks of {self.INDEXER_CHUNK_SIZE}.',
                    )
                    indexer_chunks = list(get_chunks(chunk, n=self.INDEXER_CHUNK_SIZE))
                    for item in reversed(indexer_chunks):
                        chunks_to_process.appendleft((item, True))
                    continue

                if use_indexer_only is True and len(chunk) <= self.INDEXER_CHUNK_SIZE:
                    had_failures = True
                    log.error(
                        f'{self.evm_inquirer.chain_name} tokensBalance call failed '
                        f'for address {address} even with indexer-only chunk size '
                        f'{self.INDEXER_CHUNK_SIZE}.',
                    )
                    continue

                smaller_chunk_size = max(self.INDEXER_CHUNK_SIZE, len(chunk) // 2)
                log.warning(
                    f'{self.evm_inquirer.chain_name} tokensBalance chunk too large '
                    f'for address {address}. Retrying by splitting {len(chunk)} '
                    f'tokens into chunks of {smaller_chunk_size}.',
                )
                smaller_chunks = list(get_chunks(chunk, n=smaller_chunk_size))
                for item in reversed(smaller_chunks):
                    chunks_to_process.appendleft((item, use_indexer_only))
                continue
            except RemoteError as e:
                had_failures = True
                log.error(
                    '%s tokensBalance call failed for address %s. Marking detection as failed '
                    'to avoid overwriting the cached tokens with a partial result. Error: %s',
                    self.evm_inquirer.chain_name, address, e,
                )
                continue

            total_token_balances = combine_dicts(total_token_balances, new_token_balances)

        return TokenChunkQueryResult(balances=total_token_balances, had_failures=had_failures)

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

    def _query_new_tokens(self, addresses: Sequence[ChecksumEvmAddress]) -> None:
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
        nft_addresses = [x for x in addresses if x not in failed_detection_addresses]
        all_detected_tokens, erc1155_result = self._detect_erc1155_tokens(
            addresses=nft_addresses,
            detected_tokens=self._detect_erc721_tokens(
                addresses=nft_addresses,
                tokens_to_check=erc721_tokens,
                detected_tokens=detected_erc20_tokens,
            ),
        )
        nft_module_tokens = self._get_nft_module_tokens(nft_addresses)
        queried_nfts: defaultdict[ChecksumEvmAddress, set[str]] = defaultdict(set)
        for (address, token), balance in erc1155_result.balances.items():
            if address in nft_module_tokens and token.identifier in nft_module_tokens[address][0]:
                continue  # the balance query leaves it to the NFT module too

            queried_nfts[address].add(token.identifier)
            if balance != ZERO:
                detected_balances[address][token] = balance

        unknown_nfts: defaultdict[ChecksumEvmAddress, set[str]] = defaultdict(set)
        for address, token in erc1155_result.unknown:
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
    ) -> dict[ChecksumEvmAddress, list[Asset]]:
        """Detect ERC-721 tokens owned by the given addresses based on historical events.
        For each address, checks token ownership from historical events and saves
        detected tokens to the database.

        May raise:
        - RemoteError if there is a problem with a query to an external service such as Etherscan.
        """
        if len(tokens_to_check) == 0:
            return detected_tokens

        historical_balance_manager = HistoricalBalancesManager(self.db)
        for address in addresses:
            try:
                token_balances = historical_balance_manager.get_erc721_tokens_balances(
                    assets=tuple(Asset(x.identifier) for x in tokens_to_check),
                    address=address,
                )
            except (NotFoundError, DeserializationError) as e:
                log.error(f'Failed to get erc721 token balances for {address} due to {e}. Skipping.')  # noqa: E501
                continue

            ownership = query_owned_erc721_tokens(
                evm_inquirer=self.evm_inquirer,
                candidates=[(address, token) for token in token_balances],
            )
            # A reverted ownerOf is no unknown, the token id has no valid owner, so keeping it
            # would check it on every refresh.
            ownership.owned.update((address, token) for token in self._get_cached_nfts(
                address=address,
                unknown=[token for _, token in ownership.failed - ownership.reverted],
            ))

            detected_tokens[address].extend(
                token for token in token_balances if (address, token) in ownership.owned
            )

        return detected_tokens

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
    ) -> tuple[dict[ChecksumEvmAddress, list[Asset]], ERC1155BalancesResult]:
        """Add to the detected tokens the ERC1155 tokens that the given addresses hold.

        All tokens that an address has events with are checked, and not only the ones with a
        positive balance in the events, since some transfers may be missing.

        Returns the detected tokens and the result of the balance queries of all addresses.
        """
        all_results = ERC1155BalancesResult(balances={}, unknown=set())
        prefix = evm_address_to_identifier(
            address='',
            chain_id=self.evm_inquirer.chain_id,
            token_type=TokenKind.ERC1155,
        )
        identifiers: defaultdict[str | None, list[str]] = defaultdict(list)
        with self.db.conn.read_ctx() as cursor:
            for location_label, identifier in cursor.execute(
                TOKENS_IN_EVENTS_QUERY,
                (f'{prefix}*',),
            ):
                identifiers[location_label].append(identifier)

        for address in addresses:
            tokens = []
            for identifier in identifiers[address]:
                try:
                    tokens.append(EvmToken(identifier))
                except (UnknownAsset, WrongAssetType) as e:
                    log.error('Skipping the detection of erc1155 token %s due to %s', identifier, e)  # noqa: E501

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

    def _get_nft_module_tokens(
            self,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> dict[ChecksumEvmAddress, tuple[set[str], set[ChecksumEvmAddress]]]:
        """Returns for each address the identifiers of the tokens that the NFT module already adds
        to its balances, and the contracts of all the NFTs the module has for it.

        It is empty if the module is not active, since its stored NFTs are then not used.
        """
        if 'nfts' not in CachedSettings().get_settings().active_modules:
            return {}

        erc1155_prefix = evm_address_to_identifier(
            address='',
            chain_id=self.evm_inquirer.chain_id,
            token_type=TokenKind.ERC1155,
        )
        result: dict[ChecksumEvmAddress, tuple[set[str], set[ChecksumEvmAddress]]] = {}
        # ERC1155 tokens that the module only adds if the asset of their price has a price
        priced_in: list[tuple[ChecksumEvmAddress, str, Asset]] = []
        with self.db.conn.read_ctx() as cursor:
            for address in addresses:
                token_ids, contracts = result[address] = (set(), set())
                for identifier, blockchain, last_price, last_price_asset in cursor.execute(
                    'SELECT identifier, blockchain, last_price, last_price_asset FROM nfts '
                    'WHERE owner_address=?',
                    (address,),
                ):
                    if SupportedBlockchain.deserialize(blockchain) != self.evm_inquirer.blockchain:
                        continue

                    contracts.add((nft := Nft(identifier)).evm_address)
                    if (token_id := nft.to_token_identifier()) is None:
                        continue

                    if not token_id.startswith(erc1155_prefix):
                        token_ids.add(token_id)
                    elif (
                        # The module adds nothing to the balances for an NFT without a value. An
                        # ERC1155 token still has its amount and may have a price of its own.
                        FVal(last_price) != ZERO and
                        identifier not in Inquirer.valuation_excluded_ids
                    ):
                        priced_in.append((address, token_id, Asset(last_price_asset)))

        if len(priced_in) != 0:
            prices = Inquirer.find_usd_prices(list({asset for _, _, asset in priced_in}))
            for address, token_id, asset in priced_in:
                if prices.get(asset, ZERO) != ZERO:
                    result[address][0].add(token_id)

        return result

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
        chunk_size, call_order = self._get_token_detection_chunk_size_call_order()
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
        observed_at = ts_now()  # before the queries, so the observation never postdates them
        addresses_to_balances: dict[ChecksumEvmAddress, dict[EvmToken, FVal]] = defaultdict(dict)
        all_tokens: set[EvmToken] = set()
        addresses_to_tokens: dict[ChecksumEvmAddress, list[EvmToken]] = {}
        chunk_size, call_order = self._get_token_detection_chunk_size_call_order()
        token_exceptions = self._per_chain_token_exceptions()
        # the NFT module's balances are only added to the balances while it is active, so its
        # stored NFTs must not hide any token once it is disabled
        nfts_module_active = 'nfts' in CachedSettings().get_settings().active_modules
        # NFT token identifier -> (price, price asset) of the manual prices set for the NFT
        # while the module was active. They are carried over to the token once it is disabled.
        # An ERC1155 token can have one for each of its owners.
        nft_manual_prices: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
        erc721_candidates: list[tuple[ChecksumEvmAddress, EvmToken]] = []
        erc1155_candidates: list[tuple[ChecksumEvmAddress, EvmToken]] = []
        nft_module_tokens = self._get_nft_module_tokens(addresses)

        with self.db.conn.read_ctx() as cursor:
            if not nfts_module_active:
                # of all owners, so that the price does not depend on the queried addresses
                for row in cursor.execute(
                    'SELECT identifier, blockchain, last_price, last_price_asset FROM nfts '
                    'WHERE manual_price=1',
                ):
                    if (
                        SupportedBlockchain.deserialize(row[1]) == self.evm_inquirer.blockchain and
                        (nft_token_id := Nft(row[0]).to_token_identifier()) is not None
                    ):
                        nft_manual_prices[nft_token_id].append((row[2], row[3]))

            for address in addresses:
                saved_list, _ = self.db.get_tokens_for_address(
                    cursor=cursor,
                    address=address,
                    blockchain=self.evm_inquirer.blockchain,
                    token_exceptions=token_exceptions,
                )
                if saved_list is None:
                    continue  # Do not query if we know the address has no tokens

                # get NFT tokens for address and ignore them from the query to avoid duplicates.
                # An NFT covers its own token and every token of its contract without
                # a collectible id (such as a collection level token), but not the other
                # tokens of its collection which the NFT module may not report.
                nft_token_ids, nft_contracts = nft_module_tokens.get(address, (set(), set()))
                token_list = []
                for token in saved_list:
                    if token.identifier in nft_token_ids:
                        continue

                    if token.token_kind == TokenKind.ERC1155:
                        erc1155_candidates.append((address, token))
                    elif tokenid_to_collectible_id(token.identifier) is not None:
                        # balanceOf is the number of NFTs of the whole collection, so it
                        # can't tell whether this token id is owned
                        erc721_candidates.append((address, token))
                    elif token.evm_address not in nft_contracts:
                        token_list.append(token)

                all_tokens.update(token_list)
                addresses_to_tokens[address] = token_list

        tokens_with_balance = set()
        ownership = query_owned_erc721_tokens(
            evm_inquirer=self.evm_inquirer,
            candidates=erc721_candidates,
            call_order=call_order,
        )
        if len(unknown := ownership.failed - ownership.reverted) != 0:
            # a reverted ownerOf means the token id has no valid owner, but for the rest the
            # chain wasn't reached, as when the balances multicall below raises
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
        if len(erc1155_result.unknown) != 0:
            raise RemoteError(
                f'Could not query the balance of {len(erc1155_result.unknown)} erc1155 tokens '
                f'in {self.evm_inquirer.chain_name}',
                cause=FailureCause.NETWORK,
            )

        for (address, token), balance in erc1155_result.balances.items():
            if balance != ZERO:
                tokens_with_balance.add(token)
                addresses_to_balances[address][token] = balance

        # (address, collection address) -> number of the collection's token ids it owns
        owned_token_ids: Counter[tuple[ChecksumEvmAddress, ChecksumEvmAddress]] = Counter()
        for address, token in ownership.owned:
            tokens_with_balance.add(token)
            addresses_to_balances[address][token] = ONE
            owned_token_ids[address, token.evm_address] += 1

        multicall_chunks = generate_multicall_chunks(
            addresses_to_tokens=addresses_to_tokens,
            chunk_length=chunk_size,
        )
        for chunk in multicall_chunks:
            new_balances = self._get_multicall_token_balances(
                chunk=chunk,
                call_order=call_order,
            )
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
        # Only the accounting update reads the observations, so skip the write without it.
        if is_accounting_update_enabled():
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
                    )

        assets_to_price: list[Asset] = list(tokens_with_balance)
        if len(extra_assets_to_price) != 0:
            assets_to_price.extend(extra_assets_to_price)

        token_price: dict[Asset, Price] = Inquirer.find_holding_prices(assets_to_price)
        # the NFT's manual price only fills in for a token without a price of its own, so that
        # a manual price set for the token after disabling the module is respected
        unpriced_nft_tokens = [
            token for token in tokens_with_balance
            if (
                token.identifier in nft_manual_prices and
                token.identifier not in Inquirer.valuation_excluded_ids and
                token_price.get(token, ZERO) == ZERO
            )
        ]
        if len(unpriced_nft_tokens) != 0:
            price_asset_prices = Inquirer.find_main_currency_prices(list({
                Asset(price_asset)
                for token in unpriced_nft_tokens
                for _, price_asset in nft_manual_prices[token.identifier]
            }))
            for token in unpriced_nft_tokens:
                # a token has a single price, so use the lowest one to not overstate its value
                token_price[token] = Price(min((
                    value for price, price_asset in nft_manual_prices[token.identifier]
                    if (value := FVal(price) * price_asset_prices.get(Asset(price_asset), ZERO)) != ZERO  # noqa: E501
                ), default=ZERO))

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
