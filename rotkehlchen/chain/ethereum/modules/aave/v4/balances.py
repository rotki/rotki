import logging
from collections import defaultdict
from typing import TYPE_CHECKING

from rotkehlchen.accounting.structures.balance import BalanceSheet
from rotkehlchen.assets.utils import token_normalized_value_decimals
from rotkehlchen.chain.ethereum.interfaces.balances import BalancesSheetType, ProtocolWithBalance
from rotkehlchen.chain.evm.constants import DEFAULT_TOKEN_DECIMALS, ZERO_ADDRESS
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V4
from rotkehlchen.chain.evm.decoding.aave.v4.constants import AAVE_V4_SPOKE_ABI, RESERVE_ID_KEY
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.decoding.decoder import EVMTransactionDecoder
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.fval import FVal
    from rotkehlchen.types import ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class AaveV4Balances(ProtocolWithBalance):
    """Balances of Aave v4 positions.

    Aave v4 does not mint receipt tokens. The supplied assets and the debt of a position are
    read from the spoke the user interacted with, using the reserve id stored in the decoded
    events. Both the supplied assets and the debt are queried because a user that only
    borrowed has no supply event but still has a position.
    """

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            tx_decoder: EVMTransactionDecoder,
    ) -> None:
        super().__init__(
            evm_inquirer=evm_inquirer,
            tx_decoder=tx_decoder,
            counterparty=CPT_AAVE_V4,
            deposit_event_types={
                (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL),
                (HistoryEventType.RECEIVE, HistoryEventSubType.GENERATE_DEBT),
            },
        )

    def query_balances(self, addresses: list[ChecksumEvmAddress]) -> BalancesSheetType:
        balances: BalancesSheetType = defaultdict(BalanceSheet)
        reserves: dict[
            ChecksumEvmAddress,
            dict[tuple[ChecksumEvmAddress, int], Asset],
        ] = defaultdict(dict)
        events_per_address = self.addresses_with_deposits(location_labels=addresses)
        for user_address, events in events_per_address.items():
            for event in events:
                if (
                        event.address is None or
                        event.extra_data is None or
                        (reserve_id := event.extra_data.get(RESERVE_ID_KEY)) is None
                ):
                    continue

                reserves[user_address][event.address, reserve_id] = event.asset

        if len(reserves) == 0:
            return balances

        spoke_contract = EvmContract(
            address=ZERO_ADDRESS,  # not used here
            abi=AAVE_V4_SPOKE_ABI,
            deployed_block=0,  # not used here
        )
        calls: list[tuple[ChecksumEvmAddress, str]] = []
        call_arguments: list[tuple[ChecksumEvmAddress, Asset, int, str]] = []
        for user_address, user_reserves in reserves.items():
            for (spoke_address, reserve_id), asset in user_reserves.items():
                for method_name in ('getUserSuppliedAssets', 'getUserTotalDebt'):
                    calls.append((
                        spoke_address,
                        spoke_contract.encode(
                            method_name=method_name,
                            arguments=[reserve_id, user_address],
                        ),
                    ))
                    call_arguments.append((user_address, asset, reserve_id, method_name))

        try:
            call_output = self.evm_inquirer.multicall(calls=calls)
        except RemoteError as e:
            log.error('Failed to query AAVE v4 balances due to %s', e)
            return balances

        assets_entries: list[tuple[ChecksumEvmAddress, Asset, FVal]] = []
        liabilities_entries: list[tuple[ChecksumEvmAddress, Asset, FVal]] = []
        for idx, (user_address, asset, reserve_id, method_name) in enumerate(call_arguments):
            raw_amount = spoke_contract.decode(
                result=call_output[idx],
                method_name=method_name,
                arguments=[reserve_id, user_address],
            )[0]
            if raw_amount == 0:
                continue

            if asset == self.evm_inquirer.native_token:
                decimals = DEFAULT_TOKEN_DECIMALS
            else:
                try:
                    decimals = asset.resolve_to_evm_token().get_decimals()
                except (UnknownAsset, WrongAssetType):
                    log.error(
                        'Skipping AAVE v4 balance since asset %s is not an EVM token',
                        asset.identifier,
                    )
                    continue

            entry = (
                user_address,
                asset,
                token_normalized_value_decimals(
                    token_amount=raw_amount,
                    token_decimals=decimals,
                ),
            )
            if method_name == 'getUserTotalDebt':
                liabilities_entries.append(entry)
            else:
                assets_entries.append(entry)

        self._add_priced_balances(balances=balances, amounts=assets_entries)
        self._add_priced_balances(balances=balances, amounts=liabilities_entries, category='liabilities')  # noqa: E501
        return balances
