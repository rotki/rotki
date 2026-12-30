<script setup lang="ts">
import { get, set } from '@vueuse/shared';
import { computed, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import CostBasisMethodSettings from '@/modules/settings/accounting/CostBasisMethodSettings.vue';
import { useCostBasisMethod } from '@/modules/settings/accounting/use-cost-basis-method';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { useClearableMessages } from '@/modules/settings/use-clearable-messages';
import { useSetting } from '@/modules/settings/use-setting';
import { useSettingModel } from '@/modules/settings/use-setting-model';

const { t } = useI18n({ useScope: 'global' });

const { error: writeError, model, pending, success: writeSuccess } = useSettingModel('costBasisMethod');
const { clearAll, error, setError, setSuccess, success } = useClearableMessages();
/** A rejected write restores the saved method before reporting its error. */
let attemptedMethod = get(model);

const { formatMethod } = useCostBasisMethod();
const currency = useSetting('currencySymbol');
const franceRequirement = computed<string>(() => get(currency) === 'EUR'
  ? ''
  : t('account_settings.cost_basis_method_settings.requires_eur'));

function selectMethod(method: CostBasisMethod): void {
  if (method === CostBasisMethod.FRANCE && get(franceRequirement)) {
    clearAll();
    setError(get(franceRequirement));
    return;
  }
  attemptedMethod = method;
  set(model, method);
}

watch(model, () => {
  clearAll();
});

watch(writeSuccess, (saved) => {
  if (saved)
    setSuccess(t('account_settings.messages.cost_basis_method.success', { method: formatMethod(get(model)) }), true);
});

watch(writeError, (message) => {
  if (message)
    setError(t('account_settings.messages.cost_basis_method.error', { message, method: formatMethod(attemptedMethod) }));
});
</script>

<template>
  <CostBasisMethodSettings
    :model-value="model"
    :disabled="pending"
    :france-requirement="franceRequirement"
    label-placement="hidden"
    :success-messages="success ? [success] : []"
    :error-messages="error ? [error] : []"
    :label="t('accounting_settings.trade.labels.cost_basis_method')"
    @update:model-value="selectMethod($event)"
  />
</template>
