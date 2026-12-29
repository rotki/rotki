import logging
from functools import partial
from typing import TYPE_CHECKING, Final, TypeVar

import requests

from rotkehlchen.chain.constants import DEFAULT_RPC_TIMEOUT
from rotkehlchen.chain.mixins.rpc_nodes import SolanaNodeCapabilities, SolanaRPCMixin
from rotkehlchen.chain.solana.rpc import (
    LOOKUP_TABLE_META_SIZE,
    Account,
    Client,
    EncodedConfirmedTransactionWithStatusMeta,
    MemcmpOpts,
    MessageAddressTableLookup,
    Pubkey,
    RPCException,
    RpcKeyedAccount,
    SerdeJSONError,
    Signature,
    SolanaRpcException,
    TokenAccountOpts,
    UiAddressTableLookup,
)
from rotkehlchen.chain.solana.utils import (
    ExtensionType,
    MetadataInfo,
    MintInfo,
    StakeAccountInfo,
    decode_metadata_pointer,
    decode_token_metadata,
    deserialize_mint,
    deserialize_solana_instruction_from_rpc,
    deserialize_stake_account,
    get_extension_data,
    get_metadata_account,
)
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants.assets import A_WSOL
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.helius import HELIUS_RPC_NODE_NAME, HELIUS_RPC_URL
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_solana_pubkey,
    deserialize_timestamp,
)
from rotkehlchen.types import SolanaAddress, SupportedBlockchain, Timestamp
from rotkehlchen.utils.misc import bytes_to_solana_address, get_chunks, ts_now

from .constants import (
    METADATA_LAYOUT_2022,
    METADATA_LAYOUT_LEGACY,
    METADATA_PROGRAM_IDS,
    STAKE_ACCOUNT_WITHDRAWER_OFFSET,
    STAKE_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
)
from .types import SolanaTransaction, pubkey_to_solana_address

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from rotkehlchen.chain.evm.types import NodeName, WeightedNode
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.externalapis.helius import Helius
    from rotkehlchen.tasks.supervisor import TaskSupervisor

R = TypeVar('R')
logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

INITIAL_BACKOFF: Final = 4
BACKOFF_MULTIPLIER: Final = 2
MAX_RETRIES: Final = 3
SIGNATURES_PAGE_SIZE: Final = 1000
MAX_ACCOUNTS_PER_REQUEST: Final = 100


class _EmptyTransaction(RPCException):
    """The node answered getTransaction successfully but had no transaction."""


class SolanaInquirer(SolanaRPCMixin):

    def __init__(
            self,
            task_supervisor: TaskSupervisor,
            database: DBHandler,
            helius: Helius,
    ):
        SolanaRPCMixin.__init__(self)
        self.task_supervisor = task_supervisor
        self.database = database
        self.blockchain = SupportedBlockchain.SOLANA
        self.rpc_timeout = DEFAULT_RPC_TIMEOUT
        self.helius = helius
        self.known_node_capabilities: dict[str, SolanaNodeCapabilities] = {}
        self.node_backoff_info: dict[str, tuple[Timestamp | None, int, int]] = {}

    def clear_runtime_state(self, node: NodeName) -> None:
        super().clear_runtime_state(node)
        self.node_backoff_info.pop(node.name, None)
        self.known_node_capabilities.pop(node.name, None)

    def default_call_order(self) -> list[WeightedNode]:
        """Default call order for solana nodes.
        Adds the helius rpc as a fallback in case there are no other active RPCs. This is mostly
        needed for queries requiring archive nodes, since there are few open archive nodes, but
        adding it at the end of the call order in all cases for extra redundancy.
        """
        call_order = super().default_call_order()
        if (helius_node := self.helius.maybe_get_rpc_node()) is not None:
            self.known_node_capabilities[helius_node.node_info.name] = SolanaNodeCapabilities(
                is_archive=True,
                supports_program_accounts=True,
            )
            if all(x.node_info.endpoint.startswith(HELIUS_RPC_URL) is False for x in call_order):
                call_order.append(helius_node)

        return call_order

    def query(
            self,
            method: Callable[[Client], R],
            call_order: Sequence[WeightedNode] | None = None,
            only_archive_nodes: bool = False,
            only_program_accounts_nodes: bool = False,
    ) -> R:
        """Request a method from solana using the provided or default call order.
        May raise RemoteError if unable to get a response from any node.
        """
        if call_order is None:
            call_order = self.default_call_order()

        with self._nodes_lock:
            call_order = [
                weighted_node for weighted_node in call_order
                if (
                    (capabilities := self.known_node_capabilities.get(weighted_node.node_info.name)) is None or  # noqa: E501
                    (
                        (only_archive_nodes is False or capabilities.is_archive) and
                        (
                            only_program_accounts_nodes is False or
                            capabilities.supports_program_accounts
                        )
                    )
                )
            ]
        if only_archive_nodes:
            call_order.sort(key=lambda weighted_node: weighted_node.node_info.name != HELIUS_RPC_NODE_NAME)  # noqa: E501

        empty_transaction = None
        node_failed = False
        is_retry = False
        while True:
            if is_retry:
                # Snapshot the retry order and deadline together; refresh may clear backoff.
                with self._nodes_lock:
                    call_order = [
                        node for node in call_order
                        if node.node_info not in self._removed_nodes and
                        node.node_info.name in self.node_backoff_info
                    ]
                    if not call_order:
                        break
                    call_order.sort(
                        key=lambda node: self.node_backoff_info[node.node_info.name][0] or 0,
                    )
                    backoff_end_ts, _, _ = self.node_backoff_info[call_order[0].node_info.name]
                if (wait_time := (backoff_end_ts or 0) - ts_now()) > 0:
                    cancellable_sleep(wait_time)

            is_retry = True  # Any iteration of the main loop is a retry after the first run.
            for weighted_node in call_order:
                node_info = weighted_node.node_info
                with self._nodes_lock:
                    if node_info in self._removed_nodes:
                        continue
                    # Retry only if the deadline is still in the future or the node is
                    # rate-limited again. Keep the pop/reinsert atomic with refresh.
                    backoff_end_ts, attempts, backoff = self.node_backoff_info.pop(node_info.name, (None, 0, INITIAL_BACKOFF))  # noqa: E501
                    if backoff_end_ts is not None and ts_now() < backoff_end_ts:
                        log.debug(
                            'Skipping %s since backoff end time is in the future',
                            node_info.name,
                        )
                        self.node_backoff_info[node_info.name] = (
                            backoff_end_ts, attempts, backoff,
                        )
                        continue

                if (rpc_node := self.rpc_mapping.get(node_info, None)) is None:
                    if node_info.name in self.failed_to_connect_nodes:
                        node_failed = True
                        continue

                    success, _ = self.attempt_connect(node=node_info)
                    if success is False:
                        node_failed = True
                        with self._nodes_lock:
                            if node_info not in self._removed_nodes:
                                self.failed_to_connect_nodes.add(node_info.name)
                        continue

                    if (rpc_node := self.rpc_mapping.get(node_info, None)) is None:
                        node_failed = True
                        log.error(f'Unexpected missing node {node_info} at Solana')
                        continue

                if only_archive_nodes and not rpc_node.is_archive:
                    with self._nodes_lock:
                        if node_info not in self._removed_nodes:
                            self.known_node_capabilities[node_info.name] = SolanaNodeCapabilities(
                                is_archive=False,
                                supports_program_accounts=rpc_node.supports_program_accounts,
                            )
                    log.debug(f'Skipping non-archive node {node_info.name} for solana query requiring only archive nodes')  # noqa: E501
                    continue

                if only_program_accounts_nodes and not rpc_node.supports_program_accounts:
                    with self._nodes_lock:
                        if node_info not in self._removed_nodes:
                            self.known_node_capabilities[node_info.name] = SolanaNodeCapabilities(
                                is_archive=rpc_node.is_archive,
                                supports_program_accounts=False,
                            )
                    log.debug(f'Skipping solana node {node_info.name} that does not support getProgramAccounts')  # noqa: E501
                    continue

                try:
                    return method(rpc_node.rpc_client)
                except _EmptyTransaction as e:
                    empty_transaction = str(e)
                except (SolanaRpcException, RPCException, SerdeJSONError) as e:
                    node_failed = True
                    if attempts > MAX_RETRIES:
                        log.error(
                            f'Maximum retries reached for solana node {node_info.name}. '
                            'Giving up on this node for this request.',
                        )
                        break

                    attempts += 1
                    ratelimit_response = None
                    if (
                        (
                            isinstance(e.__cause__, requests.exceptions.HTTPError) and
                            (ratelimit_response := e.__cause__.response) is not None and  # pylint: disable=no-member  # cause is an HTTPError here.
                            ratelimit_response.status_code == 429
                        ) or
                        isinstance(e.__cause__, requests.exceptions.ReadTimeout)  # Some RPCs (publicnode.com) do a read timeout instead of a proper 429 response  # noqa: E501
                    ):
                        if ratelimit_response is not None and (retry_after := ratelimit_response.headers.get('retry-after')) is not None:  # noqa: E501
                            backoff = int(retry_after) + 1

                        log.warning(f'Got rate limited from solana node {node_info.name}. Backing off {backoff} seconds on this node...')  # noqa: E501
                        with self._nodes_lock:
                            if node_info not in self._removed_nodes:
                                self.node_backoff_info[node_info.name] = (
                                    Timestamp(ts_now() + backoff),  # Next retry time
                                    attempts,  # Number of retry attempts
                                    backoff * BACKOFF_MULTIPLIER,  # Next backoff length
                                )
                        continue

                    log.error(f'Failed to call solana node {node_info.name} due to {e}')

        # A null from one node must not turn another node's outage into a permanent gap.
        if empty_transaction is not None and not node_failed:
            raise RemoteError(empty_transaction, cause=FailureCause.BAD_DATA)

        log.error(f'Tried all solana nodes in {call_order} for {method} but did not get any response')  # noqa: E501
        raise RemoteError(
            'Could not get a response from any connected solana node',
            cause=FailureCause.NETWORK,
        )

    def get_raw_account_info(self, pubkey: Pubkey) -> bytes:
        """Query the raw account info for the given pubkey.
        May raise RemoteError if there is a problem with querying the external service.
        """
        if (response := self.query(
            method=lambda client: client.get_account_info(pubkey),
        ).value) is None:
            raise RemoteError(
                f'Got empty response for raw solana account info for {pubkey!s}',
                cause=FailureCause.BAD_DATA,
            )

        return response.data

    def get_raw_accounts_info(self, pubkeys: list[Pubkey]) -> dict[SolanaAddress, Account]:
        """Query the raw accounts info for the given pubkeys.
        May raise RemoteError if there is a problem with querying the external service.
        """
        aggregated_response: dict[SolanaAddress, Account] = {}
        for chunk in get_chunks(pubkeys, MAX_ACCOUNTS_PER_REQUEST):
            if (response := self.query(
                method=partial(lambda client, keys: client.get_multiple_accounts(keys), keys=list(chunk)),  # noqa: E501
            ).value) is None:
                raise RemoteError(
                    f'Got empty response for raw solana accounts info for {chunk!s}',
                    cause=FailureCause.BAD_DATA,
                )

            if len(response) != len(chunk):
                # shouldn't happen, rpc is expected to return one entry per input key
                # preserving order and including None for non-existent accounts
                # reference: https://solana.com/docs/rpc/http/getmultipleaccounts
                raise RemoteError(
                    f'Unexpected length mismatch from getMultipleAccounts, expected {len(chunk)} '
                    f'items but got {len(response)}',
                    cause=FailureCause.BAD_DATA,
                )

            aggregated_response.update({pubkey_to_solana_address(addr): info for addr, info in zip(chunk, response, strict=False) if info is not None})  # noqa: E501

        return aggregated_response

    def get_token_mint_info(self, token_address: SolanaAddress) -> MintInfo | None:
        """Query the mint info for the given token address.
        Returns the mint info or None if there was an error.
        """
        try:
            return deserialize_mint(
                mint_data=self.get_raw_account_info(pubkey=deserialize_solana_pubkey(token_address)),
            )
        except (RemoteError, DeserializationError) as e:
            log.error(f'Failed to get mint info for solana token {token_address} due to {e!s}')
            return None

    def get_token_metadata(
            self,
            token_address: SolanaAddress,
            mint_info: MintInfo,
    ) -> MetadataInfo | None:
        """Retrieve the metadata for the given token address either from the token extensions or
        by querying metadata PDAs.
        Returns the metadata or None if there was an error.
        """
        if (
            (metadata := self._get_metadata_from_extensions(
                token_address=token_address,
                mint_info=mint_info,
            )) is None and
            (metadata := self._get_metadata_from_pdas(token_address)) is None
        ):
            log.error(f'Failed to get metadata for solana token {token_address}')
            return None

        return metadata

    def _query_metadata_account(self, metadata_account: Pubkey) -> MetadataInfo:
        """Query the parsed legacy metadata for the given metadata account.
        Returns a tuple with the name and symbol of the token.
        May raise:
        - RemoteError if there is a problem with querying the external service.
        - DeserializationError if the metadata returned from onchain is invalid.
        """
        return decode_token_metadata(
            data=self.get_raw_account_info(pubkey=metadata_account),
            layout=METADATA_LAYOUT_LEGACY,
        )

    def _get_metadata_from_extensions(
            self,
            token_address: SolanaAddress,
            mint_info: MintInfo,
    ) -> MetadataInfo | None:
        """Attempt to get the metadata from token extensions in the mint info.
        If the extensions include a MetadataPointer there are two possibilities:
        - points to its own mint address - gets metadata from the TokenMetadata extension
        - points to a separate metadata account - queries metadata from that account

        Returns the metadata if found, otherwise returns None.
        """
        if mint_info.tlv_data is None or (raw_metadata_pointer := get_extension_data(
                extension_type=ExtensionType.METADATA_POINTER,
                tlv_data=mint_info.tlv_data,
        )) is None:
            return None  # This token doesn't have metadata extensions.

        if (metadata_address := decode_metadata_pointer(raw_metadata_pointer)) is None:
            log.error(f'Failed to decode metadata pointer extension for solana token {token_address}')  # noqa: E501
            return None

        if metadata_address == token_address:  # Token uses the TokenMetadata extension
            if (raw_data := get_extension_data(extension_type=ExtensionType.TOKEN_METADATA, tlv_data=mint_info.tlv_data)) is None:  # noqa: E501
                log.error(
                    f'Failed to get metadata for solana token {token_address}. Its TokenMetadata '
                    f'extension is missing despite the MetadataPointer indicating its own mint address.',  # noqa: E501
                )
                return None

            try:
                metadata = decode_token_metadata(data=raw_data, layout=METADATA_LAYOUT_2022)
            except DeserializationError as e:
                log.error(f'Failed to decode token metadata extension for solana token {token_address} due to {e!s}')  # noqa: E501
                return None

        else:  # Token uses a separate metadata account (uncommon)
            try:
                metadata = self._query_metadata_account(Pubkey.from_string(metadata_address))
            except (RemoteError, DeserializationError) as e:
                log.error(
                    f'Unable to query metadata for solana token {token_address} '
                    f'from metadata account {metadata_address} due to {e!s}',
                )
                return None

        return metadata

    def _get_metadata_from_pdas(self, token_address: SolanaAddress) -> MetadataInfo | None:
        """Query token metadata from PDAs (Program Derived Addresses) using known metadata
        programs, such as Metaplex.
        """
        for metadata_program in METADATA_PROGRAM_IDS:
            metadata_account = get_metadata_account(token_address, metadata_program)
            try:
                metadata = self._query_metadata_account(metadata_account)
                break
            except (RemoteError, DeserializationError):
                log.debug(
                    f'Failed to get metadata for solana token {token_address} '
                    f'from program {metadata_program}. Trying next program...',
                )
                continue
        else:
            log.error(f'Failed to query metadata for solana token {token_address} from any known metadata program.')  # noqa: E501
            return None

        return metadata

    def query_token_accounts_by_owner(self, account: SolanaAddress) -> list[RpcKeyedAccount]:
        """Query the ATAs (Associated Token Accounts) of the specified account from both the
        legacy and token-2022 token programs. Returns a list of RpcKeyedAccounts.
        May raise RemoteError if there is a problem with querying the external service.
        """
        ata_accounts = []
        for token_program_id in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
            response = self.query(
                method=lambda client, pid=token_program_id: client.get_token_accounts_by_owner(  # type: ignore
                    owner=Pubkey.from_string(account),
                    opts=TokenAccountOpts(program_id=pid),
                ),
            )
            ata_accounts.extend(response.value)

        return ata_accounts

    def get_stake_accounts(self, owner: SolanaAddress) -> list[StakeAccountInfo]:
        """Query all stake accounts where the given address is the withdrawer authority.
        Uses getProgramAccounts with a memcmp filter on the withdrawer field (offset 44).
        May raise RemoteError if there is a problem with querying the external service.
        """
        try:
            response = self.query(
                method=lambda client: client.get_program_accounts(
                    pubkey=STAKE_PROGRAM_ID,
                    filters=[MemcmpOpts(offset=STAKE_ACCOUNT_WITHDRAWER_OFFSET, bytes=owner)],
                ),
                only_program_accounts_nodes=True,
            )
        except RemoteError as e:
            raise RemoteError(
                'Could not query the solana stake accounts. This requires a connected RPC '
                'node that supports getProgramAccounts, such as one using a Helius API key.',
                cause=FailureCause.UNSUPPORTED,
            ) from e
        stake_accounts = []
        for keyed_account in response.value:
            try:
                stake_accounts.append(deserialize_stake_account(
                    address=SolanaAddress(str(keyed_account.pubkey)),
                    account_data=keyed_account.account.data,
                    lamports=keyed_account.account.lamports,
                ))
            except DeserializationError as e:
                log.error(f'Failed to parse solana stake account {keyed_account.pubkey} due to {e}')  # noqa: E501
                continue

        return stake_accounts

    def query_tx_signatures_for_address(
            self,
            address: SolanaAddress,
            before: Signature | None = None,
            until: Signature | None = None,
            min_slot: int | None = None,
    ) -> list[Signature]:
        """Query transaction signatures for the given address.

        If min_slot is given, only signatures at or after that slot are returned and pagination
        stops as soon as older signatures are reached. Signatures are returned newest first.
        May raise RemoteError if there is a problem with querying the external service.
        """
        return [
            signature
            for page in self.query_tx_signature_pages_for_address(
                address=address,
                before=before,
                until=until,
                min_slot=min_slot,
            )
            for signature in page
        ]

    def query_tx_signature_pages_for_address(
            self,
            address: SolanaAddress,
            before: Signature | None = None,
            until: Signature | None = None,
            min_slot: int | None = None,
    ) -> Iterator[list[Signature]]:
        """Yield newest-first pages of signatures, optionally bounded by min_slot.

        May raise RemoteError if there is a problem with querying the external service.
        """
        pages_queried, signatures_queried = 0, 0
        while True:
            log.debug(
                f'Querying solana transaction signatures for {address} '
                f'with before={before} and until={until}',
            )
            response = self.query(
                method=lambda client, _before=before, _until=until: client.get_signatures_for_address(  # type: ignore[misc]  # noqa: E501
                    account=Pubkey.from_string(address),
                    limit=SIGNATURES_PAGE_SIZE,
                    before=_before,
                    until=_until,
                ),
                only_archive_nodes=True,
            )
            pages_queried += 1
            page = [
                tx_sig.signature for tx_sig in response.value
                if min_slot is None or tx_sig.slot >= min_slot
            ]
            signatures_queried += len(page)
            log.debug(
                f'Queried solana transaction signatures page {pages_queried} for {address}. '
                f'Got {len(response.value)} signatures in this page and '
                f'{signatures_queried} matching signatures total.',
            )
            if len(page) != 0:
                yield page

            if (
                len(response.value) < SIGNATURES_PAGE_SIZE or
                (min_slot is not None and response.value[-1].slot < min_slot)
            ):
                break  # all signatures have been queried

            before = response.value[-1].signature

    def get_transaction_for_signature(self, signature: Signature) -> tuple[SolanaTransaction, dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]]]:  # noqa: E501
        """Query the transaction with the given signature.
        Returns a tuple containing the transaction and
        a mapping of token accounts to (owner, mint).
        May raise:
        - RemoteError if there is a problem with querying the external service.
        - DeserializationError if there is a problem deserializing the transaction data.
        """
        def get_transaction(client: Client) -> EncodedConfirmedTransactionWithStatusMeta:
            if (response := client.get_transaction(
                tx_sig=signature,
                max_supported_transaction_version=1,  # include v0 and v1 transactions
            ).value) is None:
                raise _EmptyTransaction(f'Empty response from the RPC for solana tx {signature!s}')

            return response

        return self.deserialize_solana_tx_from_rpc(
            raw_tx=self.query(method=get_transaction, only_archive_nodes=True),
        )

    def _query_address_lookup_table(
            self,
            alt: MessageAddressTableLookup | UiAddressTableLookup,
    ) -> tuple[list[SolanaAddress], list[SolanaAddress]]:
        """Query the addresses for the given address table lookup.
        Returns a tuple containing the writable and readonly address lists or None if the account
        data is invalid.
        May raise:
        - RemoteError if there is a problem with querying the external service.
        - DeserializationError if there is a problem deserializing the table data.
        """
        account_info = self.get_raw_account_info(pubkey=alt.account_key)
        if len(account_info) <= LOOKUP_TABLE_META_SIZE:  # ensure the table data is at least as large as the lookup table meta data size  # noqa: E501
            raise DeserializationError(f'Invalid solana address lookup table account data for {alt.account_key}')  # noqa: E501

        table_data = account_info[LOOKUP_TABLE_META_SIZE:]
        accounts = [
            bytes_to_solana_address(table_data[idx:idx + 32])
            for idx in range(0, len(table_data), 32)
        ]
        return (
            [accounts[idx] for idx in alt.writable_indexes],
            [accounts[idx] for idx in alt.readonly_indexes],
        )

    def deserialize_solana_tx_from_rpc(
            self,
            raw_tx: EncodedConfirmedTransactionWithStatusMeta,
    ) -> tuple[SolanaTransaction, dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]]]:
        """Deserialize a solana transaction from the RPC response.
        Returns a tuple containing the transaction and
        a mapping of token accounts to (owner, mint).

        May raise:
        - DeserializationError if there is a problem deserializing.
        - RemoteError if there is a problem with querying the Address Lookup Tables (ALTs).
        """
        message = raw_tx.transaction.transaction.message
        if raw_tx.transaction.meta is None:
            raise DeserializationError('The tx data does not contain transaction meta')

        try:
            account_keys = [pubkey_to_solana_address(pubkey) for pubkey in message.account_keys]
            if (  # maybe resolve addresses from Address Lookup Tables (ALTs)
                (alts := message.address_table_lookups) is not None and
                len(alts) > 0
            ):
                writable_accounts, readonly_accounts = [], []
                # The addresses in the tx meta are recorded at execution time, so unlike the
                # current lookup table state they remain valid after a table is closed.
                if (loaded_addresses := raw_tx.transaction.meta.loaded_addresses) is not None:
                    writable_accounts = [pubkey_to_solana_address(x) for x in loaded_addresses.writable]  # noqa: E501
                    readonly_accounts = [pubkey_to_solana_address(x) for x in loaded_addresses.readonly]  # noqa: E501
                else:
                    for alt in alts:
                        alt_writable, alt_readonly = self._query_address_lookup_table(alt)
                        writable_accounts.extend(alt_writable)
                        readonly_accounts.extend(alt_readonly)

                # Account key order with ALTs is: all keys from the tx itself, then all writeable
                # accounts from all ALTs, and then all readonly accounts from all ALTs.
                # https://docs.anza.xyz/proposals/versioned-transactions#new-transaction-format
                account_keys.extend(writable_accounts + readonly_accounts)

            inner_instructions_dict = {}
            if raw_tx.transaction.meta.inner_instructions is not None:
                for inner_instructions in raw_tx.transaction.meta.inner_instructions:
                    inner_instructions_dict[inner_instructions.index] = [
                        deserialize_solana_instruction_from_rpc(
                            execution_index=idx,
                            parent_execution_index=inner_instructions.index,
                            raw_instruction=raw_instruction,
                            account_keys=account_keys,
                        ) for idx, raw_instruction in enumerate(inner_instructions.instructions)
                    ]

            instructions = []
            for idx, raw_instruction in enumerate(message.instructions):
                instructions.append(deserialize_solana_instruction_from_rpc(
                    execution_index=idx,
                    parent_execution_index=None,
                    raw_instruction=raw_instruction,
                    account_keys=account_keys,
                ))
                if (inner_instruction := inner_instructions_dict.get(idx)) is not None:
                    instructions.extend(inner_instruction)

            token_accounts_mapping: dict[SolanaAddress, tuple[SolanaAddress, SolanaAddress]] = {}
            pre_wsol_balances: dict[SolanaAddress, int] = {}
            incomplete_wsol = raw_tx.transaction.meta.pre_token_balances is None
            for token_balance in raw_tx.transaction.meta.pre_token_balances or ():
                if pubkey_to_solana_address(token_balance.mint) not in A_WSOL.identifier:
                    continue

                # The decoder treats absent accounts in a cached map as having zero balance.
                if token_balance.amount is None or token_balance.amount < 0:
                    incomplete_wsol = True
                    break

                pre_wsol_balances[account_keys[token_balance.account_index]] = token_balance.amount

            for token_balances in (
                    raw_tx.transaction.meta.pre_token_balances,
                    raw_tx.transaction.meta.post_token_balances,
            ):
                if token_balances is None:
                    continue

                for token_balance in token_balances:
                    if token_balance.owner is None:
                        log.warning(
                            f'Solana transaction {raw_tx.transaction.transaction.signatures[0]} has '  # noqa: E501
                            f'token account {account_keys[token_balance.account_index]} without an owner. Skipping.',  # noqa: E501
                        )
                        continue

                    token_accounts_mapping[account_keys[token_balance.account_index]] = (
                        pubkey_to_solana_address(token_balance.owner),
                        pubkey_to_solana_address(token_balance.mint),
                    )

            return (SolanaTransaction(
                fee=raw_tx.transaction.meta.fee,
                slot=raw_tx.slot,
                success=raw_tx.transaction.meta.err is None,
                signature=raw_tx.transaction.transaction.signatures[0],
                block_time=deserialize_timestamp(raw_tx.block_time),
                account_keys=account_keys,
                instructions=instructions,
                pre_wsol_balances=None if incomplete_wsol else pre_wsol_balances,
            ), token_accounts_mapping)
        except (IndexError, ValueError, TypeError, DeserializationError) as e:
            raise DeserializationError(f'Failed to deserialize solana tx due to {e!s}') from e
