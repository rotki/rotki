import { bigNumberify } from '@rotki/common';
import { omit } from 'es-toolkit';
import { z } from 'zod';
import { msg } from '@/message-key';
import { kusamaKey, KusamaRecord, manualReferences, paymentKey, PaymentRecord, previewOnlyFields } from './annual-imports';
import { mappingFields, readMappings } from './annual-mappings';
import { type Adjustment, type AnnualDetail, type AnnualInputs, AnnualInputsSchema, AnnualPolicy, type AnnualSummary, OverrideTreatment, SamePoolSwap, Treatment, validAnnualYear } from './types';

const required = msg.$t('history.annual_close.validation.required');
const text = z.string().trim().min(1, required);
const reference = z.string().refine(value => !!value.trim(), required);
const decimal = z.string().regex(/^(?:\d+(?:\.\d+)?|\.\d+)$/, msg.$t('history.annual_close.validation.decimal'));
const defaults = { policy: 'cost', poolCustody: false, samePoolSwap: 'carry', threshold: '0.05' } as const;

const rowKeys = new WeakMap<object, number>();
let nextKey = 0;

export function rowKey(row: object): number {
  const key = rowKeys.get(row) ?? ++nextKey;
  rowKeys.set(row, key);
  return key;
}

export interface TreatmentOption {
  label: string;
  value: z.infer<typeof Treatment>;
}

export interface Draft {
  inputs: AnnualInputs;
  adjustment?: Adjustment;
  sourceId?: number;
}

export function nextYear(detail: AnnualDetail): Draft | undefined {
  if (!detail.approved || detail.year >= 2099)
    return undefined;

  return {
    inputs: {
      mappings: detail.report.effectiveMappings ?? detail.inputs.mappings,
      parentId: detail.identifier,
      policy: detail.policy,
      poolCustody: detail.inputs.poolCustody,
      principalProtocols: detail.inputs.principalProtocols,
      rules: detail.inputs.rules,
      samePoolSwap: detail.inputs.samePoolSwap,
      threshold: detail.inputs.threshold,
      year: detail.year + 1,
    },
  };
}

export function closingTimestamp(year: number): number {
  return Date.UTC(year + 1, 0, 1) / 1000;
}

/** A datetime-local field carries a wall time. Both directions explicitly interpret it as UTC. */
export function utcDateTime(timestamp: number): string {
  return new Date(timestamp * 1000).toISOString().slice(0, 19);
}

function seconds(value: string): number {
  return Date.parse(`${value}Z`) / 1000;
}

export interface RevisionConflict {
  changedBaseline?: boolean;
  year: number;
  identifier?: number;
}

export interface OpeningChoice {
  parent?: AnnualSummary;
  conflict?: RevisionConflict;
}

function approvalsByYear(revisions: AnnualSummary[]): Map<number, AnnualSummary> {
  const approvals = new Map<number, AnnualSummary>();
  for (const revision of revisions) {
    if (revision.approved && revision.identifier > (approvals.get(revision.year)?.identifier ?? 0))
      approvals.set(revision.year, revision);
  }
  return approvals;
}

/** Each selected opening must still be the latest approved close for the preceding year. */
function parentConflict(approvals: Map<number, AnnualSummary>, revision: AnnualSummary): RevisionConflict | undefined {
  let current = revision;
  while (current.parentId !== null) {
    const year = current.year - 1;
    const parent = approvals.get(year);
    if (parent?.identifier !== current.parentId)
      return { identifier: parent?.identifier, year };
    current = parent;
  }
  return undefined;
}

export function revisionConflict(revisions: AnnualSummary[], revision: AnnualSummary & Partial<Pick<AnnualDetail, 'report'>>): RevisionConflict | undefined {
  const approvals = approvalsByYear(revisions);
  const replacement = approvals.get(revision.year);
  if (replacement && replacement.identifier > revision.identifier)
    return { identifier: replacement.identifier, year: revision.year };
  const baseline = revision.report?.approvedBaselineId;
  if (!revision.approved && replacement && baseline !== undefined && baseline !== replacement.identifier)
    return { changedBaseline: true, identifier: replacement.identifier, year: revision.year };
  return parentConflict(approvals, revision);
}

export function openingChoice(revisions: AnnualSummary[], year: number, selected?: number): OpeningChoice {
  const approvals = approvalsByYear(revisions);
  const parent = approvals.get(year);
  if (!parent)
    return {};
  const conflict = parentConflict(approvals, parent);
  if (conflict)
    return { conflict };
  if (selected !== undefined && selected !== parent.identifier)
    return { conflict: { identifier: parent.identifier, year }, parent };
  return { parent };
}

export function latestApproval(revisions: AnnualSummary[], year: number): AnnualSummary | undefined {
  return openingChoice(revisions, year).parent;
}

export function protocols(text: string): string[] {
  return text.trim() ? text.split(',').map(item => item.trim()) : [];
}

const fields = z.object({
  adjustmentsCsv: z.string(),
  allowOpeningRounding: z.boolean(),
  costsCsv: z.string(),
  kusama: z.array(KusamaRecord),
  mappings: z.array(z.object({ asset: text, pool: text })),
  mappingsCsv: z.string(),
  notes: z.string(),
  opening: z.enum(['zero', 'csv', 'parent', 'adjusted_parent']),
  openingChangeReason: z.string(),
  overrides: z.array(z.object({ reason: text, ref: reference, treatment: OverrideTreatment.optional().refine(value => !!value, required) })),
  overridesCsv: z.string(),
  parentId: z.int().optional(),
  payments: z.array(PaymentRecord),
  policy: AnnualPolicy,
  poolCustody: z.boolean(),
  positionsCsv: z.string(),
  prices: z.array(z.object({ asset: text, price: decimal, reason: text, timestamp: text })),
  pricesCsv: z.string(),
  principalProtocols: z.string().refine((value) => {
    const entries = protocols(value);
    return entries.every(Boolean) && new Set(entries).size === entries.length;
  }, msg.$t('history.annual_close.validation.protocols')),
  rules: z.array(z.object({ category: text, contains: text, reason: text, treatment: Treatment.optional().refine(value => !!value, required) })),
  samePoolSwap: SamePoolSwap,
  settlements: z.array(z.object({
    amount: decimal,
    bookedEur: decimal,
    currency: text,
    date: z.iso.date(msg.$t('history.annual_close.validation.date')),
    feeBooked: z.boolean(),
    invoice: text,
    ref: reference,
    reviewReason: z.string().trim(),
  })),
  threshold: decimal.refine(value => bigNumberify(value).lte(1), msg.$t('history.annual_close.validation.threshold')),
  year: z.string().refine(validAnnualYear, msg.$t('history.annual_close.validation.year')),
});

export type AnnualFormState = z.input<typeof fields>;

export function usesParent(opening: AnnualFormState['opening']): boolean {
  return opening === 'parent' || opening === 'adjusted_parent';
}

export function usesOpeningCsv(opening: AnnualFormState['opening']): boolean {
  return opening === 'csv' || opening === 'adjusted_parent';
}

export function outsideYear(records: { timestamp: number }[], year: number): boolean {
  const start = closingTimestamp(year - 1);
  const end = closingTimestamp(year);
  return records.some(row => row.timestamp < start || row.timestamp >= end);
}

function checkImports(state: AnnualFormState, ctx: z.RefinementCtx): void {
  for (const field of ['payments', 'kusama'] as const) {
    if (validAnnualYear(state.year) && outsideYear(state[field], Number(state.year)))
      ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.external.wrong_year'), path: [field] });
  }
  if (new Set(state.kusama.map(kusamaKey)).size !== state.kusama.length)
    ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.duplicate'), path: ['kusama'] });
  if (state.payments.length === 0)
    return;
  const refs = manualReferences(state);
  const transactions = new Set<string>();
  for (const payment of state.payments) {
    const key = paymentKey(payment);
    if (transactions.has(key) || refs.has(payment.ref)) {
      ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.external.conflict'), path: ['payments'] });
      return;
    }
    refs.add(payment.ref);
    transactions.add(key);
  }
}

function checkMappings(state: AnnualFormState, ctx: z.RefinementCtx): void {
  const rows = readMappings(state.mappingsCsv);
  if (!rows) {
    ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.mappings'), path: ['mappingsCsv'] });
    return;
  }
  const sources = new Set(state.mappings.map(row => row.asset));
  for (const { asset } of rows) {
    if (sources.has(asset)) {
      ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.duplicate'), path: ['mappingsCsv'] });
      return;
    }
    sources.add(asset);
  }
}

function checkAdjustments(state: AnnualFormState, ctx: z.RefinementCtx): void {
  function checkUnique(keys: string[], field: string, key: string, receiptRefs?: Set<string>): void {
    const seen = new Set<string>();
    keys.forEach((value, index) => {
      if (receiptRefs?.has(value))
        ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.receipt_settlement'), path: [field, index, key] });
      else if (seen.has(value))
        ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.duplicate'), path: [field, index, key] });
      seen.add(value);
    });
  }

  checkUnique(state.mappings.map(row => row.asset), 'mappings', 'asset');
  checkUnique(state.overrides.map(row => row.ref), 'overrides', 'ref');
  const receiptRefs = new Set(state.overrides.filter(row => row.treatment === 'receipt_units').map(row => row.ref));
  checkUnique(state.settlements.map(row => row.ref), 'settlements', 'ref', receiptRefs);
  checkUnique(state.prices.map(row => JSON.stringify([row.asset, seconds(row.timestamp)])), 'prices', 'timestamp');

  const year = Number(state.year);
  state.prices.forEach((row, index) => {
    const timestamp = seconds(row.timestamp);
    if (!Number.isInteger(timestamp) || timestamp < closingTimestamp(year - 1) || timestamp > closingTimestamp(year))
      ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.timestamp'), path: ['prices', index, 'timestamp'] });
  });
}

const validOpeningReason = (reason: string): boolean => !!reason.trim() && Array.from(reason).length <= 2000;

export function annualFormSchema(revisions: AnnualSummary[]): z.ZodType<AnnualFormState> {
  return fields.superRefine((state, ctx) => {
    checkAdjustments(state, ctx);
    checkImports(state, ctx);
    checkMappings(state, ctx);
    if (usesParent(state.opening) && (state.parentId === undefined || state.parentId !== latestApproval(revisions, Number(state.year) - 1)?.identifier))
      ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.parent'), path: ['parentId'] });

    if (state.opening === 'adjusted_parent' && !validOpeningReason(state.openingChangeReason))
      ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.opening_reason'), path: ['openingChangeReason'] });
    if (usesOpeningCsv(state.opening)) {
      for (const key of ['positionsCsv', 'costsCsv'] as const) {
        if (!state[key].trim())
          ctx.addIssue({ code: 'custom', message: msg.$t('history.annual_close.validation.csv'), path: [key] });
      }
    }
  });
}

function openingSource(inputs: AnnualInputs): AnnualFormState['opening'] {
  if (inputs.openingChangeReason !== undefined)
    return 'adjusted_parent';
  if (inputs.parentId != null)
    return 'parent';
  return inputs.positionsCsv?.trim() || inputs.costsCsv?.trim() ? 'csv' : 'zero';
}

function prefill(state: AnnualFormState, adjustment?: Adjustment): void {
  if (!adjustment)
    return;
  if ('ref' in adjustment) {
    if (!state.overrides.some(row => row.ref === adjustment.ref))
      state.overrides.push({ reason: '', ref: adjustment.ref });
    return;
  }
  const timestamp = utcDateTime(adjustment.timestamp);
  if (!state.prices.some(row => row.asset === adjustment.asset && row.timestamp === timestamp))
    state.prices.push({ asset: adjustment.asset, price: '', reason: '', timestamp });
}

function valuation(inputs: AnnualInputs): Pick<AnnualFormState, 'policy' | 'samePoolSwap' | 'threshold'> {
  return {
    policy: inputs.policy ?? defaults.policy,
    samePoolSwap: inputs.samePoolSwap ?? defaults.samePoolSwap,
    threshold: inputs.threshold ?? defaults.threshold,
  };
}

function initialOpening(inputs: AnnualInputs): Pick<AnnualFormState, 'allowOpeningRounding' | 'costsCsv' | 'opening' | 'openingChangeReason' | 'parentId' | 'positionsCsv'> {
  return {
    allowOpeningRounding: inputs.allowOpeningRounding ?? false,
    costsCsv: inputs.costsCsv ?? '',
    opening: openingSource(inputs),
    openingChangeReason: inputs.openingChangeReason ?? '',
    parentId: inputs.parentId ?? undefined,
    positionsCsv: inputs.positionsCsv ?? '',
  };
}

function optionalImports(inputs: AnnualInputs): Pick<AnnualFormState, 'adjustmentsCsv' | 'kusama' | 'overridesCsv' | 'payments' | 'pricesCsv'> {
  return {
    adjustmentsCsv: inputs.adjustmentsCsv ?? '',
    kusama: inputs.kusama ?? [],
    overridesCsv: inputs.overridesCsv ?? '',
    payments: inputs.payments ?? [],
    pricesCsv: inputs.pricesCsv ?? '',
  };
}

export function annualFormState({ adjustment, inputs }: Draft): AnnualFormState {
  const saved = AnnualInputsSchema.parse(inputs);
  const state: AnnualFormState = {
    ...initialOpening(saved),
    ...valuation(saved),
    ...optionalImports(saved),
    ...mappingFields(saved.mappings),
    notes: saved.notes ?? '',
    overrides: saved.overrides ?? [],
    poolCustody: saved.poolCustody ?? defaults.poolCustody,
    prices: (saved.prices ?? []).map(row => ({ ...row, timestamp: utcDateTime(row.timestamp) })),
    principalProtocols: saved.principalProtocols?.join(', ') ?? '',
    rules: saved.rules ?? [],
    settlements: saved.settlements?.map(row => ({ ...row, reviewReason: row.reviewReason ?? '' })) ?? [],
    year: String(saved.year),
  };
  prefill(state, adjustment);
  return state;
}

function openingPayload(state: AnnualFormState, original: AnnualInputs): Partial<AnnualInputs> {
  if (state.opening === 'parent')
    return { parentId: state.parentId };
  if (usesOpeningCsv(state.opening)) {
    const csv: Partial<AnnualInputs> = { costsCsv: state.costsCsv, positionsCsv: state.positionsCsv };
    if (state.opening === 'adjusted_parent') {
      csv.parentId = state.parentId;
      csv.openingChangeReason = state.openingChangeReason;
    }
    if (state.allowOpeningRounding || original.allowOpeningRounding !== undefined)
      csv.allowOpeningRounding = state.allowOpeningRounding;
    return csv;
  }
  if (original.positionsCsv != null && original.costsCsv != null && openingSource(original) === 'zero')
    return { costsCsv: original.costsCsv, positionsCsv: original.positionsCsv };
  return {};
}

/** Only the revision being edited can be the comparison, never its own saved comparison. */
function comparisonInput(year: number, originalYear: number, sourceId?: number): Pick<AnnualInputs, 'compareTo'> {
  if (year !== originalYear || sourceId === undefined || !Number.isSafeInteger(sourceId) || sourceId <= 0)
    return {};
  return { compareTo: sourceId };
}

/** An omitted optional input stays omitted on a rerun, including a policy using its default. */
export function annualPayload(state: AnnualFormState, original: AnnualInputs, sourceId?: number): AnnualInputs {
  const openingFields = ['allowOpeningRounding', 'costsCsv', 'openingChangeReason', 'parentId', 'positionsCsv'] as const;
  const { prices, year, ...values } = omit(state, [...openingFields, 'mappingsCsv', 'opening']);
  const payload = AnnualInputsSchema.parse({
    ...omit(original, [...previewOnlyFields, ...openingFields, 'compareTo']),
    ...values,
    ...comparisonInput(Number(year), original.year, sourceId),
    ...openingPayload(state, original),
    mappings: [...state.mappings, ...readMappings(state.mappingsCsv) ?? []],
    prices: prices.map(row => ({ ...row, timestamp: seconds(row.timestamp) })),
    principalProtocols: protocols(state.principalProtocols),
    rules: state.rules.map(row => ({ ...row, category: row.category.trim(), contains: row.contains.trim(), reason: row.reason.trim() })),
    settlements: state.settlements.map(row => ({ ...row.reviewReason ? row : omit(row, ['reviewReason']), invoice: row.invoice.trim() })),
    year: Number(year),
  });
  for (const field of ['payments', 'kusama'] as const) {
    if (payload[field]?.length === 0)
      delete payload[field];
  }
  return omitDefaults(payload, original);
}

function omitDefaults(payload: AnnualInputs, original: AnnualInputs): AnnualInputs {
  for (const field of ['adjustmentsCsv', 'mappings', 'overrides', 'overridesCsv', 'prices', 'pricesCsv', 'principalProtocols', 'rules', 'settlements', 'notes'] as const) {
    if (original[field] === undefined && payload[field]?.length === 0)
      delete payload[field];
  }
  for (const field of ['policy', 'poolCustody', 'samePoolSwap', 'threshold'] as const) {
    if (original[field] === undefined && payload[field] === defaults[field])
      delete payload[field];
  }
  return payload;
}
