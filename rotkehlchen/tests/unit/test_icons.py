import os
from contextlib import suppress
from pathlib import Path
from struct import pack
from threading import Barrier, BrokenBarrierError, Thread
from typing import Any, Final
from unittest.mock import Mock, patch
from zlib import crc32

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants.assets import A_DOGE
from rotkehlchen.errors.misc import InputError
from rotkehlchen.icons import IconManager
from rotkehlchen.utils.icon_validation import MAX_ICON_BYTES, MAX_ICON_DIMENSION, validate_icon

PNG: Final = (Path(__file__).parents[1] / 'data' / 'images' / 'MON_small.png').read_bytes()


@pytest.fixture(name='icon_manager')
def fixture_icon_manager(tmp_path: Path) -> IconManager:
    return IconManager(data_dir=tmp_path, coingecko=Mock(), task_supervisor=Mock())


def test_replace_custom_icon(icon_manager: IconManager, tmp_path: Path) -> None:
    original = icon_manager.custom_icons_dir / 'DOGE.png'
    original.write_bytes(PNG)
    icon_manager.add_icon(A_DOGE, original)
    assert original.read_bytes() == PNG

    for suffix in ('.png', '.svg'):
        source = tmp_path / f'new{suffix}'
        source.write_bytes(PNG if suffix == '.png' else b'<svg/>')
        icon_manager.add_icon(A_DOGE, source)
        destination = icon_manager.custom_icons_dir / f'DOGE{suffix}'
        assert list(icon_manager.custom_icons_dir.iterdir()) == [destination]
        assert destination.read_bytes() == source.read_bytes()


@pytest.mark.parametrize('suffix', ['.png', '.svg'])
def test_failed_icon_replacement_preserves_original(
        icon_manager: IconManager,
        tmp_path: Path,
        suffix: str,
) -> None:
    original = icon_manager.custom_icons_dir / 'DOGE.png'
    original.write_bytes(b'previous')
    source = tmp_path / f'new{suffix}'
    source.write_bytes(PNG if suffix == '.png' else b'<svg/>')

    with pytest.raises(FileNotFoundError):
        icon_manager.add_icon(A_DOGE, tmp_path / f'missing{suffix}')
    assert original.read_bytes() == b'previous'

    with (
        patch('os.replace', side_effect=PermissionError('replacement denied')),
        pytest.raises(PermissionError, match='replacement denied'),
    ):
        icon_manager.add_icon(A_DOGE, source)
    assert list(icon_manager.custom_icons_dir.iterdir()) == [original]
    assert original.read_bytes() == b'previous'


@pytest.mark.parametrize('filename', [
    'protocols/cometh.jpg',
    'protocols/convex.jpeg',
    'placeholder/net_value_graph_placeholder_small.webp',
])
def test_valid_raster_icons(filename: str) -> None:
    path = Path(__file__).parents[3] / 'frontend/app/public/assets/images' / filename
    validate_icon(path.read_bytes(), path.suffix)


@pytest.mark.parametrize(('data', 'suffix', 'message'), [
    (b'<svg/>', '.png', 'Invalid PNG'),
    pytest.param(PNG[:-20], '.png', 'Invalid PNG', id='truncated-png'),
    pytest.param(PNG, '.jpeg', 'Invalid JPEG', id='png-as-jpeg'),
    (b'\x89PNG\r\n\x1a\nicon', '.png', 'Invalid PNG'),
    (b'<?xml version="1.0"?><html/>', '.svg', 'Invalid SVG'),
    (b'<svg>', '.svg', 'Invalid SVG'),
    (b'<!DOCTYPE svg><svg/>', '.svg', 'Invalid SVG'),
    (b'<?xml-stylesheet href="x"?><svg/>', '.svg', 'Invalid SVG'),
    (b'\xff\xd8\xff\xe0\xff\xff\xff\xd9', '.jpg', 'Invalid JPEG'),
    (b'RIFF\x04\x00\x00\x00WEBP', '.webp', 'Invalid WebP'),
    (b'<svg><set/></svg>', '.svg', 'Active content'),
    (b'<svg><animateColor attributeName="fill" to="red"/></svg>', '.svg', 'Active content'),
    (b'<svg><discard begin="0s"/></svg>', '.svg', 'Active content'),
    (b'<svg><script/></svg>', '.svg', 'Active content'),
    (b'<svg onload="init()"/>', '.svg', 'Active content'),
    (b'<svg><use href="https://example.org/a"/></svg>', '.svg', 'Active content'),
])
def test_invalid_icon_content(data: bytes, suffix: str, message: str) -> None:
    with pytest.raises(InputError, match=message):
        validate_icon(data, suffix)


def test_icon_size_boundaries() -> None:
    data = b'<svg/>'.ljust(MAX_ICON_BYTES)
    validate_icon(data, '.svg')
    with pytest.raises(InputError, match='2 MiB'):
        validate_icon(data + b' ', '.svg')


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return pack('>I', len(payload)) + kind + payload + pack('>I', crc32(kind + payload))


def _jpeg(height: int, frame_components: int = 1, scan_components: int = 1) -> bytes:
    frame = pack('>HBHHB', 11, 8, height, 1, frame_components) + b'\x01\x11\x00'
    scan = pack('>HB', 8, scan_components) + b'\x01\x00\x00\x3f\x00'
    return b'\xff\xd8\xff\xc0' + frame + b'\xff\xda' + scan + b'\x00\xff\xd9'


def _webp_chunk(kind: bytes, payload: bytes) -> bytes:
    return kind + pack('<I', len(payload)) + payload + bytes(len(payload) % 2)


def _webp(chunks: bytes) -> bytes:
    return b'RIFF' + pack('<I', 4 + len(chunks)) + b'WEBP' + chunks


@pytest.mark.parametrize('suffix', ['.png', '.jpeg', '.webp'])
@pytest.mark.parametrize('size', [MAX_ICON_DIMENSION, MAX_ICON_DIMENSION + 1])
def test_declared_dimensions(suffix: str, size: int) -> None:
    if suffix == '.png':
        data = PNG[:8] + _png_chunk(b'IHDR', pack('>II', 1, size) + PNG[24:29]) + PNG[33:]
    elif suffix == '.jpeg':
        data = _jpeg(size)
    else:
        data = _webp(_webp_chunk(b'VP8L', b'/' + pack('<I', size - 1) + bytes(1)))

    if size == MAX_ICON_DIMENSION:
        validate_icon(data, suffix)
    else:
        with pytest.raises(InputError, match='dimensions'):
            validate_icon(data, suffix)


def test_webp_canvas_must_match_frame() -> None:
    canvas = _webp_chunk(b'VP8X', bytes(10))
    frame = _webp_chunk(b'VP8 ', bytes(3) + b'\x9d\x01\x2a' + pack('<HH', 10, 10) + bytes(1))
    with pytest.raises(InputError, match='Invalid WebP'):
        validate_icon(_webp(canvas + frame), '.webp')


def test_animated_icons_are_rejected() -> None:
    with pytest.raises(InputError, match='Animated icons'):
        validate_icon(PNG[:33] + _png_chunk(b'acTL', pack('>II', 2, 0)) + PNG[33:], '.png')
    with pytest.raises(InputError, match='Animated icons'):
        validate_icon(_webp(_webp_chunk(b'VP8X', b'\x02' + bytes(9))), '.webp')


def test_png_rejects_conflicting_headers() -> None:
    duplicate = _png_chunk(b'IHDR', pack('>II', 1, MAX_ICON_DIMENSION + 1) + PNG[24:29])
    with pytest.raises(InputError, match='Invalid PNG'):
        validate_icon(PNG[:33] + duplicate + PNG[33:], '.png')


@pytest.mark.parametrize(('frame_components', 'scan_components'), [(2, 1), (1, 0), (1, 2)])
def test_jpeg_rejects_inconsistent_component_counts(
        frame_components: int,
        scan_components: int,
) -> None:
    with pytest.raises(InputError, match='Invalid JPEG'):
        validate_icon(_jpeg(1, frame_components, scan_components), '.jpg')


@pytest.mark.parametrize('chunk', [
    _webp_chunk(b'VP8L', b'/' + pack('<I', 1 << 29) + bytes(1)),
    _webp_chunk(b'VP8 ', b'\x01\x00\x00\x9d\x01\x2a' + pack('<HH', 1, 1) + bytes(1)),
])
def test_webp_rejects_invalid_frame_headers(chunk: bytes) -> None:
    with pytest.raises(InputError, match='Invalid WebP'):
        validate_icon(_webp(chunk), '.webp')


def test_svg_allows_local_references_only() -> None:
    validate_icon(b'<svg><use href="#shape"/></svg>', '.svg')
    with pytest.raises(InputError, match='Active content'):
        validate_icon(b'<svg xml:base="https://example.org/"><use href="#shape"/></svg>', '.svg')


def test_concurrent_icon_changes(icon_manager: IconManager, tmp_path: Path) -> None:
    """Test that uploads in two formats at once leave one icon, since each removes the other
    formats, and that a deletion waits while an upload holds the lock"""
    barrier, real_replace = Barrier(2, timeout=1), os.replace

    def replace_together(*args: Any) -> None:
        # without the lock both uploads get here before either removes the other formats
        with suppress(BrokenBarrierError):
            barrier.wait()
        real_replace(*args)

    sources = []
    for suffix in ('.png', '.svg'):
        (source := tmp_path / f'new{suffix}').write_bytes(PNG if suffix == '.png' else b'<svg/>')
        sources.append(source)
    with patch('rotkehlchen.icons.os.replace', replace_together):
        threads = [Thread(target=icon_manager.add_icon, args=(A_DOGE, x)) for x in sources]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert len(icons := list(icon_manager.custom_icons_dir.iterdir())) == 1
    assert icons[0].read_bytes() == (PNG if icons[0].suffix == '.png' else b'<svg/>')

    doge = A_DOGE.resolve_to_asset_with_name_and_type()
    with icon_manager._custom_icon_lock:
        (deletion := Thread(target=icon_manager.delete_icon, args=(doge,))).start()
        deletion.join(timeout=0.2)
        assert list(icon_manager.custom_icons_dir.iterdir()) == icons
    deletion.join()
    assert list(icon_manager.custom_icons_dir.iterdir()) == []


def test_icons_of_identifiers_with_dots(icon_manager: IconManager, tmp_path: Path) -> None:
    """Test that the icons of an asset are not mixed up with the ones of an asset whose
    identifier is the same up to a dot"""
    other = icon_manager.custom_icons_dir / 'USDC.png'
    other.write_bytes(b'usdc')
    (source := tmp_path / 'no_extension').write_bytes(b'icon')
    with pytest.raises(InputError):
        icon_manager.add_icon(Asset('USDC.e'), source)
    with patch('rotkehlchen.icons.validate_icon'):  # the paths must not depend on it
        icon_manager.add_icon(Asset('USDC.e'), source)
    assert other.read_bytes() == b'usdc'

    (icon_manager.custom_icons_dir / 'DOGE.png').write_bytes(b'png')
    (icon_manager.custom_icons_dir / 'DOGE.svg').write_bytes(b'svg')
    # both are left if a removal failed after an upload
    icon_manager.delete_icon(A_DOGE.resolve_to_asset_with_name_and_type())
    left = sorted(x.name for x in icon_manager.custom_icons_dir.iterdir())
    assert left == ['USDC.e', 'USDC.png']
