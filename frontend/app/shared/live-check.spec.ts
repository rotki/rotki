import { describe, expect, it } from 'vitest';
import {
  generateSessionName,
  isSessionName,
  logTail,
  ownershipProblem,
  pickFreshName,
  serviceUrls,
} from './live-check';

describe('generateSessionName', () => {
  it('should stamp the local start time and the random part', () => {
    expect(generateSessionName(new Date(2026, 11, 22, 9, 5, 7), 'A1B2')).toBe('lc-20261222-090507-a1b2');
  });

  it('should give a name isSessionName accepts', () => {
    expect(isSessionName(generateSessionName(new Date(2026, 0, 1, 0, 0, 0), 'beef'))).toBe(true);
  });
});

describe('isSessionName', () => {
  it('should reject a branch-style instance name', () => {
    expect(isSessionName('feat-live-check')).toBe(false);
  });

  it('should reject a name with a path in it', () => {
    expect(isSessionName('lc-20261222-090507-a1b2/../real')).toBe(false);
  });
});

describe('pickFreshName', () => {
  it('should skip names an instance already uses', () => {
    const names = ['lc-a', 'lc-b', 'lc-c'];
    const taken = new Set(['lc-a', 'lc-b']);

    expect(pickFreshName(() => names.shift() ?? 'unused', name => taken.has(name))).toBe('lc-c');
  });

  it('should give up instead of reusing an existing instance', () => {
    expect(pickFreshName(() => 'lc-same', () => true)).toBeUndefined();
  });
});

describe('ownershipProblem', () => {
  const checkout = '/work/rotki/.claude/worktrees/a';
  const session = 'lc-20261222-090507-a1b2c3';

  it('should allow a session started here whose launcher still runs it', () => {
    const launcherArgs = `node /home/u/.cache/pnpm/tsx/dist/cli.mjs scripts/start-dev.ts --web --instance ${session} --no-seed`;

    expect(ownershipProblem({ session, checkout, launcherArgs }, checkout)).toBeUndefined();
  });

  it('should allow a session whose launcher already exited', () => {
    expect(ownershipProblem({ session, checkout, launcherArgs: undefined }, checkout)).toBeUndefined();
  });

  it('should refuse a session started from another checkout', () => {
    expect(ownershipProblem({ session, checkout: '/work/rotki/.claude/worktrees/b', launcherArgs: undefined }, checkout))
      .toContain('/work/rotki/.claude/worktrees/b');
  });

  it('should refuse when the recorded pid now runs something else', () => {
    expect(ownershipProblem({ session, checkout, launcherArgs: '/usr/bin/firefox' }, checkout))
      .toBe('its recorded launcher pid now belongs to another process');
  });

  it('should refuse a launcher of a session whose name only starts the same', () => {
    const launcherArgs = `node cli.mjs scripts/start-dev.ts --instance ${session}0`;

    expect(ownershipProblem({ session, checkout, launcherArgs }, checkout)).toBeDefined();
  });

  it('should refuse a launcher it cannot read the command line of', () => {
    expect(ownershipProblem({ session, checkout, launcherArgs: '' }, checkout)).toBeDefined();
  });
});

describe('serviceUrls', () => {
  const ports = { dev: 13000, restApi: 13001, colibri: 13003, starlingProxy: 13004 };

  it('should address vite by localhost and the backend services by 127.0.0.1', () => {
    expect(serviceUrls(ports)).toStrictEqual({
      app: 'http://localhost:13000/',
      core: 'http://127.0.0.1:13001',
      starling: 'http://127.0.0.1:13004',
      colibri: 'http://127.0.0.1:13003',
    });
  });

  it('should add the devtools endpoint when a debugger port is given', () => {
    expect(serviceUrls(ports, 9333).cdp).toBe('http://127.0.0.1:9333');
  });
});

describe('logTail', () => {
  it('should keep the last non-empty lines', () => {
    expect(logTail('one\n\ntwo\nthree  \n', 2)).toStrictEqual(['two', 'three']);
  });
});
