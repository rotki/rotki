import type { ImportSource, KusamaFileKind, PreviewRequest } from './annual-imports';
import { z } from 'zod';
import { protocols } from './annual-form';

export const sourceFields = z.object({
  kusamaAddress: z.string(),
  kusamaFiles: z.array(z.object({
    csv: z.string(),
    files: z.array(z.file()),
    kind: z.enum(['relay', 'asset_hub', 'extrinsics', 'transfers']),
  })),
  paymentColumn: z.string(),
  paymentsCsv: z.string(),
});

export type SourceFields = z.infer<typeof sourceFields>;

export function newSource(): SourceFields {
  return {
    kusamaAddress: '',
    kusamaFiles: [{ csv: '', files: [], kind: 'relay' }],
    paymentColumn: 'External ID',
    paymentsCsv: '',
  };
}

export function hasSource(state: SourceFields, source: ImportSource): boolean {
  if (source === 'payments')
    return !!state.paymentsCsv.trim();
  return state.kusamaFiles.length > 0 && state.kusamaFiles.every(row => row.files.length > 0 || !!row.csv.trim());
}

export async function previewRequest(
  state: SourceFields,
  source: ImportSource,
  year: number,
  principalProtocols: string,
  signal: AbortSignal,
): Promise<PreviewRequest> {
  const context = principalProtocols.trim() ? { principalProtocols: protocols(principalProtocols), year } : { year };
  if (source === 'payments') {
    const column = state.paymentColumn.trim();
    return {
      ...context,
      ...column && column !== 'External ID' ? { paymentColumn: column } : {},
      paymentsCsv: state.paymentsCsv,
    };
  }
  const kusamaFiles: { kind: KusamaFileKind; csv: string }[] = [];
  for (const { csv, files, kind } of state.kusamaFiles) {
    if (csv.trim())
      kusamaFiles.push({ csv, kind });
    for (const file of files) {
      signal.throwIfAborted();
      kusamaFiles.push({ csv: await file.text(), kind });
    }
  }
  const address = state.kusamaAddress.trim();
  return { ...context, ...address ? { kusamaAddress: address } : {}, kusamaFiles };
}
