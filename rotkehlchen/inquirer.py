import logging
import operator
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from threading import Event, Lock, local
from time import monotonic
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    NamedTuple,
    TypeVar,
    Union,
    overload,
)

from eth_abi import decode as decode_abi
from eth_utils import function_signature_to_4byte_selector

from rotkehlchen.api.websockets.typedefs import UserMessageEntry
from rotkehlchen.assets.asset import Asset, AssetWithOracles, EvmToken, FiatAsset, UnderlyingToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    get_or_create_evm_token,
    get_single_underlying_token,
    token_normalized_value_decimals,
)
from rotkehlchen.chain.arbitrum_one.modules.umami.constants import CPT_UMAMI
from rotkehlchen.chain.arbitrum_one.modules.umami.utils import get_umami_vault_token_price
from rotkehlchen.chain.ethereum.defi.price import handle_defi_price_query
from rotkehlchen.chain.ethereum.modules.across.constants import ACROSS_HUB_POOL_ABI, HUB_POOL
from rotkehlchen.chain.ethereum.modules.compound.utils import is_compound_v2_share
from rotkehlchen.chain.ethereum.modules.kiln.utils import get_kiln_receipt_token_price
from rotkehlchen.chain.ethereum.modules.yearn.constants import (
    CPT_YEARN_STAKING,
    CPT_YEARN_V2,
    CPT_YEARN_V3,
)
from rotkehlchen.chain.evm.constants import ETH_SPECIAL_ADDRESS
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.across.constants import CPT_ACROSS
from rotkehlchen.chain.evm.decoding.aura_finance.constants import CPT_AURA_FINANCE
from rotkehlchen.chain.evm.decoding.aura_finance.utils import get_aura_pool_price
from rotkehlchen.chain.evm.decoding.balancer.constants import (
    BALANCER_CACHE_TYPE_MAPPING,
    CPT_BALANCER_V1,
    CPT_BALANCER_V2,
    CPT_BALANCER_V3,
    CPT_BEETS_V2,
    CPT_BEETS_V3,
)
from rotkehlchen.chain.evm.decoding.balancer.snapshot import (
    balancer_snapshot_addresses,
    import_balancer_snapshot_for_activity,
)
from rotkehlchen.chain.evm.decoding.balancer.utils import get_balancer_pool_price
from rotkehlchen.chain.evm.decoding.beefy_finance.constants import CPT_BEEFY_FINANCE
from rotkehlchen.chain.evm.decoding.beefy_finance.utils import query_beefy_vault_price
from rotkehlchen.chain.evm.decoding.curve.constants import (
    CPT_CURVE,
    CURVE_CHAIN_ID_TYPE,
    CURVE_CHAIN_IDS,
)
from rotkehlchen.chain.evm.decoding.curve.lend.constants import CURVE_LEND_VAULT_SYMBOL
from rotkehlchen.chain.evm.decoding.curve.lend.utils import get_curve_vault_token_price
from rotkehlchen.chain.evm.decoding.gearbox.constants import CPT_GEARBOX
from rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache import (
    ensure_gearbox_lp_underlying_tokens,
    read_gearbox_farming_token_to_pool_addresses,
)
from rotkehlchen.chain.evm.decoding.hop.constants import CPT_HOP
from rotkehlchen.chain.evm.decoding.kiln.constants import CPT_KILN
from rotkehlchen.chain.evm.decoding.kiln.utils import get_kiln_vault_token_price
from rotkehlchen.chain.evm.decoding.morpho.constants import CPT_MORPHO
from rotkehlchen.chain.evm.decoding.morpho.utils import get_morpho_vault_token_price
from rotkehlchen.chain.evm.decoding.pendle.constants import CPT_PENDLE
from rotkehlchen.chain.evm.decoding.pendle.utils import query_pendle_price
from rotkehlchen.chain.evm.decoding.quickswap.constants import CPT_QUICKSWAP_V3, CPT_QUICKSWAP_V4
from rotkehlchen.chain.evm.decoding.quickswap.v3.utils import get_quickswap_v3_position_price
from rotkehlchen.chain.evm.decoding.quickswap.v4.utils import get_quickswap_v4_position_price
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3, CPT_UNISWAP_V4
from rotkehlchen.chain.evm.decoding.uniswap.v3.utils import (
    get_uniswap_v3_position_price,
    get_uniswap_v3_position_prices,
)
from rotkehlchen.chain.evm.decoding.uniswap.v4.price import get_uniswap_v4_position_price
from rotkehlchen.chain.evm.decoding.velodrome.constants import CPT_AERODROME, CPT_VELODROME
from rotkehlchen.chain.evm.decoding.velodrome.utils import get_slipstream_position_price
from rotkehlchen.chain.evm.decoding.woo_fi.constants import CPT_WOO_FI
from rotkehlchen.chain.evm.decoding.woo_fi.utils import query_woo_fi_token_price
from rotkehlchen.chain.evm.manual_price_nfts import is_manual_price_nft
from rotkehlchen.chain.evm.protocol_constants import (
    EVM_PROTOCOLS_WITH_PRICE_LOGIC,
    LP_TOKEN_AS_POOL_PROTOCOLS,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.evm.utils import lp_price_from_uniswaplike_pool_contract
from rotkehlchen.concurrency.cancellation import checkpoint
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import (
    A_3CRV,
    A_BSQ,
    A_BTC,
    A_CRV_3CRV,
    A_CRV_3CRVSUSD,
    A_CRV_GUSD,
    A_CRV_RENWBTC,
    A_CRV_YPAX,
    A_CRVP_DAIUSDCTBUSD,
    A_CRVP_DAIUSDCTTUSD,
    A_CRVP_RENWSBTC,
    A_DAI,
    A_ETH,
    A_ETH2,
    A_EUR,
    A_FARM_CRVRENWBTC,
    A_FARM_DAI,
    A_FARM_RENBTC,
    A_FARM_TUSD,
    A_FARM_USDC,
    A_FARM_USDT,
    A_FARM_WBTC,
    A_FARM_WETH,
    A_KFEE,
    A_TUSD,
    A_USD,
    A_USDC,
    A_USDT,
    A_WETH,
    A_YV1_3CRV,
    A_YV1_ALINK,
    A_YV1_DAI,
    A_YV1_DAIUSDCTBUSD,
    A_YV1_DAIUSDCTTUSD,
    A_YV1_GUSD,
    A_YV1_RENWSBTC,
    A_YV1_TUSD,
    A_YV1_USDC,
    A_YV1_USDT,
    A_YV1_WETH,
    A_YV1_YFI,
)
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.resolver import ethaddress_to_identifier, evm_address_to_identifier
from rotkehlchen.constants.timing import DAY_IN_SECONDS, MONTH_IN_SECONDS
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import TRANSIENT_FAILURE_CAUSES
from rotkehlchen.errors.defi import DefiPoolError
from rotkehlchen.errors.misc import (
    BlockchainQueryError,
    InputError,
    NotERC20Conformant,
    RemoteError,
    alternatives_cause,
)
from rotkehlchen.errors.price import PriceQueryUnsupportedAsset
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.ecb import ECBRates
from rotkehlchen.externalapis.frankfurter import (
    get_current_frankfurter_exchange_rates,
    get_historical_frankfurter_exchange_rates,
)
from rotkehlchen.externalapis.xratescom import (
    get_current_xratescom_exchange_rates,
    get_historical_xratescom_exchange_rates,
)
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import (
    compute_cache_key,
    globaldb_get_unique_cache_value,
    globaldb_set_unique_cache_value_at_ts,
    read_curve_pool_tokens,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler, GlobalDBState
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.interfaces import CurrentPriceOracleInterface
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import (
    CacheType,
    ChainID,
    Price,
    Timestamp,
    TokenKind,
)
from rotkehlchen.user_messages import LocalDbProblem
from rotkehlchen.utils.data_structures import LRUCacheWithRemove
from rotkehlchen.utils.misc import timestamp_to_daystart_timestamp, ts_now
from rotkehlchen.utils.mixins.penalizable_oracle import PenalizablePriceOracleMixin

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.chain.arbitrum_one.manager import ArbitrumOneManager
    from rotkehlchen.chain.base.manager import BaseManager
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.chain.ethereum.oracles.onchain import OnchainPriceOracle
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.chain.gnosis.manager import GnosisManager
    from rotkehlchen.chain.optimism.manager import OptimismManager
    from rotkehlchen.chain.polygon_pos.manager import PolygonPOSManager
    from rotkehlchen.externalapis.alchemy import Alchemy
    from rotkehlchen.externalapis.birdeye import Birdeye
    from rotkehlchen.externalapis.coingecko import Coingecko
    from rotkehlchen.externalapis.cryptocompare import Cryptocompare
    from rotkehlchen.externalapis.defillama import Defillama
    from rotkehlchen.externalapis.kraken import Kraken
    from rotkehlchen.externalapis.moralis import Moralis
    from rotkehlchen.globaldb.manual_price_oracles import ManualCurrentOracle
    from rotkehlchen.user_messages import MessagesAggregator


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

CURRENT_PRICE_CACHE_SECS = 300  # 5 mins
INFLIGHT_PRICE_WAIT_SECS: Final = 60  # max wait for another call already querying the same price
INFLIGHT_PRICE_CANCEL_CHECK_SECS: Final = 0.25  # how often a waiting call checks for cancellation
DEFAULT_RATE_LIMIT_WAITING_TIME = 60  # seconds
BTC_PER_BSQ = FVal('0.00000100')  # 1 BST == 100 satoshi https://docs.bisq.network/dao/specification#bsq-token

ASSETS_UNDERLYING_BTC = (
    A_YV1_RENWSBTC,
    A_FARM_CRVRENWBTC,
    A_FARM_RENBTC,
    A_FARM_WBTC,
    A_CRV_RENWBTC,
    A_CRVP_RENWSBTC,
)


CurrentPriceOracleInstance = Union[
    'Alchemy',
    'Birdeye',
    'Coingecko',
    'Cryptocompare',
    'Defillama',
    'Kraken',
    'Moralis',
    'OnchainPriceOracle',
    'ManualCurrentOracle',
]


def _check_curve_contract_call(decoded: tuple[Any, ...]) -> bool:
    """
    Checks the result of decoding curve contract methods to verify:
    - The result is a tuple
    - It should return only one value
    - The value should be an integer
    Returns true if the decode was correct
    """
    return (
        isinstance(decoded, tuple) and
        len(decoded) == 1 and
        isinstance(decoded[0], int)
    )


def get_underlying_asset_price(token: EvmToken) -> tuple[Price | None, CurrentPriceOracle]:
    """Gets the underlying asset price for the given evm token

    TODO: This should be eventually pulled from the assets DB. All of these
    need to be updated, to contain proper protocol, and underlying assets.
    """
    price, oracle = None, CurrentPriceOracle.BLOCKCHAIN
    if token.protocol in (CPT_AERODROME, CPT_VELODROME) and token.token_kind == TokenKind.ERC721:
        price = get_slipstream_position_price(  # concentrated liquidity position NFT
            token=token,
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
            price_func=Inquirer.find_usd_price,
        )
    elif token.protocol in LP_TOKEN_AS_POOL_PROTOCOLS:
        price = Inquirer().find_lp_price_from_uniswaplike_pool(token)
    elif token.protocol == CPT_ACROSS:
        price = Inquirer().find_across_lp_price(token)
    elif (
            token == 'eip155:1/erc20:0x0655977FEb2f289A4aB78af67BAB0d17aAb84367' or  # scrvUSD
            (token.protocol == CPT_CURVE and token.symbol == CURVE_LEND_VAULT_SYMBOL)
    ):
        price = get_curve_vault_token_price(
            vault_token=token,
            inquirer=Inquirer(),  # Initialize here to avoid a circular import
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
        )
    elif token.protocol == CPT_CURVE:
        price = Inquirer().find_curve_pool_price(token)
    elif token.protocol == CPT_YEARN_V2:
        price = Inquirer().find_yearn_price(token, 'YEARN_VAULT_V2')
    elif token.protocol == CPT_YEARN_V3:
        price = Inquirer().find_yearn_price(token, 'YEARN_VAULT_V3')
    elif token.protocol == CPT_GEARBOX:
        price = Inquirer().find_gearbox_price(token)
    elif token.protocol == CPT_HOP:
        price = Inquirer().find_hop_lp_price(token)
    elif token.protocol == CPT_YEARN_STAKING:
        price = Inquirer().find_yearn_staking_price(token)
    elif token.protocol == CPT_UMAMI:
        price = get_umami_vault_token_price(
            vault_token=token,
            inquirer=Inquirer(),  # Initialize here to avoid a circular import
            evm_inquirer=Inquirer.get_evm_manager(chain_id=ChainID.ARBITRUM_ONE).node_inquirer,
        )
    elif token.protocol == CPT_MORPHO:
        price = get_morpho_vault_token_price(
            vault_token=token,
            inquirer=Inquirer(),  # Initialize here to avoid a circular import
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
        )
    elif token.protocol in (
        CPT_BALANCER_V1,
        CPT_BALANCER_V2,
        CPT_BALANCER_V3,
        CPT_BEETS_V2,
        CPT_BEETS_V3,
    ):
        price = get_balancer_pool_price(
            pool_token=token,
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
            inquirer=Inquirer(),  # Initialize here to avoid a circular import
        )
    elif token.protocol == CPT_AURA_FINANCE:
        price = get_aura_pool_price(
            inquirer=Inquirer(),
            token=token,
        )
    elif token.protocol == CPT_UNISWAP_V3:
        price = get_uniswap_v3_position_price(
            token=token,
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
            price_func=Inquirer.find_usd_price,
        )
    elif token.protocol == CPT_UNISWAP_V4:
        price = get_uniswap_v4_position_price(
            token=token,
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
            price_func=Inquirer.find_usd_price,
        )
    elif token.protocol == CPT_QUICKSWAP_V3 and token.chain_id == ChainID.POLYGON_POS:  # V3 is only in polygon  # noqa: E501
        price = get_quickswap_v3_position_price(inquirer=Inquirer(), token=token)
    elif token.protocol == CPT_QUICKSWAP_V4 and token.chain_id == ChainID.BASE:  # V4 is only in base  # noqa: E501
        price = get_quickswap_v4_position_price(inquirer=Inquirer(), token=token)
    elif token.protocol == CPT_PENDLE:
        price = query_pendle_price(token)
    elif token.protocol == CPT_BEEFY_FINANCE:
        price = query_beefy_vault_price(
            vault_token=token,
            inquirer=Inquirer(),
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
        )
    elif token.protocol == CPT_KILN:
        if len(token.underlying_tokens) != 0:  # DeFi vault share
            price = get_kiln_vault_token_price(
                inquirer=Inquirer(),  # Initialize here to avoid a circular import
                vault_token=token,
                evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
            )
        else:  # pooled staking receipt token
            price = get_kiln_receipt_token_price(
                token=token,
                evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
                price_func=Inquirer.find_usd_price,
            )
    elif token.protocol == CPT_WOO_FI:
        price = query_woo_fi_token_price(
            token=token,
            inquirer=Inquirer(),
            evm_inquirer=Inquirer.get_evm_manager(chain_id=token.chain_id).node_inquirer,
        )

    if token == A_FARM_DAI:
        price, oracle = Inquirer.find_usd_price_and_oracle(A_DAI)
    elif token == A_FARM_WETH:
        price, oracle = Inquirer.find_usd_price_and_oracle(A_ETH)
    elif token == A_FARM_USDT:
        price, oracle = Inquirer.find_usd_price_and_oracle(A_USDT)
    elif token == A_FARM_USDC:
        price, oracle = Inquirer.find_usd_price_and_oracle(A_USDC)
    elif token == A_FARM_TUSD:
        price, oracle = Inquirer.find_usd_price_and_oracle(A_TUSD)
    elif token in ASSETS_UNDERLYING_BTC:
        price, oracle = Inquirer.find_usd_price_and_oracle(A_BTC)
    elif token == 'eip155:1/erc20:0x815C23eCA83261b6Ec689b60Cc4a58b54BC24D8D':  # vTHOR
        price, oracle = Inquirer.find_usd_price_and_oracle(Asset('eip155:1/erc20:0xa5f2211B9b8170F694421f2046281775E8468044'))  # THOR token  # noqa: E501

    # At this point we have to return the price if it's not None. If we don't do this and got
    # a price for a token that has underlying assets, the code will enter the if statement after
    # this block and the value for price will change becoming incorrect.
    if price is not None:
        return price, oracle

    # A cToken's weight identifies its underlying, not the exchange rate. The
    # latest-price endpoint also saves this result in the historical cache.
    if len(token.underlying_tokens) != 0 and not is_compound_v2_share(token):
        usd_price = ZERO
        for underlying_token in token.underlying_tokens:
            underlying_asset = EvmToken(underlying_token.get_identifier(parent_chain=token.chain_id))  # noqa: E501
            underlying_asset_price, oracle = Inquirer.find_usd_price_and_oracle(underlying_asset)
            if underlying_asset_price == ZERO_PRICE:
                # if any underlying token can't be priced the aggregated price would be
                # incomplete (too low), so treat the whole token as unpriced instead of
                # returning a partial value the user would mistake for the real one.
                return None, oracle

            usd_price += underlying_asset_price * underlying_token.weight

        if usd_price != ZERO_PRICE:
            price = Price(usd_price)

    return price, oracle


T = TypeVar('T', bound=Callable[..., Any])


class InflightPrice:
    """A price query being run by one call that other calls can wait for until `deadline`
    (a monotonic time). After the deadline the next call to claim the price takes it over.
    `result` is set by the owner before `event` is, and stays None if the query failed."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.event = Event()
        self.result: tuple[Price, CurrentPriceOracle] | None = None


# `count` is the number of coalesced price queries the current thread is running. Nonzero means
# that a price handler is pricing a component asset, and such a nested call must never wait on
# another call. `generation` is the Inquirer._inflight_generation the outermost query started at.
_inflight_queries = local()


class CachedPriceEntry(NamedTuple):
    price: Price
    time: Timestamp
    oracle: CurrentPriceOracle
    db_state: GlobalDBState | None = None


class CurrentOracleState(NamedTuple):
    """The oracle order and the matching oracle instances.

    Kept as a single immutable unit swapped with one attribute assignment so that
    concurrent price queries can never observe a new oracle list paired with the
    old instances (or vice versa) while set_oracles_order runs on another thread.
    """
    oracles: list[CurrentPriceOracle]
    instances: list[CurrentPriceOracleInstance]
    oracles_not_onchain: list[CurrentPriceOracle]
    instances_not_onchain: list[CurrentPriceOracleInstance]


class Inquirer:
    __instance: Inquirer | None = None
    _ecb: ECBRates
    _cached_current_price: LRUCacheWithRemove[tuple[Asset, Asset], CachedPriceEntry]
    _inflight_prices: dict[tuple[Asset, Asset, bool], InflightPrice]
    _inflight_prices_lock: Lock
    _inflight_generation: int
    _data_directory: Path
    _cryptocompare: Cryptocompare
    _coingecko: Coingecko
    _alchemy: Alchemy
    _moralis: Moralis
    _birdeye: Birdeye
    _defillama: Defillama
    _kraken: Kraken
    _manualcurrent: ManualCurrentOracle
    _onchain: OnchainPriceOracle | None = None
    _evm_managers: dict[ChainID, EvmManager]
    _oracle_state: CurrentOracleState | None = None
    _msg_aggregator: MessagesAggregator
    # save only the identifier of the special tokens since we only check if assets are in this set
    special_tokens: set[str]
    # asset identifiers in the EURe collection (collection_id=240), pegged to EUR
    eur_pegged_assets: set[str]
    # identifiers of the assets the logged-in user excluded from current valuation, which
    # find_holding_prices does not price. Every other lookup prices them as usual.
    valuation_excluded_ids: frozenset[str] = frozenset()
    weth: EvmToken
    usd: FiatAsset

    def __new__(     # noqa: PYI034  # singleton is an exception
            cls,
            data_dir: Path | None = None,
            cryptocompare: Cryptocompare | None = None,
            coingecko: Coingecko | None = None,
            defillama: Defillama | None = None,
            kraken: Kraken | None = None,
            alchemy: Alchemy | None = None,
            moralis: Moralis | None = None,
            birdeye: Birdeye | None = None,
            manualcurrent: ManualCurrentOracle | None = None,
            msg_aggregator: MessagesAggregator | None = None,
    ) -> Inquirer:
        if Inquirer.__instance is not None:
            return Inquirer.__instance

        error_msg = 'arguments should be given at the first instantiation'
        assert data_dir, error_msg
        assert cryptocompare, error_msg
        assert coingecko, error_msg
        assert defillama, error_msg
        assert kraken, error_msg
        assert alchemy, error_msg
        assert moralis, error_msg
        assert birdeye, error_msg
        assert manualcurrent, error_msg
        assert msg_aggregator, error_msg

        Inquirer.__instance = object.__new__(cls)

        Inquirer.__instance._data_directory = data_dir
        Inquirer.__instance._ecb = ECBRates(data_dir, persist=True)
        Inquirer._cryptocompare = cryptocompare
        Inquirer._coingecko = coingecko
        Inquirer._defillama = defillama
        Inquirer._kraken = kraken
        Inquirer._alchemy = alchemy
        Inquirer._moralis = moralis
        Inquirer._birdeye = birdeye
        Inquirer._manualcurrent = manualcurrent
        Inquirer._cached_current_price = LRUCacheWithRemove(maxsize=1024)
        Inquirer._inflight_prices = {}
        Inquirer._inflight_prices_lock = Lock()
        Inquirer._inflight_generation = 0
        Inquirer._evm_managers = {}
        Inquirer._msg_aggregator = msg_aggregator
        Inquirer.special_tokens = {
            A_YV1_DAIUSDCTBUSD.identifier,
            A_CRVP_DAIUSDCTBUSD.identifier,
            A_CRVP_DAIUSDCTTUSD.identifier,
            A_YV1_DAIUSDCTTUSD.identifier,
            A_YV1_DAIUSDCTTUSD.identifier,
            A_CRVP_RENWSBTC.identifier,
            A_YV1_RENWSBTC.identifier,
            A_CRV_RENWBTC.identifier,
            A_CRV_YPAX.identifier,
            A_CRV_GUSD.identifier,
            A_CRV_3CRV.identifier,
            A_YV1_3CRV.identifier,
            A_CRV_3CRVSUSD.identifier,
            A_YV1_ALINK.identifier,
            A_YV1_DAI.identifier,
            A_YV1_WETH.identifier,
            A_YV1_YFI.identifier,
            A_YV1_USDT.identifier,
            A_YV1_USDC.identifier,
            A_YV1_TUSD.identifier,
            A_YV1_GUSD.identifier,
            A_FARM_USDC.identifier,
            A_FARM_USDT.identifier,
            A_FARM_DAI.identifier,
            A_FARM_TUSD.identifier,
            A_FARM_WETH.identifier,
            A_FARM_WBTC.identifier,
            A_FARM_RENBTC.identifier,
            A_FARM_CRVRENWBTC.identifier,
            A_3CRV.identifier,
            'eip155:1/erc20:0x815C23eCA83261b6Ec689b60Cc4a58b54BC24D8D',  # vTHOR
        }
        with GlobalDBHandler().conn.read_ctx() as cursor:
            cursor.execute('SELECT asset FROM multiasset_mappings WHERE collection_id=240')
            Inquirer.eur_pegged_assets = {row[0] for row in cursor}
        try:
            Inquirer.usd = A_USD.resolve_to_fiat_asset()
            Inquirer.weth = A_WETH.resolve_to_evm_token()
        except (UnknownAsset, WrongAssetType) as e:
            message = f'One of the base assets was deleted/modified from the DB: {e!s}'
            log.critical(message)
            raise RuntimeError(message + '. Add it back manually or contact support') from e

        return Inquirer.__instance

    @property
    def _oracles(self) -> list[CurrentPriceOracle] | None:
        """Convenience view into _oracle_state. Code needing the oracle/instance
        pairing must read _oracle_state once instead of combining these properties."""
        return state.oracles if (state := self._oracle_state) is not None else None

    @property
    def _oracle_instances(self) -> list[CurrentPriceOracleInstance] | None:
        return state.instances if (state := self._oracle_state) is not None else None

    @_oracle_instances.setter
    def _oracle_instances(self, instances: list[CurrentPriceOracleInstance]) -> None:
        state = self._oracle_state
        assert state is not None, 'set_oracles_order has not been called'
        self._oracle_state = state._replace(instances=instances)

    @staticmethod
    def inject_evm_managers(evm_managers: Sequence[tuple[ChainID, EvmManager]]) -> None:
        instance = Inquirer()
        for chain_id, evm_manager in evm_managers:
            instance._evm_managers[chain_id] = evm_manager

    @overload
    @staticmethod
    def get_evm_manager(chain_id: CURVE_CHAIN_ID_TYPE) -> ArbitrumOneManager | BaseManager | EthereumManager | GnosisManager | OptimismManager | PolygonPOSManager:  # noqa: E501
        ...

    @overload
    @staticmethod
    def get_evm_manager(chain_id: ChainID) -> EvmManager:
        ...

    @staticmethod
    def get_evm_manager(chain_id: ChainID | CURVE_CHAIN_ID_TYPE) -> EvmManager:
        evm_manager = Inquirer._evm_managers.get(chain_id)
        assert evm_manager is not None, f'evm manager for chain id {chain_id} should have been injected'  # noqa: E501
        return evm_manager

    @staticmethod
    def add_defi_oracles(
            onchain: OnchainPriceOracle | None,
    ) -> None:
        Inquirer()._onchain = onchain

    @staticmethod
    def get_cached_current_price_entry(
            cache_key: tuple[Asset, Asset],
    ) -> CachedPriceEntry | None:
        cache = Inquirer._cached_current_price.get(cache_key)
        if cache is None or ts_now() - cache.time > CURRENT_PRICE_CACHE_SECS:
            return None
        if cache.db_state is not None and cache.db_state != GlobalDBHandler().get_change_state():
            return None

        return cache

    @staticmethod
    def remove_cache_prices_for_asset(
            assets_to_invalidate: set[Asset],
            invalidate_inflight: bool = False,
    ) -> None:
        """Drop cached pairs and optionally retire pending reads of an older snapshot."""
        with Inquirer._inflight_prices_lock:
            if invalidate_inflight:
                for key in list(Inquirer._inflight_prices):
                    if key[0] in assets_to_invalidate or key[1] in assets_to_invalidate:
                        Inquirer._inflight_prices.pop(key).event.set()
            elif (claimed := getattr(_inflight_queries, 'claimed', None)) is not None:
                # A late zero quote must not clear a newer price.
                assets_to_invalidate = {
                    asset for asset in assets_to_invalidate
                    if asset not in claimed or not claimed[asset].event.is_set()
                }

            for asset_pair in Inquirer._cached_current_price.snapshot_keys():
                if asset_pair[0] in assets_to_invalidate or asset_pair[1] in assets_to_invalidate:
                    Inquirer._cached_current_price.remove(asset_pair)

    @staticmethod
    def set_oracles_order(oracles: Sequence[CurrentPriceOracle]) -> None:
        assert len(oracles) != 0 and len(oracles) == len(set(oracles)), (
            "Oracles can't be empty or have repeated items"
        )
        instance = Inquirer()
        # Build the new lists locally and publish them with a single _oracle_state
        # assignment at the end: concurrent price queries read the state once, so they
        # can never observe a half-built list or a mismatched oracle/instance pairing
        new_oracles, new_oracle_instances = [], []
        for oracle in oracles:
            if oracle == CurrentPriceOracle.CRYPTOCOMPARE and instance._cryptocompare.has_api_key() is False:  # noqa: E501
                continue
            if (oracle_instance := getattr(instance, f'_{oracle!s}')) is None:
                continue

            new_oracles.append(oracle)
            new_oracle_instances.append(oracle_instance)

        new_oracles_not_onchain: list[CurrentPriceOracle] = []
        new_oracle_instances_not_onchain = []
        for oracle, oracle_instance in zip(new_oracles, new_oracle_instances, strict=True):
            if oracle != CurrentPriceOracle.ONCHAIN:
                new_oracles_not_onchain.append(oracle)
                new_oracle_instances_not_onchain.append(oracle_instance)

        instance._oracle_state = CurrentOracleState(
            oracles=new_oracles,
            instances=new_oracle_instances,
            oracles_not_onchain=new_oracles_not_onchain,
            instances_not_onchain=new_oracle_instances_not_onchain,
        )

    @staticmethod
    def set_cached_price(cache_key: tuple[Asset, Asset], cached_price: CachedPriceEntry) -> None:
        """Save cached price for the key provided.

        The price hot path (_preprocess_assets_to_query) always normalizes a collection member
        to its collection main asset via _maybe_replace_asset before reading the cache, and every
        set_cached_price call site is downstream of that normalization, so cache_key[0] is already
        the collection main asset. Storing extra entries for the other collection members would
        therefore never be read and only evict useful entries from the LRU.
        """
        # A wallet refresh may have retired this query while it priced the underlying
        # assets. Check and publish under the same lock as invalidation.
        if (
            (claimed := getattr(_inflight_queries, 'claimed', None)) is not None and
            (entry := claimed.get(cache_key[0])) is not None
        ):
            with Inquirer._inflight_prices_lock:
                if not entry.event.is_set():
                    Inquirer._cached_current_price.add(cache_key, cached_price)
        else:
            Inquirer._cached_current_price.add(cache_key, cached_price)

    @staticmethod
    def _try_oracle_price_query(
            oracle: CurrentPriceOracle,
            oracle_instance: CurrentPriceOracleInstance,
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
            ignore_cache: bool = False,
    ) -> tuple[dict[AssetWithOracles, Price], list[AssetWithOracles]]:
        """Tries to query the current prices of the from_assets
        in to_asset valuation, using the provided oracle instance.
        Returns a tuple containing a dict mapping assets to prices
        and a list of assets for which no price was found.
        """
        try:
            query_method = (
                oracle_instance.query_multiple_current_prices_uncached
                if ignore_cache
                else oracle_instance.query_multiple_current_prices
            )
            prices = query_method(
                from_assets=from_assets,
                to_asset=to_asset,
            )
        except (DefiPoolError, PriceQueryUnsupportedAsset, RemoteError) as e:
            log.warning(
                f'Current price oracle {oracle_instance} failed to request {to_asset!s} '
                f'price for {from_assets!s} due to: {e!s}.',
            )
            return {}, from_assets

        failed_assets, now = [], ts_now()
        for from_asset in from_assets:
            if (price := prices.get(from_asset, ZERO_PRICE)) != ZERO_PRICE:
                Inquirer.set_cached_price(
                    cache_key=(from_asset, to_asset),
                    cached_price=CachedPriceEntry(
                        price=price,
                        time=now,
                        oracle=oracle,
                    ),
                )
            else:  # Either from_asset was recorded with ZERO_PRICE or it is not present in prices
                prices.pop(from_asset, None)
                failed_assets.append(from_asset)

        return prices, failed_assets

    @staticmethod
    def _query_oracle_instances(
            from_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool = False,
            ignore_cache: bool = False,
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        """Query oracle instances.
        Returns a dict mapping assets to a tuple of the price found and the oracle used.
        If no oracles are able to find an asset's price it will be set to ZERO_PRICE.
        """
        instance = Inquirer()
        # Read the state once: a concurrent set_oracles_order swaps it atomically, while
        # two separate attribute loads could pair oracles with mismatched instances
        state = instance._oracle_state
        assert state is not None, 'Inquirer should never be called before setting the oracles'

        # Resolve assets to AssetWithOracles and set
        # the price of any assets without oracles to ZERO_PRICE
        found_prices, unpriced_assets = {}, []
        try:
            to_asset = to_asset.resolve_to_asset_with_oracles()
        except WrongAssetType:
            # The target currency has no oracles (e.g. a custom asset). Any from_asset that
            # could be priced against it via a manual price was already handled earlier in
            # _find_prices, so the remaining ones are unpriceable by the oracles here.
            return dict.fromkeys(from_assets, (ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN))

        for from_asset in from_assets:
            if from_asset.is_asset_with_oracles():
                unpriced_assets.append(from_asset.resolve_to_asset_with_oracles())
            else:
                found_prices[from_asset] = ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN

        if len(unpriced_assets) == 0:
            return found_prices  # no assets with oracles found. Skip querying oracles.

        if skip_onchain:
            oracles = state.oracles_not_onchain
            oracle_instances = state.instances_not_onchain
        else:
            oracles = state.oracles
            oracle_instances = state.instances

        for oracle, oracle_instance in zip(oracles, oracle_instances, strict=True):
            if (
                isinstance(oracle_instance, CurrentPriceOracleInterface) and
                (
                    oracle_instance.rate_limited_in_last(DEFAULT_RATE_LIMIT_WAITING_TIME) is True or  # noqa: E501
                    (isinstance(oracle_instance, PenalizablePriceOracleMixin) and oracle_instance.is_penalized() is True)  # noqa: E501
                )
            ):
                continue

            prices, unpriced_assets = Inquirer._try_oracle_price_query(
                oracle=oracle,
                oracle_instance=oracle_instance,
                from_assets=unpriced_assets,
                to_asset=to_asset,
                ignore_cache=ignore_cache,
            )
            for from_asset, price in prices.items():
                log.debug(
                    f'Current price oracle {oracle} got price',
                    from_asset=from_asset,
                    to_asset=to_asset,
                    price=price,
                )
                found_prices[from_asset] = price, oracle

            if len(unpriced_assets) == 0:
                break

        # Set any assets that are still unknown to zero price
        found_prices.update(dict.fromkeys(unpriced_assets, (ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN)))  # noqa: E501
        return found_prices

    @staticmethod
    def _get_manual_prices(
            from_assets: list[Asset],
            to_asset: Asset,
    ) -> tuple[list[Asset], dict[Asset, tuple[Price, CurrentPriceOracle]]]:
        """Get manual prices. The type ignores are due to _try_oracle_price_query expecting
        AssetWithOracles, but we only use Asset here since the manual oracle can handle that.
        """
        found_prices = {}
        prices: dict[Asset, Price]
        unpriced_assets: list[Asset]
        prices, unpriced_assets = Inquirer._try_oracle_price_query(  # type: ignore[assignment]
            oracle=CurrentPriceOracle.MANUALCURRENT,
            oracle_instance=Inquirer._manualcurrent,
            from_assets=from_assets,  # type: ignore[arg-type]
            to_asset=to_asset,  # type: ignore[arg-type]
        )
        for from_asset, price in prices.items():
            found_prices[from_asset] = price, CurrentPriceOracle.MANUALCURRENT

        remaining = []
        for asset in unpriced_assets:
            if is_manual_price_nft(asset.identifier):
                found_prices[asset] = ZERO_PRICE, CurrentPriceOracle.DEFAULT
            else:
                remaining.append(asset)

        return remaining, found_prices

    @staticmethod
    def _get_special_prices(
            from_assets: list[Asset],
            to_asset: Asset,
    ) -> tuple[list[Asset], dict[Asset, tuple[Price, CurrentPriceOracle]]]:
        """Handle some special cases when finding prices.
        Returns a tuple containing a list of assets without prices and a dict of found prices.
        For non-USD target currencies, converts the USD prices to the target currency.
        """
        usd_found_prices, found_prices, assets_without_special_price, eur_collection_assets = {}, {}, [], []  # noqa: E501
        positions: dict[ChainID, list[EvmToken]] = {}
        for from_asset in from_assets:
            if isinstance(from_asset, EvmToken) and from_asset.protocol == CPT_UNISWAP_V3:
                positions.setdefault(from_asset.chain_id, []).append(from_asset)
            elif from_asset == A_BSQ:
                # BSQ is defined as 100 satohis but can be traded. Before we were using an api
                # to query the BSQ market but it isn't available anymore so we assume BTC_PER_BSQ
                # to obtain a price based on BTC price.
                btc_price = Inquirer.find_usd_price(A_BTC)
                usd_found_prices[from_asset] = Price(BTC_PER_BSQ * btc_price), CurrentPriceOracle.BLOCKCHAIN  # noqa: E501
            elif from_asset == A_KFEE:  # KFEE is a kraken special asset where 1000 KFEE = 10 USD
                usd_found_prices[from_asset] = Price(FVal(0.01)), CurrentPriceOracle.FIAT
            elif from_asset.identifier in Inquirer.eur_pegged_assets:
                eur_collection_assets.append(from_asset)
            elif (price_and_oracle := Inquirer._maybe_get_evm_token_usd_price(asset=from_asset)) is not None:  # noqa: E501
                usd_found_prices[from_asset] = price_and_oracle
            else:
                assets_without_special_price.append(from_asset)

        for chain_id, tokens in positions.items():
            if len(tokens) == 1:
                if (quote := Inquirer._maybe_get_evm_token_usd_price(tokens[0])) is not None:
                    usd_found_prices[tokens[0]] = quote
                else:
                    assets_without_special_price.append(tokens[0])
                continue

            prices = get_uniswap_v3_position_prices(
                evm_inquirer=Inquirer.get_evm_manager(chain_id=chain_id).node_inquirer,
                tokens=tokens,
                price_func=Inquirer.find_usd_price,
            )

            missing: set[Asset] = set()
            for token in tokens:
                if (price := prices.get(token, ZERO_PRICE)) == ZERO_PRICE:
                    assets_without_special_price.append(token)
                    missing.add(token)
                else:
                    usd_found_prices[token] = price, CurrentPriceOracle.BLOCKCHAIN

            if len(missing) != 0:
                Inquirer.remove_cache_prices_for_asset(missing)

        if to_asset == A_USD:
            found_prices = usd_found_prices
        elif (
                len(usd_found_prices) > 0 and
                (rate_price := Inquirer.find_price(from_asset=A_USD, to_asset=to_asset)) != ZERO_PRICE  # noqa: E501
        ):  # convert the USD prices to the target currency
            found_prices = {
                asset: (Price(price * rate_price), oracle)
                for asset, (price, oracle) in usd_found_prices.items()
            }
        else:
            # We found USD-denominated special prices but could not obtain the USD->target
            # rate (e.g. a transient fiat-rate failure). Returning the USD values labeled as
            # `to_asset` would corrupt the valuation, so report these assets as unpriced.
            assets_without_special_price.extend(usd_found_prices)

        if len(eur_collection_assets) > 0:
            # EURe collection assets are pegged to EUR (1:1 by definition).
            # Avoid running the full oracle pipeline for the EUR→target conversion.
            if to_asset == A_EUR:
                for from_asset in eur_collection_assets:
                    found_prices[from_asset] = Price(ONE), CurrentPriceOracle.FIAT
            else:
                try:  # For fiat targets, use cached fiat pair (DB + xratescom, no oracles)
                    eur_to_target_result = Inquirer._query_fiat_pair(
                        base=A_EUR.resolve_to_fiat_asset(),
                        quote=to_asset.resolve_to_fiat_asset(),
                    )
                    eur_to_target = eur_to_target_result[0] if eur_to_target_result is not None else ZERO_PRICE  # noqa: E501
                except (UnknownAsset, WrongAssetType):
                    # to_asset is not fiat — fall back to full pipeline (rare case)
                    eur_to_target = Inquirer.find_price(from_asset=A_EUR, to_asset=to_asset)

                if eur_to_target != ZERO_PRICE:
                    for from_asset in eur_collection_assets:
                        found_prices[from_asset] = eur_to_target, CurrentPriceOracle.FIAT
                else:
                    assets_without_special_price.extend(eur_collection_assets)

        # Cache the resolved prices under the actual target currency so a subsequent query
        # short-circuits in _preprocess_assets_to_query. Otherwise non-USD targets always miss
        # the cache (only the USD price is cached in _maybe_get_evm_token_usd_price) and re-run
        # the underlying onchain price query (e.g. the curve/yearn multicall) on every refresh.
        now = ts_now()
        for from_asset, (price, oracle) in found_prices.items():
            if price != ZERO_PRICE:
                Inquirer.set_cached_price(
                    cache_key=(from_asset, to_asset),
                    cached_price=CachedPriceEntry(price=price, time=now, oracle=oracle),
                )

        return assets_without_special_price, found_prices

    @staticmethod
    def _maybe_get_evm_token_usd_price(asset: Asset) -> tuple[Price, CurrentPriceOracle] | None:
        """Maybe get an evm token's usd price via its underlying tokens or protocol logic.
        Returns a tuple containing the usd price and the oracle used or None if the specified
        asset is not an evm token, if it has itself as an underlying token or if no price is found.
        """
        try:
            asset = asset.resolve_to_evm_token()
        except (UnknownAsset, WrongAssetType):
            return None

        if (
            (asset.protocol not in BALANCER_CACHE_TYPE_MAPPING or not asset.underlying_tokens) and
            (version := balancer_snapshot_addresses(asset.chain_id).get(asset.evm_address)) is not None and  # noqa: E501
            import_balancer_snapshot_for_activity(
                Inquirer.get_evm_manager(chain_id=asset.chain_id).node_inquirer,
                version,
            )
        ):
            asset = asset.resolve_to_evm_token()

        if (  # Prevent recursion if this asset has itself as an underlying token
            asset.evm_address in (x.address for x in asset.underlying_tokens)
        ):
            Inquirer._msg_aggregator.add_error(
                f'Token {asset} has itself as underlying token. Please edit the '
                'asset to fix it. Price queries will not work until this is done.',
                classification=LocalDbProblem(entry=UserMessageEntry.ASSET),
            )
            return None

        price_result, oracle = None, CurrentPriceOracle.BLOCKCHAIN
        if asset.identifier in Inquirer.special_tokens:
            ethereum = Inquirer.get_evm_manager(chain_id=ChainID.ETHEREUM)
            underlying_asset_price, oracle = get_underlying_asset_price(asset)
            price_result = handle_defi_price_query(
                ethereum=ethereum.node_inquirer,  # type:ignore  # ethereum is an EthereumManager so the inquirer is of the expected type
                token=asset,
                underlying_asset_price=underlying_asset_price,
            )
        elif (
            asset.protocol in EVM_PROTOCOLS_WITH_PRICE_LOGIC or
            len(asset.underlying_tokens) != 0
        ):
            price_result, oracle = get_underlying_asset_price(asset)

        if price_result is None or price_result == ZERO_PRICE:
            if asset.protocol == CPT_UNISWAP_V3:  # zero after collection won't overwrite the cache
                Inquirer.remove_cache_prices_for_asset({asset})
            return None

        Inquirer.set_cached_price(
            cache_key=(asset, A_USD),
            cached_price=CachedPriceEntry(
                price=(price := Price(price_result)),
                time=ts_now(),
                oracle=oracle,
            ),
        )
        return price, oracle

    @staticmethod
    def _maybe_replace_asset(asset: Asset) -> Asset:
        """Get the asset to actually use when finding the price of the specified asset.
        Uses the main asset for collection assets and also handles the ETH2 special case.
        Returns either a replacement asset, or the original asset.
        """
        if asset == A_ETH2:
            return A_ETH
        elif (main_asset_id := AssetResolver.get_collection_main_asset(asset.identifier)) is not None:  # noqa: E501
            return Asset(main_asset_id)

        return asset

    @staticmethod
    def _preprocess_assets_to_query(
            from_assets: Sequence[Asset],
            to_asset: Asset,
            ignore_cache: bool = False,
    ) -> tuple[dict[Asset, tuple[Price, CurrentPriceOracle]], dict[Asset, Asset], list[Asset]]:
        """Preprocess assets before querying prices, handling replacements, cached prices, etc.
        Returns a tuple containing a dict of found asset prices, a dict of replaced assets,
        and a list of assets that still need their prices queried.
        """
        found_prices, replaced_assets, assets_to_check = {}, {}, []
        seen_to_check: set[Asset] = set()
        collection_main_assets = AssetResolver.get_collection_main_assets({
            asset.identifier for asset in from_assets
            if asset not in (A_ETH2, to_asset) and not is_manual_price_nft(asset.identifier)
        })
        for from_asset in from_assets:
            if from_asset == to_asset:
                found_prices[from_asset] = Price(ONE), CurrentPriceOracle.MANUALCURRENT
                continue

            if from_asset == A_ETH2:
                asset_to_price = A_ETH
            elif (main_asset_id := collection_main_assets.get(from_asset.identifier)) is not None:
                asset_to_price = Asset(main_asset_id)
            else:
                asset_to_price = from_asset

            if asset_to_price != from_asset:
                replaced_assets[from_asset] = asset_to_price
                if asset_to_price in found_prices or asset_to_price in seen_to_check:
                    continue

            if (
                ignore_cache is False and
                (cache := Inquirer.get_cached_current_price_entry(cache_key=(asset_to_price, to_asset))) is not None  # noqa: E501
            ):
                found_prices[asset_to_price] = cache.price, cache.oracle
                continue

            if asset_to_price not in seen_to_check:
                seen_to_check.add(asset_to_price)
                assets_to_check.append(asset_to_price)

        normalized_ids, unknown_ids = AssetResolver.bulk_check_existence({
            asset.identifier for asset in assets_to_check
        })
        unpriced_assets = []
        for asset_to_price in assets_to_check:
            if asset_to_price.identifier in unknown_ids:
                log.error(f'Tried to ask for {asset_to_price.identifier} price but asset is missing from the DB')  # noqa: E501
                found_prices[asset_to_price] = ZERO_PRICE, CurrentPriceOracle.MANUALCURRENT
            elif (normalized_id := normalized_ids.get(asset_to_price.identifier)) is not None:
                if normalized_id != asset_to_price.identifier:
                    # Match Asset.check_existence() so the caller keeps the normalized result key.
                    object.__setattr__(asset_to_price, 'identifier', normalized_id)
                unpriced_assets.append(asset_to_price)

        return found_prices, replaced_assets, unpriced_assets

    @staticmethod
    def _query_unpriced_assets(
            unpriced_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool,
            ignore_cache: bool = False,
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        """Find prices for already normalized assets that are not in the cache, going through
        the manual, fiat and special sources first and then the oracles."""
        found_prices: dict[Asset, tuple[Price, CurrentPriceOracle]] = {}
        for func in (
            Inquirer._get_manual_prices,
            Inquirer._query_fiat_pairs,
            Inquirer._get_special_prices,
        ):
            unpriced_assets, new_found_prices = func(
                from_assets=unpriced_assets,
                to_asset=to_asset,
            )
            found_prices.update(new_found_prices)
            if len(unpriced_assets) == 0:
                break
        else:
            if ignore_cache:
                found_prices.update(Inquirer._query_oracle_instances(
                    from_assets=unpriced_assets,
                    to_asset=to_asset,
                    skip_onchain=skip_onchain,
                    ignore_cache=True,
                ))
            else:
                found_prices.update(Inquirer._query_oracle_instances(
                    from_assets=unpriced_assets,
                    to_asset=to_asset,
                    skip_onchain=skip_onchain,
                ))

        return found_prices

    @staticmethod
    def _claim_inflight_prices(
            unpriced_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool,
            ignore_cache: bool,
            generation: int,
    ) -> tuple[
        dict[Asset, tuple[Price, CurrentPriceOracle]],
        list[Asset],
        dict[Asset, InflightPrice],
        dict[Asset, InflightPrice],
    ]:
        """Split unpriced_assets into the ones cached since the caller checked the cache, the
        ones this call should query and the ones another call is already querying. Returns the
        cached prices, the assets to query, the entries this call registered for a subset of them
        (and so must release) and the entries to wait on.

        The cache is rechecked under the lock because an owner fills it before releasing its
        entry. Otherwise a call that missed the cache just before another call released could
        query the same price again.

        Claiming happens after normalization so that collection members share a key, as they
        share a cache entry. The lock is held only to claim, never across a query. An entry past
        its deadline is taken over by the first call to claim it, so only one waiter re-queries.

        A forced query skips both the cache and the wait, superseding any earlier claim.
        It still registers its own claim so a wallet refresh can retire its cache writes.

        A nested call (a price handler pricing a component asset while its outer call is still
        running) never waits and queries everything directly. Waiting could block on a result
        only the blocked thread itself can produce, or form a cycle with another thread that
        holds claims and waits on this one. So a thread only waits while it runs no query,
        which rules out cycles.

        If the user logged out since the call started (generation changed) nothing is claimed
        or waited on, so a call started before a logout never shares results with the next
        session. Nested calls inherit the generation of their outermost call.
        """
        cached: dict[Asset, tuple[Price, CurrentPriceOracle]] = {}
        claimed: dict[Asset, InflightPrice] = {}
        waiting: dict[Asset, InflightPrice] = {}
        to_query: list[Asset] = []
        nested, now = getattr(_inflight_queries, 'count', 0) != 0, monotonic()
        with Inquirer._inflight_prices_lock:
            if generation != Inquirer._inflight_generation:
                return cached, list(unpriced_assets), claimed, waiting

            for asset in unpriced_assets:
                if (
                    not ignore_cache and
                    (cache := Inquirer.get_cached_current_price_entry(cache_key=(asset, to_asset))) is not None  # noqa: E501
                ):
                    cached[asset] = cache.price, cache.oracle
                    continue

                key = (asset, to_asset, skip_onchain)
                if (entry := Inquirer._inflight_prices.get(key)) is not None:
                    if not ignore_cache and entry.deadline > now:
                        if nested:
                            to_query.append(asset)  # query directly without owning it
                        else:
                            waiting[asset] = entry
                        continue

                    entry.event.set()  # retire the previous owner before taking over

                to_query.append(asset)
                Inquirer._inflight_prices[key] = claimed[asset] = InflightPrice(
                    deadline=now + INFLIGHT_PRICE_WAIT_SECS,
                )

        return cached, to_query, claimed, waiting

    @staticmethod
    def _release_inflight_prices(
            claimed: dict[Asset, InflightPrice],
            to_asset: Asset,
            skip_onchain: bool,
            found_prices: dict[Asset, tuple[Price, CurrentPriceOracle]],
    ) -> None:
        """Publish the found prices to the waiters of the claimed entries and wake them.
        An asset without a price (e.g. the query raised) leaves its result None so the
        waiters claim it again. An entry is only removed from the registry if it is still
        there, since after its deadline it may have been taken over or cleared at logout."""
        with Inquirer._inflight_prices_lock:
            for asset, entry in claimed.items():
                if Inquirer._inflight_prices.get(key := (asset, to_asset, skip_onchain)) is entry:
                    del Inquirer._inflight_prices[key]
                    entry.result = found_prices.get(asset)
                entry.event.set()

    @staticmethod
    def _wait_inflight_price(entry: InflightPrice) -> None:
        """Wait until the owner of the entry publishes its result or the entry's deadline
        passes. Checks for cancellation every INFLIGHT_PRICE_CANCEL_CHECK_SECS so that a
        cancelled task stops promptly. Also checks before returning, so that a cancelled
        task never takes the published result.

        May raise:
        - TaskCancelledError if the current task got cancelled while waiting
        """
        while (remaining := entry.deadline - monotonic()) > 0:
            if entry.event.wait(timeout=min(remaining, INFLIGHT_PRICE_CANCEL_CHECK_SECS)):
                break
            checkpoint()
        checkpoint()

    @staticmethod
    def _query_coalesced_prices(
            unpriced_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool,
            ignore_cache: bool,
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        """Query the prices of unpriced_assets, sharing one query per price with any other
        call pricing the same asset at the same time. The first call queries and the others
        wait for its result. If the owner fails or misses its deadline the waiters claim the
        price again, so that only one of them re-queries it and the rest keep waiting.

        May raise:
        - TaskCancelledError if the current task got cancelled
        """
        found_prices: dict[Asset, tuple[Price, CurrentPriceOracle]] = {}
        if (depth := getattr(_inflight_queries, 'count', 0)) == 0:
            generation = Inquirer._inflight_generation
        else:  # nested in a query of this thread, which may have started before a logout
            generation = _inflight_queries.generation
        while len(unpriced_assets) != 0:
            checkpoint()  # a task abandoned at logout must not claim prices of the next session
            cached, to_query, claimed, waiting = Inquirer._claim_inflight_prices(
                unpriced_assets=unpriced_assets,
                to_asset=to_asset,
                skip_onchain=skip_onchain,
                ignore_cache=ignore_cache,
                generation=generation,
            )
            found_prices.update(cached)
            queried_prices: dict[Asset, tuple[Price, CurrentPriceOracle]] = {}
            previous_claims = getattr(_inflight_queries, 'claimed', None)
            _inflight_queries.claimed = claimed
            _inflight_queries.count, _inflight_queries.generation = depth + 1, generation
            try:
                if len(to_query) != 0:
                    queried_prices = Inquirer._query_unpriced_assets(
                        unpriced_assets=to_query,
                        to_asset=to_asset,
                        skip_onchain=skip_onchain,
                        ignore_cache=ignore_cache,
                    )
            finally:
                _inflight_queries.claimed = previous_claims
                _inflight_queries.count = depth
                Inquirer._release_inflight_prices(
                    claimed=claimed,
                    to_asset=to_asset,
                    skip_onchain=skip_onchain,
                    found_prices=queried_prices,
                )
            found_prices.update(queried_prices)

            unpriced_assets = []
            for asset, entry in waiting.items():
                Inquirer._wait_inflight_price(entry)
                if (result := entry.result) is not None:
                    found_prices[asset] = result
                else:  # the owner failed or missed its deadline. Claim it again
                    unpriced_assets.append(asset)

        return found_prices

    @staticmethod
    def _find_prices(
            from_assets: Sequence[Asset],
            to_asset: Asset,
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        """Returns a dict mapping from_assets to tuples containing the current price of the
        from_asset in to_asset valuation and the oracle that was used to get that price.

        Note: For special assets, only USD prices are supported in _get_special_prices.

        If all options for finding a price are unsuccessful the price will be set to ZERO_PRICE,
        and any errors will be logged in the logs.

        Concurrent calls pricing the same asset share one query (see _query_coalesced_prices).
        """
        found_prices, replaced_assets, unpriced_assets = Inquirer._preprocess_assets_to_query(
            from_assets=from_assets,
            to_asset=to_asset,
            ignore_cache=ignore_cache,
        )
        if len(unpriced_assets) != 0:
            found_prices.update(Inquirer._query_coalesced_prices(
                unpriced_assets=unpriced_assets,
                to_asset=to_asset,
                skip_onchain=skip_onchain,
                ignore_cache=ignore_cache,
            ))

        # Only include the assets that were originally requested.
        unneeded_replacements = set()
        for original_asset, replacement_asset in replaced_assets.items():
            found_prices[original_asset] = found_prices[replacement_asset]
            if replacement_asset not in from_assets:
                unneeded_replacements.add(replacement_asset)

        needed_assets = set(found_prices) - unneeded_replacements
        return {asset: found_prices[asset] for asset in needed_assets}

    @staticmethod
    def find_price(
            from_asset: Asset,
            to_asset: Asset,
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> Price:
        """Wrapper for find_prices to get the price of a single asset."""
        return Inquirer.find_prices(
            from_assets=[from_asset],
            to_asset=to_asset,
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        ).get(from_asset, ZERO_PRICE)

    @staticmethod
    def find_prices(
            from_assets: Sequence[Asset],
            to_asset: Asset,
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> dict[Asset, Price]:
        """Wrapper for _find_prices to ignore the oracle queried when getting prices."""
        return {
            asset: price_and_oracle[0]
            for asset, price_and_oracle in Inquirer._find_prices(
                from_assets=from_assets,
                to_asset=to_asset,
                ignore_cache=ignore_cache,
                skip_onchain=skip_onchain,
            ).items()
        }

    @staticmethod
    def find_prices_and_oracles(
            from_assets: Sequence[Asset],
            to_asset: Asset,
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        """Wrapper for _find_prices to include the oracle queried when getting prices."""
        return Inquirer._find_prices(
            from_assets=from_assets,
            to_asset=to_asset,
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        )

    @staticmethod
    def find_main_currency_price(
            from_asset: Asset,
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> Price:
        """Find the price of an asset in the user's main currency."""
        return Inquirer.find_price(
            from_asset=from_asset,
            to_asset=CachedSettings().main_currency,
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        )

    @staticmethod
    def find_holding_price(asset: Asset) -> Price:
        """Value a directly held asset in the user's main currency."""
        if asset.identifier in Inquirer.valuation_excluded_ids:
            return ZERO_PRICE

        return Inquirer.find_main_currency_price(asset)

    @staticmethod
    def find_holding_prices(assets: Sequence[Asset]) -> dict[Asset, Price]:
        """Find the main currency prices of held assets, to value the user's balances.

        An asset the user excluded from current valuation gets ZERO_PRICE without a query. Use
        find_main_currency_prices for any other lookup, such as converting a price quoted in an
        excluded asset, which must still value it.
        """
        exclusions = Inquirer.valuation_excluded_ids
        prices, to_query = {}, []
        for asset in assets:
            if asset.identifier in exclusions:
                prices[asset] = ZERO_PRICE
            else:
                to_query.append(asset)

        if len(to_query) != 0:
            prices.update(Inquirer.find_main_currency_prices(to_query))
        return prices

    @staticmethod
    def find_main_currency_prices(
            from_assets: Sequence[Asset],
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> dict[Asset, Price]:
        """Find the prices of multiple assets in the user's main currency."""
        return Inquirer.find_prices(
            from_assets=from_assets,
            to_asset=CachedSettings().main_currency,
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        )

    @staticmethod
    def find_usd_price(
            asset: Asset,
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> Price:
        """Wrapper for find_usd_prices to get the usd price of a single asset."""
        return Inquirer.find_usd_prices(
            assets=[asset],
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        ).get(asset, ZERO_PRICE)

    @staticmethod
    def find_usd_price_and_oracle(
            asset: Asset,
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> tuple[Price, CurrentPriceOracle]:
        """Wrapper for find_usd_prices_and_oracles to
        get the usd price and oracle for a single asset."""
        return Inquirer.find_usd_prices_and_oracles(
            assets=[asset],
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        ).get(asset, (ZERO_PRICE, CurrentPriceOracle.FIAT))

    @staticmethod
    def find_usd_prices(
            assets: list[Asset],
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> dict[Asset, Price]:
        """Wrapper for find_prices to get usd prices."""
        return Inquirer.find_prices(
            from_assets=assets,
            to_asset=A_USD,
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        )

    @staticmethod
    def find_usd_prices_and_oracles(
            assets: list[Asset],
            ignore_cache: bool = False,
            skip_onchain: bool = False,
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        """Wrapper for _find_prices to get usd prices and oracles."""
        return Inquirer._find_prices(
            from_assets=assets,
            to_asset=A_USD,
            ignore_cache=ignore_cache,
            skip_onchain=skip_onchain,
        )

    def find_lp_price_from_uniswaplike_pool(
            self,
            token: EvmToken,
    ) -> Price | None:
        """Calculates the price for a uniswaplike LP token the contract of which is also
        the contract of the pool it represents. For example uniswap or velodrome LP tokens."""
        return lp_price_from_uniswaplike_pool_contract(
            evm_inquirer=self.get_evm_manager(token.chain_id).node_inquirer,  # get the inquirer for the chain the token is in  # noqa: E501
            token=token,
            price_func=self.find_usd_price,
            block_identifier='latest',
        )

    def find_curve_pool_price(self, lp_token: EvmToken) -> Price | None:
        """
        1. Obtain the pool for this token
        2. Obtain total supply of lp tokens
        3. Obtain value (in USD) for all assets in the pool
        4. Calculate the price for an LP token

        logic source: https://medium.com/coinmonks/the-joys-of-valuing-curve-lp-tokens-4e4a148eaeb9

        Returns the price of 1 LP token from the pool

        May raise:
        - RemoteError
        """
        assert lp_token.chain_id in CURVE_CHAIN_IDS, f'{lp_token} is not on a curve supported chain'  # noqa: E501
        evm_manager = self.get_evm_manager(chain_id=lp_token.chain_id)
        evm_manager.assure_curve_cache_is_queried_and_decoder_updated(
            node_inquirer=evm_manager.node_inquirer,
            transactions_decoder=evm_manager.transactions_decoder,
        )

        with GlobalDBHandler().conn.read_ctx() as cursor:
            pool_address_in_cache = globaldb_get_unique_cache_value(
                cursor=cursor,
                key_parts=(CacheType.CURVE_POOL_ADDRESS, str(lp_token.chain_id.serialize_for_db()), lp_token.evm_address),  # noqa: E501
            )
            if pool_address_in_cache is None:
                return None
            # pool address is guaranteed to be checksummed due to how we save it
            pool_address = string_to_evm_address(pool_address_in_cache)
            pool_tokens_addresses = read_curve_pool_tokens(
                cursor=cursor,
                pool_address=pool_address,
                chain_id=lp_token.chain_id,
            )

        tokens: list[EvmToken] = []
        try:  # Translate addresses to tokens
            for token_address_str in pool_tokens_addresses:
                token_address = string_to_evm_address(token_address_str)
                if token_address == ETH_SPECIAL_ADDRESS:
                    tokens.append(self.weth)
                else:
                    tokens.append(EvmToken(evm_address_to_identifier(
                        address=token_address,
                        chain_id=lp_token.chain_id,
                        token_type=TokenKind.ERC20,
                    )))
        except UnknownAsset:
            return None

        # Get price for each token in the pool (batched to avoid N independent oracle calls)
        token_prices = Inquirer.find_usd_prices(tokens)  # type: ignore[arg-type]
        prices: list[Price] = []
        for token in tokens:
            if (price := token_prices.get(token, ZERO_PRICE)) == ZERO_PRICE:
                log.error(
                    f'Could not calculate price for {lp_token} due to inability to '
                    f'fetch price for {token}.',
                )
                return None
            prices.append(price)

        # Query total supply of the LP token and balances for each token in the pool
        pool_contract = EvmContract(
            address=pool_address,
            abi=evm_manager.node_inquirer.contracts.abi('CURVE_POOL'),
            deployed_block=0,
        )
        if len(output := list(evm_manager.node_inquirer.multicall_2(
            require_success=False,
            calls=[
                (
                    lp_token.evm_address,
                    '0x' + function_signature_to_4byte_selector('totalSupply()').hex(),
                ),
                *[
                    (pool_address, pool_contract.encode(method_name='balances', arguments=[i]))
                    for i in range(len(tokens))
                ],
            ],
        ))) == 0:
            log.debug(
                'Failed to query contract methods while finding curve pool price '
                'due to empty result from onchain.',
            )
            return None

        # Check that the output has the correct structure
        if not all(len(call_result) == 2 for call_result in output):
            log.debug(
                f'Failed to query contract methods while finding curve pool price. '
                f'Not every outcome has length 2. {output}',
            )
            return None
        # Check that all the requests were successful
        if not all(contract_output[0] for contract_output in output):
            log.debug(f'Failed to query contract methods while finding curve price. {output}')
            return None

        # Decode the total supply
        if not _check_curve_contract_call(raw_total_supply := decode_abi(
            types=['uint256'],
            data=output.pop(0)[1],  # output len() will be > 0 since its checked above.
        )):
            log.debug(f'Failed to decode total supply while finding curve pool price. {output}')
            return None

        if (total_supply := raw_total_supply[0]) == 0:
            return ZERO_PRICE  # avoid division by zero below

        # Decode the token amounts
        data = []
        for i, token in enumerate(tokens):
            amount_decoded = pool_contract.decode(output[i][1], 'balances', arguments=[i])
            if not _check_curve_contract_call(amount_decoded):
                log.debug(f'Failed to decode balances {i} while finding curve price. {output}')
                return None
            # https://github.com/PyCQA/pylint/issues/4739
            amount = amount_decoded[0]
            normalized_amount = token_normalized_value_decimals(amount, token.decimals)
            data.append(normalized_amount)

        # Prices and data should verify this relation for the following operations
        if len(prices) != len(data):
            log.debug(
                f'Length of prices {len(prices)} does not match len of data {len(data)} '
                f'while querying curve pool price.',
            )
            return None
        # Total number of assets price in the pool
        total_assets_value = sum(map(operator.mul, data, prices, strict=True))
        if total_assets_value == 0:
            log.error(
                f'Curve pool price returned unexpected data {data} that lead to a zero price.',
            )
            return None

        return (total_assets_value / total_supply) * (10 ** lp_token.get_decimals())

    def find_gearbox_price(self, token: EvmToken) -> Price | None:
        node_inquirer = self.get_evm_manager(chain_id=token.chain_id).node_inquirer
        underlying_token = None
        farming_token_pool_mapping = read_gearbox_farming_token_to_pool_addresses(token.chain_id)
        # - farming token -> map to pool token via farming_token_pool_mapping[token.identifier]
        # - regular LP/pool token -> there is no mapping entry, LP token is just token.evm_address
        lp_token = farming_token_pool_mapping.get(token.identifier, token.evm_address)

        with GlobalDBHandler().conn.read_ctx() as cursor:
            maybe_underlying_tokens = GlobalDBHandler.fetch_underlying_tokens(
                cursor=cursor,
                parent_token_identifier=token.identifier,
            )
        lp_contract = EvmContract(
            address=lp_token,
            abi=node_inquirer.contracts.abi('GEARBOX_LP'),
            deployed_block=0,  # not used here
        )
        # check if the underlying token is in the DB, otherwise query the chain
        # and store it in the DB and use it
        if len(maybe_underlying_tokens) != 1:
            if (
                underlying_token := ensure_gearbox_lp_underlying_tokens(
                    token_identifier=token.identifier,
                    node_inquirer=node_inquirer,
                    lp_contract=lp_contract,
                )
            ) is None:
                log.error(f'Failed to query underlying tokens of {node_inquirer.chain_name} {token.evm_address} Gearbox pool.')  # noqa: E501
                return None
        else:  # Use the existing underlying token by converting its address to a Token
            underlying_token = EvmToken(
                evm_address_to_identifier(
                    address=maybe_underlying_tokens[0].address,
                    chain_id=token.chain_id,
                    token_type=TokenKind.ERC20,
                ),
            )

        try:
            price_per_share = lp_contract.call(
                node_inquirer=node_inquirer,
                method_name='convertToAssets',
                arguments=[10 ** (decimals := token.get_decimals())],
            )
        except (RemoteError, BlockchainQueryError) as e:
            log.error(f'Failed to query convertToAssets method in {node_inquirer.chain_name} Gearbox pool {lp_token}. {e!s}')  # noqa: E501
        else:
            underlying_token_price = self.find_usd_price(underlying_token)
            if underlying_token_price == ZERO_PRICE:
                log.error(f'Could not calculate price for {node_inquirer.chain_name} {lp_token} due to inability to fetch price for {underlying_token.identifier}.')  # noqa: E501
                return None
            return Price(price_per_share * underlying_token_price / 10 ** decimals)

        return None

    def find_across_lp_price(self, token: EvmToken) -> Price | None:
        """Return an Across LP token's redeemable underlying value in USD."""
        if (underlying_token := get_single_underlying_token(token)) is None:
            log.error('Could not find a single underlying token for Across LP token %s', token)
            return None

        node_inquirer = self.get_evm_manager(chain_id=token.chain_id).node_inquirer
        try:
            exchange_rate = EvmContract(
                address=HUB_POOL,
                abi=ACROSS_HUB_POOL_ABI,
                deployed_block=0,
            ).call(
                node_inquirer=node_inquirer,
                method_name='exchangeRateCurrent',
                arguments=[underlying_token.evm_address],
            )
        except (RemoteError, BlockchainQueryError) as e:
            log.error('Failed to query the Across exchange rate for %s due to %s', token, e)
            return None

        if (underlying_price := self.find_usd_price(underlying_token)) == ZERO_PRICE:
            log.error(
                'Could not find the USD price of Across underlying token %s', underlying_token,
            )
            return None

        return Price(exchange_rate * underlying_price / 10**18)

    def find_yearn_price(
            self,
            token: EvmToken,
            vault_abi: Literal['YEARN_VAULT_V3', 'YEARN_VAULT_V2'],
    ) -> Price | None:
        """
        Query price for a yearn vault v2 or v3 token using the pricePerShare method
        and the price of the underlying token.
        """
        ethereum = self.get_evm_manager(chain_id=ChainID.ETHEREUM)
        globaldb = GlobalDBHandler()
        with globaldb.conn.read_ctx() as cursor:
            maybe_underlying_tokens = globaldb.fetch_underlying_tokens(cursor, ethaddress_to_identifier(token.evm_address))  # noqa: E501

        contract = EvmContract(
            address=token.evm_address,
            abi=ethereum.node_inquirer.contracts.abi(vault_abi),
            deployed_block=0,
        )
        if len(maybe_underlying_tokens) != 1:
            # underlying token not recorded in the DB. Ask the chain
            try:
                remote_underlying_token = contract.call(ethereum.node_inquirer, 'token')
            except (RemoteError, BlockchainQueryError) as e:
                log.error(f'Failed to query underlying token method in Yearn v2 Vault. {e!s}')
                return None

            try:
                underlying_token_address = deserialize_evm_address(remote_underlying_token)
            except DeserializationError:
                log.error(f'underlying token call of {token.evm_address} returned invalid address {remote_underlying_token}')  # noqa: E501
                return None

            try:  # make sure it's in the global DB
                underlying_token = get_or_create_evm_token(
                    userdb=ethereum.node_inquirer.database,
                    evm_address=underlying_token_address,
                    chain_id=ChainID.ETHEREUM,
                    encounter=TokenEncounterInfo(
                        description='Detecting Yearn vault underlying tokens',
                    ),
                )
            except NotERC20Conformant as e:
                log.error(
                    f'Error fetching ethereum token {underlying_token_address} while '
                    f'detecting underlying tokens of {token.evm_address!s}: {e!s}',
                )
                return None

            # store it in the DB, so next time no need to query chain
            with globaldb.conn.write_ctx() as write_cursor:
                try:
                    globaldb._add_underlying_tokens(
                        write_cursor=write_cursor,
                        parent_token_identifier=token.identifier,
                        underlying_tokens=[
                            UnderlyingToken(
                                address=underlying_token_address,
                                token_kind=TokenKind.ERC20,  # this may be a guess here
                                weight=ONE,  # all yearn vaults have single underlying
                            )],
                        chain_id=ChainID.ETHEREUM,
                    )
                except InputError as e:
                    log.error(f'Failed to add yearn underlying token {underlying_token_address} for {token.identifier} due to: {e}')  # noqa: E501
                    return None
        else:
            underlying_token = EvmToken(ethaddress_to_identifier(maybe_underlying_tokens[0].address))  # noqa: E501

        underlying_token_price = self.find_usd_price(underlying_token)
        # Get the price per share from the yearn contract
        try:
            price_per_share = contract.call(ethereum.node_inquirer, 'pricePerShare')
        except (RemoteError, BlockchainQueryError) as e:
            log.error(f'Failed to query pricePerShare method for Yearn vault {token}. {e!s}')
        else:
            return Price(price_per_share * underlying_token_price / 10 ** token.get_decimals())

        return None

    def find_yearn_staking_price(self, token: EvmToken) -> Price | None:
        """Find prices for staked yearn tokens
        Those tokens are confirmed to be 1:1 with the underlying token.
        There are 3 types of vaults reported by the API but all of them respect
        the proportion 1:1.

        The tokens representing staked yearn vaults have the protocol `CPT_YEARN_STAKING`
        and as underlying token they have a Yearn Vault token. The information is populated
        by calling the yearn API. Until the yearn vault api cache creation runs the price is
        not reliable.
        """
        if (
            len(token.underlying_tokens) == 0 or
            token.protocol != CPT_YEARN_STAKING
        ):
            log.error(f'Logic to query staked yearn vault price with a malformed token {token}')
            return None

        try:
            vault = EvmToken(evm_address_to_identifier(
                address=token.underlying_tokens[0].address,
                chain_id=token.chain_id,
            ))
        except UnknownAsset:
            log.error(f'Unknown vault for yearn staked token {token}. {token.underlying_tokens[0].address=}')  # noqa: E501
            return None

        return get_underlying_asset_price(vault)[0]

    def find_hop_lp_price(self, lp_token: EvmToken) -> Price | None:
        """Returns the price of a hop lp token fetched from the pool contract"""
        with GlobalDBHandler().conn.read_ctx() as cursor:
            if (amm_address := globaldb_get_unique_cache_value(
                cursor=cursor,
                key_parts=(
                    CacheType.HOP_POOL_ADDRESS,
                    str(lp_token.chain_id.value),
                    lp_token.evm_address,
                ),
            )) is None:
                log.error(
                    f'Could not find the pool address of Hop LP token {lp_token.evm_address!s} on '
                    f'{lp_token.chain_id!s}. Skipping its price query',
                )
                return ZERO_PRICE

        # Query virtual price from the pool contract
        evm_manager = self.get_evm_manager(chain_id=lp_token.chain_id)
        contract = EvmContract(
            address=string_to_evm_address(amm_address),
            abi=evm_manager.node_inquirer.contracts.abi('HOP_POOL'),
            deployed_block=0,
        )
        try:
            # return price of pool_token * virtual price of lp_token
            return self.find_usd_price(Asset(evm_address_to_identifier(
                address=contract.call(
                    node_inquirer=evm_manager.node_inquirer,
                    method_name='getToken',
                    arguments=[0],
                ),
                chain_id=lp_token.chain_id,
                token_type=TokenKind.ERC20,
            ))) * FVal(contract.call(
                node_inquirer=evm_manager.node_inquirer,
                method_name='getVirtualPrice',
            )) / 10 ** lp_token.get_decimals()
        except DeserializationError as e:
            log.error(f'Failed to deserialize Hop pool token address of {amm_address!s} in {evm_manager.node_inquirer.chain_name!s}. {e!s}')  # noqa: E501
            return ZERO_PRICE
        except RemoteError as e:
            log.error(f'Failed to query virtual price of Hop lp token {lp_token.evm_address!s} in {evm_manager.node_inquirer.chain_name!s}. {e!s}')  # noqa: E501
            return ZERO_PRICE

    @staticmethod
    def get_fiat_usd_exchange_rates(currencies: Iterable[FiatAsset]) -> dict[FiatAsset, Price]:
        """Gets the USD exchange rate of any of the given assets

        In case of failure to query a rate it's returned as zero"""
        instance = Inquirer()
        rates = {instance.usd: Price(ONE)}
        for currency in currencies:
            if (price_and_oracle := Inquirer()._query_fiat_pair(
                base=instance.usd,
                quote=currency,
            )) is not None:
                rates[currency], _ = price_and_oracle
            else:
                rates[currency] = ZERO_PRICE

        return rates

    @staticmethod
    def query_historical_fiat_exchange_rates(
            from_fiat_currency: FiatAsset,
            to_fiat_currency: FiatAsset,
            timestamp: Timestamp,
    ) -> Price | None:
        """The exchange rate between two fiat currencies on the day of `timestamp`, or None
        if no fiat rates source has it.

        May raise:
        - RemoteError if no fiat rates source could be queried
        """
        assert from_fiat_currency.is_fiat(), 'fiat currency should have been provided'
        assert to_fiat_currency.is_fiat(), 'fiat currency should have been provided'

        if from_fiat_currency == to_fiat_currency:
            return Price(ONE)

        def cached_rate() -> HistoricalPrice | None:
            return GlobalDBHandler.get_historical_price(
                from_asset=from_fiat_currency,
                to_asset=to_fiat_currency,
                timestamp=timestamp,
                max_seconds_distance=DAY_IN_SECONDS,
                same_day=True,
                include_current=False,
            )

        ecb = Inquirer()._ecb
        cached = cached_rate()
        if (
            cached is not None and
            cached.source != HistoricalPriceOracle.XRATESCOM and
            (cached.source != HistoricalPriceOracle.ECB or not ecb.refresh_due)
        ):
            return cached.price

        ecb_error = None
        try:
            rate = ecb.query(
                base=from_fiat_currency.identifier,
                quote=to_fiat_currency.identifier,
                timestamp=timestamp,
            )
        except RemoteError as e:
            ecb_error = e
            rate = None

        # A refresh can remove the selected row, expose a fallback, or leave
        # an edited ECB price intact when the archive price is inserted.
        if cached is not None and (surviving := cached_rate()) is not None:
            return surviving.price
        if rate is not None:
            return rate

        if (rate := Inquirer._query_fiat_rates_sources(
            queries=(
                (get_historical_xratescom_exchange_rates, 'x-rates.com'),
                (get_historical_frankfurter_exchange_rates, 'frankfurter'),
            ),
            base=from_fiat_currency,
            quote=to_fiat_currency,
            timestamp=timestamp,
            ecb_error=ecb_error,
        )) is None:
            log.debug(
                'Could not find historical fiat exchange rate',
                to_fiat_currency=to_fiat_currency.identifier,
            )
            return None

        log.debug('Historical fiat exchange rate query successful', rate=rate)
        return rate

    @staticmethod
    def _query_fiat_rates_sources(
            queries: tuple[tuple[Callable[[FiatAsset, Timestamp], dict[FiatAsset, Price]], str], ...],  # noqa: E501
            base: FiatAsset,
            quote: FiatAsset,
            timestamp: Timestamp,
            ecb_error: RemoteError | None = None,
            current: bool = False,
    ) -> Price | None:
        """Query the daily rates of `base` from each fiat rates source in order, until one
        has the `quote` rate. Only current lookups cache the full table. Incidental historical
        quotes would otherwise mask ECB rates for pairs that have not been queried yet.

        Returns None if no source had the `quote` rate and none failed for a reason a retry
        may heal.

        May raise:
        - RemoteError if every source failed, or if one could not be reached for now, since
        the sources cover different currencies and the one that answered may not have the
        `quote`. Its cause is the one most worth acting on, so that callers can tell sources
        that could not be reached from a rate that does not exist.
        """
        errors: list[RemoteError] = []
        for query, name in queries:
            try:
                prices_map = query(base, timestamp)
            except RemoteError as e:
                log.warning(
                    'Failed to query fiat exchange rates',
                    source=name,
                    base=base.identifier,
                    error=str(e),
                )
                errors.append(e)
                continue

            rate = prices_map.get(quote)
            if current:
                # A spot quote must never satisfy an export's historical lookup.
                with GlobalDBHandler().conn.write_ctx() as cursor:
                    for asset, price in prices_map.items():
                        globaldb_set_unique_cache_value_at_ts(
                            write_cursor=cursor,
                            key_parts=(
                                CacheType.CURRENT_FIAT_RATE, base.identifier, asset.identifier,
                            ),
                            value=str(price),
                            timestamp=timestamp,
                        )
            elif rate is not None:
                GlobalDBHandler.add_historical_prices([HistoricalPrice(
                    from_asset=base,
                    to_asset=quote,
                    source=HistoricalPriceOracle.XRATESCOM,
                    timestamp=timestamp_to_daystart_timestamp(timestamp),
                    price=rate,
                )])
            if rate is not None:
                return rate

        if ecb_error is not None or len(errors) == len(queries) or any(
            e.cause in TRANSIENT_FAILURE_CAUSES for e in errors
        ):
            if ecb_error is not None:
                errors.append(ecb_error)
            raise RemoteError(
                f'Failed to query any fiat exchange rates source for {base.identifier}. '
                f'Errors: {", ".join(str(e) for e in errors)}',
                cause=alternatives_cause({e.cause for e in errors}),
            )

        return None

    @staticmethod
    def _query_fiat_pairs(
            from_assets: list[Asset],
            to_asset: Asset,
    ) -> tuple[list[Asset], dict[Asset, tuple[Price, CurrentPriceOracle]]]:
        """If to_asset is fiat, query the current price for any fiat assets in from_assets.
        Returns a tuple containing a list of non fiat assets and a dict of prices found.
        """
        if not to_asset.is_fiat():
            return from_assets, {}

        non_fiat_assets, found_prices = [], {}
        now = ts_now()
        quote: FiatAsset | None = None
        globaldb = GlobalDBHandler()
        for from_asset in from_assets:
            if from_asset.is_fiat():
                if quote is None:
                    quote = to_asset.resolve_to_fiat_asset()
                db_state = globaldb.get_change_state()
                if (price_and_oracle := Inquirer._query_fiat_pair(
                    base=from_asset.resolve_to_fiat_asset(),
                    quote=quote,
                )) is not None:
                    found_prices[from_asset] = price_and_oracle
                    if (
                        price_and_oracle[0] != ZERO_PRICE and
                        db_state is not None and
                        db_state == globaldb.get_change_state()
                    ):
                        Inquirer.set_cached_price(
                            cache_key=(from_asset, to_asset),
                            cached_price=CachedPriceEntry(
                                price=price_and_oracle[0],
                                time=now,
                                oracle=price_and_oracle[1],
                                db_state=db_state,
                            ),
                        )
                    continue

            non_fiat_assets.append(from_asset)

        return non_fiat_assets, found_prices

    @staticmethod
    def _query_fiat_pair(
            base: FiatAsset,
            quote: FiatAsset,
    ) -> tuple[Price, CurrentPriceOracle] | None:
        """Queries the current price between two fiat assets.
        Returns a tuple containing the current price (or a cached price from within
        the last 30 days) and the oracle. Logs an error and returns None if no price can be found.
        """
        if base == quote:
            return Price(ONE), CurrentPriceOracle.FIAT

        now = ts_now()
        if (manual := GlobalDBHandler.get_historical_price(
            from_asset=base,
            to_asset=quote,
            timestamp=now,
            max_seconds_distance=DAY_IN_SECONDS,
            sources=(HistoricalPriceOracle.MANUAL,),
        )) is not None:
            return manual.price, CurrentPriceOracle.FIAT

        key = compute_cache_key((CacheType.CURRENT_FIAT_RATE, base.identifier, quote.identifier))
        with GlobalDBHandler().conn.read_ctx() as cursor:
            current = cursor.execute(
                'SELECT value, last_queried_ts FROM unique_cache WHERE key=?',
                (key,),
            ).fetchone()
        if current is not None and now - DAY_IN_SECONDS < current[1] <= now:
            return Price(FVal(current[0])), CurrentPriceOracle.FIAT

        # Query the fiat rates sources and save all prices in the cache
        with suppress(RemoteError):  # each failed source is logged, and older rates may do
            if (price := Inquirer._query_fiat_rates_sources(
                queries=(
                    (lambda base, _: get_current_xratescom_exchange_rates(base), 'x-rates.com'),
                    (lambda base, _: get_current_frankfurter_exchange_rates(base), 'frankfurter'),
                ),
                base=base,
                quote=quote,
                timestamp=now,
                current=True,
            )) is not None:
                return price, CurrentPriceOracle.FIAT

        if current is not None and now - MONTH_IN_SECONDS <= current[1] <= now:
            return Price(FVal(current[0])), CurrentPriceOracle.FIAT

        # Historical rates are a last resort when no current quote is available.
        price_cache_entry = GlobalDBHandler.get_historical_price(
            from_asset=base,
            to_asset=quote,
            timestamp=now,
            max_seconds_distance=MONTH_IN_SECONDS,
        )
        if price_cache_entry:
            log.debug(
                f'Could not query online apis for a fiat price. '
                f'Used cached value from '
                f'{(now - price_cache_entry.timestamp) / DAY_IN_SECONDS} days ago.',
                base_currency=base.identifier,
                quote_currency=quote.identifier,
                price=price_cache_entry.price,
            )
            return price_cache_entry.price, CurrentPriceOracle.FIAT

        # else
        log.error(f'Could not find a current {base.identifier} price for {quote.identifier}')
        return None

    @staticmethod
    def clear() -> None:
        """
        ensure that we don't have oracles that depend on the logged
        in user. Calling `set_oracles_order` if we want to use the Inquirer
        again is required.
        """
        inquirer = Inquirer()
        inquirer._onchain = None
        inquirer._oracle_state = None
        Inquirer.valuation_excluded_ids = frozenset()
        # Calls of the old session may outlive the logout. Wake their waiters and drop their
        # entries so that no call of the next session waits on or consumes their results.
        with Inquirer._inflight_prices_lock:
            Inquirer._inflight_generation += 1
            for entry in Inquirer._inflight_prices.values():
                entry.event.set()
            Inquirer._inflight_prices.clear()
