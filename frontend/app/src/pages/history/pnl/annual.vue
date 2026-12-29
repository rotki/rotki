<script setup lang="ts">
import { RuiAlert, RuiButton, RuiIcon, RuiMenuSelect, RuiProgress, RuiSkeletonLoader } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, onMounted, ref, shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { NoteLocation } from '@/modules/core/common/notes';
import { type Draft, latestApproval, nextYear, type RevisionConflict, revisionConflict } from '@/modules/history/annual-close/annual-form';
import AnnualCloseForm from '@/modules/history/annual-close/components/AnnualCloseForm.vue';
import AnnualCloseReview from '@/modules/history/annual-close/components/AnnualCloseReview.vue';
import { type Adjustment, type AnnualDetail, type AnnualSummary, AnnualSummarySchema } from '@/modules/history/annual-close/types';
import { useAnnualCloseApi } from '@/modules/history/annual-close/use-annual-close-api';
import { useAnnualDraftGuard } from '@/modules/history/annual-close/use-annual-draft-guard';
import { ANNUAL_CLOSE_SETTINGS, annualCloseGuard } from '@/modules/settings/accounting/annual-close';
import { useScramble } from '@/modules/settings/use-scramble';
import { useSetting } from '@/modules/settings/use-setting';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';
import { useFailureSlot } from '@/modules/shell/components/named-failure';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';

definePage({
  beforeEnter: annualCloseGuard,
  meta: {
    canNavigateBack: true,
    nav: {
      icon: 'lu-calendar',
      keywords: [msg.$t('accounting_settings.annual_close.keywords')],
      labelKey: msg.$t('history.annual_close.title'),
      order: 10,
      parent: '/history/pnl/',
    },
    noteLocation: NoteLocation.HISTORY,
  },
});

type Action = 'approve' | 'delete' | 'download' | 'load';

const { t } = useI18n({ useScope: 'global' });
const busy = ref<Action>();
const detail = shallowRef<AnnualDetail>();
const dirty = ref<boolean>(false);
const draft = shallowRef<Draft>();
const revisions = shallowRef<AnnualSummary[]>([]);
const selected = ref<number>();

const { approve, calculate, calculating, deleteDraft, download, list, load } = useAnnualCloseApi();
const { clear, failure, report } = useFailureSlot();
const { scrambleData } = useScramble();
const enabled = useSetting('annualCloseEnabled');
const showReport = computed<boolean>(() => get(enabled) && !get(scrambleData));
useAnnualDraftGuard(() => !!get(draft) && get(dirty), () => get(calculating));

const choices = computed<{ identifier: number; label: string }[]>(() =>
  get(revisions).map(({ approved, identifier, issueCount, year }) => ({
    identifier,
    label: t('history.annual_close.choice', {
      identifier,
      issues: t('history.annual_close.issue_count', { count: issueCount }, issueCount),
      status: approved ? t('history.annual_close.approved') : t('history.annual_close.draft'),
      year,
    }),
  })),
);

const conflict = computed<RevisionConflict | undefined>(() => {
  const current = get(detail);
  return current && revisionConflict(get(revisions), current);
});

async function startNew(): Promise<void> {
  const year = new Date().getUTCFullYear() - 1;
  const parent = latestApproval(get(revisions), year - 1);
  if (!parent) {
    prepare({ inputs: { year } });
    return;
  }
  await run('load', t('history.annual_close.load_failed'), async () => {
    const current = get(detail);
    const previous = current?.identifier === parent.identifier ? current : await load(parent.identifier);
    if (get(showReport))
      set(draft, nextYear(previous));
  });
}

function prepare(seed: Draft): void {
  if (get(busy) || get(draft))
    return;
  clear();
  set(draft, seed);
}

function adjust(adjustment?: Adjustment): void {
  const current = get(detail);
  if (current)
    prepare({ adjustment, inputs: current.inputs, sourceId: current.identifier });
}

function rollover(): void {
  const current = get(detail);
  const seed = current && nextYear(current);
  if (seed && !get(conflict))
    prepare(seed);
}

function show(revision: AnnualDetail): void {
  if (!get(enabled))
    return;
  const summaries = get(revisions).filter(item => item.identifier !== revision.identifier);
  summaries.push(AnnualSummarySchema.parse(revision));
  set(revisions, summaries.sort((a, b) => b.identifier - a.identifier));
  set(selected, revision.identifier);
  set(detail, revision);
  set(draft, undefined);
}

async function run(action: Action, title: string, operation: () => Promise<void>): Promise<void> {
  if (!get(enabled) || get(busy) || (get(draft) && action !== 'load'))
    return;
  set(busy, action);
  clear();
  try {
    await operation();
  }
  catch (error: unknown) {
    if (!isRequestCancellation(error))
      report(title, error);
  }
  finally {
    set(busy, undefined);
  }
}

function preferredRevision(): number | undefined {
  const items = get(revisions);
  const current = get(selected);
  return items.find(item => item.identifier === current)?.identifier ?? items[0]?.identifier;
}

async function refresh(identifier?: number): Promise<void> {
  if (get(draft) && (get(calculating) || identifier !== undefined))
    return;
  await run('load', t('history.annual_close.load_failed'), async () => {
    if (identifier === undefined)
      set(revisions, await list());
    if (!get(enabled) || get(draft))
      return;

    const target = identifier ?? preferredRevision();
    set(selected, target);
    if (get(detail)?.identifier !== target)
      set(detail, undefined);
    if (target === undefined)
      set(draft, { inputs: { year: new Date().getUTCFullYear() - 1 } });
    else
      show(await load(target));
  });
}

async function approveSelected(identifier: number): Promise<void> {
  const current = get(detail);
  if (!current || current.identifier !== identifier || current.approved || get(conflict) || current.report.issues.some(issue => issue.blocking))
    return;
  await run('approve', t('history.annual_close.approve_failed'), async () => show(await approve(identifier)));
}

async function deleteSelected(identifier: number): Promise<void> {
  const current = get(detail);
  if (!get(showReport) || !current || current.identifier !== identifier || current.approved)
    return;

  await run('delete', t('history.annual_close.delete_failed'), async () => {
    await deleteDraft(identifier);
    set(detail, undefined);
    set(revisions, get(revisions).filter(item => item.identifier !== identifier));
    set(selected, undefined);
  });
  if (!get(detail) && get(showReport))
    await refresh();
}

async function downloadSelected(): Promise<void> {
  const current = get(detail);
  if (current)
    await run('download', t('history.annual_close.download_failed'), async () => download(current));
}

onMounted(async () => refresh());
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.history'), t('navigation_menu.history_sub.pnl'), t('history.annual_close.title')]">
    <template #buttons>
      <RouterLink
        :to="ANNUAL_CLOSE_SETTINGS"
        class="text-body-2 font-medium text-rui-link hover:underline"
        data-testid="annual-close-settings"
      >
        {{ t('accounting_settings.annual_close.settings') }}
      </RouterLink>
      <RouterLink
        :to="{ name: '/history/pnl/' }"
        class="text-body-2 font-medium text-rui-link hover:underline"
      >
        {{ t('history.annual_close.back') }}
      </RouterLink>
    </template>
    <RuiAlert
      v-if="!enabled"
      type="info"
    >
      {{ t('accounting_settings.annual_close.disabled') }}
    </RuiAlert>
    <RuiAlert
      v-else-if="scrambleData"
      type="info"
    >
      {{ t('history.annual_close.privacy') }}
    </RuiAlert>
    <div
      class="flex flex-col gap-4"
      :aria-busy="!!busy || calculating"
    >
      <div
        v-if="showReport && !draft"
        class="flex flex-wrap items-end gap-3"
      >
        <RuiMenuSelect
          v-if="revisions.length > 0"
          class="w-full sm:max-w-96"
          :model-value="selected"
          :options="choices"
          key-attr="identifier"
          text-attr="label"
          :label="t('history.annual_close.saved')"
          details="hidden"
          :disabled="!!busy"
          data-testid="annual-revisions"
          @update:model-value="refresh($event)"
        />
        <RuiButton
          :disabled="!!busy"
          :loading="busy === 'load'"
          variant="outlined"
          data-testid="annual-refresh"
          @click="refresh()"
        >
          <template #prepend>
            <RuiIcon name="lu-refresh-ccw" />
          </template>
          {{ t('history.annual_close.refresh') }}
        </RuiButton>
        <RuiButton
          v-if="revisions.length > 0"
          color="primary"
          class="ml-auto"
          :disabled="!!busy"
          data-testid="annual-new"
          @click="startNew()"
        >
          <template #prepend>
            <RuiIcon name="lu-plus" />
          </template>
          {{ t('history.annual_close.new') }}
        </RuiButton>
      </div>
      <FailureStrip
        v-if="showReport && failure"
        v-bind="failure"
      />
      <RuiProgress
        v-if="showReport && calculating"
        data-testid="annual-progress"
        variant="indeterminate"
        color="primary"
      />
      <KeepAlive v-if="draft">
        <AnnualCloseForm
          v-if="showReport"
          :draft="draft"
          :revisions="revisions"
          :calculate="calculate"
          :load-parent="load"
          :calculating="calculating"
          :refreshing="busy === 'load'"
          @calculated="show($event)"
          @cancel="draft = undefined"
          @dirty="dirty = $event"
          @refresh="refresh()"
        />
      </KeepAlive>
      <AnnualCloseReview
        v-else-if="showReport && detail"
        :key="`annual-review-${detail.identifier}`"
        :detail="detail"
        :conflict="conflict"
        :busy="busy"
        @adjust="adjust($event)"
        @approve="approveSelected($event)"
        @delete-draft="deleteSelected($event)"
        @download="downloadSelected()"
        @rollover="rollover()"
      />
      <RuiSkeletonLoader
        v-else-if="showReport && busy"
        class="h-56"
      />
    </div>
  </TablePageLayout>
</template>
