import { Blockchain } from '@rotki/common';
import { mockT } from '@test/i18n';
import { createMock } from '@test/utils/create-mock';
import { get } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createProgressUpdateHandler } from '@/modules/core/messaging/handlers/progress-updates';
import { SocketMessageProgressUpdateSubType } from '@/modules/core/messaging/types/base';
import { HistoricalBalanceProcessingPhase, ProgressUpdateResultData } from '@/modules/core/messaging/types/status-types';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { OnlineHistoryEventsQueryType } from '@/modules/history/events/schemas';
import { decodeActivity, decodeActivityId } from '@/modules/history/events/tx/decode.activity';
import { onlineEventsActivity } from '@/modules/history/events/tx/sync.activity';
import { protocolCacheActivity } from '@/modules/history/protocol-cache.activity';
import { ActivityKind, ActivityPart, makeActivityId } from '@/modules/task-center/core/types';
import { readActivityDetail, useActivityDetail } from '@/modules/task-center/use-activity-detail';
import { csvImportActivity, evmCsvSubject } from '@/modules/user-data/csv-import.activity';

const mockSetUndecodedTransactionsStatus = vi.fn();
const mockSetHistoricalDailyPriceStatus = vi.fn();
const mockSetHistoricalPriceStatus = vi.fn();
const mockSetStatsPriceQueryStatus = vi.fn();
const mockReportProgress = vi.fn();
const mockReportProgressByPrefix = vi.fn();
/** Which activity ids count as running, so a test can put one parent or the other in flight. */
let runningIds: string[] = [];
const mockStatusOf = vi.fn((kind: ActivityKind, ...parts: (string | number)[]) => ({
  active: runningIds.includes(makeActivityId(kind, ...parts)),
  everCompleted: false,
  running: runningIds.includes(makeActivityId(kind, ...parts)),
}));

type SupportedChains = typeof import('@/modules/core/common/use-supported-chains');

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: vi.fn<SupportedChains['useSupportedChains']>(() =>
    createMock<ReturnType<SupportedChains['useSupportedChains']>>({
      // The decoder's spelling, so a route that forgets to canonicalise composes the wrong id.
      matchChain: (chain: string) => (chain === 'ethereum' ? Blockchain.ETH : undefined),
    })),
} satisfies Partial<SupportedChains>));

vi.mock('@/modules/history/use-decoding-status-store', () => ({
  useDecodingStatusStore: vi.fn(() => ({
    setUndecodedTransactionsStatus: mockSetUndecodedTransactionsStatus,
  })),
}));

vi.mock('@/modules/assets/prices/use-historic-cache-price-store', () => ({
  useHistoricCachePriceStore: vi.fn(() => ({
    setHistoricalDailyPriceStatus: mockSetHistoricalDailyPriceStatus,
    setHistoricalPriceStatus: mockSetHistoricalPriceStatus,
    setStatsPriceQueryStatus: mockSetStatsPriceQueryStatus,
  })),
}));

vi.mock('@/modules/task-center/use-task-orchestrator', () => ({
  useTaskOrchestrator: vi.fn(() => ({
    reportProgress: mockReportProgress,
    reportProgressByPrefix: mockReportProgressByPrefix,
    statusOf: mockStatusOf,
  })),
}));

function data(subtype: SocketMessageProgressUpdateSubType): ProgressUpdateResultData {
  return createMock<ProgressUpdateResultData>({ subtype });
}

describe('createProgressUpdateHandler', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    useActivityDetail().resetDetails();
    vi.clearAllMocks();
    runningIds = [];
  });

  it('should send explorer progress only to the running EVM import', async () => {
    const handler = createProgressUpdateHandler(mockT);
    const activityId = csvImportActivity.id(evmCsvSubject);
    const detail = readActivityDetail(csvImportActivity, evmCsvSubject);
    const frame = ProgressUpdateResultData.parse({
      phase: 'fetching',
      processed: 25,
      subtype: SocketMessageProgressUpdateSubType.EVM_CSV_IMPORT,
      total: 40,
    });

    await handler.handle(frame);
    expect(mockReportProgress).not.toHaveBeenCalled();
    expect(get(detail)).toBeUndefined();
    runningIds = [activityId];
    await handler.handle(frame);
    expect(mockReportProgress).toHaveBeenCalledExactlyOnceWith(activityId, { current: 25, total: 40 });
    expect(get(detail)).toEqual({ phase: 'fetching' });
    expect(mockSetUndecodedTransactionsStatus).not.toHaveBeenCalled();
  });

  it('should route undecoded transaction updates', async () => {
    const handler = createProgressUpdateHandler(mockT);
    const result = await handler.handle(data(SocketMessageProgressUpdateSubType.UNDECODED_TRANSACTIONS));

    expect(mockSetUndecodedTransactionsStatus).toHaveBeenCalledOnce();
    expect(result).toBeNull();
  });

  it('should report decode progress onto the chain activity under its canonical chain id', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(createMock<ProgressUpdateResultData>({
      chain: 'ethereum',
      processed: 3,
      subtype: SocketMessageProgressUpdateSubType.UNDECODED_TRANSACTIONS,
      total: 10,
    }));

    // Both variants of the chain-wide decode, never a targeted one.
    expect(mockReportProgress).toHaveBeenCalledWith(decodeActivityId('eth', false), { current: 3, total: 10 });
    expect(mockReportProgress).toHaveBeenCalledWith(decodeActivityId('eth', true), { current: 3, total: 10 });
    expect(mockReportProgress).not.toHaveBeenCalledWith(
      expect.stringContaining('ethereum'),
      expect.anything(),
    );
  });

  it('should report a bitcoin decode under the chain id its redecode is submitted with', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(createMock<ProgressUpdateResultData>({
      chain: 'BTC',
      processed: 2,
      subtype: SocketMessageProgressUpdateSubType.UNDECODED_TRANSACTIONS,
      total: 4,
    }));

    expect(mockReportProgress).toHaveBeenCalledWith(decodeActivityId('btc', false), { current: 2, total: 4 });
    expect(mockReportProgress).toHaveBeenCalledWith(decodeActivityId('btc', true), { current: 2, total: 4 });
  });

  it('should fall back to the lowercased chain when it matches no known chain', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(createMock<ProgressUpdateResultData>({
      chain: 'Hyperliquid',
      processed: 1,
      subtype: SocketMessageProgressUpdateSubType.UNDECODED_TRANSACTIONS,
      total: 2,
    }));

    expect(mockReportProgress).toHaveBeenCalledWith(
      decodeActivityId('hyperliquid', false),
      { current: 1, total: 2 },
    );
  });

  describe('protocol cache rows', () => {
    const curveOnEthereum = { chain: 'ethereum', processed: 2, protocol: 'curve', total: 8 };
    const aaveOnEthereum = { chain: 'ethereum', processed: 1, protocol: 'aave', total: 4 };
    const aaveOnOptimism = { chain: 'optimism', processed: 1, protocol: 'aave', total: 4 };

    async function handleProtocolCacheFrame(frame: typeof curveOnEthereum): Promise<void> {
      await createProgressUpdateHandler(mockT).handle(createMock<ProgressUpdateResultData>({
        ...frame,
        subtype: SocketMessageProgressUpdateSubType.PROTOCOL_CACHE_UPDATES,
      }));
    }

    it('should accumulate every pair a running cache refresh has reached, the newest first', async () => {
      runningIds = [protocolCacheActivity.id()];

      await handleProtocolCacheFrame(curveOnEthereum);
      await handleProtocolCacheFrame(aaveOnOptimism);

      expect(get(readActivityDetail(protocolCacheActivity, undefined))?.protocols)
        .toStrictEqual([aaveOnOptimism, { ...curveOnEthereum, processed: 8 }]);
    });

    it('should attach only the decoding chain\'s frames to its decode, under the canonical chain id', async () => {
      const subject = { chain: 'eth', ignoreCache: false };
      runningIds = [decodeActivity.id(subject)];

      // The frames say 'ethereum' while the activity is keyed by 'eth'.
      await handleProtocolCacheFrame(curveOnEthereum);
      await handleProtocolCacheFrame(aaveOnOptimism);
      await handleProtocolCacheFrame(aaveOnEthereum);

      expect(get(readActivityDetail(decodeActivity, subject))?.protocols)
        .toStrictEqual([aaveOnEthereum, { ...curveOnEthereum, processed: 8 }]);
    });

    it('should publish nothing when neither parent is running', async () => {
      await handleProtocolCacheFrame(curveOnEthereum);

      expect(get(readActivityDetail(protocolCacheActivity, undefined))).toBeUndefined();
      expect(get(readActivityDetail(decodeActivity, { chain: 'eth', ignoreCache: false }))).toBeUndefined();
    });

    it('should keep a stopped refresh\'s rows as they were when it stopped', async () => {
      runningIds = [protocolCacheActivity.id()];
      await handleProtocolCacheFrame(curveOnEthereum);

      runningIds = [];
      await handleProtocolCacheFrame(aaveOnEthereum);

      expect(get(readActivityDetail(protocolCacheActivity, undefined))?.protocols).toStrictEqual([curveOnEthereum]);
    });

    it('should publish against the forced decode when that is the live variant', async () => {
      const forced = { chain: 'eth', ignoreCache: true };
      runningIds = [decodeActivity.id(forced)];

      await handleProtocolCacheFrame(curveOnEthereum);

      expect(get(readActivityDetail(decodeActivity, forced))?.protocols).toStrictEqual([curveOnEthereum]);
      expect(get(readActivityDetail(decodeActivity, { chain: 'eth', ignoreCache: false }))).toBeUndefined();
    });
  });

  it('should route historical price query updates', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(data(SocketMessageProgressUpdateSubType.HISTORICAL_PRICE_QUERY_STATUS));

    expect(mockSetHistoricalDailyPriceStatus).toHaveBeenCalledOnce();
  });

  it('should report liquity staking query progress onto its activity', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(createMock<ProgressUpdateResultData>({
      processed: 1,
      subtype: SocketMessageProgressUpdateSubType.LIQUITY_STAKING_QUERY,
      total: 2,
    }));

    expect(mockReportProgress).toHaveBeenCalledWith(
      makeActivityId(ActivityKind.LIQUITY, ActivityPart.STAKE),
      { current: 1, total: 2 },
    );
  });

  it('should report a staking events query onto its running online events activity, with the rate limit it waits out', async () => {
    const subject = { queryType: OnlineHistoryEventsQueryType.BLOCK_PRODUCTIONS };
    runningIds = [onlineEventsActivity.id(subject)];
    const handler = createProgressUpdateHandler(mockT);
    const frame = (waitingSeconds: number | null): ProgressUpdateResultData => ({
      processed: 3,
      queryType: 'block_productions',
      subtype: SocketMessageProgressUpdateSubType.STAKING_EVENTS_QUERY,
      total: 15,
      waitingSeconds,
    });

    await handler.handle(frame(2));

    expect(mockReportProgress).toHaveBeenCalledWith(onlineEventsActivity.id(subject), { current: 3, total: 15 });
    expect(get(readActivityDetail(onlineEventsActivity, subject))).toEqual({ waitingSeconds: 2 });

    const published = get(useActivityDetail().details);
    await handler.handle(frame(2));

    expect(get(useActivityDetail().details)).toBe(published);

    await handler.handle(frame(null));

    expect(get(readActivityDetail(onlineEventsActivity, subject))).toEqual({ waitingSeconds: undefined });

    await handler.handle(frame(0));

    expect(get(readActivityDetail(onlineEventsActivity, subject))).toEqual({ waitingSeconds: undefined });
  });

  it('should report nothing for a staking events query with no running activity, such as the periodic one', async () => {
    const subject = { queryType: OnlineHistoryEventsQueryType.ETH_WITHDRAWALS };
    const handler = createProgressUpdateHandler(mockT);

    await handler.handle({
      processed: 1,
      queryType: 'eth_withdrawals',
      subtype: SocketMessageProgressUpdateSubType.STAKING_EVENTS_QUERY,
      total: 2,
      waitingSeconds: 1,
    });

    expect(mockReportProgress).not.toHaveBeenCalled();
    expect(get(readActivityDetail(onlineEventsActivity, subject))).toBeUndefined();
  });

  it('should route stats price query updates', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(data(SocketMessageProgressUpdateSubType.STATS_PRICE_QUERY));

    expect(mockSetStatsPriceQueryStatus).toHaveBeenCalledOnce();
  });

  it('should report a stats price backfill onto the query it is a phase of', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(createMock<ProgressUpdateResultData>({
      counterparty: 'liquity',
      processed: 4,
      subtype: SocketMessageProgressUpdateSubType.STATS_PRICE_QUERY,
      total: 8,
    }));

    expect(mockReportProgress).toHaveBeenCalledWith(
      makeActivityId(ActivityKind.LIQUITY, ActivityPart.STATISTICS),
      { current: 4, total: 8 },
    );
  });

  it('should report nothing for a counterparty with no activity of its own', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(createMock<ProgressUpdateResultData>({
      counterparty: 'something-new',
      processed: 4,
      subtype: SocketMessageProgressUpdateSubType.STATS_PRICE_QUERY,
      total: 8,
    }));

    expect(mockSetStatsPriceQueryStatus).toHaveBeenCalledOnce();
    expect(mockReportProgress).not.toHaveBeenCalled();
  });

  it('should route multiple prices query updates', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(data(SocketMessageProgressUpdateSubType.MULTIPLE_PRICES_QUERY_STATUS));

    expect(mockSetHistoricalPriceStatus).toHaveBeenCalledOnce();
  });

  it('should report multiple prices progress onto the batch activities only', async () => {
    const handler = createProgressUpdateHandler(mockT);
    await handler.handle(createMock<ProgressUpdateResultData>({
      processed: 4,
      subtype: SocketMessageProgressUpdateSubType.MULTIPLE_PRICES_QUERY_STATUS,
      total: 9,
    }));

    // BATCH is part of the prefix, so single-pair price activities are left alone.
    expect(mockReportProgressByPrefix).toHaveBeenCalledWith(
      { current: 4, total: 9 },
      ActivityKind.PRICES,
      ActivityPart.HISTORIC,
      ActivityPart.BATCH,
    );
  });

  describe('data issue remediation', () => {
    function phaseData(phase: 'running' | 'completed'): ProgressUpdateResultData {
      return createMock<ProgressUpdateResultData>({
        phase,
        subtype: SocketMessageProgressUpdateSubType.DATA_ISSUE_REMEDIATION,
      });
    }

    it('should report the issue being investigated until its check finishes', async () => {
      const handler = createProgressUpdateHandler(mockT);
      const store = useDataIssueRemediationStore();
      const subtype = SocketMessageProgressUpdateSubType.DATA_ISSUE_REMEDIATION;
      await handler.handle({ issueId: 45, phase: 'running', subtype });
      expect(store.investigating).toBe(45);
      await handler.handle({ issueId: 45, phase: 'completed', subtype });
      expect(store.investigating).toBeUndefined();
      expect(store.remediationCompleted).toBe(0);
      expect(store.investigationsCompleted).toBe(0);
      await handler.handle({ phase: 'completed', subtype });
      expect(store.remediationCompleted).toBe(1);
    });

    it('should finish a balance check on its batch completion even if the last issue update was lost', async () => {
      const handler = createProgressUpdateHandler(mockT);
      const store = useDataIssueRemediationStore();
      const subtype = SocketMessageProgressUpdateSubType.DATA_ISSUE_REMEDIATION;
      await handler.handle({ issueId: 45, phase: 'running', subtype });
      await handler.handle({ phase: 'completed', subtype });
      expect(store.investigating).toBe(45);
      await handler.handle(ProgressUpdateResultData.parse({ phase: 'completed', strategy: 'balance_divergence', subtype }));
      expect(store.investigating).toBeUndefined();
      expect(store.investigationsCompleted).toBe(1);
      expect(store.remediationCompleted).toBe(1);
    });

    it('should not bump the completion signal when remediation starts', async () => {
      const handler = createProgressUpdateHandler(mockT);

      await handler.handle(phaseData('running'));

      expect(get(useDataIssueRemediationStore().remediationCompleted)).toBe(0);
    });

    it('should bump the completion signal when remediation finishes', async () => {
      const handler = createProgressUpdateHandler(mockT);
      const store = useDataIssueRemediationStore();

      await handler.handle(phaseData('running'));
      await handler.handle(phaseData('completed'));

      expect(get(store.remediationCompleted)).toBe(1);
    });
  });

  describe('historical balance processing', () => {
    const frame = createMock<ProgressUpdateResultData>({
      phase: HistoricalBalanceProcessingPhase.COST_BASIS,
      processed: 50,
      subtype: SocketMessageProgressUpdateSubType.HISTORICAL_BALANCE_PROCESSING,
      total: 200,
    });

    it('should report onto the run a user triggered', async () => {
      await createProgressUpdateHandler(mockT).handle(frame);

      expect(mockReportProgress).toHaveBeenCalledExactlyOnceWith(
        makeActivityId(ActivityKind.HISTORICAL_BALANCES),
        { current: 50, total: 200 },
      );
    });

    it('should report onto the background task row, which is the only row of a run the task manager started', async () => {
      await createProgressUpdateHandler(mockT).handle(frame);

      expect(mockReportProgressByPrefix).toHaveBeenCalledExactlyOnceWith(
        { current: 50, total: 200 },
        ActivityKind.BACKGROUND_TASK,
        'historical_balances',
      );
    });

    it('should remember which pass the run is on', async () => {
      await createProgressUpdateHandler(mockT).handle(frame);

      expect(get(useHistoricalBalanceProcessingStore().processingPhase)).toBe(HistoricalBalanceProcessingPhase.COST_BASIS);
    });
  });

  it('should delegate csv import results to the csv handler', async () => {
    const handler = createProgressUpdateHandler(mockT);
    const result = await handler.handle(createMock<ProgressUpdateResultData>({
      messages: [],
      processed: 1,
      sourceName: 'binance',
      subtype: SocketMessageProgressUpdateSubType.CSV_IMPORT_RESULT,
      total: 1,
    }));

    expect(result).not.toBeNull();
  });

  it('should not touch any store for an unknown subtype', async () => {
    const handler = createProgressUpdateHandler(mockT);
    const result = await handler.handle(createMock<ProgressUpdateResultData>({}));

    expect(result).toBeNull();
    expect(mockSetUndecodedTransactionsStatus).not.toHaveBeenCalled();
    expect(mockReportProgress).not.toHaveBeenCalled();
  });
});
