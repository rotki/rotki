import shutil
from contextlib import ExitStack, closing
from pathlib import Path
from shutil import copyfile
from typing import TYPE_CHECKING, Final
from unittest.mock import patch

import pytest
import rsqlite

from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.constants.assets import A_BTC, A_ETH, A_EUR
from rotkehlchen.constants.misc import GLOBALDB_NAME, GLOBALDIR_NAME
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.globaldb.upgrades.manager import UPGRADES_LIST
from rotkehlchen.globaldb.utils import GLOBAL_DB_VERSION
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.tests.utils.database import mock_db_schema_sanity_check
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.tests.utils.globaldb import patch_for_globaldb_upgrade_to
from rotkehlchen.types import Price, Timestamp

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.globaldb.migrations.manager import MigrationRecord
    from rotkehlchen.utils.upgrades import UpgradeRecord


PACKAGED_GLOBALDB: Final = Path(__file__).resolve().parents[2] / 'data' / GLOBALDB_NAME


def _backup_from_disk(source: Path, destination: rsqlite.Connection) -> None:
    with closing(rsqlite.connect(
            database=source,
            check_same_thread=False,
            isolation_level=None,
    )) as disk_conn:
        disk_conn.backup(destination)


@pytest.fixture(scope='session', name='globaldb_template')
def fixture_globaldb_template() -> Generator[rsqlite.Connection]:
    """Snapshot the packaged database once per worker, before migrations or test mutations."""
    with closing(rsqlite.connect(':memory:', check_same_thread=False, isolation_level=None)) as db:
        _backup_from_disk(PACKAGED_GLOBALDB, db)
        db.execute('PRAGMA query_only=ON')
        yield db


@pytest.fixture(name='generatable_user_ethereum_tokens')
def fixture_generatable_user_ethereum_tokens() -> bool:
    return False


@pytest.fixture(name='user_ethereum_tokens')
def fixture_user_ethereum_tokens() -> list[EvmToken] | Callable | None:
    return None


@pytest.fixture(name='reload_user_assets')
def fixture_reload_user_assets() -> bool:
    return True


@pytest.fixture(name='target_globaldb_version')
def fixture_target_globaldb_version() -> int:
    return GLOBAL_DB_VERSION


@pytest.fixture(name='globaldb_upgrades')
def fixture_globaldb_upgrades() -> list[UpgradeRecord]:
    return UPGRADES_LIST


@pytest.fixture(name='globaldb_migrations')
def fixture_globaldb_migrations() -> list[MigrationRecord]:
    return []


@pytest.fixture(name='run_globaldb_migrations')
def fixture_run_globaldb_migrations() -> bool:
    """Run the given globalDB migrations list or not.
    If not then last_migration_version is never written in the DB"""
    return True


@pytest.fixture(name='empty_global_addressbook')
def fixture_empty_global_addressbook() -> bool:
    """Whether to clear addressbook in the globaldb or not"""
    return False


@pytest.fixture(name='remove_global_assets')
def fixture_remove_global_assets() -> list[str]:
    """Asset identifiers to remove from the globalDB"""
    return []


@pytest.fixture(name='load_global_caches')
def fixture_load_global_caches() -> list[str]:
    """A list of counterparties of the decoders for which the global cache should be loaded."""
    return []


@pytest.fixture(autouse=True, name='use_in_memory_globaldb')
def fixture_use_in_memory_globaldb() -> bool:
    return True


@pytest.fixture(name='globaldb_cached_statements')
def fixture_globaldb_cached_statements() -> int | None:
    return None


def create_globaldb(
        data_directory,
        sql_vm_instructions_cb,
        messages_aggregator,
        perform_assets_updates=False,
        cached_statements: int | None = None,
) -> GlobalDBHandler:
    # Since this is a singleton and we want it initialized everytime the fixture
    # is called make sure its instance is always starting from scratch
    GlobalDBHandler._GlobalDBHandler__instance = None  # type: ignore
    AssetResolver._AssetResolver__instance = None  # type: ignore

    return GlobalDBHandler(
        data_dir=data_directory,
        sql_vm_instructions_cb=sql_vm_instructions_cb,
        msg_aggregator=messages_aggregator,
        perform_assets_updates=perform_assets_updates,
        cached_statements=cached_statements,
    )


def _initialize_fixture_globaldb(
        custom_globaldb,
        template: rsqlite.Connection | None,
        tmpdir_factory,
        sql_vm_instructions_cb: int,
        reload_user_assets,
        target_globaldb_version,
        globaldb_upgrades,
        globaldb_migrations,
        run_globaldb_migrations,
        empty_global_addressbook,
        remove_global_assets,
        load_global_caches,
        messages_aggregator,
        use_in_memory_globaldb,
        globaldb_cached_statements,
) -> tuple[GlobalDBHandler, Path]:
    source_db_path = (
        PACKAGED_GLOBALDB if custom_globaldb is None else
        Path(__file__).resolve().parents[1] / 'data' / custom_globaldb
    )
    new_data_dir = Path(tmpdir_factory.mktemp('test_data_dir'))
    new_global_dir = new_data_dir / GLOBALDIR_NAME
    new_global_dir.mkdir(parents=True, exist_ok=True)
    if use_in_memory_globaldb is True:
        (new_global_dir / GLOBALDB_NAME).touch()
    else:
        copyfile(source_db_path, new_global_dir / GLOBALDB_NAME)
    with ExitStack() as stack:
        if use_in_memory_globaldb is True:
            def _initialize_in_memory_globaldb(
                    global_dir: Path,
                    db_filename: str,
                    sql_vm_instructions_cb: int,
                    cached_statements: int | None = None,
            ) -> tuple[DBConnection, bool]:
                connection = DBConnection(
                    path=':memory:',
                    connection_type=DBConnectionType.GLOBAL,
                    sql_vm_instructions_cb=sql_vm_instructions_cb,
                    cached_statements=cached_statements,
                )
                if template is None:
                    _backup_from_disk(source_db_path, connection._conn)
                else:
                    template.backup(connection._conn)
                return connection, False

            stack.enter_context(patch(
                'rotkehlchen.globaldb.utils.initialize_globaldb',
                side_effect=_initialize_in_memory_globaldb,
            ))
            stack.enter_context(patch(
                'rotkehlchen.globaldb.handler.initialize_globaldb',
                side_effect=_initialize_in_memory_globaldb,
            ))
        stack.enter_context(
            patch('rotkehlchen.globaldb.migrations.manager.MIGRATIONS_LIST', globaldb_migrations),
        )
        if run_globaldb_migrations is False:
            stack.enter_context(
                patch('rotkehlchen.globaldb.upgrades.manager.maybe_apply_globaldb_migrations', side_effect=lambda *args: None),  # noqa: E501
            )
        if reload_user_assets is False:
            stack.enter_context(
                patch('rotkehlchen.globaldb.upgrades.manager.UPGRADES_LIST', globaldb_upgrades),
            )
            stack.enter_context(
                patch('rotkehlchen.globaldb.utils.GLOBAL_DB_VERSION', target_globaldb_version),
            )
        if target_globaldb_version != GLOBAL_DB_VERSION:
            stack.enter_context(mock_db_schema_sanity_check())
            patch_for_globaldb_upgrade_to(stack, target_globaldb_version)

        stack.enter_context(patch_decoder_reload_data(load_global_caches))
        globaldb = create_globaldb(
            data_directory=new_data_dir,
            sql_vm_instructions_cb=0,
            messages_aggregator=messages_aggregator,
            cached_statements=globaldb_cached_statements,
        )

    if (
            custom_globaldb is None and
            reload_user_assets is True and
            target_globaldb_version == GLOBAL_DB_VERSION and
            len(globaldb_migrations) == 0 and
            len(remove_global_assets) == 0
    ):
        globaldb._test_packaged_initial_changes = globaldb.conn._conn.total_changes  # type: ignore[attr-defined]

    if empty_global_addressbook is True:
        with globaldb.conn.write_ctx() as cursor:
            cursor.execute('DELETE FROM address_book')

    if len(remove_global_assets) > 0:
        with globaldb.conn.write_ctx() as cursor:
            cursor.executemany(
                'DELETE FROM assets WHERE identifier=?;',
                [(asset,) for asset in remove_global_assets],
            )

    return globaldb, new_data_dir


def is_pristine_packaged_globaldb(globaldb: GlobalDBHandler) -> bool:
    """Whether `globaldb` still has the exact unmodified packaged assets and spam tokens."""
    initial_changes = getattr(globaldb, '_test_packaged_initial_changes', None)
    return (
        initial_changes is not None and
        globaldb.conn._conn.total_changes == initial_changes
    )


@pytest.fixture(name='globaldb')
def fixture_globaldb(
        request: pytest.FixtureRequest,
        custom_globaldb,
        tmpdir_factory,
        sql_vm_instructions_cb,
        reload_user_assets,
        target_globaldb_version,
        globaldb_upgrades,
        globaldb_migrations,
        run_globaldb_migrations,
        empty_global_addressbook,
        remove_global_assets,
        load_global_caches,
        messages_aggregator,
        use_in_memory_globaldb,
        globaldb_cached_statements,
):
    template = None
    if (
            use_in_memory_globaldb is True and
            custom_globaldb is None and
            request.config.getoption('no_globaldb_template') is False
    ):
        template = request.getfixturevalue('globaldb_template')

    globaldb, new_data_dir = _initialize_fixture_globaldb(
        template=template,
        custom_globaldb=custom_globaldb,
        tmpdir_factory=tmpdir_factory,
        sql_vm_instructions_cb=sql_vm_instructions_cb,
        reload_user_assets=reload_user_assets,
        target_globaldb_version=target_globaldb_version,
        globaldb_upgrades=globaldb_upgrades,
        globaldb_migrations=globaldb_migrations,
        run_globaldb_migrations=run_globaldb_migrations,
        empty_global_addressbook=empty_global_addressbook,
        remove_global_assets=remove_global_assets,
        load_global_caches=load_global_caches,
        messages_aggregator=messages_aggregator,
        use_in_memory_globaldb=use_in_memory_globaldb,
        globaldb_cached_statements=globaldb_cached_statements,
    )
    yield globaldb

    globaldb.cleanup()
    shutil.rmtree(new_data_dir)


@pytest.fixture(name='custom_globaldb')
def fixture_custom_globaldb() -> int | None:
    return None


@pytest.fixture(name='historical_price_test_data')
def fixture_historical_price_test_data(globaldb):
    data = [HistoricalPrice(
        from_asset=A_BTC,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=Timestamp(1428994442),
        price=Price(FVal(210.865)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=Timestamp(1439048640),
        price=Price(FVal(1.13)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=Timestamp(1511626623),
        price=Price(FVal(396.56)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1511626622),
        price=Price(FVal(394.56)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=Timestamp(1539713117),
        price=Price(FVal(178.615)),
    ), HistoricalPrice(
        from_asset=A_BTC,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=Timestamp(1539713117),
        price=Price(FVal(5626.17)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1618481088),
        price=Price(FVal(2044.76)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1618481095),
        price=Price(FVal(2045.76)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1618481101),
        price=Price(FVal(2049.76)),
    ), HistoricalPrice(
        from_asset=A_BTC,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1618481102),
        price=Price(FVal(52342.5)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1618481103),
        price=Price(FVal(2049.96)),
    ), HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=Timestamp(1618481196),
        price=Price(FVal(2085.76)),
    )]
    globaldb.add_historical_prices(data)
