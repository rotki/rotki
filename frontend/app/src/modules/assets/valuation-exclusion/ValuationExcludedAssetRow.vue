<script setup lang="ts">
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { set } from '@vueuse/shared';
import { ref } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { useValuationExclusionOperations } from '@/modules/assets/use-valuation-exclusion-operations';

const { asset } = defineProps<{
  asset: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const pending = ref<boolean>(false);
const error = ref<string>('');

const { includeInValuation } = useValuationExclusionOperations();

/** Includes the asset again, which then drops off the list on its own; a failure stays on the row. */
async function include(): Promise<void> {
  set(pending, true);
  set(error, '');
  const status = await includeInValuation(asset);
  set(pending, false);
  if (!status.success)
    set(error, t('valuation_exclusion.include_error', { message: status.message }));
}
</script>

<template>
  <div
    class="px-4 py-2"
    data-testid="valuation-excluded-row"
  >
    <div class="flex items-center justify-between gap-4">
      <AssetDetails
        :asset="asset"
        :display="{ dense: true }"
        :actions="{ hideMenu: true }"
        class="min-w-0 max-w-70"
      />
      <RuiButton
        size="sm"
        color="primary"
        variant="outlined"
        class="shrink-0"
        :loading="pending"
        data-testid="valuation-excluded-include"
        @click="include()"
      >
        <template #prepend>
          <RuiIcon
            name="lu-undo-2"
            size="16"
          />
        </template>
        {{ t('valuation_exclusion.include') }}
      </RuiButton>
    </div>
    <div
      v-if="error"
      class="text-caption text-rui-error mt-1"
      role="alert"
      data-testid="valuation-excluded-error"
    >
      {{ error }}
    </div>
  </div>
</template>
