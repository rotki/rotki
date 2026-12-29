import { msg } from '@/message-key';
import { SettingsCategoryIds, SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import { accounting, type RegistryEntry } from '@/modules/settings/settings-channels';

/**
 * The `accounting` channel's registry slice: settings persisted on the backend `AccountingSettings`.
 * Each setting is a row of its own under the corresponding accounting section, titled by its
 * short name and found by its longer switch label too.
 */
export const accountingRegistry = {
  annualCloseEnabled: accounting('annualCloseEnabled', {
    anchor: SettingsHighlightIds.ANNUAL_CLOSE,
    search: {
      category: SettingsCategoryIds.ANNUAL_CLOSE,
      keywords: [msg.$t('accounting_settings.annual_close.keywords')],
      titleKey: msg.$t('accounting_settings.annual_close.title'),
    },
  }),
  costBasisMethod: accounting('costBasisMethod', {
    anchor: SettingsHighlightIds.COST_BASIS_METHOD,
    search: {
      category: SettingsCategoryIds.COST_BASIS,
      titleKey: msg.$t('accounting_settings.trade.titles.cost_basis_method'),
    },
  }),
  ethStakingTaxableAfterWithdrawalEnabled: accounting('ethStakingTaxableAfterWithdrawalEnabled', {
    anchor: SettingsHighlightIds.ETH_STAKING_TAXABLE,
    search: {
      category: SettingsCategoryIds.TAXES,
      keywords: [msg.$t('accounting_settings.trade.labels.eth_staking_taxable_after_withdrawal_enabled')],
      titleKey: msg.$t('accounting_settings.trade.titles.eth_staking_taxable_after_withdrawal_enabled'),
    },
  }),
  holdingPeriodEnabled: accounting('holdingPeriodEnabled', {
    anchor: SettingsHighlightIds.HOLDING_PERIOD,
    search: {
      category: SettingsCategoryIds.TAXES,
      keywords: [msg.$t('accounting_settings.trade.holding_period.toggle')],
      titleKey: msg.$t('accounting_settings.trade.holding_period.title'),
    },
  }),
  holdingPeriodLength: accounting('holdingPeriodLength', { anchor: SettingsHighlightIds.HOLDING_PERIOD }),
  holdingPeriodUnit: accounting('holdingPeriodUnit', { anchor: SettingsHighlightIds.HOLDING_PERIOD }),
  includeCrypto2crypto: accounting('includeCrypto2crypto', {
    anchor: SettingsHighlightIds.CRYPTO_TO_CRYPTO,
    search: {
      category: SettingsCategoryIds.TAXES,
      keywords: [msg.$t('accounting_settings.trade.labels.include_crypto2crypto')],
      titleKey: msg.$t('accounting_settings.trade.titles.include_crypto2crypto'),
    },
  }),
  includeFeesInCostBasis: accounting('includeFeesInCostBasis', {
    anchor: SettingsHighlightIds.COST_BASIS_FEES,
    search: {
      category: SettingsCategoryIds.COST_BASIS,
      keywords: [msg.$t('accounting_settings.trade.labels.include_fees_in_cost_basis')],
      titleKey: msg.$t('accounting_settings.trade.titles.include_fees_in_cost_basis'),
    },
  }),
  includeGasCosts: accounting('includeGasCosts', {
    anchor: SettingsHighlightIds.GAS_COSTS,
    search: {
      category: SettingsCategoryIds.TAXES,
      keywords: [msg.$t('accounting_settings.trade.labels.include_gas_costs')],
      titleKey: msg.$t('accounting_settings.trade.titles.include_gas_costs'),
    },
  }),
  lpProfitCalculationMethod: accounting('lpProfitCalculationMethod', {
    anchor: SettingsHighlightIds.LP_PROFIT_METHOD,
    search: {
      category: SettingsCategoryIds.COST_BASIS,
      keywords: [msg.$t('accounting_settings.trade.labels.lp_profit_calculation_method')],
      titleKey: msg.$t('accounting_settings.trade.titles.lp_profit_calculation_method'),
    },
  }),
  negativeBalanceDustThreshold: accounting('negativeBalanceDustThreshold', {
    anchor: SettingsHighlightIds.NEGATIVE_BALANCE_DUST_THRESHOLD,
    search: {
      category: SettingsCategoryIds.COST_BASIS,
      keywords: [msg.$t('accounting_settings.trade.labels.negative_balance_dust_threshold')],
      titleKey: msg.$t('accounting_settings.trade.titles.negative_balance_dust_threshold'),
    },
  }),
  taxfreeAfterPeriod: accounting('taxfreeAfterPeriod', {
    anchor: SettingsHighlightIds.TAX_FREE_PERIOD,
    search: {
      category: SettingsCategoryIds.TAXES,
      keywords: [msg.$t('accounting_settings.trade.labels.tax_free')],
      titleKey: msg.$t('accounting_settings.trade.titles.tax_free'),
    },
  }),
  walletBasedCostTracking: accounting('walletBasedCostTracking', {
    anchor: SettingsHighlightIds.WALLET_BASED_COST_TRACKING,
    search: {
      category: SettingsCategoryIds.COST_BASIS,
      keywords: [msg.$t('accounting_settings.trade.labels.wallet_based_cost_tracking')],
      titleKey: msg.$t('accounting_settings.trade.titles.wallet_based_cost_tracking'),
    },
  }),
} satisfies Record<string, RegistryEntry>;
