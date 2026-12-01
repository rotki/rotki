import type { SpamAssessment } from './use-spam-assessments';
import type { SpamPredictionToken } from '@/modules/assets/api/use-asset-spam-prediction-api';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, type ComputedRef, nextTick, ref, shallowRef, toValue } from 'vue';
import { useAssetSpamEstimate, useAssetSpamEstimates } from './use-asset-spam-estimate';

/** A fresh token per test: finished estimates are cached for the session, across instances. */
let counter = 0;

function freshToken(): string {
  counter += 1;
  return `eip155:1/erc20:0x${counter.toString(16).padStart(40, '0')}`;
}

const { assessments, requested, trust } = await vi.hoisted(async () => {
  const { createSpamTokenTrustMock } = await import('@test/utils/mocks/spam-token-trust');
  const assessments: { value: Record<string, SpamAssessment> } = { value: {} };
  const requested: { value?: ComputedRef<SpamPredictionToken[]> } = {};
  return { assessments, requested, trust: createSpamTokenTrustMock() };
});

vi.mock('./use-spam-token-trust', () => ({ useSpamTokenTrust: trust.useSpamTokenTrust }));

vi.mock('./use-spam-assessments', async importOriginal => ({
  ...await importOriginal<object>(),
  useSpamAssessments: (tokens: ComputedRef<SpamPredictionToken[]>): object => {
    requested.value = tokens;
    // Like the real composable, results exist only for the tokens that were asked for.
    const results = computed<Record<string, SpamAssessment>>(() => Object.fromEntries(
      toValue(tokens).flatMap(({ identifier }) => (assessments.value[identifier] ? [[identifier, assessments.value[identifier]]] : [])),
    ));
    return { assessments: results, status: shallowRef('ready') };
  },
}));

const ready: SpamAssessment = {
  prediction: { flagged: true, modelReasons: [], observedSignals: [], spamProbability: 0.97, threshold: 0.5 },
  status: 'ready',
};

describe('useAssetSpamEstimate', () => {
  let token: string;

  beforeEach(() => {
    token = freshToken();
    trust.marked.value = new Set();
    trust.pending.value = new Set();
    trust.trusted.value = new Set();
    assessments.value = { [token]: ready };
  });

  it('should ask for an uncurated erc20 token and return its assessment', () => {
    const { assessment } = useAssetSpamEstimate(token);

    expect(toValue(requested.value)).toStrictEqual([{ identifier: token }]);
    expect(assessment.value).toStrictEqual(ready);
  });

  it('should wait until the token metadata has loaded', () => {
    trust.pending.value = new Set([token]);

    useAssetSpamEstimate(token);

    expect(toValue(requested.value)).toStrictEqual([]);
  });

  it.each<[string, string | undefined, 'trusted' | 'marked' | undefined]>([
    ['a native asset', 'ETH', undefined],
    ['an empty identifier', '', undefined],
    ['a curated or whitelisted token', undefined, 'trusted'],
    ['a token already marked as spam', undefined, 'marked'],
  ])('should ask for nothing for %s', (_, identifier, set) => {
    const id = identifier ?? token;
    trust[set ?? 'trusted'].value = set ? new Set([id]) : new Set();

    const { assessment } = useAssetSpamEstimate(id);

    expect(toValue(requested.value)).toStrictEqual([]);
    expect(assessment.value).toBeUndefined();
  });

  it('should stop asking once the token is marked as spam', async () => {
    const isSpam = ref<boolean>(false);
    const { assessment } = useAssetSpamEstimate(token, { isSpam });
    expect(toValue(requested.value)).toHaveLength(1);

    isSpam.value = true;
    await nextTick();

    expect(toValue(requested.value)).toStrictEqual([]);
    expect(assessment.value).toBeUndefined();
  });

  it('should reuse a finished estimate when the menu mounts again', () => {
    useAssetSpamEstimate(token);
    expect(toValue(requested.value)).toStrictEqual([{ identifier: token }]);

    assessments.value = {};
    const { assessment } = useAssetSpamEstimate(token);

    expect(toValue(requested.value)).toStrictEqual([]);
    expect(assessment.value).toStrictEqual(ready);
  });
});

describe('useAssetSpamEstimates', () => {
  let flagged: string;
  let quiet: string;

  beforeEach(() => {
    flagged = freshToken();
    quiet = freshToken();
    trust.marked.value = new Set();
    trust.pending.value = new Set();
    trust.trusted.value = new Set();
    assessments.value = {
      [flagged]: ready,
      [quiet]: { prediction: { ...ready.prediction, flagged: false, spamProbability: 0.05 }, status: 'ready' },
    };
  });

  it('should ask once for each erc20 token in the list and nothing else', () => {
    useAssetSpamEstimates([flagged, 'ETH', quiet, flagged, 'BTC']);

    expect(toValue(requested.value)).toStrictEqual([{ identifier: flagged }, { identifier: quiet }]);
  });

  it('should ring and label only the flagged token', () => {
    const { mark } = useAssetSpamEstimates([flagged, quiet, 'ETH']);

    expect(mark(flagged)).toStrictEqual({ assessment: ready, marked: false, ring: 'warning' });
    expect(mark(quiet)).toBeUndefined();
    expect(mark('ETH')).toBeUndefined();
  });

  it('should mark a token already marked as spam without asking about it', () => {
    trust.marked.value = new Set([flagged]);

    const { mark } = useAssetSpamEstimates([flagged]);

    expect(toValue(requested.value)).toStrictEqual([]);
    expect(mark(flagged)).toStrictEqual({ assessment: undefined, marked: true, ring: 'error' });
  });

  it('should not ask again for tokens the model already answered, supported or not', () => {
    assessments.value[quiet] = { status: 'unsupported' };
    useAssetSpamEstimates([flagged, quiet]);

    assessments.value = {};
    const { estimate } = useAssetSpamEstimates([flagged, quiet]);

    expect(toValue(requested.value)).toStrictEqual([]);
    expect(estimate(flagged)).toStrictEqual(ready);
    expect(estimate(quiet)).toStrictEqual({ status: 'unsupported' });
  });
});
