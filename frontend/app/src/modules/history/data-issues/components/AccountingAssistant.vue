<script setup lang="ts">
import type { PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { PremiumFeature, useFeatureAccess } from '@/modules/premium/use-feature-access';
import InternalLink from '@/modules/shell/components/InternalLink.vue';

const { busy = false, context } = defineProps<{
  busy?: boolean;
  context: 'triage' | { id: number; kind: string } | { report: 'readiness' | 'drivers'; filter: PnlSummaryFilter };
}>();

const { t } = useI18n({ useScope: 'global' });
const expanded = ref<boolean>(false);
const feedback = ref<string>('');
const { allowed } = useFeatureAccess(PremiumFeature.MCP);

const summary = computed<{ title: string; hint: string }>(() => {
  if (context === 'triage')
    return { title: t('ai_assistant.triage'), hint: t('ai_assistant.triage_hint') };
  if ('report' in context) {
    return context.report === 'readiness'
      ? { title: t('ai_assistant.pnl_readiness'), hint: t('ai_assistant.pnl_readiness_hint') }
      : { title: t('ai_assistant.pnl_drivers'), hint: t('ai_assistant.pnl_drivers_hint') };
  }
  if (context.kind === IssueKind.MISSING_COST_BASIS)
    return { title: t('ai_assistant.acquisition_title'), hint: t('ai_assistant.acquisition_hint') };
  return { title: t('ai_assistant.explain'), hint: t('ai_assistant.explain_hint') };
});

/** MCP account arguments require an anonymous reference, never a raw wallet label. */
const unsupportedFilters = computed<boolean>(() => {
  if (context === 'triage' || !('report' in context))
    return false;
  const { asset, location, fromTimestamp, toTimestamp, ...unsupported } = context.filter;
  return Object.keys(unsupported).length > 0;
});

const prompt = computed<string>(() => {
  const boundary = t('ai_assistant.boundary');
  if (context === 'triage')
    return `${boundary} ${t('ai_assistant.triage_prompt')}`;

  if ('report' in context) {
    const { asset, fromTimestamp, location, toTimestamp } = context.filter;
    const period = JSON.stringify({ asset, from_timestamp: fromTimestamp, location, to_timestamp: toTimestamp });
    const request = context.report === 'readiness'
      ? t('ai_assistant.pnl_readiness_prompt', { period })
      : t('ai_assistant.pnl_drivers_prompt', { period });
    return `${boundary} ${request}`;
  }

  return [
    boundary,
    t('ai_assistant.issue_prompt', { id: context.id }),
    investigation(context.kind),
    t('ai_assistant.next_steps'),
  ].join(' ');
});

function investigation(kind: string): string {
  switch (kind) {
    case IssueKind.NEGATIVE_BALANCE:
    case IssueKind.CURRENT_BALANCE_MISMATCH:
      return t('ai_assistant.balance');
    case IssueKind.MISSING_COST_BASIS:
      return t('ai_assistant.cost_basis');
    case IssueKind.MISSING_PRICE:
      return t('ai_assistant.price');
    case IssueKind.UNMATCHED_BRIDGE:
    case IssueKind.UNMATCHED_EXCHANGE_TRANSFER:
      return t('ai_assistant.transfer');
    default:
      return t('ai_assistant.transaction');
  }
}

async function copyPrompt(): Promise<void> {
  const text = get(prompt);
  try {
    await navigator.clipboard.writeText(text);
    if (text === get(prompt))
      set(feedback, t('ai_assistant.copied'));
  }
  catch {
    if (text === get(prompt))
      set(feedback, t('ai_assistant.copy_failed'));
  }
}

watch([prompt, expanded], () => set(feedback, ''));
</script>

<template>
  <div
    class="flex flex-col items-start gap-2 text-sm"
    :class="{ 'opacity-60': busy }"
    :aria-busy="busy"
    :inert="busy"
  >
    <button
      type="button"
      class="assistant-wash flex w-full max-w-3xl items-center justify-between gap-3 p-3 text-left hover:bg-rui-hover"
      :aria-expanded="expanded"
      data-testid="accounting-assistant-toggle"
      @click="expanded = !expanded"
    >
      <span class="flex flex-col gap-1">
        <span class="font-medium">{{ summary.title }}</span>
        <span class="text-rui-text-secondary dark:text-rui-grey-300">{{ summary.hint }}</span>
      </span>
      <RuiIcon
        :name="expanded ? 'lu-chevron-up' : 'lu-chevron-down'"
        size="16"
        class="shrink-0"
      />
    </button>
    <div
      v-if="expanded && unsupportedFilters"
      class="text-rui-text-secondary"
    >
      {{ t('ai_assistant.pnl_filters_unsupported') }}
    </div>
    <div
      v-else-if="expanded"
      class="flex w-full max-w-3xl flex-col gap-2"
    >
      <p class="text-rui-text-secondary">
        {{ allowed ? t('ai_assistant.paste') : t('ai_assistant.premium') }}
      </p>
      <div class="overflow-hidden rounded-lg border border-default bg-rui-grey-50 dark:bg-rui-grey-900">
        <div class="h-0.5 bg-assistant-spectrum" />
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-default px-3 py-2">
          <span class="text-sm font-medium">{{ t('ai_assistant.prompt_label') }}</span>
          <RuiButton
            v-if="allowed"
            color="primary"
            size="sm"
            data-testid="accounting-assistant-copy"
            @click="copyPrompt()"
          >
            <template #prepend>
              <RuiIcon
                name="lu-copy"
                size="14"
              />
            </template>
            {{ t('ai_assistant.copy') }}
          </RuiButton>
        </div>
        <code
          class="block select-text whitespace-pre-wrap break-words p-3 font-mono text-sm leading-6"
          data-testid="accounting-assistant-preview"
        >
          {{ prompt }}
        </code>
      </div>
      <span
        role="status"
        class="empty:hidden"
      >
        {{ feedback }}
      </span>
      <InternalLink
        class="self-start"
        :to="{ name: '/settings/mcp/' }"
      >
        {{ t('ai_assistant.setup') }}
      </InternalLink>
    </div>
  </div>
</template>
