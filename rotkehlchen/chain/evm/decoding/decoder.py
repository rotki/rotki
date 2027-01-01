import logging
import operator
import time
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from itertools import chain
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from eth_abi import decode as decode_abi
from eth_abi.exceptions import DecodingError
from web3.exceptions import Web3Exception

from rotkehlchen.api.websockets.typedefs import (
    UserMessageOperation,
    UserMessageRecord,
    WSMessageType,
)
from rotkehlchen.assets.spam_assets import (
    check_token_impersonates_dangerous_tokens,
    is_spam_contract,
)
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    get_evm_token,
    get_or_create_evm_token,
    token_normalized_value,
)
from rotkehlchen.chain.decoding.constants import CPT_GAS, MIN_LOGS_PROCESSED_TO_SLEEP
from rotkehlchen.chain.decoding.decoder import TransactionDecoder, decoding_lock
from rotkehlchen.chain.decoding.types import CounterpartyDetails, DecodingRulesBase
from rotkehlchen.chain.decoding.utils import decode_safely, maybe_reshuffle_events
from rotkehlchen.chain.evm.constants import GENESIS_HASH, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.balancer.snapshot import (
    balancer_snapshot_addresses,
    import_balancer_snapshot_for_activity,
)
from rotkehlchen.chain.evm.decoding.balancer.v3.constants import BALANCER_V3_SUPPORTED_CHAINS
from rotkehlchen.chain.evm.decoding.balancer.v3.decoder import Balancerv3CommonDecoder
from rotkehlchen.chain.evm.decoding.beefy_finance.constants import SUPPORTED_BEEFY_CHAINS
from rotkehlchen.chain.evm.decoding.beefy_finance.decoder import BeefyFinanceCommonDecoder
from rotkehlchen.chain.evm.decoding.connext.constants import CONNEXT_NXTP_MANAGERS
from rotkehlchen.chain.evm.decoding.connext.decoder import ConnextDecoder
from rotkehlchen.chain.evm.decoding.cowswap.constants import COWSWAP_SUPPORTED_CHAINS_WITHOUT_VCOW
from rotkehlchen.chain.evm.decoding.cowswap.decoder import CowswapCommonDecoder
from rotkehlchen.chain.evm.decoding.erc4337.decoder import Erc4337Decoder
from rotkehlchen.chain.evm.decoding.etherfi.constants import ETHERFI_CASH_CHAINS
from rotkehlchen.chain.evm.decoding.etherfi.decoder import EtherfiCashCommonDecoder
from rotkehlchen.chain.evm.decoding.fluid.constants import FLUID_SUPPORTED_CHAINS
from rotkehlchen.chain.evm.decoding.fluid.decoder import FluidCommonDecoder
from rotkehlchen.chain.evm.decoding.flying_tulip.ftusd.constants import (
    FLYING_TULIP_FTUSD_DEPLOYMENTS,
)
from rotkehlchen.chain.evm.decoding.flying_tulip.ftusd.decoder import (
    FlyingTulipFtusdCommonDecoder,
)
from rotkehlchen.chain.evm.decoding.flying_tulip.lend.constants import (
    FLYING_TULIP_LEND_DEPLOYMENTS,
)
from rotkehlchen.chain.evm.decoding.flying_tulip.lend.decoder import (
    FlyingTulipLendCommonDecoder,
)
from rotkehlchen.chain.evm.decoding.flying_tulip.put.constants import (
    FLYING_TULIP_PUT_DEPLOYMENTS,
)
from rotkehlchen.chain.evm.decoding.flying_tulip.put.decoder import (
    FlyingTulipPutCommonDecoder,
)
from rotkehlchen.chain.evm.decoding.frankencoin.savings.constants import (
    SUPPORTED_ZCHF_SAVINGS_CHAINS,
)
from rotkehlchen.chain.evm.decoding.frankencoin.savings.decoder import (
    FrankencoinSavingsCommonDecoder,
)
from rotkehlchen.chain.evm.decoding.interfaces import ReloadableDecoderMixin
from rotkehlchen.chain.evm.decoding.kiln.constants import KILN_DEFI_VAULT_BEACONS
from rotkehlchen.chain.evm.decoding.kiln.decoder import KilnDefiCommonDecoder
from rotkehlchen.chain.evm.decoding.lifi.decoder import LifiDecoder
from rotkehlchen.chain.evm.decoding.oneinch.v5.decoder import Oneinchv5Decoder
from rotkehlchen.chain.evm.decoding.oneinch.v6.decoder import Oneinchv6Decoder
from rotkehlchen.chain.evm.decoding.open_ocean.decoder import OpenOceanDecoder
from rotkehlchen.chain.evm.decoding.pendle.constants import (
    PENDLE_SUPPORTED_CHAINS_WITHOUT_ETHEREUM,
)
from rotkehlchen.chain.evm.decoding.pendle.decoder import PendleCommonDecoder
from rotkehlchen.chain.evm.decoding.privacy_pools.constants import PRIVACY_POOLS_DEPLOYMENTS
from rotkehlchen.chain.evm.decoding.privacy_pools.decoder import PrivacyPoolsDecoder
from rotkehlchen.chain.evm.decoding.rainbow.constants import RAINBOW_SUPPORTED_CHAINS
from rotkehlchen.chain.evm.decoding.rainbow.decoder import RainbowDecoder
from rotkehlchen.chain.evm.decoding.relay.constants import RELAY_SOLVERS
from rotkehlchen.chain.evm.decoding.relay.decoder import RelayDecoder
from rotkehlchen.chain.evm.decoding.safe.decoder import SafemultisigDecoder
from rotkehlchen.chain.evm.decoding.socket_bridge.decoder import SocketBridgeDecoder
from rotkehlchen.chain.evm.decoding.stakedao.constants import (
    STAKEDAO_SUPPORTED_CHAINS_WITHOUT_CLAIMS,
)
from rotkehlchen.chain.evm.decoding.stakedao.decoder import StakedaoCommonDecoder
from rotkehlchen.chain.evm.decoding.superfluid.constants import CFA_V1_ADDRESSES
from rotkehlchen.chain.evm.decoding.superfluid.decoder import SuperfluidCommonDecoder
from rotkehlchen.chain.evm.decoding.symbiosis.constants import SYMBIOSIS_DEPLOYMENTS
from rotkehlchen.chain.evm.decoding.symbiosis.decoder import SymbiosisDecoder
from rotkehlchen.chain.evm.decoding.weth.constants import (
    CHAINS_WITH_SPECIAL_WETH,
    CHAINS_WITHOUT_NATIVE_ETH,
)
from rotkehlchen.chain.evm.decoding.weth.decoder import WethDecoder
from rotkehlchen.chain.evm.decoding_trace import (
    DECODING_TRACE,
    DecodingTrace,
    InternalPaymentsChanged,
    get_decoding_trace,
)
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.smart_accounts import executed_by_smart_account
from rotkehlchen.chain.evm.structures import EvmTransactionContext
from rotkehlchen.chain.evm.token_query_failures import (
    TokenQueryFailures,
    track_token_query_failures,
)
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import ZERO
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import (
    DBTransactionsExcludedHashesFilter,
    EvmEventFilterQuery,
    EvmTransactionsNotDecodedFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import (
    InputError,
    ModuleLoadingError,
    NotERC20Conformant,
    NotERC721Conformant,
    RemoteError,
    TokenQueryFailed,
)
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.auto_notes import SELF_TX_TEMPLATE
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import (
    location_from_chain,
    location_from_chain_id,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.premium.premium import Premium, has_premium_check
from rotkehlchen.tasks.assets import (
    MULTISEND_SPAM_THRESHOLD,
    detect_tokens_from_decoded_events,
)
from rotkehlchen.types import (
    EVM_TOKEN_KINDS_TYPE,
    SPAM_PROTOCOL,
    ChainID,
    ChecksumEvmAddress,
    EvmTransaction,
    EVMTxHash,
    TokenKind,
)
from rotkehlchen.user_messages import Internal, NetworkFailure
from rotkehlchen.utils.misc import (
    address_to_bytes32,
    bytes_to_address,
    from_wei,
    get_chunks,
    ts_now,
)

from .constants import (
    CPT_ACCOUNT_DELEGATION,
    ERC20_OR_ERC721_APPROVE,
    ERC20_OR_ERC721_TRANSFER,
    ERC1155_DECIMALS,
    ERC1155_POSITION_CONTRACTS,
    ERC1155_TRANSFER_BATCH,
    ERC1155_TRANSFER_SINGLE,
    OUTGOING_EVENT_TYPES,
)
from .merkl.decoder import MerklDecoder
from .structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    FAILED_ENRICHMENT_OUTPUT,
    ActionItem,
    DecoderContext,
    EnricherContext,
    EvmDecodingOutput,
    TransferEnrichmentOutput,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from rotkehlchen.assets.asset import AssetWithOracles, EvmToken
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer, EvmNodeInquirerWithProxies
    from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
    from rotkehlchen.chain.evm.transactions import EvmTransactions
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.externalapis.beaconchain.service import BeaconChain
    from rotkehlchen.externalapis.monerium import Monerium
    from rotkehlchen.history.events.structures.evm_event import EvmEvent

    from .base import BaseEvmDecoderTools, BaseEvmDecoderToolsWithProxy
    from .interfaces import EvmDecoderInterface

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)
# Larger batches save little time and retain large receipts for longer.
TRANSACTION_READ_BATCH_SIZE: Final = 50
ZERO_ADDRESS_TOPIC: Final = address_to_bytes32(ZERO_ADDRESS)


class EventDecoderFunction(Protocol):
    """Event rules forward strict error handling when invoking nested enrichment rules."""

    def __call__(
            self,
            token: EvmToken | None,
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            action_items: list[ActionItem],
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,
    ) -> EvmDecodingOutput:
        ...


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=True)
class EvmDecodingRules(DecodingRulesBase):
    address_mappings: dict[ChecksumEvmAddress, tuple[Any, ...]]
    event_rules: list[EventDecoderFunction]
    input_data_rules: dict[bytes, dict[bytes, Callable]]
    token_enricher_rules: list[Callable]  # enrichers to run for token transfers
    # rules to run after the main decoding loop. post_decoding_rules is a mapping of
    # counterparties to tuples of the rules that need to be executed.
    post_decoding_rules: dict[str, list[tuple[int, Callable]]]
    # rules to run after the full batch of txs are decoded. Maps a counterparty
    # to a tuple of rules to apply
    post_processing_rules: dict[str, tuple[Callable]]
    all_counterparties: set[CounterpartyDetails]
    addresses_to_counterparties: dict[ChecksumEvmAddress, str]

    def __add__(self, other: EvmDecodingRules) -> EvmDecodingRules:
        if not isinstance(other, EvmDecodingRules):
            raise TypeError(
                f'Can only add EvmDecodingRules to EvmDecodingRules. Got {type(other)}',
            )

        intersection = set(other.input_data_rules).intersection(set(self.input_data_rules))
        if len(intersection) != 0:
            raise ValueError(f'Input data duplicates found in decoding rules for {intersection}')

        return EvmDecodingRules(
            address_mappings=self.address_mappings | other.address_mappings,
            event_rules=self.event_rules + other.event_rules,
            input_data_rules=self.input_data_rules | other.input_data_rules,
            token_enricher_rules=self.token_enricher_rules + other.token_enricher_rules,
            post_decoding_rules=self.post_decoding_rules | other.post_decoding_rules,
            post_processing_rules=self.post_processing_rules | other.post_processing_rules,
            all_counterparties=self.all_counterparties | other.all_counterparties,
            addresses_to_counterparties=self.addresses_to_counterparties | other.addresses_to_counterparties,  # noqa: E501
        )


class EVMTransactionDecoder(TransactionDecoder['EvmTransaction', EvmDecodingRules, 'EvmDecoderInterface', 'EVMTxHash', 'EvmEvent', EvmTransactionContext, 'BaseEvmDecoderTools', DBEvmTx, EvmEventFilterQuery, EvmTransactionsNotDecodedFilterQuery], ABC):  # noqa: E501

    def __init__(
            self,
            database: DBHandler,
            evm_inquirer: EvmNodeInquirer,
            transactions: EvmTransactions,
            value_asset: AssetWithOracles,
            event_rules: list[EventDecoderFunction],
            misc_counterparties: list[CounterpartyDetails],
            base_tools: BaseEvmDecoderTools,
            premium: Premium | None = None,
            dbevmtx_class: type[DBEvmTx] = DBEvmTx,
            addresses_exceptions: dict[ChecksumEvmAddress, int] | None = None,
            beacon_chain: BeaconChain | None = None,
            monerium: Monerium | None = None,
    ):
        """
        Initialize an evm chain transaction decoder module for a particular chain.

        `value_asset` is the asset that is normally transferred at value transfers
        and the one that is spent for gas in this chain

        `event_rules` is a list of callables to act as decoding rules for all tx
        receipt logs decoding for the particular chain

        `misc_counterparties` is a list of counterparties not associated with any specific
        decoder that should be included for this decoder modules.

        `premium` is the Premium object for checking user limits

        `addresses_exceptions` is a dict of address to the block number at which we should start
        ignoring transfers for that address. It was introduced to ignore events for monerium
        legacy tokens.
        """
        self.evm_inquirer = evm_inquirer
        self.transactions = transactions
        self.beacon_chain = beacon_chain
        self.monerium = monerium
        self.dbevents = DBHistoryEvents(database)
        self.addresses_exceptions = addresses_exceptions or {}
        self._token_rules: dict[bytes, EventDecoderFunction] = {
            ERC20_OR_ERC721_APPROVE: self._maybe_decode_erc20_approve,
            ERC20_OR_ERC721_TRANSFER: self._maybe_decode_erc20_721_transfer,
            ERC1155_TRANSFER_SINGLE: self._maybe_decode_erc1155_transfer,
            ERC1155_TRANSFER_BATCH: self._maybe_decode_erc1155_transfer,
        }
        # Result of _is_spam_nft_transfer per contract, for the transaction being decoded
        self._nft_spam_verdicts: dict[tuple[ChecksumEvmAddress, TokenKind], bool | None] = {}
        self._tracked_erc20_contracts: set[ChecksumEvmAddress] | None = None
        TransactionDecoder.__init__(
            self=self,
            database=database,
            dbtx=dbevmtx_class(database),
            tx_mappings_table='evm_tx_mappings',
            undecoded_tx_query_lock=transactions.undecoded_tx_query_lock,
            chain_name=evm_inquirer.chain_name,
            value_asset=value_asset,
            rules=EvmDecodingRules(
                address_mappings={},
                event_rules=event_rules.copy(),
                input_data_rules={},
                token_enricher_rules=[],
                post_decoding_rules={},
                post_processing_rules={},
                all_counterparties=set(misc_counterparties),
                addresses_to_counterparties={},
            ),
            premium=premium,
            base_tools=base_tools,
            misc_counterparties=misc_counterparties,
            possible_decoding_exceptions=(
                NotERC721Conformant,
                NotERC20Conformant,
                Web3Exception,
                DecodingError,
            ),
        )

    def _add_builtin_decoders(self, rules: EvmDecodingRules) -> None:
        """Adds decoders that should be built-in for every EVM decoding run

        Think: Perhaps we can move them under a specific directory and use the
        normal loading?
        """
        self._add_single_decoder(class_name='Erc4337', decoder_class=Erc4337Decoder, rules=rules)
        self._add_single_decoder(class_name='Safemultisig', decoder_class=SafemultisigDecoder, rules=rules)  # noqa: E501
        self._add_single_decoder(class_name='Oneinchv5', decoder_class=Oneinchv5Decoder, rules=rules)  # noqa: E501
        self._add_single_decoder(class_name='Oneinchv6', decoder_class=Oneinchv6Decoder, rules=rules)  # noqa: E501
        self._add_single_decoder(class_name='SocketBridgeDecoder', decoder_class=SocketBridgeDecoder, rules=rules)  # noqa: E501
        self._add_single_decoder(class_name='Lifi', decoder_class=LifiDecoder, rules=rules)
        if (connext_managers := CONNEXT_NXTP_MANAGERS.get(self.evm_inquirer.chain_id)) is not None:
            self._add_single_decoder(
                class_name='Connext',
                decoder_class=ConnextDecoder,
                rules=rules,
                decoder_args=(connext_managers,),
            )
        if (symbiosis_deployment := SYMBIOSIS_DEPLOYMENTS.get(self.evm_inquirer.chain_id)) is not None:  # noqa: E501
            self._add_single_decoder(
                class_name='Symbiosis',
                decoder_class=SymbiosisDecoder,
                rules=rules,
                decoder_args=(symbiosis_deployment,),
            )
        if (relay_solvers := RELAY_SOLVERS.get(self.evm_inquirer.chain_id)) is not None:
            self._add_single_decoder(
                class_name='Relay',
                decoder_class=RelayDecoder,
                rules=rules,
                decoder_args=(relay_solvers,),
            )
        if (privacy_pools_deployment := PRIVACY_POOLS_DEPLOYMENTS.get(self.evm_inquirer.chain_id)) is not None:  # noqa: E501
            self._add_single_decoder(
                class_name='PrivacyPools',
                decoder_class=PrivacyPoolsDecoder,
                rules=rules,
                decoder_args=(privacy_pools_deployment,),
            )
        if self.evm_inquirer.chain_id in SUPPORTED_BEEFY_CHAINS:
            self._add_single_decoder(class_name='BeefyFinance', decoder_class=BeefyFinanceCommonDecoder, rules=rules)  # noqa: E501
        if self.evm_inquirer.chain_id in ETHERFI_CASH_CHAINS:
            self._add_single_decoder(class_name='EtherfiCash', decoder_class=EtherfiCashCommonDecoder, rules=rules)  # noqa: E501
        if self.evm_inquirer.chain_id in SUPPORTED_ZCHF_SAVINGS_CHAINS:
            self._add_single_decoder(class_name='FrankencoinSavings', decoder_class=FrankencoinSavingsCommonDecoder, rules=rules)  # noqa: E501
        if self.evm_inquirer.chain_id in FLYING_TULIP_FTUSD_DEPLOYMENTS:
            self._add_single_decoder(class_name='FlyingTulipFtusd', decoder_class=FlyingTulipFtusdCommonDecoder, rules=rules)  # noqa: E501
        if self.evm_inquirer.chain_id in FLYING_TULIP_LEND_DEPLOYMENTS:
            self._add_single_decoder(class_name='FlyingTulipLend', decoder_class=FlyingTulipLendCommonDecoder, rules=rules)  # noqa: E501
        if self.evm_inquirer.chain_id in FLYING_TULIP_PUT_DEPLOYMENTS:
            self._add_single_decoder(class_name='FlyingTulipPut', decoder_class=FlyingTulipPutCommonDecoder, rules=rules)  # noqa: E501
        if self.evm_inquirer.chain_id in FLUID_SUPPORTED_CHAINS:
            self._add_single_decoder(class_name='Fluid', decoder_class=FluidCommonDecoder, rules=rules)  # noqa: E501
        if self.evm_inquirer.chain_id in KILN_DEFI_VAULT_BEACONS:
            self._add_single_decoder(class_name='KilnDefi', decoder_class=KilnDefiCommonDecoder, rules=rules)  # noqa: E501
        self._add_single_decoder(class_name='Merkl', decoder_class=MerklDecoder, rules=rules)
        if self.evm_inquirer.chain_id in CFA_V1_ADDRESSES:
            self._add_single_decoder(class_name='Superfluid', decoder_class=SuperfluidCommonDecoder, rules=rules)  # noqa: E501

        # Excluding Gnosis and Polygon PoS because they dont have ETH as native token
        # Also arb and scroll because they don't follow the weth9 design
        if self.evm_inquirer.chain_id not in CHAINS_WITHOUT_NATIVE_ETH | CHAINS_WITH_SPECIAL_WETH:
            self._add_single_decoder(
                class_name='Weth',
                decoder_class=WethDecoder,
                rules=rules,
            )

        # Add the Rainbow decoder if the chain is supported
        if self.evm_inquirer.chain_id in RAINBOW_SUPPORTED_CHAINS:
            self._add_single_decoder(
                class_name='RainbowDecoder',
                decoder_class=RainbowDecoder,
                rules=rules,
            )

        if self.evm_inquirer.chain_id in PENDLE_SUPPORTED_CHAINS_WITHOUT_ETHEREUM:
            self._add_single_decoder(
                class_name='Pendle',
                decoder_class=PendleCommonDecoder,
                rules=rules,
            )

        if self.evm_inquirer.chain_id in STAKEDAO_SUPPORTED_CHAINS_WITHOUT_CLAIMS:
            self._add_single_decoder(
                class_name='Stakedao',
                decoder_class=StakedaoCommonDecoder,
                rules=rules,
            )

        if self.evm_inquirer.chain_id != ChainID.ARBITRUM_ONE:
            self._add_single_decoder(  # in arbitrum one openocean has extra logic
                class_name='OpenOcean',
                decoder_class=OpenOceanDecoder,
                rules=rules,
            )

        if self.evm_inquirer.chain_id in BALANCER_V3_SUPPORTED_CHAINS:
            self._add_single_decoder(
                class_name='Balancerv3',
                decoder_class=Balancerv3CommonDecoder,
                rules=rules,
            )

        if self.evm_inquirer.chain_id in COWSWAP_SUPPORTED_CHAINS_WITHOUT_VCOW:
            self._add_single_decoder(
                class_name='Cowswap',
                decoder_class=CowswapCommonDecoder,
                rules=rules,
            )

    def _add_single_decoder(
            self,
            class_name: str,
            decoder_class: type[EvmDecoderInterface],
            rules: EvmDecodingRules,
            decoder_args: tuple[Any, ...] = (),
    ) -> None:
        """Initialize a single decoder, add it to the set of decoders to use
        and append its rules to the passed rules
        """
        if class_name in self.decoders:
            raise ModuleLoadingError(f'{self.chain_name} decoder with name {class_name} already loaded')  # noqa: E501

        if class_name == 'Eth2':
            decoder_args = (self.beacon_chain,)
        elif class_name == 'Monerium':
            decoder_args = (self.monerium,)

        try:  # not giving kwargs since, kwargs name can differ
            self.decoders[class_name] = decoder_class(
                self.evm_inquirer,  # evm_inquirer
                self.base,  # base_tools
                self.msg_aggregator,  # msg_aggregator
                *decoder_args,
            )
        except (UnknownAsset, WrongAssetType) as e:
            self.msg_aggregator.add_error(
                f'Failed at initialization of {self.evm_inquirer.chain_name} '
                f'{class_name} decoder due to asset mismatch: {e!s}',
                classification=Internal(operation=UserMessageOperation.DECODER_INITIALIZATION),
                subject=location_from_chain_id(self.evm_inquirer.chain_id),
            )
            return
        except (NotERC721Conformant, NotERC20Conformant):
            self.msg_aggregator.add_error(
                f'Failed at initialization of {self.evm_inquirer.chain_name} '
                f'{class_name} decoder due to non conformant token',
                classification=Internal(operation=UserMessageOperation.DECODER_INITIALIZATION),
                subject=location_from_chain_id(self.evm_inquirer.chain_id),
            )
            return

        new_input_data_rules = self.decoders[class_name].decoding_by_input_data()
        new_address_to_decoders = self.decoders[class_name].addresses_to_decoders()
        new_address_to_counterparties = self.decoders[class_name].addresses_to_counterparties()

        if __debug__:  # sanity checks for now only in debug as decoders are constant
            for new_struct, main_struct, type_name in (
                    (new_input_data_rules, rules.input_data_rules, 'input_data_rules'),
                    (new_address_to_decoders, rules.address_mappings, 'address_mappings'),
                    (new_address_to_counterparties, rules.addresses_to_counterparties, 'address_to_counterparties'),  # noqa: E501
            ):
                self.assert_keys_are_unique(new_struct=new_struct, main_struct=main_struct, class_name=class_name, type_name=type_name)  # noqa: E501

        rules.address_mappings.update(new_address_to_decoders)
        rules.event_rules.extend(self.decoders[class_name].decoding_rules())
        rules.input_data_rules.update(new_input_data_rules)
        rules.token_enricher_rules.extend(self.decoders[class_name].enricher_rules())
        rules.post_decoding_rules.update(self.decoders[class_name].post_decoding_rules())
        rules.post_processing_rules.update(self.decoders[class_name].post_processing_rules())
        rules.all_counterparties.update(self.decoders[class_name].counterparties())
        rules.addresses_to_counterparties.update(new_address_to_counterparties)
        self._chain_specific_decoder_initialization(self.decoders[class_name])

    @staticmethod
    def _load_default_decoding_rules() -> EvmDecodingRules:
        return EvmDecodingRules(
            address_mappings={},
            event_rules=[],
            input_data_rules={},
            token_enricher_rules=[],
            post_decoding_rules={},
            post_processing_rules={},
            all_counterparties=set(),
            addresses_to_counterparties={},
        )

    def _get_tx_not_decoded_filter_query(
            self,
            limit: int | None,
            retry_deferred: bool = False,
    ) -> EvmTransactionsNotDecodedFilterQuery:
        """Leave out the transactions deferred recently since a token query failed, unless
        retry_deferred. See _defer_on_token_query_failure."""
        filter_query = EvmTransactionsNotDecodedFilterQuery.make(
            limit=limit,
            chain_id=self.evm_inquirer.chain_id,
        )
        if retry_deferred is False and len(deferred := self.database.pending_txs_tracker.get_token_query_deferred_hashes(  # noqa: E501
            blockchain=self.evm_inquirer.blockchain,
            now=ts_now(),
        )) != 0:
            filter_query.filters.append(DBTransactionsExcludedHashesFilter(
                and_op=True,
                tx_hashes=deferred,
            ))
        return filter_query

    def _prepare_retry_of_deferred(self) -> None:
        """Query again the tokens whose query failed recently, since the nodes may be back.
        A failure in this run still stops the next queries of that token."""
        self.evm_inquirer.forget_token_query_failures()

    def _reload_single_decoder(self, cursor: DBCursor, decoder: EvmDecoderInterface) -> None:
        """Reload data for a single decoder"""
        super()._reload_single_decoder(cursor=cursor, decoder=decoder)
        if isinstance(decoder, ReloadableDecoderMixin):
            try:
                new_mappings = decoder.reload_data()
            except RemoteError as e:
                counterparty = decoder.counterparties()[0].label
                log.error(f'Failed to query remote information for {counterparty} due to {e}')
                self.msg_aggregator.add_error(
                    f'Failed to update cache for {counterparty} due to a '
                    'network error. A re-decoding might be required if information '
                    'was not up to date.',
                    classification=NetworkFailure(
                        record=UserMessageRecord.PROTOCOL_CACHE,
                        error=str(e),
                    ),
                    subject=location_from_chain_id(self.evm_inquirer.chain_id),
                )
                return

            if new_mappings is not None:
                self.rules.address_mappings.update(new_mappings)
                self.rules.addresses_to_counterparties.update(decoder.addresses_to_counterparties())

    def try_all_rules(
            self,
            token: EvmToken | None,
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            action_items: list[ActionItem],
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,
    ) -> EvmDecodingOutput | None:
        """
        Execute event rules for the current tx log. Returns None when no
        new event or actions need to be propagated.
        """
        if len(tx_log.topics) == 0:
            return None  # ignore anonymous events

        token_rule = self._token_rules.get(tx_log.topics[0])
        rules = self.rules.event_rules
        for rule in rules if token_rule is None else chain((token_rule,), rules):
            decoding_output, err = decode_safely(
                handled_exceptions=self.possible_decoding_exceptions,
                msg_aggregator=self.msg_aggregator,
                tx_reference=transaction.tx_hash,
                blockchain=self.evm_inquirer.blockchain,
                func=rule,
                raise_on_error=strict,
                strict=strict,
                token=token,
                tx_log=tx_log,
                transaction=transaction,
                decoded_events=decoded_events,
                action_items=action_items,
                all_logs=all_logs,
            )
            if err:
                continue

            if (
                decoding_output.events or
                len(decoding_output.action_items) > 0 or
                decoding_output.process_swaps
            ):
                return decoding_output

        return None

    def decode_by_address_rules(
            self,
            context: DecoderContext,
            strict: bool = False,
    ) -> EvmDecodingOutput:
        """
        Sees if the log is on an address for which we have specific decoders and calls it

        Should catch all underlying errors these decoders will raise. So far known are:
        - DeserializationError
        - ConversionError
        - UnknownAsset
        """
        mapping_result = self.rules.address_mappings.get(context.tx_log.address)
        if mapping_result is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        method, *args = mapping_result
        result, err = decode_safely(  # can't used named arguments with *args
            self.possible_decoding_exceptions,
            self.msg_aggregator,
            self.evm_inquirer.blockchain,
            method,
            context.transaction.tx_hash,
            *(context, *args),
            raise_on_error=strict,
        )
        if err:
            return DEFAULT_EVM_DECODING_OUTPUT

        return result

    def run_all_post_decoding_rules(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
            counterparties: set[str],
            strict: bool = False,
    ) -> tuple[list[EvmEvent], bool]:
        """
        The post-decoding rules list consists of tuples (priority, rule) and must be
        sorted by priority in ascending order. The higher the priority number the later
        the rule is run.
        Matches post decoding rules to all matched counterparties propagated for decoding
        from the decoding/enriching rules and also the counterparties associated with the
        transaction to_address field. If to_address doesn't match a known counterparty
        (e.g. ERC-4337 EntryPoint, Safe, or other intermediaries), falls back to scanning
        all decoded event addresses for counterparty matches.
        Returns a tuple containing the list of decoded events and a boolean flag indicating
        whether any post-decoding rules ran successfully and may have modified the events.
        """
        maybe_modified = False
        if transaction.to_address is not None:
            if (address_counterparty := self.rules.addresses_to_counterparties.get(transaction.to_address)) is not None:  # noqa: E501
                counterparties.add(address_counterparty)
            else:  # to_address didn't match any known protocol (e.g. ERC-4337, Safe, delegation)
                for addy in {event.address for event in decoded_events if event.address is not None}:  # noqa: E501
                    if (address_counterparty := self.rules.addresses_to_counterparties.get(addy)) is not None:  # noqa: E501
                        counterparties.add(address_counterparty)

        rules = self._chain_specific_post_decoding_rules(transaction)
        # get the rules that need to be applied by counterparty
        for counterparty in counterparties:
            new_rules = self.rules.post_decoding_rules.get(counterparty)
            if new_rules is not None:
                rules.extend(new_rules)

        # Sort post decoding rules by priority (which is the first element of the tuple)
        rules.sort(key=operator.itemgetter(0))
        for _, rule in rules:
            original_len = len(decoded_events)
            result_events, is_err = decode_safely(
                handled_exceptions=self.possible_decoding_exceptions,
                msg_aggregator=self.msg_aggregator,
                tx_reference=transaction.tx_hash,
                blockchain=self.evm_inquirer.blockchain,
                func=rule,
                raise_on_error=strict,
                transaction=transaction,
                decoded_events=decoded_events,
                all_logs=all_logs,
            )
            if not is_err:  # post decoding appends and returns to decoded events if successful
                maybe_modified = True
                decoded_events = result_events
                if len(decoded_events) > original_len:
                    break  # an event was added, so let's break out of post decoding

        return decoded_events, maybe_modified

    def _decode_transaction(
            self,
            transaction: EvmTransaction,
            tx_receipt: EvmTxReceipt,
            write_buffer: list[tuple[list[EvmEvent], str, int]] | None = None,
            strict: bool = False,
    ) -> tuple[list[EvmEvent], bool, set[str] | None]:
        """
        Decodes an evm transaction and its receipt and saves result in the DB.
        If write_buffer is given the DB write is deferred into it instead.
        With strict=True, rule errors propagate instead of returning partial decoding results.

        If a token query fails to reach the nodes while decoding, nothing is written and the
        transaction is left undecoded to be retried later. See _defer_on_token_query_failure.
        With strict=True the failure is raised instead, since the caller wants complete events
        and nothing is recorded for a retry.

        Returns
        - the list of decoded events
        - a flag which is True if balances refresh is needed
        - A list of decoders to reload or None if no need
        """
        def decode() -> tuple[list[EvmEvent], bool, set[str] | None]:
            with track_token_query_failures() as token_query_failures:
                return self._decode_transaction_logs(
                    transaction=transaction,
                    tx_receipt=tx_receipt,
                    token_query_failures=token_query_failures,
                    write_buffer=write_buffer,
                    strict=strict,
                )

        with DECODING_TRACE.set(DecodingTrace(
            transaction.chain_id, transaction.tx_hash, preview=strict,
        )):
            try:
                return decode()
            except InternalPaymentsChanged:
                # A router fee query completed the trace after native payments were decoded.
                # Restart before any event write, reusing the full trace.
                return decode()

    def _defer_on_token_query_failure(
            self,
            transaction: EvmTransaction,
            token_query_failures: TokenQueryFailures,
            strict: bool,
    ) -> bool:
        """Check before writing the events of a transaction whether a token query failed to
        reach the nodes while decoding it. Its events may then be missing transfers or use
        wrong decimals, so the transaction is recorded as deferred and the caller writes
        nothing, which leaves it undecoded for the periodic decoding to retry it. It stays
        undecoded for as long as its token queries fail, so its events are never written with
        a transfer missing or with default decimals.

        Returns whether the caller should write nothing.

        May raise:
        - TokenQueryFailed if a token query failed and strict is set, which records nothing
        """
        if len(token_query_failures.addresses) == 0:
            if strict is False:
                self.database.pending_txs_tracker.clear_token_query_deferral(
                    blockchain=self.evm_inquirer.blockchain,
                    tx_hash=transaction.tx_hash,
                )
            return False

        if strict:
            raise TokenQueryFailed(
                f'Could not query the details of tokens {sorted(token_query_failures.addresses)} '
                f'while decoding {self.evm_inquirer.chain_name} transaction '
                f'{transaction.tx_hash!s}',
            )

        self.database.pending_txs_tracker.defer_for_token_query(
            blockchain=self.evm_inquirer.blockchain,
            tx_hash=transaction.tx_hash,
            now=ts_now(),
            malformed_addresses=token_query_failures.malformed_addresses,
        )
        log.warning(
            'Not decoding %s transaction %s since the details of tokens %s could not be '
            'queried. It will be decoded once the nodes respond.',
            self.evm_inquirer.chain_name,
            transaction.tx_hash,
            sorted(token_query_failures.addresses),
        )
        return True

    def _maybe_import_balancer_snapshot(self, receipt: EvmTxReceipt) -> None:
        if len(addresses := balancer_snapshot_addresses(self.evm_inquirer.chain_id)) == 0:
            return

        versions = {
            version for tx_log in receipt.logs
            if (version := addresses.get(tx_log.address)) is not None and
            tx_log.address not in self.rules.address_mappings
        }
        for version in versions:
            decoder = self.decoders.get(f'Balancerv{version}')
            if decoder is not None and import_balancer_snapshot_for_activity(
                self.evm_inquirer,
                version,
            ):
                with self.database.conn.read_ctx() as cursor:
                    self._reload_single_decoder(cursor, decoder)

    def _decode_transaction_logs(
            self,
            transaction: EvmTransaction,
            tx_receipt: EvmTxReceipt,
            token_query_failures: TokenQueryFailures,
            write_buffer: list[tuple[list[EvmEvent], str, int]] | None = None,
            strict: bool = False,
    ) -> tuple[list[EvmEvent], bool, set[str] | None]:
        """Decode the transaction and its receipt and save the result. See _decode_transaction"""
        log.debug(f'Starting decoding of transaction {transaction.tx_hash!s} logs at {self.evm_inquirer.chain_name}')  # noqa: E501
        # The caller (_get_or_decode_transaction_events -> _maybe_load_or_purge_events_from_db)
        # already resolved and cached the db_id on the transaction, so avoid opening a read
        # transaction just to read it back. Only query if it is somehow still unknown.
        if transaction.db_id == -1:
            with self.database.conn.read_ctx() as read_cursor:
                tx_id = transaction.get_or_query_db_id(read_cursor)
        else:
            tx_id = transaction.db_id

        tx_receipt = tx_receipt.without_system_logs()
        self._maybe_import_balancer_snapshot(tx_receipt)
        self.base.reset_sequence_counter(tx_receipt)
        self._nft_spam_verdicts.clear()
        self._tracked_erc20_contracts = None
        # check if any eth transfer happened in the transaction, including in internal transactions
        events = self._maybe_decode_simple_transactions(transaction, tx_receipt, tx_id=tx_id)
        action_items: list[ActionItem] = []
        counterparties = set()
        refresh_balances = False
        reload_decoders = None
        process_swaps = False

        # Check if any rules should run due to the 4bytes signature of the input data
        fourbytes = transaction.input_data[:4]
        input_data_rules = self.rules.input_data_rules.get(fourbytes)
        monerium_special_handling_event = False
        # decode transaction logs from the receipt
        for idx, tx_log in enumerate(tx_receipt.logs):
            if (
                monerium_special_handling_event is False and
                self.addresses_exceptions and
                (block_number := self.addresses_exceptions.get(tx_log.address)) is not None and
                block_number < transaction.block_number
            ):
                # for the special case of monerium tokens detect while iterating over the log
                # events if we have in the transaction a legacy transfer and set the flag.
                # We use this flag to avoid iterating twice over the events searching
                # for legacy transfers.
                monerium_special_handling_event = True

            if (idx + 1) % MIN_LOGS_PROCESSED_TO_SLEEP == 0:
                checkpoint()  # cancellation checkpoint of the decoding loop
                time.sleep(0)

            context = DecoderContext(
                tx_log=tx_log,
                transaction=transaction,
                decoded_events=events,
                all_logs=tx_receipt.logs,
                action_items=action_items,
            )
            if input_data_rules and len(tx_log.topics) != 0 and (input_rule := input_data_rules.get(tx_log.topics[0])) is not None:  # noqa: E501
                result, is_err = decode_safely(
                    handled_exceptions=self.possible_decoding_exceptions,
                    msg_aggregator=self.msg_aggregator,
                    tx_reference=context.transaction.tx_hash,
                    blockchain=self.evm_inquirer.blockchain,
                    func=input_rule,
                    raise_on_error=strict,
                    context=context,
                )
                if not is_err and result.events:
                    events.extend(result.events)
                    continue  # since the input data rule found events for this log

            decoding_output = self.decode_by_address_rules(context, strict=strict)
            if decoding_output.stop_processing is True:
                if self._defer_on_token_query_failure(transaction, token_query_failures, strict):
                    return [], False, None

                self._write_new_tx_events_to_the_db(
                    events=[],
                    action_id=transaction.identifier,
                    db_id=tx_id,
                    write_buffer=write_buffer,
                )
                return [], False, None  # We determined this transaction is full of unnecessary log events and should all be skipped. Saves processing time.  # noqa: E501
            if decoding_output.refresh_balances is True:
                refresh_balances = True
            if decoding_output.reload_decoders is not None:
                reload_decoders = decoding_output.reload_decoders
            if decoding_output.process_swaps:
                process_swaps = True

            action_items.extend(decoding_output.action_items)
            if decoding_output.matched_counterparty is not None:
                counterparties.add(decoding_output.matched_counterparty)
            if decoding_output.events:
                events.extend(decoding_output.events)
                continue

            # Only resolve the token for transfer/approval logs, since the erc20/721 transfer and
            # approve built-ins are the only event rules that consume it (all other rules mark it
            # unused). For any other log the lookup would be wasted: misses are not cached
            # (resolver re-raises UnknownAsset), so a non-token emitter (pool/router/vault) would
            # trigger an uncached global-DB query on every decode.
            token = None
            if len(tx_log.topics) != 0 and tx_log.topics[0] in (ERC20_OR_ERC721_TRANSFER, ERC20_OR_ERC721_APPROVE):  # noqa: E501
                token = get_evm_token(
                    evm_address=tx_log.address,
                    chain_id=self.evm_inquirer.chain_id,
                )

            rules_decoding_output = self.try_all_rules(
                strict=strict,
                token=token,
                tx_log=tx_log,
                transaction=transaction,
                decoded_events=events,
                action_items=action_items,
                all_logs=tx_receipt.logs,
            )
            if rules_decoding_output is not None:
                if rules_decoding_output.refresh_balances is True:
                    refresh_balances = True
                action_items.extend(rules_decoding_output.action_items)
                if rules_decoding_output.matched_counterparty is not None:
                    counterparties.add(rules_decoding_output.matched_counterparty)
                if rules_decoding_output.events is not None:
                    events.extend(rules_decoding_output.events)
                if rules_decoding_output.process_swaps:
                    process_swaps = True

        if monerium_special_handling_event is True:
            # When events that need special handling exist iterate over the decoded events and
            # exchange the legacy assets by the v2 assets. Also delete v2 events to
            # avoid duplications. In the case of this exception handling, v2 events exist only
            # for the case of interacting with the v1 tokens since interacting
            # with v2 doesn't emit v1 transfers.
            replacement_assets = frozenset(self.base.exceptions_mappings.values())
            potential_duplicates_map = defaultdict(list)
            for event in events:
                if (replacement := self.base.exceptions_mappings.get(event.asset.identifier)) is not None:  # noqa: E501
                    event.asset = replacement  # otherwise change the asset
                    potential_duplicates_map[replacement, event.amount, event.maybe_get_direction()].append(event)  # noqa: E501

                elif event.asset.identifier in replacement_assets:
                    potential_duplicates_map[event.asset, event.amount, event.maybe_get_direction()].append(event)  # noqa: E501

            eventids_to_remove = set()
            for potential_duplicates in potential_duplicates_map.values():
                if len(potential_duplicates) != 2:
                    continue

                if (
                        potential_duplicates[0].asset == potential_duplicates[1].asset and
                        potential_duplicates[0].amount == potential_duplicates[1].amount and
                        potential_duplicates[0].event_type == potential_duplicates[1].event_type and  # noqa: E501
                        potential_duplicates[0].event_subtype == potential_duplicates[1].event_subtype and  # noqa: E501
                        potential_duplicates[0].counterparty == potential_duplicates[1].counterparty  # noqa: E501
                ):
                    eventids_to_remove.add(potential_duplicates[0].sequence_index)
                    continue

                # else just choose the one that has not been decoded
                for duplicate in potential_duplicates:
                    if duplicate.counterparty is not None:
                        continue  # keep events that have been decoded properly

                    eventids_to_remove.add(duplicate.sequence_index)  # using sequence index since identifier does not exist here  # noqa: E501
                    break

            new_events = [x for x in events if x.sequence_index not in eventids_to_remove]
            events = new_events

        # should run after monerium special handling as in paraswap decoder, during post-decoding,
        # the extra EURe event receive is seen as a receival
        events, maybe_modified = self.run_all_post_decoding_rules(
            strict=strict,
            transaction=transaction,
            decoded_events=events,
            all_logs=tx_receipt.logs,
            counterparties=counterparties,
        )
        if maybe_modified:
            process_swaps = True  # a swap may have been created in post decoding

        if len(events) == 0 and (eth_event := self._get_eth_transfer_event(transaction)) is not None:  # noqa: E501
            events = [eth_event]

        # Process swaps after the monerium handling to avoid interpreting duplicate
        # transfers as part of a multi swap.
        events = sorted(events, key=lambda x: x.sequence_index, reverse=False)
        if process_swaps:
            events = self._process_swaps(transaction=transaction, decoded_events=events)

        if (
                tx_receipt.tx_type == 4 and
                transaction.from_address == transaction.to_address and
                transaction.authorization_list is not None
        ):  # if the event is an eip-7702 transaction, we need to add an informational event.
            if (delegated_address := transaction.authorization_list[-1].delegated_address) == ZERO_ADDRESS:  # noqa: E501
                notes = f'Revoke account delegation for {transaction.from_address}'
            else:
                notes = f'Execute account delegation to {delegated_address}'

            events.append(self.base.make_event(
                tx_ref=transaction.tx_hash,
                sequence_index=self.base.get_next_sequence_index(),
                timestamp=transaction.timestamp,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.DELEGATE,
                asset=self.value_asset,
                amount=ZERO,
                location_label=transaction.from_address,
                address=delegated_address,
                notes=notes,
                counterparty=CPT_ACCOUNT_DELEGATION,
            ))

        if self._defer_on_token_query_failure(transaction, token_query_failures, strict):
            return [], False, None

        self._write_new_tx_events_to_the_db(
            events=events,
            action_id=transaction.identifier,
            db_id=tx_id,
            write_buffer=write_buffer,
        )
        return events, refresh_balances, reload_decoders  # Propagate for post processing in the caller  # noqa: E501

    def decode_transaction_without_persistence(
            self,
            transaction: EvmTransaction,
            tx_receipt: EvmTxReceipt,
            reload: bool = True,
    ) -> list[EvmEvent]:
        """Generate the events for a transaction without replacing its saved events.

        The regular decoder's deferred-write path is used so sequence-index normalization is
        identical to a persisted decode. The buffer is deliberately discarded, leaving both the
        history events and the transaction's decoded marker unchanged.

        Rule failures propagate instead of returning partially decoded events.
        """
        with decoding_lock(self.undecoded_tx_query_lock):
            if reload:
                with self.database.conn.read_ctx() as cursor:
                    self.reload_data(cursor)

            events, _refresh_balances, _reload_decoders = self._decode_transaction(
                transaction=transaction,
                tx_receipt=tx_receipt,
                write_buffer=[],
                strict=True,
            )
        return events

    def _decode_transaction_hashes(
            self,
            ignore_cache: bool,
            tx_hashes: list[EVMTxHash],
            events: list[EvmEvent] | None = None,
            send_ws_notifications: bool = False,
            delete_customized: bool = False,
            retry_deferred: bool = False,
    ) -> tuple[bool, list[EvmEvent]]:
        refresh_balances, new_events = super()._decode_transaction_hashes(
            ignore_cache=ignore_cache,
            tx_hashes=tx_hashes,
            events=events,
            send_ws_notifications=send_ws_notifications,
            delete_customized=delete_customized,
            retry_deferred=retry_deferred,
        )
        self._post_process(
            refresh_balances=refresh_balances,
            events=[x for x in new_events if x.counterparty in self.rules.post_processing_rules],
        )
        detect_tokens_from_decoded_events(
            database=self.database,
            evm_inquirer=self.evm_inquirer,
            events=new_events,
        )
        return refresh_balances, new_events

    def _get_or_decode_transaction_events(
            self,
            transaction: EvmTransaction,
            tx_receipt: EvmTxReceipt,
            ignore_cache: bool,
            delete_customized: bool = False,
            write_buffer: list[tuple[list[EvmEvent], str, int]] | None = None,
    ) -> tuple[list[EvmEvent], bool, set[str] | None]:
        """
        Get a transaction's events if existing in the DB or decode them.
        If write_buffer is given the decoded events' DB write is deferred into it.
        Returns:
        - the list of decoded events
        - a flag which is True if balances refresh is needed
        - A list of decoders to reload or None if no need
        """
        if (events := self._maybe_load_or_purge_events_from_db(
            transaction=transaction,
            tx_ref=transaction.tx_hash,
            location=location_from_chain(self.evm_inquirer.blockchain),  # type: ignore[arg-type]
            ignore_cache=ignore_cache,
            delete_customized=delete_customized,
        )) is not None:
            return events, False, None

        events, refresh_balances, reload_decoders = self._decode_transaction(
            transaction=transaction,
            tx_receipt=tx_receipt,
            write_buffer=write_buffer,
        )
        self._post_decode_transaction(
            transaction=transaction,
            decoded_events=events,
            write_buffer=write_buffer,
        )
        return events, refresh_balances, reload_decoders

    def _post_decode_transaction(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            write_buffer: list[tuple[list[EvmEvent], str, int]] | None = None,
    ) -> None:
        """Run chain-specific persistence after fresh decoding, excluding previews and cache hits.

        Implementations may flush pending event writes before persisting related events.
        """

    def _maybe_decode_internal_transactions(
            self,
            tx: EvmTransaction,
            tx_receipt: EvmTxReceipt,
            events: list[EvmEvent],
            tx_id: int,
    ) -> None:
        """
        check for internal transactions if the transaction is not canceled. This function mutates
        the events argument.
        """
        if tx_receipt.status is False:
            return

        internal_txs = self.dbtx.get_evm_internal_transactions(
            parent_tx_hash=tx.tx_hash,
            blockchain=self.evm_inquirer.blockchain,
            parent_tx_id=tx_id,
        )
        if (trace := get_decoding_trace(tx.chain_id, tx.tx_hash)) is not None:
            trace.initial = internal_txs
        for internal_tx in internal_txs:
            if internal_tx.to_address is None:
                continue  # can that happen? Internal transaction deploying a contract?
            direction_result = self.base.decode_direction(
                from_address=internal_tx.from_address,
                to_address=internal_tx.to_address,
            )
            if direction_result is None:
                continue

            amount = ZERO if internal_tx.value == 0 else from_wei(FVal(internal_tx.value))
            if amount == ZERO:
                continue

            event_type, event_subtype, location_label, address, counterparty, _ = direction_result
            event = self.base.make_event(
                tx_ref=tx.tx_hash,
                sequence_index=self.base.get_next_sequence_index_pre_decoding(),
                timestamp=tx.timestamp,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=self.value_asset,
                amount=amount,
                location_label=location_label,
                address=address,
                counterparty=counterparty,
            )
            event.notes = event.auto_notes()  # set so that protocol decoders can extend them
            events.append(event)

    def _get_eth_transfer_event(self, tx: EvmTransaction) -> EvmEvent | None:
        direction_result = self.base.decode_direction(
            from_address=tx.from_address,
            to_address=tx.to_address,
        )
        if direction_result is None:
            return None
        event_type, event_subtype, location_label, address, counterparty, _ = direction_result
        event = self.base.make_event(
            tx_ref=tx.tx_hash,
            sequence_index=self.base.get_next_sequence_index_pre_decoding(),
            timestamp=tx.timestamp,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=self.value_asset,
            amount=ZERO if tx.value == 0 else from_wei(FVal(tx.value)),
            location_label=location_label,
            address=address,
            counterparty=counterparty,
        )
        event.notes = event.auto_notes()  # set so that protocol decoders can extend them
        return event

    def _get_transfer_or_approval_token_kind_and_id(
            self,
            tx_log: EvmTxReceiptLog,
    ) -> tuple[EVM_TOKEN_KINDS_TYPE, str | None] | None:
        """Determine if a transfer or approval event is for an erc20 or erc721 token.
        Returns the token kind and id (or None for erc20) in a tuple, or None on error."""
        if self._is_non_conformant_erc721(tx_log.address):
            return TokenKind.ERC721, str(int.from_bytes(tx_log.data[0:32]))  # token_id is in data
        elif len(tx_log.topics) == 3:  # typical ERC20 has 2 indexed args
            return TokenKind.ERC20, None  # no token_id for erc20
        elif len(tx_log.topics) == 4:  # typical ERC721 has 3 indexed args
            return TokenKind.ERC721, str(int.from_bytes(tx_log.topics[3]))  # token_id is in topics
        else:
            log.debug(f'Failed to decode token with address {tx_log.address} due to inability to match token type')  # noqa: E501
            return None

    def _maybe_decode_erc20_approve(
            self,
            token: EvmToken | None,
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],  # pylint: disable=unused-argument
            action_items: list[ActionItem],  # pylint: disable=unused-argument
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,  # pylint: disable=unused-argument
    ) -> EvmDecodingOutput:
        if (
            tx_log.topics[0] != ERC20_OR_ERC721_APPROVE or
            (token_kind_and_id := self._get_transfer_or_approval_token_kind_and_id(tx_log=tx_log)) is None  # noqa: E501
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        token_kind, collectible_id = token_kind_and_id
        if len(tx_log.topics) in (3, 4):
            owner_address = bytes_to_address(tx_log.topics[1])
            spender_address = bytes_to_address(tx_log.topics[2])
            amount_raw = int.from_bytes(tx_log.data)
        elif len(tx_log.topics) == 1 and len(tx_log.data) == 96:  # malformed erc20 approve (finance.vote)  # noqa: E501
            owner_address = bytes_to_address(tx_log.data[:32])
            spender_address = bytes_to_address(tx_log.data[32:64])
            amount_raw = int.from_bytes(tx_log.data[64:])
        else:
            log.debug(
                f'Got an ERC20 approve event with unknown structure '
                f'in transaction {transaction.tx_hash!s}',
            )
            return DEFAULT_EVM_DECODING_OUTPUT

        # Checked before the token is created, since many ERC721 contracts log an Approval for
        # each id they mint, which would create an asset per id sent to someone else.
        if not self.base.any_tracked([owner_address, spender_address]):
            return DEFAULT_EVM_DECODING_OUTPUT

        if token_kind == TokenKind.ERC721:
            try:
                token = self._get_or_create_erc721_token(
                    tx_log=tx_log,
                    participants=(owner_address, spender_address),
                    collectible_id=collectible_id,
                    transaction=transaction,
                    all_logs=all_logs,
                )
            except NotERC721Conformant:
                return DEFAULT_EVM_DECODING_OUTPUT
        elif token is None:
            try:
                token = get_or_create_evm_token(
                    userdb=self.database,
                    evm_address=tx_log.address,
                    chain_id=self.evm_inquirer.chain_id,
                    token_kind=token_kind,
                    collectible_id=collectible_id,
                    evm_inquirer=self.evm_inquirer,
                    encounter=TokenEncounterInfo(tx_ref=transaction.tx_hash),
                )
            except (NotERC20Conformant, NotERC721Conformant):
                return DEFAULT_EVM_DECODING_OUTPUT  # ignore non token transfers for now

        event = self.base.make_event_from_transaction(  # notes are generated, see EvmEvent.auto_notes  # noqa: E501
            transaction=transaction,
            tx_log=tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=token,
            amount=token_normalized_value(token_amount=amount_raw, token=token),
            location_label=owner_address,
            address=spender_address,
        )
        return EvmDecodingOutput(events=[event])

    def _maybe_decode_simple_transactions(
            self,
            tx: EvmTransaction,
            tx_receipt: EvmTxReceipt,
            tx_id: int,
    ) -> list[EvmEvent]:
        """Decodes normal ETH transfers, internal transactions and gas cost payments"""
        events: list[EvmEvent] = []
        # check for gas spent
        direction_result = self.base.decode_direction(tx.from_address, tx.to_address)
        if direction_result is not None:
            event_type, _, location_label, address, _, _ = direction_result
            if event_type in OUTGOING_EVENT_TYPES:
                events.append(self.base.make_event(  # notes are generated, see EvmEvent.auto_notes
                    tx_ref=tx.tx_hash,
                    sequence_index=self.base.get_next_sequence_index_pre_decoding(),
                    timestamp=tx.timestamp,
                    event_type=HistoryEventType.FAIL if tx_receipt.status is False else HistoryEventType.SPEND,  # noqa: E501
                    event_subtype=HistoryEventSubType.FEE,
                    asset=self.value_asset,
                    amount=self._calculate_fees(tx),
                    location_label=location_label,
                    counterparty=CPT_GAS,
                ))

            # Maybe decode an onchain message in the input data
            if (
                len(tx_receipt.logs) == 0 and
                len(tx.input_data) != 0 and
                tx.to_address is not None and
                self.evm_inquirer.is_safe_proxy_or_eoa(tx.to_address)
            ):
                with suppress(UnicodeDecodeError):
                    events.append(self.base.make_event(
                        tx_ref=tx.tx_hash,
                        sequence_index=self.base.get_next_sequence_index_pre_decoding(),
                        timestamp=tx.timestamp,
                        event_type=HistoryEventType.INFORMATIONAL,
                        event_subtype=HistoryEventSubType.MESSAGE,
                        asset=self.value_asset,
                        amount=ZERO,
                        location_label=location_label,
                        notes=f'Message: {tx.input_data.decode()}',
                        address=address,
                    ))

        # Decode internal transactions after gas so gas is always 0 indexed
        self._maybe_decode_internal_transactions(
            tx=tx,
            tx_receipt=tx_receipt,
            events=events,
            tx_id=tx_id,
        )

        if tx_receipt.status is False or direction_result is None:
            # Not any other action to do for failed transactions or transaction where
            # any tracked address is not involved
            return events

        amount = ZERO if tx.value == 0 else from_wei(FVal(tx.value))
        if (
            tx.to_address is not None and
            tx.from_address == tx.to_address and
            self.base.is_tracked(tx.from_address) and
            not (tx.authorization_list is not None and len(tx.authorization_list) > 0)  # AA authorizations are handled with their own event  # noqa: E501
        ):
            notes = None  # generated, see EvmEvent.auto_notes ...
            if amount == ZERO and len(tx.input_data) != 0:  # ... except for a call to self, which the "no value" wording would misdescribe  # noqa: E501
                notes = SELF_TX_TEMPLATE.format(amount=amount, symbol=self.value_asset.symbol)

            events.append(self.base.make_event(
                tx_ref=tx.tx_hash,
                sequence_index=self.base.get_next_sequence_index_pre_decoding(),
                timestamp=tx.timestamp,
                event_type=HistoryEventType.TRANSACTION_TO_SELF,
                event_subtype=HistoryEventSubType.NONE,
                asset=self.value_asset,
                amount=amount,
                location_label=tx.from_address,
                notes=notes,
                address=tx.to_address,
            ))
            return events

        # now decode the actual transaction eth transfer itself
        if tx.to_address is None:
            if not self.base.is_tracked(tx.from_address):
                return events

            event_subtype = HistoryEventSubType.NONE
            if amount != ZERO:
                event_subtype = HistoryEventSubType.SPEND

            events.append(self.base.make_event(  # contract deployment. Notes are generated, see EvmEvent.auto_notes  # noqa: E501
                tx_ref=tx.tx_hash,
                sequence_index=self.base.get_next_sequence_index_pre_decoding(),
                timestamp=tx.timestamp,
                event_type=HistoryEventType.DEPLOY,
                event_subtype=event_subtype,
                asset=self.value_asset,
                amount=amount,
                location_label=tx.from_address,
                address=tx_receipt.contract_address,
            ))
            return events

        if amount == ZERO:
            return events

        if (eth_event := self._get_eth_transfer_event(tx)) is not None:
            events.append(eth_event)
        return events

    def _should_notify_erc20_transfer(
            self,
            tx_log: EvmTxReceiptLog,
            all_logs: list[EvmTxReceiptLog],
    ) -> bool:
        """Only token creation can notify. A router may transfer the token before the user
        receives it, so check the rest of the receipt once for all new intermediate tokens.
        """
        if self._tracked_erc20_contracts is None:
            if self.base.any_tracked((
                bytes_to_address(tx_log.topics[1]), bytes_to_address(tx_log.topics[2]),
            )):
                return True

            self._tracked_erc20_contracts = {
                entry.address for entry in all_logs if (
                    len(entry.topics) == 3 and
                    entry.topics[0] in (ERC20_OR_ERC721_TRANSFER, ERC20_OR_ERC721_APPROVE) and
                    len(entry.topics[1]) == len(entry.topics[2]) == 32 and
                    self.base.any_tracked((
                        bytes_to_address(entry.topics[1]), bytes_to_address(entry.topics[2]),
                    ))
                )
            }

        return tx_log.address in self._tracked_erc20_contracts

    def _maybe_decode_erc20_721_transfer(
            self,
            token: EvmToken | None,
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],  # pylint: disable=unused-argument
            action_items: list[ActionItem],
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,
    ) -> EvmDecodingOutput:
        if (
            len(tx_log.topics) < 3 or
            tx_log.topics[0] != ERC20_OR_ERC721_TRANSFER or
            (token_kind_and_id := self._get_transfer_or_approval_token_kind_and_id(tx_log=tx_log)) is None  # noqa: E501
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        token_kind, collectible_id = token_kind_and_id
        # Each ERC721 id creates a separate asset and notification in a batch transfer.
        # Keep resolving untracked ERC20 hops for swap decoders such as Uniswap V4, which
        # need the intermediate tokens' metadata to reconstruct amounts and fees.
        if token_kind == TokenKind.ERC721:
            participants = (bytes_to_address(tx_log.topics[1]), bytes_to_address(tx_log.topics[2]))
            if not self.base.any_tracked(participants):
                return DEFAULT_EVM_DECODING_OUTPUT

            try:
                found_token = self._get_or_create_erc721_token(
                    tx_log=tx_log,
                    participants=participants,
                    collectible_id=collectible_id,
                    transaction=transaction,
                    all_logs=all_logs,
                )
            except NotERC721Conformant:
                return DEFAULT_EVM_DECODING_OUTPUT
        elif token is None:
            try:
                found_token = get_or_create_evm_token(
                    userdb=self.database,
                    evm_address=tx_log.address,
                    chain_id=self.evm_inquirer.chain_id,
                    token_kind=token_kind,
                    collectible_id=collectible_id,
                    evm_inquirer=self.evm_inquirer,
                    encounter=TokenEncounterInfo(
                        tx_ref=transaction.tx_hash,
                        should_notify=self._should_notify_erc20_transfer(tx_log, all_logs),
                    ),
                )
            except (NotERC20Conformant, NotERC721Conformant):
                return DEFAULT_EVM_DECODING_OUTPUT  # ignore non token transfers for now
        else:
            found_token = token

        check_token_impersonates_dangerous_tokens(
            database=self.database,
            token=found_token,
            native_token=self.evm_inquirer.native_token,
        )

        if (transfer := self.base.decode_erc20_721_transfer(
            token=found_token,
            tx_log=tx_log,
            transaction=transaction,
        )) is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        for idx, action_item in enumerate(action_items):
            if (
                    (action_item.match_log_index is None or action_item.match_log_index == tx_log.log_index) and  # noqa: E501
                    (action_item.asset is None or action_item.asset == found_token) and
                    action_item.from_event_type == transfer.event_type and
                    action_item.from_event_subtype == transfer.event_subtype and
                    (
                        (action_item.amount is None or action_item.amount == transfer.amount) or
                        (
                            action_item.amount_error_tolerance is not None and
                            abs(action_item.amount - transfer.amount) < action_item.amount_error_tolerance  # noqa: E501
                        )
                    ) and
                    (action_item.location_label is None or action_item.location_label == transfer.location_label)  # noqa: E501
            ):
                if action_item.action == 'skip':
                    action_items.pop(idx)
                    return DEFAULT_EVM_DECODING_OUTPUT
                if action_item.action == 'skip & keep':
                    # the action item is skipped but kept in the list of action items. Is used
                    # to propagate information between event decoders and enrichers
                    continue

                # else atm only transform
                if action_item.to_event_type is not None:
                    transfer.event_type = action_item.to_event_type
                if action_item.to_event_subtype is not None:
                    transfer.event_subtype = action_item.to_event_subtype
                if action_item.to_notes is not None:
                    format_kwargs = {}
                    if '{amount}' in action_item.to_notes:
                        format_kwargs['amount'] = str(transfer.amount)
                    if '{symbol}' in action_item.to_notes:
                        format_kwargs['symbol'] = found_token.symbol

                    if len(format_kwargs) != 0:
                        transfer.notes = action_item.to_notes.format(**format_kwargs)
                    else:  # needed since notes may contain {} and not need formatting (eg. Safe{Pass})  # noqa: E501
                        transfer.notes = action_item.to_notes

                if action_item.to_counterparty is not None:
                    transfer.counterparty = action_item.to_counterparty
                if action_item.extra_data is not None:
                    transfer.extra_data = action_item.extra_data
                if action_item.to_address is not None:
                    transfer.address = action_item.to_address
                if action_item.to_location_label is not None:
                    transfer.location_label = action_item.to_location_label

                if action_item.pair_with_next_action_item:
                    if len(action_items) <= idx + 1:
                        log.error(f'At {transaction=} asked for pair with next action item for {action_item=} while there is no more items')  # noqa: E501
                        break

                    action_items[idx + 1].paired_events_data = ([transfer], True)

                if action_item.paired_events_data is not None:
                    # If there is a paired event to this, take care of the order
                    out_events: Sequence[EvmEvent] = [transfer]
                    in_events = action_item.paired_events_data[0]
                    if action_item.paired_events_data[1] is True:
                        out_events = action_item.paired_events_data[0]
                        in_events = [transfer]
                    maybe_reshuffle_events(
                        ordered_events=[*out_events, *in_events],
                        events_list=decoded_events + [transfer],
                    )

                action_items.pop(idx)
                break  # found an action item and acted on it

        # Add additional information to transfers for different protocols
        enrichment_output = self._enrich_protocol_transfers(
            strict=strict,
            context=EnricherContext(
                tx_log=tx_log,
                transaction=transaction,
                action_items=action_items,
                all_logs=all_logs,
                token=found_token,
                event=transfer,
            ),
        )
        return EvmDecodingOutput(
            events=[transfer],
            matched_counterparty=enrichment_output.matched_counterparty,
            refresh_balances=enrichment_output.refresh_balances,
            process_swaps=enrichment_output.process_swaps,
        )

    def _is_spam_nft_transfer(
            self,
            address: ChecksumEvmAddress,
            token_kind: Literal[TokenKind.ERC721, TokenKind.ERC1155],
            transaction: EvmTransaction,
            all_logs: list[EvmTxReceiptLog],
    ) -> bool | None:
        """Check if an ERC721 or ERC1155 token seen for the first time in the transaction is spam.

        Returns False if a tracked account made the transaction, also through a tracked smart
        account, or if the user marked a token of the contract as not being spam. The name of an
        ERC1155 token does not matter then, since real collections can also have a domain in it.
        ERC721 tokens keep the name check. See DBEvmTx._own_transaction_condition for when an
        account made a transaction.

        Returns True if all known tokens of the contract are spam, or if the contract sent tokens
        to many recipients at once. A contract that the user has used in an own transaction is
        never spam due to the recipients. Logs can't tell that by themselves, since a contract
        can log a transfer from any address.

        Returns None in all other cases, where only the name can tell.
        """
        if self.base.is_tracked(transaction.from_address) or any(
            executed_by_smart_account(tx_log=tx_log, is_tracked=self.base.is_tracked)
            for tx_log in all_logs
        ):
            return False

        if (is_spam := is_spam_contract(
            address=address,
            chain_id=self.evm_inquirer.chain_id,
            token_kind=token_kind,
        )) is not None:
            return is_spam

        # the recipient is the third indexed argument of an ERC1155 transfer and the second of
        # an ERC721 one, which also indexes the id and so has four topics like ERC1155. Burns
        # send to the zero address, which is not a recipient.
        recipient_topic, transfer_topics = (
            (2, (ERC20_OR_ERC721_TRANSFER,)) if token_kind == TokenKind.ERC721 else
            (3, (ERC1155_TRANSFER_SINGLE, ERC1155_TRANSFER_BATCH))
        )
        if len({
            tx_log.topics[recipient_topic] for tx_log in all_logs
            if tx_log.address == address and
            len(tx_log.topics) == 4 and
            tx_log.topics[0] in transfer_topics
        } - {ZERO_ADDRESS_TOPIC}) <= MULTISEND_SPAM_THRESHOLD:
            return None

        with self.database.conn.read_ctx() as cursor:
            return None if self.dbtx.user_sent_transaction_with_logs_of(
                cursor=cursor,
                address=address,
                chain_id=self.evm_inquirer.chain_id,
            ) else True

    def _nft_spam_verdict(
            self,
            address: ChecksumEvmAddress,
            token_kind: Literal[TokenKind.ERC721, TokenKind.ERC1155],
            transaction: EvmTransaction,
            all_logs: list[EvmTxReceiptLog],
    ) -> bool | None:
        """Return _is_spam_nft_transfer for the contract, computed once per transaction"""
        if (key := (address, token_kind)) not in self._nft_spam_verdicts:
            self._nft_spam_verdicts[key] = self._is_spam_nft_transfer(
                address=address,
                token_kind=token_kind,
                transaction=transaction,
                all_logs=all_logs,
            )
        return self._nft_spam_verdicts[key]

    def _get_or_create_erc721_token(
            self,
            tx_log: EvmTxReceiptLog,
            participants: tuple[ChecksumEvmAddress, ChecksumEvmAddress],
            collectible_id: str | None,
            transaction: EvmTransaction,
            all_logs: list[EvmTxReceiptLog],
    ) -> EvmToken:
        """Return the ERC721 token of a transfer or approval log, creating it if it is new.

        The decoding loop looks the log's token up as an ERC20, so it can't tell whether this id
        is known. A known id is returned as it is, since giving get_or_create_evm_token a
        protocol edits an existing token without ignoring it. A new one is marked as spam when
        _is_spam_nft_transfer says so, whichever of its logs comes first in the transaction.

        May raise:
        - NotERC721Conformant if the contract is not an ERC721 one
        """
        if (token := get_evm_token(
            evm_address=tx_log.address,
            chain_id=self.evm_inquirer.chain_id,
            token_kind=TokenKind.ERC721,
            collectible_id=collectible_id,
        )) is not None:
            return token

        is_spam = self._nft_spam_verdict(
            address=tx_log.address,
            token_kind=TokenKind.ERC721,
            transaction=transaction,
            all_logs=all_logs,
        )
        return get_or_create_evm_token(
            userdb=self.database,
            evm_address=tx_log.address,
            chain_id=self.evm_inquirer.chain_id,
            token_kind=TokenKind.ERC721,
            collectible_id=collectible_id,
            decimals=0 if is_spam else None,
            protocol=SPAM_PROTOCOL if is_spam is True else None,
            evm_inquirer=None if is_spam else self.evm_inquirer,
            encounter=self.base.nft_encounter(transaction, *participants),
        )

    def _maybe_decode_erc1155_transfer(
            self,
            token: EvmToken | None,  # pylint: disable=unused-argument
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],  # pylint: disable=unused-argument
            action_items: list[ActionItem],  # pylint: disable=unused-argument
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,  # pylint: disable=unused-argument
    ) -> EvmDecodingOutput:
        """Decode the transfer of one or more ERC1155 tokens, with one event per token id"""
        if (
            tx_log.topics[0] not in (ERC1155_TRANSFER_SINGLE, ERC1155_TRANSFER_BATCH) or
            len(tx_log.topics) != 4 or  # operator, from and to are indexed
            tx_log.address in ERC1155_POSITION_CONTRACTS.get(self.evm_inquirer.chain_id, ()) or
            not self.base.any_tracked((
                from_address := bytes_to_address(tx_log.topics[2]),
                to_address := bytes_to_address(tx_log.topics[3]),
            ))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        token_ids: Sequence[int]
        amounts: Sequence[int]
        try:
            if tx_log.topics[0] == ERC1155_TRANSFER_SINGLE:
                token_id, amount = decode_abi(('uint256', 'uint256'), tx_log.data)
                token_ids, amounts = (token_id,), (amount,)
            else:
                token_ids, amounts = decode_abi(('uint256[]', 'uint256[]'), tx_log.data)
        except DecodingError as e:  # any contract can emit a malformed log
            log.warning('Skipping malformed ERC1155 transfer of %s in %s transaction %s: %s', tx_log.address, self.evm_inquirer.chain_name, transaction.tx_hash, e)  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        if len(token_ids) != len(amounts):
            log.warning('Skipping ERC1155 transfer of %s in %s transaction %s with %s ids and %s amounts', tx_log.address, self.evm_inquirer.chain_name, transaction.tx_hash, len(token_ids), len(amounts))  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        events: list[EvmEvent] = []
        encounter = None
        for token_id, amount_raw in zip(token_ids, amounts, strict=True):
            if amount_raw == 0:
                continue  # Zero transfers are useless, so ignoring them

            if (found_token := get_evm_token(
                evm_address=tx_log.address,
                chain_id=self.evm_inquirer.chain_id,
                token_kind=TokenKind.ERC1155,
                collectible_id=str(token_id),
            )) is None:
                if encounter is None:
                    encounter = self.base.nft_encounter(transaction, from_address, to_address)
                is_spam = self._nft_spam_verdict(
                    address=tx_log.address,
                    token_kind=TokenKind.ERC1155,
                    transaction=transaction,
                    all_logs=all_logs,
                )
                found_token = get_or_create_evm_token(
                    userdb=self.database,
                    evm_address=tx_log.address,
                    chain_id=self.evm_inquirer.chain_id,
                    token_kind=TokenKind.ERC1155,
                    collectible_id=str(token_id),
                    decimals=ERC1155_DECIMALS.get((self.evm_inquirer.chain_id, tx_log.address)),
                    protocol=SPAM_PROTOCOL if is_spam else None,
                    evm_inquirer=None if is_spam else self.evm_inquirer,
                    encounter=encounter,
                    skip_spam_check=is_spam is False,
                )

            check_token_impersonates_dangerous_tokens(
                database=self.database,
                token=found_token,
                native_token=self.evm_inquirer.native_token,
            )
            if (event := self.base.decode_erc1155_transfer(
                token=found_token,
                amount_raw=amount_raw,
                from_address=from_address,
                to_address=to_address,
                sequence_index=(
                    self.base.get_sequence_index(tx_log) if len(events) == 0
                    else self.base.get_additional_sequence_index(tx_log)
                ),
                transaction=transaction,
            )) is not None:
                events.append(event)

        return EvmDecodingOutput(events=events)

    def _post_process(self, refresh_balances: bool, events: list[EvmEvent] | None) -> None:
        """
        Method that handles actions that have to be taken after a batch of transactions gets
        decoded.

        First it tries to apply post processing rules to the decoded events. This is used
        for example for monerium and gnosis pay to pull metadata and overwrite the notes
        after having successfully decoded the events.
        Finally it sends a websocket message to the frontend to refresh balances.

        The caller of decode_transactions should call this method after a batch of transactions
        has been decoded.
        """
        if events is not None:
            log.debug('Executing post processing with %s events and refresh_balances=%s', len(events), refresh_balances)  # noqa: E501
            counterparties_to_events = defaultdict(list)
            for event in events:
                if event.counterparty is None:
                    continue
                counterparties_to_events[event.counterparty].append(event)

            has_premium = has_premium_check(premium=self.premium)
            for counterparty, counterparty_events in counterparties_to_events.items():
                for post_processing_fn in self.rules.post_processing_rules.get(counterparty, []):
                    decode_safely(
                        handled_exceptions=self.possible_decoding_exceptions,
                        msg_aggregator=self.msg_aggregator,
                        blockchain=self.evm_inquirer.blockchain,
                        func=post_processing_fn,
                        decoded_events=counterparty_events,
                        has_premium=has_premium,
                    )
        else:
            log.debug(f'Executing post processing with no events and {refresh_balances=}')

        if refresh_balances is True:
            log.debug(f'Sending ws to refresh balances for {self.evm_inquirer.chain_name}')
            self.msg_aggregator.add_message(
                message_type=WSMessageType.REFRESH_BALANCES,
                data={
                    'type': 'blockchain_balances',
                    'blockchain': self.evm_inquirer.chain_id.to_blockchain().serialize(),
                },
            )

    def _transaction_contexts(self, tx_hashes: list[EVMTxHash]) -> Iterator[EvmTransactionContext]:
        """Resolve misses, genesis and fee repairs at their position in the decode loop."""
        if len(tx_hashes) == 1:
            yield self._load_transaction_context(cursor=None, tx_hash=tx_hashes[0])
            return

        conn = self.database.conn
        for batch in get_chunks(tx_hashes, n=TRANSACTION_READ_BATCH_SIZE):
            generation = self.database.evm_transaction_generation
            # A writer may have invalidated the batch but not committed its changes yet.
            if conn.write_task_ident is not None or conn.savepoint_task_ident is not None:
                prefetched = {}
            else:
                with conn.read_snapshot_ctx() as cursor:
                    prefetched = self.transactions.dbevmtx.get_transactions_with_receipts(
                        cursor=cursor,
                        chain_id=self.evm_inquirer.chain_id,
                        tx_hashes=batch,
                    )

            counts = Counter(batch) if len(prefetched) < len(batch) else None
            for tx_hash in batch:
                if (
                    tx_hash == GENESIS_HASH or
                    generation != self.database.evm_transaction_generation or
                    (context := prefetched.get(tx_hash)) is None or (
                        isinstance(context.transaction, L2WithL1FeesTransaction) and
                        context.transaction.l1_fee is None
                    )
                ):
                    yield self._load_transaction_context(cursor=None, tx_hash=tx_hash)
                elif counts is not None and counts[tx_hash] > 1:
                    # Decoders may mutate the receipt. Keep the original for the last occurrence.
                    counts[tx_hash] -= 1
                    yield deepcopy(context)
                else:
                    del prefetched[tx_hash]
                    yield context

    def _load_transaction_context(
            self,
            cursor: DBCursor | None,
            tx_hash: EVMTxHash,
    ) -> EvmTransactionContext:
        try:
            tx, receipt = self.transactions.get_or_create_transaction(
                cursor=cursor,
                tx_hash=tx_hash,
                relevant_address=None,
            )
        except RemoteError as e:
            raise InputError(f'{self.evm_inquirer.chain_name} hash {tx_hash!s} does not correspond to a transaction. {e}') from e  # noqa: E501

        return EvmTransactionContext(transaction=tx, receipt=receipt)

    def _decode_transaction_from_context(
            self,
            context: EvmTransactionContext,
            ignore_cache: bool,
            delete_customized: bool,
            write_buffer: list[tuple[list[EvmEvent], str, int]] | None = None,
    ) -> tuple[list[EvmEvent], bool, set[str] | None]:
        return self._get_or_decode_transaction_events(
            transaction=context.transaction,
            tx_receipt=context.receipt,
            ignore_cache=ignore_cache,
            delete_customized=delete_customized,
            write_buffer=write_buffer,
        )

    def _make_event_filter_query(self, tx_ref: EVMTxHash) -> EvmEventFilterQuery:
        return EvmEventFilterQuery.make(
            tx_hashes=[tx_ref],
            location=location_from_chain_id(self.evm_inquirer.chain_id),
        )

    def _chain_specific_decoder_initialization(
            self,
            decoder: EvmDecoderInterface,  # pylint: disable=unused-argument
    ) -> None:
        """Custom initialization for each decoder, based on the type of EVM chain.

        This is a no-op by default
        """
        return None

    def _chain_specific_post_decoding_rules(
            self,
            transaction: EvmTransaction,  # pylint: disable=unused-argument
    ) -> list[tuple[int, Callable]]:
        """Custom post-decoding rules for specific chains. This is a no-op by default."""
        return []

    def _calculate_fees(self, tx: EvmTransaction) -> FVal:
        """Calculates gas burn based on relevant chain's formula."""
        return from_wei(FVal(tx.gas_used * tx.gas_price))

    def _enrich_protocol_transfers(
            self,
            context: EnricherContext,
            strict: bool = False,
    ) -> TransferEnrichmentOutput:
        """Decode special transfers made by contract execution for example at the moment
        of depositing assets or withdrawing.
        It assumes that the event being decoded has been already filtered and is a transfer.
        Can be overridden by child classes for chain-specific logic."""
        transfer_enrich: TransferEnrichmentOutput
        for enrich_call in self.rules.token_enricher_rules:
            transfer_enrich, err = decode_safely(
                handled_exceptions=self.possible_decoding_exceptions,
                msg_aggregator=self.msg_aggregator,
                tx_reference=context.transaction.tx_hash,
                blockchain=self.evm_inquirer.blockchain,
                func=enrich_call,
                raise_on_error=strict,
                context=context,
            )
            if err:
                continue  # a broken enricher must not hide the ones after it, same as try_all_rules  # noqa: E501

            if transfer_enrich != FAILED_ENRICHMENT_OUTPUT:
                return transfer_enrich

        return FAILED_ENRICHMENT_OUTPUT

    def _create_swap_event(
            self,
            trade_event: EvmEvent,
            spend_event: EvmEvent,
            sequence_index: int,
            event_type: HistoryEventType,
    ) -> EvmEvent:
        """Creates an EvmSwapEvent from trade event data."""
        return EvmSwapEvent(
            tx_ref=trade_event.tx_ref,
            sequence_index=sequence_index,
            timestamp=trade_event.timestamp,
            location=trade_event.location,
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

    # -- methods to be implemented by child classes --

    @staticmethod
    @abstractmethod
    def _is_non_conformant_erc721(address: ChecksumEvmAddress) -> bool:
        """Determine whether the address is a non-conformant erc721 for the chain"""

    @staticmethod
    @abstractmethod
    def _address_is_exchange(address: ChecksumEvmAddress) -> str | None:
        """Takes an address and returns if it's an exchange in the given chain
        and the counterparty to use if it is."""


class EVMTransactionDecoderWithDSProxy(EVMTransactionDecoder, ABC):
    def __init__(
            self,
            database: DBHandler,
            evm_inquirer: EvmNodeInquirerWithProxies,
            transactions: EvmTransactions,
            value_asset: AssetWithOracles,
            event_rules: list[EventDecoderFunction],
            misc_counterparties: list[CounterpartyDetails],
            base_tools: BaseEvmDecoderToolsWithProxy,
            beacon_chain: BeaconChain | None = None,
            premium: Premium | None = None,
            monerium: Monerium | None = None,
            addresses_exceptions: dict[ChecksumEvmAddress, int] | None = None,
    ):
        super().__init__(
            database=database,
            evm_inquirer=evm_inquirer,
            transactions=transactions,
            value_asset=value_asset,
            event_rules=event_rules,
            misc_counterparties=misc_counterparties,
            base_tools=base_tools,
            premium=premium,
            beacon_chain=beacon_chain,
            monerium=monerium,
            addresses_exceptions=addresses_exceptions,
        )
        self.evm_inquirer: EvmNodeInquirerWithProxies  # Set explicit type
        self.base: BaseEvmDecoderToolsWithProxy  # Set explicit type
