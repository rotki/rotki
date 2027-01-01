<script lang="ts" setup>
import type { AddTransactionHashPayload, LocationAndTxRef } from '@/modules/history/events/event-payloads';
import { RuiAlert } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { isErr } from 'plainfp/result';
import { computed, ref, shallowRef, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useRouter } from 'vue-router';
import { ApiValidationError, type ValidationErrors } from '@/modules/core/api/types/errors';
import { errorOf, isCancellation, type TaskError } from '@/modules/core/tasks/task-result';
import TransactionForm from '@/modules/history/events/tx/TransactionForm.vue';
import { useHistoryTransactions } from '@/modules/history/events/tx/use-history-transactions';
import BigDialog from '@/modules/shell/components/dialogs/BigDialog.vue';

const modelValue = defineModel<AddTransactionHashPayload | undefined>({ required: true });

const { loading = false } = defineProps<{
  loading?: boolean;
}>();

const emit = defineEmits<{
  reload: [event: LocationAndTxRef];
}>();

const { t } = useI18n({ useScope: 'global' });
const router = useRouter();

const submitting = ref<boolean>(false);
const errorMessages = ref<ValidationErrors>({});
const form = useTemplateRef<InstanceType<typeof TransactionForm>>('form');
const stateUpdated = ref<boolean>(false);
/** Why the last save failed where no field is to blame; the form keeps what was typed. */
const saveFailure = shallowRef<string>();

const status = ref<'already_decoded' | 'pending'>();
const { addTransactionHash } = useHistoryTransactions();

const primary = computed<string>(() => {
  if (get(status) === 'pending')
    return t('transactions.dialog.retry');
  if (get(status) === 'already_decoded')
    return t('transactions.dialog.view');
  return t('common.actions.save');
});

function showError(taskError: TaskError, payload: AddTransactionHashPayload): void {
  if (isCancellation(taskError))
    return;
  const error = errorOf(taskError);
  const message = error instanceof ApiValidationError ? error.getValidationErrors(payload) : error.message;
  if (typeof message === 'string') {
    set(saveFailure, message);
  }
  else {
    set(errorMessages, message);
  }
}

async function save(): Promise<void> {
  const payload = get(modelValue);
  if (!payload || get(submitting))
    return;

  if (get(status) === 'already_decoded') {
    await router.push({ name: '/history/events/', query: { txRefs: [payload.txRef] } });
    set(modelValue, undefined);
    return;
  }

  if (!get(form)?.validate())
    return;

  set(submitting, true);
  set(saveFailure, undefined);
  set(status, undefined);
  const result = await addTransactionHash(payload);
  set(submitting, false);
  if (get(modelValue) !== payload)
    return;

  if (isErr(result)) {
    showError(result.error, payload);
    return;
  }

  if (result.value === 'pending' || result.value === 'already_decoded') {
    set(status, result.value);
    return;
  }

  set(modelValue, undefined);
  emit('reload', { location: payload.blockchain, txRef: payload.txRef });
}

watch(modelValue, () => {
  set(status, undefined);
  set(saveFailure, undefined);
});
</script>

<template>
  <BigDialog
    :display="!!modelValue"
    :title="t('transactions.dialog.add_tx')"
    :action="{ disabled: loading, primary }"
    :layout="{ autoHeight: true, maxWidth: '640px' }"
    :loading="submitting"
    :prompt-on-close="stateUpdated"
    :failure="saveFailure"
    :failure-title="t('transactions.dialog.add_tx_error')"
    @confirm="save()"
    @cancel="modelValue = undefined"
  >
    <RuiAlert
      v-if="status"
      class="mb-4"
      type="info"
    >
      {{ status === 'pending' ? t('transactions.dialog.pending') : t('transactions.dialog.already_decoded') }}
    </RuiAlert>
    <div
      v-if="modelValue"
      :inert="submitting"
    >
      <TransactionForm
        ref="form"
        v-model="modelValue"
        v-model:error-messages="errorMessages"
        v-model:state-updated="stateUpdated"
      />
    </div>
  </BigDialog>
</template>
