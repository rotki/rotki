import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanInstance } from '../dev-instance/lifecycle';
import { resolveInstanceDir } from '../dev-instance/paths';
import { isAlive, isPortFree, processArgs, signalTree, spawnLauncher } from './processes';
import { type StartOptions, startSession } from './start';
import { stopSession } from './stop';
import { writeSession } from './store';

vi.mock('node:timers/promises', () => ({ setTimeout: async (ms: number) => new Promise(resolve => setTimeout(resolve, ms)) }));
vi.mock('./processes');
vi.mock('../dev-instance/lifecycle');
vi.mock('../dev-instance/port-probe', () => ({ pidForPort: () => 42 }));
vi.mock('../dev-instance/sidecar', () => ({ readMetadata: () => ({ portSlot: 1 }) }));
vi.mock('./store', { spy: true });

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
    vi.mocked(isPortFree).mockImplementation(async () => Date.now() - start > 60_000);
    vi.mocked(processArgs).mockImplementation(pid => pid === 42 ? resolveInstanceDir(owned ? session : 'other') : undefined);
    const stopping = stopSession(session, dir);
    await vi.advanceTimersByTimeAsync(61_000);
    await expect(stopping).resolves.toMatchObject({ session });
    expect(vi.mocked(signalTree).mock.calls).toEqual(owned ? [[42, 'SIGINT']] : []);
  });
});
