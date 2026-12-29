import base64
import json
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import machineid
import pytest

import rotkehlchen.tests.utils.exchanges as exchange_tests
from rotkehlchen.chain.evm.node_inquirer import _connect_task_prefix
from rotkehlchen.connections.types import ConnectorIdentifier
from rotkehlchen.constants.misc import DEFAULT_MAX_LOG_SIZE_IN_MB, USERDB_NAME
from rotkehlchen.data_migrations.constants import LAST_USERDB_DATA_MIGRATION
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.db.settings import CachedSettings, DBSettings, ModifiableDBSettings
from rotkehlchen.db.updates import RotkiDataUpdater
from rotkehlchen.exchanges.constants import EXCHANGES_WITH_PASSPHRASE, EXCHANGES_WITHOUT_API_SECRET
from rotkehlchen.externalapis.etherscan import Etherscan
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BINANCEUS,
    LOCATION_COINBASEPRIME,
    LOCATION_GEMINI,
    LOCATION_KRAKEN,
    LOCATION_OKX,
)
from rotkehlchen.premium.premium import Premium, PremiumCredentials, SubscriptionStatus
from rotkehlchen.rotkehlchen import Rotkehlchen
from rotkehlchen.tests.fixtures.db import resolve_userdb_template
from rotkehlchen.tests.utils.api import create_api_server
from rotkehlchen.tests.utils.args import default_args
from rotkehlchen.tests.utils.blockchain import maybe_modify_rpc_nodes
from rotkehlchen.tests.utils.constants import (
    DEFAULT_TESTS_MAIN_CURRENCY,
    TEST_PREMIUM_DB_SIZE_LIMIT,
    TEST_PREMIUM_DEVICE_LIMIT,
    TEST_PREMIUM_ETH_STAKED_LIMIT,
    TEST_PREMIUM_HISTORY_EVENTS_LIMIT,
)
from rotkehlchen.tests.utils.database import (
    _use_prepared_db,
    mock_db_schema_sanity_check,
    mock_dbhandler_sync_globaldb_assets,
    perform_new_db_unlock_actions,
    populate_test_db,
    run_no_db_upgrades,
)
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.tests.utils.ethereum import wait_until_all_nodes_connected
from rotkehlchen.tests.utils.evm import maybe_mock_evm_inquirer
from rotkehlchen.tests.utils.factories import make_random_b64bytes
from rotkehlchen.tests.utils.history import maybe_mock_historical_price_queries
from rotkehlchen.tests.utils.inquirer import inquirer_inject_evm_managers_set_order
from rotkehlchen.tests.utils.mock import mock_proxies, patch_etherscan_request
from rotkehlchen.tests.utils.solana import patch_solana_inquirer_nodes
from rotkehlchen.tests.utils.substrate import wait_until_all_substrate_nodes_connected
from rotkehlchen.types import (
    AVAILABLE_MODULES_MAP,
    SupportedBlockchain,
    Timestamp,
)
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from collections.abc import Generator

    from rotkehlchen.api.server import APIServer
    from rotkehlchen.exchanges.exchange import ExchangeInterface
    from rotkehlchen.locations.types import LocationIdentifier


def maybe_clear_priority_tasks(rotki: Rotkehlchen) -> None:
    if (task_manager := rotki.task_manager) is not None:
        task_manager.priority_tasks_queue.clear()


@pytest.fixture(name='should_mock_settings')
def fixture_should_mock_settings():
    return True


@pytest.fixture(name='start_with_logged_in_user')
def fixture_start_with_logged_in_user():
    return True


@pytest.fixture(name='start_with_valid_premium')
def fixture_start_with_valid_premium():
    return False


@pytest.fixture(name='legacy_messages_via_websockets')
def fixture_legacy_messages_via_websockets():
    """Decide whether rotki notifier will be instantiated for message aggregator in tests"""
    return False


@pytest.fixture(name='rotki_premium_credentials')
def fixture_rotki_premium_credentials() -> PremiumCredentials:
    return PremiumCredentials(
        given_api_key=base64.b64encode(make_random_b64bytes(128)).decode(),
        given_api_secret=base64.b64encode(make_random_b64bytes(128)).decode(),
    )


@pytest.fixture(name='premium_limits_override')
def fixture_premium_limits_override() -> dict[str, int]:
    """Override specific premium limits. Return empty dict for defaults."""
    return {}


@pytest.fixture(name='desktop_device_id')
def fixture_desktop_device_id(username: str) -> Generator[str]:
    """Use a fixed machine identity and the desktop registration path on any test host."""
    with (
        patch.object(machineid, 'id', return_value='rotki-test-machine'),
        patch('rotkehlchen.premium.premium.check_docker_container', return_value=None),
    ):
        yield machineid.hashed_id(username)


@pytest.fixture(name='rotki_premium_object')
def fixture_rotki_premium_object(
        rotki_premium_credentials,
        username,
        premium_limits_override: dict[str, int],
) -> Premium:
    """Create an active rotki premium object with valid credentials"""
    premium = Premium(
        credentials=rotki_premium_credentials,
        username=username,
        msg_aggregator=MessagesAggregator(),
        db=None,  # type: ignore # Since the fixture loads before others it was causing errors with the api fixture since the user folder already exists. Needs a bit of work to be figured out but is only used for the premium devices
    )
    premium.status = SubscriptionStatus.ACTIVE
    default_limits = {
        'limit_of_devices': TEST_PREMIUM_DEVICE_LIMIT,
        'max_backup_size_mb': TEST_PREMIUM_DB_SIZE_LIMIT,
        'history_events_limit': TEST_PREMIUM_HISTORY_EVENTS_LIMIT,
        'eth_staked_limit': TEST_PREMIUM_ETH_STAKED_LIMIT,
    }
    default_limits.update(premium_limits_override)
    premium._cached_limits = default_limits  # type: ignore[assignment]
    return premium


@pytest.fixture(name='data_migration_version', scope='session')
def fixture_data_migration_version() -> int:
    return LAST_USERDB_DATA_MIGRATION


@pytest.fixture(name='max_size_in_mb_all_logs')
def fixture_max_size_in_mb_all_logs() -> int:
    return DEFAULT_MAX_LOG_SIZE_IN_MB


@pytest.fixture(name='cli_args')
def fixture_cli_args(data_dir, ethrpc_endpoint, max_size_in_mb_all_logs):
    return default_args(data_dir=data_dir, ethrpc_endpoint=ethrpc_endpoint, max_size_in_mb_all_logs=max_size_in_mb_all_logs)  # noqa: E501


@pytest.fixture(name='perform_upgrades_at_unlock')
def fixture_perform_upgrades_at_unlock():
    """Perform user DB upgrades as normal during user unlock"""
    return True


@pytest.fixture(name='skip_sync_globaldb_assets')
def fixture_skip_sync_globaldb_assets():
    """Skip syncing globaldb assets with user db.
    Needed for tests with older dbs where the history_events `ignored` column isn't present
    and the test has to not run the DB upgrades.
    """
    return False


@pytest.fixture(name='add_accounts_to_db')
def fixture_add_blockchain_accounts_to_db():
    """If True, adds blockchain accounts to the db at unlock"""
    return True


@pytest.fixture(name='new_db_unlock_actions')
def fixture_new_db_unlock_actions():
    """Overwrite actions to perform at unlock of a fresh DB. None means overwrite with nothing.

    Otherwise it's a sequence of actions to overwrite it with. Valid actions are:
    ('rpc_nodes',)

    Default is just to write rpc nodes in the DB
    """
    return ('rpc_nodes',)


def patch_and_enter_before_unlock(
        rotki,
        stack,
        network_mocking,
        ethereum_modules,
        ksm_rpc_endpoint,
        ethereum_manager_connect_at_start,
        optimism_manager_connect_at_start,
        polygon_pos_manager_connect_at_start,
        arbitrum_one_manager_connect_at_start,
        gnosis_manager_connect_at_start,
        base_manager_connect_at_start,
        scroll_manager_connect_at_start,
        binance_sc_manager_connect_at_start,
        hyperliquid_manager_connect_at_start,
        monad_manager_connect_at_start,
        sonic_manager_connect_at_start,
        robinhood_manager_connect_at_start,
        ink_manager_connect_at_start,
        kusama_manager_connect_at_start,
        have_decoders,
        use_custom_database,
        new_db_unlock_actions,
        perform_upgrades_at_unlock,
        should_mock_settings=True,
) -> None:
    # Do not connect to the usual nodes at start by default. Do not want to spam
    # them during our tests. It's configurable per test, with the default being nothing
    def mock_get_rpc_nodes(blockchain, only_active):  # pylint: disable=unused-argument
        if network_mocking is True:
            return []

        if blockchain == SupportedBlockchain.ETHEREUM:
            return ethereum_manager_connect_at_start
        elif blockchain == SupportedBlockchain.OPTIMISM:
            return optimism_manager_connect_at_start
        elif blockchain == SupportedBlockchain.POLYGON_POS:
            return polygon_pos_manager_connect_at_start
        elif blockchain == SupportedBlockchain.ARBITRUM_ONE:
            return arbitrum_one_manager_connect_at_start
        elif blockchain == SupportedBlockchain.SCROLL:
            return scroll_manager_connect_at_start
        elif blockchain == SupportedBlockchain.GNOSIS:
            return gnosis_manager_connect_at_start
        elif blockchain == SupportedBlockchain.BASE:
            return base_manager_connect_at_start
        elif blockchain == SupportedBlockchain.BINANCE_SC:
            return binance_sc_manager_connect_at_start
        elif blockchain == SupportedBlockchain.HYPERLIQUID:
            return hyperliquid_manager_connect_at_start
        elif blockchain == SupportedBlockchain.MONAD:
            return monad_manager_connect_at_start
        elif blockchain == SupportedBlockchain.SONIC:
            return sonic_manager_connect_at_start
        elif blockchain == SupportedBlockchain.ROBINHOOD:
            return robinhood_manager_connect_at_start
        elif blockchain == SupportedBlockchain.INK:
            return ink_manager_connect_at_start

        raise AssertionError(f'Got to get_rpc_nodes during test with unknown {blockchain=}')
    evm_rpcconnect_patch = patch(
        'rotkehlchen.db.dbhandler.DBHandler.get_rpc_nodes',
        side_effect=mock_get_rpc_nodes,
    )

    ksm_rpcconnect_patch = patch(
        'rotkehlchen.rotkehlchen.KUSAMA_NODES_TO_CONNECT_AT_START',
        new=kusama_manager_connect_at_start,
    )
    # don't perform checks for updates
    rotki_updates_patch = patch(
        'rotkehlchen.db.updates.RotkiDataUpdater.check_for_updates',
        autospec=True,
    )

    # And now enter all patched contexts
    stack.enter_context(evm_rpcconnect_patch)
    stack.enter_context(ksm_rpcconnect_patch)
    stack.enter_context(rotki_updates_patch)

    # Mock the initial get settings to include the specified ethereum modules
    if should_mock_settings:
        def mock_get_settings(_cursor) -> DBSettings:
            return DBSettings(
                active_modules=ethereum_modules,
                ksm_rpc_endpoint=ksm_rpc_endpoint,
                main_currency=DEFAULT_TESTS_MAIN_CURRENCY,
            )
        settings_patch = patch.object(rotki, 'get_settings', side_effect=mock_get_settings)
        stack.enter_context(settings_patch)

    if have_decoders is False:  # do not initialize the decoders at all -- saves time
        no_decoder_patch = patch('rotkehlchen.chain.evm.decoding.decoder.EVMTransactionDecoder.__init__', side_effect=lambda **kwargs: None)  # noqa: E501
        stack.enter_context(no_decoder_patch)

    if use_custom_database is not None:
        stack.enter_context(mock_db_schema_sanity_check())

    if new_db_unlock_actions is None:
        new_db_unlock_actions_patch = patch('rotkehlchen.rotkehlchen.Rotkehlchen._perform_new_db_actions', side_effect=lambda *args: None)  # noqa: E501
    else:
        def actions_after_unlock(self) -> None:
            perform_new_db_unlock_actions(db=self.data.db, new_db_unlock_actions=new_db_unlock_actions)  # noqa: E501

        new_db_unlock_actions_patch = patch('rotkehlchen.rotkehlchen.Rotkehlchen._perform_new_db_actions', side_effect=actions_after_unlock, autospec=True)  # noqa: E501
    stack.enter_context(new_db_unlock_actions_patch)
    # disable migrations at unlock for tests
    stack.enter_context(patch(
        'rotkehlchen.data_migrations.manager.DataMigrationManager.maybe_migrate_data',
        side_effect=lambda *args: None,
    ))
    if perform_upgrades_at_unlock is False:
        upgrades_patch = patch(
            'rotkehlchen.db.upgrade_manager.DBUpgradeManager.run_upgrades',
            side_effect=run_no_db_upgrades,
            autospec=True,
        )
        stack.enter_context(upgrades_patch)


def patch_no_op_unlock(rotki, stack, should_mock_settings=True) -> None:
    patch_and_enter_before_unlock(
        rotki=rotki,
        stack=stack,
        network_mocking=True,
        ethereum_modules=[],
        ksm_rpc_endpoint='',
        ethereum_manager_connect_at_start=[],
        optimism_manager_connect_at_start=[],
        polygon_pos_manager_connect_at_start=[],
        arbitrum_one_manager_connect_at_start=[],
        gnosis_manager_connect_at_start=[],
        base_manager_connect_at_start=[],
        scroll_manager_connect_at_start=[],
        binance_sc_manager_connect_at_start=[],
        hyperliquid_manager_connect_at_start=[],
        monad_manager_connect_at_start=[],
        sonic_manager_connect_at_start=[],
        robinhood_manager_connect_at_start=[],
        ink_manager_connect_at_start=[],
        kusama_manager_connect_at_start=[],
        have_decoders=False,
        use_custom_database=False,
        new_db_unlock_actions=None,
        perform_upgrades_at_unlock=False,
        should_mock_settings=should_mock_settings,
    )


def initialize_mock_rotkehlchen_instance(
        rotki,
        start_with_logged_in_user,
        start_with_valid_premium,
        db_password,
        rotki_premium_object,
        username,
        blockchain_accounts,
        include_etherscan_key,
        include_beaconchain_key,
        include_cryptocompare_key,
        include_opensea_key,
        include_blockscout_key,
        should_mock_price_queries,
        mocked_price_queries,
        ethereum_modules,
        db_settings,
        ignored_assets,
        tags,
        manually_tracked_balances,
        default_mock_price_value,
        ethereum_manager_connect_at_start,
        optimism_manager_connect_at_start,
        polygon_pos_manager_connect_at_start,
        arbitrum_one_manager_connect_at_start,
        gnosis_manager_connect_at_start,
        base_manager_connect_at_start,
        scroll_manager_connect_at_start,
        binance_sc_manager_connect_at_start,
        hyperliquid_manager_connect_at_start,
        monad_manager_connect_at_start,
        sonic_manager_connect_at_start,
        robinhood_manager_connect_at_start,
        ink_manager_connect_at_start,
        kusama_manager_connect_at_start,
        ksm_rpc_endpoint,
        max_tasks_num,
        legacy_messages_via_websockets,
        data_migration_version,
        use_custom_database,
        user_data_dir,
        perform_upgrades_at_unlock,
        new_db_unlock_actions,
        current_price_oracles_order,
        network_mocking,
        have_decoders,
        add_accounts_to_db,
        latest_accounting_rules,
        latest_accounting_rules_data,
        initialize_accounting_rules,
        should_mock_settings=True,
        historical_price_oracles_order=None,
        userdb_template: bytes | None = None,
) -> None:
    if not start_with_logged_in_user:
        return

    original_unlock = rotki.data.unlock

    def augmented_unlock(
            username: str,
            password: str,
            create_new: bool,
            resume_from_backup: bool,
            initial_settings: ModifiableDBSettings | None = None,
    ):
        """This is an augmented_unlock for the tests where after the original data.unlock
        happening in the start of rotkehlchen.unlock_user() we also add various fixture data
        to the DB so they can be picked up by the rest of the unlock function logic"""
        return_value = original_unlock(
            username=username,
            password=password,
            create_new=create_new,
            initial_settings=initial_settings,
            resume_from_backup=resume_from_backup,
        )
        populate_test_db(
            db=rotki.data.db,
            db_settings=db_settings,
            ignored_assets=ignored_assets,
            data_migration_version=data_migration_version,
            blockchain_accounts=blockchain_accounts,
            add_accounts_to_db=add_accounts_to_db,
            include_etherscan_key=include_etherscan_key,
            include_blockscout_key=include_blockscout_key,
            include_beaconchain_key=include_beaconchain_key,
            include_cryptocompare_key=include_cryptocompare_key,
            include_opensea_key=include_opensea_key,
            tags=tags,
            manually_tracked_balances=manually_tracked_balances,
        )
        return return_value

    data_unlock_patch = patch.object(rotki.data, 'unlock', side_effect=augmented_unlock)

    create_new = True
    if use_custom_database is not None:
        _use_prepared_db(user_data_dir, use_custom_database)
        create_new = False

    with ExitStack() as stack:
        stack.enter_context(data_unlock_patch)
        if create_new and userdb_template is not None:
            seeded = False

            def create_seeded_dbhandler(*args: Any, **kwargs: Any) -> DBHandler:
                nonlocal seeded
                if not seeded:
                    seeded = True
                    target_dir = kwargs['user_data_dir'] if 'user_data_dir' in kwargs else args[0]
                    db_path = target_dir / USERDB_NAME
                    if not db_path.exists():
                        db_path.write_bytes(userdb_template)
                        with mock_dbhandler_sync_globaldb_assets():
                            return DBHandler(*args, **kwargs)
                return DBHandler(*args, **kwargs)

            stack.enter_context(patch(
                'rotkehlchen.data_handler.DBHandler',
                side_effect=create_seeded_dbhandler,
            ))
        stack.enter_context(patch.object(Etherscan, 'detect_api_key_tier', return_value=None))
        patch_and_enter_before_unlock(
            rotki=rotki,
            stack=stack,
            network_mocking=network_mocking,
            ethereum_modules=ethereum_modules,
            ksm_rpc_endpoint=ksm_rpc_endpoint,
            ethereum_manager_connect_at_start=ethereum_manager_connect_at_start,
            optimism_manager_connect_at_start=optimism_manager_connect_at_start,
            polygon_pos_manager_connect_at_start=polygon_pos_manager_connect_at_start,
            arbitrum_one_manager_connect_at_start=arbitrum_one_manager_connect_at_start,
            gnosis_manager_connect_at_start=gnosis_manager_connect_at_start,
            base_manager_connect_at_start=base_manager_connect_at_start,
            scroll_manager_connect_at_start=scroll_manager_connect_at_start,
            binance_sc_manager_connect_at_start=binance_sc_manager_connect_at_start,
            hyperliquid_manager_connect_at_start=hyperliquid_manager_connect_at_start,
            monad_manager_connect_at_start=monad_manager_connect_at_start,
            sonic_manager_connect_at_start=sonic_manager_connect_at_start,
            robinhood_manager_connect_at_start=robinhood_manager_connect_at_start,
            ink_manager_connect_at_start=ink_manager_connect_at_start,
            kusama_manager_connect_at_start=kusama_manager_connect_at_start,
            have_decoders=have_decoders,
            use_custom_database=use_custom_database,
            new_db_unlock_actions=new_db_unlock_actions,
            perform_upgrades_at_unlock=perform_upgrades_at_unlock,
            should_mock_settings=should_mock_settings,
        )
        rotki.unlock_user(
            user=username,
            password=db_password,
            create_new=create_new,
            sync_approval='no',
            premium_credentials=None,
            resume_from_backup=False,
        )
        # unlock_user() initializes CachedSettings via rotki.get_settings().
        # In tests this method can be mocked, so re-sync cache from the actual DB.
        with rotki.data.db.conn.read_ctx() as cursor:
            CachedSettings().initialize(
                rotki.data.db.get_settings(cursor, have_premium=rotki.premium is not None),
            )

    rotki.task_manager.should_schedule = True
    if historical_price_oracles_order is None:
        historical_price_oracles_order = (
            HistoricalPriceOracle.COINGECKO,
            HistoricalPriceOracle.DEFILLAMA,
            HistoricalPriceOracle.UNISWAPV3,
            HistoricalPriceOracle.UNISWAPV2,
        )
    PriceHistorian().set_oracles_order(historical_price_oracles_order)
    inquirer_inject_evm_managers_set_order(
        inquirer=Inquirer(),
        add_defi_oracles=False,
        current_price_oracles_order=current_price_oracles_order,
        evm_managers=[rotki.chains_aggregator.ethereum],
    )
    # configure when task manager should run for tests
    rotki.task_manager.max_tasks_num = max_tasks_num
    # by now DB probably has all default rpc nodes as populating rpc nodes is the default
    # but for tests we should respect the connect_at_start fixtures
    # also populate the nodes lists to wait for connection
    evm_nodes_wait = []
    for blockchain, connect_at_start, evm_manager in (
            (SupportedBlockchain.ETHEREUM, ethereum_manager_connect_at_start, rotki.chains_aggregator.ethereum),  # noqa: E501
            (SupportedBlockchain.OPTIMISM, optimism_manager_connect_at_start, rotki.chains_aggregator.optimism),  # noqa: E501
            (SupportedBlockchain.POLYGON_POS, polygon_pos_manager_connect_at_start, rotki.chains_aggregator.polygon_pos),  # noqa: E501
            (SupportedBlockchain.ARBITRUM_ONE, arbitrum_one_manager_connect_at_start, rotki.chains_aggregator.arbitrum_one),  # noqa: E501
            (SupportedBlockchain.GNOSIS, gnosis_manager_connect_at_start, rotki.chains_aggregator.gnosis),  # noqa: E501
            (SupportedBlockchain.BASE, base_manager_connect_at_start, rotki.chains_aggregator.base),  # noqa: E501
            (SupportedBlockchain.SCROLL, scroll_manager_connect_at_start, rotki.chains_aggregator.scroll),  # noqa: E501
            (SupportedBlockchain.BINANCE_SC, binance_sc_manager_connect_at_start, rotki.chains_aggregator.binance_sc),  # noqa: E501
            (SupportedBlockchain.HYPERLIQUID, hyperliquid_manager_connect_at_start, rotki.chains_aggregator.hyperliquid),  # noqa: E501
            (SupportedBlockchain.MONAD, monad_manager_connect_at_start, rotki.chains_aggregator.monad),  # noqa: E501
            (SupportedBlockchain.SONIC, sonic_manager_connect_at_start, rotki.chains_aggregator.sonic),  # noqa: E501
            (SupportedBlockchain.ROBINHOOD, robinhood_manager_connect_at_start, rotki.chains_aggregator.robinhood),  # noqa: E501
            (SupportedBlockchain.INK, ink_manager_connect_at_start, rotki.chains_aggregator.ink),
    ):
        actual_nodes = maybe_modify_rpc_nodes(rotki.data.db, blockchain, connect_at_start)
        # since we are past evm inquirer initialization and we just wrote rpc nodes up we need to start the connection  # noqa: E501
        evm_manager.node_inquirer.maybe_connect_to_nodes(when_tracked_accounts=True)
        # Check if any connection tasks are pending to wait for
        if rotki.task_supervisor.has_task(_connect_task_prefix(evm_manager.node_inquirer.chain_name)):  # noqa: E501
            evm_nodes_wait.append((evm_manager.node_inquirer, actual_nodes))

    if start_with_valid_premium:
        rotki.premium = rotki_premium_object
        rotki.premium.msg_aggregator = rotki.msg_aggregator
        rotki.premium_sync_manager.premium = rotki.premium
        rotki.chains_aggregator.premium = rotki.premium
        # Add premium to all the modules
        for module_name in AVAILABLE_MODULES_MAP:
            module = rotki.chains_aggregator.get_module(module_name)
            if module is not None:
                module.premium = rotki.premium

    if legacy_messages_via_websockets is False:
        rotki.msg_aggregator.rotki_notifier = None

    # After unlocking when all objects are created we need to also include
    # customized fixtures that may have been set by the tests
    rotki.chains_aggregator.accounts = blockchain_accounts

    maybe_mock_historical_price_queries(
        historian=PriceHistorian(),
        should_mock_price_queries=should_mock_price_queries,
        mocked_price_queries=mocked_price_queries,
        default_mock_value=default_mock_price_value,
    )

    for evm_inquirer, connect_at_start in evm_nodes_wait:
        wait_until_all_nodes_connected(
            evm_inquirer=evm_inquirer,
            connect_at_start=connect_at_start,
        )

    if len(rotki.chains_aggregator.accounts.ksm) != 0:
        wait_until_all_substrate_nodes_connected(  # no connection would have been attempted if there are no accounts  # noqa: E501
            substrate_manager_connect_at_start=kusama_manager_connect_at_start,
            substrate_manager=rotki.chains_aggregator.kusama,
        )

    if initialize_accounting_rules:
        # add information for accounting rules
        data_updater = RotkiDataUpdater(
            msg_aggregator=rotki.msg_aggregator,
            user_db=rotki.data.db,
        )

        if latest_accounting_rules_data is None:
            for version, jsonfile in latest_accounting_rules:
                data_updater.update_accounting_rules(
                    data=json.loads(jsonfile.read_text(encoding='utf-8'))['accounting_rules'],
                    version=version,
                )
        else:
            for version, rules in latest_accounting_rules_data:
                data_updater.update_accounting_rules(
                    data=rules,
                    version=version,
                )


@pytest.fixture(name='uninitialized_rotkehlchen')
def fixture_uninitialized_rotkehlchen(cli_args, inquirer, asset_resolver, globaldb) -> Generator[Rotkehlchen]:  # noqa: E501  # pylint: disable=unused-argument
    """A rotkehlchen instance that has only had __init__ run but is not unlocked

    Adding the inquirer fixture as a requirement to make sure that any mocking that
    happens at the inquirer level is reflected in the tests.

    For this to happen inquirer fixture must be initialized before Rotkehlchen so
    that the inquirer initialization in Rotkehlchen's __init__ uses the fixture's instance

    Adding the AssetResolver as a requirement so that the first initialization happens here
    """
    rotki = Rotkehlchen(cli_args)
    with patch.object(Etherscan, 'detect_api_key_tier', return_value=None):
        yield rotki
    if rotki.user_is_logged_in:
        rotki.logout()  # clear the price historian and its references to this test's oracles
    else:
        rotki.data.logout()  # some tests only unlock the data handler


@pytest.fixture(name='mocked_proxies')
def fixture_mocked_proxies():
    return None


@pytest.fixture(name='rotkehlchen_api_server')
def fixture_rotkehlchen_api_server(
        request,
        uninitialized_rotkehlchen,
        rest_api_port,
        start_with_logged_in_user,
        start_with_valid_premium,
        db_password,
        rotki_premium_object,
        username,
        blockchain_accounts,
        include_etherscan_key,
        include_beaconchain_key,
        include_cryptocompare_key,
        include_opensea_key,
        include_blockscout_key,
        should_mock_price_queries,
        mocked_price_queries,
        ethereum_modules,
        db_settings,
        ignored_assets,
        tags,
        manually_tracked_balances,
        default_mock_price_value,
        ethereum_manager_connect_at_start,
        optimism_manager_connect_at_start,
        polygon_pos_manager_connect_at_start,
        arbitrum_one_manager_connect_at_start,
        gnosis_manager_connect_at_start,
        base_manager_connect_at_start,
        scroll_manager_connect_at_start,
        binance_sc_manager_connect_at_start,
        hyperliquid_manager_connect_at_start,
        monad_manager_connect_at_start,
        sonic_manager_connect_at_start,
        robinhood_manager_connect_at_start,
        ink_manager_connect_at_start,
        kusama_manager_connect_at_start,
        solana_nodes_connect_at_start,
        ksm_rpc_endpoint,
        max_tasks_num,
        legacy_messages_via_websockets,
        data_migration_version,
        use_custom_database,
        user_data_dir,
        perform_upgrades_at_unlock,
        new_db_unlock_actions,
        current_price_oracles_order,
        historical_price_oracles_order,
        network_mocking,
        mock_other_web3,
        ethereum_mock_data,
        optimism_mock_data,
        mocked_proxies,
        have_decoders,
        add_accounts_to_db,
        latest_accounting_rules,
        latest_accounting_rules_data,
        initialize_accounting_rules,
        should_mock_settings,
        enable_priority_tasks,
):
    """A partially mocked rotkehlchen server instance"""

    api_server = create_api_server(
        rotki=uninitialized_rotkehlchen,
        rest_port_number=rest_api_port,
    )
    userdb_template = (
        resolve_userdb_template(
            request=request,
            globaldb=GlobalDBHandler(),
            user_data_dir=user_data_dir,
            db_password=db_password,
            use_custom_database=use_custom_database,
            perform_upgrades_at_unlock=perform_upgrades_at_unlock,
            skip_sync_globaldb_assets=False,
        )
        if start_with_logged_in_user
        else None
    )
    initialize_mock_rotkehlchen_instance(
        rotki=api_server.rest_api.rotkehlchen,
        start_with_logged_in_user=start_with_logged_in_user,
        start_with_valid_premium=start_with_valid_premium,
        db_password=db_password,
        rotki_premium_object=rotki_premium_object,
        username=username,
        blockchain_accounts=blockchain_accounts,
        include_etherscan_key=include_etherscan_key,
        include_beaconchain_key=include_beaconchain_key,
        include_cryptocompare_key=include_cryptocompare_key,
        include_opensea_key=include_opensea_key,
        include_blockscout_key=include_blockscout_key,
        should_mock_price_queries=should_mock_price_queries,
        mocked_price_queries=mocked_price_queries,
        ethereum_modules=ethereum_modules,
        db_settings=db_settings,
        ignored_assets=ignored_assets,
        tags=tags,
        manually_tracked_balances=manually_tracked_balances,
        default_mock_price_value=default_mock_price_value,
        ethereum_manager_connect_at_start=ethereum_manager_connect_at_start,
        optimism_manager_connect_at_start=optimism_manager_connect_at_start,
        polygon_pos_manager_connect_at_start=polygon_pos_manager_connect_at_start,
        arbitrum_one_manager_connect_at_start=arbitrum_one_manager_connect_at_start,
        gnosis_manager_connect_at_start=gnosis_manager_connect_at_start,
        base_manager_connect_at_start=base_manager_connect_at_start,
        scroll_manager_connect_at_start=scroll_manager_connect_at_start,
        binance_sc_manager_connect_at_start=binance_sc_manager_connect_at_start,
        hyperliquid_manager_connect_at_start=hyperliquid_manager_connect_at_start,
        monad_manager_connect_at_start=monad_manager_connect_at_start,
        sonic_manager_connect_at_start=sonic_manager_connect_at_start,
        robinhood_manager_connect_at_start=robinhood_manager_connect_at_start,
        ink_manager_connect_at_start=ink_manager_connect_at_start,
        kusama_manager_connect_at_start=kusama_manager_connect_at_start,
        ksm_rpc_endpoint=ksm_rpc_endpoint,
        max_tasks_num=max_tasks_num,
        legacy_messages_via_websockets=legacy_messages_via_websockets,
        data_migration_version=data_migration_version,
        use_custom_database=use_custom_database,
        user_data_dir=user_data_dir,
        perform_upgrades_at_unlock=perform_upgrades_at_unlock,
        new_db_unlock_actions=new_db_unlock_actions,
        current_price_oracles_order=current_price_oracles_order,
        historical_price_oracles_order=historical_price_oracles_order,
        network_mocking=network_mocking,
        have_decoders=have_decoders,
        add_accounts_to_db=add_accounts_to_db,
        latest_accounting_rules=latest_accounting_rules,
        latest_accounting_rules_data=latest_accounting_rules_data,
        initialize_accounting_rules=initialize_accounting_rules,
        should_mock_settings=should_mock_settings,
        userdb_template=userdb_template,
    )
    if enable_priority_tasks is False:
        maybe_clear_priority_tasks(api_server.rest_api.rotkehlchen)

    with ExitStack() as stack:
        if start_with_logged_in_user is True:
            if network_mocking is True:
                if mock_other_web3:  # this allows only to match on ethereum only. To allow other chains we need to improve the logic since etherscan is the same object for all the chains  # noqa: E501
                    stack.enter_context(patch_etherscan_request(
                        etherscan=api_server.rest_api.rotkehlchen.chains_aggregator.ethereum.node_inquirer.etherscan,
                        mock_data=ethereum_mock_data,
                    ))

                for evm_chain, connect_at_start, mock_data in (
                        ('ethereum', ethereum_manager_connect_at_start, ethereum_mock_data),
                        ('optimism', optimism_manager_connect_at_start, optimism_mock_data),
                        ('polygon_pos', [], {}),
                        ('arbitrum_one', [], {}),
                        ('scroll', [], {}),
                        ('gnosis', [], {}),
                        ('base', [], {}),
                        ('binance_sc', [], {}),
                        ('hyperliquid', [], {}),
                          ('sonic', [], {}),
                        ('robinhood', [], {}),
                        ('ink', [], {}),
                ):
                    maybe_mock_evm_inquirer(
                        should_mock=mock_other_web3,
                        parent_stack=stack,
                        evm_inquirer=getattr(api_server.rest_api.rotkehlchen.chains_aggregator, evm_chain).node_inquirer,  # noqa: E501
                        manager_connect_at_start=connect_at_start,
                        mock_data=mock_data,
                    )

                patch_solana_inquirer_nodes(
                    stack=stack,
                    solana_inquirer=api_server.rest_api.rotkehlchen.chains_aggregator.solana.node_inquirer,
                    solana_nodes_connect_at_start=solana_nodes_connect_at_start,
                )

            if mocked_proxies is not None:
                mock_proxies(stack, mocked_proxies)

            stack.enter_context(patch_decoder_reload_data())

        yield api_server

    api_server.stop()


@pytest.fixture
def rotkehlchen_instance(
        request: pytest.FixtureRequest,
        uninitialized_rotkehlchen,
        start_with_logged_in_user,
        start_with_valid_premium,
        db_password,
        rotki_premium_object,
        username,
        blockchain_accounts,
        include_etherscan_key,
        include_beaconchain_key,
        include_cryptocompare_key,
        include_opensea_key,
        include_blockscout_key,
        should_mock_price_queries,
        mocked_price_queries,
        ethereum_modules,
        db_settings,
        ignored_assets,
        tags,
        manually_tracked_balances,
        default_mock_price_value,
        ethereum_manager_connect_at_start,
        optimism_manager_connect_at_start,
        polygon_pos_manager_connect_at_start,
        arbitrum_one_manager_connect_at_start,
        gnosis_manager_connect_at_start,
        base_manager_connect_at_start,
        scroll_manager_connect_at_start,
        binance_sc_manager_connect_at_start,
        hyperliquid_manager_connect_at_start,
        monad_manager_connect_at_start,
        sonic_manager_connect_at_start,
        robinhood_manager_connect_at_start,
        ink_manager_connect_at_start,
        kusama_manager_connect_at_start,
        ksm_rpc_endpoint,
        max_tasks_num,
        legacy_messages_via_websockets,
        data_migration_version,
        use_custom_database,
        user_data_dir,
        perform_upgrades_at_unlock,
        new_db_unlock_actions,
        current_price_oracles_order,
        network_mocking,
        have_decoders,
        add_accounts_to_db,
        latest_accounting_rules,
        latest_accounting_rules_data,
        initialize_accounting_rules,
        enable_priority_tasks,
) -> Rotkehlchen:
    """A partially mocked rotkehlchen instance"""
    userdb_template = (
        resolve_userdb_template(
            request=request,
            globaldb=GlobalDBHandler(),
            user_data_dir=user_data_dir,
            db_password=db_password,
            use_custom_database=use_custom_database,
            perform_upgrades_at_unlock=perform_upgrades_at_unlock,
            skip_sync_globaldb_assets=False,
        )
        if start_with_logged_in_user
        else None
    )
    initialize_mock_rotkehlchen_instance(
        rotki=uninitialized_rotkehlchen,
        start_with_logged_in_user=start_with_logged_in_user,
        start_with_valid_premium=start_with_valid_premium,
        db_password=db_password,
        rotki_premium_object=rotki_premium_object,
        username=username,
        blockchain_accounts=blockchain_accounts,
        include_etherscan_key=include_etherscan_key,
        include_beaconchain_key=include_beaconchain_key,
        include_cryptocompare_key=include_cryptocompare_key,
        include_opensea_key=include_opensea_key,
        include_blockscout_key=include_blockscout_key,
        should_mock_price_queries=should_mock_price_queries,
        mocked_price_queries=mocked_price_queries,
        ethereum_modules=ethereum_modules,
        db_settings=db_settings,
        ignored_assets=ignored_assets,
        tags=tags,
        manually_tracked_balances=manually_tracked_balances,
        default_mock_price_value=default_mock_price_value,
        ethereum_manager_connect_at_start=ethereum_manager_connect_at_start,
        optimism_manager_connect_at_start=optimism_manager_connect_at_start,
        polygon_pos_manager_connect_at_start=polygon_pos_manager_connect_at_start,
        arbitrum_one_manager_connect_at_start=arbitrum_one_manager_connect_at_start,
        gnosis_manager_connect_at_start=gnosis_manager_connect_at_start,
        base_manager_connect_at_start=base_manager_connect_at_start,
        scroll_manager_connect_at_start=scroll_manager_connect_at_start,
        binance_sc_manager_connect_at_start=binance_sc_manager_connect_at_start,
        hyperliquid_manager_connect_at_start=hyperliquid_manager_connect_at_start,
        monad_manager_connect_at_start=monad_manager_connect_at_start,
        sonic_manager_connect_at_start=sonic_manager_connect_at_start,
        robinhood_manager_connect_at_start=robinhood_manager_connect_at_start,
        ink_manager_connect_at_start=ink_manager_connect_at_start,
        kusama_manager_connect_at_start=kusama_manager_connect_at_start,
        ksm_rpc_endpoint=ksm_rpc_endpoint,
        max_tasks_num=max_tasks_num,
        legacy_messages_via_websockets=legacy_messages_via_websockets,
        data_migration_version=data_migration_version,
        use_custom_database=use_custom_database,
        user_data_dir=user_data_dir,
        perform_upgrades_at_unlock=perform_upgrades_at_unlock,
        new_db_unlock_actions=new_db_unlock_actions,
        current_price_oracles_order=current_price_oracles_order,
        network_mocking=network_mocking,
        have_decoders=have_decoders,
        add_accounts_to_db=add_accounts_to_db,
        latest_accounting_rules=latest_accounting_rules,
        latest_accounting_rules_data=latest_accounting_rules_data,
        initialize_accounting_rules=initialize_accounting_rules,
        userdb_template=userdb_template,
    )
    if enable_priority_tasks is False:
        maybe_clear_priority_tasks(uninitialized_rotkehlchen)

    return uninitialized_rotkehlchen


@pytest.fixture
def rotkehlchen_api_server_with_exchanges(
        rotkehlchen_api_server: APIServer,
        added_exchanges: list[LocationIdentifier],
        gemini_test_base_uri: str,
        gemini_sandbox_api_secret: bytes,
        gemini_sandbox_api_key: str,
        okx_api_key: str,
        okx_api_secret: bytes,
        okx_passphrase: str,
):
    """Adds mock exchange objects to the rotkehlchen_server fixture"""
    exchanges = rotkehlchen_api_server.rest_api.rotkehlchen.exchange_manager.connected_exchanges
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    for exchange_location in added_exchanges:
        name = str(exchange_location)
        if exchange_location == LOCATION_BINANCEUS:
            name = 'binance'
        create_fn = getattr(exchange_tests, f'create_test_{name}')
        passphrase = None
        kwargs: dict[str, Any] = {}
        if exchange_location in EXCHANGES_WITH_PASSPHRASE:
            passphrase = '123'
            kwargs['passphrase'] = passphrase
        if exchange_location == LOCATION_GEMINI:
            kwargs['base_uri'] = gemini_test_base_uri
            kwargs['api_key'] = gemini_sandbox_api_key
            kwargs['api_secret'] = gemini_sandbox_api_secret
        if exchange_location == LOCATION_OKX:
            kwargs['api_key'] = okx_api_key
            kwargs['secret'] = okx_api_secret
            kwargs['passphrase'] = okx_passphrase
        if exchange_location == LOCATION_BINANCEUS:
            kwargs['location'] = LOCATION_BINANCEUS
        if exchange_location == LOCATION_COINBASEPRIME:
            kwargs['name'] = 'CoinbasePrime account'

        exchangeobj: ExchangeInterface = create_fn(
            database=rotki.data.db,
            msg_aggregator=rotki.msg_aggregator,
            **kwargs,
        )
        kraken_account_type = exchangeobj.account_type if exchange_location == LOCATION_KRAKEN else None  # type: ignore  # noqa: E501
        exchanges[exchange_location] = [exchangeobj]
        exchangeobj.connection_identifier = rotki.data.db.add_exchange(  # also save it in the DB
            name=exchangeobj.name,
            connector=ConnectorIdentifier(exchange_location),
            api_key=exchangeobj.api_key,
            api_secret=exchangeobj.secret if exchange_location not in EXCHANGES_WITHOUT_API_SECRET else None,  # noqa: E501
            passphrase=passphrase,
            kraken_account_type=kraken_account_type,
            binance_history_start_ts=Timestamp(0) if exchange_location == LOCATION_BINANCE else None,  # noqa: E501
        )

    yield rotkehlchen_api_server
    rotkehlchen_api_server.stop()
