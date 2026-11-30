import type { SpamPredictionToken } from '@/modules/assets/api/use-asset-spam-prediction-api';
import { get } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, toValue, watch } from 'vue';
import { liveSessionKey } from '@/modules/core/session/session-lifecycle';
import { isErc20TokenIdentifier, type SpamAssessment, useSpamAssessments } from './use-spam-assessments';
import { useSpamTokenTrust } from './use-spam-token-trust';

interface UseAssetSpamEstimateOptions {
  /** The asset is already marked as spam, so the decision is made and no estimate is asked for. */
  isSpam?: MaybeRefOrGetter<boolean>;
}

interface UseAssetSpamEstimateReturn {
  /** Undefined while the asset is not eligible, so callers render nothing for it. */
  assessment: ComputedRef<SpamAssessment | undefined>;
}

/**
 * Finished estimates from this session, shared by every caller.
 *
 * @remarks
 * The asset menu's content unmounts when the menu closes, so an instance-level cache would ask the
 * model again on every open. Keyed by session so a new login starts empty.
 */
const settled = new Map<string, { session: number | undefined; assessment: SpamAssessment }>();

function settledFor(identifier: string, session: number | undefined): SpamAssessment | undefined {
  const entry = settled.get(identifier);
  return entry && entry.session === session ? entry.assessment : undefined;
}

/**
 * The spam model's estimate for one asset, asked for only while this composable is mounted.
 *
 * @remarks
 * Meant for surfaces the user opens on purpose (the asset page, the asset menu), so the estimate
 * stays reachable from anywhere without every list querying the model. It goes through
 * `useTokensToAssess`, so curated, whitelisted and already-marked tokens are skipped, and nothing
 * is sent until the asset's metadata has loaded. A finished estimate is reused for the session.
 */
export function useAssetSpamEstimate(
  identifier: MaybeRefOrGetter<string>,
  options: UseAssetSpamEstimateOptions = {},
): UseAssetSpamEstimateReturn {
  const { isMarkedAsSpam, isTrustedForSpamDisplay, useTokensToAssess } = useSpamTokenTrust();
  const session = liveSessionKey();

  const eligible = computed<boolean>(() => {
    const id = toValue(identifier);
    return isErc20TokenIdentifier(id) && !toValue(options.isSpam);
  });

  const candidates = computed<SpamPredictionToken[]>(() => {
    const id = toValue(identifier);
    return get(eligible) && !settledFor(id, get(session)) ? [{ identifier: id }] : [];
  });

  const { assessments } = useSpamAssessments(useTokensToAssess(candidates));

  watch(assessments, (current) => {
    for (const [id, assessment] of Object.entries(current)) {
      if (assessment.status === 'ready')
        settled.set(id, { assessment, session: get(session) });
    }
  }, { immediate: true });

  const assessment = computed<SpamAssessment | undefined>(() => {
    const id = toValue(identifier);
    if (!get(eligible) || isMarkedAsSpam(id) || isTrustedForSpamDisplay(id))
      return undefined;
    return get(assessments)[id] ?? settledFor(id, get(session));
  });

  return { assessment };
}
