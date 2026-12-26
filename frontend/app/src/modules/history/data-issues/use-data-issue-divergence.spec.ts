import type { z } from 'zod';
import type { useHistoricalBalancesApi } from '@/modules/balances/api/use-historical-balances-api';
import type { PinnedNames, PinnedPanelProps } from '@/modules/session/types';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { mockUseTaskHandler } from '@test/utils/mocks/task-runner';
import { flushPromises, mount } from '@vue/test-utils';
import { get, set } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok, type Result } from 'plainfp/result';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { effectScope, ref } from 'vue';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import { Cancelled, type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { HistoricalBalanceDivergenceResponse } from '@/modules/history/balances/types';
import DataIssueBalanceDivergence from '@/modules/history/data-issues/components/DataIssueBalanceDivergence.vue';
import { IssueKind, IssueState } from '@/modules/history/data-issues/constants';
import { AutoRemediationAttempt, type DataIssue } from '@/modules/history/data-issues/schemas';
import { useDataIssueDivergence } from '@/modules/history/data-issues/use-data-issue-divergence';
import { dataIssueDivergenceKey, useDataIssueDivergenceStore } from '@/modules/history/data-issues/use-data-issue-divergence-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useBalanceInvestigationRecovery } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import { usePremiumStore } from '@/modules/premium/use-premium-store';

const { enabled, nodes, fetchNodes, findDivergence, runTask, pin, requestNavigation, setHighlightTarget } = vi.hoisted(() => ({
  enabled: { value: true },
  fetchNodes: vi.fn<(chain: string) => void>(),
  findDivergence: vi.fn<ReturnType<typeof useHistoricalBalancesApi>['findHistoricalBalanceDivergence']>(),
  nodes: { archive: true },
  pin: vi.fn<(props: PinnedPanelProps[typeof PinnedNames.BALANCE_DIVERGENCE]) => void>(),
  requestNavigation: vi.fn<(request: object) => void>(),
  runTask: vi.fn<() => Promise<Result<z.input<typeof HistoricalBalanceDivergenceResponse>, TaskError>>>(),
  setHighlightTarget: vi.fn<(type: string, target: object) => void>(),
}));

vi.mock('@/modules/core/tasks/use-task-handler', async importOriginal =>
  mockUseTaskHandler(await importOriginal<Record<string, unknown>>(), { runTask }));

vi.mock('@/modules/balances/api/use-historical-balances-api', () => ({
  useHistoricalBalancesApi: (): object => ({ findHistoricalBalanceDivergence: findDivergence }),
}));

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): object => ({ getAssetField: (): string => 'ETH' }),
}));

vi.mock('@/modules/history/events/use-history-event-navigation', () => ({
  HighlightTargetTypes: { ACCOUNTING_EVENT: 'accountingEvent' },
  useHistoryEventNavigation: (): object => ({ requestNavigation, setHighlightTarget }),
}));

vi.mock('@/modules/shell/pinned/use-pinned-panel', () => ({
  usePinnedPanel: (): object => ({ pin }),
}));

vi.mock('@/modules/core/common/feature-flags', () => ({
  isAccountingUpdateEnabled: (): boolean => enabled.value,
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): object => ({
    getChainName: (chain: string): string => chain === 'eth' ? 'Ethereum' : chain,
    getEvmChainName: (chain: string): string | undefined => chain === 'eth' ? 'ethereum' : undefined,
    matchChain: (location: string): string | undefined => location === 'ethereum' ? 'eth' : undefined,
  }),
}));

vi.mock('@/modules/settings/api/use-evm-nodes-api', () => ({
  useEvmNodesApi: (chain: string): object => ({
    fetchEvmNodes: async (): Promise<{ active: boolean; isArchive: boolean; weight: number }[]> => {
      fetchNodes(chain);
      return [{ active: true, isArchive: nodes.archive, weight: 1 }];
    },
  }),
}));

function makeIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return createMock<DataIssue>({
    autoRemediationAttempts: [],
    asset: 'ETH',
    kind: IssueKind.NEGATIVE_BALANCE,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    protocol: null,
    id: 7,
    tsEnd: 1710000000123,
    ...overrides,
  });
}

function makeResult(overrides: Partial<z.input<typeof HistoricalBalanceDivergenceResponse>> = {}): z.input<typeof HistoricalBalanceDivergenceResponse> {
  return {
    address: '0x0000000000000000000000000000000000000001',
    asset: 'ETH',
    firstDiverged: {
      blockNumber: 42,
      difference: '1',
      eventIdentifier: 123,
      groupIdentifier: 'group-1',
      onchainBalance: '3',
      timestamp: 1710000000,
      trackedBalance: '2',
      txHash: null,
    },
    lastMatching: null,
    location: 'ethereum',
    probes: [],
    status: 'diverged_from_start',
    tolerance: '0',
    totalEvents: 1,
    ...overrides,
  };
}

let scope = effectScope();

function useDiagnostic(issue: DataIssue): ReturnType<typeof useDataIssueDivergence> {
  const result = scope.run(() => useDataIssueDivergence(() => issue));
  assert(result);
  return result;
}

describe('useDataIssueDivergence bounded wallet search with independent view instances', () => {
  beforeEach(() => {
    scope = effectScope();
    setActivePinia(createPinia());
    usePremiumStore().premium = true;
    vi.clearAllMocks();
    findDivergence.mockResolvedValue({ taskId: 1 });
    runTask.mockReset();
    runTask.mockResolvedValue(ok(makeResult()));
    enabled.value = true;
    nodes.archive = true;
  });

  afterEach(() => scope.stop());

  it.each([IssueKind.NEGATIVE_BALANCE, IssueKind.CURRENT_BALANCE_MISMATCH])('should search %s through its timestamp in seconds with no manual selection', async (kind) => {
    const diagnostic = useDiagnostic(makeIssue({ kind }));
    await flushPromises();
    expect(fetchNodes).toHaveBeenCalledWith('eth');
    expect(get(diagnostic.canSearch)).toBe(true);
    await diagnostic.search();
    expect(findDivergence).toHaveBeenCalledWith({
      address: '0x0000000000000000000000000000000000000001',
      asset: 'ETH',
      evmChain: 'ethereum',
      issueId: 7,
      toTimestamp: 1710000000,
    });
  });

  it.each([
    { protocol: 'aave-v3' },
    { location: 'kraken' },
    { locationLabel: null },
    { asset: null },
    { kind: IssueKind.UNMATCHED_BRIDGE },
    { kind: IssueKind.REBASING_TOKEN },
  ] satisfies Partial<DataIssue>[])('should not offer archive wallet diagnosis for an unsupported issue %s', async (overrides) => {
    const diagnostic = useDiagnostic(makeIssue(overrides));
    await flushPromises();
    expect(get(diagnostic.available)).toBe(false);
    await diagnostic.search();
    expect(findDivergence).not.toHaveBeenCalled();
    expect(fetchNodes).not.toHaveBeenCalled();
  });

  it('should hide the diagnostic when the accounting update is disabled', async () => {
    enabled.value = false;
    const diagnostic = useDiagnostic(makeIssue());
    await flushPromises();
    expect(get(diagnostic.available)).toBe(false);
    await diagnostic.search();
    expect(findDivergence).not.toHaveBeenCalled();
  });

  it('should restore persisted boundaries without issuing another search', async () => {
    const diagnostic = useDiagnostic(makeIssue({
      autoRemediationAttempts: [{ divergence: HistoricalBalanceDivergenceResponse.parse(makeResult()), strategy: 'balance_divergence' }],
    }));
    await flushPromises();
    expect(get(diagnostic.boundaries)[0]?.event.eventIdentifier).toBe(123);
    expect(findDivergence).not.toHaveBeenCalled();
  });

  it('should show a closed shortfall’s saved cutoff until a manual search checks the issue end', async () => {
    const issue = makeIssue({
      autoRemediationAttempts: [AutoRemediationAttempt.parse({
        divergence: makeResult({ firstDiverged: null, status: 'no_divergence' }),
        strategy: 'balance_divergence',
        toTimestamp: 1,
      })],
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: undefined,
      state: IssueState.RESOLVED,
      tsEnd: 2000,
    });
    const wrapper = mount(DataIssueBalanceDivergence, {
      global: {
        stubs: {
          DateDisplay: { props: ['timestamp'], template: '<span>{{ timestamp }}</span>' },
          DivergenceComparison: true,
          DivergenceOutcome: true,
          I18nT: { template: '<span><slot name="date" /></span>' },
          RuiTooltip: { template: '<span><slot /></span>' },
        },
      },
      props: { issue },
    });
    await flushPromises();
    const tooltip = wrapper.get('[data-testid="data-issue-divergence-scope"]');
    const search = wrapper.get('[data-testid="data-issue-find-divergence"]');
    expect(tooltip.text()).toBe('1000');
    runTask.mockResolvedValueOnce(err(Cancelled({ message: 'cancelled' })));
    await search.trigger('click');
    await flushPromises();
    expect(tooltip.text()).toBe('1000');
    await search.trigger('click');
    await flushPromises();
    expect(findDivergence).toHaveBeenCalledWith(expect.objectContaining({ toTimestamp: 2 }));
    expect(tooltip.text()).toBe('2000');
  });

  it('should skip node discovery and searches on free profiles', async () => {
    usePremiumStore().premium = false;
    const diagnostic = useDiagnostic(makeIssue());
    await flushPromises();
    expect(get(diagnostic.canSearch)).toBe(false);
    await diagnostic.search();
    expect(fetchNodes).not.toHaveBeenCalled();
    expect(findDivergence).not.toHaveBeenCalled();
  });

  it('should discard a search that finished after the profile changed', async () => {
    const first = useDiagnostic(makeIssue());
    await flushPromises();
    const search = first.search();
    endSession();
    beginSession();
    await search;
    expect(runTask).toHaveBeenCalledOnce();
    expect(get(useDiagnostic(makeIssue()).boundaries)).toEqual([]);
  });

  it('should block queries without an archive node', async () => {
    nodes.archive = false;
    const diagnostic = useDiagnostic(makeIssue());
    await flushPromises();
    expect(get(diagnostic.available)).toBe(true);
    expect(get(diagnostic.missingArchive)).toBe(true);
    expect(get(diagnostic.canSearch)).toBe(false);
    await diagnostic.search();
    expect(findDivergence).not.toHaveBeenCalled();
  });

  it('should allow a new search after losing the last automatic completion while offline', async () => {
    const connected = ref<boolean>(true);
    scope.run(() => useBalanceInvestigationRecovery(connected));
    const store = useDataIssueRemediationStore();
    const first = useDiagnostic(makeIssue());
    await flushPromises();
    store.setInvestigation(7);
    expect(get(first.canSearch)).toBe(false);

    set(connected, false);
    expect(store.investigating).toBeUndefined();
    expect(store.investigationsCompleted).toBe(0);
    set(connected, true);
    expect(store.investigationsCompleted).toBe(1);

    const reopened = useDiagnostic(makeIssue({
      autoRemediationAttempts: [AutoRemediationAttempt.parse({
        divergence: makeResult({ firstDiverged: null, status: 'no_divergence' }),
        strategy: 'balance_divergence',
      })],
    }));
    await flushPromises();
    expect(get(reopened.status)).toBe('no_divergence');
    expect(get(reopened.canSearch)).toBe(true);
    await reopened.search();
    expect(findDivergence).toHaveBeenCalledOnce();
    set(connected, false);
    set(connected, true);
    expect(store.investigationsCompleted).toBe(1);
  });

  it('should prevent duplicate searches when reconnecting loads a newly saved check', async () => {
    let finish = (): void => {};
    runTask.mockImplementationOnce(async () => new Promise((resolve) => {
      finish = (): void => resolve(ok(makeResult()));
    }));
    const first = useDiagnostic(makeIssue());
    await flushPromises();
    const search = first.search();
    const connected = ref<boolean>(true);
    scope.run(() => useBalanceInvestigationRecovery(connected));
    useDataIssueRemediationStore().setInvestigation(7);
    set(connected, false);
    set(connected, true);
    const second = useDiagnostic(makeIssue({
      autoRemediationAttempts: [AutoRemediationAttempt.parse({
        divergence: makeResult({ firstDiverged: null, status: 'no_divergence' }),
        strategy: 'balance_divergence',
        timestamp: 1710000002,
      })],
    }));
    await flushPromises();
    try {
      expect(get(first.loading)).toBe(true);
      expect(get(second.loading)).toBe(true);
      expect(get(second.canSearch)).toBe(false);
      await second.search();
      expect(findDivergence).toHaveBeenCalledOnce();
    }
    finally {
      finish();
      await search;
    }
    expect(get(second.loading)).toBe(false);
    expect(get(second.canSearch)).toBe(true);
    expect(get(second.status)).toBe('no_divergence');
  });

  it('should pin the issue before navigating to a checkpoint', async () => {
    const issue = makeIssue();
    const diagnostic = useDiagnostic(issue);
    await flushPromises();
    await diagnostic.search();
    const boundary = get(diagnostic.boundaries)[0];
    assert(boundary);
    diagnostic.view(boundary);
    expect(pin).toHaveBeenCalledWith({ issue });
    expect(setHighlightTarget).toHaveBeenCalledWith('accountingEvent', { groupIdentifier: 'group-1', identifier: 123 });
    expect(requestNavigation).toHaveBeenCalledWith({ assetFilter: 'ETH', highlightedAccountingEvent: 123, targetGroupIdentifier: 'group-1' });
    expect(pin.mock.invocationCallOrder[0]).toBeLessThan(requestNavigation.mock.invocationCallOrder[0]);
  });

  it('should keep completed boundaries for a later view of the same issue', async () => {
    const first = useDiagnostic(makeIssue());
    await flushPromises();
    await first.search();
    const previous = get(first.boundaries);
    expect(previous).toHaveLength(1);
    scope.stop();
    scope = effectScope();
    expect(get(useDiagnostic(makeIssue()).boundaries)).toEqual(previous);
    expect(get(useDiagnostic(makeIssue({ tsEnd: 1720000000000 })).boundaries)).toEqual([]);
    expect(findDivergence).toHaveBeenCalledOnce();
  });

  it.each([TaskFailed({ message: 'Archive request failed' }), Cancelled({ message: 'cancelled' })])('should keep a refetched window invalidated after %s until a successful search', async (failure) => {
    const issue = makeIssue({
      autoRemediationAttempts: [{ divergence: HistoricalBalanceDivergenceResponse.parse(makeResult()), strategy: 'balance_divergence' }],
    });
    useDataIssueDivergenceStore().setRepull(dataIssueDivergenceKey(issue), 'updated');
    const diagnostic = useDiagnostic(issue);
    await flushPromises();
    runTask.mockResolvedValueOnce(err(failure));
    await diagnostic.search();
    expect(runTask).toHaveBeenCalledOnce();
    expect(get(diagnostic.error)).toBe(failure._tag === 'TaskFailed' ? 'Archive request failed' : undefined);
    expect(get(useDiagnostic(issue).boundaries)).toEqual([]);
    expect(get(diagnostic.repullState)).toBe('updated');
    await diagnostic.search();
    expect(get(diagnostic.repullState)).toBeUndefined();
    expect(get(diagnostic.boundaries)).toHaveLength(1);
  });

  it.each([TaskFailed({ message: 'Archive request failed' }), Cancelled({ message: 'cancelled' })])('should preserve successful boundaries after a re-run ends with %s across reopened and pinned views', async (failure) => {
    const first = useDiagnostic(makeIssue());
    await flushPromises();
    await first.search();
    const previous = get(first.boundaries);
    expect(previous).toHaveLength(1);
    const pinned = useDiagnostic(makeIssue());
    await flushPromises();
    runTask.mockResolvedValueOnce(err(failure));
    await first.search();
    await flushPromises();
    const expectedError = failure._tag === 'TaskFailed' ? 'Archive request failed' : undefined;
    expect(get(first.boundaries)).toEqual(previous);
    expect(get(pinned.boundaries)).toEqual(previous);
    expect(get(pinned.error)).toBe(expectedError);
    scope.stop();
    scope = effectScope();
    const reopened = useDiagnostic(makeIssue());
    expect(get(reopened.boundaries)).toEqual(previous);
    expect(get(reopened.error)).toBe(expectedError);
    expect(get(useDiagnostic(makeIssue({ tsEnd: 1720000000000 })).error)).toBeUndefined();
    await flushPromises();
    runTask.mockResolvedValueOnce(ok(makeResult({ firstDiverged: null, status: 'no_divergence' })));
    await reopened.search();
    expect(get(reopened.boundaries)).toEqual([]);
    expect(get(reopened.error)).toBeUndefined();
    expect(get(reopened.status)).toBe('no_divergence');
  });

  it('should explain an issue with no earlier checkpoint and retain its completed status for another view', async () => {
    runTask.mockResolvedValueOnce(ok(makeResult({ firstDiverged: null, status: 'no_checkpoints', totalEvents: 0 })));
    const diagnostic = useDiagnostic(makeIssue());
    await flushPromises();
    await diagnostic.search();
    expect(get(diagnostic.status)).toBe('no_checkpoints');
    expect(get(diagnostic.summary)).toBe('balance_divergence.no_checkpoints');
    expect(get(diagnostic.boundaries)).toEqual([]);
    expect(get(diagnostic.error)).toBeUndefined();
    const reopened = useDiagnostic(makeIssue());
    expect(get(reopened.status)).toBe('no_checkpoints');
    expect(get(reopened.summary)).toBe('balance_divergence.no_checkpoints');
    expect(findDivergence).toHaveBeenCalledOnce();
  });

  it('should name the chain for display', () => {
    expect(get(useDiagnostic(makeIssue()).chainName)).toBe('Ethereum');
  });

  it('should use the current issue scope when the issue changes', async () => {
    const issue = ref<DataIssue>(makeIssue());
    const diagnostic = scope.run(() => useDataIssueDivergence(issue));
    assert(diagnostic);
    await flushPromises();
    set(issue, makeIssue({ asset: 'other-token', tsEnd: 1700000000000 }));
    await diagnostic.search();
    expect(findDivergence).toHaveBeenCalledWith(expect.objectContaining({ asset: 'other-token', toTimestamp: 1700000000 }));
  });

  it('should search missing_cost_basis through its upstream balance stop without leaking results to other issues', async () => {
    const context = {
      balanceMismatch: null,
      balanceStop: {
        appliesToFirstShortfall: true,
        eventIdentifier: 50,
        groupIdentifier: '10xstop',
        issueId: 40,
        negativeAmount: bigNumberify('-1.47'),
        timestamp: 1_700_000_000_000,
      },
      firstShortfall: {
        eventIdentifier: 51,
        issueId: 41,
        timestamp: 1_700_000_001_000,
        uncoveredAmount: bigNumberify('1.47'),
      },
      openIssuesCount: 10,
    };
    const fee1 = makeIssue({
      id: 101,
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: context,
      tsEnd: 1_785_000_000_000,
    });
    const fee2 = makeIssue({
      id: 102,
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: context,
      tsEnd: 1_786_000_000_000,
    });
    const stopIssue = makeIssue({
      id: 40,
      kind: IssueKind.NEGATIVE_BALANCE,
      tsEnd: 1_700_000_000_000,
    });

    const first = useDiagnostic(fee1);
    await flushPromises();
    expect(get(first.available)).toBe(true);
    expect(get(first.searchTimestamp)).toBe(1_700_000_000_000);
    await first.search();
    expect(findDivergence).toHaveBeenCalledWith(expect.objectContaining({ toTimestamp: 1_700_000_000 }));

    const sibling = useDiagnostic(fee2);
    const upstream = useDiagnostic(stopIssue);
    expect(get(first.status)).toBe('diverged_from_start');
    expect(get(sibling.status)).toBeUndefined();
    expect(get(upstream.status)).toBeUndefined();
    expect(findDivergence).toHaveBeenCalledOnce();
  });
});
