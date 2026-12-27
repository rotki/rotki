import type { Currency } from '@/modules/assets/amount-display/currencies';
import { Defaults } from '@/modules/core/common/defaults';
import { McpPrivacyMode } from '@/modules/settings/types/mcp';
import { NftMediaPolicy } from '@/modules/settings/types/nft-media';
import {
  type AccountingSettings,
  CostBasisMethod,
  type GeneralSettings,
  LiquidityPoolProfitCalculationMethod,
} from '@/modules/settings/types/user-settings';

export function defaultGeneralSettings(mainCurrency: Currency): GeneralSettings {
  return {
    activeModules: [],
    addressNamePriority: [],
    askUserUponSizeDiscrepancy: true,
    assetMovementAmountTolerance: Defaults.ASSET_MOVEMENT_AMOUNT_TOLERANCE,
    assetMovementTimeRange: Defaults.ASSET_MOVEMENT_TIME_RANGE,
    bridgeMatchAmountTolerance: Defaults.BRIDGE_MATCH_AMOUNT_TOLERANCE,
    bridgeMatchTimeRange: Defaults.BRIDGE_MATCH_TIME_RANGE,
    autoCreateCalendarReminders: true,
    autoCreateProfitEvents: false,
    autoDeleteCalendarEntries: true,
    autoDetectTokens: true,
    balanceSaveFrequency: Defaults.BALANCE_SAVE_FREQUENCY,
    beaconRpcEndpoint: Defaults.BEACON_RPC_ENDPOINT,
    btcDerivationGapLimit: Defaults.BTC_DERIVATION_GAP_LIMIT,
    btcMempoolApi: Defaults.BTC_MEMPOOL_API,
    connectTimeout: Defaults.DEFAULT_CONNECT_TIMEOUT,
    csvExportDelimiter: Defaults.DEFAULT_CSV_EXPORT_DELIMITER,
    currentPriceOracles: [],
    dateDisplayFormat: Defaults.DEFAULT_DATE_DISPLAY_FORMAT,
    defaultEvmIndexerOrder: [],
    disabledChainQueries: {},
    displayDateInLocaltime: Defaults.DISPLAY_DATE_IN_LOCALTIME,
    dotRpcEndpoint: Defaults.DOT_RPC_ENDPOINT,
    evmchainsToSkipDetection: [],
    evmIndexersOrder: {},
    historicalPriceOracles: [],
    inferZeroTimedBalances: false,
    internalTxConflictRepullFrequency: Defaults.DEFAULT_INTERNAL_TX_CONFLICT_REPULL_FREQUENCY,
    internalTxsToRepull: Defaults.DEFAULT_INTERNAL_TXS_TO_REPULL,
    ipfsGateway: '',
    ksmRpcEndpoint: Defaults.KSM_RPC_ENDPOINT,
    mainCurrency,
    mcpPrivacyMode: McpPrivacyMode.BALANCED,
    nftMediaPolicy: NftMediaPolicy.WHITELISTED,
    nftMediaWhitelist: [],
    nonSyncingExchanges: [],
    oraclePenaltyDuration: Defaults.DEFAULT_ORACLE_PENALTY_DURATION,
    oraclePenaltyThresholdCount: Defaults.DEFAULT_ORACLE_PENALTY_THRESHOLD_COUNT,
    queryRetryLimit: Defaults.DEFAULT_QUERY_RETRY_LIMIT,
    readTimeout: Defaults.DEFAULT_READ_TIMEOUT,
    ssfGraphMultiplier: 0,
    submitUsageAnalytics: Defaults.ANONYMOUS_USAGE_ANALYTICS,
    suppressMissingKeyMsgServices: [],
    treatEth2AsEth: false,
    uiFloatingPrecision: Defaults.FLOATING_PRECISION,
  };
}

export function defaultAccountingSettings(): AccountingSettings {
  return {
    annualCloseEnabled: false,
    calculatePastCostBasis: true,
    costBasisMethod: CostBasisMethod.FIFO,
    ethStakingTaxableAfterWithdrawalEnabled: false,
    includeCrypto2crypto: true,
    includeFeesInCostBasis: false,
    includeGasCosts: true,
    lpProfitCalculationMethod: LiquidityPoolProfitCalculationMethod.VALUE,
    negativeBalanceDustThreshold: Defaults.NEGATIVE_BALANCE_DUST_THRESHOLD,
    pnlCsvHaveSummary: false,
    pnlCsvWithFormulas: true,
    taxfreeAfterPeriod: null,
    useAssetCollectionsInCostBasis: true,
    walletBasedCostTracking: false,
  };
}
