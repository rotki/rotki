import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { effectScope, type EffectScope, ref } from 'vue';
import { useNftImage } from '@/modules/balances/nft/use-nft-image';

const CID = 'QmPbxeGcXhYQQNgsC6a36dDyYUcHgMLnGKnF8pVFmGsvqi';

const { raw, settings } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    raw: vi.fn<(url: string) => Promise<{ headers: Headers }>>(),
    settings: {
      ipfsGateway: ref<string>(''),
      nftMediaPolicy: ref<string>('whitelisted'),
      nftMediaWhitelist: ref<string[]>([]),
    },
  };
});

vi.mock('ofetch', () => ({ ofetch: { raw } }));

vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (key: keyof typeof settings): object => settings[key],
}));

describe('useNftImage', () => {
  let scope: EffectScope;

  beforeEach(() => {
    scope?.stop();
    scope = effectScope();
    vi.clearAllMocks();
    raw.mockResolvedValue({ headers: new Headers({ 'content-type': 'image/png' }) });
    set(settings.nftMediaWhitelist, []);
  });

  it('should move on to the next gateway when one fails, and stay on the last', async () => {
    const { onMediaError, renderedMedia } = scope.run(() => useNftImage(`ipfs://${CID}`))!;
    await flushPromises();
    expect(get(renderedMedia)).toBe(`https://ipfs.filebase.io/ipfs/${CID}`);

    onMediaError();
    await flushPromises();
    expect(get(renderedMedia)).toBe(`https://gateway.pinata.cloud/ipfs/${CID}`);

    onMediaError();
    onMediaError();
    await flushPromises();
    expect(get(renderedMedia)).toBe(`https://ipfs.4everland.io/ipfs/${CID}`);
  });

  it('should show a video that is allowed from the start as one, and not as an image before that', async () => {
    raw.mockResolvedValue({ headers: new Headers({ 'content-type': 'video/mp4' }) });
    set(settings.nftMediaWhitelist, ['example.com']);
    const { isVideo, renderedMedia } = scope.run(() => useNftImage('https://cdn.example.com/1.mp4'))!;
    expect(get(renderedMedia)).toContain('image.svg');

    await flushPromises();
    expect(get(isVideo)).toBe(true);
    expect(get(renderedMedia)).toBe('https://cdn.example.com/1.mp4');
  });

  it('should never load an http link, nor ask to allow its server', async () => {
    set(settings.nftMediaWhitelist, ['example.com']);
    const { renderedMedia, shouldRender } = scope.run(() => useNftImage('http://cdn.example.com/1.png'))!;
    await flushPromises();
    expect(get(shouldRender)).toBe(true);
    expect(get(renderedMedia)).toContain('image.svg');
    expect(raw).not.toHaveBeenCalled();
  });

  it('should request nothing until the server is allowed', async () => {
    const url = ref<string | null>(null);
    const { renderedMedia, shouldRender } = scope.run(() => useNftImage(url))!;
    set(url, 'https://cdn.example.com/1.png');
    await flushPromises();
    expect(get(shouldRender)).toBe(false);
    expect(get(renderedMedia)).toContain('image.svg');
    expect(raw).not.toHaveBeenCalled();

    set(settings.nftMediaWhitelist, ['example.com']);
    await flushPromises();
    expect(get(renderedMedia)).toBe('https://cdn.example.com/1.png');
  });
});
