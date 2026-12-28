from threading import Barrier, Event
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.chain.substrate.manager import SubstrateChainProperties, SubstrateManager
from rotkehlchen.chain.substrate.rpc import SubstrateRpcClient, SubstrateRpcError
from rotkehlchen.chain.substrate.ss58 import ss58_decode
from rotkehlchen.chain.substrate.storage import system_account_storage_key
from rotkehlchen.chain.substrate.types import (
    BlockNumber,
    KusamaNodeName,
    NodeName,
    NodeNameAttributes,
    PolkadotNodeName,
    SubstrateAddress,
)
from rotkehlchen.concurrency import result_of, spawn
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_DOT, A_KSM
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.tests.unit.test_substrate_storage import ACC1_KUSAMA_ACCOUNT_INFO
from rotkehlchen.tests.utils.messages import consume_warnings
from rotkehlchen.tests.utils.substrate import (
    SUBSTRATE_ACC1_DOT_ADDR,
    SUBSTRATE_ACC1_KSM_ADDR,
    SUBSTRATE_ACC2_KSM_ADDR,
)
from rotkehlchen.types import SupportedBlockchain

if TYPE_CHECKING:
    from collections.abc import Sequence

BLOCK_HASH = '0x' + 'ab' * 32
SPEC_VERSION = 2007002


class FakeRpcClient:
    """Answers the requests SubstrateManager makes for balances from fixed values"""

    def __init__(
            self,
            values: dict[str, str | None] | None = None,
            url: str = 'https://fake.node',
            barrier: Barrier | None = None,
            error: SubstrateRpcError | None = None,
    ) -> None:
        self.url = url
        self.values = values or {}
        self.barrier = barrier
        self.error = error
        self.queries: list[tuple[list[str], str]] = []

    def finalized_head(self) -> str:
        if self.error is not None:
            raise self.error
        return BLOCK_HASH

    def spec_version(self, block_hash: str) -> int:
        assert block_hash == BLOCK_HASH
        return SPEC_VERSION

    def query_storage_at(self, keys: Sequence[str], block_hash: str) -> dict[str, str | None]:
        self.queries.append((list(keys), block_hash))
        if self.barrier is not None:
            self.barrier.wait()
        return {key: self.values.get(key) for key in keys}

    def close(self) -> None:
        pass


def _storage_key(address: str, ss58_format: int) -> str:
    return system_account_storage_key(ss58_decode(address, ss58_format))


ACC1_KSM_KEY = _storage_key(SUBSTRATE_ACC1_KSM_ADDR, 2)
ACC2_KSM_KEY = _storage_key(SUBSTRATE_ACC2_KSM_ADDR, 2)
ACC1_DOT_KEY = _storage_key(SUBSTRATE_ACC1_DOT_ADDR, 0)
ACC1_KSM_AMOUNT = FVal('547.111172980019')  # (free + reserved) / 10**12


def _make_manager(
        reference: SubstrateManager,
        chain: SupportedBlockchain,
        clients: Sequence[FakeRpcClient],
) -> SubstrateManager:
    """A manager with no real nodes, whose nodes answer from the given fake clients"""
    manager = SubstrateManager(
        chain=chain,  # type: ignore[arg-type]  # a substrate chain
        task_supervisor=reference.task_supervisor,
        msg_aggregator=reference.msg_aggregator,
        connect_at_start=(),
        connect_on_startup=False,
        own_rpc_endpoint='',
    )
    nodes: list[NodeName] = (
        [KusamaNodeName.DWELLIR, KusamaNodeName.ONFINALITY, KusamaNodeName.STAKEWORLD]
        if chain == SupportedBlockchain.KUSAMA
        else [PolkadotNodeName.DWELLIR, PolkadotNodeName.ONFINALITY, PolkadotNodeName.STAKEWORLD]
    )
    manager.available_node_attributes_map = {
        node: NodeNameAttributes(
            node_interface=client,  # type: ignore[arg-type]  # duck-typed client
            weight_block=BlockNumber(100 - idx),
        ) for idx, (node, client) in enumerate(zip(nodes, clients, strict=False))
    }
    manager._set_available_nodes_call_order()
    manager.chain_properties = (
        SubstrateChainProperties(
            ss58_format=2,
            token=A_KSM.resolve_to_crypto_asset(),
            token_decimals=12,
        ) if chain == SupportedBlockchain.KUSAMA else SubstrateChainProperties(
            ss58_format=0,
            token=A_DOT.resolve_to_crypto_asset(),
            token_decimals=10,
        )
    )
    return manager


@pytest.fixture(name='kusama_available_node_attributes_map')
def fixture_kusama_available_node_attributes_map() -> dict[KusamaNodeName, NodeNameAttributes]:
    """Exercise the RPC parser without depending on public nodes or changing balances."""
    client = SubstrateRpcClient(url='https://node.example', timeout=1)

    def respond(payload: dict) -> dict:
        result: object
        results = {
            'system_chain': 'Kusama Asset Hub',
            'system_properties': {'ss58Format': 2, 'tokenSymbol': 'KSM', 'tokenDecimals': 12},
            'chain_getHeader': {'number': '0x600000'},
            'chain_getFinalizedHead': BLOCK_HASH,
            'state_getRuntimeVersion': {'specVersion': SPEC_VERSION},
        }
        if payload['method'] == 'state_queryStorageAt':
            keys, block = payload['params']
            assert block == BLOCK_HASH
            values = {ACC1_KSM_KEY: ACC1_KUSAMA_ACCOUNT_INFO, ACC2_KSM_KEY: None}
            result = [{'block': block, 'changes': [[key, values[key]] for key in keys]}]
        else:
            result = results[payload['method']]
        return {'jsonrpc': '2.0', 'id': payload['id'], 'result': result}

    client.transport = MagicMock(send=MagicMock(side_effect=respond))
    return {KusamaNodeName.DWELLIR: NodeNameAttributes(
        node_interface=client,
        weight_block=BlockNumber(100),
    )}


def test_get_account_balance(kusama_manager):
    balance = kusama_manager.get_account_balance(SUBSTRATE_ACC1_KSM_ADDR)
    assert balance == ACC1_KSM_AMOUNT


def test_get_accounts_balance_unreadable_account(polkadot_manager: SubstrateManager) -> None:
    """A stored address that is not an account address of the chain, such as an account
    index from before only account addresses were accepted, is skipped with a warning and
    does not stop the balances of the other accounts."""
    manager = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, [client := FakeRpcClient(
        values={ACC1_KSM_KEY: ACC1_KUSAMA_ACCOUNT_INFO},
    )])
    account_index = SubstrateAddress('1FnKC')
    assert manager.get_accounts_balance([
        SubstrateAddress(SUBSTRATE_ACC1_KSM_ADDR),
        account_index,
    ]) == {SUBSTRATE_ACC1_KSM_ADDR: ACC1_KSM_AMOUNT}
    assert client.queries == [([ACC1_KSM_KEY], BLOCK_HASH)]
    warnings = consume_warnings(manager.msg_aggregator)
    assert len(warnings) == 1
    assert warnings[0].startswith('Skipping the kusama balance of 1FnKC')

    # with only unreadable accounts no node is asked at all
    assert manager.get_accounts_balance([account_index]) == {}
    assert len(client.queries) == 1
    with pytest.raises(RemoteError, match='which is not a kusama account address') as e:
        manager.get_account_balance(account_index)

    assert e.value.cause == FailureCause.INVALID_INPUT


def test_get_accounts_balance(kusama_manager):
    account_balance = kusama_manager.get_accounts_balance([
        SUBSTRATE_ACC1_KSM_ADDR,
        SUBSTRATE_ACC2_KSM_ADDR,
    ])
    assert account_balance[SUBSTRATE_ACC1_KSM_ADDR] == ACC1_KSM_AMOUNT
    assert account_balance[SUBSTRATE_ACC2_KSM_ADDR] == ZERO


def test_get_chain_id(kusama_manager):
    chain_id = kusama_manager.get_chain_id()
    assert chain_id == 'Kusama Asset Hub'


def test_get_chain_properties(kusama_manager):
    chain_properties = kusama_manager.get_chain_properties()
    assert chain_properties.ss58_format == 2
    assert chain_properties.token == A_KSM
    assert chain_properties.token_decimals == FVal(12)


def test_get_last_block(kusama_manager):
    last_block = kusama_manager.get_last_block()
    assert last_block == BlockNumber(0x600000)


def test_accounts_balance_read_at_one_block(polkadot_manager: SubstrateManager) -> None:
    """All accounts are read in one request at the finalized head, free and reserved are
    summed and scaled by the token decimals, and an account with no storage is zero."""
    client = FakeRpcClient(values={ACC1_KSM_KEY: ACC1_KUSAMA_ACCOUNT_INFO})
    manager = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, [client])
    assert manager.get_accounts_balance([
        SubstrateAddress(SUBSTRATE_ACC1_KSM_ADDR),
        SubstrateAddress(SUBSTRATE_ACC2_KSM_ADDR),
    ]) == {SUBSTRATE_ACC1_KSM_ADDR: ACC1_KSM_AMOUNT, SUBSTRATE_ACC2_KSM_ADDR: ZERO}
    assert client.queries == [([ACC1_KSM_KEY, ACC2_KSM_KEY], BLOCK_HASH)]
    assert manager.get_account_balance(SubstrateAddress(SUBSTRATE_ACC1_KSM_ADDR)) == ACC1_KSM_AMOUNT  # noqa: E501
    assert manager.get_accounts_balance([]) == {}


@pytest.mark.parametrize('failing_client', [
    FakeRpcClient(error=SubstrateRpcError('connection reset', cause=FailureCause.NETWORK)),
    FakeRpcClient(error=SubstrateRpcError('method not found', cause=FailureCause.BAD_DATA)),
    FakeRpcClient(values={ACC1_KSM_KEY: '0x' + '00' * 72}),  # unknown account layout
    FakeRpcClient(values={ACC1_KSM_KEY: 'not hex'}),
])
def test_accounts_balance_fails_over(
        polkadot_manager: SubstrateManager,
        failing_client: FakeRpcClient,
) -> None:
    """A transport, RPC or decoding failure of one node moves on to the next node"""
    manager = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, [
        failing_client,
        FakeRpcClient(values={ACC1_KSM_KEY: ACC1_KUSAMA_ACCOUNT_INFO}),
    ])
    assert manager.get_account_balance(SubstrateAddress(SUBSTRATE_ACC1_KSM_ADDR)) == ACC1_KSM_AMOUNT  # noqa: E501

    failing_only = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, [failing_client])
    with pytest.raises(RemoteError, match='kusama request failed after trying the following nodes: dwellir'):  # noqa: E501
        failing_only.get_account_balance(SubstrateAddress(SUBSTRATE_ACC1_KSM_ADDR))


def test_unknown_account_layout_error(polkadot_manager: SubstrateManager) -> None:
    """An account layout rotki does not know fails closed, naming chain, node and runtime"""
    client = FakeRpcClient(values={ACC1_KSM_KEY: '0x' + '00' * 72})
    manager = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, [client])
    with pytest.raises(RemoteError) as e:
        manager.get_accounts_balance([SubstrateAddress(SUBSTRATE_ACC1_KSM_ADDR)])

    assert e.value.cause == FailureCause.UNSUPPORTED
    message = str(e.value)
    assert 'node at endpoint https://fake.node' in message
    assert f'specVersion {SPEC_VERSION} at block {BLOCK_HASH}' in message
    assert '72 bytes long' in message


def test_polkadot_and_kusama_query_concurrently(polkadot_manager: SubstrateManager) -> None:
    """Polkadot and Kusama balance queries run at the same time. Each query waits on a
    barrier both must reach, which would time out if they were serialized."""
    for _ in range(20):
        barrier = Barrier(2, timeout=5)
        kusama = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, [FakeRpcClient(
            values={ACC1_KSM_KEY: ACC1_KUSAMA_ACCOUNT_INFO},
            barrier=barrier,
        )])
        polkadot = _make_manager(polkadot_manager, SupportedBlockchain.POLKADOT, [FakeRpcClient(
            values={ACC1_DOT_KEY: ACC1_KUSAMA_ACCOUNT_INFO},
            barrier=barrier,
        )])
        kusama_task = spawn(kusama.get_account_balance, SubstrateAddress(SUBSTRATE_ACC1_KSM_ADDR))
        polkadot_task = spawn(
            polkadot.get_account_balance,
            SubstrateAddress(SUBSTRATE_ACC1_DOT_ADDR),
        )
        assert result_of(kusama_task) == ACC1_KSM_AMOUNT
        assert result_of(polkadot_task) == ACC1_KSM_AMOUNT * 100  # DOT has 10 decimals


def test_invalid_endpoint_scheme(polkadot_manager: SubstrateManager) -> None:
    with pytest.raises(RemoteError, match='Unsupported Substrate node url scheme') as e:
        polkadot_manager._get_node_interface('ftp://node.example')

    assert e.value.cause == FailureCause.INVALID_INPUT


@pytest.mark.parametrize('endpoint', [
    'ws://localhost:99999',
    'ws://example.com:abc',
    'ws://[::1',
])
def test_set_malformed_websocket_endpoint(
        polkadot_manager: SubstrateManager,
        endpoint: str,
) -> None:
    """A typo in the endpoint of the own node is reported as invalid input"""
    with pytest.raises(RemoteError, match='can not connect to node at endpoint') as e:
        polkadot_manager.set_rpc_endpoint(endpoint)

    assert e.value.cause == FailureCause.INVALID_INPUT
    assert polkadot_manager.own_rpc_endpoint != endpoint


@pytest.mark.parametrize('valid', [True, False])
def test_replace_own_rpc_endpoint(polkadot_manager: SubstrateManager, valid: bool) -> None:
    """Keep the original connection until a replacement has passed its checks."""
    manager = _make_manager(polkadot_manager, SupportedBlockchain.POLKADOT, [])
    original, replacement = [
        MagicMock(
            url=url,
            system_chain=MagicMock(return_value=chain),
            block_number=MagicMock(return_value=100),
        ) for url, chain in (
            ('https://first.node', 'Polkadot'),
            ('https://second.node', 'Polkadot' if valid else 'Kusama'),
        )
    ]
    with patch.object(manager, '_get_node_interface', side_effect=[original, replacement]):
        manager.set_rpc_endpoint(original.url)
        manager.set_rpc_endpoint(original.url)
        if valid:
            manager.set_rpc_endpoint(replacement.url)
            active, closed = replacement, original
        else:
            with pytest.raises(RemoteError, match='unexpected chain'):
                manager.set_rpc_endpoint(replacement.url)
            active, closed = original, replacement

    active.close.assert_not_called()
    closed.close.assert_called_once_with()
    assert manager.own_rpc_endpoint == active.url
    assert manager.available_node_attributes_map[PolkadotNodeName.OWN].node_interface is active
    assert manager.available_nodes_call_order[0][1].node_interface is active


def test_cleared_own_rpc_ignores_pending_startup_connection(
        polkadot_manager: SubstrateManager,
) -> None:
    manager = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, [])
    manager.own_rpc_endpoint = 'https://old.node'
    endpoint = manager._get_node_endpoint(KusamaNodeName.OWN)
    manager.set_rpc_endpoint('')
    with patch.object(manager, '_get_node_interface', return_value=MagicMock(
        url=endpoint,
        system_chain=MagicMock(return_value='Kusama'),
        block_number=MagicMock(return_value=100),
    )):
        manager._connect_node(KusamaNodeName.OWN, endpoint)

    assert manager.available_nodes_call_order == []
    assert manager.available_node_attributes_map == {}


def test_public_node_startup_does_not_restore_retired_node(
        polkadot_manager: SubstrateManager,
) -> None:
    manager = _make_manager(polkadot_manager, SupportedBlockchain.POLKADOT, [])
    original, public, replacement = [
        MagicMock(
            url=f'https://{name}.node',
            system_chain=MagicMock(return_value='Polkadot'),
            block_number=MagicMock(return_value=100),
        ) for name in ('original', 'public', 'replacement')
    ]
    sorting, retired = Event(), Event()
    original.close.side_effect = retired.set

    def pause_first_sort(*args, **kwargs):
        if not sorting.is_set():
            sorting.set()
            retired.wait(timeout=0.25)
        return sorted(*args, **kwargs)

    with patch.object(manager, '_get_node_interface', side_effect=[original, public, replacement]):
        manager.set_rpc_endpoint(original.url)
        with patch('rotkehlchen.chain.substrate.manager.sorted', pause_first_sort, create=True):
            task = spawn(manager._connect_node, PolkadotNodeName.DWELLIR, public.url)
            assert sorting.wait(timeout=5)
            manager.set_rpc_endpoint(replacement.url)
            result_of(task)

    assert [entry.node_interface for _, entry in manager.available_nodes_call_order] == [
        replacement, public,
    ]


def test_close_closes_all_nodes(polkadot_manager: SubstrateManager) -> None:
    """Closing the manager closes every connected node, and also one whose connection
    was still being made at that time"""
    clients = [MagicMock(), MagicMock()]
    manager = _make_manager(polkadot_manager, SupportedBlockchain.KUSAMA, clients)

    def close_while_connecting() -> int:
        manager.close()
        return 100

    connecting = MagicMock(
        url='https://late.node',
        system_chain=MagicMock(return_value='Kusama Asset Hub'),
        block_number=MagicMock(side_effect=close_while_connecting),
    )
    with patch.object(manager, '_get_node_interface', return_value=connecting):
        manager._connect_node_or_raise(KusamaNodeName.OWN, 'https://late.node')

    for client in (*clients, connecting):
        client.close.assert_called_once_with()


def test_set_available_nodes_call_order(kusama_manager):
    """Test `_set_available_nodes_call_order()` sets the available nodes sorted
    by preference; currently own node first and then by the highest 'weight_block'.
    """
    # Due to `available_node_attributes_map` is a dict we must fake a key for
    # testing purposes as currently KusamaNodeName only has PARITY
    fake_kusama_node_name = object()
    node_attrs_item_1 = (
        KusamaNodeName.OWN,
        NodeNameAttributes(
            node_interface=object(),
            weight_block=1000,
        ),
    )
    node_attrs_item_2 = (
        fake_kusama_node_name,
        NodeNameAttributes(
            node_interface=object(),
            weight_block=750,
        ),
    )
    node_attrs_item_3 = (
        KusamaNodeName.DWELLIR,
        NodeNameAttributes(
            node_interface=object(),
            weight_block=1000,
        ),
    )
    node_attrs_items = [node_attrs_item_3, node_attrs_item_2, node_attrs_item_1]
    available_node_attributes_map = dict(node_attrs_items)
    kusama_manager.available_node_attributes_map = available_node_attributes_map
    kusama_manager._set_available_nodes_call_order()

    assert kusama_manager.available_nodes_call_order == [
        node_attrs_item_1,
        node_attrs_item_3,
        node_attrs_item_2,
    ]


def test_check_node_synchronization(polkadot_manager: SubstrateManager) -> None:
    """Test that a node is checked for synchronization against the already
    connected nodes, warning only if it lags behind them more than the threshold.
    """
    node_interface = MagicMock(url='https://lagging.node')
    with patch.object(polkadot_manager, '_get_last_block', return_value=BlockNumber(1000)):
        # no other connected nodes to compare against
        assert polkadot_manager._check_node_synchronization(node_interface) == 1000
        assert consume_warnings(polkadot_manager.msg_aggregator) == []

        polkadot_manager.available_node_attributes_map[PolkadotNodeName.DWELLIR] = NodeNameAttributes(  # noqa: E501
            node_interface=MagicMock(),
            weight_block=BlockNumber(1010),
        )  # within the threshold
        assert polkadot_manager._check_node_synchronization(node_interface) == 1000
        assert consume_warnings(polkadot_manager.msg_aggregator) == []

        polkadot_manager.available_node_attributes_map[PolkadotNodeName.ONFINALITY] = NodeNameAttributes(  # noqa: E501
            node_interface=MagicMock(),
            weight_block=BlockNumber(1011),
        )  # beyond the threshold
        assert polkadot_manager._check_node_synchronization(node_interface) == 1000
        assert consume_warnings(polkadot_manager.msg_aggregator) == [(
            'Found that polkadot node at endpoint https://lagging.node is not synced with '
            'the chain. Node last block is 1000, while other connected nodes are at block '
            '1011. Balances and other queries may be incorrect.'
        )]


@pytest.mark.parametrize(('endpoint', 'formatted_endpoint'), [
    ('', 'http://'),
    ('localhost:9933', 'http://localhost:9933'),
    ('http://localhost:9933', 'http://localhost:9933'),
])
def test_format_own_rpc_endpoint(endpoint, formatted_endpoint):
    assert formatted_endpoint == SubstrateManager._format_own_rpc_endpoint(endpoint)


def test_connect_to_own_node(polkadot_manager: SubstrateManager, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(polkadot_manager, '_connect_node', MagicMock())
    polkadot_manager.connect_at_start = [PolkadotNodeName.OWN, PolkadotNodeName.DWELLIR]
    polkadot_manager.own_rpc_endpoint = ''
    polkadot_manager.attempt_connections()
    assert [task.task_name for task in polkadot_manager.task_supervisor.tasks] == ['polkadot manager connection to dwellir node']  # noqa: E501
    polkadot_manager.task_supervisor.clear()
    # clear() latches cancel-at-registration for teardown; lift it so the
    # connection tasks spawned below are not cancelled at birth
    polkadot_manager.task_supervisor.allow_new_tasks()
    polkadot_manager.task_supervisor.tasks = []
    polkadot_manager.own_rpc_endpoint = 'http://localhost:1234'
    polkadot_manager.attempt_connections()
    assert [task.task_name for task in polkadot_manager.task_supervisor.tasks] == [
        'polkadot manager connection to own node node',
        'polkadot manager connection to dwellir node',
    ]


def test_http_client_makes_a_single_attempt() -> None:
    """A dead node fails after one connect timeout, so the manager moves on to the next
    node at once instead of waiting out connect retries."""
    client = SubstrateRpcClient(url='https://node.example', timeout=1)
    retries = client.transport.session.get_adapter('https://node.example').max_retries  # type: ignore[attr-defined]  # http transport
    assert (retries.connect, retries.read, retries.status) == (0, False, 0)
