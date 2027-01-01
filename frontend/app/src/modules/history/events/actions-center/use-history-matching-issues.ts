import type { ActionCenterOptions } from '@/modules/core/action-center/use-action-center';
import { logicOr } from '@vueuse/math';
import { get } from '@vueuse/shared';
import { computed, type ComputedRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { ActionUrgency } from '@/modules/core/action-center/types';
import { DIALOG_TYPES } from '@/modules/history/events/dialog-types';
import { useUnmatchedAssetMovements } from '@/modules/history/events/use-unmatched-asset-movements';
import { useUnmatchedBridgeTransactions } from '@/modules/history/events/use-unmatched-bridge-transactions';
import { PremiumFeature, useFeatureAccess } from '@/modules/premium/use-feature-access';
import { createIssue, HISTORY_ISSUE_IDS, type HistoryEventIssue, type HistoryIssueId, type HistoryIssueTarget } from './history-issues';

type HistoryIssueSources = ActionCenterOptions<HistoryIssueTarget, HistoryIssueId>['sources'];

interface UseHistoryMatchingIssuesReturn {
  movementsIssue: ComputedRef<HistoryEventIssue>;
  bridgesIssue: ComputedRef<HistoryEventIssue>;
  /** An asset movement or bridge auto-matching run is in flight. */
  autoMatching: ComputedRef<boolean>;
  /** The movements source, then the bridges source. */
  sources: HistoryIssueSources;
}

/** Only pending matches count. A passed check still opens the dialog to restore ignored items. */
export function useHistoryMatchingIssues(): UseHistoryMatchingIssuesReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { allowed: matchingAllowed, minimumTier: matchingTier } = useFeatureAccess(PremiumFeature.ASSET_MOVEMENT_MATCHING);

  const {
    autoMatchLoading,
    ignoredCount: ignoredMovementsCount,
    loading: movementsLoading,
    refreshUnmatchedAssetMovements,
    unmatchedCount: unmatchedMovementsCount,
  } = useUnmatchedAssetMovements();

  const {
    autoMatchLoading: bridgeAutoMatchLoading,
    ignoredCount: ignoredBridgesCount,
    loading: bridgesLoading,
    refreshUnmatchedBridgeTransactions,
    unmatchedCount: unmatchedBridgesCount,
  } = useUnmatchedBridgeTransactions();

  const movementsIgnoredOnly = computed<boolean>(() => get(unmatchedMovementsCount) === 0 && get(ignoredMovementsCount) > 0);
  const bridgesIgnoredOnly = computed<boolean>(() => get(unmatchedBridgesCount) === 0 && get(ignoredBridgesCount) > 0);

  const movementsIssue = computed<HistoryEventIssue>(() => createIssue({
    actionLabel: t('transactions.alerts.issues.unmatched_movements.action'),
    count: get(unmatchedMovementsCount),
    description: t('transactions.alerts.issues.unmatched_movements.description'),
    icon: 'lu-arrow-left-right',
    id: HISTORY_ISSUE_IDS.UNMATCHED_MOVEMENTS,
    loading: get(autoMatchLoading),
    locked: !get(matchingAllowed),
    minimumTier: get(matchingTier),
    urgency: ActionUrgency.DECISION,
    target: { kind: 'dialog', options: { type: DIALOG_TYPES.MATCH_ASSET_MOVEMENTS } },
    title: get(movementsIgnoredOnly)
      ? t('transactions.alerts.issues.unmatched_movements.review_ignored', { count: get(ignoredMovementsCount) })
      : t('transactions.alerts.issues.unmatched_movements.title'),
  }));

  const bridgesIssue = computed<HistoryEventIssue>(() => createIssue({
    actionLabel: t('transactions.alerts.issues.unmatched_bridges.action'),
    count: get(unmatchedBridgesCount),
    description: t('transactions.alerts.issues.unmatched_bridges.description'),
    icon: 'lu-git-compare-arrows',
    id: HISTORY_ISSUE_IDS.UNMATCHED_BRIDGES,
    loading: get(bridgeAutoMatchLoading),
    locked: !get(matchingAllowed),
    minimumTier: get(matchingTier),
    urgency: ActionUrgency.DECISION,
    target: { kind: 'dialog', options: { type: DIALOG_TYPES.MATCH_BRIDGE_TRANSACTIONS } },
    title: get(bridgesIgnoredOnly)
      ? t('transactions.alerts.issues.unmatched_bridges.review_ignored', { count: get(ignoredBridgesCount) })
      : t('transactions.alerts.issues.unmatched_bridges.title'),
  }));

  const autoMatching = logicOr(autoMatchLoading, bridgeAutoMatchLoading);

  return {
    autoMatching,
    bridgesIssue,
    movementsIssue,
    sources: [
      {
        loading: movementsLoading,
        refresh: refreshUnmatchedAssetMovements,
        rescan: async (): Promise<void> => refreshUnmatchedAssetMovements(true),
      },
      {
        loading: bridgesLoading,
        refresh: refreshUnmatchedBridgeTransactions,
        rescan: async (): Promise<void> => refreshUnmatchedBridgeTransactions(true),
      },
    ],
  };
}
