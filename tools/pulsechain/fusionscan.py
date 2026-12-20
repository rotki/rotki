"""Experimental, single-address history adapter. Never registered in the application."""

from typing import TYPE_CHECKING, Any, Final, Literal, Never

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    ChainNotSupported,
    RecoverableRemoteError,
    RemoteError,
    RequestTooLargeError,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.etherscan_like import EtherscanLikeApi, TokenTransferAction
from rotkehlchen.types import (
    SUPPORTED_CHAIN_IDS,
    ApiKey,
    ChainID,
    Timestamp,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.rate_limiter import TokenBucket

if TYPE_CHECKING:
    from collections.abc import Iterator

    from requests import Response

    from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2ChainIdsWithL1FeesType
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash

FIRST_BLOCK: Final = 17233001
FIRST_TS: Final = 1683786195
TIMEOUT: Final = 'Query Timeout occured. Please select a smaller result dataset'
MAX_PAGES: Final = 24
MAX_SPLITS: Final = 4
ACCOUNT_ACTIONS: Final = ('txlist', 'txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx')


def invalid(reason: str) -> RemoteError:
    return RemoteError(f'FusionScan: {reason}', cause=FailureCause.BAD_DATA)


class FusionScan(EtherscanLikeApi):
    strict_account_pages = True

    def __init__(self, database: DBHandler) -> None:
        super().__init__(
            database=database,
            msg_aggregator=database.msg_aggregator,
            name='FusionScan',
            pagination_limit=1000,
            default_api_key=ApiKey(''),
            rate_limiter=TokenBucket(rps=2, capacity=2),
        )
        self.splits = 0

    @staticmethod
    def _get_url(chain_id: ChainID) -> str:
        if chain_id != ChainID.PULSECHAIN:
            raise ChainNotSupported('FusionScan is restricted to PulseChain')
        return 'https://scan.pulsefusion.io/api'

    def _get_api_key_for_chain(self, chain_id: ChainID) -> None:
        return None

    @staticmethod
    def _build_query_params(
            module: str,
            action: str,
            api_key: ApiKey,
            chain_id: ChainID,
    ) -> dict[str, str]:
        return {'module': module, 'action': action}

    def get_l1_fee(
            self,
            chain_id: L2ChainIdsWithL1FeesType,
            account: ChecksumEvmAddress,
            tx_hash: EVMTxHash,
            block_number: int,
    ) -> Never:
        raise NotImplementedError('PulseChain has no separate L1 fee')

    def has_activity(self, chain_id: SUPPORTED_CHAIN_IDS, account: ChecksumEvmAddress) -> Never:
        raise NotImplementedError('Automatic account detection is disabled')

    def get_blocknumber_by_time(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            ts: Timestamp,
            closest: Literal['before', 'after'] = 'before',
    ) -> int:
        if closest != 'before':
            raise invalid('only inclusive upper bounds are supported')
        if ts < FIRST_TS:
            return FIRST_BLOCK - 1
        block = self._query(
            chain_id=chain_id,
            module='block',
            action='getblocknobytime',
            options={'timestamp': ts, 'closest': closest},
        )
        if not isinstance(block, str) or not block.isdecimal() or int(block) < FIRST_BLOCK:
            raise invalid('unexpected block for timestamp')
        return int(block)

    def _additional_json_response_handling(
            self,
            action: str,
            chain_id: ChainID,
            response: Response,
            json_ret: dict[str, Any],
            result: Any,
            current_backoff: int,
    ) -> bool:
        if 'error' in json_ret or ('coverage' in json_ret and (
                not isinstance(json_ret['coverage'], dict) or
                json_ret['coverage'].get('complete') is not True
        )):
            raise invalid('partial result')
        if action == 'eth_getBlockByNumber':
            if not isinstance(result, dict):
                raise invalid('missing block header')
            return False

        status, message = json_ret.get('status'), json_ret.get('message')
        if (
            status == '0'
            and message == 'NOTOK'
            and result == TIMEOUT
            and action in ACCOUNT_ACTIONS
        ):
            if self.splits >= MAX_SPLITS:
                raise RecoverableRemoteError('FusionScan split limit', cause=FailureCause.NETWORK)
            self.splits += 1
            raise RequestTooLargeError(TIMEOUT)

        if (
            action in ACCOUNT_ACTIONS and status == '0' and
            message == 'No transactions found' and result == []
        ):
            return False
        if (
            status != '1'
            or message != 'OK'
            or (action != 'getblocknobytime' and (not isinstance(result, list) or not result))
        ):
            raise invalid(f'unexpected {action} response')
        return False

    def _account_pages(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            action: Literal['txlist', 'txlistinternal'] | TokenTransferAction,
            options: dict[str, Any],
    ) -> Iterator[list[dict[str, Any]]]:
        if not {'address', 'startblock', 'endblock'} <= options.keys():
            raise invalid('only bounded account queries are supported')
        options['startblock'] = str(max(FIRST_BLOCK, int(options['startblock'])))
        if int(options['endblock']) < FIRST_BLOCK:
            return

        limit = 100 if action == 'txlistinternal' and self.splits else self.pagination_limit
        options.update(page='1', offset=str(limit))
        last_height, previous_ts = FIRST_BLOCK - 1, FIRST_TS - 1
        pending: set[tuple[str, ...]] = set()
        end = int(options['endblock'])
        try:
            for page, rows in enumerate(super()._account_pages(chain_id, action, options), 1):
                if page > MAX_PAGES or len(rows) > limit:
                    raise invalid('page budget or page size exceeded')
                # The inherited cursor restarts at the last block. Never checkpoint part of it.
                boundary = int(rows[-1]['blockNumber']) if len(rows) == limit else None
                if boundary is not None and boundary <= int(options['startblock']):
                    raise invalid('saturated block or stalled pagination')
                previous_block = int(options['startblock'])
                deferred: set[tuple[str, ...]] = set()
                paths: dict[tuple[str, int], dict[str, Any]] = {}
                accepted = []
                for row in rows:
                    number, ts = int(row['blockNumber']), int(row['timeStamp'])
                    if not previous_block <= number <= end:
                        raise invalid('out of order or out of range')
                    if (number == last_height and ts != previous_ts) or (
                        number > last_height and ts <= previous_ts
                    ):
                        raise invalid('inconsistent block timestamps')
                    previous_block = number
                    if len(deserialize_evm_tx_hash(row['hash'])) != 32:
                        raise invalid('invalid transaction hash length')
                    identity = tuple(row.get(k, '') for k in (
                        'blockNumber', 'hash', 'traceId', 'logIndex', 'batchIndex',
                    ))
                    pending.discard(identity)
                    if number == boundary:
                        deferred.add(identity)
                        continue
                    last_height, previous_ts = number, ts
                    if action == 'txlistinternal':
                        if row['isError'] == '1':
                            continue
                        if (
                            row['isError'] != '0' or row.get('errCode') or
                            row['type'] != 'call' or row.get('callType', 'call') != 'call'
                        ):
                            raise invalid('ambiguous internal transfer')
                        path = row['traceId']
                        key = (row['hash'], int(path))
                        if paths.get(key) == row:
                            continue
                        if not 0 <= key[1] < 2**63 or key in paths:
                            raise invalid('ambiguous trace path')
                        paths[key] = row
                    accepted.append(row)
                if pending:
                    raise invalid('lost rows at page boundary')
                pending = deferred
                if accepted:
                    yield accepted
            if pending:
                raise invalid('empty continuation after a full page')
        except (DeserializationError, TypeError, KeyError, ValueError, OverflowError) as e:
            raise invalid('malformed account row') from e
