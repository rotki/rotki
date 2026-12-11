import path from 'node:path';
import process from 'node:process';
import { appendDevWebLogSync } from '../../app/shared/dev-log-file';
import { LogLevel } from '../../app/shared/log-level';
import { selectPort } from '../../app/shared/port-utils';
import { buildStarlingInvocation, SHUTDOWN_GRACE_SECS, type StarlingBackendOptions } from '../../app/shared/starling/starling-args';
import { requestStarlingStart, spawnStarling, stopStarling } from '../../app/shared/starling/starling-launch';
import { parseStarlingLine } from '../../app/shared/starling/starling-log-line';
import { StarlingRpc } from '../../app/shared/starling/starling-rpc';
import { createDevLogger, formatDevLine } from './logger';
import { registerShutdownHook } from './process-pool';

const logger = createDevLogger('dev:starling');

/** The level web dev runs the backend services at, the default Electron dev runs at too. */
const DEV_LOG_LEVEL = LogLevel.DEBUG;

/**
 * Reports a starling event, raising only a crash to an error.
 *
 * @remarks
 * Startup problems surface through the `start` request instead, which does not resolve until the
 * whole tree is up. What reaches here arrives afterwards, so a crash is the only event that says
 * something has gone wrong.
 */
function logStarlingEvent(method: string): void {
  if (method === 'event.crashed')
    logger.error('a backend service crashed, see the starling output above');
  else
    logger.info(`starling event: ${method}`);
}

const API_HOST = '127.0.0.1';

/** How long `stop` may take: starling only answers once the tree is down. */
const STOP_REQUEST_TIMEOUT_MS = SHUTDOWN_GRACE_SECS * 1000;

export interface StarlingDevOptions {
  logDir: string;
  /** This session's `rotki_web.log`, which keeps starling's stderr beside the backend's logs. */
  webLogFile: string;
  dataDir?: string;
  /** Port core binds, or starts probing from when `strictPorts` is false. */
  corePort: number;
  /** Port colibri binds, or starts probing from when `strictPorts` is false. */
  colibriPort: number;
  /** Port starling's reverse proxy binds, or starts probing from. */
  proxyPort: number;
  /** Port starling's MCP server binds, or starts probing from. */
  mcpPort: number;
  /**
   * Port of the premium dev-proxy, when it is enabled. starling forwards
   * `/api/1/*` there instead of straight to core, so the proxy can serve locally
   * built premium components without the renderer changing origin.
   */
  coreUpstreamPort?: number;
  /**
   * Bind the given ports exactly rather than probing upward. Set for
   * `--instance` runs, which reserve a slot and must land on it.
   */
  strictPorts: boolean;
}

export interface StarlingDevEnv {
  /** The single origin the renderer talks to: starling's reverse proxy. */
  VITE_BACKEND_URL: string;
}

/** What starling resolved, for callers that need to reach a backend directly. */
export interface StarlingDevPorts {
  /** The port core actually bound, after any probing. */
  corePort: number;
}

/**
 * Start the backend tree the same way Electron does: spawn the starling
 * supervisor, then drive the first bring-up with a `start` request over its
 * stdio control channel. starling spawns and supervises core and colibri, and
 * fronts both behind its reverse proxy, so web dev reaches them through one
 * origin exactly as the desktop app does.
 *
 * The `start` request is the readiness gate: it resolves only once the whole
 * tree is up, so there is nothing here to poll.
 *
 * Under `strictPorts` a slot has reserved every port already, so each is bound exactly and the
 * start fails if something else holds it, rather than drifting onto a neighbouring instance's.
 */
export async function startStarlingSupervisor(
  options: StarlingDevOptions,
): Promise<{ env: StarlingDevEnv; ports: StarlingDevPorts }> {
  const taken = new Set<number>();
  const resolve = async (port: number): Promise<number> => {
    if (options.strictPorts) {
      taken.add(port);
      return port;
    }
    let candidate = await selectPort(port, API_HOST);
    // `selectPort` closes its probe before returning, so converging start values collide.
    while (taken.has(candidate))
      candidate = await selectPort(candidate + 1, API_HOST);
    taken.add(candidate);
    return candidate;
  };

  const corePort = await resolve(options.corePort);
  const colibriPort = await resolve(options.colibriPort);
  const proxyPort = await resolve(options.proxyPort);
  const mcpPort = await resolve(options.mcpPort);

  const backendOptions: StarlingBackendOptions = {
    logDirectory: options.logDir,
    ...(options.dataDir ? { dataDirectory: options.dataDir } : {}),
  };

  const invocation = buildStarlingInvocation({
    isDev: true,
    corePort,
    colibriPort,
    mcpPort,
    proxyPort,
    coreUpstreamPort: options.coreUpstreamPort,
    apiHost: API_HOST,
    logsDir: options.logDir,
    options: backendOptions,
    // Set only for a dev server started earlier in this tree; undefined allows `localhost:*`.
    devServerUrl: process.env.VITE_DEV_SERVER_URL,
    // The dev scripts run from `frontend`, so the default two levels up would land above the repo.
    repoRoot: path.resolve(process.cwd(), '..'),
  });

  const upstreamNote = options.coreUpstreamPort === undefined
    ? ''
    : `, /api/1/* via dev-proxy ${options.coreUpstreamPort}`;
  logger.info(
    `Starting starling supervisor (proxy on ${proxyPort}, core ${corePort}, colibri ${colibriPort}${upstreamNote})`,
  );

  const rpc = new StarlingRpc({ warn: message => logger.warn(message) }, logStarlingEvent);

  const { child, exited } = spawnStarling({
    invocation,
    rpc,
    /* starling's stderr also carries core's and colibri's startup output. The terminal shows it,
       and `rotki_web.log` keeps it beside their log files, as `rotki_electron.log` does. */
    onStderr: (line) => {
      process.stdout.write(`${formatDevLine('starling', line)}\n`);
      // A line with no level of its own takes the run's, as Electron writes it at its current one.
      const { level, message } = parseStarlingLine(line);
      appendDevWebLogSync(options.webLogFile, { level: level ?? DEV_LOG_LEVEL, message });
    },
  });

  child.on('error', error => logger.error(`failed to spawn starling: ${error.message}`));

  let stopping = false;
  registerShutdownHook(async () => {
    if (stopping || child.exitCode !== null)
      return;
    stopping = true;
    // The teardown rule lives in `stopStarling`, which waits out the reaping of core and colibri.
    await stopStarling({
      child,
      exited,
      logger: { debug: message => logger.info(message), warn: message => logger.warn(message) },
      rpc,
      stopTimeoutMs: STOP_REQUEST_TIMEOUT_MS,
    });
  });

  // Dying before `start` replies rejects the request below; dying later needs reporting here.
  exited.then(({ code, signal }) => {
    if (!stopping)
      logger.error(`starling exited unexpectedly (code: ${code}, signal: ${signal})`);
  }).catch(() => undefined);

  try {
    await requestStarlingStart(rpc, backendOptions, DEV_LOG_LEVEL);
  }
  catch (error) {
    child.kill('SIGKILL');
    const reason = error instanceof Error ? error.message : String(error);
    throw new Error(`starling failed to bring up the backend services: ${reason}`);
  }

  const proxyOrigin = `http://${API_HOST}:${proxyPort}`;
  logger.info(`backend services ready behind ${proxyOrigin}`);
  return {
    env: { VITE_BACKEND_URL: proxyOrigin },
    ports: { corePort },
  };
}
