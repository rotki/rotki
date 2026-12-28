import logging
from typing import TYPE_CHECKING, Final

from eth_utils import to_canonical_address

from rotkehlchen.assets.types import AssetFlag
from rotkehlchen.chain.ethereum.modules.aave.gho.constants import GHO_IDENTIFIER
from rotkehlchen.chain.evm.decoding.aave.constants import BALANCE_TRANSFER, CPT_AAVE_V3, MINT
from rotkehlchen.chain.evm.decoding.aave.v3.constants import BURN
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.constants.resolver import identifier_to_evm_address, identifier_to_evm_chain
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import ChainID, ChecksumEvmAddress

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBCursor

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

AAVE_V3_LIKE_PROTOCOLS: Final = frozenset((CPT_AAVE_V3, CPT_SPARK))


def variable_debt_flag(chain_id: ChainID, underlying: ChecksumEvmAddress) -> AssetFlag:
    """Ethereum GHO can have borrower-specific discounts outside the reserve index."""
    if chain_id == ChainID.ETHEREUM and underlying == identifier_to_evm_address(GHO_IDENTIFIER):
        return AssetFlag.UNSUPPORTED_INTEREST

    return AssetFlag.ACCRUING_INTEREST_DEBT


def legacy_position_index(
        cursor: DBCursor,
        location: str,
        user_address: str,
        asset: str,
        protocol: str | None,
        latest_event_identifier: int | None,
) -> int | None:
    """Read the account index from a receipt for events decoded before index capture."""
    if protocol not in AAVE_V3_LIKE_PROTOCOLS or latest_event_identifier is None:
        return None

    token_address = identifier_to_evm_address(asset)
    token_chain = identifier_to_evm_chain(asset)
    bucket_chain = location_to_chain(location).to_chain_id()
    if token_address is None or token_chain != bucket_chain:
        return None

    try:
        user_topic = b'\x00' * 12 + to_canonical_address(user_address)
    except ValueError:
        log.debug('Cannot build Aave/Spark topic for non-EVM address %s', user_address)
        return None

    row = cursor.execute(
        'SELECT T0.topic, L.data '
        'FROM chain_events_info AS C '
        'INNER JOIN evm_transactions AS E '
        '    ON E.tx_hash = C.tx_ref AND E.chain_id = ? '
        'INNER JOIN evmtx_receipt_logs AS L '
        '    ON L.tx_id = E.identifier AND L.address = ? '
        'INNER JOIN evmtx_receipt_log_topics AS T0 '
        '    ON T0.log = L.identifier AND T0.topic_index = 0 AND T0.topic IN (?, ?, ?) '
        'INNER JOIN evmtx_receipt_log_topics AS TU '
        '    ON TU.log = L.identifier '
        '    AND ((T0.topic = ? AND TU.topic_index IN (1, 2)) OR '
        '         (T0.topic != ? AND TU.topic_index = CASE WHEN T0.topic = ? THEN 2 ELSE 1 END)) '
        '    AND TU.topic = ? '
        'WHERE C.identifier = ? '
        'ORDER BY L.log_index DESC '
        'LIMIT 1',
        (
            bucket_chain.serialize_for_db(),
            token_address,
            MINT,
            BURN,
            BALANCE_TRANSFER,
            BALANCE_TRANSFER,
            BALANCE_TRANSFER,
            MINT,
            user_topic,
            latest_event_identifier,
        ),
    ).fetchone()
    if row is None:
        return None

    topic, data = row
    if (
        not isinstance(data, (bytes, bytearray)) or
        len(data) != (64 if topic == BALANCE_TRANSFER else 96)
    ):
        log.warning(
            'Malformed Aave/Spark position log data for event %s on token %s (length=%s)',
            latest_event_identifier,
            token_address,
            len(data) if isinstance(data, (bytes, bytearray)) else type(data).__name__,
        )
        return None

    if (index := int.from_bytes(data[-32:])) <= 0:
        log.warning(
            'Non-positive Aave/Spark reserve index %s for event %s on token %s',
            index,
            latest_event_identifier,
            token_address,
        )
        return None

    return index
