#!/usr/bin/env python3
import argparse
import base64
import functools
import logging
import os
import platform
import shutil
import stat
import struct
import subprocess  # noqa: S404
import sys
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging import version
from setuptools_scm import get_version

if TYPE_CHECKING:
    from collections.abc import Callable

rotki_version = get_version()

pyinstaller_version = os.environ.get('PYINSTALLER_VERSION', '6.21.0')
BACKEND_PREFIX = 'rotki-core'
BACKEND_DEBUG_SYMBOLS_ENV = 'ROTKI_BACKEND_DEBUG_SYMBOLS'
SUPPORTED_ARCHS = [
    'AMD64',  # Windows
    'x86_64',
    'aarch64',
    'arm64',
]
SUPPORTED_OSES = [
    'Darwin',
    'Windows',
    'Linux',
]

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s: %(message)s',
)
logger = logging.getLogger('package')

MAC_CERTIFICATE = 'CERTIFICATE_OSX_APPLICATION'
CERTIFICATE_KEY = 'CSC_KEY_PASSWORD'
APPLE_ID = 'APPLEID'
APPLE_ID_PASS = 'APPLEIDPASS'
X64_APPL_RUST_TARGET = 'x86_64-apple-darwin'
ARM_APPL_RUST_TARGET = 'aarch64-apple-darwin'


MACHO_CPU_TYPES = {'x86_64': 0x01000007, 'arm64': 0x0100000C}
LC_VERSION_MIN_MACOSX = 0x24
LC_BUILD_VERSION = 0x32
MACHO_FAT_MAGICS = {b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf'}  # big endian
MACHO_THIN_MAGICS = {b'\xcf\xfa\xed\xfe', b'\xce\xfa\xed\xfe'}  # little endian


def macho_min_macos(data: bytes, cpu_type: int) -> tuple[int, int] | None:
    """
    The minimum macOS of the ``cpu_type`` slice of a Mach-O file. None when the
    file has no such slice, (0, 0) when the slice records no minimum.
    """
    if len(data) < 8:
        return None
    if data[:4] in MACHO_FAT_MAGICS:
        is_fat64 = data[3] == 0xBF
        arch_size = 32 if is_fat64 else 20
        count = struct.unpack_from('>I', data, 4)[0]
        if count > 16:  # a Java class file shares the fat magic
            return 0, 0
        arch_format = '>iiQQ' if is_fat64 else '>iiII'
        for index in range(count):
            fields = struct.unpack_from(arch_format, data, 8 + index * arch_size)
            if fields[0] == cpu_type:
                return macho_min_macos(data[fields[2]:fields[2] + fields[3]], cpu_type)
        return None
    if data[:4] not in MACHO_THIN_MAGICS:
        return None
    if struct.unpack_from('<i', data, 4)[0] != cpu_type:
        return None
    ncmds = struct.unpack_from('<I', data, 16)[0]
    offset = 32 if data[0] == 0xCF else 28
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from('<II', data, offset)
        if cmd in {LC_BUILD_VERSION, LC_VERSION_MIN_MACOSX}:
            # minos follows the platform field in LC_BUILD_VERSION
            field = offset + (12 if cmd == LC_BUILD_VERSION else 8)
            minos = struct.unpack_from('<I', data, field)[0]
            return minos >> 16, (minos >> 8) & 0xFF
        offset += cmdsize
    return 0, 0


def binaries_above_macos(
        directories: list[Path],
        target: tuple[int, int],
        arch: str,
) -> list[tuple[Path, tuple[int, int] | None]]:
    """
    Every Mach-O file under ``directories`` that needs a newer macOS than ``target``,
    or that has no ``arch`` slice (None) and so cannot load at all.
    """
    offenders = []
    for directory in directories:
        for path in directory.rglob('*'):
            if not path.is_file() or path.is_symlink():
                continue
            with path.open('rb') as file:
                if file.read(4) not in MACHO_FAT_MAGICS | MACHO_THIN_MAGICS:
                    continue
            try:
                minimum = macho_min_macos(path.read_bytes(), MACHO_CPU_TYPES[arch])
            except struct.error:  # truncated, so not a loadable binary either
                continue
            if minimum is None or minimum > target:
                offenders.append((path, minimum))
    return offenders


WINDOWS_PUBLISHER = 'Rotki Solutions GmbH'


def missing_windows_resources(path: Path) -> tuple[list[str], dict[str, str]]:
    """
    Which of the version info, icon and manifest the Windows executable at ``path``
    lacks, and its version strings. The version info only counts when it names
    rotki's publisher, so a default resource from a toolchain does not pass.
    """
    import pefile  # installed with PyInstaller, which needs it on Windows

    pe = pefile.PE(str(path), fast_load=True)
    try:
        pe.parse_data_directories(
            directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']],
        )
        resources = getattr(pe, 'DIRECTORY_ENTRY_RESOURCE', None)
        resource_types = set() if resources is None else {entry.id for entry in resources.entries}
        strings = {
            key.decode(): value.decode()
            for file_info in getattr(pe, 'FileInfo', [])
            for entry in file_info
            for table in getattr(entry, 'StringTable', [])
            for key, value in table.entries.items()
        }
    finally:
        pe.close()

    missing = [
        name for name, resource_type in (('icon', 'RT_GROUP_ICON'), ('manifest', 'RT_MANIFEST'))
        if pefile.RESOURCE_TYPE[resource_type] not in resource_types
    ]
    if strings.get('CompanyName') != WINDOWS_PUBLISHER:
        missing.append('version info')
    return missing, strings


def env_var_to_bool(value: str | None) -> bool:
    if value is None:
        return False
    return value.lower() in {'1', 'true', 'yes', 'on'}


_open_log_groups: list[str] = []


def write_workflow_command(command: str) -> None:
    """
    Writes a GitHub Actions workflow command on its own line.

    Written directly rather than through ``echo`` in a shell, which on Windows keeps the quotes
    around the group name. Logging goes to stderr, so both streams are flushed to keep the
    command in order with the step's output.
    """
    sys.stderr.flush()
    sys.stdout.write(f'{command}\n')
    sys.stdout.flush()


def log_group(name: str) -> Callable:
    """
    Wraps a build step in a collapsible log group on CI, or between banners locally.

    GitHub Actions cannot nest groups, so a step called from inside another step closes the
    outer group, runs in its own ``outer / inner`` group, and reopens the outer one when it
    ends. The group is closed even when the step raises, and the step's return value is passed
    through.
    """
    def start_group(title: str) -> None:
        if os.environ.get('CI'):
            write_workflow_command(f'::group::{title}')
        else:
            logger.info('\n\n-----%s-----\n\n', title)

    def end_group() -> None:
        if os.environ.get('CI'):
            write_workflow_command('::endgroup::')
        else:
            logger.info('\n\n-----------------\n\n')

    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if _open_log_groups:
                end_group()
            _open_log_groups.append(name)
            start_group(' / '.join(_open_log_groups))
            try:
                return fn(*args, **kwargs)
            finally:
                end_group()
                _open_log_groups.pop()
                if _open_log_groups:
                    start_group(' / '.join(_open_log_groups))

        return wrapper
    return decorate


def run_security(step: str, *arguments: str) -> None:
    """
    Runs one macOS ``security`` keychain step and stops the build when it fails.

    The arguments are passed without a shell, so the certificate password reaches
    ``security`` as is. Only the step name is logged, never the command, since the
    certificate import carries that password.
    """
    if subprocess.call(['security', *arguments]) != 0:  # noqa: S603
        logger.error('keychain setup failed at: %s', step)
        sys.exit(1)


class Environment:
    def __init__(self) -> None:
        self.arch = platform.machine()
        self.os = platform.system()
        self.target_arch = os.environ.get('MACOS_BUILD_ARCH', self.arch)

        self.rotki_version = rotki_version
        if os.environ.get('ROTKI_VERSION') is None:
            os.environ.setdefault('ROTKI_VERSION', self.rotki_version)

        self.__certificate_mac = os.environ.get(MAC_CERTIFICATE)
        self.__csc_password = os.environ.get(CERTIFICATE_KEY)
        self.__appleid = os.environ.get(APPLE_ID)
        self.__appleidpass = os.environ.get(APPLE_ID_PASS)

        os.environ.pop(MAC_CERTIFICATE, None)
        os.environ.pop(CERTIFICATE_KEY, None)
        os.environ.pop(APPLE_ID, None)
        os.environ.pop(APPLE_ID_PASS, None)
        os.environ.setdefault('CYPRESS_INSTALL_BINARY', '0')

    def macos_sign_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.__csc_password is not None:
            env.setdefault(CERTIFICATE_KEY, self.__csc_password)
        if self.__appleid is not None:
            env.setdefault(APPLE_ID, self.__appleid)
        if self.__appleidpass is not None:
            env.setdefault(APPLE_ID_PASS, self.__appleidpass)
        return env

    def macos_sign_vars(self) -> dict[str, str | None]:
        return {
            'certificate': self.__certificate_mac,
            'key': self.__csc_password,
            'appleid': self.__appleid,
            'appleidpass': self.__appleidpass,
        }

    @staticmethod
    def sanity_check() -> None:
        """
        Sanity check that exits if any os the secret environment variables is set when called.
        """
        mac_cert = os.environ.get(MAC_CERTIFICATE)
        key_pass = os.environ.get(CERTIFICATE_KEY)
        appleid = os.environ.get(APPLE_ID)
        appleidpass = os.environ.get(APPLE_ID_PASS)

        sign_vars = [mac_cert, key_pass, appleid, appleidpass]

        if any(sign_vars):
            logger.error('at least one of the secrets was set in the environment')
            sys.exit(1)

    @staticmethod
    def check_repo() -> None:
        output = subprocess.check_output(
            'git branch --show-current',
            encoding='utf8',
            shell=True,
        ).strip()

        if output != 'master':
            logger.info(f'Current branch is {output}, skipping check')
            return

        unmerged_commits = subprocess.check_output(
            'git rev-list --count --no-merges HEAD..bugfixes',
            encoding='utf8',
            shell=True,
        ).strip()

        if unmerged_commits != '0':
            logger.error(
                f'Found {unmerged_commits} in bugfixes that have not been merged for release',
            )
            sys.exit(1)
        logger.info('branch is up to date with bugfixes')

    def check_environment(self) -> None:
        if self.arch not in SUPPORTED_ARCHS:
            logger.error(
                f'{self.arch} is not supported, packaging only supports {SUPPORTED_ARCHS}',
            )
            sys.exit(1)

        if self.os not in SUPPORTED_OSES:
            logger.error(
                f'{platform.system()} is not supported, packaging only supports {SUPPORTED_OSES}',
            )
            sys.exit(1)

        if not self.is_ci() and not os.environ.get('VIRTUAL_ENV'):
            logger.error('The script should not run outside a virtual environment if not on CI')
            sys.exit(1)

        self.check_repo()

    def is_mac(self) -> bool:
        return self.os == 'Darwin'

    def is_linux(self) -> bool:
        return self.os == 'Linux'

    def is_windows(self) -> bool:
        return self.os == 'Windows'

    def is_x86_64(self) -> bool:
        return self.arch in {'x86_64', 'AMD64'}

    def uv_python_platform(self) -> str | None:
        """
        The uv target platform for installs on macOS.

        Without it uv picks wheels for the build host's macOS, which can be newer than
        MACOSX_DEPLOYMENT_TARGET (numpy's macosx_14_0 wheel crashes on macOS 12).
        With it, uv honours MACOSX_DEPLOYMENT_TARGET.
        """
        if not self.is_mac():
            return None
        return f"{'aarch64' if self.target_arch == 'arm64' else self.target_arch}-apple-darwin"

    def macos_deployment_target(self) -> tuple[int, int]:
        """
        MACOSX_DEPLOYMENT_TARGET as (major, minor). Exits when it is unset, since without
        it the dependencies may have been installed for the build host's macOS.
        """
        if (target := os.environ.get('MACOSX_DEPLOYMENT_TARGET')) is None:
            logger.error(
                'MACOSX_DEPLOYMENT_TARGET must be set for macOS packaging, and the '
                'dependencies synced with `uv sync --python-platform %s`',
                self.uv_python_platform(),
            )
            sys.exit(1)
        major, _, minor = target.partition('.')
        return int(major), int(minor or 0)

    def backend_suffix(self) -> str:
        """
        Provides the os specific backend binary suffix.

        In Linux and macOS the executables/binaries have no extension but in windows
        they have the .exe extension. Since the suffix is used to match filenames
        for windows the suffix also contains the extension to remove the need to
        check again for windows and attach the extension in the method consumers.

        :returns: The backends os specific filename suffix.
        """
        if self.is_mac():
            return f"macos-{'x64' if self.is_x86_64() else 'arm64'}"
        if self.is_linux():
            return 'linux'
        if self.is_windows():
            return 'windows.exe'
        raise ValueError(f'Invalid os {self.os}')

    @staticmethod
    def mac_electron_env_set() -> bool:
        return os.environ.get('MACOS_ELECTRON_ARCH') is not None

    def get_frontend_env(self) -> dict[str, str]:
        if os.environ.get('GH_TOKEN'):
            logger.info('GH_TOKEN WAS SET')
        else:
            logger.info('NO GH_TOKEN SET')
        env = os.environ.copy()
        if self.is_mac() and not self.mac_electron_env_set() and not self.is_ci():
            arch = 'x64' if self.is_x86_64() else 'arm64'

            env.setdefault('MACOS_ELECTRON_ARCH', arch)
        return env

    @staticmethod
    def is_ci() -> bool:
        return os.environ.get('CI') is not None


class Checksum:
    @staticmethod
    def generate(env: Environment, path: Path) -> Path:
        checksum_filename = f'{path.name}.sha512'
        cmd = None
        if env.is_mac():
            cmd = f'shasum -a 512 {path.name} > {checksum_filename}'
        elif env.is_linux():
            cmd = f'sha512sum {path.name} > {checksum_filename}'
        elif env.is_windows():
            cmd = f'powershell.exe -command "Get-FileHash {path.name} -Algorithm SHA512 | Select-Object Hash | foreach {{$_.Hash}} | Out-File -FilePath {checksum_filename}"'  # noqa: E501
        else:
            logger.error('unsupported system')
            sys.exit(1)

        ret_code = subprocess.call(cmd, cwd=path.parent, shell=True)
        if ret_code != 0:
            logger.error(f'could not generate sha512 sum for {path}')
            sys.exit(1)
        return path.parent / checksum_filename


class Storage:
    def __init__(self) -> None:
        self.working_directory = Path.cwd()
        self.dist_directory = self.working_directory / 'dist'
        self.build_directory = self.working_directory / 'build'
        self.wheel_directory = self.build_directory / 'wheels'
        self.temporary_directory = self.build_directory / 'temp'
        self.backend_directory = self.build_directory / 'backend'
        self.colibri_directory = self.build_directory / 'colibri'
        self.starling_directory = self.build_directory / 'starling'
        self.rust_target_directory = self.build_directory / 'rust-target'
        self.build_directory.mkdir(parents=True, exist_ok=True)

    def prepare_backend(self) -> None:
        if self.backend_directory.exists():
            shutil.rmtree(self.backend_directory)
        self.backend_directory.mkdir(parents=True, exist_ok=True)

    def prepare_temp(self) -> None:
        self.temporary_directory.mkdir(exist_ok=True, parents=True)

    def move_to_dist(self, file: Path) -> None:
        self.dist_directory.mkdir(exist_ok=True)
        logger.info(f'moving {file.name} to {self.dist_directory}')
        # A --build python or rust run does not clean, so an earlier run's file may be there.
        (self.dist_directory / file.name).unlink(missing_ok=True)
        shutil.move(src=file, dst=self.dist_directory)

    def check_backend(self) -> None:
        backend = self.backend_directory
        if not backend.exists() or not any(backend.iterdir()):
            logger.error(f'{backend} was missing or empty')
            sys.exit(1)

    def check_rust(self) -> None:
        for directory in (self.colibri_directory / 'bin', self.starling_directory / 'bin'):
            if not directory.exists() or not any(directory.iterdir()):
                logger.error('%s was missing or empty', directory)
                sys.exit(1)

    def copy_to_dist(self, src: Path, sub_dir: str | None = None) -> None:
        self.dist_directory.mkdir(exist_ok=True)

        dst = self.dist_directory
        if sub_dir is not None:
            dst /= sub_dir

        logger.info(f'copying {src.name} to {dst}')

        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy(src=src, dst=dst)

    def clean(self) -> None:
        shutil.rmtree(self.build_directory)


class WindowsPackaging:
    def __init__(self, storage: Storage) -> None:
        self.__storage = storage

    @log_group('miniupnpc windows')
    def setup_miniupnpc(self) -> None:
        """
        Downloads miniupnpc and extracts the dll in the virtual environment.
        """
        python_dir = Path(
            subprocess.check_output(
                'python -c "import os, sys; print(os.path.dirname(sys.executable))"',
                encoding='utf8',
                shell=True,
            ).strip(),
        )

        if python_dir.name != 'Scripts':
            python_dir /= 'Scripts'

        dll_filename = 'miniupnpc.dll'
        dll_path = python_dir / dll_filename
        if dll_path.exists():
            logger.info(f'miniupnpc.dll is already installed in {python_dir}')
            return

        build_dir = self.__storage.build_directory
        os.chdir(build_dir)

        dll_file = build_dir / dll_filename

        url = f'https://github.com/rotki/rotki-build/raw/main/miniupnpc/dll/2.2.6/{dll_filename}'
        urllib.request.urlretrieve(url, dll_file)

        logger.info(f'moving {dll_file} to {python_dir}')

        shutil.move(
            src=dll_file,
            dst=python_dir,
        )


class MacPackaging:
    def __init__(self, storage: Storage, environment: Environment) -> None:
        self.__storage = storage
        self.__environment = environment
        self.__default_keychain: str | None = None
        self.__keychain = 'rotki-build.keychain'
        self.__p12 = Path('/tmp/certificate.p12')  # noqa: S108

    @log_group('certificates')
    def import_signing_certificates(self) -> bool:
        """
        Imports the signing certificates from the environment variables
        and prepares the keychain for signing
        """
        sign_vars = self.__environment.macos_sign_vars()
        certificate = sign_vars.get('certificate')
        csc_password = sign_vars.get('key')

        if os.environ.get('CSC_LINK') is not None and csc_password is not None:
            logger.info('CSC_LINK already set skipping')
            return True

        if certificate is None or certificate == '':
            logger.info(f'{MAC_CERTIFICATE} is not set skipping signing')
            return False

        if csc_password is None:
            logger.error(f'Missing {CERTIFICATE_KEY}')
            sys.exit(1)

        logger.info('preparing to sign macOS binary')
        p12 = self.__p12
        keychain = self.__keychain
        os.environ.setdefault('CSC_LINK', str(p12))

        certificate_data = base64.b64decode(certificate)
        p12.write_bytes(certificate_data)
        self.__default_keychain = subprocess.check_output(
            'security default-keychain',
            shell=True,
            encoding='utf8',
        ).strip()

        # A --build python run imports the certificate and exits without removing the keychain,
        # so a later --build frontend on the same machine finds it there and create would fail.
        subprocess.call(  # noqa: S603
            ['security', 'delete-keychain', keychain],
            stderr=subprocess.DEVNULL,
        )
        run_security('create keychain', 'create-keychain', '-p', 'actions', keychain)
        # A new keychain auto-locks 300 s after it is unlocked, and unlocking it again does not
        # reset that. This runs before the cargo builds and PyInstaller signs rotki-core long
        # after, so on a slow runner its codesign waited forever on a password prompt.
        # Allow 6 hours.
        run_security('set keychain timeout', 'set-keychain-settings', '-lut', '21600', keychain)
        # Logs "timeout=21600s", so a build log shows the setting took
        subprocess.call(f'security show-keychain-info {keychain}', shell=True)
        # Make the keychain the default so identities are found
        run_security('make keychain default', 'default-keychain', '-s', keychain)
        run_security('unlock keychain', 'unlock-keychain', '-p', 'actions', keychain)
        run_security(
            'import certificate',
            'import', str(p12), '-k', keychain, '-P', csc_password, '-T', '/usr/bin/codesign',
        )
        run_security(
            'set key partition list',
            'set-key-partition-list',
            '-S', 'apple-tool:,apple:,codesign:,productbuild:',
            '-s', '-k', 'actions', keychain,
        )

        return True

    def cleanup_keychain(self) -> None:
        default_keychain = self.__default_keychain
        if default_keychain is not None:
            subprocess.call(f'security default-keychain -s {default_keychain}', shell=True)

        if self.__p12.exists():
            self.__p12.unlink(missing_ok=True)
        os.environ.pop('CSC_LINK', None)


class BackendBuilder:
    def __init__(
            self,
            storage: Storage,
            env: Environment,
            mac: MacPackaging | None,
            win: WindowsPackaging | None,
            debug_symbols: bool = False,
    ) -> None:
        self.__mac = mac
        self.__win = win
        self.__storage = storage
        self.__env = env
        self.__debug_symbols = debug_symbols

    def clean(self) -> None:
        storage = self.__storage
        os.chdir(storage.working_directory)
        if not self.__env.is_windows():
            clean_result = subprocess.call('make clean', shell=True)

            if clean_result != 0:
                logger.error('failed to make clean')
                sys.exit(1)
        else:
            if storage.temporary_directory.exists():
                shutil.rmtree(storage.temporary_directory)
            if storage.backend_directory.exists():
                shutil.rmtree(storage.backend_directory)

        if storage.dist_directory.exists():
            shutil.rmtree(storage.dist_directory)

    @log_group('pip install')
    def pip_install(self, what: str, use_pep_517: bool = True) -> None:
        """
        Calls uv pip install using subprocess.

        :param what: anything that goes after uv pip install
        """
        # Install into the environment running this script, the one `uv sync --locked` filled.
        # Without --python, uv pip follows UV_PYTHON, which the macOS CI points at the framework
        # Python, and resolves every dependency there afresh, ignoring uv.lock.
        base_command = f'uv pip install --python "{sys.executable}" '
        if use_pep_517 is False:
            base_command += '--no-use-pep517 '
        if (uv_platform := self.__env.uv_python_platform()) is not None:
            base_command += f'--python-platform {uv_platform} '

        ret_code = subprocess.call(
            f'{base_command} {what}',
            shell=True,
            cwd=self.__storage.working_directory,
        )
        if ret_code != 0:
            logger.error(f'could not run "uv pip install {what}"')
            sys.exit(1)

    def __sanity_check(self) -> None:
        os.chdir(self.__storage.working_directory)
        ret_code = subprocess.call(
            'python -c "import sys;from rotkehlchen.db.misc import detect_sqlcipher_version; version = detect_sqlcipher_version();sys.exit(0) if version == 4 else sys.exit(1)"',  # noqa: E501
            shell=True,
        )

        if ret_code != 0:
            logger.error('could not verify sqlcipher v4')
            sys.exit(1)

    def __move_to_dist(self) -> None:
        """
        Generates a zipped backend artifact from the onedir output,
        creates its checksum and moves both to the dist/ directory.
        """
        backend_directory = self.__storage.backend_directory
        backend_bundle_dir = backend_directory / BACKEND_PREFIX
        if not backend_bundle_dir.exists():
            logger.error(f'missing backend bundle directory: {backend_bundle_dir}')
            sys.exit(1)

        suffix = self.__env.backend_suffix().removesuffix('.exe')
        archive_basename = backend_directory / f'{BACKEND_PREFIX}-{self.__env.rotki_version}-{suffix}'  # noqa: E501
        archive_path = Path(shutil.make_archive(str(archive_basename), 'zip', backend_directory, BACKEND_PREFIX))  # noqa: E501
        checksum_file = Checksum.generate(self.__env, archive_path)
        self.__storage.move_to_dist(archive_path)
        self.__storage.move_to_dist(checksum_file)

    def _move_colibri_to_dist(self) -> None:
        """Move the colibri binary to dist"""
        colibri_dir = self.__storage.colibri_directory
        self.__storage.copy_to_dist(colibri_dir / 'bin', sub_dir='colibri')

    def _move_starling_to_dist(self) -> None:
        """Move the starling supervisor binary to dist"""
        starling_dir = self.__storage.starling_directory
        self.__storage.copy_to_dist(starling_dir / 'bin', sub_dir='starling')

    @log_group('backend_build')
    def build(self) -> None:
        """Builds the python backend and the rust binaries, then checks them together."""
        self.build_python()
        self.build_rust()
        self.check_binaries()

    @log_group('python build')
    def build_python(self) -> None:
        """
        Packages the backend with PyInstaller and zips it into dist/
        """
        # When packaging on macOS one of the dependencies will try to access
        # GITHUB_REF during pip install and will throw an error. For this reason
        # The variable is temporarily removed and then restored.
        github_ref = os.environ.get('GITHUB_REF')
        os.environ.pop('GITHUB_REF', None)

        self.__env.sanity_check()
        if self.__debug_symbols:
            logger.info('debug symbols are enabled for backend build')

        mac = self.__mac
        win = self.__win
        if mac is not None:
            # Fails now rather than at the floor check after the build, when it is unset
            self.__env.macos_deployment_target()
        if win is not None:
            win.setup_miniupnpc()

        os.chdir(self.__storage.working_directory)
        self.pip_install('.', use_pep_517=True)

        if github_ref is not None:
            os.environ.setdefault('GITHUB_REF', github_ref)

        if mac is not None:
            mac.import_signing_certificates()

        self.__install_pyinstaller()
        self.__sanity_check()
        self.__package()
        self.__move_to_dist()

    @log_group('rust build')
    def build_rust(self) -> None:
        """
        Builds the colibri and starling binaries and copies them to dist/
        """
        self.__env.sanity_check()
        self.__create_rust_binary()
        self.__create_starling_binary()
        self._move_colibri_to_dist()
        self._move_starling_to_dist()

    def check_binaries(self) -> None:
        """
        Runs the platform checks that need the backend, colibri and starling side by side
        """
        storage = self.__storage
        storage.check_backend()
        storage.check_rust()

        if self.__mac is not None:
            if not self.__env.is_ci() and os.environ.get('MACOSX_DEPLOYMENT_TARGET') is None:
                # A local --build frontend over an earlier backend build. CI always sets it.
                logger.warning(
                    'MACOSX_DEPLOYMENT_TARGET is not set, so the macOS floor check was skipped',
                )
            else:
                self.__check_macos_floor(self.__env.macos_deployment_target())

        if self.__win is not None:
            self.__check_windows_resources()

    @staticmethod
    def __rust_add_target(target: str) -> None:
        rustup_ret_code = subprocess.call(
            f'rustup target add {target}',
            shell=True,
        )

        if rustup_ret_code != 0:
            logger.error(f'could not install target: {target}')
            sys.exit(1)

    @staticmethod
    def __get_windows_cargo_env() -> dict[str, str]:
        """
        Returns an environment with Strawberry Perl prioritized in PATH.

        On Windows, Git for Windows includes its own Perl in mingw64/bin which
        can conflict with Strawberry Perl during Rust builds that require native
        compilation (e.g., OpenSSL bindings). This ensures Strawberry Perl is
        found first.
        """
        env = os.environ.copy()
        strawberry_paths = [
            r'C:\Strawberry\perl\bin',
            r'C:\Strawberry\perl\site\bin',
            r'C:\Strawberry\c\bin',
        ]
        existing_strawberry = [p for p in strawberry_paths if Path(p).exists()]
        if existing_strawberry:
            current_path = env.get('PATH', '')
            # Remove existing Strawberry paths and prepend them
            path_parts = [p for p in current_path.split(';') if p not in existing_strawberry]
            env['PATH'] = ';'.join(existing_strawberry + path_parts)
            logger.info('Reordered PATH to prioritize Strawberry Perl for cargo build')
        return env

    @log_group('cargo build')
    def __create_rust_binary(self) -> None:
        colibri_directory = self.__storage.colibri_directory

        build_env: dict[str, str] = os.environ.copy()
        if self.__win is not None:
            build_env = self.__get_windows_cargo_env()
        if self.__debug_symbols:
            # Keep release optimizations while emitting debug symbols for symbolization/testing.
            build_env['CARGO_PROFILE_RELEASE_DEBUG'] = '1'
            build_env['CARGO_PROFILE_RELEASE_STRIP'] = 'none'

        build_ret_code = subprocess.call(
            f'cargo build --target-dir {self.__storage.rust_target_directory} '
            '--manifest-path ./Cargo.toml --release --locked -p colibri',
            shell=True,
            env=build_env,
        )
        if build_ret_code != 0:
            logger.error('packaging failed')
            sys.exit(1)

        binary_name = 'colibri'
        if self.__win is not None:
            binary_name = f'{binary_name}.exe'

        backend_binary = self.__storage.rust_target_directory / 'release' / binary_name

        ret_code = subprocess.call(f'{backend_binary} --version', shell=True)

        if ret_code != 0:
            logger.error('colibri binary check failed')
            sys.exit(1)

        binary_directory = colibri_directory / 'bin'

        binary_directory.mkdir(exist_ok=True, parents=True)
        shutil.copy(backend_binary, binary_directory / binary_name)

    @log_group('starling cargo build')
    def __create_starling_binary(self) -> None:
        starling_directory = self.__storage.starling_directory

        build_env: dict[str, str] = os.environ.copy()
        if self.__win is not None:
            build_env = self.__get_windows_cargo_env()
        if self.__debug_symbols:
            # Keep release optimizations while emitting debug symbols for symbolization/testing.
            build_env['CARGO_PROFILE_RELEASE_DEBUG'] = '1'
            build_env['CARGO_PROFILE_RELEASE_STRIP'] = 'none'

        build_ret_code = subprocess.call(
            f'cargo build --target-dir {self.__storage.rust_target_directory} '
            '--manifest-path ./Cargo.toml --release --locked -p starling',
            shell=True,
            env=build_env,
        )
        if build_ret_code != 0:
            logger.error('starling packaging failed')
            sys.exit(1)

        binary_name = 'starling'
        if self.__win is not None:
            binary_name = f'{binary_name}.exe'

        starling_binary = self.__storage.rust_target_directory / 'release' / binary_name

        ret_code = subprocess.call(f'{starling_binary} --version', shell=True)

        if ret_code != 0:
            logger.error('starling binary check failed')
            sys.exit(1)

        binary_directory = starling_directory / 'bin'

        binary_directory.mkdir(exist_ok=True, parents=True)
        shutil.copy(starling_binary, binary_directory / binary_name)

    @log_group('package')
    def __package(self) -> None:
        """
        Packages the rotki backend using PyInstaller with Python optimizations.

        The backend is built in one-folder mode on all platforms.
        On macOS, bundled files are signed before creating the archive artifact.
        """
        self.__storage.prepare_backend()
        backend_directory = self.__storage.backend_directory
        package_env = os.environ.copy()
        if self.__debug_symbols:
            # Do not force optimized bytecode for debug-symbol test builds and
            # propagate the flag to the spec so it skips stripping vendor libs.
            package_env.setdefault('PYTHONOPTIMIZE', '0')
            package_env[BACKEND_DEBUG_SYMBOLS_ENV] = '1'
        else:
            package_env.setdefault('PYTHONOPTIMIZE', '2')
        package_ret_code = subprocess.call(
            f'pyinstaller --noconfirm --clean --distpath "{backend_directory}" rotkehlchen.spec',
            shell=True,
            env=package_env,
        )
        if package_ret_code != 0:
            logger.error('packaging failed')
            sys.exit(1)
        logger.info('Check binary')
        suffix = self.__env.backend_suffix()
        backend_binary = next(backend_directory.glob(f'**/{BACKEND_PREFIX}-*-{suffix}'))
        ret_code = subprocess.call(f'{backend_binary} version', shell=True)
        if ret_code != 0:
            logger.error('backend binary check failed')
            sys.exit(1)

    @log_group('macOS floor')
    def __check_macos_floor(self, target: tuple[int, int]) -> None:
        """
        Fails the build when a bundled binary needs a newer macOS than the deployment
        target, or has no slice for the target architecture
        """
        storage = self.__storage
        arch = self.__env.target_arch
        offenders = binaries_above_macos(
            directories=[
                storage.backend_directory,
                storage.colibri_directory / 'bin',
                storage.starling_directory / 'bin',
            ],
            target=target,
            arch=arch,
        )
        for path, minimum in offenders:
            if minimum is None:
                logger.error('%s has no %s slice', path, arch)
            else:
                logger.error('%s needs macOS %d.%d, above target %d.%d', path, *minimum, *target)
        if len(offenders) != 0:
            sys.exit(1)
        logger.info('every bundled binary runs on macOS %d.%d %s', *target, arch)

    @log_group('Windows resources')
    def __check_windows_resources(self) -> None:
        """
        Fails the build when one of the executables rotki builds lacks its version
        info, icon or manifest, and logs the version strings each one carries
        """
        storage = self.__storage
        core_pattern = f'**/{BACKEND_PREFIX}-*-{self.__env.backend_suffix()}'
        executables = [
            storage.colibri_directory / 'bin' / 'colibri.exe',
            storage.starling_directory / 'bin' / 'starling.exe',
            next(storage.backend_directory.glob(core_pattern)),
        ]
        failed = False
        for executable in executables:
            missing, strings = missing_windows_resources(executable)
            logger.info('%s: %s', executable.name, strings)
            if len(missing) != 0:
                logger.error('%s has no %s', executable, ', '.join(missing))
                failed = True
        if failed:
            sys.exit(1)

    @log_group('Pyinstaller')
    def __install_pyinstaller(self) -> None:
        """Installs PyInstaller from its wheel.

        The wheels carry prebuilt bootloaders for every platform packaging supports: linux and
        windows x86_64, linux aarch64 and a macOS universal2 one (macOS 10.13 and later) that
        serves both arm64 and x86_64. Debug-symbol builds therefore get a stripped bootloader.
        """
        if self.__debug_symbols:
            logger.info('using prebuilt pyinstaller bootloader; rust debug symbols are enabled')
        self.pip_install(f'pyinstaller=={pyinstaller_version}')


class FrontendBuilder:
    def __init__(
            self,
            storage: Storage,
            env: Environment,
            mac: MacPackaging | None,
            win: WindowsPackaging | None,
            prebuilt: bool = False,
    ):
        self.__storage = storage
        self.__frontend_directory = storage.working_directory / 'frontend'
        self.__env = env
        self.__mac = mac
        self.__win = win
        self.__prebuilt = prebuilt

    def __ensure_backend_executable(self) -> None:
        backend_directory = self.__storage.backend_directory
        suffix = self.__env.backend_suffix()
        backend_binary = next(backend_directory.glob(f'**/{BACKEND_PREFIX}-*-{suffix}'))
        st = os.stat(backend_binary)
        os.chmod(backend_binary, st.st_mode | stat.S_IEXEC)

    @staticmethod
    def check_pnpm_version() -> None:
        pnpm_version = version.parse(subprocess.check_output(
            'pnpm --version',
            encoding='utf-8',
            shell=True,
        ))
        required_version = version.parse('9.0.0')
        if pnpm_version < required_version:
            logger.error(f'The system pnpm version is < 9.0.0 ({pnpm_version})')
            sys.exit(1)

    @log_group('electron app build')
    def build(self) -> None:
        self.__env.sanity_check()
        self.check_pnpm_version()
        self.__storage.check_backend()
        os.chdir(self.__frontend_directory)
        frontend_env = self.__env.get_frontend_env()

        self.__restore_pnpm_dependencies(prebuilt=self.__prebuilt)
        self.__ensure_backend_executable()

        sign_env = {}
        if self.__mac is not None:
            self.__mac.import_signing_certificates()
            sign_env = self.__env.macos_sign_env()

        if self.__prebuilt:
            # CI builds the vite output once and hands it to every platform's packaging job,
            # since it does not depend on the platform.
            app_dist = self.__frontend_directory / 'app' / 'dist'
            if not app_dist.is_dir() or not any(app_dist.iterdir()):
                logger.error('--prebuilt-frontend was given but %s is missing or empty', app_dist)
                sys.exit(1)
            logger.info('using the prebuilt frontend in %s', app_dist)
        else:
            # build:app is the vite build alone. `pnpm run build` adds a vue-tsc typecheck,
            # which the PR checks already run and which took 1-3 minutes of every packaging job.
            logger.info('Calling build')
            ret_code = subprocess.call('pnpm run build:app', shell=True, env=frontend_env)
            if ret_code != 0:
                logger.error('build failed')
                sys.exit(1)

        package_ret_code = subprocess.call(
            'pnpm run electron:package',
            shell=True,
            env=frontend_env | sign_env,
        )
        if package_ret_code != 0:
            logger.error('package failed')
            sys.exit(1)

        app_path = self.__frontend_directory / 'app'
        frontend_build_dir = app_path / 'build'
        os.chdir(frontend_build_dir)
        for path in frontend_build_dir.iterdir():
            name = path.name
            if path.is_dir() or name in {'builder-debug.yml', 'builder-effective-config.yaml'}:
                continue

            suffixes = ['dmg', 'zip', 'exe', 'AppImage', 'tar.xz', 'deb']

            if any(name.endswith(suf) for suf in suffixes):
                checksum_file = Checksum.generate(self.__env, path)
                self.__storage.move_to_dist(checksum_file)
            self.__storage.move_to_dist(path)

        if self.__mac is not None:
            self.__mac.cleanup_keychain()

    @staticmethod
    @log_group('pnpm install')
    def __restore_pnpm_dependencies(prebuilt: bool) -> None:
        node_version = subprocess.check_output(
            'node --version',
            shell=True,
            encoding='utf8',
        ).strip()
        pnpm_version = subprocess.check_output(
            'pnpm --version',
            shell=True,
            encoding='utf8',
        ).strip()
        logger.info(
            f'Restoring dependencies using Node.js {node_version} and pnpm@{pnpm_version}',
        )
        command = 'pnpm install --frozen-lockfile'
        if prebuilt:
            # Packaging a prebuilt frontend needs only electron-builder and what the app and its
            # config import, so skip dev-proxy, and skip the install scripts: the app's postinstall
            # rebuilds native modules that electron-builder rebuilds again and copies a file the
            # prebuilt dist already has, and electron's downloads a binary electron-builder does
            # not use, since it fetches its own.
            command += ' --filter "rotki..." --ignore-scripts'
        ret_code = subprocess.call(command, shell=True)
        if ret_code != 0:
            logger.error('pnpm install failed')
            sys.exit(1)


def main() -> None:
    environment = Environment()
    environment.check_environment()

    storage = Storage()

    parser = argparse.ArgumentParser(description='Build rotki')
    parser.add_argument(
        '--build',
        choices=['backend', 'frontend', 'full', 'python', 'rust'],
        default='full',
        help=(
            'backend is python and rust together; python and rust build one half each and do '
            'not clean, so CI can run them as separate jobs. frontend packages the app from '
            'whatever build/ holds.'
        ),
    )
    parser.add_argument(
        '--prebuilt-frontend',
        action='store_true',
        default=False,
        help='Package frontend/app/dist as an earlier `pnpm run build:app` left it',
    )
    parser.add_argument(
        '--clean',
        action='store_true',
        default=False,
        help='Performs a clean build',
    )
    parser.add_argument(
        '--debug-symbols',
        action='store_true',
        default=False,
        help='Build backend with debug symbol settings (opt-in, test builds only)',
    )
    args = parser.parse_args()
    if args.prebuilt_frontend and args.build != 'frontend':
        # full cleans first, which removes the prebuilt frontend/app/dist
        parser.error('--prebuilt-frontend only works with --build frontend')
    debug_symbols = args.debug_symbols or env_var_to_bool(
        os.environ.get(BACKEND_DEBUG_SYMBOLS_ENV),
    )

    if args.clean:
        logger.info('Cleaning build directory')
        storage.clean()

    logger.info(f'starting build with {args.build}')

    mac, win = None, None
    if environment.is_mac():
        mac = MacPackaging(storage, environment)
    if environment.is_windows():
        win = WindowsPackaging(storage)

    builder = BackendBuilder(
        storage=storage,
        env=environment,
        mac=mac,
        win=win,
        debug_symbols=debug_symbols,
    )
    if args.build in {'backend', 'full'}:
        builder.clean()
        builder.build()
    elif args.build == 'python':
        builder.build_python()
    elif args.build == 'rust':
        builder.build_rust()

    if args.build == 'frontend':
        # The backend and rust binaries may come from separate builds, so check them together
        # here; backend and full builds already did.
        builder.check_binaries()

    if args.build in {'full', 'frontend'}:
        frontend_builder = FrontendBuilder(
            storage,
            environment,
            mac,
            win,
            prebuilt=args.prebuilt_frontend,
        )
        frontend_builder.build()


if __name__ == '__main__':
    main()
