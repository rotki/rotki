import { type Component, defineAsyncComponent } from 'vue';
import { type MessageKey, msg } from '@/message-key';
import { type PinnedName, PinnedNames } from '@/modules/session/types';

/**
 * Registry entry for a pinnable panel: the component the rail renders, plus the label and icon the
 * tab strip needs.
 *
 * @remarks
 * The single source of truth for the pinned mechanism. Add a panel here rather than branching on
 * `PinnedName` in a host component.
 */
export interface PinnedPanelDef {
  /** Lazily-loaded host component (`*Pinned.vue`) rendered when this panel is active. */
  component: Component;
  /** Branded i18n key for the tab label, resolved later with `t(labelKey)`. */
  labelKey: MessageKey;
  /** RuiIcons name shown on the tab. */
  icon: string;
  /** Optional panel-specific controls rendered on the rail's tab strip for the active panel. */
  actions?: Component;
}

export const PINNED_PANELS: Record<PinnedName, PinnedPanelDef> = {
  [PinnedNames.BALANCE_DIVERGENCE]: {
    component: defineAsyncComponent(async () => import('@/modules/history/balances/BalanceDivergencePinned.vue')),
    icon: 'lu-search',
    labelKey: msg.$t('balance_divergence.title'),
  },
  [PinnedNames.DATA_ISSUES]: {
    component: defineAsyncComponent(async () => import('@/modules/history/data-issues/components/DataIssuesPinned.vue')),
    icon: 'lu-shield-alert',
    labelKey: msg.$t('data_issues.panel.title'),
  },
  [PinnedNames.INTERNAL_TX_CONFLICTS]: {
    actions: defineAsyncComponent(async () => import('@/modules/history/internal-tx-conflicts/InternalTxConflictsActions.vue')),
    component: defineAsyncComponent(async () => import('@/modules/history/internal-tx-conflicts/InternalTxConflictsPinned.vue')),
    icon: 'lu-git-merge',
    labelKey: msg.$t('internal_tx_conflicts.pinned.title'),
  },
  [PinnedNames.MATCH_ASSET_MOVEMENTS]: {
    component: defineAsyncComponent(async () => import('@/modules/history/events/MatchAssetMovementsPinned.vue')),
    icon: 'lu-repeat',
    labelKey: msg.$t('asset_movement_matching.dialog.title'),
  },
  [PinnedNames.MATCH_BRIDGE_TRANSACTIONS]: {
    component: defineAsyncComponent(async () => import('@/modules/history/events/MatchBridgeTransactionsPinned.vue')),
    icon: 'lu-git-compare-arrows',
    labelKey: msg.$t('bridge_matching.dialog.title'),
  },
};
