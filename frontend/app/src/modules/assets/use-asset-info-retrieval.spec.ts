import type { ERC20Token } from '@/modules/accounts/blockchain-accounts';
import { HYPERLIQUID_TOKEN_ADDRESS } from '@test/utils/asset-test-data';
import { runSpecWith } from '@test/utils/mocks/native-task';
import { neverSettles } from '@test/utils/never-settles';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useAssetInfoApi } from '@/modules/assets/api/use-asset-info-api';
import { CUSTOM_ASSET, HYPERLIQUID_TOKEN } from '@/modules/assets/types';
import { useAssetInfoCache } from '@/modules/assets/use-asset-info-cache';
import { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useNotificationDispatcher } from '@/modules/core/notifications/use-notification-dispatcher';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import { ActivityKind, ActivityPart } from '@/modules/task-center/core/types';

const { cancelActivityMock, cancelTaskByIdMock } = vi.hoisted(() => ({
  cancelActivityMock: vi.fn(),
  cancelTaskByIdMock: vi.fn<(taskId: number) => Promise<boolean>>(async () => true),
}));

vi.mock('@/modules/core/tasks/use-task-handler', () => ({
  useTaskHandler: vi.fn(() => ({ cancelTaskById: cancelTaskByIdMock })),
}));

const runTaskResult = vi.fn();

/** Runs the submitted spec inline so assertions see the real `run` body. */
const submitTask = vi.fn(runSpecWith(runTaskResult));

vi.mock('@/modules/assets/api/use-asset-info-api', () => ({
  useAssetInfoApi: vi.fn().mockReturnValue({
    erc20details: vi.fn().mockResolvedValue({ taskId: 1 }),
  }),
}));

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: vi.fn(() => ({
    cancelActivity: cancelActivityMock,
    cancelByType: vi.fn(() => vi.fn()),
    runTaskResult,
    statusOf: vi.fn(),
    submitTask,
  })),
}));

vi.mock('@/modules/core/notifications/use-notification-dispatcher', () => ({
  useNotificationDispatcher: vi.fn().mockReturnValue({
    notify: vi.fn(),
  }),
}));

vi.mock('@/modules/core/notifications/use-notifications-store/index', () => ({
  useNotificationsStore: vi.fn().mockReturnValue({
    removeMatching: vi.fn(),
  }),
}));

describe('useAssetRetrieval', () => {
  let assetInfoRetrieval: ReturnType<typeof useAssetInfoRetrieval>;
  let assetInfoCache: ReturnType<typeof useAssetInfoCache>;
  let api: ReturnType<typeof useAssetInfoApi>;

  beforeEach(() => {
    vi.clearAllMocks();
    setActivePinia(createPinia());
    assetInfoCache = useAssetInfoCache();
    vi.spyOn(assetInfoCache, 'getIsPending');
    vi.spyOn(assetInfoCache, 'isPending');
    vi.spyOn(assetInfoCache, 'resolve');
    assetInfoRetrieval = useAssetInfoRetrieval();
    api = useAssetInfoApi();
  });

  describe('fetchTokenDetails', () => {
    const payload = {
      address: '0x12BB890508c125661E03b09EC06E404bc9289040',
      evmChain: 'ethereum',
    };

    it('should succeed', async () => {
      const tokenDetail: ERC20Token = {
        decimals: 18,
        name: 'Radio Caca',
        symbol: 'RACA',
      };

      runTaskResult.mockImplementation(async (task: () => Promise<unknown>) => {
        await task();
        return ok(tokenDetail);
      });

      const result = await assetInfoRetrieval.fetchTokenDetails(payload);

      expect(api.erc20details).toHaveBeenCalledWith(payload);

      expect(result).toEqual(tokenDetail);

      expect(useNotificationDispatcher().notify).not.toHaveBeenCalled();
    });

    it('should read the details off the activity outcome, so a deduped caller whose run never executes is not answered with an empty token', async () => {
      const tokenDetail: ERC20Token = {
        decimals: 6,
        name: 'USD Coin',
        symbol: 'USDC',
      };

      submitTask.mockResolvedValueOnce(ok(tokenDetail));

      const result = await assetInfoRetrieval.fetchTokenDetails(payload);

      expect(api.erc20details).not.toHaveBeenCalled();
      expect(result).toEqual(tokenDetail);
    });

    it('should answer empty details without a notification when the task fails, leaving it to the task row', async () => {
      runTaskResult.mockImplementation(async (task: () => Promise<unknown>) => {
        await task();
        return err(TaskFailed({ message: 'failed' }));
      });

      const result = await assetInfoRetrieval.fetchTokenDetails(payload);

      expect(api.erc20details).toHaveBeenCalledWith(payload);

      expect(result).toEqual({});

      expect(useNotificationDispatcher().notify).not.toHaveBeenCalled();
    });

    it('should fail the task with a hint and abort the backend task when the lookup outlasts its timeout, without a notification', async () => {
      vi.useFakeTimers();
      runTaskResult.mockImplementation(async (task: () => Promise<unknown>) => {
        await task();
        return neverSettles();
      });

      try {
        const resultPromise = assetInfoRetrieval.fetchTokenDetails(payload);

        await vi.advanceTimersByTimeAsync(15_000);

        await expect(resultPromise).resolves.toEqual({});
        const outcome = await submitTask.mock.results[0]?.value;
        expect(outcome).toEqual(err(TaskFailed({ message: 'actions.assets.erc20.error.timeout' })));
        expect(cancelTaskByIdMock).toHaveBeenCalledWith(1);
        expect(cancelActivityMock).not.toHaveBeenCalled();
        expect(useNotificationDispatcher().notify).not.toHaveBeenCalled();
      }
      finally {
        vi.useRealTimers();
      }
    });

    it('should cancel a lookup still queued after the queue timeout, rather than leave the form fields disabled forever', async () => {
      vi.useFakeTimers();
      submitTask.mockReturnValueOnce(neverSettles());

      try {
        const resultPromise = assetInfoRetrieval.fetchTokenDetails(payload);

        await vi.advanceTimersByTimeAsync(30_000);

        await expect(resultPromise).resolves.toEqual({});
        expect(cancelActivityMock).toHaveBeenCalledWith(
          ActivityKind.ASSETS,
          ActivityPart.ERC20,
          payload.evmChain,
          payload.address,
        );
        expect(useNotificationDispatcher().notify).not.toHaveBeenCalled();
      }
      finally {
        vi.useRealTimers();
      }
    });
  });

  describe('getAssetInfo and getAssetField', () => {
    it('should handle falsy identifier', () => {
      const identifier = undefined;
      expect(assetInfoRetrieval.getAssetInfo(identifier)).toBeNull();
      expect(assetInfoRetrieval.getAssetField(identifier, 'name')).toBe('');
      expect(assetInfoRetrieval.getAssetField(identifier, 'symbol')).toBe('');
    });

    it('should handle custom asset', () => {
      const identifier = 'ASSET_ID';
      const assetName = 'ASSET_NAME';

      vi.mocked(assetInfoCache.resolve).mockReturnValue(({
        name: assetName,
        isCustomAsset: true,
      }));

      const result = assetInfoRetrieval.getAssetInfo(identifier);

      expect(assetInfoCache.resolve).toHaveBeenCalledWith(identifier);

      expect(result).toMatchObject({
        name: assetName,
        symbol: assetName,
        isCustomAsset: true,
      });

      expect(assetInfoRetrieval.getAssetField(identifier, 'name')).toEqual(assetName);
      expect(assetInfoRetrieval.getAssetField(identifier, 'symbol')).toEqual(assetName);
    });

    it('should handle custom asset type', () => {
      const identifier = 'ASSET_ID';
      const assetName = 'ASSET_NAME';

      vi.mocked(assetInfoCache.resolve).mockReturnValue(({
        name: assetName,
        assetType: CUSTOM_ASSET,
      }));

      const result = assetInfoRetrieval.getAssetInfo(identifier);

      expect(assetInfoCache.resolve).toHaveBeenCalledWith(identifier);

      expect(result).toMatchObject({
        name: assetName,
        symbol: assetName,
        isCustomAsset: true,
      });

      expect(assetInfoRetrieval.getAssetField(identifier, 'name')).toEqual(assetName);
      expect(assetInfoRetrieval.getAssetField(identifier, 'symbol')).toEqual(assetName);
    });

    it('should handle asset with collection parent when isCollectionParent is true', () => {
      const identifier = 'USDC_IN_OPTIMISM';
      const collectionId = '1';
      const assetName = 'USDC in Optimism';
      const assetSymbol = 'USDC';
      const collectionName = 'USDC Generic Name';

      set(assetInfoCache.fetchedAssetCollections, {
        [collectionId]: {
          name: collectionName,
          symbol: assetSymbol,
          mainAsset: identifier,
        },
      });

      vi.mocked(assetInfoCache.resolve).mockReturnValue(({
        name: assetName,
        symbol: assetSymbol,
        collectionId,
      }));

      const result = assetInfoRetrieval.getAssetInfo(identifier);

      expect(result).toMatchObject({
        name: collectionName,
        symbol: assetSymbol,
      });

      expect(assetInfoRetrieval.getAssetField(identifier, 'name')).toEqual(collectionName);
      expect(assetInfoRetrieval.getAssetField(identifier, 'symbol')).toEqual(assetSymbol);
    });

    it('should handle asset with collection parent when isCollectionParent is false', () => {
      const identifier = 'USDC_IN_OPTIMISM';
      const collectionId = '1';
      const assetName = 'USDC in Optimism';
      const assetSymbol = 'USDC';
      const collectionName = 'USDC Generic Name';

      set(assetInfoCache.fetchedAssetCollections, {
        [collectionId]: {
          name: collectionName,
          symbol: assetSymbol,
          mainAsset: identifier,
        },
      });

      vi.mocked(assetInfoCache.resolve).mockReturnValue(({
        name: assetName,
        symbol: assetSymbol,
        collectionId,
      }));

      const result = assetInfoRetrieval.getAssetInfo(identifier, {
        associate: true,
        collectionParent: false,
      });

      expect(result).toMatchObject({
        name: assetName,
        symbol: assetSymbol,
      });
    });

    it('should use fallback for asset name and symbol', () => {
      const address = '0x12BB890508c125661E03b09EC06E404bc9289040';
      const identifier = `eip155:1/erc20:${address}`;
      vi.mocked(assetInfoCache.resolve).mockReturnValue(null);

      const result = assetInfoRetrieval.getAssetInfo(identifier);
      const fallbackName = `EVM Token: ${address}`;

      expect(result).toMatchObject({
        name: fallbackName,
        symbol: fallbackName,
      });

      expect(assetInfoRetrieval.getAssetField(identifier, 'name')).toEqual(fallbackName);
      expect(assetInfoRetrieval.getAssetField(identifier, 'symbol')).toEqual(fallbackName);
    });
  });

  describe('isAssetInfoLoading', () => {
    const identifier = 'eip155:1/erc20:0x12BB890508c125661E03b09EC06E404bc9289040';

    it('should report an uncached asset whose lookup is pending as loading', () => {
      vi.mocked(assetInfoCache.resolve).mockReturnValue(null);
      vi.mocked(assetInfoCache.getIsPending).mockReturnValue(true);

      expect(assetInfoRetrieval.isAssetInfoLoading(identifier)).toBe(true);
      expect(assetInfoCache.getIsPending).toHaveBeenCalledWith(identifier);
    });

    it('should not report an asset whose lookup settled without data as loading', () => {
      vi.mocked(assetInfoCache.resolve).mockReturnValue(null);
      vi.mocked(assetInfoCache.getIsPending).mockReturnValue(false);

      expect(assetInfoRetrieval.isAssetInfoLoading(identifier)).toBe(false);
    });

    it('should not report a cached asset as loading while it refreshes', () => {
      vi.mocked(assetInfoCache.resolve).mockReturnValue({ name: 'Radio Caca', symbol: 'RACA' });
      vi.mocked(assetInfoCache.getIsPending).mockReturnValue(true);

      expect(assetInfoRetrieval.isAssetInfoLoading(identifier)).toBe(false);
    });
  });

  describe('getAssetContractInfo', () => {
    it('should extract a normalized Hyperliquid Core token address without an EVM location', () => {
      const mixedCaseAddress = HYPERLIQUID_TOKEN_ADDRESS.toUpperCase().replace('0X', '0x');
      vi.mocked(assetInfoCache.resolve).mockReturnValue({
        assetType: HYPERLIQUID_TOKEN,
        name: 'MAX',
        symbol: 'MAX',
      });

      expect(assetInfoRetrieval.getAssetContractInfo(`hyperc:${mixedCaseAddress}`)).toEqual({
        address: HYPERLIQUID_TOKEN_ADDRESS,
      });
    });
  });
});
