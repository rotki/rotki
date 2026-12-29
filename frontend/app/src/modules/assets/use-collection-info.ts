import type { AssetMap } from '@/modules/assets/types';
import { startPromise } from '@shared/utils';
import { createSharedComposable } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { chunk } from 'es-toolkit';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type MaybeRef } from 'vue';
import { type AssetMappingOptions, useAssetInfoApi } from '@/modules/assets/api/use-asset-info-api';
import { useCollectionMappingStore } from '@/modules/assets/use-collection-mapping-store';
import { useResolveAssetIdentifier } from '@/modules/assets/use-resolve-asset-identifier';
import { useDebounceFn } from '@/modules/core/common/async/scoped-timers';
import { logger } from '@/modules/core/common/logging/logging';

interface CollectionInfo {
  assetToCollection: Record<string, string | null>;
  collectionMainAsset: Record<string, string>;
}

interface UseCollectionInfoReturn {
  /**
   * Waits up to three seconds for missing collection mappings before writing balances.
   *
   * The request timeout excludes time in the queue and restarts for each chunk.
   * The shared lookup can still populate the cache after the caller stops waiting.
   */
  ensureCollectionInfo: (identifiers: Iterable<string>) => Promise<void>;
  getCollectionId: (assetId: string) => string | undefined;
  getCollectionMainAsset: (collectionId: string) => string | undefined;
  useCollectionId: (assetId: MaybeRef<string>) => ComputedRef<string | undefined>;
  useCollectionMainAsset: (collectionId: MaybeRef<string>) => ComputedRef<string | undefined>;
}

const BATCH_DEBOUNCE_MS = 200;
const ASSET_MAPPING_CHUNK_SIZE = 50;
const ENSURE_MAPPING_TIMEOUT_MS = 3_000;
const ENSURE_MAPPING_OPTIONS: AssetMappingOptions = {
  retry: false,
  timeout: ENSURE_MAPPING_TIMEOUT_MS,
};

async function raceWithTimeout(promise: Promise<unknown>, timeoutMs: number): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    await Promise.race([
      promise,
      new Promise<void>((resolve) => {
        timer = setTimeout(resolve, timeoutMs);
      }),
    ]);
  }
  finally {
    clearTimeout(timer);
  }
}

export const useCollectionInfo = createSharedComposable((): UseCollectionInfoReturn => {
  const queuedAssets: Set<string> = new Set();
  const inflightByAsset = new Map<string, Promise<void>>();

  const { assetToCollection, collectionMainAsset } = storeToRefs(useCollectionMappingStore());
  const resolveAssetIdentifier = useResolveAssetIdentifier();
  const { assetMapping } = useAssetInfoApi();

  async function getAssetMapping(
    identifiers: string[],
    options?: AssetMappingOptions,
  ): Promise<AssetMap | undefined> {
    try {
      return options ? await assetMapping(identifiers, options) : await assetMapping(identifiers);
    }
    catch (error: unknown) {
      logger.error(error);
      return undefined;
    }
  }

  function applyAssetMappings(
    mappings: AssetMap,
    batch: string[],
    result: CollectionInfo,
  ): void {
    const { assetCollections, assets } = mappings;

    for (const [asset, info] of Object.entries(assets)) {
      result.assetToCollection[asset] = info.collectionId ?? null;
    }

    for (const [collection, info] of Object.entries(assetCollections)) {
      if (info.mainAsset) {
        result.collectionMainAsset[collection] = info.mainAsset;
      }
    }

    for (const identifier of batch) {
      if (!(identifier in assets) && result.assetToCollection[identifier] === undefined) {
        result.assetToCollection[identifier] = null;
      }
    }
  }

  async function retrieveCollectionId(
    resolvedIds: string[],
    options?: AssetMappingOptions,
  ): Promise<CollectionInfo> {
    const result: CollectionInfo = {
      assetToCollection: {},
      collectionMainAsset: {},
    };
    const stopOnFailure = options?.retry === false;
    for (const batch of chunk(resolvedIds, ASSET_MAPPING_CHUNK_SIZE)) {
      const mappings = await getAssetMapping(batch, options);
      if (mappings !== undefined) {
        applyAssetMappings(mappings, batch, result);
      }
      else if (stopOnFailure) {
        break;
      }
    }
    return result;
  }

  async function fetchAndStore(
    resolvedIds: string[],
    options?: AssetMappingOptions,
  ): Promise<void> {
    try {
      logger.debug(`Processing batch of ${resolvedIds.length} asset requests`);

      const collectionInfo = await retrieveCollectionId(resolvedIds, options);
      if (Object.keys(collectionInfo.assetToCollection).length > 0) {
        set(assetToCollection, {
          ...get(assetToCollection),
          ...collectionInfo.assetToCollection,
        });
      }
      if (Object.keys(collectionInfo.collectionMainAsset).length > 0) {
        set(collectionMainAsset, {
          ...get(collectionMainAsset),
          ...collectionInfo.collectionMainAsset,
        });
      }
    }
    catch (error: unknown) {
      logger.error('Error processing asset collection batch', error);
    }
    finally {
      for (const id of resolvedIds) {
        inflightByAsset.delete(id);
      }
    }
  }

  async function trackFetch(
    resolvedIds: string[],
    options?: AssetMappingOptions,
  ): Promise<void> {
    const request = fetchAndStore(resolvedIds, options);
    for (const id of resolvedIds) {
      inflightByAsset.set(id, request);
    }
    await request;
  }

  const processBatch = useDebounceFn(async (): Promise<void> => {
    if (queuedAssets.size === 0) {
      return;
    }

    const mapping = get(assetToCollection);
    const assetsToProcess: string[] = [];
    for (const id of queuedAssets) {
      if (mapping[id] === undefined && !inflightByAsset.has(id)) {
        assetsToProcess.push(id);
      }
    }
    queuedAssets.clear();

    if (assetsToProcess.length === 0) {
      return;
    }

    await trackFetch(assetsToProcess);
  }, BATCH_DEBOUNCE_MS);

  function resolveUniqueIds(identifiers: Iterable<string>): string[] {
    const unique = new Set<string>();
    for (const rawId of identifiers) {
      if (rawId) {
        unique.add(resolveAssetIdentifier(rawId));
      }
    }
    return [...unique];
  }

  async function ensureCollectionInfo(identifiers: Iterable<string>): Promise<void> {
    const mapping = get(assetToCollection);
    const toFetch: string[] = [];
    const inflight = new Set<Promise<void>>();

    for (const resolvedId of resolveUniqueIds(identifiers)) {
      if (mapping[resolvedId] !== undefined) {
        continue;
      }

      const running = inflightByAsset.get(resolvedId);
      if (running) {
        inflight.add(running);
        continue;
      }

      queuedAssets.delete(resolvedId);
      toFetch.push(resolvedId);
    }

    if (toFetch.length > 0) {
      inflight.add(trackFetch(toFetch, ENSURE_MAPPING_OPTIONS));
    }

    if (inflight.size === 0) {
      return;
    }

    await raceWithTimeout(Promise.all(inflight), ENSURE_MAPPING_TIMEOUT_MS);
  }

  function getCollectionInformation(resolvedId: string): void {
    const mapping = get(assetToCollection);
    if (mapping[resolvedId] !== undefined || queuedAssets.has(resolvedId) || inflightByAsset.has(resolvedId)) {
      return;
    }

    queuedAssets.add(resolvedId);
    startPromise(processBatch());
  }

  function getCollectionId(assetId: string): string | undefined {
    const resolvedId = resolveAssetIdentifier(assetId);
    getCollectionInformation(resolvedId);
    return get(assetToCollection)[resolvedId];
  }

  function getCollectionMainAsset(collectionId: string): string | undefined {
    return get(collectionMainAsset)[collectionId] ?? undefined;
  }

  function useCollectionId(assetId: MaybeRef<string>): ComputedRef<string | undefined> {
    return computed<string | undefined>(() => getCollectionId(get(assetId)));
  }

  function useCollectionMainAsset(collectionId: MaybeRef<string>): ComputedRef<string | undefined> {
    return computed<string | undefined>(() => getCollectionMainAsset(get(collectionId)));
  }

  return {
    ensureCollectionInfo,
    getCollectionId,
    getCollectionMainAsset,
    useCollectionId,
    useCollectionMainAsset,
  };
});
