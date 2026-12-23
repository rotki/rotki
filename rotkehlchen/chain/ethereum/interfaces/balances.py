import abc
import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet
from rotkehlchen.api.v1.types import IncludeExcludeFilterData
from rotkehlchen.assets.utils import token_normalized_value
from rotkehlchen.chain.evm.tokens import get_rpc_first_chunk_size_call_order
from rotkehlchen.chain.evm.types import WeightedNode, string_to_evm_address
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import ChecksumEvmAddress
from rotkehlchen.utils.misc import get_chunks

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from rotkehlchen.assets.asset import Asset, EvmToken
    from rotkehlchen.chain.evm.decoding.decoder import EVMTransactionDecoder
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

PROTOCOLS_WITH_BALANCES = Literal[
    'across',
    'aztec',
    'aerodrome',
    'curve',
    'convex',
    'fluid',
    'flying-tulip',
    'frankencoin',
    'velodrome',
    'thegraph',
    'octant',
    'eigenlayer',
    'ethena',
    'gmx',
    'compound-v3',
    'aave',
    'aave-v4',
    'blur',
    'hop',
    'gearbox',
    'safe',
    'extrafi',
    'umami',
    'balancer-v1',
    'balancer-v2',
    'walletconnect',
    'aura-finance',
    'giveth',
    'uniswap-v3',
    'hedgey',
    'hyperliquid',
    'kinetiq',
    'kiln',
    'pendle',
    'runmoney',
    'lido-csm',
    'lido',
    'venice',
    'woo-fi',
    'morpho_blue',
    'yearn-vesting',
    'beets-v2',
    'beets-v3',
]
BalancesSheetType = dict[ChecksumEvmAddress, BalanceSheet]
# The only entry type addresses_with_activity() can ever match. Shared with the caller that
# builds the counterparty gate so the two cannot drift apart: a gate computed over fewer entry
# types than the query it short-circuits would skip protocols the user actually has.
ACTIVITY_ENTRY_TYPES: Final = (HistoryBaseEntryType.EVM_EVENT,)


class ProtocolWithBalance(abc.ABC):
    """
    Interface for protocols that allow to lock tokens and don't return a liquid version of the
    token itself. For example curve gauges or yearn stacked eth. It only queries balances for
    addresses that have interacted with the contracts to which tokens are locked (for example
    gauge contracts). The gauge specific logic is implemented in a subclass interface.
    """

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            tx_decoder: EVMTransactionDecoder,
            counterparty: PROTOCOLS_WITH_BALANCES,
            deposit_event_types: set[tuple[HistoryEventType, HistoryEventSubType]],
            excluded_addresses: list[ChecksumEvmAddress] | None = None,
    ):
        self.counterparty = counterparty
        self.event_db = DBHistoryEvents(evm_inquirer.database)
        self.evm_inquirer = evm_inquirer
        self.tx_decoder = tx_decoder
        self.deposit_event_types = deposit_event_types
        self.excluded_addresses = excluded_addresses
        # Counterparties the user has any events for on this chain, or None when the caller did
        # not supply them. Set by query_protocols_with_balance so that the protocols the user
        # never touched skip their activity query. None means "unknown", not "none": every
        # query runs, which is what a caller constructing this class on its own gets.
        self.chain_counterparties: set[str] | None = None

    def counterparty_is_absent_from_chain(self) -> bool:
        """Whether the chain is known to hold no events for this protocol's counterparty.

        Guards the event queries that filter on `counterparty = self.counterparty`: those can
        only come back empty here, and skipping them is what makes a balance refresh cost one
        events query per chain rather than one per protocol.

        False when the caller supplied no counterparties, since unknown is not absent.
        """
        return (
            self.chain_counterparties is not None and
            self.counterparty not in self.chain_counterparties
        )

    def addresses_with_activity(
            self,
            event_types: set[tuple[HistoryEventType, HistoryEventSubType]],
            location_labels: list[ChecksumEvmAddress],
            assets: tuple[Asset, ...] | None = None,
            addresses: list[ChecksumEvmAddress] | None = None,
    ) -> dict[ChecksumEvmAddress, list[EvmEvent]]:
        """
        Query events for wallets having performed a certain activity.

        location_labels selects the wallets; addresses optionally restricts the protocol
        contracts they interacted with. Returns each wallet's matching events.
        """
        if self.counterparty_is_absent_from_chain():
            return {}

        db_filter = EvmEventFilterQuery.make(
            assets=assets,
            counterparties=[self.counterparty],
            type_and_subtype_combinations=event_types,
            location=location_from_chain_id(self.evm_inquirer.chain_id),
            entry_types=IncludeExcludeFilterData(values=list(ACTIVITY_ENTRY_TYPES)),
            excluded_addresses=self.excluded_addresses,
            addresses=addresses,
            location_labels=[str(address) for address in location_labels],
        )
        with self.event_db.db.conn.read_ctx() as cursor:
            events = self.event_db.get_history_events_internal(
                cursor=cursor,
                filter_query=db_filter,
            )

        addresses_with_activity = defaultdict(list)
        for event in events:
            if event.location_label is not None:
                addresses_with_activity[string_to_evm_address(event.location_label)].append(event)

        return addresses_with_activity

    def addresses_with_deposits(
            self,
            location_labels: list[ChecksumEvmAddress],
            addresses: list[ChecksumEvmAddress] | None = None,
    ) -> dict[ChecksumEvmAddress, list[EvmEvent]]:
        return self.addresses_with_activity(
            event_types=self.deposit_event_types,
            location_labels=location_labels,
            addresses=addresses,
        )

    def _add_priced_balances(
            self,
            balances: BalancesSheetType,
            amounts: Sequence[tuple[ChecksumEvmAddress, Asset, FVal]],
            category: Literal['assets', 'liabilities'] = 'assets',
    ) -> None:
        """Price all the given (address, asset, amount) entries in the user's main
        currency with a single batched query and add them to the balances under the
        protocol's counterparty.

        Using one batched query instead of a per-asset one lets the inquirer serve
        already-cached assets from the cache and query all the remaining ones from each
        oracle in a single request. Assets for which no price could be found get a zero
        value (price errors are logged by the inquirer).
        """
        if len(amounts) == 0:
            return

        prices = Inquirer.find_holding_prices(list({asset for _, asset, _ in amounts}))
        for address, asset, amount in amounts:
            sheet = balances[address].assets if category == 'assets' else balances[address].liabilities  # noqa: E501
            sheet[asset][self.counterparty] += Balance(
                amount=amount,
                value=amount * prices.get(asset, ZERO_PRICE),
            )

    # --- Methods to be implemented by all subclasses

    @abc.abstractmethod
    def query_balances(self, addresses: list[ChecksumEvmAddress]) -> BalancesSheetType:
        """
        Common method for all the classes implementing this interface that returns a BalanceSheet
        with assets and liabilities as mappings of user addresses to their token balances. This is
        later called in `query_{chain}_balances`.
        """


class ProtocolWithGauges(ProtocolWithBalance):
    """Interface for protocols with gauges."""

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            tx_decoder: EVMTransactionDecoder,
            counterparty: PROTOCOLS_WITH_BALANCES,
            deposit_event_types: set[tuple[HistoryEventType, HistoryEventSubType]],
            gauge_deposit_event_types: set[tuple[HistoryEventType, HistoryEventSubType]],
            excluded_addresses: list[ChecksumEvmAddress] | None = None,
    ):
        super().__init__(
            evm_inquirer=evm_inquirer,
            tx_decoder=tx_decoder,
            counterparty=counterparty,
            deposit_event_types=deposit_event_types,
            excluded_addresses=excluded_addresses,
        )
        self.gauge_deposit_event_types = gauge_deposit_event_types

    def addresses_with_gauge_deposits(
            self,
            location_labels: list[ChecksumEvmAddress],
    ) -> dict[ChecksumEvmAddress, list[EvmEvent]]:
        return self.addresses_with_activity(
            event_types=self.gauge_deposit_event_types,
            location_labels=location_labels,
        )

    def _query_gauges_balances(
            self,
            user_address: ChecksumEvmAddress,
            gauges_to_token: dict[ChecksumEvmAddress, EvmToken],
            call_order: list[WeightedNode],
            chunk_size: int,
            balances_contract: Callable,
    ) -> dict[EvmToken, FVal]:
        """
        Query the set of gauges in gauges_to_token and return the deposited amount
        of each lp token in all gauges.
        """
        amounts: defaultdict[EvmToken, FVal] = defaultdict(FVal)
        gauge_chunks = get_chunks(list(gauges_to_token.keys()), n=chunk_size)
        for gauge_chunk in gauge_chunks:
            tokens = [gauges_to_token[staking_addr] for staking_addr in gauge_chunk]
            gauges_balances = balances_contract(
                address=user_address,
                staking_addresses=gauge_chunk,
                tokens=tokens,
                call_order=call_order,
            )

            # Now map the gauge to the underlying token
            for lp_token, balance in gauges_balances.items():
                amounts[lp_token] += balance

        return amounts

    def _get_staking_contract_balances(
            self,
            address: ChecksumEvmAddress,
            staking_addresses: list[ChecksumEvmAddress],
            tokens: list[EvmToken],
            call_order: Sequence[WeightedNode] | None,
    ) -> dict[EvmToken, FVal]:
        """
        Queries balances for contracts that implement balanceOf and have an underlying token
        but are not tokens themselves on their own.

        - address is the user's address that we use as argument for balanceOf
        - staking_addresses is the list of contracts that implement balanceOf but are not tokens
        - tokens is the list of tokens deposited in those contracts

        May raise:
        - RemoteError if an external service such as Etherscan is queried and
          there is a problem with its query.
        - BadFunctionCallOutput if a local node is used and the contract for the
          token has no code. That means the chain is not synced
        """
        log.debug(
            f'Querying {self.evm_inquirer.chain_name} for multi token address balances',
            address=address,
            tokens_num=len(staking_addresses),
        )
        result = self.evm_inquirer.contract_scan.call(
            node_inquirer=self.evm_inquirer,
            method_name='tokens_balance',
            arguments=[address, staking_addresses],
            call_order=call_order,
        )
        balances: dict[EvmToken, FVal] = defaultdict(FVal)
        try:
            for token_balance, token in zip(result, tokens, strict=True):
                if token_balance == 0:
                    continue

                normalized_balance = token_normalized_value(token_balance, token)
                balances[token] += normalized_balance
        except ValueError as e:
            raise RemoteError(
                'tokensBalance query returned less tokens than expected',
                cause=FailureCause.BAD_DATA,
            ) from e

        return balances

    def query_balances(self, addresses: list[ChecksumEvmAddress]) -> BalancesSheetType:
        """
        Query gauge balances for the addresses that have interacted with known gauges.
        """
        balances: BalancesSheetType = defaultdict(BalanceSheet)
        entries: list[tuple[ChecksumEvmAddress, Asset, FVal]] = []
        # query addresses and gauges where they interacted
        chunk_size, call_order = get_rpc_first_chunk_size_call_order(self.evm_inquirer)
        for address, events in self.addresses_with_gauge_deposits(
            location_labels=addresses,
        ).items():
            gauges_to_token: dict[ChecksumEvmAddress, EvmToken] = {}
            # Create a mapping of a gauge to its token
            for event in events:
                if (
                    (gauge_address := self.get_gauge_address(event)) is None or
                    gauge_address in gauges_to_token  # avoid the call to resolve_to_evm_token by checking if we already processed the gauge  # noqa: E501
                ):
                    continue

                try:
                    gauges_to_token[gauge_address] = event.asset.resolve_to_evm_token()
                except (WrongAssetType, UnknownAsset):
                    log.debug(
                        'Skipping gauge %s on %s because asset %s is not a known EVM token',
                        gauge_address,
                        self.evm_inquirer.chain_name,
                        event.asset.identifier,
                    )
                    continue

            if len(gauges_to_token) == 0:
                continue

            entries.extend((address, lp_token, amount) for lp_token, amount in self._query_gauges_balances(  # noqa: E501
                user_address=address,
                gauges_to_token=gauges_to_token,
                call_order=call_order,
                chunk_size=chunk_size,
                balances_contract=self._get_staking_contract_balances,
            ).items())

        self._add_priced_balances(balances=balances, amounts=entries)
        return balances

    # --- Methods to be implemented by all subclasses

    @abc.abstractmethod
    def get_gauge_address(self, event: EvmEvent) -> ChecksumEvmAddress | None:
        """
        Common method for all the classes implementing this interface. It returns the gauge
        address from the event that represents the gauge deposit action or None.
        """
