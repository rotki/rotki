import { NumericString } from '@rotki/common';
import { z } from 'zod';
import { AddressNamePriorityEnum } from '@/modules/accounts/address-book/types/address-name-priorities';
import { useCurrencies } from '@/modules/assets/amount-display/currencies';
import { Exchange, KrakenAccountType } from '@/modules/balances/types/exchanges';
import { Constraints } from '@/modules/core/common/constraints';
import { Defaults } from '@/modules/core/common/defaults';
import { ModuleEnum } from '@/modules/core/common/modules';
import { EvmIndexerEnum } from '@/modules/settings/types/evm-indexer';
import { parseFrontendSettings } from '@/modules/settings/types/frontend-settings';
import { McpPrivacyModeEnum } from '@/modules/settings/types/mcp';
import { NftMediaPolicyEnum } from '@/modules/settings/types/nft-media';
import { PriceOracleEnum } from '@/modules/settings/types/price-oracle';

export const OtherSettings = z.object({
  // Absent from the PUT /settings response, since the blob has its own resource
  frontendSettings: z.record(z.string(), z.unknown()).transform(parseFrontendSettings).optional(),
  havePremium: z.boolean(),
  krakenAccountType: KrakenAccountType.optional(),
  premiumShouldSync: z.boolean(),
});

export type OtherSettings = z.infer<typeof OtherSettings>;

export const SuppressibleMissingKeyService = {
  BEACONCHAIN: 'beaconchain',
  BLOCKSCOUT: 'blockscout',
  ETHERSCAN: 'etherscan',
  HELIUS: 'helius',
  OPENSEA: 'opensea',
  THEGRAPH: 'thegraph',
} as const;

export const SuppressibleMissingKeyServiceEnum = z.enum([
  SuppressibleMissingKeyService.BEACONCHAIN,
  SuppressibleMissingKeyService.BLOCKSCOUT,
  SuppressibleMissingKeyService.ETHERSCAN,
  SuppressibleMissingKeyService.HELIUS,
  SuppressibleMissingKeyService.OPENSEA,
  SuppressibleMissingKeyService.THEGRAPH,
]);

export type SuppressibleMissingKeyService = z.infer<typeof SuppressibleMissingKeyServiceEnum>;

export const SUPPRESSIBLE_SERVICES: SuppressibleMissingKeyService[] = Object.values(SuppressibleMissingKeyService);

const GeneralSettings = z.object({
  activeModules: z.array(ModuleEnum),
  addressNamePriority: z.array(AddressNamePriorityEnum),
  askUserUponSizeDiscrepancy: z.boolean(),
  assetMovementAmountTolerance: z.string().default(Defaults.ASSET_MOVEMENT_AMOUNT_TOLERANCE),
  assetMovementTimeRange: z.number().int().min(1).default(Defaults.ASSET_MOVEMENT_TIME_RANGE),
  bridgeMatchAmountTolerance: z.string().default(Defaults.BRIDGE_MATCH_AMOUNT_TOLERANCE),
  bridgeMatchTimeRange: z.number().int().min(1).default(Defaults.BRIDGE_MATCH_TIME_RANGE),
  autoCreateCalendarReminders: z.boolean(),
  autoCreateProfitEvents: z.boolean(),
  autoDeleteCalendarEntries: z.boolean(),
  autoDetectTokens: z.boolean(),
  balanceSaveFrequency: z.preprocess(
    balanceSaveFrequency => Math.min(Number.parseInt(String(balanceSaveFrequency)), Constraints.MAX_HOURS_DELAY),
    z.number().int().max(Constraints.MAX_HOURS_DELAY),
  ),
  beaconRpcEndpoint: z.string(),
  btcDerivationGapLimit: z.number(),
  btcMempoolApi: z.string(),
  connectTimeout: z.number().min(1),
  csvExportDelimiter: z.string().max(1),
  currentPriceOracles: z.array(PriceOracleEnum),
  dateDisplayFormat: z.string(),
  defaultEvmIndexerOrder: z.array(EvmIndexerEnum),
  disabledChainQueries: z.record(z.string(), z.array(z.string())).default({}),
  displayDateInLocaltime: z.boolean(),
  dotRpcEndpoint: z.string(),
  evmchainsToSkipDetection: z.array(z.string()),
  evmIndexersOrder: z.record(z.string(), z.array(EvmIndexerEnum)),
  historicalPriceOracles: z.array(PriceOracleEnum),
  inferZeroTimedBalances: z.boolean(),
  internalTxConflictRepullFrequency: z.number().int().min(30).default(Defaults.DEFAULT_INTERNAL_TX_CONFLICT_REPULL_FREQUENCY),
  internalTxsToRepull: z.number().int().min(1).default(Defaults.DEFAULT_INTERNAL_TXS_TO_REPULL),
  ipfsGateway: z.string(),
  ksmRpcEndpoint: z.string(),
  mainCurrency: z.string().transform((currency) => {
    const { findCurrency } = useCurrencies();
    return findCurrency(currency);
  }),
  mcpPrivacyMode: McpPrivacyModeEnum.default('balanced'),
  nftMediaPolicy: NftMediaPolicyEnum,
  nftMediaWhitelist: z.array(z.string()),
  /** The identifiers of the exchange connections that are not synced. */
  nonSyncingExchanges: z.array(z.string()),
  oraclePenaltyDuration: z.number().min(1),
  oraclePenaltyThresholdCount: z.number().min(1),
  queryRetryLimit: z.number().min(1),
  readTimeout: z.number().min(1),
  ssfGraphMultiplier: z.number().default(0),
  submitUsageAnalytics: z.boolean(),
  suppressMissingKeyMsgServices: z.array(SuppressibleMissingKeyServiceEnum),
  treatEth2AsEth: z.boolean(),
  uiFloatingPrecision: z.number(),
});

export type GeneralSettings = z.infer<typeof GeneralSettings>;

export enum CostBasisMethod {
  FIFO = 'fifo',
  LIFO = 'lifo',
  HIFO = 'hifo',
  ACB = 'acb',
}

const CostBasisMethodEnum = z.enum(CostBasisMethod);

export const LiquidityPoolProfitCalculationMethod = {
  HYBRID: 'hybrid',
  TOKEN: 'token',
  VALUE: 'value',
} as const;

export type LiquidityPoolProfitCalculationMethod =
  typeof LiquidityPoolProfitCalculationMethod[keyof typeof LiquidityPoolProfitCalculationMethod];

export const LiquidityPoolProfitCalculationMethodEnum = z.enum([
  LiquidityPoolProfitCalculationMethod.VALUE,
  LiquidityPoolProfitCalculationMethod.TOKEN,
  LiquidityPoolProfitCalculationMethod.HYBRID,
]);

export const BaseAccountingSettings = z.object({
  calculatePastCostBasis: z.boolean(),
  costBasisMethod: CostBasisMethodEnum.nullish(),
  ethStakingTaxableAfterWithdrawalEnabled: z.boolean().nullish(),
  includeCrypto2crypto: z.boolean(),
  includeFeesInCostBasis: z.boolean().nullish(),
  lpProfitCalculationMethod: LiquidityPoolProfitCalculationMethodEnum.nullish(),
  useAssetCollectionsInCostBasis: z.boolean().nullish(),
  includeGasCosts: z.boolean(),
  profitCurrency: z.string().nullish(),
  taxfreeAfterPeriod: z.number().nullish(),
  walletBasedCostTracking: z.boolean().optional(),
});

export type BaseAccountingSettings = z.infer<typeof BaseAccountingSettings>;

const AccountingSettings = z.object({
  ...BaseAccountingSettings.shape,
  annualCloseEnabled: z.boolean().default(false),
  costBasisMethod: CostBasisMethodEnum.default(CostBasisMethod.FIFO),
  lpProfitCalculationMethod: LiquidityPoolProfitCalculationMethodEnum.default(LiquidityPoolProfitCalculationMethod.VALUE),
  negativeBalanceDustThreshold: z.string().default(Defaults.NEGATIVE_BALANCE_DUST_THRESHOLD),
  pnlCsvHaveSummary: z.boolean(),
  pnlCsvWithFormulas: z.boolean(),
  walletBasedCostTracking: z.boolean().default(false),
});

export type AccountingSettings = z.infer<typeof AccountingSettings>;

const Settings = z.object({
  ...GeneralSettings.shape,
  ...AccountingSettings.shape,
  ...OtherSettings.shape,
});

export type SettingsUpdate = Partial<Omit<z.infer<typeof Settings>, 'mainCurrency'> & { mainCurrency: string }>;

const BaseData = z.object({
  lastBalanceSave: z.number(),
  lastDataUploadTs: z.number(),
  lastWriteTs: z.number(),
  version: z.number(),
});

type BaseData = z.infer<typeof BaseData>;

const UserSettings = z.object({
  ...BaseData.shape,
  ...Settings.shape,
});

type UserSettings = z.infer<typeof UserSettings>;

function getAccountingSettings(settings: UserSettings): AccountingSettings {
  return {
    annualCloseEnabled: settings.annualCloseEnabled,
    calculatePastCostBasis: settings.calculatePastCostBasis,
    costBasisMethod: settings.costBasisMethod,
    ethStakingTaxableAfterWithdrawalEnabled: settings.ethStakingTaxableAfterWithdrawalEnabled,
    includeCrypto2crypto: settings.includeCrypto2crypto,
    includeFeesInCostBasis: settings.includeFeesInCostBasis,
    includeGasCosts: settings.includeGasCosts,
    lpProfitCalculationMethod: settings.lpProfitCalculationMethod,
    negativeBalanceDustThreshold: settings.negativeBalanceDustThreshold,
    pnlCsvHaveSummary: settings.pnlCsvHaveSummary,
    pnlCsvWithFormulas: settings.pnlCsvWithFormulas,
    taxfreeAfterPeriod: settings.taxfreeAfterPeriod,
    useAssetCollectionsInCostBasis: settings.useAssetCollectionsInCostBasis,
    walletBasedCostTracking: settings.walletBasedCostTracking,
  };
}

function getGeneralSettings(settings: UserSettings): GeneralSettings {
  return {
    activeModules: settings.activeModules,
    addressNamePriority: settings.addressNamePriority,
    askUserUponSizeDiscrepancy: settings.askUserUponSizeDiscrepancy,
    assetMovementAmountTolerance: settings.assetMovementAmountTolerance,
    assetMovementTimeRange: settings.assetMovementTimeRange,
    bridgeMatchAmountTolerance: settings.bridgeMatchAmountTolerance,
    bridgeMatchTimeRange: settings.bridgeMatchTimeRange,
    autoCreateCalendarReminders: settings.autoCreateCalendarReminders,
    autoCreateProfitEvents: settings.autoCreateProfitEvents,
    autoDeleteCalendarEntries: settings.autoDeleteCalendarEntries,
    autoDetectTokens: settings.autoDetectTokens,
    balanceSaveFrequency: settings.balanceSaveFrequency,
    beaconRpcEndpoint: settings.beaconRpcEndpoint,
    btcDerivationGapLimit: settings.btcDerivationGapLimit,
    btcMempoolApi: settings.btcMempoolApi,
    connectTimeout: settings.connectTimeout,
    csvExportDelimiter: settings.csvExportDelimiter,
    currentPriceOracles: settings.currentPriceOracles,
    dateDisplayFormat: settings.dateDisplayFormat,
    defaultEvmIndexerOrder: settings.defaultEvmIndexerOrder,
    disabledChainQueries: settings.disabledChainQueries,
    displayDateInLocaltime: settings.displayDateInLocaltime,
    dotRpcEndpoint: settings.dotRpcEndpoint,
    evmchainsToSkipDetection: settings.evmchainsToSkipDetection,
    evmIndexersOrder: settings.evmIndexersOrder,
    historicalPriceOracles: settings.historicalPriceOracles,
    inferZeroTimedBalances: settings.inferZeroTimedBalances,
    internalTxConflictRepullFrequency: settings.internalTxConflictRepullFrequency,
    internalTxsToRepull: settings.internalTxsToRepull,
    ipfsGateway: settings.ipfsGateway,
    ksmRpcEndpoint: settings.ksmRpcEndpoint,
    mainCurrency: settings.mainCurrency,
    mcpPrivacyMode: settings.mcpPrivacyMode,
    nftMediaPolicy: settings.nftMediaPolicy,
    nftMediaWhitelist: settings.nftMediaWhitelist,
    nonSyncingExchanges: settings.nonSyncingExchanges,
    oraclePenaltyDuration: settings.oraclePenaltyDuration,
    oraclePenaltyThresholdCount: settings.oraclePenaltyThresholdCount,
    queryRetryLimit: settings.queryRetryLimit,
    readTimeout: settings.readTimeout,
    ssfGraphMultiplier: settings.ssfGraphMultiplier,
    submitUsageAnalytics: settings.submitUsageAnalytics,
    suppressMissingKeyMsgServices: settings.suppressMissingKeyMsgServices,
    treatEth2AsEth: settings.treatEth2AsEth,
    uiFloatingPrecision: settings.uiFloatingPrecision,
  };
}

function getOtherSettings(settings: UserSettings): OtherSettings {
  return {
    frontendSettings: settings.frontendSettings,
    havePremium: settings.havePremium,
    krakenAccountType: settings.krakenAccountType,
    premiumShouldSync: settings.premiumShouldSync,
  };
}

function getData(settings: UserSettings): BaseData {
  return {
    lastBalanceSave: settings.lastBalanceSave,
    lastDataUploadTs: settings.lastDataUploadTs,
    lastWriteTs: settings.lastWriteTs,
    version: settings.version,
  };
}

export const UserSettingsModel = UserSettings.transform(settings => ({
  accounting: getAccountingSettings(settings),
  data: getData(settings),
  general: getGeneralSettings(settings),
  other: getOtherSettings(settings),
}));

export type UserSettingsModel = z.infer<typeof UserSettingsModel>;

export const UserAccount = z.object({
  exchanges: z.array(Exchange),
  settings: UserSettingsModel,
});

export type UserAccount = z.infer<typeof UserAccount>;

export const ExchangeRates = z.record(z.string(), NumericString);

export type ExchangeRates = z.infer<typeof ExchangeRates>;
