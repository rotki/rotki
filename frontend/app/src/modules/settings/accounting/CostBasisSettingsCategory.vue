<script setup lang="ts">
import type { HTMLAttributes } from 'vue';
import { useI18n } from 'vue-i18n';
import { isAccountingUpdateEnabled } from '@/modules/core/common/feature-flags';
import CalculatePastCostBasisSetting from '@/modules/settings/accounting/CalculatePastCostBasisSetting.vue';
import CostBasisFeesSetting from '@/modules/settings/accounting/CostBasisFeesSetting.vue';
import CostBasisMethodSetting from '@/modules/settings/accounting/CostBasisMethodSetting.vue';
import LiquidityPoolProfitMethodSetting from '@/modules/settings/accounting/LiquidityPoolProfitMethodSetting.vue';
import NegativeBalanceDustThresholdSetting from '@/modules/settings/accounting/NegativeBalanceDustThresholdSetting.vue';
import UseAssetCollectionsInCostBasisSetting from '@/modules/settings/accounting/UseAssetCollectionsInCostBasisSetting.vue';
import SettingsItem from '@/modules/settings/controls/SettingsItem.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';
import SettingCategory from '@/modules/settings/SettingCategory.vue';
defineProps<
  /* @vue-ignore */ HTMLAttributes
>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <SettingCategory>
    <template #title>
      {{ t('accounting_settings.cost_basis.title') }}
    </template>
    <SettingsItem setting-key="costBasisMethod">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.cost_basis_method') }}
      </template>
      <CostBasisMethodSetting />
    </SettingsItem>
    <SettingsItem
      v-if="isAccountingUpdateEnabled()"
      setting-key="walletBasedCostTracking"
    >
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.wallet_based_cost_tracking') }}
      </template>
      <SettingSwitch
        setting="walletBasedCostTracking"
        data-testid="wallet-based-cost-tracking-switch"
        :label="t('accounting_settings.trade.labels.wallet_based_cost_tracking')"
      />
    </SettingsItem>
    <SettingsItem setting-key="calculatePastCostBasis">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.calculate_past_cost_basis') }}
      </template>
      <CalculatePastCostBasisSetting />
    </SettingsItem>
    <SettingsItem setting-key="includeFeesInCostBasis">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.include_fees_in_cost_basis') }}
      </template>
      <CostBasisFeesSetting />
    </SettingsItem>
    <SettingsItem setting-key="useAssetCollectionsInCostBasis">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.use_asset_collections_in_cost_basis') }}
      </template>
      <UseAssetCollectionsInCostBasisSetting />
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
