"""A JSON-RPC client for the handful of Substrate node methods rotki calls.

It speaks to HTTP(S) and WS(S) endpoints and validates the shape of every response
it returns. It has no shared state across instances, so clients of different nodes
and chains can be used concurrently.

Method reference: https://polkadot.js.org/docs/substrate/rpc/
"""
import json
import re
from itertools import count
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, Final, Protocol

import requests
from websockets.exceptions import ConnectionClosed, InvalidURI, WebSocketException
from websockets.protocol import State
from websockets.sync.client import ClientConnection, connect
from websockets.uri import parse_uri

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.utils.network import create_session

if TYPE_CHECKING:
    from collections.abc import Sequence

# Keys per state_queryStorageAt request. Public nodes cap the request size, and a
# balance refresh rarely has more accounts than this.
STORAGE_QUERY_BATCH_SIZE: Final = 100
WS_MAX_MESSAGE_SIZE: Final = 16 * 1024 * 1024
# Seconds to wait for the closing handshake. A node that stopped answering never
# completes it, and that wait delays the failover to the next node.
WS_CLOSE_TIMEOUT: Final = 1
BLOCK_HASH_RE: Final = re.compile(r'^0x[0-9a-fA-F]{64}$')


class SubstrateRpcError(Exception):
    """A request to a Substrate node failed or returned something unusable"""

    def __init__(self, message: str, cause: FailureCause) -> None:
        super().__init__(message)
        self.cause = cause


class _Transport(Protocol):
    def send(self, payload: dict[str, Any]) -> Any:
        """Send one JSON-RPC request and return the decoded response object"""

    def close(self) -> None:
        ...


class _HttpTransport:
    def __init__(self, url: str, timeout: float) -> None:
        self.url = url
        self.timeout = timeout
        # a single attempt: the manager fails over to the next node instead of retrying
        self.session = create_session(retry_policy='none')

    def send(self, payload: dict[str, Any]) -> Any:
        try:
            response = self.session.post(self.url, json=payload, timeout=self.timeout)
        except requests.exceptions.RequestException as e:
            raise SubstrateRpcError(str(e), cause=FailureCause.NETWORK) from e

        if response.status_code != 200:
            raise SubstrateRpcError(
                f'HTTP status {response.status_code}: {response.text[:200]}',
                cause=FailureCause.NETWORK,
            )

        try:
            return response.json()
        except requests.exceptions.JSONDecodeError as e:
            raise SubstrateRpcError(
                f'response is not JSON: {response.text[:200]}',
                cause=FailureCause.BAD_DATA,
            ) from e

    def close(self) -> None:
        self.session.close()


class _WebSocketTransport:
    """One lazily opened connection, reopened on the next request after it closes or fails.

    Requests on the same connection are serialized, which only affects callers of
    this one node.
    """

    def __init__(self, url: str, timeout: float) -> None:
        """May raise:
        - ValueError: the url is malformed
        """
        try:
            parse_uri(url)  # raises a plain ValueError for a bad port or IPv6 address
        except InvalidURI as e:
            raise ValueError(str(e)) from e

        self.url = url
        self.timeout = timeout
        self.lock = Lock()
        self.connection: ClientConnection | None = None
        self.closed = False

    def _connect(self, timeout: float) -> ClientConnection:
        self.connection = connect(
            self.url,
            open_timeout=timeout,
            close_timeout=min(self.timeout, WS_CLOSE_TIMEOUT),
            max_size=WS_MAX_MESSAGE_SIZE,
            legacy=True,  # kept open across requests, so not used as a context manager
        )
        if self.closed:  # close() ran while connecting, so it did not see this connection
            raise ConnectionError('the client is closed')

        return self.connection

    def _drop_connection(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    @staticmethod
    def _exchange(connection: ClientConnection, payload: dict[str, Any], deadline: float) -> Any:
        connection.send(json.dumps(payload))
        while True:
            if (remaining := deadline - monotonic()) <= 0:
                raise TimeoutError('WebSocket response timed out')
            message = json.loads(connection.recv(timeout=remaining))
            # skip anything that is not the answer to this request, such as
            # a late answer to a request that timed out earlier
            if isinstance(message, dict) and message.get('id') == payload['id']:
                return message

    def _send(self, payload: dict[str, Any]) -> Any:
        if self.closed:
            raise ConnectionError('the client is closed')

        # nodes and proxies close idle connections between balance refreshes
        if self.connection is not None and self.connection.state is not State.OPEN:
            self._drop_connection()

        if (connection := self.connection) is None:
            connection = self._connect(self.timeout)
            return self._exchange(connection, payload, deadline=monotonic() + self.timeout)

        deadline = monotonic() + self.timeout
        try:
            return self._exchange(connection, payload, deadline)
        except ConnectionClosed:
            # The idle connection closed just as it was reused. Every request is a read,
            # so it is safe to send again, once and within the same deadline.
            if self.closed or (remaining := deadline - monotonic()) <= 0:
                raise
            self._drop_connection()
            return self._exchange(self._connect(remaining), payload, deadline)

    def send(self, payload: dict[str, Any]) -> Any:
        with self.lock:
            try:
                return self._send(payload)
            except (WebSocketException, OSError, TimeoutError) as e:
                self._drop_connection()
                raise SubstrateRpcError(str(e) or type(e).__name__, cause=FailureCause.NETWORK) from e  # noqa: E501
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                self._drop_connection()
                raise SubstrateRpcError(
                    f'response is not JSON: {e!s}',
                    cause=FailureCause.BAD_DATA,
                ) from e

    def close(self) -> None:
        """Close for good. It does not take the lock, so it interrupts a request in
        progress instead of waiting for it."""
        self.closed = True
        if (connection := self.connection) is not None:
            connection.close()


class SubstrateRpcClient:
    def __init__(self, url: str, timeout: float) -> None:
        """May raise:
        - ValueError: the url scheme is not http(s) or ws(s), or a ws(s) url is malformed
        """
        self.url = url
        self.transport: _Transport
        if url.startswith(('http://', 'https://')):
            self.transport = _HttpTransport(url=url, timeout=timeout)
        elif url.startswith(('ws://', 'wss://')):
            self.transport = _WebSocketTransport(url=url, timeout=timeout)
        else:
            raise ValueError(f'Unsupported Substrate node url scheme: {url}')

        self._ids = count(1)

    def request(self, method: str, params: list[Any] | None = None) -> Any:
        """Make a JSON-RPC request and return its result.

        May raise:
        - SubstrateRpcError: the transport failed, the node answered with an error
        or with a malformed response.
        """
        payload = {'jsonrpc': '2.0', 'id': next(self._ids), 'method': method, 'params': params or []}  # noqa: E501
        response = self.transport.send(payload)
        if not isinstance(response, dict):
            raise SubstrateRpcError(
                f'{method} response is not a JSON object: {response!r}',
                cause=FailureCause.BAD_DATA,
            )

        if type(response.get('id')) is not int or response['id'] != payload['id']:
            raise SubstrateRpcError(
                f'{method} returned an unexpected response id: {response.get("id")!r}',
                cause=FailureCause.BAD_DATA,
            )

        if (error := response.get('error')) is not None:
            raise SubstrateRpcError(f'{method} failed with {error}', cause=FailureCause.BAD_DATA)

        if 'result' not in response:
            raise SubstrateRpcError(
                f'{method} response has no result: {response!r}',
                cause=FailureCause.BAD_DATA,
            )

        return response['result']

    def close(self) -> None:
        self.transport.close()

    @staticmethod
    def _bad_data(method: str, result: Any) -> SubstrateRpcError:
        return SubstrateRpcError(
            f'{method} returned an unexpected result: {result!r}',
            cause=FailureCause.BAD_DATA,
        )

    def system_chain(self) -> str:
        """May raise:
        - SubstrateRpcError
        """
        if not isinstance(result := self.request('system_chain'), str):
            raise self._bad_data('system_chain', result)
        return result

    def system_properties(self) -> dict[str, Any]:
        """May raise:
        - SubstrateRpcError
        """
        if not isinstance(result := self.request('system_properties'), dict):
            raise self._bad_data('system_properties', result)
        return result

    def finalized_head(self) -> str:
        """Return the hash of the latest finalized block.

        May raise:
        - SubstrateRpcError
        """
        result = self.request('chain_getFinalizedHead')
        if not isinstance(result, str) or BLOCK_HASH_RE.match(result) is None:
            raise self._bad_data('chain_getFinalizedHead', result)
        return result

    def block_number(self, block_hash: str | None = None) -> int:
        """Return the number of the given block, or of the best block if none is given.

        May raise:
        - SubstrateRpcError
        """
        result = self.request('chain_getHeader', [] if block_hash is None else [block_hash])
        try:
            return int(result['number'], 16)
        except (TypeError, KeyError, ValueError) as e:
            raise self._bad_data('chain_getHeader', result) from e

    def spec_version(self, block_hash: str) -> int:
        """Return the runtime specVersion at the given block.

        May raise:
        - SubstrateRpcError
        """
        result = self.request('state_getRuntimeVersion', [block_hash])
        if (
            not isinstance(result, dict) or
            not isinstance(spec_version := result.get('specVersion'), int) or
            isinstance(spec_version, bool)
        ):
            raise self._bad_data('state_getRuntimeVersion', result)
        return spec_version

    def query_storage_at(
            self,
            keys: Sequence[str],
            block_hash: str,
    ) -> dict[str, str | None]:
        """Return the value of every given storage key at the given block. A key with
        no stored value maps to None.

        May raise:
        - SubstrateRpcError: also if the node leaves any requested key out
        """
        values: dict[str, str | None] = {}
        for start in range(0, len(keys), STORAGE_QUERY_BATCH_SIZE):
            batch = list(keys[start:start + STORAGE_QUERY_BATCH_SIZE])
            pending = set(batch)
            result = self.request('state_queryStorageAt', [batch, block_hash])
            try:
                for change_set in result:
                    if change_set['block'] != block_hash:
                        raise self._bad_data('state_queryStorageAt', result)
                    for key, value in change_set['changes']:
                        if key not in pending or not (value is None or isinstance(value, str)):
                            raise self._bad_data('state_queryStorageAt', result)
                        pending.remove(key)
                        values[key] = value
            except (TypeError, KeyError, ValueError) as e:
                raise self._bad_data('state_queryStorageAt', result) from e

            if len(pending) != 0:
                raise SubstrateRpcError(
                    f'state_queryStorageAt left out {len(pending)} of {len(batch)} keys',
                    cause=FailureCause.BAD_DATA,
                )

        return {key: values[key] for key in keys}
