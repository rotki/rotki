from contextlib import ExitStack
from pathlib import Path
from shutil import rmtree
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.constants.misc import (
    DEFAULT_SQL_VM_INSTRUCTIONS_CB,
    GLOBALDB_NAME,
    GLOBALDIR_NAME,
    USERDB_NAME,
    USERSDIR_NAME,
)
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.db.drivers.sqlite import CONNECTION_MAP, DBConnection, DBConnectionType
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.tests.fixtures.globaldb import create_globaldb, is_pristine_packaged_globaldb
from rotkehlchen.tests.utils.database import (
    DEFAULT_TEST_DB_PASSWORD,
    TEST_KDF_ITER,
    _use_prepared_db,
    get_sqlcipher_default_kdf_iter,
    mock_db_schema_sanity_check,
    mock_dbhandler_sync_globaldb_assets,
    populate_test_db,
    run_no_db_upgrades,
    set_sqlcipher_default_kdf_iter,
)
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from collections.abc import Generator

    import rsqlite

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.balances.manual import ManuallyTrackedBalance
    from rotkehlchen.chain.accounts import BlockchainAccounts


@pytest.fixture(scope='session', name='userdb_template')
def fixture_userdb_template(
        globaldb_template: rsqlite.Connection,
        tmpdir_factory: pytest.TempdirFactory,
) -> bytes:
    """Build one fresh encrypted user DB per worker against the packaged global DB snapshot."""
    template_root = Path(tmpdir_factory.mktemp('userdb_template'))
    global_dir = template_root / GLOBALDIR_NAME
    user_dir = template_root / USERSDIR_NAME / 'template_user'
    global_dir.mkdir(parents=True, exist_ok=True)
    user_dir.mkdir(parents=True, exist_ok=True)
    (global_dir / GLOBALDB_NAME).touch()

    saved_globaldb = GlobalDBHandler._GlobalDBHandler__instance  # type: ignore[attr-defined]
    saved_resolver = AssetResolver._AssetResolver__instance  # type: ignore[attr-defined]
    saved_resolver_globaldb = getattr(AssetResolver, '_globaldb', None)
    saved_global_conn = CONNECTION_MAP.get(DBConnectionType.GLOBAL)
    saved_user_conn = CONNECTION_MAP.get(DBConnectionType.USER)
    previous_kdf = set_sqlcipher_default_kdf_iter(TEST_KDF_ITER)

    temp_globaldb: GlobalDBHandler | None = None
    temp_userdb: DBHandler | None = None
    try:
        def _initialize_template_globaldb(
                global_dir: Path,  # pylint: disable=unused-argument
                db_filename: str,  # pylint: disable=unused-argument
                sql_vm_instructions_cb: int,
                cached_statements: int | None = None,
        ) -> tuple[DBConnection, bool]:
            connection = DBConnection(
                path=':memory:',
                connection_type=DBConnectionType.GLOBAL,
                sql_vm_instructions_cb=sql_vm_instructions_cb,
                cached_statements=cached_statements,
            )
            globaldb_template.backup(connection._conn)
            return connection, False

        with ExitStack() as stack:
            stack.enter_context(patch(
                'rotkehlchen.globaldb.utils.initialize_globaldb',
                side_effect=_initialize_template_globaldb,
            ))
            stack.enter_context(patch(
                'rotkehlchen.globaldb.handler.initialize_globaldb',
                side_effect=_initialize_template_globaldb,
            ))
            stack.enter_context(patch_decoder_reload_data())
            temp_globaldb = create_globaldb(
                data_directory=template_root,
                sql_vm_instructions_cb=0,
                messages_aggregator=MessagesAggregator(),
            )

        temp_userdb = DBHandler(
            user_data_dir=user_dir,
            password=DEFAULT_TEST_DB_PASSWORD,
            msg_aggregator=MessagesAggregator(),
            initial_settings=None,
            sql_vm_instructions_cb=0,
            resume_from_backup=False,
        )
        temp_userdb.disconnect()
        temp_userdb = None

        wal_file = user_dir / f'{USERDB_NAME}-wal'
        assert not wal_file.exists(), 'User DB template still has an uncheckpointed WAL file'
        return (user_dir / USERDB_NAME).read_bytes()
    finally:
        if temp_userdb is not None:
            temp_userdb.disconnect()
        if temp_globaldb is not None:
            temp_globaldb.cleanup()
        set_sqlcipher_default_kdf_iter(previous_kdf)
        GlobalDBHandler._GlobalDBHandler__instance = saved_globaldb  # type: ignore[attr-defined]
        AssetResolver._AssetResolver__instance = saved_resolver  # type: ignore[attr-defined]
        if saved_resolver_globaldb is not None:
            AssetResolver._globaldb = saved_resolver_globaldb
        if saved_resolver is not None:
            AssetResolver.clean_memory_cache()
        if saved_global_conn is None:
            CONNECTION_MAP.pop(DBConnectionType.GLOBAL, None)
        else:
            CONNECTION_MAP[DBConnectionType.GLOBAL] = saved_global_conn
        if saved_user_conn is None:
            CONNECTION_MAP.pop(DBConnectionType.USER, None)
        else:
            CONNECTION_MAP[DBConnectionType.USER] = saved_user_conn
        rmtree(template_root, ignore_errors=True)


def resolve_userdb_template(
        *,
        request: pytest.FixtureRequest,
        globaldb: GlobalDBHandler,
        user_data_dir: Path,
        db_password: str,
        use_custom_database: str | None,
        perform_upgrades_at_unlock: bool,
        skip_sync_globaldb_assets: bool,
) -> bytes | None:
    """Return the worker user DB template bytes if this test can safely clone from it."""
    if (
            request.config.getoption('no_userdb_template') is False and
            use_custom_database is None and
            perform_upgrades_at_unlock is True and
            skip_sync_globaldb_assets is False and
            db_password == DEFAULT_TEST_DB_PASSWORD and
            not (user_data_dir / USERDB_NAME).exists() and
            is_pristine_packaged_globaldb(globaldb) and
            get_sqlcipher_default_kdf_iter() == TEST_KDF_ITER
    ):
        return request.getfixturevalue('userdb_template')

    return None


@pytest.fixture(name='username')
def fixture_username():
    return 'testuser'


@pytest.fixture(name='ignored_assets')
def fixture_ignored_assets() -> list[Asset] | None:
    return None


@pytest.fixture(name='user_data_dir')
def fixture_user_data_dir(data_dir, username) -> Path:
    """Create and return the user data directory. Clean up old directory if existing"""
    user_data_dir = data_dir / USERSDIR_NAME / username
    rmtree(user_data_dir, ignore_errors=True)
    user_data_dir.mkdir(parents=True, exist_ok=True)
    return user_data_dir


@pytest.fixture(name='include_cryptocompare_key')
def fixture_include_cryptocompare_key() -> bool:
    """By default use a cryptocompare API key in all tests."""
    return True


@pytest.fixture(name='include_etherscan_key')
def fixture_include_etherscan_key() -> bool:
    return True


@pytest.fixture(name='include_blockscout_key')
def fixture_include_blockscout_key() -> bool:
    return True


@pytest.fixture(name='include_opensea_key')
def fixture_include_opensea_key() -> bool:
    return True


@pytest.fixture(name='include_beaconchain_key')
def fixture_include_beaconchain_key() -> bool:
    return True


@pytest.fixture(name='tags')
def fixture_tags() -> list[dict[str, Any]]:
    return []


@pytest.fixture(name='manually_tracked_balances')
def fixture_manually_tracked_balances() -> list[ManuallyTrackedBalance]:
    return []


@pytest.fixture(name='sql_vm_instructions_cb')
def fixture_sql_vm_instructions_cb() -> int:
    return DEFAULT_SQL_VM_INSTRUCTIONS_CB


def _init_database(
        user_data_dir: Path,
        password: str,
        msg_aggregator: MessagesAggregator,
        db_settings: dict[str, Any] | None,
        ignored_assets: list[Asset] | None,
        blockchain_accounts: BlockchainAccounts,
        include_etherscan_key: bool,
        include_beaconchain_key: bool,
        include_cryptocompare_key: bool,
        include_opensea_key: bool,
        include_blockscout_key: bool,
        tags: list[dict[str, Any]],
        manually_tracked_balances: list[ManuallyTrackedBalance],
        data_migration_version: int,
        use_custom_database: str | None,
        sql_vm_instructions_cb: int,
        perform_upgrades_at_unlock: bool,
        skip_sync_globaldb_assets: bool,
        new_db_unlock_actions: tuple[str, ...] | None = None,
        userdb_template: bytes | None = None,
) -> DBHandler:
    if use_custom_database is not None:
        _use_prepared_db(user_data_dir, use_custom_database)
    elif userdb_template is not None:
        (user_data_dir / USERDB_NAME).write_bytes(userdb_template)

    with ExitStack() as stack:
        if use_custom_database is not None:
            stack.enter_context(mock_db_schema_sanity_check())
        if perform_upgrades_at_unlock is False:
            upgrades_patch = patch(
                'rotkehlchen.db.upgrade_manager.DBUpgradeManager.run_upgrades',
                side_effect=run_no_db_upgrades,
                autospec=True,
            )
            stack.enter_context(upgrades_patch)
            # without upgrades the DB may predate the connections the check reads
            stack.enter_context(patch.object(DBHandler, '_check_settings'))
            stack.enter_context(patch('rotkehlchen.db.dbhandler.track_history_event_deletions'))
        if skip_sync_globaldb_assets or userdb_template is not None:
            stack.enter_context(mock_dbhandler_sync_globaldb_assets())
        db = DBHandler(
            user_data_dir=user_data_dir,
            password=password,
            msg_aggregator=msg_aggregator,
            initial_settings=None,
            sql_vm_instructions_cb=sql_vm_instructions_cb,
            resume_from_backup=False,
        )
    # Make sure that the fixture provided data are included in the DB
    populate_test_db(
        db=db,
        db_settings=db_settings,
        ignored_assets=ignored_assets,
        data_migration_version=data_migration_version,
        blockchain_accounts=blockchain_accounts,
        add_accounts_to_db=True,
        include_etherscan_key=include_etherscan_key,
        include_blockscout_key=include_blockscout_key,
        include_beaconchain_key=include_beaconchain_key,
        include_cryptocompare_key=include_cryptocompare_key,
        include_opensea_key=include_opensea_key,
        tags=tags,
        manually_tracked_balances=manually_tracked_balances,
        new_db_unlock_actions=new_db_unlock_actions,
    )

    return db


@pytest.fixture
def database(
        request: pytest.FixtureRequest,
        globaldb,
        user_data_dir,
        function_scope_messages_aggregator,
        db_password,
        db_settings,
        start_with_logged_in_user,
        ignored_assets,
        blockchain_accounts,
        include_etherscan_key,
        include_blockscout_key,
        include_beaconchain_key,
        include_cryptocompare_key,
        include_opensea_key,
        tags,
        manually_tracked_balances,
        data_migration_version,
        use_custom_database,
        new_db_unlock_actions,
        sql_vm_instructions_cb,
        perform_upgrades_at_unlock,
        skip_sync_globaldb_assets,
) -> Generator[DBHandler | None]:
    if not start_with_logged_in_user:
        yield None
        return

    template = resolve_userdb_template(
        request=request,
        globaldb=globaldb,
        user_data_dir=user_data_dir,
        db_password=db_password,
        use_custom_database=use_custom_database,
        perform_upgrades_at_unlock=perform_upgrades_at_unlock,
        skip_sync_globaldb_assets=skip_sync_globaldb_assets,
    )
    db_handler = _init_database(
        user_data_dir=user_data_dir,
        msg_aggregator=function_scope_messages_aggregator,
        password=db_password,
        db_settings=db_settings,
        ignored_assets=ignored_assets,
        blockchain_accounts=blockchain_accounts,
        include_etherscan_key=include_etherscan_key,
        include_blockscout_key=include_blockscout_key,
        include_beaconchain_key=include_beaconchain_key,
        include_cryptocompare_key=include_cryptocompare_key,
        include_opensea_key=include_opensea_key,
        tags=tags,
        manually_tracked_balances=manually_tracked_balances,
        data_migration_version=data_migration_version,
        use_custom_database=use_custom_database,
        sql_vm_instructions_cb=sql_vm_instructions_cb,
        perform_upgrades_at_unlock=perform_upgrades_at_unlock,
        skip_sync_globaldb_assets=skip_sync_globaldb_assets,
        new_db_unlock_actions=new_db_unlock_actions,
        userdb_template=template,
    )
    yield db_handler

    db_handler.password = ''
    db_handler.disconnect()
    CachedSettings().reset()


@pytest.fixture(name='db_settings')
def fixture_db_settings() -> dict[str, Any] | None:
    return None


@pytest.fixture(name='use_custom_database')
def fixture_use_custom_database() -> str | None:
    return None
