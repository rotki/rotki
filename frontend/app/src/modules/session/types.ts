import type { TimeFramePeriod } from '@rotki/common';
import type { Module } from '@/modules/core/common/modules';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { Report } from '@/modules/reports/report-types';
import { z } from 'zod';
import { BackgroundTask, CostBasisStalled } from '@/modules/task-center/background/background-task-types';

/**
 * A streak of failed automatic backups while the local database holds writes no backup has.
 *
 * @remarks
 * `since` is when the streak began, in seconds. `reason` is why the latest attempt failed. It
 * stays a string so that a reason this build does not know falls back to a generic hint instead
 * of failing the whole periodic query.
 */
const PremiumBackupFailureSchema = z.object({
  reason: z.string(),
  since: z.number(),
});

export type PremiumBackupFailure = z.infer<typeof PremiumBackupFailureSchema>;

export const PeriodicClientQueryResultSchema = z.object({
  connectedNodes: z.record(z.string(), z.array(z.string())),
  coolingDownNodes: z.record(z.string(), z.array(z.string())).optional(),
  costBasisStalled: CostBasisStalled.optional(),
  failedToConnect: z.record(z.string(), z.array(z.string())).optional(),
  lastBalanceSave: z.number(),
  lastDataUploadTs: z.number(),
  premiumBackupFailure: PremiumBackupFailureSchema.optional(),
  runningTasks: z.array(BackgroundTask),
});

export type PeriodicClientQueryResult = z.infer<typeof PeriodicClientQueryResultSchema>;

/**
 * The messages the backend held while no client received them, drained by `GET /messages`.
 *
 * @remarks
 * Each entry is a `{ type, data }` message in the websocket's shape plus `count`, how many times
 * it was sent while held, and `lastSent`, when it was last sent in seconds. The message itself is
 * validated where it is dispatched, so one this build does not know drops alone instead of
 * failing the whole batch. `dropped` is how many the backend discarded to stay within its limits.
 */
export const MessagesSchema = z.object({
  dropped: z.number().int().nonnegative(),
  messages: z.array(z.looseObject({
    count: z.number().int().positive(),
    lastSent: z.number().int().nonnegative(),
  })),
});

export type Messages = z.infer<typeof MessagesSchema>;

export enum PrivacyMode {
  NORMAL = 0,
  SEMI_PRIVATE = 1,
  PRIVATE = 2,
}

export const PinnedNames = {
  BALANCE_DIVERGENCE: 'balance-divergence-pinned',
  DATA_ISSUES: 'data-issues-pinned',
  INTERNAL_TX_CONFLICTS: 'internal-tx-conflicts-pinned',
  MATCH_ASSET_MOVEMENTS: 'match-asset-movements-pinned',
  MATCH_BRIDGE_TRANSACTIONS: 'match-bridge-transactions-pinned',
  REPORT_ACTIONABLE_CARD: 'report-actionable-card',
} as const;

export type PinnedName = typeof PinnedNames[keyof typeof PinnedNames];

/**
 * Typed props each pinnable panel accepts. This is the checkable boundary: pinning
 * a panel with a payload that does not match its entry fails to compile. Keep each
 * entry in sync with the corresponding `*Pinned.vue` host's `defineProps`.
 */
export interface PinnedPanelProps {
  [PinnedNames.BALANCE_DIVERGENCE]: {
    issue?: DataIssue;
  };
  [PinnedNames.DATA_ISSUES]: Record<never, never>;
  [PinnedNames.INTERNAL_TX_CONFLICTS]: {
    highlightedGroupIdentifier?: string;
    highlightedTxHash?: string;
  };
  [PinnedNames.MATCH_ASSET_MOVEMENTS]: {
    highlightedGroupIdentifier?: string;
    highlightedPotentialMatchIdentifier?: number;
    potentialMatchGroupIdentifier?: string;
  };
  [PinnedNames.MATCH_BRIDGE_TRANSACTIONS]: {
    highlightedGroupIdentifier?: string;
    highlightedPotentialMatchIdentifier?: number;
    potentialMatchGroupIdentifier?: string;
  };
  [PinnedNames.REPORT_ACTIONABLE_CARD]: {
    report: Report;
    /** The step to show. A new object on every pin, so pinning again applies it even when the number is the same. */
    openAt?: { step: number };
    isPinned?: boolean;
  };
}

/**
 * Discriminated union over `name` so `props` is narrowed to the matching panel's
 * payload. Replaces the old untyped `props: Record<string, any>` boundary.
 */
export type Pinned = {
  [K in PinnedName]: { name: K; props: PinnedPanelProps[K] };
}[PinnedName];

/**
 * Builds a `Pinned` entry from a name and its typed props. Callers stay fully
 * checked via the generic `props` param; the single unavoidable assertion lives
 * here because TS cannot prove the generic `{ name: K; props: PinnedPanelProps[K] }`
 * collapses to one arm of the distributive `Pinned` union. This is the one place
 * the pinned payload is asserted.
 */
export function toPinned<K extends PinnedName>(name: K, props: PinnedPanelProps[K]): Pinned {
  // eslint-disable-next-line @typescript-eslint/consistent-type-assertions -- the generic pair is sound but does not narrow to one arm of the distributive union, as the block above explains
  return { name, props } as Pinned;
}

export interface PremiumCredentialsPayload {
  readonly username: string;
  readonly apiKey: string;
  readonly apiSecret: string;
}

export interface ChangePasswordPayload {
  readonly currentPassword: string;
  readonly newPassword: string;
}

export interface SessionSettings {
  timeframe: TimeFramePeriod;
  animationsEnabled: boolean;
}

export const QueriedAddressesSchema = z.record(z.string(), z.array(z.string()));

export type QueriedAddresses = z.infer<typeof QueriedAddressesSchema>;

export interface QueriedAddressPayload {
  readonly module: Module;
  readonly address: string;
}

export enum PremiumFeature {
  CLOUD_BACKUP = 'cloudBackup',
  ETH_STAKING_VIEW = 'ethStakingView',
  EVENT_ANALYSIS_VIEW = 'eventAnalysisView',
  GRAPHS_VIEW = 'graphsView',
  ASSET_MOVEMENT_MATCHING = 'assetMovementMatching',
  GNOSIS_PAY = 'gnosispay',
  MONERIUM = 'monerium',
  MCP = 'mcp',
}

export const PremiumFeatureCapability = z.object({
  enabled: z.boolean().default(false),
  minimumTier: z.string().nullable().default(null),
});

export type PremiumFeatureCapability = z.infer<typeof PremiumFeatureCapability>;

export const PremiumCapabilities = z.object({
  assetMovementMatching: PremiumFeatureCapability.optional(),
  currentTier: z.string().optional(),
  ethStakedLimit: z.number().optional(),
  ethStakingView: PremiumFeatureCapability.optional(),
  eventAnalysisView: PremiumFeatureCapability.optional(),
  gnosispay: PremiumFeatureCapability.optional(),
  graphsView: PremiumFeatureCapability.optional(),
  historyEventsLimit: z.number().optional(),
  limitOfDevices: z.number().optional(),
  maxBackupSizeMb: z.number().optional(),
  mcp: PremiumFeatureCapability.optional(),
  monerium: PremiumFeatureCapability.optional(),
  pnlEventsLimit: z.number().optional(),
  reportsLookupLimit: z.number().optional(),
});

export type PremiumCapabilities = z.infer<typeof PremiumCapabilities>;
