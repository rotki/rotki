import logging
from typing import TYPE_CHECKING, Any, Final

from eth_abi import decode as decode_abi
from eth_abi.exceptions import DecodingError

from rotkehlchen.assets.asset import EvmToken, UnderlyingToken
from rotkehlchen.assets.utils import (
    asset_normalized_value,
    get_or_create_evm_token,
    get_single_underlying_token,
    token_normalized_value,
)
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.ethereum.utils import should_update_protocol_cache
from rotkehlchen.chain.evm.decoding.interfaces import (
    EvmDecoderInterface,
    ReloadableDecoderMixin,
)
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.chain.evm.decoding.superfluid.constants import (
    CFA_V1_ADDRESSES,
    CPT_SUPERFLUID,
    FLOW_UPDATED_TOPIC,
    TOKEN_DOWNGRADED_TOPIC,
    TOKEN_UPGRADED_TOPIC,
)
from rotkehlchen.chain.evm.decoding.superfluid.utils import query_superfluid_tokens
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_get_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler, GlobalDBState
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import CacheType, ChecksumEvmAddress, TokenKind
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# The calculation for converting between the per second and monthly rates is defined as
# amount of supertoken / ((365/12) * 24 * 60 * 60) = amount per second
# https://docs.superfluid.org/docs/protocol/money-streaming/overview#flows-and-flow-rates
MONTHLY_RATE_MULTIPLIER: Final = FVal('2628000')  # ((365/12) * 24 * 60 * 60)


class SuperfluidCommonDecoder(EvmDecoderInterface, ReloadableDecoderMixin):

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
    ):
        super().__init__(evm_inquirer, base_tools, msg_aggregator)
        self.supertoken_addresses: dict[ChecksumEvmAddress, ChecksumEvmAddress | None] = {}
        self._loaded_globaldb_state: GlobalDBState | None = None
        assert self.node_inquirer.chain_id in CFA_V1_ADDRESSES, f'No Superfluid CFA address defined for {self.node_inquirer.chain_id.name}'  # noqa: E501
        self.cfa_v1_address = CFA_V1_ADDRESSES[self.node_inquirer.chain_id]

    def reload_data(self) -> Mapping[ChecksumEvmAddress, tuple[Any, ...]] | None:
        """Ensure the super token list is up to date.
        Returns a fresh addresses to decoders mapping.
        """
        chain_id_str = str(self.node_inquirer.chain_id.serialize())
        if should_update_protocol_cache(
                userdb=self.base.database,
                cache_key=CacheType.SUPERFLUID_TOKEN_LIST_VERSION,
                args=(chain_id_str,),
        ) is True:
            query_superfluid_tokens(chain_id=self.node_inquirer.chain_id)
        elif (
            len(self.supertoken_addresses) != 0 and
            (current_state := GlobalDBHandler().get_change_state()) is not None and
            self._loaded_globaldb_state == current_state
        ):
            return None

        pre_read_state = GlobalDBHandler().get_change_state()
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cached_super_tokens = globaldb_get_general_cache_values(
                cursor=cursor,
                key_parts=(CacheType.SUPERFLUID_SUPER_TOKENS, chain_id_str),
            )

        for token_and_underlying in cached_super_tokens:
            token_address, underlying_address = token_and_underlying.split(',')
            self.supertoken_addresses[string_to_evm_address(token_address)] = (
                string_to_evm_address(underlying_address)
                if underlying_address != 'native' else None
            )

        self._loaded_globaldb_state = (
            pre_read_state if pre_read_state == GlobalDBHandler().get_change_state() else None
        )
        return self.addresses_to_decoders()

    def _get_or_create_super_token(self, address: ChecksumEvmAddress) -> EvmToken:
        """Ensure the super token exists in the DB with the proper protocol and underlying tokens.
        Returns the super token.
        """
        underlying_tokens: list[UnderlyingToken] | None = None
        if (underlying_address := self.supertoken_addresses.get(address)) is not None:
            underlying_tokens = [UnderlyingToken(
                address=self.base.get_or_create_evm_token(
                    address=string_to_evm_address(underlying_address),
                ).evm_address,
                token_kind=TokenKind.ERC20,
                weight=ONE,
            )]

        return get_or_create_evm_token(
            userdb=self.base.database,
            evm_address=address,
            chain_id=self.node_inquirer.chain_id,
            protocol=CPT_SUPERFLUID,
            underlying_tokens=underlying_tokens,
            evm_inquirer=self.node_inquirer,
        )

    def _decode_upgraded_downgraded(
            self,
            context: DecoderContext,
            expected_super_event_type: HistoryEventType,
            super_event_type: HistoryEventType,
            super_event_subtype: HistoryEventSubType,
            super_notes: str,
            expected_underlying_event_type: HistoryEventType,
            underlying_event_type: HistoryEventType,
            underlying_event_subtype: HistoryEventSubType,
            underlying_notes: str,
            is_deposit: bool,
    ) -> EvmDecodingOutput:
        """Decode super token upgraded/downgraded events using the specified event types and notes.
        Orders events with the underlying token event first if it's a deposit or with the super
        token event first if it's a withdrawal as specified by the `is_deposit` argument.
        """
        super_token = self._get_or_create_super_token(address=context.tx_log.address)
        possible_underlying_assets = (
            (self.node_inquirer.native_token, self.node_inquirer.wrapped_native_token)
            if (underlying_token := get_single_underlying_token(token=super_token)) is None else
            (underlying_token,)
        )  # super tokens with native underlying may also wrap/unwrap to the wrapped native token

        # amount in the log event is always in the supertoken's decimals
        amount = asset_normalized_value(
            asset=super_token,
            amount=int.from_bytes(context.tx_log.data[:32]),
        )
        super_event = underlying_event = None
        for event in context.decoded_events:
            if (
                event.event_type == expected_super_event_type and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset == super_token and
                event.amount == amount
            ):
                event.counterparty = CPT_SUPERFLUID
                event.event_type = super_event_type
                event.event_subtype = super_event_subtype
                event.notes = super_notes.format(amount=event.amount, asset=super_token.symbol)
                super_event = event
            elif (
                event.event_type == expected_underlying_event_type and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset in possible_underlying_assets and
                event.amount == amount
            ):
                event.counterparty = CPT_SUPERFLUID
                event.event_type = underlying_event_type
                event.event_subtype = underlying_event_subtype
                event.notes = underlying_notes.format(amount=event.amount, asset=event.asset.resolve_to_asset_with_symbol().symbol)  # noqa: E501
                underlying_event = event

        maybe_reshuffle_events(
            ordered_events=[underlying_event, super_event] if is_deposit else [super_event, underlying_event],  # noqa: E501
            events_list=context.decoded_events,
        )
        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_supertoken_events(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode super token events. Uses Wrap/Unwrap terminology in the event notes since
        that is what it is called in the Superfluid app.
        """
        if context.tx_log.topics[0] == TOKEN_DOWNGRADED_TOPIC:
            return self._decode_upgraded_downgraded(
                context=context,
                expected_super_event_type=HistoryEventType.SPEND,
                super_event_type=HistoryEventType.SPEND,
                super_event_subtype=HistoryEventSubType.RETURN_WRAPPED,
                super_notes='Return {amount} {asset} to Superfluid',
                expected_underlying_event_type=HistoryEventType.RECEIVE,
                underlying_event_type=HistoryEventType.WITHDRAWAL,
                underlying_event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
                underlying_notes='Unwrap {amount} {asset} from Superfluid',
                is_deposit=False,
            )
        elif context.tx_log.topics[0] == TOKEN_UPGRADED_TOPIC:
            return self._decode_upgraded_downgraded(
                context=context,
                expected_super_event_type=HistoryEventType.RECEIVE,
                super_event_type=HistoryEventType.RECEIVE,
                super_event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                super_notes='Receive {amount} {asset} from Superfluid',
                expected_underlying_event_type=HistoryEventType.SPEND,
                underlying_event_type=HistoryEventType.DEPOSIT,
                underlying_event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                underlying_notes='Wrap {amount} {asset} with Superfluid super token',
                is_deposit=True,
            )

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_flow_updated(self, context: DecoderContext) -> EvmDecodingOutput:
        if not (topics := context.tx_log.topics) or topics[0] != FLOW_UPDATED_TOPIC:
            return DEFAULT_EVM_DECODING_OUTPUT

        if (
            len(topics) != 4 or any(
                len(topic) != 32 or topic[:12] != bytes(12) or topic == bytes(32)
                for topic in topics[1:]
            )
        ):
            log.error('Malformed Superfluid FlowUpdated log in %s', context.transaction)
            return DEFAULT_EVM_DECODING_OUTPUT

        sender, receiver = bytes_to_address(topics[2]), bytes_to_address(topics[3])
        if self.base.is_tracked(sender):
            account = sender
        elif self.base.is_tracked(receiver):
            account = receiver
        else:
            return DEFAULT_EVM_DECODING_OUTPUT

        try:
            raw_rate, _, _, _ = decode_abi(
                ['int96', 'int256', 'int256', 'bytes'], context.tx_log.data,
            )
        except (DecodingError, OverflowError) as e:
            log.error('Invalid Superfluid flow in %s due to %s', context.transaction, e)
            return DEFAULT_EVM_DECODING_OUTPUT

        # A single stream is nonnegative. Only the aggregate account rates can be negative.
        if raw_rate < 0:
            log.error('Negative Superfluid flow rate in %s', context.transaction)
            return DEFAULT_EVM_DECODING_OUTPUT

        flow_rate = token_normalized_value(
            token=(super_token := self._get_or_create_super_token(
                address=bytes_to_address(topics[1]),
            )),
            token_amount=raw_rate,
        )
        return EvmDecodingOutput(events=[self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=super_token,
            amount=ZERO,
            location_label=account,
            counterparty=CPT_SUPERFLUID,
            extra_data={
                'sender': sender,
                'receiver': receiver,
                'flow_rate_per_second': str(flow_rate),
            },
            notes=(
                f'Stop Superfluid {super_token.symbol} stream from {sender} to {receiver}'
                if flow_rate == ZERO else
                f'Set Superfluid stream of {flow_rate * MONTHLY_RATE_MULTIPLIER} '
                f'{super_token.symbol} per month from {sender} to {receiver}'
            ),
        )])

    # -- DecoderInterface methods

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {
            self.cfa_v1_address: (self._decode_flow_updated,),
        } | dict.fromkeys(self.supertoken_addresses, (self._decode_supertoken_events,))

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_SUPERFLUID,
            label='Superfluid',
            image='superfluid.svg',
        ),)
