import type { SupportedCurrency } from '@/modules/assets/amount-display/currencies';
import { type MessageKey, msg } from '@/message-key';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';
import { defaultAccountingSettings } from '@/modules/settings/factories';
import { type AccountingSettings, CostBasisMethod } from '@/modules/settings/types/user-settings';

export interface PnlPreset {
  country: string;
  currency: SupportedCurrency;
  name: MessageKey;
  description: MessageKey;
  settings: Partial<AccountingSettings> & Pick<AccountingSettings, 'costBasisMethod'>;
}

const YEAR_IN_SECONDS = 365 * SECONDS_PER_DAY;

const taxableTrades = {
  includeCrypto2crypto: true,
  includeFeesInCostBasis: true,
};

/**
 * The pooled methods enforce their own wallet and holding-period rules. Leave the user's
 * inactive preferences intact when applying just the preset.
 */
export const PNL_PRESETS: readonly PnlPreset[] = [
  {
    country: 'ca',
    currency: 'CAD',
    description: msg.$t('history.pnl.presets.canada'),
    name: msg.$t('account_settings.cost_basis_method_settings.canada.name'),
    settings: { ...taxableTrades, costBasisMethod: CostBasisMethod.CANADA },
  },
  {
    country: 'fr',
    currency: 'EUR',
    description: msg.$t('history.pnl.presets.france'),
    name: msg.$t('account_settings.cost_basis_method_settings.france'),
    settings: { costBasisMethod: CostBasisMethod.FRANCE },
  },
  {
    country: 'de',
    currency: 'EUR',
    description: msg.$t('history.pnl.presets.germany'),
    name: msg.$t('history.pnl.presets.germany_name'),
    settings: {
      ...taxableTrades,
      costBasisMethod: CostBasisMethod.FIFO,
      holdingPeriodEnabled: false,
      taxfreeAfterPeriod: YEAR_IN_SECONDS,
      walletBasedCostTracking: true,
    },
  },
  {
    country: 'gb',
    currency: 'GBP',
    description: msg.$t('history.pnl.presets.uk'),
    name: msg.$t('history.pnl.presets.united_kingdom'),
    settings: { ...taxableTrades, costBasisMethod: CostBasisMethod.UK },
  },
  {
    country: 'us',
    currency: 'USD',
    description: msg.$t('history.pnl.presets.us'),
    name: msg.$t('history.pnl.presets.united_states'),
    settings: {
      ...taxableTrades,
      costBasisMethod: CostBasisMethod.FIFO,
      holdingPeriodEnabled: true,
      holdingPeriodLength: 1,
      holdingPeriodUnit: 'years',
      taxfreeAfterPeriod: -1,
      walletBasedCostTracking: true,
    },
  },
];

/** The backend defaults for staking, fees and the tax-free period differ from the pre-login placeholders. */
export function presetSettings(preset: PnlPreset, reset: boolean): Partial<AccountingSettings> {
  if (!reset)
    return preset.settings;

  return {
    ...defaultAccountingSettings(),
    ethStakingTaxableAfterWithdrawalEnabled: true,
    includeFeesInCostBasis: true,
    taxfreeAfterPeriod: YEAR_IN_SECONDS,
    ...preset.settings,
  };
}
