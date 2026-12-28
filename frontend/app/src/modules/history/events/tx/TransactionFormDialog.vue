<script lang="ts" setup>
import type { AddTransactionHashPayload, LocationAndTxRef } from '@/modules/history/events/event-payloads';
import { RuiAlert } from '@rotki/ui-library';
import { isErr } from 'plainfp/result';
import { useTemplateRef } from 'vue';
import { ApiValidationError } from '@/modules/core/api/types/errors';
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

const submitting = ref<boolean>(false);
const errorMessages = ref<Record<string, string[]>>({});
const form = useTemplateRef<InstanceType<typeof TransactionForm>>('form');
const stateUpdated = ref<boolean>(false);

const status = ref<'already_decoded' | 'pending'>();
const failure = ref<string>();
const router = useRouter();
const { addTransactionHash } = useHistoryTransactions();

const primary = computed<string>(() => {
  if (get(status) === 'pending')
    return t('transactions.dialog.retry');
  if (get(status) === 'already_decoded')
    return t('transactions.dialog.view');
  return t('common.actions.save');
});

watch(modelValue, () => {
  set(status, undefined);
  set(failure, undefined);
});

async function showError(taskError: TaskError, payload: AddTransactionHashPayload): Promise<void> {
  if (isCancellation(taskError))
    return;
  const error = errorOf(taskError);
  const message = error instanceof ApiValidationError ? error.getValidationErrors(payload) : error.message;
  if (typeof message === 'string') {
    set(failure, message);
  }
  else {
    set(errorMessages, message);
    await get(form)?.validate();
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

  const formRef = get(form);
  if (!await formRef?.validate())
    return;

  set(submitting, true);
  set(failure, undefined);
  set(status, undefined);
  const result = await addTransactionHash(payload);
  set(submitting, false);

  if (isErr(result)) {
    await showError(result.error, payload);
    return;
  }

  if (result.value === 'pending' || result.value === 'already_decoded') {
    set(status, result.value);
    return;
  }

  set(modelValue, undefined);
  emit('reload', { location: payload.blockchain, txRef: payload.txRef });
}
</script>

<template>
  <BigDialog
    :display="!!modelValue"
    :title="t('transactions.dialog.add_tx')"
    :action="{ disabled: loading, primary }"
    :loading="submitting"
    :prompt-on-close="stateUpdated"
    @confirm="save()"
    @cancel="modelValue = undefined"
  >
    <RuiAlert
      v-if="failure"
      class="mb-4"
      type="error"
    >
      {{ failure }}
    </RuiAlert>
    <RuiAlert
      v-else-if="status"
      class="mb-4"
      type="info"
    >
      {{ status === 'pending' ? t('transactions.dialog.pending') : t('transactions.dialog.already_decoded') }}
    </RuiAlert>
    <TransactionForm
      v-if="modelValue"
      ref="form"
      v-model="modelValue"
      v-model:error-messages="errorMessages"
      v-model:state-updated="stateUpdated"
      :inert="submitting"
    />
  </BigDialog>
</template>
