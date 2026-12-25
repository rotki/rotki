import json
import logging
import re
from dataclasses import dataclass
from json.decoder import JSONDecodeError
from threading import Lock
from typing import TYPE_CHECKING, Any, Final, Literal

import requests

from rotkehlchen.chain.ethereum.modules.eth2.constants import (
    BEACONCHAIN_MAX_EPOCH,
    DEFAULT_BEACONCHAIN_API_VALIDATOR_CHUNK_SIZE,
)
from rotkehlchen.chain.ethereum.modules.eth2.progress import (
    BEACONCHAIN_RATE_LIMIT_LISTENER,
    StakingEventsProgress,
)
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorID
from rotkehlchen.chain.ethereum.modules.eth2.utils import (
    ETH2_GENESIS_TIMESTAMP,
    ETH2_MERGE_TIMESTAMP,
    SECONDS_PER_SLOT,
    calculate_query_chunks,
)
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.timing import DAY_IN_SECONDS, HOUR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import APIKeyNotAvailable, RemoteError, cause_for_status
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.interface import (
    ExternalServiceWithApiKey,
    ExternalServiceWithRecommendedApiKey,
)
from rotkehlchen.history.events.structures.eth2 import EthBlockEvent
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_fval,
)
from rotkehlchen.types import (
    ChecksumEvmAddress,
    Eth2PubKey,
    ExternalService,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.user_messages import AuthFailure
from rotkehlchen.utils.misc import (
    convert_to_int,
    from_gwei,
    from_wei,
    set_user_agent,
    timestamp_to_iso8601,
    ts_now,
    ts_sec_to_ms,
)
from rotkehlchen.utils.network import create_session
from rotkehlchen.utils.serialization import jsonloads_dict

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal
    from rotkehlchen.user_messages import MessagesAggregator

from .constants import BEACONCHAIN_READ_TIMEOUT, BEACONCHAIN_ROOT_URL, MAX_WAIT_SECS

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)
BeaconChainEndpoint = Literal['block', 'block/rewards', 'validators', 'validators/proposal-slots']
BeaconChainValidatorEndpoint = Literal['validators', 'validators/proposal-slots']
BEACONCHAIN_VALIDATOR_LIMIT_RE: Final = re.compile(r'validator identifiers exceeds allowed limit')
BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE: Final = 20
BEACONCHAIN_VALIDATOR_LIMIT_CACHE_TTL: Final = 30 * DAY_IN_SECONDS
# beaconcha.in only returns finalized proposals, so a block proposed shortly before the last
# query may not have been returned by it. Re-query a little before it to not miss such blocks.
PRODUCED_BLOCKS_REQUERY_MARGIN: Final = HOUR_IN_SECONDS


def _proposal_block_number(value: object) -> int | None:
    """Only bind positive SQLite integers. Report invalid entries in proposal order so
    a bad block doesn't discard earlier valid proposals in the batch.
    """
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,19}', value):
        value = int(value)
    return value if type(value) is int and 0 < value < 2**63 else None


def _proposal_validator_index(entry: object) -> int | None:
    if (
        isinstance(entry, dict) and
        isinstance(validator := entry.get('validator'), dict) and
        type(index := validator.get('index')) is int and
        0 <= index < 2**63
    ):
        return index

    return None


def _optional_object(data: dict[str, Any], key: str) -> dict[str, Any]:
    """Absent and null reward sections are optional, other non-objects are malformed."""
    if (value := data.get(key)) is None:
        return {}
    if not isinstance(value, dict):
        raise DeserializationError(f'Expected an object for {key}')

    return value


def _fee_recipient(value: object) -> ChecksumEvmAddress | None:
    if isinstance(value, str):
        try:
            return deserialize_evm_address(value)
        except DeserializationError:
            pass  # The other endpoint may still supply a valid address.

    return None


def _block_rewards(
        rewards: dict[str, Any],
) -> tuple[FVal, FVal, ChecksumEvmAddress | None]:
    """Deserialize execution and MEV rewards. A nonzero MEV reward needs a recipient."""
    priority_fees = _optional_object(rewards, 'priority_fees')
    mev = _optional_object(rewards, 'mev')
    block_reward = from_wei(deserialize_fval(
        priority_fees.get(
            'amount',
            rewards.get('execution_layer_reward', rewards.get('total', 0)),
        ),
        'block_reward',
        'beaconcha.in produced blocks',
    ))
    mev_reward = from_wei(deserialize_fval(
        mev.get('amount', rewards.get('mev_reward', rewards.get('relay_reward', 0))),
        'mev_reward',
        'beaconcha.in produced blocks',
    ))
    if rewards.get('relay') is not None:
        address = _optional_object(rewards, 'relay').get('producer_fee_recipient')
    else:
        address = _optional_object(mev, 'recipient').get('address')

    if address is None and mev_reward == ZERO:
        return block_reward, mev_reward, None

    if (recipient := _fee_recipient(address)) is None:
        raise DeserializationError('Missing or invalid MEV recipient')

    return block_reward, mev_reward, recipient


@dataclass(frozen=True)
class BeaconChainQueryResponse:
    data: list[dict[str, Any]] | dict[str, Any]
    next_cursor: str | None


class BeaconChain(ExternalServiceWithRecommendedApiKey):
    """BeaconChain handler https://docs.beaconcha.in/api/overview"""

    def __init__(self, database: DBHandler, msg_aggregator: MessagesAggregator) -> None:
        super().__init__(database=database, service_name=ExternalService.BEACONCHAIN)
        self.msg_aggregator = msg_aggregator
        self.session = create_session()
        set_user_agent(self.session)
        self.url = f'{BEACONCHAIN_ROOT_URL}/api/v2/ethereum/'
        self.produced_blocks_lock = Lock()
        self.ratelimited_until = Timestamp(0)
        self.validator_query_chunk_size: int = self._get_cached_validator_query_limit()

    def _query_with_paging(
            self,
            endpoint: BeaconChainEndpoint,
            data: dict[str, Any] | None = None,
    ) -> BeaconChainQueryResponse:
        """
        May raise:
        - RemoteError due to problems querying beaconcha.in API
        """
        if self.is_rate_limited():
            log.error(
                f'Beaconcha.in is rate limited until {self.ratelimited_until} when processing '
                f'{endpoint=} with {data=}',
            )
            raise RemoteError(
                'Beaconcha.in is rate limited until '
                f'{timestamp_to_iso8601(self.ratelimited_until)}. Check logs for more details',
                cause=FailureCause.RATE_LIMITED,
            )

        query_str = f'{self.url}{endpoint}'

        if (api_key := self._get_api_key()) is None:
            log.warning('Missing beaconcha.in api key.')
            raise APIKeyNotAvailable(f'Querying {query_str} failed due to missing API key')

        if data is None:
            data = {}
        data['chain'] = 'mainnet'

        times = CachedSettings().get_query_retry_limit()
        retries_num = times
        timeout = (CachedSettings().get_timeout_tuple()[0], BEACONCHAIN_READ_TIMEOUT)
        backoff_in_seconds = 10
        log.debug(f'Querying beaconcha.in API for {query_str} with {data=}')
        while True:
            try:
                response = self.session.request(
                    method='POST',
                    url=query_str,
                    json=data,
                    headers={'Authorization': f'Bearer {api_key}'},
                    timeout=timeout,
                )
            except requests.exceptions.RequestException as e:
                raise RemoteError(
                    f'Querying {query_str} failed due to {e!s}',
                    cause=FailureCause.NETWORK,
                ) from e

            if response.status_code == 429:
                if all(response.headers.get(header) == '0' for header in (
                    'x-ratelimit-limit-second',
                    'x-ratelimit-limit-minute',
                    'x-ratelimit-limit-hour',
                    'x-ratelimit-limit-day',
                    'x-ratelimit-limit-month',
                )):
                    self.db.delete_external_service_credentials([ExternalService.BEACONCHAIN])
                    self.api_key = None
                    self.last_ts = Timestamp(0)
                    self.msg_aggregator.add_warning(
                        'The beaconcha.in API key is no longer active and was removed.',
                        classification=AuthFailure(
                            service=ExternalService.BEACONCHAIN.serialize(),
                            account=None,
                        ),
                    )
                    raise APIKeyNotAvailable('Beaconcha.in API key is no longer active')

                rate_limit_info = (
                    f"limit: {response.headers.get('ratelimit-limit', 'unknown')}, "
                    f"remaining: {response.headers.get('ratelimit-remaining', 'unknown')}, "
                    f"window: {response.headers.get('ratelimit-window', 'unknown')}, "
                    f"bucket: {response.headers.get('ratelimit-bucket', 'unknown')}"
                )
                if times == 0:
                    msg = (
                        f'Beaconchain API request {response.url} failed '
                        f'with HTTP status code {response.status_code} and text '
                        f'{response.text} after {retries_num} retries. Rate limit info: '
                        f'{rate_limit_info}'
                    )
                    log.debug(msg)
                    raise RemoteError(msg, cause=FailureCause.RATE_LIMITED)

                retry_after = response.headers.get('ratelimit-reset') or response.headers.get('retry-after')  # noqa: E501
                if retry_after is not None:
                    retry_after_secs = int(retry_after)
                    if retry_after_secs > MAX_WAIT_SECS:
                        msg = (
                            f'Beaconcha.in is rate limited when processing API request '
                            f'{response.url}. Would need to wait for {retry_after} seconds '
                            f'which is more than the wait limit of {MAX_WAIT_SECS} seconds. '
                            f'Bailing out. Rate limit info: {rate_limit_info}'
                        )
                        log.debug(msg)
                        self.ratelimited_until = Timestamp(ts_now() + retry_after_secs)
                        raise RemoteError(msg, cause=FailureCause.RATE_LIMITED)
                    # else
                    sleep_seconds = retry_after_secs
                else:
                    # Rate limited. Try incremental backoff since ratelimit-reset header is missing
                    sleep_seconds = backoff_in_seconds * (retries_num - times + 1)
                times -= 1
                log.debug(
                    f'Beaconcha.in is rate limited for API request {response.url}. Sleeping '
                    f'for {sleep_seconds}. We have {times} tries left. Rate limit info: '
                    f'{rate_limit_info}',
                )
                if (rate_limit_listener := BEACONCHAIN_RATE_LIMIT_LISTENER.get()) is not None:
                    rate_limit_listener(sleep_seconds)
                cancellable_sleep(sleep_seconds)
                if rate_limit_listener is not None:
                    # clear the wait now: the next progress frame may be many requests away
                    rate_limit_listener(None)
                continue
            # else
            break

        if response.status_code != 200:
            if response.status_code == 403:
                log.debug(
                    f'Beaconcha.in API returned HTTP 403 for {endpoint=}. '
                    f'This may indicate a validator query limit error. '
                    f'Response text: {response.text}',
                )
            raise RemoteError(
                f'Beaconchain API request {response.url} failed '
                f'with HTTP status code {response.status_code} and text '
                f'{response.text}',
                cause=cause_for_status(response.status_code),
            )

        try:
            json_ret = jsonloads_dict(response.text)
        except JSONDecodeError as e:
            raise RemoteError(
                f'Beaconchain API returned invalid JSON response: {response.text}',
                cause=FailureCause.BAD_DATA,
            ) from e

        if 'data' not in json_ret:
            raise RemoteError(
                f'Beaconchain API did not contain a data key. Response: {json_ret}',
                cause=FailureCause.BAD_DATA,
            )

        paging = json_ret.get('paging', {})
        return BeaconChainQueryResponse(
            data=json_ret['data'],
            next_cursor=paging.get('next_cursor') or None if isinstance(paging, dict) else None,
        )

    def has_api_key(self) -> bool:
        return ExternalServiceWithApiKey._get_api_key(self) is not None

    def is_rate_limited(self) -> bool:
        return self.ratelimited_until > ts_now()

    def _get_cached_validator_query_limit(self) -> int:
        """Read cached beaconcha.in validator query limit for the current API key."""
        api_key = ExternalServiceWithApiKey._get_api_key(self)
        if api_key is None:
            return DEFAULT_BEACONCHAIN_API_VALIDATOR_CHUNK_SIZE

        with self.db.conn.read_ctx() as cursor:
            cache = self.db.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.BEACONCHAIN_VALIDATOR_QUERY_LIMIT,
            )
        if not isinstance(cache, str):
            return DEFAULT_BEACONCHAIN_API_VALIDATOR_CHUNK_SIZE

        try:
            data = jsonloads_dict(cache)
            limit = int(data['limit'])
            timestamp = Timestamp(int(data['timestamp']))
        except (KeyError, TypeError, ValueError, JSONDecodeError) as e:
            log.warning(f'Ignoring invalid beaconcha.in validator limit cache: {cache}. {e!s}')
            return DEFAULT_BEACONCHAIN_API_VALIDATOR_CHUNK_SIZE

        if (
                data.get('api_key') != api_key or
                ts_now() - timestamp > BEACONCHAIN_VALIDATOR_LIMIT_CACHE_TTL or
                limit <= 0
        ):
            return DEFAULT_BEACONCHAIN_API_VALIDATOR_CHUNK_SIZE

        return min(limit, DEFAULT_BEACONCHAIN_API_VALIDATOR_CHUNK_SIZE)

    def _maybe_update_validator_query_limit(self, error: RemoteError) -> bool:
        """Detect and cache validator query limit for the current API key from errors."""
        if (
            BEACONCHAIN_VALIDATOR_LIMIT_RE.search(str(error)) is None or
            self.validator_query_chunk_size <= BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE
        ):
            return False

        log.debug(
            f'Detected beaconcha.in validator query limit error. '
            f'Adjusting chunk size from {self.validator_query_chunk_size} '
            f'to {BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE}. Error: {error!s}',
        )
        self.validator_query_chunk_size = BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE
        if (api_key := self._get_api_key()) is not None:
            with self.db.user_write() as write_cursor:
                self.db.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.BEACONCHAIN_VALIDATOR_QUERY_LIMIT,
                    value=json.dumps({
                        'api_key': api_key,
                        'limit': BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE,
                        'timestamp': ts_now(),
                    }),
                )
        return True

    def _query_chunked_endpoint_with_size(
            self,
            indices_or_pubkeys: Sequence[int | Eth2PubKey],
            endpoint: BeaconChainValidatorEndpoint,
            chunk_size: int,
    ) -> list[dict[str, Any]]:
        """Query a validator endpoint by splitting identifiers using the given chunk size.

        The chunk size is explicit so callers can first try the standard beaconcha.in limit and,
        after detecting a legacy/free-tier key, retry once with the known free-tier size.
        """
        data: list[dict[str, Any]] = []
        for chunk in calculate_query_chunks(
            indices_or_pubkeys=indices_or_pubkeys,
            chunk_size=chunk_size,
        ):
            result = self._query_with_paging(
                endpoint=endpoint,
                data={'validator': {'validator_identifiers': list(chunk)}},
            ).data
            if isinstance(result, list):
                data.extend(result)
            else:
                data.append(result)

        return data

    def _query_chunked_endpoint(
            self,
            indices_or_pubkeys: Sequence[int | Eth2PubKey],
            endpoint: BeaconChainValidatorEndpoint,
    ) -> list[dict[str, Any]]:
        try:
            return self._query_chunked_endpoint_with_size(
                indices_or_pubkeys=indices_or_pubkeys,
                endpoint=endpoint,
                chunk_size=self.validator_query_chunk_size,
            )
        except RemoteError as e:  # handle possible chunk size errors returned by beaconchain
            if not self._maybe_update_validator_query_limit(e):
                raise

        log.debug(
            f'Retrying beaconcha.in {endpoint} query with adjusted chunk size '
            f'{BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE} for '
            f'{len(indices_or_pubkeys)} validators',
        )
        return self._query_chunked_endpoint_with_size(  # retry once with the adjusted free size
            indices_or_pubkeys=indices_or_pubkeys,
            endpoint=endpoint,
            chunk_size=BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE,
        )

    def _query_cursor_paginated_chunk(
            self,
            chunk: Sequence[int],
            endpoint: BeaconChainValidatorEndpoint,
            page_size: int,
            query_range: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        data: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            request_data: dict[str, Any] = {
                'validator': {'validator_identifiers': list(chunk)},
                'cursor': cursor or '',
                'page_size': page_size,
            }
            if query_range is not None:
                request_data['range'] = query_range

            response = self._query_with_paging(endpoint=endpoint, data=request_data)
            result = response.data
            if not isinstance(result, list):
                raise RemoteError(
                    f'Expected a list from beaconcha.in {endpoint}',
                    cause=FailureCause.BAD_DATA,
                )

            data.extend(result)
            if (cursor := response.next_cursor) in (None, ''):
                break

        return data

    def _query_chunked_endpoint_with_cursor_pagination_with_size(
            self,
            indices: list[int],
            endpoint: BeaconChainValidatorEndpoint,
            page_size: int,
            chunk_size: int,
            query_range: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        data: list[dict[str, Any]] = []
        for chunk in calculate_query_chunks(indices_or_pubkeys=indices, chunk_size=chunk_size):
            data.extend(self._query_cursor_paginated_chunk(
                chunk=chunk,  # type: ignore[arg-type]  # chunk has the same type as indices
                endpoint=endpoint,
                page_size=page_size,
                query_range=query_range,
            ))

        return data

    def _query_chunked_endpoint_with_cursor_pagination(
            self,
            indices: list[int],
            endpoint: BeaconChainValidatorEndpoint,
            page_size: int,
            query_range: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Queries chunked endpoints with cursor pagination in beaconchain.

        `query_range` is the endpoint's optional `range` filter. Without it the whole
        available history of the validators is returned.
        """
        try:
            return self._query_chunked_endpoint_with_cursor_pagination_with_size(
                indices=indices,
                endpoint=endpoint,
                page_size=page_size,
                chunk_size=self.validator_query_chunk_size,
                query_range=query_range,
            )
        except RemoteError as e:
            if not self._maybe_update_validator_query_limit(e):
                raise

        log.debug(
            f'Retrying beaconcha.in {endpoint} cursor-paginated query with adjusted '
            f'chunk size {BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE} for '
            f'{len(indices)} validators',
        )
        return self._query_chunked_endpoint_with_cursor_pagination_with_size(
            indices=indices,
            endpoint=endpoint,
            page_size=page_size,
            chunk_size=BEACONCHAIN_FREE_VALIDATOR_CHUNK_SIZE,
            query_range=query_range,
        )

    @staticmethod
    def _normalize_validator_entry(entry: dict[str, Any]) -> dict[str, Any]:
        """Convert beaconcha.in V2 validator shape to the V1-like shape used internally."""
        validator = entry['validator']
        life_cycle_epochs = entry.get('life_cycle_epochs', {})
        balances = entry.get('balances', {})
        withdrawal_credentials = entry.get('withdrawal_credentials', {})
        withdrawal_credential = withdrawal_credentials.get('credential', '')
        if (
                (prefix := withdrawal_credentials.get('prefix')) is not None and
                not withdrawal_credential.startswith(prefix)
        ):
            withdrawal_credential = f'{prefix}{withdrawal_credential.removeprefix("0x")}'

        return {
            'activationeligibilityepoch': life_cycle_epochs.get('activation_eligibility', 0),
            'activationepoch': life_cycle_epochs.get('activation', 0),
            'balance': convert_to_int(from_wei(deserialize_fval(
                balances.get('current', 0),
                'balance',
                'beaconcha.in validator',
            )) / from_gwei(1)),
            'effectivebalance': convert_to_int(from_wei(deserialize_fval(
                balances.get('effective', 0),
                'effective balance',
                'beaconcha.in validator',
            )) / from_gwei(1)),
            'exitepoch': life_cycle_epochs.get('exit') or BEACONCHAIN_MAX_EPOCH,
            'lastattestationslot': 0,
            'name': '',
            'pubkey': validator['public_key'],
            'slashed': entry.get('slashed', False),
            'status': entry.get('status', ''),
            'validatorindex': validator['index'],
            'withdrawableepoch': life_cycle_epochs.get('withdrawable') or BEACONCHAIN_MAX_EPOCH,
            'withdrawalcredentials': withdrawal_credential,
            'total_withdrawals': 0,
        }

    def _query_block_data(self, block_number: int) -> dict[str, Any]:
        return self._query_with_paging(
            endpoint='block',
            data={'block': {'number': block_number}},
        ).data  # type: ignore[return-value]  # endpoint returns an object

    def _query_block_rewards(self, block_number: int) -> dict[str, Any]:
        return self._query_with_paging(
            endpoint='block/rewards',
            data={'block': {'number': block_number}},
        ).data  # type: ignore[return-value]  # endpoint returns an object

    def get_validator_data(
            self,
            indices_or_pubkeys: Sequence[int | Eth2PubKey],
    ) -> list[dict[str, Any]]:
        """Returns data for the given validators

        Essentially calls:
        https://docs.beaconcha.in/api-reference/ethereum/validators

        May raise:
        - RemoteError if there is problems querying Beaconcha.in
        """
        return [
            self._normalize_validator_entry(entry)
            for entry in self._query_chunked_endpoint(
                indices_or_pubkeys=indices_or_pubkeys,
                endpoint='validators',
            )
        ]

    def _get_validators_to_query_for_blocks(
            self,
            where: str,
            bindings: tuple[int] | None = None,
    ) -> list[int]:
        """Get a list of indices for validators that need to be queried for produced blocks.
        Args:
            `where`: SQL where clause to filter the validators
            `bindings`: Query bindings needed by the where clause
        """
        with self.db.conn.read_ctx() as cursor:
            key_name = DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS.value[0][:30]
            cursor.execute(
                'SELECT ev.validator_index FROM eth2_validators ev '
                f"LEFT JOIN key_value_cache kv ON kv.name = '{key_name}' || ev.validator_index "
                f'{where} ORDER BY ev.validator_index',
                bindings or (),
            )
            return [row[0] for row in cursor]

    def get_validators_to_query_for_blocks(self) -> list[int]:
        """Get indices of validators that are either active, exited but never queried,
        or exited and queried but exited timestamp is after last query timestamp.
        """
        return self._get_validators_to_query_for_blocks(
            where='WHERE kv.name IS NULL OR ev.exited_timestamp IS NULL OR ev.exited_timestamp > kv.value',  # noqa: E501
        )

    def get_outdated_validators_to_query_for_blocks(self) -> list[int]:
        """Get indices of validators that have not already been queried for blocks
        within the last day, and that are either active, exited but never queried,
        or exited and queried but exited timestamp is after last query timestamp.
        """
        return self._get_validators_to_query_for_blocks(
            where='WHERE kv.name IS NULL OR (kv.value <= ? AND (ev.exited_timestamp IS NULL OR ev.exited_timestamp > kv.value))',  # noqa: E501
            bindings=(ts_now() - DAY_IN_SECONDS,),
        )

    def get_and_store_produced_blocks(
            self,
            indices: list[int],
            update_cache: bool = True,
    ) -> None:
        with self.produced_blocks_lock:
            self._get_and_store_produced_blocks(indices=indices, update_cache=update_cache)

    @staticmethod
    def _entries_with_validator_progress(
            data: list[dict[str, Any]],
            validators: list[int | None],
            indices: list[int],
            progress: StakingEventsProgress | None,
    ) -> Iterator[tuple[dict[str, Any], int]]:
        """Validate proposals in order so an invalid entry cannot discard earlier events.
        A validator counts as processed once its last entry is, or right away if absent.
        """
        last_entry_of: dict[int | None, int] = {}
        if progress is not None:
            last_entry_of = {index: idx for idx, index in enumerate(validators)}
            progress.advance(len(set(indices) - last_entry_of.keys()))

        for idx, (entry, index) in enumerate(zip(data, validators, strict=True)):
            if index is None:
                raise RemoteError(
                    f'Invalid beaconcha.in proposal or validator at position {idx}',
                    cause=FailureCause.BAD_DATA,
                )

            yield entry, index
            if progress is not None and last_entry_of[index] == idx:
                progress.advance()

    def _produced_blocks_query_groups(
            self,
            indices: list[int],
            update_cache: bool,
    ) -> list[tuple[Timestamp | None, list[int]]]:
        """Split validators by where their produced blocks query has to start.

        Returns (start timestamp, indices) pairs. A start of None means the whole history:
        used for validators never queried before, and for every validator when `update_cache`
        is False since that refetches history. The rest only need what came after the
        earliest of their last queries, minus PRODUCED_BLOCKS_REQUERY_MARGIN.
        """
        if update_cache is False:
            return [(None, indices)]

        never_queried, queried, earliest_query_ts = [], [], None
        with self.db.conn.read_ctx() as cursor:
            for index in indices:
                if (last_query_ts := self.db.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS,
                    index=index,
                )) is None:
                    never_queried.append(index)
                    continue

                queried.append(index)
                if earliest_query_ts is None or last_query_ts < earliest_query_ts:
                    earliest_query_ts = last_query_ts

        groups: list[tuple[Timestamp | None, list[int]]] = []
        if len(never_queried) != 0:
            groups.append((None, never_queried))
        if earliest_query_ts is not None:
            groups.append((
                Timestamp(max(0, earliest_query_ts - PRODUCED_BLOCKS_REQUERY_MARGIN)),
                queried,
            ))
        return groups

    def _produced_block_metadata(
            self,
            block_number: int,
            slot: object,
            rewards: dict[str, Any],
    ) -> tuple[TimestampMS, ChecksumEvmAddress]:
        """Use the fixed post-merge slot time only when rewards corroborate it or omit
        the slot. Otherwise fetch the execution block once for both fields.
        """
        if not isinstance(rewards, dict):
            raise DeserializationError('Expected a rewards object')

        execution = _optional_object(rewards, 'execution_reference')
        if 'block' in execution and _proposal_block_number(execution['block']) != block_number:
            raise DeserializationError(f"Unexpected rewards block {execution['block']!r}")

        recipient = _fee_recipient(rewards.get('fee_recipient'))
        priority_recipient = _optional_object(rewards, 'priority_fees').get('recipient')
        if isinstance(priority_recipient, dict) and 'address' in priority_recipient:
            priority_address = _fee_recipient(priority_recipient['address'])
            if 'fee_recipient' not in rewards:
                recipient = priority_address
            elif priority_address != recipient:
                recipient = None  # Both supplied addresses must be valid and agree.
        elif priority_recipient is not None and not isinstance(priority_recipient, dict):
            recipient = None

        reward_slot = _optional_object(rewards, 'consensus_reference').get('slot')
        now = ts_now()
        if (
            recipient is not None and
            type(slot) is int and
            (reward_slot is None or (type(reward_slot) is int and reward_slot == slot))
        ):
            slot_timestamp = Timestamp(ETH2_GENESIS_TIMESTAMP + slot * SECONDS_PER_SLOT)
            if ETH2_MERGE_TIMESTAMP <= slot_timestamp <= now:
                return ts_sec_to_ms(slot_timestamp), recipient

        block = self._query_block_data(block_number)
        if not isinstance(block, dict):
            raise DeserializationError('Expected a block metadata object')
        if 'block' in block and _proposal_block_number(block['block']) != block_number:
            raise DeserializationError(f"Unexpected metadata block {block['block']!r}")

        timestamp = block.get('timestamp')
        if type(timestamp) is not int or not ETH2_MERGE_TIMESTAMP <= timestamp <= now:
            raise DeserializationError(f'Invalid timestamp {timestamp!r}')

        recipient = _fee_recipient(block.get('fee_recipient')) or recipient
        if recipient is None:
            raise DeserializationError('Missing or invalid fee recipient')

        return ts_sec_to_ms(Timestamp(timestamp)), recipient

    def _get_and_store_produced_blocks(
            self,
            indices: list[int],
            update_cache: bool = True,
            progress: StakingEventsProgress | None = None,
    ) -> None:
        """Get blocks produced by a set of validator indices/pubkeys and store the
        data in the DB.

        https://docs.beaconcha.in/api-reference/ethereum/validators/proposal-slots
        https://docs.beaconcha.in/api-reference/ethereum/block/rewards

        Queries in chunks of 100 due to api limitations
        Saves them in the DB if they are not already saved.

        - The fee_recipient is the address that receives the block reward.
        - The block reward is the actual block reward that goes to the fee recipient.
        - The producer_fee_recipient can be missing. This only exists if the block is
        produced via a relay and is the "reported" recipient of the mev reward by
        the relay. Reported is important here and relays can lie and also make mistakes.
        - The mev_reward can be ZERO and it's what goes to the producer_fee_recipient as reported
        by the relay. It can also be wrong due to misreporting by the relay. Beaconchain
        can also tell us there is relay data but that relay data just saying recipient
        is same as producer and same amount, meaning no extra MEV reward.

        If `update_cache` is True (default), only proposals since each validator's last query
        are requested and LAST_PRODUCED_BLOCKS_QUERY_TS is updated for each validator. Set to
        False when refetching historical data: the whole history is queried and the normal
        periodic query schedule is not affected.

        `progress`, if given, is advanced as each validator's proposals are processed.

        May raise:
        - RemoteError due to problems querying beaconcha.in API
        """
        data: list[dict[str, Any]] = []
        query_ts = ts_now()
        for start_ts, group_indices in self._produced_blocks_query_groups(indices, update_cache):
            data.extend(self._query_chunked_endpoint_with_cursor_pagination(
                indices=group_indices,
                endpoint='validators/proposal-slots',
                page_size=10,
                query_range=None if start_ts is None else {  # beaconcha.in rejects start > end
                    'timestamp': {'start': min(start_ts, query_ts), 'end': query_ts},
                },
            ))

        dbevents = DBHistoryEvents(self.db)
        with self.db.conn.read_ctx() as cursor:
            ethereum_tracked_accounts = self.db.get_blockchain_accounts(cursor).get(SupportedBlockchain.ETHEREUM)  # noqa: E501
        try:
            block_numbers: list[int | None] = []
            slots: dict[int, int | None] = {}
            blocks_by_slot: dict[int, int] = {}
            proposers: dict[int, int | None] = {}
            validators = [_proposal_validator_index(entry) for entry in data]
            for entry, validator in zip(data, validators, strict=True):
                number = _proposal_block_number(entry.get('block')) if isinstance(entry, dict) else None  # noqa: E501
                block_numbers.append(number)
                if number is None:
                    continue

                if proposers.setdefault(number, validator) != validator:
                    proposers[number] = None  # Block metadata cannot resolve a disputed proposer.

                slot = entry.get('slot')
                if type(slot) is not int:
                    slots[number] = None
                elif (other_number := blocks_by_slot.setdefault(slot, number)) != number:
                    slots[other_number] = slots[number] = None
                elif slots.setdefault(number, slot) != slot:
                    slots[number] = None  # No later duplicate can restore a disputed slot.

            with self.db.conn.read_ctx() as cursor:
                known_blocks = {
                    row[0] for chunk, placeholders in get_query_chunks(data=list(slots))
                    for row in cursor.execute(
                        f'SELECT is_exit_or_blocknumber FROM eth_staking_events_info '
                        f'WHERE is_exit_or_blocknumber IN ({placeholders})',
                        chunk,
                    )
                }

            for (entry, proposer_index), blocknumber in zip(
                    self._entries_with_validator_progress(data, validators, indices, progress),
                    block_numbers,
                    strict=True,
            ):
                if blocknumber is None:
                    if entry.get('block') is None:  # missed proposal
                        continue

                    raise RemoteError(
                        f"Invalid beaconcha.in block number {entry['block']!r} for "
                        f'validator {proposer_index}',
                        cause=FailureCause.BAD_DATA,
                    )

                if blocknumber in known_blocks:
                    continue

                if proposers[blocknumber] is None:
                    raise RemoteError(
                        f'Conflicting beaconcha.in proposers for block {blocknumber}',
                        cause=FailureCause.BAD_DATA,
                    )

                rewards_data = self._query_block_rewards(blocknumber)
                try:
                    timestamp, fee_recipient = self._produced_block_metadata(
                        block_number=blocknumber,
                        slot=slots[blocknumber],
                        rewards=rewards_data,
                    )
                    block_reward, mev_reward, producer_fee_recipient = _block_rewards(rewards_data)
                except DeserializationError as e:
                    raise RemoteError(
                        f'Invalid beaconcha.in data for block {blocknumber}: {e!s}',
                        cause=FailureCause.BAD_DATA,
                    ) from e

                block_event = EthBlockEvent(
                    validator_index=proposer_index,
                    timestamp=timestamp,
                    amount=block_reward,
                    fee_recipient=fee_recipient,
                    fee_recipient_tracked=fee_recipient in ethereum_tracked_accounts,
                    block_number=blocknumber,
                    is_mev_reward=False,
                )
                mev_event = None
                if producer_fee_recipient is not None and not (producer_fee_recipient == fee_recipient and mev_reward == block_reward):  # beaconchain can report mev + relay even if just relayer is used but no extra tx is made # noqa: E501
                    mev_event = EthBlockEvent(
                        validator_index=proposer_index,
                        timestamp=timestamp,
                        amount=mev_reward,
                        fee_recipient=producer_fee_recipient,
                        fee_recipient_tracked=producer_fee_recipient in ethereum_tracked_accounts,
                        block_number=blocknumber,
                        is_mev_reward=True,
                    )
                with self.db.user_write() as write_cursor:
                    dbevents.add_history_event(write_cursor=write_cursor, event=block_event)
                    if mev_event is not None:
                        dbevents.add_history_event(write_cursor=write_cursor, event=mev_event)

                known_blocks.add(blocknumber)

            if update_cache:
                with self.db.user_write() as write_cursor:
                    for index in indices:
                        self.db.set_dynamic_cache(
                            write_cursor=write_cursor,
                            name=DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS,
                            value=query_ts,
                            index=index,
                        )

        except KeyError as e:  # raising and not continuing since if 1 key missing something is off
            raise RemoteError(
                f'Beaconcha.in produced blocks response error. Missing key entry {e!s}',
                cause=FailureCause.BAD_DATA,
            ) from e

    def get_eth1_address_validators(self, address: ChecksumEvmAddress) -> list[ValidatorID]:
        """Get a list of Validators that are associated with the given eth1 address.

        Each entry is a tuple of (optional) validator index and pubkey.

        Index is not returned if the validator has not yet been seen by the Consensus layer

        May raise:
        - RemoteError due to problems querying beaconcha.in API
        """
        result = self._query_with_paging(
            endpoint='validators',
            data={'validator': {'deposit_address': address}},
        ).data
        if isinstance(result, list):
            data = result
        else:
            data = [result]

        try:
            validators = [
                ValidatorID(
                    index=x['validator']['index'],
                    public_key=x['validator']['public_key'],
                ) for x in data
            ]
        except KeyError as e:
            raise RemoteError(
                f'Beaconcha.in eth1 response processing error. Missing key entry {e!s}',
                cause=FailureCause.BAD_DATA,
            ) from e
        return validators
