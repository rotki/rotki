import logging
import operator
from collections import defaultdict
from functools import reduce
from importlib import import_module
from threading import RLock, Semaphore
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, overload

import requests
from web3.exceptions import BadFunctionCallOutput, Web3Exception

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet
from rotkehlchen.api.websockets.typedefs import UserMessageOperation, WSMessageType
from rotkehlchen.assets.asset import Asset, CryptoAsset
from rotkehlchen.chain.accounts import (
    BlockchainAccountData,
    BlockchainAccounts,
    SingleBlockchainAccountData,
)
from rotkehlchen.chain.activity_retries import ActivityRetryTracker
from rotkehlchen.chain.arbitrum_one.modules.gearbox.balances import (
    GearboxBalances as GearboxBalancesArbitrumOne,
)
from rotkehlchen.chain.arbitrum_one.modules.gmx.balances import GmxBalances
from rotkehlchen.chain.arbitrum_one.modules.thegraph.balances import (
    ThegraphBalances as ThegraphBalancesArbitrumOne,
)
from rotkehlchen.chain.arbitrum_one.modules.umami.balances import UmamiBalances
from rotkehlchen.chain.balances import BlockchainBalances, BlockchainBalancesUpdate
from rotkehlchen.chain.base.modules.aerodrome.balances import AerodromeBalances
from rotkehlchen.chain.base.modules.extrafi.balances import (
    ExtrafiBalances as ExtrafiBalancesBase,
)
from rotkehlchen.chain.base.modules.runmoney.balances import RunmoneyBalances
from rotkehlchen.chain.base.modules.venice.balances import VeniceBalances
from rotkehlchen.chain.bitcoin.bch.utils import force_address_to_legacy_address
from rotkehlchen.chain.bitcoin.xpub import XpubManager
from rotkehlchen.chain.ethereum.modules import MODULE_NAME_TO_PATH
from rotkehlchen.chain.ethereum.modules.aave.balances import AaveBalances
from rotkehlchen.chain.ethereum.modules.across.balances import AcrossBalances
from rotkehlchen.chain.ethereum.modules.aztec.balances import AztecBalances
from rotkehlchen.chain.ethereum.modules.blur.balances import BlurBalances
from rotkehlchen.chain.ethereum.modules.convex.balances import ConvexBalances
from rotkehlchen.chain.ethereum.modules.curve.balances import CurveBalances
from rotkehlchen.chain.ethereum.modules.curve.crvusd.balances import CurveCrvusdBalances
from rotkehlchen.chain.ethereum.modules.eigenlayer.balances import EigenlayerBalances
from rotkehlchen.chain.ethereum.modules.ethena.balances import EthenaBalances
from rotkehlchen.chain.ethereum.modules.gearbox.balances import GearboxBalances
from rotkehlchen.chain.ethereum.modules.hedgey.balances import HedgeyBalances
from rotkehlchen.chain.ethereum.modules.kiln.balances import KilnBalances
from rotkehlchen.chain.ethereum.modules.lido.balances import LidoBalances
from rotkehlchen.chain.ethereum.modules.lido_csm.balances import LidoCsmBalances
from rotkehlchen.chain.ethereum.modules.liquity.constants import CPT_LIQUITY
from rotkehlchen.chain.ethereum.modules.makerdao.constants import CPT_DSR
from rotkehlchen.chain.ethereum.modules.octant.balances import OctantBalances
from rotkehlchen.chain.ethereum.modules.pendle.balances import PendleBalances
from rotkehlchen.chain.ethereum.modules.pickle_finance.constants import CPT_PICKLE
from rotkehlchen.chain.ethereum.modules.safe.balances import SafeBalances
from rotkehlchen.chain.ethereum.modules.yearn.vesting.balances import YearnVestingBalances
from rotkehlchen.chain.evm.decoding.compound.v3.balances import Compoundv3Balances
from rotkehlchen.chain.evm.decoding.curve.lend.balances import CurveLendBalances
from rotkehlchen.chain.evm.decoding.fluid.balances import FluidBalances
from rotkehlchen.chain.evm.decoding.flying_tulip.ftusd.balances import FlyingTulipStakingBalances
from rotkehlchen.chain.evm.decoding.flying_tulip.lend.balances import FlyingTulipLendBalances
from rotkehlchen.chain.evm.decoding.frankencoin.savings.balances import (
    FrankencoinSavingsBalances,
)
from rotkehlchen.chain.evm.decoding.hop.balances import HopBalances
from rotkehlchen.chain.evm.decoding.morpho_blue.balances import MorphoBlueBalances
from rotkehlchen.chain.evm.decoding.woo_fi.balances import WoofiBalances
from rotkehlchen.chain.evm.liquidity_positions import is_liquidity_position
from rotkehlchen.chain.evm.manual_price_nfts import is_manual_price_nft
from rotkehlchen.chain.evm.nft_prices import find_nft_token_prices
from rotkehlchen.chain.evm.types import EvmIndexer
from rotkehlchen.chain.gnosis.modules.giveth.balances import GivethBalances as GivethGnosisBalances
from rotkehlchen.chain.hyperliquid.modules.kinetiq.balances import KinetiqBalances
from rotkehlchen.chain.optimism.modules.extrafi.balances import (
    ExtrafiBalances as ExtrafiBalancesOp,
)
from rotkehlchen.chain.optimism.modules.gearbox.balances import (
    GearboxBalances as GearboxBalancesOptimism,
)
from rotkehlchen.chain.optimism.modules.giveth.balances import (
    GivethBalances as GivethOptimismBalances,
)
from rotkehlchen.chain.optimism.modules.velodrome.balances import VelodromeBalances
from rotkehlchen.chain.optimism.modules.walletconnect.balances import WalletconnectBalances
from rotkehlchen.chain.sonic.modules.beets.balances import BeetsV2Balances, BeetsV3Balances
from rotkehlchen.chain.substrate.manager import wait_until_a_node_is_available
from rotkehlchen.chain.substrate.utils import SUBSTRATE_NODE_CONNECTION_TIMEOUT
from rotkehlchen.concurrency import exception_of, result_of, spawn, wait
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL, ONE, ZERO
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_DAI, A_ETH, A_ETH2
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.timing import HOUR_IN_SECONDS
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.queried_addresses import QueriedAddresses
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    EthSyncError,
    InputError,
    ModuleInactive,
    ModuleInitializationFailure,
    RecoverableRemoteError,
    RemoteError,
)
from rotkehlchen.externalapis.etherscan_like import HasChainActivity
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.deserialization import deserialize_price
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.types import (
    CHAINS_WITH_CHAIN_MANAGER,
    CHAINS_WITH_NODES,
    CHAINS_WITH_TRANSACTION_DECODERS,
    CHAINS_WITH_TRANSACTIONS_TYPE,
    EVM_CHAINS_WITH_TRANSACTIONS,
    SUPPORTED_BITCOIN_CHAINS_TYPE,
    SUPPORTED_CHAIN_IDS,
    SUPPORTED_EVM_CHAINS,
    SUPPORTED_EVM_CHAINS_TYPE,
    SUPPORTED_EVM_EVMLIKE_CHAINS,
    SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
    SUPPORTED_EVMLIKE_CHAINS_TYPE,
    SUPPORTED_SUBSTRATE_CHAINS_TYPE,
    BlockchainAddress,
    ChainID,
    ChecksumEvmAddress,
    Eth2PubKey,
    ListOfBlockchainAddresses,
    ModuleName,
    Price,
    SupportedBlockchain,
    Timestamp,
    TuplesOfBlockchainAddresses,
)
from rotkehlchen.user_messages import Internal
from rotkehlchen.utils.misc import ts_now
from rotkehlchen.utils.mixins.cacheable import CacheableMixIn, cache_response_timewise
from rotkehlchen.utils.mixins.lockable import LockableQueryMixIn, protect_with_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from pathlib import Path

    from rotkehlchen.chain.arbitrum_one.manager import ArbitrumOneManager
    from rotkehlchen.chain.avalanche.manager import AvalancheManager
    from rotkehlchen.chain.base.manager import BaseManager
    from rotkehlchen.chain.binance_sc.manager import BinanceSCManager
    from rotkehlchen.chain.bitcoin.bch.manager import BitcoinCashManager
    from rotkehlchen.chain.bitcoin.btc.manager import BitcoinManager
    from rotkehlchen.chain.bitcoin.manager import BitcoinCommonManager
    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.dogecoin.manager import DogecoinManager
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.chain.ethereum.modules.eth2.eth2 import Eth2
    from rotkehlchen.chain.ethereum.modules.eth2.structures import (
        ValidatorDetailsWithStatus,
    )
    from rotkehlchen.chain.ethereum.modules.liquity.trove import Liquity
    from rotkehlchen.chain.ethereum.modules.makerdao.dsr import MakerdaoDsr
    from rotkehlchen.chain.ethereum.modules.makerdao.vaults import MakerdaoVaults
    from rotkehlchen.chain.ethereum.modules.nft.nfts import Nfts
    from rotkehlchen.chain.ethereum.modules.pickle_finance.main import PickleFinance
    from rotkehlchen.chain.ethereum.modules.sushiswap.sushiswap import Sushiswap
    from rotkehlchen.chain.ethereum.modules.uniswap.uniswap import Uniswap
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.chain.evm.proxies_inquirer import ProxyType
    from rotkehlchen.chain.gnosis.manager import GnosisManager
    from rotkehlchen.chain.hyperliquid.manager import HyperliquidManager
    from rotkehlchen.chain.ink.manager import InkManager
    from rotkehlchen.chain.manager import (
        ChainManager,
        ChainManagerWithNodesMixin,
        ChainManagerWithTransactions,
    )
    from rotkehlchen.chain.monad.manager import MonadManager
    from rotkehlchen.chain.optimism.manager import OptimismManager
    from rotkehlchen.chain.polygon_pos.manager import PolygonPOSManager
    from rotkehlchen.chain.robinhood.manager import RobinhoodManager
    from rotkehlchen.chain.scroll.manager import ScrollManager
    from rotkehlchen.chain.solana.manager import SolanaManager
    from rotkehlchen.chain.sonic.manager import SonicManager
    from rotkehlchen.chain.substrate.manager import SubstrateManager
    from rotkehlchen.chain.zksync_lite.manager import ZksyncLiteManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.externalapis.beaconchain.service import BeaconChain
    from rotkehlchen.premium.premium import Premium
    from rotkehlchen.tasks.supervisor import TaskSupervisor
    from rotkehlchen.user_messages import MessagesAggregator
    from rotkehlchen.utils.interfaces import EthereumModule, ProgressUpdater

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _module_name_to_class(module_name: ModuleName) -> type[EthereumModule]:
    class_name = ''.join(word.title() for word in module_name.split('_'))
    extra_path = MODULE_NAME_TO_PATH.get(module_name)
    search_path = 'rotkehlchen.chain.ethereum.modules'
    if extra_path is not None:
        search_path += extra_path

    try:
        module = import_module(search_path)
    except ModuleNotFoundError as e:
        raise AssertionError(f'Could not find {search_path} in ethereum modules') from e
    # else

    klass = getattr(module, class_name, None)
    assert klass, f'Could not find object {class_name} in {search_path}'
    return klass


CHAIN_TO_BALANCE_PROTOCOLS = {
    ChainID.ETHEREUM: (
        Compoundv3Balances,
        AcrossBalances,
        AztecBalances,
        CurveBalances,  # only needed in ethereum, because other chains have new gauge contracts
        ConvexBalances,
        OctantBalances,
        LidoBalances,
        LidoCsmBalances,
        KilnBalances,
        EigenlayerBalances,
        EthenaBalances,
        HedgeyBalances,
        BlurBalances,
        GearboxBalances,
        SafeBalances,
        AaveBalances,
        CurveLendBalances,
        PendleBalances,
        CurveCrvusdBalances,
        WoofiBalances,
        YearnVestingBalances,
        MorphoBlueBalances,
        FrankencoinSavingsBalances,
        FlyingTulipLendBalances,
        FlyingTulipStakingBalances,
        FluidBalances,
    ),
    ChainID.OPTIMISM: (
        VelodromeBalances,
        Compoundv3Balances,
        HopBalances,
        GearboxBalancesOptimism,
        ExtrafiBalancesOp,
        WalletconnectBalances,
        CurveLendBalances,
        GivethOptimismBalances,
        WoofiBalances,
        MorphoBlueBalances,
        FrankencoinSavingsBalances,
    ),
    ChainID.BASE: (
        Compoundv3Balances,
        AerodromeBalances,
        HopBalances,
        ExtrafiBalancesBase,
        MorphoBlueBalances,
        RunmoneyBalances,
        VeniceBalances,
        FrankencoinSavingsBalances,
        FluidBalances,
    ),
    ChainID.ARBITRUM_ONE: (
        Compoundv3Balances,
        GmxBalances,
        ThegraphBalancesArbitrumOne,
        HopBalances,
        GearboxBalancesArbitrumOne,
        UmamiBalances,
        CurveLendBalances,
        WoofiBalances,
        MorphoBlueBalances,
        FrankencoinSavingsBalances,
        FluidBalances,
    ),
    ChainID.POLYGON_POS: (
        Compoundv3Balances,
        HopBalances,
        WoofiBalances,
        FrankencoinSavingsBalances,
        FluidBalances,
    ),
    ChainID.GNOSIS: (
        HopBalances,
        GivethGnosisBalances,
        FrankencoinSavingsBalances,
    ),
    ChainID.HYPERLIQUID: (KinetiqBalances, MorphoBlueBalances),
    ChainID.SCROLL: (Compoundv3Balances,),
    ChainID.BINANCE_SC: (WoofiBalances, FlyingTulipLendBalances, FluidBalances),
    ChainID.MONAD: (MorphoBlueBalances,),
    ChainID.SONIC: (BeetsV2Balances, BeetsV3Balances),
    ChainID.ROBINHOOD: (),
    ChainID.INK: (),
}


T = TypeVar('T')


class ChainsAggregator(CacheableMixIn, LockableQueryMixIn):

    def __init__(
            self,
            blockchain_accounts: BlockchainAccounts,
            ethereum_manager: EthereumManager,
            optimism_manager: OptimismManager,
            polygon_pos_manager: PolygonPOSManager,
            arbitrum_one_manager: ArbitrumOneManager,
            base_manager: BaseManager,
            hyperliquid_manager: HyperliquidManager,
            gnosis_manager: GnosisManager,
            scroll_manager: ScrollManager,
            binance_sc_manager: BinanceSCManager,
            monad_manager: MonadManager,
            sonic_manager: SonicManager,
            robinhood_manager: RobinhoodManager,
            ink_manager: InkManager,
            kusama_manager: SubstrateManager,
            polkadot_manager: SubstrateManager,
            avalanche_manager: AvalancheManager,
            zksync_lite_manager: ZksyncLiteManager,
            bitcoin_manager: BitcoinManager,
            bitcoin_cash_manager: BitcoinCashManager,
            dogecoin_manager: DogecoinManager,
            solana_manager: SolanaManager,
            msg_aggregator: MessagesAggregator,
            database: DBHandler,
            task_supervisor: TaskSupervisor,
            premium: Premium | None,
            data_directory: Path,
            beaconchain: BeaconChain,
            btc_derivation_gap_limit: int,
            eth_modules: Sequence[ModuleName],
    ):
        log.debug('Initializing ChainsAggregator')
        super().__init__()
        self.ethereum = ethereum_manager
        self.optimism = optimism_manager
        self.polygon_pos = polygon_pos_manager
        self.arbitrum_one = arbitrum_one_manager
        self.base = base_manager
        self.hyperliquid = hyperliquid_manager
        # Activity checks that failed with an error that may go away soon (e.g. rate limits).
        # Only these are retried, ahead of the next full detection. Persisted in the user DB.
        self._activity_retries = ActivityRetryTracker(database)
        self.gnosis = gnosis_manager
        self.scroll = scroll_manager
        self.binance_sc = binance_sc_manager
        self.monad = monad_manager
        self.sonic = sonic_manager
        self.robinhood = robinhood_manager
        self.ink = ink_manager
        self.kusama = kusama_manager
        self.polkadot = polkadot_manager
        self.avalanche = avalanche_manager
        self.zksync_lite = zksync_lite_manager
        self.bitcoin = bitcoin_manager
        self.bitcoin_cash = bitcoin_cash_manager
        self.dogecoin = dogecoin_manager
        self.solana = solana_manager
        self.database = database
        self.msg_aggregator = msg_aggregator
        self.accounts = blockchain_accounts
        self.data_directory = data_directory
        self.beaconchain = beaconchain
        self.btc_derivation_gap_limit = btc_derivation_gap_limit

        # All of these locks are used, but the chain ones with dynamic getattr below
        self.defi_lock = Semaphore()
        self.btc_lock = Semaphore()
        self.bch_lock = Semaphore()
        self.doge_lock = Semaphore()
        self.eth_lock = Semaphore()
        self.ksm_lock = Semaphore()
        self.dot_lock = Semaphore()
        self.avax_lock = Semaphore()
        self.optimism_lock = Semaphore()
        self.solana_lock = Semaphore()
        self.polygon_pos_lock = Semaphore()
        self.arbitrum_one_lock = Semaphore()
        self.base_lock = Semaphore()
        self.hyperliquid_lock = Semaphore()
        self.gnosis_lock = Semaphore()
        self.scroll_lock = Semaphore()
        self.binance_sc_lock = Semaphore()
        self.monad_lock = Semaphore()
        self.sonic_lock = Semaphore()
        self.robinhood_lock = Semaphore()
        self.ink_lock = Semaphore()
        self.zksync_lite_lock = Semaphore()

        # Serialize a chain's complete query and cache write, independently of account
        # registration and of other chains. Never acquire these locks in a DB write.
        self.balance_operation_locks = {chain: Semaphore() for chain in SupportedBlockchain}

        # Guards every iteration/mutation of self.balances and self.totals: per-chain
        # query tasks, xpub derivation, account removal and API serialization touch
        # them from different threads, and dict iteration concurrent with a mutation
        # raises RuntimeError. Hold it only around in-memory operations, never across
        # remote queries or DB writes. RLock so an accidental nested acquisition on
        # one of these many code paths degrades to a no-op instead of a deadlock.
        self.balances_lock = RLock()
        # Per account balances
        self.balances = BlockchainBalances(db=database)
        # Per asset total balances
        self.totals: BalanceSheet = BalanceSheet()
        self.premium = premium
        self.task_supervisor = task_supervisor
        self.eth_modules: dict[ModuleName, EthereumModule] = {}
        for given_module in eth_modules:
            self.activate_module(given_module)

        self.eth_asset = A_ETH.resolve_to_crypto_asset()
        # type ignores here are to keep the callable mappings generic enough
        self.chain_modify_init: dict[SupportedBlockchain, Callable[[SupportedBlockchain, Literal['append', 'remove']], None]] = {  # noqa: E501
            SupportedBlockchain.KUSAMA: self._init_substrate_account_modification,  # type:ignore
            SupportedBlockchain.POLKADOT: self._init_substrate_account_modification,  # type:ignore
        }
        self.chain_modify_append: dict[SupportedBlockchain, Callable[[SupportedBlockchain, BlockchainAddress], None]] = {  # noqa: E501
            SupportedBlockchain.ETHEREUM: self._append_eth_account_modification,  # type:ignore
        }
        self.chain_modify_remove: dict[SupportedBlockchain, Callable[[SupportedBlockchain, BlockchainAddress], None]] = {  # noqa: E501
            SupportedBlockchain.ETHEREUM: self._remove_eth_account_modification,  # type:ignore
        }

    def __del__(self) -> None:
        del self.ethereum

    def set_ksm_rpc_endpoint(self, endpoint: str) -> None:
        """May raise RemoteError if the node at the endpoint could not be connected to"""
        self.kusama.set_rpc_endpoint(endpoint)

    def set_dot_rpc_endpoint(self, endpoint: str) -> None:
        """May raise RemoteError if the node at the endpoint could not be connected to"""
        self.polkadot.set_rpc_endpoint(endpoint)

    def set_btc_mempool_api(self, endpoint: str) -> None:
        """May raise RemoteError if the mempool instance could not be connected to"""
        self.bitcoin.set_custom_mempool_api(endpoint)

    def activate_premium_status(self, premium: Premium) -> None:
        self.premium = premium
        for _, module in self.iterate_modules():
            if hasattr(module, 'premium') is True:
                module.premium = premium  # type: ignore

        # Also update premium in all chain transaction decoders
        for supported_blockchain in SUPPORTED_EVM_CHAINS:
            chain_manager = self.get_evm_manager(supported_blockchain.to_chain_id())
            if hasattr(chain_manager, 'transactions_decoder'):  # avalanche doesn't have it
                chain_manager.transactions_decoder.premium = premium

    def deactivate_premium_status(self) -> None:
        self.premium = None
        for _, module in self.iterate_modules():
            if hasattr(module, 'premium') is True and module.premium is not None:  # type: ignore
                module.premium = None  # type: ignore

        # Also update premium in all chain transaction decoders
        for supported_blockchain in SUPPORTED_EVM_CHAINS:
            chain_manager = self.get_evm_manager(supported_blockchain.to_chain_id())
            if hasattr(chain_manager, 'transactions_decoder'):  # avalanche doesn't have it
                chain_manager.transactions_decoder.premium = None

        # Also flush the cache of anything that is touched by eth2 validators since
        # without premium we have a limit. eth2 validator balances live in balances.eth2
        # and are cached via query_eth2_balances (not _query_chain_balances).
        self.flush_cache('query_eth2_balances')

    def process_new_modules_list(self, module_names: list[ModuleName]) -> None:
        """Processes a new list of active modules

        Adds those missing, and removes those not present
        """
        existing_names = set(self.eth_modules.keys())
        given_modules_set = set(module_names)
        modules_to_remove = existing_names.difference(given_modules_set)
        modules_to_add = given_modules_set.difference(existing_names)

        with self.eth_lock:
            for name in modules_to_remove:
                self.deactivate_module(name)
            for name in modules_to_add:
                self.activate_module(name)

    def iterate_modules(self) -> Iterator[tuple[str, EthereumModule]]:
        # snapshot the items: a settings update can activate/deactivate modules on
        # another thread while e.g. a premium status change on the scheduler thread
        # iterates, and the RuntimeError a live-dict iteration raises there would
        # kill the main loop task and with it all background scheduling
        yield from list(self.eth_modules.items())

    def queried_addresses_for_module(self, module: ModuleName) -> tuple[ChecksumEvmAddress, ...]:
        """Returns the addresses to query for the given module/protocol"""
        with self.database.conn.read_ctx() as cursor:
            result = QueriedAddresses(self.database).get_queried_addresses_for_module(cursor, module)  # noqa: E501
        return result if result is not None else self.accounts.eth

    def activate_module(self, module_name: ModuleName) -> EthereumModule | None:
        """Activates an ethereum module by module name"""
        module = self.eth_modules.get(module_name, None)
        if module:
            return module  # already activated

        log.debug(f'Activating {module_name} module')
        kwargs: dict[str, Any] = {}
        if module_name == 'eth2':
            kwargs['beacon_rpc_endpoint'] = CachedSettings().get_entry('beacon_rpc_endpoint')
            kwargs['beaconchain'] = self.beaconchain
        klass = _module_name_to_class(module_name)
        try:
            instance = klass(
                ethereum_inquirer=self.ethereum.node_inquirer,
                database=self.database,
                premium=self.premium,
                msg_aggregator=self.msg_aggregator,
                **kwargs,
            )
        except (ModuleInitializationFailure, UnknownAsset, WrongAssetType) as e:
            self.msg_aggregator.add_error(
                f'Failed to activate {module_name} due to: {e!s}',
                classification=Internal(operation=UserMessageOperation.MODULE_ACTIVATION),
            )
            return None

        self.eth_modules[module_name] = instance
        if instance.on_startup is not None:  # run startup initialization actions for the module
            self.task_supervisor.spawn_and_track(
                after_seconds=None,
                task_name=f'startup of {module_name}',
                exception_is_error=True,
                method=instance.on_startup,
            )
        return instance

    def deactivate_module(self, module_name: ModuleName) -> None:
        """Deactivates an ethereum module by name"""
        instance = self.eth_modules.pop(module_name, None)
        if instance is None:
            return  # nothing to do

        log.debug(f'Deactivating {module_name} module')
        instance.deactivate()
        del instance
        return

    @overload
    def get_module(self, module_name: Literal['eth2']) -> Eth2 | None:
        ...

    @overload
    def get_module(self, module_name: Literal['makerdao_dsr']) -> MakerdaoDsr | None:
        ...

    @overload
    def get_module(self, module_name: Literal['makerdao_vaults']) -> MakerdaoVaults | None:
        ...

    @overload
    def get_module(self, module_name: Literal['uniswap']) -> Uniswap | None:
        ...

    @overload
    def get_module(self, module_name: Literal['sushiswap']) -> Sushiswap | None:
        ...

    @overload
    def get_module(self, module_name: Literal['liquity']) -> Liquity | None:
        ...

    @overload
    def get_module(self, module_name: Literal['pickle_finance']) -> PickleFinance | None:
        ...

    @overload
    def get_module(self, module_name: Literal['nfts']) -> Nfts | None:
        ...

    def get_module(self, module_name: ModuleName) -> Any | None:
        instance = self.eth_modules.get(module_name, None)
        if instance is None:  # not activated
            return None

        return instance

    def get_balances_update(
            self,
            chain: SupportedBlockchain | None,
            from_cache: bool = False,
            addresses: ListOfBlockchainAddresses | None = None,
            only_cache: bool = False,
            failed_chains: dict[SupportedBlockchain, str] | None = None,
    ) -> BlockchainBalancesUpdate:
        """Returns a balances update to be consumed by the API.

        failed_chains lists the chains whose query just failed, along with the error,
        so the consumer can tell which balances in the update could not be refreshed.
        """
        if from_cache is True:
            with self.database.conn.read_ctx() as cursor:
                balances = self.database.get_blockchain_balances_cache(
                    cursor=cursor,
                    blockchain=chain,
                    addresses=addresses,
                )
                position_prices = self.database.get_cached_position_prices(
                    cursor=cursor,
                    currency=CachedSettings().main_currency,
                )
                last_query_ts = self.get_blockchain_balances_last_query_ts(
                    chain=chain,
                    cursor=cursor,
                )

            for disabled_chain, disabled_addresses in CachedSettings().get_settings().disabled_chain_queries.items():  # noqa: E501
                chain_balances = balances.get(disabled_chain)
                if len(disabled_addresses) == 0:
                    chain_balances.clear()
                    continue

                for address in disabled_addresses:
                    chain_balances.pop(address, None)  # type: ignore[call-overload]

            self._populate_cached_balances_values(
                balances=balances,
                last_query_ts=last_query_ts,
                position_prices=position_prices,
                only_cache=only_cache,
            )
            return BlockchainBalancesUpdate(
                given_chain=chain,
                per_account=balances,
                totals=balances.recalculate_totals(),
            )

        with self.balances_lock:
            return BlockchainBalancesUpdate(
                given_chain=chain,
                per_account=self.balances.copy(),
                totals=self.totals.copy(),
                failed_chains=failed_chains or {},
            )

    def get_blockchain_balances_last_query_ts(
            self,
            chain: SupportedBlockchain | None,
            cursor: DBCursor | None = None,
    ) -> dict[str, Timestamp]:
        chains = SupportedBlockchain if chain is None else (chain,)
        if cursor is not None:
            return {
                supported_chain.serialize(): query_ts
                for supported_chain in chains
                if (query_ts := self.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
                    blockchain=supported_chain.serialize(),
                )) is not None
            }

        with self.database.conn.read_ctx() as read_cursor:
            return self.get_blockchain_balances_last_query_ts(chain=chain, cursor=read_cursor)

    @staticmethod
    def get_price_for_cached_balances(
            asset: CryptoAsset,
            timestamp: Timestamp,
            main_currency: Asset,
            price_cache: dict[tuple[str, Timestamp], FVal],
            manual_current_prices: dict[str, tuple[Asset, Price]],
            position_price: FVal | None = None,
            only_cache: bool = False,
    ) -> FVal:
        if asset.identifier in Inquirer.valuation_excluded_ids:
            return ZERO

        cache_key = (asset.identifier, timestamp)
        if cache_key in price_cache:
            return price_cache[cache_key]

        if asset == main_currency:
            price = ONE
        elif (manual_current_result := manual_current_prices.get(asset.identifier)) is not None:
            current_to_asset, current_price = manual_current_result
            if current_to_asset == main_currency:
                price = FVal(current_price)
            else:
                if only_cache is True:
                    cached_price = Inquirer.get_cached_current_price_entry(
                        cache_key=(current_to_asset, main_currency),
                    )
                    current_to_asset_price = (
                        cached_price.price if cached_price is not None else ZERO_PRICE
                    )
                else:
                    current_to_asset_price = Inquirer.find_price(
                        from_asset=current_to_asset,
                        to_asset=main_currency,
                    )
                price = FVal(current_price * current_to_asset_price)
        elif (
            is_liquidity_position(asset.identifier) and
            (entry := Inquirer.get_cached_current_price_entry((asset, main_currency))) is not None
        ):
            price = entry.price
        elif position_price is not None:
            price = position_price
        elif (price_entry := GlobalDBHandler.get_historical_price(
            from_asset=asset,
            to_asset=main_currency,
            timestamp=timestamp,
            max_seconds_distance=HOUR_IN_SECONDS,
            sources=(HistoricalPriceOracle.MANUAL,) if is_manual_price_nft(asset.identifier) else None,  # noqa: E501
        )) is not None:
            price = FVal(price_entry.price)
        else:
            price = ZERO

        price_cache[cache_key] = price
        return price

    def _populate_cached_balances_values(
            self,
            balances: BlockchainBalances,
            last_query_ts: dict[str, Timestamp],
            position_prices: dict[str, FVal],
            only_cache: bool = False,
    ) -> None:
        main_currency = CachedSettings().main_currency
        price_cache: dict[tuple[str, Timestamp], FVal] = {}
        manual_current_prices = {
            from_asset: (Asset(to_asset), deserialize_price(price))
            for from_asset, to_asset, price in GlobalDBHandler.get_all_manual_latest_prices()
        }

        nft_prices = find_nft_token_prices(
            db=self.database,
            token_ids={
                asset.identifier
                for account_balances in balances.eth.values() for asset in account_balances.assets
            },
            to_asset=main_currency,
            only_cache=only_cache,
        )

        for chain, chain_balances in balances.chains_with_tokens():
            if (query_ts := last_query_ts.get(chain.serialize())) is None:
                continue

            for account_balances in chain_balances.values():
                for category in (account_balances.assets, account_balances.liabilities):
                    for asset, labeled_balances in category.items():
                        price = self.get_price_for_cached_balances(
                            asset=asset.resolve_to_crypto_asset(),
                            timestamp=query_ts,
                            main_currency=main_currency,
                            price_cache=price_cache,
                            manual_current_prices=manual_current_prices,
                            position_price=position_prices.get(asset.identifier),
                            only_cache=only_cache,
                        )
                        if price == ZERO and (nft_price := nft_prices.get(asset.identifier)) is not None:  # noqa: E501
                            price = nft_price.price
                        for balance in labeled_balances.values():
                            balance.value = balance.amount * price

        for chain, chain_balances in balances.bitcoin_chains():
            if (query_ts := last_query_ts.get(chain.serialize())) is None:
                continue

            native_asset = (
                A_BTC if chain == SupportedBlockchain.BITCOIN else A_BCH
            ).resolve_to_crypto_asset()
            price = self.get_price_for_cached_balances(
                asset=native_asset,
                timestamp=query_ts,
                main_currency=main_currency,
                price_cache=price_cache,
                manual_current_prices=manual_current_prices,
                only_cache=only_cache,
            )

            for balance in chain_balances.values():
                balance.value = balance.amount * price

    def check_accounts_existence(
            self,
            blockchain: SupportedBlockchain,
            accounts: ListOfBlockchainAddresses,
            append_or_remove: Literal['append', 'remove'],
    ) -> None:
        """Checks if any of the accounts already exist or don't exist
        (depending on `append_or_remove`) and may raise an InputError"""
        forced_bch_legacy_addresses = set()
        if (append_bch_case := blockchain == SupportedBlockchain.BITCOIN_CASH and append_or_remove == 'append'):  # noqa: E501
            with self.database.conn.read_ctx() as cursor:
                bch_accounts = self.database.get_blockchain_account_data(
                    cursor=cursor,
                    blockchain=blockchain,
                )
                forced_bch_legacy_addresses = {
                    force_address_to_legacy_address(account.address)
                    for account in bch_accounts
                }

        bad_accounts = []
        for account in accounts:
            if append_bch_case:
                # an already existing bch address can be added but in a different format
                # so convert all bch addresses to the same format and compare.
                existent = account in self.accounts.bch or force_address_to_legacy_address(account) in forced_bch_legacy_addresses  # noqa: E501
            else:
                existent = account in self.accounts.get(blockchain)

            if (
                    (existent is True and append_or_remove == 'append') or
                    (existent is False and append_or_remove == 'remove')
            ):
                bad_accounts.append(account)

        if len(bad_accounts) != 0:
            word = 'already' if append_or_remove == 'append' else "don't"
            raise InputError(
                f'Blockchain account/s {",".join(bad_accounts)} {word} exist',
            )

    @protect_with_lock(arguments_matter=True)
    def query_balances(
            self,
            blockchain: SupportedBlockchain | None = None,
            ignore_cache: bool = False,
            addresses: ListOfBlockchainAddresses | None = None,
    ) -> BlockchainBalancesUpdate:
        """Queries either all, or specific blockchain balances

        If querying beaconchain and ignore_cache is true then each eth1 address is also
        checked for the validators it has deposited and the deposits are fetched.

        When all chains are queried and only some of them fail, the balances of the chains
        that succeeded are returned and the failing chains are listed in the update's
        failed_chains, keeping the balances of their last successful query. An error is
        raised only if a specific chain was requested or if every queried chain failed.

        May raise:
        - RemoteError if an external service such as Etherscan or blockchain.info
        is queried and there is a problem with its query.
        - EthSyncError if querying the token balances through a provided ethereum
        client and the chain is not synced
        """
        xpub_manager = XpubManager(chains_aggregator=self)
        chains_to_query: list[SupportedBlockchain] = list(SupportedBlockchain) if blockchain is None else [blockchain]  # noqa: E501
        # on a full query skip chains with no accounts to avoid a needless write tx each
        if addresses is None or len(addresses) == 0:
            chains_to_query = [
                chain for chain in chains_to_query
                if (
                    chain == SupportedBlockchain.ETHEREUM_BEACONCHAIN or
                    self.get_active_addresses(chain)
                )
            ]

        def _query_one(chain: SupportedBlockchain) -> None:
            # Xpub derivation has its own lock and DB transactions. Do not hold the
            # chain operation lock while entering that separate lock hierarchy.
            if ignore_cache is True and chain.is_bitcoin():
                xpub_manager.check_for_new_xpub_addresses(blockchain=chain)  # type: ignore[arg-type] # mypy doesn't understand is_bitcoin()

            with self.balance_operation_locks[chain]:
                if chain == SupportedBlockchain.ETHEREUM_BEACONCHAIN:
                    self.query_eth2_balances(ignore_cache=ignore_cache)
                else:
                    # Targeted requests may refer to an address removed and added again;
                    # the full-query cache flush does not invalidate targeted keys.
                    self._query_chain_balances(
                        blockchain=chain,
                        ignore_cache=ignore_cache or bool(addresses),
                        addresses=addresses,
                    )
                self._update_blockchain_balances_cache(blockchain=chain, addresses=addresses)

        # Query all chains concurrently. Cross-chain calls into independent backends
        # (per-chain RPC nodes, blockstream, beaconchain) parallelize freely; calls
        # into shared upstreams (etherscan-v2's unified key, price oracles) are gated
        # by the per-client TokenBucket so we don't trip shared rate limits.
        tasks = {chain: spawn(_query_one, chain) for chain in chains_to_query}
        wait(list(tasks.values()))

        # Persist the cache only for chains that succeeded.
        first_exception: BaseException | None = None
        failed_chains: dict[SupportedBlockchain, str] = {}
        for chain, task in tasks.items():
            if (chain_exception := exception_of(task)) is not None:
                log.error('Failed to query chain balances', chain=chain, error=chain_exception)
                failed_chains[chain] = str(chain_exception)
                if first_exception is None:
                    first_exception = chain_exception
                continue

        # A single chain query keeps raising on failure. When querying all chains the
        # balances of the chains that succeeded are returned, with the failing ones
        # listed in failed_chains, unless no chain at all could be queried.
        if first_exception is not None and (blockchain is not None or len(failed_chains) == len(tasks)):  # noqa: E501
            raise first_exception

        return self.get_balances_update(blockchain, failed_chains=failed_chains)

    @overload
    def get_active_addresses(
            self,
            blockchain: SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
    ) -> tuple[ChecksumEvmAddress, ...]:
        ...

    @overload
    def get_active_addresses(
            self,
            blockchain: SupportedBlockchain,
    ) -> TuplesOfBlockchainAddresses:
        ...

    def get_active_addresses(
            self,
            blockchain: SupportedBlockchain,
    ) -> TuplesOfBlockchainAddresses:
        """Return the addresses tracked for `blockchain` that should be queried,
        filtered by the `disabled_chain_queries` user setting.

        Empty frozenset value => entire chain disabled (returns ()).
        Non-empty frozenset value => those specific addresses are excluded.
        Missing key => chain fully enabled (returns all tracked addresses).

        Reads only in-memory state (self.accounts + CachedSettings) so it is safe
        to call on hot paths without a DB round-trip.
        """
        addresses = self.accounts.get(blockchain)
        if (disabled := CachedSettings().get_settings().disabled_chain_queries.get(blockchain)) is None:  # noqa: E501
            return addresses
        if len(disabled) == 0:
            return ()  # entire chain disabled
        return tuple(addr for addr in addresses if addr not in disabled)  # type: ignore[return-value]

    @protect_with_lock(arguments_matter=True, skip_ignore_cache=True)
    @cache_response_timewise(arguments_matter=True, forward_ignore_cache=True)
    def _query_chain_balances(
            self,
            blockchain: CHAINS_WITH_CHAIN_MANAGER,
            addresses: ListOfBlockchainAddresses | None = None,
            # Kwargs here is so linters don't complain when the "magic" ignore_cache kwarg is given
            **kwargs: Any,
    ) -> None:
        # Track removals during remote work without excluding explicit, untracked
        # addresses supplied by callers of this lower-level method.
        tracked_before_query = self.accounts.get(blockchain)
        if addresses is None or len(addresses) == 0:
            full_query = True
            if len(accounts := self.get_active_addresses(blockchain)) == 0:
                return
        else:
            full_query = False
            accounts = addresses  # type: ignore  # they are both sequences.

        new_balances = (  # Ethereum balances are handled differently to include eth module balances.  # noqa: E501
            self.query_eth_balances(accounts) if blockchain == SupportedBlockchain.ETHEREUM  # type: ignore[arg-type]  # will be checksum addresses
            else self.get_chain_manager(blockchain).query_balances(accounts)
        )
        # Protocol balance queries can return entries for any tracked address with protocol
        # activity, not only the queried ones. Keep only active addresses so a disabled
        # address is not refreshed accidentally and its frozen balance is preserved.
        new_balances = {address: balance for address, balance in new_balances.items() if address in accounts}  # type: ignore[assignment]  # per-chain key/value types are preserved  # noqa: E501

        # Swap the results in only after the slow remote query and atomically under the
        # lock: sibling chain tasks recalculating totals and API threads serializing
        # balances iterate these dicts concurrently. This also means a failed chain
        # query leaves the previous balances in place instead of clearing them upfront.
        with self.balances_lock:
            removed = set(tracked_before_query).difference(self.accounts.get(blockchain))
            if removed:
                new_balances = {address: balance for address, balance in new_balances.items() if address not in removed}  # type: ignore[assignment]  # noqa: E501
            existing_balances = self.balances.get(chain=blockchain)
            if full_query is True:
                disabled = CachedSettings().get_settings().disabled_chain_queries.get(blockchain)
                if disabled is None:
                    existing_balances.clear()
                else:
                    for address in tuple(existing_balances):
                        if address not in disabled:
                            existing_balances.pop(address, None)  # type: ignore[call-overload]
            else:
                for account in accounts:
                    existing_balances.pop(account, None)  # type: ignore[arg-type]
            existing_balances.update(new_balances)  # type: ignore[arg-type]  # chain/balance types match per chain
            self.totals = self.balances.recalculate_totals()

    def flush_chain_balance_query_cache(self, blockchain: SupportedBlockchain) -> None:
        """Invalidate the cached full-chain balance query result for the given chain.

        Must be called whenever a chain's tracked balances change out of band (e.g. an
        account is added/removed or a spam token is removed) so that the next
        non-ignore-cache balance query re-queries the chain instead of serving stale data.

        The cached method is `_query_chain_balances`, which is always called per-chain with
        addresses=None for a full query, so (blockchain, addresses=None) is the only key
        that the cache-honoring read path consults. Referencing the method's `__name__`
        (instead of a hardcoded string) keeps this correct if it is ever renamed - a rename
        turns the attribute access into a loud AttributeError rather than a silent no-op,
        which is exactly the failure mode this method exists to prevent.
        """
        self.flush_cache(
            self._query_chain_balances.__name__,
            blockchain=blockchain,
            addresses=None,
        )

    def _update_blockchain_balances_cache(
            self,
            blockchain: SupportedBlockchain,
            addresses: ListOfBlockchainAddresses | None = None,
    ) -> None:
        refresh_ts = ts_now()  # before the snapshot, so it never postdates the rows
        with self.database.user_write() as write_cursor:
            # A removal holds the DB write transaction while removing balances. Take
            # the snapshot only after obtaining it, so a delayed write cannot restore
            # rows deleted by that removal. The balance lock only protects the copy.
            with self.balances_lock:
                chain_balances: dict[str, BalanceSheet | Balance] = {
                    address: balance.copy() if isinstance(balance, BalanceSheet) else balance
                    for address, balance in self.balances.get(blockchain).items()
                }
            balances_to_store: dict[str, BalanceSheet | Balance]
            if addresses is None or len(addresses) == 0:
                self.database.delete_blockchain_balances_cache(
                    write_cursor=write_cursor,
                    blockchain=blockchain,
                )
                balances_to_store = chain_balances
            else:
                for address in addresses:
                    self.database.delete_blockchain_balances_cache(
                        write_cursor=write_cursor,
                        blockchain=blockchain,
                        address=address,
                    )
                balances_to_store = {
                    address: balance
                    for address, balance in chain_balances.items()
                    if address in addresses
                }

            for refreshed_address in addresses or ():  # drop the stamp of what is no longer cached
                self.database.delete_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.LAST_ADDRESS_BALANCES_QUERY_TS,
                    blockchain=blockchain.serialize(),
                    address=refreshed_address,
                )

            if len(balances_to_store) == 0:
                self.database.delete_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
                    blockchain=blockchain.serialize(),
                )
                return

            # On-chain position prices have no historical oracle. Keep the last successful
            # quote with its balance so cache-only reads after login do not need an RPC call.
            main_currency = CachedSettings().main_currency
            position_prices = {
                asset.identifier: quote.price
                for sheet in balances_to_store.values() if isinstance(sheet, BalanceSheet)
                for asset, positions in sheet.assets.items()
                if (
                    is_liquidity_position(asset.identifier) and
                    (quote := Inquirer.get_cached_current_price_entry((asset, main_currency))) is not None and  # noqa: E501
                    quote.oracle == CurrentPriceOracle.BLOCKCHAIN and quote.price != ZERO and
                    any(b.value == b.amount * quote.price for b in positions.values())
                )
            }
            self.database.set_blockchain_balances_cache(
                write_cursor=write_cursor,
                blockchain=blockchain,
                balances=balances_to_store,
                position_prices=position_prices,
            )
            self.database.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
                value=refresh_ts,
                blockchain=blockchain.serialize(),
            )
            for stored_address in balances_to_store:
                self.database.set_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.LAST_ADDRESS_BALANCES_QUERY_TS,
                    value=refresh_ts,
                    blockchain=blockchain.serialize(),
                    address=stored_address,
                )

            self.database.delete_balances_cache_if_chain_disabled(
                write_cursor=write_cursor,
                blockchain=blockchain,
            )

    def sync_bitcoin_accounts_with_db(
            self,
            write_cursor: DBCursor,
            blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
    ) -> None:
        """Call this function after having deleted BTC/BCH accounts from the DB to
        sync the chain manager's balances and accounts with the DB

        For example this is called after removing an xpub which deletes all derived
        addresses from the DB.
        """
        db_btc_accounts = getattr(
            self.database.get_blockchain_accounts(write_cursor),
            blockchain.get_key(),
        )
        accounts_to_remove = [x for x in getattr(self.accounts, blockchain.get_key()) if x not in db_btc_accounts]  # noqa: E501
        self.modify_blockchain_accounts(
            write_cursor=write_cursor,
            blockchain=blockchain,
            accounts=accounts_to_remove,
            append_or_remove='remove',
        )

    def remove_single_blockchain_accounts(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
            accounts: ListOfBlockchainAddresses,
    ) -> None:
        """Removes blockchain accounts.

        The accounts are removed from the blockchain object and not from the database.
        Database removal happens afterwards at the caller.

        If any of the given accounts are not known an inputError is raised and
        no account is modified.

        May Raise:
        - InputError if the given accounts list is empty, or if
        it contains an unknown account or invalid account
        """
        if len(accounts) == 0:
            raise InputError('Empty list of blockchain accounts to remove was given')

        unknown_accounts = set(accounts).difference(self.accounts.get(blockchain))
        if len(unknown_accounts) != 0:
            raise InputError(
                f'Tried to remove unknown {blockchain.value} '
                f'accounts {",".join(unknown_accounts)}',
            )

        self.modify_blockchain_accounts(
            write_cursor=write_cursor,
            blockchain=blockchain,
            accounts=accounts,
            append_or_remove='remove',
        )

    def _forget_removed_account_checks(
            self,
            write_cursor: DBCursor,
            chain: SupportedBlockchain,
            address: str,
    ) -> None:
        """Stop retrying failed activity checks for an account the user removed. If it is
        not tracked anywhere anymore, all its pending checks go, so it is not added back."""
        self._activity_retries.drop_address(write_cursor=write_cursor, address=address, chain=chain)  # noqa: E501
        if not any(address in self.accounts.get(c) for c in SUPPORTED_EVM_EVMLIKE_CHAINS):
            self._activity_retries.drop_address(write_cursor=write_cursor, address=address)

    def _init_substrate_account_modification(
            self,
            blockchain: SUPPORTED_SUBSTRATE_CHAINS_TYPE,
            append_or_remove: Literal['append', 'remove'],
    ) -> None:
        """Extra code to run when substrate account modification start"""
        if append_or_remove != 'append':
            return  # we only care about appending

        substrate_manager: SubstrateManager = getattr(self, blockchain.name.lower())
        # When adding account for the first time we should connect to the nodes
        if len(substrate_manager.available_nodes_call_order) == 0:
            substrate_manager.attempt_connections()
            wait_until_a_node_is_available(
                substrate_manager=substrate_manager,
                seconds=SUBSTRATE_NODE_CONNECTION_TIMEOUT,
            )

    def _append_eth_account_modification(
            self,
            blockchain: Literal[SupportedBlockchain.ETHEREUM],  # pylint: disable=unused-argument
            address: ChecksumEvmAddress,
    ) -> None:
        """Extra code to run when eth account addition happens"""
        if blockchain == SupportedBlockchain.ETHEREUM:  # add it first so that it's there for module's on account addition  # noqa: E501
            self.ethereum.node_inquirer.proxies_inquirer.query_address_for_proxies(address)

        DBEth2(self.database).invalidate_withdrawals_derived_data(address)
        for _, module in self.iterate_modules():
            module.on_account_addition(address)

    def _remove_eth_account_modification(
            self,
            blockchain: Literal[SupportedBlockchain.ETHEREUM],  # pylint: disable=unused-argument
            address: ChecksumEvmAddress,
    ) -> None:
        """Extra code to run when eth account removal happens"""
        if blockchain == SupportedBlockchain.ETHEREUM:
            self.ethereum.node_inquirer.proxies_inquirer.reset_last_query_ts()

        DBEth2(self.database).invalidate_withdrawals_derived_data(address)
        for _, module in self.iterate_modules():
            module.on_account_removal(address)

    def modify_blockchain_accounts(
            self,
            write_cursor: DBCursor,
            blockchain: SupportedBlockchain,
            accounts: ListOfBlockchainAddresses,
            append_or_remove: Literal['append', 'remove'],
    ) -> None:
        """Add or remove a list of blockchain accounts.

       May raise:
        - InputError if any of the accounts exist while trying to append or any of the
        accounts doesn't exist while trying to remove
        - RemoteError if there is a problem querying an external service such
        as etherscan or blockchain.info or couldn't connect to a node (for polkadot and kusama)
        """
        chain_key = blockchain.get_key()
        lock = getattr(self, f'{chain_key}_lock')
        balances = self.balances.get(chain=blockchain)
        with lock:
            # check inside the lock: two concurrent adds of the same address would
            # otherwise both pass the check and duplicate the account in memory
            self.check_accounts_existence(
                blockchain=blockchain,
                accounts=accounts,
                append_or_remove=append_or_remove,
            )
            chain_modify_init = self.chain_modify_init.get(blockchain)
            if chain_modify_init is not None:
                chain_modify_init(blockchain, append_or_remove)
            if append_or_remove == 'append':
                for account in accounts:
                    self.accounts.add(blockchain=blockchain, address=account)
                    chain_modify_append = self.chain_modify_append.get(blockchain)
                    if chain_modify_append is not None:
                        chain_modify_append(blockchain, account)
            elif len(accounts) != 0:  # publish the batch and its totals before any removal hooks
                with self.balances_lock:
                    for account in accounts:
                        self.accounts.remove(blockchain=blockchain, address=account)
                        balances.pop(account, None)  # type: ignore  # mypy can't understand each account has same type
                    self.totals = self.balances.recalculate_totals()
                for account in accounts:
                    chain_modify_remove = self.chain_modify_remove.get(blockchain)
                    if chain_modify_remove is not None:
                        chain_modify_remove(blockchain, account)
                    if blockchain.is_evm_or_evmlike():  # don't retry what the user removed
                        self._forget_removed_account_checks(
                            write_cursor=write_cursor,
                            chain=blockchain,
                            address=account,
                        )

        # we are adding/removing accounts, so invalidate the cached chain balance query
        self.flush_chain_balance_query_cache(blockchain)

        # delete cache from the db for the accounts removed
        for account in accounts:
            self.database.delete_blockchain_balances_cache(
                write_cursor=write_cursor,
                blockchain=blockchain,
                address=account,
            )
            self.database.delete_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_ADDRESS_BALANCES_QUERY_TS,
                blockchain=blockchain.serialize(),
                address=account,
            )
        self.database.delete_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
            blockchain=blockchain.serialize(),
        )

    @protect_with_lock()
    @cache_response_timewise(forward_ignore_cache=True)
    def query_eth2_balances(self, ignore_cache: bool) -> None:
        """Queries ethereum beacon chain balances

        May raise:
        - RemoteError if an external service such as beaconchain
        is queried and there is a problem with its query.
        """
        eth2 = self.get_module('eth2')
        if eth2 is None:
            return  # no eth2 module active -- do nothing

        eth2_addresses = self.queried_addresses_for_module('eth2')
        balance_mapping = eth2.get_balances(
            addresses=eth2_addresses,
            fetch_validators_for_eth1=ignore_cache and len(eth2_addresses) != 0,
        )
        # Replace the in-memory balances only after the remote query and atomically
        # under the lock, so concurrent totals recalculation/serialization never
        # iterates the dict mid-mutation
        with self.balances_lock:
            self.balances.eth2.clear()
            for pubkey, balance in balance_mapping.items():
                self.balances.eth2[pubkey] = BalanceSheet()
                self.balances.eth2[pubkey].assets[A_ETH2][DEFAULT_BALANCE_LABEL] = balance
            self.totals = self.balances.recalculate_totals()

    def query_eth_balances(
            self,
            accounts: Sequence[ChecksumEvmAddress],
    ) -> defaultdict[ChecksumEvmAddress, BalanceSheet]:
        """Queries all the ethereum balances including the balances from eth modules.

        May raise:
        - RemoteError if an external service such as Etherscan or cryptocompare
        is queried and there is a problem with its query.
        - EthSyncError if querying the token balances through a provided ethereum
        client and the chain is not synced
        """
        eth_manager = self.get_chain_manager(blockchain=SupportedBlockchain.ETHEREUM)
        balances = eth_manager.query_evm_chain_balances(accounts=accounts)
        self._add_eth_protocol_balances(eth_balances=balances)
        return eth_manager.query_protocols_with_balance(balances=balances, addresses=accounts)

    def _add_eth_protocol_balances(self, eth_balances: defaultdict[ChecksumEvmAddress, BalanceSheet]) -> None:  # noqa: E501
        """Also count token balances that may come from various eth protocols"""
        # If we have anything in DSR also count it towards total blockchain balances
        if (dsr_module := self.get_module('makerdao_dsr')) is not None:
            current_dsr_report = dsr_module.get_current_dsr()
            for dsr_account, balance_entry in current_dsr_report.balances.items():

                if balance_entry.amount == ZERO:
                    continue

                eth_balances[dsr_account].assets[A_DAI][CPT_DSR] += balance_entry

        # Also count the vault balances
        if (vaults_module := self.get_module('makerdao_vaults')) is not None:
            vault_balances = vaults_module.get_balances()
            for address, entry in vault_balances.items():
                if address not in self.accounts.eth:
                    self.msg_aggregator.add_error(
                        f'The owner of a vault {address} was not in the tracked addresses.'
                        f' This should not happen and is probably a bug. Please report it.',
                        classification=Internal(operation=UserMessageOperation.BALANCE_QUERY),
                    )
                else:
                    eth_balances[address] += entry

        # If any of the related modules is on (TODO: switch to counting events activity)
        if (liquity_module := self.get_module('liquity')) is not None or vaults_module is not None or dsr_module is not None:  # noqa: E501
            proxy_mappings = self.ethereum.node_inquirer.proxies_inquirer.get_accounts_having_proxy()  # noqa: E501
            for proxy_type, single_proxy_mappings in proxy_mappings.items():
                proxy_to_type_and_owner: dict[ChecksumEvmAddress, tuple[ProxyType, ChecksumEvmAddress]] = {}  # noqa: E501
                proxy_addresses: list[ChecksumEvmAddress] = []
                for user_address, single_proxy_addresses in single_proxy_mappings.items():
                    proxy_addresses.extend(single_proxy_addresses)
                    for proxy_address in single_proxy_addresses:
                        proxy_to_type_and_owner[proxy_address] = (proxy_type, user_address)

                eth_manager = self.get_chain_manager(SupportedBlockchain.ETHEREUM)
                try:
                    balance_result, token_price = eth_manager.tokens.query_tokens_for_addresses(
                        addresses=proxy_addresses,
                    )
                except BadFunctionCallOutput as e:
                    log.error(
                        f'Assuming unsynced chain. Got web3 BadFunctionCallOutput '
                        f'exception: {e!s}',
                    )
                    raise EthSyncError(
                        'Tried to use the ethereum chain of the provided client to query '
                        'token balances but the chain is not synced.',
                    ) from e

                eth_manager.update_balances_after_token_query(
                    balance_result=balance_result,
                    token_price=token_price,
                    balances=eth_balances,
                    proxies_information=proxy_to_type_and_owner,
                )

        if (pickle_module := self.get_module('pickle_finance')) is not None:
            pickle_balances_per_address = pickle_module.balances_in_protocol(
                addresses=self.queried_addresses_for_module('pickle_finance'),
            )
            for address, pickle_balances in pickle_balances_per_address.items():
                for asset_balance in pickle_balances:
                    eth_balances[address].assets[asset_balance.asset][CPT_PICKLE] += asset_balance.balance  # noqa: E501

        if liquity_module is not None:
            liquity_addresses = self.queried_addresses_for_module('liquity')
            # Get trove information
            liquity_balances = liquity_module.get_positions(given_addresses=liquity_addresses)
            for address, deposits in liquity_balances['balances'].items():
                if (collateral := deposits.collateral.balance).amount > ZERO:
                    eth_balances[address].assets[A_ETH][CPT_LIQUITY] += collateral
                if (debt := deposits.debt).balance.amount > ZERO:
                    eth_balances[address].liabilities[debt.asset][CPT_LIQUITY] += debt.balance

            # Get staked amounts
            liquity_module.enrich_staking_balances(
                balances=eth_balances,
                queried_addresses=liquity_addresses,
            )

    def get_eth2_validators(
            self,
            ignore_cache: bool,
            validator_indices: set[int] | None,
    ) -> list[ValidatorDetailsWithStatus]:
        """May raise:
        - ModuleInactive if eth2 module is not activated
        """
        eth2 = self.get_module('eth2')
        if eth2 is None:
            raise ModuleInactive('Cant get eth2 validators since the eth2 module is not active')

        return eth2.get_validators(
            ignore_cache=ignore_cache,
            addresses=self.queried_addresses_for_module('eth2'),
            validator_indices=validator_indices,
        )

    def edit_eth2_validator(self, validator_index: int, ownership_proportion: FVal) -> None:
        """Edit a validator to modify its ownership proportion. May raise:
        - ModuleInactive if eth2 module is not active
        - InputError if no row was affected
        - PremiumPermissionError if increasing ownership would exceed ETH staking limit
        """
        eth2 = self.get_module('eth2')
        if eth2 is None:
            raise ModuleInactive('Cant edit eth2 validators since the eth2 module is not active')

        # Check ETH staking limit for any ownership changes (simplified check)
        eth2._check_eth_staking_limit(ZERO, ZERO)

        with self.database.user_write() as write_cursor:
            DBEth2(self.database).edit_validator_ownership(
                write_cursor=write_cursor,
                validator_index=validator_index,
                ownership_proportion=ownership_proportion,
            )
        self.flush_cache('query_eth2_balances')

    def add_eth2_validator(
            self,
            validator_index: int | None,
            public_key: Eth2PubKey | None,
            ownership_proportion: FVal,
    ) -> None:
        """May raise:
        - ModuleInactive if eth2 module is not activated
        - RemoteError if there is a problem querying beaconcha.in
        - PremiumPermissionError if adding the validator would go over free limit
        """
        eth2 = self.get_module('eth2')
        if eth2 is None:
            raise ModuleInactive('Cant add eth2 validator since eth2 module is not active')
        eth2.add_validator(
            validator_index=validator_index,
            public_key=public_key,
            ownership_proportion=ownership_proportion,
        )
        self.flush_eth2_cache()

    def delete_eth2_validators(self, validator_indices: list[int]) -> None:
        """May raise:
        - ModuleInactive if eth2 module is not activated
        - InputError if the validator is not found in the DB
        """
        eth2 = self.get_module('eth2')
        if eth2 is None:
            raise ModuleInactive('Cant delete eth2 validator since eth2 module is not active')

        DBEth2(self.database).delete_validators(validator_indices)
        self.flush_eth2_cache()

    @overload
    def get_chain_manager(self, blockchain: SUPPORTED_EVM_CHAINS_TYPE) -> EvmManager:
        ...

    @overload
    def get_chain_manager(self, blockchain: SUPPORTED_EVMLIKE_CHAINS_TYPE) -> ZksyncLiteManager:
        ...

    @overload
    def get_chain_manager(self, blockchain: SUPPORTED_BITCOIN_CHAINS_TYPE) -> BitcoinCommonManager:
        ...

    @overload
    def get_chain_manager(self, blockchain: SUPPORTED_SUBSTRATE_CHAINS_TYPE) -> SubstrateManager:
        ...

    @overload
    def get_chain_manager(self, blockchain: Literal[SupportedBlockchain.SOLANA]) -> SolanaManager:
        ...

    @overload
    def get_chain_manager(self, blockchain: Literal[SupportedBlockchain.DOGECOIN]) -> DogecoinManager:  # noqa: E501
        ...

    @overload
    def get_chain_manager(self, blockchain: CHAINS_WITH_TRANSACTIONS_TYPE) -> ChainManagerWithTransactions:  # noqa: E501
        ...

    @overload
    def get_chain_manager(self, blockchain: CHAINS_WITH_CHAIN_MANAGER) -> ChainManager:
        ...

    def get_chain_manager(self, blockchain: CHAINS_WITH_CHAIN_MANAGER) -> ChainManager:
        """Returns blockchain manager"""
        attr = blockchain.name.lower()
        return getattr(self, attr)

    def get_evm_manager(self, chain_id: SUPPORTED_CHAIN_IDS) -> EvmManager:
        return self.get_chain_manager(chain_id.to_blockchain())  # type: ignore[call-overload]  # SUPPORTED_CHAIN_IDS only includes chains with chain managers.

    def renable_etherscan_indixer(self) -> None:
        """Make sure that etherscan is among the indexers for a chain.
        It is used when a new api key is added and we need to ensure that it will
        be queried again.
        """
        for chain in EVM_CHAINS_WITH_TRANSACTIONS:
            chain_manager = self.get_chain_manager(chain)
            if EvmIndexer.ETHERSCAN not in chain_manager.node_inquirer.available_indexers:
                chain_manager.node_inquirer.available_indexers[EvmIndexer.ETHERSCAN] = chain_manager.node_inquirer.etherscan  # noqa: E501

    def _check_single_chain_activity(
            self,
            address: ChecksumEvmAddress,
            chain: SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
            started_at: int | None,
            submission: SingleBlockchainAccountData[ChecksumEvmAddress] | None = None,
    ) -> bool | None:
        """Checks whether address is active in the given chain.
        Returns True if active, False if not and None if we couldn't query the chain.
        The submission is what the user added the address with, if they did. It is kept with
        a recoverable failure so that the retry can use it.
        """
        chain_manager = self.get_chain_manager(chain)
        try:
            if chain == SupportedBlockchain.AVALANCHE:
                avax_manager = cast('AvalancheManager', chain_manager)
                try:
                    # just check balance and nonce in avalanche
                    return (
                        avax_manager.w3.eth.get_transaction_count(address) != 0 or
                        avax_manager.get_avax_balance(address) != ZERO
                    )
                except (requests.exceptions.RequestException, Web3Exception) as e:
                    self._activity_check_failed(
                        address=address,
                        chain=chain,
                        error=RecoverableRemoteError(
                            f'Avalanche node query failed due to {e!s}',
                            cause=FailureCause.NETWORK,
                        ),
                        submission=submission,
                        started_at=started_at,
                    )
                    return None

            if chain == SupportedBlockchain.ZKSYNC_LITE:
                options = {'from': 'latest', 'limit': 1, 'direction': 'older'}
                try:
                    response = self.zksync_lite._query_api(
                        url=f'accounts/{address}/transactions',
                        options=options,
                    )
                except RemoteError as e:
                    self._activity_check_failed(
                        address=address,
                        chain=chain,
                        error=e,
                        submission=submission,
                        started_at=started_at,
                    )
                    return None

                return bool(response.get('list', None))  # falsy -> None or no transactions

            evm_manager = cast('EvmManager', chain_manager)
            try:
                chain_activity = evm_manager.node_inquirer.has_activity(
                    chain_id=chain.to_chain_id(),
                    account=address,
                )
                only_token_spam = (
                    chain_activity == HasChainActivity.TOKENS and
                    evm_manager.transactions.address_has_been_spammed(address=address)
                )
            except RemoteError as e:
                if chain != SupportedBlockchain.HYPERLIQUID:
                    raise

                # A positive Core result is enough, but if Core is inactive or also fails
                # the HyperEVM failure must not be mistaken for inactivity.
                if self._has_hyperliquid_core_activity(address, started_at, submission) is True:
                    return True

                self._activity_check_failed(
                    address=address,
                    chain=chain,
                    error=e,
                    submission=submission,
                    started_at=started_at,
                )
                return None

            if (
                chain == SupportedBlockchain.HYPERLIQUID and
                (only_token_spam or chain_activity == HasChainActivity.NONE)
            ):  # no HyperEVM activity. Check Hyperliquid Core too
                return self._has_hyperliquid_core_activity(address, started_at, submission)
        except RemoteError as e:
            self._activity_check_failed(
                address=address,
                chain=chain,
                error=e,
                submission=submission,
                started_at=started_at,
            )
            return None
        else:
            return not (only_token_spam or chain_activity == HasChainActivity.NONE)

    def _activity_check_failed(
            self,
            address: ChecksumEvmAddress,
            chain: SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE,
            error: RemoteError,
            started_at: int | None,
            submission: SingleBlockchainAccountData[ChecksumEvmAddress] | None = None,
    ) -> None:
        """Log a failed activity check and remember it if retrying soon can help.
        Only errors that are explicitly recoverable (rate limits, timeouts, 5xx) are remembered.
        Missing configuration, unsupported ranges, client errors and malformed responses
        won't go away by themselves so they wait for the next full detection.
        """
        log.error('%s when checking if %s is active at %s', error, address, chain)
        if isinstance(error, RecoverableRemoteError):
            self._activity_retries.record_failures(
                [(address, chain)], started_at=started_at, submission=submission,
            )

    def _has_hyperliquid_core_activity(
            self,
            address: ChecksumEvmAddress,
            started_at: int | None,
            submission: SingleBlockchainAccountData[ChecksumEvmAddress] | None = None,
    ) -> bool | None:
        """Check Hyperliquid Core activity. Returns None if the query failed."""
        try:
            return self.hyperliquid.api.has_core_activity(address=address)
        except RemoteError as e:
            self._activity_check_failed(
                address=address,
                chain=SupportedBlockchain.HYPERLIQUID,
                error=e,
                submission=submission,
                started_at=started_at,
            )
            return None

    def check_single_address_activity(
            self,
            address: ChecksumEvmAddress,
            chains: list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE],
            started_at: int | None,
            submission: SingleBlockchainAccountData[ChecksumEvmAddress] | None = None,
    ) -> tuple[list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE], list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE]]:
        """Checks whether address is active in the given chains.
        Returns a list of active chains and a list of chains where we couldn't query info

        The per-chain checks run concurrently: independent backends (per-chain RPC
        nodes) parallelize freely, while calls into shared upstreams (etherscan-v2's
        unified key) are gated by the per-client TokenBucket. This turns the wait
        from sum-of-chains into max-of-chains, which matters a lot when adding an
        account since the user is blocked on the result.
        """
        active_chains = []
        failed_to_query_chains: list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE] = []
        tasks = {
            chain: spawn(
                self._check_single_chain_activity,
                address, chain, started_at, submission,
            )
            for chain in chains
        }
        wait(list(tasks.values()))
        for chain, task in tasks.items():
            if (is_active := result_of(task)) is True:
                active_chains.append(chain)
            elif is_active is None:
                failed_to_query_chains.append(chain)

        return active_chains, failed_to_query_chains

    def track_evm_address(
            self,
            address: ChecksumEvmAddress,
            chains: list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE],
            is_retry: bool = False,
    ) -> tuple[list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE], list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE]]:
        """
        Track address for the chains provided. If the address is already tracked on a
        chain, skips this chain.
        Returns a list of chains where the address was added successfully and a list where we
        failed to check or add it.
        """
        added_chains, failed_chains = [], []
        for chain in chains:
            try:
                with self.database.user_write() as write_cursor:
                    if is_retry and not self._activity_retries.is_retry_pending((address, chain)):
                        continue  # removed while the activity request was in flight
                    self.modify_blockchain_accounts(
                        write_cursor=write_cursor,
                        blockchain=chain,
                        accounts=[address],
                        append_or_remove='append',
                    )
            except InputError:
                log.debug(f'Not adding {address} to {chain} since it already exists')
                failed_chains.append(chain)
                continue
            except RemoteError as e:
                log.error(f'Not adding {address} to {chain} due to {e!s}')
                failed_chains.append(chain)
                continue

            added_chains.append(chain)

        return added_chains, failed_chains

    def check_chains_and_add_accounts(
            self,
            account: ChecksumEvmAddress,
            chains: list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE],
            started_at: int | None,
            is_retry: bool = False,
            submission: SingleBlockchainAccountData[ChecksumEvmAddress] | None = None,
    ) -> tuple[
            list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]],
            list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]],
            bool,
    ]:
        """
        Accepts an account and a list of chains to check activity in. For each chain checks whether
        the account is active there and if it is, starts tracking it. Returns a tuple of:
        - a list of tuples (chain, account) for each chain where the account was added
        - a list of tuples (chain, account) for each chain where we failed to check the account
        - boolean being False if the account didn't have activity in any chain
        """
        active_chains, failed_to_query_chains = self.check_single_address_activity(
            address=account,
            chains=chains,
            submission=submission,
            started_at=started_at,
        )
        if len(active_chains) == 0:
            return [], [(chain, account) for chain in failed_to_query_chains], False

        new_tracked_chains, new_failed_chains = self.track_evm_address(
            account, active_chains, is_retry=is_retry,
        )
        failed_to_query_chains += new_failed_chains
        if len(new_tracked_chains) > 0:
            # AddressNotSupported doesn't raise because we have only EVM addresses
            DBAddressbook(self.database).maybe_make_entry_name_multichain(address=account)

        return (
            [(chain, account) for chain in new_tracked_chains],
            [(chain, account) for chain in failed_to_query_chains],
            True,
        )

    def add_accounts_to_all_evm(
            self,
            accounts: list[ChecksumEvmAddress],
            account_data: Mapping[ChecksumEvmAddress, SingleBlockchainAccountData[ChecksumEvmAddress]] | None = None,  # noqa: E501
    ) -> tuple[
            list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]],
            list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]],
            list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]],
            list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]],
            set[ChecksumEvmAddress],
    ]:
        """Adds each account for all evm chains.

        The account data is the label and tags the user submitted the accounts with. It is
        kept with the activity checks that fail recoverably, so that a delayed retry can add
        the account with them.

        Returns four lists and one set:
        - list of (chain, address) tuples for all newly added addresses.
        - list of (chain, address) tuples for all addresses already tracked.
        - list of (chain, address) tuples for all addresses that failed to be added.
        - list of (chain, address) tuples for all addresses that have no activity in their chain.
        - set of addresses that are contracts (for tagging purposes).

        May raise:
        - RemoteError if an external service such as etherscan is queried and there
        is a problem with its query.
        """
        # once, when the user submitted: a removal during the requests of an earlier account
        # of the batch must still count as happening after the start of this one's
        removal_generation = self._activity_retries.removal_generation
        added_accounts: list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]] = []
        failed_accounts: list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]] = []
        existed_accounts: list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]] = []
        no_activity_accounts: list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]] = []  # noqa: E501
        evm_contract_addresses: set[ChecksumEvmAddress] = set()
        accounts_by_chain = {
            chain: set(self.accounts.get(chain))
            for chain in SUPPORTED_EVM_EVMLIKE_CHAINS
        }

        for account in accounts:
            chains_to_check = []
            for chain in SUPPORTED_EVM_EVMLIKE_CHAINS:
                if account in accounts_by_chain[chain]:
                    existed_accounts.append((chain, account))
                else:
                    chains_to_check.append(chain)

            chains_with_valid_addresses = list(chains_to_check)
            contract_tasks = [
                spawn(self.get_chain_manager(chain).node_inquirer.is_contract, address=account)
                for chain in chains_to_check
                if chain in EVM_CHAINS_WITH_TRANSACTIONS
            ]
            wait(contract_tasks)
            if any(result_of(task) for task in contract_tasks):
                evm_contract_addresses.add(account)

            new_accounts, new_failed_accounts, had_activity = self.check_chains_and_add_accounts(
                account=account,
                chains=chains_with_valid_addresses,
                # explicitly submitted, so recorded as such from the very first failure
                submission=(account_data or {}).get(account) or SingleBlockchainAccountData(address=account),  # noqa: E501
                started_at=removal_generation,
            )

            failed_accounts += new_failed_accounts
            if had_activity is True:
                added_accounts += new_accounts
            elif had_activity is False and len(chains_with_valid_addresses) != 0:
                no_activity_accounts += [  # a failed check doesn't mean there is no activity
                    (chain, account) for chain in chains_with_valid_addresses
                    if (chain, account) not in new_failed_accounts
                ]

        return (
            added_accounts,
            existed_accounts,
            failed_accounts,
            no_activity_accounts,
            evm_contract_addresses,
        )

    def detect_evm_accounts(
            self,
            progress_handler: ProgressUpdater | None = None,
            chains: list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE] | None = None,
    ) -> list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]]:
        """
        Detects user's EVM accounts on different chains and adds them to the tracked accounts.
        If chains is given then detection only happens for those given chains.
        Otherwise for all evm chains.

        1. Iterates through already added addresses
        2. For each address verify that is an EOA or a safe and check which chains it's already in
        3. Get the rest of the chains, and check activity. If active in any of them it tracks the
        address for that chain.

        Returns a list of tuples of (chain, address) for the freshly detected accounts.
        """
        current_accounts: dict[ChecksumEvmAddress, list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE]] = defaultdict(list)  # noqa: E501
        chain: SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE
        for chain in SUPPORTED_EVM_EVMLIKE_CHAINS:
            chain_accounts = self.accounts.get(chain)
            for account in chain_accounts:
                current_accounts[account].append(chain)

        all_evm_chains = set(SUPPORTED_EVM_EVMLIKE_CHAINS) if chains is None else set(chains)
        added_accounts: list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]] = []
        # Retire pending checks only after the full pass completes, keeping them durable
        # while requests are in flight. Untracked submitted addresses are not rechecked.
        with self._activity_retries.rechecking([
            (account, chain)
            for account, account_chains in current_accounts.items()
            for chain in all_evm_chains - set(account_chains)
        ]):
            for account, account_chains in current_accounts.items():
                if progress_handler is not None:
                    progress_handler.new_step(f'Checking {account} EVM chain activity')

                chains_to_check = list(all_evm_chains - set(account_chains))
                if len(chains_to_check) == 0:
                    continue

                new_added_accounts, _, _ = self.check_chains_and_add_accounts(
                    account=account,
                    chains=chains_to_check,
                    started_at=None,
                )
                added_accounts += new_added_accounts

            if progress_handler is not None:
                progress_handler.new_step('Potentially write migrated addresses to the DB')

            self._save_detected_accounts(added_accounts)
            with self.database.user_write() as cursor:
                cursor.execute(  # remember last time evm addresses were detected
                    'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                    (DBCacheStatic.LAST_EVM_ACCOUNTS_DETECT_TS.value, str(ts_now())),
                )

        return added_accounts

    def should_retry_activity_checks(self) -> bool:
        """Whether there are failed activity checks whose retry is due"""
        return self._activity_retries.is_due()

    def retry_failed_activity_checks(self) -> list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]]:  # noqa: E501
        """Recheck only the (address, chain) pairs whose activity check failed with a
        recoverable error during a previous detection, and start tracking the active ones.

        Returns a list of tuples of (chain, address) for the freshly detected accounts.
        """
        added_accounts: list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]] = []
        with self._activity_retries.rechecking() as pending:
            tracked = {
                account
                for chain in SUPPORTED_EVM_EVMLIKE_CHAINS
                for account in self.accounts.get(chain)
            }
            chains_by_address: defaultdict[ChecksumEvmAddress, list[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE]] = defaultdict(list)  # noqa: E501
            allowed_chains = set(self.database.get_chains_to_detect_evm_accounts())
            for (address, chain), submitted in pending.items():
                if (
                    # explicit submissions check every chain, so the detection exclusions
                    # only apply to autodetected checks (the user may have excluded the chain
                    # since it failed)
                    (submitted or (chain in allowed_chains and address in tracked)) and
                    address not in self.accounts.get(chain)
                ):
                    chains_by_address[address].append(chain)

            for address, chains in chains_by_address.items():
                new_added_accounts, _, _ = self.check_chains_and_add_accounts(
                    account=address,
                    chains=chains,
                    is_retry=True,
                    started_at=None,
                )
                added_accounts += new_added_accounts

            self._save_detected_accounts(added_accounts)
        return added_accounts

    def _save_detected_accounts(
            self,
            added_accounts: list[tuple[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, ChecksumEvmAddress]],
    ) -> None:
        """Write the freshly detected accounts to the DB and notify the frontend"""
        with self.database.user_write() as write_cursor:
            # Removal may have happened after tracking but before this write.
            added_accounts[:] = [
                (chain, address) for chain, address in added_accounts
                if address in self.accounts.get(chain)
            ]
            existing_tags = {
                tag.lower(): tag for tag in self.database.get_tags(write_cursor)
            }
            account_data = []
            batch_chains = {(chain, address) for chain, address in added_accounts}
            for chain, address in added_accounts:
                # The submission only matters if this is what first starts tracking the address.
                # Otherwise it was applied when the address was added, and tag mappings are per
                # address, so applying it again would undo the user's later edits.
                submission = None if any(
                    (other, address) not in batch_chains and address in self.accounts.get(other)
                    for other in SUPPORTED_EVM_EVMLIKE_CHAINS
                ) else self._activity_retries.get_submission(address)
                account_data.append(BlockchainAccountData(
                    chain=chain,
                    address=address,
                    label=None if submission is None else submission.label,
                    # tags deleted since the submission can't be mapped anymore
                    tags=None if submission is None or submission.tags is None else [
                        existing_tags[tag.lower()]
                        for tag in submission.tags if tag.lower() in existing_tags
                    ],
                ))
            self.database.add_blockchain_accounts(
                write_cursor=write_cursor,
                account_data=account_data,
            )

        self.msg_aggregator.add_message(
            message_type=WSMessageType.EVMLIKE_ACCOUNTS_DETECTION,
            data=[
                {'chain': chain.serialize(), 'address': address}
                for chain, address in added_accounts
            ],
        )

    def iterate_chain_managers_with_nodes(self) -> Iterator[ChainManagerWithNodesMixin]:
        """Iterate the supported evm chain managers"""
        for blockchain in CHAINS_WITH_NODES:
            yield self.get_chain_manager(blockchain)  # type: ignore[misc]  # will be a chain manager with nodes

    def flush_eth2_cache(self) -> None:
        """Flush cache for logic related to validators. We do this after modifying the list of
        validators since it affects the balances and stats"""
        self.flush_cache('get_eth2_staking_details')
        self.flush_cache('query_eth2_balances')
        with self.database.user_write() as write_cursor:
            self.database.delete_blockchain_balances_cache(
                write_cursor=write_cursor,
                blockchain=SupportedBlockchain.ETHEREUM_BEACONCHAIN,
            )
            self.database.delete_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
                blockchain=SupportedBlockchain.ETHEREUM_BEACONCHAIN.serialize(),
            )

    def get_all_counterparties(self) -> set[CounterpartyDetails]:
        """
        Obtain the set of unique counterparties from the decoders across
        all EVM chains and Solana, including misc entries defined per decoder.
        """
        return reduce(
            operator.or_,
            [
                self.get_chain_manager(chain).transactions_decoder.get_all_counterparties()  # type: ignore[attr-defined]
                for chain in CHAINS_WITH_TRANSACTION_DECODERS
            ],
        )
