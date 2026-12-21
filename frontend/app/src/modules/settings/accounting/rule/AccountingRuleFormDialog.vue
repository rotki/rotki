<script lang="ts" setup>
import type { AccountingRuleEntry } from '@/modules/settings/types/accounting';
import { isDefined } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { omit } from 'es-toolkit';
import { computed, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useSaveFailure } from '@/modules/core/form/use-save-failure';
import AccountingRuleForm from '@/modules/settings/accounting/rule/AccountingRuleForm.vue';
import { useAccountingApi } from '@/modules/settings/api/use-accounting-api';
import BigDialog from '@/modules/shell/components/dialogs/BigDialog.vue';

const modelValue = defineModel<AccountingRuleEntry | undefined>({ required: true });

const { editMode = false, loading = false, eventIds } = defineProps<{
  editMode?: boolean;
  loading?: boolean;
  eventIds?: number[];
}>();

const emit = defineEmits<{
  refresh: [];
}>();

defineSlots<{
  subtitle?: () => unknown;
}>();

const { t } = useI18n({ useScope: 'global' });

const submitting = ref<boolean>(false);
const form = useTemplateRef<InstanceType<typeof AccountingRuleForm>>('form');
const stateUpdated = ref<boolean>(false);
/** Closing an editor cannot cancel a submitted write, but its result belongs to that opening. */
let opening = 0;

const failureTitle = computed<string>(() => editMode
  ? t('accounting_settings.rule.edit_error')
  : t('accounting_settings.rule.add_error'));

const dialogTitle = computed<string>(() => editMode
  ? t('accounting_settings.rule.edit')
  : t('accounting_settings.rule.add'));

const { addAccountingRule, editAccountingRule } = useAccountingApi();
const { capture, clear, failure, modelFieldErrors } = useSaveFailure();

async function persistRule(data: AccountingRuleEntry): Promise<boolean> {
  if (editMode)
    return editAccountingRule(data);

  const ruleData = omit(data, ['identifier']);
  // Include eventIds if provided (for custom accounting rules)
  if (eventIds)
    ruleData.eventIds = eventIds;

  return addAccountingRule(ruleData);
}

async function save(): Promise<boolean> {
  if (loading || get(submitting) || !isDefined(modelValue))
    return false;

  const formRef = get(form);
  const valid = formRef?.validate();
  if (!valid)
    return false;

  const data = get(modelValue);
  const submittedFrom = opening;
  let success = true;

  set(submitting, true);
  clear();
  try {
    success = await persistRule(data);
  }
  catch (error: unknown) {
    success = false;
    if (submittedFrom === opening)
      capture(error, data);
  }
  set(submitting, false);

  if (success) {
    if (submittedFrom === opening)
      set(modelValue, undefined);
    emit('refresh');
  }

  return success;
}

watch(() => isDefined(modelValue), (shown) => {
  if (!shown) {
    opening++;
    clear();
  }
});
</script>

<template>
  <BigDialog
    :display="!!modelValue"
    :title="dialogTitle"
    :action="{ disabled: loading, primary: t('common.actions.save') }"
    :layout="{ maxWidth: '640px', autoHeight: true }"
    :loading="submitting"
    :prompt-on-close="stateUpdated"
    :failure="failure"
    :failure-title="failureTitle"
    @confirm="save()"
    @cancel="modelValue = undefined"
  >
    <template
      v-if="$slots.subtitle || eventIds?.length"
      #subtitle
    >
      <slot name="subtitle">
        {{ t('accounting_settings.rule.custom_events_info', { count: eventIds?.length }) }}
      </slot>
    </template>
    <AccountingRuleForm
      v-if="modelValue"
      ref="form"
      v-model="modelValue"
      v-model:error-messages="modelFieldErrors"
      v-model:state-updated="stateUpdated"
      :event-ids="eventIds"
    />
  </BigDialog>
</template>
