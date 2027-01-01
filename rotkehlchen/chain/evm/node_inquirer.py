import itertools
import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import zip_longest
from time import monotonic
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, TypeVar, cast, overload
from urllib.parse import urlsplit

import requests
from eth_abi.exceptions import DecodingError
from eth_utils import is_hexstr
from eth_utils.abi import get_abi_output_types
from web3 import Web3
from web3._utils.contracts import find_matching_event_abi, parse_block_identifier
from web3._utils.filters import construct_event_filter_params
from web3.datastructures import MutableAttributeDict
from web3.exceptions import (
    BadFunctionCallOutput,
    ContractCustomError,
    ContractLogicError,
    ContractPanicError,
    InvalidAddress,
    TransactionNotFound,
    Web3Exception,
    Web3RPCError,
)

from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.spam_assets import make_spam_nft_transfer_filter
from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN, token_normalized_value_decimals
from rotkehlchen.chain.constants import DEFAULT_RPC_TIMEOUT, SAFE_BASIC_ABI
from rotkehlchen.chain.ethereum.constants import EVM_INDEXERS_NODE_NAME
from rotkehlchen.chain.ethereum.utils import MULTICALL_CHUNKS, should_update_protocol_cache
from rotkehlchen.chain.evm.constants import (
    DEFAULT_TOKEN_DECIMALS,
    EIP7702_DELEGATION_CODE_LENGTH,
    EIP7702_DELEGATION_PREFIX,
    ERC20_PROPERTIES,
    ERC20_PROPERTIES_NUM,
    ERC721_PROPERTIES,
    ERC1155_ABI,
    ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT,
    FAKE_GENESIS_TX_RECEIPT,
    GENESIS_HASH,
    ZERO_ADDRESS,
)
from rotkehlchen.chain.evm.contracts import (
    EvmContract,
    EvmContracts,
    checksum_decoded_addresses,
)
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2_CHAINIDS_WITH_L1_FEES
from rotkehlchen.chain.evm.proxies_inquirer import EvmProxiesInquirer
from rotkehlchen.chain.evm.rpc_provider import RETRY_READ_TIMEOUT
from rotkehlchen.chain.evm.token_query_failures import (
    is_token_query_deferring,
    record_token_query_failure,
)
from rotkehlchen.chain.evm.token_scanner import (
    ScanLimit,
    ScanSizeError,
    TokenScan,
    decode_tokens_balance,
    encode_tokens_balance,
    scan_size_failure,
)
from rotkehlchen.chain.evm.types import (
    DEFAULT_EVM_INDEXER_ORDER,
    DEFAULT_INDEXERS_ORDER,
    ETHERSCAN_PAID_TIER_ONLY_CHAINS,
    EvmIndexer,
    NodeName,
    ReceiptScan,
    RemoteDataQueryStatus,
    WeightedNode,
)
from rotkehlchen.chain.mixins.rpc_nodes import EVMRPCMixin, RPCNode, _is_rate_limit_error
from rotkehlchen.chain.optimism.constants import OP_BEDROCK_BLOCK
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.concurrency import checkpoint, wait
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.constants.timing import HOUR_IN_SECONDS, TOKEN_QUERY_FAILURE_COOLDOWN
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    GAS_LIMIT_ERROR_PATTERNS,
    BlockchainQueryError,
    BlockscoutIncompleteResponse,
    ChainNotSupported,
    ChainNotSupportedForAnyKey,
    ContractReverted,
    EventNotInABI,
    IndexerRangeNotCovered,
    InputError,
    NoAvailableIndexers,
    NoContractCode,
    NotERC20Conformant,
    NotERC721Conformant,
    RecoverableRemoteError,
    RemoteError,
    RequestTooLargeError,
    TokenQueryFailed,
    alternatives_cause,
    cause_of,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.utils import read_integer
from rotkehlchen.fval import FVal
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_transaction,
    deserialize_int_from_hex,
)
from rotkehlchen.serialization.serialize import process_result
from rotkehlchen.types import (
    SUPPORTED_CHAIN_IDS,
    SUPPORTED_EVM_CHAINS_TYPE,
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    EvmInternalTransaction,
    EvmTransaction,
    EVMTxHash,
    Timestamp,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.data_structures import LRUCacheWithRemove, LRUSetCache
from rotkehlchen.utils.misc import from_wei, get_chunks, ts_now
from rotkehlchen.utils.mixins.lockable import LockableQueryMixIn, protect_with_lock
from rotkehlchen.utils.redaction import redact_url

if TYPE_CHECKING:
    from eth_typing.abi import ABI
    from web3.types import BlockIdentifier, FilterParams

    from rotkehlchen.assets.asset import Asset, CryptoAsset, EvmToken
    from rotkehlchen.chain.ethereum.types import LogIterationCallback
    from rotkehlchen.chain.gnosis.transactions import GnosisWithdrawalsQueryParameters
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.externalapis.blockscout import Blockscout
    from rotkehlchen.externalapis.etherscan import Etherscan
    from rotkehlchen.externalapis.etherscan_like import (
        EtherscanLikeApi,
        HasChainActivity,
        TokenTransferAction,
    )
    from rotkehlchen.externalapis.routescan import Routescan
    from rotkehlchen.tasks.supervisor import TaskSupervisor

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)
MIN_NODES_CONFIRMING_REVERT: Final = 2
LOG_TOPIC_RE: Final = re.compile(r'0x[0-9a-fA-F]{64}')
BATCH_UNSUPPORTED_RE: Final = re.compile(
    r'\bbatch(?:ing| requests?)? (?:is |are )?(?:not supported|not allowed|disabled)\b|'
    r'\b(?:unsupported|does not support) batch(?:ing| requests?)?\b',
    re.IGNORECASE,
)
BATCH_SIZE_RE: Final = re.compile(
    r'\bbatch(?:ing)?\b.*\b(?:size|limit|limited to|more than|at most|maximum|too large)\b|'
    r'\b(?:maximum|at most|more than|too many)\b.*\bbatch\b',
    re.IGNORECASE,
)


def _rpc_batch_message(response: object) -> str:
    """Keep echoed request data out of _query's rate-limit detection."""
    match response:
        case {'error': {'code': 429}} | {'code': 429}:
            return 'Rate limit exceeded'
        case (
            {'error': {'message': str(message)}} |
            {'error': str(message)} |
            {'message': str(message)} |
            str(message)
        ):
            return re.sub(r'\b(?:0x)?[0-9a-fA-F]{64}\b', '<hash>', message)
        case _:
            return 'Invalid RPC error response'


def _rpc_batch_http_messages(response: requests.Response) -> list[str]:
    try:
        body = response.json()
    except requests.exceptions.JSONDecodeError:
        return [_rpc_batch_message(response.text)]

    if isinstance(body, list):
        return [_rpc_batch_message(item) for item in body]
    return [_rpc_batch_message(body)]


def valid_receipt_logs(logs: Any, tx_hash: str) -> bool:
    """Check log identity before counting transfers. Some nodes omit per-log metadata."""
    if not isinstance(logs, list):
        return False

    indices: set[int] = set()
    for entry in logs:
        if (
            not isinstance(entry, dict) or
            entry.get('removed', False) is not False or
            entry.get('transactionHash', tx_hash) != tx_hash or
            not isinstance(entry.get('address'), str) or
            not isinstance(entry.get('data'), str) or
            not isinstance(topics := entry.get('topics'), list) or
            not all(isinstance(topic, str) and LOG_TOPIC_RE.fullmatch(topic) for topic in topics)
        ):
            return False
        if 'logIndex' in entry:
            if type(index := entry['logIndex']) is not int or index < 0 or index in indices:
                return False
            indices.add(index)

    return True


def _is_contract_revert(error: ContractLogicError) -> bool:
    """Tell an on-chain revert from a provider error that web3 reports as a revert.

    web3 raises these errors for any response with dict data or a long data string, whatever
    the error was, so rate limits and missing state must be excluded. Nodes agree on the
    'execution reverted' message but not on the data, which is '0x', absent or the encoded
    error, so only custom errors and panics can be recognized by their data.
    """
    if isinstance(error, ContractCustomError | ContractPanicError):
        return is_hexstr(error.data)
    return (
        not isinstance(error.data, dict) and
        error.message is not None and
        error.message.startswith('execution reverted') and
        # gas limits differ per node and call size, so these must keep reaching the chunked retry
        not any(x in error.message.lower() for x in GAS_LIMIT_ERROR_PATTERNS)
    )


# Indexers that could not resolve the block range currently being queried. Scoped to the
# body of block_range_skipping_stale_indexers, since an indexer being behind is a property
# of the range asked for and not of the indexer itself.
DEGRADED_INDEXERS: Final[ContextVar[frozenset[EvmIndexer]]] = ContextVar(
    'evm_degraded_indexers',
    default=frozenset(),
)
# A single transaction lookup can make nested receipt, block and L1 fee queries. Keep
# the caller's choice of RPC only across those lookups without changing concurrent syncs.
RPC_ONLY: Final[ContextVar[bool]] = ContextVar('evm_rpc_only', default=False)


@dataclass
class TransactionBatchLimits:
    """Batch rejections are specific to a provider, method and transaction sync."""
    transactions: dict[Web3, int] = field(default_factory=dict)
    receipts: dict[Web3, int] = field(default_factory=dict)


SYNC_BATCH_LIMITS: Final[ContextVar[TransactionBatchLimits | None]] = ContextVar(
    'evm_sync_batch_limits',
    default=None,
)


class QueryEnd(NamedTuple):
    """Where a transaction sync stops, resolved once so every address and query kind in
    it resolves its range to the same final block instead of each asking the indexers
    again and possibly getting a different answer."""
    timestamp: Timestamp  # the end every range of the sync is queried up to
    block: int
    failed: frozenset[EvmIndexer]  # indexers that could not resolve the block


T = TypeVar('T')


def _connect_task_prefix(chain_name: str) -> str:
    """Helper function to create the connection task greenlet name"""
    return f'Attempt connection to {chain_name} node'


def _missing_properties(
        properties: tuple[str, ...],
        output: Sequence[tuple[bool, bytes]],
) -> frozenset[str]:
    """Return the properties whose call failed or returned nothing in a token contract query"""
    return frozenset(
        prop for prop, (success, data) in zip(properties, output, strict=True)
        if success is False or len(data) == 0
    )


WEB3_LOGQUERY_BLOCK_RANGE = 250000
INDEXER_LOGQUERY_BLOCK_RANGE: Final = 300_000
MAX_NODE_LOG_QUERY_CALLS = 500  # max queries for a node that can query logs from up to 1000/10_000 blocks  # noqa: E501


def _query_web3_get_logs(
        web3: Web3,
        filter_args: FilterParams,
        from_block: int,
        to_block: int | Literal['latest'],
        contract_address: ChecksumEvmAddress,
        event_name: str,
        argument_filters: dict[str, Any],
        initial_block_range: int,
        log_iteration_cb: LogIterationCallback | None = None,
        log_iteration_cb_arguments: GnosisWithdrawalsQueryParameters | None = None,
) -> list[dict[str, Any]]:
    until_block = web3.eth.block_number if to_block == 'latest' else to_block
    events: list[dict[str, Any]] = []
    start_block = from_block
    block_range = initial_block_range

    while start_block <= until_block:
        checkpoint()  # cancellation checkpoint: this loop can make hundreds of node queries
        filter_args['fromBlock'] = start_block
        end_block = min(start_block + block_range, until_block)
        filter_args['toBlock'] = end_block
        log.debug(
            'Querying web3 node for contract event',
            contract_address=contract_address,
            event_name=event_name,
            argument_filters=argument_filters,
            from_block=filter_args['fromBlock'],
            to_block=filter_args['toBlock'],
        )
        # As seen in https://github.com/rotki/rotki/issues/1787, the json RPC, if it
        # is infura can throw an error here which we can only parse by catching the  exception
        try:
            new_events_web3: list[dict[str, Any]] = [dict(x) for x in web3.eth.get_logs(filter_args)]  # noqa: E501
        except (Web3Exception, ValueError, KeyError) as e:
            if isinstance(e, ValueError | Web3Exception):
                try:
                    decoded_error = json.loads(str(e).replace("'", '"'))
                except json.JSONDecodeError:
                    # reraise the value error if the error is not json
                    raise e from None

                msg = decoded_error.get('message', '')
            else:  # temporary hack for key error seen from pokt
                msg = 'query returned more than 10000 results'

            # errors from: https://infura.io/docs/ethereum/json-rpc/eth-getLogs
            if msg == 'query returned more than 10000 results':
                if (until_block - start_block) // 10_000 > MAX_NODE_LOG_QUERY_CALLS:
                    log.debug(f'Querying logs with a range of 10_000 from {web3} will take too much time. Stopping here')  # noqa: E501
                    raise

                block_range = initial_block_range = 9999  # ensure that block range doesn't get reset to a range bigger than what is allowed for this node  # noqa: E501
                continue
            elif msg == 'eth_getLogs is limited to a 1000 blocks range':  # seen in https://1rpc.io/gnosis
                if (until_block - start_block) // 1_000 > MAX_NODE_LOG_QUERY_CALLS:
                    log.debug(f'Querying logs with a range of 1000 from {web3} will take too much time. Stopping here')  # noqa: E501
                    raise

                block_range = initial_block_range = 999
                continue
            elif msg == 'query timeout exceeded':
                block_range //= 2
                if block_range < 50:
                    raise  # stop retrying if block range gets too small
                # repeat the query with smaller block range
                continue
            else:  # else, well we tried .. reraise the error
                raise

        # Turn all HexBytes into hex strings
        for e_idx, event in enumerate(new_events_web3):
            new_events_web3[e_idx]['blockHash'] = event['blockHash'].to_0x_hex()
            new_events_web3[e_idx]['data'] = event['data'].to_0x_hex()
            new_topics = [topic.to_0x_hex() for topic in event['topics']]
            new_events_web3[e_idx]['topics'] = new_topics
            new_events_web3[e_idx]['transactionHash'] = event['transactionHash'].to_0x_hex()

        if log_iteration_cb is not None:
            log_iteration_cb(
                last_block_queried=end_block,
                filters=argument_filters,
                new_events=new_events_web3,
                cb_arguments=log_iteration_cb_arguments,
            )

        start_block = end_block + 1
        events.extend(new_events_web3)
        # end of the loop, end of 1 query. Reset the block range to max
        block_range = initial_block_range

    return events


class EvmNodeInquirer(EVMRPCMixin, LockableQueryMixIn):
    """Class containing generic functionality for querying evm nodes

    The child class must implement the following methods:
    - _have_archive
    - _is_pruned
    - get_blocknumber_by_time

    The child class may optionally implement the following:
    - logquery_block_range
    """
    methods_that_query_past_data = (
        '_get_transaction_receipt',
        '_get_spam_check_receipt',
        '_get_transaction_by_hash',
        '_get_logs',
    )
    INDEXER_CHUNK_SIZE = ETHERSCAN_MAX_ARGUMENTS_TO_CONTRACT

    def __init__(
            self,
            task_supervisor: TaskSupervisor,
            database: DBHandler,
            etherscan: Etherscan,
            blockscout: Blockscout,
            routescan: Routescan,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            contracts: EvmContracts,
            contract_scan: EvmContract,
            contract_multicall: EvmContract,
            native_token: CryptoAsset,
            rpc_timeout: int = DEFAULT_RPC_TIMEOUT,
    ) -> None:
        self.task_supervisor = task_supervisor
        self.database = database
        self.blockchain = blockchain
        self.etherscan = etherscan
        self.routescan = routescan
        self.blockscout = blockscout
        self.available_indexers: dict[EvmIndexer, Blockscout | Etherscan | Routescan | None] = {
            EvmIndexer.ETHERSCAN: self.etherscan,
            EvmIndexer.BLOCKSCOUT: self.blockscout,
            EvmIndexer.ROUTESCAN: self.routescan,
        }
        self.contracts = contracts
        self.rpc_timeout = rpc_timeout
        self.chain_id: SUPPORTED_CHAIN_IDS = blockchain.to_chain_id()
        self.chain_name = self.chain_id.to_name()
        self.native_token = native_token
        self.wrapped_native_token = CHAIN_TO_WRAPPED_TOKEN[self.blockchain].resolve_to_evm_token()
        # BalanceScanner from mycrypto: https://github.com/MyCryptoHQ/eth-scan
        self.contract_scan = contract_scan
        self._scan_limits: dict[tuple[str, str, str], ScanLimit] = {}
        # Multicall from MakerDAO: https://github.com/makerdao/multicall/
        self.contract_multicall = contract_multicall
        # keep a cache per chain id of timestamp to block to avoid querying multiple times
        # the same information. Remove from here with
        # https://github.com/rotki/rotki/issues/9998
        self.timestamp_to_block_cache: dict[ChainID, LRUCacheWithRemove[Timestamp, int]] = defaultdict(lambda: LRUCacheWithRemove(maxsize=32))  # noqa: E501
        # Cache block_number -> timestamp to avoid extra block header calls when transaction
        # lists from indexers already include the timestamp.
        self.block_to_timestamp_cache: LRUCacheWithRemove[int, Timestamp] = LRUCacheWithRemove(maxsize=2048)  # noqa: E501
        # Which indexers could not resolve a given timestamp range to blocks. Kept next to
        # the range cache above so every query over the range sees the same verdict.
        self.range_indexer_failures: LRUCacheWithRemove[tuple[Timestamp, Timestamp], frozenset[EvmIndexer]] = LRUCacheWithRemove(maxsize=32)  # noqa: E501

        # A cache for erc20 and erc721 contract info to not requery the info. The erc20 one also
        # keeps which of the properties were not returned by the contract.
        self.contract_info_erc20_cache: LRUCacheWithRemove[ChecksumEvmAddress, tuple[dict[str, Any], frozenset[str]]] = LRUCacheWithRemove(maxsize=1024)  # noqa: E501
        self.contract_info_erc721_cache: LRUCacheWithRemove[ChecksumEvmAddress, dict[str, Any]] = LRUCacheWithRemove(maxsize=512)  # noqa: E501
        # Contracts whose name or symbol can't be decoded, to not query them for each token
        self.non_conformant_erc721_cache: LRUSetCache[ChecksumEvmAddress] = LRUSetCache(maxsize=512)  # noqa: E501
        # When the token contract query of an address last failed to reach the nodes. Used to
        # not query it again until TOKEN_QUERY_FAILURE_COOLDOWN passes.
        self.token_query_failures: LRUCacheWithRemove[ChecksumEvmAddress, Timestamp] = LRUCacheWithRemove(maxsize=1024)  # noqa: E501
        # cache used by is_safe_proxy_or_eoa
        self._known_accounts_cache: LRUCacheWithRemove[ChecksumEvmAddress, bool] = LRUCacheWithRemove(maxsize=50)  # noqa: E501
        # tracks the request length that failed to proactively use smaller chunks per node type
        self._multicall_failed_length: dict[Literal['nodes', 'indexers'], int] = {}
        self._notified_indexer_reasons: set[str | None] = set()
        # Set once etherscan refuses this chain for the configured key, which happens on the
        # chains its free tier does not cover. Used to tell the user a paid key is needed.
        self._etherscan_refused_chain: bool = False
        LockableQueryMixIn.__init__(self)
        EVMRPCMixin.__init__(self)
        # Log the available nodes so we have extra information when debugging connection errors.
        nodes = '\n'.join([str(x.serialize()) for x in self.default_call_order()])  # variable because \ is not valid in f-strings  # noqa: E501
        log.debug(f'RPC nodes at startup {nodes}')

    def get_multi_balance(
            self,
            accounts: Sequence[ChecksumEvmAddress],
            call_order: Sequence[WeightedNode] | None = None,
    ) -> dict[ChecksumEvmAddress, FVal]:
        """Returns a dict with keys being accounts and balances in the chain native token.

        May raise:
        - RemoteError if an external service such as Etherscan is queried and
          there is a problem with its query.
        """
        balances: dict[ChecksumEvmAddress, FVal] = {}
        if len(accounts) == 0:
            return balances

        log.debug(
            f'Querying {self.chain_name} chain for {self.blockchain.serialize()} balance',
            eth_addresses=accounts,
        )
        result = self.contract_scan.call(
            node_inquirer=self,
            method_name='ether_balances',
            arguments=[accounts],
            call_order=call_order if call_order is not None else self.default_call_order(),
        )
        balances = {}
        for idx, account in enumerate(accounts):
            balances[account] = from_wei(result[idx])
        return balances

    @staticmethod
    def _get_balance(
            node_web3: Web3,
            address: ChecksumEvmAddress,
            block_identifier: int,
    ) -> int:
        return node_web3.eth.get_balance(
            account=address,
            block_identifier=block_identifier,
        )

    def get_historical_native_balance(
            self,
            address: ChecksumEvmAddress,
            block_number: int,
            queried_timestamp: Timestamp,
            web3: Web3 | None = None,
            save_query: bool = True,
    ) -> FVal | None:
        """Attempts to get the historical native token balance using the node provided.

        If `web3` is None, it uses the local own node.
        Returns None if there is no local node or node cannot query historical balance.

        save_query is set to False when testing the capabilities of a node, in that case we don't
        want to save any value in the db.
        """
        if web3 is None:
            try:
                return self.query_historical_native_balance(
                    address=address,
                    block_number=block_number,
                    queried_timestamp=queried_timestamp,
                    save_query=save_query,
                )
            except RemoteError:
                return None

        with self.database.conn.read_ctx() as cursor:  # first try to hit cache
            if (cached_balance := self.database.get_historical_balance_cache(
                cursor=cursor,
                blockchain=self.blockchain,
                address=address,
                asset=self.native_token,
                block_number=block_number,
            )) is not None:
                return cached_balance

        try:
            result = self._get_balance(
                node_web3=web3,
                address=address,
                block_identifier=block_number,
            )
        except (
                requests.RequestException,
                BlockchainQueryError,
                KeyError,  # saw this happen inside web3.py if resulting json contains unexpected key. Happened with mycrypto's node  # noqa: E501
                Web3Exception,
                ValueError,  # can still happen in web3py v6 for missing trieerror. Essentially historical balance call  # noqa: E501
        ):
            return None

        try:
            balance = from_wei(FVal(result))
        except ValueError:
            return None

        if save_query:
            self._cache_historical_balance(address, self.native_token, balance, queried_timestamp, block_number)  # noqa: E501

        return balance

    def query_historical_native_balance(
            self,
            address: ChecksumEvmAddress,
            block_number: int,
            queried_timestamp: Timestamp,
            save_query: bool = True,
    ) -> FVal:
        """Query the historical native token balance at a block from the archive nodes.

        May raise:
        - RemoteError if there is no archive node, or with the cause the nodes failed for
        """
        with self.database.conn.read_ctx() as cursor:
            if (cached_balance := self.database.get_historical_balance_cache(
                cursor=cursor,
                blockchain=self.blockchain,
                address=address,
                asset=self.native_token,
                block_number=block_number,
            )) is not None:
                return cached_balance

        balance = self.query_archive_balance(address=address, block_number=block_number)
        if save_query:
            self._cache_historical_balance(address, self.native_token, balance, queried_timestamp, block_number)  # noqa: E501
        return balance

    def _cache_historical_balance(
            self,
            address: ChecksumEvmAddress,
            asset: Asset,
            balance: FVal,
            queried_timestamp: Timestamp,
            block_number: int,
    ) -> None:
        with self.database.user_write() as write_cursor:
            self.database.set_historical_balance_cache(
                write_cursor=write_cursor,
                blockchain=self.blockchain,
                address=address,
                asset=asset,
                amount=balance,
                timestamp=queried_timestamp,
                block_number=block_number,
            )

    def get_historical_token_balance(
            self,
            address: ChecksumEvmAddress,
            token: EvmToken,
            block_number: int,
            queried_timestamp: Timestamp | None = None,
    ) -> FVal | None:
        """Query historical ERC20 token balance at a specific block using archive node.

        Returns None if query fails (e.g., no archive node available, contract doesn't exist
        at that block, etc.).
        """
        try:
            return self.query_historical_token_balance(
                address=address,
                token=token,
                block_number=block_number,
                queried_timestamp=queried_timestamp,
            )
        except RemoteError as e:
            log.error(
                'Failed to query historical token balance for %s token %s at block %s: %s',
                address, token.evm_address, block_number, e,
            )
            return None

    def query_token_balance(
            self,
            address: ChecksumEvmAddress,
            token: EvmToken,
            call_order: Sequence[WeightedNode] | None = None,
            block_identifier: BlockIdentifier = 'latest',
    ) -> FVal:
        """Query the normalized balance of a token. The balanceOf of ERC1155 also needs the
        token id.

        May raise:
        - RemoteError if the nodes could not be reached or an ERC1155 token has no id
        - ContractReverted, which is also a RemoteError, if the contract call reverted
        """
        arguments: list[Any]
        if token.token_kind == TokenKind.ERC1155:
            if (collectible_id := tokenid_to_collectible_id(token.identifier)) is None:
                raise RemoteError(
                    f'ERC1155 token {token.identifier} has no token id',
                    cause=FailureCause.INVALID_INPUT,
                )

            abi, arguments = ERC1155_ABI, [address, int(collectible_id)]
        else:
            abi, arguments = self.contracts.erc20_abi, [address]

        return token_normalized_value_decimals(
            token_amount=self.call_contract(
                contract_address=token.evm_address,
                abi=abi,
                method_name='balanceOf',
                arguments=arguments,
                call_order=call_order,
                block_identifier=block_identifier,
            ),
            token_decimals=token.decimals,
        )

    def query_historical_token_balance(
            self,
            address: ChecksumEvmAddress,
            token: EvmToken,
            block_number: int,
            queried_timestamp: Timestamp | None = None,
    ) -> FVal:
        """Query historical token balance at a specific block from the archive nodes.

        Returns ZERO if the token contract has no code at the queried block.

        May raise:
        - RemoteError if there is no archive node, with REMOTE_REJECTED if the contract call
        reverted, or with the cause the nodes failed for
        """
        with self.database.conn.read_ctx() as cursor:
            if (cached_balance := self.database.get_historical_balance_cache(
                cursor=cursor,
                blockchain=self.blockchain,
                address=address,
                asset=token,
                block_number=block_number,
            )) is not None:
                return cached_balance

        balance = self.query_archive_balance(
            address=address, block_number=block_number, token=token,
        )
        if queried_timestamp is not None:
            self._cache_historical_balance(address, token, balance, queried_timestamp, block_number)  # noqa: E501
        return balance

    def query_archive_balance(
            self,
            address: ChecksumEvmAddress,
            block_number: int,
            token: EvmToken | None = None,
    ) -> FVal:
        """Read directly from an archive node without reading or updating the balance cache.
        A missing token selects the native asset. Returns ZERO when a token has no code at
        the queried block (e.g. before deployment). Raises RemoteError on lookup failure.
        """
        if len(archive_call_order := self.get_archive_call_order()) == 0:
            raise RemoteError(
                f'No archive node available for {self.blockchain} to query historical balance',
                cause=FailureCause.UNSUPPORTED,
            )

        if token is not None:
            try:
                return self.query_token_balance(
                    address=address,
                    token=token,
                    call_order=archive_call_order,
                    block_identifier=block_number,
                )
            except NoContractCode:
                return ZERO
            except BlockchainQueryError as e:
                raise RemoteError(str(e), cause=FailureCause.REMOTE_REJECTED) from e

        result = self._query(
            method=self._get_balance,
            call_order=archive_call_order,
            address=address,
            block_identifier=block_number,
        )
        try:
            return from_wei(FVal(result))
        except ValueError as e:
            raise RemoteError(
                f'The archive nodes returned a balance that is not a number: {result}',
                cause=FailureCause.BAD_DATA,
            ) from e

    def has_archive_node(self) -> bool:
        return bool(self.get_archive_call_order())

    def get_archive_call_order(self) -> list[WeightedNode]:
        """Only connected archive nodes outside their cooldown can serve probes."""
        with self._nodes_lock:
            available = [
                entry for entry in self._get_configured_nodes()
                if (rpc := self.rpc_mapping.get(entry.node_info)) is not None and
                rpc.is_archive and not self.is_node_in_cooldown(entry.node_info)
            ]
        return sorted(available, key=lambda entry: not entry.node_info.owned)

    def ensure_archive_node(self) -> bool:
        """Give discovery a bounded head start and back off unreachable endpoints.

        Background connection failures do not necessarily populate failed_to_connect_nodes.
        Reserve the retry window when scheduling so slow or failed attempts also respect it.
        """
        if self.has_archive_node():
            return True

        prefix = self._connect_task_prefix(self.chain_name)
        if not self.task_supervisor.has_task(prefix):
            now = ts_now()
            candidates = [
                entry for entry in self._get_configured_nodes()
                if entry.node_info not in self.rpc_mapping and
                entry.node_info.name not in self.failed_to_connect_nodes and
                self._archive_retry_after.get(entry.node_info, 0) <= now and
                not self.is_node_in_cooldown(entry.node_info) and
                self.database.get_rpc_node_capabilities(entry.node_info)[0] is not False
            ]
            if candidates:
                for entry in candidates:
                    self._archive_retry_after[entry.node_info] = now + HOUR_IN_SECONDS
                self.connect_to_multiple_nodes(candidates)

        wait(self.task_supervisor.running_tasks(prefix), timeout=1)
        checkpoint()
        return self.has_archive_node()

    def _have_archive(self, web3: Web3) -> bool:
        """Returns a boolean representing if node is an archive one."""
        address_to_check, block_to_check, expected_balance = self._get_archive_check_data()
        return self.get_historical_native_balance(
            address=address_to_check,
            block_number=block_to_check,
            queried_timestamp=Timestamp(0),  # not used
            web3=web3,
            save_query=False,
        ) == expected_balance

    def _node_cannot_serve(
            self,
            rpc_node: RPCNode[Web3],
            method_name: str,
            block_identifier: BlockIdentifier,
    ) -> bool:
        """Whether the connected node lacks what the query needs: an archive node for a
        past block, or an unpruned one for past transactions and logs."""
        return (
            method_name in self.methods_that_query_past_data and rpc_node.is_pruned is True
        ) or (block_identifier != 'latest' and rpc_node.is_archive is False)

    def _cooling_node_causes(
            self,
            method_name: str,
            block_identifier: BlockIdentifier,
    ) -> set[FailureCause]:
        """Only count excluded nodes that could serve the query after cooldown."""
        causes = set()
        for entry in self._get_configured_nodes():
            node = entry.node_info
            if (cause := self.node_cooldown_cause(node)) is None:
                continue
            if (rpc := self.rpc_mapping.get(node)) is None or not self._node_cannot_serve(
                rpc_node=rpc,
                method_name=method_name,
                block_identifier=block_identifier,
            ):
                causes.add(cause)
        return causes

    def _scan_key(self, node: NodeName) -> tuple[str, str, str]:
        """Gateway routes or plans can differ by query string or credentials."""
        url = urlsplit(node.endpoint if '://' in node.endpoint else f'//{node.endpoint}')
        return self._endpoint_key(node), url.netloc.rpartition('@')[0], url.query

    def clear_runtime_state(self, node: NodeName) -> None:
        with self._nodes_lock:
            super().clear_runtime_state(node)
            self._scan_limits.pop(self._scan_key(node), None)

    def _scan_limit(self, node: NodeName) -> ScanLimit:
        """Caller holds _nodes_lock. In-flight calls keep their own reference across resets."""
        key = self._scan_key(node)
        if (limit := self._scan_limits.get(key)) is None or (
            limit.expires is not None and monotonic() >= limit.expires
        ):
            self._scan_limits[key] = limit = ScanLimit()
        return limit

    def _scan_budget(self, node: NodeName, scan: TokenScan) -> int:
        """Check before a lazy connection and when considering alternatives on timeout."""
        with self._nodes_lock:
            if node in self._removed_nodes or (limit := self._scan_limit(node)) in scan.exhausted:
                return 0
            return limit.size

    def token_scan_size(
            self,
            call_order: Sequence[WeightedNode],
            scan: TokenScan | None = None,
    ) -> int:
        """Plan for the preferred available node. _query also checks each actual fallback."""
        with self._nodes_lock:
            for entry in call_order:
                node = entry.node_info
                if node.name == EVM_INDEXERS_NODE_NAME:
                    break
                if (
                    node not in self._removed_nodes and
                    (node in self.rpc_mapping or node.name not in self.failed_to_connect_nodes) and
                    not self.is_node_in_cooldown(node)
                ):
                    limit = self._scan_limit(node)
                    if scan is None or limit not in scan.exhausted:
                        return limit.size

        return self.INDEXER_CHUNK_SIZE

    def _query(
            self,
            method: Callable,
            call_order: Sequence[WeightedNode] | None = None,
            local_failures: dict[str, FailureCause] | None = None,
            scan: TokenScan | None = None,
            **kwargs: Any,
    ) -> Any:
        """Queries evm related data by performing a query of the provided method to all given nodes

        The first node in the call order that gets a successful response returns.
        With local_failures, respect existing cooldowns but keep new timeouts, connection
        failures and rate limits within the caller's scan without changing shared node health.
        For detection, scan tracks the current range and exhausted nodes. Attribute a size
        failure or success to the endpoint actually tried, including fallback nodes.
        May raise:
        - RemoteError if none of the RPC nodes can get a result. Its cause is the one most
          worth acting on among the nodes that could have served the query, as picked by
          alternatives_cause: UNSUPPORTED when none could, such as a past block with no
          archive node and no indexer that serves it.
        - ContractReverted (a RemoteError) if two distinct endpoints report a revert, or if
          one does and no other node gets a result.
        - RequestTooLargeError if we encounter a 414 error from etherscan-like
          indexers or gas limit errors from RPC nodes.
        """
        # Why each node failed or was passed over. A node left out for now, because it
        # failed to connect or is cooling down, may serve a later retry.
        causes: set[FailureCause] = set()
        block_identifier = kwargs.get('block_identifier', 'latest')
        if call_order is None:
            call_order = self.default_call_order()
            causes.update(self._cooling_node_causes(method.__name__, block_identifier))

        def skip_cause(node: NodeName, rpc: RPCNode[Web3] | None) -> FailureCause | None:
            if rpc is not None and self._node_cannot_serve(rpc, method.__name__, block_identifier):
                return FailureCause.UNSUPPORTED
            if rpc is None and node.name in self.failed_to_connect_nodes:
                return FailureCause.NETWORK
            if local_failures is not None and (
                failure := local_failures.get(self._endpoint_key(node))
            ) is not None:
                return failure
            if node.name == EVM_INDEXERS_NODE_NAME:
                return None  # indexers manage their own availability
            return self.node_cooldown_cause(node)

        def only_eligible_rpc() -> bool:
            """Check lazily on timeout. Indexers cannot serve every RPC method or block."""
            endpoint = self._endpoint_key(node_info)
            for entry in call_order:
                other = entry.node_info
                if (
                    other.name != EVM_INDEXERS_NODE_NAME and other not in self._removed_nodes and
                    self._endpoint_key(other) != endpoint and
                    skip_cause(other, self.rpc_mapping.get(other)) is None and
                    (scan is None or scan.size <= self._scan_budget(other, scan))
                ):
                    return False
            return True

        def update_health(mark: Callable[..., None], *args: str) -> None:
            """A replacement connection may have the same NodeName as the old one."""
            with self._nodes_lock:
                if self.rpc_mapping.get(node_info) is rpc_node:
                    mark(node_info, *args)

        tried_rpc = False
        gas_limit_error_seen = False
        scan_retry: ScanSizeError | None = None
        transaction_not_found_seen = False
        revert_error: ContractReverted | None = None
        reverted_nodes: set[str] = set()
        for node_idx, weighted_node in enumerate(call_order):
            node_info = weighted_node.node_info
            if node_info.name == EVM_INDEXERS_NODE_NAME and RPC_ONLY.get():
                continue
            if node_info in self._removed_nodes:
                continue
            rpc_node = self.rpc_mapping.get(node_info)
            if (failure := skip_cause(node_info, rpc_node)) is not None:
                causes.add(failure)
                continue
            if rpc_node is None and node_info.name != EVM_INDEXERS_NODE_NAME:
                if scan is not None and scan.size > (budget := self._scan_budget(node_info, scan)):
                    if budget:
                        scan_retry = scan_retry or ScanSizeError(budget)
                        gas_limit_error_seen = True
                    continue
                if scan is not None:
                    checkpoint()
                with self._nodes_lock:
                    generation = self._connection_generations.get(node_info, 0)
                if local_failures is None:
                    success, _ = self.attempt_connect(node=node_info)
                else:
                    success, _ = self.attempt_connect(node=node_info, record_failure=False)
                if scan is not None:
                    checkpoint()
                if success is False:
                    if (cooldown_cause := self.node_cooldown_cause(node_info)) is not None:
                        causes.add(cooldown_cause)
                        continue
                    causes.add(FailureCause.NETWORK)
                    if local_failures is not None:
                        local_failures[self._endpoint_key(node_info)] = FailureCause.NETWORK
                        continue
                    with self._nodes_lock:
                        if self._connection_pending(node_info, generation):
                            self.failed_to_connect_nodes.add(node_info.name)
                    continue

                if (rpc_node := self.rpc_mapping.get(node_info)) is None:
                    log.error('Unexpected missing node %s at %s', node_info, self.chain_id)
                    causes.add(FailureCause.NETWORK)
                    continue
                if self._node_cannot_serve(rpc_node, method.__name__, block_identifier):
                    causes.add(FailureCause.UNSUPPORTED)
                    continue

            limit = None
            if scan is not None:
                with self._nodes_lock:
                    if rpc_node is not None:
                        if self.rpc_mapping.get(node_info) is not rpc_node:
                            continue
                        limit = self._scan_limit(node_info)
                        if limit in scan.exhausted:
                            continue
                    budget = limit.size if limit is not None else self.INDEXER_CHUNK_SIZE
                    if scan.size > budget:
                        scan_retry = scan_retry or ScanSizeError(budget)
                        gas_limit_error_seen = True
                        continue
                checkpoint()

            try:
                web3 = rpc_node.rpc_client if rpc_node is not None else None
                retry_timeout = only_eligible_rpc if web3 is not None and not tried_rpc else None
                tried_rpc |= web3 is not None
                with RETRY_READ_TIMEOUT.set(retry_timeout):
                    result = method(web3, **kwargs)
            except TransactionNotFound:
                transaction_not_found_seen = True
                if kwargs.get('must_exist', False) is True:
                    continue  # try other nodes, as transaction has to exist
                return None
            except InvalidAddress as e:
                raise RemoteError(  # no need to try other nodes since its not a node problem.
                    f'Failed to query {node_info.name} for {method!s}: '
                    f'non-checksum address {e.args[1]}',
                    cause=FailureCause.INVALID_INPUT,
                ) from e
            except NoContractCode:
                raise
            except ContractReverted as e:
                # A single endpoint's verdict is not trusted, including its configured aliases.
                # Keep known gas-limit errors eligible for retry with smaller multicall chunks.
                revert_error = e
                reverted_nodes.add(self._endpoint_key(node_info))
                if len(reverted_nodes) >= MIN_NODES_CONFIRMING_REVERT and not gas_limit_error_seen:
                    raise
                continue
            except RequestTooLargeError:
                if limit is not None and scan is not None:
                    with self._nodes_lock:
                        retry = scan.rejected(limit, self.INDEXER_CHUNK_SIZE)
                        scan_retry = scan_retry or retry
                gas_limit_error_seen = True
                continue
            except requests.Timeout as e:
                log.warning(
                    'Timed out while querying %s for %s: %s.',
                    node_info.name,
                    method.__name__,
                    redact_url(node_info.endpoint, str(e)),
                )
                causes.add(FailureCause.NETWORK)
                if local_failures is not None:
                    local_failures[self._endpoint_key(node_info)] = FailureCause.NETWORK
                    continue
                if rpc_node is not None:
                    update_health(self.mark_node_timeout, str(e))
                continue
            except (
                    RemoteError,
                    requests.exceptions.RequestException,
                    BlockchainQueryError,
                    Web3Exception,
                    TypeError,  # happened at the web3 level calling `apply_result_formatters` when the RPC node returned `None` in the response's result # noqa: E501
                    ValueError,  # not removing yet due to possibility of raising from missing trie error  # noqa: E501
                    AttributeError,  # happened at the web3 level when response is a string instead of dict # noqa: E501
                    json.JSONDecodeError,  # happens when RPC returns empty or invalid JSON responses # noqa: E501
            ) as e:
                log.warning(
                    'Failed to query %s with position on the query list %s for %s due to %s',
                    node_info.name,
                    node_idx,
                    method.__name__,
                    redact_url(node_info.endpoint, str(e)),
                )
                if (
                    limit is not None and scan is not None and
                    (reason := scan_size_failure(e)) is not None
                ):
                    with self._nodes_lock:
                        retry = scan.rejected(
                            limit, self.INDEXER_CHUNK_SIZE, gas=reason == 'gas',
                        )
                        scan_retry = scan_retry or retry
                    gas_limit_error_seen = True
                elif scan is None and any(
                    x in str(e).lower() for x in GAS_LIMIT_ERROR_PATTERNS
                ):
                    gas_limit_error_seen = True
                elif not (
                    scan is not None and isinstance(e, RemoteError) and
                    e.cause == FailureCause.BAD_DATA
                ) and _is_rate_limit_error(e):
                    if local_failures is None:
                        update_health(self.mark_node_rate_limited, str(e))
                    else:
                        local_failures[self._endpoint_key(node_info)] = FailureCause.RATE_LIMITED
                    causes.add(FailureCause.RATE_LIMITED)
                else:
                    if local_failures is None:
                        update_health(self.mark_node_failure, str(e))
                    elif isinstance(e, requests.ConnectionError):
                        local_failures[self._endpoint_key(node_info)] = FailureCause.NETWORK
                    causes.add(cause_of(e, FailureCause.NETWORK))
                # Catch all possible errors here and just try next node call
                continue
            finally:
                if scan is not None:
                    checkpoint()

            # A successful subdivision does not justify growing the failed parent.
            if (
                limit is not None and scan is not None and
                scan.offset >= scan.gas_ends.get(limit, 0)
            ):
                with self._nodes_lock:
                    limit.success(scan.size)
            if local_failures is None:
                update_health(self.mark_node_success)
            return result

        if scan_retry is not None:
            log.debug('Retrying %s on %s: %s', method.__name__, self.blockchain, scan_retry)
            raise scan_retry

        # no node in the call order list was successfully queried
        log.error(
            f'Failed to query {method.__name__} after trying the following '
            f'nodes: {[x.node_info.name for x in call_order]}. Call parameters were {kwargs}',
        )
        if gas_limit_error_seen:
            raise RequestTooLargeError(
                f'Failed to query {method.__name__} for {self.blockchain} due to gas limit error',
            )
        if transaction_not_found_seen:
            raise InputError(f'Transaction {kwargs["tx_hash"]!s} was not found on {self.chain_name}')  # noqa: E501
        # unconfirmed by a second node, but more informative than the generic error below
        if revert_error is not None:
            raise revert_error

        raise RemoteError(
            f'Error querying information from {self.blockchain!s}. Check logs for more information',  # noqa: E501
            cause=alternatives_cause(causes) if len(causes) != 0 else FailureCause.NETWORK,
        )

    def _get_latest_block_number(self, web3: Web3 | None) -> int:
        if web3 is not None:
            return web3.eth.block_number

        # else
        return self._try_indexers(func=lambda indexer: indexer.get_latest_block_number(
            chain_id=self.chain_id,
        ))

    def get_latest_block_number(self, call_order: Sequence[WeightedNode] | None = None) -> int:
        return self._query(
            method=self._get_latest_block_number,
            call_order=call_order,
        )

    def get_block_by_number(
            self,
            num: int,
            call_order: Sequence[WeightedNode] | None = None,
            full_transactions: bool = True,
    ) -> dict[str, Any]:
        return self._query(
            method=self._get_block_by_number,
            call_order=call_order,
            num=num,
            full_transactions=full_transactions,
        )

    def _get_block_by_number(
            self,
            web3: Web3 | None,
            num: int,
            full_transactions: bool = True,
    ) -> dict[str, Any]:
        """Returns the block object corresponding to the given block number

        full_transactions decides whether the transactions of the block come as objects or
        as hashes. It only reaches the indexers, since web3 already returns hashes here.

        May raise:
        - RemoteError if an external service such as Etherscan is queried and
        there is a problem with its query.
        - BlockNotFound if number used to lookup the block can't be found. Raised
        by web3.eth.get_block().
        """
        if web3 is None:
            return self._try_indexers(func=lambda indexer: indexer.get_block_by_number(
                chain_id=self.chain_id,
                block_number=num,
                full_transactions=full_transactions,
            ))

        block_data: MutableAttributeDict = MutableAttributeDict(web3.eth.get_block(num))  # type: ignore # pylint: disable=no-member
        block_data['hash'] = block_data['hash'].to_0x_hex()
        return dict(block_data)

    def get_code(
            self,
            account: ChecksumEvmAddress,
            call_order: Sequence[WeightedNode] | None = None,
    ) -> str:
        return self._query(
            method=self._get_code,
            call_order=call_order,
            account=account,
        )

    def _get_code(self, web3: Web3 | None, account: ChecksumEvmAddress) -> str:
        """Gets the deployment bytecode at the given address as a 0x hex string

        May raise:
        - RemoteError if an indexer is used and there is a problem querying it or
        parsing its response
        """
        if web3 is None:
            return self._try_indexers(func=lambda indexer: indexer.get_code(
                chain_id=self.chain_id,
                account=account,
            ))

        return web3.eth.get_code(account).to_0x_hex()

    def _call_contract_indexers(
            self,
            contract_address: ChecksumEvmAddress,
            abi: ABI,
            method_name: str,
            arguments: list[Any] | None = None,
            block_identifier: BlockIdentifier = 'latest',
    ) -> Any:
        """Performs an eth_call to an evm contract via the indexers.

        May raise:
        - RemoteError if there is a problem reaching the indexers or with the returned result
        """
        web3 = Web3()
        given_arguments = arguments or []
        contract = web3.eth.contract(address=contract_address, abi=abi)
        input_data = contract.encode_abi(method_name, args=given_arguments)
        if (result := self._try_indexers(func=lambda indexer: indexer.eth_call(
            chain_id=self.chain_id,
            to_address=contract_address,
            input_data=input_data,
            block_identifier=block_identifier,
        ))) == '0x':
            raise BlockchainQueryError(
                f'Error doing call on contract {contract_address} for {method_name} '
                f'and chain {self.chain_name} with arguments: {arguments!s} '
                f'via indexers. Returned 0x result',
            )

        fn_abi = contract._find_matching_fn_abi(
            method_name,
            *given_arguments,
        )
        output_types = get_abi_output_types(fn_abi)
        try:
            decoded = web3.codec.decode(output_types, bytes.fromhex(result[2:]))
        except (DecodingError, ValueError) as e:
            raise RemoteError(
                f'Invalid indexer response for {method_name} on {contract_address} '
                f'on {self.chain_name}: {e}',
                cause=FailureCause.BAD_DATA,
            ) from e

        output_data = checksum_decoded_addresses(values=decoded, output_types=output_types)

        if len(output_data) == 1:
            # due to https://github.com/PyCQA/pylint/issues/4114
            return output_data[0]
        return output_data

    def call_contract(
            self,
            contract_address: ChecksumEvmAddress,
            abi: ABI,
            method_name: str,
            arguments: list[Any] | None = None,
            call_order: Sequence[WeightedNode] | None = None,
            block_identifier: BlockIdentifier = 'latest',
            scan: TokenScan | None = None,
    ) -> Any:
        return self._query(
            method=self._call_contract,
            scan=scan,
            call_order=call_order,
            contract_address=contract_address,
            abi=abi,
            method_name=method_name,
            arguments=arguments,
            block_identifier=block_identifier,
        )

    def _call_contract(
            self,
            web3: Web3 | None,
            contract_address: ChecksumEvmAddress,
            abi: ABI,
            method_name: str,
            arguments: list[Any] | None = None,
            block_identifier: BlockIdentifier = 'latest',
    ) -> Any:
        """Performs an eth_call to an evm contract

        May raise:
        - RemoteError if etherscan is used and there is a problem with
        reaching it or with the returned result
        - ContractReverted if web3 is used and the call reverted
        - BlockchainQueryError if web3 is used and there is another VM execution error
        """
        scanner_data = None
        count = 0
        if (
            method_name == 'tokens_balance' and contract_address == self.contract_scan.address and
            arguments is not None and len(arguments) == 2 and isinstance(arguments[1], list)
        ):
            scanner_data = encode_tokens_balance(arguments[0], arguments[1])
            count = len(arguments[1])

        if web3 is None:
            if scanner_data is not None:
                input_data = '0x' + scanner_data.hex()

                def scan(indexer: EtherscanLikeApi) -> tuple[int, ...]:
                    checkpoint()
                    return decode_tokens_balance(
                        data=indexer.eth_call(
                            chain_id=self.chain_id,
                            to_address=contract_address,
                            input_data=input_data,
                            block_identifier=block_identifier,
                        ),
                        count=count,
                    )

                return self._try_indexers(func=scan)

            return self._call_contract_indexers(
                contract_address=contract_address,
                abi=abi,
                method_name=method_name,
                arguments=arguments,
                block_identifier=block_identifier,
            )

        try:
            if scanner_data is not None:
                output = web3.eth.call(
                    {'to': contract_address, 'data': scanner_data},
                    block_identifier=parse_block_identifier(web3, block_identifier),
                )
                if not output and block_identifier != 'latest':
                    raise BadFunctionCallOutput('Empty tokens_balance response')
                return list(decode_tokens_balance(output, count))

            contract = web3.eth.contract(address=contract_address, abi=abi)
            method = getattr(contract.caller(block_identifier=block_identifier), method_name)
            result = method(*arguments or [])
        except InvalidAddress:
            raise  # propagate to _query() where it's handled properly
        except ContractLogicError as e:
            if _is_contract_revert(e):
                raise ContractReverted(
                    f'Contract {contract_address} call reverted: {e!s}',
                ) from e
            raise BlockchainQueryError(
                f'Error doing call on contract {contract_address}: {e!s}',
            ) from e
        except BadFunctionCallOutput as e:
            if (
                block_identifier != 'latest'
                and len(web3.eth.get_code(contract_address, block_identifier=block_identifier)) == 0  # noqa: E501
            ):
                raise NoContractCode(
                    f'No contract code at {contract_address} at block {block_identifier!r}',
                ) from e
            raise BlockchainQueryError(
                f'Error doing call on contract {contract_address}: {e!s}',
            ) from e
        except (Web3Exception, ValueError) as e:
            msg = str(e).lower()
            if block_identifier != 'latest' and any(
                pattern in msg
                for pattern in (
                    'missing trie node',
                    'historical state pruned',
                    'state not available',
                    'state is not available',
                    'header not found',
                    'distance to target block',
                )
            ):
                raise RemoteError(
                    f'Error doing historical call on contract {contract_address}: {e!s}',
                    cause=FailureCause.UNSUPPORTED,
                ) from e
            raise BlockchainQueryError(
                f'Error doing call on contract {contract_address}: {e!s}',
            ) from e
        return result

    def get_storage_at(
            self,
            account_address: ChecksumEvmAddress,
            position: int,
            call_order: Sequence[WeightedNode] | None = None,
    ) -> bytes:
        """Read the raw 32-byte storage word at the given slot of an address.

        May raise:
        - RemoteError if none of the nodes could return a result
        """
        return self._query(
            method=self._get_storage_at,
            call_order=call_order,
            account_address=account_address,
            position=position,
        )

    def _get_storage_at(
            self,
            web3: Web3 | None,
            account_address: ChecksumEvmAddress,
            position: int,
    ) -> bytes:
        """Read the raw 32-byte storage word at the given slot of an address.

        May raise:
        - RemoteError if an indexer is used and there is a problem querying it or
          parsing its response
        - Web3Exception/ValueError propagated by web3 if the rpc call itself fails, which
          _query() turns into a RemoteError so the next node is tried
        """
        if web3 is None:
            return self._try_indexers(func=lambda indexer: indexer.get_storage_at(
                chain_id=self.chain_id,
                account=account_address,
                position=position,
            ))

        return bytes(web3.eth.get_storage_at(account_address, position))

    def _get_transaction_receipt(
            self,
            web3: Web3 | None,
            tx_hash: EVMTxHash,
            must_exist: bool = False,
    ) -> dict[str, Any] | None:
        if tx_hash == GENESIS_HASH:
            return FAKE_GENESIS_TX_RECEIPT
        if web3 is None:
            if (tx_receipt := self._try_indexers(func=lambda indexer: indexer.get_transaction_receipt(  # noqa: E501
                chain_id=self.chain_id,
                tx_hash=tx_hash,
            ))) is None:
                if must_exist:  # fail, so other nodes can be tried
                    raise RemoteError(
                        f'Querying for {self.chain_name} receipt {tx_hash!s} returned None',
                        cause=FailureCause.BAD_DATA,
                    )

                return None  # else it does not exist

            try:
                # Turn hex numbers to int
                block_number = int(tx_receipt['blockNumber'], 16)
                tx_receipt['blockNumber'] = block_number
                tx_receipt['cumulativeGasUsed'] = int(tx_receipt['cumulativeGasUsed'], 16)
                tx_receipt['gasUsed'] = int(tx_receipt['gasUsed'], 16)
                tx_receipt['status'] = int(tx_receipt.get('status', '0x1'), 16)
                tx_index = int(tx_receipt['transactionIndex'], 16)
                tx_receipt['transactionIndex'] = tx_index
                for receipt_log in tx_receipt['logs']:
                    receipt_log['blockNumber'] = block_number
                    receipt_log['logIndex'] = deserialize_int_from_hex(
                        symbol=receipt_log['logIndex'],
                        location='etherscan tx receipt',
                    )
                    receipt_log['transactionIndex'] = tx_index
            except (DeserializationError, Web3Exception, ValueError, KeyError) as e:
                msg = str(e)
                if isinstance(e, KeyError):
                    msg = f'missing key {msg}'
                log.error(
                    f'Couldnt deserialize transaction receipt {tx_receipt} data from '
                    f'etherscan due to {msg}',
                )
                raise RemoteError(
                    f'Couldnt deserialize transaction receipt data from etherscan '
                    f'due to {msg}. Check logs for details',
                    cause=FailureCause.BAD_DATA,
                ) from e

            return tx_receipt

        # Can raise TransactionNotFound if the user's node is pruned and transaction is old
        try:
            tx_receipt = web3.eth.get_transaction_receipt(tx_hash)  # type: ignore
        except TransactionNotFound as e:
            if must_exist:  # fail, so other nodes can be tried
                raise RemoteError(
                    f'Querying for {self.chain_name} receipt {tx_hash!s} returned None',
                    cause=FailureCause.BAD_DATA,
                ) from e

            raise  # else re-raise e

        return process_result(tx_receipt)

    def _get_spam_check_receipt(
            self,
            web3: Web3 | None,
            tx_hash: EVMTxHash,
            must_exist: bool,
    ) -> dict[str, Any] | None:
        """Validate individual spam receipts like batches so _query can try another node."""
        receipt = self._get_transaction_receipt(web3, tx_hash, must_exist)
        if receipt is None:
            return None

        if not valid_receipt_logs(receipt.get('logs'), tx_hash.hex()):
            raise RemoteError(
                f'Invalid or removed log in {self.chain_name} transaction receipt',
                cause=FailureCause.BAD_DATA,
            )
        return receipt

    def maybe_get_transaction_receipt(
            self,
            tx_hash: EVMTxHash,
            call_order: Sequence[WeightedNode] | None = None,
            must_exist: bool = False,
            scan: ReceiptScan | None = None,
    ) -> dict[str, Any] | None:
        return self._query(
            method=self._get_transaction_receipt if scan is None else self._get_spam_check_receipt,
            local_failures=scan.failed_endpoints if scan is not None else None,
            call_order=call_order,
            tx_hash=tx_hash,
            must_exist=must_exist,
        )

    def get_transaction_receipt(
            self,
            tx_hash: EVMTxHash,
            call_order: Sequence[WeightedNode] | None = None,
            scan: ReceiptScan | None = None,
    ) -> dict[str, Any]:
        """Retrieves the transaction receipt for the tx_hash provided.

        This method assumes the tx_hash is present on-chain,
        and we are connected to at least one node that can retrieve it.
        """
        tx_receipt = self.maybe_get_transaction_receipt(
            call_order=call_order,
            tx_hash=tx_hash,
            must_exist=True,
            scan=scan,
        )
        if tx_receipt is None:
            raise RemoteError(
                f'{self.chain_name} tx_receipt should exist for {tx_hash!s}',
                cause=FailureCause.BAD_DATA,
            )
        return tx_receipt

    def _get_transaction_receipts(
            self,
            web3: Web3 | None,
            tx_hashes: Sequence[EVMTxHash],
            max_batch_sizes: dict[Web3, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Queries the receipts for all tx_hashes from a single node in one batched
        JSON-RPC request and returns them in the order of the given hashes.

        May raise:
        - RemoteError if web3 is None (indexers don't support JSON-RPC batching) or if
          the node errors on or mishandles the batched request (for example because it
          does not support batching), so that _query() fails over to the next node
        - TransactionNotFound if the node is missing any of the receipts, in which case
          _query() returns None and the caller falls back to per-tx queries
        """
        if web3 is None:
            raise RemoteError(
                f'Batched receipt queries for {self.chain_name} require an rpc node',
                cause=FailureCause.UNSUPPORTED,
            )

        if len(batched_hashes := [x for x in tx_hashes if x != GENESIS_HASH]) == 0:
            return [FAKE_GENESIS_TX_RECEIPT] * len(tx_hashes)

        try:
            with web3.batch_requests() as batch:
                for tx_hash in batched_hashes:
                    batch.add(web3.eth.get_transaction_receipt(tx_hash))  # type: ignore
                results = batch.execute()
        except requests.Timeout as e:
            # Slow batches need not mean the node is unreachable for individual receipts.
            raise RemoteError(
                f'Batched receipt query timed out on {self.chain_name}',
                cause=FailureCause.NETWORK,
            ) from e
        except requests.ConnectionError as e:
            if max_batch_sizes is None:
                raise
            # A gateway may reset only batched requests. Let a single lookup test connectivity.
            max_batch_sizes[web3] = 0
            raise RemoteError(
                f'Connection failed during {self.chain_name} receipt batch',
                cause=FailureCause.NETWORK,
            ) from e
        except TransactionNotFound:
            raise  # the node is missing a receipt. Handled by _query() as documented
        except (requests.HTTPError, Web3RPCError) as e:
            if isinstance(e, requests.HTTPError):
                if e.response is None or e.response.status_code not in (400, 403):
                    raise
                status = e.response.status_code
                messages = _rpc_batch_http_messages(e.response)
                detail = f'HTTP {status}'
                cause = FailureCause.UNSUPPORTED
            else:
                status = None
                cause = FailureCause.REMOTE_REJECTED
                detail = _rpc_batch_message(e.rpc_response)
                messages = [detail]

            if any(_is_rate_limit_error(message) for message in messages):
                raise RemoteError(
                    f'Rate limit exceeded querying {self.chain_name} receipts',
                    cause=FailureCause.RATE_LIMITED,
                ) from e

            if status == 403 and not (messages and all(
                BATCH_UNSUPPORTED_RE.search(message) or BATCH_SIZE_RE.search(message)
                for message in messages
            )):
                raise  # preserve the normal cooldown for other forbidden requests

            if max_batch_sizes is not None:
                if any(BATCH_SIZE_RE.search(message) for message in messages):
                    max_batch_sizes[web3] = len(batched_hashes) - 1
                elif status == 400 or any(BATCH_UNSUPPORTED_RE.search(m) for m in messages):
                    max_batch_sizes[web3] = 0

            raise RemoteError(
                f'Batched receipt query failed on {self.chain_name}: {detail}',
                cause=cause,
            ) from e
        except (Web3Exception, KeyError, IndexError, ValueError, TypeError, AttributeError) as e:
            # Web3 formatting errors can include the entire receipt, including hashes with "429".
            raise RemoteError(
                f'Invalid receipt batch on {self.chain_name} ({type(e).__name__})',
                cause=FailureCause.BAD_DATA,
            ) from e

        if len(results) != len(batched_hashes):
            raise RemoteError(
                f'A {self.chain_name} node returned {len(results)} receipts to a '
                f'batched query for {len(batched_hashes)} transactions',
                cause=FailureCause.BAD_DATA,
            )

        results_iter = iter(results)
        receipts = []
        for tx_hash in tx_hashes:
            if tx_hash == GENESIS_HASH:
                receipts.append(FAKE_GENESIS_TX_RECEIPT)
                continue

            expected = tx_hash.hex()
            if (
                not isinstance(result := next(results_iter), Mapping) or
                (receipt := process_result(result)).get('transactionHash') != expected or
                not valid_receipt_logs(receipt.get('logs'), expected)
            ):
                raise RemoteError(
                    f'Invalid {self.chain_name} receipt at batch index {len(receipts)}',
                    cause=FailureCause.BAD_DATA,
                )
            receipts.append(receipt)

        return receipts

    def get_transaction_receipts(
            self,
            tx_hashes: Sequence[EVMTxHash],
            call_order: Sequence[WeightedNode] | None = None,
            scan: ReceiptScan | None = None,
    ) -> list[dict[str, Any]] | None:
        """Retrieves the receipts for the given tx hashes with a single batched JSON-RPC
        request per attempted node and returns them in the order of the given hashes.

        Only already-connected non-pruned rpc nodes are tried, since indexers don't
        support batching and old receipts may be missing from pruned nodes. Returns None
        if no such node exists or none of them could serve the full batch, in which case
        the caller should fall back to per-tx queries which can also use indexers and
        handle single missing receipts. Reuse the scan across pages to skip rejected
        batch sizes while still trying smaller requests on the same node.
        """
        if len(tx_hashes) == 0:
            return []

        limits = SYNC_BATCH_LIMITS.get()
        max_sizes = scan.max_batch_sizes if scan is not None else (
            limits.receipts if limits is not None else None
        )
        batch_size = len(tx_hashes) - tx_hashes.count(GENESIS_HASH)
        web3_call_order = [
            node for node in (call_order if call_order is not None else self.default_call_order())
            if (rpc_node := self.rpc_mapping.get(node.node_info)) is not None and
            rpc_node.is_pruned is False and
            (max_sizes is None or batch_size <= max_sizes.get(rpc_node.rpc_client, batch_size)) and
            (scan is None or self._endpoint_key(node.node_info) not in scan.failed_endpoints)
        ]
        if len(web3_call_order) == 0:
            return None

        try:
            return self._query(
                method=self._get_transaction_receipts,
                call_order=web3_call_order,
                tx_hashes=tx_hashes,
                local_failures=scan.failed_endpoints if scan is not None else None,
                max_batch_sizes=max_sizes,
            )
        except RemoteError:
            return None

    def _get_transaction_by_hash(
            self,
            web3: Web3 | None,
            tx_hash: EVMTxHash,
            must_exist: bool = False,
    ) -> tuple[EvmTransaction, dict[str, Any]] | None:
        if web3 is None:
            tx_data = self._try_indexers(func=lambda indexer: indexer.get_transaction_by_hash(
                chain_id=self.chain_id,
                tx_hash=tx_hash,
            ))
        else:
            tx_data = web3.eth.get_transaction(tx_hash)  # type: ignore
        if tx_data is None or tx_data == 'null' or (
            isinstance(tx_data, Mapping) and 'result' in tx_data and tx_data['result'] is None
        ):
            log.debug('%s transaction %s was not found. Response was %s', self.chain_name, tx_hash, tx_data)  # noqa: E501
            if must_exist:  # fail, so other nodes can be tried
                raise TransactionNotFound(f'Transaction {tx_hash!s} was not found on {self.chain_name}')  # noqa: E501

            return None  # else it does not exist

        try:
            transaction, receipt_data = deserialize_evm_transaction(
                data=tx_data,
                internal=False,
                chain_id=self.chain_id,
                evm_inquirer=self,
            )
        except (DeserializationError, ValueError) as e:
            raise RemoteError(
                f'Couldnt deserialize evm transaction data from {tx_data}. Error: {e!s}',
                cause=FailureCause.BAD_DATA,
            ) from e

        if receipt_data is None:
            raise RemoteError(
                f'{self.chain_name} transaction {tx_hash!s} receipt_data is expected to exist',
                cause=FailureCause.BAD_DATA,
            )  # as etherscan getTransactionByHash does not contains gasUsed
        return transaction, receipt_data

    def maybe_get_transaction_by_hash(
            self,
            tx_hash: EVMTxHash,
            call_order: Sequence[WeightedNode] | None = None,
            must_exist: bool = False,
    ) -> tuple[EvmTransaction, dict[str, Any]]:
        """Gets transaction by hash and raw receipt data.

        May raise:
        - InputError if the transaction does not exist on-chain.
        - RemoteError if no node can reliably answer the query.
        """
        if (result := self._query(
            method=self._get_transaction_by_hash,
            call_order=call_order,
            tx_hash=tx_hash,
            must_exist=must_exist,
        )) is None:
            raise InputError(f'Transaction {tx_hash!s} was not found on {self.chain_name}')

        return result

    def get_transaction_by_hash(
            self,
            tx_hash: EVMTxHash,
            call_order: Sequence[WeightedNode] | None = None,
    ) -> tuple[EvmTransaction, dict[str, Any]]:
        """Retrieves information about a transaction from its hash.

        This method assumes the tx_hash is present on-chain,
        and we are connected to at least 1 node that can retrieve it.
        """
        return self.maybe_get_transaction_by_hash(
            call_order=call_order,
            tx_hash=tx_hash,
            must_exist=True,
        )

    def _get_transactions_by_hash(
            self,
            web3: Web3 | None,
            tx_hashes: Sequence[EVMTxHash],
    ) -> list[tuple[EvmTransaction, dict[str, Any]]]:
        """Queries the transactions, their receipts and the timestamps of their blocks from a
        single node with one batched JSON-RPC request each and returns them in the order of
        the given hashes. Genesis is not supported, see ensure_genesis_tx_data_exists.

        Receipts of Optimism transactions before bedrock are left out of the batch and are
        queried by deserialization instead, since it has to ask the official node first.

        May raise:
        - RemoteError if web3 is None (indexers don't support JSON-RPC batching), if the node
          errors on or mishandles a batched request, or if a transaction can't be deserialized,
          so that _query() fails over to the next node
        - TransactionNotFound if the node is missing any of the transactions or receipts, in
          which case _query() returns None and the caller falls back to per-tx queries
        """
        if web3 is None:
            raise RemoteError(
                f'Batched transaction queries for {self.chain_name} require an rpc node',
                cause=FailureCause.UNSUPPORTED,
            )

        try:
            with web3.batch_requests() as batch:
                for tx_hash in tx_hashes:
                    batch.add(web3.eth.get_transaction(tx_hash))  # type: ignore
                tx_results = cast('list[dict[str, Any]]', batch.execute())
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 400:
                if any(_is_rate_limit_error(m) for m in _rpc_batch_http_messages(e.response)):
                    raise RemoteError(
                        f'Rate limit exceeded querying {self.chain_name} transactions',
                        cause=FailureCause.RATE_LIMITED,
                    ) from e

                if (limits := SYNC_BATCH_LIMITS.get()) is not None:
                    limits.transactions[web3] = len(tx_hashes) - 1
            raise
        except (Web3Exception, KeyError) as e:
            if isinstance(e, TransactionNotFound):
                raise  # the node is missing a transaction. Handled by _query() as documented

            raise RemoteError(
                f'Batched transaction query to a {self.chain_name} node failed, probably '
                f'due to the node not supporting batched requests: {e!s}',
                cause=FailureCause.UNSUPPORTED,
            ) from e

        if len(tx_results) != len(tx_hashes):
            raise RemoteError(
                f'A {self.chain_name} node returned {len(tx_results)} transactions to a '
                f'batched query for {len(tx_hashes)} transactions',
                cause=FailureCause.BAD_DATA,
            )

        block_timestamps: dict[int, Timestamp] = {}
        block_numbers: list[int] = []
        receipt_hashes: list[EVMTxHash] = []
        for tx_hash, tx_data in zip(tx_hashes, tx_results, strict=True):
            if (block_number := tx_data['blockNumber']) is None:
                raise RemoteError(
                    f'{self.chain_name} transaction {tx_hash!s} is pending',
                    cause=FailureCause.BAD_DATA,
                )
            if (cached := self.block_to_timestamp_cache.get(block_number)) is not None:
                block_timestamps[block_number] = cached
            elif block_number not in block_timestamps:
                block_timestamps[block_number] = Timestamp(0)  # placeholder until queried
                block_numbers.append(block_number)
            # Some nodes return null L1 fees for Optimism transactions before bedrock, so
            # leave those receipts to deserialization, which queries the official node first.
            if not (self.chain_id == ChainID.OPTIMISM and block_number < OP_BEDROCK_BLOCK):
                receipt_hashes.append(tx_hash)

        limits = SYNC_BATCH_LIMITS.get()
        receipts: dict[EVMTxHash, dict[str, Any]] = {} if len(receipt_hashes) == 0 else dict(zip(
            receipt_hashes,
            self._get_transaction_receipts(
                web3=web3,
                tx_hashes=receipt_hashes,
                max_batch_sizes=limits.receipts if limits is not None else None,
            ),
            strict=True,
        ))

        if len(block_numbers) != 0:
            try:
                with web3.batch_requests() as batch:
                    for block_number in block_numbers:
                        batch.add(web3.eth.get_block(block_number))
                    block_results = cast('list[dict[str, Any]]', batch.execute())
            except (Web3Exception, KeyError) as e:
                raise RemoteError(
                    f'Batched block query to a {self.chain_name} node failed: {e!s}',
                    cause=FailureCause.UNSUPPORTED,
                ) from e

            if len(block_results) != len(block_numbers):
                raise RemoteError(
                    f'A {self.chain_name} node returned {len(block_results)} blocks to a '
                    f'batched query for {len(block_numbers)} blocks',
                    cause=FailureCause.BAD_DATA,
                )
            for block_number, block_data in zip(block_numbers, block_results, strict=True):
                timestamp = Timestamp(read_integer(block_data, 'timestamp', 'web3'))
                block_timestamps[block_number] = timestamp
                self.block_to_timestamp_cache.add(key=block_number, value=timestamp)

        result = []
        for tx_hash, raw_tx_data in zip(tx_hashes, tx_results, strict=True):
            tx_data = dict(raw_tx_data)  # copy so that the block timestamp can be added
            tx_data['timeStamp'] = block_timestamps[tx_data['blockNumber']]
            try:
                transaction, receipt_data = deserialize_evm_transaction(
                    data=tx_data,
                    internal=False,
                    chain_id=self.chain_id,
                    evm_inquirer=self,
                    receipt_data=receipts.get(tx_hash),
                )
            except (DeserializationError, ValueError) as e:
                raise RemoteError(
                    f'Couldnt deserialize evm transaction data from {tx_data}. Error: {e!s}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            result.append((transaction, receipt_data))

        return result

    def get_transactions_by_hash(
            self,
            tx_hashes: Sequence[EVMTxHash],
            call_order: Sequence[WeightedNode] | None = None,
    ) -> list[tuple[EvmTransaction, dict[str, Any]]] | None:
        """Retrieves the transactions and raw receipts of the given tx hashes, which must exist
        on-chain, with batched JSON-RPC requests and returns them in the order of the hashes.

        Only already-connected non-pruned rpc nodes are tried, since indexers don't support
        batching and old transactions may be missing from pruned nodes. Returns None if no
        such node exists or none of them could serve the full batch, in which case the caller
        should fall back to get_transaction_by_hash for each hash.
        """
        if len(tx_hashes) == 0:
            return []

        limits = SYNC_BATCH_LIMITS.get()
        size = len(tx_hashes)
        web3_call_order = [
            node for node in (call_order if call_order is not None else self.default_call_order())
            if (rpc_node := self.rpc_mapping.get(node.node_info)) is not None and
            rpc_node.is_pruned is False and
            (limits is None or (
                size <= limits.transactions.get(rpc_node.rpc_client, size) and
                size <= limits.receipts.get(rpc_node.rpc_client, size)
            ))
        ]
        if len(web3_call_order) == 0:
            return None

        try:
            return self._query(
                method=self._get_transactions_by_hash,
                call_order=web3_call_order,
                tx_hashes=tx_hashes,
            )
        except RemoteError:
            return None

    def get_logs(
            self,
            contract_address: ChecksumEvmAddress,
            abi: ABI,
            event_name: str,
            argument_filters: dict[str, Any],
            from_block: int,
            to_block: int | Literal['latest'] = 'latest',
            call_order: Sequence[WeightedNode] | None = None,
            log_iteration_cb: LogIterationCallback | None = None,
            log_iteration_cb_arguments: GnosisWithdrawalsQueryParameters | None = None,
            initial_block_range: int | None = None,
            query_full_indexer_range: bool = False,
    ) -> list[dict[str, Any]]:
        if call_order is None:  # Default call order for logs
            call_order = [self.indexers_node]
            if (node_info := self.get_own_node_info()) is not None:
                call_order.append(
                    WeightedNode(
                        node_info=node_info,
                        active=True,
                        weight=ONE,
                    ),
                )
        return self._query(
            method=self._get_logs,
            call_order=call_order,
            contract_address=contract_address,
            abi=abi,
            event_name=event_name,
            argument_filters=argument_filters,
            from_block=from_block,
            to_block=to_block,
            log_iteration_cb=log_iteration_cb,
            log_iteration_cb_arguments=log_iteration_cb_arguments,
            initial_block_range=initial_block_range,
            query_full_indexer_range=query_full_indexer_range,
        )

    def _get_logs(
            self,
            web3: Web3 | None,
            contract_address: ChecksumEvmAddress,
            abi: ABI,
            event_name: str,
            argument_filters: dict[str, Any],
            from_block: int,
            to_block: int | Literal['latest'] = 'latest',
            log_iteration_cb: LogIterationCallback | None = None,
            log_iteration_cb_arguments: GnosisWithdrawalsQueryParameters | None = None,
            initial_block_range: int | None = None,
            query_full_indexer_range: bool = False,
    ) -> list[dict[str, Any]]:
        """Queries logs of an evm contract
        May raise:

        - EventNotInABI if the given event is not in the ABI
        - RemoteError if etherscan is used and there is a problem with
        reaching it or with the returned result
        """
        try:
            event_abi = find_matching_event_abi(abi=abi, event_name=event_name)
        except ValueError as e:
            raise EventNotInABI from e

        _, filter_args = construct_event_filter_params(
            event_abi=event_abi,
            abi_codec=Web3().codec,
            contract_address=contract_address,
            argument_filters=argument_filters,
            from_block=from_block,
            to_block=to_block,
        )

        if event_abi.get('anonymous', False):
            # web3.py does not handle the anonymous events correctly and adds the first topic
            filter_args['topics'] = filter_args['topics'][1:]  # pyright: ignore  # I think FilterParams is not well defined. It always has topics
        events: list[dict[str, Any]] = []
        start_block = from_block

        log.debug(f'Ready to query logs for {filter_args} at {contract_address} ({self.chain_id}) from {start_block} to {to_block}')  # noqa: E501
        if web3 is not None:
            # The bridge checkpoints every completed range. An owned node can lag behind
            # the indexer that resolved the sync end and return empty logs above its tip.
            if log_iteration_cb_arguments is not None and to_block != 'latest':
                to_block = min(to_block, web3.eth.block_number)
            events = _query_web3_get_logs(
                web3=web3,
                filter_args=filter_args,
                from_block=from_block,
                to_block=to_block,
                contract_address=contract_address,
                event_name=event_name,
                argument_filters=argument_filters,
                initial_block_range=(
                    self.logquery_block_range(web3=web3, contract_address=contract_address)
                    if initial_block_range is None else initial_block_range
                ),
                log_iteration_cb=log_iteration_cb,
                log_iteration_cb_arguments=log_iteration_cb_arguments,
            )
        else:  # etherscan
            until_block = (
                self._get_latest_block_number(web3=None) if to_block == 'latest' else to_block
            )
            blocks_step = (
                until_block - start_block
                if query_full_indexer_range else INDEXER_LOGQUERY_BLOCK_RANGE
            )
            while start_block <= until_block:
                checkpoint()  # cancellation checkpoint: this loop can make hundreds of queries
                while True:
                    end_block = min(start_block + blocks_step, until_block)
                    try:
                        new_events = self._try_indexers(func=lambda indexer, start=start_block, end=end_block: indexer.get_logs(  # type: ignore[misc]  # noqa: E501
                            chain_id=self.chain_id,
                            contract_address=contract_address,
                            topics=filter_args.get('topics', []),
                            from_block=start,
                            to_block=end,
                            existing_events=events,
                        ))
                    except RemoteError as e:
                        if isinstance(e, RequestTooLargeError) or (
                            'Please select a smaller result dataset' in str(e)
                        ):
                            blocks_step = (end_block - start_block) // 2
                            if blocks_step < 100:
                                raise
                        elif (
                            end_block - start_block > INDEXER_LOGQUERY_BLOCK_RANGE and
                            e.cause in (FailureCause.NETWORK, FailureCause.REMOTE_REJECTED)
                        ):
                            # Some providers return a generic timeout or rejection for wide ranges.
                            blocks_step = INDEXER_LOGQUERY_BLOCK_RANGE
                        else:
                            raise
                    else:
                        break

                # A full page may stop mid-block. Retry that block and checkpoint only
                # through the preceding one, even if the next request fails.
                next_block = (
                    new_events[-1]['blockNumber'] if len(new_events) == 1000 else end_block + 1
                )
                if next_block <= start_block:
                    raise RemoteError(
                        f'Log page for {contract_address} on {self.chain_name} did not advance '
                        f'past block {start_block}',
                        cause=FailureCause.BAD_DATA,
                    )
                if log_iteration_cb is not None:
                    log_iteration_cb(
                        last_block_queried=next_block - 1,
                        filters=argument_filters,
                        new_events=new_events,
                        cb_arguments=log_iteration_cb_arguments,
                    )

                start_block = next_block
                events.extend(new_events)

        return events

    def multicall(
            self,
            calls: list[tuple[ChecksumEvmAddress, str]],
            # only here to comply with multicall_2
            require_success: bool = True,  # pylint: disable=unused-argument
            call_order: Sequence[WeightedNode] | None = None,
            block_identifier: BlockIdentifier = 'latest',
            calls_chunk_size: int = MULTICALL_CHUNKS,
    ) -> Any:
        """Uses MULTICALL contract. Failure of one call is a failure of the entire multicall.
        Tries regular nodes first, falls back to indexers if they fail.
        source: https://etherscan.io/address/0xeefBa1e63905eF1D7ACbA5a8513c70307C1cE441#code
        Can raise:
        - RemoteError
        """
        # _query only knows about the nodes that cool down when it builds the call order
        cooling_causes: set[FailureCause] = set()
        if call_order is None:
            call_order = self.default_call_order()
            cooling_causes = self._cooling_node_causes(
                method_name=self._call_contract.__name__,
                block_identifier=block_identifier,
            )
        estimated_length = sum(len(call[1]) for call in calls)

        # try regular nodes first
        nodes_error: RemoteError | None = None
        if len(regular_nodes := [n for n in call_order if n.node_info.name != EVM_INDEXERS_NODE_NAME]) != 0:  # noqa: E501
            chunk_size = 3 if (
                (failed := self._multicall_failed_length.get('nodes')) is not None and
                estimated_length >= failed
            ) else calls_chunk_size
            try:
                return self._execute_multicall(
                    calls=calls,
                    call_order=regular_nodes,
                    block_identifier=block_identifier,
                    calls_chunk_size=chunk_size,
                    estimated_length=estimated_length,
                    cache_key='nodes',
                )
            except RemoteError as e:
                nodes_error = e  # fall through to indexers

        # fallback to indexers
        chunk_size = 3 if (
            (failed := self._multicall_failed_length.get('indexers')) is not None and
            estimated_length >= failed
        ) else calls_chunk_size
        try:
            return self._execute_multicall(
                calls=calls,
                call_order=[self.indexers_node],
                block_identifier=block_identifier,
                calls_chunk_size=chunk_size,
                estimated_length=estimated_length,
                cache_key='indexers',
            )
        except RemoteError as e:
            # Either side answering would do, so a retry helps if the nodes failed, or a
            # node was left out, for a reason that may heal even when the indexers can never
            # serve the call. A revert or a request too large keeps its own type, which
            # callers act on.
            if isinstance(e, (ContractReverted, RequestTooLargeError)):
                raise

            causes = {e.cause}
            if nodes_error is not None:
                causes.add(nodes_error.cause)
            causes.update(cooling_causes)
            if (cause := alternatives_cause(causes)) == e.cause:
                raise

            raise RemoteError(str(e), cause=cause, error_code=e.error_code) from e

    def _execute_multicall(
            self,
            calls: list[tuple[ChecksumEvmAddress, str]],
            call_order: Sequence[WeightedNode],
            block_identifier: BlockIdentifier,
            calls_chunk_size: int,
            estimated_length: int,
            cache_key: Literal['nodes', 'indexers'],
    ) -> Any:
        """Execute multicall with retry on RequestTooLargeError using smaller chunks.

        May raise:
        - RemoteError if none of the rpcs can get a result
        - RequestTooLargeError if we encounter a 414 error from etherscan-like
          indexers or gas limit errors from rpcs and retrying with smaller chunks fails
        """
        try:
            output = []
            for call_chunk in get_chunks(calls, n=calls_chunk_size):
                _, chunk_output = self.contract_multicall.call(
                    node_inquirer=self,
                    method_name='aggregate',
                    arguments=[call_chunk],
                    call_order=call_order,
                    block_identifier=block_identifier,
                )
                output.extend(chunk_output)
        except RequestTooLargeError:
            if calls_chunk_size <= 3:
                raise
            self._multicall_failed_length[cache_key] = estimated_length
            return self._execute_multicall(
                calls=calls,
                call_order=call_order,
                block_identifier=block_identifier,
                calls_chunk_size=3,
                estimated_length=estimated_length,
                cache_key=cache_key,
            )
        else:
            return output

    def multicall_2(
            self,
            calls: list[tuple[ChecksumEvmAddress, str]],
            require_success: bool,
            call_order: Sequence[WeightedNode] | None = None,
            block_identifier: BlockIdentifier = 'latest',
            # only here to comply with multicall
            calls_chunk_size: int = MULTICALL_CHUNKS,  # pylint: disable=unused-argument
    ) -> list[tuple[bool, bytes]]:
        """
        Uses MULTICALL_2 contract. If require success is set to False any call in the list
        of calls is allowed to fail.
        source: https://etherscan.io/address/0x5BA1e12693Dc8F9c48aAD8770482f4739bEeD696#code"""
        return self.contract_multicall.call(
            node_inquirer=self,
            method_name='tryAggregate',
            arguments=[require_success, calls],
            call_order=call_order,
            block_identifier=block_identifier,
        )

    def multicall_specific(
            self,
            contract: EvmContract,
            method_name: str,
            arguments: list[Any],
            call_order: Sequence[WeightedNode] | None = None,
            decode_result: bool = True,
    ) -> Any:
        calls = [(
            contract.address,
            contract.encode(method_name=method_name, arguments=i),
        ) for i in arguments]
        output = self.multicall(calls, True, call_order)
        if decode_result is False:
            return output
        return [contract.decode(x, method_name, arguments[0]) for x in output]

    def _process_and_create_erc20_info(
            self,
            output: list[tuple[bool, bytes]],
            address: ChecksumEvmAddress,
    ) -> dict[str, Any]:
        """May raise:
        - NotERC20Conformant
        """
        info: dict[str, Any] = {}
        contract = EvmContract(address=address, abi=self.contracts.erc20_abi, deployed_block=0)
        try:
            decoded = self._process_contract_info(
                output=output,
                properties=ERC20_PROPERTIES,
                contract=contract,
                token_kind=TokenKind.ERC20,
            )
        except (OverflowError, DeserializationError) as e:
            # This can happen when contract follows the ERC20 standard methods
            # but name and symbol return bytes instead of string. UNIV1 LP is such a case
            # It can also happen if the method is missing and they are all hitting
            # the fallback function. old WETH contract is such a case
            log.error(
                f'{address} failed to decode as ERC20 token. '
                f'Trying with token ABI using bytes. {e!s}',
            )
            abi = self.contracts.univ1lp_abi
            contract = EvmContract(address=address, abi=abi, deployed_block=0)
            try:
                decoded = self._process_contract_info(
                    output=output,
                    properties=ERC20_PROPERTIES,
                    contract=contract,
                    token_kind=TokenKind.ERC20,
                )
            except (OverflowError, DeserializationError) as err:
                # if even the bytes abi fails, this definitely isn't a valid erc20 token
                raise NotERC20Conformant from err

            log.debug(f'{address} was successfully decoded as ERC20 token')

        for prop, value in zip_longest(ERC20_PROPERTIES, decoded):
            if isinstance(value, bytes):
                value = value.rstrip(b'\x00').decode()  # noqa: PLW2901
            info[prop] = value

        return info

    def is_token_query_on_cooldown(self, address: ChecksumEvmAddress) -> bool:
        """Share the node failure cooldown across metadata and vault discovery queries."""
        return (
            (failed_at := self.token_query_failures.get(address)) is not None and
            ts_now() - failed_at < TOKEN_QUERY_FAILURE_COOLDOWN
        )

    def _query_token_contract(
            self,
            abi: ABI,
            properties: tuple[str, ...],
            address: ChecksumEvmAddress,
    ) -> list[tuple[bool, bytes]]:
        """Query the given properties of a token contract. A failure to reach the nodes is
        recorded in the token query failures of the transaction being decoded, if any. Once
        one is recorded the nodes are not queried again for that transaction, since it is
        left undecoded anyway and each query would go through the whole node failover.

        After a failure the address is not queried again for TOKEN_QUERY_FAILURE_COOLDOWN, so
        that the many transactions of a token seen while the nodes fail don't each go through
        the node failover. Those queries fail and are recorded as if the nodes were reached.
        Requests of the user can skip the cooldown with forget_token_query_failures.

        A multicall that reverts or runs out of gas was answered by the nodes, so it is not a
        failure to reach them. That is what the contract does every time, e.g. a spam token
        whose getters burn all the gas or return huge data, and treating it as an outage would
        leave its transactions undecoded forever. All its calls are reported as failed instead,
        which is the answer of a contract that does not conform to the token standard.

        May raise:
        - TokenQueryFailed if the nodes could not be reached, now or within the cooldown
        """
        if is_token_query_deferring():
            record_token_query_failure(address)
            raise TokenQueryFailed(
                f'Not querying token {address} since a token query of the same '
                'transaction failed to reach the nodes',
            )

        if self.is_token_query_on_cooldown(address):
            record_token_query_failure(address)
            raise TokenQueryFailed(
                f'Not querying token {address} since its query failed to reach the nodes '
                'recently',
            )

        contract = EvmContract(address=address, abi=abi, deployed_block=0)
        try:
            # Output contains call status and result
            output = self.multicall_2(
                require_success=False,
                calls=[(address, contract.encode(method_name=prop)) for prop in properties],
            )
        except (ContractReverted, RequestTooLargeError) as e:
            log.warning('Token query of %s failed on chain due to %s', address, e)
            output = [(False, b'')] * len(properties)
        except RemoteError as e:
            self.token_query_failures.add(address, ts_now())
            record_token_query_failure(address)
            raise TokenQueryFailed(
                f'Failed to query token {address} due to {e!s}',
                cause=e.cause,
            ) from e

        self.token_query_failures.remove(address)
        return output

    def forget_token_query_failures(self, address: ChecksumEvmAddress | None = None) -> None:
        """Let the token contract of the given address, or of all if None, be queried again
        before TOKEN_QUERY_FAILURE_COOLDOWN passes, for requests of the user, since the nodes
        may be back. See _query_token_contract."""
        if address is None:
            self.token_query_failures.clear()
        else:
            self.token_query_failures.remove(address)

    def get_erc20_contract_info(self, address: ChecksumEvmAddress) -> dict[str, Any]:
        """
        Query an erc20 contract address and return basic information as:
        - Decimals
        - name
        - symbol
        At all times, the dictionary returned contains the keys; decimals, name & symbol.
        Although the values might be None.
        if it is provided in the contract. This method may raise:
        - BadFunctionCallOutput: If there is an error calling a bad address
        - NotERC20Conformant
        - TokenQueryFailed if the nodes could not be reached
        """
        return self.get_erc20_contract_info_and_missing(address=address)[0]

    def get_erc20_contract_info_and_missing(
            self,
            address: ChecksumEvmAddress,
    ) -> tuple[dict[str, Any], frozenset[str]]:
        """Same as get_erc20_contract_info but also returns which of the ERC20_PROPERTIES the
        contract did not return, since their values in the info are only defaults."""
        if (cache := self.contract_info_erc20_cache.get(address)) is not None:
            return cache

        output = self._query_token_contract(
            abi=self.contracts.erc20_abi,
            properties=ERC20_PROPERTIES,
            address=address,
        )
        result = (
            self._process_and_create_erc20_info(output=output, address=address),
            _missing_properties(properties=ERC20_PROPERTIES, output=output),
        )
        self.contract_info_erc20_cache.add(address, result)
        return result

    def _decode_erc20_property(
            self,
            prop: str,
            output: tuple[bool, bytes],
            address: ChecksumEvmAddress,
    ) -> Any:
        """Decode a single property of an erc20 contract query output on its own.
        Returns the value or None if the call failed, returned nothing or can't be decoded."""
        if output[0] is False or len(output[1]) == 0:
            return None

        for abi in (self.contracts.erc20_abi, self.contracts.univ1lp_abi):  # the latter has bytes name and symbol  # noqa: E501
            try:
                value = self._process_contract_info(
                    output=[output],
                    properties=(prop,),
                    contract=EvmContract(address=address, abi=abi, deployed_block=0),
                    token_kind=TokenKind.ERC20,
                )[0]
                return value.rstrip(b'\x00').decode() if isinstance(value, bytes) else value
            except (OverflowError, DeserializationError, UnicodeDecodeError):
                continue

        return None

    def get_multiple_erc20_contracts_info(
            self,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> dict[ChecksumEvmAddress, dict[str, Any]]:
        """Query decimals, symbol and name of many erc20 contracts in a single multicall.

        The result has, for each address, only the properties that were returned and could be
        decoded, so a value in it is never a default. Addresses with no property are not in it.
        Unlike get_erc20_contract_info this does not read the contract info cache, it drops the
        entries of the queried addresses since they may be stale, and a failed query is raised.

        May raise:
        - RemoteError if the multicall could not be executed
        """
        # the calldata does not depend on the contract address
        contract = EvmContract(
            address=ZERO_ADDRESS,
            abi=self.contracts.erc20_abi,
            deployed_block=0,
        )
        encoded = [contract.encode(method_name=prop) for prop in ERC20_PROPERTIES]
        output = self.multicall_2(
            require_success=False,
            calls=[(address, data) for address in addresses for data in encoded],
        )
        result: dict[ChecksumEvmAddress, dict[str, Any]] = {}
        for idx, address in enumerate(addresses):
            self.contract_info_erc20_cache.remove(address)  # may have the details before a fix
            token_output = output[idx * ERC20_PROPERTIES_NUM:(idx + 1) * ERC20_PROPERTIES_NUM]
            if len(info := {
                prop: value for prop, prop_output in zip(ERC20_PROPERTIES, token_output, strict=True)  # noqa: E501
                if (value := self._decode_erc20_property(prop=prop, output=prop_output, address=address)) is not None  # noqa: E501
            }) != 0:
                result[address] = info

        return result

    def get_erc721_contract_info(self, address: ChecksumEvmAddress) -> dict[str, Any]:
        """
        Query an erc721 contract address and return basic information.
        - name
        - symbol
        At all times, the dictionary returned contains the keys; name & symbol.
        Although the values might be None. https://eips.ethereum.org/EIPS/eip-721
        According to the standard both name and symbol are optional.
        if it is provided in the contract. This method may raise:
        - BadFunctionCallOutput: If there is an error calling a bad address
        - NotERC721Conformant: If the address can't be decoded as an ERC721 contract
        - TokenQueryFailed if the nodes could not be reached
        """
        if (cache := self.contract_info_erc721_cache.get(address)) is not None:
            return cache
        if address in self.non_conformant_erc721_cache:
            raise NotERC721Conformant(f'{address} token does not conform to the ERC721 spec')

        output = self._query_token_contract(abi=self.contracts.erc721_abi, properties=ERC721_PROPERTIES, address=address)  # noqa: E501

        try:
            decoded = self._process_contract_info(
                output=output,
                properties=ERC721_PROPERTIES,
                contract=EvmContract(address=address, abi=self.contracts.erc721_abi, deployed_block=0),  # noqa: E501
                token_kind=TokenKind.ERC721,
            )
        except (OverflowError, DeserializationError) as e:
            self.non_conformant_erc721_cache.add(address)
            raise NotERC721Conformant(f'{address} token does not conform to the ERC721 spec') from e  # noqa: E501

        info: dict[str, Any] = {}
        for prop, value in zip_longest(ERC721_PROPERTIES, decoded):
            if isinstance(value, bytes):
                value = value.rstrip(b'\x00').decode()  # noqa: PLW2901
            info[prop] = value

        self.contract_info_erc721_cache.add(address, info)
        return info

    def _process_contract_info(
            self,
            output: list[tuple[bool, bytes]],
            properties: tuple[str, ...],
            contract: EvmContract,
            token_kind: TokenKind,
    ) -> list[int | (str | bytes) | None]:
        """Decodes information i.e. (decimals, symbol, name) about the token contract.
        - `decimals` property defaults to 18.
        - `name` and `symbol` default to None.
        May raise:
        - OverflowError
        - DeserializationError if the output of a method can't be decoded as its abi type
        """
        decoded_contract_info = []
        for method_name, method_value in zip(properties, output, strict=True):
            if method_value[0] is True and len(method_value[1]) != 0:
                decoded_contract_info.append(contract.decode(method_value[1], method_name)[0])
                continue

            if token_kind == TokenKind.ERC20:
                # for missing erc20 methods, use default decimals for decimals or None for others
                if method_name == 'decimals':
                    decoded_contract_info.append(DEFAULT_TOKEN_DECIMALS)
                else:
                    decoded_contract_info.append(None)
            else:  # for all others default to None
                decoded_contract_info.append(None)

        return decoded_contract_info

    def get_contract_deployed_block(self, address: ChecksumEvmAddress) -> int | None:
        """Get the deployed block of a contract

        Returns None if the address is not a contract.

        May raise:
        - RemoteError: in case of a problem contacting chain/nodes/remotes"""
        if (deployed_hash := self.get_contract_creation_hash(
            chain_id=self.chain_id,
            address=address,
        )) is None:
            return None

        transaction, _ = self.get_transaction_by_hash(deployed_hash)
        return transaction.block_number

    def timestamp_range_to_block_range(
            self,
            from_ts: Timestamp,
            to_ts: Timestamp,
    ) -> tuple[int, int]:
        """Resolve both ends of a timestamp range to block numbers.

        Whatever is not already cached is resolved by a single indexer, so the two ends of
        the window cannot come from indexers holding different views of the chain. A cached
        value is safe to mix in: it came from a resolution that succeeded, and blocks are
        monotonic in time.

        May raise:
        - RemoteError if no indexer can resolve the range, or if the resolved window is
        inverted. An inverted window would otherwise be handed to the indexers as-is, and
        they answer it with an empty result and no error, which is indistinguishable from
        the address genuinely having no history in that period.
        - NoAvailableIndexers if there are no indexers available
        """
        return self._resolve_timestamp_range(from_ts=from_ts, to_ts=to_ts)[:2]

    def _resolve_timestamp_range(
            self,
            from_ts: Timestamp,
            to_ts: Timestamp,
            query_end: QueryEnd | None = None,
    ) -> tuple[int, int, frozenset[EvmIndexer]]:
        """Like timestamp_range_to_block_range, also reporting who could not resolve it.

        A range ending at the end of the sync query_end belongs to takes its block from it.
        """
        cache = self.timestamp_to_block_cache[self.chain_id]
        if query_end is not None and query_end.timestamp != to_ts:
            query_end = None  # the sync's end only applies to the range that ends on it

        cached_from = cache.get(from_ts)
        cached_to = query_end.block if query_end is not None else cache.get(to_ts)
        # The block range is cached, so only the first of the three queries an address makes
        # over a range actually resolves it. Remember who failed alongside it, or the
        # internal transaction and token transfer queries would go straight back to the
        # indexer the transaction query just found to be behind.
        failed = self.range_indexer_failures.get((from_ts, to_ts)) or frozenset()
        if cached_from is not None and cached_to is not None:
            from_block, to_block = cached_from, cached_to
        else:
            def resolve(indexer: EtherscanLikeApi) -> tuple[int, int]:
                resolved: dict[Timestamp, int] = {}
                if cached_from is not None:
                    resolved[from_ts] = cached_from
                if cached_to is not None:
                    resolved[to_ts] = cached_to

                for ts in (from_ts, to_ts):  # a one element range asks for the same ts twice
                    if ts not in resolved:
                        resolved[ts] = indexer.get_blocknumber_by_time(
                            chain_id=self.chain_id, ts=ts, closest='before',
                        )

                return resolved[from_ts], resolved[to_ts]

            (from_block, to_block), _, failed = self._try_indexers_reporting_failures(
                func=resolve,
            )
            cache.add(key=from_ts, value=from_block)
            cache.add(key=to_ts, value=to_block)
            self.range_indexer_failures.add(key=(from_ts, to_ts), value=failed)

        if from_block > to_block:
            raise RemoteError(
                f'Resolved an inverted {self.chain_name} block range for {from_ts} - {to_ts}: '
                f'{from_block} - {to_block}. An indexer is behind on the chain.',
                cause=FailureCause.BAD_DATA,
            )

        # Who could not resolve the end cannot serve a range ending there. This only skips
        # them for the ranges of this one sync that end on its end block. Earlier chunks and
        # later syncs, which end at a different timestamp, ask them again.
        if query_end is not None:
            failed |= query_end.failed

        return from_block, to_block, failed

    def resolve_query_end(self, end_ts: Timestamp) -> QueryEnd:
        """Resolve the block a transaction sync ending at end_ts stops at.

        Resolved as a one element range so the block and the indexers that could not
        resolve it are cached, and syncs ending at the same time do not ask again.

        May raise:
        - RemoteError if no indexer can resolve the block
        - NoAvailableIndexers if there are no indexers available
        """
        block, _, failed = self._resolve_timestamp_range(from_ts=end_ts, to_ts=end_ts)
        log.debug('%s transaction queries up to %s end at block %s', self.chain_name, end_ts, block)  # noqa: E501
        return QueryEnd(timestamp=end_ts, block=block, failed=failed)

    @contextmanager
    def block_range_skipping_stale_indexers(
            self,
            period: TimestampOrBlockRange,
            query_end: QueryEnd | None = None,
    ) -> Generator[TimestampOrBlockRange]:
        """Convert period to blocks, and inside the body skip indexers that could not.

        An indexer that cannot resolve a block for a timestamp in the range has told us its
        index does not reach that far. Asking it for the transactions of that same range is
        then pointless, and its answer is actively dangerous: it reports no results rather
        than an error, which reads as "the address had no activity" and gets the range
        recorded as fully queried. That is how a stale indexer silently costs a user a day
        of history that only a manual repull brings back.
        """
        if period.range_type != 'timestamps':
            yield period  # already blocks, nothing was resolved and nothing can be stale
            return

        from_block, to_block, failed = self._resolve_timestamp_range(
            from_ts=Timestamp(period.from_value),
            to_ts=Timestamp(period.to_value),
            query_end=query_end,
        )
        if len(failed) != 0:
            log.debug(
                'Indexers %s could not resolve the %s range %s - %s. Not using them for its '
                'transactions either.',
                [x.serialize() for x in failed], self.chain_name,
                period.from_value, period.to_value,
            )

        token = DEGRADED_INDEXERS.set(DEGRADED_INDEXERS.get() | failed)
        try:
            yield TimestampOrBlockRange(
                range_type='blocks',
                from_value=from_block,
                to_value=to_block,
            )
        finally:
            DEGRADED_INDEXERS.reset(token)

    def maybe_timestamp_to_block_range(
            self,
            period: TimestampOrBlockRange,
    ) -> TimestampOrBlockRange:
        if period.range_type == 'timestamps':
            from_block, to_block = self.timestamp_range_to_block_range(
                from_ts=Timestamp(period.from_value),
                to_ts=Timestamp(period.to_value),
            )
            return TimestampOrBlockRange(
                range_type='blocks',
                from_value=from_block,
                to_value=to_block,
            )

        return period  # no op for block ranges

    # -- methods to be implemented by child classes --

    def get_blocknumber_by_time(
            self,
            ts: Timestamp,
            closest: Literal['before', 'after'] = 'before',
    ) -> int:
        """Searches for the blocknumber of a specific timestamp, checking the cached values first
        and then querying the indexers, with blockscout first, then etherscan.
        May raise RemoteError if all indexers fail.
        """
        # check if value exists in the cache
        if (block_number := self.timestamp_to_block_cache[self.chain_id].get(ts)) is not None:
            return block_number

        block_number = self._try_indexers(
            func=lambda indexer: indexer.get_blocknumber_by_time(
                chain_id=self.chain_id,
                ts=ts,
                closest=closest,
            ),
        )
        self.timestamp_to_block_cache[self.chain_id].add(key=ts, value=block_number)
        return block_number

    def maybe_get_l1_fees(
            self,
            account: ChecksumEvmAddress,
            tx_hash: EVMTxHash,
            block_number: int,
    ) -> int | None:
        """Retrieve L1 fee data for L2 transactions from available indexers.

        Returns L1 fee in wei if successful, None if chain unsupported or query fails.
        """
        if self.chain_id not in L2_CHAINIDS_WITH_L1_FEES or RPC_ONLY.get():
            return None

        try:
            return self._try_indexers(
                func=lambda indexer: indexer.get_l1_fee(
                    chain_id=self.chain_id,  # type: ignore[arg-type]  # mypy doesn't understand the check above
                    account=account,
                    tx_hash=tx_hash,
                    block_number=block_number,
                ),
            )
        except (RemoteError, NoAvailableIndexers) as e:
            log.error(f'Failed to get L1 fees for {account=} {tx_hash=} {block_number=} due to {e!s}')  # noqa: E501
            return None

    def get_block_timestamp(
            self,
            block_number: int,
            full_transactions: bool = True,
            call_order: Sequence[WeightedNode] | None = None,
            *,
            ignore_cache: bool = False,
    ) -> Timestamp:
        """Return block timestamp using cache first and falling back to block query.

        Set ignore_cache to verify a timestamp independently of indexer listings.
        full_transactions and call_order are only passed through to the block query. Nothing
        but the timestamp is read here, so False asks for a payload that is an order of
        magnitude smaller. It defaults to True to leave the shape of the existing callers'
        requests alone.

        May raise:
        - RemoteError if the block cannot be queried
        - DeserializationError or KeyError if the response carries no readable timestamp
        """
        if not ignore_cache and (
            cached_timestamp := self.block_to_timestamp_cache.get(block_number)
        ) is not None:
            return cached_timestamp

        block_data = self.get_block_by_number(
            num=block_number,
            call_order=call_order,
            full_transactions=full_transactions,
        )
        timestamp = Timestamp(read_integer(block_data, 'timestamp', 'web3'))
        self.block_to_timestamp_cache.add(key=block_number, value=timestamp)
        return timestamp

    # -- methods to be optionally implemented by child classes --

    def logquery_block_range(
            self,
            web3: Web3,  # pylint: disable=unused-argument
            contract_address: ChecksumEvmAddress,  # pylint: disable=unused-argument
    ) -> int:
        """
        May be optionally implemented by subclasses to set special rules on how to
        decide the block range for a specific logquery.
        """
        return WEB3_LOGQUERY_BLOCK_RANGE

    @protect_with_lock()
    def ensure_cache_data_is_updated(
            self,
            cache_type: CacheType,
            query_method: Callable,
            force_refresh: bool = False,
            chain_id: ChainID | None = None,
            cache_key_parts: Sequence[str] | None = None,
    ) -> RemoteDataQueryStatus:
        """
        It checks if the cache data is fresh enough and if not, it queries
        the remote sources of the data and stores it to the globaldb cache tables.
        Returns true if the cache was modified or false otherwise.

        If the query_method logic fails due to a RemoteError this function handles
        it and returns False. Other errors aren't handled in this function.

        - cache type: The cache type to check for freshness
        - query_method: The method that queries the remote source for the data
        - save_method: The method that saves the data to the cache tables
        - force_refresh: If True, the cache will be updated even if it is fresh, and limits will
          be ignored, refreshing all the cached data.
        - cache_key_parts: The parts to be used to check cache freshness along with cache_type
        """
        if cache_key_parts is None:
            cache_key_parts = []
        if (
            should_update_protocol_cache(self.database, cache_type, cache_key_parts) is False and
            force_refresh is False
        ):
            log.debug(f'Not refreshing cache {cache_type}. Queried recently')
            return RemoteDataQueryStatus.NO_UPDATE

        try:
            new_data = query_method(
                inquirer=self,
                cache_type=cache_type,
                msg_aggregator=self.database.msg_aggregator,
                reload_all=force_refresh,
            )
        except RemoteError as e:
            log.error(
                f'Failed to call {query_method} when updating cache {cache_type} due to {e}',
            )
            return RemoteDataQueryStatus.FAILED

        return (
            RemoteDataQueryStatus.NEW_DATA if new_data is not None
            else RemoteDataQueryStatus.NO_UPDATE
        )

    def is_safe_proxy_or_eoa(self, address: ChecksumEvmAddress) -> bool:
        """
        Check if an address is a SAFE contract or an EoA. We do this by checking the getThreshold,
        VERSION and getChainId methods. We assume that if a contract has the same methods as a
        safe then it is a safe. Also EoAs return (true, b'') for any method so this function
        will also return True.
        """
        if (tracked_value := self._known_accounts_cache.get(address)) is not None:
            # use a cache to avoid repeating the same query several times
            return tracked_value

        contract = EvmContract(address=address, abi=SAFE_BASIC_ABI)  # avoid creating the contract 3 times in the calls list  # noqa: E501
        calls = [
            (address, contract.encode(method_name=method_name, arguments=[]))
            for method_name in ('getThreshold', 'VERSION', 'getChainId')
        ]
        try:
            outputs = self.multicall_2(
                calls=calls,
                require_success=False,
            )
        except RemoteError as e:
            log.error(
                f'Failed to check SAFE properties for {address} in {self.chain_name} due to {e}. '
                'Skipping',
            )
            return False

        return all(result_tuple[0] for result_tuple in outputs)

    def is_contract(self, address: ChecksumEvmAddress) -> bool:
        """Check if an address is a smart contract on this chain.

        EIP-7702 delegated EOAs have bytecode but are not contracts, so they are excluded.
        """
        try:
            code = self.get_code(account=address)
        except RemoteError as e:
            log.error(
                f'Failed to get code for {address} on {self.chain_name} due to {e}. '
                'Assuming not a contract.',
            )
            return False

        return not (
            code == '0x' or
            (code.lower().startswith(EIP7702_DELEGATION_PREFIX) and len(code) == EIP7702_DELEGATION_CODE_LENGTH)  # noqa: E501
        )

    @overload
    def get_transactions(
            self,
            account: ChecksumEvmAddress | None,
            action: Literal['txlistinternal'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
    ) -> Iterator[list[EvmInternalTransaction]]:
        ...

    @overload
    def get_transactions(
            self,
            account: ChecksumEvmAddress | None,
            action: Literal['txlist'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
    ) -> Iterator[list[EvmTransaction]]:
        ...

    def get_transactions(
            self,
            account: ChecksumEvmAddress | None,
            action: Literal['txlist', 'txlistinternal'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
    ) -> Iterator[list[EvmTransaction]] | Iterator[list[EvmInternalTransaction]]:
        """Return transaction batches from indexers in configured order.

        For `action='txlist'`, this also stores each tx's block->timestamp mapping in
        `self.block_to_timestamp_cache` so later RPC timestamp lookups can be skipped.

        tx_timestamp is the timestamp of the parent transaction for hash-based internal
        transaction queries. Passed through to indexers so they can gate queries without
        an extra DB round-trip.
        """
        transactions_iterator, _ = self.get_transactions_with_source(
            account=account,
            period_or_hash=period_or_hash,
            action=action,
            tx_timestamp=tx_timestamp,
        )
        if action == 'txlist':
            for tx_batch in transactions_iterator:
                for tx in tx_batch:
                    self.block_to_timestamp_cache.add(key=tx.block_number, value=tx.timestamp)    # type: ignore[union-attr]

                yield tx_batch
        else:
            yield from transactions_iterator

    @overload
    def get_transactions_with_source(
            self,
            account: ChecksumEvmAddress | None,
            action: Literal['txlistinternal'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[Iterator[list[EvmInternalTransaction]], EvmIndexer]:
        ...

    @overload
    def get_transactions_with_source(
            self,
            account: ChecksumEvmAddress | None,
            action: Literal['txlist'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[Iterator[list[EvmTransaction]], EvmIndexer]:
        ...

    def get_transactions_with_source(
            self,
            account: ChecksumEvmAddress | None,
            action: Literal['txlist', 'txlistinternal'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[Iterator[list[EvmTransaction]] | Iterator[list[EvmInternalTransaction]], EvmIndexer]:  # noqa: E501
        """Like get_transactions(), but also returns the indexer used."""
        if action == 'txlistinternal':
            return self._try_indexers_iterable_with_source(
                func=lambda indexer: indexer.get_transactions(
                    chain_id=self.chain_id,
                    account=account,
                    period_or_hash=period_or_hash,
                    action='txlistinternal',
                    tx_timestamp=tx_timestamp,
                    parent_traces=parent_traces,
                ),
            )

        return self._try_indexers_iterable_with_source(
            func=lambda indexer: indexer.get_transactions(
                chain_id=self.chain_id,
                account=account,
                period_or_hash=period_or_hash,
                action='txlist',
                tx_timestamp=tx_timestamp,
            ),
        )

    def _is_own_transaction(self, tx_hash: str) -> bool:
        """Whether a tracked account made the transaction, as far as the DB already knows. The
        transactions of the account are queried before its token transfers."""
        try:
            deserialized_hash = deserialize_evm_tx_hash(tx_hash)
        except DeserializationError:
            return False

        with self.database.conn.read_ctx() as cursor:
            return DBEvmTx(self.database).is_own_transaction(
                cursor=cursor,
                tx_hash=deserialized_hash,
                chain_id=self.chain_id,
            )

    def get_token_transaction_hashes(
            self,
            account: ChecksumEvmAddress,
            from_block: int | None = None,
            to_block: int | None = None,
            action: TokenTransferAction = 'tokentx',
    ) -> Iterator[list[EVMTxHash]]:
        """Return just the hashes for callers that don't track range progress."""
        for batch in self.get_token_transaction_data(account, from_block, to_block, action):
            yield [tx_hash for tx_hash, _, _ in batch]

    def get_token_transaction_data(
            self,
            account: ChecksumEvmAddress,
            from_block: int | None = None,
            to_block: int | None = None,
            action: TokenTransferAction = 'tokentx',
    ) -> Iterator[list[tuple[EVMTxHash, Timestamp, int]]]:
        """Return batches of transaction hashes, timestamps and block numbers from the listing.

        ``action`` picks ERC20 (``tokentx``), ERC721 (``tokennfttx``) or ERC1155 (``token1155tx``)
        transfers. Transfers of spam NFTs are left out, so that the transactions airdropping them
        are never fetched.

        Cache block timestamps so fetching missing parents can reuse them.
        """
        is_spam_transfer = None
        if action == 'tokennfttx':
            is_spam_transfer = make_spam_nft_transfer_filter(self.chain_id)
        elif action == 'token1155tx':
            is_spam_transfer = make_spam_nft_transfer_filter(
                chain_id=self.chain_id,
                token_kind=TokenKind.ERC1155,
                is_own_transaction=self._is_own_transaction,
            )
        for tx_data_batch in self._try_indexers_iterable(func=lambda indexer: indexer.get_token_transaction_data(  # noqa: E501
                chain_id=self.chain_id,
                account=account,
                from_block=from_block,
                to_block=to_block,
                action=action,
                is_spam_transfer=is_spam_transfer,
        )):
            for _, timestamp, block_number in tx_data_batch:
                self.block_to_timestamp_cache.add(key=block_number, value=timestamp)

            yield tx_data_batch

    def has_activity(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress,
    ) -> HasChainActivity:
        return self._try_indexers(func=lambda indexer: indexer.has_activity(
            chain_id=chain_id,
            account=account,
        ))

    def get_contract_abi(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            address: ChecksumEvmAddress,
    ) -> str | None:
        return self._try_indexers(func=lambda indexer: indexer.get_contract_abi(
            chain_id=chain_id,
            address=address,
        ))

    def get_contract_creation_hash(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            address: ChecksumEvmAddress,
    ) -> EVMTxHash | None:
        return self._try_indexers(func=lambda indexer: indexer.get_contract_creation_hash(
            chain_id=chain_id,
            address=address,
        ))

    def _get_indexers_in_order(self) -> list[tuple[EvmIndexer, EtherscanLikeApi]]:
        """Return available indexers respecting user-defined order and optional subset."""
        configured_order = CachedSettings().get_evm_indexers_order_for_chain(chain_id=self.chain_id)  # noqa: E501
        if (
            self.chain_id in ETHERSCAN_PAID_TIER_ONLY_CHAINS and
            configured_order == tuple(DEFAULT_INDEXERS_ORDER.get(self.chain_id, DEFAULT_EVM_INDEXER_ORDER)) and  # noqa: E501
            EvmIndexer.ETHERSCAN in configured_order and
            self.etherscan.has_paid_api_key
        ):  # the default order only avoids etherscan because free keys are refused there
            configured_order = (EvmIndexer.ETHERSCAN, *(x for x in configured_order if x != EvmIndexer.ETHERSCAN))  # noqa: E501

        ordered: list[tuple[EvmIndexer, EtherscanLikeApi]] = [
            (indexer_name, indexer)
            for indexer_name in configured_order
            if (indexer := self.available_indexers.get(indexer_name)) is not None
        ]
        if len(degraded := DEGRADED_INDEXERS.get()) == 0:
            return ordered

        if len(healthy := [entry for entry in ordered if entry[0] not in degraded]) != 0:
            return healthy

        # Nothing healthy is left for this range. Falling back to a degraded indexer is no
        # worse than the behaviour before it was marked degraded, and beats reporting the
        # chain as having no indexers at all.
        return ordered

    def _try_indexers(self, func: Callable[[EtherscanLikeApi], T]) -> T:
        """Tries to call the given function on the indexers in order until one succeeds.
        May raise:
        - IndexerRangeNotCovered if every indexer that serves the chain cannot serve the range
        - RemoteError if all indexers fail
        - NoAvailableIndexers if there are no indexers available
        - RequestTooLargeError to allow callers to retry with smaller chunks
        """
        result, _ = self._try_indexers_with_name(func=func)
        return result

    def _try_indexers_with_name(self, func: Callable[[EtherscanLikeApi], T]) -> tuple[T, EvmIndexer]:  # noqa: E501
        """Like _try_indexers, but also returns the indexer used for the query."""
        result, indexer_name, _ = self._try_indexers_reporting_failures(func=func)
        return result, indexer_name

    def _try_indexers_reporting_failures(
            self,
            func: Callable[[EtherscanLikeApi], T],
    ) -> tuple[T, EvmIndexer, frozenset[EvmIndexer]]:
        """Like _try_indexers_with_name, but also reports which indexers failed on the way.

        Callers use the failures to avoid asking the same indexers for related data they have
        just shown they cannot serve.
        """
        if RPC_ONLY.get():
            raise NoAvailableIndexers('Only RPC nodes are enabled for this query')
        if len(ordered_indexers := self._get_indexers_in_order()) == 0:
            self._maybe_notify_no_indexers()
            raise NoAvailableIndexers(f'No indexers are available for {self.chain_name}')

        errors: list[tuple[str, Exception]] = []
        failed: set[EvmIndexer] = set()
        blockscout_incomplete_response = False
        revert_error: ContractReverted | None = None
        for indexer_name, indexer in ordered_indexers:
            if indexer_name not in self.available_indexers:
                continue  # was removed while looping

            try:
                result = func(indexer)
            except ChainNotSupported as e:
                # a chain etherscan does not serve at all can't be fixed with another api key
                if (
                    indexer_name == EvmIndexer.ETHERSCAN and
                    not isinstance(e, ChainNotSupportedForAnyKey)
                ):
                    self._etherscan_refused_chain = True
                if self.available_indexers.pop(indexer_name, None) is not None:
                    log.warning(  # removed the indexer
                        f'Indexer {indexer.name} doesnt support {self.chain_name} with the given '
                        f'API key. {e!s} Removing it from the available indexers for this chain.',
                    )
                    errors.append((indexer.name, e))
                    failed.add(indexer_name)
            except RequestTooLargeError:
                raise  # Let RequestTooLargeError bubble up for retry logic in callers
            except ContractReverted as e:
                # one indexer's revert is not trusted, since another may still answer. If none
                # does, the revert goes to _query, which weighs the indexers as one endpoint
                log.warning(
                    'Indexer reported a revert. Trying next indexer.',
                    indexer=indexer.name,
                    error=str(e),
                )
                revert_error = e
                failed.add(indexer_name)
            except (RemoteError, DeserializationError) as e:
                log.warning(f'Failed to query {indexer.name} due to {e!s}. Trying next indexer.')
                if isinstance(e, BlockscoutIncompleteResponse):
                    blockscout_incomplete_response = True
                errors.append((indexer.name, e))
                failed.add(indexer_name)
            else:
                return result, indexer_name, frozenset(failed)

        if revert_error is not None:
            raise revert_error

        range_not_covered = any(isinstance(e, IndexerRangeNotCovered) for _, e in errors)
        if len(self._get_indexers_in_order()) == 0 or (
                self._etherscan_refused_chain and not range_not_covered
        ):
            self._maybe_notify_no_indexers(blockscout_incomplete_response=blockscout_incomplete_response)

        message = (
            'Failed to query any indexer. '
            f"Errors: {', '.join(f'{name}: {e!s}' for name, e in errors)}"
        )
        # An indexer that refuses the chain could not have served the range either, so the
        # range is out of reach of the configured indexers rather than failed. Retrying it
        # cannot help, only an indexer that covers it, such as a paid etherscan key.
        if range_not_covered and all(
                isinstance(e, (IndexerRangeNotCovered, ChainNotSupported)) for _, e in errors
        ):
            raise IndexerRangeNotCovered(message)

        cause = alternatives_cause({cause_of(e, FailureCause.BAD_DATA) for _, e in errors})
        # If any indexer failed with an error that may heal by itself (rate limit, timeout,
        # 5xx) let callers know that trying again later can help.
        if any(isinstance(e, RecoverableRemoteError) for _, e in errors):
            raise RecoverableRemoteError(message, cause=cause)

        raise RemoteError(message, cause=cause)

    def _maybe_notify_no_indexers(self, blockscout_incomplete_response: bool = False) -> None:
        """Tell the user once per reason that no indexer can serve this chain.

        If etherscan refused the chain for the configured key, explain which API key can restore
        transaction queries, unless Blockscout returned incomplete data for this query.
        """
        data: dict[str, str] = {'chain': self.blockchain.value}
        if blockscout_incomplete_response:
            data['reason'] = 'blockscout_incomplete_response'
        elif self._etherscan_refused_chain:
            data['reason'] = (  # offer a blockscout key only if it is used and still missing
                'blockscout_or_paid_etherscan_key_required'
                if EvmIndexer.BLOCKSCOUT in self.available_indexers and
                EvmIndexer.BLOCKSCOUT in CachedSettings().get_evm_indexers_order_for_chain(chain_id=self.chain_id) and  # noqa: E501
                self.blockscout.needs_api_key_for_chain(chain_id=self.chain_id)
                else 'etherscan_paid_key_required'
            )
        if (reason := data.get('reason')) in self._notified_indexer_reasons:
            return

        self._notified_indexer_reasons.add(reason)
        self.database.msg_aggregator.add_message(
            message_type=WSMessageType.NO_AVAILABLE_INDEXERS,
            data=data,
        )

    def _try_indexers_iterable(
            self,
            func: Callable[[EtherscanLikeApi], Iterator[T]],
    ) -> Iterator[T]:
        """Wrapper for _try_indexers that returns an iterator instead of a single value."""
        generator, _ = self._try_indexers_iterable_with_source(func=func)
        yield from generator

    def _try_indexers_iterable_with_source(
            self,
            func: Callable[[EtherscanLikeApi], Iterator[T]],
    ) -> tuple[Iterator[T], EvmIndexer]:
        """Like _try_indexers_iterable, but also returns the indexer used."""
        def _query_indexer_iterator(indexer: EtherscanLikeApi) -> Iterator[T]:
            """Consume the first item in the iterator returned by `func` so if it fails the
            exception is raised immediately, and _try_indexers goes to the next indexer.
            """
            generator = func(indexer)
            # Force execution for first item so we go to the next indexer if this one fails.
            first_batch = next(generator)
            return itertools.chain([first_batch], generator)

        return self._try_indexers_with_name(func=_query_indexer_iterator)


class EvmNodeInquirerWithProxies(EvmNodeInquirer):
    def __init__(
            self,
            task_supervisor: TaskSupervisor,
            database: DBHandler,
            etherscan: Etherscan,
            blockscout: Blockscout,
            routescan: Routescan,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            contracts: EvmContracts,
            contract_scan: EvmContract,
            contract_multicall: EvmContract,
            dsproxy_registry: EvmContract,
            native_token: CryptoAsset,
            rpc_timeout: int = DEFAULT_RPC_TIMEOUT,
    ) -> None:
        super().__init__(
            task_supervisor=task_supervisor,
            database=database,
            etherscan=etherscan,
            blockscout=blockscout,
            routescan=routescan,
            blockchain=blockchain,
            contracts=contracts,
            contract_scan=contract_scan,
            contract_multicall=contract_multicall,
            rpc_timeout=rpc_timeout,
            native_token=native_token,
        )
        self.proxies_inquirer = EvmProxiesInquirer(
            node_inquirer=self,
            dsproxy_registry=dsproxy_registry,
        )


class DSProxyInquirerWithCacheData(EvmNodeInquirerWithProxies):
    """This is the inquirer that needs to be used by chains with modules (protocols)
    that store data in the cache tables of the globaldb. For example velodrome in
    optimism and curve in ethereum store data in cache tables."""

    def __init__(
            self,
            task_supervisor: TaskSupervisor,
            database: DBHandler,
            etherscan: Etherscan,
            blockscout: Blockscout,
            routescan: Routescan,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            contracts: EvmContracts,
            contract_scan: EvmContract,
            contract_multicall: EvmContract,
            dsproxy_registry: EvmContract,
            native_token: CryptoAsset,
            rpc_timeout: int = DEFAULT_RPC_TIMEOUT,
    ) -> None:
        super().__init__(
            task_supervisor=task_supervisor,
            database=database,
            etherscan=etherscan,
            blockscout=blockscout,
            routescan=routescan,
            blockchain=blockchain,
            contracts=contracts,
            contract_scan=contract_scan,
            contract_multicall=contract_multicall,
            rpc_timeout=rpc_timeout,
            native_token=native_token,
            dsproxy_registry=dsproxy_registry,
        )
