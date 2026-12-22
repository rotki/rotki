import os
from contextlib import suppress
from threading import Barrier, BrokenBarrierError, Thread
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants.assets import A_DOGE
from rotkehlchen.icons import IconManager

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(name='icon_manager')
def fixture_icon_manager(tmp_path: Path) -> IconManager:
    return IconManager(data_dir=tmp_path, coingecko=Mock(), task_supervisor=Mock())


def test_replace_custom_icon(icon_manager: IconManager, tmp_path: Path) -> None:
    original = icon_manager.custom_icons_dir / 'DOGE.png'
    original.write_bytes(b'original')
    icon_manager.add_icon(A_DOGE, original)
    assert original.read_bytes() == b'original'

    for suffix in ('.png', '.svg'):
        source = tmp_path / f'new{suffix}'
        source.write_bytes(suffix.encode())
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
    original.write_bytes(b'original')
    source = tmp_path / f'new{suffix}'
    source.write_bytes(b'replacement')

    with pytest.raises(FileNotFoundError):
        icon_manager.add_icon(A_DOGE, tmp_path / f'missing{suffix}')
    assert original.read_bytes() == b'original'

    with (
        patch('os.replace', side_effect=PermissionError('replacement denied')),
        pytest.raises(PermissionError, match='replacement denied'),
    ):
        icon_manager.add_icon(A_DOGE, source)
    assert list(icon_manager.custom_icons_dir.iterdir()) == [original]
    assert original.read_bytes() == b'original'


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
        (source := tmp_path / f'new{suffix}').write_bytes(suffix.encode())
        sources.append(source)
    with patch('rotkehlchen.icons.os.replace', replace_together):
        threads = [Thread(target=icon_manager.add_icon, args=(A_DOGE, x)) for x in sources]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert len(icons := list(icon_manager.custom_icons_dir.iterdir())) == 1
    assert icons[0].read_bytes() == icons[0].suffix.encode()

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
    icon_manager.add_icon(Asset('USDC.e'), source)
    assert other.read_bytes() == b'usdc'

    (icon_manager.custom_icons_dir / 'DOGE.png').write_bytes(b'png')
    (icon_manager.custom_icons_dir / 'DOGE.svg').write_bytes(b'svg')
    # both are left if a removal failed after an upload
    icon_manager.delete_icon(A_DOGE.resolve_to_asset_with_name_and_type())
    left = sorted(x.name for x in icon_manager.custom_icons_dir.iterdir())
    assert left == ['USDC.e', 'USDC.png']
