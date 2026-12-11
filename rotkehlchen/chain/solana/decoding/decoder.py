import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    get_or_create_solana_token,
    token_normalized_value,
)
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.decoding.decoder import TransactionDecoder
from rotkehlchen.chain.decoding.types import DecodingRulesBase
from rotkehlchen.chain.decoding.utils import decode_safely
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.chain.solana.types import (
    SolanaInstruction,
    SolanaTransaction,
)
from rotkehlchen.chain.solana.utils import deserialize_token_account, lamports_to_sol
from rotkehlchen.constants.assets import A_SOL, A_WSOL
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.filtering import (
    SolanaEventFilterQuery,
    SolanaTransactionsNotDecodedFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.errors.misc import ModuleLoadingError, NotSPLConformant, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.solana_swap import SolanaSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_SOLANA,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_solana_pubkey
from rotkehlchen.types import SolanaAddress, SupportedBlockchain
from rotkehlchen.utils.misc import bytes_to_solana_address

from .constants import (
    NATIVE_TRANSFER_DISCRIMINATOR,
    SPL_TOKEN_BURN_DISCRIMINATOR,
    SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT2_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT3_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
    SPL_TOKEN_MINT_TO_DISCRIMINATOR,
    SPL_TOKEN_PROGRAM,
    SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR,
    SPL_TOKEN_TRANSFER_CHECKED_DISCRIMINATORS,
    SPL_TOKEN_TRANSFER_DISCRIMINATOR,
    SYSTEM_PROGRAM,
    TOKEN_2022_PROGRAM,
)
from .interfaces import SolanaDecoderInterface
from .structures import (
    SolanaDecoderContext,
    SolanaDecodingOutput,
    SolanaEventDecoderContext,
)
from .tools import SolanaDecoderTools

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
    from rotkehlchen.chain.solana.transactions import SolanaTransactions
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.fval import FVal
    from rotkehlchen.premium.premium import Premium

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=True)
class SolanaDecodingRules(DecodingRulesBase):
    program_id_mappings: dict[SolanaAddress, tuple[Any, ...]]
    transfer_address_mappings: dict[SolanaAddress, tuple[Any, ...]]
    all_counterparties: set[CounterpartyDetails]

    def __add__(self, other: SolanaDecodingRules) -> SolanaDecodingRules:
        if not isinstance(other, SolanaDecodingRules):
            raise TypeError(
                f'Can only add SolanaDecodingRules to SolanaDecodingRules. Got {type(other)}',
            )

        return SolanaDecodingRules(
            program_id_mappings=self.program_id_mappings | other.program_id_mappings,
            transfer_address_mappings=self.transfer_address_mappings | other.transfer_address_mappings,  # noqa: E501
            all_counterparties=self.all_counterparties | other.all_counterparties,
        )


class SolanaTransactionDecoder(TransactionDecoder[SolanaTransaction, SolanaDecodingRules, SolanaDecoderInterface, Signature, SolanaEvent, SolanaTransaction, SolanaDecoderTools, DBSolanaTx, SolanaEventFilterQuery, SolanaTransactionsNotDecodedFilterQuery]):  # noqa: E501

    def __init__(
            self,
            database: DBHandler,
            node_inquirer: SolanaInquirer,
            transactions: SolanaTransactions,
            base_tools: SolanaDecoderTools,
            premium: Premium | None = None,
    ):
        self.node_inquirer = node_inquirer
        self.transactions = transactions
        self.dbevents = DBHistoryEvents(database)
        super().__init__(
            database=database,
            dbtx=DBSolanaTx(database),
            tx_mappings_table='solana_tx_mappings',
            chain_name=SupportedBlockchain.SOLANA.name.lower(),
            value_asset=A_SOL.resolve_to_asset_with_oracles(),
            rules=SolanaDecodingRules(
                program_id_mappings={},
                transfer_address_mappings={},
                all_counterparties=set(),
            ),
            premium=premium,
            base_tools=base_tools,
            misc_counterparties=[],
            possible_decoding_exceptions=(),
        )

    def _add_builtin_decoders(self, rules: SolanaDecodingRules) -> None:
        """No-op for solana. All decoders are loaded dynamically."""

    def _add_single_decoder(
            self,
            class_name: str,
            decoder_class: type[SolanaDecoderInterface],
            rules: SolanaDecodingRules,
    ) -> None:
        """Initialize a single decoder, add it to the set of decoders to use
        and append its rules to the passed rules
        """
        if class_name in self.decoders:
            raise ModuleLoadingError(f'{self.chain_name} decoder with name {class_name} already loaded')  # noqa: E501

        self.decoders[class_name] = (decoder := decoder_class(
            node_inquirer=self.node_inquirer,
            base_tools=self.base,
            msg_aggregator=self.msg_aggregator,
        ))
        new_program_id_mappings = decoder.addresses_to_decoders()
        new_transfer_address_mappings = decoder.transfer_addresses_to_decoders()

        if __debug__:  # sanity checks for now only in debug as decoders are constant
            self.assert_keys_are_unique(
                new_struct=new_program_id_mappings,
                main_struct=rules.program_id_mappings,
                class_name=class_name,
                type_name='address_mappings',
            )
            self.assert_keys_are_unique(
                new_struct=new_transfer_address_mappings,
                main_struct=rules.transfer_address_mappings,
                class_name=class_name,
                type_name='transfer_address_mappings',
            )

        rules.program_id_mappings.update(new_program_id_mappings)
        rules.transfer_address_mappings.update(new_transfer_address_mappings)
        rules.all_counterparties.update(decoder.counterparties())

    @staticmethod
    def _load_default_decoding_rules() -> SolanaDecodingRules:
        return SolanaDecodingRules(
            program_id_mappings={},
            transfer_address_mappings={},
            all_counterparties=set(),
        )

    def _get_tx_not_decoded_filter_query(
            self,
            limit: int | None,
            retry_deferred: bool = False,  # pylint: disable=unused-argument  # nothing is deferred
    ) -> SolanaTransactionsNotDecodedFilterQuery:
        return SolanaTransactionsNotDecodedFilterQuery.make(limit=limit)

    def _prepare_retry_of_deferred(self) -> None:
        """Nothing is deferred in solana"""

    def _load_transaction_context(
            self,
            cursor: DBCursor,
            tx_hash: Signature,
    ) -> SolanaTransaction:
        return self.transactions.get_or_create_transaction(signature=tx_hash)

    def _decode_transaction_from_context(
            self,
            context: SolanaTransaction,
            ignore_cache: bool,
            delete_customized: bool,
            write_buffer: list[tuple[list[SolanaEvent], str, int]] | None = None,
    ) -> tuple[list[SolanaEvent], bool, set[str] | None]:
        if (events := self._maybe_load_or_purge_events_from_db(
            transaction=context,
            tx_ref=context.signature,
            location=LOCATION_SOLANA,
            ignore_cache=ignore_cache,
            delete_customized=delete_customized,
        )) is not None:
            return events, False, None

        return self._decode_transaction(transaction=context, write_buffer=write_buffer)

    def _make_event_filter_query(self, tx_ref: Signature) -> SolanaEventFilterQuery:
        return SolanaEventFilterQuery.make(signatures=[tx_ref])

    def _calculate_fees(self, tx: SolanaTransaction) -> FVal:
        return lamports_to_sol(tx.fee)

    def _maybe_decode_fee_event(self, transaction: SolanaTransaction) -> SolanaEvent | None:
        """Decode the fee event for the given transaction.
        Returns the fee event or None if the fee is zero or the fee payer is not tracked.
        """
        if transaction.fee == ZERO or not self.base.is_tracked(fee_payer := transaction.account_keys[0]):  # noqa: E501
            return None

        return self.base.make_event_next_index(  # notes are generated, see SolanaEvent.auto_notes
            tx_ref=transaction.signature,
            timestamp=transaction.block_time,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_SOL,
            amount=lamports_to_sol(transaction.fee),
            location_label=fee_payer,
            counterparty=CPT_GAS,
        )

    @staticmethod
    def _identify_token_transfer(
            instruction: SolanaInstruction,
            transaction_signature: Signature,
    ) -> tuple[SolanaAddress | None, SolanaAddress | None] | None:
        """Identify token transfer instruction and extract their token account addresses.
        Returns a tuple containing the source and destination token account addresses. In the case
        of a mint or burn one of the addresses will be None.
        """
        if not (
            instruction.program_id in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM) and
            (discriminator := instruction.data[:1]) in (
                SPL_TOKEN_TRANSFER_DISCRIMINATOR,
                SPL_TOKEN_MINT_TO_DISCRIMINATOR,
                SPL_TOKEN_BURN_DISCRIMINATOR,
                *SPL_TOKEN_TRANSFER_CHECKED_DISCRIMINATORS,
            ) and
            len(instruction.data) > 0
        ):
            return None

        minimum_accounts, to_token_account_idx = 3, 1
        if discriminator in SPL_TOKEN_TRANSFER_CHECKED_DISCRIMINATORS:
            minimum_accounts, to_token_account_idx = 4, 2

        if len(instruction.accounts) < minimum_accounts:
            log.error(
                f'Skipping SPL token transfer in {transaction_signature}, '
                f'expected at least {minimum_accounts} accounts but found {len(instruction.accounts)}',  # noqa: E501
            )
            return None

        return (
            None if discriminator == SPL_TOKEN_MINT_TO_DISCRIMINATOR
            else instruction.accounts[0]
        ), (
            None if discriminator == SPL_TOKEN_BURN_DISCRIMINATOR
            else instruction.accounts[to_token_account_idx]
        )

    def _fetch_token_accounts_owners(
            self,
            token_accounts: list[SolanaAddress],
    ) -> dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]]:
        """Fetch token account owners and mint addresses from cache or RPC calls as fallback.

        In Solana, tokens are held in Associated Token Accounts (ATAs) rather than directly
        by user wallets. Each token account contains metadata about:
        - The owner (the wallet address that controls this token account)
        - The mint (the token contract address)

        This function takes pairs of token accounts (typically from/to in transfers) and
        retrieves the (owner, mint) information for each unique token account. It first
        tries to get this data from the local cache to avoid RPC calls, and
        only queries the Solana RPC for accounts not found in cache.

        May raise:
        - RemoteError
        - DeserializationError
        """
        result = {}
        accounts_needing_rpc = set()
        with self.database.conn.read_ctx() as cursor:
            for token_account in token_accounts:
                if (cached_owner_mint := self.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.SOLANA_TOKEN_ACCOUNT,
                    address=token_account,
                )) is not None:
                    result[token_account] = cached_owner_mint
                else:
                    accounts_needing_rpc.add(deserialize_solana_pubkey(token_account))

        if len(accounts_needing_rpc) > 0:  # fallback to RPC calls for uncached accounts
            token_cache_data = []
            for account_addr, account_info in self.node_inquirer.get_raw_accounts_info(list(accounts_needing_rpc)).items():  # noqa: E501
                token_account_info = deserialize_token_account(account_info.data)
                result[(token_account := account_addr)] = (owner_mint_info := (
                    token_account_info.owner,
                    token_account_info.mint,
                ))
                token_cache_data.append((
                    DBCacheDynamic.SOLANA_TOKEN_ACCOUNT.get_db_key(address=token_account),
                    ','.join(owner_mint_info),
                ))

            with self.database.conn.write_ctx() as write_cursor:
                write_cursor.executemany(
                    'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
                    token_cache_data,
                )

        return result

    def _maybe_decode_token_transfer(
            self,
            transaction: SolanaTransaction,
            instruction: SolanaInstruction,
            token_accounts: tuple[SolanaAddress | None, SolanaAddress | None],
            token_accounts_with_owners: dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]],
    ) -> SolanaEvent | None:
        """Decode transfer-like spl token instructions (spl-token and token-2022).
        It supports:
            - Transfer
            - TransferChecked
            - TransferCheckedWithFee
            - MintTo
            - Burn

        Both token programs share identical instruction layout, so we can safely extract
        fields from known offsets. The instruction program and type are verified in
        _identify_token_transfer() before this function is called, ensuring the data
        structure matches the documented layout.

        Reference:
         * https://github.com/solana-program/token/blob/main/interface/src/instruction.rs
         * https://github.com/solana-program/token-2022/blob/main/interface/src/instruction.rs
        """
        if (raw_amount := int.from_bytes(instruction.data[1:9], 'little')) == ZERO:
            return None

        try:
            owners: list[SolanaAddress | None] = []
            actual_token_account_for_mint = None
            for token_address in token_accounts:
                if token_address is None:
                    owners.append(None)
                    continue

                if (account_data := token_accounts_with_owners.get(token_address)) is None:
                    log.error(f'Failed to find owner data for SPL token account {token_address} in transaction {transaction.signature}')  # noqa: E501
                    return None

                owners.append(account_data[0])
                actual_token_account_for_mint = token_address

            if actual_token_account_for_mint is None:
                log.error(
                    'Encountered a token transfer with no actual from/to token account in '
                    f'transaction {transaction.signature}. Should not happen.',
                )
                return None

            # mint_address is guaranteed to exist since we checked
            # all token_accounts exist in token_accounts_with_owners above
            mint_address = token_accounts_with_owners[actual_token_account_for_mint][1]
        except (DeserializationError, RemoteError) as e:
            log.error(
                f'Failed to fetch SPL token account owners for ({token_accounts}) in '
                f'transaction {transaction.signature} due to {e}',
            )
            return None

        try:
            spl_token = get_or_create_solana_token(
                userdb=self.database,
                address=mint_address,
                solana_inquirer=self.node_inquirer,
                encounter=TokenEncounterInfo(tx_ref=transaction.signature),
            )
        except NotSPLConformant as e:
            log.error(
                f'Failed to load SPL token {mint_address} in transaction '
                f'{transaction.signature} due to {e}',
            )
            return None

        return self._compose_transfer_event(
            transaction=transaction,
            amount=token_normalized_value(
                token_amount=raw_amount,
                token=spl_token,
            ),
            asset=spl_token,
            from_address=owners[0],
            to_address=owners[1],
            instruction=instruction,
        )

    def _maybe_decode_native_transfer(
            self,
            transaction: SolanaTransaction,
            instruction: SolanaInstruction,
    ) -> SolanaEvent | None:
        """Decode native SOL transfers."""
        if instruction.program_id != SYSTEM_PROGRAM or instruction.data[:4] != NATIVE_TRANSFER_DISCRIMINATOR:  # noqa: E501
            return None

        if (account_len := len(instruction.accounts)) < 2:
            log.error(
                f'Encountered a native transfer instruction in {transaction} '
                f'with {account_len} accounts. Expected 2. Skipping.',
            )
            return None

        if (raw_amount := int.from_bytes(instruction.data[4:12], byteorder='little')) == ZERO:
            return None

        return self._compose_transfer_event(
            transaction=transaction,
            amount=lamports_to_sol(raw_amount),
            asset=A_SOL,
            from_address=instruction.accounts[0],
            to_address=instruction.accounts[1],
            instruction=instruction,
        )

    def _maybe_get_token_account_initialization(
            self,
            transaction: SolanaTransaction,
            instruction: SolanaInstruction,
    ) -> tuple[SolanaAddress, SolanaAddress, SolanaAddress] | None:
        """Decode an SPL token account initialization instruction (`InitializeAccount`,
        `InitializeAccount2`, or `InitializeAccount3`).
        Returns a tuple containing the token account address, the owner address, and the mint.
        """
        if instruction.program_id not in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            return None

        if (discriminator := instruction.data[:1]) == SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR:
            if (account_len := len(instruction.accounts)) < 3:
                log.error(
                    'Encountered an SPL token account init instruction in %s '
                    'with %s accounts. Expected 3. Skipping.',
                    transaction,
                    account_len,
                )
                return None

            return (
                instruction.accounts[0],  # token account address
                instruction.accounts[2],  # account owner address
                instruction.accounts[1],  # token mint address
            )

        if discriminator in (
            SPL_TOKEN_INITIALIZE_ACCOUNT2_DISCRIMINATOR,
            SPL_TOKEN_INITIALIZE_ACCOUNT3_DISCRIMINATOR,
        ):
            if (account_len := len(instruction.accounts)) < 2 or len(instruction.data) < 33:
                log.error(
                    'Encountered an SPL token account init instruction in %s '
                    'with %s accounts and %s bytes. Skipping.',
                    transaction,
                    account_len,
                    len(instruction.data),
                )
                return None

            return (
                instruction.accounts[0],  # token account address
                bytes_to_solana_address(instruction.data[1:33]),  # account owner address
                instruction.accounts[1],  # token mint address
            )

        return None

    def _compose_transfer_event(
            self,
            amount: FVal,
            asset: Asset,
            from_address: SolanaAddress | None,
            to_address: SolanaAddress | None,
            transaction: SolanaTransaction,
            instruction: SolanaInstruction,
    ) -> SolanaEvent | None:
        if (direction_result := self.base.decode_direction(
                from_address=from_address,
                to_address=to_address,
        )) is None:
            return None

        event_type, event_subtype, location_label, address, counterparty, _ = direction_result
        event = self.base.make_event_from_instruction(
            instruction=instruction,
            tx_ref=transaction.signature,
            timestamp=transaction.block_time,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=amount,
            location_label=location_label,
            counterparty=counterparty,
            address=address,
        )
        event.notes = event.auto_notes()  # set so that protocol decoders can extend them
        return event

    def _decode_basic_events(
            self,
            transaction: SolanaTransaction,
    ) -> tuple[
        list[SolanaEvent],
        list[SolanaEvent],
        list[SolanaInstruction],
        dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]],
    ]:
        """Decode the basic events (fee, transfers, etc.) for the given transaction.
        Returns a tuple containing the list of decoded events, the list of transfer events,
        and the list of instructions that have not been decoded yet.
        """
        events: list[SolanaEvent] = []
        transfer_events: list[SolanaEvent] = []
        if (fee_event := self._maybe_decode_fee_event(transaction=transaction)) is not None:
            events.append(fee_event)

        token_accounts_with_owners: dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]] = {}
        transfers_and_token_accounts = []
        token_account_list: list[SolanaAddress | None] = []
        # Decode basic transfer instructions so that the more complex decoding that runs later
        # can simply modify the already decoded transfer events.
        undecoded_instructions = []
        for instruction in transaction.instructions:
            if (native_transfer_event := self._maybe_decode_native_transfer(
                transaction=transaction,
                instruction=instruction,
            )) is not None:
                events.append(native_transfer_event)
                transfer_events.append(native_transfer_event)
            elif (token_accounts := self._identify_token_transfer(
                instruction=instruction,
                transaction_signature=transaction.signature,
            )) is not None:
                token_account_list.extend(token_accounts)
                transfers_and_token_accounts.append((instruction, token_accounts))
            elif (account_initialization_result := self._maybe_get_token_account_initialization(
                transaction=transaction,
                instruction=instruction,
            )) is not None:
                ata_address, owner_address, mint_address = account_initialization_result
                token_accounts_with_owners[ata_address] = (owner_address, mint_address)
            else:
                if (
                    instruction.program_id == SPL_TOKEN_PROGRAM and
                    len(instruction.accounts) > 0 and (
                        instruction.data == SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR or (
                            instruction.data == SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR and
                            len(instruction.accounts) >= 3
                        )
                    )
                ):
                    token_account_list.append(instruction.accounts[0])
                undecoded_instructions.append(instruction)

        try:
            token_accounts_with_owners.update(self._fetch_token_accounts_owners(
                token_accounts=[
                    x for x in token_account_list
                    if x is not None and x not in token_accounts_with_owners
                ],
            ))
        except (DeserializationError, RemoteError) as e:
            log.error(f'Failed to fetch token account owners for transaction {transaction.signature} due to {e}')  # noqa: E501
            # Add all token transfer instructions to undecoded since we can't process them
            undecoded_instructions.extend(instruction for instruction, _ in transfers_and_token_accounts)  # noqa: E501
            return events, transfer_events, undecoded_instructions, token_accounts_with_owners

        for instruction, token_accounts in transfers_and_token_accounts:
            if (transfer_event := self._maybe_decode_token_transfer(
                transaction=transaction,
                instruction=instruction,
                token_accounts=token_accounts,
                token_accounts_with_owners=token_accounts_with_owners,
            )) is not None:
                events.append(transfer_event)
                transfer_events.append(transfer_event)

            undecoded_instructions.append(instruction)

        return events, transfer_events, undecoded_instructions, token_accounts_with_owners

    def _decode_transaction(
            self,
            transaction: SolanaTransaction,
            write_buffer: list[tuple[list[SolanaEvent], str, int]] | None = None,
    ) -> tuple[list[SolanaEvent], bool, set[str] | None]:
        """Decodes a solana transaction and saves the result in the DB.
        If write_buffer is given the DB write is deferred into it instead.
        Returns
        - the list of decoded events
        - a flag which is True if balances refresh is needed
        - A list of decoders to reload or None if no need
        """
        log.debug(f'Starting decoding of solana transaction {transaction.signature!s}')

        with self.database.conn.write_ctx() as write_cursor:
            tx_id = transaction.get_or_query_db_id(write_cursor)

        if len(transaction.account_keys) == 0 or len(transaction.instructions) == 0:
            log.warning(
                f'Solana transaction {transaction.signature!s} '
                f'has empty instructions or accounts. Ignoring this transaction.',
            )
            self._write_new_tx_events_to_the_db(
                events=[],  # marks the tx as decoded and adds to the ignored action ids since there are no events.  # noqa: E501
                action_id=str(transaction.signature),
                db_id=tx_id,
                write_buffer=write_buffer,
            )
            return [], False, None

        self.base.reset_sequence_counter(tx_data=transaction)
        self.base.event_instructions.clear()
        events, transfer_events, undecoded_instructions, ata_data = self._decode_basic_events(
            transaction=transaction,
        )
        refresh_balances, reload_decoders, process_swaps = False, set(), False
        for item_list, get_mapping, create_context in ((
            transfer_events,
            lambda event: self.rules.transfer_address_mappings.get(event.address),
            lambda event: SolanaEventDecoderContext(event=event, transaction=transaction, decoded_events=events, ata_data=ata_data),  # noqa: E501
        ), (
            undecoded_instructions,
            lambda instruction: self.rules.program_id_mappings.get(instruction.program_id),
            lambda instruction: SolanaDecoderContext(instruction=instruction, transaction=transaction, decoded_events=events, ata_data=ata_data),  # noqa: E501
        )):
            for item in item_list:
                if (mapping_result := get_mapping(item)) is None:  # type: ignore[no-untyped-call]
                    continue

                context = create_context(item)
                method, *args = mapping_result
                decoding_output: SolanaDecodingOutput
                decoding_output, err = decode_safely(  # can't used named arguments with *args
                    self.possible_decoding_exceptions,
                    self.msg_aggregator,
                    SupportedBlockchain.SOLANA,
                    method,
                    str(context.transaction.signature),
                    *(context, *args),
                )
                if err:
                    continue

                if decoding_output.refresh_balances:
                    refresh_balances = True
                if decoding_output.reload_decoders is not None:
                    reload_decoders.update(decoding_output.reload_decoders)
                if decoding_output.events is not None:
                    events.extend(decoding_output.events)
                if decoding_output.process_swaps:
                    process_swaps = True

        events = self._reconcile_wsol_wrapping(
            transaction=transaction,
            events=events,
            ata_data=ata_data,
        )

        # the events list may not be properly ordered after decoding
        events = sorted(events, key=lambda x: x.sequence_index, reverse=False)
        if process_swaps:
            events = self._process_swaps(transaction=transaction, decoded_events=events)

        self._write_new_tx_events_to_the_db(
            events=events,
            action_id=str(transaction.signature),
            db_id=tx_id,
            write_buffer=write_buffer,
        )
        return events, refresh_balances, (reload_decoders if len(reload_decoders) > 0 else None)

    def _get_pre_wsol_balances(
            self,
            transaction: SolanaTransaction,
    ) -> dict[SolanaAddress, int]:
        """Return pre-transaction WSOL ATA lamport balances for `transaction`.

        Uses in-memory RPC metadata when present, then the DB dynamic cache, and falls back to
        fetching the transaction once from RPC for legacy DB rows saved without cached balances.

        May raise:
        - RemoteError
        - DeserializationError
        """
        if transaction.pre_wsol_balances is not None:
            return transaction.pre_wsol_balances

        sig_str = str(transaction.signature)
        with self.database.conn.read_ctx() as cursor:
            if (cached := self.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_TX_PRE_WSOL_BALANCES,
                signature=sig_str,
            )) is not None:
                return cached

        fetched_tx, _ = self.node_inquirer.get_transaction_for_signature(transaction.signature)
        pre_balances = fetched_tx.pre_wsol_balances or {}
        with self.database.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
                (
                    DBCacheDynamic.SOLANA_TX_PRE_WSOL_BALANCES.get_db_key(signature=sig_str),
                    json.dumps(pre_balances),
                ),
            )
        return pre_balances

    def _reconcile_wsol_wrapping(
            self,
            transaction: SolanaTransaction,
            events: list[SolanaEvent],
            ata_data: dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]],
    ) -> list[SolanaEvent]:
        """Represent on-chain WSOL wrap (SyncNative) and unwrap (CloseAccount) operations.

        Preserves the actual on-chain WSOL transfers without rewriting them to native SOL and
        adds the missing wrap/unwrap legs:
        - ``SyncNative`` on a tracked WSOL ATA with native SOL funding transfers converts each
          funding transfer into ``DEPOSIT / DEPOSIT_FOR_WRAPPED`` (SOL) followed immediately by
          ``RECEIVE / RECEIVE_WRAPPED`` (WSOL).
        - ``CloseAccount`` on a tracked WSOL ATA returning lamports to its owner unwraps the
          remaining WSOL balance (``opening + funded + received - spent > 0``) via
          ``SPEND / RETURN_WRAPPED`` (WSOL) followed by ``WITHDRAWAL / REDEEM_WRAPPED`` (SOL).
        """
        sync_native_atas: set[SolanaAddress] = set()
        closed_wsol_atas: set[SolanaAddress] = set()
        initialized_wsol_atas: set[SolanaAddress] = set()
        for instruction in transaction.instructions:
            if instruction.program_id != SPL_TOKEN_PROGRAM or len(instruction.accounts) == 0:
                continue

            ata_address = instruction.accounts[0]
            if (
                (owner_mint := ata_data.get(ata_address)) is None or
                not self.base.is_tracked(owner_mint[0]) or
                owner_mint[1] not in A_WSOL.identifier
            ):
                continue

            if instruction.data == SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR:
                sync_native_atas.add(ata_address)
            elif (
                instruction.data == SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR and
                len(instruction.accounts) >= 3 and
                instruction.accounts[1] == owner_mint[0]
            ):
                closed_wsol_atas.add(ata_address)
            elif instruction.data[:1] in (
                SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
                SPL_TOKEN_INITIALIZE_ACCOUNT2_DISCRIMINATOR,
                SPL_TOKEN_INITIALIZE_ACCOUNT3_DISCRIMINATOR,
            ):
                initialized_wsol_atas.add(ata_address)

        wsol_atas = sync_native_atas | closed_wsol_atas
        if len(wsol_atas) == 0:
            return events

        pre_wsol_balances: dict[SolanaAddress, int] = (
            self._get_pre_wsol_balances(transaction)
            if any(ata not in initialized_wsol_atas for ata in closed_wsol_atas)
            else {}
        )

        # Sort by sequence_index first so inserting wrap/unwrap legs preserves chronological order.
        events = sorted(events, key=lambda x: x.sequence_index)
        inserted_after: defaultdict[int, list[SolanaEvent]] = defaultdict(list)
        trailing_events: list[SolanaEvent] = []
        for wsol_ata in wsol_atas:
            owner = ata_data[wsol_ata][0]
            sol_fundings: list[tuple[int, SolanaEvent]] = []
            total_wsol_received = ZERO
            total_wsol_spent = ZERO
            last_ata_event_idx: int | None = None
            for idx, event in enumerate(events):
                if event.location_label != owner:
                    continue

                if (
                    event.counterparty is None and
                    event.event_subtype == HistoryEventSubType.NONE and
                    event.asset == A_SOL and
                    event.event_type == HistoryEventType.SPEND and
                    event.address == wsol_ata
                ):
                    sol_fundings.append((idx, event))
                    last_ata_event_idx = idx
                elif (
                    event.asset == A_WSOL and
                    (ix := self.base.event_instructions.get(event)) is not None and
                    wsol_ata in ix.accounts
                ):
                    if event.event_type == HistoryEventType.SPEND:
                        total_wsol_spent += event.amount
                        last_ata_event_idx = idx
                    elif event.event_type == HistoryEventType.RECEIVE:
                        total_wsol_received += event.amount
                        last_ata_event_idx = idx

            total_wsol_funded = ZERO
            if wsol_ata in sync_native_atas and len(sol_fundings) > 0:
                for funding_idx, event in sol_fundings:
                    total_wsol_funded += event.amount
                    event.event_type = HistoryEventType.DEPOSIT
                    event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                    event.notes = f'Wrap {event.amount} SOL into WSOL'
                    inserted_after[funding_idx].append(self.base.make_event_next_index(
                        tx_ref=transaction.signature,
                        timestamp=transaction.block_time,
                        event_type=HistoryEventType.RECEIVE,
                        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                        asset=A_WSOL,
                        amount=event.amount,
                        location_label=owner,
                        address=wsol_ata,
                        notes=f'Receive {event.amount} WSOL from wrapping SOL',
                    ))

            opening_wsol = (
                ZERO if wsol_ata in initialized_wsol_atas
                else lamports_to_sol(pre_wsol_balances.get(wsol_ata, 0))
            )
            if (
                wsol_ata in closed_wsol_atas and
                (unwrapped_amount := opening_wsol + total_wsol_funded + total_wsol_received - total_wsol_spent) > ZERO  # noqa: E501
            ):
                unwrap_pair = [
                    self.base.make_event_next_index(
                        tx_ref=transaction.signature,
                        timestamp=transaction.block_time,
                        event_type=HistoryEventType.SPEND,
                        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
                        asset=A_WSOL,
                        amount=unwrapped_amount,
                        location_label=owner,
                        address=wsol_ata,
                        notes=f'Unwrap {unwrapped_amount} WSOL into SOL',
                    ),
                    self.base.make_event_next_index(
                        tx_ref=transaction.signature,
                        timestamp=transaction.block_time,
                        event_type=HistoryEventType.WITHDRAWAL,
                        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
                        asset=A_SOL,
                        amount=unwrapped_amount,
                        location_label=owner,
                        address=wsol_ata,
                        notes=f'Receive {unwrapped_amount} SOL from unwrapping WSOL',
                    ),
                ]
                if last_ata_event_idx is not None:
                    inserted_after[last_ata_event_idx].extend(unwrap_pair)
                else:
                    trailing_events.extend(unwrap_pair)

        if len(inserted_after) == 0 and len(trailing_events) == 0:
            return events

        reconciled: list[SolanaEvent] = []
        for idx, event in enumerate(events):
            reconciled.append(event)
            if (added := inserted_after.get(idx)) is not None:
                reconciled.extend(added)
        reconciled.extend(trailing_events)

        for seq_idx, event in enumerate(reconciled):
            event.sequence_index = seq_idx

        return reconciled

    def _create_swap_event(
            self,
            trade_event: SolanaEvent,
            spend_event: SolanaEvent,
            sequence_index: int,
            event_type: HistoryEventType,
    ) -> SolanaEvent:
        """Creates a SolanaSwapEvent from trade event data."""
        return SolanaSwapEvent(
            tx_ref=trade_event.tx_ref,
            sequence_index=sequence_index,
            timestamp=trade_event.timestamp,
            event_type=event_type,  # type: ignore[arg-type]  # will be TRADE or MULTI_TRADE
            event_subtype=trade_event.event_subtype,  # type: ignore[arg-type]  # will be SPEND, RECEIVE, or FEE
            asset=trade_event.asset,
            amount=trade_event.amount,
            notes=trade_event.notes,
            extra_data=trade_event.extra_data,
            location_label=trade_event.location_label if trade_event.location_label is not None else spend_event.location_label,  # noqa: E501
            counterparty=spend_event.counterparty,
            address=spend_event.address,
        )
