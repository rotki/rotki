<script setup lang="ts">
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';
import { useLinks } from '@/modules/shell/layout/use-links';

const { text = '', url } = defineProps<{
  text?: string;
  url: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const { href, onLinkClick } = useLinks(() => url);
</script>

<template>
  <RuiTooltip
    :options="{ placement: 'top' }"
    :open-delay="400"
  >
    <template #activator>
      <RuiButton
        size="sm"
        variant="text"
        :icon="!text"
        :aria-label="text ? undefined : t('hash_link.open_link')"
        color="primary"
        tag="a"
        :href="href"
        target="_blank"
        @click="onLinkClick()"
      >
        <span v-if="text">
          {{ text }}
        </span>
        <template #append>
          <RuiIcon
            name="lu-external-link"
            :size="16"
          />
        </template>
      </RuiButton>
    </template>
    <span>{{ url }}</span>
  </RuiTooltip>
</template>
