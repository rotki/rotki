import logging
from typing import TYPE_CHECKING, Any

from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    asset_normalized_value,
    get_evm_token,
    get_or_create_evm_token,
    token_normalized_value,
)
from rotkehlchen.chain.decoding.tools import BaseDecoderTools
from rotkehlchen.chain.evm.constants import ETH_SPECIAL_ADDRESS, ZERO_ADDRESS
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.db.constants import EVM_ACCOUNTS_DETAILS_NFT_CUTOFF
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    ChecksumEvmAddress,
    EvmTransaction,
    EVMTxHash,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import bytes_to_address, ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.assets.asset import Asset, CryptoAsset, EvmToken
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer, EvmNodeInquirerWithProxies
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class BaseEvmDecoderTools(BaseDecoderTools[EvmTxReceipt, ChecksumEvmAddress, EVMTxHash, EvmEvent]):
    """A class that keeps a common state and offers some common decoding functionality"""

    def __init__(
            self,
            database: DBHandler,
            evm_inquirer: EvmNodeInquirer,
            is_non_conformant_erc721_fn: Callable[[ChecksumEvmAddress], bool],
            address_is_exchange_fn: Callable[[ChecksumEvmAddress], str | None],
            exceptions_mappings: dict[str, Asset] | None = None,
    ) -> None:
        """
        `exceptions_mappings` is introduced to handle the monerium exceptions. It maps the v1
        tokens to the v2 tokens and it's later used during the decoding to change the asset in
        events from v1 tokens to v2 tokens."""
        super().__init__(
            database=database,
            blockchain=evm_inquirer.blockchain,
            address_is_exchange_fn=address_is_exchange_fn,
        )
        self.evm_inquirer = evm_inquirer
        self.is_non_conformant_erc721 = is_non_conformant_erc721_fn
        self.exceptions_mappings = exceptions_mappings or {}
        self.logs_moved_by_batch = False  # if get_additional_sequence_index was used in the tx

    def reset_sequence_counter(self, tx_receipt: EvmTxReceipt) -> None:
        """Reset the sequence index counter before decoding a transaction.
        `sequence_offset` is set to one more than the highest tx log index, and is used in
        `get_next_sequence_index` to add new events whose sequence index will not collide with
        the sequence index of any events that have associated tx logs.
        """
        super().reset_sequence_counter(tx_receipt)
        self.logs_moved_by_batch = False
        self.sequence_offset = tx_receipt.logs[-1].log_index + 1 if len(tx_receipt.logs) else 0

    def get_sequence_index(self, tx_log: EvmTxReceiptLog) -> int:
        """Get the sequence index for an event associated with a specific tx log.
        Used for token transfers, approvals, and misc events created by the protocol decoders.
        Returns the current counter added to the log index, placing these events after those
        created using `get_next_sequence_index_pre_decoding`.

        The additional events of a batch move the later logs, so these can reach an index that
        `get_next_sequence_index` already gave. Such an index is skipped, which moves this log
        and all later ones past it. Not done in transactions without a batch, to not change the
        indexes of their events, since customized events are remembered by them.
        """
        if __debug__:
            self.get_sequence_index_called = True
            self._assert_sequence_counter_thread()

        if self.logs_moved_by_batch:
            while self.sequence_counter + tx_log.log_index in self.issued_next_indexes:
                self.sequence_counter += 1

        return self.sequence_counter + tx_log.log_index

    def get_additional_sequence_index(self, tx_log: EvmTxReceiptLog) -> int:
        """Get the sequence index for one more event of a log that already has an event.
        Places it after the previous event of the log, and moves the events of all later
        logs by one to make space for it. So it must be used before processing the next log.
        """
        self.sequence_counter += 1
        self.logs_moved_by_batch = True
        return self.get_sequence_index(tx_log)

    def maybe_get_proxy_owner(self, address: ChecksumEvmAddress) -> ChecksumEvmAddress | None:  # pylint: disable=unused-argument
        """
        Checks whether given address is a proxy owned by any of the tracked accounts.
        If it is a proxy, it returns the owner of the proxy, otherwise `None`.
        """
        return None

    def get_address_or_proxy_owner(self, address: ChecksumEvmAddress) -> ChecksumEvmAddress | None:  # pylint: disable=unused-argument
        """If the address is a proxy return its owner, if not return address itself"""
        owner = self.maybe_get_proxy_owner(address)
        return owner or address

    def decode_erc20_721_transfer(
            self,
            token: EvmToken,
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
    ) -> EvmEvent | None:
        """
        Caller should know this is a transfer of either an ERC20 or an ERC721 token.
        Call this method to decode it.

        May raise:
        - DeserializationError
        - ConversionError
        """
        from_address = bytes_to_address(tx_log.topics[1])
        to_address = bytes_to_address(tx_log.topics[2])
        direction_result = self.decode_direction(
            from_address=from_address,
            to_address=to_address,
        )
        if direction_result is None:
            return None

        event_type, event_subtype, location_label, address, counterparty, verb = direction_result
        counterparty_or_address = counterparty or address
        amount_raw_or_token_id = int.from_bytes(tx_log.data)
        if token.token_kind == TokenKind.ERC20:
            amount = token_normalized_value(token_amount=amount_raw_or_token_id, token=token)
            notes = None  # generated below, see EvmEvent.auto_notes
        else:  # erc721
            if (collectible_id := tokenid_to_collectible_id(identifier=token.identifier)) is None:
                log.debug(f'Failed to get token id from identifier when decoding token {token} as ERC721')  # noqa: E501
                return None

            amount = ONE
            name = 'ERC721 token' if token.name == '' else token.name
            if event_type in {HistoryEventType.SPEND, HistoryEventType.TRANSFER}:
                notes = f'{verb} {name} with id {collectible_id} from {location_label} to {counterparty_or_address}'  # noqa: E501
            else:
                notes = f'{verb} {name} with id {collectible_id} from {counterparty_or_address} to {location_label}'  # noqa: E501

        if amount == ZERO:
            return None  # Zero transfers are useless, so ignoring them

        event = self.make_event_from_transaction(
            transaction=transaction,
            tx_log=tx_log,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=token,
            amount=amount,
            location_label=location_label,
            notes=notes,
            address=address,
            counterparty=counterparty,
        )
        if notes is None:
            event.notes = event.auto_notes()  # set so that protocol decoders can extend them
        return event

    def decode_erc1155_transfer(
            self,
            token: EvmToken,
            amount_raw: int,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
            sequence_index: int,
            transaction: EvmTransaction,
    ) -> EvmEvent | None:
        """Create the event for the transfer of an ERC1155 token. The sequence index is given since
        a single log can have transfers of many tokens. Returns None if no side is tracked."""
        if (direction_result := self.decode_direction(
            from_address=from_address,
            to_address=to_address,
        )) is None:
            return None

        event_type, event_subtype, location_label, address, counterparty, verb = direction_result
        amount = token_normalized_value(token_amount=amount_raw, token=token)
        notes = f'{verb} {amount} {token.name} with id {tokenid_to_collectible_id(token.identifier)} '  # noqa: E501
        if event_type in {HistoryEventType.SPEND, HistoryEventType.TRANSFER}:
            notes += f'from {location_label} to {counterparty or address}'
        else:
            notes += f'from {counterparty or address} to {location_label}'

        return self.make_event(
            tx_ref=transaction.tx_hash,
            sequence_index=sequence_index,
            timestamp=transaction.timestamp,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=token,
            amount=amount,
            location_label=location_label,
            notes=notes,
            address=address,
            counterparty=counterparty,
        )

    def make_event(
            self,
            tx_ref: EVMTxHash,
            sequence_index: int,
            timestamp: Timestamp,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            asset: Asset,
            amount: FVal,
            location_label: str | None = None,
            notes: str | None = None,
            counterparty: str | None = None,
            address: ChecksumEvmAddress | None = None,
            extra_data: dict[str, Any] | None = None,
    ) -> EvmEvent:
        """A convenience function to create an EvmEvent depending on the
        decoder's chain id"""
        return EvmEvent(
            tx_ref=tx_ref,
            sequence_index=sequence_index,
            timestamp=ts_sec_to_ms(timestamp),
            location=location_from_chain_id(self.evm_inquirer.chain_id),
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=amount,
            location_label=location_label,
            notes=notes,
            counterparty=counterparty,
            address=address,
            extra_data=extra_data,
        )

    def make_event_from_transaction(
            self,
            transaction: EvmTransaction,
            tx_log: EvmTxReceiptLog,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            asset: Asset,
            amount: FVal,
            location_label: str | None = None,
            notes: str | None = None,
            counterparty: str | None = None,
            address: ChecksumEvmAddress | None = None,
            extra_data: dict[str, Any] | None = None,
    ) -> EvmEvent:
        """Convenience function on top of make_event to use the transaction and a given log.
        Must only be used once for a specific tx_log to prevent duplicate sequence indexes.
        """
        return self.make_event(
            tx_ref=transaction.tx_hash,
            sequence_index=self.get_sequence_index(tx_log),
            timestamp=transaction.timestamp,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=amount,
            location_label=location_label,
            notes=notes,
            counterparty=counterparty,
            address=address,
            extra_data=extra_data,
        )

    def make_event_next_index(
            self,
            tx_ref: EVMTxHash,
            timestamp: Timestamp,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            asset: Asset,
            amount: FVal,
            location_label: str | None = None,
            notes: str | None = None,
            counterparty: str | None = None,
            address: ChecksumEvmAddress | None = None,
            extra_data: dict[str, Any] | None = None,
    ) -> EvmEvent:
        """Convenience function on top of make_event to use next sequence index."""
        return self.make_event(
            tx_ref=tx_ref,
            sequence_index=self.get_next_sequence_index(),
            timestamp=timestamp,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=amount,
            location_label=location_label,
            notes=notes,
            counterparty=counterparty,
            address=address,
            extra_data=extra_data,
        )

    def get_evm_token(self, address: ChecksumEvmAddress) -> EvmToken | None:
        """Query a token from the DB or cache. If it does not exist there return None"""
        return get_evm_token(evm_address=address, chain_id=self.evm_inquirer.chain_id)

    def nft_encounter(
            self,
            transaction: EvmTransaction,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
    ) -> TokenEncounterInfo:
        """Only accounts already tracked at the v54 upgrade have a historical backfill."""
        with self.database.conn.read_ctx() as cursor:
            backfill = cursor.execute(
                'SELECT 1 FROM evm_accounts_details WHERE account IN (?, ?) AND chain_id=? '
                'AND key=? AND CAST(value AS INTEGER)>? LIMIT 1',
                (from_address, to_address, transaction.chain_id.serialize_for_db(),
                 EVM_ACCOUNTS_DETAILS_NFT_CUTOFF, transaction.timestamp),
            ).fetchone() is not None

        return TokenEncounterInfo(tx_ref=transaction.tx_hash, should_notify=not backfill)

    def get_or_create_evm_token(
            self,
            address: ChecksumEvmAddress,
            protocol: str | None = None,
            encounter: TokenEncounterInfo | None = None,
    ) -> EvmToken:
        """A version of get_create_evm_token to be called from the decoders"""
        return get_or_create_evm_token(
            userdb=self.database,
            evm_address=address,
            chain_id=self.evm_inquirer.chain_id,
            evm_inquirer=self.evm_inquirer,
            protocol=protocol,
            encounter=encounter,
        )

    def get_or_create_evm_asset(self, address: ChecksumEvmAddress) -> CryptoAsset:
        """A version of get_create_evm_token to be called from the decoders

        Also checks for special cases like the special ETH (or MATIC etc)
        address used in some protocols
        """
        if address == ETH_SPECIAL_ADDRESS:
            return self.evm_inquirer.native_token
        return self.get_or_create_evm_token(address)

    def resolve_tokens_data(
            self,
            token_addresses: list[ChecksumEvmAddress],
            token_amounts: list[int],
    ) -> dict[str, FVal]:
        """Returns the resolved evm tokens or native currency and their amounts"""
        resolved_result: dict[str, FVal] = {}
        for token_address, token_amount in zip(token_addresses, token_amounts, strict=True):
            if token_address == ZERO_ADDRESS:
                asset = self.evm_inquirer.native_token
            else:
                asset = get_or_create_evm_token(
                    userdb=self.database,
                    evm_inquirer=self.evm_inquirer,
                    evm_address=token_address,
                    chain_id=self.evm_inquirer.chain_id,
                    token_kind=TokenKind.ERC20,
                )

            resolved_result[asset.identifier] = asset_normalized_value(amount=token_amount, asset=asset)  # noqa: E501

        return resolved_result

    def get_token_or_native(
            self,
            address: ChecksumEvmAddress,
            encounter: TokenEncounterInfo | None = None,
    ) -> CryptoAsset | EvmToken:
        """Return the native token if the address is special or zero; otherwise return the EVM token."""  # noqa: E501
        if address in (ZERO_ADDRESS, ETH_SPECIAL_ADDRESS):
            return self.evm_inquirer.native_token

        return self.get_or_create_evm_token(
            address=address,
            encounter=encounter,
        )


class BaseEvmDecoderToolsWithProxy(BaseEvmDecoderTools):
    """Like BaseEvmDecoderTools but with Proxy evm inquirers"""

    def __init__(
            self,
            database: DBHandler,
            evm_inquirer: EvmNodeInquirerWithProxies,
            is_non_conformant_erc721_fn: Callable[[ChecksumEvmAddress], bool],
            address_is_exchange_fn: Callable[[ChecksumEvmAddress], str | None],
            exceptions_mappings: dict[str, Asset] | None = None,
    ) -> None:
        super().__init__(
            database=database,
            evm_inquirer=evm_inquirer,
            is_non_conformant_erc721_fn=is_non_conformant_erc721_fn,
            address_is_exchange_fn=address_is_exchange_fn,
            exceptions_mappings=exceptions_mappings,
        )
        self.evm_inquirer: EvmNodeInquirerWithProxies  # to specify the type

    def maybe_get_proxy_owner(self, address: ChecksumEvmAddress) -> ChecksumEvmAddress | None:
        """
        Checks whether given address is a proxy owned by any of the tracked accounts.
        If it is a proxy, it returns the owner of the proxy, otherwise `None`.
        """
        return self.evm_inquirer.proxies_inquirer.maybe_get_proxy_owner(address)
