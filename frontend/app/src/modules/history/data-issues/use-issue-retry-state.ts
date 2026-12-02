import type { RouteLocationRaw } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { get } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, toValue } from 'vue';
import { canRetry, IssueKind, IssueState } from '@/modules/history/data-issues/constants';
import { relatedEventRoute } from '@/modules/history/data-issues/transforms';
import { PremiumFeature, useFeatureAccess } from '@/modules/premium/use-feature-access';

interface AssetMovementMatchingAccessReturn {
  readonly allowed: Readonly<Ref<boolean>>;
}

/**
 * Single point of access for the `ASSET_MOVEMENT_MATCHING` premium gate across data-issue
 * actions, cards, drawers, and remediation handlers.
 */
export function useAssetMovementMatchingAccess(): AssetMovementMatchingAccessReturn {
  const { allowed } = useFeatureAccess(PremiumFeature.ASSET_MOVEMENT_MATCHING);
  return { allowed };
}

/**
 * The "go to event" route for an issue, opening the asset movement matching dialog only for a user
 * who can write in it.
 */
export function useIssueEventRoute(): (issue: DataIssue) => RouteLocationRaw | undefined {
  const { allowed } = useAssetMovementMatchingAccess();
  return (issue: DataIssue): RouteLocationRaw | undefined =>
    relatedEventRoute(issue, { assetMovementMatching: get(allowed) });
}

interface UseIssueRetryStateReturn {
  readonly retryDisabled: ComputedRef<boolean>;
  readonly retryRequiresPremium: ComputedRef<boolean>;
  readonly showRetry: ComputedRef<boolean>;
}

/**
 * Shared retry visibility and premium-gating state for an issue across card actions and the
 * detail footer.
 */
export function useIssueRetryState(
  issue: MaybeRefOrGetter<DataIssue>,
  busy: MaybeRefOrGetter<boolean> = false,
): UseIssueRetryStateReturn {
  const { allowed: matchingAllowed } = useAssetMovementMatchingAccess();

  const showRetry = computed<boolean>(() => {
    const current = toValue(issue);
    return canRetry(current.kind, current.state) || current.state === IssueState.AUTO_REMEDIATING;
  });

  const retryRequiresPremium = computed<boolean>(() => {
    const current = toValue(issue);
    return current.kind === IssueKind.UNMATCHED_EXCHANGE_TRANSFER && !get(matchingAllowed);
  });

  const retryDisabled = computed<boolean>(() => {
    const current = toValue(issue);
    return toValue(busy) || !canRetry(current.kind, current.state) || get(retryRequiresPremium);
  });

  return {
    retryDisabled,
    retryRequiresPremium,
    showRetry,
  };
}
