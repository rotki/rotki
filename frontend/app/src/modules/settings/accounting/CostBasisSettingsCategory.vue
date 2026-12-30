<script setup lang="ts">
import { get } from '@vueuse/shared';
import { computed, type HTMLAttributes } from 'vue';
import { useI18n } from 'vue-i18n';
import CostBasisFeesSetting from '@/modules/settings/accounting/CostBasisFeesSetting.vue';
import CostBasisMethodSetting from '@/modules/settings/accounting/CostBasisMethodSetting.vue';
import LiquidityPoolProfitMethodSetting from '@/modules/settings/accounting/LiquidityPoolProfitMethodSetting.vue';
import NegativeBalanceDustThresholdSetting from '@/modules/settings/accounting/NegativeBalanceDustThresholdSetting.vue';
import SettingsItem from '@/modules/settings/controls/SettingsItem.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';
import SettingCategory from '@/modules/settings/SettingCategory.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { useSetting } from '@/modules/settings/use-setting';

defineProps<
  /* @vue-ignore */ HTMLAttributes
>();

const { t } = useI18n({ useScope: 'global' });
const method = useSetting('costBasisMethod');
const france = computed<boolean>(() => get(method) === CostBasisMethod.FRANCE);
</script>

<template>
  <SettingCategory>
    <template #title>
      {{ t('accounting_settings.cost_basis.title') }}
    </template>
    <SettingsItem setting-key="costBasisMethod">
      <template #subtitle>
        <span v-if="france">{{ t('account_settings.cost_basis_method_settings.description') }}</span>
        <span v-else-if="method === CostBasisMethod.UK">{{ t('accounting_settings.trade.descriptions.uk_matching') }}</span>
        <span v-else>
          {{ method === CostBasisMethod.CANADA
            ? t('account_settings.cost_basis_method_settings.canada.description')
            : t('accounting_settings.trade.descriptions.cost_basis_method') }}
        </span>
      </template>
      <CostBasisMethodSetting />
      <p
        v-if="method === CostBasisMethod.CANADA"
        class="mb-3 text-sm text-rui-text-secondary"
      >
        {{ t('account_settings.cost_basis_method_settings.canada.scope') }}
      </p>
      <p
        v-else-if="method === CostBasisMethod.UK"
        class="pb-3 text-sm text-rui-text-secondary"
      >
        {{ t('accounting_settings.trade.descriptions.uk_guidance') }}
      </p>
    </SettingsItem>
    <SettingsItem setting-key="walletBasedCostTracking">
      <template
        v-if="!france && method !== CostBasisMethod.UK"
        #subtitle
      >
        {{ method === CostBasisMethod.CANADA
          ? t('account_settings.cost_basis_method_settings.canada.wallets')
          : t('accounting_settings.trade.descriptions.wallet_based_cost_tracking') }}
      </template>
      <p
        v-if="france"
        class="text-sm py-1.5"
      >
        {{ t('account_settings.cost_basis_method_settings.fixed.wallet') }}
      </p>
      <p
        v-else-if="method === CostBasisMethod.CANADA"
        class="py-2 text-sm text-rui-text-secondary"
      >
        {{ t('account_settings.cost_basis_method_settings.canada.inactive') }}
      </p>
      <p
        v-else-if="method === CostBasisMethod.UK"
        class="py-2 text-sm"
      >
        {{ t('accounting_settings.trade.descriptions.uk_wallets') }}
      </p>
      <SettingSwitch
        v-else
        setting="walletBasedCostTracking"
        data-testid="wallet-based-cost-tracking-switch"
        :label="t('accounting_settings.trade.labels.wallet_based_cost_tracking')"
      />
    </SettingsItem>
    <SettingsItem setting-key="includeFeesInCostBasis">
      <template
        v-if="!france"
        #subtitle
      >
        {{ method === CostBasisMethod.UK ? t('accounting_settings.trade.descriptions.uk_fees') : t('accounting_settings.trade.descriptions.include_fees_in_cost_basis') }}
      </template>
      <p
        v-if="france"
        class="text-sm py-1.5"
      >
        {{ t('account_settings.cost_basis_method_settings.fixed.fees') }}
      </p>
      <CostBasisFeesSetting v-else />
    </SettingsItem>
    <SettingsItem setting-key="lpProfitCalculationMethod">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.lp_profit_calculation_method') }}
      </template>
      <LiquidityPoolProfitMethodSetting />
    </SettingsItem>
    <SettingsItem setting-key="negativeBalanceDustThreshold">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.negative_balance_dust_threshold') }}
      </template>
      <NegativeBalanceDustThresholdSetting />
    </SettingsItem>
  </SettingCategory>
</template>
