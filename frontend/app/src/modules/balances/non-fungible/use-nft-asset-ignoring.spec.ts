import type { NonFungibleBalance } from '@/modules/balances/types/nfbalances';
import { createMock } from '@test/utils/create-mock';
import { get, set } from '@vueuse/shared';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useNftAssetIgnoring } from './use-nft-asset-ignoring';

const { spies } = vi.hoisted(() => ({
  spies: {
    notifyWarning: vi.fn(),
    ignoreAsset: vi.fn(),
    unignoreAsset: vi.fn(),
    isAssetIgnored: vi.fn(),
    refreshNftTokenValues: vi.fn(),
  },
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: (): object => ({ notifyWarning: spies.notifyWarning }),
}));
vi.mock('@/modules/assets/use-ignored-asset-operations', () => ({
  useIgnoredAssetOperations: (): object => ({ ignoreAsset: spies.ignoreAsset, unignoreAsset: spies.unignoreAsset }),
}));
vi.mock('@/modules/assets/use-assets-store', () => ({
  useAssetsStore: (): object => ({ isAssetIgnored: spies.isAssetIgnored }),
}));
vi.mock('@/modules/balances/nft/use-nft-token-values', () => ({
  useNftTokenValues: (): object => ({ refreshNftTokenValues: spies.refreshNftTokenValues }),
}));

function balance(id: string): NonFungibleBalance {
  return createMock<NonFungibleBalance>({ id, name: id });
}

describe('useNftAssetIgnoring', () => {
  const fetchData = vi.fn().mockResolvedValue(undefined);

  beforeEach(() => {
    spies.isAssetIgnored.mockReturnValue(false);
    spies.ignoreAsset.mockResolvedValue({ success: true });
    spies.unignoreAsset.mockResolvedValue({ success: true });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('should refresh only when ignored assets are being shown', () => {
    useNftAssetIgnoring(fetchData, 'none').refreshCallback();
    expect(fetchData).not.toHaveBeenCalled();

    useNftAssetIgnoring(fetchData, 'show_only').refreshCallback();
    expect(fetchData).toHaveBeenCalledOnce();
  });

  it('should unignore an already-ignored asset on toggle', async () => {
    spies.isAssetIgnored.mockReturnValue(true);
    await useNftAssetIgnoring(fetchData, 'show_only').toggleIgnoreAsset(balance('nft-1'));
    expect(spies.unignoreAsset).toHaveBeenCalledWith('nft-1');
    expect(spies.ignoreAsset).not.toHaveBeenCalled();
  });

  it('should ignore a new asset straight away and refresh when ignored assets are shown', async () => {
    await useNftAssetIgnoring(fetchData, 'show_only').toggleIgnoreAsset(balance('nft-2'));
    expect(spies.ignoreAsset).toHaveBeenCalledWith('nft-2');
    expect(fetchData).toHaveBeenCalledOnce();
    expect(spies.refreshNftTokenValues).toHaveBeenCalledOnce();
  });

  it('should not refresh when the ignore fails', async () => {
    spies.ignoreAsset.mockResolvedValue({ message: 'boom', success: false });
    await useNftAssetIgnoring(fetchData, 'show_only').toggleIgnoreAsset(balance('nft-2'));
    expect(fetchData).not.toHaveBeenCalled();
    expect(spies.refreshNftTokenValues).not.toHaveBeenCalled();
  });

  it('should mass-ignore the not-yet-ignored selection and clear it', async () => {
    const { massIgnore, modelSelected } = useNftAssetIgnoring(fetchData, 'show_only');
    set(modelSelected, ['a', 'b', 'a']);
    await massIgnore(true);
    expect(spies.ignoreAsset).toHaveBeenCalledWith(['a', 'b']);
    expect(get(modelSelected)).toEqual([]);
    expect(fetchData).toHaveBeenCalledOnce();
    expect(spies.refreshNftTokenValues).toHaveBeenCalledOnce();
  });

  it('should warn when there is nothing to mass-ignore', async () => {
    spies.isAssetIgnored.mockReturnValue(true); // all already ignored
    const { massIgnore, modelSelected } = useNftAssetIgnoring(fetchData, 'none');
    set(modelSelected, ['a']);
    await massIgnore(true);
    expect(spies.notifyWarning).toHaveBeenCalledOnce();
    expect(spies.ignoreAsset).not.toHaveBeenCalled();
  });
});
