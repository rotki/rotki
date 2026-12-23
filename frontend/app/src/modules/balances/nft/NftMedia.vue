<script setup lang="ts">
import type { GalleryNft } from '@/modules/assets/nfts';
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, type StyleValue } from 'vue';
import { useI18n } from 'vue-i18n';
import { useNftDomainWhitelist } from '@/modules/balances/nft/use-nft-domain-whitelist';
import { useNftImage } from '@/modules/balances/nft/use-nft-image';
import { useNftMediaSource } from '@/modules/balances/nft/use-nft-media';
import AppImage from '@/modules/shell/components/AppImage.vue';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';

const { allowApproval = false, compact = false, item } = defineProps<{
  item: GalleryNft;
  /** Offers to allow the domain of a blocked image. Each NFT asks on its own card, never a collection. */
  allowApproval?: boolean;
  /** Small, so the domain of a blocked image is left out. */
  compact?: boolean;
}>();

const imageUrlSource = computed<string | null>(() => item.imageUrl);

const { isVideo, onMediaError, renderedMedia, shouldRender } = useNftImage(imageUrlSource);

/** The server of the metadata, which has to be allowed before the image is even known. */
const metadataServer = computed<string | null>(() => (item.blockedDomain ? `https://${item.blockedDomain}` : null));
const { source: allowedMetadataServer } = useNftMediaSource(metadataServer);

const isMetadataBlocked = computed<boolean>(() => !!get(metadataServer) && !get(allowedMetadataServer));
const isBlocked = computed<boolean>(() => get(isMetadataBlocked) || !get(shouldRender));

/** No image at all, as opposed to one that waits for the user to allow its domain. */
const isMissing = computed<boolean>(() => !get(isBlocked) && !item.imageUrl);

const { allowDomain, domain, question } = useNftDomainWhitelist(
  () => (get(isMetadataBlocked) ? get(metadataServer) : get(imageUrlSource)),
);

const { t } = useI18n({ useScope: 'global' });

const mediaStyle = computed<StyleValue>(() => {
  const backgroundColor = item.backgroundColor;
  if (!get(shouldRender) || !backgroundColor)
    return {};

  return { backgroundColor };
});
</script>

<template>
  <div class="relative flex aspect-square w-full overflow-hidden bg-rui-grey-100 dark:bg-rui-grey-900">
    <div
      v-if="isBlocked || isMissing"
      class="flex size-full flex-col items-center justify-center gap-2 p-3 text-center text-rui-text-secondary"
      :data-testid="isBlocked ? 'nft-media-blocked' : 'nft-media-missing'"
    >
      <RuiIcon
        :name="isBlocked ? 'lu-shield-ellipsis' : 'lu-image'"
        :size="compact ? 20 : 32"
      />
      <span
        v-if="isBlocked && !compact && domain"
        class="text-caption break-all line-clamp-2"
      >
        {{ t('nft_gallery.media.blocked', { domain }) }}
      </span>
    </div>
    <template v-else>
      <video
        v-if="isVideo"
        controls
        width="auto"
        :src="renderedMedia"
        :style="mediaStyle"
        class="size-full object-contain"
        @error="onMediaError()"
      />
      <AppImage
        v-else
        :src="renderedMedia"
        fit="contain"
        :style="mediaStyle"
        width="100%"
        class="object-contain aspect-square"
        @error="onMediaError()"
      />
    </template>

    <ConfirmPopover
      v-if="isBlocked && allowApproval"
      class="absolute right-2 bottom-2 z-10"
      :question="question"
      @confirm="allowDomain()"
    >
      <template #activator="{ attrs }">
        <RuiTooltip
          :options="{ placement: 'top' }"
          :open-delay="400"
        >
          <template #activator>
            <RuiButton
              class="p-2!"
              icon
              :aria-label="t('nft_gallery.allow_domain')"
              data-testid="nft-allow-domain"
              v-bind="attrs"
            >
              <RuiIcon
                name="lu-lock-keyhole-open"
                size="16"
              />
            </RuiButton>
          </template>
          {{ t('nft_gallery.allow_domain') }}
          <strong class="text-rui-warning-lighter">{{ domain }}</strong>
        </RuiTooltip>
      </template>
    </ConfirmPopover>
  </div>
</template>
