import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from rotkehlchen.accounting.export.explorers import (
    DEFAULT_TRANSACTION_EXPLORERS,
    build_explorer_tx_url,
    get_explorer_tx_base_url,
    get_transaction_explorers,
)
from rotkehlchen.accounting.mixins.event import AccountingEventType
from rotkehlchen.accounting.pnl import PNL
from rotkehlchen.accounting.structures.processed_event import (
    AccountingEventExportType,
    ProcessedAccountingEvent,
)
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.fval import FVal
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BITCOIN,
    LOCATION_ETHEREUM,
    LOCATION_ZKSYNC_LITE,
)
from rotkehlchen.types import Price, SupportedBlockchain, Timestamp
from rotkehlchen.utils.misc import timestamp_to_date

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE


def test_get_transaction_explorers_defaults() -> None:
    explorers = get_transaction_explorers('')
    assert explorers == DEFAULT_TRANSACTION_EXPLORERS

    # Mutating the returned mapping must not affect module defaults
    explorers[SupportedBlockchain.ETHEREUM] = 'https://custom.io/tx/'
    assert DEFAULT_TRANSACTION_EXPLORERS[SupportedBlockchain.ETHEREUM] == 'https://etherscan.io/tx/'

    assert get_transaction_explorers('{}') == DEFAULT_TRANSACTION_EXPLORERS
    assert get_transaction_explorers(json.dumps({'explorers': None})) == DEFAULT_TRANSACTION_EXPLORERS  # noqa: E501
    assert get_transaction_explorers(json.dumps({'explorers': ['not-a-dict']})) == DEFAULT_TRANSACTION_EXPLORERS  # noqa: E501


def test_get_transaction_explorers_invalid_json(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR):
        assert get_transaction_explorers('{not-json') == DEFAULT_TRANSACTION_EXPLORERS

    assert any(
        'Could not read frontend settings to obtain the blockchain explorers' in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize('raw_json', ['[]', '"string"', '123', 'null', 'true'])
def test_get_transaction_explorers_non_dict_json(raw_json: str) -> None:
    assert get_transaction_explorers(raw_json) == DEFAULT_TRANSACTION_EXPLORERS


def test_get_transaction_explorers_custom_overrides_and_unknown_keys() -> None:
    frontend_settings = json.dumps({
        'explorers': {
            SupportedBlockchain.ETHEREUM.serialize(): {'transaction': 'https://custom-eth.io/tx/'},
            SupportedBlockchain.ZKSYNC_LITE.serialize(): {'transaction': 'https://custom-zksync.io/tx'},
            SupportedBlockchain.ARBITRUM_ONE.serialize(): {'transaction': 'https://custom-arb.io/tx/'},
            'unknown_chain': {'transaction': 'https://unknown.io/tx/'},
            SupportedBlockchain.OPTIMISM.serialize(): 'not-a-dict',
            SupportedBlockchain.BASE.serialize(): None,
        },
    })

    explorers = get_transaction_explorers(frontend_settings)

    assert explorers[SupportedBlockchain.ETHEREUM] == 'https://custom-eth.io/tx/'
    assert explorers[SupportedBlockchain.ZKSYNC_LITE] == 'https://custom-zksync.io/tx'
    assert explorers[SupportedBlockchain.ARBITRUM_ONE] == 'https://custom-arb.io/tx/'
    assert explorers[SupportedBlockchain.OPTIMISM] == DEFAULT_TRANSACTION_EXPLORERS[SupportedBlockchain.OPTIMISM]  # noqa: E501
    assert explorers[SupportedBlockchain.BASE] == DEFAULT_TRANSACTION_EXPLORERS[SupportedBlockchain.BASE]  # noqa: E501
    assert len(explorers) == len(DEFAULT_TRANSACTION_EXPLORERS)


def test_get_transaction_explorers_empty_or_null_override_falls_back_to_default() -> None:
    frontend_settings = json.dumps({
        'explorers': {
            SupportedBlockchain.ETHEREUM.serialize(): {'transaction': ''},
            SupportedBlockchain.OPTIMISM.serialize(): {'transaction': None},
            SupportedBlockchain.BASE.serialize(): {'transaction': 123},
            SupportedBlockchain.ARBITRUM_ONE.serialize(): {},
        },
    })

    explorers = get_transaction_explorers(frontend_settings)

    assert explorers == DEFAULT_TRANSACTION_EXPLORERS


def test_get_explorer_tx_base_url() -> None:
    assert (
        get_explorer_tx_base_url(LOCATION_ETHEREUM, DEFAULT_TRANSACTION_EXPLORERS)
        == 'https://etherscan.io/tx/'
    )
    assert (
        get_explorer_tx_base_url(LOCATION_ZKSYNC_LITE, DEFAULT_TRANSACTION_EXPLORERS)
        == 'https://zkscan.io/explorer/transactions/'
    )
    assert get_explorer_tx_base_url(LOCATION_BITCOIN, DEFAULT_TRANSACTION_EXPLORERS) is None
    # Missing chain in the provided mapping returns None instead of raising KeyError
    assert get_explorer_tx_base_url(LOCATION_ARBITRUM_ONE, {}) is None


@pytest.mark.parametrize(
    ('location', 'tx_hash', 'explorers', 'expected'),
    [
        (
            LOCATION_ETHEREUM,
            '0xabc',
            {SupportedBlockchain.ETHEREUM: 'https://etherscan.io/tx/'},
            'https://etherscan.io/tx/0xabc',
        ),
        (
            LOCATION_ETHEREUM,
            '0xabc',
            {SupportedBlockchain.ETHEREUM: 'https://x.io/tx'},
            'https://x.io/tx/0xabc',
        ),
        (
            LOCATION_ETHEREUM,
            '0xabc',
            {SupportedBlockchain.ETHEREUM: 'https://x.io/tx///'},
            'https://x.io/tx/0xabc',
        ),
        (
            LOCATION_ZKSYNC_LITE,
            '0xdef',
            {SupportedBlockchain.ZKSYNC_LITE: 'https://custom-zksync.io/tx'},
            'https://custom-zksync.io/tx/0xdef',
        ),
        (
            LOCATION_ETHEREUM,
            None,
            DEFAULT_TRANSACTION_EXPLORERS,
            '',
        ),
        (
            LOCATION_ETHEREUM,
            '',
            DEFAULT_TRANSACTION_EXPLORERS,
            '',
        ),
        (
            LOCATION_BITCOIN,
            '0xabc',
            DEFAULT_TRANSACTION_EXPLORERS,
            '',
        ),
        (
            LOCATION_ARBITRUM_ONE,
            '0xabc',
            {},
            '',
        ),
        (
            LOCATION_ETHEREUM,
            '0xabc',
            {SupportedBlockchain.ETHEREUM: ''},
            '',
        ),
    ],
)
def test_build_explorer_tx_url(
        location: LocationIdentifier,
        tx_hash: str | None,
        explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str],
        expected: str,
) -> None:
    assert build_explorer_tx_url(location, tx_hash, explorers) == expected


@pytest.mark.parametrize(
    ('location', 'tx_ref', 'explorers', 'expected_notes'),
    [
        (
            LOCATION_ETHEREUM,
            '0xabc',
            {SupportedBlockchain.ETHEREUM: 'https://x.io/tx'},
            'https://x.io/tx/0xabc  ->  swap eth',
        ),
        (
            LOCATION_ETHEREUM,
            '0xabc',
            {SupportedBlockchain.ETHEREUM: 'https://x.io/tx/'},
            'https://x.io/tx/0xabc  ->  swap eth',
        ),
        (
            LOCATION_ETHEREUM,
            '0xabc',
            {},
            'swap eth',
        ),
        (
            LOCATION_BITCOIN,
            'btc-tx-1',
            DEFAULT_TRANSACTION_EXPLORERS,
            'swap eth',
        ),
        (
            LOCATION_ETHEREUM,
            None,
            {SupportedBlockchain.ETHEREUM: 'https://x.io/tx'},
            'swap eth',
        ),
    ],
)
def test_processed_event_csv_notes_uses_build_explorer_tx_url(
        location: LocationIdentifier,
        tx_ref: str | None,
        explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str],
        expected_notes: str,
) -> None:
    event = ProcessedAccountingEvent(
        event_type=AccountingEventType.TRANSACTION_EVENT,
        notes='swap eth',
        location=location,
        timestamp=Timestamp(1741634066),
        asset=A_ETH,
        free_amount=ONE,
        taxable_amount=ZERO,
        price=Price(FVal('2000')),
        pnl=PNL(free=ZERO, taxable=ZERO),
        cost_basis=None,
        index=0,
        extra_data={'tx_ref': tx_ref} if tx_ref is not None else {},
    )

    exported = event.to_exported_dict(
        ts_converter=timestamp_to_date,
        export_type=AccountingEventExportType.CSV,
        database=MagicMock(),
        transaction_explorers=explorers,
    )

    assert exported['notes'] == expected_notes
