<script lang="ts" setup>
import { storeToRefs } from 'pinia';
import { useI18n } from 'vue-i18n';
import { useMainStore } from '@/modules/core/common/use-main-store';
import { RELEASE_SPONSOR } from '@/modules/premium/release-sponsor';
import ReleaseSponsorCard from '@/modules/premium/ReleaseSponsorCard.vue';
import SponsorSlotCard from '@/modules/premium/SponsorSlotCard.vue';

const { drawer = false } = defineProps<{
  drawer?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });

const { appVersion: version } = storeToRefs(useMainStore());

/** Demo mode is for documentation screenshots, which must not advertise anyone. */
const isDemoMode = import.meta.env.VITE_DEMO_MODE !== undefined;
</script>

<template>
  <div class="flex flex-col gap-1.5 w-100 max-w-full mx-auto">
    <template v-if="!isDemoMode">
      <ReleaseSponsorCard
        v-if="RELEASE_SPONSOR"
        :sponsor="RELEASE_SPONSOR"
        :compact="drawer"
      />
      <SponsorSlotCard
        v-else
        :compact="drawer"
      />
    </template>
    <div
      class="text-center tabular-nums"
      :class="drawer ? 'text-xs text-rui-text-disabled' : 'text-sm text-rui-text-secondary'"
      data-testid="sponsorship-version"
    >
      {{ t('sponsorship.version', { version }) }}
    </div>
  </div>
</template>
