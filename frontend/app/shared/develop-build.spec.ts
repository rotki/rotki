import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { isDevelopBuild, logLayout, userDataPath } from './develop-build';

describe('isDevelopBuild', () => {
  it.each([
    ['1.44.4'],
    ['1.45.0'],
    ['1.45.0rc1'],
  ])('should treat a packaged release tag %s as production', (version) => {
    expect(isDevelopBuild({ packaged: true, version })).toBe(false);
  });

  it.each([
    ['1.44.4.dev20261211', 'a dev-builds workflow nightly'],
    ['1.44.4.dev12+gabc1234', 'a setuptools-scm build'],
    ['1.44.4.dev0', 'a bare dev segment'],
  ])('should treat a packaged %s (%s) as develop', (version) => {
    expect(isDevelopBuild({ packaged: true, version })).toBe(true);
  });

  it('should treat a run from source as develop whatever its version', () => {
    expect(isDevelopBuild({ packaged: false, version: '1.44.4' })).toBe(true);
  });

  it('should not mistake "dev" elsewhere in a version for a dev segment', () => {
    expect(isDevelopBuild({ packaged: true, version: '1.44.4+devbox' })).toBe(false);
  });
});

describe('userDataPath', () => {
  const releaseUserData = path.join('home', 'user', '.config', 'rotki');

  it('should keep a release on Electron\'s default user data folder', () => {
    expect(userDataPath(isDevelopBuild({ packaged: true, version: '1.44.4' }), releaseUserData)).toBe(releaseUserData);
  });

  it('should give a nightly its own folder apart from the release\'s', () => {
    expect(userDataPath(isDevelopBuild({ packaged: true, version: '1.44.4.dev20261211' }), releaseUserData))
      .toBe(path.join(releaseUserData, 'develop_userdata'));
  });

  it('should give a run from source its own folder too', () => {
    expect(userDataPath(isDevelopBuild({ packaged: false, version: '1.44.4' }), releaseUserData))
      .toBe(path.join(releaseUserData, 'develop_userdata'));
  });
});

describe('logLayout', () => {
  const startedAt = new Date(2026, 11, 11, 11, 59, 23);

  it('should keep a release on the plain name in logs', () => {
    expect(logLayout(false, 'rotki_electron.log', startedAt)).toStrictEqual({
      directoryName: 'logs',
      filename: 'rotki_electron.log',
    });
  });

  it('should give a develop build a per-session name in develop_logs', () => {
    expect(logLayout(true, 'rotki_electron.log', startedAt)).toStrictEqual({
      directoryName: 'develop_logs',
      filename: '20261211_115923_rotki_electron.log',
    });
  });

  it('should pick the layout from the version end to end', () => {
    const layoutFor = (version: string): string =>
      logLayout(isDevelopBuild({ packaged: true, version }), 'rotki_electron.log', startedAt).directoryName;

    expect(layoutFor('1.44.4')).toBe('logs');
    expect(layoutFor('1.44.4.dev20261211')).toBe('develop_logs');
  });
});
