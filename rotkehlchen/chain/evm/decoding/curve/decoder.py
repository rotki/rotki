import logging
from collections import Counter
from typing import TYPE_CHECKING, Any, Literal

from rotkehlchen.assets.asset import Asset, UnderlyingToken
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    asset_normalized_value,
    asset_raw_value,
    get_or_create_evm_token,
)
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.constants import (
    ADD_LIQUIDITY_DYNAMIC_ASSETS,
    DEPOSIT_TOPIC_V2,
    ETH_SPECIAL_ADDRESS,
    WITHDRAW_TOPIC_V2,
    ZERO_ADDRESS,
)
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V1, CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.curve.constants import (
    ADD_LIQUIDITY_EVENTS,
    ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE,
    ADD_LIQUIDITY_TOKEN_COUNTS,
    CPT_CURVE,
    CURVE_COUNTERPARTY_DETAILS,
    DEPOSIT_AND_STAKE_ZAP,
    EXCHANGE_MULTIPLE,
    EXCHANGE_NG,
    MINTED_CRV,
    REMOVE_LIQUIDITY_EVENTS,
    REMOVE_LIQUIDITY_IMBALANCE,
    REMOVE_LIQUIDITY_ONE_CLASSIC,
    REMOVE_LIQUIDITY_TOKEN_COUNTS,
    TOKEN_EXCHANGE,
    TOKEN_EXCHANGE_CRYPTO,
    TOKEN_EXCHANGE_NG,
    TOKEN_EXCHANGE_UNDERLYING,
)
from rotkehlchen.chain.evm.decoding.curve.curve_cache import (
    get_curve_address_from_cache,
    get_lp_and_gauge_token_addresses,
    query_curve_data,
    read_curve_pools_and_gauges,
)
from rotkehlchen.chain.evm.decoding.interfaces import (
    EvmDecoderInterface,
    ReloadablePoolsAndGaugesDecoderMixin,
)
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    FAILED_ENRICHMENT_OUTPUT,
    ActionItem,
    DecoderContext,
    EnricherContext,
    EvmDecodingOutput,
    TransferEnrichmentOutput,
)
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import NotERC20Conformant, NotERC721Conformant
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.evm_event import (
    LP_OPERATION_EXTRA_DATA_KEY,
    LiquidityPoolOperationExtraData,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    AddressbookEntry,
    AddressbookType,
    CacheType,
    ChecksumEvmAddress,
    EvmTransaction,
    OptionalChainAddress,
    TokenKind,
)
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.user_messages import MessagesAggregator


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _removal_payouts(tx_log: EvmTxReceiptLog) -> Counter[int] | None:
    """Parse only the raw payout amounts, excluding fees, burned shares and supply."""
    topic = tx_log.topics[0]
    # RemoveLiquidityOne variants put the payout in different slots. A lone burn
    # without its receipt is already incomplete under the shared grouping rules.
    if topic not in REMOVE_LIQUIDITY_TOKEN_COUNTS:
        return None

    start = 0
    if (count := REMOVE_LIQUIDITY_TOKEN_COUNTS[topic]) is None:
        offset = int.from_bytes(tx_log.data[:32])
        start = offset + 32
        count = int.from_bytes(tx_log.data[offset:start])
    if count == 0 or start + count * 32 > len(tx_log.data):
        return None
    return Counter(
        int.from_bytes(tx_log.data[i:i + 32]) for i in range(start, start + count * 32, 32)
    )


class CurveCommonDecoder(EvmDecoderInterface, ReloadablePoolsAndGaugesDecoderMixin):

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,  # pylint: disable=unused-argument
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
            native_currency: Asset,
            aave_pools: set[ChecksumEvmAddress],
            curve_deposit_contracts: set[ChecksumEvmAddress],
            curve_swap_routers: set[ChecksumEvmAddress],
            crv_minter_addresses: set[ChecksumEvmAddress] | None = None,
    ) -> None:
        self.native_currency = native_currency
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
        )
        ReloadablePoolsAndGaugesDecoderMixin.__init__(
            self,
            evm_inquirer=evm_inquirer,
            cache_type_to_check_for_freshness=CacheType.CURVE_LP_TOKENS,
            query_data_method=query_curve_data,
            read_data_from_cache_method=read_curve_pools_and_gauges,
            chain_id=evm_inquirer.chain_id,
        )
        self.aave_pools = aave_pools
        self.curve_deposit_contracts = curve_deposit_contracts
        self.curve_swap_routers = curve_swap_routers
        self.crv_minter_addresses = crv_minter_addresses

    def _is_curve_address(self, address: ChecksumEvmAddress | None) -> bool:
        """Whether funds moving to or from this address are moving within curve"""
        return (
            address in self.pools or
            address in self.curve_deposit_contracts or
            address in self.curve_swap_routers
        )

    def _read_curve_asset(
            self: CurveCommonDecoder,
            asset_address: ChecksumEvmAddress | None,
            encounter: TokenEncounterInfo | None = None,
    ) -> Asset | None:
        """
        A thin wrapper that turns asset address into an asset object.

        Object returned here is a pure Asset (not a resolved CryptoAsset) since it is meant only for
        comparison with other assets. And to compare with other assets there is no need to resolve.
        """  # noqa: E501
        if asset_address is None:
            return None

        if asset_address == ETH_SPECIAL_ADDRESS:
            return self.native_currency

        try:
            return self.base.get_or_create_evm_token(
                address=asset_address,
                encounter=encounter,
            )
        except (NotERC20Conformant, NotERC721Conformant) as e:
            log.error(f'Failed to read curve asset with address {asset_address} due to {e!s}')
            return None

    def _ensure_curve_pool_token_exist(
            self,
            pool_address: ChecksumEvmAddress,
            encounter: TokenEncounterInfo,
    ) -> None:
        """Ensure the Curve pool's LP token exists in the user DB.

        This resolves the pool's LP token address and creates the single LP token entry if valid.
        """
        if (lp_token_address := self._pool_lp_address(pool_address)) is None:
            return

        try:
            get_or_create_evm_token(
                userdb=self.base.database,
                evm_address=lp_token_address,
                chain_id=self.node_inquirer.chain_id,
                evm_inquirer=self.node_inquirer,
                protocol=CPT_CURVE,
                encounter=encounter,
            )
        except (NotERC20Conformant, NotERC721Conformant) as e:
            log.error(f'Failed to ensure curve pool token {lp_token_address} due to {e!s}')

    def _ensure_curve_pool_tokens_exists(
            self,
            pool_address: ChecksumEvmAddress,
            encounter: TokenEncounterInfo,
    ) -> None:
        """Ensure the Curve pool's constituent tokens exist in the user DB.

        This uses the cached pool token list (and optional underlying tokens if available) and
        creates entries for those assets, skipping ETH.
        """
        if (pool_tokens := self.pools.get(pool_address)) is None:
            return

        underlying_token_names: list[str] = []
        for token_address in pool_tokens:
            if token_address == ETH_SPECIAL_ADDRESS:
                underlying_token_names.append('ETH')
                continue
            try:
                token = get_or_create_evm_token(
                    userdb=self.base.database,
                    evm_address=token_address,
                    chain_id=self.node_inquirer.chain_id,
                    evm_inquirer=self.node_inquirer,
                    encounter=encounter,
                )
                underlying_token_names.append(token.symbol)
            except (NotERC20Conformant, NotERC721Conformant) as e:
                log.error(
                    f'Skipping pool {pool_address} because {token_address} is not a '
                    f'valid ERC20 token. {e}',
                )

        self._ensure_curve_pool_token_exist(pool_address=pool_address, encounter=encounter)
        if len(underlying_token_names) == 0:
            return

        if (db_addressbook := DBAddressbook(db_handler=self.base.database)).get_addressbook_entry_name(  # noqa: E501
            book_type=AddressbookType.GLOBAL,
            chain_address=OptionalChainAddress(
                address=pool_address,
                blockchain=self.node_inquirer.blockchain,
            ),
        ) is not None:
            return

        pool_name = '/'.join(underlying_token_names)
        with db_addressbook.write_ctx(AddressbookType.GLOBAL) as write_cursor:
            db_addressbook.add_or_update_addressbook_entries(
                write_cursor=write_cursor,
                entries=[AddressbookEntry(
                    address=pool_address,
                    name=pool_name,
                    blockchain=self.node_inquirer.blockchain,
                )],
            )

    def _ensure_curve_gauge_token_exist(
            self,
            gauge_address: ChecksumEvmAddress,
            encounter: TokenEncounterInfo,
    ) -> None:
        with GlobalDBHandler().conn.read_ctx() as cursor:
            if (pool_address := get_curve_address_from_cache(
                cursor=cursor,
                cache_type=CacheType.CURVE_GAUGE_ADDRESS,
                chain_id=self.node_inquirer.chain_id,
                cache_value=gauge_address,
            )) is None:
                return
            if (lp_token_address := get_curve_address_from_cache(
                cursor=cursor,
                cache_type=CacheType.CURVE_POOL_ADDRESS,
                chain_id=self.node_inquirer.chain_id,
                cache_value=pool_address,
            )) is None:
                return

        try:
            pool_lp_token = get_or_create_evm_token(
                userdb=self.base.database,
                evm_address=lp_token_address,
                chain_id=self.node_inquirer.chain_id,
                evm_inquirer=self.node_inquirer,
                protocol=CPT_CURVE,
                encounter=encounter,
            )
        except (NotERC20Conformant, NotERC721Conformant) as e:
            log.error(f'Failed to ensure curve pool token {lp_token_address} due to {e!s}')
            return

        try:
            get_or_create_evm_token(
                userdb=self.base.database,
                evm_address=gauge_address,
                chain_id=self.node_inquirer.chain_id,
                evm_inquirer=self.node_inquirer,
                encounter=encounter,
                underlying_tokens=[UnderlyingToken(
                    address=pool_lp_token.evm_address,
                    token_kind=TokenKind.ERC20,
                    weight=ONE,
                )],
                fallback_decimals=18,
                fallback_name=f'{pool_lp_token.name} Gauge Deposit',
                fallback_symbol=f'{pool_lp_token.symbol}-gauge',
            )
        except (NotERC20Conformant, NotERC721Conformant):
            log.warning(f'Curve gauge {gauge_address} is not a valid ERC20 token.')

    @property
    def pools(self) -> dict[ChecksumEvmAddress, list[ChecksumEvmAddress]]:
        if (pools := self.cached_container(0)) is None:
            return {}  # no pools known until the cache is loaded

        assert isinstance(pools, dict), 'CurveDecoder cache_data[0] is not a dict'
        return pools

    @staticmethod
    def _tag_liquidity_operation(
            tx_log: EvmTxReceiptLog,
            lp_token: Asset,
            operation_type: Literal['join', 'exit'],
            events: list[EvmEvent],
    ) -> LiquidityPoolOperationExtraData:
        operation = LiquidityPoolOperationExtraData(
            pool_address=tx_log.address,
            lp_token=lp_token.identifier,
            operation_id=f'log:{tx_log.log_index}',
            operation_type=operation_type,
        )
        for event in events:
            event.extra_data = (event.extra_data or {}) | {LP_OPERATION_EXTRA_DATA_KEY: operation}

        return operation

    def _pool_lp_address(self, pool: ChecksumEvmAddress) -> ChecksumEvmAddress | None:
        with GlobalDBHandler().conn.read_ctx() as cursor:
            return get_curve_address_from_cache(
                cursor=cursor,
                cache_type=CacheType.CURVE_POOL_ADDRESS,
                chain_id=self.node_inquirer.chain_id,
                cache_value=pool,
            )

    def _deposit_pool_log(
            self,
            tx_log: EvmTxReceiptLog,
            provider: ChecksumEvmAddress,
            all_logs: list[EvmTxReceiptLog],
    ) -> EvmTxReceiptLog:
        """Follow a zap into a metapool only when it forwards the base pool shares there."""
        if provider not in self.curve_deposit_contracts:
            return tx_log

        lp_address = self._pool_lp_address(tx_log.address) or tx_log.address
        forwarded_to = None
        for other in all_logs[all_logs.index(tx_log) + 1:]:
            if len(other.topics) < 2:
                continue
            if other.topics[0] in ADD_LIQUIDITY_EVENTS or other.topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE:  # noqa: E501
                if other.address == forwarded_to and other.topics[1] == tx_log.topics[1]:
                    return other
                break

            if (
                other.topics[0] == ERC20_OR_ERC721_TRANSFER and len(other.topics) == 3 and
                other.address == lp_address and bytes_to_address(other.topics[1]) == provider
            ):
                forwarded_to = bytes_to_address(other.topics[2])

        return tx_log

    def _decode_curve_remove_events(
            self,
            transaction: EvmTransaction,
            tx_log: EvmTxReceiptLog,
            all_logs: list[EvmTxReceiptLog],
            decoded_events: list[EvmEvent],
            user_or_contract_address: ChecksumEvmAddress,
    ) -> EvmDecodingOutput:
        """Decode information related to withdrawing assets from curve pools"""
        withdrawal_events: list[EvmEvent] = []
        lp_address = self._pool_lp_address(tx_log.address)
        is_zap = user_or_contract_address in self.curve_deposit_contracts
        owner = user_or_contract_address
        return_addresses = {ZERO_ADDRESS, tx_log.address}
        if is_zap or tx_log.topics[0] in REMOVE_LIQUIDITY_IMBALANCE:
            owner = transaction.from_address
            return_addresses.add(user_or_contract_address)

        lp_token = evm_address_to_identifier(
            lp_address, self.node_inquirer.chain_id,
        ) if lp_address is not None else None
        payouts = _removal_payouts(tx_log)
        if payouts is None and tx_log.topics[0] in REMOVE_LIQUIDITY_TOKEN_COUNTS:
            return DEFAULT_EVM_DECODING_OUTPUT
        converted_payouts = 0
        if (
            payouts is not None and tx_log.topics[0] in REMOVE_LIQUIDITY_IMBALANCE and
            owner != user_or_contract_address
        ):
            # Lending zaps redeem e.g. yUSDC for USDC at a different exchange rate.
            converted_payouts = payouts.total() - payouts[0]
            payouts = None

        for return_event in decoded_events:
            if (
                return_event.event_type != HistoryEventType.SPEND or
                return_event.event_subtype != HistoryEventSubType.NONE or
                return_event.location_label != owner or
                return_event.address not in return_addresses or
                LP_OPERATION_EXTRA_DATA_KEY in (return_event.extra_data or {}) or
                (lp_token is not None and return_event.asset.identifier != lp_token)
            ):
                continue

            try:
                lp_asset = return_event.asset.resolve_to_crypto_asset()
            except (UnknownAsset, WrongAssetType):
                self.notify_user(event=return_event, counterparty=CPT_CURVE)
                continue

            if (
                lp_token is not None or tx_log.topics[0] != REMOVE_LIQUIDITY_ONE_CLASSIC or
                asset_raw_value(return_event.amount, lp_asset) == int.from_bytes(tx_log.data[:32])
            ):
                break
        else:
            return DEFAULT_EVM_DECODING_OUTPUT

        return_event.event_subtype = HistoryEventSubType.RETURN_WRAPPED
        return_event.counterparty = CPT_CURVE
        return_event.notes = f'Return {return_event.amount} {lp_asset.symbol}'
        withdrawn_assets: set[Asset] = set()
        for event in decoded_events:
            if (
                LP_OPERATION_EXTRA_DATA_KEY in (event.extra_data or {}) or
                (payouts is None and event.asset in withdrawn_assets)
            ):
                continue

            from_aave = tx_log.address in self.aave_pools and event.counterparty in (
                CPT_AAVE_V1, CPT_AAVE_V2, CPT_AAVE_V3,
            )
            aave_withdrawal = (
                from_aave and event.location_label == tx_log.address and
                event.event_type == HistoryEventType.WITHDRAWAL and
                event.event_subtype == HistoryEventSubType.REDEEM_WRAPPED
            )
            if not aave_withdrawal and not (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.location_label == owner and (
                    event.address == tx_log.address or from_aave or
                    (is_zap and event.address == user_or_contract_address)
                )
            ):
                continue

            try:
                crypto_asset = event.asset.resolve_to_crypto_asset()
            except (UnknownAsset, WrongAssetType):
                self.notify_user(event=event, counterparty=CPT_CURVE)
                continue

            if payouts is not None:
                raw_amount = asset_raw_value(event.amount, crypto_asset)
                if payouts[raw_amount] == 0:
                    continue
                payouts[raw_amount] -= 1
            if aave_withdrawal:
                event.location_label = owner
            event.event_type = HistoryEventType.WITHDRAWAL
            event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
            event.counterparty = CPT_CURVE
            event.notes = f'Remove {event.amount} {crypto_asset.symbol} from {tx_log.address} curve pool'  # noqa: E501
            withdrawal_events.append(event)
            withdrawn_assets.add(event.asset)

        operation = self._tag_liquidity_operation(
            tx_log, return_event.asset, 'exit', [return_event, *withdrawal_events],
        )
        action_items = []
        if is_zap or not self.base.is_tracked(user_or_contract_address):
            # A metapool zap can emit a second removal before paying out. Stop at
            # the next user transfer to the zap, which starts a separate operation.
            burns: dict[ChecksumEvmAddress, int] = {}
            for other in all_logs[all_logs.index(tx_log) + 1:]:
                if (
                    payouts is not None and len(other.topics) >= 2 and
                    other.topics[0] in REMOVE_LIQUIDITY_EVENTS and
                    other.topics[1] == tx_log.topics[1] and
                    (burn := burns.pop(self._pool_lp_address(other.address) or other.address, None)) is not None and  # noqa: E501
                    payouts[burn] > 0 and (underlying := _removal_payouts(other)) is not None
                ):
                    # The zap burned an intermediate LP payout for these underlying tokens.
                    payouts[burn] -= 1
                    payouts.update(underlying)
                    continue

                if len(other.topics) != 3 or other.topics[0] != ERC20_OR_ERC721_TRANSFER:
                    continue

                sender = bytes_to_address(other.topics[1])
                recipient = bytes_to_address(other.topics[2])
                if sender == owner and recipient == return_event.address:
                    break
                if sender != return_event.address:
                    continue
                if recipient == ZERO_ADDRESS:
                    burns[other.address] = int.from_bytes(other.data)
                    continue
                if recipient != owner or (asset := self._read_curve_asset(
                    asset_address=other.address,
                    encounter=TokenEncounterInfo(tx_ref=transaction.tx_hash),
                )) is None:
                    continue

                raw_amount = int.from_bytes(other.data)
                if payouts is not None:
                    if payouts[raw_amount] == 0:
                        continue
                    payouts[raw_amount] -= 1

                action_items.append(ActionItem(
                    action='transform',
                    from_event_type=HistoryEventType.RECEIVE,
                    from_event_subtype=HistoryEventSubType.NONE,
                    asset=asset,
                    amount=asset_normalized_value(raw_amount, asset.resolve_to_crypto_asset()),
                    location_label=owner,
                    to_event_type=HistoryEventType.WITHDRAWAL,
                    to_event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
                    to_notes=f'Remove {{amount}} {{symbol}} from {tx_log.address} curve pool',
                    to_counterparty=CPT_CURVE,
                    extra_data={LP_OPERATION_EXTRA_DATA_KEY: operation},
                ))
        else:
            maybe_reshuffle_events(
                ordered_events=[return_event, *withdrawal_events],
                events_list=decoded_events,
            )

        payout_count = len(withdrawal_events) + len(action_items)
        if (
            payout_count < converted_payouts or
            (payouts is not None and payouts.total() > payouts[0])
        ):
            operation['incomplete'] = True
        if action_items:
            # A matching log schedules a transform. It can still fail to produce a wallet leg.
            if (payouts is not None or converted_payouts > 0) and payout_count > 1:
                operation['payout_count'] = payout_count
            action_items[0].paired_events_data = ((return_event,), True)
            return EvmDecodingOutput(action_items=action_items)

        return DEFAULT_EVM_DECODING_OUTPUT

    @staticmethod
    def _relayed_inputs(
            tx_log: EvmTxReceiptLog,
            all_logs: list[EvmTxReceiptLog],
            depositor: ChecksumEvmAddress,
            zap: ChecksumEvmAddress,
    ) -> tuple[set[tuple[ChecksumEvmAddress, int]], set[tuple[ChecksumEvmAddress, int]]]:
        """Return the wallet's inputs and all tokens the zap forwarded to this pool."""
        forwarded = set()
        inputs = set()
        for idx in range(all_logs.index(tx_log) - 1, -1, -1):
            entry = all_logs[idx]
            if not (topics := entry.topics):
                continue
            if (
                topics[0] in ADD_LIQUIDITY_EVENTS or
                topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE
            ):
                break
            if len(topics) != 3 or topics[0] != ERC20_OR_ERC721_TRANSFER or len(entry.data) != 32:
                continue

            key = (entry.address, int.from_bytes(entry.data))
            sender, recipient = bytes_to_address(topics[1]), bytes_to_address(topics[2])
            if sender == zap and recipient == tx_log.address:
                forwarded.add(key)
            elif sender == depositor and recipient == zap and key in forwarded:
                inputs.add(key)

        return inputs, forwarded

    def _relayed_gauge_mint(
            self,
            pool_log: EvmTxReceiptLog,
            lp_address: ChecksumEvmAddress,
            zap: ChecksumEvmAddress,
            all_logs: list[EvmTxReceiptLog],
    ) -> EvmTxReceiptLog | None:
        """Follow the zap's LP transfer into a known gauge and its mint to the depositor."""
        gauge = beneficiary = None
        amount = b''
        for other in all_logs[all_logs.index(pool_log) + 1:]:
            if not other.topics:
                continue
            if (
                other.topics[0] in ADD_LIQUIDITY_EVENTS or
                other.topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE
            ):
                break

            if (
                other.address == lp_address and len(other.topics) == 3 and
                other.topics[0] == ERC20_OR_ERC721_TRANSFER and
                bytes_to_address(other.topics[1]) == zap
            ):
                if gauge is not None or len(other.data) != 32 or int.from_bytes(other.data) == 0:
                    return None

                gauge = bytes_to_address(other.topics[2])
                if gauge == lp_address or gauge not in get_lp_and_gauge_token_addresses(
                    pool_address=pool_log.address, chain_id=self.node_inquirer.chain_id,
                ):
                    return None
                amount = other.data
            elif other.address == gauge and other.data == amount:
                if len(other.topics) == 2 and other.topics[0] == DEPOSIT_TOPIC_V2:
                    beneficiary = other.topics[1]
                elif (
                    len(other.topics) == 3 and other.topics[0] == ERC20_OR_ERC721_TRANSFER and
                    bytes_to_address(other.topics[1]) == ZERO_ADDRESS and
                    other.topics[2] == beneficiary
                ):
                    return other

        return None

    def _decode_curve_deposit_events(
            self,
            transaction: EvmTransaction,
            tx_log: EvmTxReceiptLog,
            all_logs: list[EvmTxReceiptLog],
            decoded_events: list[EvmEvent],
            user_or_contract_address: ChecksumEvmAddress,
    ) -> EvmDecodingOutput:
        """Decode information related to depositing assets in curve pools"""
        is_direct_pool_interaction = transaction.to_address == tx_log.address
        # An aggregator may use a zap while swapping. Match the user's transfer
        # to the provider or the targeted Curve contract, never to the aggregator.
        zap_addresses = set()
        if user_or_contract_address in self.curve_deposit_contracts:
            zap_addresses.add(user_or_contract_address)
            if (
                transaction.to_address is not None and
                self._is_curve_address(transaction.to_address)
            ):
                zap_addresses.add(transaction.to_address)

        pool_log = self._deposit_pool_log(tx_log, user_or_contract_address, all_logs)
        display_pool_address = pool_log.address if pool_log.topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE else tx_log.address  # noqa: E501
        lp_address = self._pool_lp_address(pool_log.address)
        # A relayer may submit the transaction for the wallet supplying the coins.
        depositor = transaction.from_address
        relayed_mint = None
        if (
            user_or_contract_address in zap_addresses and
            transaction.to_address != user_or_contract_address and
            lp_address is not None and
            (relayed_mint := self._relayed_gauge_mint(
                pool_log, lp_address, user_or_contract_address, all_logs,
            )) is not None
        ):
            depositor = bytes_to_address(relayed_mint.topics[2])
            # Identical unclassified spends cannot be assigned to a specific join.
            spends = Counter(
                (event.asset, event.amount) for event in decoded_events if
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE and
                event.location_label == depositor and event.address == user_or_contract_address
            )
            if any(count > 1 for count in spends.values()):
                return DEFAULT_EVM_DECODING_OUTPUT

        is_deposit_and_stake = transaction.to_address == DEPOSIT_AND_STAKE_ZAP and any(
            log.topics and log.topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE for log in all_logs
        )
        offset = 0
        if tx_log.topics[0] == ADD_LIQUIDITY_DYNAMIC_ASSETS:
            offset = int.from_bytes(tx_log.data[:32])
            token_count = int.from_bytes(tx_log.data[offset:offset + 32])
            offset += 32
        elif tx_log.topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE:
            # Historical uncached pools also emit this topic without a zap.
            token_count = len(self.pools.get(tx_log.address, [])) or sum(
                1 for event in decoded_events if (
                    event.event_type == HistoryEventType.SPEND and
                    event.event_subtype == HistoryEventSubType.NONE and
                    event.location_label == user_or_contract_address and
                    event.address == tx_log.address
                )
            )
        else:
            token_count = ADD_LIQUIDITY_TOKEN_COUNTS.get(tx_log.topics[0], 0)

        token_amounts = [
            int.from_bytes(tx_log.data[i:i + 32])
            for i in range(offset, min(len(tx_log.data), offset + token_count * 32), 32)
        ]
        relayed_inputs = None
        relayed_native_amount = 0
        if relayed_mint is not None:
            relayed_inputs, forwarded = self._relayed_inputs(
                tx_log, all_logs, depositor, user_or_contract_address,
            )
            if len(coins := self.pools.get(tx_log.address, [])) == len(token_amounts):
                for coin, amount in zip(coins, token_amounts, strict=True):
                    # Some pools accept ETH in the WETH slot. An actual WETH transfer
                    # rules out a native payment even if a different join spent as much ETH.
                    if coin == ETH_SPECIAL_ADDRESS or (
                        coin == self.node_inquirer.wrapped_native_token.evm_address and
                        (coin, amount) not in forwarded
                    ):
                        relayed_native_amount = amount
                        break

        deposit_events: list[EvmEvent] = []
        deposited_assets: set[Asset] = set()
        receive_event: EvmEvent | None = None
        pending_join = None
        for event in decoded_events:
            if (operation := (event.extra_data or {}).get(LP_OPERATION_EXTRA_DATA_KEY)):
                if operation.get('operation_id') == f'log:{pool_log.log_index}':
                    pending_join = operation
                continue

            if event.asset in deposited_assets:
                continue

            try:
                crypto_asset = event.asset.resolve_to_crypto_asset()
            except (UnknownAsset, WrongAssetType):
                self.notify_user(event=event, counterparty=CPT_CURVE)
                continue

            if (  # Deposit ETH
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset == self.native_currency and
                event.address == tx_log.address and
                event.location_label == user_or_contract_address
            ):
                event.event_type = HistoryEventType.DEPOSIT
                event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                event.counterparty = CPT_CURVE
                event.notes = f'Deposit {event.amount} {crypto_asset.symbol} in curve pool'
                deposit_events.append(event)
                deposited_assets.add(event.asset)
            elif (  # Deposit receive pool token
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.location_label == user_or_contract_address and
                receive_event is None and
                event.address in (ZERO_ADDRESS, tx_log.address) and
                (lp_address is None or event.asset.identifier == evm_address_to_identifier(
                    lp_address, self.node_inquirer.chain_id,
                )) and
                (tx_log.address in self.pools or is_direct_pool_interaction)
            ):
                event.event_type = HistoryEventType.RECEIVE
                event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                event.counterparty = CPT_CURVE
                event.notes = f'Receive {event.amount} {crypto_asset.symbol} after depositing in curve pool {tx_log.address}'  # noqa: E501
                receive_event = event
            elif (  # deposit give asset
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE
            ):
                if (
                    (
                        tx_log.address in self.pools or
                        user_or_contract_address in self.curve_deposit_contracts or
                        is_direct_pool_interaction
                    ) and
                    is_deposit_and_stake is False and
                    (
                        (
                            event.location_label == user_or_contract_address and
                            event.address == tx_log.address
                        ) or
                        (
                            event.location_label == depositor and
                            event.address in zap_addresses
                        )
                    )
                ):
                    raw_amount = asset_raw_value(amount=event.amount, asset=crypto_asset)
                    if relayed_inputs is not None:
                        if (
                            event.address != user_or_contract_address or
                            event.location_label != depositor
                        ):
                            continue

                        if event.asset == self.native_currency:
                            if relayed_native_amount == 0 or raw_amount != relayed_native_amount:
                                continue
                        elif (
                            not event.asset.is_evm_token() or
                            (event.asset.resolve_to_evm_token().evm_address, raw_amount)
                            not in relayed_inputs
                        ):
                            continue
                    # Some zap paths emit AddLiquidity amounts for intermediate assets while
                    # user transfers are done with another token (e.g. wxDAI -> 3CRV).
                    # In that case accept the event if the zap contract forwards the same
                    # token and amount within the transaction.
                    elif raw_amount not in token_amounts and not (
                        event.address in self.curve_deposit_contracts and
                        event.location_label == depositor and
                        event.asset.is_evm_token() and
                        any(
                            len(i_log.topics) == 3 and
                            i_log.topics[0] == ERC20_OR_ERC721_TRANSFER and
                            i_log.address == event.asset.resolve_to_evm_token().evm_address and
                            bytes_to_address(i_log.topics[1]) == event.address and
                            bytes_to_address(i_log.topics[2]) == tx_log.address and
                            int.from_bytes(i_log.data) == raw_amount
                            for i_log in all_logs
                        )
                    ):
                        continue  # Event is not a deposit event.

                    event.event_type = HistoryEventType.DEPOSIT
                    event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                    event.counterparty = CPT_CURVE
                    event.notes = f'Deposit {event.amount} {crypto_asset.symbol} in curve pool {display_pool_address}'  # noqa: E501
                    deposit_events.append(event)
                    deposited_assets.add(event.asset)
                elif is_deposit_and_stake:
                    # when depositing in a gauge with deposit and stake
                    # we need to check if there is a transfer targeting the same contract address
                    # (should not be the user address) and if so save the address of the pool
                    # example: https://gnosisscan.io/tx/0xcbeaaee59405d5f7fd456dc510f1b841cc1329cd9624255ce64c894ac6643bd7
                    for i_log in all_logs:
                        if (
                            len(i_log.topics) == 0 or
                            i_log.topics[0] != ERC20_OR_ERC721_TRANSFER or
                            bytes_to_address(i_log.topics[1]) != ZERO_ADDRESS or
                            bytes_to_address(i_log.topics[2]) != user_or_contract_address or
                            i_log.log_index >= tx_log.log_index
                        ):
                            continue

                        event.extra_data = {'address_pool_tokens_received': i_log.address}
                        break

        if pending_join is not None:
            # The base pool already queued the receipt. Only attach the new deposits.
            for event in deposit_events:
                event.extra_data = (event.extra_data or {}) | {LP_OPERATION_EXTRA_DATA_KEY: pending_join}  # noqa: E501
        elif receive_event is not None:
            self._tag_liquidity_operation(
                pool_log, receive_event.asset, 'join', [*deposit_events, receive_event],
            )
            maybe_reshuffle_events(
                ordered_events=[*deposit_events, receive_event],
                events_list=decoded_events,
            )
        elif deposit_events and (
            user_or_contract_address in self.curve_deposit_contracts or
            any(event.address in self.curve_deposit_contracts for event in deposit_events)
        ):
            deposit_addresses = {event.address for event in deposit_events} | {ZERO_ADDRESS}
            lp_tokens = get_lp_and_gauge_token_addresses(
                pool_address=pool_log.address,
                chain_id=self.node_inquirer.chain_id,
            )
            for other in all_logs[all_logs.index(tx_log) + 1:]:
                if not other.topics:
                    continue
                if other is not pool_log and (
                    other.topics[0] in ADD_LIQUIDITY_EVENTS or
                    other.topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE
                ):
                    break

                if (
                    (relayed_mint is not None and other is not relayed_mint) or
                    len(other.topics) != 3 or other.topics[0] != ERC20_OR_ERC721_TRANSFER or
                    (sender := bytes_to_address(other.topics[1])) not in deposit_addresses or
                    bytes_to_address(other.topics[2]) != depositor or
                    (other.address not in lp_tokens and (
                        lp_address is not None or sender not in self.curve_deposit_contracts
                    )) or
                    (received_asset := self._read_curve_asset(
                        asset_address=other.address,
                        encounter=TokenEncounterInfo(tx_ref=transaction.tx_hash),
                    )) is None
                ):
                    continue

                operation = self._tag_liquidity_operation(
                    pool_log, received_asset, 'join', deposit_events,
                )
                if relayed_mint is not None and len(deposit_events) < sum(
                    amount > 0 for amount in token_amounts
                ):
                    operation['incomplete'] = True

                return EvmDecodingOutput(action_items=[ActionItem(
                    action='transform',
                    from_event_type=HistoryEventType.RECEIVE,
                    from_event_subtype=HistoryEventSubType.NONE,
                    asset=received_asset,
                    amount=asset_normalized_value(int.from_bytes(other.data), received_asset.resolve_to_crypto_asset()),  # noqa: E501
                    location_label=depositor,
                    to_event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                    to_notes='Receive {amount} {symbol} after depositing in a curve pool',
                    to_counterparty=CPT_CURVE,
                    extra_data={LP_OPERATION_EXTRA_DATA_KEY: operation},
                    paired_events_data=(deposit_events, True),
                )])

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_curve_trades(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode curve trades made via single pools or curve swap router
        First determine:
        - `spender_address`
        - `receiver_address`
        - `sold_token_address`
        - `bought_token_address`
        - `raw_sold_amount`
        - `raw_bought_amount`

        First iterate all logs to check if any pool is used separately before the router. If there
        is one then get the spender side of details from it. Then check if the current tx_log is
        from router, extract the rest of the details from it.

        Then create assets if `sold_token_address` and `bought_token_address` were found.
        Then match and label events.
        Then reshuffle events to make sure that spend and receive are consecutive.

        Note that `sold_token_address` and `bought_token_address` are not always found (e.g.
        when pool for some reason is not present in our cache). If tokens that were swapped are
        detected then we use them when iterating over `decoded_events` list and matching transfers.
        If they are not detected then conditions when matching transfer events are a bit broader.
        """

        # These are nullable because in case a curve pool is not stored in our cache or if it
        # is a swap in a metapool (TOKEN_EXCHANGE_UNDERLYING) we will skip token check.
        sold_token_address: ChecksumEvmAddress | None = None
        bought_token_address: ChecksumEvmAddress | None = None
        # Spender/receiver and raw bought amount should be found below or else we error
        spender_address, receiver_address, raw_bought_amount = None, None, None

        swapping_contracts: set[ChecksumEvmAddress] = set()
        # we check if before using the router any pool is used separately, by checking all the logs
        for tx_log in context.all_logs[:context.all_logs.index(context.tx_log) + 1]:
            if tx_log.topics[0] in (
                TOKEN_EXCHANGE,
                TOKEN_EXCHANGE_CRYPTO,
                TOKEN_EXCHANGE_UNDERLYING,
                TOKEN_EXCHANGE_NG,
            ):
                # if a pool is used then we extract the sold token address and amount here.
                pool_address = tx_log.address
                swapping_contracts = {pool_address}
                # When a single pool is used, spender and receiver is always the same
                spender_address = receiver_address = bytes_to_address(tx_log.topics[1])
                sold_token_id = int.from_bytes(tx_log.data[:32])
                raw_sold_amount = int.from_bytes(tx_log.data[32:64])
                bought_token_id = int.from_bytes(tx_log.data[64:96])
                raw_bought_amount = int.from_bytes(tx_log.data[96:128])
                if (
                    tx_log.topics[0] in {TOKEN_EXCHANGE, TOKEN_EXCHANGE_CRYPTO, TOKEN_EXCHANGE_NG} and  # noqa: E501
                    pool_address in self.pools and
                    len(self.pools[pool_address]) > max(sold_token_id, bought_token_id)  # Make sure that tokens of the pool are cached  # noqa: E501
                ):
                    sold_token_address = self.pools[pool_address][sold_token_id]
                    bought_token_address = self.pools[pool_address][bought_token_id]
                break  # As soon as we find the info, we break out of the loop.

        else:  # only the router is used
            raw_sold_amount = None

        # if any curve router is used
        if context.tx_log.topics[0] in (EXCHANGE_MULTIPLE, EXCHANGE_NG):
            swapping_contracts = self.curve_swap_routers
            spender_address = bytes_to_address(context.tx_log.topics[1])
            receiver_address = bytes_to_address(context.tx_log.topics[2])
            if raw_sold_amount is None:  # if it's not already set in token exchange event
                raw_sold_amount = int.from_bytes(context.tx_log.data[-64:-32])

            raw_bought_amount = int.from_bytes(context.tx_log.data[-32:])
            # 11 if the router is new generation https://docs.curve.fi/router/CurveRouterNG/#route-and-swap-parameters
            route_length = 11 if context.tx_log.topics[0] == EXCHANGE_NG else 9

            # Curve swap router logs route (a list of addresses) that was used. Route consists of
            # 9 elements. Consider X a number of pools that was used. Then the structure can be
            # described in the following way:
            # At 0 index: Address of the sold token (token that goes in the router)
            # From 1 to X indices: Addresses of pools that were used
            # At X + 1 index: Address of the bought token (token that comes from the router)
            # From X + (2 to route_length-1) indices: Unused elements (zero addresses)
            # Here we read only addresses of token in and token out.
            if sold_token_address is None:
                sold_token_address = bytes_to_address(context.tx_log.data[:32])
            for i in range(1, route_length):  # Starting from 1 because at 0 is `sold_token_address`  # noqa: E501
                address = bytes_to_address(context.tx_log.data[32 * i:32 * (i + 1)])
                if address == ZERO_ADDRESS:
                    break
                bought_token_address = address

        if spender_address is None or receiver_address is None or raw_bought_amount is None:
            log.error(
                f'Did not find spend or receive addresses or raw bought amount for a curve swap. '
                f'{context.transaction.tx_hash!s}.',
            )
            return DEFAULT_EVM_DECODING_OUTPUT

        sold_asset = self._read_curve_asset(
            asset_address=sold_token_address,
            encounter=(encounter := TokenEncounterInfo(tx_ref=context.transaction.tx_hash)),
        )
        bought_asset = self._read_curve_asset(
            asset_address=bought_token_address,
            encounter=encounter,
        )
        spend_event: EvmEvent | None = None
        receive_event: EvmEvent | None = None
        for event in context.decoded_events:
            if (
                event.address not in swapping_contracts or
                LP_OPERATION_EXTRA_DATA_KEY in (event.extra_data or {})
            ):
                continue

            crypto_asset = event.asset.resolve_to_crypto_asset()
            if (
                event.location_label == spender_address and
                event.event_type == HistoryEventType.SPEND and
                raw_sold_amount is not None and
                event.amount == asset_normalized_value(amount=raw_sold_amount, asset=crypto_asset) and  # noqa: E501
                (sold_asset is None or event.asset in (self.native_currency, sold_asset))
            ):
                event.event_type = HistoryEventType.TRADE
                event.event_subtype = HistoryEventSubType.SPEND
                event.notes = f'Swap {event.amount} {crypto_asset.symbol} in curve'
                event.counterparty = CPT_CURVE
                spend_event = event
                event.extra_data = None
            elif (
                event.location_label == receiver_address and
                event.event_type == HistoryEventType.RECEIVE and
                event.amount == asset_normalized_value(amount=raw_bought_amount, asset=crypto_asset) and  # noqa: E501
                (bought_asset is None or event.asset in (self.native_currency, bought_asset))
            ):
                event.event_type = HistoryEventType.TRADE
                event.event_subtype = HistoryEventSubType.RECEIVE
                event.notes = f'Receive {event.amount} {crypto_asset.symbol} as the result of a swap in curve'  # noqa: E501
                receive_event = event
                event.extra_data = None

        if spend_event is not None and receive_event is not None:
            # Just to make sure that spend and receive events are consecutive
            maybe_reshuffle_events(ordered_events=[spend_event, receive_event], events_list=context.decoded_events)  # noqa: E501
        else:
            log.debug(
                f'Did not find spend and receive events for a curve swap. '
                f'{context.transaction.tx_hash!s}. Probably some aggregator was used and '
                f'decoding needs to happen in the aggregator-specific decoder.',
            )

        return EvmDecodingOutput(process_swaps=True)

    def _decode_deposit_and_stake(self, context: DecoderContext) -> EvmDecodingOutput:
        """
        Enrich the transfer for deposit and stake to save the amount of gauge tokens
        received. We need to match against transfers manually because they are not
        made from the user address but an intermediate contract
        """
        if (pool_addresses := self.pools.get(context.tx_log.address)) is None:
            log.error(
                f'Curve pool for {self.node_inquirer.chain_name} {context.tx_log.address} '
                f'not present in cache at {context.transaction.tx_hash!s}. Skipping',
            )
            return DEFAULT_EVM_DECODING_OUTPUT

        provider = bytes_to_address(context.tx_log.topics[1])
        deposited_amounts = [
            deposited_amount
            for deposit_amount in [context.tx_log.data[i:i + 32] for i in range(len(pool_addresses))]  # noqa: E501
            if (deposited_amount := int.from_bytes(deposit_amount)) != 0
        ]
        pool_assets = [
            Asset(evm_address_to_identifier(
                address=address,
                chain_id=self.node_inquirer.chain_id,
                token_type=TokenKind.ERC20,
            )) if address != ETH_SPECIAL_ADDRESS else A_ETH for address in pool_addresses
        ]

        gauge_tokens = None
        for event in context.decoded_events:
            if event.asset not in pool_assets:
                continue

            # The context.tx_log is a deposit event from curve. We deposit an underlying token
            # of the pool (for example EURE) and we get an amount of the pool token. The problem
            # is that the event log doesn't contain the amount of the LP received and it is needed
            # later when decoding the gauge events since the amounts that we compare with are
            # different. The next for loop iterates over the logs to find the transfer that follows
            # the current log entry and extract from there the amount of LP tokens obtained after
            # the deposit.
            for tx_log in context.all_logs:
                if (
                    len(tx_log.topics) == 0 or
                    tx_log.log_index <= context.tx_log.log_index or
                    tx_log.topics[0] != ERC20_OR_ERC721_TRANSFER or
                    bytes_to_address(tx_log.topics[1]) != provider
                ):
                    continue

                gauge_tokens = int.from_bytes(tx_log.data[0:32])
                break
            else:
                log.error(f'Could not find transfer of gauge tokens in {context.transaction}. Skipping...')  # noqa: E501
                continue

            # add the amount of gauge_tokens obtained, to the event's extra_data
            for deposit_amount in deposited_amounts:
                if event.amount == asset_normalized_value(
                    amount=deposit_amount,
                    asset=event.asset.resolve_to_crypto_asset(),
                ):
                    event.event_type = HistoryEventType.DEPOSIT
                    event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                    event.counterparty = CPT_CURVE
                    event.extra_data = {'gauge_tokens': gauge_tokens}
                    break
            else:
                log.error(f'Could not find event depositing any of {deposited_amounts} in {context.transaction}. Continuing')  # noqa: E501

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_pool_events(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.address in self.pools:
            self._ensure_curve_pool_tokens_exists(
                pool_address=context.tx_log.address,
                encounter=TokenEncounterInfo(tx_ref=context.transaction.tx_hash),
            )

        if context.tx_log.topics[0] in REMOVE_LIQUIDITY_EVENTS:
            # it can either be the user or a deposit zap contract
            user_or_contract_address = bytes_to_address(context.tx_log.topics[1])
            return self._decode_curve_remove_events(
                tx_log=context.tx_log,
                all_logs=context.all_logs,
                transaction=context.transaction,
                decoded_events=context.decoded_events,
                user_or_contract_address=user_or_contract_address,
            )
        if context.tx_log.topics[0] in ADD_LIQUIDITY_EVENTS:
            # it can either be the user or a deposit zap contract
            user_or_contract_address = bytes_to_address(context.tx_log.topics[1])
            return self._decode_curve_deposit_events(
                transaction=context.transaction,
                tx_log=context.tx_log,
                all_logs=context.all_logs,
                decoded_events=context.decoded_events,
                user_or_contract_address=user_or_contract_address,
            )
        if context.tx_log.topics[0] == ADD_LIQUIDITY_IN_DEPOSIT_AND_STAKE:
            if context.transaction.to_address != DEPOSIT_AND_STAKE_ZAP:
                return self._decode_curve_deposit_events(
                    transaction=context.transaction,
                    tx_log=context.tx_log,
                    all_logs=context.all_logs,
                    decoded_events=context.decoded_events,
                    user_or_contract_address=bytes_to_address(context.tx_log.topics[1]),
                )
            return self._decode_deposit_and_stake(context=context)

        if context.tx_log.topics[0] in (
            TOKEN_EXCHANGE,
            TOKEN_EXCHANGE_CRYPTO,
            TOKEN_EXCHANGE_UNDERLYING,
            TOKEN_EXCHANGE_NG,
            EXCHANGE_MULTIPLE,
            EXCHANGE_NG,
        ):
            return self._decode_curve_trades(context=context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_gauge_events(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] not in (DEPOSIT_TOPIC_V2, WITHDRAW_TOPIC_V2):
            return DEFAULT_EVM_DECODING_OUTPUT

        provider = bytes_to_address(context.tx_log.topics[1])
        gauge_address = context.tx_log.address
        raw_amount = int.from_bytes(context.tx_log.data)
        found_event_modifying_balances = False
        gauge_events = []

        if (
            gauge_address in self.gauges and
            any(  # Guard against legacy gauges that are not ERC20 tokens.
                log.address == gauge_address and
                len(log.topics) > 0 and
                log.topics[0] == ERC20_OR_ERC721_TRANSFER
                for log in context.all_logs
            )
        ):
            self._ensure_curve_gauge_token_exist(
                gauge_address=gauge_address,
                encounter=TokenEncounterInfo(tx_ref=context.transaction.tx_hash),
            )

        # get pool tokens for this gauge
        lp_and_gauge_token_addresses = get_lp_and_gauge_token_addresses(
            pool_address=context.tx_log.address,
            chain_id=self.node_inquirer.chain_id,
        )
        pool_tokens = []
        for address in lp_and_gauge_token_addresses:
            pool_tokens += self.pools.get(address, [])

        # if gauge token is None, that means the gauge is an old one, without any token
        if (gauge_token := self._read_curve_asset(
            asset_address=gauge_address,
            encounter=TokenEncounterInfo(tx_ref=context.transaction.tx_hash),
        )) is not None:
            try:
                gauge_token = gauge_token.resolve_to_evm_token()
            except (WrongAssetType, UnknownAsset):
                gauge_token = None

        is_deposit = context.tx_log.topics[0] == DEPOSIT_TOPIC_V2
        expected_type = HistoryEventType.SPEND if is_deposit else HistoryEventType.RECEIVE
        for event in context.decoded_events:
            extra = event.extra_data or {}
            if (
                LP_OPERATION_EXTRA_DATA_KEY in extra or event.location_label != provider or
                (event.address != gauge_address and event.address not in self.curve_deposit_contracts) or  # noqa: E501
                not event.asset.is_evm_token()
            ):
                continue

            # Deposit-and-stake may have classified the outgoing transfer already.
            # Its gauge receives LP tokens rather than the user's underlying asset.
            deposit_and_stake = is_deposit and (
                extra.get('gauge_tokens') == raw_amount or
                extra.get('address_pool_tokens_received') in pool_tokens
            )
            if event.event_type != expected_type and not (
                deposit_and_stake and event.event_type == HistoryEventType.DEPOSIT
            ):
                continue

            evm_asset = event.asset.resolve_to_evm_token()
            if not deposit_and_stake and event.amount != asset_normalized_value(
                amount=raw_amount, asset=evm_asset,
            ):
                continue

            event.counterparty = CPT_CURVE
            found_event_modifying_balances = True
            gauge_events.append(event)
            if is_deposit:
                event.event_type = HistoryEventType.DEPOSIT
                event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED if gauge_token is not None else HistoryEventSubType.DEPOSIT_TO_PROTOCOL  # noqa: E501
                event.notes = f'Deposit {event.amount} {evm_asset.symbol} into {gauge_address} curve gauge'  # noqa: E501
                from_event_type = HistoryEventType.RECEIVE
                pair_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                event.extra_data = None
                pair_note = 'Receive {{amount}} {symbol} after depositing in {address} curve gauge'
            else:  # Withdraw
                event.event_type = HistoryEventType.WITHDRAWAL
                event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED if gauge_token is not None else HistoryEventSubType.WITHDRAW_FROM_PROTOCOL  # noqa: E501
                event.notes = f'Withdraw {event.amount} {evm_asset.symbol} from {gauge_address} curve gauge'  # noqa: E501
                from_event_type = HistoryEventType.SPEND
                pair_subtype = HistoryEventSubType.RETURN_WRAPPED
                event.extra_data = None
                pair_note = 'Return {{amount}} {symbol} to withdraw from {address} curve gauge'

        # `pair_note` is formatted twice, first below with `symbol` and `address`. `amount` is left
        # due to double {}. Then later in the action item `amount` is replaced by its value.
        action_items = [] if gauge_token is None or len(gauge_events) == 0 else [ActionItem(
            action='transform',
            from_event_type=from_event_type,  # pyright: ignore  # the above if check makes sure this exists
            from_event_subtype=HistoryEventSubType.NONE,
            asset=gauge_token,
            to_event_subtype=pair_subtype,  # pyright: ignore  # the above if check makes sure this exists
            to_notes=pair_note.format(  # pyright: ignore  # the above if check makes sure pair_node exists
                symbol=gauge_token.symbol,
                address=gauge_address,
            ),  # amount set at action item process
            to_counterparty=CPT_CURVE,
            paired_events_data=(gauge_events, from_event_type == HistoryEventType.RECEIVE),  # pyright: ignore  # the above if check makes sure from_event_type exists
        )]

        return EvmDecodingOutput(
            refresh_balances=found_event_modifying_balances,
            matched_counterparty=CPT_CURVE,
            action_items=action_items,
        )

    def _maybe_enrich_curve_transfers(self, context: EnricherContext) -> TransferEnrichmentOutput:
        """
        May raise:
        - UnknownAsset
        - WrongAssetType
        """
        source_address = bytes_to_address(context.tx_log.topics[1])
        if (
            context.event.event_type == HistoryEventType.RECEIVE and
            context.event.event_subtype == HistoryEventSubType.NONE and
            source_address in self.gauges
        ):
            crypto_asset = context.event.asset.resolve_to_crypto_asset()
            context.event.event_subtype = HistoryEventSubType.REWARD
            context.event.notes = f'Receive {context.event.amount} {crypto_asset.symbol} rewards from {source_address} curve gauge'  # noqa: E501
            context.event.counterparty = CPT_CURVE
            return TransferEnrichmentOutput(matched_counterparty=CPT_CURVE)
        return FAILED_ENRICHMENT_OUTPUT

    def decode_gauge_mints(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decodes minting of CRV happening in L2s via the ChildLiquidityGaugeFactory contract"""
        if (
            context.tx_log.topics[0] != MINTED_CRV or
            not self.base.is_tracked(user_address := bytes_to_address(context.tx_log.topics[1]))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        if len(context.tx_log.topics) == 2:  # CRV minter, gauge adddres not indexed
            gauge_address = bytes_to_address(context.tx_log.data[:32])
        else:
            gauge_address = bytes_to_address(context.tx_log.topics[2])

        for event in context.decoded_events:
            if (
                event.location_label == user_address and
                (event.address in self.crv_minter_addresses or event.address == ZERO_ADDRESS) and  # type: ignore # if we get here crv_minter_addresses are not none
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE
            ):
                event.notes = f'Claim {event.amount} CRV rewards from curve gauge {gauge_address}'
                event.event_subtype = HistoryEventSubType.REWARD
                event.counterparty = CPT_CURVE
                event.address = context.tx_log.address
                break
        else:
            log.error(f'Failed to match curve mint event in {context.transaction}. Skipping...')

        return DEFAULT_EVM_DECODING_OUTPUT

    # -- DecoderInterface methods

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        mappings = dict.fromkeys(self.curve_swap_routers, (self._decode_pool_events,))
        if self.crv_minter_addresses is not None:
            mappings |= dict.fromkeys(self.crv_minter_addresses, (self.decode_gauge_mints,))

        return mappings

    def enricher_rules(self) -> list[Callable]:
        return [self._maybe_enrich_curve_transfers]

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CURVE_COUNTERPARTY_DETAILS,)
