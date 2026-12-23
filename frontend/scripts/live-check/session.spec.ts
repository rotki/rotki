import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import process from 'node:process';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { isSameProcess } from '../../app/shared/process-identity';
import { cleanInstance } from '../dev-instance/lifecycle';
import { resolveInstanceDir } from '../dev-instance/paths';
import { portLockFile, reservePort } from './port-lock';
import { isAlive, isPortFree, processArgs, signalTree, spawnLauncher } from './processes';
import { type StartOptions, startSession } from './start';
import { stopSession } from './stop';
import { childrenFile, writeSession } from './store';

vi.mock('node:timers/promises', () => ({ setTimeout: async (ms: number) => new Promise(resolve => setTimeout(resolve, ms)) }));
vi.mock('./processes');
vi.mock('../dev-instance/lifecycle');
vi.mock('../dev-instance/port-probe', () => ({ pidForPort: () => 42 }));
vi.mock('../dev-instance/sidecar', () => ({ readMetadata: () => ({ portSlot: 1 }) }));
vi.mock('./store', { spy: true });
vi.mock('../../app/shared/process-identity', async importOriginal => ({
  ...await importOriginal<typeof import('../../app/shared/process-identity')>(),
  isSameProcess: vi.fn(),
}));

/** A CDP `/json/list` that lists `appUrl` as a page, and an empty 200 for every other URL. */
function serveCdpFor(appUrl: string): void {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => url.endsWith('/json/list')
    ? Response.json([{ type: 'page', url: appUrl }])
    : new Response()));
}

describe('live-check lifecycle', () => {
  const options: StartOptions = { mode: 'web', seed: true, timeoutMinutes: 1, isolateUserData: false };
  let dir: string;

  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'live-check-test-'));
    vi.stubEnv('ROTKI_DEV_INSTANCES_DIR', dir);
    vi.stubGlobal('fetch', vi.fn(async () => new Response()));
    vi.mocked(spawnLauncher).mockReturnValue(123);
    vi.mocked(isPortFree).mockResolvedValue(true);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.resetAllMocks();
    fs.rmSync(dir, { recursive: true, force: true });
  });

  it.each([[65536, 'between'], [9300, 'already in use']] as const)('should reject unavailable debugger port %i before launch', async (debuggerPort, message) => {
    vi.mocked(isPortFree).mockResolvedValue(false);
    await expect(startSession(dir, dir, { ...options, mode: 'electron', debuggerPort })).rejects.toThrow(message);
    expect(spawnLauncher).not.toHaveBeenCalled();
  });

  it('should stop the detached launcher if the initial record write fails', async () => {
    vi.mocked(writeSession).mockImplementationOnce(() => {
      throw new Error('disk full');
    });
    vi.mocked(isAlive).mockReturnValueOnce(true).mockReturnValue(false);
    await expect(startSession(dir, dir, options)).rejects.toThrow('disk full');
    expect(signalTree).toHaveBeenCalledWith(123, 'SIGINT');
    expect(cleanInstance).toHaveBeenCalledOnce();
  });

  it('should report an empty instance when the requested seed was unavailable', async () => {
    const result = await startSession(dir, dir, options);
    expect(result.instance.seeded).toBe(false);
  });

  it.each([true, false])('should signal a leftover listener only for its own instance (owned=%s)', async (owned) => {
    const { session } = await startSession(dir, dir, options);
    vi.useFakeTimers();
    const start = Date.now();
    // The launcher is dead, so stop goes straight to the leftovers; they release within their grace.
    vi.mocked(isPortFree).mockImplementation(async () => Date.now() - start > 15_000);
    vi.mocked(processArgs).mockImplementation(pid => pid === 42 ? resolveInstanceDir(owned ? session : 'other') : undefined);
    const stopping = stopSession(session, dir);
    await vi.advanceTimersByTimeAsync(61_000);
    await expect(stopping).resolves.toMatchObject({ session });
    expect(vi.mocked(signalTree).mock.calls).toEqual(owned ? [[42, 'SIGINT']] : []);
  });

  describe('debugger port', () => {
    const electron: StartOptions = { ...options, mode: 'electron' };

    beforeEach(() => {
      // Only this test process counts as running, so a lock it took is live.
      vi.mocked(isAlive).mockImplementation(pid => pid === process.pid);
      serveCdpFor('http://localhost:13000/#/user/login');
    });

    it('should refuse a second electron session from the same checkout', async () => {
      const first = await startSession(dir, dir, electron);
      vi.mocked(isAlive).mockImplementation(pid => pid === process.pid || pid === 123);

      await expect(startSession(dir, dir, electron)).rejects.toThrow(`electron session ${first.session} already runs`);
      expect(spawnLauncher).toHaveBeenCalledOnce();
    });

    it('should admit only one concurrent Electron start per checkout', async () => {
      vi.mocked(isAlive).mockImplementation(pid => pid === process.pid || pid === 123);
      const results = await Promise.allSettled([startSession(dir, dir, electron), startSession(dir, dir, electron)]);

      expect(results.filter(result => result.status === 'fulfilled')).toHaveLength(1);
      expect(results.find(result => result.status === 'rejected')?.reason.message).toContain('already runs');
      expect(spawnLauncher).toHaveBeenCalledOnce();
      expect(fs.existsSync(portLockFile(9301))).toBe(false);
    });

    it('should give a second session the next port while the first holds its reservation', async () => {
      expect(reservePort(9300, 'lc-20261223-000000-aaaaaa')).toEqual({ reserved: true });

      const result = await startSession(dir, dir, electron);

      expect(result.urls.cdp).toBe('http://127.0.0.1:9301');
      expect(vi.mocked(spawnLauncher).mock.calls[0][0].env.DEBUGGER_PORT).toBe('9301');
      expect(JSON.parse(fs.readFileSync(portLockFile(9300), 'utf-8'))).toMatchObject({ session: 'lc-20261223-000000-aaaaaa' });
    });

    it('should refuse an explicit port another session reserved, before launch', async () => {
      reservePort(9300, 'lc-20261223-000000-aaaaaa');

      await expect(startSession(dir, dir, { ...electron, debuggerPort: 9300 }))
        .rejects
        .toThrow('reserved by live-check session lc-20261223-000000-aaaaaa');
      expect(spawnLauncher).not.toHaveBeenCalled();
    });

    it('should reclaim a reservation whose session is gone', async () => {
      fs.writeFileSync(portLockFile(9300), JSON.stringify({ session: 'lc-20261223-000000-dead00', owner: 999_999 }));

      const result = await startSession(dir, dir, electron);

      expect(result.urls.cdp).toBe('http://127.0.0.1:9300');
    });

    it('should release the reservation when the session stops', async () => {
      const { session } = await startSession(dir, dir, electron);
      expect(fs.existsSync(portLockFile(9300))).toBe(true);

      await stopSession(session, dir);

      expect(fs.existsSync(portLockFile(9300))).toBe(false);
    });

    it('should not report ready while the CDP port serves another session\'s app', async () => {
      serveCdpFor('http://localhost:13010/#/user/login');
      let running = true;
      vi.mocked(isAlive).mockImplementation(pid => pid === process.pid || (pid === 123 && running));
      vi.mocked(signalTree).mockImplementation(() => {
        running = false;
      });

      await expect(startSession(dir, dir, { ...electron, timeoutMinutes: 0.0005 }))
        .rejects
        .toThrow('timed out waiting for http://127.0.0.1:9300/json/list');
      expect(fs.existsSync(portLockFile(9300))).toBe(false);
    });
  });

  it('should stop a recorded child before it opens a port', async () => {
    const { session } = await startSession(dir, dir, options);
    fs.writeFileSync(childrenFile(session), JSON.stringify({ pid: 77, name: 'app', startTime: '1000' }));
    let running = true;
    vi.mocked(isAlive).mockImplementation(pid => pid === 77 && running);
    vi.mocked(isSameProcess).mockReturnValue(true);
    vi.mocked(signalTree).mockImplementation(() => {
      running = false;
    });

    await stopSession(session, dir);
    expect(signalTree).toHaveBeenCalledWith(77, 'SIGINT');
  });

  it.each([true, false])('should force kill only a child still owned after the grace period (reused=%s)', async (reused) => {
    const { session } = await startSession(dir, dir, options);
    fs.writeFileSync(childrenFile(session), JSON.stringify({ pid: 77, name: 'app', startTime: '1000' }));
    vi.useFakeTimers();
    const start = Date.now();
    let running = true;
    vi.mocked(isAlive).mockImplementation(pid => pid === 77 && running);
    vi.mocked(isSameProcess).mockImplementation(() => !reused || Date.now() - start < 5000);
    vi.mocked(isPortFree).mockImplementation(async () => Date.now() - start > 21_000);
    vi.mocked(signalTree).mockImplementation((_, signal) => {
      if (signal === 'SIGKILL')
        running = false;
    });

    const stopping = stopSession(session, dir);
    await vi.advanceTimersByTimeAsync(25_000);
    await stopping;
    expect(vi.mocked(signalTree).mock.calls).toEqual(reused ? [[77, 'SIGINT']] : [[77, 'SIGINT'], [77, 'SIGKILL']]);
  });

  it('should stop a recorded child that outlived the launcher, and leave unrelated listeners alone', async () => {
    const { session } = await startSession(dir, dir, options);
    fs.writeFileSync(childrenFile(session), [
      JSON.stringify({ pid: 77, name: 'app', startTime: '1000' }),
      JSON.stringify({ pid: 88, name: 'reused', startTime: '2000' }),
    ].join('\n'));
    const alive = new Set([77, 88]);
    vi.mocked(isAlive).mockImplementation(pid => alive.has(pid));
    vi.mocked(isSameProcess).mockImplementation(child => child.pid === 77);
    // Port 42's holder is Vite of some other stack: its command line names no instance dir.
    vi.mocked(processArgs).mockImplementation(pid => pid === 42 ? 'node vite --port 13000' : undefined);
    vi.mocked(signalTree).mockImplementation((pid) => {
      alive.delete(pid);
    });
    vi.mocked(isPortFree).mockImplementation(async () => !alive.has(77));

    await expect(stopSession(session, dir)).resolves.toMatchObject({ session, forced: false });
    expect(vi.mocked(signalTree).mock.calls).toEqual([[77, 'SIGINT']]);
    expect(fs.existsSync(childrenFile(session))).toBe(false);
  });
});
