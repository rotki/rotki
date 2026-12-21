from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest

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
