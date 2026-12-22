import os
from contextlib import contextmanager
from io import TextIOWrapper
from pathlib import Path
from stat import S_ISLNK, S_ISREG
from tempfile import NamedTemporaryFile, mkdtemp
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import IO


@contextmanager
def export_path(directory: Path | None, filename: str) -> Generator[Path]:
    """Hand temporary exports to download cleanup only after a successful write."""
    if directory is not None:
        yield directory / filename
        return

    path = Path(mkdtemp()) / filename
    try:
        yield path
    finally:
        if not path.exists():
            path.parent.rmdir()


def _check_destination(path: Path) -> None:
    """A rename only needs directory permissions, even for a read-only destination."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return

    if S_ISLNK(mode):
        return

    if not S_ISREG(mode) or mode & 0o222 == 0 or not os.access(path, os.W_OK):
        raise PermissionError(f'Cannot overwrite export destination {path}')


@contextmanager
def atomic_export(path: Path) -> Generator[IO[bytes]]:
    """Publish a private file only after writing and closing it successfully.

    Stage beside the destination so replacement stays on one filesystem and
    replaces a final symlink itself without opening its target.
    """
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staged:
        with staged.file as stream:
            yield stream
        _check_destination(path)
        os.replace(staged.name, path)


@contextmanager
def atomic_text_export(path: Path, *, newline: str | None = None) -> Generator[TextIOWrapper]:
    """Flush the text encoder before publishing the export."""
    with (
        atomic_export(path) as stream,
        TextIOWrapper(stream, encoding='utf-8', newline=newline) as text,
    ):
        yield text
