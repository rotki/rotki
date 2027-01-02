from __future__ import annotations

import logging
from collections import defaultdict
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.api.result import ApiResult, FailResult, OkResult
from rotkehlchen.api.websockets.typedefs import UserMessageRecord
from rotkehlchen.chain.evm.constants import GENESIS_HASH
from rotkehlchen.chain.evm.decoding.monerium.constants import CPT_MONERIUM
from rotkehlchen.chain.evm.types import NodeName, string_to_evm_address
from rotkehlchen.chain.gnosis.modules.gnosis_pay.constants import CPT_GNOSIS_PAY
from rotkehlchen.chain.mixins.rpc_nodes import NodeStatus
from rotkehlchen.chain.solana.transactions import SolanaRangeQueryResult
from rotkehlchen.concurrency import exception_of, spawn, wait
from rotkehlchen.db.bitcointx import DBBitcoinTx
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import (
    EvmTransactionsNotDecodedFilterQuery,
    InternalTxConflictsFilterQuery,
    SolanaTransactionsNotDecodedFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.internal_tx_conflicts import (
    count_pending_internal_tx_repull_conflicts,
    get_pending_internal_tx_repull_conflicts,
    get_pending_internal_tx_repull_conflicts_count,
    is_tx_customized,
    set_internal_tx_conflict_fixed,
    set_internal_tx_conflict_repull_error,
)
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.db.utils import table_exists
from rotkehlchen.errors.api import PremiumApiError
from rotkehlchen.errors.asset import WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    AlreadyExists,
    DataIntegrityError,
    IncompleteTransactionsQuery,
    InputError,
    RemoteError,
    cause_of,
    required_cause,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.gnosispay import GnosisPay
from rotkehlchen.externalapis.monerium import Monerium
from rotkehlchen.externalapis.utils import notify_reauthentication_required
from rotkehlchen.locations.chains import location_from_chain
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_ZKSYNC_LITE,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.premium.premium import (
    GNOSIS_PAY_CAPABILITY,
    MONERIUM_CAPABILITY,
    has_premium_capability,
)
from rotkehlchen.types import (
    CHAINS_WITH_NODES,
    CHAINS_WITH_PENDING_TX_DECODING_TYPE,
    CHAINS_WITH_TRANSACTION_DECODERS,
    CHAINS_WITH_TRANSACTION_DECODERS_TYPE,
    CHAINS_WITH_TRANSACTIONS,
    CHAINS_WITH_TRANSACTIONS_TYPE,
    CHAINS_WITH_TX_DECODING_TYPE,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
    EVM_CHAINS_WITH_TRANSACTIONS,
    EVM_CHAINS_WITH_TRANSACTIONS_TYPE,
    SUPPORTED_BITCOIN_CHAINS,
    SUPPORTED_EVM_CHAINS_TYPE,
    ExternalService,
    ListOfBlockchainAddresses,
    SupportedBlockchain,
    Timestamp,
)
from rotkehlchen.user_messages import BadData, NetworkFailure
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import CryptoAsset, EvmToken
    from rotkehlchen.chain.accounts import OptionalBlockchainAccount
    from rotkehlchen.chain.evm.types import EvmIndexer, WeightedNode
    from rotkehlchen.chain.hyperliquid.manager import HyperliquidManager
    from rotkehlchen.chain.manager import ChainManagerWithNodesMixin
    from rotkehlchen.chain.solana.rpc import Signature
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.externalapis.utils import ReauthService
    from rotkehlchen.fval import FVal
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.types import (
        BlockchainAddress,
        BTCTxId,
        ChecksumEvmAddress,
        EvmInternalTransaction,
        EVMTxHash,
        SolanaAddress,
    )

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class TransactionLookupError(InputError):
    """Fetching a transaction failed, which callers treat like the hash being wrong. `cause`
    keeps what actually failed, since it may well be the remote."""

    def __init__(self, message: str, *, cause: FailureCause) -> None:
        super().__init__(message)
        self.cause = cause


class TransactionsService:
    def __init__(self, rotkehlchen: Rotkehlchen) -> None:
        self.rotkehlchen = rotkehlchen

    def _import_evm_transaction(
            self,
            chain: EVM_CHAINS_WITH_TRANSACTIONS_TYPE,
            tx_hash: EVMTxHash,
            address: ChecksumEvmAddress,
    ) -> str:
        """Resume an incomplete import without replacing a decoded transaction or its edits."""
        manager = self.rotkehlchen.chains_aggregator.get_chain_manager(blockchain=chain)

        try:
            transaction, _ = manager.transactions.add_transaction_by_hash(
                tx_hash=tx_hash,
                associated_address=address,
                resume_undecoded=True,
            )
        except AlreadyExists:
            return 'already_decoded'

        if transaction.to_address is not None:
            try:
                manager.transactions.get_and_ensure_internal_txns_of_parent_in_db(
                    tx_hash=tx_hash,
                    chain_id=transaction.chain_id,
                    user_address=address,
                    tx_timestamp=transaction.timestamp,
                )
            except (RemoteError, DataIntegrityError) as e:
                classification = (
                    BadData
                    if isinstance(e, DataIntegrityError) or e.cause == FailureCause.BAD_DATA
                    else NetworkFailure
                )
                self.rotkehlchen.msg_aggregator.add_warning(
                    f'Could not refresh internal transfers for {tx_hash!s} on {chain!s}. '
                    f'History may be incomplete. Re-decode the transaction later. {e!s}',
                    classification=classification(
                        record=UserMessageRecord.TRANSACTION, error=str(e),
                    ),
                    subject=location_from_chain(chain),
                )

        services_without_credentials = self._services_without_credentials(chain)
        events = manager.transactions_decoder.decode_and_get_transaction_hashes(
            tx_hashes=[tx_hash],
            ignore_cache=True,
            retry_deferred=True,
        )
        self._maybe_notify_missing_credentials_after_decode(events, services_without_credentials)
        return 'decoded' if manager.transactions.is_transaction_decoded(tx_hash) else 'pending'

    def add_transaction_by_reference(
            self,
            blockchain: CHAINS_WITH_TRANSACTIONS_TYPE,
            tx_ref: EVMTxHash | Signature,
            associated_address: ChecksumEvmAddress | SolanaAddress,
            return_status: bool = False,
    ) -> ApiResult:
        try:
            if return_status and blockchain != SupportedBlockchain.SOLANA:
                status = self._import_evm_transaction(
                    chain=cast('EVM_CHAINS_WITH_TRANSACTIONS_TYPE', blockchain),
                    tx_hash=cast('EVMTxHash', tx_ref),
                    address=cast('ChecksumEvmAddress', associated_address),
                )
                return OkResult(status)

            chain_manager = self.rotkehlchen.chains_aggregator.get_chain_manager(blockchain)
            if blockchain == SupportedBlockchain.SOLANA:
                chain_manager.transactions.get_or_create_transaction(  # type: ignore[attr-defined]
                    signature=tx_ref,
                    relevant_address=associated_address,
                )
            else:
                chain_manager.transactions.add_transaction_by_hash(  # type: ignore[attr-defined]
                    tx_hash=tx_ref,
                    associated_address=associated_address,
                )
        except (KeyError, DeserializationError, RemoteError, AlreadyExists, InputError) as e:
            message = (
                f'Unable to add transaction with reference {tx_ref!s} for blockchain '
                f'{blockchain} and associated address {associated_address} due to {e!s}'
            )
            if isinstance(e, AlreadyExists):
                return FailResult(message, HTTPStatus.CONFLICT, FailureCause.CONFLICT)
            if isinstance(e, InputError):
                return FailResult(message, HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND)
            if isinstance(e, RemoteError):
                return FailResult(message, HTTPStatus.BAD_GATEWAY, e.cause)
            return FailResult(message, HTTPStatus.BAD_GATEWAY, FailureCause.BAD_DATA)

        chain_manager.transactions_decoder.decode_transaction_hashes(  # type: ignore[attr-defined]
            ignore_cache=True,
            tx_hashes=[tx_ref],
        )
        return OkResult(True)

    def lookup_evm_transaction(
            self,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            tx_hash: EVMTxHash,
            related_address: ChecksumEvmAddress,
    ) -> ApiResult:
        chain_manager = self.rotkehlchen.chains_aggregator.get_evm_manager(chain_id=evm_chain)
        chain_id_db = evm_chain.serialize_for_db()
        try:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                was_fetched = cursor.execute(
                    'SELECT 1 FROM evm_transactions AS tx INNER JOIN evmtx_receipts AS receipt '
                    'ON tx.identifier=receipt.tx_id WHERE tx.tx_hash=? AND tx.chain_id=?',
                    (tx_hash, chain_id_db),
                ).fetchone() is None
                transaction, _ = chain_manager.transactions.get_or_create_transaction(
                    cursor=cursor,
                    tx_hash=tx_hash,
                    relevant_address=related_address,
                )
        except InputError as e:
            return FailResult(
                f'Unable to find transaction {tx_hash!s} at {evm_chain.to_name()}: {e!s}',
                HTTPStatus.NOT_FOUND,
                FailureCause.INVALID_INPUT,
            )
        except RemoteError as e:
            return FailResult(
                f'Temporary error while querying transaction {tx_hash!s} at {evm_chain.to_name()}: {e!s}',  # noqa: E501
                HTTPStatus.CONFLICT,
                e.cause,
            )
        except (DeserializationError, KeyError) as e:
            return FailResult(
                f'Unable to deserialize transaction {tx_hash!s} at {evm_chain.to_name()} due to {e!s}',  # noqa: E501
                HTTPStatus.BAD_GATEWAY,
                FailureCause.BAD_DATA,
            )

        return OkResult({
            'tx_hash': str(transaction.tx_hash),
            'evm_chain': evm_chain.to_name(),
            'timestamp': transaction.timestamp,
            'block_number': transaction.block_number,
            'from_address': transaction.from_address,
            'to_address': transaction.to_address,
            'value': str(transaction.value),
            'gas': str(transaction.gas),
            'gas_price': str(transaction.gas_price),
            'gas_used': str(transaction.gas_used),
            'nonce': transaction.nonce,
            'was_fetched': was_fetched,
        })

    def get_rpc_nodes(self, blockchain: SupportedBlockchain) -> ApiResult:
        nodes = self.rotkehlchen.data.db.get_rpc_nodes(blockchain=blockchain)

        inquirer = None
        archive_status: dict[str, bool] = {}
        if blockchain in CHAINS_WITH_NODES:
            manager = self.rotkehlchen.chains_aggregator.get_chain_manager(blockchain=blockchain)
            inquirer = manager.node_inquirer  # type: ignore[attr-defined]  # all CHAINS_WITH_NODES managers have a node inquirer
            # iterate a snapshot: spawned connect tasks insert into the mapping concurrently
            for node_info, rpc_node in list(inquirer.rpc_mapping.items()):
                archive_status[node_info.endpoint] = rpc_node.is_archive

        result = []
        for node in nodes:
            serialized = node.serialize()
            if (is_archive := archive_status.get(node.node_info.endpoint)) is not None:
                serialized['is_archive'] = is_archive

            if inquirer is not None:
                # is_node_in_cooldown() handles auto-expiry of elapsed windows
                in_cooldown = inquirer.is_node_in_cooldown(node.node_info)
                runtime = inquirer.get_runtime_state(node.node_info)
                runtime_status = NodeStatus.COOLING_DOWN if in_cooldown else NodeStatus.READY
                serialized['runtime_status'] = runtime_status
                serialized['ready'] = not in_cooldown
                serialized['cooldown_until'] = runtime.cooldown_until if runtime else None
                serialized['last_error'] = runtime.last_error_ts if runtime else None
                serialized['last_error_kind'] = runtime.last_error_kind if runtime else None
                serialized['last_success_timestamp'] = runtime.last_success_ts if runtime else None

            result.append(serialized)

        return OkResult(result)

    def add_rpc_node(self, node: WeightedNode) -> ApiResult:
        try:
            self.rotkehlchen.data.db.add_rpc_node(node)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        if node.node_info.blockchain in CHAINS_WITH_NODES:
            manager = self.rotkehlchen.chains_aggregator.get_chain_manager(
                blockchain=node.node_info.blockchain,
            )
            manager.node_inquirer.refresh_nodes(added={node.node_info}, removed=set())  # type: ignore[attr-defined]

        return OkResult(True)

    def update_and_connect_rpc_node(self, node: WeightedNode) -> ApiResult:
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if (old_node_row := cursor.execute(
                'SELECT name, endpoint, owned FROM rpc_nodes WHERE identifier=?',
                (node.identifier,),
            ).fetchone()) is None:
                return FailResult(
                    f"Node with identifier {node.identifier} doesn't exist",
                    HTTPStatus.CONFLICT,
                    FailureCause.NOT_FOUND,
                )
            old_node = NodeName(
                name=old_node_row[0],
                endpoint=old_node_row[1],
                owned=bool(old_node_row[2]),
                blockchain=node.node_info.blockchain,
            )

        try:
            self.rotkehlchen.data.db.update_rpc_node(node)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        nodes_to_connect = self.rotkehlchen.data.db.get_rpc_nodes(
            blockchain=node.node_info.blockchain,
            only_active=True,
        )

        manager = cast(
            'ChainManagerWithNodesMixin',
            self.rotkehlchen.chains_aggregator.get_chain_manager(
                blockchain=node.node_info.blockchain,
            ),
        )
        manager.node_inquirer.refresh_nodes(
            added={
                entry.node_info for entry in nodes_to_connect if entry.node_info == node.node_info
            },
            removed={old_node, node.node_info},
        )
        manager.node_inquirer.connect_to_multiple_nodes(nodes_to_connect)
        return OkResult(True)

    def delete_rpc_node(self, identifier: int, blockchain: SupportedBlockchain) -> ApiResult:
        # Fetch the endpoint before deletion so we can clean up runtime state
        deleted_node_info: NodeName | None = None
        if blockchain in CHAINS_WITH_NODES:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                if (row := cursor.execute(
                    'SELECT name, endpoint, owned FROM rpc_nodes WHERE identifier=?',
                    (identifier,),
                ).fetchone()) is not None:
                    deleted_node_info = NodeName(
                        name=row[0],
                        endpoint=row[1],
                        owned=bool(row[2]),
                        blockchain=blockchain,
                    )

        try:
            self.rotkehlchen.data.db.delete_rpc_node(
                identifier=identifier,
                blockchain=blockchain,
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        nodes_to_connect = self.rotkehlchen.data.db.get_rpc_nodes(
            blockchain=blockchain,
            only_active=True,
        )
        manager = self.rotkehlchen.chains_aggregator.get_chain_manager(blockchain)  # type: ignore
        if deleted_node_info is not None:
            manager.node_inquirer.refresh_nodes(added=set(), removed={deleted_node_info})
        manager.node_inquirer.connect_to_multiple_nodes(nodes_to_connect)
        return OkResult(True)

    def connect_rpc_node(
            self,
            identifier: int | None,
            blockchain: SupportedBlockchain,
    ) -> ApiResult:
        if blockchain not in CHAINS_WITH_NODES:
            return FailResult(
                f'{blockchain} nodes are connected at login',
                HTTPStatus.BAD_REQUEST,
                FailureCause.CONFLICT,
            )

        bindings: tuple[str | int, ...]
        if identifier is not None:
            query, bindings = (
                'SELECT name, endpoint, owned, blockchain FROM rpc_nodes WHERE identifier=?',
                (identifier,),
            )
        else:
            query, bindings = (
                'SELECT name, endpoint, owned, blockchain FROM rpc_nodes WHERE blockchain=?',
                (blockchain.value,),
            )

        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if len(db_entries := cursor.execute(query, bindings).fetchall()) == 0:
                return FailResult(
                    'RPC node not found',
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.NOT_FOUND,
                )

        manager = cast(
            'ChainManagerWithNodesMixin',
            self.rotkehlchen.chains_aggregator.get_chain_manager(
                blockchain=blockchain,
            ),
        )
        errors = []
        for row in db_entries:
            success, msg = manager.node_inquirer.attempt_connect(node=(node := NodeName(
                name=row[0],
                endpoint=row[1],
                owned=bool(row[2]),
                blockchain=blockchain,
            )))
            if success is False:
                errors.append({'name': node.name, 'error': msg})

        return OkResult({'errors': errors})

    def get_watchers(self) -> ApiResult:
        return self._watcher_query(method='GET', data=None)

    def add_watchers(self, watchers: list[dict[str, Any]]) -> ApiResult:
        return self._watcher_query(method='PUT', data={'watchers': watchers})

    def edit_watchers(self, watchers: list[dict[str, Any]]) -> ApiResult:
        return self._watcher_query(method='PATCH', data={'watchers': watchers})

    def delete_watchers(self, watchers: list[str]) -> ApiResult:
        return self._watcher_query(method='DELETE', data={'watchers': watchers})

    def _watcher_query(
            self,
            method: Literal['GET', 'PUT', 'PATCH', 'DELETE'],
            data: dict[str, Any] | None,
    ) -> ApiResult:
        try:
            result_json = self.rotkehlchen.premium.watcher_query(  # type:ignore[union-attr]
                method=method,
                data=data,
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except PremiumApiError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.REMOTE_REJECTED)

        return OkResult(result_json)

    def delete_blockchain_transaction_data(
            self,
            chain: CHAINS_WITH_TRANSACTIONS_TYPE | None,
            tx_ref: EVMTxHash | Signature | BTCTxId | None,
    ) -> ApiResult:
        dbevents = DBHistoryEvents(self.rotkehlchen.data.db)
        with self.rotkehlchen.data.db.user_write() as write_cursor:
            if tx_ref is not None:
                dbevents.delete_events_by_tx_ref(
                    write_cursor=write_cursor,
                    tx_refs=[tx_ref],
                    location=location_from_chain(chain),  # type: ignore[arg-type]
                )
            else:
                chains = [chain] if chain is not None else CHAINS_WITH_TRANSACTIONS
                for chain_location in [location_from_chain(i_chain) for i_chain in chains]:
                    dbevents.reset_events_for_redecode(
                        write_cursor=write_cursor,
                        location=chain_location,
                    )

            if not chain:
                DBEvmTx(self.rotkehlchen.data.db).delete_evm_transaction_data(
                    write_cursor=write_cursor,
                )
                DBSolanaTx(self.rotkehlchen.data.db).delete_transaction_data(
                    write_cursor=write_cursor,
                )
                self._delete_zksync_tx_data(write_cursor=write_cursor)
                for cache_key in (
                    DBCacheDynamic.LAST_BTC_TX_BLOCK,
                    DBCacheDynamic.LAST_BCH_TX_BLOCK,
                ):
                    self._delete_bitcoin_tx_data(write_cursor=write_cursor, cache_key=cache_key)
            elif chain.is_evm():
                DBEvmTx(self.rotkehlchen.data.db).delete_evm_transaction_data(
                    write_cursor=write_cursor,
                    chain=chain,  # type: ignore[arg-type]
                    tx_hash=tx_ref,  # type: ignore[arg-type]
                )
            elif chain == SupportedBlockchain.SOLANA:
                DBSolanaTx(self.rotkehlchen.data.db).delete_transaction_data(
                    write_cursor=write_cursor,
                    signature=tx_ref,  # type: ignore[arg-type]
                )
            elif chain == SupportedBlockchain.ZKSYNC_LITE:
                self._delete_zksync_tx_data(
                    write_cursor=write_cursor,
                    tx_hash=tx_ref,  # type: ignore[arg-type]
                )
            elif chain.is_bitcoin():
                if tx_ref is None:
                    self._delete_bitcoin_tx_data(
                        write_cursor=write_cursor,
                        cache_key=(
                            DBCacheDynamic.LAST_BTC_TX_BLOCK
                            if chain == SupportedBlockchain.BITCOIN
                            else DBCacheDynamic.LAST_BCH_TX_BLOCK
                        ),
                    )
                else:  # its events were already deleted above
                    DBBitcoinTx(self.rotkehlchen.data.db).delete_transactions(
                        write_cursor=write_cursor,
                        location=location_from_chain(chain),
                        tx_ids=[tx_ref],  # type: ignore[list-item]  # is a BTCTxId for bitcoin chains
                    )

        return OkResult(True)

    def refresh_transactions(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            accounts: list[OptionalBlockchainAccount] | None,
    ) -> ApiResult:
        blockchain_addresses: dict[CHAINS_WITH_TRANSACTIONS_TYPE, ListOfBlockchainAddresses]
        chains_aggregator = self.rotkehlchen.chains_aggregator
        if accounts is None or len(accounts) == 0:
            blockchain_addresses = {
                chain: list(addr_list)  # type: ignore[misc]  # mypy narrows tuple union to str-list
                for chain in CHAINS_WITH_TRANSACTIONS
                if len(addr_list := chains_aggregator.get_active_addresses(chain)) != 0
            }
        else:
            blockchain_addresses = defaultdict(list)
            unspecified_chain_addresses: list[BlockchainAddress] = []
            for account in accounts:
                if account.chain is not None and account.chain in CHAINS_WITH_TRANSACTIONS:
                    blockchain_addresses[account.chain].append(account.address)  # type: ignore
                else:
                    unspecified_chain_addresses.append(account.address)

            if len(unspecified_chain_addresses) > 0:
                with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                    for address, chain in self.rotkehlchen.data.db.get_blockchains_for_accounts(
                        cursor=cursor,
                        accounts=unspecified_chain_addresses,
                    ):
                        if chain not in CHAINS_WITH_TRANSACTIONS:
                            continue

                        blockchain_addresses[chain].append(address)  # type: ignore

            # Apply disabled_chain_queries filter to user-supplied addresses too.
            disabled_per_chain = CachedSettings().get_settings().disabled_chain_queries
            for chain in list(blockchain_addresses.keys()):
                if (disabled := disabled_per_chain.get(chain)) is None:
                    continue
                if len(disabled) == 0:
                    del blockchain_addresses[chain]
                    continue
                if filtered := [a for a in blockchain_addresses[chain] if a not in disabled]:
                    blockchain_addresses[chain] = filtered  # type: ignore[assignment]
                else:
                    del blockchain_addresses[chain]

        def _query_one_chain(
                blockchain: CHAINS_WITH_TRANSACTIONS_TYPE,
                addresses: ListOfBlockchainAddresses,
        ) -> None:
            self.rotkehlchen.chains_aggregator.get_chain_manager(
                blockchain=blockchain,
            ).query_transactions(
                addresses=addresses,
                from_timestamp=from_timestamp,
                to_timestamp=to_timestamp,
            )

        # Query all chains concurrently instead of serially, so the first visible
        # sync phase takes max-of-chains instead of sum-of-chains. Independent
        # backends (per-chain RPC nodes) parallelize freely, while shared upstreams
        # (etherscan-v2's unified key) are gated by the per-client TokenBucket. The
        # per-(address, chain) TRANSACTION_STATUS websocket messages already render
        # concurrent chains correctly in the frontend progress panel.
        tasks = {
            blockchain: spawn(_query_one_chain, blockchain, addresses)
            for blockchain, addresses in blockchain_addresses.items()
        }
        wait(list(tasks.values()))

        failures: dict[CHAINS_WITH_TRANSACTIONS_TYPE, RemoteError] = {}
        for blockchain, task in tasks.items():
            if (chain_exception := exception_of(task)) is None:
                continue
            if isinstance(chain_exception, AttributeError):
                return FailResult(
                    f'Transaction querying for {blockchain} is not implemented.',
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.UNSUPPORTED,
                    result=False,
                )
            if isinstance(chain_exception, RemoteError):
                failures[blockchain] = chain_exception
                continue
            if isinstance(chain_exception, sqlcipher.OperationalError):  # pylint: disable=no-member
                return FailResult(
                    str(chain_exception),
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.LOCAL_DB,
                    result=False,
                )
            raise chain_exception

        if failures:
            # Keep the first failure's HTTP status. Only incomplete-query messages are
            # safe to include from other chains, since provider errors can contain URLs.
            first = next(iter(failures.values()))
            return FailResult(
                str(first) if len(failures) == 1 else ' '.join(
                    str(error) if isinstance(error, IncompleteTransactionsQuery)
                    else f'Could not query {chain} transactions.'
                    for chain, error in failures.items()
                ),
                HTTPStatus.SERVICE_UNAVAILABLE if isinstance(first, IncompleteTransactionsQuery)
                else HTTPStatus.BAD_GATEWAY,
                required_cause({error.cause for error in failures.values()}),
                result=False,
            )

        return OkResult(True)

    def decode_given_transactions(
            self,
            chain: CHAINS_WITH_TX_DECODING_TYPE,
            tx_refs: list[EVMTxHash | Signature],
            delete_custom: bool,
            custom_indexers_order: list[EvmIndexer] | None = None,
    ) -> ApiResult:
        # Check the whole request before refetching or deleting any saved transactions.
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if protected := DBHistoryEvents.get_protected_tx_refs(
                cursor=cursor,
                tx_refs=[bytes(ref) for ref in tx_refs],
                location=location_from_chain(chain),
                delete_customized=delete_custom,
            ):
                blocked = next(ref for ref in tx_refs if bytes(ref) in protected)
                return FailResult(
                    f'Cannot redecode transaction {blocked!s} with ' + (
                        'matched events. Remove the match first.' if delete_custom else
                        'customized or matched events. Review the edits and matches first.'
                    ),
                    HTTPStatus.CONFLICT,
                    FailureCause.INVALID_INPUT,
                    result=False,
                )

        failure: FailResult | None = None
        indexer_order_customized = (
            CachedSettings().evm_indexers_order_override_var.set(tuple(custom_indexers_order))
            if custom_indexers_order
            else None
        )
        try:
            if chain.is_evm():
                evm_chain = cast('SUPPORTED_EVM_CHAINS_TYPE', chain)
                evm_tx_refs = cast('list[EVMTxHash]', tx_refs)
                for evm_tx_ref in evm_tx_refs:
                    self._decode_given_evm_tx(
                        chain=evm_chain,
                        tx_ref=evm_tx_ref,
                        delete_custom=delete_custom,
                    )
            elif chain.is_evmlike():
                evmlike_tx_refs = cast('list[EVMTxHash]', tx_refs)
                for evmlike_tx_ref in evmlike_tx_refs:
                    self._decode_given_evmlike_tx(evmlike_tx_ref, delete_custom)
            else:
                solana_tx_refs = cast('list[Signature]', tx_refs)
                for solana_tx_ref in solana_tx_refs:
                    self._decode_given_solana_tx(solana_tx_ref, delete_custom)
        except (RemoteError, DeserializationError, InputError, DataIntegrityError) as e:
            message = f'Failed to request {chain.name.lower()} transaction decoding due to {e!s}'
            if isinstance(e, TransactionLookupError):
                cause, status = e.cause, HTTPStatus.CONFLICT
            elif isinstance(e, InputError):
                cause, status = FailureCause.INVALID_INPUT, HTTPStatus.CONFLICT
            elif isinstance(e, DataIntegrityError):
                cause, status = FailureCause.LOCAL_DB, HTTPStatus.CONFLICT
            elif isinstance(e, RemoteError):
                cause, status = e.cause, HTTPStatus.BAD_GATEWAY
            else:
                cause, status = FailureCause.BAD_DATA, HTTPStatus.BAD_GATEWAY
            failure = FailResult(message, status, cause, result=False)
            if chain.is_evm():
                with self.rotkehlchen.data.db.user_write() as write_cursor:
                    if table_exists(write_cursor, 'evm_internal_tx_conflicts'):  # temporary table, to be removed in a future release  # noqa: E501
                        set_internal_tx_conflict_repull_error(
                            write_cursor=write_cursor,
                            tx_hash=evm_tx_ref,  # pyright: ignore[reportPossiblyUnboundVariable]
                            chain_id=self.rotkehlchen.chains_aggregator.get_chain_manager(
                                blockchain=cast('SUPPORTED_EVM_CHAINS_TYPE', chain),
                            ).node_inquirer.chain_id,
                            retry_ts=ts_now(),
                            error=str(e),
                        )
        finally:
            if indexer_order_customized:
                CachedSettings().evm_indexers_order_override_var.reset(indexer_order_customized)

        return OkResult(True) if failure is None else failure

    def decode_transactions(
            self,
            chain: CHAINS_WITH_PENDING_TX_DECODING_TYPE,
            force_redecode: bool,
    ) -> ApiResult:
        """Decode the transactions of the chain that are pending decoding. With force_redecode
        the chain's events are reset first, so all its saved transactions are decoded again
        except for the ones with customized or matched events.
        """
        dbevmtx = DBEvmTx(self.rotkehlchen.data.db)
        dbevents = DBHistoryEvents(self.rotkehlchen.data.db)
        if chain.is_evmlike():
            decoded_count = self.rotkehlchen.chains_aggregator.zksync_lite.decode_undecoded_transactions(  # noqa: E501
                force_redecode=force_redecode,
                send_ws_notifications=True,
            )
        else:
            if force_redecode:
                with self.rotkehlchen.data.db.user_write() as write_cursor:
                    dbevents.reset_events_for_redecode(
                        write_cursor=write_cursor,
                        location=location_from_chain(chain),
                    )

                if chain == SupportedBlockchain.ETHEREUM:
                    DBEth2(self.rotkehlchen.data.db).redecode_block_production_events()

            chain_manager = self.rotkehlchen.chains_aggregator.get_chain_manager(chain)
            if chain.is_bitcoin():  # decoded from the saved transactions, without any querying
                decoded_count = chain_manager.decode_transactions(send_ws_notifications=True)  # type: ignore[attr-defined]
            else:
                if chain.is_evm():
                    chain_manager.transactions.get_receipts_for_transactions_missing_them()  # type: ignore[attr-defined]
                    decoded_count = dbevmtx.count_hashes_not_decoded(
                        filter_query=EvmTransactionsNotDecodedFilterQuery.make(
                            chain_id=chain.to_chain_id(),
                        ),
                    )
                else:
                    decoded_count = DBSolanaTx(self.rotkehlchen.data.db).count_hashes_not_decoded(
                        filter_query=SolanaTransactionsNotDecodedFilterQuery.make(),
                    )

                if decoded_count > 0:
                    chain_manager.transactions_decoder.get_and_decode_undecoded_transactions(  # type: ignore[attr-defined]
                        send_ws_notifications=True,
                        retry_deferred=True,  # the deferred txs are in the count, so retry them
                    )

        return OkResult({'decoded_tx_number': decoded_count})

    def get_evm_transactions_status(self) -> ApiResult:
        where_str = ' OR '.join(['name LIKE ?'] * len(EVM_CHAINS_WITH_TRANSACTIONS))
        bindings = [
            f'{blockchain.to_range_prefix("txs")}_%'
            for blockchain in EVM_CHAINS_WITH_TRANSACTIONS
        ]
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            last_queried_ts = cursor.execute(
                f'SELECT MAX(end_ts) FROM used_query_ranges WHERE {where_str}',
                bindings,
            ).fetchone()[0] or Timestamp(0)
            has_evm_accounts = cursor.execute(
                f'SELECT COUNT(*) FROM blockchain_accounts WHERE blockchain IN ({",".join(["?"] * len(EVM_CHAINS_WITH_TRANSACTIONS))})',  # noqa: E501
                [blockchain.value for blockchain in EVM_CHAINS_WITH_TRANSACTIONS],
            ).fetchone()[0] > 0

        undecoded_count = DBEvmTx(self.rotkehlchen.data.db).count_hashes_not_decoded(
            filter_query=EvmTransactionsNotDecodedFilterQuery.make(),
        )
        return OkResult({
            'last_queried_ts': last_queried_ts,
            'undecoded_tx_count': undecoded_count,
            'has_evm_accounts': has_evm_accounts,
        })

    def get_latest_transaction_timestamps(self) -> ApiResult:
        """Return the latest raw transaction timestamp per chain and tracked address."""
        result: dict[str, dict[str, Any]] = {
            chain.serialize(): {'latest_timestamp': 0, 'addresses': {}}
            for chain in CHAINS_WITH_TRANSACTIONS
        }
        evm_chains = {
            chain.to_chain_id().serialize_for_db(): chain.serialize()
            for chain in EVM_CHAINS_WITH_TRANSACTIONS
        }
        bitcoin_chains = {
            LOCATION_BITCOIN: SupportedBlockchain.BITCOIN.serialize(),
            LOCATION_BITCOIN_CASH: SupportedBlockchain.BITCOIN_CASH.serialize(),
        }

        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            for chain_id, timestamp in cursor.execute(
                    'SELECT chain_id, MAX(timestamp) FROM evm_transactions GROUP BY chain_id',
            ):
                if (chain := evm_chains.get(chain_id)) is not None:
                    result[chain]['latest_timestamp'] = timestamp

            for chain_id, address, timestamp in cursor.execute(
                    'SELECT T.chain_id, M.address, MAX(T.timestamp) '
                    'FROM evmtx_address_mappings AS M INNER JOIN evm_transactions AS T '
                    'ON T.identifier=M.tx_id GROUP BY T.chain_id, M.address',
            ):
                if (chain := evm_chains.get(chain_id)) is not None:
                    addresses = result[chain]['addresses']
                    addresses[address] = timestamp

            result[SupportedBlockchain.ZKSYNC_LITE.serialize()]['latest_timestamp'] = (
                cursor.execute(
                    'SELECT MAX(timestamp) FROM zksynclite_transactions',
                ).fetchone()[0] or 0
            )
            for address, timestamp in cursor.execute(
                    'SELECT account, MAX(timestamp) FROM ('
                    'SELECT A.account, T.timestamp FROM blockchain_accounts AS A '
                    'INNER JOIN zksynclite_transactions AS T ON T.from_address=A.account '
                    'WHERE A.blockchain=? UNION ALL '
                    'SELECT A.account, T.timestamp FROM blockchain_accounts AS A '
                    'INNER JOIN zksynclite_transactions AS T ON T.to_address=A.account '
                    'WHERE A.blockchain=?) GROUP BY account',
                    (SupportedBlockchain.ZKSYNC_LITE.value, SupportedBlockchain.ZKSYNC_LITE.value),
            ):
                addresses = result[SupportedBlockchain.ZKSYNC_LITE.serialize()]['addresses']
                addresses[address] = timestamp

            solana = SupportedBlockchain.SOLANA.serialize()
            result[solana]['latest_timestamp'] = cursor.execute(
                'SELECT MAX(block_time) FROM solana_transactions',
            ).fetchone()[0] or 0
            for address, timestamp in cursor.execute(
                    'SELECT M.address, MAX(T.block_time) FROM solanatx_address_mappings AS M '
                    'INNER JOIN solana_transactions AS T ON T.identifier=M.tx_id '
                    'GROUP BY M.address',
            ):
                addresses = result[solana]['addresses']
                addresses[address] = timestamp

            for location, timestamp in cursor.execute(
                    'SELECT location, MAX(timestamp) FROM bitcoin_transactions GROUP BY location',
            ):
                if (chain := bitcoin_chains.get(location)) is not None:
                    result[chain]['latest_timestamp'] = timestamp

            for location, address, timestamp in cursor.execute(
                    'SELECT T.location, M.address, MAX(T.timestamp) '
                    'FROM bitcointx_address_mappings AS M INNER JOIN bitcoin_transactions AS T '
                    'ON T.identifier=M.tx_id GROUP BY T.location, M.address',
            ):
                if (chain := bitcoin_chains.get(location)) is not None:
                    addresses = result[chain]['addresses']
                    addresses[address] = timestamp

        return OkResult(result)

    def get_count_transactions_not_decoded(self) -> ApiResult:
        tx_info: dict[str, dict[str, int]] = defaultdict(dict)
        dbevmtx = DBEvmTx(self.rotkehlchen.data.db)

        for chain in EVM_CHAIN_IDS_WITH_TRANSACTIONS:
            if (undecoded_count := dbevmtx.count_hashes_not_decoded(
                filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=chain),
            )) == 0:
                continue

            tx_info[chain_name := chain.name.lower()]['undecoded'] = undecoded_count
            tx_info[chain_name]['total'] = dbevmtx.count_evm_transactions(chain_id=chain)

        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if (undecoded_count := cursor.execute(
                'SELECT COUNT(*) FROM zksynclite_transactions WHERE is_decoded=0',
            ).fetchone()[0]) != 0:
                tx_info[chain_name := SupportedBlockchain.ZKSYNC_LITE.name.lower()]['undecoded'] = undecoded_count  # noqa: E501
                tx_info[chain_name]['total'] = cursor.execute(
                    'SELECT COUNT(*) FROM zksynclite_transactions',
                ).fetchone()[0]

        if (undecoded_count := DBSolanaTx(self.rotkehlchen.data.db).count_hashes_not_decoded(
            filter_query=SolanaTransactionsNotDecodedFilterQuery.make(),
        )) != 0:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                tx_info[chain_name := SupportedBlockchain.SOLANA.name.lower()]['undecoded'] = undecoded_count  # noqa: E501
                tx_info[chain_name]['total'] = cursor.execute(
                    'SELECT COUNT(*) FROM solana_transactions',
                ).fetchone()[0]

        dbbtctx = DBBitcoinTx(self.rotkehlchen.data.db)
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            for bitcoin_chain in SUPPORTED_BITCOIN_CHAINS:
                if (undecoded_count := dbbtctx.count_undecoded_transactions(
                    cursor=cursor,
                    location=(location := location_from_chain(bitcoin_chain)),
                )) == 0:
                    continue

                tx_info[chain_name := bitcoin_chain.name.lower()]['undecoded'] = undecoded_count
                tx_info[chain_name]['total'] = cursor.execute(
                    'SELECT COUNT(*) FROM bitcoin_transactions WHERE location=?',
                    (location,),
                ).fetchone()[0]

        return OkResult(tx_info)

    def get_pending_internal_tx_repull_conflicts(
            self,
            filter_query: InternalTxConflictsFilterQuery,
    ) -> ApiResult:
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if not table_exists(cursor, 'evm_internal_tx_conflicts'):  # temporary table, to be removed in a future release  # noqa: E501
                entries = []
                entries_found = 0
                entries_total = 0
            else:
                entries = get_pending_internal_tx_repull_conflicts(
                    cursor=cursor,
                    filter_query=filter_query,
                )
                entries_found = count_pending_internal_tx_repull_conflicts(
                    cursor=cursor,
                    filter_query=filter_query,
                )
                entries_total = cursor.execute(
                    'SELECT COUNT(*) FROM evm_internal_tx_conflicts',
                ).fetchone()[0]

        return OkResult({
            'entries': [
                {
                    'chain': chain_id.to_name(),
                    'tx_hash': str(row_tx_hash),
                    'timestamp': tx_timestamp,
                    'action': action,
                    'repull_reason': repull_reason,
                    'redecode_reason': redecode_reason,
                    'last_retry_ts': last_retry_ts,
                    'last_error': last_error,
                    'group_identifier': group_identifier,
                }
                for chain_id, row_tx_hash, tx_timestamp, action, repull_reason, redecode_reason, last_retry_ts, last_error, group_identifier in entries  # noqa: E501
            ],
            'entries_found': entries_found,
            'entries_total': entries_total,
            'entries_limit': -1,
        })

    def get_pending_internal_tx_repull_conflicts_count(
            self,
    ) -> ApiResult:
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if not table_exists(cursor, 'evm_internal_tx_conflicts'):  # temporary table, to be removed in a future release  # noqa: E501
                pending = failed = 0
            else:
                pending, failed = get_pending_internal_tx_repull_conflicts_count(cursor=cursor)

        return OkResult({
            'pending': pending,
            'failed': failed,
        })

    def get_refetch_status(
            self,
            chain: SupportedBlockchain,
            address: ChecksumEvmAddress,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> ApiResult:
        return OkResult({
            'needs_decoding': DBEvmTx(self.rotkehlchen.data.db).has_pending_transactions(
                chain_id=chain.to_chain_id(),
                address=address,
                from_timestamp=from_timestamp,
                to_timestamp=to_timestamp,
            ),
        })

    def force_refetch_transactions(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            chain: CHAINS_WITH_TRANSACTION_DECODERS_TYPE | None = None,
            address: ChecksumEvmAddress | SolanaAddress | None = None,
    ) -> ApiResult:
        log.debug(
            'Force refetching transactions',
            from_ts=from_timestamp,
            to_ts=to_timestamp,
            chain=chain.name if chain else 'all supported chains',
            address=address or 'all addresses',
        )

        chains_to_query: list[CHAINS_WITH_TRANSACTION_DECODERS_TYPE] = []
        if chain is not None:
            chains_to_query.append(chain)
        else:
            query_str = 'SELECT DISTINCT blockchain FROM blockchain_accounts'
            bindings: list[str] = []
            if address is not None:
                query_str += ' WHERE account=?'
                bindings.append(address)

            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                chains_to_query.extend([
                    blockchain
                    for row in cursor.execute(query_str, bindings)
                    if (blockchain := SupportedBlockchain.deserialize(row[0])) in CHAINS_WITH_TRANSACTION_DECODERS  # noqa: E501
                ])

        targeted = chain is not None and address is not None
        solana_result = SolanaRangeQueryResult(cached_signatures=set() if targeted else None)
        try:
            new_transactions: set[tuple[str, str]] = set()
            new_history_events_count = 0
            for query_chain in chains_to_query:
                new_transactions |= self._query_txs_for_range(
                    from_timestamp=from_timestamp,
                    to_timestamp=to_timestamp,
                    address=address,
                    blockchain=query_chain,
                    targeted=targeted,
                    solana_result=solana_result,
                )
                if query_chain == SupportedBlockchain.HYPERLIQUID:
                    new_history_events_count += self._refetch_hyperliquid_core_history(
                        from_timestamp=from_timestamp,
                        to_timestamp=to_timestamp,
                        address=address,
                        targeted=targeted,
                    )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except DeserializationError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, FailureCause.BAD_DATA)
        except (sqlcipher.OperationalError, sqlcipher.IntegrityError) as e:  # pylint: disable=no-member
            return FailResult(str(e), HTTPStatus.INTERNAL_SERVER_ERROR, FailureCause.LOCAL_DB)

        formatted_new_transactions: defaultdict[str, list[str]] = defaultdict(list)
        for chain_key, tx_hash in new_transactions:
            formatted_new_transactions[chain_key].append(tx_hash)
        new_transactions_count = sum(
            len(tx_hashes) for tx_hashes in formatted_new_transactions.values()
        )
        result: dict[str, Any] = {
            'new_transactions': formatted_new_transactions,
            'new_transactions_count': new_transactions_count,
            'new_history_events_count': new_history_events_count,
        }
        if solana_result.incomplete_addresses:
            result['incomplete_addresses'] = {
                SupportedBlockchain.SOLANA.serialize(): solana_result.incomplete_addresses,
            }
        if new_transactions_count == 0 and chain is not None and address is not None:
            if chain == SupportedBlockchain.SOLANA:
                needs_decoding = DBSolanaTx(self.rotkehlchen.data.db).has_pending_transactions(
                    address=cast('SolanaAddress', address),
                    cached_signatures=solana_result.cached_signatures,
                    from_timestamp=from_timestamp,
                    to_timestamp=to_timestamp,
                )
            else:
                needs_decoding = DBEvmTx(self.rotkehlchen.data.db).has_pending_transactions(
                    chain_id=chain.to_chain_id(),
                    address=cast('ChecksumEvmAddress', address),
                    from_timestamp=from_timestamp,
                    to_timestamp=to_timestamp,
                )

            if needs_decoding:
                result['needs_decoding'] = True

        return OkResult(result)

    def _refetch_hyperliquid_core_history(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            targeted: bool,
            address: ChecksumEvmAddress | SolanaAddress | None,
    ) -> int:
        if not (addresses_to_query := self._get_addresses_to_query(
            blockchain=SupportedBlockchain.HYPERLIQUID,
            address=address,
        )):
            return 0

        manager = cast(
            'HyperliquidManager',
            self.rotkehlchen.chains_aggregator.get_chain_manager(
                blockchain=SupportedBlockchain.HYPERLIQUID,
            ),
        )
        events_count = 0
        for addr in addresses_to_query:
            try:
                events_count += manager.refetch_proprietary_history(
                    address=cast('ChecksumEvmAddress', addr),
                    start_ts=from_timestamp,
                    end_ts=to_timestamp,
                )
            except (sqlcipher.IntegrityError, RemoteError, DeserializationError) as e:  # pylint: disable=no-member
                if targeted:
                    raise
                log.debug(
                    'Skipping Hyperliquid core history refetching for %s due to: %s',
                    addr,
                    e,
                )

        return events_count

    def _get_addresses_to_query(
            self,
            blockchain: CHAINS_WITH_TRANSACTION_DECODERS_TYPE,
            address: ChecksumEvmAddress | SolanaAddress | None,
    ) -> tuple[ChecksumEvmAddress | SolanaAddress, ...]:
        if address:
            return (address,)

        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            return cast('tuple[ChecksumEvmAddress | SolanaAddress, ...]', tuple(
                self.rotkehlchen.data.db.get_single_blockchain_addresses(
                    cursor=cursor,
                    blockchain=blockchain,
                ),
            ))

    def _query_txs_for_range(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            targeted: bool,
            address: ChecksumEvmAddress | SolanaAddress | None,
            blockchain: CHAINS_WITH_TRANSACTION_DECODERS_TYPE,
            solana_result: SolanaRangeQueryResult,
    ) -> set[tuple[str, str]]:
        if not (addresses_to_query := self._get_addresses_to_query(
            blockchain=blockchain,
            address=address,
        )):
            return set()

        new_transactions: set[tuple[str, str]] = set()
        chain_key = blockchain.serialize()
        for addr in addresses_to_query:
            try:
                if blockchain == SupportedBlockchain.SOLANA:
                    self.rotkehlchen.chains_aggregator.solana.transactions.query_transactions_in_range(
                        address=cast('SolanaAddress', addr),
                        start_ts=from_timestamp,
                        end_ts=to_timestamp,
                        result=solana_result,
                    )
                    continue

                new_hashes = self.rotkehlchen.chains_aggregator.get_evm_manager(
                    chain_id=blockchain.to_chain_id(),
                ).transactions.refetch_transactions_for_address(
                    address=cast('ChecksumEvmAddress', addr),
                    start_ts=from_timestamp,
                    end_ts=to_timestamp,
                    return_queried_hashes=True,
                )
            except (sqlcipher.OperationalError, RemoteError, DeserializationError) as e:  # pylint: disable=no-member
                if targeted:
                    raise
                if blockchain == SupportedBlockchain.SOLANA:
                    solana_result.incomplete_addresses.append(cast('SolanaAddress', addr))
                log.debug(
                    f'Skipping transaction refetching for {addr} on {blockchain.name.lower()} '
                    f'due to: {e!s}',
                )
                continue
            if not new_hashes:
                continue
            new_transactions.update(
                (chain_key, str(tx_hash))
                for tx_hash in new_hashes
            )

        if blockchain == SupportedBlockchain.SOLANA:
            new_transactions.update((chain_key, str(sig)) for sig in solana_result.new_signatures)

        return new_transactions

    def addresses_interacted_before(
            self,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
    ) -> ApiResult:
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT COUNT(*) FROM history_events JOIN chain_events_info ON '
                'history_events.identifier=chain_events_info.identifier WHERE '
                'location_label=? AND address=?',
                (from_address, to_address),
            )
            return OkResult(cursor.fetchone()[0] > 0)

    def prepare_token_transfer(
            self,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            token: EvmToken,
            amount: FVal,
    ) -> ApiResult:
        manager = self.rotkehlchen.chains_aggregator.get_chain_manager(blockchain=blockchain)
        try:
            payload = manager.active_management.create_token_transfer(
                from_address=from_address,
                to_address=to_address,
                token=token,
                amount=amount,
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, e.cause)

        return OkResult(payload)

    def prepare_native_transfer(
            self,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
            chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            amount: FVal,
    ) -> ApiResult:
        manager = self.rotkehlchen.chains_aggregator.get_evm_manager(chain)
        try:
            payload = manager.active_management.transfer_native_token(
                from_address=from_address,
                to_address=to_address,
                amount=amount,
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, e.cause)

        return OkResult(payload)

    def fetch_token_balance_for_address(
            self,
            address: ChecksumEvmAddress,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            asset: CryptoAsset,
    ) -> ApiResult:
        node_inquirer = self.rotkehlchen.chains_aggregator.get_evm_manager(evm_chain).node_inquirer
        try:
            if asset == node_inquirer.native_token:
                balance = node_inquirer.get_multi_balance([address])[address]
            elif (token := asset.resolve_to_evm_token()).chain_id == evm_chain:
                balance = node_inquirer.query_token_balance(address=address, token=token)
            else:
                return FailResult(
                    'Token exists on different chain than requested',
                    HTTPStatus.CONFLICT,
                    FailureCause.CONFLICT,
                )
        except (RemoteError, WrongAssetType, InputError) as e:
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                cause_of(e, FailureCause.INVALID_INPUT),
            )

        return OkResult(balance)

    def _delete_zksync_tx_data(
            self,
            write_cursor: DBCursor,
            tx_hash: EVMTxHash | None = None,
    ) -> None:
        querystr, bindings = 'DELETE FROM zksynclite_transactions', ()
        if tx_hash is not None:
            querystr += ' WHERE tx_hash=?'
            bindings = (tx_hash,)  # type: ignore
        else:
            self.rotkehlchen.data.db.delete_dynamic_caches(
                write_cursor=write_cursor,
                key_parts=[DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED.value[0].split('{address}')[0]],
            )

        write_cursor.execute(querystr, bindings)

    def _delete_bitcoin_tx_data(
            self,
            write_cursor: DBCursor,
            cache_key: Literal[DBCacheDynamic.LAST_BTC_TX_BLOCK, DBCacheDynamic.LAST_BCH_TX_BLOCK],
    ) -> None:
        DBBitcoinTx(self.rotkehlchen.data.db).delete_transactions(
            write_cursor=write_cursor,
            location=(
                LOCATION_BITCOIN
                if cache_key == DBCacheDynamic.LAST_BTC_TX_BLOCK
                else LOCATION_BITCOIN_CASH
            ),
        )
        self.rotkehlchen.data.db.delete_dynamic_caches(
            write_cursor=write_cursor,
            key_parts=[cache_key.value[0].removesuffix('{address}')],
        )

    def _decode_given_evm_tx(
            self,
            chain: SUPPORTED_EVM_CHAINS_TYPE,
            tx_ref: EVMTxHash,
            delete_custom: bool,
    ) -> None:
        chain_manager = self.rotkehlchen.chains_aggregator.get_chain_manager(
            blockchain=chain,
        )

        try:
            if tx_ref == GENESIS_HASH:
                transaction, _ = chain_manager.transactions.ensure_genesis_tx_data_exists()
                raw_receipt_data = chain_manager.transactions.evm_inquirer.get_transaction_receipt(
                    tx_hash=tx_ref,
                )
            else:
                transaction, raw_receipt_data = chain_manager.transactions.evm_inquirer.get_transaction_by_hash(  # noqa: E501
                    tx_hash=tx_ref,
                )
        except InputError:
            raise
        except RemoteError as e:
            raise TransactionLookupError(
                f'hash {tx_ref!s} does not correspond to a transaction at {chain.name}. {e!s}',
                cause=e.cause,
            ) from e
        except DeserializationError as e:
            raise InputError(str(e)) from e

        dbevmtx = chain_manager.transactions.dbevmtx  # either DBL2WithL1FeesTx or DBEvmTx
        parent_hash_internal_txs: list[EvmInternalTransaction] = []
        parent_traces: list[dict[str, Any]] = []
        indexer_source: EvmIndexer | None = None
        if transaction.to_address is not None:  # internal transactions only through contracts
            parent_hash_internal_txs, _, indexer_source = (
                chain_manager.transactions._query_internal_transactions_for_parent_hash(
                parent_tx_hash=tx_ref,
                address=None,
                return_queried_hashes=False,
                known_parent_timestamps={tx_ref: transaction.timestamp},
                tx_timestamp=transaction.timestamp,
                parent_traces=parent_traces,
            ))

        db_tuple = (tx_ref, chain_manager.node_inquirer.chain_id.serialize_for_db())
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            tx_is_customized = is_tx_customized(cursor, tx_ref, chain_manager.node_inquirer.chain_id)  # noqa: E501
            raw_relevant_address = cursor.execute(
                'SELECT m.address FROM evm_transactions AS t '
                'JOIN evmtx_address_mappings AS m ON m.tx_id = t.identifier '
                'WHERE t.tx_hash = ? AND t.chain_id = ?',
                db_tuple,
            ).fetchone()
            relevant_address = None if raw_relevant_address is None else string_to_evm_address(raw_relevant_address[0])  # noqa: E501

        if not delete_custom and tx_is_customized:
            raise InputError(f'Tried to delete customized transaction {tx_ref} while delete custom is False')  # noqa: E501

        with self.rotkehlchen.data.db.user_write() as write_cursor:
            if parent_traces or parent_hash_internal_txs:
                # The parent delete below cascades to all its internals. Validate even a
                # non-empty response before losing the evidence of any omitted payment.
                chain_manager.transactions._remove_verified_delegatecalls(
                    write_cursor, tx_ref, parent_hash_internal_txs, parent_traces,
                )

            if (
                (internal_txs_count := len(parent_hash_internal_txs)) == 0 and
                transaction.to_address is not None
            ):
                # Guard against deleting pre-existing internals due to an empty indexer payload.
                # This check must run before deleting the parent tx row, since deleting that row
                # cascades to evm_internal_transactions.
                # If internals exist and should not be removed, this call raises DataIntegrityError
                # and prevents the parent row delete from executing.
                chain_manager.transactions._replace_internal_transactions_for_parent_hash(
                    write_cursor=write_cursor,
                    parent_tx_hash=tx_ref,
                    transactions=parent_hash_internal_txs,
                    indexer_source=indexer_source,
                )

            write_cursor.execute(
                'DELETE FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
                db_tuple,
            )
            dbevmtx.add_transactions(  # for chains with L2 fees it also saves the l1fee
                write_cursor=write_cursor,
                evm_transactions=[transaction],
                relevant_address=relevant_address,
            )
            dbevmtx.add_or_ignore_receipt_data(
                write_cursor=write_cursor,
                chain_id=chain_manager.node_inquirer.chain_id,
                data=raw_receipt_data,
            )
            if internal_txs_count != 0:  # parent_hash_internal_txs != 0 when transaction.to_address is not None  # noqa: E501
                chain_manager.transactions._replace_internal_transactions_for_parent_hash(
                    write_cursor=write_cursor,
                    parent_tx_hash=tx_ref,
                    transactions=parent_hash_internal_txs,
                    indexer_source=indexer_source,
                )

        # Checked before decoding: if the credentials stop working during decoding, the
        # service already notifies the user on its own and we should not repeat it.
        services_without_credentials = self._services_without_credentials(chain=chain)
        # retry_deferred since the nodes may be back, so the tokens whose query failed recently
        # are queried again. Otherwise the redecode deletes the tx events and defers it without
        # reaching the nodes
        events = chain_manager.transactions_decoder.decode_and_get_transaction_hashes(
            tx_hashes=[tx_ref],
            send_ws_notifications=True,
            ignore_cache=True,
            delete_customized=delete_custom,
            retry_deferred=True,
        )
        self._maybe_notify_missing_credentials_after_decode(
            events=events,
            services_without_credentials=services_without_credentials,
        )
        with self.rotkehlchen.data.db.user_write() as write_cursor:
            if table_exists(write_cursor, 'evm_internal_tx_conflicts'):  # temporary table, to be removed in a future release  # noqa: E501
                set_internal_tx_conflict_fixed(
                    write_cursor=write_cursor,
                    tx_hash=tx_ref,
                    chain_id=chain_manager.node_inquirer.chain_id,
                )

    def _services_without_credentials(
            self,
            chain: SUPPORTED_EVM_CHAINS_TYPE,
    ) -> set[ReauthService]:
        """Return the services that could enrich decoded events but have no credentials"""
        services: set[ReauthService] = set()
        if (
            chain == SupportedBlockchain.GNOSIS and
            has_premium_capability(self.rotkehlchen.premium, GNOSIS_PAY_CAPABILITY) and
            self.rotkehlchen.data.db.get_external_service_credentials(
                service_name=ExternalService.GNOSIS_PAY,
            ) is None
        ):
            services.add('gnosispay')

        if (
            has_premium_capability(self.rotkehlchen.premium, MONERIUM_CAPABILITY) and
            (
                self.rotkehlchen.monerium is None or
                not self.rotkehlchen.monerium.oauth_client.is_authenticated()
            )
        ):
            services.add('monerium')

        return services

    def _maybe_notify_missing_credentials_after_decode(
            self,
            events: list[Any],
            services_without_credentials: set[ReauthService],
    ) -> None:
        """Ask the user to sign in if decoding left events that only the API can enrich.

        Every redecode can hit this, so these are sent as reminders, which update the
        frontend's sign-in row instead of interrupting the user each time.

        Gnosis Pay credentials are kept when they expire, so missing ones mean the user
        never connected. Monerium credentials are deleted when they expire, so the last
        orders query, which only runs while signed in, tells the two cases apart.
        """
        if 'gnosispay' in services_without_credentials and any(
            event.counterparty == CPT_GNOSIS_PAY and
            GnosisPay.is_gnosis_pay_event_unenriched(event_notes=event.notes)
            for event in events
        ):
            notify_reauthentication_required(
                msg_aggregator=self.rotkehlchen.msg_aggregator,
                service='gnosispay',
                reason='not_connected',
                reminder=True,
            )

        if 'monerium' in services_without_credentials and any(
            event.counterparty == CPT_MONERIUM and
            not Monerium.is_monerium_event_edited(event_notes=event.notes)
            for event in events
        ):
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                connected_before = self.rotkehlchen.data.db.get_static_cache(
                    cursor=cursor,
                    name=DBCacheStatic.LAST_MONERIUM_QUERY_TS,
                ) is not None

            notify_reauthentication_required(
                msg_aggregator=self.rotkehlchen.msg_aggregator,
                service='monerium',
                reason='expired' if connected_before else 'not_connected',
                reminder=True,
            )

    def _decode_given_evmlike_tx(self, tx_ref: EVMTxHash, delete_custom: bool) -> None:
        manager = self.rotkehlchen.chains_aggregator.zksync_lite
        protected_error = f'Cannot redecode zkSync Lite transaction {tx_ref!s} with customized or matched events'  # noqa: E501
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if manager.redecode_status(
                cursor=cursor,
                tx_hash=tx_ref,
                delete_customized=delete_custom,
            ) == 'preserve':
                raise InputError(protected_error)

            concerning_address = cursor.execute(
                'SELECT from_address FROM zksynclite_transactions WHERE tx_hash=? UNION ALL '
                'SELECT H.location_label FROM chain_events_info C '
                'CROSS JOIN history_events H ON H.identifier=C.identifier '
                'WHERE C.tx_ref=? AND H.location=? AND H.location_label IS NOT NULL LIMIT 1',
                (tx_ref, tx_ref, LOCATION_ZKSYNC_LITE),
            ).fetchone()

        if (transaction := manager.query_single_transaction(
            tx_hash=tx_ref,
            concerning_address=concerning_address[0] if concerning_address is not None else None,
            save=False,
        )) is None:
            raise RemoteError(
                f'Failed to fetch transaction {tx_ref!s} from the zksync lite API',
                cause=FailureCause.NOT_FOUND,
            )

        if manager.decode_transaction(
            transaction=transaction,
            tracked_addresses=self.rotkehlchen.chains_aggregator.accounts.zksync_lite,
            replace_transaction=True,
            delete_customized=delete_custom,
        ) is False:
            raise InputError(protected_error)

    def _decode_given_solana_tx(self, tx_ref: Signature, delete_custom: bool) -> None:
        with self.rotkehlchen.data.db.user_write() as write_cursor:
            write_cursor.execute(
                'DELETE FROM solana_transactions WHERE signature=?',
                (tx_ref.to_bytes(),),
            )

        self.rotkehlchen.chains_aggregator.solana.transactions_decoder.decode_and_get_transaction_hashes(
            tx_hashes=[tx_ref],
            send_ws_notifications=True,
            ignore_cache=True,
            delete_customized=delete_custom,
        )
