<script setup lang="ts">
import type { AssetUpdateConflictResult, ConflictResolution } from '@/modules/assets/types';
import type { ConflictResolutionStrategy } from '@/modules/core/common/common-types';
import { RuiAlert, RuiButton, RuiCard, RuiRadio, RuiRadioGroup, RuiTextField } from '@rotki/ui-library';
import { useIntersectionObserver } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import StageLayout from '@/modules/auth/stage/StageLayout.vue';
import AssetConflictReviewRow from '@/modules/auth/unlock-flow/AssetConflictReviewRow.vue';
import { useRowWindow } from '@/modules/auth/unlock-flow/use-row-window';
import { uniqueObjects } from '@/modules/core/common/data/data';
import { useAssetConflictResolution } from '@/modules/shell/app/use-asset-conflict-resolution';

const { conflicts, version } = defineProps<{
  conflicts: AssetUpdateConflictResult[];
  /** The asset database version the update stops at. */
  version: number;
}>();

const emit = defineEmits<{
  resolve: [resolution: ConflictResolution];
  skip: [];
}>();

const { t } = useI18n({ useScope: 'global' });

/** Settle every asset one way, or pick per asset. */
type Choice = ConflictResolutionStrategy | 'manual';

const choice = ref<Choice>('remote');

const {
  duplicateIdentifiers,
  enableManualResolution,
  modelResolution,
  onStrategyChange,
  setResolution,
  valid,
  warnDuplicate,
} = useAssetConflictResolution(() => conflicts);

const manual = computed<boolean>(() => get(choice) === 'manual');

/** One entry per asset, so an identifier the update sent twice gets one row and is counted once. */
const uniqueConflicts = computed<AssetUpdateConflictResult[]>(() => uniqueObjects(conflicts, ({ identifier }) => identifier));

/** How many rows render at first and per step as the list scrolls, so a long update opens fast. */
const BATCH_SIZE = 20;

/** Below this many assets the whole list fits a glance, so there is no search to show. */
const SEARCH_THRESHOLD = 10;

const search = ref<string>('');
const rendered = ref<number>(BATCH_SIZE);
const listRef = useTemplateRef<HTMLElement>('list');
const sentinelRef = useTemplateRef<HTMLElement>('sentinel');

const searchable = computed<boolean>(() => get(uniqueConflicts).length > SEARCH_THRESHOLD);

/** Each asset's identifier, names and symbols lowercased once, so a keystroke only runs `includes`. */
const searchIndex = computed<{ conflict: AssetUpdateConflictResult; text: string }[]>(() =>
  get(uniqueConflicts).map(conflict => ({
    conflict,
    text: [conflict.identifier, conflict.local.name, conflict.local.symbol, conflict.remote.name, conflict.remote.symbol]
      .filter(Boolean)
      .join('\n')
      .toLocaleLowerCase(),
  })));

/** The assets whose name, symbol or identifier, on either side, contain the search text. */
const filtered = computed<AssetUpdateConflictResult[]>(() => {
  const query = get(search).trim().toLocaleLowerCase();
  if (!query)
    return get(uniqueConflicts);
  return get(searchIndex).filter(({ text }) => text.includes(query)).map(({ conflict }) => conflict);
});

const visible = computed<AssetUpdateConflictResult[]>(() => get(filtered).slice(0, get(rendered)));

const hasMore = computed<boolean>(() => get(rendered) < get(filtered).length);

/** How many assets conflict, or how many of them match while a search narrows the list. */
const totalLabel = computed<string>(() => {
  const total = get(uniqueConflicts).length;
  const matching = get(filtered).length;
  if (get(search).trim() && matching !== total)
    return t('unlock_flow.asset_update.conflicts.review.matching', { matching, total }, total);
  return t('unlock_flow.asset_update.conflicts.review.total', { total }, total);
});

// Rows 800px past the list's viewport give way to a placeholder, bounding a long list's page size.
const { far, heightOf, reset: resetWindow, rowRef } = useRowWindow(listRef, '800px 0px');

// A new search starts from the top with one batch again.
watch(filtered, () => {
  set(rendered, BATCH_SIZE);
  resetWindow();
});

// Renders the next batch once the end of the list comes near, inside the list's own scroll area.
useIntersectionObserver(sentinelRef, ([entry]) => {
  if (entry?.isIntersecting && get(hasMore))
    set(rendered, get(rendered) + BATCH_SIZE);
}, { root: listRef, rootMargin: '200px' });

const choices = computed<{ value: Choice; label: string; hint: string }[]>(() => [
  { hint: t('unlock_flow.asset_update.conflicts.choice.remote_hint'), label: t('unlock_flow.asset_update.conflicts.choice.remote'), value: 'remote' },
  { hint: t('unlock_flow.asset_update.conflicts.choice.local_hint'), label: t('unlock_flow.asset_update.conflicts.choice.local'), value: 'local' },
  { hint: t('unlock_flow.asset_update.conflicts.choice.manual_hint'), label: t('unlock_flow.asset_update.conflicts.choice.manual'), value: 'manual' },
]);

watch(choice, (current) => {
  if (current === 'manual')
    enableManualResolution();
  else
    setResolution(current);
});

/** How many assets are set to keep the local edit, which the review header reports. */
const keptLocal = computed<number>(() => Object.values(get(modelResolution)).filter(strategy => strategy === 'local').length);

function choose(identifier: string, strategy: ConflictResolutionStrategy): void {
  modelResolution.value[identifier] = strategy;
  onStrategyChange(strategy);
}

// Starts on the default choice right away, so Apply is ready on the first render.
setResolution('remote');
</script>

<template>
  <StageLayout
    wide
    data-testid="asset-conflicts"
  >
    <template #title>
      {{ t('unlock_flow.asset_update.conflicts.title') }}
    </template>
    <template #subtitle>
      {{ t('unlock_flow.asset_update.conflicts.subtitle', { count: uniqueConflicts.length, version }, uniqueConflicts.length) }}
    </template>

    <RuiAlert
      v-if="warnDuplicate"
      type="warning"
      data-testid="asset-conflicts-duplicate"
    >
      <i18n-t
        scope="global"
        keypath="conflict_dialog.duplicate_warn"
        tag="span"
      >
        <template #identifiers>
          <strong>{{ duplicateIdentifiers.join(', ') }}</strong>
        </template>
      </i18n-t>
    </RuiAlert>

    <RuiCard variant="outlined">
      <RuiRadioGroup
        v-model="choice"
        color="primary"
        details="hidden"
        class="flex flex-col gap-2"
        data-testid="asset-conflicts-choice"
      >
        <RuiRadio
          v-for="option in choices"
          :key="option.value"
          :value="option.value"
          details="hidden"
        >
          <span class="flex flex-col">
            <span class="text-body-2 font-medium">{{ option.label }}</span>
            <span class="text-caption text-rui-text-secondary">{{ option.hint }}</span>
          </span>
        </RuiRadio>
      </RuiRadioGroup>
    </RuiCard>

    <RuiCard
      v-if="manual"
      variant="outlined"
      no-padding
      class="overflow-hidden"
    >
      <div class="px-4 py-3 border-b border-default flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 text-body-2">
        <span
          class="font-medium tabular-nums"
          data-testid="asset-conflicts-total"
        >
          {{ totalLabel }}
        </span>
        <span
          class="text-rui-text-secondary tabular-nums"
          aria-live="polite"
          data-testid="asset-conflicts-summary"
        >
          {{ t('unlock_flow.asset_update.conflicts.review.summary', { local: keptLocal, remote: uniqueConflicts.length - keptLocal }) }}
        </span>
      </div>
      <div
        v-if="searchable"
        class="px-4 py-3 border-b border-default"
      >
        <RuiTextField
          v-model="search"
          dense
          color="primary"
          prepend-icon="lu-search"
          details="hidden"
          clearable
          :label="t('unlock_flow.asset_update.conflicts.review.search')"
          data-testid="asset-conflicts-search"
        />
      </div>
      <ul
        ref="list"
        class="m-0 p-0 list-none divide-y divide-default max-h-[50vh] overflow-y-auto"
        data-testid="asset-conflicts-list"
      >
        <li
          v-if="filtered.length > 0"
          class="sticky top-0 z-1 px-4 py-2 grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)_minmax(0,3fr)] gap-x-3 bg-rui-grey-50 dark:bg-rui-grey-900 text-caption font-medium text-rui-text-secondary"
          aria-hidden="true"
          data-testid="asset-conflicts-columns"
        >
          <span>{{ t('unlock_flow.asset_update.conflicts.review.field') }}</span>
          <!-- Inset by the value columns' padding and border, so each heading sits over its values. -->
          <span class="pl-2.25">{{ t('unlock_flow.asset_update.conflicts.review.local') }}</span>
          <span class="pl-2.25">{{ t('unlock_flow.asset_update.conflicts.review.remote') }}</span>
        </li>
        <template
          v-for="conflict in visible"
          :key="conflict.identifier"
        >
          <li
            v-if="far.has(conflict.identifier)"
            :ref="rowRef(conflict.identifier)"
            :style="{ height: `${heightOf(conflict.identifier) ?? 0}px` }"
            aria-hidden="true"
            data-testid="asset-conflict-placeholder"
          />
          <AssetConflictReviewRow
            v-else
            :ref="rowRef(conflict.identifier)"
            :conflict="conflict"
            :strategy="modelResolution[conflict.identifier]"
            @choose="choose(conflict.identifier, $event)"
          />
        </template>
        <li
          v-if="hasMore"
          ref="sentinel"
          class="h-px"
          aria-hidden="true"
          data-testid="asset-conflicts-more"
        />
        <li
          v-if="filtered.length === 0"
          class="p-4 text-body-2 text-rui-text-secondary"
          data-testid="asset-conflicts-no-match"
        >
          {{ t('unlock_flow.asset_update.conflicts.review.no_match') }}
        </li>
      </ul>
    </RuiCard>

    <template #actions>
      <RuiButton
        color="primary"
        :disabled="!valid"
        data-testid="asset-conflicts-apply"
        @click="emit('resolve', modelResolution)"
      >
        {{ t('unlock_flow.asset_update.conflicts.actions.apply') }}
      </RuiButton>
      <RuiButton
        variant="outlined"
        color="primary"
        data-testid="asset-conflicts-skip"
        @click="emit('skip')"
      >
        {{ t('unlock_flow.asset_update.conflicts.actions.skip') }}
      </RuiButton>
    </template>
  </StageLayout>
</template>
