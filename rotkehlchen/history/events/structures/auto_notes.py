"""Notes that rotki regenerates from an event's own fields instead of storing them.

Every template here is used twice. `AutoNotesTemplate.format` builds the text in Python for
`HistoryBaseEntry.auto_notes` and `AutoNotesTemplate.to_sql` rebuilds the same text inside
SQLite, so the notes substring filter keeps matching events whose notes column is NULL.
Sharing one template string per note kind is what keeps the two from drifting apart.

The SQL side has no access to asset symbols (they live in the global DB), so it renders the
text without the symbol: the notes filter matches the words around it and searching by asset
is what the asset filter is for.
"""
from string import Formatter
from typing import TYPE_CHECKING, Final

from rotkehlchen.chain.ethereum.constants import EXCHANGES_CPT
from rotkehlchen.constants.location_details import LOCATION_DETAILS, get_formatted_location_name
from rotkehlchen.exchanges.constants import ALL_SUPPORTED_EXCHANGES
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import (
    location_from_chain,
)
from rotkehlchen.locations.constants import (
    LOCATION_KRAKEN,
)
from rotkehlchen.types import CHAINS_WITH_TRANSACTIONS

if TYPE_CHECKING:
    from rotkehlchen.fval import FVal
    from rotkehlchen.locations.types import LocationIdentifier


def sql_string_literal(value: str) -> str:
    """Quote a python string as an SQL string literal"""
    return "'" + value.replace("'", "''") + "'"


def is_evm_nft_identifier(identifier: str) -> bool:
    """Whether the asset is an NFT. The notes of their transfers are stored, since they have the
    token id."""
    return '/erc721:' in identifier or '/erc1155:' in identifier


class AutoNotesTemplate:
    """A note template with python `str.format` placeholders that can also be rendered as an
    SQL concatenation of arbitrary column expressions, one per placeholder."""

    def __init__(self, template: str) -> None:
        self.template = template

    def format(self, **kwargs: object) -> str:
        return self.template.format(**kwargs)

    def to_sql(self, **fields: str | None) -> str:
        """Render the template as an SQL expression, replacing each placeholder with the given
        SQL expression for it. A placeholder mapped to None is left out of the text together
        with the space before it. Placeholders missing from `fields` raise KeyError."""
        parts = []
        for literal, name, _, _ in Formatter().parse(self.template):
            expression = fields[name] if name is not None else None
            omitted = name is not None and expression is None
            if (text := literal.removesuffix(' ') if omitted else literal):
                parts.append(sql_string_literal(text))
            if expression is not None:
                parts.append(expression)

        return ' || '.join(parts)


# -- EVM/Solana transaction basics
GAS_TEMPLATE: Final = AutoNotesTemplate('Burn {amount} {symbol} for gas')
FAILED_GAS_TEMPLATE: Final = AutoNotesTemplate('Burn {amount} {symbol} for gas of a failed transaction')  # noqa: E501
SOLANA_FEE_TEMPLATE: Final = AutoNotesTemplate('Spend {amount} {symbol} as transaction fee')
SOLANA_FAILED_FEE_TEMPLATE: Final = AutoNotesTemplate('Spend {amount} {symbol} as transaction fee of a failed transaction')  # noqa: E501
APPROVE_TEMPLATE: Final = AutoNotesTemplate('Set {symbol} spending approval of {owner} by {spender} to {amount}')  # noqa: E501
REVOKE_APPROVAL_TEMPLATE: Final = AutoNotesTemplate('Revoke {symbol} spending approval of {owner} by {spender}')  # noqa: E501
DEPLOY_TEMPLATE: Final = AutoNotesTemplate('Deploy a new contract at {address}')
NO_VALUE_SELF_TX_TEMPLATE: Final = AutoNotesTemplate('No value transaction to self')
SELF_TX_TEMPLATE: Final = AutoNotesTemplate('Transaction to self of {amount} {symbol}')
# Native asset transfers only name the other side. Token transfers name both sides.
NATIVE_TRANSFER_TEMPLATE: Final = AutoNotesTemplate('{verb} {amount} {symbol} {preposition} {counterparty_or_address}')  # noqa: E501
TOKEN_TRANSFER_OUT_TEMPLATE: Final = AutoNotesTemplate('{verb} {amount} {symbol} from {location_label} to {counterparty_or_address}')  # noqa: E501
TOKEN_TRANSFER_IN_TEMPLATE: Final = AutoNotesTemplate('{verb} {amount} {symbol} from {counterparty_or_address} to {location_label}')  # noqa: E501
SOLANA_TRANSFER_TEMPLATE: Final = AutoNotesTemplate('{verb} {amount} {symbol}{suffix}')
# -- ETH staking
ETH_WITHDRAWAL_TEMPLATE: Final = AutoNotesTemplate('Withdraw {amount} ETH from validator {validator_index}')  # noqa: E501
ETH_EXIT_TEMPLATE: Final = AutoNotesTemplate('Exit validator {validator_index} with {amount} ETH')
ETH_BLOCK_TEMPLATE: Final = AutoNotesTemplate('Validator {validator_index} produced block {block_number} with {amount} ETH going to {fee_recipient} as the block reward')  # noqa: E501
ETH_MEV_TEMPLATE: Final = AutoNotesTemplate('Validator {validator_index} produced block {block_number}. Relayer reported {amount} ETH as the MEV reward going to {fee_recipient}')  # noqa: E501
ETH_DEPOSIT_TEMPLATE: Final = AutoNotesTemplate('Deposit {amount} ETH to validator {validator_index}')  # noqa: E501
ETH_DEPOSIT_UNKNOWN_VALIDATOR_TEMPLATE: Final = AutoNotesTemplate('Deposit {amount} ETH to validator with a not yet known validator index')  # noqa: E501
# -- Exchanges
KRAKEN_STAKING_REWARD_TEMPLATE: Final = AutoNotesTemplate('Gain {amount} {symbol} from Kraken staking')  # noqa: E501
KRAKEN_STAKING_FEE_TEMPLATE: Final = AutoNotesTemplate('Spend {amount} {symbol} as Kraken staking fee')  # noqa: E501
SWAP_SPEND_TEMPLATE: Final = AutoNotesTemplate('Swap {amount} {symbol} in {location}')
SWAP_RECEIVE_TEMPLATE: Final = AutoNotesTemplate('Receive {amount} {symbol} after a swap in {location}')  # noqa: E501
SWAP_FEE_TEMPLATE: Final = AutoNotesTemplate('Spend {amount} {symbol} as {location} swap fee')
MOVEMENT_FEE_TEMPLATE: Final = AutoNotesTemplate('Pay {amount} {symbol} as {location} {event_type} fee')  # noqa: E501
MOVEMENT_DEPOSIT_TEMPLATE: Final = AutoNotesTemplate('Deposit {amount} {symbol} to {location}')
MOVEMENT_WITHDRAWAL_TEMPLATE: Final = AutoNotesTemplate('Withdraw {amount} {symbol} from {location}')  # noqa: E501

# Verb of a plain transfer per event type
TRANSFER_VERBS: Final = {
    HistoryEventType.SPEND: 'Send',
    HistoryEventType.RECEIVE: 'Receive',
    HistoryEventType.TRANSFER: 'Transfer',
    HistoryEventType.DEPOSIT: 'Deposit',
    HistoryEventType.WITHDRAWAL: 'Withdraw',
}
# Transfer types where the tracked address is the sender, so the other side is named with "to"
OUTGOING_TRANSFER_TYPES: Final = (
    HistoryEventType.SPEND,
    HistoryEventType.TRANSFER,
    HistoryEventType.DEPOSIT,
)
# Subtype of a plain transfer per event type
PLAIN_TRANSFER_SUBTYPES: Final = {
    HistoryEventType.SPEND: HistoryEventSubType.NONE,
    HistoryEventType.RECEIVE: HistoryEventSubType.NONE,
    HistoryEventType.TRANSFER: HistoryEventSubType.NONE,
    HistoryEventType.DEPOSIT: HistoryEventSubType.DEPOSIT_ASSET,
    HistoryEventType.WITHDRAWAL: HistoryEventSubType.REMOVE_ASSET,
}
# Older decoders classified transfers with known exchange addresses as deposits or withdrawals.
EXCHANGE_TRANSFER_TYPES: Final = (HistoryEventType.DEPOSIT, HistoryEventType.WITHDRAWAL)
EXCHANGE_COUNTERPARTIES: Final = frozenset(str(location) for location in ALL_SUPPORTED_EXCHANGES)
# Native asset identifier of every chain that produces onchain events, keyed by location
NATIVE_ASSET_BY_LOCATION: Final[dict[LocationIdentifier, str]] = {
    location_from_chain(chain): chain.get_native_token_id()
    for chain in CHAINS_WITH_TRANSACTIONS
}


def is_plain_transfer(
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        counterparty: str | None,
) -> bool:
    """Plain sends and receipts may name an exchange. Transfers between tracked addresses
    have no counterparty, and legacy deposits and withdrawals require an exchange.
    """
    if PLAIN_TRANSFER_SUBTYPES.get(event_type) != event_subtype:
        return False
    if event_type in EXCHANGE_TRANSFER_TYPES:
        return counterparty in EXCHANGE_COUNTERPARTIES
    return counterparty is None or (
        event_type != HistoryEventType.TRANSFER and counterparty in EXCHANGES_CPT
    )


# -- SQL reconstruction. Column expressions valid wherever a history events filter is applied,
# which always exposes the history_events columns and the history_events_identifier alias.
# The expression is evaluated for every candidate row of a notes search, so it is shaped to do
# as little work as possible per row: every branch is a CASE on a single column that stops at
# the first match, and the columns of the chain and staking info tables are read through one
# scalar subquery per entry type kind instead of one per placeholder.
_LOCATION_NAME_SQL: Final = 'CASE location ' + ' '.join(
    f'WHEN {sql_string_literal(location)} THEN {sql_string_literal(get_formatted_location_name(location))}'  # noqa: E501
    for location in LOCATION_DETAILS
) + ' ELSE location END'
_EXCHANGE_COUNTERPARTIES_SQL: Final = 'counterparty IN (' + ', '.join(
    sql_string_literal(x) for x in sorted(EXCHANGE_COUNTERPARTIES)
) + ')'
_DECODED_EXCHANGE_COUNTERPARTIES_SQL: Final = 'counterparty IN (' + ', '.join(
    sql_string_literal(x) for x in sorted(EXCHANGES_CPT)
) + ')'
_NATIVE_ASSET_SQL: Final = 'CASE location ' + ' '.join(
    f'WHEN {sql_string_literal(location)} THEN asset={sql_string_literal(asset_id)}'
    for location, asset_id in NATIVE_ASSET_BY_LOCATION.items()
) + ' END'
_COMMON_FIELDS: Final[dict[str, str | None]] = {'amount': 'amount', 'symbol': None, 'location': _LOCATION_NAME_SQL}  # noqa: E501
_TRADE_TYPES_SQL: Final = 'type IN (' + ', '.join(
    sql_string_literal(x.serialize()) for x in (HistoryEventType.TRADE, HistoryEventType.MULTI_TRADE)  # noqa: E501
) + ')'


def _case(column: str, cases: dict[str | int, str]) -> str:
    """CASE on a column with a branch per value, NULL when none matches"""
    return f'CASE {column} ' + ' '.join(
        f'WHEN {sql_string_literal(value) if isinstance(value, str) else value} THEN {result}'
        for value, result in cases.items()
    ) + ' END'


def _if(condition: str, result: str) -> str:
    """The result when the condition holds, NULL otherwise"""
    return f'CASE WHEN {condition} THEN {result} END'


def _info_lookup(table: str, expression: str) -> str:
    """Evaluate the expression with the columns of the event's row in an info table in scope"""
    return f'(SELECT {expression} FROM {table} WHERE identifier=history_events_identifier)'


def _plain_transfer_sql(event_type: HistoryEventType, text: str) -> str:
    """The text for a row of the given type and its plain transfer subtype when the
    counterparty makes it a plain transfer, per is_plain_transfer. Valid in a
    chain_events_info lookup."""
    if event_type in EXCHANGE_TRANSFER_TYPES:
        return _if(_EXCHANGE_COUNTERPARTIES_SQL, text)
    if event_type == HistoryEventType.TRANSFER:
        return _if('counterparty IS NULL', text)
    return _if(f'counterparty IS NULL OR {_DECODED_EXCHANGE_COUNTERPARTIES_SQL}', text)


def _transfer_type_sql(event_type: HistoryEventType, text: str) -> str:
    """Branch of a CASE on type for a type whose only generated text is the plain transfer"""
    return _case('subtype', {PLAIN_TRANSFER_SUBTYPES[event_type].serialize(): text})


def _kraken_staking_sql() -> str:
    return _if(
        f'location={sql_string_literal(LOCATION_KRAKEN)} AND type={sql_string_literal(HistoryEventType.STAKING.serialize())}',  # noqa: E501
        _case('subtype', {
            HistoryEventSubType.REWARD.serialize(): KRAKEN_STAKING_REWARD_TEMPLATE.to_sql(**_COMMON_FIELDS),  # noqa: E501
            HistoryEventSubType.FEE.serialize(): KRAKEN_STAKING_FEE_TEMPLATE.to_sql(**_COMMON_FIELDS),  # noqa: E501
        }),
    )


def _evm_transfer_sql(event_type: HistoryEventType) -> str:
    """Plain transfer text of the given type. Native assets name only the other side, tokens
    both and NFT transfers have no generated text. Valid in a chain_events_info lookup."""
    outgoing = event_type in OUTGOING_TRANSFER_TYPES
    fields = _COMMON_FIELDS | {
        'verb': sql_string_literal(TRANSFER_VERBS[event_type]),
        'counterparty_or_address': 'COALESCE(counterparty, address)',
        'location_label': 'location_label',
    }
    token_template = TOKEN_TRANSFER_OUT_TEMPLATE if outgoing else TOKEN_TRANSFER_IN_TEMPLATE
    return _plain_transfer_sql(event_type, (
        f'CASE WHEN {_NATIVE_ASSET_SQL} THEN {NATIVE_TRANSFER_TEMPLATE.to_sql(preposition=sql_string_literal("to" if outgoing else "from"), **fields)} '  # noqa: E501
        f"WHEN asset NOT LIKE '%/erc721:%' AND asset NOT LIKE '%/erc1155:%' THEN {token_template.to_sql(**fields)} END"  # noqa: E501
    ))


def _evm_sql() -> str:
    approval_fields = _COMMON_FIELDS | {'owner': 'location_label', 'spender': 'address'}
    gas = "counterparty='gas'"
    fee, none = HistoryEventSubType.FEE.serialize(), HistoryEventSubType.NONE.serialize()
    return _info_lookup('chain_events_info', _case('type', {
        HistoryEventType.SPEND.serialize(): _case('subtype', {
            fee: _if(gas, GAS_TEMPLATE.to_sql(**_COMMON_FIELDS)),
            none: _evm_transfer_sql(HistoryEventType.SPEND),
        }),
        HistoryEventType.RECEIVE.serialize(): _transfer_type_sql(HistoryEventType.RECEIVE, _evm_transfer_sql(HistoryEventType.RECEIVE)),  # noqa: E501
        HistoryEventType.TRANSFER.serialize(): _transfer_type_sql(HistoryEventType.TRANSFER, _evm_transfer_sql(HistoryEventType.TRANSFER)),  # noqa: E501
        HistoryEventType.DEPOSIT.serialize(): _transfer_type_sql(HistoryEventType.DEPOSIT, _evm_transfer_sql(HistoryEventType.DEPOSIT)),  # noqa: E501
        HistoryEventType.WITHDRAWAL.serialize(): _transfer_type_sql(HistoryEventType.WITHDRAWAL, _evm_transfer_sql(HistoryEventType.WITHDRAWAL)),  # noqa: E501
        HistoryEventType.FAIL.serialize(): _case('subtype', {
            fee: _if(gas, FAILED_GAS_TEMPLATE.to_sql(**_COMMON_FIELDS)),
        }),
        HistoryEventType.INFORMATIONAL.serialize(): _case('subtype', {
            HistoryEventSubType.APPROVE.serialize(): _if('counterparty IS NULL', (
                f"CASE WHEN amount='0' THEN {REVOKE_APPROVAL_TEMPLATE.to_sql(**approval_fields)} "
                f'ELSE {APPROVE_TEMPLATE.to_sql(**approval_fields)} END'
            )),
        }),
        HistoryEventType.DEPLOY.serialize(): DEPLOY_TEMPLATE.to_sql(address='address'),
        HistoryEventType.TRANSACTION_TO_SELF.serialize(): _case('subtype', {
            none: (
                f"CASE WHEN amount='0' THEN {NO_VALUE_SELF_TX_TEMPLATE.to_sql()} "
                f'ELSE {SELF_TX_TEMPLATE.to_sql(**_COMMON_FIELDS)} END'
            ),
        }),
    }))


def _solana_transfer_sql(event_type: HistoryEventType) -> str:
    """Plain transfer text of the given type, naming the other side when there is one. Valid
    in a chain_events_info lookup."""
    preposition = sql_string_literal(' to ' if event_type in OUTGOING_TRANSFER_TYPES else ' from ')
    return _plain_transfer_sql(event_type, SOLANA_TRANSFER_TEMPLATE.to_sql(
        verb=sql_string_literal(TRANSFER_VERBS[event_type]),
        suffix=f"COALESCE({preposition} || COALESCE(counterparty, address), '')",
        **_COMMON_FIELDS,
    ))


def _solana_sql() -> str:
    return _info_lookup('chain_events_info', _case('type', {
        HistoryEventType.SPEND.serialize(): _case('subtype', {
            HistoryEventSubType.FEE.serialize(): _if("counterparty='gas'", SOLANA_FEE_TEMPLATE.to_sql(**_COMMON_FIELDS)),  # noqa: E501
            HistoryEventSubType.NONE.serialize(): _solana_transfer_sql(HistoryEventType.SPEND),
        }),
        HistoryEventType.RECEIVE.serialize(): _transfer_type_sql(HistoryEventType.RECEIVE, _solana_transfer_sql(HistoryEventType.RECEIVE)),  # noqa: E501
        HistoryEventType.TRANSFER.serialize(): _transfer_type_sql(HistoryEventType.TRANSFER, _solana_transfer_sql(HistoryEventType.TRANSFER)),  # noqa: E501
        HistoryEventType.DEPOSIT.serialize(): _transfer_type_sql(HistoryEventType.DEPOSIT, _solana_transfer_sql(HistoryEventType.DEPOSIT)),  # noqa: E501
        HistoryEventType.WITHDRAWAL.serialize(): _transfer_type_sql(HistoryEventType.WITHDRAWAL, _solana_transfer_sql(HistoryEventType.WITHDRAWAL)),  # noqa: E501
        HistoryEventType.FAIL.serialize(): _case('subtype', {
            HistoryEventSubType.FEE.serialize(): _if("counterparty='gas'", SOLANA_FAILED_FEE_TEMPLATE.to_sql(**_COMMON_FIELDS)),  # noqa: E501
        }),
    }))


def _swap_sql() -> str:
    return _if(_TRADE_TYPES_SQL, _case('subtype', {
        HistoryEventSubType.SPEND.serialize(): SWAP_SPEND_TEMPLATE.to_sql(**_COMMON_FIELDS),
        HistoryEventSubType.RECEIVE.serialize(): SWAP_RECEIVE_TEMPLATE.to_sql(**_COMMON_FIELDS),
        HistoryEventSubType.FEE.serialize(): SWAP_FEE_TEMPLATE.to_sql(**_COMMON_FIELDS),
    }))


def _asset_movement_sql() -> str:
    return _if(f'type={sql_string_literal(HistoryEventType.EXCHANGE_TRANSFER.serialize())}', _case('subtype', {  # noqa: E501
        HistoryEventSubType.FEE.serialize(): MOVEMENT_FEE_TEMPLATE.to_sql(event_type='type', **_COMMON_FIELDS),  # noqa: E501
        HistoryEventSubType.RECEIVE.serialize(): MOVEMENT_DEPOSIT_TEMPLATE.to_sql(**_COMMON_FIELDS),  # noqa: E501
        HistoryEventSubType.SPEND.serialize(): MOVEMENT_WITHDRAWAL_TEMPLATE.to_sql(**_COMMON_FIELDS),  # noqa: E501
    }))


_STAKING_FIELDS: Final = {
    'amount': 'amount',
    'validator_index': 'validator_index',
    'block_number': 'is_exit_or_blocknumber',
    'fee_recipient': 'location_label',
}


def _eth_withdrawal_sql() -> str:
    return _info_lookup('eth_staking_events_info', f'CASE WHEN is_exit_or_blocknumber=1 THEN {ETH_EXIT_TEMPLATE.to_sql(**_STAKING_FIELDS)} ELSE {ETH_WITHDRAWAL_TEMPLATE.to_sql(**_STAKING_FIELDS)} END')  # noqa: E501


def _eth_block_sql() -> str:
    return _info_lookup('eth_staking_events_info', f"CASE WHEN subtype='{HistoryEventSubType.MEV_REWARD.serialize()}' THEN {ETH_MEV_TEMPLATE.to_sql(**_STAKING_FIELDS)} ELSE {ETH_BLOCK_TEMPLATE.to_sql(**_STAKING_FIELDS)} END")  # noqa: E501


def _eth_deposit_sql() -> str:
    return _info_lookup('eth_staking_events_info', f'CASE WHEN validator_index=-1 THEN {ETH_DEPOSIT_UNKNOWN_VALIDATOR_TEMPLATE.to_sql(**_STAKING_FIELDS)} ELSE {ETH_DEPOSIT_TEMPLATE.to_sql(**_STAKING_FIELDS)} END')  # noqa: E501


# The notes rotki would generate for a history_events row whose notes column is NULL, as an
# SQL expression. Branches are keyed on entry_type first so the per-row cost is a couple of
# integer comparisons for the kinds that have no auto notes. Entry type values are those of
# HistoryBaseEntryType, spelled out since importing it here would be circular.
AUTO_NOTES_SQL: Final = _case('entry_type', {
    1: _kraken_staking_sql(),
    2: _evm_sql(),
    3: _eth_withdrawal_sql(),
    4: _eth_block_sql(),
    5: _eth_deposit_sql(),
    6: _asset_movement_sql(),
    7: _swap_sql(),
    8: _swap_sql(),
    9: _solana_sql(),
    10: _swap_sql(),
})


def _format_evm_transfer_note(
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        counterparty: str | None,
        location: LocationIdentifier,
        location_label: str | None,
        address: str | None,
        asset_id: str,
        symbol: str,
        amount: FVal,
) -> str | None:
    if not is_plain_transfer(event_type, event_subtype, counterparty):
        return None
    if (other := counterparty or address) is None:
        return None
    outgoing = event_type in OUTGOING_TRANSFER_TYPES
    if NATIVE_ASSET_BY_LOCATION.get(location) == asset_id:
        return NATIVE_TRANSFER_TEMPLATE.format(
            verb=TRANSFER_VERBS[event_type],
            amount=amount,
            symbol=symbol,
            preposition='to' if outgoing else 'from',
            counterparty_or_address=other,
        )
    if not is_evm_nft_identifier(asset_id) and location_label is not None:
        template = TOKEN_TRANSFER_OUT_TEMPLATE if outgoing else TOKEN_TRANSFER_IN_TEMPLATE
        return template.format(
            verb=TRANSFER_VERBS[event_type],
            amount=amount,
            symbol=symbol,
            location_label=location_label,
            counterparty_or_address=other,
        )
    return None


def resolve_auto_notes(
        entry_type_value: int,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        counterparty: str | None,
        location: LocationIdentifier,
        location_label: str | None,
        address: str | None,
        asset_id: str,
        symbol: str,
        amount: FVal,
        validator_index: int | None = None,
        is_exit_or_blocknumber: int | None = None,
) -> str | None:
    """Resolve full display auto-notes (including asset `symbol`) from raw DB columns.

    Mirrors `AUTO_NOTES_SQL` / `HistoryBaseEntry.auto_notes` without running correlated SQL
    subqueries or dropping `{symbol}`.
    """
    if entry_type_value == 1:  # HISTORY_EVENT
        if location == LOCATION_KRAKEN and event_type == HistoryEventType.STAKING:
            if event_subtype == HistoryEventSubType.REWARD:
                return KRAKEN_STAKING_REWARD_TEMPLATE.format(amount=amount, symbol=symbol)
            if event_subtype == HistoryEventSubType.FEE:
                return KRAKEN_STAKING_FEE_TEMPLATE.format(amount=amount, symbol=symbol)
        return None

    if entry_type_value == 2:  # EVM_EVENT
        if event_type == HistoryEventType.SPEND:
            if event_subtype == HistoryEventSubType.FEE and counterparty == 'gas':
                return GAS_TEMPLATE.format(amount=amount, symbol=symbol)
            if event_subtype == HistoryEventSubType.NONE:
                return _format_evm_transfer_note(
                    event_type, event_subtype, counterparty, location,
                    location_label, address, asset_id, symbol, amount,
                )
        elif event_type in (
            HistoryEventType.RECEIVE,
            HistoryEventType.TRANSFER,
            HistoryEventType.DEPOSIT,
            HistoryEventType.WITHDRAWAL,
        ):
            if event_subtype == PLAIN_TRANSFER_SUBTYPES[event_type]:
                return _format_evm_transfer_note(
                    event_type, event_subtype, counterparty, location,
                    location_label, address, asset_id, symbol, amount,
                )
        elif (
            event_type == HistoryEventType.FAIL and
            event_subtype == HistoryEventSubType.FEE and
            counterparty == 'gas'
        ):
            return FAILED_GAS_TEMPLATE.format(amount=amount, symbol=symbol)
        elif (
            event_type == HistoryEventType.INFORMATIONAL and
            event_subtype == HistoryEventSubType.APPROVE and
            counterparty is None and
            location_label is not None and
            address is not None
        ):
            if amount == 0:
                return REVOKE_APPROVAL_TEMPLATE.format(
                    symbol=symbol, owner=location_label, spender=address,
                )
            return APPROVE_TEMPLATE.format(
                symbol=symbol, owner=location_label, spender=address, amount=amount,
            )
        elif event_type == HistoryEventType.DEPLOY and address is not None:
            return DEPLOY_TEMPLATE.format(address=address)
        elif (
            event_type == HistoryEventType.TRANSACTION_TO_SELF and
            event_subtype == HistoryEventSubType.NONE
        ):
            if amount == 0:
                return NO_VALUE_SELF_TX_TEMPLATE.format()
            return SELF_TX_TEMPLATE.format(amount=amount, symbol=symbol)
        return None

    if entry_type_value == 3:  # ETH_WITHDRAWAL_EVENT
        if validator_index is None:
            return None
        if is_exit_or_blocknumber == 1:
            return ETH_EXIT_TEMPLATE.format(validator_index=validator_index, amount=amount)
        return ETH_WITHDRAWAL_TEMPLATE.format(validator_index=validator_index, amount=amount)

    if entry_type_value == 4:  # ETH_BLOCK_EVENT
        if validator_index is None or is_exit_or_blocknumber is None or location_label is None:
            return None
        template = (
            ETH_MEV_TEMPLATE
            if event_subtype == HistoryEventSubType.MEV_REWARD
            else ETH_BLOCK_TEMPLATE
        )
        return template.format(
            validator_index=validator_index,
            block_number=is_exit_or_blocknumber,
            amount=amount,
            fee_recipient=location_label,
        )

    if entry_type_value == 5:  # ETH_DEPOSIT_EVENT
        if validator_index == -1:
            return ETH_DEPOSIT_UNKNOWN_VALIDATOR_TEMPLATE.format(amount=amount)
        if validator_index is not None:
            return ETH_DEPOSIT_TEMPLATE.format(amount=amount, validator_index=validator_index)
        return None

    if entry_type_value == 6:  # ASSET_MOVEMENT_EVENT
        if event_type == HistoryEventType.EXCHANGE_TRANSFER:
            loc_name = (
                get_formatted_location_name(location)
                if location in LOCATION_DETAILS
                else str(location)
            )
            if event_subtype == HistoryEventSubType.FEE:
                return MOVEMENT_FEE_TEMPLATE.format(
                    amount=amount, symbol=symbol, location=loc_name,
                    event_type=event_type.serialize(),
                )
            if event_subtype == HistoryEventSubType.RECEIVE:
                return MOVEMENT_DEPOSIT_TEMPLATE.format(
                    amount=amount, symbol=symbol, location=loc_name,
                )
            if event_subtype == HistoryEventSubType.SPEND:
                return MOVEMENT_WITHDRAWAL_TEMPLATE.format(
                    amount=amount, symbol=symbol, location=loc_name,
                )
        return None

    if entry_type_value in (7, 8, 10):  # SWAP_EVENT, EVM_SWAP_EVENT, SOLANA_SWAP_EVENT
        if event_type in (HistoryEventType.TRADE, HistoryEventType.MULTI_TRADE):
            loc_name = (
                get_formatted_location_name(location)
                if location in LOCATION_DETAILS
                else str(location)
            )
            if event_subtype == HistoryEventSubType.SPEND:
                return SWAP_SPEND_TEMPLATE.format(amount=amount, symbol=symbol, location=loc_name)
            if event_subtype == HistoryEventSubType.RECEIVE:
                return SWAP_RECEIVE_TEMPLATE.format(
                    amount=amount, symbol=symbol, location=loc_name,
                )
            if event_subtype == HistoryEventSubType.FEE:
                return SWAP_FEE_TEMPLATE.format(amount=amount, symbol=symbol, location=loc_name)
        return None

    if entry_type_value == 9:  # SOLANA_EVENT
        if event_subtype == HistoryEventSubType.FEE and counterparty == 'gas':
            if event_type == HistoryEventType.SPEND:
                return SOLANA_FEE_TEMPLATE.format(amount=amount, symbol=symbol)
            if event_type == HistoryEventType.FAIL:
                return SOLANA_FAILED_FEE_TEMPLATE.format(amount=amount, symbol=symbol)
        if (
            event_type in TRANSFER_VERBS and
            is_plain_transfer(event_type, event_subtype, counterparty)
        ):
            other = counterparty or address
            preposition = ' to ' if event_type in OUTGOING_TRANSFER_TYPES else ' from '
            suffix = f'{preposition}{other}' if other is not None else ''
            return SOLANA_TRANSFER_TEMPLATE.format(
                verb=TRANSFER_VERBS[event_type],
                amount=amount,
                symbol=symbol,
                suffix=suffix,
            )
    return None
