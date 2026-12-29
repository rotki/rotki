<script setup lang="ts">
import { get } from '@vueuse/shared';
import { computed, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { onBeforeRouteLeave } from 'vue-router';
import { z } from 'zod';
import SettingNumber from '@/modules/settings/controls/SettingNumber.vue';
import SettingSelect from '@/modules/settings/controls/SettingSelect.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';
import { useSetting } from '@/modules/settings/use-setting';

const { t } = useI18n({ useScope: 'global' });
const lengthField = useTemplateRef('lengthField');
const enabled = useSetting('holdingPeriodEnabled');
const taxfree = useSetting('taxfreeAfterPeriod');

const units = computed<{ label: string; value: string }[]>(() => [
  { label: t('accounting_settings.trade.holding_period.days'), value: 'days' },
  { label: t('accounting_settings.trade.holding_period.months'), value: 'months' },
  { label: t('accounting_settings.trade.holding_period.years'), value: 'years' },
]);

const schema = computed<z.ZodType>(() => z.object({
  value: z.string().refine(value => /^\d+$/.test(value) && Number(value) >= 1 && Number(value) <= 36500, {
    message: t('accounting_settings.trade.holding_period.invalid'),
  }),
}));

onBeforeRouteLeave(async () => await get(lengthField)?.flush() ?? true);
</script>

<template>
  <div class="flex flex-col gap-2">
    <SettingSwitch
      setting="holdingPeriodEnabled"
      data-testid="holding-period-switch"
      :label="t('accounting_settings.trade.holding_period.toggle')"
      :disabled="!!taxfree && taxfree > 0"
    />
    <p
      v-if="taxfree && taxfree > 0"
      class="text-sm text-rui-text-secondary"
    >
      {{ t('accounting_settings.trade.holding_period.disable_exemption') }}
    </p>
    <div
      v-if="enabled"
      class="grid gap-3 sm:grid-cols-2"
    >
      <SettingNumber
        ref="lengthField"
        setting="holdingPeriodLength"
        data-testid="holding-period-length"
        :label="t('accounting_settings.trade.holding_period.length')"
        :schema="schema"
        :min="1"
        :max="36500"
      />
      <SettingSelect
        setting="holdingPeriodUnit"
        data-testid="holding-period-unit"
        key-attr="value"
        text-attr="label"
        :options="units"
        :label="t('accounting_settings.trade.holding_period.unit')"
      />
    </div>
  </div>
</template>
