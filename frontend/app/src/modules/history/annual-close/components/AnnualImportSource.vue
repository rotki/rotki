<script setup lang="ts">
import type { ImportSource, KusamaFileKind, Preview } from '../annual-imports';
import { RuiButton, RuiFileUpload, RuiIcon, RuiMenuSelect, RuiTextArea, RuiTextField } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { noSubmit, useForm } from '@/modules/core/form/use-form';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';
import { protocols, rowKey } from '../annual-form';
import { previewAnnualImports } from '../annual-preview-api';
import { hasSource, newSource, previewRequest, type SourceFields, sourceFields } from '../import-source';
import AnnualCsvInput from './AnnualCsvInput.vue';

const pending = defineModel<boolean>('pending', { required: true });

const { principalProtocols, source, year } = defineProps<{
  principalProtocols: string;
  source: ImportSource;
  year: string;
}>();

const emit = defineEmits<{
  clear: [];
  preview: [result: Preview];
}>();

const { t } = useI18n({ useScope: 'global' });
const controller = shallowRef<AbortController>();
const failure = ref<string>();
const reading = ref<boolean>(false);
const { state, valid, validate } = useForm<SourceFields, SourceFields>({
  initial: newSource,
  schema: sourceFields.refine(fields => hasSource(fields, source)),
  submit: noSubmit,
  transform: fields => fields,
});

const kinds = computed<{ label: string; value: KusamaFileKind }[]>(() => [
  { label: t('history.annual_close.external.relay'), value: 'relay' },
  { label: t('history.annual_close.external.asset_hub'), value: 'asset_hub' },
  { label: t('history.annual_close.external.extrinsics'), value: 'extrinsics' },
  { label: t('history.annual_close.external.transfers'), value: 'transfers' },
]);

const invalidContext = computed<string | undefined>(() => {
  if (!/^\d{4}$/.test(year) || Number(year) < 1970 || Number(year) > 2099)
    return t('history.annual_close.validation.year');
  const entries = protocols(principalProtocols);
  if (entries.includes('') || entries.length !== new Set(entries).size)
    return t('history.annual_close.validation.protocols');
  return undefined;
});

const unavailable = computed<boolean>(() => !!get(controller) || get(reading) || !!get(invalidContext) || !get(valid));

function cancel(): void {
  get(controller)?.abort();
  set(controller, undefined);
  set(failure, undefined);
}

async function preview(): Promise<void> {
  if (get(unavailable) || !validate())
    return;
  const request = new AbortController();
  set(controller, request);
  set(failure, undefined);
  let readingFiles = true;
  try {
    const inputs = await previewRequest(state, source, Number(year), principalProtocols, request.signal);
    request.signal.throwIfAborted();
    readingFiles = false;
    const result = await previewAnnualImports(inputs, request.signal);
    if (!request.signal.aborted)
      emit('preview', result);
  }
  catch (error: unknown) {
    if (!request.signal.aborted && !isRequestCancellation(error)) {
      set(failure, readingFiles
        ? t('history.annual_close.external.read_failed')
        : t('history.annual_close.external.preview_failed'));
    }
  }
  finally {
    if (get(controller) === request)
      set(controller, undefined);
  }
}

watch([state, reading], cancel, { deep: true, flush: 'sync' });
watch(() => get(reading) || !!state.paymentsCsv || state.kusamaFiles.some(row => !!row.csv || row.files.length > 0), (hasData) => {
  set(pending, hasData);
}, { flush: 'sync' });
onScopeDispose(cancel);
</script>

<template>
  <div class="flex min-w-0 flex-col gap-3">
    <div
      v-if="source === 'payments'"
      class="grid gap-3 md:grid-cols-3"
    >
      <RuiTextField
        v-model="state.paymentColumn"
        :label="t('history.annual_close.external.payment_column')"
        placeholder="External ID"
        autocomplete="off"
        data-testid="annual-payment-column"
      />
      <AnnualCsvInput
        v-model="state.paymentsCsv"
        v-model:pending="reading"
        :label="t('history.annual_close.external.payment_csv')"
        :columns="t('history.annual_close.external.payment_hint')"
        :errors="[]"
        class="md:col-span-2"
        data-testid="annual-payments-csv"
      />
    </div>
    <template v-else>
      <RuiTextField
        v-model="state.kusamaAddress"
        :label="t('history.annual_close.external.address')"
        :hint="t('history.annual_close.external.address_hint')"
        autocomplete="off"
        spellcheck="false"
        data-testid="annual-kusama-address"
      />
      <p class="text-body-2 text-rui-text-secondary">
        {{ t('history.annual_close.external.files_hint') }}
      </p>
      <div
        v-for="(row, index) in state.kusamaFiles"
        :key="rowKey(row)"
        class="flex min-w-0 items-start gap-2"
      >
        <div class="grid min-w-0 flex-1 gap-3 md:grid-cols-3">
          <RuiMenuSelect
            v-model="row.kind"
            :options="kinds"
            key-attr="value"
            text-attr="label"
            :label="t('history.annual_close.external.source_type')"
            data-testid="annual-kusama-kind"
          />
          <RuiFileUpload
            v-model="row.files"
            multiple
            accept=".csv"
            details="auto"
            :aria-label="t('history.annual_close.external.files', { number: index + 1 })"
            data-testid="annual-kusama-files"
          />
          <RuiTextArea
            v-model="row.csv"
            :rows="3"
            :label="t('history.annual_close.external.paste')"
            autocomplete="off"
            spellcheck="false"
            clearable
            data-testid="annual-kusama-csv"
          />
        </div>
        <RuiButton
          v-if="state.kusamaFiles.length > 1"
          variant="text"
          icon
          :aria-label="t('history.annual_close.external.remove_source', { number: index + 1 })"
          data-testid="annual-remove-source"
          @click="state.kusamaFiles.splice(index, 1)"
        >
          <RuiIcon name="lu-trash-2" />
        </RuiButton>
      </div>
      <RuiButton
        class="self-start"
        variant="outlined"
        size="sm"
        data-testid="annual-add-source"
        @click="state.kusamaFiles.push({ csv: '', files: [], kind: kinds[state.kusamaFiles.length]?.value ?? 'relay' })"
      >
        {{ t('history.annual_close.external.add_source') }}
      </RuiButton>
    </template>
    <FailureStrip
      v-if="failure"
      :title="t('history.annual_close.external.preview')"
      :failure="failure"
    />
    <div class="flex flex-wrap items-center gap-2">
      <RuiButton
        color="primary"
        variant="outlined"
        :disabled="unavailable"
        :loading="!!controller"
        data-testid="annual-preview"
        @click="preview()"
      >
        {{ t('history.annual_close.external.preview') }}
      </RuiButton>
      <RuiButton
        variant="text"
        data-testid="annual-import-clear"
        @click="emit('clear')"
      >
        {{ controller ? t('common.actions.cancel') : t('history.annual_close.external.clear_files') }}
      </RuiButton>
      <span
        v-if="invalidContext"
        class="text-body-2 text-rui-error"
      >
        {{ invalidContext }}
      </span>
    </div>
  </div>
</template>
