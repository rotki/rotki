<script setup lang="ts">
import { useI18n } from 'vue-i18n';
import { useLiquidityPoolProfitMethod } from '@/modules/settings/accounting/use-cost-basis-method';
import SettingSelect from '@/modules/settings/controls/SettingSelect.vue';

const { t } = useI18n({ useScope: 'global' });
const { liquidityPoolProfitMethodData } = useLiquidityPoolProfitMethod();
</script>

<template>
  <SettingSelect
    control="radio"
    setting="lpProfitCalculationMethod"
    class="flex flex-col"
    data-testid="lp-profit-method-input"
    key-attr="identifier"
    text-attr="label"
    :options="liquidityPoolProfitMethodData"
    :success-message="t('account_settings.messages.lp_profit_calculation_method.success')"
    :error-message="t('account_settings.messages.lp_profit_calculation_method.error')"
  >
    <template #option="{ option }">
      {{ option.label }}
      <div class="text-sm text-rui-text-secondary mt-1">
        {{ option.description }}
      </div>
    </template>
  </SettingSelect>
</template>
