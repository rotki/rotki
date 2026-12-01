import { computed, type ComputedRef, type MaybeRefOrGetter, toValue } from 'vue';
import { type AssetWithResolutionStatus, useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useAssetsStore } from '@/modules/assets/use-assets-store';

/**
 * Whether resolved asset metadata identifies a curated token (CoinGecko, CryptoCompare, or
 * collection membership).
 *
 * @remarks
 * Colibri runs the provenance-disabled model export, so canonical curated tokens can score above
 * threshold on metadata alone. Data-issue and reconciliation surfaces use this check to skip
 * calling them out as potential spam.
 */
export function isCuratedAssetInfo(info: AssetWithResolutionStatus | null | undefined): boolean {
  return Boolean(info?.resolved && [info.coingecko, info.cryptocompare, info.collectionId].some(Boolean));
}

interface UseSpamTokenTrustReturn {
  isTrustedForSpamDisplay: (identifier?: string | null) => boolean;
  /**
   * Already marked as spam, by the user or by rotki's own detection. The decision is made, so
   * surfaces say "Spam" and never ask the model for a "Likely spam" estimate.
   */
  isMarkedAsSpam: (identifier?: string | null) => boolean;
  useTokensToAssess: <T extends { identifier: string }>(candidates: MaybeRefOrGetter<readonly T[]>) => ComputedRef<T[]>;
}

/**
 * Identifies tokens whose spam-model flags should not be surfaced as potential spam.
 *
 * @remarks
 * Colibri runs the provenance-disabled model export, so canonical curated tokens and
 * user-whitelisted false positives can score above threshold; data-issue and reconciliation
 * surfaces skip calling them out as potential spam.
 */
export function useSpamTokenTrust(): UseSpamTokenTrustReturn {
  const assetsStore = useAssetsStore();
  const { getAssetInfo, isAssetInfoLoading } = useAssetInfoRetrieval();

  const isTrustedForSpamDisplay = (identifier?: string | null): boolean => {
    if (!identifier)
      return false;

    return assetsStore.isAssetWhitelisted(identifier) || isCuratedAssetInfo(getAssetInfo(identifier));
  };

  const isMarkedAsSpam = (identifier?: string | null): boolean =>
    !!identifier && getAssetInfo(identifier)?.isSpam === true;

  /**
   * The untrusted, unmarked candidates to send to the spam model, held at the previous selection
   * while any candidate's metadata is still loading.
   *
   * @remarks
   * Trust comes from asset metadata, which loads asynchronously and settles one key at a time.
   * Selecting tokens as they settle would score curated tokens before the trust check can exclude
   * them, and would send a growing request per settled key. Every candidate is still checked on
   * each pass, so all of their lookups are queued in one batch. A lookup that settled without
   * metadata counts as settled. Holding the previous selection keeps a row that arrives later from
   * clearing the scores already shown.
   */
  function useTokensToAssess<T extends { identifier: string }>(candidates: MaybeRefOrGetter<readonly T[]>): ComputedRef<T[]> {
    return computed<T[]>((previous) => {
      const selected: T[] = [];
      let loading = false;
      for (const token of toValue(candidates)) {
        if (isTrustedForSpamDisplay(token.identifier) || isMarkedAsSpam(token.identifier))
          continue;
        if (isAssetInfoLoading(token.identifier))
          loading = true;
        else
          selected.push(token);
      }
      return loading ? previous ?? [] : selected;
    });
  }

  return { isMarkedAsSpam, isTrustedForSpamDisplay, useTokensToAssess };
}
