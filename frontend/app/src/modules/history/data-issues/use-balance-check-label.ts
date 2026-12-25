import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { useI18n } from 'vue-i18n';
import { latestBalanceCheck } from '@/modules/history/data-issues/use-data-issue-divergence-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';

export function useBalanceCheckLabel(): {
  balanceCheckLabel: (outcome?: string) => string | undefined;
  issueCheckLabel: (issue: DataIssue) => string | undefined;
} {
  const { t } = useI18n({ useScope: 'global' });
  const store = useDataIssueRemediationStore();

  function balanceCheckLabel(outcome?: string): string | undefined {
    switch (outcome ?? '') {
      case 'diverged': return t('balance_divergence.status.diverged');
      case 'diverged_from_start': return t('balance_divergence.status.diverged_from_start');
      case 'no_checkpoints': return t('balance_divergence.status.no_checkpoints');
      case 'no_divergence': return t('balance_divergence.status.no_divergence');
      case 'stale': return t('balance_divergence.stale');
      default: return undefined;
    }
  }

  function issueCheckLabel(issue: DataIssue): string | undefined {
    if (store.investigating === issue.id)
      return t('balance_divergence.investigating');
    const check = latestBalanceCheck(issue);
    return check?.success === false ? t('balance_divergence.failed') : balanceCheckLabel(check?.outcome);
  }

  return { balanceCheckLabel, issueCheckLabel };
}
