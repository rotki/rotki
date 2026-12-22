import os
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.export.csv import CSVWriteError, dict_to_csv_file
from rotkehlchen.utils.atomic_export import atomic_export, export_path

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize('existing', [True, False])
def test_csv_failure_does_not_publish_partial_rows(tmp_path: Path, existing: bool) -> None:
    path = tmp_path / 'events.csv'
    if existing:
        path.write_bytes(b'previous')

    with pytest.raises(CSVWriteError, match='Failed to write'):
        dict_to_csv_file(path, [{'amount': 1}, {'unexpected': 2}], ',')

    if existing:
        assert path.read_bytes() == b'previous'
    assert list(tmp_path.iterdir()) == ([path] if existing else [])


@pytest.mark.skipif(os.name == 'nt', reason='Creating symlinks may require elevated privileges')
def test_export_replaces_symlink_without_modifying_target(tmp_path: Path) -> None:
    target = tmp_path / 'target'
    target.write_bytes(b'original')
    path = tmp_path / 'events.csv'
    path.symlink_to(target)

    dict_to_csv_file(path, [{'amount': 1}], ',')

    assert target.read_bytes() == b'original'
    assert not path.is_symlink()
    assert path.read_bytes() == b'amount\r\n1\r\n'
    assert path.stat().st_mode & 0o077 == 0


def test_failed_replace_discards_staged_export(tmp_path: Path) -> None:
    path = tmp_path / 'assets.zip'
    path.write_bytes(b'previous')
    with (
        patch('os.replace', side_effect=PermissionError('replacement denied')),
        pytest.raises(PermissionError, match='replacement denied'),
        atomic_export(path) as stream,
    ):
        stream.write(b'replacement')

    assert path.read_bytes() == b'previous'
    assert list(tmp_path.iterdir()) == [path]


def test_read_only_export_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / 'events.csv'
    path.write_bytes(b'previous')
    path.chmod(0o400)
    try:
        with pytest.raises(PermissionError):
            dict_to_csv_file(path, [{'amount': 1}], ',')
        assert path.read_bytes() == b'previous'
        assert list(tmp_path.iterdir()) == [path]
    finally:
        path.chmod(0o600)


def test_failed_download_removes_temporary_directory() -> None:
    with (
        pytest.raises(CSVWriteError, match='Failed to write'),
        export_path(None, 'events.csv') as path,
    ):
        dict_to_csv_file(path, [{'amount': 1}, {'unexpected': 2}], ',')

    assert not path.parent.exists()
