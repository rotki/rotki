import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, shallowRef, toValue, watch } from 'vue';
import { getNftMediaSources } from '@/modules/balances/nft/nft-media';
import { useSetting } from '@/modules/settings/use-setting';

interface UseNftMediaSourceReturn {
  /** The address to load now; nothing while there is no link or its server is not allowed. */
  source: ComputedRef<string | undefined>;
  /** Moves on to the next address of the media, such as another IPFS gateway. */
  onMediaError: () => void;
}

/**
 * The addresses to load an NFT's image or video from under the user's settings.
 *
 * @param url - the link as the backend reports it
 * @returns the addresses, best first; none while there is no link or its server is not allowed
 */
function useNftMediaSources(url: MaybeRefOrGetter<string | null | undefined>): ComputedRef<string[]> {
  const ipfsGateway = useSetting('ipfsGateway');
  const policy = useSetting('nftMediaPolicy');
  const whitelist = useSetting('nftMediaWhitelist');

  return computed<string[]>(() => {
    const link = toValue(url);
    if (!link)
      return [];

    return getNftMediaSources(link, {
      ipfsGateway: get(ipfsGateway),
      policy: get(policy),
      whitelist: get(whitelist),
    });
  });
}

/**
 * The one address to load an NFT's image or video from, which moves on when it fails.
 *
 * @param url - the link as the backend reports it
 */
export function useNftMediaSource(url: MaybeRefOrGetter<string | null | undefined>): UseNftMediaSourceReturn {
  const sources = useNftMediaSources(url);
  const index = shallowRef<number>(0);

  const source = computed<string | undefined>(() => get(sources)[get(index)]);

  function onMediaError(): void {
    if (get(index) < get(sources).length - 1)
      set(index, get(index) + 1);
  }

  watch(() => get(sources)[0], () => {
    set(index, 0);
  }, { flush: 'sync' });

  return { onMediaError, source };
}
