import type { ContextColorsType, RuiIcons } from '@rotki/ui-library';
import { createSharedComposable } from '@vueuse/core';
import { useI18n } from 'vue-i18n';
import { HistoryEventState } from '@/modules/history/events/schemas';

interface EventStateConfig {
  icon: RuiIcons;
  color: ContextColorsType;
  label: string;
}

const validStates: string[] = Object.values(HistoryEventState);

export function isValidHistoryEventState(s: string): s is HistoryEventState {
  return validStates.includes(s);
}

export const useHistoryEventStateMapping = createSharedComposable(() => {
  const { t } = useI18n({ useScope: 'global' });

  const stateConfigs: Record<HistoryEventState, EventStateConfig> = {
    [HistoryEventState.MATCHED]: {
      icon: 'lu-link',
      color: 'info',
      label: t('transactions.events.event_states.matched'),
    },
    [HistoryEventState.CUSTOMIZED]: {
      icon: 'lu-square-pen',
      color: 'primary',
      label: t('transactions.events.event_states.customized'),
    },
    [HistoryEventState.IMPORTED_FROM_CSV]: {
      icon: 'lu-file-spreadsheet',
      color: 'success',
      label: t('transactions.events.event_states.imported_from_csv'),
    },
    [HistoryEventState.LP_PROFIT_ADJUSTMENT]: {
      icon: 'lu-calculator',
      color: 'warning',
      label: t('transactions.events.event_states.lp_profit_adjustment'),
    },
    [HistoryEventState.PROFIT_ADJUSTMENT]: {
      icon: 'lu-calculator',
      color: 'warning',
      label: t('transactions.events.event_states.profit_adjustment'),
    },
    [HistoryEventState.SYNTHETIC]: {
      icon: 'lu-sparkles',
      color: 'secondary',
      label: t('transactions.events.event_states.synthetic'),
    },
  };

  return {
    stateConfigs,
  };
});
