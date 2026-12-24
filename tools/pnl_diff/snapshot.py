"""Only these read-only connections ever touch the developer's original databases."""
import getpass
import hashlib
import json
import sys
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, Any, Final

import rsqlite
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.constants.misc import (
    DEFAULT_SQL_VM_INSTRUCTIONS_CB,
    GLOBALDB_NAME,
    USERDB_NAME,
)
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType
from rotkehlchen.db.misc import detect_sqlcipher_version
from rotkehlchen.db.utils import unlock_database
from rotkehlchen.types import CostBasisMethod

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

FORMAT_VERSION: Final = 1
REVIEW_DB_NAME: Final = 'review.db'
REPLAY_FILES: Final = ('history.json', 'prices.json')
BASELINE_FILES: Final = (USERDB_NAME, GLOBALDB_NAME, 'legacy.json', *REPLAY_FILES)


def write_json(path: Path, data: Any) -> None:
    with path.open('x', encoding='utf8') as output:
        json.dump(data, output, ensure_ascii=False, indent=2)
        output.write('\n')


def read_password(stdin: bool) -> str:
    if stdin:
        if not (line := sys.stdin.readline()):
            raise ValueError('Expected a database password on stdin.')
        return line.rstrip('\r\n')
    if not sys.stdin.isatty():
        raise ValueError('Use --password-stdin when running without a terminal.')
    return getpass.getpass('User database password: ')


def _read_only(path: Path, kind: DBConnectionType) -> DBConnection:
    return DBConnection(
        path=path,
        connection_type=kind,
        sql_vm_instructions_cb=DEFAULT_SQL_VM_INSTRUCTIONS_CB,
        read_only=True,
    )


def _version(connection: DBConnection) -> int:
    with connection.read_ctx() as cursor:
        return cursor.execute('PRAGMA data_version').fetchone()[0]


@contextmanager
def open_user(path: Path, password: str) -> Generator[DBConnection]:
    try:
        with closing(_read_only(path, DBConnectionType.USER)) as user:
            unlock_database(user, password, detect_sqlcipher_version(), apply_optimizations=False)
            _require_table(user, 'history_events')
            yield user
    except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
        raise ValueError('Cannot read user database. Check password, file and disk space.') from e


def _require_table(connection: DBConnection, table: str) -> None:
    with connection.read_ctx() as cursor:
        if cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
        ).fetchone() is None:
            raise ValueError(f'Invalid or empty database. Expected a {table} table.')


def snapshot(user_db: Path, global_db: Path, password: str, directory: Path) -> None:
    """VACUUM INTO includes committed WAL pages and preserves the user database key.

    Require an overlapping stable interval for the two snapshots. A second connection
    committing during capture advances data_version even if its WAL is checkpointed.
    """
    try:
        with (
            open_user(user_db, password) as user,
            closing(_read_only(global_db, DBConnectionType.GLOBAL)) as shared,
        ):
            versions = _version(user), _version(shared)
            _require_table(shared, 'price_history')
            user.vacuum_into(directory / USERDB_NAME)
            shared.vacuum_into(directory / GLOBALDB_NAME)
            if versions != (_version(user), _version(shared)):
                raise ValueError('Database changed during capture. Pause syncing and retry.')
    except rsqlite.DatabaseError as e:  # pylint: disable=no-member
        raise ValueError('Cannot snapshot global database. Check file and disk space.') from e


def fingerprints(directory: Path, names: tuple[str, ...] = BASELINE_FILES) -> dict[str, str]:
    result = {}
    if (directory / REVIEW_DB_NAME).is_file():
        names = (*names, REVIEW_DB_NAME)
    for name in names:
        with (directory / name).open('rb') as source:
            result[name] = hashlib.file_digest(source, 'sha256').hexdigest()
    return result


def read_manifest(directory: Path) -> dict[str, Any]:
    if (directory / 'failure.json').exists():
        raise ValueError('This capture had a worker failure. Capture a new run.')
    manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf8'))
    if not isinstance(manifest, dict) or manifest.get('version') != FORMAT_VERSION:
        raise ValueError('Unsupported PnL run format.')
    params = manifest.get('parameters')
    if (
        not isinstance(params, dict) or set(params) != {'start', 'end', 'method'} or
        not isinstance(params['start'], int) or not isinstance(params['end'], int) or
        not 0 <= params['start'] <= params['end'] <= 253402300799 or
        params['method'] not in (None, *(m.serialize() for m in CostBasisMethod)) or
        manifest.get('price_policy') != 'cache-only' or
        not isinstance(manifest.get('revision'), str) or
        not isinstance(manifest.get('tolerance'), str)
    ):
        raise ValueError('Invalid PnL run parameters.')
    if manifest.get('files') != fingerprints(directory):
        raise ValueError('The baseline or its snapshots changed. Capture a new run.')
    return manifest


def reviewed_revision(directory: Path, baseline: dict[str, Any]) -> str:
    """Only reuse a reviewed replay made from this capture, including its extra price requests."""
    if (directory / 'failure.json').exists():
        raise ValueError('This replay had a worker failure. Choose a completed replay.')
    manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf8'))
    if (
        not isinstance(manifest, dict) or manifest.get('version') != FORMAT_VERSION or
        manifest.get('baseline_files') != baseline['files'] or
        manifest.get('parameters') != baseline['parameters'] or
        manifest.get('replay_files') != fingerprints(directory, REPLAY_FILES) or
        not isinstance(manifest.get('replay_revision'), str)
    ):
        raise ValueError('Reviewed replay changed or belongs to a different capture.')
    return manifest['replay_revision']
