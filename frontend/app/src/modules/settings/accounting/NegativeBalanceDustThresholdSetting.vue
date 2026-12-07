<script setup lang="ts">
import type { ZodType } from 'zod';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { Defaults } from '@/modules/core/common/defaults';
import { decimalSettingSchema } from '@/modules/settings/controls/setting-field-schemas';
import SettingText from '@/modules/settings/controls/SettingText.vue';

const MAX_THRESHOLD = 1;
const MAX_DECIMAL_PLACES = 78;

const { t } = useI18n({ useScope: 'global' });

const schema = computed<ZodType>(() => decimalSettingSchema({
  max: MAX_THRESHOLD,
  maxDecimalPlaces: MAX_DECIMAL_PLACES,
  messages: {
    invalid: t('settings.validation.decimal.invalid'),
    max: t('settings.validation.decimal.max', { max: MAX_THRESHOLD }),
    maxDecimalPlaces: t('settings.validation.decimal.max_decimal_places', { max: MAX_DECIMAL_PLACES }),
    min: t('settings.validation.decimal.min', { min: 0 }),
    required: t('settings.validation.decimal.non_empty'),
  },
  min: 0,
  required: true,
}));

function trimValue(value: string): string {
  return value.trim();
}

function getSuccessMessage(threshold: string): string {
  return t('account_settings.messages.negative_balance_dust_threshold.success', { threshold });
}
</script>

<template>
  <SettingText
    setting="negativeBalanceDustThreshold"
    data-testid="negative-balance-dust-threshold-input"
    :default="Defaults.NEGATIVE_BALANCE_DUST_THRESHOLD"
    :label="t('accounting_settings.trade.labels.negative_balance_dust_threshold')"
    :hint="t('accounting_settings.trade.hints.negative_balance_dust_threshold')"
    :schema="schema"
    :transform="trimValue"
    :error-message="t('account_settings.messages.negative_balance_dust_threshold.error')"
    :success-message="getSuccessMessage"
  />
</template>
