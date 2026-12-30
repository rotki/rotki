"""Decoded supply and redemption legs shared by the cost basis tests."""
from typing import TYPE_CHECKING, Final

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.constants.assets import A_WETH
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash

if TYPE_CHECKING:
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import EVMTxHash, Timestamp

ADAI: Final = Asset('eip155:1/erc20:0x028171bCA77440897B824Ca71D1c56caC55b68A3')
AWETH: Final = Asset('eip155:1/erc20:0x030bA81f1c18d280636F32af80b9AAd02Cf0854e')


def reserve_events(
        timestamp: Timestamp,
        *,
        supply: bool,
        amount: str = '1',
        paired: bool = True,
        second_wallet: bool = False,
        asset: Asset = A_WETH,
        token_asset: Asset = AWETH,
        protocol: str = CPT_AAVE_V2,
        tx_ref: EVMTxHash | None = None,
        sequence_start: int = 0,
) -> list[EvmEvent]:
    account = TEST_ADDR2 if second_wallet else TEST_ADDR1
    tx = tx_ref or make_evm_tx_hash()
    cash = make_evm_event(
        timestamp, HistoryEventType.DEPOSIT if supply else HistoryEventType.WITHDRAWAL, amount,
        HistoryEventSubType.DEPOSIT_FOR_WRAPPED if supply else HistoryEventSubType.REDEEM_WRAPPED,
        asset=asset, counterparty=protocol, tx_ref=tx, location_label=account,
        sequence_index=sequence_start + int(paired and not supply),
    )
    if not paired:
        return [cash]

    token = make_evm_event(
        timestamp, HistoryEventType.RECEIVE if supply else HistoryEventType.SPEND, amount,
        HistoryEventSubType.RECEIVE_WRAPPED if supply else HistoryEventSubType.RETURN_WRAPPED,
        asset=token_asset, counterparty=protocol, tx_ref=tx, location_label=account,
        sequence_index=sequence_start + int(supply),
    )
    return [cash, token] if supply else [token, cash]
