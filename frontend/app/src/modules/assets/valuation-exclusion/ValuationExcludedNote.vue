<script setup lang="ts">
import { RuiButton, RuiCard, RuiDialog, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import ValuationExcludedAssetRow from '@/modules/assets/valuation-exclusion/ValuationExcludedAssetRow.vue';

const { t } = useI18n({ useScope: 'global' });

const open = ref<boolean>(false);

const { valuationExcludedAssets } = storeToRefs(useAssetsStore());

const count = computed<number>(() => get(valuationExcludedAssets).length);

/** Closes the dialog once its last asset is included again, since nothing is left to manage. */
watch(count, (current) => {
  if (current === 0)
    set(open, false);
});
</script>

<template>
  <div
    v-if="count > 0"
    data-testid="valuation-excluded-note"
  >
    <div class="flex flex-wrap items-center gap-x-2 text-body-2 text-rui-text-secondary">
      <RuiIcon
        name="lu-circle-minus"
        size="16"
      />
      <span>{{ t('valuation_exclusion.note', { count }, count) }}</span>
      <RuiButton
        variant="text"
        color="primary"
        size="sm"
        data-testid="valuation-excluded-manage"
        @click="open = true"
      >
        {{ t('valuation_exclusion.manage') }}
      </RuiButton>
    </div>

    <RuiDialog
      v-model="open"
      max-width="600"
    >
      <RuiCard data-testid="valuation-excluded-dialog">
        <template #header>
          {{ t('valuation_exclusion.title') }}
        </template>

        <div class="text-body-2 text-rui-text-secondary mb-4">
          {{ t('valuation_exclusion.description') }}
        </div>

        <div class="border border-rui-grey-300 dark:border-rui-grey-800 rounded-sm overflow-hidden divide-y divide-rui-grey-200 dark:divide-rui-grey-800 max-h-90 overflow-y-auto">
          <ValuationExcludedAssetRow
            v-for="asset in valuationExcludedAssets"
            :key="asset"
            :asset="asset"
          />
        </div>

        <template #footer>
          <div class="grow" />
          <RuiButton
            color="primary"
            @click="open = false"
          >
            {{ t('common.actions.close') }}
          </RuiButton>
        </template>
      </RuiCard>
    </RuiDialog>
  </div>
</template>
