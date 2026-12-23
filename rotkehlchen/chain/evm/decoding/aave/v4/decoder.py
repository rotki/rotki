import logging
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.assets.utils import asset_normalized_value
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V4
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.errors.misc import NotERC20Conformant, NotERC721Conformant, RemoteError
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.misc import bytes_to_address

from .constants import (
    AAVE_V4_SPOKE_ABI,
    BORROW,
    LIQUIDATION_CALL,
    RESERVE_ID_KEY,
    SET_USING_AS_COLLATERAL,
    SPOKE_EVENTS,
    SUPPLY,
    WITHDRAW,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.assets.asset import Asset, EvmToken
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

LABEL: Final = 'AAVE v4'


class AaveV4Reserve(NamedTuple):
    """The parts of a spoke reserve that are needed to decode its events"""
    underlying: ChecksumEvmAddress
    hub: ChecksumEvmAddress


class AaveV4CommonDecoder(EvmDecoderInterface):
    """Decoder for Aave v4, which splits the protocol between liquidity hubs and spokes.

    Users interact with the spokes, which emit the supply, withdraw, borrow, repay and
    liquidation events. The underlying tokens never touch the spoke though: they are
    transferred directly between the user (or a gateway/position manager) and the hub of the
    reserve. Events do not carry the underlying asset either, only a reserve id, so it is
    resolved with `getReserve` and cached for the lifetime of the decoder.

    The reserve id is written to the extra data of the decoded events so that the balances
    query can know which reserve to ask the spoke about.
    """

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
            spoke_addresses: Sequence[ChecksumEvmAddress],
            hub_addresses: Sequence[ChecksumEvmAddress] = (),
            native_gateways: Sequence[ChecksumEvmAddress] = (),
            position_managers: Sequence[ChecksumEvmAddress] = (),
    ) -> None:
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
        )
        self.spoke_addresses = tuple(spoke_addresses)
        self.hub_addresses = tuple(hub_addresses)
        self.native_gateways = set(native_gateways)
        self.position_managers = set(position_managers)
        self._reserve_cache: dict[tuple[ChecksumEvmAddress, int], AaveV4Reserve | None] = {}

    def _get_reserve(
            self,
            spoke_address: ChecksumEvmAddress,
            reserve_id: int,
    ) -> AaveV4Reserve | None:
        """Resolve the underlying asset and hub of a spoke reserve, caching the result."""
        cache_key = (spoke_address, reserve_id)
        if cache_key in self._reserve_cache:
            return self._reserve_cache[cache_key]

        try:
            result = self.node_inquirer.call_contract(
                contract_address=spoke_address,
                abi=AAVE_V4_SPOKE_ABI,
                method_name='getReserve',
                arguments=[reserve_id],
            )
            reserve = AaveV4Reserve(underlying=result[0], hub=result[1])
        except RemoteError as e:
            log.error(
                'Failed to resolve AAVE v4 reserve %s of spoke %s due to %s',
                reserve_id,
                spoke_address,
                e,
            )
            reserve = None

        self._reserve_cache[cache_key] = reserve
        return reserve

    def _get_underlying_asset(self, reserve: AaveV4Reserve) -> EvmToken | None:
        try:
            return self.base.get_or_create_evm_token(address=reserve.underlying)
        except (NotERC20Conformant, NotERC721Conformant) as e:
            log.error(
                'Failed to get the AAVE v4 underlying token %s due to %s',
                reserve.underlying,
                e,
            )
            return None

    def _find_transfer(
            self,
            decoded_events: list[EvmEvent],
            event_type: HistoryEventType,
            assets: set[Asset],
            amount: FVal,
            expected_counterparties: dict[str, set[str]],
    ) -> EvmEvent | None:
        """Find the underlying token transfer that a lending action moved.

        `expected_counterparties` maps every wallet that may have made the transfer to the
        addresses it may have transferred with. The hub is normally the counterparty, but a
        native gateway or a position manager moves the funds on behalf of the user, so for
        those the user's transfer is with the gateway/manager contract itself.
        """
        for event in decoded_events:
            if (
                    event.event_type != event_type or
                    event.event_subtype != HistoryEventSubType.NONE or
                    event.asset not in assets or
                    event.amount != amount or
                    event.location_label not in expected_counterparties
            ):
                continue

            if event.address is not None and event.address in expected_counterparties[event.location_label]:  # noqa: E501
                return event

        return None

    @staticmethod
    def _counterparty_for(
            caller: ChecksumEvmAddress,
            user: ChecksumEvmAddress,
            hub: ChecksumEvmAddress,
            caller_is_relayer: bool,
    ) -> dict[str, set[str]]:
        """Build the expected wallet -> counterparties mapping for a lending action."""
        if caller_is_relayer is True:
            # The gateway/position manager is the caller of the spoke and moves the funds, so
            # the user's transfer is with it rather than with the hub.
            return {user: {caller}}

        # The action was called directly on the spoke, which means the caller moved the funds
        # between itself and the hub of the reserve.
        return {caller: {hub}}

    def _decode_lending_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode a supply, withdraw, borrow or repay event of a spoke."""
        topic = context.tx_log.topics[0]
        reserve_id = int.from_bytes(context.tx_log.topics[1])
        caller = bytes_to_address(context.tx_log.topics[2])
        user = bytes_to_address(context.tx_log.topics[3])
        if not self.base.any_tracked([caller, user]):
            return DEFAULT_EVM_DECODING_OUTPUT

        if (reserve := self._get_reserve(
            spoke_address=context.tx_log.address,
            reserve_id=reserve_id,
        )) is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        if (underlying := self._get_underlying_asset(reserve)) is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        assets: set[Asset] = {underlying}
        if underlying == self.node_inquirer.wrapped_native_token:
            assets.add(self.node_inquirer.native_token)

        raw_amount = int.from_bytes(context.tx_log.data[32:64])
        if topic == SUPPLY:
            event_type, event_subtype = HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL  # noqa: E501
            direction = HistoryEventType.SPEND
            notes = f'Deposit {{amount}} {{symbol}} into {LABEL}'
        elif topic == WITHDRAW:
            event_type, event_subtype = HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL  # noqa: E501
            direction = HistoryEventType.RECEIVE
            notes = f'Withdraw {{amount}} {{symbol}} from {LABEL}'
        elif topic == BORROW:
            event_type, event_subtype = HistoryEventType.RECEIVE, HistoryEventSubType.GENERATE_DEBT
            direction = HistoryEventType.RECEIVE
            notes = f'Borrow {{amount}} {{symbol}} from {LABEL}'
        else:  # REPAY
            event_type, event_subtype = HistoryEventType.SPEND, HistoryEventSubType.PAYBACK_DEBT
            direction = HistoryEventType.SPEND
            notes = f'Repay {{amount}} {{symbol}} on {LABEL}'

        event = self._find_transfer(
            decoded_events=context.decoded_events,
            event_type=direction,
            assets=assets,
            amount=asset_normalized_value(amount=raw_amount, asset=underlying),
            expected_counterparties=self._counterparty_for(
                caller=caller,
                user=user,
                hub=reserve.hub,
                caller_is_relayer=caller in self.native_gateways | self.position_managers,
            ),
        )
        if event is None:
            # Only the fund movements of tracked wallets are decoded. Anything else is a
            # position owner that did not provide or receive the underlying asset itself.
            return DEFAULT_EVM_DECODING_OUTPUT

        event.event_type = event_type
        event.event_subtype = event_subtype
        event.counterparty = CPT_AAVE_V4
        event.address = context.tx_log.address
        event.notes = notes.format(
            amount=event.amount,
            symbol=event.asset.resolve_to_asset_with_symbol().symbol,
        )
        if event.location_label != user:
            event.notes += f' on behalf of {user}'

        event.extra_data = {RESERVE_ID_KEY: reserve_id}
        return EvmDecodingOutput(matched_counterparty=CPT_AAVE_V4)

    def _decode_set_using_as_collateral(self, context: DecoderContext) -> EvmDecodingOutput:
        user = bytes_to_address(context.tx_log.topics[3])
        if not self.base.is_tracked(user):
            return DEFAULT_EVM_DECODING_OUTPUT

        if (reserve := self._get_reserve(
            spoke_address=context.tx_log.address,
            reserve_id=int.from_bytes(context.tx_log.topics[1]),
        )) is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        if (underlying := self._get_underlying_asset(reserve)) is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        using_as_collateral = int.from_bytes(context.tx_log.data[:32]) != 0
        return EvmDecodingOutput(
            events=[self.base.make_event_from_transaction(
                transaction=context.transaction,
                tx_log=context.tx_log,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.NONE,
                asset=underlying,
                amount=ZERO,
                location_label=user,
                notes=f'{"Enable" if using_as_collateral else "Disable"} {underlying.resolve_to_asset_with_symbol().symbol} as collateral on {LABEL}',  # noqa: E501
                counterparty=CPT_AAVE_V4,
                address=context.tx_log.address,
            )],
            matched_counterparty=CPT_AAVE_V4,
        )

    def _decode_liquidation(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the liquidation of a tracked borrower's position.

        The liquidator repays the debt and receives the collateral, so no token transfer
        touches the borrower. The events are created from the liquidation log itself.
        """
        if not self.base.is_tracked(user := bytes_to_address(context.tx_log.topics[3])):
            return DEFAULT_EVM_DECODING_OUTPUT

        collateral_reserve = self._get_reserve(
            spoke_address=context.tx_log.address,
            reserve_id=int.from_bytes(context.tx_log.topics[1]),
        )
        debt_reserve = self._get_reserve(
            spoke_address=context.tx_log.address,
            reserve_id=int.from_bytes(context.tx_log.topics[2]),
        )
        if collateral_reserve is None or debt_reserve is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        collateral_asset = self._get_underlying_asset(collateral_reserve)
        debt_asset = self._get_underlying_asset(debt_reserve)
        if collateral_asset is None or debt_asset is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        # Data layout after the three indexed topics:
        # liquidator (word 0), receiveShares (word 1), debtAmountRestored (word 2),
        # drawnSharesLiquidated (word 3), premiumDelta (words 4-6),
        # collateralAmountRemoved (word 7), collateralSharesLiquidated (word 8),
        # collateralSharesToLiquidator (word 9)
        debt_amount = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[64:96]),
            asset=debt_asset,
        )
        collateral_amount = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[224:256]),
            asset=collateral_asset,
        )
        return EvmDecodingOutput(
            events=[
                self.base.make_event_from_transaction(
                    transaction=context.transaction,
                    tx_log=context.tx_log,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.PAYBACK_DEBT,
                    asset=debt_asset,
                    amount=debt_amount,
                    location_label=user,
                    notes=f'Payback {debt_amount} {debt_asset.resolve_to_asset_with_symbol().symbol} for an {LABEL} position',  # noqa: E501
                    counterparty=CPT_AAVE_V4,
                    address=context.tx_log.address,
                    extra_data={'is_liquidation': True},
                ),
                self.base.make_event_next_index(
                    tx_ref=context.transaction.tx_hash,
                    timestamp=context.transaction.timestamp,
                    event_type=HistoryEventType.LOSS,
                    event_subtype=HistoryEventSubType.LIQUIDATE,
                    asset=collateral_asset,
                    amount=collateral_amount,
                    location_label=user,
                    notes=f'An {LABEL} position got liquidated for {collateral_amount} {collateral_asset.resolve_to_asset_with_symbol().symbol}',  # noqa: E501
                    counterparty=CPT_AAVE_V4,
                    address=context.tx_log.address,
                ),
            ],
            matched_counterparty=CPT_AAVE_V4,
        )

    def _decode_spoke_events(self, context: DecoderContext) -> EvmDecodingOutput:
        topic = context.tx_log.topics[0]
        if topic not in SPOKE_EVENTS:
            return DEFAULT_EVM_DECODING_OUTPUT

        if topic == SET_USING_AS_COLLATERAL:
            return self._decode_set_using_as_collateral(context)
        if topic == LIQUIDATION_CALL:
            return self._decode_liquidation(context)

        return self._decode_lending_event(context)

    # DecoderInterface methods

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return dict.fromkeys(self.spoke_addresses, (self._decode_spoke_events,))

    def addresses_to_counterparties(self) -> dict[ChecksumEvmAddress, str]:
        return dict.fromkeys(
            self.spoke_addresses + self.hub_addresses +
            tuple(self.native_gateways) + tuple(self.position_managers),
            CPT_AAVE_V4,
        )

    @staticmethod  # DecoderInterface method
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails.from_versioned_counterparty(
            counterparty=CPT_AAVE_V4,
            image='aave.svg',
        ),)
