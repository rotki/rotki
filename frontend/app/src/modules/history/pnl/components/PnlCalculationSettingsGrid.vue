<script setup lang="ts">
import type { PnlCostBasisSettings } from '@/modules/history/pnl/types';
import { RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCostBasisMethod } from '@/modules/reports/use-reports';

interface SettingItem {
  key: string;
  label: string;
  value: boolean | string;
}

const { settings } = defineProps<{
  settings: PnlCostBasisSettings;
}>();

const SECONDS_PER_DAY = 86400;

const { t } = useI18n({ useScope: 'global' });
const { costBasisMethodData } = useCostBasisMethod();

const costBasisMethodLabel = computed<string>(() => {
  const match = get(costBasisMethodData).find(item => item.identifier === settings.costBasisMethod);
  if (match)
    return `${match.identifier.toUpperCase()} (${match.label})`;
  return settings.costBasisMethod.toUpperCase();
});

const taxfreePeriodDisplay = computed<string>(() => {
  if (settings.taxfreeAfterPeriod && settings.taxfreeAfterPeriod > 0) {
    const days = Math.round(settings.taxfreeAfterPeriod / SECONDS_PER_DAY);
    return t('history.pnl.settings.taxfree_days', { days });
  }
  return t('history.pnl.settings.disabled');
});

const settingItems = computed<SettingItem[]>(() => [
  {
    key: 'main_currency',
    label: t('history.pnl.settings.profit_currency'),
    value: settings.mainCurrency,
  },
  {
    key: 'cost_basis_method',
    label: t('history.pnl.settings.cost_basis_method'),
    value: get(costBasisMethodLabel),
  },
  {
    key: 'taxfree_after_period',
    label: t('history.pnl.settings.taxfree_after_period'),
    value: get(taxfreePeriodDisplay),
  },
  {
    key: 'include_crypto2crypto',
    label: t('history.pnl.settings.include_crypto2crypto'),
    value: settings.includeCrypto2crypto,
  },
  {
    key: 'include_gas_costs',
    label: t('history.pnl.settings.include_gas_costs'),
    value: settings.includeGasCosts,
  },
  {
    key: 'include_fees_in_cost_basis',
    label: t('history.pnl.settings.include_fees_in_cost_basis'),
    value: settings.includeFeesInCostBasis,
  },
  {
    key: 'eth_staking_taxable_after_withdrawal_enabled',
    label: t('history.pnl.settings.eth_staking_taxable_after_withdrawal_enabled'),
    value: settings.ethStakingTaxableAfterWithdrawalEnabled,
  },
  {
    key: 'treat_eth2_as_eth',
    label: t('history.pnl.settings.treat_eth2_as_eth'),
    value: settings.treatEth2AsEth,
  },
]);
</script>

<template>
  <section
    class="@container flex flex-col gap-3"
    data-testid="pnl-calculation-settings"
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-col gap-0.5">
        <h2 class="text-base font-semibold text-rui-text">
          {{ t('history.pnl.settings.title') }}
        </h2>
        <p class="text-sm text-rui-text-secondary">
          {{ t('history.pnl.settings.subtitle') }}
        </p>
      </div>
      <RouterLink
        :to="{ name: '/settings/accounting/' }"
        class="inline-flex items-center gap-1 text-sm font-medium text-rui-primary hover:underline whitespace-nowrap"
        data-testid="pnl-edit-rules-settings-link"
      >
        {{ t('history.pnl.rules.edit_rules_and_settings') }}
        <RuiIcon
          name="lu-arrow-up-right"
          size="16"
        />
      </RouterLink>
    </div>

    <dl class="grid grid-cols-2 @3xl:grid-cols-4 gap-x-6 gap-y-4 p-4 rounded-rui-card border border-rui-divider bg-rui-surface">
      <div
        v-for="item in settingItems"
        :key="item.key"
        class="flex flex-col gap-1 min-w-0"
        :data-testid="`pnl-setting-${item.key}`"
      >
        <dt class="text-xs text-rui-text-secondary">
          {{ item.label }}
        </dt>
        <dd
          v-if="typeof item.value === 'boolean'"
          class="flex items-center gap-1.5 text-sm text-rui-text"
        >
          <RuiIcon
            :name="item.value ? 'lu-circle-check' : 'lu-circle-minus'"
            :color="item.value ? 'success' : undefined"
            :class="{ 'text-rui-text-secondary': !item.value }"
            size="16"
          />
          {{ item.value ? t('history.pnl.settings.yes') : t('history.pnl.settings.no') }}
        </dd>
        <dd
          v-else
          class="text-sm text-rui-text truncate"
          :title="item.value"
        >
          {{ item.value }}
        </dd>
      </div>
    </dl>
  </section>
</template>
