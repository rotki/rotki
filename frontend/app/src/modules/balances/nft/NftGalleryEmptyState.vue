<script setup lang="ts">
import { useI18n } from 'vue-i18n';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';

const { error } = defineProps<{
  error: string;
}>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <NoDataScreen
    :icon="error ? 'lu-image-off' : 'lu-image'"
    data-testid="nft-gallery-empty"
  >
    <template #title>
      {{ error ? t('nft_gallery.error_title') : t('nft_gallery.empty_title') }}
    </template>
    {{ error ? error : t('nft_gallery.empty_subtitle') }}
  </NoDataScreen>
</template>
