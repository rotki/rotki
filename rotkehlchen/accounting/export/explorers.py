"""Shared blockchain transaction explorer URL lookup helpers for exports."""
import json
import logging
from typing import TYPE_CHECKING, Final

from rotkehlchen.locations.chains import EVM_EVMLIKE_LOCATIONS, location_to_chain
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    EVM_EVMLIKE_CHAINS_WITH_TRANSACTIONS,
    SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
    SupportedBlockchain,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rotkehlchen.locations.types import LocationIdentifier

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

ETHERSCAN_EXPLORER_TX_URL: Final = 'https://{base_url}/tx/'

DEFAULT_TRANSACTION_EXPLORERS: Final[dict[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str]] = {
    SupportedBlockchain.ETHEREUM: ETHERSCAN_EXPLORER_TX_URL.format(base_url='etherscan.io'),
    SupportedBlockchain.OPTIMISM: ETHERSCAN_EXPLORER_TX_URL.format(base_url='optimistic.etherscan.io'),  # noqa: E501
    SupportedBlockchain.POLYGON_POS: ETHERSCAN_EXPLORER_TX_URL.format(base_url='polygonscan.com'),
    SupportedBlockchain.ARBITRUM_ONE: ETHERSCAN_EXPLORER_TX_URL.format(base_url='arbiscan.io'),
    SupportedBlockchain.BASE: ETHERSCAN_EXPLORER_TX_URL.format(base_url='basescan.org'),
    SupportedBlockchain.GNOSIS: ETHERSCAN_EXPLORER_TX_URL.format(base_url='gnosisscan.io'),
    SupportedBlockchain.SCROLL: ETHERSCAN_EXPLORER_TX_URL.format(base_url='scrollscan.com'),
    SupportedBlockchain.BINANCE_SC: ETHERSCAN_EXPLORER_TX_URL.format(base_url='bscscan.com'),
    SupportedBlockchain.HYPERLIQUID: ETHERSCAN_EXPLORER_TX_URL.format(base_url='hyperevmscan.io'),
    SupportedBlockchain.MONAD: ETHERSCAN_EXPLORER_TX_URL.format(base_url='monadscan.com'),
    SupportedBlockchain.SONIC: ETHERSCAN_EXPLORER_TX_URL.format(base_url='sonicscan.org'),
    SupportedBlockchain.ROBINHOOD: 'https://robinhoodchain.blockscout.com/tx/',
    SupportedBlockchain.INK: 'https://explorer.inkonchain.com/tx/',
    SupportedBlockchain.ZKSYNC_LITE: 'https://zkscan.io/explorer/transactions/',
}


def get_transaction_explorers(
        frontend_settings_raw: str,
) -> dict[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str]:
    """Resolve per-chain transaction explorer base URLs from defaults and frontend settings."""
    explorers = dict(DEFAULT_TRANSACTION_EXPLORERS)
    if frontend_settings_raw == '':
        return explorers

    try:
        frontend_settings = json.loads(frontend_settings_raw)
    except json.decoder.JSONDecodeError as e:
        log.error(
            'Could not read frontend settings to obtain the blockchain explorers '
            'preferences: %s',
            e,
        )
        return explorers

    if not isinstance(frontend_settings, dict):
        return explorers

    configured_explorers = frontend_settings.get('explorers')
    if not isinstance(configured_explorers, dict):
        return explorers

    for chain in EVM_EVMLIKE_CHAINS_WITH_TRANSACTIONS:
        chain_key = chain.serialize()
        if (
            isinstance((chain_config := configured_explorers.get(chain_key)), dict) and
            isinstance((tx_url := chain_config.get('transaction')), str) and
            tx_url != ''
        ):
            explorers[chain] = tx_url

    return explorers


def get_explorer_tx_base_url(
        location: LocationIdentifier,
        explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str],
) -> str | None:
    """Return the transaction explorer base URL for an EVM/EVM-like location, or None."""
    if location not in EVM_EVMLIKE_LOCATIONS:
        return None

    return explorers.get(location_to_chain(location))  # type: ignore[call-overload]  # checked via EVM_EVMLIKE_LOCATIONS


def build_explorer_tx_url(
        location: LocationIdentifier,
        tx_hash: str | None,
        explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str],
) -> str:
    """Return the full transaction explorer URL for a location and tx hash, or empty string."""
    if not tx_hash or not (base_url := get_explorer_tx_base_url(location, explorers)):
        return ''

    return f'{base_url.rstrip("/")}/{tx_hash}'
