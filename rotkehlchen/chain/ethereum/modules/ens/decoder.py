import logging
from typing import TYPE_CHECKING, Any, Final

import ens
from eth_abi import decode as decode_abi
from eth_abi.exceptions import DecodingError
from eth_utils import keccak, to_checksum_address

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.ethereum.abi import decode_event_data_abi_str
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_TRANSFER,
    ERC1155_TRANSFER_BATCH,
    ERC1155_TRANSFER_SINGLE,
)
from rotkehlchen.chain.evm.decoding.ens.constants import NEW_OWNER, NEW_RESOLVER
from rotkehlchen.chain.evm.decoding.ens.decoder import EnsCommonDecoder
from rotkehlchen.chain.evm.decoding.interfaces import GovernableDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.constants.resolver import tokenid_belongs_to_collection, tokenid_to_collectible_id
from rotkehlchen.errors.api import APIKeyNotConfigured
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.graph import Graph
from rotkehlchen.globaldb.cache import (
    globaldb_get_unique_cache_value,
    globaldb_set_unique_cache_value,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    EVMTxHash,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import bytes_to_address, from_wei

from .constants import (
    CPT_ENS,
    ENS_BASE_REGISTRAR_IMPLEMENTATION,
    ENS_CPT_DETAILS,
    ENS_GOVERNOR,
    ENS_NAME_WRAPPER,
    ENS_PUBLIC_RESOLVER_2_ADDRESS,
    ENS_PUBLIC_RESOLVER_3_ADDRESS,
    ENS_REGISTRAR_CONTROLLER_1,
    ENS_REGISTRAR_CONTROLLER_2,
    ENS_REGISTRY_WITH_FALLBACK,
    ENS_REVERSE_RESOLVER,
    ENS_V2_ETH_REGISTRY,
    ENS_V2_HCA_FACTORY,
    ENS_V2_LOCKED_MIGRATION_CONTROLLER,
    ENS_V2_UNLOCKED_MIGRATION_CONTROLLER,
    ETH_NODE,
    EXPIRY_EXTENDED,
    FUSES_SET,
    HCA_DEPLOYED,
    LABEL_REGISTERED,
    LABEL_REGISTERED_ABI,
    MAX_DATE_TIMESTAMP,
    NAME_REGISTERED_BASE_COST_AND_PREMIUM,
    NAME_REGISTERED_BASE_COST_AND_PREMIUM_ABI,
    NAME_REGISTERED_SINGLE_COST,
    NAME_REGISTERED_SINGLE_COST_ABI,
    NAME_RENEWED,
    NAME_RENEWED_ABI,
    NAME_UNWRAPPED,
    NAME_WRAPPED,
    NAME_WRAPPER_FUSES,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.user_messages import MessagesAggregator


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

MIGRATION_CONTROLLERS: Final = {
    ENS_V2_UNLOCKED_MIGRATION_CONTROLLER,
    ENS_V2_LOCKED_MIGRATION_CONTROLLER,
}
# The contract has no symbol, and its name is only NameWrapper
WRAPPED_NAME_SYMBOL: Final = 'ENS'
WRAPPED_NAME_TOKEN_NAME: Final = 'ENS NameWrapper'
# the non indexed fields of NameWrapped: name, owner, fuses and expiry
NAME_WRAPPED_DATA_TYPES: Final = ('bytes', 'address', 'uint32', 'uint64')


def _wrapped_name_identifier(node: bytes) -> str:
    """Asset identifier of the NameWrapper token of a name. Its id is the namehash of the name"""
    return f'eip155:1/erc1155:{ENS_NAME_WRAPPER}/{int.from_bytes(node)}'


def _eth_name_node(labelhash: bytes) -> bytes:
    """Namehash of a .eth name, from the labelhash that is the id of its ERC721 token"""
    return keccak(ETH_NODE + labelhash)


def _decode_dns_name(raw_name: bytes) -> str | None:
    """Decode a name in the DNS wire format that the NameWrapper logs. Each label is prefixed
    by its length and the name ends with a zero length, so b'\\x03abc\\x03eth\\x00' is abc.eth.
    Returns None if the name is malformed."""
    labels, idx = [], 0
    try:
        while (length := raw_name[idx]) != 0:
            labels.append(raw_name[idx + 1:idx + 1 + length].decode())
            idx += 1 + length
    except (IndexError, UnicodeDecodeError):
        return None

    return '.'.join(labels) or None


def _save_hash_mappings_get_fullname(name: str, tx_hash: EVMTxHash) -> str:
    """
    Saves the namehash -> name and labelhash -> name mappings to the global DB
    cache and gets name with.eth suffix.

    The given name has to be without the .eth suffix and is returned with it. In the case that
    the registered name is invalid we return the name but we don't store it in the database cache.
    """
    full_name = f'{name}.eth'
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        try:
            globaldb_set_unique_cache_value(
                write_cursor=write_cursor,
                key_parts=(CacheType.ENS_NAMEHASH, ens.ENS.namehash(full_name).hex()),
                value=full_name,
            )
            globaldb_set_unique_cache_value(
                write_cursor=write_cursor,
                key_parts=(CacheType.ENS_LABELHASH, ens.ENS.labelhash(name).hex()),
                value=name,
            )
        except ens.exceptions.InvalidName as e:
            log.error(
                f'Got an invalid ENS name {name} during decoding {tx_hash!s}.'
                f'namehash and labelhash not stored in the globaldb cache. {e=}',
            )
    return full_name


class EnsDecoder(GovernableDecoderInterface, EnsCommonDecoder):
    def __init__(  # pylint: disable=super-init-not-called
            self,
            ethereum_inquirer: EthereumInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,  # pylint: disable=unused-argument
    ) -> None:
        EnsCommonDecoder.__init__(
            self,
            evm_inquirer=ethereum_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
            reverse_resolver=ENS_REVERSE_RESOLVER,
            counterparty=CPT_ENS,
            suffix='eth',
            display_name='ENS',
        )
        GovernableDecoderInterface.__init__(
            self,
            evm_inquirer=ethereum_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
            protocol=CPT_ENS,
            proposals_url='https://www.tally.xyz/gov/ens/proposal',
        )
        self.ethereum = ethereum_inquirer
        self.graph = Graph(
            subgraph_id='5XqPmWe6gjyrJtFn9cLy237i4cWw2j9HcUJEXsP5qGtH',
            database=self.database,
            label=CPT_ENS,
        )

    def _maybe_get_labelhash_name(
            self,
            context: DecoderContext,
            label_hash: str,
            node: bytes | None = None,
    ) -> str | None:
        """Try to get the labelhash full name either from DB cache or the graph"""
        if not label_hash.startswith('0x'):
            label_hash = f'0x{label_hash}'
        found_name = None
        with GlobalDBHandler().conn.read_ctx() as cursor:
            found_name = globaldb_get_unique_cache_value(cursor=cursor, key_parts=(CacheType.ENS_LABELHASH, label_hash))  # noqa: E501

        if found_name:
            return found_name

        try:
            result = self.graph.query(
                querystr=f'query{{domains(first:1, where:{{labelhash:"{label_hash}"}}){{name}}}}')
            found_name = result['domains'][0]['name']
        except (RemoteError, KeyError, IndexError) as e:
            msg = str(e)
            if isinstance(e, KeyError):
                msg = f'Missing key {msg}'
            log.error(
                f'Failed to query graph for token ID to ENS name '
                f'in {context.transaction.tx_hash!s} due to {msg} '
                f'during decoding events. Not adding name to event',
            )
        except APIKeyNotConfigured as e:
            log.warning(
                f'Not adding name to ENS event in {context.transaction.tx_hash!s} since '
                f'The Graph cannot be queried. {e}',
            )
        else:  # successfully queried the graph. Save in the cache
            assert found_name is not None, 'should not be None here'
            if '].addr.reverse' in found_name and node:  # then this node is not a namehash
                try:  # this kind of result can be returned by the graph query and means we need to do reverse resolution  # noqa: E501
                    found_name = self.ethereum.contracts.contract(ENS_REVERSE_RESOLVER).call(
                        node_inquirer=self.ethereum,
                        method_name='name',
                        arguments=[node],
                    )
                except RemoteError as e:
                    log.debug(f'Failed to reverse resolve ENS name: {e!s}')
                    return None

            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                globaldb_set_unique_cache_value(
                    write_cursor=write_cursor,
                    key_parts=(CacheType.ENS_LABELHASH, label_hash),
                    value=found_name,
                )

        return found_name

    def _decode_ens_registrar_event(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] in (
            NAME_REGISTERED_SINGLE_COST,
            NAME_REGISTERED_BASE_COST_AND_PREMIUM,
        ):
            return self._decode_name_registered(context=context)

        if context.tx_log.topics[0] == NAME_RENEWED:
            return self._decode_name_renewed(context=context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_name_registered(self, context: DecoderContext) -> EvmDecodingOutput:
        try:
            _, decoded_data = decode_event_data_abi_str(
                context.tx_log,
                NAME_REGISTERED_SINGLE_COST_ABI if context.tx_log.topics[0] == NAME_REGISTERED_SINGLE_COST else NAME_REGISTERED_BASE_COST_AND_PREMIUM_ABI,  # noqa: E501
            )
        except DeserializationError as e:
            log.debug(f'Failed to decode ENS name registered event due to {e!s}')
            return DEFAULT_EVM_DECODING_OUTPUT

        fullname = _save_hash_mappings_get_fullname(name=decoded_data[0], tx_hash=context.transaction.tx_hash)  # noqa: E501
        if context.tx_log.topics[0] == NAME_REGISTERED_SINGLE_COST:
            amount = from_wei(decoded_data[1])
            expires = decoded_data[2]
        else:
            amount = from_wei(decoded_data[1] + decoded_data[2])  # In the new version the amount is baseCost + premium  # noqa: E501
            expires = decoded_data[3]

        refund_from_registrar = ZERO
        to_remove_indices = []
        spend_event = receive_event = None
        for event_idx, event in enumerate(context.decoded_events):
            if event.event_type == HistoryEventType.RECEIVE and event.asset == A_ETH and event.address in {ENS_REGISTRAR_CONTROLLER_1, ENS_REGISTRAR_CONTROLLER_2}:  # noqa: E501
                # remove ETH refund event and net it out from the registration spend event.
                refund_from_registrar += event.amount
                to_remove_indices.append(event_idx)

        expected_amounts = {amount}
        if refund_from_registrar != ZERO:
            expected_amounts.add(amount + refund_from_registrar)

        for event in context.decoded_events:
            # Find the ETH transfer event that pays for registration.
            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset == A_ETH and
                event.address == context.tx_log.address and
                event.amount in expected_amounts
            ):
                event.amount = amount
                event.counterparty = CPT_ENS
                event.notes = f'Register ENS name {fullname} for {amount} ETH until {self.timestamp_to_date(expires)}'  # noqa: E501
                event.extra_data = {'name': fullname, 'expires': expires}
                spend_event = event
                break

        if spend_event is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        # The registrar controller from 2023 wraps every name it registers, so the user gets the
        # NameWrapper token of the name instead of its ERC721
        name_identifiers = {
            f'eip155:1/erc721:{ENS_BASE_REGISTRAR_IMPLEMENTATION}/{int.from_bytes(context.tx_log.topics[1])}',
            _wrapped_name_identifier(_eth_name_node(context.tx_log.topics[1])),
        }
        for event in context.decoded_events:
            # Find the receive of the registered name, which should be before the registered event
            if event.event_type == HistoryEventType.RECEIVE and event.asset.identifier in name_identifiers:  # noqa: E501
                event.event_type = HistoryEventType.TRADE
                event.event_subtype = HistoryEventSubType.RECEIVE
                receive_event = event
                break

        for index in reversed(to_remove_indices):
            del context.decoded_events[index]

        if receive_event is not None:
            spend_event.event_type = HistoryEventType.TRADE
            spend_event.event_subtype = HistoryEventSubType.SPEND
            maybe_reshuffle_events(
                ordered_events=[spend_event, receive_event],
                events_list=context.decoded_events,
            )
            return EvmDecodingOutput(process_swaps=True)

        spend_event.event_subtype = HistoryEventSubType.NONE
        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_name_renewed(self, context: DecoderContext) -> EvmDecodingOutput:
        try:
            _, decoded_data = decode_event_data_abi_str(context.tx_log, NAME_RENEWED_ABI)
        except DeserializationError as e:
            log.error(f'Failed to decode ENS name renewed event in {context.transaction.tx_hash!s} due to {e!s}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        fullname = _save_hash_mappings_get_fullname(name=decoded_data[0], tx_hash=context.transaction.tx_hash)  # noqa: E501
        logged_cost = from_wei(decoded_data[1])  # logs msg.value for new controller and actual cost for old  # noqa: E501
        expires = decoded_data[2]
        is_old_controller = context.tx_log.address == ENS_REGISTRAR_CONTROLLER_1
        expected_addresses = {context.tx_log.address}
        if context.transaction.to_address is not None:
            expected_addresses.add(context.transaction.to_address)

        refund_event_idx, refund_amount = None, ZERO
        for idx, event in enumerate(context.decoded_events):
            if (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset == A_ETH and
                event.address in expected_addresses
            ):
                refund_event_idx = idx
                refund_amount = event.amount
                break

        # Old controller logs actual net cost after refund, so a refunded payment spent
        # logged_cost + refund_amount while an unrefunded payment (e.g. with an unrelated
        # RECEIVE in a batch) spent logged_cost. New controller logs brutto msg.value.
        # Some extensions go through a wrapper contract that forwards payment to the
        # registrar controller emitting this event, so also match the tx recipient.
        spend_targets: list[tuple[FVal, bool]] = []
        if is_old_controller and refund_event_idx is not None:
            spend_targets.append((logged_cost + refund_amount, True))
        spend_targets.append((
            logged_cost,
            (
                not is_old_controller and
                refund_event_idx is not None and
                logged_cost >= refund_amount
            ),
        ))

        matched_spend: EvmEvent | None = None
        consume_refund = False
        for target_amount, target_consumes_refund in spend_targets:
            if (matched_spend := next((
                event for event in context.decoded_events
                if (
                    event.event_type == HistoryEventType.SPEND and
                    event.asset == A_ETH and
                    event.amount == target_amount and
                    event.address in expected_addresses
                )
            ), None)) is not None:
                consume_refund = target_consumes_refund
                break

        if matched_spend is not None:
            if consume_refund:
                matched_spend.amount -= refund_amount  # get correct amount spent
            matched_spend.event_type = HistoryEventType.RENEW
            matched_spend.event_subtype = HistoryEventSubType.NONE
            matched_spend.counterparty = CPT_ENS
            matched_spend.notes = f'Renew ENS name {fullname} for {matched_spend.amount} ETH until {self.timestamp_to_date(expires)}'  # noqa: E501
            matched_spend.extra_data = {'name': fullname, 'expires': expires}
        elif self.base.is_tracked(context.transaction.from_address):
            if not is_old_controller and ZERO < refund_amount <= logged_cost:
                renewal_amount = logged_cost - refund_amount
                consume_refund = True
            else:
                renewal_amount = logged_cost

            context.decoded_events.append(self.base.make_event_from_transaction(
                transaction=context.transaction,
                tx_log=context.tx_log,
                event_type=HistoryEventType.RENEW,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=renewal_amount,
                location_label=context.transaction.from_address,
                notes=f'Renew ENS name {fullname} for {renewal_amount} ETH until {self.timestamp_to_date(expires)}',  # noqa: E501
                counterparty=CPT_ENS,
                address=context.transaction.to_address,
                extra_data={'name': fullname, 'expires': expires},
            ))

        if consume_refund and refund_event_idx is not None:
            del context.decoded_events[refund_event_idx]
        return DEFAULT_EVM_DECODING_OUTPUT

    def _get_name_to_show(self, node: bytes, context: DecoderContext) -> str | None:
        """Try to find the name associated with the ENS namehash/node that is being modified

        Returns the fullname
        """
        namehash = '0x' + node.hex()
        queried_graph = False
        with GlobalDBHandler().conn.read_ctx() as cursor:
            name_to_show = globaldb_get_unique_cache_value(cursor=cursor, key_parts=(CacheType.ENS_NAMEHASH, namehash))  # noqa: E501

        if name_to_show is None:  # ask the graph
            try:
                result = self.graph.query(
                    querystr=f'query{{domains(first:1, where:{{id:"{namehash}"}}){{name}}}}')
                name_to_show = result['domains'][0]['name']
                queried_graph = True
            except (RemoteError, KeyError, IndexError) as e:
                msg = str(e)
                if isinstance(e, KeyError):
                    msg = f'Missing key {msg}'
                log.error(
                    f'Failed to query graph for namehash to ENS name in '
                    f'{context.transaction} due to {msg} '
                    f'during decoding events. Not adding name to event',
                )
            except APIKeyNotConfigured as e:
                log.warning(
                    f'Not adding name to ENS event in {context.transaction} since '
                    f'The Graph cannot be queried. {e}',
                )
            else:
                if '].addr.reverse' in name_to_show:  # then this node is not a namehash
                    try:  # this kind of result can be returned by the graph query and means we need to do reverse resolution  # noqa: E501
                        name_to_show = self.ethereum.contracts.contract(ENS_REVERSE_RESOLVER).call(
                            node_inquirer=self.ethereum,
                            method_name='name',
                            arguments=[node],
                        )
                    except RemoteError as e:
                        log.debug(f'Failed to reverse resolve ENS name: {e!s}')
                        return None

        elif queried_graph:  # if we successfully asked the graph, save the mapping
            _save_hash_mappings_get_fullname(name=name_to_show[:-4], tx_hash=context.transaction.tx_hash)  # noqa: E501

        return name_to_show or None  # Return None if name_to_show is blank

    def _migrated_labelhashes(self, context: DecoderContext) -> set[bytes]:
        """Labelhashes of the names that the transaction migrates from ENS v1 to v2"""
        return {
            log_entry.topics[2] for log_entry in context.all_logs
            if (
                log_entry.address == ENS_V2_ETH_REGISTRY and
                log_entry.topics[0] == LABEL_REGISTERED and
                bytes_to_address(log_entry.topics[3]) in MIGRATION_CONTROLLERS
            )
        }

    def _decode_ens_registry_with_fallback_event(self, context: DecoderContext) -> EvmDecodingOutput:  # noqa: E501
        """The v1 registry logs emitted when a name is migrated to v2 only describe moving the
        name to the migration controller and clearing its resolver. They are covered by the
        migration event so don't decode them separately."""
        if context.tx_log.topics[0] in (NEW_OWNER, NEW_RESOLVER) and len(
            labelhashes := self._migrated_labelhashes(context),
        ) != 0:
            if context.tx_log.topics[0] == NEW_OWNER:
                is_migration_log = (
                    context.tx_log.topics[1] == ETH_NODE and
                    context.tx_log.topics[2] in labelhashes
                )
            else:
                is_migration_log = context.tx_log.topics[1] in {
                    keccak(ETH_NODE + labelhash) for labelhash in labelhashes
                }

            if is_migration_log:
                return DEFAULT_EVM_DECODING_OUTPUT

        if (  # moving a name to the NameWrapper is part of wrapping it, which is decoded there
            context.tx_log.topics[0] == NEW_OWNER and
            bytes_to_address(context.tx_log.data[:32]) == ENS_NAME_WRAPPER and
            self._find_name_wrapped_log(
                node=keccak(context.tx_log.topics[1] + context.tx_log.topics[2]),
                context=context,
            ) is not None
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        return super()._decode_ens_registry_with_fallback_event(context)

    def _decode_v2_registry_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the migration of a name from ENS v1 to ENS v2. The v2 registry logs a
        LabelRegistered with the migration controller as sender when that happens.

        The migration is represented by the v1 ERC-721 that leaves the user, or by the NameWrapper
        token if the name was wrapped. The ERC-1155 token
        of the v2 name is decoded as any other token that is received.
        """
        if (
            context.tx_log.topics[0] != LABEL_REGISTERED or
            bytes_to_address(context.tx_log.topics[3]) not in MIGRATION_CONTROLLERS
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        try:
            _, decoded_data = decode_event_data_abi_str(context.tx_log, LABEL_REGISTERED_ABI)
        except DeserializationError as e:
            log.error('Failed to decode ENS v2 label registered event', tx_hash=str(context.transaction.tx_hash), error=str(e))  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        fullname = _save_hash_mappings_get_fullname(name=decoded_data[0], tx_hash=context.transaction.tx_hash)  # noqa: E501
        new_owner, expires = decoded_data[1], decoded_data[2]
        v1_asset_ids = {  # the ERC721 of the name, or its NameWrapper token if it is wrapped
            f'eip155:1/erc721:{ENS_BASE_REGISTRAR_IMPLEMENTATION}/{int.from_bytes(context.tx_log.topics[2])}',
            _wrapped_name_identifier(_eth_name_node(context.tx_log.topics[2])),
        }
        for event in context.decoded_events:
            if event.event_type == HistoryEventType.SPEND and event.asset.identifier in v1_asset_ids:  # noqa: E501
                event.event_type = HistoryEventType.MIGRATE
                event.event_subtype = HistoryEventSubType.SPEND
                event.counterparty = CPT_ENS
                event.notes = f'Migrate ENS name {fullname} to ENS v2'
                if new_owner != event.location_label:
                    event.notes += f' with new owner {new_owner}'
                event.extra_data = {'name': fullname, 'expires': expires}
                return DEFAULT_EVM_DECODING_OUTPUT

        # The v1 token was not decoded, e.g. another account sent it. Still note the migration
        if self.base.is_tracked(new_owner):
            location_label = new_owner
        elif self.base.is_tracked(context.transaction.from_address):
            location_label = context.transaction.from_address
        else:
            return DEFAULT_EVM_DECODING_OUTPUT

        return EvmDecodingOutput(events=[self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=location_label,
            notes=f'Migrate ENS name {fullname} to ENS v2',
            counterparty=CPT_ENS,
            address=context.tx_log.address,
            extra_data={'name': fullname, 'expires': expires},
        )])

    def _decode_hca_factory_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the deployment of the user's ENS v2 account contract"""
        if (
            context.tx_log.topics[0] != HCA_DEPLOYED or
            not self.base.is_tracked(owner := bytes_to_address(context.tx_log.topics[2]))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        return EvmDecodingOutput(events=[self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=owner,
            notes=f'Create ENS v2 account contract {bytes_to_address(context.tx_log.topics[1])}',
            counterparty=CPT_ENS,
            address=context.tx_log.address,
        )])

    @staticmethod
    def _find_name_wrapped_log(node: bytes, context: DecoderContext) -> EvmTxReceiptLog | None:
        """The NameWrapped log of the node, if the transaction wraps its name"""
        return next((
            log_entry for log_entry in context.all_logs
            if (
                log_entry.address == ENS_NAME_WRAPPER and
                len(log_entry.topics) == 2 and
                log_entry.topics[0] == NAME_WRAPPED and
                log_entry.topics[1] == node
            )
        ), None)

    def _wrapped_name(self, node: bytes, context: DecoderContext) -> str | None:
        """Full name of a node of the NameWrapper. A transaction that wraps the name logs it,
        so it is saved to the cache from there. Else it comes from the cache or the graph."""
        if (wrapped_log := self._find_name_wrapped_log(node=node, context=context)) is not None:
            try:
                raw_name = decode_abi(NAME_WRAPPED_DATA_TYPES, wrapped_log.data)[0]
            except DecodingError as e:
                log.error('Failed to decode ENS NameWrapped log', tx_hash=str(context.transaction.tx_hash), error=str(e))  # noqa: E501
            else:
                if (name := _decode_dns_name(raw_name)) is not None:
                    with GlobalDBHandler().conn.write_ctx() as write_cursor:
                        globaldb_set_unique_cache_value(
                            write_cursor=write_cursor,
                            key_parts=(CacheType.ENS_NAMEHASH, '0x' + node.hex()),
                            value=name,
                        )
                    return name

        return self._get_name_to_show(node=node, context=context)

    def _decode_wrapped_name_transfer(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the transfer of NameWrapper tokens as ENS names. Each token is a wrapped name
        and its id is the namehash of the name. Minting and burning them is decoded further
        when the NameWrapped and NameUnwrapped logs that follow are decoded."""
        if (
            len(context.tx_log.topics) != 4 or  # operator, from and to are indexed
            not self.base.any_tracked((
                from_address := bytes_to_address(context.tx_log.topics[2]),
                to_address := bytes_to_address(context.tx_log.topics[3]),
            ))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        token_ids: Sequence[int]
        amounts: Sequence[int]
        try:
            if context.tx_log.topics[0] == ERC1155_TRANSFER_SINGLE:
                token_id, amount = decode_abi(('uint256', 'uint256'), context.tx_log.data)
                token_ids, amounts = (token_id,), (amount,)
            else:
                token_ids, amounts = decode_abi(('uint256[]', 'uint256[]'), context.tx_log.data)
        except DecodingError as e:
            log.error('Failed to decode ENS NameWrapper transfer', tx_hash=str(context.transaction.tx_hash), error=str(e))  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        events: list[EvmEvent] = []
        encounter = self.base.nft_encounter(context.transaction, from_address, to_address)
        for token_id, amount_raw in zip(token_ids, amounts, strict=False):
            if amount_raw == 0:
                continue

            token = get_or_create_evm_token(
                userdb=self.database,
                evm_address=ENS_NAME_WRAPPER,
                chain_id=ChainID.ETHEREUM,
                token_kind=TokenKind.ERC1155,
                symbol=WRAPPED_NAME_SYMBOL,
                name=WRAPPED_NAME_TOKEN_NAME,
                collectible_id=str(token_id),
                evm_inquirer=self.ethereum,
                encounter=encounter,
                skip_spam_check=True,  # the NameWrapper is the ENS contract for names
            )
            if (event := self.base.decode_erc1155_transfer(
                token=token,
                amount_raw=amount_raw,
                from_address=from_address,
                to_address=to_address,
                sequence_index=(
                    self.base.get_sequence_index(context.tx_log) if len(events) == 0
                    else self.base.get_additional_sequence_index(context.tx_log)
                ),
                transaction=context.transaction,
            )) is None:
                continue

            name = self._wrapped_name(node=token_id.to_bytes(32), context=context)
            name_str = name if name is not None else f'with id {token_id}'
            if from_address == ZERO_ADDRESS:
                event.notes = f'Receive wrapped ENS name {name_str}'
            elif to_address == ZERO_ADDRESS:
                event.notes = f'Burn wrapped ENS name {name_str}'
            elif event.event_type == HistoryEventType.RECEIVE:
                event.notes = f'Receive wrapped ENS name {name_str} from {from_address} to {to_address}'  # noqa: E501
            else:
                verb = 'Send' if event.event_type == HistoryEventType.SPEND else 'Transfer'
                event.notes = f'{verb} wrapped ENS name {name_str} from {from_address} to {to_address}'  # noqa: E501

            event.counterparty = CPT_ENS
            events.append(event)

        return EvmDecodingOutput(events=events)

    def _decode_name_wrapped(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the wrapping of a name, or the creation of a wrapped subname.

        Wrapping a .eth name sends its ERC721 to the NameWrapper, which mints a token for it.
        Names registered by the current registrar controller are wrapped too, and the
        registration is decoded when its log comes later.
        """
        node = context.tx_log.topics[1]
        try:
            owner = to_checksum_address(decode_abi(NAME_WRAPPED_DATA_TYPES, context.tx_log.data)[1])  # noqa: E501
        except DecodingError as e:
            log.error('Failed to decode ENS NameWrapped log', tx_hash=str(context.transaction.tx_hash), error=str(e))  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        name = self._wrapped_name(node=node, context=context)
        name_str = name if name is not None else f'with namehash 0x{node.hex()}'
        wrapped_identifier = _wrapped_name_identifier(node)
        receive_event = deposit_event = None
        for event in context.decoded_events:
            if (
                event.event_type == HistoryEventType.RECEIVE and
                event.asset.identifier == wrapped_identifier and
                event.address == ZERO_ADDRESS
            ):
                receive_event = event
            elif (
                event.event_type == HistoryEventType.SPEND and
                event.address == ENS_NAME_WRAPPER and
                tokenid_belongs_to_collection(
                    token_identifier=event.asset.identifier,
                    collection_identifier=f'eip155:1/erc721:{ENS_BASE_REGISTRAR_IMPLEMENTATION}',
                ) and
                _eth_name_node(int(tokenid_to_collectible_id(event.asset.identifier) or 0).to_bytes(32)) == node  # noqa: E501
            ):
                deposit_event = event

        if deposit_event is not None:
            deposit_event.event_type = HistoryEventType.DEPOSIT
            deposit_event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
            deposit_event.counterparty = CPT_ENS
            deposit_event.notes = f'Wrap ENS name {name_str}'
            if receive_event is not None:
                receive_event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                maybe_reshuffle_events(
                    ordered_events=[deposit_event, receive_event],
                    events_list=context.decoded_events,
                )
            return DEFAULT_EVM_DECODING_OUTPUT

        is_subname = name is not None and not (name.endswith('.eth') and name.count('.') == 1)
        is_new_subname = any(  # the parent owner created it through the NameWrapper
            log_entry.address == ENS_REGISTRY_WITH_FALLBACK and
            len(log_entry.topics) == 3 and
            log_entry.topics[0] == NEW_OWNER and
            keccak(log_entry.topics[1] + log_entry.topics[2]) == node and
            bytes_to_address(log_entry.data[:32]) == ENS_NAME_WRAPPER
            for log_entry in context.all_logs
        ) if is_subname else False
        if receive_event is not None:
            if is_new_subname:
                receive_event.notes = f'Receive ENS subname {name_str}'
            elif is_subname:  # an existing name that is not a .eth name is wrapped
                receive_event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                receive_event.notes = f'Wrap ENS name {name_str}'
            return DEFAULT_EVM_DECODING_OUTPUT

        if is_new_subname and self.base.is_tracked(context.transaction.from_address):
            return EvmDecodingOutput(events=[self.base.make_event_from_transaction(
                transaction=context.transaction,
                tx_log=context.tx_log,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ZERO,
                location_label=context.transaction.from_address,
                notes=f'Create ENS subname {name_str} for {owner}',
                counterparty=CPT_ENS,
                address=context.tx_log.address,
            )])

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_name_unwrapped(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the unwrapping of a name, where its NameWrapper token is burned. For a .eth
        name its ERC721 is sent to the registrant afterwards, see _decode_name_transfer, and the
        owner in the log is the controller of the name in the registry.

        Without that ERC721, a zero owner means the token is only burned: the name is registered
        again and a new token is minted later in the transaction, or the parent owner removes the
        subname. With it, the registrant unwrapped the name and left it without a controller."""
        node = context.tx_log.topics[1]
        wrapped_identifier = _wrapped_name_identifier(node)
        if (burn_event := next((  # the burn logged right before, as a name can be burned twice
            event for event in reversed(context.decoded_events)
            if (
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset.identifier == wrapped_identifier and
                event.address == ZERO_ADDRESS
            )
        ), None)) is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        name = self._wrapped_name(node=node, context=context)
        name_str = name if name is not None else f'with namehash 0x{node.hex()}'
        owner = bytes_to_address(context.tx_log.data[:32])
        next_wrapped_log = next((  # a new token of the name is minted from here on
            log_entry for log_entry in context.all_logs
            if (
                log_entry.log_index > context.tx_log.log_index and
                log_entry.address == ENS_NAME_WRAPPER and
                len(log_entry.topics) == 2 and
                log_entry.topics[0] == NAME_WRAPPED and
                log_entry.topics[1] == node
            )
        ), None)
        registrant = next((
            bytes_to_address(log_entry.topics[2]) for log_entry in context.all_logs
            if (
                context.tx_log.log_index < log_entry.log_index and
                (next_wrapped_log is None or log_entry.log_index < next_wrapped_log.log_index) and
                log_entry.address == ENS_BASE_REGISTRAR_IMPLEMENTATION and
                len(log_entry.topics) == 4 and
                log_entry.topics[0] == ERC20_OR_ERC721_TRANSFER and
                bytes_to_address(log_entry.topics[1]) == ENS_NAME_WRAPPER and
                _eth_name_node(log_entry.topics[3]) == node
            )
        ), None)
        if registrant is None and owner == ZERO_ADDRESS:
            if next_wrapped_log is not None:
                burn_event.notes = f'Burn wrapped ENS name {name_str}, replaced by a new registration'  # noqa: E501
            else:
                burn_event.notes = f'Remove wrapped ENS name {name_str}'
            return DEFAULT_EVM_DECODING_OUTPUT

        burn_event.event_subtype = HistoryEventSubType.RETURN_WRAPPED
        burn_event.notes = f'Unwrap ENS name {name_str}'
        if registrant is None:  # not a .eth name, so the owner in the registry owns it
            if owner != burn_event.location_label:
                burn_event.notes += f' with new owner {owner}'
            return DEFAULT_EVM_DECODING_OUTPUT

        if registrant != burn_event.location_label:
            burn_event.notes += f' to {registrant}'
        if owner == ZERO_ADDRESS:
            burn_event.notes += ' with no controller'
        elif owner != registrant:
            burn_event.notes += f' with {owner} as controller'
        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_name_transfer(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the ERC721 transfer of a .eth name. When the NameWrapper sends it while the
        name is unwrapped in the same transaction, it is what the user gets back."""
        output = super()._decode_name_transfer(context)
        if (
            not output.events or
            (event := output.events[0]).event_type != HistoryEventType.RECEIVE or
            bytes_to_address(context.tx_log.topics[1]) != ENS_NAME_WRAPPER
        ):
            return output

        wrapped_identifier = _wrapped_name_identifier(_eth_name_node(context.tx_log.topics[3]))
        if not any(
            x.asset.identifier == wrapped_identifier and
            x.event_subtype == HistoryEventSubType.RETURN_WRAPPED
            for x in context.decoded_events
        ):
            return output

        label_hash = '0x' + context.tx_log.topics[3].hex()
        if (name := self._maybe_get_labelhash_name(context=context, label_hash=label_hash)) is None:  # noqa: E501
            name = f'with label hash {label_hash}'
        elif not name.endswith('.eth'):
            name = f'{name}.eth'

        event.event_type = HistoryEventType.WITHDRAWAL
        event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
        event.notes = f'Receive ENS name {name} from unwrapping'
        return output

    def _decode_name_wrapper_fuses_or_expiry(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the fuses or expiry that the owner or the parent owner of a wrapped name sets.
        Wrapping a name logs its fuses and expiry in NameWrapped only, so these logs are always
        a separate change."""
        if (
            len(context.tx_log.topics) != 2 or
            not self.base.is_tracked(context.transaction.from_address)
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        node = context.tx_log.topics[1]

        name = self._wrapped_name(node=node, context=context)
        name_str = name if name is not None else f'with namehash 0x{node.hex()}'
        value = int.from_bytes(context.tx_log.data[:32])
        if context.tx_log.topics[0] == FUSES_SET:
            fuses = ', '.join(label for bit, label in NAME_WRAPPER_FUSES if value & bit) or 'none'
            notes = f'Set fuses of ENS name {name_str} to {fuses}'
        elif value >= MAX_DATE_TIMESTAMP:
            notes = f'Extend expiry of ENS name {name_str} so that it never expires'
        else:
            notes = f'Extend expiry of ENS name {name_str} until {self.timestamp_to_date(Timestamp(value))}'  # noqa: E501

        return EvmDecodingOutput(events=[self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=context.transaction.from_address,
            notes=notes,
            counterparty=CPT_ENS,
            address=context.tx_log.address,
        )])

    def _decode_name_wrapper_event(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] in (ERC1155_TRANSFER_SINGLE, ERC1155_TRANSFER_BATCH):
            return self._decode_wrapped_name_transfer(context)
        if context.tx_log.topics[0] == NAME_WRAPPED:
            return self._decode_name_wrapped(context)
        if context.tx_log.topics[0] == NAME_UNWRAPPED:
            return self._decode_name_unwrapped(context)
        if context.tx_log.topics[0] in (FUSES_SET, EXPIRY_EXTENDED):
            return self._decode_name_wrapper_fuses_or_expiry(context)

        return DEFAULT_EVM_DECODING_OUTPUT

    # -- DecoderInterface methods

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {
            ENS_GOVERNOR: (self._decode_governance,),
            ENS_REGISTRAR_CONTROLLER_1: (self._decode_ens_registrar_event,),
            ENS_REGISTRAR_CONTROLLER_2: (self._decode_ens_registrar_event,),
            ENS_BASE_REGISTRAR_IMPLEMENTATION: (self._decode_name_transfer,),
            ENS_NAME_WRAPPER: (self._decode_name_wrapper_event,),
            ENS_REGISTRY_WITH_FALLBACK: (self._decode_ens_registry_with_fallback_event,),
            ENS_V2_ETH_REGISTRY: (self._decode_v2_registry_event,),
            ENS_V2_HCA_FACTORY: (self._decode_hca_factory_event,),
            ENS_PUBLIC_RESOLVER_2_ADDRESS: (self._decode_ens_public_resolver_events,),
            ENS_PUBLIC_RESOLVER_3_ADDRESS: (self._decode_ens_public_resolver_events,),
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (ENS_CPT_DETAILS,)
