import { Blockchain } from '@rotki/common';
import { z } from 'zod';

const quantity = z.string().regex(/^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$/);
const count = z.int().nonnegative();

const Transaction = z.object({
  location: z.string().min(1),
  txHash: z.string().min(1),
});

const Candidate = z.object({
  address: z.string(),
  amount: quantity,
  asset: z.string().min(1),
  ref: z.string().min(1),
  sourceDigest: z.string().regex(/^[0-9a-f]{64}$/).optional(),
  timestamp: z.int(),
});

export const PaymentRecord = Transaction.extend(Candidate.shape);

const KusamaEntry = z.object({
  address: z.string(),
  amount: quantity,
  network: z.enum(['relay', 'asset_hub']),
  reference: z.string().min(1),
  timestamp: z.int(),
});

export const KusamaRecord = z.discriminatedUnion('kind', [
  KusamaEntry.extend({
    extrinsicIndex: z.never().optional(),
    kind: z.literal('reward'),
  }),
  KusamaEntry.extend({
    extrinsicIndex: z.string().regex(/^(?:0|[1-9]\d{0,19})-(?:0|[1-9]\d{0,19})$/),
    kind: z.enum(['fee', 'grant', 'receipt', 'send']),
  }),
]);

export const PaymentPreview = z.object({
  invalid: count,
  payments: z.array(Transaction.extend({
    candidates: z.array(Candidate),
    occurrences: z.int().positive(),
  })),
  skipped: count,
});

export const KusamaPreview = z.object({
  duplicates: count,
  kusama: z.array(KusamaRecord),
  senders: z.array(KusamaEntry.pick({ address: true, reference: true })).optional(),
  skipped: count,
  unclaimed: count,
});

export type PaymentRecord = z.infer<typeof PaymentRecord>;

export type KusamaRecord = z.infer<typeof KusamaRecord>;

export type PaymentPreview = z.infer<typeof PaymentPreview>;

export type KusamaPreview = z.infer<typeof KusamaPreview>;

export type Preview = PaymentPreview | KusamaPreview;

export type ImportSource = 'payments' | 'kusama';

export type KusamaFileKind = KusamaRecord['network'] | 'extrinsics' | 'transfers';

export type PreviewRequest = { year: number; principalProtocols?: string[] } & (
  | { paymentsCsv: string; paymentColumn?: string }
  | { kusamaFiles: { kind: KusamaFileKind; csv: string }[]; kusamaAddress?: string }
);

export const previewOnlyFields = ['kusamaAddress', 'kusamaFiles', 'paymentColumn', 'paymentsCsv', 'senders'] as const;

export function paymentKey({ location, txHash }: z.infer<typeof Transaction>): string {
  return JSON.stringify([location, location === Blockchain.SOLANA ? txHash : txHash.toLowerCase()]);
}

export function kusamaKey({ kind, network, reference }: KusamaRecord): string {
  const index = reference.indexOf('?event=');
  const event = kind === 'reward' && index !== -1 ? reference.slice(index + '?event='.length) : undefined;
  const identity = event?.split('-').map(part => part.replace(/^0+(?=\d)/, '')) ?? reference;
  return JSON.stringify([network, kind, identity]);
}

const indexOrder = new Intl.Collator('en', { numeric: true });

function extrinsic(record: KusamaRecord): string {
  return record.extrinsicIndex ?? record.reference.replace(/\?event=.*$/, '');
}

function eventPosition(record: KusamaRecord): string {
  return record.kind === 'reward' ? record.reference.slice(record.reference.lastIndexOf('-') + 1) : '';
}

/** Separate previews can contribute legs of the same extrinsic. Keep its fee last when merging them. */
export function kusamaOrder(left: KusamaRecord, right: KusamaRecord): number {
  return left.timestamp - right.timestamp
    || indexOrder.compare(extrinsic(left), extrinsic(right))
    || indexOrder.compare(left.network, right.network)
    || Number(left.kind === 'fee') - Number(right.kind === 'fee')
    || indexOrder.compare(eventPosition(left), eventPosition(right))
    || indexOrder.compare(left.kind, right.kind);
}

export function recordKey(record: PaymentRecord | KusamaRecord): string {
  return 'txHash' in record ? paymentKey(record) : kusamaKey(record);
}

/** Quoted reasons can span lines and contain escaped double quotes. */
function* overrideRows(text: string): Generator<string[]> {
  const csv = `${text.trim().replace(/\r\n?/g, '\n')}\n`;
  let row: string[] = [];
  let start = 0;
  let quoted = false;
  for (let index = 0; index < csv.length; index++) {
    const char = csv[index];
    if (char === '"' && (quoted || index === start)) {
      if (quoted && csv.startsWith('"', index + 1)) {
        index++;
        continue;
      }
      quoted = !quoted;
    }
    if (quoted || !',\n'.includes(char))
      continue;
    row.push(csv.slice(start, index).replace(/^"|"$/g, '').replaceAll('""', '"'));
    start = index + 1;
    if (char === '\n') {
      yield row;
      row = [];
    }
  }
}

interface ManualDecisions {
  overrides: { ref: string }[];
  overridesCsv: string;
  settlements: { ref: string }[];
}

export function manualReferences({ overrides, overridesCsv, settlements }: ManualDecisions): Set<string> {
  const refs = new Set<string>();
  const rows = overrideRows(overridesCsv);
  const header = rows.next();
  if (!header.done) {
    const column = header.value.indexOf('ref');
    for (const row of rows) {
      if (row[column])
        refs.add(row[column]);
    }
  }
  for (const row of [...overrides, ...settlements])
    refs.add(row.ref);
  return refs;
}
