from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.rainbow.constants import RAINBOW_ROUTER_CONTRACT
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_USDC
from rotkehlchen.data_import.importers.evm_transactions import EvmTransactionsImporter
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.unit.test_evm_csv_import import (
    ACCOUNT,
    AMOUNT,
    BS_HEADER,
    BS_ROW,
    HASH,
    OTHER,
    ROUTER,
    TOKEN_HEADER,
    TOKEN_ROW,
    TX_HEADER,
    TX_ROW,
    WEI,
    _events,
    _parent,
    _receipt,
)
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.types import EvmTransaction
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.types import ChecksumEvmAddress


def _transfer(
        index: int,
        token: Asset,
        sender: ChecksumEvmAddress,
        recipient: ChecksumEvmAddress,
        amount: int,
) -> dict[str, Any]:
    return {
        'logIndex': index, 'address': token.resolve_to_evm_token().evm_address,
        'data': '0x' + amount.to_bytes(32).hex(),
        'topics': ['0x' + topic.hex() for topic in (
            ERC20_OR_ERC721_TRANSFER, address_to_bytes32(sender), address_to_bytes32(recipient),
        )],
    }


def import_rainbow_swap(ethereum_manager: EthereumManager, include_payout: bool = True) -> None:
    router = RAINBOW_ROUTER_CONTRACT
    tx = EvmTransaction(**(_parent() | {'from_address': ACCOUNT, 'to_address': router}))
    receipt = _receipt() | {'logs': [
        _transfer(1, A_USDC, ACCOUNT, router, 1000 * 10**6),
        _transfer(2, A_DAI, router, OTHER, 10**6),
    ]}
    data = (
        BS_HEADER + BS_ROW.replace(OTHER, router).replace(str(WEI), str(5 * 10**17))
        if include_payout else TX_HEADER + TX_ROW.replace(ROUTER, router)
    )
    with (
        patch_decoder_reload_data(),
        patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
            (tx, receipt),
        ]),
    ):
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([data.encode()])

    assert result.files[0].imported == 1


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_rainbow_unknown_payout(ethereum_manager: EthereumManager) -> None:
    """Without the internal export the receipt only proves a token spend."""
    import_rainbow_swap(ethereum_manager, include_payout=False)
    gas, spend = _events(ethereum_manager)
    assert gas.event_subtype == HistoryEventSubType.FEE
    assert (spend.event_type, spend.asset, spend.amount) == (
        HistoryEventType.SPEND, A_USDC, FVal(1000),
    )


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_rainbow_swap_without_trace(ethereum_manager: EthereumManager) -> None:
    """An address export only shows the router's payout. Its solver's input is unknown."""
    import_rainbow_swap(ethereum_manager)
    assert [(e.event_subtype, e.asset, e.amount) for e in _events(ethereum_manager)] == [
        (HistoryEventSubType.FEE, A_ETH, FVal('0.000000000000021')),
        (HistoryEventSubType.SPEND, A_USDC, FVal(1000)),
        (HistoryEventSubType.RECEIVE, A_ETH, FVal('0.5')),
    ]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_rainbow_fee_from_output_token(ethereum_manager: EthereumManager) -> None:
    """The solver sends 995 DAI to the router, which withholds 5 DAI from the payout."""
    router = RAINBOW_ROUTER_CONTRACT
    tx = EvmTransaction(**(_parent() | {'from_address': ACCOUNT, 'to_address': router}))
    receipt = _receipt() | {'logs': [
        _transfer(1, A_USDC, ACCOUNT, router, 1000 * 10**6),
        _transfer(2, A_USDC, router, OTHER, 1000 * 10**6),
        _transfer(3, A_DAI, OTHER, router, 995 * 10**18),
        _transfer(4, A_DAI, router, ACCOUNT, 990 * 10**18),
    ]}
    with (
        patch_decoder_reload_data(),
        patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
            (tx, receipt),
        ]),
    ):
        EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (TX_HEADER + TX_ROW.replace(ROUTER, router)).encode(),
        ])

    _, spend, receive, fee = _events(ethereum_manager)
    assert (spend.asset, spend.amount) == (A_USDC, FVal(1000))
    assert (receive.event_subtype, receive.asset, receive.amount) == (
        HistoryEventSubType.RECEIVE, A_DAI, FVal(995),
    )
    assert (fee.event_subtype, fee.asset, fee.amount) == (HistoryEventSubType.FEE, A_DAI, FVal(5))
    assert receive.amount - fee.amount == FVal(990)


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
@pytest.mark.parametrize('user_ignored', [True, False])
@pytest.mark.parametrize('background', [True, False])
def test_csv_later_payment_keeps_user_ignore_only(
        ethereum_manager: EthereumManager,
        user_ignored: bool,
        background: bool,
) -> None:
    """The zero token transfer arrives first. A separate export supplies the ETH payment."""
    db = ethereum_manager.transactions.database
    decoder = ethereum_manager.transactions_decoder
    tx = EvmTransaction(**_parent())
    receipt = _receipt() | {'logs': [_transfer(1, A_USDC, OTHER, ACCOUNT, 0)]}
    if user_ignored:
        with db.user_write() as cursor:
            db.add_to_ignored_action_ids(cursor, [tx.identifier])

    importer = EvmTransactionsImporter(ethereum_manager, ACCOUNT)
    tokens = (TOKEN_HEADER + TOKEN_ROW.replace('"8,453"', '0')).encode()
    with patch_decoder_reload_data():
        with patch.object(
            ethereum_manager.node_inquirer, 'get_transactions_by_hash',
            return_value=[(tx, receipt)],
        ):
            if background:
                with patch.object(decoder, 'decode_transaction_hashes'):
                    assert importer.import_csv([tokens]).pending_hashes == [str(HASH)]
                assert decoder.get_and_decode_undecoded_transactions() == [HASH]
            else:
                assert importer.import_csv([tokens]).files[0].imported == 1

        assert _events(ethereum_manager) == []
        decoder.decode_transaction_hashes(ignore_cache=True, tx_hashes=[HASH])
        assert importer.import_csv([(BS_HEADER + BS_ROW).encode()]).files[0].imported == 1

    [event] = _events(ethereum_manager)
    assert event.amount == FVal(AMOUNT)
    with db.conn.read_ctx() as cursor:
        assert event.should_ignore(db.get_ignored_action_ids(cursor)) is user_ignored
