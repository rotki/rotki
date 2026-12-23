<script lang="ts" setup>
import type { ReleaseSponsor } from '@/modules/premium/release-sponsor';
import { externalLinks } from '@shared/external-links';
import { useI18n } from 'vue-i18n';
import AppImage from '@/modules/shell/components/AppImage.vue';
import ExternalLink from '@/modules/shell/components/ExternalLink.vue';

const { compact = false, sponsor } = defineProps<{
  sponsor: ReleaseSponsor;
  compact?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <div class="flex items-center justify-center w-full gap-2">
    <AppImage
      fit="cover"
      class="rounded-md overflow-hidden"
      :class="compact ? 'size-16 min-w-16' : 'size-24 min-w-24'"
      :alt="sponsor.name"
      :src="sponsor.image"
    />
    <div
      class="flex flex-col justify-between flex-1 gap-2"
      :class="{ 'px-4': !compact }"
    >
      <div
        class="text-center text-rui-text-secondary"
        :class="compact ? 'text-xs' : 'text-sm'"
      >
        {{ t('sponsorship.sponsored_by') }}
      </div>
      <div
        class="flex flex-col items-center flex-1 w-full font-bold text-center rounded-xs px-1.5 pt-0.5 pb-2.5 relative"
        :class="compact ? 'text-sm' : 'leading-6'"
      >
        <img
          src="/assets/images/ribbon.png"
          class="w-full h-full absolute top-0 left-0 object-fill"
          alt=""
        />

        <div
          class="relative text-yellow-900 max-w-[70%] px-0.5 text-center truncate"
          :title="sponsor.name"
          data-testid="sponsorship-name"
        >
          {{ sponsor.name }}
        </div>
      </div>
      <div class="w-full flex justify-center">
        <ExternalLink
          color="primary"
          class="text-xs text-center whitespace-pre-line"
          :url="externalLinks.sponsor"
        >
          {{ t('sponsorship.sponsor') }}
        </ExternalLink>
      </div>
    </div>
  </div>
</template>
