import logging
from csv import DictWriter
from typing import TYPE_CHECKING

from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.atomic_export import atomic_text_export

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

FILENAME_SKIPPED_EXTERNAL_EVENTS_CSV = 'skipped_external_events.csv'


class CSVWriteError(Exception):
    pass


def dict_to_csv_file(
        path: Path,
        dictionary_list: list,
        csv_delimiter: str,
        headers: Collection | None = None,
) -> None:
    """Takes a filepath and a list of dictionaries representing the rows and writes them
    into the file as a CSV

    May raise:
    - CSVWriteError if DictWriter.writerow() tried to write a dict contains
    fields not in fieldnames
    """
    if len(dictionary_list) == 0:
        log.debug(f'Skipping writing empty CSV for {path}')
        return

    with atomic_text_export(path, newline='') as f:
        w = DictWriter(f, fieldnames=dictionary_list[0].keys() if headers is None else headers, delimiter=csv_delimiter)  # noqa: E501
        w.writeheader()
        try:
            for dic in dictionary_list:
                w.writerow(dic)
        except ValueError as e:
            raise CSVWriteError(f'Failed to write {path} CSV due to {e!s}') from e
