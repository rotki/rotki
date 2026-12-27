<script setup lang="ts">
import type { ComponentExposed } from 'vue-component-type-helpers';
import type { EvmImportPayload } from '@/modules/user-data/use-import-data-api';
import { RuiAlert, RuiButton, RuiFileUpload, RuiIcon, RuiProgress } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { isErr } from 'plainfp/result';
import { computed, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { z } from 'zod';
import { addAccountLink } from '@/modules/accounts/add-account-link';
import ChainSelect from '@/modules/accounts/blockchain/ChainSelect.vue';
import BlockchainAccountSelector from '@/modules/accounts/BlockchainAccountSelector.vue';
import { useForm } from '@/modules/core/form/use-form';
import { isActionable } from '@/modules/core/tasks/task-result';
import { useScramble } from '@/modules/settings/use-scramble';
import InternalLink from '@/modules/shell/components/InternalLink.vue';
import { type EvmImportReport, useEvmCsvImport } from '@/modules/user-data/use-evm-csv-import';
import { useEvmImportAccounts } from '@/modules/user-data/use-evm-import-accounts';
import EvmExportGuide from './EvmExportGuide.vue';
import EvmImportResult from './EvmImportResult.vue';

const { t } = useI18n({ useScope: 'global' });

const uploader = useTemplateRef<ComponentExposed<typeof RuiFileUpload>>('uploader');
const files = ref<File[]>([]);
const errorMessage = ref<string>('');
const result = ref<{ names: string[]; report: EvmImportReport }>();

const { importFiles, loading, progress } = useEvmCsvImport();
const { scrambleData } = useScramble();

const form = useForm<{ address: string; chain: string }, EvmImportPayload>({
  initial: () => ({ address: '', chain: '' }),
  schema: z.object({ address: z.string().min(1), chain: z.string().min(1) }),
  submit: upload,
  transform: importPayload,
});
const { submitting, valid } = form;

const { evmChain, failed, modelSelected, options, pending } = useEvmImportAccounts(form.state, files);

const busy = computed<boolean>(() => get(loading) || get(submitting));
const canImport = computed<boolean>(() => get(valid) && get(modelSelected).length > 0 && get(files).length > 0 && !get(busy));
const showRetry = computed<boolean>(() => {
  const outcome = get(result);
  return outcome !== undefined && needsRetry(outcome.report);
});

function importPayload({ address }: { address: string }): EvmImportPayload {
  return { address, evmChain: get(evmChain), files: get(files) };
}

function clearOutcome(): void {
  set(errorMessage, '');
  set(result, undefined);
}

function onFilesChanged(picked: File[]): void {
  clearOutcome();
  set(files, picked);
}

function onFileError(message: string): void {
  set(result, undefined);
  set(errorMessage, message);
  set(files, []);
}

function needsRetry(report: EvmImportReport): boolean {
  return report.failedHashes.length > 0 || report.pendingHashes.length > 0 || report.files.some(file => file.errors.length > 0);
}

async function upload(payload: EvmImportPayload): Promise<{ success: boolean }> {
  if (!payload.evmChain || get(loading))
    return { success: false };

  set(errorMessage, '');
  const outcome = await importFiles(payload);
  if (payload.address !== form.state.address || payload.evmChain !== get(evmChain))
    return { success: false };

  if (isErr(outcome)) {
    if (isActionable(outcome.error))
      set(errorMessage, outcome.error.message);
    return { success: false };
  }

  const report = outcome.value;
  const success = !needsRetry(report);
  if (success)
    get(uploader)?.removeFile();
  set(result, { names: payload.files.map(file => file.name), report });
  return { success };
}

watch(() => [form.state.chain, form.state.address], clearOutcome);
</script>

<template>
  <div
    class="grid items-start gap-4 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]"
    data-testid="evm-import"
  >
    <form
      novalidate
      class="flex min-w-0 flex-col gap-4 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
      :aria-busy="busy"
      @submit.stop.prevent="canImport && form.submit()"
    >
      <RuiAlert
        v-if="failed"
        type="warning"
      >
        {{ t('import_data.evm.accounts_failed') }}
      </RuiAlert>
      <RuiProgress
        v-if="pending && options.length === 0"
        variant="indeterminate"
      />
      <div
        v-else-if="options.length === 0"
        class="flex flex-col items-start gap-2 text-sm"
        data-testid="evm-import-empty"
      >
        <p v-if="!failed">
          {{ t('import_data.evm.empty') }}
        </p>
        <InternalLink :to="addAccountLink({ addresses: [] })">
          {{ t('import_data.evm.add') }}
        </InternalLink>
      </div>
      <template v-else>
        <p class="text-sm">
          {{ t('import_data.evm.intro') }}
        </p>
        <div class="grid min-w-0 gap-3 xl:grid-cols-2">
          <ChainSelect
            v-model="form.state.chain"
            :disabled="busy"
            :items="options"
            details="hidden"
            data-testid="evm-import-chain"
          />
          <BlockchainAccountSelector
            v-model="modelSelected"
            class="min-w-0"
            hide-chain-icon
            :disabled="busy || !form.state.chain"
            :source="{ chains: [form.state.chain] }"
            :field="{ label: t('import_data.evm.account'), required: true }"
            data-testid="evm-import-account"
          />
        </div>
        <RuiFileUpload
          ref="uploader"
          :model-value="files"
          multiple
          accept=".csv"
          details="hidden"
          :disabled="busy"
          :loading="busy"
          :upload-text="t('file_upload.dropzone.prefix')"
          :click-to-upload-text="t('import_data.evm.choose')"
          :replace-text="t('import_data.evm.replace')"
          data-testid="evm-import-files"
          @error="onFileError($event)"
          @update:model-value="onFilesChanged($event)"
        >
          <template
            v-if="scrambleData && files.length > 0"
            #preview="{ remove }"
          >
            <div class="flex items-center gap-2">
              {{ t('import_data.evm.files', files.length) }}
              <RuiButton
                variant="text"
                size="sm"
                :disabled="busy"
                @click="remove()"
              >
                {{ t('import_data.evm.clear') }}
              </RuiButton>
            </div>
          </template>
        </RuiFileUpload>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <p
            v-if="busy && progress"
            class="flex-1 text-sm text-rui-text-secondary"
            role="status"
          >
            {{ progress }}
          </p>
          <p
            v-else-if="errorMessage"
            class="text-sm text-rui-error wrap-anywhere"
            role="alert"
          >
            {{ errorMessage }}
          </p>
          <RuiButton
            type="submit"
            color="primary"
            class="ml-auto"
            :disabled="!canImport"
            :loading="busy"
            data-testid="evm-import-submit"
          >
            <template #prepend>
              <RuiIcon name="lu-file-up" />
            </template>
            <span class="inline-grid">
              <span
                class="col-start-1 row-start-1 aria-[hidden=true]:invisible"
                :aria-hidden="showRetry"
              >
                {{ t('common.actions.import') }}
              </span>
              <span
                class="col-start-1 row-start-1 aria-[hidden=true]:invisible"
                :aria-hidden="!showRetry"
              >
                {{ t('import_data.evm.retry') }}
              </span>
            </span>
          </RuiButton>
        </div>
        <EvmImportResult
          v-if="result"
          v-bind="result"
        />
      </template>
    </form>
    <EvmExportGuide
      :chain="form.state.chain"
      :address="scrambleData ? '' : form.state.address"
    />
  </div>
</template>
