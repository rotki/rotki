import logging
import traceback
from typing import TYPE_CHECKING, Any, overload

from rotkehlchen.api.websockets.typedefs import UserMessageOperation
from rotkehlchen.chain.evm.token_query_failures import is_token_query_deferring
from rotkehlchen.errors.misc import TokenQueryFailed
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.user_messages import Internal

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.history.events.structures.solana_event import SolanaEvent
    from rotkehlchen.types import AnyBlockchainAddress, EVMTxHash, SupportedBlockchain
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def decode_transfer_direction(
        from_address: AnyBlockchainAddress | None,
        to_address: AnyBlockchainAddress | None,
        tracked_accounts: Collection[AnyBlockchainAddress],
        maybe_get_exchange_fn: Callable[[AnyBlockchainAddress], str | None],
) -> tuple[HistoryEventType, HistoryEventSubType, str | None, AnyBlockchainAddress | None, str, str] | None:  # noqa: E501
    """Determine how to classify a transfer event depending on if the addresses are tracked,
    if they are exchange addresses, etc.

    Returns event type, event subtype, location label, address, counterparty and verb.
    address is the address on the opposite side of the event. counterparty is the exchange name
    if it is a deposit / withdrawal to / from an exchange.
    """
    tracked_from = from_address in tracked_accounts if from_address is not None else False
    tracked_to = to_address in tracked_accounts if to_address is not None else False
    if not tracked_from and not tracked_to:
        return None

    from_exchange = maybe_get_exchange_fn(from_address) if from_address is not None else None
    to_exchange = maybe_get_exchange_fn(to_address) if to_address is not None else None

    counterparty: str | None = None
    event_subtype = HistoryEventSubType.NONE
    if tracked_from and tracked_to:
        event_type = HistoryEventType.TRANSFER
        location_label = from_address
        address = to_address
        verb = 'Transfer'
    elif tracked_from:
        if to_exchange is not None:
            event_type = HistoryEventType.DEPOSIT
            verb = 'Deposit'
            counterparty = to_exchange
            event_subtype = HistoryEventSubType.DEPOSIT_ASSET
        else:
            event_type = HistoryEventType.SPEND
            verb = 'Send'

        address = to_address
        location_label = from_address
    else:  # can only be tracked_to
        if from_exchange:
            event_type = HistoryEventType.WITHDRAWAL
            verb = 'Withdraw'
            counterparty = from_exchange
            event_subtype = HistoryEventSubType.REMOVE_ASSET
        else:
            event_type = HistoryEventType.RECEIVE
            verb = 'Receive'

        address = from_address
        location_label = to_address

    return event_type, event_subtype, location_label, address, counterparty, verb  # type: ignore


def decode_safely(
        handled_exceptions: tuple[type[Exception], ...],
        msg_aggregator: MessagesAggregator,
        blockchain: SupportedBlockchain,
        func: Callable,
        tx_reference: str | EVMTxHash | None = None,
        *args: tuple[Any],
        raise_on_error: bool = False,
        **kwargs: Any,
) -> tuple[Any, bool]:
    """
    Wrapper for methods that execute logic from decoders. It handles all known errors
    by logging them and optionally sending them to the user. A TokenQueryFailed that defers
    the transaction being decoded is only logged, since the transaction is left undecoded and
    retried later. See track_token_query_failures.

    tx_reference is used only to log more information in case of error when decoding
    a single transaction.

    It returns a tuple where the first argument is the output of func and the second is a boolean
    set to True if an error was raised from func.

    With raise_on_error, errors propagate instead of returning incomplete results.
    """
    try:
        return func(*args, **kwargs), False
    except handled_exceptions as e:
        if raise_on_error:
            raise
        if isinstance(e, TokenQueryFailed) and is_token_query_deferring():
            # the transaction is left undecoded and retried later, so it is not an error
            log.warning(
                'Could not decode transaction %s in %s yet: %s', tx_reference, blockchain, e,
            )
            return None, True

        log.error(traceback.format_exc())
        error_prefix = (
            f'Decoding of transaction {tx_reference} in {blockchain}'
            if tx_reference is not None else
            f'Post processing of decoded events in {blockchain}'
        )
        log.error(
            f'{error_prefix} failed due to {e} '
            f'when calling {func.__name__} with {args=} {kwargs=}',
        )
        msg_aggregator.add_error(
            f'{error_prefix} failed. Check logs for more details',
            classification=Internal(operation=UserMessageOperation.TRANSACTION_DECODING),
        )

    return None, True


@overload
def maybe_reshuffle_events(
        ordered_events: Sequence[EvmEvent | None],
        events_list: list[EvmEvent],
) -> None:
    ...


@overload
def maybe_reshuffle_events(
        ordered_events: Sequence[SolanaEvent | None],
        events_list: list[SolanaEvent],
) -> None:
    ...


def maybe_reshuffle_events(
        ordered_events: Sequence[EvmEvent | None] | Sequence[SolanaEvent | None],
        events_list: list[EvmEvent] | list[SolanaEvent],
) -> None:
    """Updates the sequence indexes of the events in `events_list` to be in ascending order as
    specified by the order of `ordered_events`. The actual order of the events in the list
    is updated via `sort` later in the decoding process, so is not changed here.

    Reshuffling is for two reasons.
    1. So that it appears uniformly in the UI
    2. So that during accounting we know which type of event comes first in a swap-like event.

    For example, for swaps we expect two consecutive events with the first
    being the out event and the second the in event.

    The events are optional since it's also possible they may not be found.
    """
    if len(actual_events := [x for x in ordered_events if x is not None]) <= 1:
        return  # nothing to do

    max_seq_index = -1
    for event in events_list:
        if event not in actual_events:
            max_seq_index = max(event.sequence_index, max_seq_index)

    for idx, event in enumerate(actual_events):
        event.sequence_index = max_seq_index + idx + 1
