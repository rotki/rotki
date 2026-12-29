"""Handle principal separately from ETH validator rewards in the annual journal."""
from dataclasses import replace
from typing import TYPE_CHECKING

from rotkehlchen.accounting.cost_basis.eth2 import validator_eth2_bucket
from rotkehlchen.chain.ethereum.modules.eth2.constants import (
    CPT_ETH2,
    MIN_EFFECTIVE_BALANCE,
    UNKNOWN_VALIDATOR_INDEX,
)
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.constants import ONE
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent
from rotkehlchen.history.events.structures.onchain_event import OnchainEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType

from .types import Movement

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorDetails
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent


def consolidation(event: HistoryBaseEntry, key: str) -> Movement | None:
    """A consolidation moves the whole principal, which only replay can determine."""
    if (
        isinstance(event, OnchainEvent) and event.counterparty == CPT_ETH2 and
        event.event_type == HistoryEventType.INFORMATIONAL and
        event.event_subtype == HistoryEventSubType.CONSOLIDATE and
        isinstance(event.extra_data, dict) and
        isinstance(source := event.extra_data.get('source_validator_index'), int) and
        isinstance(target := event.extra_data.get('target_validator_index'), int) and
        source != target
    ):
        assert event.identifier is not None
        return Movement(
            source_ids=(event.identifier,),
            source_keys=(key,),
            ref=f'{event.group_identifier}:{event.sequence_index}:{event.identifier}',
            group=event.group_identifier,
            timestamp=event.get_timestamp_in_sec(),
            amount=event.amount,
            source=validator_eth2_bucket(source),
            destination=validator_eth2_bucket(target),
            category='validator consolidation',
            treatment='transfer',
        )
    return None


def validator_movements(
        event: EthDepositEvent | EthWithdrawalEvent,
        leg: Movement,
        validator: ValidatorDetails | None,
) -> Iterator[Movement]:
    """Use validator custody even when the depositor and withdrawal addresses differ.

    A compounding validator can return principal in a partial withdrawal. The request
    and principal history can predate this year, so such a receipt needs classification.
    """
    index = event.validator_index
    if isinstance(event, EthDepositEvent):
        if index == UNKNOWN_VALIDATOR_INDEX:
            yield replace(leg, problem='Identify the validator for this ETH deposit.')
        else:
            yield replace(
                leg, destination=validator_eth2_bucket(index), category='validator deposit',
            )
        return

    if validator is None:
        reason = 'unknown validator type'
    elif validator.validator_type != ValidatorType.DISTRIBUTING:
        reason = 'verify whether this withdrawal includes principal'
    elif validator.ownership_proportion != ONE:
        reason = 'verify the ownership share'
    elif validator.withdrawal_address not in (None, event.location_label):
        reason = 'verify the withdrawal address'
    elif event.is_exit_or_blocknumber == 0:
        if leg.amount < MIN_EFFECTIVE_BALANCE:
            yield replace(leg, category='staking reward', treatment='income')
            return
        reason = 'verify the exit flag and principal'
    elif leg.amount < MIN_EFFECTIVE_BALANCE:
        reason = 'reconcile the exit shortfall against staked principal'
    else:
        # Replay will require the principal in the opening or in a deposit this year.
        yield replace(
            leg,
            source=validator_eth2_bucket(index),
            amount=MIN_EFFECTIVE_BALANCE,
            category='validator exit',
            treatment='transfer',
        )
        if leg.amount > MIN_EFFECTIVE_BALANCE:
            yield replace(
                leg,
                ref=f'{leg.ref}:reward',
                amount=leg.amount - MIN_EFFECTIVE_BALANCE,
                category='staking reward',
                treatment='income',
                notes=f'Exit reward from validator {index}',
            )
        return

    yield replace(leg, category=f'validator {index} withdrawal ({reason})', treatment='review')
