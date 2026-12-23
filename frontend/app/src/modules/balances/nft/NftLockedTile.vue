<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import { RuiIcon } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { usePlanUpgradeLink } from '@/modules/premium/use-plan-upgrade-link';
import ExternalLink from '@/modules/shell/components/ExternalLink.vue';

defineProps<{
  /** How many NFTs the plan leaves out here. */
  count: number;
  /** Their value, in the main currency. */
  value: BigNumber;
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
const { upgradeText, upgradeUrl } = usePlanUpgradeLink();
</script>

<template>
  <div
    class="flex h-full flex-col overflow-hidden rounded-rui-card border-2 border-dashed border-default"
    data-testid="nft-locked-tile"
  >
    <!-- The shape of a card, so the tile sits in the grid like one, also on a row of its own. -->
    <div
      class="relative flex aspect-square w-full items-center justify-center bg-rui-grey-100 dark:bg-rui-grey-900"
      aria-hidden="true"
    >
      <div class="absolute size-1/2 translate-x-3 -translate-y-3 rounded-md border border-default bg-rui-grey-200 dark:bg-rui-grey-800" />
      <div class="absolute size-1/2 translate-x-1.5 -translate-y-1.5 rounded-md border border-default bg-rui-grey-200 dark:bg-rui-grey-800" />
      <div class="relative flex size-1/2 items-center justify-center rounded-md border border-default bg-rui-surface text-rui-text-secondary">
        <RuiIcon
          name="lu-lock-keyhole"
          size="24"
        />
      </div>
    </div>
    <div class="flex flex-1 flex-col gap-1 p-4">
      <div class="text-body-1 font-medium">
        {{ t('nft_gallery.locked.more', { count: formatCount(count) }, count) }}
      </div>
      <i18n-t
        v-if="value.gt(0)"
        scope="global"
        keypath="nft_gallery.locked.worth"
        tag="div"
        class="text-body-2 text-rui-text-secondary"
      >
        <template #value>
          <FiatDisplay
            class="inline font-medium text-rui-text"
            :value="value"
          />
        </template>
      </i18n-t>
      <ExternalLink
        class="mt-auto pt-3 font-medium"
        :text="upgradeText"
        :url="upgradeUrl"
        premium
        color="primary"
      />
    </div>
  </div>
</template>
