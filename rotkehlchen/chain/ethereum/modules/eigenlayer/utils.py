import json
import logging
from typing import TYPE_CHECKING

from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import CPT_EIGENLAYER
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def is_valid_eigenpod_address_topic(topic: bytes) -> bool:
    """A pod deployment identifies both the pod and owner by padded, nonzero addresses."""
    return len(topic) == 32 and topic[:12] == bytes(12) and topic != bytes(32)


def get_eigenpods_to_owners_mapping(db: DBHandler) -> dict[ChecksumEvmAddress, ChecksumEvmAddress]:
    """Read stored events and get the deployed eigenpods to owners mappings"""
    with db.conn.read_ctx() as cursor:
        cursor.execute(
            'SELECT group_identifier, extra_data FROM history_events JOIN chain_events_info ON '
            'history_events.identifier=chain_events_info.identifier WHERE counterparty=? AND '
            'type=? AND subtype=? AND location=? AND extra_data IS NOT NULL',
            (
                CPT_EIGENLAYER,
                HistoryEventType.INFORMATIONAL.serialize(),
                HistoryEventSubType.CREATE.serialize(),
                LOCATION_ETHEREUM,
            ),
        )
        if len(events_extra_data := cursor.fetchall()) == 0:
            return {}

    eigenpod_owner_mapping = {}
    for row in events_extra_data:
        try:
            extra_data = json.loads(row[1])
        except json.JSONDecodeError:
            log.error(
                f'Error processing extra data for eigenpod information in {row[0]}. Skipping...',
            )
            continue

        if (owner := extra_data.get('eigenpod_owner')) is None or (eigenpod := extra_data.get('eigenpod_address')) is None:  # noqa: E501
            log.error(f'Expected to find extra data with owner and eigenpod in event with id {row[0]}. Skipping.')  # noqa: E501
            continue

        eigenpod_owner_mapping[eigenpod] = owner

    return eigenpod_owner_mapping
