import random
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final

import requests
from web3 import HTTPProvider

from rotkehlchen.concurrency import cancellable_sleep

if TYPE_CHECKING:
    from collections.abc import Callable

    from web3.types import RPCEndpoint, RPCResponse


RETRYABLE_READS: Final = frozenset({
    'eth_blockNumber', 'eth_call', 'eth_chainId', 'eth_getBalance', 'eth_getBlockByHash',
    'eth_getBlockByNumber', 'eth_getCode', 'eth_getLogs', 'eth_getStorageAt',
    'eth_getTransactionByHash', 'eth_getTransactionReceipt', 'net_version', 'web3_clientVersion',
})

# Providers are shared across queries. Check for alternatives only on a read timeout,
# using the current query's call order and required node capabilities.
RETRY_READ_TIMEOUT: Final[ContextVar[Callable[[], bool] | None]] = ContextVar(
    'evm_retry_read_timeout',
    default=None,
)


def _should_retry(error: requests.RequestException) -> bool:
    if isinstance(error, requests.HTTPError):
        return error.response is not None and error.response.status_code in (502, 503, 504)
    if isinstance(error, requests.ReadTimeout):
        return (retry := RETRY_READ_TIMEOUT.get()) is not None and retry()
    if isinstance(error, requests.ConnectionError):
        # requests wraps the socket error in urllib3's ProtocolError.
        return any(
            isinstance(arg, ConnectionResetError) or (
                isinstance(arg, BaseException) and
                any(isinstance(cause, ConnectionResetError) for cause in arg.args)
            ) for arg in error.args
        )
    return False


class EvmHTTPProvider(HTTPProvider):
    """Retry a transient failure once at the individual read, so a partially completed
    log scan need not start again. Batch requests have their own fallback in the inquirer.
    """

    def __init__(self, endpoint_uri: str, timeout: int) -> None:
        super().__init__(
            endpoint_uri=endpoint_uri,
            request_kwargs={'timeout': timeout},
            exception_retry_configuration=None,
        )

    def make_request(self, method: RPCEndpoint, params: Any) -> RPCResponse:
        try:
            return super().make_request(method, params)
        except requests.RequestException as e:
            if method not in RETRYABLE_READS or not _should_retry(e):
                raise

        cancellable_sleep(random.uniform(0.1, 0.3))
        return super().make_request(method, params)
