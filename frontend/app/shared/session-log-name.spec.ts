import { describe, expect, it } from 'vitest';
import { sessionLogName, staleSessionLogs } from './session-log-name';

describe('sessionLogName', () => {
  it('should prefix the filename with the local start time, like core does', () => {
    expect(sessionLogName('rotki_web.log', new Date(2026, 11, 1, 9, 5, 7))).toBe('20261201_090507_rotki_web.log');
  });
});

describe('staleSessionLogs', () => {
  it('should return every file of the sessions beyond the newest ones kept', () => {
    const names = [
      '20261209_100000_rotki_electron.log',
      '20261209_100000_rotki_electron.1.log.gz',
      '20261210_100000_rotki_electron.log',
      '20261211_100000_rotki_electron.log',
      '20261211_100000_rotki_electron.2.log.gz',
    ];

    expect(staleSessionLogs(names, 'rotki_electron.log', 2)).toStrictEqual([
      '20261209_100000_rotki_electron.log',
      '20261209_100000_rotki_electron.1.log.gz',
    ]);
  });

  it('should return the numbered rotations colibri leaves after the extension', () => {
    const names = [
      '20261209_100000_colibri.log',
      '20261209_100000_colibri.log.1',
      '20261210_100000_colibri.log',
      'colibri.log',
      'colibri.log.1',
    ];

    expect(staleSessionLogs(names, 'colibri.log', 1)).toStrictEqual([
      '20261209_100000_colibri.log',
      '20261209_100000_colibri.log.1',
    ]);
  });

  it('should leave other logs and the plain release file alone', () => {
    const names = [
      '20261201_100000_rotkehlchen.log',
      '20261201_100000_rotki_web.log',
      'rotki_electron.log',
      'colibri.log',
      '20261202_100000_rotki_electron.log',
    ];

    expect(staleSessionLogs(names, 'rotki_electron.log', 0)).toStrictEqual(['20261202_100000_rotki_electron.log']);
  });
});
