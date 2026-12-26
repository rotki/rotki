from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.tests.fixtures import accounting


@pytest.mark.parametrize(('in_ci', 'first_file', 'needs_download'), [
    (False, b'{"accounting_rules": []}', False),
    (True, b'{"accounting_rules": []}', False),
    (True, None, True),
    (True, b'{', True),
    (True, b'\xff', True),
    (True, b'{"accounting_rules": null}', True),
])
def test_accounting_rules_cache(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        in_ci: bool,
        first_file: bytes | None,
        needs_download: bool,
) -> None:
    """Reuse restored rules and repair only the missing or invalid version."""
    if in_ci:
        monkeypatch.setenv('CI', 'true')
        cache = tmp_path / '.cache' / '.rotkehlchen-test-dir'
    else:
        monkeypatch.delenv('CI', raising=False)
        cache = tmp_path / 'test-caching'

    (rules_dir := cache / 'accounting_rules').mkdir(parents=True)
    for version in range(2, accounting.LAST_ACCOUNTING_RULES_VERSION + 1):
        (rules_dir / f'v{version}.json').write_text('{"accounting_rules": []}', encoding='utf-8')
    rules_file = rules_dir / 'v1.json'
    if first_file is not None:
        rules_file.write_bytes(first_file)

    with (
        patch.object(Path, 'home', return_value=tmp_path),
        patch.object(accounting, 'default_data_directory', return_value=tmp_path / 'data'),
        patch.object(accounting.requests, 'get', return_value=Mock(
            text='{"accounting_rules": [{"name": "test"}]}',
        )) as download,
    ):
        accounting.pytest_configure(Mock(spec=pytest.Config))
        assert accounting._accounting_rules_dir() == rules_dir
        if needs_download:
            download.assert_called_once_with(
                'https://raw.githubusercontent.com/rotki/data/develop/updates/'
                'accounting_rules/v1.json',
                timeout=30,
            )
            assert accounting._read_rules_from_file(rules_file) == [{'name': 'test'}]
        else:
            download.assert_not_called()

        download.reset_mock()
        accounting.pytest_configure(Mock(spec=pytest.Config))
        download.assert_not_called()
