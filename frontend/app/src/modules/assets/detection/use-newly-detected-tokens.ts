import type { ResultAsync } from 'plainfp/result-async';
import type { NewDetectedToken, NewDetectedTokenInput, NewDetectedTokenKind, NewDetectedTokensRequestPayload } from './types';
import type { Collection } from '@/modules/core/common/collection';
import { createSharedComposable } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { type MaybeRef, type Ref, watch } from 'vue';
import { isEvmNft } from '@/modules/assets/nft-utils';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { fromRequest, type RequestError } from '@/modules/core/api/request-result';
import { useSetting } from '@/modules/settings/use-setting';
import { useNewlyDetectedTokensDb } from './use-newly-detected-tokens-db';

interface UseNewlyDetectedTokensReturn {
  addNewDetectedToken: (data: NewDetectedTokenInput) => Promise<boolean>;
  clearInternalTokens: () => Promise<void>;
  count: () => Promise<number>;
  getAllIdentifiers: (tokenKind?: NewDetectedTokenKind) => Promise<string[]>;
  getData: (payload: MaybeRef<NewDetectedTokensRequestPayload>) => ResultAsync<Collection<NewDetectedToken>, RequestError>;
  isReady: Ref<boolean>;
  removeNewDetectedTokens: (tokensToRemove: string[]) => Promise<void>;
}

export const useNewlyDetectedTokens = createSharedComposable((): UseNewlyDetectedTokensReturn => {
  const assetsStore = useAssetsStore();
  const { ignoredAssets } = storeToRefs(assetsStore);
  const { addIgnoredAsset } = assetsStore;

  const notifyNewNfts = useSetting('notifyNewNfts');

  const {
    addToken,
    clearAll,
    count,
    getAllIdentifiers,
    getData: queryTokens,
    isReady,
    removeTokens,
  } = useNewlyDetectedTokensDb();

  async function getData(payload: MaybeRef<NewDetectedTokensRequestPayload>): ResultAsync<Collection<NewDetectedToken>, RequestError> {
    return fromRequest(async () => queryTokens(payload));
  }

  async function addNewDetectedToken(data: NewDetectedTokenInput): Promise<boolean> {
    if (!get(notifyNewNfts) && isEvmNft(data.tokenIdentifier))
      return false;

    if (data.isIgnored) {
      addIgnoredAsset(data.tokenIdentifier);
      return false;
    }

    return addToken(data);
  }

  async function removeNewDetectedTokens(tokensToRemove: string[]): Promise<void> {
    return removeTokens(tokensToRemove);
  }

  async function clearInternalTokens(): Promise<void> {
    return clearAll();
  }

  watch(ignoredAssets, async (value, oldValue): Promise<void> => {
    const ignoredItems = value.filter(x => !oldValue.includes(x));
    if (ignoredItems.length > 0) {
      await removeNewDetectedTokens(ignoredItems);
    }
  });

  return {
    addNewDetectedToken,
    clearInternalTokens,
    count,
    getAllIdentifiers,
    getData,
    isReady,
    removeNewDetectedTokens,
  };
});
