from __future__ import annotations

import tempfile
from collections import defaultdict
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal
from zipfile import BadZipFile, ZipFile

from flask import Response, make_response
from marshmallow.exceptions import ValidationError
from web3.exceptions import BadFunctionCallOutput

from rotkehlchen.accounting.constants import (
    EVENT_CATEGORY_DETAILS,
    EVENT_CATEGORY_GROUP_DETAILS,
    EVENT_CATEGORY_MAPPINGS,
)
from rotkehlchen.accounting.entry_type_mappings import ENTRY_TYPE_MAPPINGS
from rotkehlchen.api.rest_helpers.downloads import (
    current_download_session,
    make_download_response,
    register_pending_download,
)
from rotkehlchen.api.result import ApiResult, FailResult, OkResult
from rotkehlchen.assets.asset import (
    Asset,
    AssetWithNameAndType,
    AssetWithOracles,
    CustomAsset,
    EvmToken,
    SolanaToken,
)
from rotkehlchen.assets.converters import asset_from_connector
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.types import ASSET_TYPES_EXCLUDED_FOR_USERS, AssetFlag, AssetType
from rotkehlchen.assets.utils import edit_token_and_clean_cache
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.ethereum.airdrops import fetch_airdrops_metadata
from rotkehlchen.chain.ethereum.defi.protocols import DEFI_PROTOCOLS
from rotkehlchen.chain.ethereum.ens_avatars import try_download_ens_avatar
from rotkehlchen.chain.ethereum.modules.convex.convex_cache import query_convex_data
from rotkehlchen.chain.ethereum.modules.makerdao.cache import (
    query_ilk_registry_and_maybe_update_cache,
)
from rotkehlchen.chain.ethereum.modules.yearn.utils import query_yearn_vaults
from rotkehlchen.chain.evm.constants import (
    LAST_SPAM_ERC1155_TXS_CACHE,
    LAST_SPAM_NFT_TXS_CACHE,
)
from rotkehlchen.chain.evm.decoding.balancer.balancer_cache import (
    query_balancer_data,
)
from rotkehlchen.chain.evm.decoding.curve.curve_cache import (
    query_curve_data,
)
from rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache import (
    query_gearbox_data,
)
from rotkehlchen.chain.evm.decoding.velodrome.velodrome_cache import (
    query_velodrome_like_data,
)
from rotkehlchen.chain.evm.manual_price_nfts import is_manual_price_nft
from rotkehlchen.chain.evm.nft_prices import (
    delete_nft_token_manual_price,
    find_nft_token_prices,
    nft_rows_of_token,
)
from rotkehlchen.chain.evm.types import ChainID, RemoteDataQueryStatus
from rotkehlchen.constants.location_details import LOCATION_DETAILS
from rotkehlchen.constants.misc import AVATARIMAGESDIR_NAME, IMAGESDIR_NAME
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.timing import ENS_AVATARS_REFRESH
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.custom_assets import DBCustomAssets
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.db.ens import DBEns
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.asset import UnknownAsset, UnsupportedAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    EthSyncError,
    InputError,
    NotERC20Conformant,
    RemoteError,
    TokenQueryFailed,
    cause_of,
    combined_cause,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.constants import ALL_SUPPORTED_EXCHANGES
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.assets_management import export_assets_from_file, import_assets_from_file
from rotkehlchen.globaldb.cache import (
    globaldb_delete_general_cache_values,
    globaldb_get_general_cache_values,
    globaldb_set_general_cache_values,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.globaldb.utils import set_token_spam_protocol
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import NOT_EXPOSED_SOURCES, HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.icons import check_if_image_is_cached, maybe_create_image_response
from rotkehlchen.inquirer import CurrentPriceOracle, Inquirer
from rotkehlchen.tasks.assets import (
    update_aave_v3_underlying_assets,
    update_nft_transfer_notes,
    update_spark_underlying_assets,
)
from rotkehlchen.types import (
    CHAINID_TO_SUPPORTED_BLOCKCHAIN,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    SPAM_PROTOCOL,
    CacheType,
    Price,
    ProtocolsWithCache,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

CURRENT_TO_HISTORICAL_PRICE_ORACLES: Final = {
    CurrentPriceOracle.COINGECKO: HistoricalPriceOracle.COINGECKO,
    CurrentPriceOracle.CRYPTOCOMPARE: HistoricalPriceOracle.CRYPTOCOMPARE,
    CurrentPriceOracle.DEFILLAMA: HistoricalPriceOracle.DEFILLAMA,
    CurrentPriceOracle.ONCHAIN: HistoricalPriceOracle.ONCHAIN,
    CurrentPriceOracle.ALCHEMY: HistoricalPriceOracle.ALCHEMY,
    CurrentPriceOracle.MORALIS: HistoricalPriceOracle.MORALIS,
    CurrentPriceOracle.BIRDEYE: HistoricalPriceOracle.BIRDEYE,
}

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from rotkehlchen.chain.ethereum.modules.nft.structures import NftLpHandling
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import (
        ConnectorAssetMappingsFilterQuery,
        CounterpartyAssetMappingsFilterQuery,
        CustomAssetsFilterQuery,
        NFTFilterQuery,
    )
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.types import (
        SUPPORTED_CHAIN_IDS,
        ChecksumEvmAddress,
        ConnectorAssetMappingDeleteEntry,
        ConnectorAssetMappingUpdateEntry,
        CounterpartyAssetMappingDeleteEntry,
        CounterpartyAssetMappingUpdateEntry,
        EvmTxRangeType,
        ModuleName,
    )

# The query range and spam check cache of the transfers of each NFT kind
NFT_TRANSFER_RANGES: Final[dict[TokenKind, tuple[EvmTxRangeType, str]]] = {
    TokenKind.ERC721: ('nfttxs', LAST_SPAM_NFT_TXS_CACHE),
    TokenKind.ERC1155: ('erc1155txs', LAST_SPAM_ERC1155_TXS_CACHE),
}


class AssetsService:
    def __init__(self, rotkehlchen: Rotkehlchen) -> None:
        self.rotkehlchen = rotkehlchen

    def _eth_module_query(
            self,
            module_name: ModuleName,
            method: str,
            query_specific_balances_before: list[str] | None,
            **kwargs: Any,
    ) -> ApiResult:
        """A function abstracting away calls to ethereum modules."""
        if query_specific_balances_before and 'defi' in query_specific_balances_before:
            try:
                self.rotkehlchen.chains_aggregator.query_balances(
                    blockchain=SupportedBlockchain.ETHEREUM,
                )
            except (RemoteError, EthSyncError) as e:
                return FailResult(
                    str(e),
                    HTTPStatus.BAD_GATEWAY,
                    cause_of(e, FailureCause.NETWORK),
                )

        module_obj = self.rotkehlchen.chains_aggregator.get_module(module_name)
        if module_obj is None:
            return FailResult(
                f'{module_name} module is not activated',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            )

        try:
            result = getattr(module_obj, method)(**kwargs)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        return OkResult(result)

    def get_assets_details(self, identifiers: list[str]) -> ApiResult:
        """Return GlobalDB details for the requested asset identifiers.

        This minimal endpoint is made only for the MCP server to retrieve asset details
        by exact identifier without needing to talk to Colibri.
        """
        entries = GlobalDBHandler.get_assets_details(identifiers)
        return OkResult({
            'entries': entries,
            'entries_found': len(entries),
        })

    def get_assets_mappings(self, identifiers: list[str]) -> ApiResult:
        try:
            asset_mappings, asset_collections = GlobalDBHandler.get_assets_mappings(identifiers)
            nft_mappings = self.rotkehlchen.data.db.get_nft_mappings(identifiers)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)

        data_dict = {
            'assets': asset_mappings | nft_mappings,
            'asset_collections': asset_collections,
        }
        return OkResult(data_dict)

    def query_owned_assets(self) -> ApiResult:
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            return OkResult(self.rotkehlchen.data.db.query_owned_assets(cursor))

    def get_asset_types(self) -> ApiResult:
        types = [str(x) for x in AssetType if x not in ASSET_TYPES_EXCLUDED_FOR_USERS]
        return OkResult(types)

    def _set_rebasing_flag(self, identifier: str, enabled: bool | None) -> None:
        if enabled is None or GlobalDBHandler.set_asset_flag(
            identifier=identifier,
            flag=AssetFlag.REBASING,
            enabled=enabled,
        ) is False:
            return

        with self.rotkehlchen.data.db.user_write() as write_cursor:
            DBHistoryEvents(self.rotkehlchen.data.db).mark_asset_events_modified(
                write_cursor=write_cursor,
                asset=identifier,
            )

    def add_user_asset(
            self,
            asset: AssetWithOracles,
            is_rebasing: bool | None,
    ) -> ApiResult:
        if isinstance(asset, EvmToken):
            try:
                asset.check_existence()
                identifiers = [asset.identifier]
            except UnknownAsset:
                identifiers = None
        else:
            identifiers = GlobalDBHandler.check_asset_exists(asset)

        if identifiers is not None:
            return FailResult(
                f'Failed to add {asset.asset_type!s} {asset.name} '
                    f'since it already exists. Existing ids: {",".join(identifiers)}',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            )
        try:
            GlobalDBHandler.add_asset(asset)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        with self.rotkehlchen.data.db.user_write() as cursor:
            self.rotkehlchen.data.db.add_asset_identifiers(cursor, [asset.identifier])
        self._set_rebasing_flag(identifier=asset.identifier, enabled=is_rebasing)

        return OkResult({'identifier': asset.identifier})

    def edit_user_asset(
            self,
            asset: AssetWithOracles,
            is_rebasing: bool | None,
    ) -> ApiResult:
        try:
            GlobalDBHandler.edit_user_asset(asset)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        AssetResolver.clean_memory_cache(asset.identifier)
        self.rotkehlchen.icon_manager.failed_asset_ids.remove(asset.identifier)
        self._set_rebasing_flag(identifier=asset.identifier, enabled=is_rebasing)

        return OkResult(True)

    def delete_asset(self, identifier: str) -> ApiResult:
        try:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                self.rotkehlchen.data.db.update_owned_assets_in_globaldb(cursor)
            with self.rotkehlchen.data.db.user_write() as write_cursor:
                self.rotkehlchen.data.db.delete_asset_identifier(write_cursor, identifier)

            GlobalDBHandler.delete_asset_by_identifier(identifier)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        AssetResolver.clean_memory_cache(identifier)
        self.rotkehlchen.icon_manager.failed_asset_ids.remove(identifier)
        return OkResult(True)

    def replace_asset(self, source_identifier: str, target_asset: Asset) -> ApiResult:
        try:
            self.rotkehlchen.data.db.replace_asset_identifier(source_identifier, target_asset)
        except (UnknownAsset, InputError) as e:
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                (
                    FailureCause.NOT_FOUND if isinstance(e, UnknownAsset)
                    else FailureCause.INVALID_INPUT
                ),
            )

        AssetResolver.clean_memory_cache(source_identifier)
        return OkResult(True)

    def get_custom_assets(self, filter_query: CustomAssetsFilterQuery) -> ApiResult:
        db_custom_assets = DBCustomAssets(db_handler=self.rotkehlchen.data.db)
        custom_assets_result, entries_found, entries_total = db_custom_assets.get_custom_assets_and_limit_info(  # noqa: E501
            filter_query=filter_query,
        )
        entries = [entry.to_dict(export_with_type=False) for entry in custom_assets_result]
        result = {
            'entries': entries,
            'entries_found': entries_found,
            'entries_total': entries_total,
        }
        return OkResult(result)

    def add_custom_asset(self, custom_asset: CustomAsset) -> ApiResult:
        db_custom_assets = DBCustomAssets(db_handler=self.rotkehlchen.data.db)
        try:
            identifier = db_custom_assets.add_custom_asset(custom_asset=custom_asset)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)
        return OkResult(identifier)

    def edit_custom_asset(self, custom_asset: CustomAsset) -> ApiResult:
        db_custom_assets = DBCustomAssets(db_handler=self.rotkehlchen.data.db)
        try:
            db_custom_assets.edit_custom_asset(custom_asset=custom_asset)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        AssetResolver.clean_memory_cache(custom_asset.identifier)
        return OkResult(True)

    def get_custom_asset_types(self) -> ApiResult:
        db_custom_assets = DBCustomAssets(db_handler=self.rotkehlchen.data.db)
        custom_asset_types = db_custom_assets.get_custom_asset_types()
        return OkResult(custom_asset_types)

    def export_user_assets(self, path: Path | None) -> ApiResult:
        download_session = current_download_session()
        try:
            if path is None:  # a temp file for a later download. Keep it apart from the
                # user's directory branch, so only the server's own path is registered.
                zip_path = export_assets_from_file(
                    dirpath=None,
                    db_handler=self.rotkehlchen.data.db,
                )
                register_pending_download(zip_path, session=download_session)
            else:
                zip_path = export_assets_from_file(
                    dirpath=path,
                    db_handler=self.rotkehlchen.data.db,
                )
        except PermissionError as e:
            return FailResult(
                f'Failed to create asset export file. {e!s}',
                HTTPStatus.INSUFFICIENT_STORAGE,
                FailureCause.LOCAL_DB,
            )

        return OkResult({'file_path': str(zip_path)})

    def download_user_assets(self, file_path: str) -> Response:
        return make_download_response(file_path=file_path, mimetype='application/zip')

    def import_user_assets(self, path: Path) -> ApiResult:
        try:
            if path.suffix == '.json':
                import_assets_from_file(
                    path=path,
                    msg_aggregator=self.rotkehlchen.msg_aggregator,
                    db_handler=self.rotkehlchen.data.db,
                )
            else:
                try:
                    zip_file = ZipFile(path)
                except BadZipFile as e:
                    raise ValidationError('Provided file could not be unzipped') from e

                if 'assets.json' not in zip_file.namelist():
                    raise ValidationError(
                        'assets.json could not be found in the provided zip file.',
                    )

                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tempdir:
                    zip_file.extract('assets.json', tempdir)
                    import_assets_from_file(
                        path=Path(tempdir) / 'assets.json',
                        msg_aggregator=self.rotkehlchen.msg_aggregator,
                        db_handler=self.rotkehlchen.data.db,
                    )
        except ValidationError as e:
            return FailResult(
                f'Provided file does not have the expected format. {e!s}',
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        return OkResult(True)

    def upload_asset_icon(self, asset: Asset, filepath: Path) -> ApiResult:
        try:
            self.rotkehlchen.icon_manager.add_icon(asset=asset, icon_path=filepath)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)

        return OkResult({'identifier': asset.identifier})

    def refresh_asset_icon(self, asset: AssetWithOracles) -> ApiResult:
        self.rotkehlchen.icon_manager.delete_icon(asset)
        try:
            is_success = self.rotkehlchen.icon_manager.query_coingecko_for_icon(
                asset=asset,
                coingecko_id=asset.to_coingecko(),
            )
        except UnsupportedAsset:
            is_success = False

        if is_success is False:
            return FailResult(
                f'Unable to refresh icon for {asset} at the moment',
                HTTPStatus.NOT_FOUND,
                FailureCause.NETWORK,
            )
        return OkResult(True)

    def get_ens_avatar(self, ens_name: str, match_header: str | None) -> Response:
        avatars_dir = self.rotkehlchen.data_dir / IMAGESDIR_NAME / AVATARIMAGESDIR_NAME
        avatar_path = avatars_dir / f'{ens_name}.png'
        if avatar_path.is_file():
            response = check_if_image_is_cached(image_path=avatar_path, match_header=match_header)
            if response is not None:
                return response

        dbens = DBEns(self.rotkehlchen.data.db)
        try:
            last_update = dbens.get_last_avatar_update(ens_name)
        except InputError:
            return make_response(
                (
                    b'',
                    HTTPStatus.CONFLICT,
                    {'mimetype': 'image/png', 'Content-Type': 'image/png'},
                ),
            )

        if ts_now() - last_update > ENS_AVATARS_REFRESH:
            try:
                try_download_ens_avatar(
                    eth_inquirer=self.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
                    avatars_dir=avatars_dir,
                    ens_name=ens_name,
                )
            except (InputError, RemoteError):
                return make_response(
                    (
                        b'',
                        HTTPStatus.CONFLICT,
                        {'mimetype': 'image/png', 'Content-Type': 'image/png'},
                    ),
                )

        return maybe_create_image_response(image_path=avatar_path)

    def get_nft_image(self, file_name: str, match_header: str | None) -> Response:
        """Returns an image that an NFT has on chain. Everybody can create an NFT, and an SVG can
        have scripts, so these can't run nor load anything also if the image is opened directly."""
        image_path = GlobalDBHandler.get_nft_images_dir() / file_name
        response = None
        if image_path.is_file():
            response = check_if_image_is_cached(image_path=image_path, match_header=match_header)
        if response is None:
            response = maybe_create_image_response(image_path=image_path)

        response.headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; sandbox"  # noqa: E501
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    def clear_icons_cache(self, icons: list[AssetWithNameAndType] | None) -> ApiResult:
        icons_dir = self.rotkehlchen.icon_manager.icons_dir
        if icons is None:
            for entry in icons_dir.iterdir():
                if entry.is_file():
                    entry.unlink()

            return OkResult(True)

        for icon in icons:
            self.rotkehlchen.icon_manager.delete_icon(icon)

        return OkResult(True)

    def clear_avatars_cache(self, avatars: list[str] | None) -> ApiResult:
        avatars_dir = self.rotkehlchen.data_dir / IMAGESDIR_NAME / AVATARIMAGESDIR_NAME
        if avatars is None:
            for entry in avatars_dir.iterdir():
                if entry.is_file():
                    entry.unlink()

            with self.rotkehlchen.data.db.user_write() as delete_cursor:
                delete_cursor.execute(
                    'UPDATE ens_mappings SET last_avatar_update=?',
                    (Timestamp(0),),
                )

            return OkResult(True)

        avatars_to_delete = [avatars_dir / f'{avatar_name}.png' for avatar_name in avatars]
        for avatar in avatars_to_delete:
            if avatar.is_file():
                avatar.unlink()

        with self.rotkehlchen.data.db.user_write() as delete_cursor:
            delete_cursor.executemany(
                'UPDATE ens_mappings SET last_avatar_update=? WHERE ens_name=?',
                [(Timestamp(0), avatar_name) for avatar_name in avatars],
            )

        return OkResult(True)

    def get_current_assets_price(
            self,
            assets: list[AssetWithNameAndType],
            target_asset: Asset,
            ignore_cache: bool,
    ) -> ApiResult:
        assets_price: dict[Asset, list[Price | (int | None)]] = {}
        excluded_ids = Inquirer.valuation_excluded_ids
        non_nft_assets = []
        for asset in assets:
            if asset.identifier in excluded_ids and asset != target_asset:
                assets_price[asset] = [ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN.value]
            elif asset.asset_type == AssetType.NFT:
                if isinstance(nft_query := self._eth_module_query(
                    module_name='nfts',
                    method='get_nfts_with_price',
                    query_specific_balances_before=None,
                    from_asset=asset,
                ), FailResult) or len(nft_query.result) == 0:
                    continue  # an NFT without a known price is left out, the rest still priced
                nft_price_data = nft_query.result[0]
                # `price` is in the main currency, so convert from the asset it was stored in
                price = Price(FVal(nft_price_data['price_in_asset']))
                if (price_asset := Asset(nft_price_data['price_asset'])) != target_asset:
                    if (rate := Inquirer.find_price(
                        from_asset=price_asset,
                        to_asset=target_asset,
                        ignore_cache=ignore_cache,
                    )) == ZERO_PRICE:
                        continue
                    price = Price(price * rate)
                oracle = (
                    CurrentPriceOracle.MANUALCURRENT
                    if nft_price_data['manually_input'] is True
                    else CurrentPriceOracle.BLOCKCHAIN
                )
                assets_price[asset] = [price, oracle.value]
            else:
                non_nft_assets.append(asset)

        if len(non_nft_assets) != 0:
            found_prices = Inquirer.find_prices_and_oracles(
                from_assets=non_nft_assets,
                to_asset=target_asset,
                ignore_cache=ignore_cache,
            )
            self._cache_current_prices(found_prices=found_prices, target_asset=target_asset)
            assets_price.update({
                asset: [price_and_oracle[0], price_and_oracle[1].value]
                for asset, price_and_oracle in found_prices.items()
            })
            # The same prices that the balance query uses for the NFTs that have none of their own
            for identifier, nft_price in find_nft_token_prices(
                db=self.rotkehlchen.data.db,
                token_ids=[
                    asset.identifier for asset in non_nft_assets
                    if asset not in found_prices or found_prices[asset][0] == ZERO_PRICE
                ],
                to_asset=target_asset,
                ignore_cache=ignore_cache,
            ).items():
                assets_price[Asset(identifier)] = [nft_price.price, (
                    CurrentPriceOracle.MANUALCURRENT if nft_price.is_manual
                    else CurrentPriceOracle.BLOCKCHAIN
                ).value]

        result = {
            'assets': assets_price,
            'target_asset': target_asset,
            'oracles': {str(oracle): oracle.value for oracle in CurrentPriceOracle},
        }
        return OkResult(result)

    @staticmethod
    def _cache_current_prices(
            found_prices: dict[Asset, tuple[Price, CurrentPriceOracle]],
            target_asset: Asset,
    ) -> None:
        """Persist API current price query results in the price history table.
        Fiat rates are already cached by Inquirer._query_fiat_pair() using xratescom.
        """
        timestamp = ts_now()
        GlobalDBHandler.add_historical_prices(entries=[
            HistoricalPrice(
                from_asset=from_asset,
                to_asset=target_asset,
                source=historical_oracle,
                timestamp=timestamp,
                price=Price(price),
            )
            for from_asset, (price, current_oracle) in found_prices.items()
            if (
                price != ZERO_PRICE and
                (historical_oracle := CURRENT_TO_HISTORICAL_PRICE_ORACLES.get(current_oracle)) is not None  # noqa: E501
            )
        ])

    def query_asset_mappings_by_type(
            self,
            dict_keys: tuple[str, str, str],
            mapping_type: Literal['connector', 'counterparty'],
            connector_or_counterparty_reader_callback: Callable,
            filter_query: ConnectorAssetMappingsFilterQuery | CounterpartyAssetMappingsFilterQuery,
            query_columns: Literal[
                'local_id, connector, exchange_symbol',
                'local_id, counterparty, symbol',
            ],
    ) -> ApiResult:
        mappings, mappings_found, mappings_total = GlobalDBHandler.query_asset_mappings_by_type(
            mapping_type=mapping_type,
            filter_query=filter_query,
            dict_keys=dict_keys,
            query_columns=query_columns,
            connector_or_counterparty_reader_callback=connector_or_counterparty_reader_callback,
        )

        result = {
            'entries': mappings,
            'entries_found': mappings_found,
            'entries_total': mappings_total,
        }
        return OkResult(result)

    def perform_asset_mapping_operation(
            self,
            mapping_fn: Callable,
            entries: Sequence[
                ConnectorAssetMappingUpdateEntry
                | ConnectorAssetMappingDeleteEntry
                | CounterpartyAssetMappingUpdateEntry
                | CounterpartyAssetMappingDeleteEntry
            ],
    ) -> ApiResult:
        try:
            mapping_fn(entries=entries)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        return OkResult(True)

    @staticmethod
    def resolve_connector_symbols(
            entries: list[tuple[LocationIdentifier, str]],
    ) -> ApiResult:
        """Return the (connector, symbol) entries that now resolve to an asset, with that asset.

        An entry whose symbol is still unknown or unsupported is left out.
        """
        resolved = []
        for connector, symbol in entries:
            try:
                asset = asset_from_connector(connector=connector, symbol=symbol)
            except (DeserializationError, UnknownAsset, UnsupportedAsset, WrongAssetType):
                continue

            resolved.append({
                'connector': connector,
                'connector_symbol': symbol,
                'asset': asset.identifier,
            })

        return OkResult(resolved)

    def get_historical_assets_price(
            self,
            assets_timestamp: list[tuple[Asset, Timestamp]],
            target_asset: Asset,
            only_cache_period: int | None = None,
            same_day: bool = False,
    ) -> ApiResult:
        if only_cache_period is not None:
            result: dict[str, Any] = {
                'assets': defaultdict(lambda: defaultdict(lambda: ZERO_PRICE)),
                'target_asset': target_asset.identifier,
            }
            if same_day:
                for (asset, ts), price in PriceHistorian.get_cached_daily_prices(
                    assets_timestamp=assets_timestamp,
                    target_asset=target_asset,
                    max_seconds_distance=only_cache_period,
                ).items():
                    result['assets'][asset.identifier][ts] = str(price)
            else:
                prices = PriceHistorian.get_cached_prices(
                    assets_timestamp=assets_timestamp,
                    target_asset=target_asset,
                    max_seconds_distance=only_cache_period,
                )
                for (asset, ts), price_result in zip(assets_timestamp, prices, strict=True):
                    if price_result is not None:
                        result['assets'][price_result.from_asset.identifier][price_result.timestamp] = str(price_result.price)  # noqa: E501
                    elif is_manual_price_nft(asset.identifier):
                        result['assets'][asset.identifier][ts] = str(ZERO_PRICE)

            return OkResult(result)

        assets_price = PriceHistorian.query_multiple_prices(
            assets_timestamp=assets_timestamp,
            target_asset=target_asset,
            msg_aggregator=self.rotkehlchen.msg_aggregator,
        )
        result = {
            'assets': {k: dict(v) for k, v in assets_price.items()},
            'target_asset': target_asset,
        }
        return OkResult(result)

    def create_oracle_cache(
            self,
            oracle: HistoricalPriceOracle,
            from_asset: AssetWithOracles,
            to_asset: AssetWithOracles,
            purge_old: bool,
    ) -> ApiResult:
        try:
            self.rotkehlchen.create_oracle_cache(oracle, from_asset, to_asset, purge_old)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except UnsupportedAsset as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.UNSUPPORTED)

        return OkResult(True)

    def delete_oracle_cache(
            self,
            oracle: HistoricalPriceOracle,
            from_asset: Asset,
            to_asset: Asset,
    ) -> ApiResult:
        GlobalDBHandler.delete_historical_prices(
            from_asset=from_asset,
            to_asset=to_asset,
            source=oracle,
        )
        return OkResult(True)

    def _get_oracle_cache(self, oracle: HistoricalPriceOracle) -> ApiResult:
        cache_data = GlobalDBHandler.get_historical_price_data(oracle)
        return OkResult(cache_data)

    def get_oracle_cache(self, oracle: HistoricalPriceOracle) -> ApiResult:
        return self._get_oracle_cache(oracle)

    def get_supported_oracles(self) -> ApiResult:
        data = {
            'history': [
                {'id': str(x), 'name': str(x).capitalize()}
                for x in HistoricalPriceOracle
                if x not in NOT_EXPOSED_SOURCES
            ],
            'current': [
                {'id': str(x), 'name': str(x).capitalize()} for x in CurrentPriceOracle
                if x != CurrentPriceOracle.DEFAULT
            ],
        }
        return OkResult(data)

    def get_token_info(
            self,
            address: ChecksumEvmAddress,
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> ApiResult:
        evm_manager: EvmManager = self.rotkehlchen.chains_aggregator.get_evm_manager(chain_id)
        evm_manager.node_inquirer.forget_token_query_failures(address)  # the nodes may be back
        try:
            info = evm_manager.node_inquirer.get_erc20_contract_info(address=address)
        except TokenQueryFailed as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except (BadFunctionCallOutput, NotERC20Conformant):
            return FailResult(
                f'{chain_id!s} address {address} seems to not be a deployed contract '
                    'or not a valid erc20 token',
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            )
        return OkResult(info)

    def get_assets_updates(self) -> ApiResult:
        try:
            local, remote, new_changes = self.rotkehlchen.assets_updater.check_for_updates()
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)

        return OkResult({'local': local, 'remote': remote, 'new_changes': new_changes})

    def perform_assets_updates(
            self,
            up_to_version: int | None,
            conflicts: dict[Asset, Literal['remote', 'local']] | None,
    ) -> ApiResult:
        try:
            result = self.rotkehlchen.assets_updater.perform_update(up_to_version, conflicts)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)

        if result is None:
            if self.rotkehlchen.user_is_logged_in:
                self.rotkehlchen.data.db.invalidate_outdated_historical_balances()
            return OkResult(True)

        return FailResult(
            'Found conflicts during assets upgrade',
            HTTPStatus.CONFLICT,
            FailureCause.CONFLICT,
            result=result,
        )

    def _invalidate_cost_basis_for_historical_price(self) -> None:
        """Apply the recorded manual price change to the logged in profile. The others
        apply it when they log in."""
        if self.rotkehlchen.user_is_logged_in is False:
            return

        DBHistoryEvents(self.rotkehlchen.data.db).apply_manual_price_changes()

    def add_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> ApiResult:
        historical_price = HistoricalPrice(
            from_asset=from_asset,
            to_asset=to_asset,
            source=source_type,
            timestamp=timestamp,
            price=price,
        )
        added = GlobalDBHandler.add_single_historical_price(historical_price)
        if added:
            self._invalidate_cost_basis_for_historical_price()
            return OkResult(True)
        return FailResult(
            f'Failed to store historical price for source {source_type!s}',
            HTTPStatus.CONFLICT,
            FailureCause.CONFLICT,
            result=False,
        )

    def edit_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> ApiResult:
        historical_price = HistoricalPrice(
            from_asset=from_asset,
            to_asset=to_asset,
            source=source_type,
            timestamp=timestamp,
            price=price,
        )
        edited = GlobalDBHandler.edit_manual_price(historical_price)
        if edited:
            self._invalidate_cost_basis_for_historical_price()
            return OkResult(True)
        return FailResult(
            f'Failed to edit historical price for source {source_type!s}',
            HTTPStatus.CONFLICT,
            FailureCause.CONFLICT,
            result=False,
        )

    def get_manual_prices(
            self,
            from_asset: Asset | None,
            to_asset: Asset | None,
    ) -> ApiResult:
        prices = GlobalDBHandler.get_manual_prices(from_asset, to_asset)
        return OkResult(prices)

    def delete_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> ApiResult:
        deleted = GlobalDBHandler.delete_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=timestamp,
            source_type=source_type,
        )
        if deleted:
            self._invalidate_cost_basis_for_historical_price()
            return OkResult(True)
        return FailResult(
            f'Failed to delete historical price for source {source_type!s}',
            HTTPStatus.CONFLICT,
            FailureCause.CONFLICT,
            result=False,
        )

    def _refresh_nfts(self, ignore_cache: bool) -> None:
        """Query OpenSea for the prices of the NFTs, and the chain for the NFTs that it reports"""
        chains_aggregator = self.rotkehlchen.chains_aggregator
        addresses = chains_aggregator.queried_addresses_for_module('nfts')
        if not isinstance(self._eth_module_query(
            module_name='nfts',
            method='query_balances',
            query_specific_balances_before=None,
            addresses=addresses,
            ignore_cache=ignore_cache,
        ), OkResult):
            return

        # which token an excluded NFT excludes depends on the owners that the module has
        self.rotkehlchen.data.load_valuation_excluded_assets()
        if ignore_cache:
            # the balances only have the new ones once their tokens are saved
            with chains_aggregator.balance_operation_locks[SupportedBlockchain.ETHEREUM]:
                chains_aggregator.ethereum.tokens.save_held_nft_module_tokens(addresses)

    def get_nfts(self, ignore_cache: bool) -> ApiResult:
        self._refresh_nfts(ignore_cache=ignore_cache)
        return self._eth_module_query(
            module_name='nfts',
            method='get_all_info',
            query_specific_balances_before=None,
            addresses=self.rotkehlchen.chains_aggregator.queried_addresses_for_module('nfts'),
        )

    def retry_nft_metadata(self, identifier: str) -> ApiResult:
        return self._eth_module_query(
            module_name='nfts',
            method='update_metadata',
            query_specific_balances_before=None,
            retry_identifier=identifier,
        )

    def get_nfts_balances(
            self,
            filter_query: NFTFilterQuery,
            ignore_cache: bool,
    ) -> ApiResult:
        if ignore_cache is True:
            self._refresh_nfts(ignore_cache=True)
            self._eth_module_query(
                module_name='nfts',
                method='update_metadata',
                query_specific_balances_before=None,
            )

        return self._eth_module_query(
            module_name='nfts',
            method='get_db_nft_balances',
            query_specific_balances_before=None,
            filter_query=filter_query,
        )

    def get_manual_latest_prices(
            self,
            from_asset: Asset | None,
            to_asset: Asset | None,
    ) -> ApiResult:
        prices = GlobalDBHandler.get_all_manual_latest_prices(
            from_asset=from_asset,
            to_asset=to_asset,
        )
        prices_information = [{
            'from_asset': x[0],
            'to_asset': x[1],
            'price': x[2],
        } for x in prices]
        if (nft_module := self.rotkehlchen.chains_aggregator.get_module('nfts')) is not None:
            nft_price_data = nft_module.get_nfts_with_price(
                from_asset=from_asset,
                to_asset=to_asset,
                only_with_manual_prices=True,
            )
            prices_information.extend([{
                'from_asset': nft_data['asset'],
                'to_asset': nft_data['price_asset'],
                'price': nft_data['price_in_asset'],
            } for nft_data in nft_price_data])

        return OkResult(prices_information)

    def get_nfts_with_price(self, lps_handling: NftLpHandling) -> ApiResult:
        return self._eth_module_query(
            module_name='nfts',
            method='get_nfts_with_price',
            query_specific_balances_before=None,
            lps_handling=lps_handling,
        )

    def add_manual_latest_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
    ) -> ApiResult:
        if from_asset.is_nft():
            return self._eth_module_query(
                module_name='nfts',
                method='add_nft_with_price',
                query_specific_balances_before=None,
                from_asset=from_asset,
                to_asset=to_asset,
                price=price,
            )
        try:
            assets_to_invalidate = GlobalDBHandler.add_manual_latest_price(
                from_asset=from_asset,
                to_asset=to_asset,
                price=price,
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)
        # it replaces the one that the user had set for the NFT of the token
        delete_nft_token_manual_price(self.rotkehlchen.data.db, from_asset.identifier)
        Inquirer.remove_cache_prices_for_asset(assets_to_invalidate)
        self._invalidate_cost_basis_for_historical_price()

        return OkResult(True)

    def delete_manual_latest_price(self, asset: Asset) -> ApiResult:
        if asset.is_nft():
            return self._eth_module_query(
                module_name='nfts',
                method='delete_price_for_nft',
                query_specific_balances_before=None,
                asset=asset,
            )

        # the price of an NFT's token can be the one that the user set for the NFT
        deleted_nft_price = delete_nft_token_manual_price(
            db=self.rotkehlchen.data.db,
            token_id=asset.identifier,
        )
        try:
            assets_to_invalidate = GlobalDBHandler.delete_manual_latest_price(asset=asset)
        except InputError as e:
            if deleted_nft_price:
                self._apply_saved_nft_floor_prices(asset)
                return OkResult(True)
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)
        Inquirer.remove_cache_prices_for_asset(assets_to_invalidate)
        self._apply_saved_nft_floor_prices(asset)

        return OkResult(True)

    def _apply_saved_nft_floor_prices(self, asset: Asset) -> None:
        """An NFT whose token lost its manual price can have the floor price of its collection"""
        if (
            nft_rows_of_token(asset.identifier) is not None and
            (nft_module := self.rotkehlchen.chains_aggregator.get_module('nfts')) is not None
        ):
            nft_module.apply_saved_floor_prices()

    @staticmethod
    def _requery_nft_transfers(write_cursor: DBCursor, token: EvmToken | SolanaToken) -> None:
        """Forget which NFT transfers of the token's kind were queried in the chain of an NFT that
        is no longer spam, since transfers of its contract may have been skipped. This is for both
        tracked accounts and the detection of active chains. No-op for other tokens and for chains
        that rotki has no accounts in.
        """
        if (
            isinstance(token, EvmToken) and
            (kind_ranges := NFT_TRANSFER_RANGES.get(token.token_kind)) is not None and
            (blockchain := CHAINID_TO_SUPPORTED_BLOCKCHAIN.get(token.chain_id)) is not None
        ):
            range_type, spam_cache = kind_ranges
            DBEvmTx.delete_query_ranges(
                write_cursor=write_cursor,
                chains=(blockchain,),  # type: ignore[arg-type]  # ranges of other chains don't exist
                range_types=(range_type,),
            )
            DBHandler.delete_dynamic_caches(
                write_cursor=write_cursor,
                key_parts=(f'{token.chain_id.to_name()}_{spam_cache}_',),
            )

    def _restore_nft_metadata(self, token: EvmToken | SolanaToken) -> None:
        """Resolve metadata skipped during spam decoding outside DB locks."""
        if (
            isinstance(token, EvmToken) and
            token.token_kind in NFT_TRANSFER_RANGES and
            token.name == token.identifier and
            token.chain_id in EVM_CHAIN_IDS_WITH_TRANSACTIONS
        ):
            edit_token_and_clean_cache(
                token=token,
                name=None,
                symbol=None,
                decimals=token.decimals,
                started=None,
                chain_inquirer=self.rotkehlchen.chains_aggregator.get_evm_manager(
                    token.chain_id,
                ).node_inquirer,
            )

            if token.name != token.identifier:
                update_nft_transfer_notes(self.rotkehlchen.data.db, token.identifier, token.name)

    def add_to_spam_assets_false_positive(self, token: EvmToken | SolanaToken) -> ApiResult:
        globaldb = GlobalDBHandler()
        with globaldb.conn.write_ctx() as write_cursor:
            globaldb_set_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
                values=(token.identifier,),
            )

            if token.protocol == SPAM_PROTOCOL:
                set_token_spam_protocol(write_cursor=write_cursor, token=token, is_spam=False)

        with self.rotkehlchen.data.db.user_write() as write_cursor:
            self.rotkehlchen.data.db.remove_from_ignored_assets(
                write_cursor=write_cursor,
                asset=token,
            )
            self._requery_nft_transfers(write_cursor=write_cursor, token=token)
        self._restore_nft_metadata(token)

        return OkResult(True)

    def remove_from_spam_assets_false_positives(
            self,
            token: EvmToken | SolanaToken,
    ) -> ApiResult:
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            globaldb_delete_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
                values=(token.identifier,),
            )

        return OkResult(True)

    def get_spam_assets_false_positives(self) -> ApiResult:
        with GlobalDBHandler().conn.read_ctx() as cursor:
            whitelisted_tokens = globaldb_get_general_cache_values(
                cursor=cursor,
                key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
            )

        return OkResult(whitelisted_tokens)

    def add_tokens_to_spam(self, tokens: list[EvmToken | SolanaToken]) -> ApiResult:
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            for token in tokens:
                if token.protocol != SPAM_PROTOCOL:
                    set_token_spam_protocol(write_cursor=write_cursor, token=token, is_spam=True)

                globaldb_delete_general_cache_values(
                    write_cursor=write_cursor,
                    key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
                    values=(token.identifier,),
                )
                AssetResolver.clean_memory_cache(token.identifier)

                blockchain = CHAINID_TO_SUPPORTED_BLOCKCHAIN.get(token.chain_id) if isinstance(token, EvmToken) else SupportedBlockchain.SOLANA  # noqa: E501
                if blockchain is None:
                    continue  # rotki has no accounts in this chain, so there are no balances

                with self.rotkehlchen.chains_aggregator.balances_lock:  # balance query tasks mutate the dict concurrently  # noqa: E501
                    for balances in self.rotkehlchen.chains_aggregator.balances.get(
                        chain=blockchain,
                    ).values():
                        in_assets = balances.assets.pop(token, None)  # type: ignore
                        in_liabilities = balances.liabilities.pop(token, None)  # type: ignore

                        if in_assets is not None or in_liabilities is not None:
                            self.rotkehlchen.chains_aggregator.flush_chain_balance_query_cache(
                                blockchain=blockchain,
                            )
                    self.rotkehlchen.chains_aggregator.totals = (
                        self.rotkehlchen.chains_aggregator.balances.recalculate_totals()
                    )

        _, already_ignored = self.rotkehlchen.data.add_ignored_assets(assets=tokens)
        if len(already_ignored) > 0:
            DataIssuesManager(self.rotkehlchen.data.db).delete_issues_for_assets(
                assets=[token.identifier for token in already_ignored],
            )
        return OkResult(True)

    def remove_token_from_spam(self, token: EvmToken | SolanaToken) -> ApiResult:
        if token.protocol == SPAM_PROTOCOL:
            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                set_token_spam_protocol(write_cursor=write_cursor, token=token, is_spam=False)

        self.rotkehlchen.data.remove_ignored_assets(assets=[token])
        with self.rotkehlchen.data.db.user_write() as write_cursor:
            self._requery_nft_transfers(write_cursor=write_cursor, token=token)
        self._restore_nft_metadata(token)
        AssetResolver().clean_memory_cache(token.identifier)
        return OkResult(True)

    def get_types_mappings(self) -> ApiResult:
        result = {
            'global_mappings': EVENT_CATEGORY_MAPPINGS,
            'entry_type_mappings': ENTRY_TYPE_MAPPINGS,
            'event_category_details': {
                category: {
                    'counterparty_mappings': entries,
                    'direction': category.direction.serialize(),
                    'group': category.group.serialize(),
                }
                for category, entries in EVENT_CATEGORY_DETAILS.items()
            },
            'event_category_groups': {
                group.serialize(): details.serialize()
                for group, details in EVENT_CATEGORY_GROUP_DETAILS.items()
            },
        }
        return OkResult(result)

    def get_counterparties_details(self) -> ApiResult:
        counterparties: dict[str, CounterpartyDetails] = {x: CounterpartyDetails(
            identifier=x,
            label=LOCATION_DETAILS[x]['label'],
            image=LOCATION_DETAILS[x].get('image'),
        ) for x in ALL_SUPPORTED_EXCHANGES}
        for counterparty in self.rotkehlchen.chains_aggregator.get_all_counterparties():
            counterparties.setdefault(counterparty.identifier, counterparty)

        return OkResult(list(counterparties.values()))

    def refresh_protocol_data(self, cache_protocol: ProtocolsWithCache) -> ApiResult:
        eth_node_inquirer = self.rotkehlchen.chains_aggregator.ethereum.node_inquirer
        optimism_inquirer = self.rotkehlchen.chains_aggregator.optimism.node_inquirer
        base_inquirer = self.rotkehlchen.chains_aggregator.base.node_inquirer
        arbitrum_inquirer = self.rotkehlchen.chains_aggregator.arbitrum_one.node_inquirer
        gnosis_inquirer = self.rotkehlchen.chains_aggregator.gnosis.node_inquirer
        polygon_inquirer = self.rotkehlchen.chains_aggregator.polygon_pos.node_inquirer
        sonic_inquirer = self.rotkehlchen.chains_aggregator.sonic.node_inquirer
        cache_rules: list[tuple[str, CacheType, Callable, ChainID | None, Any]] = []

        match cache_protocol:
            case ProtocolsWithCache.CURVE:
                cache_rules.extend([
                    (
                        'curve pools',
                        CacheType.CURVE_LP_TOKENS,
                        query_curve_data,
                        chain_id,
                        node_inquirer,
                    )
                    for chain_id, node_inquirer in (
                        (ChainID.ETHEREUM, eth_node_inquirer),
                        (ChainID.OPTIMISM, optimism_inquirer),
                        (ChainID.ARBITRUM_ONE, arbitrum_inquirer),
                        (ChainID.BASE, base_inquirer),
                        (ChainID.GNOSIS, gnosis_inquirer),
                        (ChainID.POLYGON_POS, polygon_inquirer),
                    )
                ])
            case ProtocolsWithCache.VELODROME:
                cache_rules.append((
                    'velodrome pools',
                    CacheType.VELODROME_POOL_ADDRESS,
                    query_velodrome_like_data,
                    None,
                    optimism_inquirer,
                ))
            case ProtocolsWithCache.AERODROME:
                cache_rules.append((
                    'aerodrome pools',
                    CacheType.AERODROME_POOL_ADDRESS,
                    query_velodrome_like_data,
                    None,
                    base_inquirer,
                ))
            case ProtocolsWithCache.CONVEX:
                cache_rules.append((
                    'convex pools',
                    CacheType.CONVEX_POOL_ADDRESS,
                    query_convex_data,
                    None,
                    eth_node_inquirer,
                ))
            case ProtocolsWithCache.GEARBOX:
                cache_rules.append((
                    'gearbox pools',
                    CacheType.GEARBOX_POOL_ADDRESS,
                    query_gearbox_data,
                    ChainID.ETHEREUM,
                    eth_node_inquirer,
                ))
            case ProtocolsWithCache.YEARN:
                failed_chains = []  # keep going so one chain's failure doesn't block the others
                failure_causes: set[FailureCause] = set()
                for node_inquirer in (
                    eth_node_inquirer,
                    optimism_inquirer,
                    arbitrum_inquirer,
                    base_inquirer,
                    gnosis_inquirer,
                    polygon_inquirer,
                ):
                    try:
                        query_yearn_vaults(
                            db=self.rotkehlchen.data.db,
                            node_inquirer=node_inquirer,
                        )
                    except RemoteError as e:
                        failed_chains.append(f'{node_inquirer.chain_name}: {e!s}')
                        failure_causes.add(e.cause)

                if len(failed_chains) != 0:
                    return FailResult(
                        f'Failed to refresh yearn vaults cache for {", ".join(failed_chains)}',
                        HTTPStatus.CONFLICT,
                        combined_cause(failure_causes),
                    )
            case ProtocolsWithCache.MAKER:
                try:
                    query_ilk_registry_and_maybe_update_cache(eth_node_inquirer)
                except RemoteError as e:
                    return FailResult(
                        f'Failed to refresh makerdao vault ilk cache due to: {e!s}',
                        HTTPStatus.CONFLICT,
                        e.cause,
                    )
            case ProtocolsWithCache.SPARK | ProtocolsWithCache.AAVE:
                fn = (
                    update_aave_v3_underlying_assets
                    if cache_protocol == ProtocolsWithCache.AAVE
                    else update_spark_underlying_assets
                )
                try:
                    fn(chains_aggregator=self.rotkehlchen.chains_aggregator)
                except RemoteError as e:
                    return FailResult(
                        f'Failed to refresh {cache_protocol.name.lower()} cache due to: {e!s}',
                        HTTPStatus.CONFLICT,
                        e.cause,
                    )
            case ProtocolsWithCache.BALANCER_V1:
                cache_rules.extend([
                    (
                        'balancer v1 pools',
                        CacheType.BALANCER_V1_POOLS,
                        query_balancer_data,
                        chain_id,
                        node_inquirer,
                    )
                    for chain_id, node_inquirer in (
                        (ChainID.GNOSIS, gnosis_inquirer),
                        (ChainID.ETHEREUM, eth_node_inquirer),
                        (ChainID.ARBITRUM_ONE, arbitrum_inquirer),
                    )
                ])
            case ProtocolsWithCache.BALANCER_V2:
                cache_rules.extend([
                    (
                        'balancer v2 pools',
                        CacheType.BALANCER_V2_POOLS,
                        query_balancer_data,
                        chain_id,
                        node_inquirer,
                    )
                    for chain_id, node_inquirer in (
                        (ChainID.BASE, base_inquirer),
                        (ChainID.GNOSIS, gnosis_inquirer),
                        (ChainID.ETHEREUM, eth_node_inquirer),
                        (ChainID.OPTIMISM, optimism_inquirer),
                        (ChainID.POLYGON_POS, polygon_inquirer),
                        (ChainID.ARBITRUM_ONE, arbitrum_inquirer),
                        (ChainID.SONIC, sonic_inquirer),
                      )
                    ])
            case ProtocolsWithCache.BALANCER_V3:
                cache_rules.extend([
                    (
                        'balancer v3 pools',
                        CacheType.BALANCER_V3_POOLS,
                        query_balancer_data,
                        chain_id,
                        node_inquirer,
                    )
                    for chain_id, node_inquirer in (
                        (ChainID.BASE, base_inquirer),
                        (ChainID.GNOSIS, gnosis_inquirer),
                        (ChainID.ETHEREUM, eth_node_inquirer),
                        (ChainID.OPTIMISM, optimism_inquirer),
                        (ChainID.ARBITRUM_ONE, arbitrum_inquirer),
                        (ChainID.SONIC, sonic_inquirer),
                        (ChainID.HYPERLIQUID, self.rotkehlchen.chains_aggregator.hyperliquid.node_inquirer),  # noqa: E501
                        (ChainID.MONAD, self.rotkehlchen.chains_aggregator.monad.node_inquirer),
                    )
                ])
            case ProtocolsWithCache.ETH_WITHDRAWALS:
                with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                    self.rotkehlchen.data.db.delete_dynamic_caches(
                        write_cursor=write_cursor,
                        key_parts=[
                            DBCacheDynamic.WITHDRAWALS_TS.value[0].split('_')[0],
                            DBCacheDynamic.WITHDRAWALS_IDX.value[0].split('_')[0],
                        ],
                    )
            case ProtocolsWithCache.ETH_BLOCKS:
                with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                    self.rotkehlchen.data.db.delete_dynamic_caches(
                        write_cursor=write_cursor,
                        key_parts=[DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS.value[0][:30]],
                    )
            case ProtocolsWithCache.ETH_VALIDATORS_DATA:
                with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                    write_cursor.execute('DELETE FROM eth_validators_data_cache')
            case ProtocolsWithCache.MERKL:
                with GlobalDBHandler().conn.write_ctx() as write_cursor:
                    write_cursor.execute(
                        'DELETE FROM unique_cache WHERE key LIKE ?',
                        (f'{CacheType.MERKL_REWARD_PROTOCOLS.serialize()}%',),
                    )
            case ProtocolsWithCache.BEEFY_FINANCE:
                with GlobalDBHandler().conn.write_ctx() as write_cursor:
                    write_cursor.execute(
                        'DELETE FROM general_cache WHERE key LIKE ?',
                        (f'{CacheType.BEEFY_VAULTS.serialize()}%',),
                    )
            case ProtocolsWithCache.CUSTOMIZED_EVENTS:
                with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                    write_cursor.execute(
                        'DELETE FROM key_value_cache WHERE name LIKE ?',
                        (f'{DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.value[0][:25]}%',),
                    )

        failed_to_update = []
        for (cache, cache_type, query_method, chain_id, inquirer) in cache_rules:
            if inquirer.ensure_cache_data_is_updated(
                cache_type=cache_type,
                query_method=query_method,
                chain_id=chain_id,
                cache_key_parts=None if chain_id is None else (str(chain_id.serialize_for_db()),),
                force_refresh=True,
            ) == RemoteDataQueryStatus.FAILED:
                failed_to_update.append(cache)

        if len(failed_to_update) != 0:
            return FailResult(
                f'Failed to refresh caches for: {", ".join(failed_to_update)}',
                HTTPStatus.CONFLICT,
                FailureCause.NETWORK,
            )

        return OkResult(True)

    def get_airdrops_metadata(self) -> ApiResult:
        result = []
        try:
            for identifier, airdrop in fetch_airdrops_metadata(self.rotkehlchen.data.db)[0].items():  # noqa: E501
                result.append({
                    'identifier': identifier,
                    'name': airdrop.name,
                    'icon': airdrop.icon,
                })
                if airdrop.icon_url is not None:
                    result[-1]['icon_url'] = airdrop.icon_url
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        return OkResult(result)

    def get_defi_metadata(self) -> ApiResult:
        result = []
        for identifier, protocol in DEFI_PROTOCOLS.items():
            result.append({
                'identifier': identifier,
                'name': protocol.name,
                'icon': protocol.icon,
            })
        return OkResult(result)
