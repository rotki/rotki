import logging
import threading
from json.decoder import JSONDecodeError
from typing import TYPE_CHECKING, Any, Final, Literal, overload

import requests

from rotkehlchen.chain.optimism.constants import OP_BEDROCK_BLOCK, OP_BEDROCK_UPGRADE
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.constants.timing import HOUR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    BlockscoutIncompleteResponse,
    ChainNotSupported,
    ContractReverted,
    IndexerRangeNotCovered,
    RecoverableRemoteError,
    RemoteError,
    is_json_rpc_revert,
    remote_error_for_status,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.etherscan_like import EtherscanLikeApi, HasChainActivity
from rotkehlchen.externalapis.indexer_limits import IndexerRateLimiter, IndexerRetry
from rotkehlchen.externalapis.interface import ExternalServiceWithRecommendedApiKey
from rotkehlchen.externalapis.utils import get_earliest_ts, read_integer
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_int
from rotkehlchen.types import (
    BLOCKSCOUT_SUPPORTED_CHAINS,
    SUPPORTED_CHAIN_IDS,
    ApiKey,
    ChainID,
    ChecksumEvmAddress,
    EVMTxHash,
    ExternalService,
    Timestamp,
)
from rotkehlchen.utils.misc import (
    from_wei,
    iso8601ts_to_timestamp,
    ts_now,
    ts_sec_to_ms,
)
from rotkehlchen.utils.network import redact_params, redact_secret
from rotkehlchen.utils.serialization import jsonloads_dict

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2ChainIdsWithL1FeesType
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.indexer_stats import IndexerStats
    from rotkehlchen.types import EvmInternalTransaction, EvmTransaction
    from rotkehlchen.user_messages import MessagesAggregator

# The PRO account endpoints cap a response at 10000 rows and reject anything where
# PageNo * Offset exceeds that, so 10000 is both the page size and the ceiling.
BLOCKSCOUT_PAGINATION_LIMIT: Final = 10000
BLOCKSCOUT_PRO_API_BASE_URL = 'https://api.blockscout.com'
# Blockscout has no documented hard rate limit on the free public endpoints.
# Pick a conservative shared cap so parallel chain refreshes don't accidentally
# DoS our own backend.
BLOCKSCOUT_RATE_LIMIT_RPS: Final = 10.0
BLOCKSCOUT_RATE_LIMIT_BURST: Final = 20
# The PRO endpoints reject an invalid key with 401, or a key whose plan does not cover the
# requested chain with 402. Keyless queries are rejected locally before making a request.
KEY_REJECTED_STATUS_CODES: Final = (401, 402)
# How long to skip a chain whose requests were rejected for the configured key. Every query
# on it would only spend a request before falling back to the next indexer. Not skipped for
# good, since a key that ran out of quota or had its plan upgraded recovers on its own.
KEY_REJECTED_SKIP_SECONDS: Final = 600
# Blockscout answers a txlistinternal query with status 2 when some internal transactions in
# the requested blocks are not processed yet. The hole is per block, not per address, and it
# takes hours to be backfilled. So for this long any range containing a range that failed is
# skipped for every address on the chain, instead of spending a request bound to fail again.
BLOCKSCOUT_INCOMPLETE_RANGE_COOLDOWN: Final = HOUR_IN_SECONDS
# Backstop on how many failed ranges are remembered per chain. The oldest are dropped first.
BLOCKSCOUT_INCOMPLETE_RANGES_PER_CHAIN: Final = 50

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _is_empty_result(message: Any) -> bool:
    """Blockscout reports empty transaction and transfer lists as status 0."""
    return isinstance(message, str) and message.startswith('No') and message.endswith('found')


def _withdrawal_integer(data: dict[str, Any], key: str) -> int:
    """The API returns both JSON integers and decimal strings, including for wei."""
    value = data.get(key)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 78:
        value = int(value)

    if (
        not isinstance(value, int) or isinstance(value, bool) or
        not 0 <= value < (2**256 if key == 'amount' else 2**63)
    ):
        raise DeserializationError(f'Invalid Blockscout withdrawal {key}')

    return value


class Blockscout(ExternalServiceWithRecommendedApiKey, EtherscanLikeApi):
    """Blockscout API handler for the Blockscout PRO multichain endpoints.

    The PRO endpoints require an API key (they return 401 without one), so we use the
    recommended-key base to warn the user once via a websocket message when it's missing.
    """

    supports_historical_eth_call = True  # the json-rpc endpoint honors the eth_call block tag

    def __init__(
            self,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
            indexer_stats: IndexerStats | None = None,
    ) -> None:
        ExternalServiceWithRecommendedApiKey.__init__(
            self,
            database=database,
            service_name=ExternalService.BLOCKSCOUT,
        )
        EtherscanLikeApi.__init__(
            self,
            database=database,
            msg_aggregator=msg_aggregator,
            name='Blockscout',
            pagination_limit=BLOCKSCOUT_PAGINATION_LIMIT,
            default_api_key=ApiKey(''),  # no default api key used for blockscout
            rate_limiter=IndexerRateLimiter(
                rps=BLOCKSCOUT_RATE_LIMIT_RPS,
                capacity=BLOCKSCOUT_RATE_LIMIT_BURST,
            ),
            indexer_stats=indexer_stats,
        )
        self.api_urls: dict[ChainID, str] = {}
        self.rpc_urls: dict[ChainID, str] = {}
        # Chains whose requests were rejected for the configured key, and when that happened
        self.key_rejected_chains: dict[ChainID, Timestamp] = {}
        # Makes checking a rejection against the configured key and recording it atomic with
        # respect to a key change, so a stale rejection cannot be recorded after the reset.
        self._key_change_lock = threading.Lock()
        # Internal tx block ranges (from, to) blockscout reported as incomplete, per chain,
        # with when that happened. Not cleared on a key change, the hole is in its data.
        self.incomplete_internal_ranges: dict[ChainID, list[tuple[int, int, Timestamp]]] = {}
        self._incomplete_ranges_lock = threading.Lock()
        for chain_id in BLOCKSCOUT_SUPPORTED_CHAINS:
            self.api_urls[chain_id] = f'{BLOCKSCOUT_PRO_API_BASE_URL}/{chain_id.serialize()}/api'
            self.rpc_urls[chain_id] = f'{BLOCKSCOUT_PRO_API_BASE_URL}/{chain_id.serialize()}/json-rpc'  # noqa: E501

    def on_api_key_changed(self) -> None:
        with self._key_change_lock:
            self.reset_api_key_state()
            self.key_rejected_chains.clear()

        super().on_api_key_changed()

    @staticmethod
    def _internal_txs_block_range(
            module: str,
            action: str,
            options: dict[str, Any],
    ) -> tuple[int, int] | None:
        """Return the block range of an internal transactions range query, if it is one."""
        if (
            module != 'account' or
            action != 'txlistinternal' or
            'txhash' in options or
            (start_block := options.get('startblock')) is None or
            (end_block := options.get('endblock')) is None
        ):
            return None

        try:
            return int(start_block), int(end_block)
        except (TypeError, ValueError):
            return None

    def _prune_incomplete_ranges(
            self,
            chain_id: ChainID,
            now: Timestamp,
    ) -> list[tuple[int, int, Timestamp]]:
        """Drop the expired incomplete ranges of the chain and return the rest.

        Must be called with self._incomplete_ranges_lock held.
        """
        ranges = [
            entry for entry in self.incomplete_internal_ranges.get(chain_id, [])
            if now - entry[2] < BLOCKSCOUT_INCOMPLETE_RANGE_COOLDOWN
        ]
        if len(ranges) == 0:
            self.incomplete_internal_ranges.pop(chain_id, None)
        else:
            self.incomplete_internal_ranges[chain_id] = ranges
        return ranges

    def _find_incomplete_range(
            self,
            chain_id: ChainID,
            from_block: int,
            to_block: int,
    ) -> tuple[int, int] | None:
        """Return a recently failed range that the given one contains, if any.

        Containing it means containing its unprocessed block, so the query would fail too.
        A range that only overlaps a failed one, or sits inside it, may exclude that block.
        """
        with self._incomplete_ranges_lock:
            for failed_from, failed_to, _ in self._prune_incomplete_ranges(chain_id, ts_now()):
                if from_block <= failed_from and failed_to <= to_block:
                    return failed_from, failed_to

        return None

    def _record_incomplete_range(
            self,
            chain_id: ChainID,
            from_block: int,
            to_block: int,
    ) -> None:
        """Remember a range blockscout reported as incomplete, replacing wider ones.

        Any range containing a wider failed range also contains this one, so the wider ones
        no longer skip anything this one does not.
        """
        now = ts_now()
        with self._incomplete_ranges_lock:
            ranges = [
                entry for entry in self._prune_incomplete_ranges(chain_id, now)
                if not (entry[0] <= from_block and to_block <= entry[1])
            ]
            ranges.append((from_block, to_block, now))
            del ranges[:-BLOCKSCOUT_INCOMPLETE_RANGES_PER_CHAIN]
            self.incomplete_internal_ranges[chain_id] = ranges

        log.debug(
            'Recorded %s blocks %s - %s as having unprocessed internal transactions in blockscout',
            chain_id.name, from_block, to_block,
        )

    def _get_url(self, chain_id: ChainID, endpoint: Literal['api', 'rpc'] = 'api') -> str:  # type: ignore[override]
        url_map = self.api_urls if endpoint == 'api' else self.rpc_urls
        if (url := url_map.get(chain_id)) is None:
            raise ChainNotSupported(f'Blockscout does not support {chain_id.name}')

        if self._get_api_key() is None:
            # The PRO endpoints reject keyless queries, so a request without a key can only
            # fail. Bail out before spending it (and a rate limiter slot) so the node inquirer
            # moves straight on to the next indexer. This is what lets a user who only has a
            # paid etherscan key keep querying the chains where we put blockscout first.
            raise RemoteError(
                f'Blockscout has no API key configured, which its endpoint for '
                f'{chain_id.name} requires. Skipping it.',
                cause=FailureCause.AUTH,
            )

        if (
                (rejected_ts := self.key_rejected_chains.get(chain_id)) is not None and
                ts_now() - rejected_ts < KEY_REJECTED_SKIP_SECONDS
        ):
            raise RemoteError(
                f'Blockscout recently rejected the configured API key for {chain_id.name}. '
                f'Skipping it.',
                cause=FailureCause.AUTH,
            )

        return url

    def needs_api_key_for_chain(self, chain_id: ChainID) -> bool:
        """Whether adding a Blockscout api key would let the given chain be queried."""
        return chain_id in self.api_urls and self._get_api_key() is None

    def _get_api_key_for_chain(self, chain_id: ChainID) -> ApiKey | None:
        """Blockscout uses the same api key for all supported chains."""
        if chain_id not in BLOCKSCOUT_SUPPORTED_CHAINS:
            return None

        return api_key if (api_key := self._get_api_key()) else None

    @staticmethod
    def _build_query_params(
            module: str,
            action: str,
            api_key: ApiKey,
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> dict[str, str]:
        """No-op for blockscout as the entire _query function is overridden."""
        return {}

    def _get_account_pagination_options(
            self,
            action: str,
            options: dict[str, Any],
    ) -> dict[str, str] | None:
        """Request the maximum page size for the blockscout account endpoints.

        Sending the offset explicitly is required for correct pagination: without it the
        server picks its own page size and _maybe_paginate stops after the first page
        whenever that size does not match the expected self.pagination_limit, silently
        truncating any range with more results than a single page holds.
        """
        if 'txhash' in options:
            # Internal txs of a single parent hash are paginated by page number rather than
            # by block range, and blockscout rejects PageNo * Offset above the cap. No single
            # transaction comes close to a full page of internal txs, so the server default
            # returns all of them and pagination never kicks in.
            return None
        if action in {'txlist', 'txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx'}:
            return {'page': '1', 'offset': str(self.pagination_limit)}
        return None

    def _query_and_process(
            self,
            chain_id: ChainID,
            endpoint: str,
            query_str: str,
            params: dict[str, Any] | None = None,
            query_params: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
            http_method: Literal['get', 'post'] = 'get',
    ) -> dict[str, Any]:
        """Shared logic between v1 and v2 for querying blockscout api

        Attaches the API key itself, so a rejection can be checked against the key it sent.
        """
        retry = IndexerRetry(self._rate_limiter, CachedSettings().get_query_retry_limit())
        if (api_key := self._get_api_key_for_chain(chain_id)) is not None:
            if http_method == 'get':
                params = (params or {}) | {'apikey': api_key}
            else:  # the json body of a post is the rpc payload, so the key goes in the url
                query_params = (query_params or {}) | {'apikey': api_key}

        timeout = timeout or CachedSettings().get_timeout_tuple()
        while True:
            retry.limiter.acquire()
            log.debug(
                'Querying blockscout API for %s with body %s '
                'and query params %s',
                query_str, redact_params(params, 'apikey'), redact_params(query_params, 'apikey'),
            )
            try:
                request_kwargs: dict[str, Any] = {'timeout': timeout}
                if query_params is not None:
                    request_kwargs['params'] = query_params

                request_kwargs['params' if http_method == 'get' else 'json'] = params
                self._record_request(chain_id, endpoint)
                response = self.session.request(
                    method=http_method,
                    url=query_str,
                    **request_kwargs,
                )
            except requests.exceptions.RequestException as e:
                raise RecoverableRemoteError(
                    f'Querying {query_str} failed due to {redact_secret(str(e), api_key)}',
                    cause=FailureCause.NETWORK,
                ) from e

            request_url = redact_secret(response.url, api_key)

            if response.status_code == 429:
                self._handle_rate_limit(response=response, retry=retry, chain_id=chain_id)
                continue

            if response.status_code in KEY_REJECTED_STATUS_CODES:
                # Keyless queries never get this far (_get_url bails out first), so reaching
                # here means the configured key was rejected as invalid, expired or out of
                # quota, or its plan does not cover this chain. Distinguish that from a missing
                # key so the UI does not tell the user to add a credential that already exists.
                # Only blame the key if it is still the configured one. A request in flight
                # while the user changed the key must not skip the chain for the new key.
                with self._key_change_lock:
                    if api_key == self._get_api_key_for_chain(chain_id):
                        self.key_rejected_chains[chain_id] = ts_now()
                        self.maybe_warn_missing_key(
                            location=chain_id.label(),
                            reason='key_not_usable',
                        )

                raise RemoteError(
                    f'Blockscout API request {request_url} could not authorize the configured '
                    f'API key for {chain_id.label()}. It failed with HTTP status code '
                    f'{response.status_code} and text {response.text}',
                    cause=FailureCause.AUTH,
                )

            if response.status_code != 200:
                raise remote_error_for_status(
                    response.status_code,
                    f'Blockscout API request {request_url} failed '
                    f'with HTTP status code {response.status_code} and text '
                    f'{response.text}',
                )

            break  # all good got a response

        try:
            json_ret = jsonloads_dict(response.text)
        except JSONDecodeError as e:
            raise RemoteError(
                f'Blockscout API returned invalid JSON response: {response.text}',
                cause=FailureCause.BAD_DATA,
            ) from e

        return json_ret  # 'txlistinternal', 'txlist', 'tokentx

    @overload  # type: ignore[override]
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: Literal['account'],
            action: Literal['txlistinternal', 'txlist', 'tokentx', 'tokennfttx', 'token1155tx', 'getminedblocks'],  # noqa: E501
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> list[dict[str, Any]]:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: Literal['account'],
            action: Literal['balance'],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> int:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: Literal['block'],
            action: Literal['getblocknobytime'],
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> dict[str, Any] | int:
        ...

    @overload
    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: str,
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> list[dict[str, Any]] | str | int | dict[str, Any] | None:
        ...

    def _query(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: str,
            action: str,
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> list[dict[str, Any]] | str | int | dict[str, Any] | None:
        query_args = {} if options is None else options
        query_args |= {'module': module, 'action': action}
        query_str = self._get_url(chain_id=chain_id, endpoint='api')
        block_range = self._internal_txs_block_range(module, action, query_args)
        if (
            block_range is not None and
            (failed_range := self._find_incomplete_range(chain_id, *block_range)) is not None
        ):
            log.debug(
                'Skipping blockscout %s internal transactions query for blocks %s - %s, since it '
                'contains blocks %s - %s that were recently reported as not yet processed',
                chain_id.name, *block_range, *failed_range,
            )
            raise BlockscoutIncompleteResponse(
                f'Skipped blockscout query for {query_args} from the cache. Blockscout recently '
                f'reported blocks {failed_range[0]} - {failed_range[1]} as not yet processed',
            )

        limiter = self._rate_limiter
        response = self._query_and_process(
            chain_id=chain_id,
            endpoint=f'{module}.{action}',
            query_str=query_str,
            params=query_args,
            timeout=timeout,
        )
        if str(response.get('status')) == '2':  # Missing data, fall back to other indexers
            if block_range is not None:
                self._record_incomplete_range(chain_id, *block_range)
            raise BlockscoutIncompleteResponse(f'Blockscout is missing data for {query_args}: {response}')  # noqa: E501

        if 'error' in response:
            raise RemoteError(
                f'Blockscout returned an error for {action} on {chain_id}.',
                cause=FailureCause.REMOTE_REJECTED,
            )

        if _is_empty_result(message := response.get('message')):
            limiter.note_success()
            return []
        elif message == 'Contract source code not verified':
            limiter.note_success()
            return None
        elif message != 'OK' or str(response.get('status', 1)) != '1':
            raise RemoteError(
                f'Non ok response from blockscout v1 with {query_args}: {response}',
                cause=FailureCause.REMOTE_REJECTED,
            )

        if (result := response.get('result')) is None:
            raise RemoteError(
                f'Missing result from blockscout v1 response with {query_args}: {response}',
                cause=FailureCause.BAD_DATA,
            )

        if module == 'account':
            if action in ('txlistinternal', 'txlist', 'tokentx', 'tokennfttx', 'token1155tx', 'getminedblocks'):  # noqa: E501
                if not isinstance(result, list):
                    raise RemoteError(
                        f'Expected a list result from blockscout v1 response with {query_args}: {response}',  # noqa: E501
                        cause=FailureCause.BAD_DATA,
                    )
            elif not isinstance(result, str):
                raise RemoteError(
                    f'Expected a str result from blockscout v1 response with {query_args}: {response}',  # noqa: E501
                    cause=FailureCause.BAD_DATA,
                )
            else:  # can only be 'str'` for balance
                try:
                    result = int(result)
                except ValueError as e:
                    raise RemoteError(
                        f'Expected a stringified int result from blockscout v1 response with {query_args}: {response}',  # noqa: E501
                        cause=FailureCause.BAD_DATA,
                    ) from e

        elif module == 'block' and not isinstance(result, (dict, int)):
            raise RemoteError(
                f'Expected a dict or int result from blockscout v1 response with {query_args}: {response}',  # noqa: E501
                cause=FailureCause.BAD_DATA,
            )

        if action != 'getblocknobytime':  # the caller still needs to validate blockNumber
            limiter.note_success()
        return result

    @overload
    def _query_v2(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: Literal['addresses'],
            encoded_args: str,
            endpoint: Literal['withdrawals'],
            extra_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    @overload
    def _query_v2(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: Literal['transactions'],
            encoded_args: str,
            endpoint: None = None,
            extra_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    @overload
    def _query_v2(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: Literal['blocks'],
            encoded_args: str,
            endpoint: None = None,
            extra_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    def _query_v2(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            module: Literal['addresses', 'transactions', 'blocks'],
            encoded_args: str,
            endpoint: Literal['withdrawals'] | None = None,
            extra_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Query blockscout v2 endpoints

        May raise:
        - RemoteError due to problems querying blockscout
        """
        extra_args = {} if extra_args is None else extra_args
        query_str = f"{self._get_url(chain_id=chain_id, endpoint='api')}/v2/{module}/{encoded_args}"  # noqa: E501
        if endpoint is not None:
            query_str += f'/{endpoint}'

        return self._query_and_process(
            chain_id=chain_id,
            endpoint=f'v2/{module}/:id' + (f'/{endpoint}' if endpoint is not None else ''),
            query_str=query_str,
            params=extra_args,
        )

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
        """Query blockscout rpc endpoints. Blockscout uses a format very similar to actual RPCs
        instead of a proxy module like etherscan.
        May raise RemoteError if there is a problem querying blockscout or the response is invalid.
        """
        if options is None:
            params = []
        elif method == 'eth_getBlockByNumber':
            # for eth_getBlockByNumber etherscan uses a 'true'/'false' string value for the
            # `boolean` parameter (specifies whether to return full transactions), while
            # blockscout requires an actual boolean value.
            params = [options.get('tag', 'latest'), options.get('boolean', 'true') == 'true']
        elif method == 'eth_call':
            tag = options.pop('tag', 'latest')
            params = [options, tag]
        elif method == 'eth_getCode':
            # the tag is required for blockscout, so need to ensure it is present.
            params = [options.get('address'), options.get('tag', 'latest')]
        else:
            params = list(options.values())

        limiter = self._rate_limiter
        if 'result' not in (response := self._query_and_process(
            chain_id=chain_id,
            endpoint=f'rpc.{method}',
            query_str=self._get_url(chain_id=chain_id, endpoint='rpc'),
            params={
                'id': 0,
                'jsonrpc': '2.0',
                'method': method,
                'params': params,
            },
            http_method='post',
        )):
            if method == 'eth_call' and is_json_rpc_revert(response.get('error')):
                raise ContractReverted(f'Blockscout eth_call reverted: {response["error"]}')

            raise RemoteError(
                f'Blockscout eth-rpc response contains no result: {response}',
                cause=FailureCause.BAD_DATA,
            )

        if 'error' not in response:
            limiter.note_success()
        return response['result']

    def get_block_reward(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            block_number: int,
    ) -> dict[str, Any]:
        """Gets execution block reward data by block number from Blockscout v2.

        May raise:
        - RemoteError if the query fails or the response misses expected reward fields.
        """
        limiter = self._rate_limiter
        result = self._query_v2(
            chain_id=chain_id,
            module='blocks',
            encoded_args=str(block_number),
        )
        try:
            reward = {
                'blockMiner': result['miner']['hash'],
                'blockReward': result['priority_fee'],
            }
        except (KeyError, TypeError) as e:
            raise RemoteError(
                f'Malformed Blockscout block reward response for block {block_number}: {e!s}',
                cause=FailureCause.BAD_DATA,
            ) from e

        limiter.note_success()
        return reward

    def get_validated_blocks(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
    ) -> list[dict[str, Any]]:
        """Query blockscout for ethereum blocks validated by an address.

        May raise:
        - RemoteError if the query fails, the response is malformed, or pagination stops making
        progress.
        """
        options = self._process_timestamp_or_blockrange(
            chain_id=ChainID.ETHEREUM,
            period=period,
            options={'sort': 'asc', 'address': address, 'blocktype': 'blocks'},
        )
        blocks = []
        while True:
            previous_page_state = (options.get('startblock'), options.get('page'))
            result = self._query(
                chain_id=ChainID.ETHEREUM,
                module='account',
                action='getminedblocks',
                options=options,
            )
            if len(result) == 0:
                break

            blocks.extend(result)
            try:
                new_options = self._maybe_paginate(result=result, options=options)
            except KeyError as e:
                raise RemoteError(
                    f'Malformed Blockscout validated blocks response for {address}: missing {e!s}',
                    cause=FailureCause.BAD_DATA,
                ) from e
            if new_options is None:
                break
            if (new_options.get('startblock'), new_options.get('page')) == previous_page_state:
                raise RemoteError(
                    f'Blockscout validated blocks pagination made no progress for {address}',
                    cause=FailureCause.BAD_DATA,
                )
            options = new_options

        return blocks

    def query_withdrawals(self, address: ChecksumEvmAddress) -> set[int]:
        """Query withdrawals for an ethereum address and save them in the DB.
        Returns newly detected validators that were not tracked in the DB.

        May raise:
        - RemoteError if blockscout query fails
        - DeserializationError if we can't decode the response
        """
        extra_args: dict[str, Any] = {}
        last_index = None
        dbevents = DBHistoryEvents(self.db)
        index_to_write, ts_to_write = None, Timestamp(0)
        touched_indices = set()
        with self.db.conn.read_ctx() as cursor:
            known_index = self.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.WITHDRAWALS_IDX,
                address=address,
            )
        if known_index is not None and (not isinstance(known_index, int) or known_index < 0):
            raise DeserializationError('Invalid saved withdrawal index')

        while True:
            limiter = self._rate_limiter
            result = self._query_v2(
                chain_id=ChainID.ETHEREUM,  # querying withdrawals is always on ethereum
                module='addresses',
                endpoint='withdrawals',
                encoded_args=address,
                extra_args=extra_args,
            )
            if not isinstance(items := result.get('items'), list):
                raise DeserializationError('Invalid Blockscout withdrawals page')

            if not items:
                if known_index is not None:
                    raise BlockscoutIncompleteResponse(
                        'Blockscout withdrawals are behind the saved withdrawal index',
                    )
                limiter.note_success()
                break

            withdrawals: list[EthWithdrawalEvent] = []
            reached_known = False
            for entry in items:
                if not isinstance(entry, dict):
                    raise DeserializationError('Invalid Blockscout withdrawal entry')

                index = _withdrawal_integer(entry, 'index')
                if last_index is None:
                    if known_index is not None and index < known_index:
                        raise BlockscoutIncompleteResponse(
                            'Blockscout withdrawals are behind the saved withdrawal index',
                        )
                elif index >= last_index:
                    raise BlockscoutIncompleteResponse(
                        'Blockscout withdrawal indices did not decrease',
                    )

                last_index = index
                if known_index is not None and index <= known_index:
                    reached_known = True
                    continue  # Validate the order of the rest of the page before advancing.

                if 'receiver' in entry and (
                    not isinstance(receiver := entry['receiver'], dict) or
                    not isinstance(target := receiver.get('hash'), str) or
                    target.lower() != address.lower()
                ):
                    raise DeserializationError('Mismatched Blockscout withdrawal receiver')

                if not isinstance(date := entry.get('timestamp'), str):
                    raise DeserializationError('Invalid Blockscout withdrawal timestamp')

                timestamp = iso8601ts_to_timestamp(date)
                if index_to_write is None:
                    index_to_write, ts_to_write = index, timestamp

                touched_indices.add(
                    validator_index := _withdrawal_integer(entry, 'validator_index'),
                )
                withdrawals.append(EthWithdrawalEvent(
                    validator_index=validator_index,
                    timestamp=ts_sec_to_ms(timestamp),
                    amount=from_wei(_withdrawal_integer(entry, 'amount')),
                    withdrawal_address=address,
                    is_exit=False,  # figured out later in a periodic task
                ))

            if withdrawals:
                with self.db.user_write() as write_cursor:
                    dbevents.add_history_events(write_cursor, history=withdrawals)

            if reached_known or (
                'next_page_params' in result and result['next_page_params'] is None
            ):
                limiter.note_success()
                break

            if not isinstance(params := result.get('next_page_params'), dict):
                raise DeserializationError('Invalid Blockscout withdrawal pagination')

            cursor_index = _withdrawal_integer(params, 'index')
            if 'index' in extra_args and cursor_index >= extra_args['index']:
                raise BlockscoutIncompleteResponse('Blockscout withdrawal cursor did not decrease')

            extra_args = {'index': cursor_index}
            # Before Blockscout v12 items_count is a cursor to send back. v12 omits it.
            if params.get('items_count') is not None:
                extra_args['items_count'] = _withdrawal_integer(params, 'items_count')
            limiter.note_success()

        if index_to_write is None:
            return set()

        with self.db.user_write() as write_cursor:
            self.db.set_dynamic_cache(
                write_cursor=write_cursor, name=DBCacheDynamic.WITHDRAWALS_IDX,
                value=index_to_write, address=address,
            )
            self.db.set_dynamic_cache(
                write_cursor=write_cursor, name=DBCacheDynamic.WITHDRAWALS_TS,
                value=ts_to_write, address=address,
            )

        with self.db.conn.read_ctx() as cursor:
            tracked_indices = {row[0] for row in cursor.execute(
                'SELECT validator_index FROM eth2_validators WHERE validator_index IS NOT NULL',
            )}

        return touched_indices - tracked_indices

    def get_transactions(  # type: ignore[override]
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress | None,
            action: Literal['txlist', 'txlistinternal'],
            period_or_hash: TimestampOrBlockRange | EVMTxHash | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> Iterator[list[EvmTransaction]] | Iterator[list[EvmInternalTransaction]]:
        """Extends the base implementation to skip internal transaction queries on Optimism
        for periods that predate the Bedrock upgrade (block {OP_BEDROCK_BLOCK} /
        timestamp {OP_BEDROCK_UPGRADE}). Blockscout does not properly index internal
        transactions for that period on Optimism; other indexers may still provide them.

        For block-range queries the period has already been converted from timestamps to block
        numbers by the caller, so we compare directly against OP_BEDROCK_BLOCK.

        For hash-based queries, tx_timestamp carries the timestamp of the parent transaction.
        Callers always query and obtain the parent transaction object before querying its
        internal transactions, so the timestamp is available in memory and passed here directly
        to avoid an extra DB round-trip.
        """
        if chain_id == ChainID.OPTIMISM and action == 'txlistinternal':
            if isinstance(period_or_hash, TimestampOrBlockRange):
                threshold = OP_BEDROCK_BLOCK if period_or_hash.range_type == 'blocks' else OP_BEDROCK_UPGRADE  # noqa: E501
                if period_or_hash.from_value < threshold:
                    raise IndexerRangeNotCovered(
                        f'Skipping Optimism internal transactions range query '
                        f'({period_or_hash.from_value} - {period_or_hash.to_value}): '
                        f'range starts before Bedrock {period_or_hash.range_type[:-1]} '
                        f'{threshold}. Other indexers may have this data.',
                    )
            elif tx_timestamp is not None and tx_timestamp < OP_BEDROCK_UPGRADE:
                raise IndexerRangeNotCovered(
                    f'Skipping Optimism internal transactions query for '
                    f'{period_or_hash!s}: tx timestamp {tx_timestamp} < {OP_BEDROCK_UPGRADE}. '
                    f'Other indexers may have this data.',
                )

        yield from super().get_transactions(
            chain_id=chain_id,
            account=account,
            action=action,
            period_or_hash=period_or_hash,
            tx_timestamp=tx_timestamp,
            parent_traces=parent_traces,
        )

    def get_blocknumber_by_time(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            ts: Timestamp,
            closest: Literal['before', 'after'] = 'before',
    ) -> int:
        """
        Query blockscout for the block at the given timestamp. Interface is compatible
        with the etherscan call.
        May raise:
        - RemoteError: If it fails to call the remote server or response doesn't have the correct
        format
        """
        if ts < get_earliest_ts(chain_id):
            return 0  # behave like etherscan for timestamps close to the genesis
        if chain_id == ChainID.OPTIMISM and ts < OP_BEDROCK_UPGRADE:
            raise IndexerRangeNotCovered(
                f'Blockscout cannot reliably resolve Optimism blocks before Bedrock ({ts}).',
            )

        limiter = self._rate_limiter
        response = self._query(
            chain_id=chain_id,
            module='block',
            action='getblocknobytime',
            options={'timestamp': ts, 'closest': closest},
        )

        if isinstance(response, int):
            limiter.note_success()
            return response

        elif (blocknumber := response.get('blockNumber')) is None:
            raise RemoteError(
                f'Invalid block number response from blockscout for {ts}: {response}',
                cause=FailureCause.BAD_DATA,
            )

        try:
            block = deserialize_int(
                value=blocknumber,
                location='blockscout blocknumber query',
            )
        except DeserializationError as e:
            raise RemoteError(
                f'Failed to deserialize blocknumber from blockscout response {response}',
                cause=FailureCause.BAD_DATA,
            ) from e

        limiter.note_success()
        return block

    def has_activity(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress,
    ) -> HasChainActivity:
        """Queries native asset balance, transactions, internal_txs and token transfers for an
        address just to quickly determine if the account has had any activity in the chain.
        We make a distinction between transactions and token transfers since tokens
        are often spammed. NFTs are checked last so that an address with a balance is not judged
        by them. If there was no activity at all we return the enum value NONE.

        May raise: RemoteError
        """
        result, missing_data = self._query_for_activity(
            chain_id=chain_id,
            account=account,
            action='txlist',
        )
        if missing_data is True:
            return HasChainActivity.NONE
        if isinstance(result, list) and len(result) != 0:
            return HasChainActivity.TRANSACTIONS

        result, missing_data = self._query_for_activity(
            chain_id=chain_id,
            account=account,
            action='txlistinternal',
        )
        if missing_data is True:
            return HasChainActivity.NONE
        if isinstance(result, list) and len(result) != 0:
            return HasChainActivity.TRANSACTIONS

        result, missing_data = self._query_for_activity(
            chain_id=chain_id,
            account=account,
            action='tokentx',
        )
        if missing_data is True:
            return HasChainActivity.NONE
        if isinstance(result, list) and len(result) != 0:
            return HasChainActivity.TOKENS

        if chain_id in {ChainID.ETHEREUM, ChainID.GNOSIS, ChainID.POLYGON_POS}:
            # since ethereum, gnosis and polygon have a lot of spam transactions for addresses
            # that were never used we add as requirement that in those chains the user must have
            # some balance.
            balance, missing_data = self._query_for_activity(
                chain_id=chain_id,
                account=account,
                action='balance',
            )
            if missing_data is True:
                return HasChainActivity.NONE
            if balance != 0:
                return HasChainActivity.BALANCE

        for action in ('tokennfttx', 'token1155tx'):
            result, _ = self._query_for_activity(chain_id=chain_id, account=account, action=action)
            if isinstance(result, list) and len(result) != 0:
                return HasChainActivity.TOKENS

        return HasChainActivity.NONE

    def _query_for_activity(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            account: ChecksumEvmAddress,
            action: Literal['txlist', 'txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx', 'balance'],  # noqa: E501
    ) -> tuple[list[dict[str, Any]] | int, bool]:
        """Query a Blockscout account action for activity detection.

        Returns a tuple of ``(result, missing_data)``. If blockscout returns the
        custom ``status=2`` missing-data response, the query is treated as
        inconclusive and ``missing_data`` is set to ``True``.
        """
        try:
            return self._query(
                chain_id=chain_id,
                module='account',
                action=action,
                options={'address': str(account), 'page': 1},
            ), False
        except RemoteError as e:
            if str(e).startswith('Blockscout is missing data for'):
                return ([] if action != 'balance' else 0), True

            raise

    def get_l1_fee(
            self,
            chain_id: L2ChainIdsWithL1FeesType,
            account: ChecksumEvmAddress,
            tx_hash: EVMTxHash,
            block_number: int,
    ) -> int:
        """Query the L1 fee for the given tx hash from the v2 transactions endpoint.
        Scroll nests the fee under a `scroll` key while OP stack chains return it at the top.
        May raise:
        - RemoteError if unable to get the L1 fee amount or query fails.
        """
        limiter = self._rate_limiter
        response = self._query_v2(
            chain_id=chain_id,
            module='transactions',
            encoded_args=str(tx_hash),
        )
        try:
            fee = read_integer(
                data=response['scroll'] if chain_id == ChainID.SCROLL else response,
                key='l1_fee',
                api=self.name,
            )
        except (KeyError, TypeError, DeserializationError) as e:
            raise RemoteError(
                f'Failed to get L1 fee for tx {tx_hash!s} from {self.name} due to {e!r}',
                cause=FailureCause.BAD_DATA,
            ) from e

        limiter.note_success()
        return fee
