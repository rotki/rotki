import type { ComputedRef, MaybeRef } from 'vue';
import type { NonFungibleBalance, NonFungibleBalancesRequestPayload } from '@/modules/balances/types/nfbalances';
import type { Collection } from '@/modules/core/common/collection';
import { get } from '@vueuse/shared';
import { pipe } from 'plainfp';
import { map, type ResultAsync } from 'plainfp/result-async';
import { useNftBalancesApi } from '@/modules/balances/api/use-nft-balances-api';
import { nftBalancesActivity } from '@/modules/balances/balances.activity';
import { useNftBalancesSync } from '@/modules/balances/nft/use-nft-balances-sync';
import { useNftTokenValues } from '@/modules/balances/nft/use-nft-token-values';
import { fromRequest, type RequestError } from '@/modules/core/api/request-result';
import { mapCollectionResponse } from '@/modules/core/common/data/collection-utils';
import { logger } from '@/modules/core/common/logging/logging';
import { Module } from '@/modules/core/common/modules';
import { useSetting } from '@/modules/settings/use-setting';
import { shouldSkipFetch } from '@/modules/task-center/core/status';
import { useNativeTask } from '@/modules/task-center/use-native-task';

interface NftBalancesReturn {
  fetchNonFungibleBalances: (payload: MaybeRef<NonFungibleBalancesRequestPayload>) => ResultAsync<Collection<NonFungibleBalance>, RequestError>;
  /** See {@link useNftTokenValues}. */
  heldNftsKey: ComputedRef<string>;
  refreshNonFungibleBalances: (userInitiated?: boolean) => Promise<void>;
  /** See {@link useNftTokenValues}. */
  refreshNftTokenValues: () => Promise<void>;
}

export function useNftBalances(): NftBalancesReturn {
  const activeModules = useSetting('activeModules');
  const { statusOf } = useNativeTask();
  const { fetchNfBalances } = useNftBalancesApi();
  const { syncNonFungibleBalances } = useNftBalancesSync();
  const { heldNftsKey, refreshNftTokenValues } = useNftTokenValues();

  const fetchNonFungibleBalances = async (
    payload: MaybeRef<NonFungibleBalancesRequestPayload>,
  ): ResultAsync<Collection<NonFungibleBalance>, RequestError> => pipe(
    fromRequest(async () => fetchNfBalances(get(payload))),
    map(response => mapCollectionResponse(response)),
  );

  /**
   * Refreshes the non-fungible balances, an expensive query.
   *
   * @remarks
   * Skipped while the NFT module is off, while a run is in flight, and, unless the user asked,
   * once it has loaded. See {@link useNftBalancesSync} for what makes it stale.
   */
  const refreshNonFungibleBalances = async (userInitiated = false): Promise<void> => {
    if (!get(activeModules).includes(Module.NFTS))
      return;

    const status = statusOf(nftBalancesActivity.kind);
    if (shouldSkipFetch(status, userInitiated)) {
      logger.info('skipping non fungible balances refresh');
      return;
    }

    await syncNonFungibleBalances();
  };

  return {
    fetchNonFungibleBalances,
    heldNftsKey,
    refreshNftTokenValues,
    refreshNonFungibleBalances,
  };
}
