import base64
import os
import sys
import tempfile
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


@pytest.mark.parametrize(('target', 'mode'), [
    ('python', 'success'),
    ('python', 'failure'),
    ('python', 'external'),
    ('python', 'unsigned'),
    ('python', 'import_failure'),
    ('python', 'restore_failure'),
    ('backend', 'success'),
    ('full', 'frontend_failure'),
])
def test_macos_signing_cleanup(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        target: str,
        mode: str,
) -> None:
    """Each invocation owns its signing files and must leave the next one its original default."""
    with patch.dict(sys.modules, setuptools_scm=Mock(get_version=Mock(return_value='1.0'))):
        packaging = import_module('package')

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['package.py', '--build', target])
    (existing := tmp_path / 'certificate.p12').write_bytes(b'external')
    original = str(tmp_path / 'login keychain')
    commands: list[list[str]] = []

    def call(command: str | list[str], **_kwargs: object) -> int:
        if isinstance(command, str):
            return 0

        commands.append(command)
        if command[1] == 'import':
            assert os.environ['CSC_LINK'] == command[2]
            assert Path(command[2]).read_bytes() == b'fixture'
            return int(mode == 'import_failure')

        return int(mode == 'restore_failure' and command[-1] == original)

    def fail_frontend() -> None:
        assert Path(os.environ['CSC_LINK']).read_bytes() == b'fixture'
        raise SystemExit(1)

    with patch.dict(os.environ, {'MACOSX_DEPLOYMENT_TARGET': '11'}, clear=True):
        if mode != 'unsigned':
            os.environ['CERTIFICATE_OSX_APPLICATION'] = base64.b64encode(b'fixture').decode()
            os.environ['CSC_KEY_PASSWORD'] = 'test'
        if mode == 'external':
            os.environ['CSC_LINK'] = str(existing)

        env = packaging.Environment()
        env.os = 'Darwin'
        with (
            patch.object(packaging, 'Environment', return_value=env),
            patch.object(env, 'check_environment'),
            patch.object(packaging.subprocess, 'check_output', return_value=f'  "{original}"\n'),
            patch.object(packaging.subprocess, 'call', side_effect=call),
            patch.object(packaging.BackendBuilder, 'pip_install'),
            patch.object(packaging.BackendBuilder, '_BackendBuilder__package') as build,
            patch.object(packaging.BackendBuilder, '_BackendBuilder__move_to_dist'),
            patch.object(packaging.BackendBuilder, 'build_rust'),
            patch.object(packaging.BackendBuilder, 'check_binaries'),
            patch.object(packaging.FrontendBuilder, 'build', side_effect=fail_frontend),
        ):
            if mode == 'failure':
                build.side_effect = SystemExit(1)
            if mode.endswith('failure'):
                with pytest.raises(SystemExit, match='1'):
                    packaging.main()
            else:
                packaging.main()

        assert existing.read_bytes() == b'external'
        assert os.environ.get('CSC_LINK') == (str(existing) if mode == 'external' else None)
        if mode in ('external', 'unsigned'):
            assert commands == []
            return

        assert commands[0][:2] == ['security', 'create-keychain']
        keychain = Path(commands[0][-1])
        assert keychain.parent.parent == tmp_path
        assert commands[-2:] == [
            ['security', 'default-keychain', '-s', original],
            ['security', 'delete-keychain', str(keychain)],
        ]
        assert not keychain.parent.exists()
