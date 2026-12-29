import { TASKS_TIMEOUT } from '@/modules/core/api/constants';
import { api } from '@/modules/core/api/rotki-api';
import { KusamaPreview, PaymentPreview, type Preview, type PreviewRequest } from './annual-imports';
import { parsePaymentReference } from './payment-reference';

function fieldEnd(csv: string, start: number): number {
  let end = start;
  if (csv[start] === '"') {
    do {
      end = csv.indexOf('"', end + 1);
      if (end === -1)
        throw new Error('Invalid payment CSV');
      end++;
    } while (csv.startsWith('"', end));
  }
  else {
    while (end < csv.length && !'",\r\n'.includes(csv[end]))
      end++;
  }

  if (end < csv.length && !',\r\n'.includes(csv[end]))
    throw new Error('Invalid payment CSV');
  return end;
}

/** A blank physical line has no fields. An empty field in a record still counts as a skipped ID. */
function* paymentRows(csv: string): Generator<string[]> {
  let start = csv.startsWith('\u{FEFF}') ? 1 : 0;
  let row: string[] = [];
  while (start <= csv.length) {
    const end = fieldEnd(csv, start);
    const separator = csv[end];
    if (end !== start || row.length > 0 || separator === ',') {
      const field = csv.slice(start, end);
      row.push(field.startsWith('"') ? field.slice(1, -1).replaceAll('""', '"') : field);
    }
    if (separator !== ',') {
      yield row;
      row = [];
    }
    start = end + (csv.startsWith('\r\n', end) ? 2 : 1);
  }
}

/** A semicolon after a URL query or fragment belongs to private metadata. */
function* paymentItems(cell: string): Generator<string> {
  for (const item of cell.split(';')) {
    yield item;
    if (/[?#]/.test(item))
      break;
  }
}

function* paymentValues(csv: string, column = 'External ID'): Generator<string> {
  const rows = paymentRows(csv);
  const header = rows.next();
  const selected = column.trim();
  if (header.done || !selected)
    throw new Error('Invalid payment CSV');
  const names = header.value.map(name => name.trim());
  const index = names.indexOf(selected);
  if (index === -1 || names.lastIndexOf(selected) !== index)
    throw new Error('Invalid payment CSV');

  for (const row of rows) {
    if (row.length === 0)
      continue;
    if (row.length !== names.length)
      throw new Error('Invalid payment CSV');
    yield* paymentItems(row[index]);
  }
}

export async function previewAnnualImports(inputs: PreviewRequest, signal: AbortSignal): Promise<Preview> {
  const endpoint = '/annual-close/preview';
  const options = { signal, skipQueue: true, timeout: TASKS_TIMEOUT };
  if (!('paymentsCsv' in inputs))
    return KusamaPreview.parse(await api.post(endpoint, inputs, options));

  signal.throwIfAborted();
  const references: string[] = [];
  let invalid = 0;
  let skipped = 0;
  for (const value of paymentValues(inputs.paymentsCsv, inputs.paymentColumn)) {
    const reference = parsePaymentReference(value);
    if (reference === 'invalid')
      invalid++;
    else if (reference === 'skipped')
      skipped++;
    else
      references.push(`"${reference}"`);
  }
  if (references.length === 0)
    return { invalid, payments: [], skipped };

  const body = {
    paymentsCsv: `"External ID"\n${references.join('\n')}`,
    principalProtocols: inputs.principalProtocols,
    year: inputs.year,
  };
  const result = PaymentPreview.parse(await api.post(endpoint, body, options));
  return { ...result, invalid: result.invalid + invalid, skipped: result.skipped + skipped };
}
