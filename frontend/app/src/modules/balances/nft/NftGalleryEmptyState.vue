<script setup lang="ts">
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';

const { error } = defineProps<{
  error: string;
}>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <div class="rounded-rui-card border border-rui-divider bg-rui-surface">
    <NoDataScreen
      :icon="error ? 'lu-image-off' : 'lu-image'"
      data-testid="nft-gallery-empty"
    >
      <template #title>
        {{ error ? t('nft_gallery.error_title') : t('nft_gallery.empty_title') }}
      </template>
      {{ error ? error : t('nft_gallery.empty_subtitle') }}
      <template
        v-if="!error"
        #actions
      >
        <RouterLink :to="{ name: '/history/' }">
          <RuiButton
            color="primary"
            data-testid="nft-gallery-empty-history"
          >
            <template #prepend>
              <RuiIcon
                name="lu-history"
                size="16"
              />
            </template>
            {{ t('nft_gallery.empty_actions.history') }}
          </RuiButton>
        </RouterLink>
        <RouterLink :to="{ name: '/accounts/evm/[[tab]]', params: { tab: 'accounts' } }">
          <RuiButton
            variant="outlined"
            color="primary"
            data-testid="nft-gallery-empty-accounts"
          >
            <template #prepend>
              <RuiIcon
                name="lu-wallet"
                size="16"
              />
            </template>
            {{ t('nft_gallery.empty_actions.accounts') }}
          </RuiButton>
        </RouterLink>
      </template>
    </NoDataScreen>
  </div>
</template>
