<script setup lang="ts">
import type { SupportedAsset } from '@rotki/common';
import type { AssetUpdateConflictResult } from '@/modules/assets/types';
import type { ConflictResolutionStrategy } from '@/modules/core/common/common-types';
import { RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetConflictValue from '@/modules/shell/app/AssetConflictValue.vue';
import ConflictAssetIcon from '@/modules/shell/app/ConflictAssetIcon.vue';
import ConflictCopyText from '@/modules/shell/app/ConflictCopyText.vue';
import { getConflictFields, isDiff } from '@/modules/shell/app/use-asset-conflict-resolution';
import { useAssetFieldLabel } from '@/modules/shell/app/use-asset-field-label';

const { conflict, strategy } = defineProps<{
  conflict: AssetUpdateConflictResult;
  /** The side chosen for this asset, whose column reads as selected. */
  strategy?: ConflictResolutionStrategy;
}>();

const emit = defineEmits<{
  choose: [strategy: ConflictResolutionStrategy];
}>();

const { t } = useI18n({ useScope: 'global' });
const fieldLabel = useAssetFieldLabel();

const symbol = computed<string | undefined>(() => conflict.remote.symbol ?? conflict.local.symbol ?? undefined);

const name = computed<string>(() => {
  const { local, remote } = conflict;
  const assetName = remote.name ?? local.name;
  const assetSymbol = get(symbol);
  if (assetName && assetSymbol)
    return `${assetName} (${assetSymbol})`;
  return assetName ?? assetSymbol ?? conflict.identifier;
});

/** The fields the two sides disagree on; all of them when nothing differs, so the row is never empty. */
const fields = computed<(keyof SupportedAsset)[]>(() => {
  const all = getConflictFields(conflict);
  const differing = all.filter(field => isDiff(conflict, field));
  return differing.length > 0 ? differing : all;
});

/**
 * Each column spans the choice line plus one line per field, and shares those lines with the other
 * columns through a subgrid, so a label and both of its values stay on one line.
 */
const span = computed<{ gridRow: string }>(() => ({ gridRow: `span ${get(fields).length + 1}` }));

const sides = computed<{ value: ConflictResolutionStrategy; label: string }[]>(() => [
  { label: t('unlock_flow.asset_update.conflicts.review.keep_local'), value: 'local' },
  { label: t('unlock_flow.asset_update.conflicts.review.use_remote'), value: 'remote' },
]);
</script>

<template>
  <li
    class="p-4 flex flex-col gap-3"
    data-testid="asset-conflict"
  >
    <div class="flex items-center gap-3 min-w-0">
      <ConflictAssetIcon
        :identifier="conflict.identifier"
        :symbol="symbol"
        :address="conflict.remote.address ?? conflict.local.address"
        size="32px"
      />
      <div class="min-w-0">
        <div class="text-body-1 font-medium break-words">
          {{ name }}
        </div>
        <ConflictCopyText
          class="text-rui-text-secondary"
          :text="conflict.identifier"
          :head="8"
          :tail="6"
        />
      </div>
    </div>

    <!-- Same columns as the list header in AssetConflictStage, so the two line up. -->
    <div
      role="radiogroup"
      class="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)_minmax(0,3fr)] gap-x-3 gap-y-1.5 text-body-2"
      :aria-label="t('unlock_flow.asset_update.conflicts.review.choice_label', { name })"
    >
      <div
        class="grid grid-rows-subgrid items-baseline py-1.5"
        :style="span"
      >
        <span aria-hidden="true" />
        <span
          v-for="field in fields"
          :key="field"
          class="text-caption font-medium uppercase tracking-wide text-rui-text-secondary break-words"
          data-testid="asset-conflict-field"
        >
          {{ fieldLabel(field) }}
        </span>
      </div>
      <div
        v-for="side in sides"
        :key="side.value"
        role="radio"
        tabindex="0"
        class="grid grid-rows-subgrid items-baseline py-1.5 px-2 rounded-md border cursor-pointer transition-colors outline-none focus-visible:ring-2 focus-visible:ring-rui-primary"
        :class="strategy === side.value
          ? 'border-rui-primary bg-rui-primary/5 text-rui-text'
          : 'border-transparent text-rui-text-secondary hover:bg-rui-grey-100 dark:hover:bg-rui-grey-800'"
        :style="span"
        :aria-checked="strategy === side.value"
        :aria-label="side.label"
        :data-side="side.value"
        @click="emit('choose', side.value)"
        @keydown.enter.space.prevent="emit('choose', side.value)"
      >
        <span
          class="flex items-center gap-1.5 font-medium"
          :class="{ 'text-rui-primary': strategy === side.value }"
        >
          <RuiIcon
            :name="strategy === side.value ? 'lu-circle-dot' : 'lu-circle'"
            size="16"
          />
          {{ side.label }}
        </span>
        <span
          v-for="field in fields"
          :key="field"
          class="min-w-0"
        >
          <AssetConflictValue
            :field="field"
            :value="conflict[side.value][field]"
            :other="conflict[side.value === 'local' ? 'remote' : 'local'][field]"
            :parent="conflict.identifier"
          />
        </span>
      </div>
    </div>
  </li>
</template>
