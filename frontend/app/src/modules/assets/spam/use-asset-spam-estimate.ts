import type { SpamPredictionToken } from '@/modules/assets/api/use-asset-spam-prediction-api';
import { get } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, toValue, watch } from 'vue';
import { liveSessionKey, onSessionCleared } from '@/modules/core/session/session-lifecycle';
import { isErc20TokenIdentifier, type SpamAssessment, spamAssessmentRevision, useSpamAssessments } from './use-spam-assessments';
import { type SpamMarker, useSpamMarker } from './use-spam-marker';
import { useSpamTokenTrust } from './use-spam-token-trust';

interface UseAssetSpamEstimateOptions {
  /** The asset is already marked as spam, so the decision is made and no estimate is asked for. */
  isSpam?: MaybeRefOrGetter<boolean>;
}

interface UseAssetSpamEstimateReturn {
  /** Undefined while the asset is not eligible, so callers render nothing for it. */
  assessment: ComputedRef<SpamAssessment | undefined>;
}

/** A row's spam marker together with the estimate behind it, for the label's popover. */
export interface AssetSpamMark extends SpamMarker {
  assessment?: SpamAssessment;
}

interface UseAssetSpamEstimatesReturn {
  /** The estimate for one of the identifiers, undefined when it is not eligible or not asked yet. */
  estimate: (identifier: string) => SpamAssessment | undefined;
  /** The ring and label for one of the identifiers, undefined when it gets none. */
  mark: (identifier: string) => AssetSpamMark | undefined;
}

/**
 * Finished estimates from this session, shared by every caller.
 *
 * @remarks
 * The asset menu's content unmounts when the menu closes, and the balance tables remount on every
 * visit, so an instance-level cache would ask the model again each time. Emptied at logout so no
 * token from the last profile stays in memory, and each entry also carries its session so a reply
 * that lands after logout is never read by the next login. Unavailable outcomes are left out so a
 * later mount can retry them.
 */
const settled = new Map<string, { session: number | undefined; revision: number; assessment: SpamAssessment }>();

function settledFor(identifier: string, session: number | undefined): SpamAssessment | undefined {
  const entry = settled.get(identifier);
  return entry && entry.session === session && entry.revision === spamAssessmentRevision(identifier) ? entry.assessment : undefined;
}

/**
 * The spam model's estimates for a set of assets, asked for only while this composable is mounted.
 *
 * @remarks
 * Only ERC-20 tokens are sent, and they go through `useTokensToAssess`, so curated, whitelisted
 * and already-marked tokens are skipped and nothing is sent until their metadata has loaded. In a
 * balance list that leaves the uncurated tokens, which is where spam hides. Each token is asked
 * about once per session across every caller, unless the user edits its metadata.
 */
export function useAssetSpamEstimates(identifiers: MaybeRefOrGetter<readonly string[]>): UseAssetSpamEstimatesReturn {
  const { isMarkedAsSpam, isTrustedForSpamDisplay, useTokensToAssess } = useSpamTokenTrust();
  const { spamMarker } = useSpamMarker();
  const session = liveSessionKey();

  // Keyed, so registering again from every caller replaces the same listener.
  onSessionCleared('asset-spam-estimate', () => settled.clear());

  const candidates = computed<SpamPredictionToken[]>(() => {
    const current = get(session);
    const unique = new Set(toValue(identifiers));
    return [...unique]
      .filter(id => isErc20TokenIdentifier(id) && !settledFor(id, current))
      .map(identifier => ({ identifier }));
  });

  const { assessments } = useSpamAssessments(useTokensToAssess(candidates));

  watch(assessments, (current) => {
    for (const [id, assessment] of Object.entries(current)) {
      if (assessment.status === 'ready' || assessment.status === 'unsupported')
        settled.set(id, { assessment, revision: spamAssessmentRevision(id), session: get(session) });
    }
  }, { immediate: true });

  function estimate(identifier: string): SpamAssessment | undefined {
    if (!isErc20TokenIdentifier(identifier) || isMarkedAsSpam(identifier) || isTrustedForSpamDisplay(identifier))
      return undefined;
    return get(assessments)[identifier] ?? settledFor(identifier, get(session));
  }

  function mark(identifier: string): AssetSpamMark | undefined {
    const assessment = estimate(identifier);
    const marker = spamMarker(identifier, assessment);
    return marker ? { ...marker, assessment } : undefined;
  }

  return { estimate, mark };
}

/**
 * The spam model's estimate for one asset, asked for only while this composable is mounted.
 *
 * @remarks
 * Meant for surfaces the user opens on purpose (the asset page, the asset menu). The page passes
 * its own `isSpam`, which updates as soon as the user marks the token, ahead of the cached asset
 * info.
 */
export function useAssetSpamEstimate(
  identifier: MaybeRefOrGetter<string>,
  options: UseAssetSpamEstimateOptions = {},
): UseAssetSpamEstimateReturn {
  const { estimate } = useAssetSpamEstimates(() => (toValue(options.isSpam) ? [] : [toValue(identifier)]));

  const assessment = computed<SpamAssessment | undefined>(() =>
    (toValue(options.isSpam) ? undefined : estimate(toValue(identifier))));

  return { assessment };
}
