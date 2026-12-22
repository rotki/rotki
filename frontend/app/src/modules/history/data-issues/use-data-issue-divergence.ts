import type { HistoricalBalanceDivergencePayload, HistoricalBalanceDivergenceResponse } from '@/modules/history/balances/types';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, toValue } from 'vue';
import { isAccountingUpdateEnabled } from '@/modules/core/common/feature-flags';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { useArchiveNodes } from '@/modules/history/balances/use-archive-nodes';
import { type DivergenceBoundaryEvent, useBalanceDivergence } from '@/modules/history/balances/use-balance-divergence';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { costBasisDivergenceTimestamp } from '@/modules/history/data-issues/use-data-issue-cost-basis-context';
import { dataIssueDivergenceKey, type RepullState, useDataIssueDivergenceStore } from '@/modules/history/data-issues/use-data-issue-divergence-store';
import { PinnedNames } from '@/modules/session/types';
import { usePinnedPanel } from '@/modules/shell/pinned/use-pinned-panel';

interface UseDataIssueDivergenceReturn {
  available: ComputedRef<boolean>;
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
  /** Effective inclusive upper bound (ms) queried on-chain and shown in the scope tooltip. */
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
  const { errors, results, running } = storeToRefs(store);
  const key = computed<string>(() => dataIssueDivergenceKey(toValue(issue)));
  const divergence = useBalanceDivergence(() => get(results).get(get(key)));
  const { pin } = usePinnedPanel(PinnedNames.BALANCE_DIVERGENCE);

  const chain = computed<string | undefined>(() => matchChain(toValue(issue).location));
  const chainName = computed<string>(() => {
    const selectedChain = get(chain);
    return selectedChain ? getChainName(selectedChain) : '';
  });
  const searchTimestamp = computed<number>(() => costBasisDivergenceTimestamp(toValue(issue)));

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
      toTimestamp: Math.floor(get(searchTimestamp) / 1000),
    };
  });

  const available = computed<boolean>(() => !!get(payload));
  const { hasArchiveNode, loading: checkingArchive } = useArchiveNodes(() => {
    const selectedChain = get(chain);
    return get(available) && selectedChain ? [selectedChain] : [];
  });
  const hasArchive = hasArchiveNode(chain);
  const loading = computed<boolean>(() => get(divergence.loading) || get(running).has(get(key)));
  const missingArchive = computed<boolean>(() => get(available) && !get(checkingArchive) && !get(hasArchive));
  const repullState = computed<RepullState | undefined>(() => store.repulls.get(get(key)));
  const canSearch = computed<boolean>(() => get(available) && !get(checkingArchive)
    && get(hasArchive) && !get(loading)
    && get(repullState) !== 'repulling');
  const status = computed<HistoricalBalanceDivergenceResponse['status'] | undefined>(() => get(divergence.result)?.status);
  const error = computed<string | undefined>(() => get(errors).get(get(key)));

  async function search(): Promise<void> {
    const scope = get(payload);
    if (!scope || !get(canSearch))
      return;

    const searchKey = get(key);
    store.setRepull(searchKey);
    store.setRunning(searchKey, true);
    try {
      await divergence.find(scope);
      store.setResult(searchKey, get(divergence.result));
      store.setError(searchKey, get(divergence.error));
    }
    finally {
      store.setRunning(searchKey, false);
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
    available,
    boundaries: divergence.boundaries,
    canSearch,
    chain,
    chainName,
    checkingArchive,
    error,
    loading,
    missingArchive,
    repullState,
    search,
    searchTimestamp,
    status,
    summary: divergence.summary,
    summaryInFooter: divergence.summaryInFooter,
    view,
  };
}
