import type { NonFungibleBalance } from '@/modules/balances/types/nfbalances';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { get } from '@vueuse/shared';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useNftPriceManagement } from './use-nft-price-management';

const { spies } = vi.hoisted(() => ({
  spies: {
    notifyError: vi.fn(),
    deleteLatestPrice: vi.fn(),
    refreshNftTokenValues: vi.fn(),
  },
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: (): object => ({ notifyError: spies.notifyError }),
}));
vi.mock('@/modules/assets/api/use-asset-prices-api', () => ({
  useAssetPricesApi: (): object => ({ deleteLatestPrice: spies.deleteLatestPrice }),
}));
vi.mock('@/modules/balances/nft/use-nft-token-values', () => ({
  useNftTokenValues: (): object => ({ refreshNftTokenValues: spies.refreshNftTokenValues }),
}));

function nftBalance(): NonFungibleBalance {
  return createMock<NonFungibleBalance>({ id: 'nft-1', name: 'Cool NFT', priceAsset: 'ETH', priceInAsset: bigNumberify(2) });
}

describe('useNftPriceManagement', () => {
  const fetchData = vi.fn().mockResolvedValue(undefined);

  beforeEach(() => {
    spies.deleteLatestPrice.mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('should delete a price and refresh', async () => {
    await useNftPriceManagement(fetchData).deletePrice(nftBalance());
    expect(spies.deleteLatestPrice).toHaveBeenCalledWith('nft-1');
    expect(fetchData).toHaveBeenCalledOnce();
    expect(spies.refreshNftTokenValues).toHaveBeenCalledOnce();
  });

  it('should notify when deletion fails', async () => {
    spies.deleteLatestPrice.mockRejectedValue(new Error('boom'));
    await useNftPriceManagement(fetchData).deletePrice(nftBalance());
    expect(spies.notifyError).toHaveBeenCalledOnce();
  });

  it('should populate the price form and open the dialog', () => {
    const { customPrice, modelOpenPriceDialog, setPriceForm } = useNftPriceManagement(fetchData);
    setPriceForm(nftBalance());
    expect(get(customPrice)).toEqual({ fromAsset: 'nft-1', price: '2', toAsset: 'ETH' });
    expect(get(modelOpenPriceDialog)).toBe(true);
  });

  it('should ask about the NFT by name before its price is deleted', () => {
    expect(useNftPriceManagement(fetchData).deleteConfirm(nftBalance())).toStrictEqual({
      message: 'assets.custom_price.delete.message::Cool NFT',
      title: 'assets.custom_price.delete.tooltip',
    });
  });
});
