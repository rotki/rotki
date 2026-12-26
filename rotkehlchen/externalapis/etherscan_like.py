import abc
import json
import logging
import operator
from abc import ABC
from contextlib import suppress
from enum import Enum, auto
from http import HTTPStatus
from json.decoder import JSONDecodeError
from typing import TYPE_CHECKING, Any, Final, Literal, overload

import requests
from requests import Response

from rotkehlchen.api.websockets.typedefs import UserMessageRecord
from rotkehlchen.chain.evm.constants import GENESIS_HASH, ZERO_ADDRESS
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.db.constants import TX_DECODED
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    DataIntegrityError,
    RecoverableRemoteError,
    RemoteError,
    RequestTooLargeError,
    remote_error_for_status,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.utils import get_earliest_ts
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_evm_transaction,
    deserialize_int_from_hex,
    deserialize_int_from_str,
    deserialize_timestamp,
)
from rotkehlchen.types import (
    SUPPORTED_CHAIN_IDS,
    ApiKey,
    ChainID,
    ChecksumEvmAddress,
    EvmInternalTransaction,
    EvmTransaction,
    EVMTxHash,
    Timestamp,
    deserialize_evm_tx_hash,
)
from rotkehlchen.user_messages import BadData
from rotkehlchen.utils.misc import convert_to_int, hexstr_to_int, set_user_agent, ts_now
from rotkehlchen.utils.network import create_session, redact_params, redact_secret
from rotkehlchen.utils.serialization import jsonloads_dict

# Indexer actions listing an account's token transfers: ERC20, ERC721 and ERC1155 respectively
TokenTransferAction = Literal['tokentx', 'tokennfttx', 'token1155tx']

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from web3.types import BlockIdentifier

    from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2ChainIdsWithL1FeesType
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.indexer_stats import IndexerStats
    from rotkehlchen.user_messages import MessagesAggregator
    from rotkehlchen.utils.rate_limiter import TokenBucket

TRANSACTIONS_BATCH_NUM: Final = 10
# After a query used up its retries on a transient overload response, fail later overloaded
# responses fast for this long instead of backing off on each query.
OVERLOADED_FAIL_FAST_SECONDS: Final = 60

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _hashes_tuple_to_list(hashes: set[tuple[EVMTxHash, Timestamp]]) -> list[EVMTxHash]:
    """Turns the set of hashes/timestamp to a timestamp ascending ordered list

    This function needs to exist since Set has no guaranteed order of iteration.
    """
    return [x[0] for x in sorted(hashes, key=operator.itemgetter(1))]


class HasChainActivity(Enum):
    """
    Classify the type of transaction first found in blockscout/etherscan.
    TRANSACTIONS means that the endpoint for transactions/internal transactions
    had entries, TOKENS means that the ERC20 or ERC721 endpoint had entries, BALANCE means
    that the address has a non-zero native asset balance and NONE means that no
    activity was found."""
    TRANSACTIONS = auto()
    TOKENS = auto()
    BALANCE = auto()
    NONE = auto()


class EtherscanLikeApi(ABC):
    """Base class for any APIs similar to etherscan."""

    # Whether the indexer honors a block tag for eth_call. Etherscan silently ignores
    # unrecognized tags and executes at the latest block, while routescan rejects the
    # parameter, so only enable after verifying the indexer returns historical state.
    supports_historical_eth_call: bool = False

    def __init__(
            self,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
            name: Literal['Etherscan', 'Blockscout', 'Routescan'],
            pagination_limit: int,
            default_api_key: ApiKey,
            rate_limiter: TokenBucket,
            indexer_stats: IndexerStats | None = None,
    ) -> None:
        self.db = database
        self.msg_aggregator = msg_aggregator
        self.session = create_session()
        set_user_agent(self.session)
        self.default_api_key = default_api_key
        self.pagination_limit = pagination_limit
        self.name = name
        self.indexer_stats = indexer_stats
        # Shared across all greenlets that share this instance — required to
        # gate parallel cross-chain calls into upstreams (e.g. etherscan-v2)
        # that enforce a single rate-limit bucket across chains.
        self._rate_limiter = rate_limiter
        # Remember the default rate so on_api_key_changed() can roll back to it.
        self._default_rps = rate_limiter.rps
        self._default_capacity = int(rate_limiter.capacity)
        self._default_minimum_rps = rate_limiter.minimum_rps
        # Until when overloaded responses fail without retrying. See OVERLOADED_FAIL_FAST_SECONDS
        self.overloaded_until = Timestamp(0)

    def _record_request(self, chain_id: ChainID, endpoint: str) -> None:
        if self.indexer_stats is not None:
            self.indexer_stats.record(self.name.lower(), chain_id, endpoint)

    def on_api_key_changed(self) -> None:
        """Reset the rate limiter to free-tier defaults so a new key starts fresh.

        Etherscan-like upstreams publish no tier endpoint or rate-limit headers,
        so the bucket relies on the 429-driven shrink in _query() to converge
        back down if the new key turns out to be on a more restrictive tier.
        """
        self._rate_limiter.reset(
            rps=self._default_rps,
            capacity=self._default_capacity,
            minimum_rps=self._default_minimum_rps,
        )

    @staticmethod
    @abc.abstractmethod
    def _get_url(chain_id: SUPPORTED_CHAIN_IDS) -> str:
        """Get the API URL for the given chain. Override in subclasses for different endpoints.
        May raise UnsupportedChain if the service does not support the given chain.
        """

    @abc.abstractmethod
    def _get_api_key_for_chain(self, chain_id: ChainID) -> ApiKey | None:
        """Get the API key for the given chain, or None if it is not present.
        Overridden in subclasses depending on whether the service uses a single key or different
        keys for each chain.
        """

    @staticmethod
    @abc.abstractmethod
    def _build_query_params(
            module: str,
            action: str,
            api_key: ApiKey,
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> dict[str, str]:
        """Build parameters for API requests. Override in subclasses for different formats."""

    def get_validated_blocks(
            self,
            address: ChecksumEvmAddress,  # pylint: disable=unused-argument
            period: TimestampOrBlockRange,  # pylint: disable=unused-argument
    ) -> list[dict[str, Any]]:
        """Query blocks validated by an address if supported by the indexer."""
        raise NotImplementedError(f'{self.name} does not support validated blocks queries')

    @abc.abstractmethod
    def get_l1_fee(
            self,
            chain_id: L2ChainIdsWithL1FeesType,
            account: ChecksumEvmAddress,
            tx_hash: EVMTxHash,
            block_number: int,
    ) -> int:
        """Attempt to get the L1 fee for the given transaction.
        Returns the L1 fee or raises RemoteError if the fee cannot be retrieved.
        """

    def _handle_rate_limit(
            self,
            response: Response,
            current_backoff: int,
            backoff_limit: int,
            chain_id: ChainID,
    ) -> int:
        """Handles rate limiting errors from etherscan-like services. May be overridden in
        subclasses to handle anything special from a given service. Returns the new backoff time.
        May raise RemoteError if the rate limit is exceeded even after backing off.
        """
        if current_backoff >= backoff_limit:
            raise RecoverableRemoteError(
                f'Getting {self.name} too many requests error '
                f'even after we incrementally backed off while querying {chain_id}',
                cause=FailureCause.RATE_LIMITED,
            )

        log.debug(
            f'Got too many requests error from {chain_id} {self.name}. Will '
            f'backoff for {current_backoff} seconds.',
        )
        cancellable_sleep(current_backoff)
        return current_backoff * 2

    def _additional_json_response_handling(
            self,
            action: str,
            chain_id: ChainID,
            response: Response,
            json_ret: dict[str, Any],
            result: str,
            current_backoff: int,
    ) -> int | bool | list | None:
        """Overridden in subclasses to handle any additional checks that need to be done on json
        responses.

        Possible return values and how they are handled:
        - False: No special handling needed. The result is valid and can be returned.
        - int: Rate limited response. Will retry.
        - list or None: This value will be returned directly.

        May raise RemoteError or ChainNotSupported if the result indicates an error.
        """
        return False  # no-op by default

    def _get_account_pagination_options(
            self,
            action: str,
            options: dict[str, Any],
    ) -> dict[str, str] | None:
        """Return optional account endpoint pagination params for an indexer."""
        return None

    def _handle_missing_result(self, chain_id: ChainID, json_ret: dict[str, Any]) -> bool:
        """Hook for subclasses to map a response carrying no result to a specific error.

        Called just before the generic "missing a result" RemoteError is raised, so an
        indexer that answers an oversized query with a distinguishable message can turn it
        into something callers are able to act on instead of a malformed-response error.

        Returns True when the response is transient and the query should be retried.
        May raise RemoteError or any of its subclasses.
        """
        return False  # no-op by default, the generic error is raised right after

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: Literal[
                'balancemulti',
                'txlist',
                'txlistinternal',
                'tokentx',
                'tokennfttx',
                'token1155tx',
                'getLogs',
                'getminedblocks',
                'txsBeaconWithdrawal',
            ],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> list[dict[str, Any]]:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: Literal[
                'eth_getTransactionReceipt',
                'eth_getTransactionByHash',
            ],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> dict[str, Any] | None:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: Literal[
                'getcontractcreation',
            ],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> list[dict[str, Any]] | None:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: Literal[
                'getabi',
            ],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> str | None:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: Literal[
                'eth_getBlockByNumber',
                'getapilimit',
                'getblockreward',
            ],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: Literal[
                'balance',
                'tokenbalance',
                'eth_blockNumber',
                'eth_getCode',
                'eth_getStorageAt',
                'eth_call',
                'getblocknobytime',
            ],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> str:
        ...

    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: str,
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> list[dict[str, Any]] | str | int | dict[str, Any] | None:
        """Queries etherscan-like service

        None is a valid result for this function when the requested information doesn't exist.
        Happens when asking for the code of a contract, transaction by hash, receipt...

        May raise:
        - RemoteError if there are any problems with reaching the service or if
        an unexpected response is returned. Also in the case of exhausting the backoff time.
        """
        result = None
        if (api_key := self._get_api_key_for_chain(chain_id)) is None:
            api_key = self.default_api_key
            log.debug(f'Using default {self.name} key')

        params = self._build_query_params(
            module=module,
            action=action,
            api_key=api_key,
            chain_id=chain_id,
        )
        if options:
            params.update(options)

        backoff = 1
        cached_settings = CachedSettings()
        timeout = timeout or cached_settings.get_timeout_tuple()
        backoff_limit = cached_settings.get_query_retry_limit()
        api_url = self._get_url(chain_id=chain_id)
        response = None
        while backoff < backoff_limit:
            self._rate_limiter.acquire()
            log.debug(
                'Querying indexer',
                indexer=self.name,
                chain=chain_id,
                url=api_url,
                params=redact_params(params, 'apikey'),
            )
            self._record_request(chain_id, f'{module}.{action}')
            try:
                response = self.session.get(url=api_url, params=params, timeout=timeout)
            except requests.exceptions.RequestException as e:
                raise RecoverableRemoteError(
                    f'{self.name} API request failed due to {redact_secret(str(e), api_key)}',
                    cause=FailureCause.NETWORK,
                ) from e

            request_url = redact_secret(response.url, api_key)

            if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                self._rate_limiter.shrink_after_429()
                backoff = self._handle_rate_limit(
                    response=response,
                    current_backoff=backoff,
                    backoff_limit=backoff_limit,
                    chain_id=chain_id,
                )
                continue
            elif response.status_code == HTTPStatus.REQUEST_URI_TOO_LONG:
                raise RequestTooLargeError(f'Failed to query {chain_id} due to: request URI too long')  # noqa: E501
            elif response.status_code != 200:
                raise remote_error_for_status(
                    response.status_code,
                    f'{self.name} API request {request_url} failed '
                    f'with HTTP status code {response.status_code} and text '
                    f'{response.text}',
                )

            try:
                json_ret = jsonloads_dict(response.text)
            except JSONDecodeError as e:
                raise RemoteError(
                    f'{self.name} API request {request_url} returned invalid '
                    f'JSON response: {response.text}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            try:
                if (
                        (result := json_ret.get('result')) is None and
                        self._handle_missing_result(chain_id=chain_id, json_ret=json_ret)
                ):
                    if (
                            (still_overloaded := ts_now() < self.overloaded_until) or
                            backoff * 2 >= backoff_limit
                    ):
                        self.overloaded_until = Timestamp(ts_now() + OVERLOADED_FAIL_FAST_SECONDS)
                        if still_overloaded:
                            # A previous query already used up its retries on this. Fail fast
                            # so an outage does not add a backoff to every query.
                            raise RecoverableRemoteError(
                                f'{self.name} is still overloaded while querying {chain_id}. '
                                f'Not retrying. Response was: {response.text}',
                                cause=FailureCause.NETWORK,
                            )

                        break  # no retry would follow, so do not sleep before failing

                    log.debug(
                        'Got a transient missing-result response from %s while querying %s. '
                        'Will backoff for %s seconds.',
                        self.name,
                        chain_id,
                        backoff,
                    )
                    cancellable_sleep(backoff)
                    backoff *= 2
                    continue

                self.overloaded_until = Timestamp(0)  # any other response means it serves again
                if result is None:
                    if action in {'eth_getTransactionByHash', 'eth_getTransactionReceipt', 'getcontractcreation'}:  # noqa: E501
                        return None

                    raise RemoteError(
                        f'Unexpected format of {self.name} response for request {request_url}. '
                        f'Missing a result in response. Response was: {response.text}',
                        cause=FailureCause.BAD_DATA,
                    )

                handling_response = self._additional_json_response_handling(
                    action=action,
                    chain_id=chain_id,
                    response=response,
                    json_ret=json_ret,
                    result=result,
                    current_backoff=backoff,
                )
                if handling_response is not False:
                    if isinstance(handling_response, int):  # rate limited response
                        backoff = handling_response
                        continue

                    return handling_response

            except KeyError as e:
                raise RemoteError(
                    f'Unexpected format of {chain_id} {self.name} response for request {request_url}. '  # noqa: E501
                    f'Missing key entry for {e!s}. Response was: {response.text}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            # success, break out of the loop and return result
            return result

        # will only run if we get out of the loop due to backoff limit
        assert response is not None, 'This loop always runs at least once and response is not None'
        msg = (
            f'{chain_id.name.capitalize()} {self.name} API request to '
            f'{redact_secret(response.url, api_key)} failed due to backing off longer than '
            f'the max backoff of {backoff_limit} seconds.'
        )
        log.error(msg)
        raise RecoverableRemoteError(msg, cause=FailureCause.RATE_LIMITED)

    @overload
    def _query_rpc_method(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            method: Literal[
                'eth_getBlockByNumber',
                'eth_getTransactionReceipt',
                'eth_getTransactionByHash',
            ],
            options: dict[str, Any],
    ) -> dict[str, Any]:
        ...

    @overload
    def _query_rpc_method(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            method: Literal[
                'eth_blockNumber',
                'eth_getCode',
                'eth_getStorageAt',
                'eth_call',
            ],
            options: dict[str, Any] | None = None,
    ) -> str:
        ...

    def _query_rpc_method(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            method: str,
            options: dict[str, Any] | None = None,
    ) -> str | dict[str, Any]:
        """Queries the indexer for the given RPC method.
        May be overridden in subclasses to use a different API endpoint if a given service
        doesn't use the etherscan 'proxy' module.
        """
        return self._query(  # type: ignore[call-overload]  # method will be valid due to the overloads here.
            chain_id=chain_id,
            module='proxy',
            action=method,
            options=options,
        )

    def _process_timestamp_or_blockrange(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            period: TimestampOrBlockRange,
            options: dict[str, Any],
    ) -> dict[str, Any]:
        """Process TimestampOrBlockRange and populate call options"""
        if period.range_type == 'blocks':
            from_block = period.from_value
            to_block = period.to_value
        else:  # timestamps
            from_block = self.get_blocknumber_by_time(
                chain_id=chain_id,
                ts=period.from_value,  # type: ignore
                closest='before',
            )
            to_block = self.get_blocknumber_by_time(
                chain_id=chain_id,
                ts=period.to_value,  # type: ignore
                closest='before',
            )

        options['startblock'] = str(from_block)
        options['endblock'] = str(to_block)
        return options

    def _maybe_paginate(
            self,
            result: list[dict[str, Any]],
            options: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Check if the results have hit the pagination limit.
        If yes adjust the options accordingly. Otherwise signal we are done"""
        expected_page_size = self.pagination_limit
        if (offset := options.get('offset')) is not None:
            with suppress(TypeError, ValueError):
                expected_page_size = int(offset)

        if len(result) != expected_page_size:
            # a short page is the last page. An oversized one means the server ignored
            # the expected page size (e.g. blockscout's getminedblocks disregards both
            # the block range and the configured limit) so there is nothing to advance
            return None

        # txhash-scoped internal txs and getminedblocks lack block range filtering,
        # so they can only be paginated by incrementing the page number
        if ('txhash' in options or 'blocktype' in options) and (page := options.get('page')) is not None:  # noqa: E501
            with suppress(TypeError, ValueError):
                options['page'] = str(int(page) + 1)
                return options
            return None

        # else we hit the limit. Query once more with startblock being the last
        # block we got. There may be duplicate entries if there are more than one
        # entries for that last block but they should be filtered
        # out when we input all of these in the DB
        last_block = result[-1]['blockNumber']
        options['startblock'] = last_block
        return options

    @overload
    def get_transactions(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress | None,
            action: Literal['txlistinternal'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> Iterator[list[EvmInternalTransaction]]:
        ...

    @overload
    def get_transactions(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress | None,
            action: Literal['txlist'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> Iterator[list[EvmTransaction]]:
        ...

    def get_transactions(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress | None,
            action: Literal['txlist', 'txlistinternal'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> Iterator[list[EvmTransaction]] | Iterator[list[EvmInternalTransaction]]:
        """Gets a list of transactions (either normal or internal) for an account.

        Can specify a given timestamp or block period.

        For internal transactions can also query by parent transaction hash instead
        Also the account is optional in case of internal transactions.

        May raise:
        - RemoteError due to self._query(). Also if the returned result
        is not in the expected format
        """
        options = {'sort': 'asc'}
        parent_tx_hash = None
        if account:
            options['address'] = str(account)
        if period_or_hash is not None:
            if isinstance(period_or_hash, TimestampOrBlockRange):
                options = self._process_timestamp_or_blockrange(
                    chain_id=chain_id,
                    period=period_or_hash,
                    options=options,
                )
            else:  # has to be parent transaction hash and internal transaction
                options['txhash'] = period_or_hash.hex()
                parent_tx_hash = period_or_hash
        if (pagination_options := self._get_account_pagination_options(
            action=action,
            options=options,
        )) is not None:
            options.update(pagination_options)

        transactions: list[EvmTransaction] | list[EvmInternalTransaction] = []
        is_internal = action == 'txlistinternal'
        if parent_traces is not None:
            # The next indexer may be retried after a previous one failed before yielding.
            parent_traces.clear()
            if not is_internal or parent_tx_hash is None or account is not None:
                parent_traces = None

        while True:
            if len(result := self._query(
                chain_id=chain_id,
                module='account',
                action=action,
                options=options,
            )) == 0:
                log.debug(
                    f'Length of account {action} result on {chain_id.name} '
                    f'from {self.name} is 0. Breaking out of the query',
                )
                break

            if parent_traces is not None:
                if any(
                    not isinstance(entry, dict) or 'timeStamp' not in entry or any(
                        key in entry and str(entry[key]).lower() != str(parent_tx_hash).lower()
                        for key in ('hash', 'transactionHash')
                    ) for entry in result
                ):
                    raise DataIntegrityError(
                        f'Invalid internal transaction data from {self.name} for '
                        f'{parent_tx_hash!s} on {chain_id.to_name()}',
                    )
                # Trace IDs must be unique across the full response, including zero-value
                # calls and malformed entries that the normal transfer path filters out.
                parent_traces.extend(result)
            last_ts = deserialize_timestamp(result[0]['timeStamp'])
            for entry in result:
                try:  # Handle normal transactions. Internal dict does not contain a hash sometimes
                    if is_internal or entry['hash'].startswith('GENESIS') is False:
                        if is_internal and entry.get('callType') == 'delegatecall':
                            log.debug(f'Skipping delegatecall internal tx {entry.get("hash")} on {chain_id.to_name()}')  # noqa: E501
                            continue
                        tx, _ = deserialize_evm_transaction(  # type: ignore
                            data=entry,
                            internal=is_internal,
                            chain_id=chain_id,
                            evm_inquirer=None,
                            parent_tx_hash=parent_tx_hash,
                            indexer=self,
                        )
                    else:  # Handling genesis transactions
                        assert self.db is not None, 'self.db should exists at this point'
                        dbtx = DBEvmTx(self.db)
                        tx = dbtx.get_or_create_genesis_transaction(
                            account=account,  # type: ignore[arg-type]  # always exists here
                            chain_id=chain_id,
                        )
                        trace_id = dbtx.get_max_genesis_trace_id(chain_id)
                        entry['from'] = ZERO_ADDRESS
                        entry['hash'] = GENESIS_HASH
                        entry['traceId'] = trace_id
                        internal_tx, _ = deserialize_evm_transaction(
                            data=entry,
                            internal=True,
                            chain_id=chain_id,
                            evm_inquirer=None,
                        )
                        with self.db.user_write() as cursor:
                            dbtx.add_evm_internal_transactions(
                                write_cursor=cursor,
                                transactions=[internal_tx],
                                relevant_address=None,  # can't know the address here
                            )

                        dbevents = DBHistoryEvents(self.db)
                        with self.db.user_write() as write_cursor:
                            # Delete decoded genesis events so they can be later redecoded.
                            dbevents.delete_events_by_tx_ref(
                                write_cursor=write_cursor,
                                tx_refs=[GENESIS_HASH],
                                location=location_from_chain_id(chain_id),
                            )
                            write_cursor.execute(
                                'DELETE from evm_tx_mappings WHERE tx_id=(SELECT identifier FROM '
                                'evm_transactions WHERE tx_hash=? AND chain_id=?) AND value=?',
                                (GENESIS_HASH, chain_id.serialize_for_db(), TX_DECODED),
                            )
                except DeserializationError as e:
                    if parent_traces is not None:
                        raise DataIntegrityError(
                            f'Incomplete internal transaction data from {self.name} for '
                            f'{parent_tx_hash!s} on {chain_id.to_name()}. {e!s}',
                        ) from e

                    tx_hash = (
                        parent_tx_hash if parent_tx_hash is not None
                        else entry.get('hash') or entry.get('transactionHash')
                    )
                    self.msg_aggregator.add_warning(
                        f'{e!s}. Skipping transaction {tx_hash} on {chain_id.to_name()} for {account}',  # noqa: E501
                        classification=BadData(record=UserMessageRecord.TRANSACTION, error=str(e)),
                        subject=location_from_chain_id(chain_id),
                    )
                    continue

                timestamp = deserialize_timestamp(entry['timeStamp'])
                if timestamp > last_ts and len(transactions) >= TRANSACTIONS_BATCH_NUM:
                    yield transactions
                    last_ts = timestamp
                    transactions = []
                transactions.append(tx)

            if (new_options := self._maybe_paginate(result=result, options=options)) is None:
                break  # no need to paginate further
            options = new_options

        yield transactions

    def get_token_transaction_hashes(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress,
            from_block: int | None = None,
            to_block: int | None = None,
            action: TokenTransferAction = 'tokentx',
    ) -> Iterator[list[EVMTxHash]]:
        for tx_data_batch in self.get_token_transaction_data(
            chain_id=chain_id,
            account=account,
            from_block=from_block,
            to_block=to_block,
            action=action,
        ):
            yield [tx_hash for tx_hash, _, _ in tx_data_batch]

    def get_token_transaction_data(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress,
            from_block: int | None = None,
            to_block: int | None = None,
            action: TokenTransferAction = 'tokentx',
            is_spam_transfer: Callable[[dict[str, Any]], bool] | None = None,
    ) -> Iterator[list[tuple[EVMTxHash, Timestamp, int]]]:
        """Return token tx data batches as ``(tx_hash, timestamp, block_number)``.

        ``action`` picks the transfers: ``tokentx`` for ERC20, ``tokennfttx`` for ERC721 and
        ``token1155tx`` for ERC1155.
        Transfers for which ``is_spam_transfer`` returns True are left out. A transaction that
        also has other transfers is still returned.

        A set is used to deduplicate results across paginated responses, so we sort each yielded
        batch by tuple index ``1`` (timestamp) to keep chronological ordering.
        """
        options = {'address': str(account), 'sort': 'asc'}
        if (pagination_options := self._get_account_pagination_options(
            action=action,
            options=options,
        )) is not None:
            options.update(pagination_options)
        if from_block is not None:
            options['startblock'] = str(from_block)
        if to_block is not None:
            options['endblock'] = str(to_block)

        tx_data: set[tuple[EVMTxHash, Timestamp, int]] = set()
        skipped_spam = 0
        while True:
            result = self._query(
                chain_id=chain_id,
                module='account',
                action=action,
                options=options,
            )
            last_ts = deserialize_timestamp(result[0]['timeStamp']) if (result and len(result) != 0) else None  # noqa: E501
            for entry in result:
                if is_spam_transfer is not None and is_spam_transfer(entry):
                    skipped_spam += 1
                    continue

                try:
                    timestamp = deserialize_timestamp(entry['timeStamp'])
                except DeserializationError as e:
                    log.error(
                        f"Failed to read transaction timestamp {entry['hash']} from {chain_id} "
                        f'{self.name} for {account} in the range {from_block} to {to_block}. {e!s}',  # noqa: E501
                    )
                    continue

                if timestamp > last_ts and len(tx_data) >= TRANSACTIONS_BATCH_NUM:  # type: ignore
                    # Keep deterministic chronological order after set deduplication.
                    # item 1 is timestamp in (tx_hash, timestamp, block_number).
                    yield sorted(tx_data, key=operator.itemgetter(1))
                    tx_data = set()
                    last_ts = timestamp
                try:
                    tx_data.add((
                        deserialize_evm_tx_hash(entry['hash']),
                        timestamp,
                        convert_to_int(entry['blockNumber']),
                    ))
                except DeserializationError as e:
                    log.error(
                        f"Failed to read transaction hash or block number for {entry['hash']} "
                        f'from {chain_id} {self.name} for {account} in the range '
                        f'{from_block} to {to_block}. {e!s}',
                    )
                    continue

            if (new_options := self._maybe_paginate(result=result, options=options)) is None:
                break  # no need to paginate further
            options = new_options

        if skipped_spam != 0:
            log.debug('Skipped %s spam %s transfers of %s in %s', skipped_spam, action, account, chain_id)  # noqa: E501

        # Keep deterministic chronological order after set deduplication.
        # item 1 is timestamp in (tx_hash, timestamp, block_number).
        yield sorted(tx_data, key=operator.itemgetter(1))

    def get_blocknumber_by_time(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            ts: Timestamp,
            closest: Literal['before', 'after'] = 'before',
    ) -> int:
        """Performs the etherscan like api call to get the blocknumber by a specific timestamp

        May raise:
        - RemoteError if there are any problems with reaching the service or if
        an unexpected response is returned
        """
        # set per-chain earliest timestamps that can be turned to blocks. Never returns block 0
        if ts < get_earliest_ts(chain_id):
            return 0  # etherscan does not handle timestamps close to genesis well

        options = {'timestamp': ts, 'closest': closest}
        result = self._query(
            chain_id=chain_id,
            module='block',
            action='getblocknobytime',
            options=options,
        )
        try:
            number = deserialize_int_from_str(result, f'{self.name} getblocknobytime')
        except DeserializationError as e:
            raise RemoteError(
                f'Could not read blocknumber from {self.name} for {chain_id}  '
                f'getblocknobytime result {result}',
                cause=FailureCause.BAD_DATA,
            ) from e

        return number

    def has_activity(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress,
    ) -> HasChainActivity:
        """Queries native asset balance, transactions, internal_txs and token transfers for an
        address with limit=1 just to quickly determine if the account has had any activity in the
        chain. We make a distinction between transactions and token transfers since tokens
        are often spammed. NFTs are checked last so that an address with a balance is not judged
        by them. If there was no activity at all we return the enum value NONE.
        """
        options = {'address': str(account), 'page': 1, 'offset': 1}
        result = self._query(chain_id=chain_id, module='account', action='txlist', options=options)
        if len(result) != 0:
            return HasChainActivity.TRANSACTIONS
        result = self._query(chain_id=chain_id, module='account', action='txlistinternal', options=options)  # noqa: E501
        if len(result) != 0:
            return HasChainActivity.TRANSACTIONS
        result = self._query(chain_id=chain_id, module='account', action='tokentx', options=options)  # noqa: E501
        if len(result) != 0:
            return HasChainActivity.TOKENS
        if chain_id in {ChainID.ETHEREUM, ChainID.GNOSIS}:
            balance = self._query(
                chain_id=chain_id,
                module='account',
                action='balance',
                options={'address': account},
            )
            if int(balance) != 0:
                return HasChainActivity.BALANCE
        for action in ('tokennfttx', 'token1155tx'):
            result = self._query(chain_id=chain_id, module='account', action=action, options=options)  # noqa: E501
            if len(result) != 0:
                return HasChainActivity.TOKENS
        return HasChainActivity.NONE

    def get_contract_abi(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            address: ChecksumEvmAddress,
    ) -> str | None:
        """Get the contract abi for the given address if verified.
        Returns `None` if the address is not a verified contract.
        May raise RemoteError if the query to the indexer fails.
        """
        if (result := self._query(
            chain_id=chain_id,
            module='contract',
            action='getabi',
            options={'address': address},
        )) is None:
            return None

        try:
            return json.loads(result)
        except json.JSONDecodeError:
            return None

    def get_contract_creation_hash(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            address: ChecksumEvmAddress,
    ) -> EVMTxHash | None:
        """Get the contract creation tx hash for the given address.
        Returns None if the address is not a contract.
        May raise RemoteError in case of problems contacting the indexer.
        """
        if (result := self._query(
            chain_id=chain_id,
            module='contract',
            action='getcontractcreation',
            options={'contractaddresses': address},
        )) is None:
            return None

        try:
            return deserialize_evm_tx_hash(result[0]['txHash'])
        except (DeserializationError, IndexError, KeyError) as e:
            msg = f'missing key {e!s}' if isinstance(e, KeyError) else f'{e!s}'
            log.error(f'Failed to get contract creation hash for {address} from {self.name}: {msg}')  # noqa: E501
            return None

    def get_latest_block_number(self, chain_id: SUPPORTED_CHAIN_IDS) -> int:
        """Gets the latest block number.
        May raise:
         - RemoteError if there are problems contacting the indexer
         - DeserializationError if the indexer returns an invalid response
        """
        return hexstr_to_int(self._query_rpc_method(
            chain_id=chain_id,
            method='eth_blockNumber',
        ))

    def get_block_reward(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            block_number: int,
    ) -> dict[str, Any]:
        """Gets execution block reward data by block number.
        May raise:
         - RemoteError if there are problems contacting the indexer
         - DeserializationError if the indexer returns an invalid response
        """
        return self._query(
            chain_id=chain_id,
            module='block',
            action='getblockreward',
            options={'blockno': block_number},
        )

    def get_block_by_number(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            block_number: int,
            full_transactions: bool = True,
    ) -> dict[str, Any]:
        """Gets block data by block number.

        With full_transactions the block carries every transaction as an object, which for a
        busy block is a few hundred KB. Callers that only read block metadata should ask for
        False and get the transaction hashes instead.

        May raise:
         - RemoteError if there are problems contacting the indexer
         - DeserializationError if the indexer returns an invalid response
        """
        if (block_data := self._query_rpc_method(  # pyright: ignore[reportUnnecessaryComparison]  # indexer can return None.
            chain_id=chain_id,
            method='eth_getBlockByNumber',
            options={'tag': hex(block_number), 'boolean': str(full_transactions).lower()},
        )) is None:
            raise RemoteError(
                f'Null response from {self.name} for block {block_number}',
                cause=FailureCause.BAD_DATA,
            )

        block_data['timestamp'] = hexstr_to_int(block_data['timestamp'])
        block_data['number'] = hexstr_to_int(block_data['number'])
        return block_data

    def get_transaction_by_hash(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            tx_hash: EVMTxHash,
    ) -> dict[str, Any] | None:
        """Gets a transaction object by hash.
        May raise RemoteError if there are problems contacting the indexer.
        """
        return self._query_rpc_method(
            chain_id=chain_id,
            method='eth_getTransactionByHash',
            options={'txhash': str(tx_hash)},
        )

    def get_code(self, chain_id: SUPPORTED_CHAIN_IDS, account: ChecksumEvmAddress) -> str:
        """Gets the deployment bytecode at the given address
        May raise RemoteError if there are problems contacting the indexer.
        """
        return self._query_rpc_method(
            chain_id=chain_id,
            method='eth_getCode',
            options={'address': account},
        )

    def get_storage_at(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress,
            position: int,
    ) -> bytes:
        """Read the raw 32-byte storage word at the given slot of an address at the latest block.
        May raise RemoteError if there are problems contacting the indexer or the
        response is not a hex value.
        """
        result = self._query_rpc_method(
            chain_id=chain_id,
            method='eth_getStorageAt',
            options={'address': account, 'position': hex(position), 'tag': 'latest'},
        )
        try:
            return bytes.fromhex(result.removeprefix('0x'))
        except (ValueError, AttributeError) as e:
            raise RemoteError(
                f'{self.name} returned an invalid storage value {result}',
                cause=FailureCause.BAD_DATA,
            ) from e

    def get_transaction_receipt(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            tx_hash: EVMTxHash,
    ) -> dict[str, Any] | None:
        """Gets the receipt for the given transaction hash.
        May raise if there are problems contacting the indexer.
        """
        return self._query_rpc_method(
            chain_id=chain_id,
            method='eth_getTransactionReceipt',
            options={'txhash': str(tx_hash)},
        )

    def eth_call(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            to_address: ChecksumEvmAddress,
            input_data: str,
            block_identifier: BlockIdentifier = 'latest',
    ) -> str:
        """Performs an eth_call on the given address and the given input data.
        May raise RemoteError if there are problems contacting the indexer or if the
        call is for a past block and the indexer can't execute it at historical state.
        """
        options = {'to': to_address, 'data': input_data}
        if block_identifier != 'latest':
            if self.supports_historical_eth_call is False:
                raise RemoteError(
                    f'{self.name} does not support eth_call at a past block',
                    cause=FailureCause.UNSUPPORTED,
                )

            options['tag'] = hex(block_identifier) if isinstance(block_identifier, int) else str(block_identifier)  # noqa: E501

        return self._query_rpc_method(
            chain_id=chain_id,
            method='eth_call',
            options=options,
        )

    def get_logs(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            contract_address: ChecksumEvmAddress,
            topics: list[str | None],
            from_block: int,
            to_block: int | str = 'latest',
            existing_events: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Get logs for a given contract address and topics.
        May raise RemoteError if there are problems contacting the indexer or the response has
        invalid data.
        """
        options = {'fromBlock': from_block, 'toBlock': to_block, 'address': contract_address}
        for idx, topic in enumerate(topics):
            if topic is None:
                continue

            options[f'topic{idx}'] = topic
            if idx != 0:
                for j in range(idx):  # Add AND-operators for all topic combinations with this idx
                    options[f'topic{j}_{idx}_opr'] = 'and'

        timeout_tuple = CachedSettings().get_timeout_tuple()
        new_events = self._query(
            chain_id=chain_id,
            module='logs',
            action='getLogs',
            options=options,
            timeout=(timeout_tuple[0], timeout_tuple[1] * 2),
        )

        # Convert all Hex ints to ints
        for e_idx, event in enumerate(new_events):
            try:
                block_number = deserialize_int_from_hex(
                    symbol=event['blockNumber'],
                    location=(indexer_location := f'{self.name} log query'),
                )
                log_index = deserialize_int_from_hex(
                    symbol=event['logIndex'],
                    location=indexer_location,
                )
                # Try to see if the event is a duplicate that got returned
                # in the previous iteration
                if existing_events is not None:
                    for previous_event in reversed(existing_events):
                        if previous_event['blockNumber'] < block_number:
                            break

                        if (
                            previous_event['logIndex'] == log_index and
                            previous_event['transactionHash'] == event['transactionHash']
                        ):
                            # remove the matched duplicate itself, not the last element of the
                            # list. The boundary block can have multiple logs in existing_events,
                            # so the match is not necessarily the tail.
                            existing_events.remove(previous_event)
                            break

                new_events[e_idx]['address'] = deserialize_evm_address(event['address'])
                new_events[e_idx]['blockNumber'] = block_number
                new_events[e_idx]['logIndex'] = log_index
                for key in ('timeStamp', 'gasPrice', 'gasUsed', 'transactionIndex'):
                    new_events[e_idx][key] = deserialize_int_from_hex(
                        symbol=event[key],
                        location=indexer_location,
                    )

            except DeserializationError as e:
                raise RemoteError(
                    f'Failed to decode a {self.name} log event due to {e!s}',
                    cause=FailureCause.BAD_DATA,
                ) from e

        return new_events
