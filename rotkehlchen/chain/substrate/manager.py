import logging
from functools import wraps
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from urllib.parse import urlparse

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet
from rotkehlchen.api.websockets.typedefs import UserMessageEntry, UserMessageRecord
from rotkehlchen.assets.asset import CryptoAsset
from rotkehlchen.chain.manager import ChainManager
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL
from rotkehlchen.constants.assets import A_DOT, A_KSM
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.constants import LOCATION_KUSAMA, LOCATION_POLKADOT
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import SUPPORTED_SUBSTRATE_CHAINS_TYPE, SupportedBlockchain
from rotkehlchen.user_messages import LocalDbProblem, NetworkFailure

from .rpc import SubstrateRpcClient, SubstrateRpcError
from .ss58 import ss58_decode
from .storage import UnsupportedAccountLayout, decode_account_balance, system_account_storage_key
from .types import (
    BlockNumber,
    DictNodeNameNodeAttributes,
    KusamaNodeName,
    NodeName,
    NodeNameAttributes,
    NodesCallOrder,
    PolkadotNodeName,
    SubstrateAddress,
)
from .utils import SUBSTRATE_NODE_CONNECTION_TIMEOUT, get_ss58_format

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from rotkehlchen.tasks.supervisor import TaskSupervisor
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Number of blocks after which to consider not synced
SUBSTRATE_BLOCKS_THRESHOLD = 10


class SubstrateChainProperties(NamedTuple):
    """These properties are populated straight from the blockchain.

    Chain properties from the `system_properties` response:
    - 'ss58Format' (int): the default Substrate address format of the chain.
    - 'tokenDecimals' (int): the number of decimals of the native token.
    - 'tokenSymbol' (str): the identifier of the native token.

    External Address Format (SS58) documentation:
    https://github.com/paritytech/substrate/wiki/External-Address-Format-(SS58)
    """
    ss58_format: int
    token: CryptoAsset
    token_decimals: int


def request_available_nodes(func: Callable) -> Callable:
    """Given a function calls it sequentially for each available node. If the
    call is successful returns, otherwise calls it again for the next node.

    How to use: decorate any SubstrateManager instance method that requests the
    chain via `node_interface` (<SubstrateRpcClient>). Make sure `node_interface`
    is a keyword argument of the decorated instance method.

    NB: every time a new method is decorated with this function or an existing
    one is modified, make sure it only raises RemoteError for a node failure, so
    the next node is tried.
    """
    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not isinstance(args[0], SubstrateManager):
            raise AssertionError(
                f'Unexpected first positional argument: {args[0]}. This function '
                f'must be called with SubstrateManager instance methods',
            )

        manager = args[0]
        if len(manager.available_nodes_call_order) == 0:
            raise RemoteError(
                f'{manager.chain} has no nodes available',
                cause=FailureCause.NETWORK,
            )

        args_ = args[1:]
        kwargs_ = kwargs.copy()
        requested_nodes = []
        unsupported: RemoteError | None = None
        for node, node_attributes in manager.available_nodes_call_order:
            kwargs_.update({'node_interface': node_attributes.node_interface})
            try:
                result = func(manager, *args_, **kwargs_)
            except RemoteError as e:
                if e.cause == FailureCause.UNSUPPORTED:
                    unsupported = e
                requested_nodes.append(str(node))
                endpoint = node_attributes.node_interface.url
                log.warning(
                    f'{manager.chain} {func.__name__!r} failed to request via '
                    f'{node} node at endpoint {endpoint} due to: {e!s}.',
                    args=args[1:],
                    kwargs=kwargs_,
                )
                continue

            return result

        message = (
            f'{manager.chain} request failed after trying the following nodes: '
            f'{", ".join(requested_nodes)}'
        )
        if unsupported is not None:
            raise RemoteError(
                f'{message}. {unsupported!s}',
                cause=FailureCause.UNSUPPORTED,
            ) from unsupported

        raise RemoteError(message, cause=FailureCause.NETWORK)

    return wrapper


class SubstrateManager(ChainManager[SubstrateAddress]):
    def __init__(
            self,
            chain: SUPPORTED_SUBSTRATE_CHAINS_TYPE,
            task_supervisor: TaskSupervisor,
            msg_aggregator: MessagesAggregator,
            connect_at_start: Sequence[NodeName],
            connect_on_startup: bool,
            own_rpc_endpoint: str,
    ) -> None:
        """An interface to any Substrate chain supported by rotki.

        It reads native token balances through the small JSON-RPC client in
        `rotkehlchen.chain.substrate.rpc`. That client only covers what this manager
        needs on purpose: if rotki ever needs extrinsics, arbitrary pallet storage or
        events, adopt a maintained general client such as subxt
        (https://github.com/paritytech/subxt) rather than growing it.

        Official documentation:
        https://docs.polkadot.com/
        https://polkadot.js.org/docs/substrate/rpc/
        """
        log.debug(f'Initializing {chain} manager')
        self.chain = chain
        self.task_supervisor = task_supervisor
        self.msg_aggregator = msg_aggregator
        self.connect_at_start = connect_at_start
        self.own_rpc_endpoint = own_rpc_endpoint
        self._own_node_lock = Lock()
        # Public nodes connect in parallel. Publish the map and its call order together
        # so a late sort cannot put a retired client back into the request path.
        self._node_order_lock = Lock()
        self.available_node_attributes_map: DictNodeNameNodeAttributes = {}
        self.available_nodes_call_order: NodesCallOrder = []
        self.closed = False
        self.chain_properties: SubstrateChainProperties
        if connect_on_startup and len(connect_at_start) != 0:
            self.attempt_connections()
        else:
            log.warning(
                f"{self.chain} manager won't attempt to connect to nodes",
                connect_at_start=connect_at_start,
                connect_on_startup=connect_on_startup,
                own_rpc_endpoint=own_rpc_endpoint,
            )

    def _check_chain(self, node_interface: SubstrateRpcClient) -> None:
        """Validate a node connects to the expected chain.

        May raise:
        - RemoteError: the chain request fails, or the chain is not the
        expected one.
        """
        # Check connection and chain ID
        chain = self._get_chain_id(node_interface=node_interface).replace(' Asset Hub', '')
        if chain != str(self.chain).capitalize():
            message = (
                f'{self.chain} found unexpected chain {chain} when attempted '
                f'to connect to node at endpoint: {node_interface.url}, '
            )
            log.error(message)
            raise RemoteError(message, cause=FailureCause.BAD_DATA)

    def _check_node_synchronization(self, node_interface: SubstrateRpcClient) -> BlockNumber:
        """Check the node synchronization comparing its last block against the
        highest last block of the nodes already connected. Return the last block
        obtained via the node interface.

        May raise:
        - RemoteError: the last block request fails.
        """
        last_block = self._get_last_block(node_interface=node_interface)
        highest_block = max(
            (x.weight_block for x in self.available_node_attributes_map.copy().values()),
            default=last_block,
        )
        if highest_block - last_block > SUBSTRATE_BLOCKS_THRESHOLD:
            self.msg_aggregator.add_warning(
                f'Found that {self.chain} node at endpoint {node_interface.url} '
                f'is not synced with the chain. Node last block is {last_block}, '
                f'while other connected nodes are at block {highest_block}. '
                f'Balances and other queries may be incorrect.',
                classification=NetworkFailure(
                    record=UserMessageRecord.NODE,
                    error='Node is not synced with the chain',
                ),
                subject=(
                    LOCATION_POLKADOT if self.chain == SupportedBlockchain.POLKADOT
                    else LOCATION_KUSAMA
                ),
            )

        return last_block

    def _connect_node(self, node: NodeName, endpoint: str) -> None:
        """Attempt to connect to a node in the background, logging a failure instead of
        raising it, since nobody waits on a connection made at start."""
        try:
            if not node.is_owned():
                self._connect_node_or_raise(node=node, endpoint=endpoint)
                return

            with self._own_node_lock:
                # The endpoint may have changed since this startup task was scheduled.
                if self.own_rpc_endpoint and endpoint == self._get_node_endpoint(node):
                    self._connect_node_or_raise(node=node, endpoint=endpoint)
        except RemoteError as e:
            log.warning(str(e))

    def _connect_node_or_raise(self, node: NodeName, endpoint: str) -> None:
        """Attempt to connect to a node, check its status and store its
        attributes (e.g. interface, weight) in the available nodes map.

        May raise:
        - RemoteError: connecting to the node failed, with the cause of that failure
        """
        if (
            (previous := self.available_node_attributes_map.get(node)) is not None and
            previous.node_interface.url == endpoint
        ):
            log.debug('%s already connected to %s at %s', self.chain, node, endpoint)
            return

        node_interface = None
        try:
            node_interface = self._get_node_interface(endpoint)
            self._check_chain(node_interface)
            last_block = self._check_node_synchronization(node_interface)
            self._set_chain_properties(node_interface)
        except RemoteError as e:
            if node_interface is not None:
                node_interface.close()
            raise RemoteError(
                f'{self.chain} failed to connect to {node} at endpoint {endpoint}, '
                f'due to {e!s}.',
                cause=e.cause,
            ) from e

        log.info(f'{self.chain} connected to {node} node at endpoint: {node_interface.url}.')
        node_attributes = NodeNameAttributes(
            node_interface=node_interface,
            weight_block=last_block,
        )
        with self._node_order_lock:
            self.available_node_attributes_map[node] = node_attributes
            self._set_available_nodes_call_order()
        if previous is not None:
            previous.node_interface.close()
        if self.closed:  # close() ran while connecting and may have missed this node
            node_interface.close()

    def close(self) -> None:
        """Close the connections to all nodes. To be called when logging out, since an
        open WebSocket connection keeps its threads and socket alive on its own."""
        self.closed = True
        for node_attributes in self.available_node_attributes_map.copy().values():
            node_attributes.node_interface.close()

    @staticmethod
    def _format_own_rpc_endpoint(endpoint: str) -> str:
        try:
            parsed = urlparse(endpoint)
        except ValueError:  # malformed, which connecting to it reports
            return endpoint
        if not parsed.scheme or parsed.path.isnumeric():
            return f'http://{endpoint}'
        return endpoint

    def _remote_error(
            self,
            action: str,
            node_interface: SubstrateRpcClient,
            error: SubstrateRpcError,
    ) -> RemoteError:
        message = (
            f'{self.chain} failed to request {action} '
            f'at endpoint: {node_interface.url} due to: {error!s}.'
        )
        log.error(message)
        return RemoteError(message, cause=error.cause)

    def _account_storage_keys(
            self,
            accounts: Sequence[SubstrateAddress],
    ) -> dict[SubstrateAddress, str]:
        """Map each account to its `System.Account` storage key, skipping with a warning
        the accounts that are not a 32-byte account address of this chain. Stored accounts
        may use SS58 forms new input no longer accepts, and one of them must not stop the
        balances of the others.
        """
        ss58_format = get_ss58_format(self.chain)
        keys = {}
        for account in accounts:
            try:
                keys[account] = system_account_storage_key(ss58_decode(account, ss58_format))
            except ValueError as e:
                self.msg_aggregator.add_warning(
                    f'Skipping the {self.chain} balance of {account}, which is not a '
                    f'{self.chain} account address rotki can query: {e!s}. Remove it and '
                    f'add the account address instead.',
                    classification=LocalDbProblem(entry=UserMessageEntry.BLOCKCHAIN_ACCOUNT),
                    subject=(
                        LOCATION_POLKADOT if self.chain == SupportedBlockchain.POLKADOT
                        else LOCATION_KUSAMA
                    ),
                )

        return keys

    def _get_accounts_balance(
            self,
            account_keys: dict[SubstrateAddress, str],
            node_interface: SubstrateRpcClient,
    ) -> dict[SubstrateAddress, FVal]:
        """Read the native token amount of every account at the latest finalized
        block, so all of them come from the same chain state.

        May raise:
        - RemoteError: the node failed, or returned an account in a layout that is
        not supported. Never a guessed balance.
        """
        log.debug(
            'Querying substrate native balances',
            chain=str(self.chain),
            token=self.chain_properties.token.identifier,
            url=node_interface.url,
            accounts=list(account_keys),
        )
        try:
            block_hash = node_interface.finalized_head()
            spec_version = node_interface.spec_version(block_hash)
            values = node_interface.query_storage_at(
                keys=list(account_keys.values()),
                block_hash=block_hash,
            )
        except SubstrateRpcError as e:
            raise self._remote_error(
                action=f'{self.chain_properties.token.identifier} account balances',
                node_interface=node_interface,
                error=e,
            ) from e

        balances = {}
        decimals = FVal(10 ** self.chain_properties.token_decimals)
        for account, key in account_keys.items():
            try:
                account_balance = decode_account_balance(values[key])
            except ValueError as e:  # UnsupportedAccountLayout included
                message = (
                    f'{self.chain} could not read the account data returned by node at '
                    f'endpoint {node_interface.url} for runtime specVersion {spec_version} '
                    f'at block {block_hash}: {e!s}'
                )
                log.error(message, account=account)
                raise RemoteError(
                    message,
                    cause=(
                        FailureCause.UNSUPPORTED
                        if isinstance(e, UnsupportedAccountLayout)
                        else FailureCause.BAD_DATA
                    ),
                ) from e

            balances[account] = FVal(account_balance.total) / decimals

        return balances

    def _get_chain_id(self, node_interface: SubstrateRpcClient) -> str:
        """Return the chain identifier (name for substrate chains)"""
        log.debug(f'{self.chain} querying chain ID', url=node_interface.url)
        try:
            chain_id = node_interface.system_chain()
        except SubstrateRpcError as e:
            raise self._remote_error('chain ID', node_interface, e) from e

        log.debug(f'{self.chain} chain ID', chain_id=chain_id)
        return chain_id

    def _get_chain_properties(
            self,
            node_interface: SubstrateRpcClient,
    ) -> SubstrateChainProperties:
        """Return the chain properties"""
        log.debug(f'{self.chain} querying chain properties', url=node_interface.url)
        try:
            properties = node_interface.system_properties()
        except SubstrateRpcError as e:
            raise self._remote_error('chain properties', node_interface, e) from e

        log.debug(f'{self.chain} chain properties', properties=properties)
        try:
            chain_properties = SubstrateChainProperties(
                ss58_format=int(properties['ss58Format']),
                token=CryptoAsset(properties['tokenSymbol']),
                token_decimals=int(properties['tokenDecimals']),
            )
        except (KeyError, TypeError, ValueError, UnknownAsset) as e:
            message = f'{self.chain} failed to deserialize properties due to: {e!s}.'
            log.error(message, properties=properties)
            raise RemoteError(message, cause=FailureCause.BAD_DATA) from e

        return chain_properties

    def _get_last_block(self, node_interface: SubstrateRpcClient) -> BlockNumber:
        """Return the chain height.

        May raise:
        - RemoteError if there is an error
        """
        log.debug(f'{self.chain} querying last block', url=node_interface.url)
        try:
            last_block = node_interface.block_number()
        except SubstrateRpcError as e:
            raise self._remote_error('last block', node_interface, e) from e

        log.debug(f'{self.chain} last block', last_block=last_block)
        return BlockNumber(last_block)

    def _get_node_endpoint(self, node: NodeName) -> str:
        if node.is_owned():
            return self._format_own_rpc_endpoint(self.own_rpc_endpoint)
        return node.endpoint()

    def _get_node_interface(self, endpoint: str) -> SubstrateRpcClient:
        """Get a JSON-RPC client for the node at the endpoint. It does not connect
        until its first request.

        May raise:
        - RemoteError: the endpoint is not a valid http(s) or ws(s) url.
        """
        try:
            return SubstrateRpcClient(url=endpoint, timeout=SUBSTRATE_NODE_CONNECTION_TIMEOUT)
        except ValueError as e:
            message = f'{self.chain} can not connect to node at endpoint {endpoint}: {e!s}'
            log.error(message)
            raise RemoteError(message, cause=FailureCause.INVALID_INPUT) from e

    def _set_available_nodes_call_order(self) -> None:
        """Set `available_nodes_call_order` with a list of items (tuple of node
        and its attributes) sorted by this criteria: own node always has
        preference, then are ordered depending on how close they are to the
        chain height; the higher 'weight_block' the better.
        """
        own_node: KusamaNodeName | PolkadotNodeName
        if self.chain == SupportedBlockchain.KUSAMA:
            own_node = KusamaNodeName.OWN
        else:
            own_node = PolkadotNodeName.OWN
        node_attributes_map = self.available_node_attributes_map.copy()
        own_node_attributes = node_attributes_map.pop(own_node, None)
        available_nodes_call_order = sorted(
            cast('Iterable', node_attributes_map.items()),
            key=lambda item: -item[1].weight_block,
        )
        if own_node_attributes is not None:
            available_nodes_call_order.insert(0, (own_node, own_node_attributes))

        self.available_nodes_call_order = available_nodes_call_order

    def _set_chain_properties(self, node_interface: SubstrateRpcClient) -> None:
        """Return the properties of the chain connected to (e.g. native token,
        addresses format).

        May raise:
        - RemoteError: the properties request fails or there is an error
        deserializing it.
        """
        if isinstance(getattr(self, 'chain_properties', None), SubstrateChainProperties):
            log.debug(
                f'{self.chain} has already the chain properties',
                chain_properties=self.chain_properties,
            )
            return None

        self.chain_properties = self._get_chain_properties(node_interface)
        return None

    def attempt_connections(self) -> None:
        for node in self.connect_at_start:
            if node.is_owned() and len(self.own_rpc_endpoint) == 0:
                continue

            self.task_supervisor.spawn_and_track(
                after_seconds=None,
                task_name=f'{self.chain} manager connection to {node} node',
                exception_is_error=True,
                method=self._connect_node,
                node=node,
                endpoint=self._get_node_endpoint(node),
            )

    def get_account_balance(self, account: SubstrateAddress) -> FVal:
        """Given an account get its amount of chain native token.

        May raise:
        - RemoteError: the account is not an account address of this chain, or
        `request_available_nodes()` fails to request after trying with all the
        available nodes.
        """
        if (balance := self.get_accounts_balance([account]).get(account)) is None:
            raise RemoteError(
                f'{self.chain} can not query the balance of {account}, which is not '
                f'a {self.chain} account address',
                cause=FailureCause.INVALID_INPUT,
            )

        return balance

    def get_accounts_balance(
            self,
            accounts: Sequence[SubstrateAddress],
    ) -> dict[SubstrateAddress, FVal]:
        """Given a list of accounts get their amount of chain native token, all read
        from one node at the same block. Accounts that are not an account address of
        this chain are left out, with a warning.

        May raise:
        - RemoteError: `request_available_nodes()` fails to request after
        trying with all the available nodes.
        """
        if len(account_keys := self._account_storage_keys(accounts)) == 0:
            return {}

        return self._request_accounts_balance(account_keys=account_keys)

    @request_available_nodes
    def _request_accounts_balance(
            self,
            account_keys: dict[SubstrateAddress, str],
            node_interface: SubstrateRpcClient | None = None,
    ) -> dict[SubstrateAddress, FVal]:
        return self._get_accounts_balance(account_keys=account_keys, node_interface=node_interface)  # type: ignore[arg-type]  # set by request_available_nodes

    def query_balances(
            self,
            addresses: Sequence[SubstrateAddress],
    ) -> dict[SubstrateAddress, BalanceSheet]:
        asset = A_DOT if self.chain == SupportedBlockchain.POLKADOT else A_KSM
        price = Inquirer.find_holding_price(asset)

        wait_until_a_node_is_available(
            substrate_manager=self,
            seconds=SUBSTRATE_NODE_CONNECTION_TIMEOUT,
        )

        balances = {}
        account_amount = self.get_accounts_balance(addresses)
        for account, amount in account_amount.items():
            balance = Balance(
                amount=amount,
                value=amount * price,
            )
            balances[account] = BalanceSheet()
            balances[account].assets[asset][DEFAULT_BALANCE_LABEL] = balance

        return balances

    @request_available_nodes
    def get_chain_id(
            self,
            node_interface: SubstrateRpcClient | None = None,
    ) -> str:
        """
        May raise:
        - RemoteError: `request_available_nodes()` fails to request after
        trying with all the available nodes.
        """
        return self._get_chain_id(node_interface)  # type: ignore[arg-type]  # set by request_available_nodes

    @request_available_nodes
    def get_chain_properties(
            self,
            node_interface: SubstrateRpcClient | None = None,
    ) -> SubstrateChainProperties:
        """
        May raise:
        - RemoteError: `request_available_nodes()` fails to request after
        trying with all the available nodes.
        """
        return self._get_chain_properties(node_interface)  # type: ignore[arg-type]  # set by request_available_nodes

    @request_available_nodes
    def get_last_block(
            self,
            node_interface: SubstrateRpcClient | None = None,
    ) -> BlockNumber:
        """
        May raise:
        - RemoteError: `request_available_nodes()` fails to request after
        trying with all the available nodes.
        """
        return self._get_last_block(node_interface)  # type: ignore[arg-type]  # set by request_available_nodes

    def set_rpc_endpoint(self, endpoint: str) -> None:
        """Attempt to set the RPC endpoint for the user's own node.
        If connection at endpoint is successful it will set `own_rpc_endpoint`.

        May raise:
        - RemoteError: the node at the endpoint could not be connected to
        """
        own_node: KusamaNodeName | PolkadotNodeName
        if self.chain == SupportedBlockchain.KUSAMA:
            own_node = KusamaNodeName.OWN
        else:
            own_node = PolkadotNodeName.OWN
        with self._own_node_lock:
            if endpoint == '':
                log.debug('%s removing own node at %s', self.chain, self.own_rpc_endpoint)
                with self._node_order_lock:
                    removed = self.available_node_attributes_map.pop(own_node, None)
                    self._set_available_nodes_call_order()
                if removed is not None:
                    removed.node_interface.close()
            else:
                self._connect_node_or_raise(
                    node=own_node,
                    endpoint=self._format_own_rpc_endpoint(endpoint),
                )
            self.own_rpc_endpoint = endpoint


def wait_until_a_node_is_available(
        substrate_manager: SubstrateManager,
        seconds: int,
) -> None:
    """Temporarily suspends the caller execution until a node is available or
    this function timeouts.

    May raise:
    - RemoteError if no node became available within the given seconds
    - TaskCancelledError if the running task gets cancelled while waiting
    """
    deadline = monotonic() + seconds
    while len(substrate_manager.available_nodes_call_order) == 0:
        if monotonic() >= deadline:
            chain = substrate_manager.chain
            raise RemoteError(
                f'{chain} manager does not have nodes availables after waiting '
                f"{seconds} seconds. {chain} balances won't be queried.",
                cause=FailureCause.NETWORK,
            )
        cancellable_sleep(0.1)
