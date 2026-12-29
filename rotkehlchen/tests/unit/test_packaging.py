import base64
import os
import sys
from importlib import import_module
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize('mode', ['success', 'failure', 'external'])
def test_python_build_restores_macos_signing_state(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
) -> None:
    """The frontend runs in a separate process and cannot restore the original keychain."""
    with patch.dict(sys.modules, setuptools_scm=Mock(get_version=Mock(return_value='1.0'))):
        packaging = import_module('package')

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'argv', ['package.py', '--build', 'python'])
    with patch.dict(os.environ, {
        'MACOSX_DEPLOYMENT_TARGET': '11',
        'CERTIFICATE_OSX_APPLICATION': base64.b64encode(b'fixture').decode(),
        'CSC_KEY_PASSWORD': 'test',
    }, clear=True):
        env = packaging.Environment()
        env.os = 'Darwin'
        mac = packaging.MacPackaging(packaging.Storage(), env)
        monkeypatch.setattr(mac, '_MacPackaging__p12', p12 := tmp_path / 'fixture.p12')
        if mode == 'external':
            os.environ['CSC_LINK'] = str(p12)
            p12.write_bytes(b'external')

        with (
            patch.object(packaging, 'Environment', return_value=env),
            patch.object(env, 'check_environment'),
            patch.object(packaging, 'MacPackaging', return_value=mac),
            patch.object(packaging.subprocess, 'check_output', return_value='"login.keychain"'),
            patch.object(packaging.subprocess, 'call', return_value=0) as call,
            patch.object(packaging.BackendBuilder, 'pip_install'),
            patch.object(packaging.BackendBuilder, '_BackendBuilder__package') as build,
            patch.object(packaging.BackendBuilder, '_BackendBuilder__move_to_dist'),
        ):
            if mode == 'failure':
                build.side_effect = SystemExit(1)
                with pytest.raises(SystemExit, match='1'):
                    packaging.main()
            else:
                packaging.main()

        if mode == 'external':
            assert os.environ['CSC_LINK'] == str(p12)
            assert p12.read_bytes() == b'external'
        else:
            assert call.call_args.args == ('security default-keychain -s "login.keychain"',)
            assert not p12.exists()
            assert 'CSC_LINK' not in os.environ
