<script setup lang="ts">
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { RepullingTransactionPayload } from '@/modules/history/events/event-payloads';
import { RuiAlert, RuiButton } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { noSubmit, useForm } from '@/modules/core/form/use-form';
import { captureSession } from '@/modules/core/session/session-lifecycle';
import { dataIssueDivergenceKey, latestBalanceCheck, type RepullState, useDataIssueDivergenceStore } from '@/modules/history/data-issues/use-data-issue-divergence-store';
import { type RepullingBlockchainFormState, repullingBlockchainSchema } from '@/modules/history/events/tx/repulling-forms';
import { useHistoryTransactions } from '@/modules/history/events/tx/use-history-transactions';
import DateTimeRangePicker from '@/modules/shell/components/inputs/DateTimeRangePicker.vue';

const { issue, chain, chainName, busy } = defineProps<{
  issue: DataIssue;
  chain: string;
  chainName: string;
  busy: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
const editing = ref<boolean>(false);
const store = useDataIssueDivergenceStore();
const { repullingTransactions } = useHistoryTransactions();

const key = computed<string>(() => dataIssueDivergenceKey(issue));
const state = computed<RepullState | undefined>(() => store.repullState(issue));
const disabled = computed<boolean>(() => busy || get(state) === 'repulling');
const comparison = computed(() => store.results.get(get(key)) ?? latestBalanceCheck(issue)?.divergence);
const suggested = computed<RepullingBlockchainFormState | undefined>(() => {
  if (get(state) === 'updated')
    return undefined;
  const result = get(comparison);
  if (!result?.firstDiverged || !issue.locationLabel)
    return undefined;

  const toTimestamp = result.firstDiverged.timestamp;
  const start = result.status === 'diverged_from_start' ? 0 : result.lastMatching?.timestamp;
  if (start === undefined || start > toTimestamp || toTimestamp <= 0)
    return undefined;

  // Refetch requires increasing timestamps even when two blocks share a second.
  return { fromTimestamp: Math.min(start, toTimestamp - 1), toTimestamp };
});

const form = useForm<RepullingBlockchainFormState, RepullingBlockchainFormState>({
  initial: () => ({ ...get(suggested) }),
  schema: () => repullingBlockchainSchema(t('transactions.repulling.validation.date_non_empty')),
  submit: noSubmit,
  transform: state => ({ ...state }),
});

const { valid } = form;

const feedback = computed<string | undefined>(() => {
  switch (get(state)) {
    case 'empty': return t('data_issues.detail.divergence_repull.empty');
    case 'failed': return t('data_issues.detail.divergence_repull.failed');
    case 'pending': return t('actions.repulling_transaction.pending');
    case 'unverified': return t('actions.repulling_transaction.unverified');
    case 'updated': return t('data_issues.detail.divergence_repull.updated');
    default: return undefined;
  }
});

function toggleRange(): void {
  form.reset();
  set(editing, !get(editing));
}

function repullPayload(): Required<RepullingTransactionPayload> | undefined {
  const { fromTimestamp, toTimestamp } = form.state;
  if (!issue.locationLabel || !form.validate() || fromTimestamp === undefined || toTimestamp === undefined)
    return undefined;
  return { address: issue.locationLabel, chain, fromTimestamp, toTimestamp };
}

async function refetchAndDecode(
  payload: Required<RepullingTransactionPayload>,
  sameSession: () => boolean,
): Promise<RepullState> {
  const result = await repullingTransactions(payload);
  if (!sameSession() || !result)
    return 'failed';

  if (result.decoding === 'pending' || result.decoding === 'unverified')
    return result.decoding;

  return result.decoding === 'complete' || result.newHistoryEventsCount ? 'updated' : 'empty';
}

async function repull(): Promise<void> {
  if (get(disabled))
    return;
  const payload = repullPayload();
  if (!payload)
    return;

  const sameSession = captureSession();
  const requestKey = get(key);
  const { id } = issue;
  store.setActiveAction(id, 'repulling');
  let outcome: RepullState;
  try {
    outcome = await refetchAndDecode(payload, sameSession);
  }
  catch {
    outcome = 'failed';
  }
  if (!sameSession())
    return;
  store.setActiveAction(id);
  if (outcome === 'updated')
    store.setResult(requestKey, undefined);
  store.setRepull(requestKey, outcome);
}

watch(() => store.results.get(get(key)), () => {
  form.reset();
  set(editing, false);
});
</script>

<template>
  <div
    v-if="suggested || feedback"
    class="flex flex-col gap-2"
  >
    <template v-if="suggested">
      <DateTimeRangePicker
        v-if="editing"
        v-model:start="form.state.fromTimestamp"
        v-model:end="form.state.toTimestamp"
        dense
        allow-empty
        :constrain-range="false"
        :disabled="disabled"
        :start-error-messages="form.errors('fromTimestamp')"
        :end-error-messages="form.errors('toTimestamp')"
        @update:start="form.validate()"
        @update:end="form.validate()"
      />
      <p
        v-else-if="suggested.fromTimestamp === 0"
        class="text-xs text-rui-text-secondary"
      >
        {{ t('data_issues.detail.divergence_repull.scope', { chain: chainName }) }}
      </p>
      <div class="flex flex-wrap gap-2">
        <RuiButton
          color="primary"
          variant="outlined"
          size="sm"
          :disabled="disabled || !valid"
          :loading="state === 'repulling'"
          data-testid="divergence-repull"
          @click="repull()"
        >
          {{ editing ? t('data_issues.detail.divergence_repull.custom')
            : suggested.fromTimestamp === 0 ? t('data_issues.detail.divergence_repull.earlier') : t('data_issues.detail.divergence_repull.window') }}
        </RuiButton>
        <RuiButton
          color="primary"
          variant="text"
          size="sm"
          :disabled="disabled"
          data-testid="divergence-adjust-range"
          @click="toggleRange()"
        >
          {{ editing ? t('data_issues.detail.divergence_repull.reset') : t('data_issues.detail.divergence_repull.adjust') }}
        </RuiButton>
      </div>
    </template>
    <RuiAlert
      v-if="feedback"
      :type="state === 'failed' ? 'error' : 'info'"
      :description="feedback"
      data-testid="divergence-repull-result"
    />
  </div>
</template>
