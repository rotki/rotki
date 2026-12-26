import type { HistoricalBalanceDivergencePayload, HistoricalBalanceDivergenceResponse } from '@/modules/history/balances/types';
import type { AutoRemediationAttempt, DataIssue } from '@/modules/history/data-issues/schemas';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, toValue } from 'vue';
import { isAccountingUpdateEnabled } from '@/modules/core/common/feature-flags';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { captureSession } from '@/modules/core/session/session-lifecycle';
import { useArchiveNodes } from '@/modules/history/balances/use-archive-nodes';
import { type DivergenceBoundaryEvent, useBalanceDivergence } from '@/modules/history/balances/use-balance-divergence';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { costBasisDivergenceTimestamp } from '@/modules/history/data-issues/use-data-issue-cost-basis-context';
import { dataIssueDivergenceKey, latestBalanceCheck, type RepullState, useDataIssueDivergenceStore } from '@/modules/history/data-issues/use-data-issue-divergence-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { usePremiumStore } from '@/modules/premium/use-premium-store';
import { PinnedNames } from '@/modules/session/types';
import { usePinnedPanel } from '@/modules/shell/pinned/use-pinned-panel';

interface UseDataIssueDivergenceReturn {
  available: ComputedRef<boolean>;
  archiveUnavailable: ComputedRef<boolean>;
  premium: Readonly<Ref<boolean>>;
  boundaries: ComputedRef<DivergenceBoundaryEvent[]>;
  canSearch: ComputedRef<boolean>;
  chain: ComputedRef<string | undefined>;
  chainName: ComputedRef<string>;
  checkingArchive: Readonly<Ref<boolean>>;
  error: Readonly<Ref<string | undefined>>;
  loading: ComputedRef<boolean>;
  missingArchive: ComputedRef<boolean>;
  repullState: ComputedRef<RepullState | undefined>;
  search: () => Promise<void>;
  /** Inclusive cutoff (ms) for the displayed comparison or the next search. */
  searchTimestamp: ComputedRef<number>;
  status: ComputedRef<HistoricalBalanceDivergenceResponse['status'] | undefined>;
  summary: ComputedRef<string | undefined>;
  summaryInFooter: ComputedRef<boolean>;
  view: (boundary: DivergenceBoundaryEvent) => void;
}

/**
 * Searches the affected EVM wallet through the issue's timestamp, excluding later corrections.
 *
 * @remarks
 * The result, error and running state are kept in {@link useDataIssueDivergenceStore}, so a search
 * survives the drawer closing and is shared with the pinned rail showing the same issue.
 */
export function useDataIssueDivergence(issue: MaybeRefOrGetter<DataIssue>): UseDataIssueDivergenceReturn {
  const { getChainName, getEvmChainName, matchChain } = useSupportedChains();
  const store = useDataIssueDivergenceStore();
  const { activeActions, errors, results } = storeToRefs(store);
  const key = computed<string>(() => dataIssueDivergenceKey(toValue(issue)));
  const { premium } = storeToRefs(usePremiumStore());
  const { investigating } = storeToRefs(useDataIssueRemediationStore());
  const savedCheck = computed<AutoRemediationAttempt | undefined>(() => {
    const current = get(key);
    if (get(results).has(current) || store.repulls.get(current) === 'updated')
      return undefined;
    return latestBalanceCheck(toValue(issue));
  });
  const divergence = useBalanceDivergence(() => get(results).get(get(key)) ?? get(savedCheck)?.divergence);
  const { pin } = usePinnedPanel(PinnedNames.BALANCE_DIVERGENCE);

  const chain = computed<string | undefined>(() => matchChain(toValue(issue).location));
  const chainName = computed<string>(() => {
    const selectedChain = get(chain);
    return selectedChain ? getChainName(selectedChain) : '';
  });
  const requestTimestamp = computed<number>(() => costBasisDivergenceTimestamp(toValue(issue)));
  const searchTimestamp = computed<number>(() => {
    const saved = get(savedCheck);
    return saved?.divergence && saved.toTimestamp !== undefined ? saved.toTimestamp * 1000 : get(requestTimestamp);
  });

  const payload = computed<HistoricalBalanceDivergencePayload | undefined>(() => {
    const current = toValue(issue);
    const selectedChain = get(chain);
    const evmChain = selectedChain ? getEvmChainName(selectedChain) : undefined;
    const searchableKind = current.kind === IssueKind.NEGATIVE_BALANCE
      || current.kind === IssueKind.CURRENT_BALANCE_MISMATCH
      || current.kind === IssueKind.MISSING_COST_BASIS;
    if (!isAccountingUpdateEnabled() || !searchableKind || current.protocol
      || !evmChain || !current.asset || !current.locationLabel) {
      return undefined;
    }

    return {
      address: current.locationLabel,
      asset: current.asset,
      evmChain,
      issueId: current.id,
      toTimestamp: Math.floor(get(requestTimestamp) / 1000),
    };
  });

  const available = computed<boolean>(() => !!get(payload));
  const { hasArchiveNode, loading: checkingArchive, unavailable } = useArchiveNodes(() => {
    const selectedChain = get(chain);
    return get(premium) && get(available) && selectedChain ? [selectedChain] : [];
  });
  const hasArchive = hasArchiveNode(chain);
  const loading = computed<boolean>(() => get(investigating) === toValue(issue).id || get(divergence.loading)
    || get(activeActions).get(toValue(issue).id) === 'search');
  const archiveUnavailable = computed<boolean>(() => get(unavailable).includes(get(chain) ?? ''));
  const missingArchive = computed<boolean>(() => get(premium) && !get(archiveUnavailable) && get(available) && !get(checkingArchive) && !get(hasArchive));
  const repullState = computed<RepullState | undefined>(() => store.repullState(toValue(issue)));
  const canSearch = computed<boolean>(() => get(premium) && get(available) && !get(checkingArchive)
    && get(hasArchive) && !get(loading)
    && get(repullState) !== 'repulling');
  const status = computed<HistoricalBalanceDivergenceResponse['status'] | undefined>(() => get(divergence.result)?.status);
  const error = computed<string | undefined>(() => get(errors).get(get(key)));

  async function search(): Promise<void> {
    const scope = get(payload);
    if (!scope || !get(canSearch))
      return;

    const sameSession = captureSession();
    const searchKey = get(key);
    const previous = get(divergence.result);
    const { id } = toValue(issue);
    store.setActiveAction(id, 'search');
    try {
      await divergence.find(scope);
      if (!sameSession())
        return;
      const result = get(divergence.result);
      if (result && result !== previous) {
        store.setResult(searchKey, result);
        store.setRepull(searchKey);
      }
      store.setError(searchKey, get(divergence.error));
    }
    finally {
      if (sameSession())
        store.setActiveAction(id);
    }
  }

  function view(boundary: DivergenceBoundaryEvent): void {
    const scope = get(payload);
    if (scope) {
      pin({ issue: toValue(issue) });
      divergence.navigate(boundary.event, scope.asset);
    }
  }

  return {
    archiveUnavailable,
    available,
    boundaries: divergence.boundaries,
    canSearch,
    chain,
    chainName,
    checkingArchive,
    error,
    loading,
    missingArchive,
    premium,
    repullState,
    search,
    searchTimestamp,
    status,
    summary: divergence.summary,
    summaryInFooter: divergence.summaryInFooter,
    view,
  };
}
