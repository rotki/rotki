import { get, set } from '@vueuse/shared';
import { ofetch } from 'ofetch';
import { computed, type ComputedRef, type MaybeRefOrGetter, readonly, type Ref, shallowRef, toValue, watch } from 'vue';
import { isHttpsLink } from '@/modules/balances/nft/nft-media';
import { useNftMediaSource } from '@/modules/balances/nft/use-nft-media';
import { getPublicPlaceholderImagePath } from '@/modules/core/common/file/file';

interface UseNftImageReturnType {
  /** False while the user could allow the server of the media. A link that is never loaded shows the placeholder. */
  shouldRender: ComputedRef<boolean>;
  isVideo: Readonly<Ref<boolean>>;
  renderedMedia: ComputedRef<string>;
  /** Moves on to the next address of the media, such as another IPFS gateway. */
  onMediaError: () => void;
}

/** The media stays hidden during the check, so a server that never answers can't hold it back. */
const TYPE_CHECK_TIMEOUT = 10_000;

export function useNftImage(mediaUrl: MaybeRefOrGetter<string | null>): UseNftImageReturnType {
  const { onMediaError, source } = useNftMediaSource(mediaUrl);

  const isMediaVideo = async (url: string): Promise<boolean> => {
    try {
      const response = await ofetch.raw(url, { method: 'HEAD', retry: 0, timeout: TYPE_CHECK_TIMEOUT });
      const contentType = response.headers.get('content-type');
      return contentType?.startsWith('video') ?? false;
    }
    catch {
      return false;
    }
  };

  const placeholder = getPublicPlaceholderImagePath('image.svg');

  const shouldRender = computed<boolean>(() => {
    const url = toValue(mediaUrl);
    return !url || !!get(source) || !isHttpsLink(url);
  });

  const checkingType = shallowRef<boolean>(false);

  const isVideo = shallowRef<boolean>(false);

  watch(source, async (media) => {
    if (!media) {
      set(isVideo, false);
      set(checkingType, false);
      return;
    }

    set(checkingType, true);
    const video = await isMediaVideo(media);
    if (media !== get(source))
      return;

    set(isVideo, video);
    set(checkingType, false);
  }, { immediate: true });

  const renderedMedia = computed<string>(() => {
    const media = get(source);
    return get(checkingType) || !media ? placeholder : media;
  });

  return {
    isVideo: readonly(isVideo),
    onMediaError,
    renderedMedia,
    shouldRender,
  };
}
