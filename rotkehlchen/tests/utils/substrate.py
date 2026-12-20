import logging
import time
from typing import TYPE_CHECKING

from rotkehlchen.chain.substrate.types import (
    KusamaNodeName,
    NodeName,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.chain.substrate.manager import SubstrateManager

NODE_CONNECTION_TIMEOUT = 15

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


# Accounts
SUBSTRATE_ACC1_PUBLIC_KEY = '0xa6659e4c3f22c2aa97d54a36e31ab57a617af62bd43ec62ed570771492069270'
SUBSTRATE_ACC1_DOT_ADDR = '14mB8stSf1vdP7WzbVr82YPgGGF7cBK9N7KxiVEac9UQgYj7'
SUBSTRATE_ACC1_KSM_ADDR = 'GLVeryFRbg5hEKvQZcAnLvXZEXhiYaBjzSDwrXBXrfPF7wj'
SUBSTRATE_ACC2_PUBLIC_KEY = '0x203066b0a657bdbdbe9974c20a2644881f384f9b206c7c394054c0d411d7bc6e'
SUBSTRATE_ACC2_DOT_ADDR = '13rGYiGMwLkHbt5Q5rcdyS4Tq7kmJgdE4d4tLex6Pwa7cVZA'
SUBSTRATE_ACC2_KSM_ADDR = 'DJXRnqb3aTRpQfZtfZKFB3rXrDcdKjyS7C3BrrB5oWMDrxJ'

# Use multiple public nodes for tests
KUSAMA_TEST_NODES = (
    KusamaNodeName.DWELLIR,
    KusamaNodeName.ONFINALITY,
    KusamaNodeName.STAKEWORLD,
)

KUSAMA_SS58_FORMAT = 2
POLKADOT_SS58_FORMAT = 2
KUSAMA_MAIN_ASSET_DECIMALS = 12
KUSAMA_DEFAULT_OWN_RPC_ENDPOINT = 'http://localhost:9933'
KUSAMA_TEST_RPC_ENDPOINT = 'https://assethub-kusama.api.onfinality.io/rpc?apikey=4f8b5736-9951-4a54-b789-0a384c50c4ed'  # made byq lef for testing # noqa: E501


def wait_until_all_substrate_nodes_connected(
        substrate_manager_connect_at_start: Sequence[NodeName],
        substrate_manager: SubstrateManager,
        timeout: int = NODE_CONNECTION_TIMEOUT,
) -> None:
    """Wait until all substrate nodes are connected or until a timeout is hit"""
    all_nodes: set[NodeName] = set(substrate_manager_connect_at_start)
    connected: set[NodeName] = set()
    deadline = time.monotonic() + timeout
    while connected != all_nodes:
        if time.monotonic() >= deadline:
            not_connected_nodes = all_nodes - connected
            log.info(
                '%s manager failed to connect to nodes: %s due to timeout of %s',
                substrate_manager.chain,
                ','.join(str(node) for node in not_connected_nodes),
                NODE_CONNECTION_TIMEOUT,
            )
            return

        for node in substrate_manager_connect_at_start:
            if node in substrate_manager.available_node_attributes_map:
                connected.add(node)

        time.sleep(0.1)
