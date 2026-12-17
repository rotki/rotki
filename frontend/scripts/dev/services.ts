import type { InstanceRuntime } from '../dev-instance/instance';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { platform } from 'node:os';
import path from 'node:path';
import process from 'node:process';
import { buildCargoEnv, STRAWBERRY_MISSING_WARNING } from '../../app/shared/cargo-env';
import { DEV_WEB_LOG_FILE_ENV, DEV_WEB_LOG_FILENAME } from '../../app/shared/dev-log-file';
import { isPortFree } from '../../app/shared/port-utils';
import { COLIBRI_LOG_FILENAME, pruneSessionLogs, sessionLogName } from '../../app/shared/session-log-name';
import { formatPort } from '../dev-instance/format';
import { DEFAULT_PORTS } from '../dev-instance/port-registry';
import { createDevLogger } from './logger';
import { getDebuggerPort, isUsingUvForPython } from './prerequisites';
import { startProcess } from './process-pool';
import { type StarlingDevEnv, startStarlingSupervisor } from './starling';

const logger = createDevLogger('dev:services');

const colors = {
  green: (msg: string) => `\u{1B}[32m${msg}\u{1B}[0m`,
  magenta: (msg: string) => `\u{1B}[35m${msg}\u{1B}[0m`,
} as const;

const PROXY = 'proxy';
const APP = 'app';

/**
 * Warm the rust builds a dev launch needs before either mode reaches its start
 * point, so a fresh worktree doesn't hit a cold compile at launch. Both modes
 * need both packages: starling supervises core and colibri in web mode exactly
 * as it does under electron. They share one Cargo invocation and target
 * directory, allowing their common dependencies to compile only once.
 *
 * The python deps are synced afterwards rather than concurrently: both stages
 * inherit stdio, and serializing keeps `uv sync`'s resolver output from being
 * interleaved into the middle of cargo's progress bars.
 */
export async function warmDevServices(): Promise<void> {
  await buildRustServices();
  await syncPythonDeps();
}

/**
 * Sync the backend deps from `uv.lock` before anything tries to launch python.
 * `--locked` errors instead of silently re-resolving when the lock is stale,
 * matching the `uv run --locked` the backend is actually started with - without
 * this, a fresh worktree (or a rebase that moved `uv.lock`) pays the resolve at
 * spawn time and can blow the readiness timeout.
 *
 * Only the uv path is synced. With a venv active, the deps are the developer's to
 * manage and `verifyBackendReady()` already checks the venv actually answers.
 */
async function syncPythonDeps(): Promise<void> {
  if (!isUsingUvForPython())
    return;
  logger.info('Syncing python deps (uv sync --locked)');
  await runCommand('uv', ['sync', '--locked'], path.join('..'));
}

async function buildRustServices(): Promise<void> {
  const packages = ['-p', 'colibri', '-p', 'starling'];
  logger.info(`Warming Rust services (cargo build --locked ${packages.join(' ')}) so the dev launch does not compile at startup; the first build may take a while`);
  const buildEnv = buildCargoEnv();
  if (buildEnv === null) {
    logger.warn(STRAWBERRY_MISSING_WARNING);
  }
  else if (buildEnv) {
    logger.info('Prioritizing Strawberry Perl on PATH for cargo build (vendored openssl)');
  }
  await runCargoBuild(path.join('..'), ['build', '--locked', ...packages], buildEnv ?? undefined);
}

/** `cargo` with the Colibri-compatible PATH shim applied by the caller. */
async function runCargoBuild(cwd: string, args: string[], env?: Record<string, string>): Promise<void> {
  await runCommand('cargo', args, cwd, env);
}

/**
 * Run a warm-up command to completion, inheriting stdio so its progress is
 * visible. `env` undefined inherits `process.env`; pass an explicit map (e.g.
 * colibri's Strawberry-Perl PATH shim) to override it.
 */
async function runCommand(cmd: string, args: string[], cwd: string, env?: Record<string, string>): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    const child = spawn(cmd, args, {
      cwd,
      stdio: 'inherit',
      shell: true,
      windowsHide: true,
      env: env ?? process.env,
    });
    child.on('exit', (code) => {
      if (code === 0)
        resolve();
      else
        reject(new Error(`${cmd} ${args.join(' ')} exited with code ${code}`));
    });
    child.on('error', reject);
  });
}

export interface DevServerOptions {
  noElectron: boolean;
  devPort?: number;
  backendEnv?: StarlingDevEnv;
  /** Extra env forwarded to the serve child (electron instance ports/data dir). */
  extraEnv?: Record<string, string>;
  onExit?: () => void;
}

export function startDevServer(opts: DevServerOptions): void {
  logger.info('Starting rotki dev mode');

  // --remote-debugging-port reaches the electron child only; serve.ts ignores it in web mode.
  const debuggerPort = opts.noElectron ? null : getDebuggerPort();
  const debuggerArgs = debuggerPort ? ` --remote-debugging-port=${debuggerPort}` : '';
  if (debuggerArgs)
    logger.info(`starting rotki with args:${debuggerArgs}`);

  const baseServeCmd = opts.noElectron ? 'pnpm run --filter rotki serve' : 'pnpm run --filter rotki electron:serve';
  // No `--` separator: cac in serve.ts would then read `--port` as positional and keep 8080.
  const serveCmd = opts.devPort !== undefined
    ? `${baseServeCmd} --port ${opts.devPort}`
    : baseServeCmd;

  const env = { ...opts.backendEnv, ...opts.extraEnv };
  const child = startProcess(`${serveCmd}${debuggerArgs}`, colors.magenta(APP), APP, [], {
    env: Object.keys(env).length > 0 ? env : undefined,
    // Only an electron window can act on a polite close and let starling stop the backends.
    windowed: !opts.noElectron,
  });

  child.on('exit', () => {
    logger.info('dev rotki process exited');
    opts.onExit?.();
  });
}

export function startDevProxy(env?: Record<string, string>): void {
  const portInfo = env?.PORT ? ` on port ${formatPort(env.PORT)}` : '';
  logger.info(`Starting dev-proxy${portInfo}`);
  startProcess('pnpm run --filter @rotki/dev-proxy serve', colors.green(PROXY), PROXY, [], { env });
}

export interface DevEnvironmentOptions {
  /** Port core starts probing from in web mode (`--web-port`). */
  webPort: number;
  /** Port colibri starts probing from in web mode. */
  colibriPort: number;
  noElectron: boolean;
  instance: InstanceRuntime | null;
  /** Whether to spawn the dev-proxy in front of the backend. */
  useProxy: boolean;
  onChildExit: () => void;
}

/**
 * Bring the backend tree up for web mode. starling supervises core and colibri
 * and fronts both behind its own proxy, so there is no readiness polling here:
 * the `start` control request it is driven with resolves only once the whole
 * tree is up. In instance mode every port starling binds (core, colibri, its own proxy and
 * mcp) comes from the reserved slot, so the slot owns them all.
 */
async function startBackendForMode(
  instance: InstanceRuntime | null,
  opts: DevEnvironmentOptions,
): Promise<{ backendEnv: StarlingDevEnv; corePort: number; devPort: number | undefined; webLogFile: string }> {
  const logDir = path.join(process.cwd(), 'logs');
  if (!fs.existsSync(logDir))
    fs.mkdirSync(logDir);
  // One file per session, named like the `<date>_<time>_rotkehlchen.log` core writes beside it.
  pruneSessionLogs(logDir, DEV_WEB_LOG_FILENAME);
  pruneSessionLogs(logDir, COLIBRI_LOG_FILENAME);
  const webLogFile = path.join(logDir, sessionLogName(DEV_WEB_LOG_FILENAME));

  if (opts.useProxy)
    await assertDevProxyPortFree(devProxyPort(instance));

  const { env, ports } = await startStarlingSupervisor({
    logDir,
    webLogFile,
    dataDir: instance?.dir,
    corePort: instance ? instance.ports.restApi : opts.webPort,
    colibriPort: instance ? instance.ports.colibri : opts.colibriPort,
    proxyPort: instance ? instance.ports.starlingProxy : DEFAULT_PORTS.starlingProxy,
    mcpPort: instance ? instance.ports.mcp : DEFAULT_PORTS.mcp,
    // The port is reserved up front, so it can be named before the proxy itself starts.
    coreUpstreamPort: opts.useProxy ? devProxyPort(instance) : undefined,
    // An instance owns its slot; otherwise a busy port walks up, as it did before starling.
    strictPorts: instance !== null,
  });
  return { backendEnv: env, corePort: ports.corePort, devPort: instance?.ports.dev, webLogFile };
}

function devProxyPort(instance: InstanceRuntime | null): number {
  return instance?.ports.proxy ?? DEFAULT_PORTS.proxy;
}

/**
 * starling is told the dev-proxy's port at launch, before the proxy has bound it,
 * and unlike starling's own ports it never walks upward. A leftover proxy from an
 * earlier run still holding the port would take the new one's place silently, still pointed at
 * that run's core, so every `/api/1/*` call would reach the wrong backend unreported. Refuse
 * instead.
 */
async function assertDevProxyPortFree(port: number): Promise<void> {
  if (await isPortFree(port, '127.0.0.1'))
    return;

  throw new Error(
    `The dev-proxy port ${formatPort(String(port))} is already in use, most likely by a dev-proxy `
    + 'from an earlier run. starling would forward every /api/1/* request to it instead of to this '
    + 'run\'s backend. Stop it, or start without the proxy (--no-proxy).',
  );
}

/**
 * Starts the premium dev-proxy between starling and core.
 *
 * @remarks
 * The chain is frontend to starling's proxy to dev-proxy to core, and only `/api/1/*` is routed
 * through it. starling stays the single renderer origin, so `VITE_BACKEND_URL` is untouched.
 */
function spawnProxyForBackend(instance: InstanceRuntime | null, corePort: number): void {
  startDevProxy({
    PORT: String(devProxyPort(instance)),
    BACKEND: `http://127.0.0.1:${corePort}`,
  });
}

/**
 * Starts the premium dev-proxy for the starling that Electron spawns itself.
 *
 * @remarks
 * That starling routes `/api/1/*` through this proxy once it is told the port below. The renderer
 * is handed starling's origin over IPC and has to keep it, so nothing here touches
 * `VITE_BACKEND_URL`.
 */
function spawnProxyForElectron(instance: InstanceRuntime | null): void {
  const backendPort = instance?.ports.restApi ?? DEFAULT_PORTS.restApi;
  startDevProxy({
    PORT: String(devProxyPort(instance)),
    BACKEND: `http://127.0.0.1:${backendPort}`,
  });
}

/**
 * Env handed to the electron child in instance mode. Electron spawns its own
 * backend + colibri, so it needs the instance's reserved ports and data dir to
 * bind there instead of the shared defaults. Returns undefined outside instance
 * mode, leaving electron on its default ports / configured data dir.
 */
function instanceEnvForElectron(instance: InstanceRuntime | null): Record<string, string> {
  if (!instance)
    return {};
  return {
    ROTKI_INSTANCE_CORE_PORT: String(instance.ports.restApi),
    ROTKI_INSTANCE_COLIBRI_PORT: String(instance.ports.colibri),
    ROTKI_INSTANCE_PROXY_PORT: String(instance.ports.starlingProxy),
    ROTKI_INSTANCE_MCP_PORT: String(instance.ports.mcp),
    ROTKI_INSTANCE_DATA_DIR: instance.dir,
  };
}

/**
 * Env for the electron child: the instance's ports when there is one, plus the
 * dev-proxy port when the proxy is on. That one is independent of instance mode,
 * since a plain `pnpm dev` can enable the proxy too.
 */
function envForElectron(instance: InstanceRuntime | null, useProxy: boolean): Record<string, string> | undefined {
  const env: Record<string, string> = { ...instanceEnvForElectron(instance) };
  if (useProxy)
    env.ROTKI_DEV_CORE_UPSTREAM_PORT = String(devProxyPort(instance));

  return Object.keys(env).length > 0 ? env : undefined;
}

/**
 * Points Vite at starling's proxy, the single origin the packaged renderer uses too.
 *
 * @remarks
 * The dev-proxy, when on, is upstream of starling and never visible here. Core answers
 * `/api/1/*` and colibri `/colibri/*`, and the CORS allowance starling passes both backends
 * covers the Vite origin.
 */
function pointFrontendAtBackend(backendEnv: StarlingDevEnv): void {
  process.env.VITE_BACKEND_URL = backendEnv.VITE_BACKEND_URL;
}

export async function startDevelopmentEnvironment(opts: DevEnvironmentOptions): Promise<void> {
  const { instance, noElectron, useProxy, onChildExit } = opts;

  let backendEnv: StarlingDevEnv | undefined;
  let devPort: number | undefined;
  let extraEnv: Record<string, string> | undefined;

  if (noElectron) {
    let corePort: number;
    let webLogFile: string;
    ({ backendEnv, corePort, devPort, webLogFile } = await startBackendForMode(instance, opts));
    pointFrontendAtBackend(backendEnv);
    // The Vite dev server writes the renderer's logs beside the backend's.
    extraEnv = { [DEV_WEB_LOG_FILE_ENV]: webLogFile };
    if (useProxy)
      spawnProxyForBackend(instance, corePort);
  }
  else {
    // Electron spawns its own backend, so an instance hands it reserved ports and a data dir.
    extraEnv = envForElectron(instance, useProxy);
    devPort = instance?.ports.dev;
    if (useProxy) {
      await assertDevProxyPortFree(devProxyPort(instance));
      spawnProxyForElectron(instance);
    }
  }

  startDevServer({ noElectron, devPort, backendEnv, extraEnv, onExit: onChildExit });

  // win32 has no readiness wait, so let hot-reload subscribers attach before the first compile.
  if (noElectron && platform() === 'win32') {
    await new Promise(resolve => setTimeout(resolve, 1_000));
  }
}
