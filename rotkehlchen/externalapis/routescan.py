from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import ChainNotSupported, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.etherscan_like import EtherscanLikeApi
from rotkehlchen.externalapis.indexer_limits import IndexerRateLimiter, IndexerRetry
from rotkehlchen.externalapis.interface import ExternalServiceWithApiKey
from rotkehlchen.externalapis.utils import read_integer
from rotkehlchen.types import (
    SUPPORTED_CHAIN_IDS,
    ApiKey,
    ChainID,
    ChecksumEvmAddress,
    EVMTxHash,
    ExternalService,
)

if TYPE_CHECKING:
    from requests import Response

    from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2ChainIdsWithL1FeesType
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.indexer_stats import IndexerStats
    from rotkehlchen.user_messages import MessagesAggregator

# This limit isn't specified in the docs, but requesting an offset greater than this errors as
# follows: `Result window is too large, PageNo x Offset size must be less than or equal to 10000`
ROUTESCAN_PAGINATION_LIMIT: Final = 10000
ROUTESCAN_BASE_URL: Final = 'https://api.routescan.io/v2/network/mainnet/evm/{chain_id}/etherscan/api'
# Routescan stopped serving Optimism in September 2026. Arbitrum One and Base are also only
# partially supported and may be missing data. See https://docs.routescan.io/indexing-status
ROUTESCAN_SUPPORTED_CHAINS: Final = (ChainID.ETHEREUM,)
# Routescan free tier uses a placeholder key and publishes no hard rate limit.
# Stay conservative; can be raised if we observe headroom.
ROUTESCAN_RATE_LIMIT_RPS: Final = 10.0
ROUTESCAN_RATE_LIMIT_BURST: Final = 20


class Routescan(ExternalServiceWithApiKey, EtherscanLikeApi):
    def __init__(
            self,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
            indexer_stats: IndexerStats | None = None,
    ) -> None:
        ExternalServiceWithApiKey.__init__(
            self,
            database=database,
            service_name=ExternalService.ROUTESCAN,
        )
        EtherscanLikeApi.__init__(
            self,
            database=database,
            msg_aggregator=msg_aggregator,
            name='Routescan',
            pagination_limit=ROUTESCAN_PAGINATION_LIMIT,
            default_api_key=ApiKey('placeholder'),  # free tier can use any placeholder api key as mentioned in their docs https://routescan.io/documentation  # noqa: E501
            rate_limiter=IndexerRateLimiter(
                rps=ROUTESCAN_RATE_LIMIT_RPS,
                capacity=ROUTESCAN_RATE_LIMIT_BURST,
            ),
            indexer_stats=indexer_stats,
        )

    @staticmethod
    def _get_url(chain_id: SUPPORTED_CHAIN_IDS) -> str:
        if chain_id not in ROUTESCAN_SUPPORTED_CHAINS:
            raise ChainNotSupported(f'Routescan does not support {chain_id.name}')

        return ROUTESCAN_BASE_URL.format(chain_id=chain_id.serialize())

    def _get_api_key_for_chain(self, chain_id: ChainID) -> ApiKey | None:
        """Routescan uses the same api key for all chains."""
        return self._get_api_key()

    @staticmethod
    def _handle_missing_result(chain_id: ChainID, json_ret: dict[str, Any]) -> bool:
        """Turn Routescan's unsupported-chain response into a permanent indexer failure."""
        if json_ret.get('message') == 'chain not supported':
            raise ChainNotSupported(f'Routescan does not support {chain_id.name}')

        return False

    @staticmethod
    def _build_query_params(
            module: str,
            action: str,
            api_key: ApiKey,
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> dict[str, str]:
        """Routescan doesn't need chainid in params since it's in the URL."""
        return {'module': module, 'action': action, 'apikey': api_key}

    def _get_account_pagination_options(
            self,
            action: str,
            options: dict[str, Any],
    ) -> dict[str, str] | None:
        """RouteScan defaults to small pages if page/offset are omitted."""
        if action == 'txlistinternal' and 'txhash' in options:
            return {'page': '1', 'offset': '100'}
        if action in {'txlist', 'txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx'}:
            return {'page': '1', 'offset': str(self.pagination_limit)}
        return None

    def on_api_key_changed(self) -> None:
        self.api_key = None
        super().on_api_key_changed()

    def _handle_rate_limit(
            self,
            response: Response,
            retry: IndexerRetry,
            chain_id: ChainID,
    ) -> None:
        exhausted: dict[str, int] = {}
        for period in ('rpd', 'rpm'):
            try:
                if int(response.headers[f'x-ratelimit-{period}-remaining']) != 0:
                    continue
            except (KeyError, ValueError, TypeError):
                continue

            try:
                exhausted[period] = int(response.headers[f'x-ratelimit-{period}-reset'])
            except (KeyError, ValueError, TypeError):
                exhausted[period] = 0  # keep the quota type if the reset time is unknown

        if len(exhausted) == 0:
            super()._handle_rate_limit(response=response, retry=retry, chain_id=chain_id)
            return

        daily = 'rpd' in exhausted
        period_name = 'Daily' if daily else 'Per minute'
        message = (
            f'{period_name} rate limit reached for {self.name} on {chain_id.name.capitalize()}'
        )
        if (reset_after := max(exhausted.values())) > 0:
            message += f' with {reset_after} seconds until reset'

        retry.rate_limited(
            message=message + '.',
            response=response,
            reset_after=reset_after,
            daily=daily,
        )

    def _additional_json_response_handling(
            self,
            action: str,
            chain_id: ChainID,
            response: Response,
            json_ret: dict[str, Any],
            result: Any,
            retry: IndexerRetry,
    ) -> bool | None:
        """Reject error envelopes before a nonempty error string can count as activity."""
        message = json_ret.get('message')
        if 'error' not in json_ret and str(json_ret.get('status')) == '0':
            if action == 'getabi' and result == 'Contract source code not verified':
                return None

            if result == [] and message in (
                'No transactions found', 'No records found', 'No blocks found',
            ):
                return False

        if (
            str(json_ret.get('status', 1)) != '1' or
            message == 'NOTOK' or
            'error' in json_ret
        ):
            if isinstance(result, str) and result.lower().startswith((
                'max rate limit', 'max calls per sec', 'rate limit', 'too many requests',
            )):
                self._handle_rate_limit(response=response, retry=retry, chain_id=chain_id)
                return True

            raise RemoteError(
                f'{self.name} rejected {action} on {chain_id}.',
                cause=FailureCause.REMOTE_REJECTED,
            )

        if action in (
            'txlist', 'txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx',
            'getLogs', 'getminedblocks', 'txsBeaconWithdrawal', 'balancemulti',
        ) and not isinstance(result, list):
            raise RemoteError(
                f'Expected a list from {self.name} for {action} on {chain_id}.',
                cause=FailureCause.BAD_DATA,
            )

        return False

    def get_l1_fee(
            self,
            chain_id: L2ChainIdsWithL1FeesType,
            account: ChecksumEvmAddress,
            tx_hash: EVMTxHash,
            block_number: int,
    ) -> int:
        """Attempt to get the L1 fee for the given transaction.
        Routescan has this available in its tx receipt data even when some RPCs do not.

        May raise:
        - RemoteError if unable to get the L1 fee amount or query fails.
        """
        if (raw_receipt_data := self._query(
            chain_id=chain_id,
            module='proxy',
            action='eth_getTransactionReceipt',
            options={'txhash': str(tx_hash)},
        )) is None:
            raise RemoteError(
                f'Failed to get receipt data from {self.name} for tx {tx_hash!s}',
                cause=FailureCause.BAD_DATA,
            )

        try:
            return read_integer(data=raw_receipt_data, key='l1Fee', api=self.name)
        except (KeyError, DeserializationError) as e:
            raise RemoteError(
                f'Failed to get L1 fee for tx {tx_hash!s} from {self.name} due to {e!r}',
                cause=FailureCause.BAD_DATA,
            ) from e
