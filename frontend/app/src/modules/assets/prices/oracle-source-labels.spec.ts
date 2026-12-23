import { describe, expect, it } from 'vitest';
import { getOracleSourceLabel, ORACLE_SOURCES } from './oracle-source-labels';

describe('oracle price sources', () => {
  it('should offer ECB in the source filter and display its acronym on price rows', () => {
    expect(ORACLE_SOURCES).toContain('ecb');
    expect(getOracleSourceLabel('ecb')).toBe('ECB');
  });
});
