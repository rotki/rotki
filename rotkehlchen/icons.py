import hashlib
import logging
import os
import urllib.parse
from http import HTTPStatus
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING, Final

import requests
from flask import Response, make_response

from rotkehlchen.constants.misc import (
    ALLASSETIMAGESDIR_NAME,
    ASSETIMAGESDIR_NAME,
    CUSTOMASSETIMAGESDIR_NAME,
    IMAGESDIR_NAME,
)
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnsupportedAsset
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.coingecko import DELISTED_ASSETS, Coingecko
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.data_structures import LRUSetCache
from rotkehlchen.utils.hashing import file_md5
from rotkehlchen.utils.icon_validation import (
    MAX_ICON_BYTES,
    validate_icon,
)

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.assets.asset import Asset, AssetWithNameAndType
    from rotkehlchen.tasks.supervisor import TaskSupervisor


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


ALLOWED_ICON_EXTENSIONS: Final = ('.png', '.svg', '.jpeg', '.jpg', '.webp')
# Suffix of the empty file colibri writes when no source has an icon for an asset
NOT_FOUND_ICON_MARKER_SUFFIX: Final = '.notfound'


def _build_http_header_for_images(image_path: Path) -> dict[str, str]:
    """Given a path to an image return the headers to be used when sending it in an http request"""
    http_type = image_path.suffix[1:]
    if http_type == 'svg':
        http_type = 'svg+xml'

    return {'mimetype': f'image/{http_type}', 'Content-Type': f'image/{http_type}'}


def check_if_image_is_cached(image_path: Path, match_header: str | None) -> Response | None:
    """Checks whether the file at `image_path` is an already cached image.

    Returns a response indicating the image has not been modified if that's the case,
    otherwise None.
    """
    md5_hash = file_md5(image_path)
    if md5_hash and match_header and match_header == md5_hash:
        # Response content unmodified
        return make_response(
            (
                b'',
                HTTPStatus.NOT_MODIFIED,
                _build_http_header_for_images(image_path),
            ),
        )

    return None


def create_image_response(image_path: Path) -> Response:
    """
    Returns a response with the image at image_path. It assumes that the file exists
    May raise:
    - OSError if the file doesn't exists
    """
    image_data = image_path.read_bytes()
    response = make_response(
        (
            image_data,
            HTTPStatus.OK,
            _build_http_header_for_images(image_path),
        ),
    )
    response.set_etag(hashlib.md5(image_data, usedforsecurity=False).hexdigest())
    return response


def maybe_create_image_response(image_path: Path | None) -> Response:
    """Checks whether the file at `image_path` exists.

    Returns a response with the image if it exists, otherwise a NOT FOUND response.
    """
    if image_path is None or image_path.is_file() is False:
        return make_response(
            (
                b'',
                HTTPStatus.NOT_FOUND, {'mimetype': 'image/png', 'Content-Type': 'image/png'},
            ),
        )

    return create_image_response(image_path)


class IconManager:
    """Manages the icons for all the assets of the application. Partly moved to colibri"""

    def __init__(
            self,
            data_dir: Path,
            coingecko: Coingecko,
            task_supervisor: TaskSupervisor,
    ) -> None:
        asset_images_dir = data_dir / IMAGESDIR_NAME / ASSETIMAGESDIR_NAME
        self.icons_dir = asset_images_dir / ALLASSETIMAGESDIR_NAME
        self.custom_icons_dir = asset_images_dir / CUSTOMASSETIMAGESDIR_NAME
        self._custom_icon_lock = Lock()
        self.coingecko = coingecko
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        self.custom_icons_dir.mkdir(parents=True, exist_ok=True)
        self.failed_asset_ids: LRUSetCache[str] = LRUSetCache(maxsize=256)
        self.task_supervisor = task_supervisor

    def iconfile_path(self, asset: AssetWithNameAndType) -> Path:
        return self.icons_dir / f'{urllib.parse.quote_plus(asset.identifier)}_small.png'

    def custom_iconfile_path(self, asset: Asset) -> Path | None:
        asset_id_quoted = urllib.parse.quote_plus(asset.identifier)
        for suffix in ALLOWED_ICON_EXTENSIONS:
            icon_path = self.custom_icons_dir / f'{asset_id_quoted}{suffix}'
            if icon_path.is_file():
                return icon_path

        return None

    def query_coingecko_for_icon(self, asset: AssetWithNameAndType, coingecko_id: str) -> bool:
        """Queries coingecko for icons of an asset

        If query was okay it returns True, else False
        """
        # Do not bother querying if asset is delisted. Nothing is returned.
        # we only keep delisted asset coingecko mappings since historical prices
        # can still be queried.
        if asset.identifier in DELISTED_ASSETS:
            self.failed_asset_ids.add(asset.identifier)
            return False

        try:
            data = self.coingecko.asset_data(coingecko_id)
        except (UnsupportedAsset, RemoteError) as e:
            log.warning(
                f'Problem querying coingecko for asset data of {asset.identifier}: {e!s}',
            )
            # If a query fails (99% of fails will be 404s) don't repeat them
            self.failed_asset_ids.add(asset.identifier)
            return False

        try:
            response = self.coingecko.session.get(data.image_url, timeout=CachedSettings().get_timeout_tuple())  # noqa: E501
        except requests.exceptions.RequestException:
            # Any problem getting the image skip it: https://github.com/rotki/rotki/issues/1370
            return False

        if response.status_code != HTTPStatus.OK:
            return False

        self.iconfile_path(asset).write_bytes(response.content)
        return True

    def add_icon(self, asset: Asset, icon_path: Path) -> None:
        """Publish the complete icon before removing older formats.

        Serialize replacement and cleanup so concurrent uploads of different formats
        cannot each remove the other upload.
        """
        quoted_identifier = urllib.parse.quote_plus(asset.identifier)
        destination = self.custom_icons_dir / f'{quoted_identifier}{icon_path.suffix}'
        with icon_path.open('rb') as source:
            data = source.read(MAX_ICON_BYTES + 1)
        validate_icon(data, icon_path.suffix)

        with NamedTemporaryFile(dir=self.custom_icons_dir, delete_on_close=False) as staged:
            staged.write(data)
            staged.close()
            with self._custom_icon_lock:
                os.replace(staged.name, destination)
                for extension in ALLOWED_ICON_EXTENSIONS:
                    if extension != icon_path.suffix:
                        stale = self.custom_icons_dir / f'{quoted_identifier}{extension}'
                        stale.unlink(missing_ok=True)

    def delete_icon(self, asset: AssetWithNameAndType) -> None:
        """
        Tries to find and delete the cache of an icon in both the custom icons
        and default icons directory.
        """
        asset_id_quoted = urllib.parse.quote_plus(asset.identifier)
        with self._custom_icon_lock:
            for extension in ALLOWED_ICON_EXTENSIONS:
                (self.custom_icons_dir / f'{asset_id_quoted}{extension}').unlink(missing_ok=True)

        # colibri may have saved it with any extension, or left a not found marker
        for suffix in (*ALLOWED_ICON_EXTENSIONS, NOT_FOUND_ICON_MARKER_SUFFIX):
            (self.icons_dir / f'{asset_id_quoted}_small{suffix}').unlink(missing_ok=True)
