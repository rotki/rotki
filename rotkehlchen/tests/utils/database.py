import base64
import os
from contextlib import closing
from dataclasses import asdict
from shutil import copyfile
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import _patch, patch

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.chain.accounts import BlockchainAccountData, BlockchainAccounts
from rotkehlchen.chain.evm.nodes import populate_rpc_nodes_in_database
from rotkehlchen.constants.misc import USERDB_NAME
from rotkehlchen.db.checks import db_script_normalizer
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.misc import InputError
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.tests.utils.constants import DEFAULT_TESTS_MAIN_CURRENCY
from rotkehlchen.types import (
    ApiKey,
    ExternalService,
    ExternalServiceApiCredentials,
    SupportedBlockchain,
)

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.balances.manual import ManuallyTrackedBalance
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor


def _etherscan_test_api_key() -> ApiKey:
    # Add the tests only etherscan API key
    eth_api_key = os.environ.get('ETHERSCAN_API_KEY') or (
        'R7QNMZJF1Z5EZM96GMSZSQKHQK3V2TBKW5'
        if os.environ.get('MATRIX_JOB', 'others') == 'api'
        else '8JT7WQBB2VQP5C3416Y8X3S8GBA3CVZKP4'
    )
    return ApiKey(eth_api_key)


def _blockscout_test_api_key() -> ApiKey:
    return ApiKey(base64.b64decode(
        b'cHJvYXBpX2h5Mm1ycDNsbDFwQlVrUWxqR3RNVHNPWXVodEswdUJRaXhLOXNIM1JaSlBWRHBlVjBZMThaMzJnYmg5V0FTZlV4X0NvMnBo',
    ).decode())


def _beaconchain_test_api_key() -> ApiKey:
    return ApiKey(os.environ.get('BEACONCHAIN_API_KEY', 'MTlZNWEvN2ZXN2hnVVNNZzhHaGxP'))  # added by isaac  # noqa: E501


def _cryptocompare_test_api_key() -> ApiKey:
    return ApiKey('test-api-key')


def _opensea_test_api_key() -> ApiKey:
    return ApiKey(os.environ.get('OPENSEA_API_KEY', 'test-opensea-key'))


def maybe_include_etherscan_key(db: DBHandler, include_etherscan_key: bool) -> None:
    if not include_etherscan_key:
        return

    with db.user_write() as write_cursor:
        db.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.ETHERSCAN,
                api_key=_etherscan_test_api_key(),
            )])


def maybe_include_blockscout_key(db: DBHandler, include_blockscout_key: bool) -> None:
    if not include_blockscout_key:
        return

    with db.user_write() as write_cursor:
        db.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.BLOCKSCOUT,
                api_key=_blockscout_test_api_key(),
            )])


def maybe_include_beaconchain_key(db: DBHandler, include_beaconchain_key: bool) -> None:
    if not include_beaconchain_key:
        return

    with db.user_write() as write_cursor:
        db.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.BEACONCHAIN,
                api_key=_beaconchain_test_api_key(),
            )])


def maybe_include_cryptocompare_key(db: DBHandler, include_cryptocompare_key: bool) -> None:
    if not include_cryptocompare_key:
        return
    with db.user_write() as write_cursor:
        db.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.CRYPTOCOMPARE,
                api_key=_cryptocompare_test_api_key(),
            )])


def maybe_include_opensea_key(db: DBHandler, include_opensea_key: bool) -> None:
    """Add an OpenSea key, since rotki makes no OpenSea query without one. Recording cassettes
    needs a real key in OPENSEA_API_KEY; replaying works with the placeholder."""
    if not include_opensea_key:
        return
    with db.user_write() as write_cursor:
        db.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.OPENSEA,
                api_key=_opensea_test_api_key(),
            )])


def add_blockchain_accounts_to_db(db: DBHandler, blockchain_accounts: BlockchainAccounts) -> None:
    try:
        with db.user_write() as cursor:
            for name, value in asdict(blockchain_accounts).items():
                db.add_blockchain_accounts(
                    write_cursor=cursor,
                    account_data=[BlockchainAccountData(
                        chain=SupportedBlockchain(name.upper()),
                        address=x,
                    ) for x in value],
                )
    except InputError as e:
        raise AssertionError(
            f'Got error at test setup blockchain account addition: {e!s} '
            f'Probably using two different databases or too many fixtures initialized. '
            f'For example do not initialize both a rotki api server and another DB at same time',
        ) from e


def add_settings_to_test_db(
        db: DBHandler,
        db_settings: dict[str, Any] | None,
        ignored_assets: list[Asset] | None,
        data_migration_version: int | None,
) -> None:
    settings = {
        # DO not submit usage analytics during tests
        'submit_usage_analytics': False,
        'main_currency': DEFAULT_TESTS_MAIN_CURRENCY,
        'historical_price_oracles': [
            HistoricalPriceOracle.COINGECKO,
            HistoricalPriceOracle.DEFILLAMA,
            HistoricalPriceOracle.UNISWAPV3,
            HistoricalPriceOracle.UNISWAPV2,
        ],
    }
    # Set the given db_settings. The pre-set values have priority unless overridden here
    if db_settings is not None:
        settings.update(db_settings)

    with db.user_write() as write_cursor:
        db.set_settings(write_cursor=write_cursor, settings=ModifiableDBSettings(**settings))  # type: ignore
        if ignored_assets:
            for asset in ignored_assets:
                db.add_to_ignored_assets(write_cursor=write_cursor, asset=asset)

    if data_migration_version is not None:
        db.conn.cursor().execute(
            'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
            ('last_data_migration', data_migration_version),
        )
        db.conn.commit()


def add_tags_to_test_db(db: DBHandler, tags: list[dict[str, Any]]) -> None:
    with db.user_write() as cursor:
        for tag in tags:
            db.add_tag(
                cursor,
                name=tag['name'],
                description=tag.get('description', None),
                background_color=tag['background_color'],
                foreground_color=tag['foreground_color'],
            )


def add_manually_tracked_balances_to_test_db(
        db: DBHandler,
        balances: list[ManuallyTrackedBalance],
) -> None:
    with db.user_write() as cursor:
        db.add_manually_tracked_balances(cursor, balances)


def mock_dbhandler_update_owned_assets() -> _patch:
    """Just make sure update owned assets does nothing for older DB tests"""
    return patch(
        'rotkehlchen.db.dbhandler.DBHandler.update_owned_assets_in_globaldb',
        lambda x, y: None,
    )


def mock_dbhandler_sync_globaldb_assets() -> _patch:
    """Just make sure add globalds assetids does nothing for older DB tests"""
    return patch(
        'rotkehlchen.db.dbhandler.DBHandler.sync_globaldb_assets',
        lambda x, y: None,
    )


def mock_db_schema_sanity_check() -> _patch:
    return patch(
        'rotkehlchen.db.drivers.sqlite.DBConnection.schema_sanity_check',
        new=lambda x: None,
    )


def populate_test_db(
        db: DBHandler,
        *,
        db_settings: dict[str, Any] | None,
        ignored_assets: list[Asset] | None,
        data_migration_version: int | None,
        blockchain_accounts: BlockchainAccounts,
        add_accounts_to_db: bool,
        include_etherscan_key: bool,
        include_blockscout_key: bool,
        include_beaconchain_key: bool,
        include_cryptocompare_key: bool,
        include_opensea_key: bool,
        tags: list[dict[str, Any]],
        manually_tracked_balances: list[ManuallyTrackedBalance],
        new_db_unlock_actions: tuple[str, ...] | None = None,
) -> None:
    """Apply all fixture-provided user DB setup in one write transaction."""
    settings: dict[str, Any] = {
        # Do not submit usage analytics during tests
        'submit_usage_analytics': False,
        'main_currency': DEFAULT_TESTS_MAIN_CURRENCY,
        'historical_price_oracles': [
            HistoricalPriceOracle.COINGECKO,
            HistoricalPriceOracle.DEFILLAMA,
            HistoricalPriceOracle.UNISWAPV3,
            HistoricalPriceOracle.UNISWAPV2,
        ],
    }
    if db_settings is not None:
        settings.update(db_settings)

    credentials: list[ExternalServiceApiCredentials] = []
    if include_etherscan_key:
        credentials.append(ExternalServiceApiCredentials(
            service=ExternalService.ETHERSCAN,
            api_key=_etherscan_test_api_key(),
        ))
    if include_blockscout_key:
        credentials.append(ExternalServiceApiCredentials(
            service=ExternalService.BLOCKSCOUT,
            api_key=_blockscout_test_api_key(),
        ))
    if include_beaconchain_key:
        credentials.append(ExternalServiceApiCredentials(
            service=ExternalService.BEACONCHAIN,
            api_key=_beaconchain_test_api_key(),
        ))
    if include_cryptocompare_key:
        credentials.append(ExternalServiceApiCredentials(
            service=ExternalService.CRYPTOCOMPARE,
            api_key=_cryptocompare_test_api_key(),
        ))
    if include_opensea_key:
        credentials.append(ExternalServiceApiCredentials(
            service=ExternalService.OPENSEA,
            api_key=_opensea_test_api_key(),
        ))

    try:
        with db.user_write() as write_cursor:
            db.set_settings(write_cursor=write_cursor, settings=ModifiableDBSettings(**settings))
            if ignored_assets:
                for asset in ignored_assets:
                    db.add_to_ignored_assets(write_cursor=write_cursor, asset=asset)
            if data_migration_version is not None:
                write_cursor.execute(
                    'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
                    ('last_data_migration', data_migration_version),
                )
            if add_accounts_to_db:
                for name, value in asdict(blockchain_accounts).items():
                    if len(value) == 0:
                        continue
                    db.add_blockchain_accounts(
                        write_cursor=write_cursor,
                        account_data=[BlockchainAccountData(
                            chain=SupportedBlockchain(name.upper()),
                            address=x,
                        ) for x in value],
                    )
            if len(credentials) > 0:
                db.add_external_service_credentials(
                    write_cursor=write_cursor,
                    credentials=credentials,
                )
            for tag in tags:
                db.add_tag(
                    write_cursor,
                    name=tag['name'],
                    description=tag.get('description', None),
                    background_color=tag['background_color'],
                    foreground_color=tag['foreground_color'],
                )
            if len(manually_tracked_balances) > 0:
                db.add_manually_tracked_balances(write_cursor, manually_tracked_balances)
            if new_db_unlock_actions is not None and 'rpc_nodes' in new_db_unlock_actions:
                with GlobalDBHandler().conn.read_ctx() as globaldb_cursor:
                    populate_rpc_nodes_in_database(
                        db_write_cursor=write_cursor,
                        globaldb_cursor=globaldb_cursor,
                    )
    except InputError as e:
        raise AssertionError(
            f'Got error at test setup blockchain account addition: {e!s} '
            f'Probably using two different databases or too many fixtures initialized. '
            f'For example do not initialize both a rotki api server and another DB at same time',
        ) from e


DEFAULT_TEST_DB_PASSWORD: Final = '123'
SQLCIPHER_DEFAULT_KDF_ITER: Final = 256000  # SQLCipher 4's default PBKDF2 iteration count
TEST_KDF_ITER: Final = 1000


def get_sqlcipher_default_kdf_iter() -> int:
    """Return the library-wide PBKDF2 iteration count SQLCipher currently uses."""
    with closing(sqlcipher.connect(':memory:')) as conn:  # pylint: disable=no-member
        return int(conn.execute('PRAGMA cipher_default_kdf_iter').fetchone()[0])


def set_sqlcipher_default_kdf_iter(kdf_iter: int) -> int:
    """Set the PBKDF2 iteration count SQLCipher uses for every connection opened from now on
    (it is library-wide, across threads) and return the previous value.

    The iteration count only makes password guessing more expensive; it does not change
    how the database is encrypted or queried. It is however part of the key derivation,
    so a database must be opened with the value it was created with.
    """
    with closing(sqlcipher.connect(':memory:')) as conn:  # pylint: disable=no-member
        previous = int(conn.execute('PRAGMA cipher_default_kdf_iter').fetchone()[0])
        conn.execute(f'PRAGMA cipher_default_kdf_iter={kdf_iter}')
    return previous


def _use_prepared_db(user_data_dir: Path, filename: str) -> None:
    # Prepared databases were created with SQLCipher's real default, so opening them with
    # the reduced test value would fail. The autouse fixture resets it for the next test.
    set_sqlcipher_default_kdf_iter(SQLCIPHER_DEFAULT_KDF_ITER)
    dir_path = os.path.dirname(os.path.realpath(__file__))
    copyfile(
        os.path.join(os.path.dirname(dir_path), 'data', filename),
        user_data_dir / USERDB_NAME,
    )


def perform_new_db_unlock_actions(db: DBHandler, new_db_unlock_actions: tuple[str]) -> None:
    """Decide actions to perform at new DB unlock for a specific test depending on arguments"""
    if 'rpc_nodes' in new_db_unlock_actions:
        with (
            db.user_write() as write_cursor,
            GlobalDBHandler().conn.read_ctx() as globaldb_cursor,
        ):
            populate_rpc_nodes_in_database(
                db_write_cursor=write_cursor,
                globaldb_cursor=globaldb_cursor,
            )


def run_no_db_upgrades(self) -> bool:
    """Patched version of DBUpgradeManager to not run any upgrades but still
    return true for fresh DB and false otherwise

    Keep up to date with actual upgrade_manager.py:DBUpgradeError.run_upgrades
    """
    with self.db.conn.write_ctx() as cursor:
        try:
            self.db.get_setting(cursor, 'version')
        except sqlcipher.OperationalError:  # pylint: disable=no-member
            return True  # fresh database. Nothing to upgrade.

    return False


def clean_ignored_assets(database: DBHandler):
    """Some tests need to be simplified by removing all pre-ignored assets
    from the global DB sync or elsewhere so they start clean"""
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM multisettings WHERE name=?', ('ignored_asset',))
    database.invalidate_ignored_assets_cache()


def column_exists(cursor: DBCursor, table_name: str, column_name: str) -> bool:
    columns = [row[1] for row in cursor.execute(f'PRAGMA table_info({table_name})')]
    return column_name in columns


def index_exists(cursor: DBCursor, name: str, schema: str | None = None) -> bool:
    exists: bool = cursor.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name=?", (name,),
    ).fetchone()[0] == 1
    if exists and schema is not None:
        cursor.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,))
        return db_script_normalizer(cursor.fetchone()[0].lower()) == db_script_normalizer(schema.lower())  # noqa: E501
    return exists
