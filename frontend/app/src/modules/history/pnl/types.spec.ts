import { BigNumber } from '@rotki/common';
import { makePnlBreakdownRow, makePnlSettings, makePnlSummary, makePnlTotals } from '@test/fixtures/pnl-report';
import { describe, expect, it } from 'vitest';
import { PnlReportSummarySchema } from '@/modules/history/pnl/types';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

describe('pnl report summary', () => {
  it('should parse Canadian deferred losses in totals and breakdowns as amounts', () => {
    const superficialLoss = new BigNumber('60.125');
    const summary = makePnlSummary({
      method: CostBasisMethod.CANADA,
      settings: makePnlSettings({ costBasisMethod: CostBasisMethod.CANADA }),
      totals: makePnlTotals({ superficialLoss }),
    });
    summary.breakdowns.byAsset.push(makePnlBreakdownRow({ key: 'ETH', superficialLoss }));
    const result = PnlReportSummarySchema.parse(JSON.parse(JSON.stringify(summary)));
    expect(result.method).toBe('canada');
    expect(result.settings.costBasisMethod).toBe('canada');
    expect(result.totals.superficialLoss?.toFixed()).toBe('60.125');
    expect(result.breakdowns.byAsset[0].superficialLoss?.toFixed()).toBe('60.125');
  });
});
