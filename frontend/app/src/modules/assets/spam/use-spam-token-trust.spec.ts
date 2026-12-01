import type { AssetWithResolutionStatus } from '@/modules/assets/use-asset-info-retrieval';
import { createMock } from '@test/utils/create-mock';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { isCuratedAssetInfo, useSpamTokenTrust } from './use-spam-token-trust';

const { getAssetInfo, isAssetInfoLoading, isAssetWhitelisted } = vi.hoisted(() => ({
  getAssetInfo: vi.fn<(identifier: string | undefined) => AssetWithResolutionStatus | null>(),
  isAssetInfoLoading: vi.fn<(identifier: string) => boolean>(),
  isAssetWhitelisted: vi.fn<(identifier: string) => boolean>(),
}));

vi.mock('@/modules/assets/use-assets-store', () => ({
  useAssetsStore: (): object => ({ isAssetWhitelisted }),
}));

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): object => ({ getAssetInfo, isAssetInfoLoading }),
}));

function assetInfo(overrides: Partial<AssetWithResolutionStatus> = {}): AssetWithResolutionStatus {
  return createMock<AssetWithResolutionStatus>({
    coingecko: undefined,
    collectionId: undefined,
    cryptocompare: undefined,
    resolved: true,
    ...overrides,
  });
}

describe('isCuratedAssetInfo', () => {
  it.each([
    { label: 'coingecko', overrides: { coingecko: 'dai' } },
    { label: 'cryptocompare', overrides: { cryptocompare: 'DAI' } },
    { label: 'collectionId', overrides: { collectionId: 'collection-1' } },
  ])('should return true for a resolved token with $label', ({ overrides }) => {
    expect(isCuratedAssetInfo(assetInfo(overrides))).toBe(true);
  });

  it('should return false for an unresolved token even with provenance fields', () => {
    expect(isCuratedAssetInfo(assetInfo({ coingecko: 'dai', resolved: false }))).toBe(false);
  });

  it('should return false for a resolved uncurated ERC-20 token', () => {
    expect(isCuratedAssetInfo(assetInfo())).toBe(false);
  });

  it.each([null, undefined])('should return false for %s', (value) => {
    expect(isCuratedAssetInfo(value)).toBe(false);
  });
});

describe('useSpamTokenTrust', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    isAssetWhitelisted.mockReturnValue(false);
    getAssetInfo.mockReturnValue(null);
    isAssetInfoLoading.mockReturnValue(false);
  });

  it.each([undefined, null, ''])('should return false without querying stores when identifier is %s', (identifier) => {
    const { isTrustedForSpamDisplay } = useSpamTokenTrust();

    expect(isTrustedForSpamDisplay(identifier)).toBe(false);
    expect(isAssetWhitelisted).not.toHaveBeenCalled();
    expect(getAssetInfo).not.toHaveBeenCalled();
  });

  it('should trust whitelisted tokens', () => {
    isAssetWhitelisted.mockReturnValue(true);
    const { isTrustedForSpamDisplay } = useSpamTokenTrust();

    expect(isTrustedForSpamDisplay('eip155:1/erc20:0xWhitelisted')).toBe(true);
    expect(isAssetWhitelisted).toHaveBeenCalledWith('eip155:1/erc20:0xWhitelisted');
  });

  it.each([
    { label: 'coingecko', overrides: { coingecko: 'usd-coin' } },
    { label: 'cryptocompare', overrides: { cryptocompare: 'USDC' } },
    { label: 'collectionId', overrides: { collectionId: 'usdc-collection' } },
  ])('should trust resolved curated tokens with $label', ({ overrides }) => {
    getAssetInfo.mockReturnValue(assetInfo(overrides));
    const { isTrustedForSpamDisplay } = useSpamTokenTrust();

    expect(isTrustedForSpamDisplay('eip155:1/erc20:0xCurated')).toBe(true);
  });

  it('should not trust unresolved tokens', () => {
    getAssetInfo.mockReturnValue(assetInfo({ coingecko: 'usd-coin', resolved: false }));
    const { isTrustedForSpamDisplay } = useSpamTokenTrust();

    expect(isTrustedForSpamDisplay('eip155:1/erc20:0xUnresolved')).toBe(false);
  });

  it('should not trust uncurated ERC-20 tokens that are not whitelisted', () => {
    getAssetInfo.mockReturnValue(assetInfo());
    const { isTrustedForSpamDisplay } = useSpamTokenTrust();

    expect(isTrustedForSpamDisplay('eip155:1/erc20:0xUncurated')).toBe(false);
  });

  describe('useTokensToAssess', () => {
    const WHITELISTED = 'eip155:1/erc20:0xWhitelisted';
    const CURATED = 'eip155:1/erc20:0xCurated';
    const UNCURATED = 'eip155:1/erc20:0xUncurated';
    const UNKNOWN = 'eip155:1/erc20:0xUnknown';
    const MARKED = 'eip155:1/erc20:0xMarked';
    const LOADING_A = 'eip155:1/erc20:0xLoadingA';
    const LOADING_B = 'eip155:1/erc20:0xLoadingB';

    const loading = ref<Set<string>>(new Set());

    beforeEach(() => {
      loading.value = new Set();
      isAssetWhitelisted.mockImplementation(identifier => identifier === WHITELISTED);
      getAssetInfo.mockImplementation((identifier) => {
        if (identifier === CURATED)
          return assetInfo({ coingecko: 'aave', identifier });
        if (identifier === UNCURATED)
          return assetInfo({ identifier });
        if (identifier === MARKED)
          return assetInfo({ identifier, isSpam: true });
        return assetInfo({ identifier, resolved: false });
      });
      isAssetInfoLoading.mockImplementation(identifier => loading.value.has(identifier));
    });

    it('should select untrusted tokens, including one whose lookup settled without metadata', () => {
      const { useTokensToAssess } = useSpamTokenTrust();
      const tokens = useTokensToAssess([
        { identifier: WHITELISTED },
        { identifier: CURATED },
        { identifier: UNCURATED },
        { identifier: UNKNOWN },
      ]);

      expect(tokens.value).toStrictEqual([{ identifier: UNCURATED }, { identifier: UNKNOWN }]);
    });

    it('should skip a token already marked as spam and report it as marked', () => {
      const { isMarkedAsSpam, useTokensToAssess } = useSpamTokenTrust();
      const tokens = useTokensToAssess([{ identifier: MARKED }, { identifier: UNCURATED }]);

      expect(tokens.value).toStrictEqual([{ identifier: UNCURATED }]);
      expect(isMarkedAsSpam(MARKED)).toBe(true);
      expect(isMarkedAsSpam(UNCURATED)).toBe(false);
      expect(isMarkedAsSpam(undefined)).toBe(false);
    });

    it('should check every candidate while loading, so all lookups are queued together', () => {
      loading.value = new Set([LOADING_A, LOADING_B]);
      const { useTokensToAssess } = useSpamTokenTrust();
      const tokens = useTokensToAssess([{ identifier: LOADING_A }, { identifier: LOADING_B }]);

      expect(tokens.value).toStrictEqual([]);
      expect(isAssetInfoLoading).toHaveBeenCalledWith(LOADING_A);
      expect(isAssetInfoLoading).toHaveBeenCalledWith(LOADING_B);
    });

    it('should hold the previous selection while a newly added candidate is loading', () => {
      const candidates = ref<{ identifier: string }[]>([{ identifier: UNCURATED }]);
      const { useTokensToAssess } = useSpamTokenTrust();
      const tokens = useTokensToAssess(candidates);

      expect(tokens.value).toStrictEqual([{ identifier: UNCURATED }]);

      loading.value = new Set([LOADING_A]);
      candidates.value = [...candidates.value, { identifier: LOADING_A }];

      expect(tokens.value).toStrictEqual([{ identifier: UNCURATED }]);

      loading.value = new Set();

      expect(tokens.value).toStrictEqual([{ identifier: UNCURATED }, { identifier: LOADING_A }]);
    });

    it('should not wait on a loading token that is already whitelisted', () => {
      isAssetWhitelisted.mockReturnValue(true);
      loading.value = new Set([LOADING_A]);
      const { useTokensToAssess } = useSpamTokenTrust();

      expect(useTokensToAssess([{ identifier: LOADING_A }]).value).toStrictEqual([]);
      expect(isAssetInfoLoading).not.toHaveBeenCalled();
    });
  });
});
