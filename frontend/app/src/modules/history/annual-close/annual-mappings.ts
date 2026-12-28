import type { z } from 'zod';
import type { AnnualInputs } from './types';
import { msg } from '@/message-key';
import { useCsvImportExport } from '@/modules/core/common/use-csv-import-export';

type Mappings = NonNullable<AnnualInputs['mappings']>;

interface MappingFields {
  mappings: Mappings;
  mappingsCsv: string;
}

const { generateCSV } = useCsvImportExport();

/** Large lists would otherwise mount an asset picker for every identifier on every rerun. */
export function mappingFields(mappings: Mappings = []): MappingFields {
  const simple = mappings.every(row => Object.keys(row).length === 2 && !/[",\r\n]/.test(row.asset + row.pool));
  if (mappings.length <= 10 || !simple)
    return { mappings, mappingsCsv: '' };
  return { mappings: [], mappingsCsv: generateCSV(mappings.map(({ asset, pool }) => ({ asset, pool }))) };
}

/** The two identifier columns have no free text. Reject extra cells instead of dropping them. */
export function readMappings(csv: string): Mappings | undefined {
  if (!csv.trim())
    return [];

  const lines = csv.trim().split(/\r?\n/).filter(line => line.trim());
  const rows: Mappings = [];
  for (const [index, line] of lines.entries()) {
    const cells = line.split(',').map(cell => cell.trim().replace(/^"([^"]+)"$/, '$1'));
    if (cells.length !== 2 || cells.some(cell => !cell || cell.includes('"')))
      return undefined;
    const [asset, pool] = cells;
    if (index > 0)
      rows.push({ asset, pool });
    else if (asset !== 'asset' || pool !== 'pool')
      return undefined;
  }
  return rows.length > 0 ? rows : undefined;
}

export function checkMappings(state: MappingFields, ctx: z.RefinementCtx): void {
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
