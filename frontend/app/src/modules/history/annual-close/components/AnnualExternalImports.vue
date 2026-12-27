<script setup lang="ts">
import type { AnnualFormState } from '../annual-form';
import { RuiAlert, RuiButton, RuiIcon, RuiTab, RuiTabs } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, onDeactivated, ref, shallowRef, useId, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { api } from '@/modules/core/api/rotki-api';
import { type ImportSource, kusamaOrder, type KusamaRecord, manualReferences, type PaymentRecord, type Preview, recordKey } from '../annual-imports';
import AnnualImportSource from './AnnualImportSource.vue';
import AnnualIncludedRecords from './AnnualIncludedRecords.vue';
import AnnualKusamaPreview from './AnnualKusamaPreview.vue';
import AnnualPaymentPreview from './AnnualPaymentPreview.vue';

const payments = defineModel<PaymentRecord[]>('payments', { required: true });
const kusama = defineModel<KusamaRecord[]>('kusama', { required: true });
const pending = defineModel<boolean>('pending', { required: true });

const { context, errors, selectedYear, yearConflict } = defineProps<{
  context: Pick<AnnualFormState, 'year' | 'principalProtocols' | 'overrides' | 'overridesCsv' | 'settlements'>;
  errors: (path: string) => string[];
  selectedYear: string;
  yearConflict: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
const panelId = useId();
const open = ref<boolean>(false);
const source = ref<ImportSource>('payments');
const session = ref<number>(0);
const preview = shallowRef<Preview>();
const manual = computed<Set<string>>(() => manualReferences(context));
const importErrors = computed<Set<string>>(() => new Set([...errors('payments'), ...errors('kusama')]));
const backendOrigin = computed<string | undefined>(() => {
  if (!get(open))
    return undefined;
  try {
    const url = new URL(api.baseURL, window.location.href);
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.origin : undefined;
  }
  catch {
    return undefined;
  }
});

function preventImplicitSubmit(event: KeyboardEvent): void {
  if (event.target instanceof HTMLInputElement && ['text', 'search'].includes(event.target.type))
    event.preventDefault();
}

function reset(): void {
  set(session, get(session) + 1);
  set(preview, undefined);
  set(pending, false);
}

function close(): void {
  set(open, false);
  reset();
}

function show(result: Preview): void {
  set(preview, result);
  set(pending, true);
}

function applyPayments(records: PaymentRecord[]): void {
  set(payments, [...get(payments), ...records]);
  close();
}

function applyKusama(records: KusamaRecord[]): void {
  const included = get(kusama);
  set(kusama, included.length > 0 ? [...included, ...records].sort(kusamaOrder) : records);
  close();
}

function remove(key: string): void {
  set(payments, get(payments).filter(row => recordKey(row) !== key));
  set(kusama, get(kusama).filter(row => recordKey(row) !== key));
}

function clearIncluded(): void {
  set(payments, []);
  set(kusama, []);
}

watch([source, () => selectedYear, () => context.principalProtocols], reset);
onDeactivated(close);
</script>

<template>
  <div
    class="flex min-w-0 flex-col gap-3 border-t border-default pt-3"
    @keydown.enter="preventImplicitSubmit($event)"
  >
    <RuiButton
      variant="text"
      color="primary"
      class="self-start"
      :disabled="yearConflict"
      :aria-expanded="open && !yearConflict"
      :aria-controls="panelId"
      data-testid="annual-imports-toggle"
      @click="open = !open"
    >
      {{ t('history.annual_close.external.title') }}
      <template #append>
        <RuiIcon
          :name="open ? 'lu-chevron-up' : 'lu-chevron-down'"
          size="16"
        />
      </template>
    </RuiButton>
    <div
      :id="panelId"
      :hidden="!open || yearConflict"
    >
      <div
        v-if="!yearConflict && (open || pending)"
        class="flex flex-col gap-3"
      >
        <p
          class="text-body-2 text-rui-text-secondary wrap-anywhere"
          data-testid="annual-import-privacy"
        >
          {{ t('history.annual_close.external.privacy') }}
          <span
            v-if="backendOrigin"
            class="block font-medium"
          >
            {{ t('history.annual_close.external.backend', { origin: backendOrigin }) }}
          </span>
        </p>
        <RuiTabs
          v-model="source"
          variant="segmented"
          color="primary"
          :aria-label="t('history.annual_close.external.title')"
          class="max-w-full self-start"
        >
          <RuiTab
            value="payments"
            data-testid="annual-import-payments"
          >
            {{ t('history.annual_close.external.payments') }}
          </RuiTab>
          <RuiTab
            value="kusama"
            data-testid="annual-import-kusama"
          >
            {{ t('history.annual_close.external.kusama') }}
          </RuiTab>
        </RuiTabs>
        <AnnualImportSource
          v-if="!preview"
          :key="`files-${session}`"
          v-model:pending="pending"
          :year="context.year"
          :principal-protocols="context.principalProtocols"
          :source="source"
          @preview="show($event)"
          @clear="reset()"
        />
        <AnnualPaymentPreview
          v-else-if="'payments' in preview"
          v-show="context.year === selectedYear"
          :preview="preview"
          :included="payments"
          :manual="manual"
          @apply="applyPayments($event)"
          @clear="reset()"
          @remove="remove($event)"
        />
        <AnnualKusamaPreview
          v-else
          v-show="context.year === selectedYear"
          :preview="preview"
          :included="kusama"
          @apply="applyKusama($event)"
          @clear="reset()"
          @remove="remove($event)"
        />
        <span
          v-if="preview && context.year !== selectedYear"
          class="text-body-2 text-rui-error"
        >
          {{ t('history.annual_close.validation.year') }}
        </span>
      </div>
    </div>
    <RuiAlert
      v-if="yearConflict"
      type="warning"
      data-testid="annual-import-year-conflict"
    >
      {{ t('history.annual_close.external.wrong_year') }}
    </RuiAlert>
    <AnnualIncludedRecords
      :payments="payments"
      :kusama="kusama"
      editable
      :clear-only="yearConflict"
      @remove="remove($event)"
      @clear="clearIncluded()"
    />
    <p
      v-if="payments.length > 0 || kusama.length > 0"
      class="text-body-2 text-rui-text-secondary"
    >
      {{ t('history.annual_close.external.year_hint') }}
    </p>
    <p
      v-for="error in importErrors"
      :key="error"
      class="text-body-2 text-rui-error"
      role="alert"
      data-testid="annual-import-error"
    >
      {{ error }}
    </p>
  </div>
</template>
