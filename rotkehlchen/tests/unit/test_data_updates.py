import json
import logging
from contextlib import ExitStack
from contextvars import copy_context
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import MagicMock, patch

import pytest
from packaging.version import Version

from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.assets.asset import EvmToken
from rotkehlchen.assets.spam_assets import update_spam_assets as real_update_spam_assets
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.types import NodeName, WeightedNode
from rotkehlchen.chain.mixins.rpc_nodes import RPCManagerMixin, RPCNode, SolanaNodeCapabilities
from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
from rotkehlchen.concurrency import CancellationToken, TaskCancelledError, run_cancellable
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import ConflictType
from rotkehlchen.db.filtering import AccountingRulesFilterQuery, AddressbookFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.unresolved_conflicts import DBRemoteConflicts
from rotkehlchen.db.updates import (
    PENDING_RPC_NODES_UPDATE,
    SPAM_ASSETS_UPDATE_BATCH_SIZE,
    RotkiDataUpdater,
    UpdateType,
)
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.types import deserialize_location_identifier
from rotkehlchen.tasks.manager import TaskManager
from rotkehlchen.tasks.utils import prefetch_scheduler_task_timestamps
from rotkehlchen.tests.api.test_connector_asset_mappings import NUM_PACKAGED_ASSETS_MAPPINGS
from rotkehlchen.tests.utils.factories import make_ethereum_event, make_evm_address
from rotkehlchen.tests.utils.messages import consume_warnings
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    AddressbookEntry,
    ChainID,
    SupportedBlockchain,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now
from rotkehlchen.utils.version_check import VersionCheckResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor

ETHEREUM_SPAM_ASSET_ADDRESS = make_evm_address()
OPTIMISM_SPAM_ASSET_ADDRESS = make_evm_address()

ADDRESSBOOK_ADDRESS_1 = make_evm_address()
ADDRESSBOOK_ADDRESS_2 = make_evm_address()

REMOTE_ADDRESSBOOK = [
    AddressbookEntry(
        name='Remote name that doesnt conflict with anything',
        address=ADDRESSBOOK_ADDRESS_1,
        blockchain=SupportedBlockchain.ETHEREUM,
    ), AddressbookEntry(
        name='Remote name that has a conflict, and it should replace the local name',
        address=ADDRESSBOOK_ADDRESS_2,
        blockchain=SupportedBlockchain.OPTIMISM,
    ), AddressbookEntry(
        name='Remote name that has a conflict, but the local name should be preferred',
        address=ADDRESSBOOK_ADDRESS_2,
        blockchain=SupportedBlockchain.ETHEREUM,
    ),
]
SERIALIZED_REMOTE_ADDRESSBOOK = [
    {
        'address': ADDRESSBOOK_ADDRESS_1,
        'blockchain': 'ETH',
        'new_name': 'Remote name that doesnt conflict with anything',
    }, {
        'address': ADDRESSBOOK_ADDRESS_2,
        'blockchain': 'OPTIMISM',
        'new_name': 'Remote name that has a conflict, and it should replace the local name',
        'old_name': 'Local name that has a conflict and should be replaced by the remote name',
    }, {
        'address': ADDRESSBOOK_ADDRESS_2,
        'blockchain': 'ETH',
        'new_name': 'Remote name that has a conflict, but the local name should be preferred',
    },
]


ABI_DATA = [
    {'id': 1, 'name': 'ABI1', 'value': '[{"inputs":[{"internalType":"address","name":"_factory","type":"address"}]'},  # noqa: E501
    {'id': 2, 'name': 'ABI2', 'value': '[{"name":"BasePoolAdded","inputs":[{"name":"base_pool","type":"address","indexed":false}],"anonymous":false,"type":"event"}]'},  # noqa: E501
]
CONTRACT_DATA = [
    {'address': '0x4bBa290826C253BD854121346c370a9886d1bC26', 'chain_id': 1, 'abi': 1, 'deployed_block': 1000},  # noqa: E501
    {'address': '0xc37b40ABdB939635068d3c5f13E7faF686F03B65', 'chain_id': 10, 'abi': 1, 'deployed_block': 20},  # noqa: E501
    {'address': '0x19e4057A38a730be37c4DA690b103267AAE1d75d', 'chain_id': 1, 'abi': 2, 'deployed_block': None},  # noqa: E501
]


SPAM_ASSET_MOCK_DATA = {
    'spam_assets': [
        {
            'address': ETHEREUM_SPAM_ASSET_ADDRESS,
            'name': '$ ClaimUniLP.com',
            'symbol': '$ ClaimUniLP.com - Visit to claim',
            'decimals': 18,
        }, {
            'address': OPTIMISM_SPAM_ASSET_ADDRESS,
            'name': 'spooky-v3.xyz',
            'symbol': 'Visit https://spooky-v3.xyz and claim rewards',
            'decimals': 18,
            'chain': 'optimism',
        },
    ],
}

RPC_NODE_MOCK_DATA = {
    'rpc_nodes': [
        {
            'name': 'pocket network',
            'endpoint': 'https://eth-mainnet.gateway.pokt.network/v1/5f3453978e354ab992c4da79',
            'weight': 0.50,
            'owned': False,
            'active': True,
            'blockchain': 'ETH',
        }, {
            'name': 'alchemy free',
            'endpoint': 'https://mainnet.optimism.io',
            'weight': 0.50,
            'owned': False,
            'active': True,
            'blockchain': 'OPTIMISM',
        },
    ],
}

CONTRACTS_MOCK_DATA = {
    'contracts': {
        'abis_data': ABI_DATA,
        'contracts_data': CONTRACT_DATA,
    },
}

ACCOUNTING_RULES_DATA = {
    'accounting_rules': [
        {
            'event_type': HistoryEventType.SPEND.serialize(),
            'event_subtype': HistoryEventSubType.FEE.serialize(),
            'counterparty': 'test_counterparty',
            'taxable': True,
            'count_entire_amount_spend': True,
            'count_cost_basis_pnl': True,
            'method': 'spend',
            'accounting_treatment': None,
            'links': {'count_cost_basis_pnl': 'include_crypto2crypto'},
        }, {
            'event_type': HistoryEventType.SPEND.serialize(),
            'event_subtype': HistoryEventSubType.RETURN_WRAPPED.serialize(),
            'counterparty': 'test_counterparty',
            'taxable': False,
            'count_entire_amount_spend': True,
            'count_cost_basis_pnl': True,
            'method': 'spend',
            'accounting_treatment': None,
        }, {
            'event_type': HistoryEventType.RECEIVE.serialize(),
            'event_subtype': HistoryEventSubType.RECEIVE_WRAPPED.serialize(),
            'counterparty': 'test_counterparty',
            'taxable': False,
            'count_entire_amount_spend': True,
            'count_cost_basis_pnl': True,
            'method': 'acquisition',
            'accounting_treatment': None,
        },
    ],
}

LOCATION_ASSET_MAPPINGS_DATA: dict[str, dict[str, list[dict[str, Any]]]] = {
    'location_asset_mappings': {
        'additions': [
            {
                'asset': 'eip155:1/erc20:0x15D4c048F83bd7e37d49eA4C83a07267Ec4203dA',  # already existing  # noqa: E501
                'location': 'kucoin',
                'location_symbol': 'GALAX',
            }, {
                'asset': 'eip155:1/erc20:0x16ECCfDbb4eE1A85A33f3A9B21175Cd7Ae753dB4',
                'location': None,
                'location_symbol': 'ROUTED',
            }, {
                'asset': 'eip155:1/erc20:0x16ECCfDbb4eE1A85A33f3A9B21175Cd7Ae753dB4',
                'location': 'kraken',
                'location_symbol': 'ROUTED',
            },
        ],
        'updates': [
            {
                'asset': f'eip155:1/erc20:{ZERO_ADDRESS}',
                'location': 'kucoin',
                'location_symbol': 'ROUTE',
            }, {
                'asset': f'eip155:1/erc20:{ZERO_ADDRESS}',
                'location': 'kraken',
                'location_symbol': 'ATOM',
            },
        ],
        'deletions': [
            {
                'location': 'binance',
                'location_symbol': 'MOD',
            }, {
                'location': 'binance',
                'location_symbol': 'BQX',
            },
        ],
    },
}

COUNTERPARTY_ASSET_MAPPINGS_DATA: dict[str, dict[str, list[dict[str, Any]]]] = {
    'counterparty_asset_mappings': {
        'additions': [
            {
                'asset': 'HYPE',
                'counterparty': 'hyperliquid',
                'counterparty_symbol': 'HYPE',
            }, {
                'asset': 'eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831',
                'counterparty': 'hyperliquid',
                'counterparty_symbol': 'USDC',
            },
        ],
    },
}


def make_single_mock_github_data_response(target: UpdateType):
    """Creates a mocking function for a single update type for github requests."""
    def mock_github_data_response(url, timeout):  # pylint: disable=unused-argument
        if 'info' in url:
            data = {
                'spam_assets': {'latest': 1 if target == UpdateType.SPAM_ASSETS else 0},
                'rpc_nodes': {'latest': 1 if target == UpdateType.RPC_NODES else 0},
                'contracts': {'latest': 1 if target == UpdateType.CONTRACTS else 0},
                'global_addressbook': {'latest': 1 if target == UpdateType.GLOBAL_ADDRESSBOOK else 0},  # noqa: E501
                'accounting_rules': {'latest': 1 if target == UpdateType.ACCOUNTING_RULES else 0},
                'location_asset_mappings': {'latest': 1 if target == UpdateType.LOCATION_ASSET_MAPPINGS else 0},  # noqa: E501
                'counterparty_asset_mappings': {'latest': 1 if target == UpdateType.COUNTERPARTY_ASSET_MAPPINGS else 0},  # noqa: E501
            }
        elif 'spam_assets/v' in url:
            data = SPAM_ASSET_MOCK_DATA
        elif 'rpc_nodes/v' in url:
            data = RPC_NODE_MOCK_DATA
        elif 'contracts/v' in url:
            data = CONTRACTS_MOCK_DATA
        elif 'global_addressbook/v' in url:
            data = {'global_addressbook': SERIALIZED_REMOTE_ADDRESSBOOK}
        elif 'accounting_rules/v' in url:
            data = ACCOUNTING_RULES_DATA
        elif 'location_asset_mappings/v' in url:
            data = LOCATION_ASSET_MAPPINGS_DATA
        elif 'counterparty_asset_mappings/v' in url:
            data = COUNTERPARTY_ASSET_MAPPINGS_DATA
        else:
            raise AssertionError(f'Unknown {url=} during test')

        return MockResponse(200, json.dumps(data))

    return mock_github_data_response


def make_mock_github_response(latest: int, min_version: str | None = None, max_version: str | None = None) -> Callable:  # noqa: E501
    """Creates a mocking function for all update types for github requests."""
    def mock_github_response(url, timeout):  # pylint: disable=unused-argument
        if 'info' in url:
            result = {}
            for update_type in UpdateType:
                entry = {'latest': latest}
                for i in range(1, latest + 1):
                    if min_version or max_version:
                        if 'limits' not in entry:  # not using defaultdict to see that if missing it's also handled by the code fine  # noqa: E501
                            entry['limits'] = {}
                        entry['limits'][i] = {}
                        if min_version:
                            entry['limits'][i]['min_version'] = min_version
                        if max_version:
                            entry['limits'][i]['max_version'] = max_version
                result[update_type.value] = entry
        elif 'spam_assets/v' in url:
            result = SPAM_ASSET_MOCK_DATA
        elif 'rpc_nodes/v' in url:
            result = RPC_NODE_MOCK_DATA
        elif 'contracts/v' in url:
            result = CONTRACTS_MOCK_DATA
        elif 'global_addressbook/v' in url:
            result = {'global_addressbook': SERIALIZED_REMOTE_ADDRESSBOOK}
        elif 'accounting_rules/v' in url:
            result = ACCOUNTING_RULES_DATA
        elif 'location_asset_mappings/v' in url:
            result = LOCATION_ASSET_MAPPINGS_DATA
        elif 'counterparty_asset_mappings/v' in url:
            result = COUNTERPARTY_ASSET_MAPPINGS_DATA
        else:
            raise AssertionError(f'Unknown {url=} during test')

        return MockResponse(200, json.dumps(result))

    return mock_github_response


def reset_update_type_mappings(data_updater: RotkiDataUpdater) -> None:
    """Need to use this after mocking so that the mapping points to the mocked methods"""
    data_updater.update_type_mappings = {
        UpdateType.SPAM_ASSETS: data_updater.update_spam_assets,
        UpdateType.RPC_NODES: data_updater.update_rpc_nodes,
        UpdateType.CONTRACTS: data_updater.update_contracts,
        UpdateType.GLOBAL_ADDRESSBOOK: data_updater.update_global_addressbook,
        UpdateType.ACCOUNTING_RULES: data_updater.update_accounting_rules,
        UpdateType.LOCATION_ASSET_MAPPINGS: data_updater.update_location_asset_mappings,
        UpdateType.COUNTERPARTY_ASSET_MAPPINGS: data_updater.update_counterparty_asset_mappings,
    }


def test_update_type_mappings_is_complete(data_updater: RotkiDataUpdater) -> None:
    """Test that all UpdateType values have a mapping in RotkiDataUpdater"""
    for update_type in tuple(UpdateType):
        assert update_type in data_updater.update_type_mappings, f'{update_type} is not in the mapping'  # noqa: E501


def test_update_spam_assets(data_updater: RotkiDataUpdater) -> None:
    """
    Test that spam assets for different chains have been correctly populated
    """
    # consume warnings from other tests
    consume_warnings(data_updater.msg_aggregator)

    # check that spam assets don't exist before
    eth_spam_token_id = evm_address_to_identifier(ETHEREUM_SPAM_ASSET_ADDRESS, ChainID.ETHEREUM, TokenKind.ERC20)  # noqa: E501
    op_spam_token_id = evm_address_to_identifier(OPTIMISM_SPAM_ASSET_ADDRESS, ChainID.OPTIMISM, TokenKind.ERC20)  # noqa: E501
    with pytest.raises(UnknownAsset):
        EvmToken(eth_spam_token_id)
    with pytest.raises(UnknownAsset):
        EvmToken(op_spam_token_id)

    with data_updater.user_db.conn.read_ctx() as cursor:  # warm the ignored assets cache to check the update invalidates it  # noqa: E501
        assert eth_spam_token_id not in data_updater.user_db.get_ignored_asset_ids(cursor)

    # set a high version of the globaldb to avoid conflicts with future changes
    with patch('requests.get', wraps=make_single_mock_github_data_response(UpdateType.SPAM_ASSETS)):  # noqa: E501
        data_updater.check_for_updates()

    ethereum_token = EvmToken(eth_spam_token_id)
    optimism_token = EvmToken(op_spam_token_id)

    assert ethereum_token.protocol == SPAM_PROTOCOL
    assert optimism_token.protocol == SPAM_PROTOCOL

    with data_updater.user_db.conn.read_ctx() as cursor:
        cursor.execute('SELECT identifier FROM assets WHERE identifier IN (?, ?)', (eth_spam_token_id, op_spam_token_id))  # noqa: E501
        assert cursor.fetchall() == [(eth_spam_token_id,), (op_spam_token_id,)]
        # the ignored assets cache was invalidated so the new spam assets are visible
        assert {eth_spam_token_id, op_spam_token_id} <= data_updater.user_db.get_ignored_asset_ids(cursor)  # noqa: E501


def test_updates_run(data_updater: RotkiDataUpdater) -> None:
    """
    Check that the invdividual update functions execute as many times as needed
    due to latest. This is also a way to check the subsequent tests for updates
    not executing are valid
    """
    times = 2
    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=make_mock_github_response(latest=times)))
        patches = [
            stack.enter_context(patch.object(data_updater, f'update_{update_type.value}'))
            for update_type in UpdateType
        ]
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates()

    assert all(patch.call_count == times for patch in patches)
    with data_updater.user_db.conn.read_ctx() as cursor:
        cursor.execute(  # make sure latest DB value is also changed
            f'SELECT value from settings WHERE name IN({", ".join("?" * len(UpdateType))})',
            [x.serialize() for x in UpdateType],
        )
        assert {x[0] for x in cursor} == {'2'}


def test_no_update_due_to_update_version(data_updater: RotkiDataUpdater) -> None:
    """Check that the updates don't execute if we have a higher update version locally"""
    # set a higher last version applied
    with data_updater.user_db.conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'INSERT OR REPLACE INTO settings(name, value) VALUES (?, ?)',
            [
                (UpdateType.SPAM_ASSETS.serialize(), 999),
                (UpdateType.RPC_NODES.serialize(), 999),
                (UpdateType.CONTRACTS.serialize(), 999),
                (UpdateType.GLOBAL_ADDRESSBOOK.serialize(), 999),
                (UpdateType.ACCOUNTING_RULES.serialize(), 999),
                (UpdateType.LOCATION_ASSET_MAPPINGS.serialize(), 999),
                (UpdateType.COUNTERPARTY_ASSET_MAPPINGS.serialize(), 999),
            ],
        )
    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=make_mock_github_response(latest=1)))
        patches = [
            stack.enter_context(patch.object(data_updater, f'update_{update_type.value}'))
            for update_type in UpdateType
        ]
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates()

    assert all(patch.call_count == 0 for patch in patches)
    with data_updater.user_db.conn.read_ctx() as cursor:
        cursor.execute(  # also make sure latest DB value is not changed
            f'SELECT value from settings WHERE name IN({", ".join("?" * len(UpdateType))})',
            [x.serialize() for x in UpdateType],
        )
        assert {x[0] for x in cursor} == {'999'}


@pytest.mark.parametrize('our_version', ['1.35.0'])  # set a normal version for CI
@pytest.mark.parametrize('version_limits', [
    {'min_version': '99.99.99'},
    {'max_version': '1.0.0'},
])
def test_no_update_due_to_rotki_version_limits(
        data_updater: RotkiDataUpdater,
        version_limits: dict[str, str],
) -> None:
    """Check updates don't execute if our rotki version is outside the min/max limits"""
    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=make_mock_github_response(latest=1, **version_limits)))  # noqa: E501
        patches = [
            stack.enter_context(patch.object(data_updater, f'update_{update_type.value}'))
            for update_type in UpdateType
        ]
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates()

    assert all(patch.call_count == 0 for patch in patches)
    with data_updater.user_db.conn.read_ctx() as cursor:
        cursor.execute(  # also make sure latest DB value is not changed
            f'SELECT value from settings WHERE name IN({", ".join("?" * len(UpdateType))})',
            [x.serialize() for x in UpdateType],
        )
        assert {x[0] for x in cursor} == set()


def _applied_update_versions(data_updater: RotkiDataUpdater) -> dict[str, str]:
    """Returns the applied version recorded in the DB for each update category that has one"""
    with data_updater.user_db.conn.read_ctx() as cursor:
        return dict(cursor.execute(
            f'SELECT name, value FROM settings WHERE name IN ({", ".join("?" * len(UpdateType))})',
            [x.serialize() for x in UpdateType],
        ))


@pytest.mark.parametrize('failure', [DeserializationError('invalid weight'), KeyError('weight')])
def test_failed_rpc_nodes_update_is_retried(
        data_updater: RotkiDataUpdater,
        caplog,
        failure: Exception,
) -> None:
    """A failed RPC nodes update leaves its version pending for a retry.

    Its version is not marked as applied and no later version of it is applied on top of the gap,
    while accounting rules and the rest of the independent categories are updated as always.
    """
    latest = 2
    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=make_mock_github_response(latest=latest)))
        broken = stack.enter_context(patch.object(
            data_updater,
            'update_rpc_nodes',
            side_effect=failure,
        ))
        others = [
            stack.enter_context(patch.object(data_updater, f'update_{update_type.value}'))
            for update_type in UpdateType if update_type != UpdateType.RPC_NODES
        ]
        reset_update_type_mappings(data_updater)
        with caplog.at_level(logging.ERROR):
            data_updater.check_for_updates()

    assert broken.call_count == 1, 'later versions must not be applied on top of a failed one'
    assert 'Failed to apply rpc_nodes update v1.' in caplog.text
    assert all(patch.call_count == latest for patch in others)
    versions = _applied_update_versions(data_updater)
    assert versions == {
        update_type.serialize(): str(latest)
        for update_type in UpdateType if update_type != UpdateType.RPC_NODES
    }
    assert consume_warnings(data_updater.msg_aggregator) == [
        'Failed to update rpc nodes. It will be retried later.',
    ]

    # with the category working again the next check applies all the versions left pending
    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=make_mock_github_response(latest=latest)))
        retried = stack.enter_context(patch.object(data_updater, 'update_rpc_nodes'))
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates()

    assert retried.call_count == latest
    assert _applied_update_versions(data_updater)[UpdateType.RPC_NODES.serialize()] == str(latest)
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS,
        ) is None


@pytest.mark.parametrize('failure_mode', ['download', 'missing_payload', 'array_payload'])
def test_failed_rpc_nodes_download_is_retried(
        data_updater: RotkiDataUpdater,
        caplog,
        failure_mode: str,
) -> None:
    """A failed download or a missing payload for a version stops its whole category.

    The failed version is not marked as applied and later versions are not applied on top of the
    gap, while the independent categories still update. With the download working again the next
    check applies all the versions left pending.
    """
    latest = 2
    valid_response = make_mock_github_response(latest=latest)

    def mock_github_response(url, timeout):  # pylint: disable=unused-argument
        if 'rpc_nodes/v1' in url:
            if failure_mode == 'download':
                return MockResponse(404, 'Not found')  # query_file turns this into RemoteError
            return MockResponse(200, json.dumps(
                [] if failure_mode == 'array_payload' else {},
            ))  # a file without the rpc_nodes key
        return valid_response(url, timeout)

    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=mock_github_response))
        broken = stack.enter_context(patch.object(data_updater, 'update_rpc_nodes'))
        others = [
            stack.enter_context(patch.object(data_updater, f'update_{update_type.value}'))
            for update_type in UpdateType if update_type != UpdateType.RPC_NODES
        ]
        reset_update_type_mappings(data_updater)
        with caplog.at_level(logging.ERROR):
            data_updater.check_for_updates()

    assert broken.call_count == 0, 'later versions must not be applied on top of a failed one'
    if failure_mode == 'download':
        assert 'Failed to download rpc_nodes update v1 due to ' in caplog.text
    else:
        assert 'does not contain rpc_nodes key' in caplog.text
    assert all(patch.call_count == latest for patch in others)
    assert _applied_update_versions(data_updater) == {
        update_type.serialize(): str(latest)
        for update_type in UpdateType if update_type != UpdateType.RPC_NODES
    }
    assert consume_warnings(data_updater.msg_aggregator) == [
        'Failed to update rpc nodes. It will be retried later.',
    ]

    # with the download working again the next check applies all the versions left pending
    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=make_mock_github_response(latest=latest)))
        retried = stack.enter_context(patch.object(data_updater, 'update_rpc_nodes'))
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates()

    assert retried.call_count == latest
    assert _applied_update_versions(data_updater)[UpdateType.RPC_NODES.serialize()] == str(latest)


@pytest.mark.parametrize('bad_info', [
    [],
    {'latest': '1'},
    {'latest': 1, 'limits': []},
    {'latest': 1, 'limits': {'1': []}},
    {'latest': 1, 'limits': {'1': {'min_version': 'not-a-version'}}},
])
def test_broken_update_info_does_not_stop_the_rest(
        data_updater: RotkiDataUpdater,
        bad_info: Any,
) -> None:
    """A category with unusable update metadata is skipped without aborting the whole batch.

    The failed category stays pending and an hourly retry is scheduled.
    """
    valid_response = make_mock_github_response(latest=1)

    def mock_github_response(url, timeout):  # pylint: disable=unused-argument
        response = valid_response(url, timeout)
        if 'info' in url:
            info = json.loads(response.text)
            info['rpc_nodes'] = bad_info
            return MockResponse(200, json.dumps(info))

        return response

    with ExitStack() as stack:
        stack.enter_context(patch('requests.get', wraps=mock_github_response))
        patches = {
            update_type: stack.enter_context(patch.object(data_updater, f'update_{update_type.value}'))  # noqa: E501
            for update_type in UpdateType
        }
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates()

    assert patches[UpdateType.RPC_NODES].call_count == 0
    assert {
        update_type for update_type, patch in patches.items() if patch.call_count == 1
    } == set(UpdateType) - {UpdateType.RPC_NODES}
    assert _applied_update_versions(data_updater) == {
        update_type.serialize(): '1'
        for update_type in UpdateType if update_type != UpdateType.RPC_NODES
    }
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        ) is not None
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS,
        ) is not None


def test_nonmapping_update_info_is_retried(data_updater: RotkiDataUpdater) -> None:
    with patch.object(data_updater, '_get_remote_info_json', return_value=[]):
        data_updater.check_for_updates(updates=(UpdateType.RPC_NODES,))
    assert _applied_update_versions(data_updater) == {}
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        ) is None
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS,
        ) is None


def test_partial_update_does_not_clear_full_check_failure(data_updater: RotkiDataUpdater) -> None:
    with patch.object(data_updater, '_get_remote_info_json', return_value=[]):
        data_updater.check_for_updates()
    consume_warnings(data_updater.msg_aggregator)
    with data_updater.user_db.conn.read_ctx() as cursor:
        failed_at = data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS,
        )
        checked_at = data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        )

    with patch.object(data_updater, '_get_remote_info_json', return_value={
        'spam_assets': {'latest': 0},
        'rpc_nodes': {'latest': 0},
    }):
        data_updater.check_for_updates(updates=(UpdateType.SPAM_ASSETS, UpdateType.RPC_NODES))

    with data_updater.user_db.conn.read_ctx() as cursor:
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS,
        ) == failed_at
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        ) == checked_at


@pytest.mark.parametrize('bad_info', [False, True])
def test_failed_update_warns_once_until_recovered(
        data_updater: RotkiDataUpdater,
        bad_info: bool,
) -> None:
    consume_warnings(data_updater.msg_aggregator)  # consume warnings from other tests
    info: dict[str, Any] = {update_type.value: {'latest': 0} for update_type in UpdateType}
    info['rpc_nodes'] = [] if bad_info else {'latest': 1}
    with patch.object(data_updater, '_get_remote_info_json', return_value=info), patch(
            'rotkehlchen.db.updates.query_file', return_value={},
    ):
        data_updater.check_for_updates()
        assert consume_warnings(data_updater.msg_aggregator) == [
            'Failed to update rpc nodes. It will be retried later.',
        ]
        data_updater.check_for_updates()
        assert consume_warnings(data_updater.msg_aggregator) == []

    with patch.object(data_updater, '_get_remote_info_json', return_value={
        update_type.value: {'latest': 0} for update_type in UpdateType
    }):
        data_updater.check_for_updates()

    with patch.object(data_updater, '_get_remote_info_json', return_value=info), patch(
            'rotkehlchen.db.updates.query_file', return_value={},
    ):
        data_updater.check_for_updates()
    assert consume_warnings(data_updater.msg_aggregator) == [
        'Failed to update rpc nodes. It will be retried later.',
    ]


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_failed_data_update_uses_hourly_backoff(database: DBHandler) -> None:
    now = ts_now()
    with database.user_write() as cursor:
        cursor.executemany(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
            [
                (DBCacheStatic.LAST_DATA_UPDATES_TS.value, str(now)),
                (DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS.value, str(now)),
            ],
        )
    manager = MagicMock()
    manager.database = database
    manager._scheduler_task_timestamps = prefetch_scheduler_task_timestamps(database)
    assert TaskManager._maybe_check_data_updates(manager) is None
    with patch('rotkehlchen.tasks.utils.ts_now', return_value=now + 3601):
        assert TaskManager._maybe_check_data_updates(manager) is not None
    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS.value,),
        )
    manager._scheduler_task_timestamps = prefetch_scheduler_task_timestamps(database)
    with patch('rotkehlchen.tasks.utils.ts_now', return_value=now + 3601):
        assert TaskManager._maybe_check_data_updates(manager) is None


def test_invalid_local_version_does_not_stop_other_categories(
        data_updater: RotkiDataUpdater,
) -> None:
    with data_updater.user_db.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT OR REPLACE INTO settings(name, value) VALUES (?, ?)',
            (UpdateType.RPC_NODES.serialize(), 'invalid'),
        )
    with (
        patch.object(data_updater, '_get_remote_info_json', return_value={
            'rpc_nodes': {'latest': 1},
            'accounting_rules': {'latest': 1},
        }),
        patch('rotkehlchen.db.updates.query_file', return_value={'accounting_rules': []}),
        patch.object(data_updater, 'update_accounting_rules') as accounting_update,
    ):
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates(
            updates=(UpdateType.RPC_NODES, UpdateType.ACCOUNTING_RULES),
        )
    accounting_update.assert_called_once()
    assert _applied_update_versions(data_updater) == {
        UpdateType.RPC_NODES.serialize(): 'invalid',
        UpdateType.ACCOUNTING_RULES.serialize(): '1',
    }


def test_check_for_updates_cancels_promptly_during_spam_assets(
        data_updater: RotkiDataUpdater,
) -> None:
    """Cancellation mid-update exits promptly without marking the version as applied."""
    consume_warnings(data_updater.msg_aggregator)
    num_tokens = SPAM_ASSETS_UPDATE_BATCH_SIZE * 2 + 3
    addresses = [make_evm_address() for _ in range(num_tokens)]
    spam_assets_payload = {
        'spam_assets': [
            {
                'address': address,
                'name': f'Spam Token {idx}',
                'symbol': f'SPAM{idx}',
                'decimals': 18,
            }
            for idx, address in enumerate(addresses)
        ],
    }
    remote_info = {
        update_type.value: {
            'latest': 1 if update_type in (UpdateType.SPAM_ASSETS, UpdateType.RPC_NODES) else 0,
        }
        for update_type in UpdateType
    }
    token = CancellationToken()

    def cancel_after_first_batch(db: DBHandler, assets_info: list[dict[str, Any]]) -> int:
        added = real_update_spam_assets(db=db, assets_info=assets_info)
        token.cancel('logout')
        return added

    with (
        patch.object(data_updater, '_get_remote_info_json', return_value=remote_info),
        patch('rotkehlchen.db.updates.query_file', return_value=spam_assets_payload),
        patch(
            'rotkehlchen.db.updates.update_spam_assets',
            side_effect=cancel_after_first_batch,
        ) as spam_update,
        patch.object(data_updater, 'update_rpc_nodes') as rpc_update,
    ):
        reset_update_type_mappings(data_updater)
        with pytest.raises(TaskCancelledError):
            copy_context().run(run_cancellable, token, data_updater.check_for_updates)

    assert spam_update.call_count == 1
    assert rpc_update.call_count == 0
    assert _applied_update_versions(data_updater) == {}
    assert consume_warnings(data_updater.msg_aggregator) == []
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        ) is None
        assert data_updater.user_db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS,
        ) is None

    # A subsequent uncancelled check completes the pending spam_assets update and records v1.
    with (
        patch.object(data_updater, '_get_remote_info_json', return_value=remote_info),
        patch(
            'rotkehlchen.db.updates.query_file',
            side_effect=[spam_assets_payload, RPC_NODE_MOCK_DATA],
        ),
        patch.object(data_updater, 'update_rpc_nodes') as rpc_update,
    ):
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates()

    assert rpc_update.call_count == 1
    assert _applied_update_versions(data_updater) == {
        UpdateType.SPAM_ASSETS.serialize(): '1',
        UpdateType.RPC_NODES.serialize(): '1',
    }
    expected_ids = {
        evm_address_to_identifier(address, ChainID.ETHEREUM, TokenKind.ERC20)
        for address in addresses
    }
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert expected_ids <= data_updater.user_db.get_ignored_asset_ids(cursor)


def test_invalid_rpc_weight_does_not_stop_accounting_rules(data_updater: RotkiDataUpdater) -> None:
    bad_node = RPC_NODE_MOCK_DATA['rpc_nodes'][0] | {'weight': 'invalid'}
    with (
        patch.object(data_updater, '_get_remote_info_json', return_value={
            'rpc_nodes': {'latest': 1},
            'accounting_rules': {'latest': 1},
        }),
        patch('rotkehlchen.db.updates.query_file', side_effect=[
            {'rpc_nodes': [bad_node]},
            {'accounting_rules': []},
        ]),
        patch.object(data_updater, 'update_accounting_rules') as accounting_update,
    ):
        reset_update_type_mappings(data_updater)
        data_updater.check_for_updates(
            updates=(UpdateType.RPC_NODES, UpdateType.ACCOUNTING_RULES),
        )

    accounting_update.assert_called_once()
    assert _applied_update_versions(data_updater) == {
        UpdateType.ACCOUNTING_RULES.serialize(): '1',
    }


def _raise_after_call(wrapped: Callable, *args: Any, **kwargs: Any) -> None:
    wrapped(*args, **kwargs)
    raise RemoteError('injected failure after committed stage', cause=FailureCause.NETWORK)


@pytest.mark.parametrize('failed_stage', ['before_user', 'user', 'runtime', 'global'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_rpc_update_retries_after_partial_application(
        database: DBHandler,
        blockchain: ChainsAggregator,
        failed_stage: str,
) -> None:
    """A retry finishes DB and runtime removals even after an earlier stage committed."""
    updater = RotkiDataUpdater(
        msg_aggregator=database.msg_aggregator,
        user_db=database,
        chains_aggregator=blockchain,
    )
    with GlobalDBHandler().conn.read_ctx() as cursor:
        defaults = cursor.execute(
            'SELECT name, endpoint, owned, active, weight, blockchain FROM default_rpc_nodes',
        ).fetchall()
    with database.user_write() as cursor:
        cursor.executemany(
            'INSERT OR IGNORE INTO rpc_nodes('
            'name, endpoint, owned, active, weight, blockchain) VALUES (?, ?, ?, ?, ?, ?)',
            defaults,
        )
    inquirer = blockchain.ethereum.node_inquirer
    eth_endpoint = next(node[1] for node in defaults if node[5] == 'ETH')
    with database.user_write() as cursor:
        cursor.execute(
            'UPDATE rpc_nodes SET name=? WHERE endpoint=? AND blockchain=?',
            ('renamed default', eth_endpoint, 'ETH'),
        )
    inquirer.invalidate_nodes_cache()
    old_node = next(
        node.node_info for node in inquirer._get_configured_nodes()
        if node.node_info.endpoint == eth_endpoint
    )
    inquirer.rpc_mapping[old_node] = RPCNode(
        rpc_client=MagicMock(), is_archive=True, is_pruned=False,
    )
    new_node = {
        'name': 'replacement',
        'endpoint': 'https://replacement.example.com',
        'owned': False,
        'active': True,
        'weight': '1',
        'blockchain': 'ETH',
    }
    with (
        patch.object(updater, '_get_remote_info_json', return_value={
            'rpc_nodes': {'latest': 1},
        }),
        patch('rotkehlchen.db.updates.query_file', return_value={'rpc_nodes': [new_node]}),
        patch.object(inquirer, 'connect_to_multiple_nodes') as connect,
    ):
        with ExitStack() as stack:
            if failed_stage == 'before_user':
                stack.enter_context(patch.object(
                    updater, '_update_user_nodes',
                    side_effect=RemoteError('injected user failure', cause=FailureCause.NETWORK),
                ))
            elif failed_stage == 'user':
                update_user_nodes = updater._update_user_nodes
                stack.enter_context(patch.object(
                    updater, '_update_user_nodes',
                    side_effect=partial(_raise_after_call, update_user_nodes),
                ))
            elif failed_stage == 'runtime':
                stack.enter_context(patch.object(
                    inquirer, 'refresh_nodes', side_effect=RemoteError(
                        'injected runtime failure',
                        cause=FailureCause.NETWORK,
                    ),
                ))
            else:
                update_rpc_nodes = updater.update_rpc_nodes
                stack.enter_context(patch.object(
                    updater, 'update_rpc_nodes',
                    side_effect=partial(_raise_after_call, update_rpc_nodes),
                ))
                reset_update_type_mappings(updater)
            updater.check_for_updates(updates=(UpdateType.RPC_NODES,))

        assert UpdateType.RPC_NODES.serialize() not in _applied_update_versions(updater)
        if failed_stage == 'before_user':
            with database.user_write() as cursor:
                cursor.execute(
                    'UPDATE rpc_nodes SET name=?, owned=? WHERE endpoint=? AND blockchain=?',
                    ('renamed between retries', 1, eth_endpoint, 'ETH'),
                )
            inquirer.rpc_mapping.pop(old_node)
            old_node = old_node._replace(name='renamed between retries', owned=True)
            inquirer.rpc_mapping[old_node] = RPCNode(
                rpc_client=MagicMock(), is_archive=True, is_pruned=False,
            )
        # Recreate stale inquirer state after a failed global write to prove the persisted
        # old-default snapshot can still reconstruct the removal on the next run.
        if failed_stage == 'global':
            inquirer.rpc_mapping[old_node] = RPCNode(
                rpc_client=MagicMock(), is_archive=True, is_pruned=False,
            )
        updater.update_type_mappings[UpdateType.RPC_NODES] = updater.update_rpc_nodes
        updater.check_for_updates(updates=(UpdateType.RPC_NODES,))

    assert _applied_update_versions(updater)[UpdateType.RPC_NODES.serialize()] == '1'
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT endpoint FROM default_rpc_nodes',
        ).fetchall() == [(new_node['endpoint'],)]
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT endpoint FROM rpc_nodes').fetchall() == [
            (new_node['endpoint'],),
        ]
    assert old_node not in inquirer.rpc_mapping
    assert {
        node.node_info.endpoint for node in inquirer._get_configured_nodes()
    } == {new_node['endpoint']}
    connect.assert_called()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_rpc_update_keeps_manual_node_runtime_state(
        database: DBHandler,
        blockchain: ChainsAggregator,
) -> None:
    updater = RotkiDataUpdater(database.msg_aggregator, database, blockchain)
    with GlobalDBHandler().conn.read_ctx() as cursor:
        defaults = cursor.execute(
            'SELECT name, endpoint, owned, active, weight, blockchain FROM default_rpc_nodes',
        ).fetchall()
    manual = ('manual', 'https://manual.example.com', 1, 1, '1', 'ETH')
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO rpc_nodes(name, endpoint, owned, active, weight, blockchain) '
            'VALUES (?, ?, ?, ?, ?, ?)', manual,
        )
    inquirer = blockchain.ethereum.node_inquirer
    inquirer.invalidate_nodes_cache()
    manual_node = next(
        node.node_info for node in inquirer._get_configured_nodes()
        if node.node_info.endpoint == manual[1]
    )
    inquirer.mark_node_rate_limited(manual_node, 'test')
    with (
        patch.object(inquirer, 'refresh_nodes') as refresh,
        patch.object(inquirer, 'connect_to_multiple_nodes') as connect,
    ):
        updater.update_rpc_nodes(
            data=[dict(zip(
                ('name', 'endpoint', 'owned', 'active', 'weight', 'blockchain'), row,
                strict=True,
            )) for row in [*defaults, manual]],
            version=1,
        )
    refresh.assert_not_called()
    connect.assert_not_called()
    assert inquirer.is_node_in_cooldown(manual_node)


def test_update_rpc_nodes(data_updater: RotkiDataUpdater) -> None:
    """Test that rpc nodes for different blockchains are updated correctly.."""
    default_rpc_nodes_count = 84
    # check db state of the default rpc nodes before updating
    with GlobalDBHandler().conn.read_ctx() as cursor:
        cursor.execute('SELECT COUNT(*) FROM default_rpc_nodes')
        assert cursor.fetchone()[0] == default_rpc_nodes_count

    # check the db state of the user's rpc_nodes
    custom_node_tuple = ('custom node', 'https://node.rotki.com/', 1, 1, '0.50', 'ETH')
    with data_updater.user_db.user_write() as write_cursor:
        write_cursor.execute('SELECT COUNT(*) FROM rpc_nodes')
        assert write_cursor.fetchone()[0] == default_rpc_nodes_count
        # add a custom node.
        write_cursor.execute(
            'INSERT INTO rpc_nodes(name, endpoint, owned, active, weight, blockchain) '
            'VALUES(?, ?, ?, ?, ?, ?)',
            custom_node_tuple,
        )
        write_cursor.execute('SELECT COUNT(*) FROM rpc_nodes')
        assert write_cursor.fetchone()[0] == default_rpc_nodes_count + 1

    with patch('requests.get', wraps=make_single_mock_github_data_response(UpdateType.RPC_NODES)):
        data_updater.check_for_updates()

    # check the db state after updating
    with GlobalDBHandler().conn.read_ctx() as cursor:
        cursor.execute('SELECT COUNT(*) FROM default_rpc_nodes')
        assert cursor.fetchone()[0] == 2

    # check that 3 nodes are present in the user db including the custom node added.
    # 19 nodes were deleted since the updated rpc nodes data did not contain them.
    with data_updater.user_db.conn.read_ctx() as cursor:
        nodes = cursor.execute('SELECT * FROM rpc_nodes').fetchall()

    assert nodes == [
        (
            10, 'Optimism Official', 'https://mainnet.optimism.io',
            0, 1, '0.125', 'OPTIMISM', None, None,
        ),
        (default_rpc_nodes_count + 1, *custom_node_tuple, None, None),
        (default_rpc_nodes_count + 2, 'pocket network', 'https://eth-mainnet.gateway.pokt.network/v1/5f3453978e354ab992c4da79', 0, 1, '0.5', 'ETH', None, None),  # noqa: E501
    ]


@pytest.mark.parametrize('remove_only', [False, True])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_rpc_update_unsupported_chain(data_updater: RotkiDataUpdater, remove_only: bool) -> None:
    """Store new unsupported defaults and delete absent ones without runtime refresh."""
    nodes = [
        ('supported', 'https://supported.example.com', 0, 1, '1', 'ETH'),
        ('unsupported', 'https://unsupported.example.com', 0, 1, '1', 'UNSUPPORTED_CHAIN'),
    ]
    for conn, table in (
        (GlobalDBHandler().conn, 'default_rpc_nodes'),
        (data_updater.user_db.conn, 'rpc_nodes'),
    ):
        with conn.write_ctx() as cursor:
            cursor.execute(f'DELETE FROM {table}')
            if remove_only:
                cursor.executemany(
                    f'INSERT INTO {table}(name, endpoint, owned, active, weight, blockchain) '
                    'VALUES (?, ?, ?, ?, ?, ?)', nodes,
                )

    remote_nodes = [] if remove_only else [dict(zip(
        ('name', 'endpoint', 'owned', 'active', 'weight', 'blockchain'), row, strict=True,
    )) for row in nodes]
    data_updater.update_rpc_nodes(data=remote_nodes, version=1)
    with data_updater.user_db.conn.read_ctx() as cursor:
        pending = json.loads(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?',
            (PENDING_RPC_NODES_UPDATE,),
        ).fetchone()[0])
    added, removed = data_updater._update_user_nodes(
        existing_default_nodes=pending['nodes'],
        new_default_nodes=[tuple(row.values()) for row in remote_nodes],
        initial_user_nodes=pending['user_nodes'],
    )
    assert {node.blockchain for node in added | removed} == {SupportedBlockchain.ETHEREUM}

    for conn, table in (
        (GlobalDBHandler().conn, 'default_rpc_nodes'),
        (data_updater.user_db.conn, 'rpc_nodes'),
    ):
        with conn.read_ctx() as cursor:
            assert cursor.execute(
                f'SELECT name, endpoint, owned, active, weight, blockchain FROM {table} '
                'ORDER BY name',
            ).fetchall() == ([] if remove_only else nodes)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('remove_only', [False, True])
def test_rpc_update_refreshes_inquirer_call_order(
        database: DBHandler,
        blockchain: ChainsAggregator,
        remove_only: bool,
) -> None:
    """Remote additions and removals take effect even with a warmed RPC node cache."""
    data_updater = RotkiDataUpdater(
        msg_aggregator=database.msg_aggregator,
        user_db=database,
        chains_aggregator=blockchain,
    )
    inquirers: list[EvmNodeInquirer | SolanaInquirer] = [
        blockchain.optimism.node_inquirer,
        blockchain.solana.node_inquirer,
    ]
    with GlobalDBHandler().conn.read_ctx() as cursor:
        default_nodes = cursor.execute(
            'SELECT name, endpoint, owned, active, weight, blockchain FROM default_rpc_nodes',
        ).fetchall()
    with database.user_write() as cursor:
        cursor.executemany(
            'INSERT OR IGNORE INTO rpc_nodes('
            'name, endpoint, owned, active, weight, blockchain) VALUES (?, ?, ?, ?, ?, ?)',
            default_nodes,
        )
    remote_nodes = [dict(zip(
        ('name', 'endpoint', 'owned', 'active', 'weight', 'blockchain'), row, strict=True,
    )) for row in default_nodes if row[5] not in ('OPTIMISM', 'SOLANA')]
    blockchain.ethereum.node_inquirer.invalidate_nodes_cache()
    unchanged_cache = blockchain.ethereum.node_inquirer._get_configured_nodes()
    for inquirer in inquirers:
        inquirer.invalidate_nodes_cache()
        assert any(
            node.node_info.endpoint for node in RPCManagerMixin[Any].default_call_order(inquirer)
        )
        old_node = inquirer._get_configured_nodes()[0].node_info
        inquirer.failed_to_connect_nodes.add(old_node.name)
        inquirer.mark_node_failure(old_node, 'connection failed')
        inquirer.rpc_mapping[old_node] = RPCNode(
            rpc_client=MagicMock(), is_archive=True, is_pruned=False,
        )
        if isinstance(inquirer, SolanaInquirer):
            inquirer.node_backoff_info[old_node.name] = (None, 3, 60)
            inquirer.known_node_capabilities[old_node.name] = SolanaNodeCapabilities(
                is_archive=False, supports_program_accounts=False,
            )
        else:
            assert inquirer.has_archive_node()
            assert old_node in {node.node_info for node in inquirer.get_archive_call_order()}
        if remove_only:
            continue
        remote_nodes.append({
            'name': old_node.name,
            'endpoint': f'https://{inquirer.blockchain.value.lower()}.example.com',
            'owned': False,
            'active': True,
            'weight': '1',
            'blockchain': inquirer.blockchain.value,
        })

    with (
        patch.object(data_updater, '_get_remote_info_json', return_value={
            'rpc_nodes': {'latest': 1},
        }),
        patch('rotkehlchen.db.updates.query_file', return_value={'rpc_nodes': remote_nodes}),
        patch.object(blockchain.optimism.node_inquirer, 'connect_to_multiple_nodes'),
        patch.object(blockchain.solana.node_inquirer, 'connect_to_multiple_nodes'),
    ):
        data_updater.check_for_updates(updates=[UpdateType.RPC_NODES])

    assert blockchain.ethereum.node_inquirer._get_configured_nodes() is unchanged_cache
    for inquirer in inquirers:
        expected_endpoints = set() if remove_only else {
            f'https://{inquirer.blockchain.value.lower()}.example.com',
        }
        assert {
            node.node_info.endpoint
            for node in data_updater.user_db.get_rpc_nodes(inquirer.blockchain, only_active=True)
        } == expected_endpoints
        assert {
            node.node_info.endpoint for node in RPCManagerMixin[Any].default_call_order(inquirer)
            if node.node_info.endpoint
        } == expected_endpoints

    for inquirer in inquirers:
        assert not inquirer.failed_to_connect_nodes
        assert not inquirer.rpc_mapping
        assert not inquirer._node_runtime_state
    assert not blockchain.optimism.node_inquirer.has_archive_node()
    assert blockchain.optimism.node_inquirer.get_archive_call_order() == []
    assert not blockchain.solana.node_inquirer.node_backoff_info
    assert not blockchain.solana.node_inquirer.known_node_capabilities

    if remove_only is False:
        for inquirer in inquirers:
            replacement = inquirer._get_configured_nodes()[0].node_info
            with patch.object(
                inquirer, 'attempt_connect', return_value=(False, 'offline'),
            ) as connect:
                method = MagicMock(__name__='query')
                call_order = inquirer._get_configured_nodes()
                if isinstance(inquirer, SolanaInquirer):
                    with pytest.raises(RemoteError):
                        inquirer.query(
                            method=method,
                            call_order=call_order,
                            only_archive_nodes=True,
                            only_program_accounts_nodes=True,
                        )
                else:
                    with pytest.raises(RemoteError):
                        inquirer._query(method=method, call_order=call_order)
            connect.assert_called_once_with(node=replacement)

    cached_nodes = [inquirer._get_configured_nodes() for inquirer in inquirers]
    data_updater.update_rpc_nodes(data=remote_nodes, version=2)
    for inquirer, cached in zip(inquirers, cached_nodes, strict=True):
        assert inquirer._get_configured_nodes() is cached


def test_update_contracts(data_updater: RotkiDataUpdater) -> None:
    """Tests functionality for remotely updating contracts"""
    with GlobalDBHandler().conn.read_ctx() as cursor:
        # Check state before the update
        cursor.execute('SELECT MAX(id) FROM contract_abi')
        initial_abis = cursor.execute('SELECT * FROM contract_abi').fetchall()
        assert len(initial_abis) > 0, 'There should be some abis in the db'
        initial_contracts = cursor.execute('SELECT * FROM contract_data').fetchall()
        assert len(initial_contracts) > 0, 'There should be some contracts in the db'

    with patch('requests.get', wraps=make_single_mock_github_data_response(UpdateType.CONTRACTS)):
        data_updater.check_for_updates()  # apply the update

    remote_id_to_local_id = {}
    with GlobalDBHandler().conn.read_ctx() as cursor:
        for entry in ABI_DATA:
            cursor.execute(
                'SELECT id FROM contract_abi WHERE name=? AND value=?',
                (entry['name'], entry['value']),
            )
            local_id = cursor.fetchone()
            assert local_id is not None
            remote_id_to_local_id[entry['id']] = local_id[0]

    expected_new_contracts = [(
        contract_data['address'],
        contract_data['chain_id'],
        remote_id_to_local_id[contract_data['abi']],
        contract_data['deployed_block'],
    ) for contract_data in CONTRACT_DATA]
    with GlobalDBHandler().conn.read_ctx() as cursor:
        # Check that the new abis and contracts were added and the old ones were not modified
        contracts_after_update = cursor.execute('SELECT * FROM contract_data')
        assert set(contracts_after_update) == set(initial_contracts) | set(expected_new_contracts)


@pytest.mark.parametrize('empty_global_addressbook', [True])
def test_global_addressbook(data_updater: RotkiDataUpdater) -> None:
    """Test that remote updates for global addressbook work"""
    db_addressbook = DBAddressbook(data_updater.user_db)
    # check state of the address book before updating
    with GlobalDBHandler().conn.read_ctx() as cursor:
        cursor.execute('SELECT COUNT(*) FROM address_book')
        assert cursor.fetchone()[0] == 0

    # Populate addressbook and see that preferring local / remote names works as expected.
    initial_entries = [
        AddressbookEntry(
            address=ADDRESSBOOK_ADDRESS_1,
            name='Local name that does not conflict with anything',
            blockchain=SupportedBlockchain.AVALANCHE,
        ), AddressbookEntry(
            address=ADDRESSBOOK_ADDRESS_2,
            name='Local name that has a conflict with remote, but should stay as is',
            blockchain=SupportedBlockchain.ETHEREUM,
        ), AddressbookEntry(
            address=ADDRESSBOOK_ADDRESS_2,
            name='Local name that has a conflict and should be replaced by the remote name',
            blockchain=SupportedBlockchain.OPTIMISM,
        ),
    ]
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        db_addressbook.add_or_update_addressbook_entries(
            write_cursor=write_cursor,
            entries=initial_entries,
        )

    with patch('requests.get', wraps=make_single_mock_github_data_response(UpdateType.GLOBAL_ADDRESSBOOK)):  # noqa: E501
        data_updater.check_for_updates()

    # Assert state of the address book after the update
    with GlobalDBHandler().conn.read_ctx() as cursor:
        all_entries = db_addressbook.get_addressbook_entries(
            cursor=cursor,
            filter_query=AddressbookFilterQuery.make(),
        )[0]

    assert set(all_entries) == set(initial_entries[:2] + REMOTE_ADDRESSBOOK[:2])


@pytest.mark.parametrize('db_settings', [{'include_crypto2crypto': True}])
def test_accounting_rules_updates(data_updater: RotkiDataUpdater) -> None:
    """Test that remote updates for accounting rules work"""
    # check state of the address book before updating
    with data_updater.user_db.conn.read_ctx() as cursor:
        cursor.execute('SELECT COUNT(*) FROM accounting_rules')
        assert cursor.fetchone()[0] == 0
        cursor.execute('SELECT COUNT(*) FROM linked_rules_properties')
        assert cursor.fetchone()[0] == 0

    with patch(
        'requests.get',
        wraps=make_single_mock_github_data_response(UpdateType.ACCOUNTING_RULES),
    ):
        data_updater.check_for_updates()

    db = DBAccountingRules(data_updater.user_db)
    rules, n_rules = db.query_rules_and_serialize(AccountingRulesFilterQuery.make())
    assert n_rules == 3
    assert rules == [
        {
            'taxable': {'value': False},
            'count_cost_basis_pnl': {'value': True},
            'count_entire_amount_spend': {'value': True},
            'accounting_treatment': None,
            'identifier': 3,
            'event_ids': None,
            'event_type': 'receive',
            'event_subtype': 'receive wrapped',
            'counterparty': 'test_counterparty',
        }, {
            'taxable': {'value': False},
            'count_cost_basis_pnl': {'value': True},
            'count_entire_amount_spend': {'value': True},
            'accounting_treatment': None,
            'identifier': 2,
            'event_ids': None,
            'event_type': 'spend',
            'event_subtype': 'return wrapped',
            'counterparty': 'test_counterparty',
        }, {
            'taxable': {'value': True},
            'count_cost_basis_pnl': {'value': True, 'linked_setting': 'include_crypto2crypto'},
            'count_entire_amount_spend': {'value': True},
            'accounting_treatment': None,
            'identifier': 1,
            'event_ids': None,
            'event_type': 'spend',
            'event_subtype': 'fee',
            'counterparty': 'test_counterparty',
        },
    ]


@pytest.mark.parametrize('edit', ['none', 'flags', 'link'])
@pytest.mark.parametrize('existing_profile', [True, False])
@pytest.mark.parametrize('db_settings', [{'include_crypto2crypto': False}])
def test_accounting_rule_default_upgrade(
        data_updater: RotkiDataUpdater,
        edit: str,
        existing_profile: bool,
) -> None:
    """An ordinary remote update must preserve both type-level edits and event overrides."""
    database = data_updater.user_db
    rules = DBAccountingRules(database)
    old = {
        'event_type': (kind := HistoryEventType.WITHDRAWAL).serialize(),
        'event_subtype': (subtype := HistoryEventSubType.REDEEM_WRAPPED).serialize(),
        'counterparty': None, 'taxable': False, 'count_cost_basis_pnl': False,
        'count_entire_amount_spend': False, 'accounting_treatment': None,
    }
    new = old | {'accounting_treatment': 'basis transfer'}

    def apply(version: int, data: dict[str, Any]) -> None:
        def fetch(url: str, is_json: bool) -> dict[str, Any]:
            assert is_json
            return {'accounting_rules': [old if url.endswith('/v1.json') else data]}

        with patch('rotkehlchen.db.updates.query_file', side_effect=fetch):
            assert data_updater.update_single(
                UpdateType.ACCOUNTING_RULES, version - 1, version, {},
            )

    if existing_profile:  # Existing installations have the version but no recorded default.
        rules.add_accounting_rule(
            event_type=kind, event_subtype=subtype, counterparty=None, links={},
            rule=BaseEventSettings(False, False, False),
        )
        with database.user_write() as cursor:
            cursor.execute(
                'INSERT OR REPLACE INTO settings(name, value) VALUES (?, ?)',
                (UpdateType.ACCOUNTING_RULES.serialize(), 1),
            )
    else:
        apply(1, old)

    original = CostBasisRules(database).resolve_info(None, kind, subtype)
    assert original is not None
    if edit != 'none':
        rules.update_accounting_rule(
            identifier=original.identifier, event_type=kind, event_subtype=subtype,
            counterparty=None,
            rule=BaseEventSettings(
                taxable=edit == 'flags', count_entire_amount_spend=False,
                count_cost_basis_pnl=edit == 'flags',
                accounting_treatment=TxAccountingTreatment.SWAP if edit == 'flags' else None,
            ),
            links={'taxable': 'include_crypto2crypto'} if edit == 'link' else {},
        )
    with database.user_write() as cursor:
        event_id = DBHistoryEvents(database).add_history_event(cursor, make_ethereum_event(
            index=1, event_type=kind, event_subtype=subtype,
        ))
    assert event_id is not None
    override_id = rules.add_accounting_rule(
        event_type=kind, event_subtype=subtype, counterparty=None, event_ids=[event_id],
        rule=BaseEventSettings(True, True, True), links={},
    )
    for _ in range(2):
        apply(2, new)
        with database.conn.read_ctx() as cursor:
            assert data_updater._check_for_last_version(cursor, UpdateType.ACCOUNTING_RULES) == 2
            assert list(cursor.execute('SELECT local_id FROM unresolved_remote_conflicts')) == (
                [] if edit == 'none' else [(original.identifier,)]
            )

    database.disconnect()
    database._connect()
    effective = CostBasisRules(database)
    override = effective.resolve_info(event_id, kind, subtype)
    assert override is not None and override.identifier == override_id
    current = effective.resolve_info(None, kind, subtype)
    assert current is not None
    if edit == 'none':
        assert current.rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER
        assert current.links == {}
    elif edit == 'flags':
        assert current.rule.taxable and current.rule.count_cost_basis_pnl
        assert current.rule.accounting_treatment == TxAccountingTreatment.SWAP
    else:
        assert current.links == {'taxable': 'include_crypto2crypto'}
        assert current.rule.accounting_treatment is None

    # Only the newest remote choice should be offered if another update arrives.
    apply(3, new | {'count_cost_basis_pnl': True})
    if edit != 'none':
        with database.conn.read_ctx() as cursor:
            conflict, = cursor.execute(
                'SELECT local_id, remote_data FROM unresolved_remote_conflicts',
            )
            assert conflict[0] == original.identifier
            assert json.loads(conflict[1])['count_cost_basis_pnl'] is True
        DBRemoteConflicts(database).solve_accounting_rule_conflicts([
            (original.identifier, 'remote'),
        ])

    current = CostBasisRules(database).resolve_info(None, kind, subtype)
    assert current is not None and current.rule.count_cost_basis_pnl
    assert current.rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER
    assert current.links == {}


@pytest.mark.parametrize('db_settings', [{'include_crypto2crypto': False}])
def test_accounting_rule_default_links(data_updater: RotkiDataUpdater) -> None:
    """Compare raw flags even when the linked setting currently yields a different value."""
    database = data_updater.user_db
    original = ACCOUNTING_RULES_DATA['accounting_rules'][0]
    updated = original | {'links': {'taxable': 'include_gas_costs'}}
    data_updater.update_accounting_rules([original], version=1)
    data_updater.update_accounting_rules([updated], version=2)
    rules = DBAccountingRules(database)
    (current,), _ = rules.query_rules(AccountingRulesFilterQuery.make())
    assert current.links == updated['links']
    assert current.rule.count_cost_basis_pnl
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT 1 FROM unresolved_remote_conflicts').fetchone() is None

    # A decision to keep the local rule survives re-delivery of the same default.
    rules.update_accounting_rule(
        identifier=current.identifier, event_type=current.event_key[0],
        event_subtype=current.event_key[1], counterparty=current.event_key[2],
        rule=BaseEventSettings(False, False, False), links={},
    )
    data_updater.update_accounting_rules([original], version=3)
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute('SELECT local_id FROM unresolved_remote_conflicts')) == [
            (current.identifier,),
        ]
    DBRemoteConflicts(database).solve_accounting_rule_conflicts([(current.identifier, 'local')])
    data_updater.update_accounting_rules([original], version=3)
    (kept,), _ = rules.query_rules(AccountingRulesFilterQuery.make())
    assert kept.links == {} and not kept.rule.taxable
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT 1 FROM unresolved_remote_conflicts').fetchone() is None

    with (
        patch.object(data_updater, '_get_remote_info_json', return_value={
            'accounting_rules': {'latest': 1},
        }),
        patch('rotkehlchen.db.updates.query_file', return_value={'accounting_rules': [updated]}),
    ):
        data_updater.reset_accounting_rules()
    (reset,), _ = rules.query_rules(AccountingRulesFilterQuery.make())
    assert reset.links == updated['links']
    data_updater.update_accounting_rules([original], version=2)
    (advanced,), _ = rules.query_rules(AccountingRulesFilterQuery.make())
    assert advanced.links == original['links']
    assert not advanced.rule.count_cost_basis_pnl


def test_accounting_rule_default_recovery(data_updater: RotkiDataUpdater) -> None:
    """An incomplete previous release cannot prove which flags are safe to overwrite."""
    database = data_updater.user_db
    original = ACCOUNTING_RULES_DATA['accounting_rules'][1]
    incoming = original | {'accounting_treatment': 'basis transfer'}
    data_updater.update_accounting_rules([original], version=1)
    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.ACCOUNTING_RULE_DEFAULTS.value,),
        )
        cursor.execute(
            'INSERT OR REPLACE INTO settings(name, value) VALUES (?, ?)',
            (UpdateType.ACCOUNTING_RULES.serialize(), 2),
        )
    for missing in ({}, {'accounting_rules': [{'event_type': 'spend'}]}):
        with patch('rotkehlchen.db.updates.query_file', side_effect=[
            {'accounting_rules': [incoming]}, {'accounting_rules': [original]}, missing,
        ]):
            assert not data_updater.update_single(UpdateType.ACCOUNTING_RULES, 2, 3, {})

        with database.conn.read_ctx() as cursor:
            assert data_updater._check_for_last_version(cursor, UpdateType.ACCOUNTING_RULES) == 2
            assert cursor.execute('SELECT accounting_treatment FROM accounting_rules').fetchone() == (None,)  # noqa: E501
            assert database.get_static_cache(
                cursor, DBCacheStatic.ACCOUNTING_RULE_DEFAULTS,
            ) is None


@pytest.mark.parametrize('change', ['edit', 'import', 'renumber', 'same key'])
def test_accounting_conflict_tracks_rule_key(data_updater: RotkiDataUpdater, change: str) -> None:
    """An old remote choice must never overwrite a different rule that reused the local ID."""
    rules = DBAccountingRules(data_updater.user_db)
    local_id = rules.add_accounting_rule(
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        counterparty='test_counterparty',
        rule=BaseEventSettings(True, False, False), links={},
    )
    data_updater.update_accounting_rules([ACCOUNTING_RULES_DATA['accounting_rules'][1]], 1)
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert list(cursor.execute('SELECT local_id FROM unresolved_remote_conflicts')) == [
            (local_id,),
        ]

    if change in ('edit', 'same key'):
        rules.update_accounting_rule(
            identifier=local_id, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            counterparty='other' if change == 'edit' else 'test_counterparty',
            rule=BaseEventSettings(True, False, True), links={},
        )
    else:
        original = rules.get_accounting_rules_and_properties()['accounting_rules'][local_id]
        imported = {local_id: original | {'counterparty': 'other'}}
        if change == 'renumber':
            imported[local_id + 1] = original

        assert rules.import_accounting_rules(imported, {}) == (True, '')

    with data_updater.user_db.conn.read_ctx() as cursor:
        assert list(cursor.execute('SELECT local_id FROM unresolved_remote_conflicts')) == {
            'edit': [],
            'import': [],
            'renumber': [(local_id + 1,)],
            'same key': [(local_id,)],
        }[change]

    DBRemoteConflicts(data_updater.user_db).solve_all_conflicts('remote')
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert dict(cursor.execute('SELECT counterparty, taxable FROM accounting_rules')) == {
            'edit': {'other': True},
            'import': {'other': True},
            'renumber': {'other': True, 'test_counterparty': False},
            'same key': {'test_counterparty': False},
        }[change]


@pytest.mark.parametrize('bad_update', [
    {'accounting_treatment': False},
    {'accounting_treatment': []},
    {'accounting_treatment': ''},
])
def test_invalid_accounting_treatment(data_updater: RotkiDataUpdater, bad_update: dict) -> None:
    """Only an explicit null can remove a published treatment."""
    database = data_updater.user_db
    original = ACCOUNTING_RULES_DATA['accounting_rules'][1] | {'accounting_treatment': 'swap'}
    with patch('rotkehlchen.db.updates.query_file', return_value={'accounting_rules': [original]}):
        assert data_updater.update_single(UpdateType.ACCOUNTING_RULES, 0, 1, {})

    with (
        patch('rotkehlchen.db.updates.query_file', return_value={
            'accounting_rules': [original | bad_update],
        }),
        patch.object(data_updater, '_get_remote_info_json', return_value={
            'accounting_rules': {'latest': 1},
        }),
    ):
        assert not data_updater.update_single(UpdateType.ACCOUNTING_RULES, 1, 2, {})
        with pytest.raises(RemoteError):
            data_updater.reset_accounting_rules()

    (current,), _ = DBAccountingRules(database).query_rules(AccountingRulesFilterQuery.make())
    assert current.rule.accounting_treatment == TxAccountingTreatment.SWAP
    with database.conn.read_ctx() as cursor:
        assert data_updater._check_for_last_version(cursor, UpdateType.ACCOUNTING_RULES) == 1


@pytest.mark.parametrize('limits', [
    {'1': []},
    {'1': {'min_version': 'invalid'}},
    {'1': {'max_version': False}},
])
def test_invalid_historical_accounting_limits(
        data_updater: RotkiDataUpdater,
        limits: dict,
) -> None:
    """Invalid earlier limits must leave the baseline unknown and the update pending."""
    with (
        patch('rotkehlchen.db.updates.query_file', return_value=ACCOUNTING_RULES_DATA),
        patch.object(data_updater, '_get_remote_info_json', return_value={
            'accounting_rules': {'latest': 2, 'limits': limits},
        }),
    ):
        assert not data_updater.update_single(UpdateType.ACCOUNTING_RULES, 1, 2, limits)
        with pytest.raises(RemoteError):
            data_updater.reset_accounting_rules()

    with data_updater.user_db.conn.read_ctx() as cursor:
        assert data_updater.user_db.get_static_cache(
            cursor, DBCacheStatic.ACCOUNTING_RULE_DEFAULTS,
        ) is None
        assert cursor.execute('SELECT 1 FROM accounting_rules').fetchone() is None


@pytest.mark.parametrize('metadata', [
    {},
    {'accounting_rules': {'latest': True}},
    {'accounting_rules': {'latest': 1, 'limits': []}},
])
def test_reset_invalid_accounting_metadata(data_updater: RotkiDataUpdater, metadata: dict) -> None:
    with (
        patch.object(data_updater, '_get_remote_info_json', return_value=metadata),
        patch('rotkehlchen.db.updates.query_file', return_value=ACCOUNTING_RULES_DATA) as fetch,
        pytest.raises(RemoteError),
    ):
        data_updater.reset_accounting_rules()

    fetch.assert_not_called()


def test_reset_accounting_rules(data_updater: RotkiDataUpdater) -> None:
    """Resetting accounting rules wipes all user customizations and restores the defaults, while
    leaving the user's rules untouched if the data repo can not be reached."""
    rules_db = DBAccountingRules(data_updater.user_db)
    # simulate a customized state: a user-only rule with a linked property and a stray conflict
    custom_rule_id = rules_db.add_accounting_rule(
        event_type=HistoryEventType.STAKING,
        event_subtype=HistoryEventSubType.REWARD,
        counterparty='my_custom_cpt',
        rule=BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
            accounting_treatment=None,
        ),
        links={'count_cost_basis_pnl': 'include_crypto2crypto'},
    )
    with data_updater.user_db.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO unresolved_remote_conflicts(local_id, remote_data, type) VALUES (?, ?, ?)',  # noqa: E501
            (custom_rule_id, '{}', ConflictType.ACCOUNTING_RULE.serialize_for_db()),
        )

    # if fetching the defaults fails, the user's rules must be left untouched
    def mock_info_ok_file_fail(url, timeout):  # pylint: disable=unused-argument
        if 'info' in url:
            return MockResponse(200, json.dumps({'accounting_rules': {'latest': 1}}))
        return MockResponse(500, 'boom')  # the version file fetch fails

    with patch('requests.get', wraps=mock_info_ok_file_fail), pytest.raises(RemoteError):
        data_updater.reset_accounting_rules()

    rules, n_rules = rules_db.query_rules_and_serialize(AccountingRulesFilterQuery.make())
    assert n_rules == 1 and rules[0]['counterparty'] == 'my_custom_cpt'  # unchanged

    # happy path: the defaults are fetched and atomically swapped in
    with patch(
        'requests.get',
        wraps=make_single_mock_github_data_response(UpdateType.ACCOUNTING_RULES),
    ):
        data_updater.reset_accounting_rules()

    _, n_rules = rules_db.query_rules_and_serialize(AccountingRulesFilterQuery.make())
    assert n_rules == 3  # only the 3 default rules from ACCOUNTING_RULES_DATA
    with data_updater.user_db.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT COUNT(*) FROM accounting_rules WHERE counterparty='my_custom_cpt'",
        ).fetchone()[0] == 0  # the user's custom rule is gone
        assert cursor.execute(
            'SELECT COUNT(*) FROM unresolved_remote_conflicts',
        ).fetchone()[0] == 0
        # the only linked property now belongs to a default rule, not the wiped custom one
        assert cursor.execute(
            'SELECT ar.counterparty FROM linked_rules_properties lrp '
            'JOIN accounting_rules ar ON lrp.accounting_rule = ar.identifier',
        ).fetchall() == [('test_counterparty',)]
        assert cursor.execute(
            'SELECT value FROM settings WHERE name=?',
            (UpdateType.ACCOUNTING_RULES.serialize(),),
        ).fetchone()[0] == '1'  # the version pointer is set to the latest applied version


def _check_connector_asset_mappings(cursor: DBCursor, after_upgrade: bool) -> None:
    """Auxiliary function to check the db values before and after the upgrade"""
    assert cursor.execute('SELECT COUNT(*) FROM connector_asset_mappings').fetchone()[0] == NUM_PACKAGED_ASSETS_MAPPINGS  # noqa: E501

    for addition, is_present_count in zip(
        LOCATION_ASSET_MAPPINGS_DATA['location_asset_mappings']['additions'],
        (1, 0, 0),
        strict=True,
    ):
        result = cursor.execute(  # additions are not present already
            f"SELECT {'COUNT(*)' if after_upgrade is False else 'local_id'} "
            'FROM connector_asset_mappings WHERE connector IS ? AND exchange_symbol IS ?', (
                None if addition['location'] is None else
                deserialize_location_identifier(addition['location']),
                addition['location_symbol'],
            ),
        ).fetchone()[0]
        assert result == is_present_count if after_upgrade is False else result == addition['asset']  # noqa: E501

    for update in LOCATION_ASSET_MAPPINGS_DATA['location_asset_mappings']['updates']:
        asset_id = cursor.execute(  # mappings to be updated are not updated already
            'SELECT local_id FROM connector_asset_mappings WHERE connector IS ? AND exchange_symbol IS ?',  # noqa: E501
            (deserialize_location_identifier(update['location']), update['location_symbol']),
        ).fetchone()[0]
        assert (asset_id == update['asset']) == after_upgrade

    for deletion in LOCATION_ASSET_MAPPINGS_DATA['location_asset_mappings']['deletions']:
        not_exists = cursor.execute(  # mappings to be deleted are present already
            'SELECT COUNT(*) FROM connector_asset_mappings WHERE connector IS ? AND exchange_symbol IS ?',  # noqa: E501
            (deserialize_location_identifier(deletion['location']), deletion['location_symbol']),
        ).fetchone()[0] == 0
        assert not_exists == after_upgrade


def test_connector_asset_mappings_updates(
        data_updater: RotkiDataUpdater,
        globaldb: GlobalDBHandler,
) -> None:
    """Test that remote updates for location asset mappings work"""
    # check state of the location asset mappings before updating
    with globaldb.conn.read_ctx() as cursor:
        _check_connector_asset_mappings(cursor, after_upgrade=False)

    with patch(
        'requests.get',
        wraps=make_single_mock_github_data_response(UpdateType.LOCATION_ASSET_MAPPINGS),
    ):
        data_updater.check_for_updates()

    with globaldb.conn.read_ctx() as cursor:
        _check_connector_asset_mappings(cursor, after_upgrade=True)


def _check_counterparty_asset_mappings(cursor: DBCursor, after_upgrade: bool) -> None:
    """Auxiliary function to check the db values for counterparty asset mappings before and after the upgrade"""  # noqa: E501

    for addition, is_present_count in zip(
        COUNTERPARTY_ASSET_MAPPINGS_DATA['counterparty_asset_mappings']['additions'],
        (1, 1),
        strict=True,
    ):
        result = cursor.execute(
            f"SELECT {'COUNT(*)' if after_upgrade is False else 'local_id'} "
            'FROM counterparty_asset_mappings WHERE counterparty IS ? AND symbol IS ?',
            (addition['counterparty'], addition['counterparty_symbol']),
        ).fetchone()[0]
        if not after_upgrade:
            assert result == is_present_count
        else:
            assert result == addition['asset']

    for update in COUNTERPARTY_ASSET_MAPPINGS_DATA['counterparty_asset_mappings'].get('updates', []):  # noqa: E501
        asset_id = cursor.execute(
            'SELECT local_id FROM counterparty_asset_mappings WHERE counterparty IS ? AND symbol IS ?',  # noqa: E501
            (update['counterparty'], update['counterparty_symbol']),
        ).fetchone()[0]
        assert (asset_id == update['asset']) == after_upgrade

    for deletion in COUNTERPARTY_ASSET_MAPPINGS_DATA['counterparty_asset_mappings'].get('deletions', []):  # noqa: E501
        not_exists = cursor.execute(
            'SELECT COUNT(*) FROM counterparty_asset_mappings WHERE counterparty IS ? AND symbol IS ?',  # noqa: E501
            (deletion['counterparty'], deletion['counterparty_symbol']),
        ).fetchone()[0] == 0
        assert not_exists == after_upgrade


def test_counterparty_asset_mappings_updates(
        data_updater: RotkiDataUpdater,
        globaldb: GlobalDBHandler,
) -> None:
    """Test that remote updates for location asset mappings work"""
    # check state of the location asset mappings before updating
    with globaldb.conn.read_ctx() as cursor:
        _check_counterparty_asset_mappings(cursor, after_upgrade=False)

    with patch(
        'requests.get',
        wraps=make_single_mock_github_data_response(UpdateType.COUNTERPARTY_ASSET_MAPPINGS),
    ):
        data_updater.check_for_updates()

    with globaldb.conn.read_ctx() as cursor:
        _check_counterparty_asset_mappings(cursor, after_upgrade=True)


def test_version_used_in_updates(database: DBHandler, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that the next higher bugfixes or develop version is used depending on the branch.
    Allows updates intended for the next release to be applied during release testing.
    """
    with patch(
            'rotkehlchen.db.updates.get_current_version',
            return_value=VersionCheckResult(our_version=Version('1.38.4.dev204+gcd9b2b93f')),
    ):
        monkeypatch.setenv('GITHUB_BASE_REF', 'develop')
        data_updater = RotkiDataUpdater(msg_aggregator=database.msg_aggregator, user_db=database)
        assert data_updater.version == Version('1.39.0')
        monkeypatch.setenv('GITHUB_BASE_REF', 'bugfixes')
        data_updater = RotkiDataUpdater(msg_aggregator=database.msg_aggregator, user_db=database)
        assert data_updater.version == Version('1.38.5')


def test_branch_used_in_updates(database: DBHandler, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the branch that updates are pulled from.

    The CI leaves the base ref empty when a run is not triggered by a PR, and an empty branch
    turns every update url into a 404 that check_for_updates only logs, so nothing is applied.
    """
    def branch_for(base_ref: str | None) -> str:
        if base_ref is None:
            monkeypatch.delenv('GITHUB_BASE_REF', raising=False)
        else:
            monkeypatch.setenv('GITHUB_BASE_REF', base_ref)

        return RotkiDataUpdater(
            msg_aggregator=database.msg_aggregator,
            user_db=database,
        ).branch

    assert branch_for('bugfixes') == 'bugfixes'
    assert branch_for('master') == 'main'
    assert branch_for('') == 'develop'
    assert branch_for(None) == 'develop'


@pytest.mark.parametrize('chain', [SupportedBlockchain.OPTIMISM, SupportedBlockchain.SOLANA])
@pytest.mark.parametrize('during_connect', [False, True])
def test_removed_rpc_cannot_reconnect(
        blockchain: ChainsAggregator,
        chain: Literal[SupportedBlockchain.OPTIMISM, SupportedBlockchain.SOLANA],
        during_connect: bool,
) -> None:
    """A saved call order and an in-flight connection cannot restore a removed endpoint."""
    inquirer = (
        blockchain.solana if chain == SupportedBlockchain.SOLANA else blockchain.optimism
    ).node_inquirer
    node = NodeName(
        name='provider', endpoint='https://old.example.com',
        owned=False, blockchain=chain,
    )
    client = MagicMock()
    client.is_connected.return_value = True
    if during_connect:
        client.is_connected.side_effect = partial(_refresh_rpc_nodes, inquirer, {node})
    else:
        inquirer.refresh_nodes(set(), {node})
    with ExitStack() as stack:
        if isinstance(inquirer, SolanaInquirer):
            stack.enter_context(patch('rotkehlchen.chain.mixins.rpc_nodes.Client',
                return_value=client,
            ))
            stack.enter_context(patch.object(inquirer, '_is_archive', return_value=True))
            stack.enter_context(patch.object(inquirer,
                '_supports_program_accounts', return_value=True,
            ))
        else:
            stack.enter_context(patch.object(inquirer,
                '_init_web3', return_value=(client, node.endpoint),
            ))
            stack.enter_context(patch.object(inquirer,
                'determine_capabilities', return_value=(True, False),
            ))
        assert inquirer.attempt_connect(node, connectivity_check=False)[0] is False
    assert node not in inquirer.rpc_mapping
    if isinstance(inquirer, SolanaInquirer):
        assert node.name not in inquirer.known_node_capabilities


def _refresh_rpc_nodes(
        inquirer: EvmNodeInquirer | SolanaInquirer,
        removed: set[NodeName],
        error: Exception | None = None,
        show_traceback: bool = False,
) -> bool:
    """Refresh during a mocked network call, optionally failing that call."""
    inquirer.refresh_nodes(set(), removed)
    if error is not None:
        raise error
    return True


@pytest.mark.parametrize('chain', [SupportedBlockchain.OPTIMISM, SupportedBlockchain.SOLANA])
@pytest.mark.parametrize('remove_first', [False, True])
def test_rpc_refresh_preserves_healthy_fallback(
        blockchain: ChainsAggregator,
        chain: Literal[SupportedBlockchain.OPTIMISM, SupportedBlockchain.SOLANA],
        remove_first: bool,
) -> None:
    """A refresh during a failed request must neither poison replacements nor cancel fallback."""
    import requests

    from rotkehlchen.chain.solana.rpc import SolanaRpcException

    inquirer = (
        blockchain.solana if chain == SupportedBlockchain.SOLANA else blockchain.optimism
    ).node_inquirer
    nodes = [WeightedNode(
        node_info=NodeName(
            name=name, endpoint=f'https://{name}.example.com',
            owned=False, blockchain=chain,
        ),
        identifier=idx, active=True, weight=FVal(1),
    ) for idx, name in enumerate(('first', 'healthy'))]
    first, healthy = (node.node_info for node in nodes)
    first_client, healthy_client = MagicMock(), MagicMock()
    healthy_client.get_health.return_value = 123
    for node, client in ((first, first_client), (healthy, healthy_client)):
        inquirer.rpc_mapping[node] = RPCNode(
            rpc_client=client, is_archive=True, is_pruned=False,
        )
    error = SolanaRpcException() if isinstance(inquirer, SolanaInquirer) else requests.Timeout()
    error.__cause__ = requests.exceptions.ReadTimeout()
    first_client.get_health.side_effect = partial(
        _refresh_rpc_nodes, inquirer, {first} if remove_first else set(), error,
    )
    query = inquirer.query if isinstance(inquirer, SolanaInquirer) else inquirer._query
    assert query(method=lambda client: client.get_health(), call_order=nodes) == 123
    first_client.get_health.assert_called_once_with()
    healthy_client.get_health.assert_called_once_with()
    if remove_first:
        assert first.name not in inquirer.failed_to_connect_nodes
        assert inquirer.get_runtime_state(first) is None
        if isinstance(inquirer, SolanaInquirer):
            assert first.name not in inquirer.node_backoff_info


def _connect_archive_rpc(
        inquirer: EvmNodeInquirer,
        node: NodeName,
        **kwargs: Any,
) -> tuple[bool, str]:
    inquirer.rpc_mapping[node] = RPCNode(
        rpc_client=MagicMock(), is_archive=True, is_pruned=False,
    )
    return True, ''


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize(('active', 'weight'), [(True, '1'), (False, '1'), (True, '0')])
def test_remote_archive_node_connects_without_query(
        database: DBHandler,
        blockchain: ChainsAggregator,
        active: bool,
        weight: str,
) -> None:
    """Remote additions become archive candidates without an unrelated lazy query."""
    from rotkehlchen.concurrency import wait

    inquirer = blockchain.optimism.node_inquirer
    inquirer.rpc_mapping.clear()
    updater = RotkiDataUpdater(
        msg_aggregator=database.msg_aggregator, user_db=database, chains_aggregator=blockchain,
    )
    node = NodeName(
        name='new archive', endpoint='https://archive.example.com',
        owned=False, blockchain=SupportedBlockchain.OPTIMISM,
    )
    with (
        patch.object(updater, '_update_user_nodes', return_value=({node}, set())),
        patch.object(inquirer, 'attempt_connect', side_effect=partial(
            _connect_archive_rpc, inquirer,
        )) as connect,
    ):
        database.add_rpc_node(WeightedNode(node_info=node, active=active, weight=FVal(weight)))
        updater.update_rpc_nodes(data=[], version=1)
        wait(inquirer.task_supervisor.tasks, timeout=5)
    if active and weight != '0':
        connect.assert_called_once_with(node=node, connectivity_check=True)
        assert inquirer.has_archive_node()
        assert [entry.node_info for entry in inquirer.get_archive_call_order()] == [node]
    else:
        connect.assert_not_called()
        assert not inquirer.has_archive_node()
