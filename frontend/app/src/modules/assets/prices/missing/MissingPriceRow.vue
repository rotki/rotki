<script setup lang="ts">
import type { ConfirmQuestion } from '@/modules/shell/components/confirm-question';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useIgnoredAssetOperations } from '@/modules/assets/use-ignored-asset-operations';
import { useValuationExclusionOperations } from '@/modules/assets/use-valuation-exclusion-operations';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';

const { asset } = defineProps<{
  asset: string;
}>();

const emit = defineEmits<{
  'add-price': [asset: string];
}>();

const { t } = useI18n({ useScope: 'global' });

const pending = ref<boolean>(false);
const error = ref<string>('');

const { getAssetField } = useAssetInfoRetrieval();
const { excludeFromValuation } = useValuationExclusionOperations();
const { ignoreAsset } = useIgnoredAssetOperations();

const symbol = computed<string>(() => getAssetField(asset, 'symbol') || asset);

const excludeQuestion = computed<ConfirmQuestion>(() => ({
  confirmLabel: t('missing_prices_dialog.exclude.confirm_label'),
  message: t('missing_prices_dialog.exclude.confirm_message', { symbol: get(symbol) }),
  title: t('missing_prices_dialog.exclude.confirm_title', { symbol: get(symbol) }),
}));

const ignoreQuestion = computed<ConfirmQuestion>(() => ({
  confirmLabel: t('missing_prices_dialog.ignore.label'),
  message: t('missing_prices_dialog.ignore.confirm_message', { symbol: get(symbol) }),
  title: t('missing_prices_dialog.ignore.confirm_title', { symbol: get(symbol) }),
}));

/**
 * Excludes the asset, which then drops off the list on its own; a failure stays on the row.
 *
 * @remarks
 * Ignoring reports its own failure through the existing ignore notifications, so only the
 * exclusion's failure is shown here.
 */
async function exclude(): Promise<void> {
  set(pending, true);
  set(error, '');
  const status = await excludeFromValuation(asset);
  set(pending, false);
  if (!status.success)
    set(error, t('missing_prices_dialog.exclude.error', { message: status.message }));
}

async function ignore(): Promise<void> {
  set(pending, true);
  set(error, '');
  await ignoreAsset(asset);
  set(pending, false);
}
</script>

<template>
  <div
    class="px-4 py-2"
    data-testid="missing-price-row"
  >
    <div class="flex items-center justify-between gap-4">
      <AssetDetails
        :asset="asset"
        :display="{ dense: true }"
        :actions="{ hideMenu: true }"
        class="min-w-0 max-w-70"
      />
      <div class="flex items-center gap-1 shrink-0">
        <ConfirmPopover
          :question="excludeQuestion"
          @confirm="exclude()"
        >
          <template #activator="{ attrs }">
            <RuiButton
              variant="text"
              icon
              size="sm"
              :disabled="pending"
              :title="t('missing_prices_dialog.exclude.label')"
              :aria-label="t('missing_prices_dialog.exclude.label')"
              data-testid="missing-price-exclude"
              v-bind="attrs"
            >
              <RuiIcon
                name="lu-circle-minus"
                size="16"
              />
            </RuiButton>
          </template>
        </ConfirmPopover>
        <ConfirmPopover
          :question="ignoreQuestion"
          @confirm="ignore()"
        >
          <template #activator="{ attrs }">
            <RuiButton
              variant="text"
              icon
              size="sm"
              :disabled="pending"
              :title="t('missing_prices_dialog.ignore.label')"
              :aria-label="t('missing_prices_dialog.ignore.label')"
              data-testid="missing-price-ignore"
              v-bind="attrs"
            >
              <RuiIcon
                name="lu-eye-off"
                size="16"
              />
            </RuiButton>
          </template>
        </ConfirmPopover>
        <RuiButton
          size="sm"
          color="primary"
          variant="outlined"
          :disabled="pending"
          data-testid="missing-price-add"
          @click="emit('add-price', asset)"
        >
          <template #prepend>
            <RuiIcon
              name="lu-plus"
              size="16"
            />
          </template>
          {{ t('missing_prices_dialog.add_price') }}
        </RuiButton>
      </div>
    </div>
    <div
      v-if="error"
      class="text-caption text-rui-error mt-1"
      role="alert"
      data-testid="missing-price-error"
    >
      {{ error }}
    </div>
  </div>
</template>
