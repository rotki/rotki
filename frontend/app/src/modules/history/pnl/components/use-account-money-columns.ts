import { computed, type ComputedRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { MONEY_COLUMNS } from '@/modules/history/pnl/components/pnl-breakdown-helpers';

interface AccountMoneyColumn {
  align: 'end';
  display: {
    class?: string;
    pnl: boolean;
  };
  key: 'basisRemoved' | 'proceeds' | 'totalPnl';
  label: string;
}

export function useAccountMoneyColumns(): ComputedRef<AccountMoneyColumn[]> {
  const { t } = useI18n({ useScope: 'global' });

  return computed<AccountMoneyColumn[]>(() => {
    const columns: AccountMoneyColumn[] = [];
    for (const { labelKey, pnl, rowKey } of MONEY_COLUMNS) {
      if (rowKey === 'realizedPnl' || rowKey === 'taxfreePnl')
        continue;

      columns.push({
        align: 'end',
        display: { class: rowKey === 'basisRemoved' ? 'font-semibold' : undefined, pnl: !!pnl },
        key: rowKey,
        label: t(labelKey),
      });
    }
    return columns;
  });
}
