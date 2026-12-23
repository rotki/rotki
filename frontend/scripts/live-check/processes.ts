import { execFileSync, spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import process from 'node:process';
import { errorCode } from '../dev-instance/format';

const isWindows = os.platform() === 'win32';

export function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  }
  catch (error) {
    return errorCode(error) === 'EPERM';
  }
}

function readArgs(pid: number): string {
  const platform = os.platform();
  if (platform === 'linux')
    return fs.readFileSync(`/proc/${pid}/cmdline`, 'utf-8').split('\0').join(' ').trim();
  if (isWindows) {
    return execFileSync(
      'powershell',
      ['-NoProfile', '-Command', `(Get-CimInstance Win32_Process -Filter "ProcessId=${pid}").CommandLine`],
      { encoding: 'utf-8', windowsHide: true },
    ).trim();
  }
  return execFileSync('ps', ['-o', 'args=', '-p', String(pid)], { encoding: 'utf-8' }).trim();
}

/**
 * The command line of a running process, or undefined once it has exited.
 *
 * @remarks
 * A running process whose command line cannot be read gives an empty string, which no ownership
 * check accepts: when in doubt, the process is not ours to signal.
 */
export function processArgs(pid: number): string | undefined {
  if (!isAlive(pid))
    return undefined;
  try {
    return readArgs(pid);
  }
  catch {
    return '';
  }
}

/**
 * Signals a process and everything it started in its group.
 *
 * @remarks
 * The launcher is spawned detached, so on POSIX its pid is its process group and a negative pid
 * reaches the group. Windows has no groups: `taskkill /T` walks the parent-pid table instead, and
 * only its forced form works on a process without a window.
 */
export function signalTree(pid: number, signal: 'SIGINT' | 'SIGKILL'): void {
  if (isWindows) {
    spawnSync('taskkill', ['/pid', String(pid), '/T', ...(signal === 'SIGKILL' ? ['/F'] : [])], { windowsHide: true });
    return;
  }
  for (const target of [-pid, pid]) {
    try {
      process.kill(target, signal);
      return;
    }
    catch (error) {
      if (errorCode(error) !== 'ESRCH')
        throw error;
    }
  }
}

export interface LauncherOptions {
  frontendDir: string;
  args: string[];
  env: NodeJS.ProcessEnv;
  logFile: string;
}

/**
 * Starts `scripts/start-dev.ts` in a session of its own, with its output in `logFile`.
 *
 * @remarks
 * It runs on this Node with tsx as an import hook, not through pnpm or the tsx CLI, so the pid we
 * record is `start-dev.ts` itself and receives the stop signal. A pnpm whose version differs from
 * the workspace pin re-executes itself and the outer process stops passing signals on.
 */
export function spawnLauncher(opts: LauncherOptions): number {
  const out = fs.openSync(opts.logFile, 'a');
  try {
    const child = spawn(process.execPath, ['--import', 'tsx', 'scripts/start-dev.ts', ...opts.args], {
      cwd: opts.frontendDir,
      detached: true,
      env: opts.env,
      stdio: ['ignore', out, out],
      windowsHide: true,
    });
    if (child.pid === undefined)
      throw new Error('the launcher did not start');
    child.unref();
    return child.pid;
  }
  finally {
    fs.closeSync(out);
  }
}

/** Whether something accepts connections on `port` at `host`. */
export async function isListening(port: number, host: string): Promise<boolean> {
  return new Promise<boolean>((resolve) => {
    const socket = net.connect({ port, host });
    const finish = (listening: boolean): void => {
      socket.destroy();
      resolve(listening);
    };
    socket.setTimeout(300);
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(false));
    socket.once('error', () => finish(false));
  });
}

/** Vite may bind IPv6 only, and the backend services IPv4 only, so a port is free only on both. */
export async function isPortFree(port: number): Promise<boolean> {
  return !(await isListening(port, '127.0.0.1')) && !(await isListening(port, '::1'));
}

/** A port on 127.0.0.1 nothing listens on, from `from` upward. */
export async function findFreePort(from: number, to: number): Promise<number | undefined> {
  for (let port = from; port <= to; port++) {
    if (await isPortFree(port))
      return port;
  }
  return undefined;
}
