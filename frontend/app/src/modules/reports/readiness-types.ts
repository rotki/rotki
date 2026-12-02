import type { RuiIcons } from '@rotki/ui-library';
import { snakeCase } from 'es-toolkit';
import { z } from 'zod';
import { type MessageKey, msg } from '@/message-key';

/**
 * Normalizes `openIssuesByKind` keys back to snake_case `IssueKind` values because `rotki-api`
 * recursively camelCases response object keys (for example `missing_price` to `missingPrice`).
 */
const OpenIssuesByKind = z.record(z.string(), z.number()).default({}).transform((record) => {
  const normalized: Record<string, number> = {};
  for (const [key, count] of Object.entries(record))
    normalized[snakeCase(key)] = count;
  return normalized;
});

/**
 * Report readiness summary returned on `POST /api/1/history/events/pnl`.
 *
 * @remarks
 * `ready` is true if and only if `stale` is false and `openIssuesCount` is 0 over all
 * non-terminal data issues with `ts_start <= evaluated_through_ts`. `numUnruledEvents` is
 * informational and never blocks `ready`.
 */
export const ReportReadiness = z.object({
  evaluatedThroughTs: z.number().nullable().default(null),
  numUnruledEvents: z.number().default(0),
  openIssuesByKind: OpenIssuesByKind,
  openIssuesCount: z.number().default(0),
  ready: z.boolean(),
  stale: z.boolean(),
});

export type ReportReadiness = z.infer<typeof ReportReadiness>;

export const RealizedPnlReadinessResponse = z.object({
  reportReadiness: ReportReadiness,
});

export type RealizedPnlReadinessResponse = z.infer<typeof RealizedPnlReadinessResponse>;

export interface ReportReadinessQuery {
  readonly fromTimestamp?: number;
  readonly toTimestamp?: number;
}

export type ReadinessStatus = 'loading' | 'ready' | 'stale' | 'blocked';

export type ReadinessPresentationKey = ReadinessStatus | 'stale-running';

export interface ReadinessStatusPresentation {
  readonly badgeKey: MessageKey;
  readonly borderClass: string;
  readonly color: 'grey' | 'success' | 'warning';
  readonly hintKey: MessageKey;
  readonly icon: RuiIcons;
  readonly spin?: boolean;
}

export const READINESS_STATUS_PRESENTATION: Record<ReadinessPresentationKey, ReadinessStatusPresentation> = {
  'blocked': {
    badgeKey: msg.$t('profit_loss_report.readiness.blocked_badge'),
    borderClass: 'border-rui-warning/50 bg-rui-warning/5',
    color: 'warning',
    hintKey: msg.$t('profit_loss_report.readiness.blocked_hint'),
    icon: 'lu-shield-alert',
  },
  'loading': {
    badgeKey: msg.$t('profit_loss_report.readiness.loading_badge'),
    borderClass: 'border-rui-divider bg-rui-surface',
    color: 'grey',
    hintKey: msg.$t('profit_loss_report.readiness.loading_hint'),
    icon: 'lu-loader-circle',
    spin: true,
  },
  'ready': {
    badgeKey: msg.$t('profit_loss_report.readiness.ready_badge'),
    borderClass: 'border-rui-success/40 bg-rui-success/5',
    color: 'success',
    hintKey: msg.$t('profit_loss_report.readiness.ready_hint'),
    icon: 'lu-shield-check',
  },
  'stale': {
    badgeKey: msg.$t('profit_loss_report.readiness.stale_badge'),
    borderClass: 'border-rui-warning/40 bg-rui-warning/5',
    color: 'warning',
    hintKey: msg.$t('profit_loss_report.readiness.stale_hint'),
    icon: 'lu-clock',
  },
  'stale-running': {
    badgeKey: msg.$t('profit_loss_report.readiness.stale_running_badge'),
    borderClass: 'border-rui-warning/40 bg-rui-warning/5',
    color: 'warning',
    hintKey: msg.$t('profit_loss_report.readiness.stale_running_hint'),
    icon: 'lu-loader-circle',
    spin: true,
  },
};
