<script setup lang="ts">
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { isErr } from 'plainfp/result';
import { shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAssetsApi } from '@/modules/assets/api/use-assets-api';
import { nftMetadataActivity } from '@/modules/assets/assets.activity';
import { NftMetadataStatus } from '@/modules/assets/nfts';
import { useAssetInfoCache } from '@/modules/assets/use-asset-info-cache';
import { isActionable } from '@/modules/core/tasks/task-result';
import { useNativeTask } from '@/modules/task-center/use-native-task';

const { compact = false, identifier } = defineProps<{ compact?: boolean; identifier: string }>();
const emit = defineEmits<{ updated: [] }>();

const { t } = useI18n({ useScope: 'global' });
const loading = shallowRef<boolean>(false);
const error = shallowRef<string>('');
const { invalidateNftMetadata } = useAssetInfoCache();
const { retryNftMetadata } = useAssetsApi();
const { submitTask } = useNativeTask();

async function retry(): Promise<void> {
  if (get(loading))
    return;

  set(loading, true);
  set(error, '');
  try {
    const outcome = await submitTask<string>({
      id: nftMetadataActivity.id(identifier),
      kind: nftMetadataActivity.kind,
      run: async ({ runTask }) => runTask<string>(async () => retryNftMetadata(identifier)),
      title: t('nft_gallery.retry_metadata'),
    });
    if (isErr(outcome)) {
      if (isActionable(outcome.error))
        set(error, outcome.error.message);
      return;
    }

    const status = NftMetadataStatus.safeParse(outcome.value);
    if (status.data === 'fetched')
      invalidateNftMetadata(identifier);

    if (status.data === 'fetched' || status.data === 'blocked')
      emit('updated');
    else
      set(error, t('nft_gallery.metadata_unavailable'));
  }
  finally {
    set(loading, false);
  }
}
</script>

<template>
  <div :class="{ 'mt-2': !compact }">
    <RuiTooltip
      v-if="compact"
      :open-delay="300"
    >
      <template #activator>
        <RuiButton
          icon
          size="sm"
          variant="text"
          color="primary"
          :aria-label="t('nft_gallery.retry_metadata')"
          :loading="loading"
          :disabled="loading"
          data-testid="nft-retry-metadata"
          @click="retry()"
        >
          <RuiIcon
            name="lu-refresh-cw"
            size="16"
          />
        </RuiButton>
      </template>
      {{ t('nft_gallery.retry_metadata') }}
    </RuiTooltip>
    <RuiButton
      v-else
      size="sm"
      variant="outlined"
      :loading="loading"
      :disabled="loading"
      data-testid="nft-retry-metadata"
      @click="retry()"
    >
      {{ t('nft_gallery.retry_metadata') }}
    </RuiButton>
    <p
      v-if="error"
      class="mt-1 text-caption text-rui-error break-words"
      role="alert"
    >
      {{ error }}
    </p>
  </div>
</template>
