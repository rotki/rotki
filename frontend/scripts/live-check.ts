import path from 'node:path';
import process from 'node:process';
import { cac } from 'cac';
import { LIVE_CHECK_MODES, type LiveCheckMode } from '../app/shared/live-check';
import { errorMessage } from './dev-instance/format';
import { getCurrentGitWorktree } from './dev-instance/git';
import { resolveInstanceDir } from './dev-instance/paths';
import { isAlive } from './live-check/processes';
import { startSession } from './live-check/start';
import { stopSession } from './live-check/stop';
import { listSessionNames, readSession } from './live-check/store';

/**
 * Starts and stops isolated dev instances for agents checking a change in the running app.
 *
 * stdout carries only the JSON result, so a caller can parse it; everything the dev scripts log
 * goes to stderr.
 */
const writeResult = process.stdout.write.bind(process.stdout);
process.stdout.write = process.stderr.write.bind(process.stderr);

const DEFAULT_TIMEOUT_MINUTES = 15;

function printJson(value: unknown): void {
  writeResult(`${JSON.stringify(value, null, 2)}\n`);
}

function fail(error: unknown): never {
  printJson({ error: errorMessage(error) });
  process.exit(1);
}

function checkoutRoot(): string {
  const root = getCurrentGitWorktree();
  if (!root)
    fail(new Error('run this from inside a rotki checkout'));
  return root;
}

function parseMode(value: unknown): LiveCheckMode {
  const mode = LIVE_CHECK_MODES.find(candidate => candidate === value);
  if (!mode)
    fail(new Error(`--mode must be one of ${LIVE_CHECK_MODES.join(', ')}`));
  return mode;
}

function parsePositive(value: unknown, flag: string): number | undefined {
  if (value === undefined)
    return undefined;
  const parsed = Number(value);
  if (!Number.isInteger(parsed) || parsed <= 0)
    fail(new Error(`${flag} must be a positive integer`));
  return parsed;
}

const cli = cac('live-check');

cli.command('start', 'Start a fresh isolated instance and print its URLs as JSON')
  .option('--mode <mode>', 'web (dev:web in a browser) or electron (pnpm dev, with CDP)', { default: 'web' })
  .option('--seed', 'Copy the real rotki data dir (real profiles included) into the instance', { default: false })
  .option('--timeout <minutes>', 'How long to wait for every service to answer', { default: DEFAULT_TIMEOUT_MINUTES })
  .option('--debugger-port <port>', 'Electron CDP port (default: a free one in 9300-9399)')
  .option('--no-isolate-userdata', 'Electron on Linux: share the dev userData dir instead of a throwaway one')
  .action(async (options: { mode: string; seed: boolean; timeout: unknown; debuggerPort?: unknown; isolateUserdata: boolean }) => {
    try {
      printJson(await startSession(path.join(checkoutRoot(), 'frontend'), checkoutRoot(), {
        mode: parseMode(options.mode),
        seed: options.seed,
        timeoutMinutes: parsePositive(options.timeout, '--timeout') ?? DEFAULT_TIMEOUT_MINUTES,
        debuggerPort: parsePositive(options.debuggerPort, '--debugger-port'),
        isolateUserData: options.isolateUserdata,
      }));
    }
    catch (error) {
      fail(error);
    }
  });

cli.command('stop <session>', 'Stop a session this checkout started and remove what it created')
  .option('--dry-run', 'Print what would be stopped and removed, change nothing')
  .option('--keep-instance', 'Keep the instance data dir (remove it later with dev:web --clean)')
  .action(async (session: string, options: { dryRun?: boolean; keepInstance?: boolean }) => {
    try {
      printJson(await stopSession(session, checkoutRoot(), options));
    }
    catch (error) {
      fail(error);
    }
  });

cli.command('list', 'List live-check sessions as JSON')
  .action(() => {
    printJson(listSessionNames().map((session) => {
      const record = readSession(session);
      if (!record)
        return { session, error: 'unreadable session record' };
      return {
        session,
        mode: record.mode,
        checkout: record.checkout,
        pid: record.pid,
        running: isAlive(record.pid),
        slot: record.slot,
        instanceDir: resolveInstanceDir(session),
        startedAt: record.startedAt,
      };
    }));
  });

cli.help();
cli.parse(process.argv, { run: false });
if (!cli.matchedCommand) {
  cli.outputHelp();
  process.exit(cli.args.length > 0 ? 1 : 0);
}
await cli.runMatchedCommand();
