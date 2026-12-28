<script setup lang="ts">
import type { EvmImportReport } from '@/modules/user-data/use-evm-csv-import';
import { RuiAlert, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useScramble } from '@/modules/settings/use-scramble';
import InternalLink from '@/modules/shell/components/InternalLink.vue';

const { names, report } = defineProps<{
  names: string[];
  report: EvmImportReport;
}>();

const { t } = useI18n({ useScope: 'global' });
const { scrambleData } = useScramble();

interface HashNotice {
  hashes: string[];
  label: string;
  message: string;
}

const notices = computed<HashNotice[]>(() => [
  {
    hashes: report.failedHashes,
    label: t('import_data.evm.failed_hashes'),
    message: t('import_data.evm.failed', report.failedHashes.length),
  },
  {
    hashes: report.pendingHashes,
    label: t('import_data.evm.pending_hashes'),
    message: t('import_data.evm.pending', report.pendingHashes.length),
  },
  {
    hashes: report.protectedHashes,
    label: t('import_data.evm.protected_hashes'),
    message: t('import_data.evm.protected', report.protectedHashes.length),
  },
].filter(notice => notice.hashes.length > 0));

const needsReview = computed<boolean>(() => get(notices).length > 0
  || report.files.some(file => file.errors.length > 0 || file.limit !== null));

const kinds = computed<Record<EvmImportReport['files'][number]['kind'], string>>(() => ({
  '': '',
  'internal': t('import_data.evm.internal'),
  'nfts': t('import_data.evm.nfts'),
  'tokens': t('import_data.evm.tokens'),
  'transactions': t('import_data.evm.transactions'),
}));
</script>

<template>
  <section
    class="flex min-w-0 flex-col gap-3 border-t border-rui-divider pt-4 text-sm"
    aria-live="polite"
    data-testid="evm-import-result"
  >
    <div>
      <h2 class="flex items-center gap-2 font-semibold">
        <RuiIcon
          :name="needsReview ? 'lu-circle-alert' : 'lu-circle-check'"
          :color="needsReview ? 'warning' : 'success'"
          size="18"
        />
        {{ needsReview ? t('import_data.evm.needs_review') : t('import_data.evm.complete') }}
      </h2>
      <p class="mt-1 text-rui-text-secondary">
        {{ t('import_data.evm.summary', { fetched: report.fetched, unique: report.uniqueHashes }, report.uniqueHashes) }}
      </p>
    </div>
    <div
      v-for="(file, index) in report.files"
      :key="index"
      class="flex min-w-0 flex-col gap-1"
      data-testid="evm-import-file-result"
    >
      <div class="flex min-w-0 flex-col font-medium">
        <span
          class="truncate"
          :title="scrambleData ? undefined : names[index]"
        >
          {{ scrambleData ? t('import_data.evm.file', { number: index + 1 }) : names[index] }}
        </span>
        <span
          v-if="file.kind"
          class="text-rui-text-secondary"
        >
          {{ kinds[file.kind] }}
        </span>
      </div>
      <div
        v-if="file.rows"
        class="tabular-nums text-rui-text-secondary"
      >
        {{ t('import_data.evm.file_counts', file) }}
      </div>
      <RuiAlert
        v-if="file.limit"
        type="warning"
      >
        {{ t('import_data.evm.limit', { limit: file.limit }) }}
      </RuiAlert>
      <p
        v-for="message in file.errors"
        :key="message"
        class="wrap-anywhere text-rui-error"
      >
        {{ message }}
      </p>
    </div>
    <RuiAlert
      v-for="notice in notices"
      :key="notice.label"
      type="warning"
    >
      {{ notice.message }}
      <details v-if="!scrambleData">
        <summary class="cursor-pointer font-medium">
          {{ notice.label }}
        </summary>
        <pre class="max-h-36 overflow-y-auto whitespace-pre-wrap break-all font-mono text-xs">{{ notice.hashes.join('\n') }}</pre>
      </details>
    </RuiAlert>
    <div v-if="report.failedHashes.length > 0 || report.pendingHashes.length > 0">
      {{ t('import_data.evm.retry_help') }}
      <InternalLink :to="{ name: '/settings/rpc/' }">
        {{ t('import_data.evm.rpc_settings') }}
      </InternalLink>
    </div>
    <div v-if="report.files.some(file => file.imported || file.duplicates)">
      <InternalLink :to="{ name: '/history/events/' }">
        {{ t('import_data.evm.history') }}
      </InternalLink>
    </div>
  </section>
</template>
