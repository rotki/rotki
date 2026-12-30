<script setup lang="ts">
import { get } from '@vueuse/shared';
import { computed, type HTMLAttributes } from 'vue';
import { useI18n } from 'vue-i18n';
import CryptoToCryptoTradeSetting from '@/modules/settings/accounting/CryptoToCryptoTradeSetting.vue';
import EthStakingTaxableAfterWithdrawalSetting from '@/modules/settings/accounting/EthStakingTaxableAfterWithdrawalSetting.vue';
import GasCostSetting from '@/modules/settings/accounting/GasCostSetting.vue';
import HoldingPeriodSetting from '@/modules/settings/accounting/HoldingPeriodSetting.vue';
import TaxFreeSetting from '@/modules/settings/accounting/TaxFreeSetting.vue';
import SettingsItem from '@/modules/settings/controls/SettingsItem.vue';
import SettingCategory from '@/modules/settings/SettingCategory.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { useSetting } from '@/modules/settings/use-setting';

defineProps<
  /* @vue-ignore */ HTMLAttributes
>();

const { t } = useI18n({ useScope: 'global' });
const holdingPeriodEnabled = useSetting('holdingPeriodEnabled');
const method = useSetting('costBasisMethod');
const france = computed<boolean>(() => get(method) === CostBasisMethod.FRANCE);
const fixedHoldingPeriod = computed<boolean>(() => get(france) || get(method) === CostBasisMethod.CANADA || get(method) === CostBasisMethod.UK);
</script>

<template>
  <SettingCategory>
    <template #title>
      {{ t('accounting_settings.taxes.title') }}
    </template>
    <SettingsItem setting-key="includeCrypto2crypto">
      <template
        v-if="!france"
        #subtitle
      >
        {{ t('accounting_settings.trade.descriptions.include_crypto2crypto') }}
      </template>
      <p
        v-if="france"
        class="text-sm py-1.5"
      >
        {{ t('account_settings.cost_basis_method_settings.fixed.swaps') }}
      </p>
      <CryptoToCryptoTradeSetting v-else />
    </SettingsItem>
    <SettingsItem setting-key="includeGasCosts">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.include_gas_costs') }}
      </template>
      <GasCostSetting />
    </SettingsItem>
    <SettingsItem setting-key="taxfreeAfterPeriod">
      <template
        v-if="!france && method !== CostBasisMethod.UK"
        #subtitle
      >
        {{ method === CostBasisMethod.CANADA
          ? t('account_settings.cost_basis_method_settings.canada.holding_period')
          : t('accounting_settings.trade.descriptions.tax_free') }}
      </template>
      <p
        v-if="france"
        class="text-sm py-1.5"
      >
        {{ t('account_settings.cost_basis_method_settings.fixed.holding_period') }}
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
        {{ t('accounting_settings.trade.descriptions.uk_holding_period') }}
      </p>
      <p
        v-else-if="holdingPeriodEnabled"
        class="text-sm text-rui-text-secondary"
      >
        {{ t('accounting_settings.trade.holding_period.disable_split') }}
      </p>
      <TaxFreeSetting v-else />
    </SettingsItem>
    <SettingsItem setting-key="holdingPeriodEnabled">
      <template
        v-if="!fixedHoldingPeriod"
        #subtitle
      >
        {{ t('accounting_settings.trade.holding_period.description') }}
      </template>
      <p
        v-if="fixedHoldingPeriod"
        class="text-sm text-rui-text-secondary"
      >
        {{ t('accounting_settings.trade.holding_period.inactive') }}
      </p>
      <HoldingPeriodSetting v-else />
    </SettingsItem>
    <SettingsItem setting-key="ethStakingTaxableAfterWithdrawalEnabled">
      <template #subtitle>
        {{ t('accounting_settings.trade.descriptions.eth_staking_taxable_after_withdrawal_enabled') }}
      </template>
      <EthStakingTaxableAfterWithdrawalSetting />
    </SettingsItem>
  </SettingCategory>
</template>
