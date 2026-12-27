import type { useI18n } from 'vue-i18n';
import type { MessageHandler } from '../interfaces';
import type { CsvImportResult, EvmCsvImportProgress, ProgressUpdateResultData } from '../types/status-types';
import { createConditionalHandler } from '@/modules/core/messaging/utils';
import { useHistoricalBalancesProgress } from '@/modules/history/balances/use-historical-balances-progress';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useStakingQueryProgress } from '@/modules/staking/use-staking-query-progress';
import { publishActivityDetail } from '@/modules/task-center/use-activity-detail';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';
import { csvImportActivity, evmCsvSubject } from '@/modules/user-data/csv-import.activity';
import { SocketMessageProgressUpdateSubType } from '../types/base';
import { createCsvImportResultHandler } from './csv-import-result';
import { createDecodeProgressHandlers } from './progress-updates-decode';
import { createPriceProgressHandlers } from './progress-updates-prices';

export function createProgressUpdateHandler(t: ReturnType<typeof useI18n>['t']): MessageHandler<ProgressUpdateResultData> {
  const { handleProtocolCacheUpdates, handleUndecodedTransactions } = createDecodeProgressHandlers();
  const { handleDailyPrices, handleMultiplePrices, handleStatsPrices } = createPriceProgressHandlers();
  const { notifyInvestigationsCompleted, notifyRemediationCompleted, setInvestigation } = useDataIssueRemediationStore();
  const { reportHistoricalBalancesProgress } = useHistoricalBalancesProgress();
  const { isStakingQueryProgress, reportStakingQueryProgress } = useStakingQueryProgress();
  const { reportProgress, statusOf } = useTaskOrchestrator();

  /** Track an individual balance check, then refresh the inbox when evidence is saved. */
  function handleRemediationPhase(data: { issueId?: number; phase: 'running' | 'completed'; strategy?: string }): void {
    if (typeof data.issueId === 'number') {
      setInvestigation(data.phase === 'running' ? data.issueId : undefined);
    }
    else if (data.phase === 'completed') {
      if (data.strategy === 'balance_divergence')
        notifyInvestigationsCompleted();
      else
        notifyRemediationCompleted();
    }
  }

  function reportEvmImport({ phase, processed, total }: EvmCsvImportProgress): void {
    if (!statusOf(csvImportActivity.kind, ...csvImportActivity.partsOf(evmCsvSubject)).running)
      return;

    reportProgress(csvImportActivity.id(evmCsvSubject), { current: processed, total });
    publishActivityDetail(csvImportActivity, evmCsvSubject, { phase });
  }

  function report(data: Exclude<ProgressUpdateResultData, CsvImportResult>): void {
    if (isStakingQueryProgress(data)) {
      reportStakingQueryProgress(data);
      return;
    }

    switch (data.subtype) {
      case SocketMessageProgressUpdateSubType.DATA_ISSUE_REMEDIATION:
        handleRemediationPhase(data);
        break;
      case SocketMessageProgressUpdateSubType.EVM_CSV_IMPORT:
        reportEvmImport(data);
        break;
      case SocketMessageProgressUpdateSubType.UNDECODED_TRANSACTIONS:
        handleUndecodedTransactions(data);
        break;
      case SocketMessageProgressUpdateSubType.PROTOCOL_CACHE_UPDATES:
        handleProtocolCacheUpdates(data);
        break;
      case SocketMessageProgressUpdateSubType.HISTORICAL_PRICE_QUERY_STATUS:
        handleDailyPrices(data);
        break;
      case SocketMessageProgressUpdateSubType.STATS_PRICE_QUERY:
        handleStatsPrices(data);
        break;
      case SocketMessageProgressUpdateSubType.MULTIPLE_PRICES_QUERY_STATUS:
        handleMultiplePrices(data);
        break;
      case SocketMessageProgressUpdateSubType.HISTORICAL_BALANCE_PROCESSING:
        reportHistoricalBalancesProgress(data);
        break;
    }
  }

  return createConditionalHandler<ProgressUpdateResultData>(async (data) => {
    if (data.subtype === SocketMessageProgressUpdateSubType.CSV_IMPORT_RESULT) {
      const csvHandler = createCsvImportResultHandler(t);
      return csvHandler.handle(data);
    }

    report(data);
    return null;
  });
}
