import { describe, expect, it } from 'vitest';
import { getOracleSourceLabel, ORACLE_SOURCES } from './oracle-source-labels';

describe('oracle price sources', () => {
  it('should offer one onchain filter for both generations of Uniswap prices', () => {
    expect(ORACLE_SOURCES).toContain('onchain');
    expect(getOracleSourceLabel('onchain')).toBe('Onchain prices');
    expect(ORACLE_SOURCES).not.toContain('uniswapv2');
    expect(ORACLE_SOURCES).not.toContain('uniswapv3');
  });

  it('should offer ECB in the source filter and display its acronym on price rows', () => {
    expect(ORACLE_SOURCES).toContain('ecb');
    expect(getOracleSourceLabel('ecb')).toBe('ECB');
  });
});
