<script lang="ts" setup>
import { RuiIcon } from '@rotki/ui-library';
import { externalLinks } from '@shared/external-links';
import { useI18n } from 'vue-i18n';
import ExternalLink from '@/modules/shell/components/ExternalLink.vue';

const { compact = false } = defineProps<{
  compact?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <div
    class="group relative flex items-center w-full"
    :class="compact ? 'gap-3' : 'gap-5'"
    data-testid="sponsorship-placeholder"
  >
    <div
      class="flex items-center justify-center shrink-0 rounded-md border border-dashed border-rui-grey-400 text-rui-text-disabled transition-colors group-hover:border-rui-primary group-hover:text-rui-primary motion-reduce:transition-none dark:border-rui-grey-700 dark:group-hover:border-rui-primary-lighter dark:group-hover:text-rui-primary-lighter"
      :class="compact ? 'size-16' : 'size-24'"
    >
      <RuiIcon
        name="lu-image-plus"
        :size="compact ? 24 : 32"
      />
    </div>
    <div class="flex flex-col flex-1 min-w-0 gap-1">
      <div
        class="font-bold text-rui-text"
        :class="compact ? 'text-sm' : 'text-lg leading-6'"
      >
        {{ t('sponsorship.placeholder') }}
      </div>
      <!-- The link's ::after covers the card, so the whole card is one click target and one tab stop. -->
      <ExternalLink
        class="text-xs text-left after:absolute after:inset-0 dark:text-rui-primary-lighter dark:hover:text-rui-primary-lighter"
        :url="externalLinks.sponsorPlaceholder"
      >
        {{ t('sponsorship.sponsor') }}
      </ExternalLink>
    </div>
  </div>
</template>
