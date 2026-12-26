<script setup lang="ts">
import type { BaseAccountingSettings } from '@/modules/settings/types/user-settings';
import { BigNumber } from '@rotki/common';
import { RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, useId } from 'vue';
import { useI18n } from 'vue-i18n';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';
import { useCostBasisMethod, useLiquidityPoolProfitMethod } from '@/modules/reports/use-reports';

export type DisplayableAccountingSettings = Omit<BaseAccountingSettings, 'calculatePastCostBasis'> & {
  calculatePastCostBasis?: boolean;
  negativeBalanceDustThreshold?: BigNumber | string;
  treatEth2AsEth?: boolean;
};

interface SettingDisplayItem {
  data: boolean | string;
  key: string;
  label: string;
}

const {
  accountingSettings,
  collapsible = false,
  testIdPrefix,
} = defineProps<{
  accountingSettings: DisplayableAccountingSettings;
  /** Starts as one line with the settings that shape the figures most, opened on click. */
  collapsible?: boolean;
  testIdPrefix?: string;
}>();

const { t } = useI18n({ useScope: 'global' });
const { costBasisMethodData } = useCostBasisMethod();
const { liquidityPoolProfitMethodData } = useLiquidityPoolProfitMethod();

const detailsId = useId();
const expanded = ref<boolean>(false);

function formatTaxfreeValue(): boolean | string {
  const period = accountingSettings.taxfreeAfterPeriod;
  if (!period || period <= 0)
    return false;

  return t('account_settings_display.days', { days: Math.round(period / SECONDS_PER_DAY) });
}

function formatDustThreshold(value: BigNumber | string): string {
  const parsed = BigNumber.isBigNumber(value) ? value : BigNumber(value);
  if (!parsed.isFinite())
    return String(value);
  if (parsed.isZero())
    return t('account_settings_display.disabled');

  return parsed.toString();
}

const costBasisMethodLabel = computed<string | null>(() => {
  const method = accountingSettings.costBasisMethod;
  if (!method)
    return null;

  const match = get(costBasisMethodData).find(item => item.identifier === method);
  return match ? `${match.identifier.toUpperCase()} (${match.label})` : null;
});

const liquidityPoolProfitMethodLabel = computed<string | undefined>(() =>
  get(liquidityPoolProfitMethodData).find(item => item.identifier === accountingSettings.lpProfitCalculationMethod)?.label);

const costBasisItems = computed<SettingDisplayItem[]>(() => {
  const settings = accountingSettings;
  const entries: SettingDisplayItem[] = [];
  const methodLabel = get(costBasisMethodLabel);
  if (methodLabel) {
    entries.push({
      data: methodLabel,
      key: 'cost_basis_method',
      label: t('account_settings_display.cost_basis_method'),
    });
  }

  if (settings.walletBasedCostTracking !== undefined) {
    entries.push({
      data: settings.walletBasedCostTracking,
      key: 'wallet_based_cost_tracking',
      label: t('account_settings_display.wallet_based_cost_tracking'),
    });
  }

  entries.push({
    data: formatTaxfreeValue(),
    key: 'taxfree_after_period',
    label: t('account_settings_display.tax_free_period'),
  });

  if (settings.calculatePastCostBasis !== undefined) {
    entries.push({
      data: settings.calculatePastCostBasis,
      key: 'calculate_past_cost_basis',
      label: t('account_settings_display.past_cost_basis'),
    });
  }

  return entries;
});

const items = computed<SettingDisplayItem[]>(() => {
  const settings = accountingSettings;
  const entries: SettingDisplayItem[] = [
    {
      data: settings.profitCurrency || '',
      key: 'profit_currency',
      label: t('account_settings_display.profit_currency'),
    },
    ...get(costBasisItems),
  ];

  entries.push(
    {
      data: settings.includeCrypto2crypto,
      key: 'include_crypto2crypto',
      label: t('account_settings_display.crypto2crypto'),
    },
    {
      data: settings.includeFeesInCostBasis || false,
      key: 'include_fees_in_cost_basis',
      label: t('account_settings_display.cost_basis_fees'),
    },
    {
      data: settings.includeGasCosts,
      key: 'include_gas_costs',
      label: t('account_settings_display.gas_costs'),
    },
  );

  const poolMethodLabel = get(liquidityPoolProfitMethodLabel);
  if (poolMethodLabel) {
    entries.push({
      data: poolMethodLabel,
      key: 'lp_profit_calculation_method',
      label: t('account_settings_display.lp_profit_calculation_method'),
    });
  }

  if (settings.ethStakingTaxableAfterWithdrawalEnabled !== undefined) {
    entries.push({
      data: !!settings.ethStakingTaxableAfterWithdrawalEnabled,
      key: 'eth_staking_taxable_after_withdrawal_enabled',
      label: t('account_settings_display.eth_staking_taxable_after_withdrawal_enabled'),
    });
  }

  if (settings.treatEth2AsEth !== undefined) {
    entries.push({
      data: settings.treatEth2AsEth,
      key: 'treat_eth2_as_eth',
      label: t('account_settings_display.treat_eth2_as_eth'),
    });
  }

  if (settings.negativeBalanceDustThreshold !== undefined && settings.negativeBalanceDustThreshold !== '') {
    entries.push({
      data: formatDustThreshold(settings.negativeBalanceDustThreshold),
      key: 'negative_balance_dust_threshold',
      label: t('account_settings_display.negative_balance_dust_threshold'),
    });
  }

  return entries;
});

const summary = computed<string>(() => {
  const taxfree = formatTaxfreeValue();
  return t('account_settings_display.summary', {
    currency: accountingSettings.profitCurrency,
    method: accountingSettings.costBasisMethod?.toUpperCase(),
    taxfree: taxfree
      ? t('account_settings_display.summary_taxfree', { period: taxfree })
      : t('account_settings_display.summary_no_taxfree'),
  });
});

const gridColsClass = computed<string>(() => (get(items).length % 4 === 1 ? '@3xl:grid-cols-3' : '@3xl:grid-cols-4'));

function toggle(): void {
  set(expanded, !get(expanded));
}
</script>

<template>
  <section
    class="@container flex flex-col"
    :class="collapsible ? 'rounded-rui-card border border-rui-divider bg-rui-surface' : 'gap-3'"
    data-testid="report-accounting-settings-display"
  >
    <div
      class="flex flex-wrap items-center justify-between gap-2"
      :class="{ 'p-3': collapsible }"
    >
      <div
        v-if="collapsible"
        class="flex flex-wrap items-center gap-x-2 gap-y-0.5 min-w-0"
      >
        <h2 class="text-base font-semibold text-rui-text">
          <button
            type="button"
            class="inline-flex items-center gap-2 text-left cursor-pointer rounded-sm focus-visible:focus-ring"
            :aria-expanded="expanded"
            :aria-controls="detailsId"
            data-testid="accounting-settings-toggle"
            @click="toggle()"
          >
            <RuiIcon
              name="lu-chevron-down"
              size="18"
              class="shrink-0 text-rui-text-secondary transition-transform"
              :class="{ '-rotate-90': !expanded }"
            />
            <span>{{ t('account_settings_display.title') }}</span>
          </button>
        </h2>
        <span
          class="text-xs text-rui-text-secondary tabular-nums"
          data-testid="accounting-settings-summary"
        >
          {{ summary }}
        </span>
      </div>
      <div
        v-else
        class="flex flex-col gap-0.5"
      >
        <h2 class="text-base font-semibold text-rui-text">
          {{ t('account_settings_display.title') }}
        </h2>
        <p class="text-sm text-rui-text-secondary">
          {{ t('account_settings_display.subtitle') }}
        </p>
      </div>
    </div>
    <dl
      v-if="!collapsible || expanded"
      :id="detailsId"
      class="grid grid-cols-2 gap-x-6 gap-y-4 p-4 border-rui-divider"
      :class="[gridColsClass, collapsible ? 'border-t' : 'rounded-rui-card border bg-rui-surface']"
    >
      <div
        v-for="item in items"
        :key="item.key"
        class="flex flex-col gap-1 min-w-0"
        :data-testid="testIdPrefix ? `${testIdPrefix}-${item.key}` : undefined"
      >
        <dt class="text-xs text-rui-text-secondary">
          {{ item.label }}
        </dt>
        <dd
          v-if="typeof item.data === 'boolean'"
          class="flex items-center gap-1.5 text-sm text-rui-text"
        >
          <RuiIcon
            :name="item.data ? 'lu-circle-check' : 'lu-circle-minus'"
            :color="item.data ? 'success' : undefined"
            :class="{ 'text-rui-text-secondary': !item.data }"
            size="16"
          />
          {{ item.data ? t('account_settings_display.yes') : t('account_settings_display.no') }}
        </dd>
        <dd
          v-else
          class="text-sm text-rui-text truncate"
          :title="item.data"
        >
          {{ item.data }}
        </dd>
      </div>
    </dl>
  </section>
</template>
