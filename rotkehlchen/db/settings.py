import json
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import MISSING, dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, NamedTuple

from rotkehlchen.api.websockets.typedefs import UserMessageEntry
from rotkehlchen.assets.asset import Asset, AssetWithOracles
from rotkehlchen.chain.evm.types import (
    DEFAULT_EVM_INDEXER_ORDER,
    DEFAULT_INDEXERS_ORDER,
    EvmIndexer,
    SerializableChainIndexerOrder,
)
from rotkehlchen.connections.types import ConnectionIdentifier
from rotkehlchen.constants import HOUR_IN_SECONDS
from rotkehlchen.constants.assets import A_EUR, A_USD
from rotkehlchen.constants.timing import YEAR_IN_SECONDS
from rotkehlchen.data_migrations.constants import LAST_USERDB_DATA_MIGRATION
from rotkehlchen.db.constants import UpdateType
from rotkehlchen.db.utils import str_to_bool
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.types import DEFAULT_HISTORICAL_PRICE_ORACLES_ORDER, HistoricalPriceOracle
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.oracles.structures import DEFAULT_CURRENT_PRICE_ORACLES_ORDER, CurrentPriceOracle
from rotkehlchen.types import (
    AVAILABLE_MODULES_MAP,
    DEFAULT_ADDRESS_NAME_PRIORITY,
    DEFAULT_OFF_MODULES,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
    AddressNameSource,
    ChainID,
    CostBasisMethod,
    ExternalService,
    LiquidityPoolProfitCalculationMethod,
    ModuleName,
    SupportedBlockchain,
    Timestamp,
)

if TYPE_CHECKING:
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

ROTKEHLCHEN_DB_VERSION: Final = 54
DEFAULT_TAXFREE_AFTER_PERIOD: Final = YEAR_IN_SECONDS
DEFAULT_INCLUDE_CRYPTO2CRYPTO: Final = True
DEFAULT_INCLUDE_GAS_COSTS: Final = True
DEFAULT_PREMIUM_SHOULD_SYNC: Final = False
DEFAULT_UI_FLOATING_PRECISION: Final = 2
DEFAULT_BALANCE_SAVE_FREQUENCY: Final = 24
DEFAULT_MAIN_CURRENCY: Final = A_USD
DEFAULT_DATE_DISPLAY_FORMAT: Final = '%d/%m/%Y %H:%M:%S %Z'
DEFAULT_SUBMIT_USAGE_ANALYTICS: Final = True
DEFAULT_ACTIVE_MODULES: Final = tuple(set(AVAILABLE_MODULES_MAP.keys()) - DEFAULT_OFF_MODULES)
DEFAULT_BTC_DERIVATION_GAP_LIMIT: Final = 20
DEFAULT_DISPLAY_DATE_IN_LOCALTIME: Final = True
DEFAULT_CURRENT_PRICE_ORACLES: Final = DEFAULT_CURRENT_PRICE_ORACLES_ORDER
DEFAULT_HISTORICAL_PRICE_ORACLES: Final = DEFAULT_HISTORICAL_PRICE_ORACLES_ORDER
DEFAULT_SSF_GRAPH_MULTIPLIER: Final = 0
DEFAULT_LAST_DATA_MIGRATION: Final = LAST_USERDB_DATA_MIGRATION
DEFAULT_COST_BASIS_METHOD: Final = CostBasisMethod.FIFO
DEFAULT_LP_PROFIT_CALCULATION_METHOD: Final = LiquidityPoolProfitCalculationMethod.VALUE
DEFAULT_TREAT_ETH2_AS_ETH: Final = True
DEFAULT_ETH_STAKING_TAXABLE_AFTER_WITHDRAWAL_ENABLED: Final = True
DEFAULT_INCLUDE_FEES_IN_COST_BASIS: Final = True
DEFAULT_INFER_ZERO_TIMED_BALANCES: Final = False  # If True the asset amount and value chart shows the 0 balance periods for an asset  # noqa: E501
DEFAULT_QUERY_RETRY_LIMIT: Final = 5
DEFAULT_CONNECT_TIMEOUT: Final = 30
DEFAULT_READ_TIMEOUT: Final = 30
DEFAULT_ORACLE_PENALTY_THRESHOLD_COUNT: Final = 5
DEFAULT_ORACLE_PENALTY_DURATION: Final = 1800
DEFAULT_AUTO_DELETE_CALENDAR_ENTRIES: Final = True
DEFAULT_AUTO_CREATE_CALENDAR_REMINDERS: Final = True
DEFAULT_ASK_USER_UPON_SIZE_DISCREPANCY: Final = True
DEFAULT_AUTO_DETECT_TOKENS: Final = True
DEFAULT_CSV_EXPORT_DELIMITER: Final = ','
DEFAULT_ASSET_MOVEMENT_AMOUNT_TOLERANCE: Final = FVal('0.005')
DEFAULT_ASSET_MOVEMENT_TIME_RANGE: Final = HOUR_IN_SECONDS * 20
DEFAULT_BRIDGE_MATCH_AMOUNT_TOLERANCE: Final = FVal('0.01')  # bridge relayer/bonder fees are larger than exchange withdrawal dust  # noqa: E501
DEFAULT_BRIDGE_MATCH_TIME_RANGE: Final = HOUR_IN_SECONDS * 4
DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD: Final = FVal('1e-18')
DEFAULT_AUTO_CREATE_PROFIT_EVENTS: Final = False
DEFAULT_INTERNAL_TXS_TO_REPULL: Final = 100
DEFAULT_INTERNAL_TX_CONFLICT_REPULL_FREQUENCY: Final = 900  # every 15 mins
DEFAULT_MCP_PRIVACY_MODE: Final = 'balanced'
NFT_MEDIA_POLICIES: Final = ('whitelisted', 'all')  # whose https links to load for NFTs
DEFAULT_NFT_MEDIA_POLICY: Final = 'whitelisted'
NFT_MEDIA_DOMAIN_RE: Final = re.compile(r'(?=.{1,253}\Z)[a-z0-9_-]{1,63}(\.[a-z0-9_-]{1,63})+')
DEFAULT_CHAINS_TO_SKIP_DETECTION: Final = (
    SupportedBlockchain.ETHEREUM,
    SupportedBlockchain.AVALANCHE,
    SupportedBlockchain.OPTIMISM,
    SupportedBlockchain.POLYGON_POS,
    SupportedBlockchain.ARBITRUM_ONE,
    SupportedBlockchain.BASE,
    SupportedBlockchain.GNOSIS,
    SupportedBlockchain.SCROLL,
)
DEFAULT_DISABLED_CHAIN_QUERIES: Final[Mapping[SupportedBlockchain, frozenset[str]]] = {}
DEFAULT_BEACON_RPC: Final = 'https://ethereum-beacon-api.publicnode.com'

LIST_KEYS: Final = (
    'current_price_oracles',
    'historical_price_oracles',
    'evmchains_to_skip_detection',
    'default_evm_indexer_order',
    'suppress_missing_key_msg_services',
)
JSON_KEYS: Final = ('evm_indexers_order', 'disabled_chain_queries')
BOOLEAN_KEYS: Final = (
    'holding_period_enabled',
    'have_premium',
    'include_crypto2crypto',
    'include_gas_costs',
    'premium_should_sync',
    'submit_usage_analytics',
    'display_date_in_localtime',
    'treat_eth2_as_eth',
    'eth_staking_taxable_after_withdrawal_enabled',
    'include_fees_in_cost_basis',
    'infer_zero_timed_balances',
    'auto_delete_calendar_entries',
    'auto_create_calendar_reminders',
    'ask_user_upon_size_discrepancy',
    'auto_detect_tokens',
    'auto_create_profit_events',
    'wallet_based_cost_tracking',
)
INTEGER_KEYS: Final = (
    'holding_period_length',
    'version',
    'ui_floating_precision',
    'balance_save_frequency',
    'btc_derivation_gap_limit',
    'ssf_graph_multiplier',
    'last_data_migration',
    'query_retry_limit',
    'connect_timeout',
    'read_timeout',
    'oracle_penalty_threshold_count',
    'oracle_penalty_duration',
    'asset_movement_time_range',
    'bridge_match_time_range',
    'internal_txs_to_repull',
    'internal_tx_conflict_repull_frequency',
)
STRING_KEYS: Final = (
    'holding_period_unit',
    'ksm_rpc_endpoint',
    'dot_rpc_endpoint',
    'beacon_rpc_endpoint',
    'btc_mempool_api',
    'date_display_format',
    'frontend_settings',
    'mcp_privacy_mode',
    'csv_export_delimiter',
    'ipfs_gateway',
    'nft_media_policy',
)
# String settings whose empty value means "not set". For these we delete the
# row from the DB instead of storing an empty string and we treat any empty
# value already in the DB as if the entry was missing (the dataclass default
# is then applied).
STRING_KEYS_REMOVE_IF_EMPTY: Final = frozenset({
    'ksm_rpc_endpoint',
    'dot_rpc_endpoint',
    'beacon_rpc_endpoint',
    'btc_mempool_api',
    'ipfs_gateway',
})
FVAL_KEYS: Final = (
    'asset_movement_amount_tolerance',
    'bridge_match_amount_tolerance',
    'negative_balance_dust_threshold',
)

UPDATE_TYPES_VERSIONS: Final = {x.serialize() for x in UpdateType}

CachedDBSettingsFieldNames = Literal[
    'have_premium',
    'version',
    'premium_should_sync',
    'include_crypto2crypto',
    'ui_floating_precision',
    'taxfree_after_period',
    'holding_period_enabled',
    'holding_period_length',
    'holding_period_unit',
    'balance_save_frequency',
    'include_gas_costs',
    'ksm_rpc_endpoint',
    'dot_rpc_endpoint',
    'beacon_rpc_endpoint',
    'btc_mempool_api',
    'main_currency',
    'date_display_format',
    'submit_usage_analytics',
    'active_modules',
    'frontend_settings',
    'btc_derivation_gap_limit',
    'display_date_in_localtime',
    'current_price_oracles',
    'historical_price_oracles',
    'evm_indexers_order',
    'default_evm_indexer_order',
    'ssf_graph_multiplier',
    'last_data_migration',
    'non_syncing_exchanges',
    'evmchains_to_skip_detection',
    'cost_basis_method',
    'lp_profit_calculation_method',
    'treat_eth2_as_eth',
    'eth_staking_taxable_after_withdrawal_enabled',
    'address_name_priority',
    'include_fees_in_cost_basis',
    'infer_zero_timed_balances',
    'query_retry_limit',
    'connect_timeout',
    'read_timeout',
    'oracle_penalty_threshold_count',
    'oracle_penalty_duration',
    'auto_delete_calendar_entries',
    'auto_create_calendar_reminders',
    'ask_user_upon_size_discrepancy',
    'asset_movement_amount_tolerance',
    'asset_movement_time_range',
    'bridge_match_amount_tolerance',
    'bridge_match_time_range',
    'negative_balance_dust_threshold',
    'suppress_missing_key_msg_services',
    'auto_create_profit_events',
    'wallet_based_cost_tracking',
    'internal_txs_to_repull',
    'internal_tx_conflict_repull_frequency',
    'disabled_chain_queries',
    'mcp_privacy_mode',
    'ipfs_gateway',
    'nft_media_policy',
    'nft_media_whitelist',
]

DBSettingsFieldTypes = (
    bool |
    int |
    str |
    FVal |
    Asset |
    Sequence[ModuleName] |
    Sequence[str] |
    Sequence[CurrentPriceOracle] |
    Sequence[HistoricalPriceOracle] |
    Mapping[ChainID, Sequence[EvmIndexer]] |
    Collection[ConnectionIdentifier] |
    CostBasisMethod |
    LiquidityPoolProfitCalculationMethod |
    Sequence[AddressNameSource] |
    Sequence[ExternalService] |
    Mapping[SupportedBlockchain, frozenset[str]]
)


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBSettings:
    have_premium: bool = False
    version: int = ROTKEHLCHEN_DB_VERSION
    last_write_ts: Timestamp = field(default=Timestamp(0))
    premium_should_sync: bool = DEFAULT_PREMIUM_SHOULD_SYNC
    include_crypto2crypto: bool = DEFAULT_INCLUDE_CRYPTO2CRYPTO
    ui_floating_precision: int = DEFAULT_UI_FLOATING_PRECISION
    taxfree_after_period: int | None = DEFAULT_TAXFREE_AFTER_PERIOD
    holding_period_enabled: bool = False
    holding_period_length: int = 1
    holding_period_unit: str = 'years'
    balance_save_frequency: int = DEFAULT_BALANCE_SAVE_FREQUENCY
    include_gas_costs: bool = DEFAULT_INCLUDE_GAS_COSTS
    # All three RPC endpoints below are optional. An empty value means the
    # endpoint is not set; the default substrate/beacon behavior is used.
    ksm_rpc_endpoint: str = ''
    dot_rpc_endpoint: str = ''
    beacon_rpc_endpoint: str = DEFAULT_BEACON_RPC
    btc_mempool_api: str = ''
    main_currency: Asset = DEFAULT_MAIN_CURRENCY
    date_display_format: str = DEFAULT_DATE_DISPLAY_FORMAT
    submit_usage_analytics: bool = DEFAULT_SUBMIT_USAGE_ANALYTICS
    active_modules: Sequence[ModuleName] = field(default=DEFAULT_ACTIVE_MODULES)  # type: ignore
    frontend_settings: str = ''
    btc_derivation_gap_limit: int = DEFAULT_BTC_DERIVATION_GAP_LIMIT
    display_date_in_localtime: bool = DEFAULT_DISPLAY_DATE_IN_LOCALTIME
    current_price_oracles: Sequence[CurrentPriceOracle] = field(default=DEFAULT_CURRENT_PRICE_ORACLES)  # noqa: E501
    historical_price_oracles: Sequence[HistoricalPriceOracle] = field(default=DEFAULT_HISTORICAL_PRICE_ORACLES)  # noqa: E501
    evm_indexers_order: SerializableChainIndexerOrder = field(default=DEFAULT_INDEXERS_ORDER)
    default_evm_indexer_order: Sequence[EvmIndexer] = field(default=DEFAULT_EVM_INDEXER_ORDER)
    ssf_graph_multiplier: int = DEFAULT_SSF_GRAPH_MULTIPLIER
    last_data_migration: int = DEFAULT_LAST_DATA_MIGRATION
    non_syncing_exchanges: frozenset[ConnectionIdentifier] = field(default_factory=frozenset)
    evmchains_to_skip_detection: Sequence[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE] = DEFAULT_CHAINS_TO_SKIP_DETECTION  # Both EVM and EVMLike chains # noqa: E501
    disabled_chain_queries: Mapping[SupportedBlockchain, frozenset[str]] = field(default_factory=dict)  # noqa: E501
    cost_basis_method: CostBasisMethod = DEFAULT_COST_BASIS_METHOD
    lp_profit_calculation_method: LiquidityPoolProfitCalculationMethod = (
        DEFAULT_LP_PROFIT_CALCULATION_METHOD
    )
    treat_eth2_as_eth: bool = DEFAULT_TREAT_ETH2_AS_ETH
    eth_staking_taxable_after_withdrawal_enabled: bool = DEFAULT_ETH_STAKING_TAXABLE_AFTER_WITHDRAWAL_ENABLED  # noqa: E501
    address_name_priority: Sequence[AddressNameSource] = DEFAULT_ADDRESS_NAME_PRIORITY
    include_fees_in_cost_basis: bool = DEFAULT_INCLUDE_FEES_IN_COST_BASIS
    infer_zero_timed_balances: bool = DEFAULT_INFER_ZERO_TIMED_BALANCES
    query_retry_limit: int = DEFAULT_QUERY_RETRY_LIMIT
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    read_timeout: int = DEFAULT_READ_TIMEOUT
    oracle_penalty_threshold_count: int = DEFAULT_ORACLE_PENALTY_THRESHOLD_COUNT
    oracle_penalty_duration: int = DEFAULT_ORACLE_PENALTY_DURATION
    auto_delete_calendar_entries: bool = DEFAULT_AUTO_DELETE_CALENDAR_ENTRIES
    auto_create_calendar_reminders: bool = DEFAULT_AUTO_CREATE_CALENDAR_REMINDERS
    ask_user_upon_size_discrepancy: bool = DEFAULT_ASK_USER_UPON_SIZE_DISCREPANCY
    auto_detect_tokens: bool = DEFAULT_AUTO_DETECT_TOKENS
    csv_export_delimiter: str = DEFAULT_CSV_EXPORT_DELIMITER
    asset_movement_amount_tolerance: FVal = DEFAULT_ASSET_MOVEMENT_AMOUNT_TOLERANCE
    asset_movement_time_range: int = DEFAULT_ASSET_MOVEMENT_TIME_RANGE
    bridge_match_amount_tolerance: FVal = DEFAULT_BRIDGE_MATCH_AMOUNT_TOLERANCE
    bridge_match_time_range: int = DEFAULT_BRIDGE_MATCH_TIME_RANGE
    negative_balance_dust_threshold: FVal = DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD
    suppress_missing_key_msg_services: list[ExternalService] = field(default_factory=list)
    auto_create_profit_events: bool = DEFAULT_AUTO_CREATE_PROFIT_EVENTS
    wallet_based_cost_tracking: bool = False
    internal_txs_to_repull: int = DEFAULT_INTERNAL_TXS_TO_REPULL
    internal_tx_conflict_repull_frequency: int = DEFAULT_INTERNAL_TX_CONFLICT_REPULL_FREQUENCY
    mcp_privacy_mode: str = DEFAULT_MCP_PRIVACY_MODE
    ipfs_gateway: str = ''
    nft_media_policy: str = DEFAULT_NFT_MEDIA_POLICY
    nft_media_whitelist: Sequence[str] = ()

    def for_cost_basis(self) -> DBSettings:
        """Return the effective accounting settings without changing saved preferences."""
        if self.cost_basis_method in (CostBasisMethod.CANADA, CostBasisMethod.UK):
            return replace(
                self, wallet_based_cost_tracking=False, taxfree_after_period=None,
                holding_period_enabled=False,
            )
        if self.cost_basis_method != CostBasisMethod.FRANCE:
            return self

        return replace(
            self,
            main_currency=A_EUR,
            wallet_based_cost_tracking=False,
            include_crypto2crypto=False,
            include_fees_in_cost_basis=True,
            taxfree_after_period=None,
            holding_period_enabled=False,
        )

    def serialize(self) -> dict[str, Any]:
        settings_dict = {}
        for field_entry in fields(self):
            value = getattr(self, field_entry.name)
            if value is not None:
                serialized_value = serialize_db_setting(
                    value=value,
                    setting=field_entry.name,
                    is_modifiable=False,
                )
            else:
                serialized_value = value

            settings_dict[field_entry.name] = serialized_value

        return settings_dict


# Cache of dataclass defaults so we don't instantiate DBSettings every time
# we need to look up a default value for a setting.
_DBSETTINGS_DEFAULTS: Final[dict[str, Any]] = {
    field_entry.name: (
        field_entry.default_factory()
        if field_entry.default_factory is not MISSING
        else field_entry.default
    )
    for field_entry in fields(DBSettings)
}


class ModifiableDBSettings(NamedTuple):
    premium_should_sync: bool | None = None
    include_crypto2crypto: bool | None = None
    ui_floating_precision: int | None = None
    taxfree_after_period: int | None = None
    holding_period_enabled: bool | None = None
    holding_period_length: int | None = None
    holding_period_unit: str | None = None
    balance_save_frequency: int | None = None
    include_gas_costs: bool | None = None
    ksm_rpc_endpoint: str | None = None
    dot_rpc_endpoint: str | None = None
    beacon_rpc_endpoint: str | None = None
    main_currency: AssetWithOracles | None = None
    date_display_format: str | None = None
    submit_usage_analytics: bool | None = None
    active_modules: list[ModuleName] | None = None
    frontend_settings: str | None = None
    btc_derivation_gap_limit: int | None = None
    display_date_in_localtime: bool | None = None
    current_price_oracles: list[CurrentPriceOracle] | None = None
    historical_price_oracles: list[HistoricalPriceOracle] | None = None
    evm_indexers_order: SerializableChainIndexerOrder | None = None
    default_evm_indexer_order: list[EvmIndexer] | None = None
    ssf_graph_multiplier: int | None = None
    non_syncing_exchanges: list[ConnectionIdentifier] | None = None
    evmchains_to_skip_detection: list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE] | None = None
    disabled_chain_queries: Mapping[SupportedBlockchain, frozenset[str]] | None = None
    cost_basis_method: CostBasisMethod | None = None
    lp_profit_calculation_method: LiquidityPoolProfitCalculationMethod | None = None
    treat_eth2_as_eth: bool | None = None
    eth_staking_taxable_after_withdrawal_enabled: bool | None = None
    address_name_priority: list[AddressNameSource] | None = None
    include_fees_in_cost_basis: bool | None = None
    infer_zero_timed_balances: bool | None = None
    query_retry_limit: int | None = None
    connect_timeout: int | None = None
    read_timeout: int | None = None
    oracle_penalty_threshold_count: int | None = None
    oracle_penalty_duration: int | None = None
    auto_delete_calendar_entries: bool | None = None
    auto_create_calendar_reminders: bool | None = None
    ask_user_upon_size_discrepancy: bool | None = None
    auto_detect_tokens: bool | None = None
    csv_export_delimiter: str | None = None
    btc_mempool_api: str | None = None
    asset_movement_amount_tolerance: FVal | None = None
    asset_movement_time_range: int | None = None
    bridge_match_amount_tolerance: FVal | None = None
    bridge_match_time_range: int | None = None
    negative_balance_dust_threshold: FVal | None = None
    suppress_missing_key_msg_services: list[ExternalService] | None = None
    auto_create_profit_events: bool | None = None
    wallet_based_cost_tracking: bool | None = None
    internal_txs_to_repull: int | None = None
    internal_tx_conflict_repull_frequency: int | None = None
    mcp_privacy_mode: str | None = None
    ipfs_gateway: str | None = None
    nft_media_policy: str | None = None
    nft_media_whitelist: Sequence[str] | None = None

    def cost_basis_currency_error(self, current: DBSettings) -> str | None:
        if (
            (self.cost_basis_method or current.cost_basis_method) == CostBasisMethod.FRANCE and
            (self.main_currency or current.main_currency) != A_EUR
        ):
            reason = 'The France cost basis method requires EUR as the main currency.'
            if current.cost_basis_method == CostBasisMethod.FRANCE:
                return f'{reason} Select another cost basis method before switching currencies.'
            return f'{reason} Set the main currency to EUR first or update both settings together.'
        return None

    def validate_holding_periods(self, current: DBSettings) -> None:
        """Check both effective values, including the -1 sentinel for removing the exemption."""
        split = self.holding_period_enabled
        taxfree = self.taxfree_after_period
        if split is None:
            split = current.holding_period_enabled
        if taxfree is None:
            taxfree = current.taxfree_after_period
        if split and taxfree is not None and taxfree > 0:
            raise InputError('Disable the tax-free period before using short and long-term gains')

    def serialize(self) -> dict[str, Any]:
        settings_dict = {}
        for setting in ModifiableDBSettings._fields:
            value = getattr(self, setting)
            if value is not None:
                serialized_value = serialize_db_setting(
                    value=value,
                    setting=setting,
                    is_modifiable=True,
                )
                settings_dict[setting] = serialized_value
        return settings_dict


def read_boolean(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return str_to_bool(value)
    # else
    raise DeserializationError(
        f'Failed to read a boolean from {value} which is of type {type(value)}',
    )


def _deserialize_evm_indexers_order(value: str) -> SerializableChainIndexerOrder:
    """Deserialize per-chain indexer order mapping."""
    result: dict[ChainID, Sequence[EvmIndexer]] = {}
    try:
        indexers = json.loads(value)
    except json.JSONDecodeError as e:
        log.error(f'Failed to load indexers settings due to {e}. Skipping')
        return SerializableChainIndexerOrder(result)

    for chain in EVM_CHAIN_IDS_WITH_TRANSACTIONS:
        if (order := indexers.get(chain.to_name())) is not None:
            try:
                result[chain] = [EvmIndexer.deserialize(idx) for idx in order]
            except DeserializationError as e:
                log.error(
                    f'Found unexpected indexer for chain {chain.to_name()} in '
                    f'{order} with {e}. Skipping',
                )

    return SerializableChainIndexerOrder(result)


def db_settings_from_dict(
        settings_dict: dict[str, Any],
        msg_aggregator: MessagesAggregator,
) -> DBSettings:
    specified_args: dict[str, Any] = {}
    for key, value in settings_dict.items():
        if key in BOOLEAN_KEYS:
            specified_args[key] = read_boolean(value)
        elif key in INTEGER_KEYS:
            specified_args[key] = int(value)
        elif key in STRING_KEYS:
            if key in STRING_KEYS_REMOVE_IF_EMPTY and value == '':
                continue  # treat empty as not set so the dataclass default applies
            specified_args[key] = str(value)
        elif key in FVAL_KEYS:
            specified_args[key] = FVal(value)
        elif key in {
            'calculate_past_cost_basis', 'use_asset_collections_in_cost_basis',
            'pnl_csv_with_formulas', 'pnl_csv_have_summary',
        }:
            continue  # obsolete report settings in existing profiles
        elif key in UPDATE_TYPES_VERSIONS:
            continue  # these are handled separately
        elif key == 'taxfree_after_period':
            # taxfree_after_period can also be None, to signify disabled setting
            if value is None:
                specified_args[key] = value
            else:
                int_value = int(value)
                if int_value <= 0:
                    # user_messages imports this module at load time, so it cannot be imported back
                    from rotkehlchen.user_messages import LocalDbProblem
                    msg_aggregator.add_warning(
                        f'A negative or zero value ({int_value}) for taxfree_after_period '
                        f'ended up in the DB. Setting it to None. Please open an issue in '
                        f'Github: https://github.com/rotki/rotki/issues/new/choose',
                        classification=LocalDbProblem(entry=UserMessageEntry.SETTING),
                    )
                    int_value = None  # type: ignore[assignment]  # we do it on purpose
                specified_args[key] = int_value

        elif key == 'main_currency':
            specified_args[key] = Asset(str(value)).resolve_to_asset_with_oracles()
        elif key == 'last_write_ts':
            specified_args[key] = Timestamp(int(value))
        elif key == 'active_modules':
            specified_args[key] = [
                module for module in json.loads(value)
                if module in AVAILABLE_MODULES_MAP
            ]
        elif key == 'current_price_oracles':
            oracles = json.loads(value)
            specified_args[key] = [CurrentPriceOracle.deserialize(oracle) for oracle in oracles]
        elif key == 'historical_price_oracles':
            oracles = json.loads(value)
            specified_args[key] = [HistoricalPriceOracle.deserialize(oracle) for oracle in oracles]
        elif key == 'evm_indexers_order':
            specified_args[key] = _deserialize_evm_indexers_order(value=value)
        elif key == 'default_evm_indexer_order':
            specified_args[key] = [EvmIndexer.deserialize(entry) for entry in json.loads(value)]
        elif key == 'non_syncing_exchanges':
            values = json.loads(value)
            specified_args[key] = frozenset(ConnectionIdentifier(x) for x in values)
        elif key == 'evmchains_to_skip_detection':
            values = json.loads(value)
            specified_args[key] = [SupportedBlockchain.deserialize(x) for x in values]
        elif key == 'disabled_chain_queries':
            specified_args[key] = {
                SupportedBlockchain.deserialize(chain): frozenset(addrs)
                for chain, addrs in json.loads(value).items()
            }
        elif key == 'cost_basis_method':
            specified_args[key] = CostBasisMethod.deserialize(value)
        elif key == 'lp_profit_calculation_method':
            specified_args[key] = LiquidityPoolProfitCalculationMethod.deserialize(value)
        elif key in {'address_name_priority', 'nft_media_whitelist'}:
            specified_args[key] = json.loads(value)
        elif key == 'suppress_missing_key_msg_services':
            specified_args[key] = [ExternalService.deserialize(x) for x in json.loads(value)]
        else:
            log.error(
                f'Unknown DB setting {key} given. Ignoring it. Should not '
                f'happen so please open an issue in Github.',
            )

    return DBSettings(**specified_args)


def serialize_db_setting(
        value: Any,
        setting: Any,
        is_modifiable: bool,
) -> Any:
    """Utility function to serialize a db setting.
    `is_modifiable` represents `ModifiableDBSettings` specific flag.
    """
    # Handle settings that serialize regardless of is_modifiable
    if setting in {'main_currency', 'cost_basis_method', 'lp_profit_calculation_method'}:
        return value.serialize()  # pylint: disable=no-member
    if setting in FVAL_KEYS:
        return str(value)  # FVal isn't json serializable so needs converted to string in all cases
    if setting == 'non_syncing_exchanges':  # connection identifiers
        return json.dumps(sorted(value)) if is_modifiable else sorted(value)
    if setting == 'disabled_chain_queries':
        serialized = {chain.serialize(): sorted(addrs) for chain, addrs in value.items()}
        return json.dumps(serialized) if is_modifiable else serialized

    if is_modifiable:
        if isinstance(value, bool):
            # We need to save booleans as strings in the DB
            return str(value)
        if setting == 'taxfree_after_period' and value == -1:
            # taxfree_after_period of -1 by the user means disable the setting
            return None
        if setting in {'active_modules', 'address_name_priority', 'nft_media_whitelist'}:
            return json.dumps(value)
        if setting in LIST_KEYS:
            return json.dumps([x.serialize() for x in value])
        if setting in JSON_KEYS:
            return json.dumps(value.serialize())
    else:
        if setting in LIST_KEYS:
            return [x.serialize() for x in value]
        if setting in JSON_KEYS:
            return value.serialize()

    return value


def parse_frontend_settings(raw: str) -> dict[str, Any]:
    """Read the frontend settings blob, or an empty object if it is not a JSON object"""
    if raw == '':
        return {}

    try:
        settings = json.loads(raw)
    except json.JSONDecodeError as e:
        log.error('Stored frontend settings are not valid JSON: %s', e)
        return {}

    return settings if isinstance(settings, dict) else {}


class CachedSettings:
    """
    Singleton class that manages the cached settings.

    It is initialized with default settings whenever it is created.
    When a user is unlocked on login/signup, it will be updated with
    saved DB settings if any via the initialize method and is reset
    on user logout. This way the cached settings are bound to the
    user's session and not shared between users. It is updated when a
    setting is updated.

    Keep in mind:
    - last_write_ts is not cached for performance reasons
    (see comment on write_ctx method of DBConnection class)
    - settings that are not attributes of the DBSettings dataclass and are
    not set with the set_setting method are not being cached. Settings not in the DBSettings
    but set with the set_setting method are cached.
    """
    __instance: CachedSettings | None = None
    _settings: DBSettings = DBSettings()  # the default settings values
    _evm_indexers_order_per_chain: ClassVar[Mapping[ChainID, tuple[EvmIndexer, ...]]] = {}
    evm_indexers_order_override_var: ClassVar[ContextVar[tuple[EvmIndexer, ...] | None]] = ContextVar(  # noqa: E501
        'cachedsettings_evm_indexer_override',
        default=None,
    )

    def __new__(cls) -> CachedSettings:   # noqa: PYI034  # singleton is an exception
        if CachedSettings.__instance is not None:
            return CachedSettings.__instance

        CachedSettings.__instance = super().__new__(cls)
        CachedSettings.__instance._refresh_indexers_cache()
        return CachedSettings.__instance

    def _refresh_indexers_cache(self) -> None:
        """Normalize indexer order once for quick lookups.

        A chain the user has not ordered keeps its built-in order, since the saved setting
        only holds the chains the user changed. Only chains without one use the default order.
        """
        chain_to_indexers: dict[ChainID, tuple[EvmIndexer, ...]] = {}
        for chain in EVM_CHAIN_IDS_WITH_TRANSACTIONS:
            chain_to_indexers[chain] = tuple(self._settings.evm_indexers_order.get(
                chain,
                DEFAULT_INDEXERS_ORDER.get(chain, self._settings.default_evm_indexer_order),
            ))

        self.__class__._evm_indexers_order_per_chain = chain_to_indexers

    def initialize(self, settings: DBSettings) -> None:
        """Initialize with saved DB settings

        This overwrites the default db settings set at class instantiation"""
        self._settings = settings
        self._refresh_indexers_cache()

    def reset(self) -> None:
        self._settings = DBSettings()
        self._refresh_indexers_cache()

    def update_entry(self, attr: str, value: DBSettingsFieldTypes) -> None:
        if attr in STRING_KEYS_REMOVE_IF_EMPTY and value == '':
            # Mirror the deserialization behavior: an empty value means the
            # entry was unset, so fall back to the dataclass default.
            value = _DBSETTINGS_DEFAULTS[attr]
        setattr(self._settings, attr, value)
        if attr in ('evm_indexers_order', 'default_evm_indexer_order'):
            self._refresh_indexers_cache()

    def update_entries(self, settings: ModifiableDBSettings) -> None:
        for attr in settings._fields:
            if getattr(settings, attr) is None:  # ModifiableDBSettings contain the values to modify and None for the others. Ignore None  # noqa: E501
                continue
            self.update_entry(attr, getattr(settings, attr))

    def get_entry(self, attr: CachedDBSettingsFieldNames) -> DBSettingsFieldTypes:
        return getattr(self._settings, attr)

    def get_settings(self) -> DBSettings:
        return self._settings

    # commonly used settings with their own get function
    def get_timeout_tuple(self) -> tuple[int, int]:
        conn_timeout = self.get_entry('connect_timeout')
        read_timeout = self.get_entry('read_timeout')
        return conn_timeout, read_timeout  # type: ignore

    def get_query_retry_limit(self) -> int:
        return self.get_entry('query_retry_limit')  # type: ignore

    def get_evm_indexers_order_for_chain(self, chain_id: ChainID) -> tuple[EvmIndexer, ...]:
        """Return chain-specific indexer order falling back to defaults."""
        default_order = self._evm_indexers_order_per_chain[chain_id]
        if (override := self.evm_indexers_order_override_var.get()) is None:
            return default_order

        return tuple(override)

    @property
    def oracle_penalty_duration(self) -> int:
        return self._settings.oracle_penalty_duration

    @property
    def oracle_penalty_threshold_count(self) -> int:
        return self._settings.oracle_penalty_threshold_count

    @property
    def main_currency(self) -> Asset:
        return self._settings.main_currency
