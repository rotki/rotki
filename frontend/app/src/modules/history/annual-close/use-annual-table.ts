import type { DataTableColumn, TablePaginationData } from '@rotki/ui-library';
import type { AnnualReport } from './types';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type Ref, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';

type Tab = 'categories' | 'issues' | 'journal' | 'pools' | 'positions' | 'settlements';

/** One set of cell renderers serves the schedules. Only their declared columns render. */
export type Row = Partial<AnnualReport['journal'][number] & AnnualReport['pools'][number] & AnnualReport['issues'][number] & AnnualReport['settlements'][number]> & { key?: string };

interface Schedule {
  columns: DataTableColumn<Row>[];
  key: keyof Row;
  label: string;
  rows: Row[];
}

interface AnnualTable {
  active: ComputedRef<Schedule>;
  modelPagination: Ref<TablePaginationData>;
  modelSearch: Ref<string>;
  modelTab: Ref<Tab>;
  tabs: ComputedRef<{ key: Tab; label: string; count: number }[]>;
}

export const MONEY_FIELDS = ['allocatedEur', 'avgCost', 'basis', 'bookedEur', 'carry', 'cost', 'difference', 'loss', 'originalAvgCost', 'pnl', 'price', 'proceeds', 'reversal', 'settlementEur'] as const;

function issueRows({ issues, journal, pools }: AnnualReport): Row[] {
  if (issues.length === 0)
    return [];

  const refs = new Set(issues.map(issue => issue.ref));
  const events = new Map(journal.filter(row => refs.has(row.ref)).map(row => [row.ref, row]));
  const closingPools = new Map(pools.map(row => [`close:${row.asset}`, row]));
  return issues.map(row => ({
    ...closingPools.get(row.ref),
    ...events.get(row.ref),
    ...row,
    key: JSON.stringify([row.ref, row.message]),
  }));
}

export function useAnnualTable(report: () => AnnualReport): AnnualTable {
  const { t } = useI18n({ useScope: 'global' });
  const modelTab = shallowRef<Tab>(report().issues.length > 0 ? 'issues' : 'pools');
  const modelSearch = shallowRef<string>('');
  const modelPagination = shallowRef<TablePaginationData>({ limit: 10, page: 1, total: 0 });

  const schedules = computed<Record<Tab, Schedule>>(() => {
    const { categories, journal, pools, positions, settlements } = report();
    const asset = { key: 'asset', label: t('common.asset') };
    const amount = { align: 'end', key: 'amount', label: t('common.amount') } as const;
    const price = { align: 'end', key: 'price', label: t('history.annual_close.price') } as const;
    const pnl = { align: 'end', key: 'pnl', label: t('history.annual_close.pnl') } as const;
    const reference = { key: 'ref', label: t('history.annual_close.reference') };
    const category = { key: 'category', label: t('common.category') };
    const location = { key: 'location', label: t('common.location') };
    const actions = { align: 'end', key: 'actions', label: '' } as const;
    return {
      issues: {
        columns: [
          { key: 'blocking', label: t('common.status') },
          reference,
          { key: 'message', label: t('history.annual_close.issue') },
          actions,
        ],
        key: 'key',
        label: t('history.annual_close.issues'),
        rows: issueRows(report()),
      },
      journal: {
        columns: [
          reference,
          category,
          location,
          asset,
          amount,
          price,
          { align: 'end', key: 'basis', label: t('history.pnl.breakdown.columns.cost_basis') },
          { align: 'end', key: 'proceeds', label: t('history.pnl.breakdown.columns.proceeds') },
          pnl,
          actions,
        ],
        key: 'ref',
        label: t('history.annual_close.journal'),
        rows: journal,
      },
      pools: {
        columns: [
          asset,
          amount,
          { align: 'end', key: 'cost', label: t('history.annual_close.book_value') },
          { align: 'end', key: 'avgCost', label: t('history.annual_close.average') },
          { align: 'end', key: 'originalAvgCost', label: t('history.annual_close.original_average') },
          price,
          { align: 'end', key: 'loss', label: t('history.annual_close.loss') },
          { align: 'end', key: 'reversal', label: t('history.annual_close.reversal') },
          { align: 'end', key: 'carry', label: t('history.annual_close.carry') },
          actions,
        ],
        key: 'asset',
        label: t('history.annual_close.pools'),
        rows: pools,
      },
      positions: {
        columns: [location, asset, amount],
        key: 'key',
        label: t('history.annual_close.positions'),
        rows: positions.map(row => ({ ...row, key: JSON.stringify([row.location, row.address, row.protocol, row.asset, row.receiptAsset]) })),
      },
      settlements: {
        columns: [
          reference,
          { key: 'invoice', label: t('history.annual_close.invoice') },
          { key: 'date', label: t('history.annual_close.invoice_date') },
          { key: 'currency', label: t('history.annual_close.invoice_currency') },
          amount,
          { align: 'end', key: 'bookedEur', label: t('history.annual_close.booked_eur') },
          { align: 'end', key: 'allocatedEur', label: t('history.annual_close.allocated_eur') },
          { key: 'feeBooked', label: t('history.annual_close.fee_booked') },
          { key: 'reviewReason', label: t('history.annual_close.settlement_review') },
          { align: 'end', key: 'settlementEur', label: t('history.annual_close.settlement_eur') },
          { align: 'end', key: 'difference', label: t('history.annual_close.difference') },
        ],
        key: 'ref',
        label: t('history.annual_close.settlements'),
        rows: settlements,
      },
      categories: {
        columns: [category, pnl],
        key: 'category',
        label: t('history.annual_close.categories'),
        rows: categories,
      },
    };
  });

  const tabs = computed<AnnualTable['tabs']['value']>(() =>
    (['issues', 'journal', 'pools', 'positions', 'categories', 'settlements'] as const).map((key) => {
      const { label, rows } = get(schedules)[key];
      return { count: rows.length, key, label };
    }));
  const active = computed<Schedule>(() => get(schedules)[get(modelTab)]);

  watch(modelTab, () => set(modelSearch, ''));
  watch([modelTab, modelSearch], () => set(modelPagination, { ...get(modelPagination), page: 1 }));

  return { active, modelPagination, modelSearch, modelTab, tabs };
}
