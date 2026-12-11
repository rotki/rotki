import { DEV_WEB_LOG_EVENT } from '@shared/dev-web-log';
import { LogLevel } from '@shared/log-level';
import { checkIfDevelopment, startPromise } from '@shared/utils';
import consola, { type LogLevel as ConsolaLogLevel, LogLevels, type LogObject } from 'consola';
import { IndexedDb } from '@/modules/core/common/helpers/indexed-db';
import { demoteCancellations } from '@/modules/core/common/logging/demote-cancellations';
import { useInterop } from '@/modules/shell/app/use-electron-interop';

const isDevelopment = checkIfDevelopment();

export function getDefaultLogLevel(): LogLevel {
  return isDevelopment ? LogLevel.DEBUG : LogLevel.CRITICAL;
}

function getDefaultFrontendLogLevel(): ConsolaLogLevel {
  return isDevelopment ? LogLevels.debug : LogLevels.silent;
}

const mapping = {
  [LogLevel.CRITICAL]: LogLevels.silent,
  [LogLevel.DEBUG]: LogLevels.debug,
  [LogLevel.ERROR]: LogLevels.error,
  [LogLevel.INFO]: LogLevels.info,
  [LogLevel.TRACE]: LogLevels.trace,
  [LogLevel.WARNING]: LogLevels.warn,
};

function mapToFrontendLogLevel(logLevel?: LogLevel): ConsolaLogLevel {
  if (!logLevel)
    return getDefaultFrontendLogLevel();

  return mapping[logLevel] ?? getDefaultLogLevel();
}

consola.level = getDefaultFrontendLogLevel();

function getMessage(logObj: LogObject): string {
  const type = logObj.type === 'log' ? '' : logObj.type;
  const tag = logObj.tag || '';
  const badge = tag ? `${type}: ${tag}` : type;

  return `${logObj.date.toLocaleString()} :: ${badge} :: ${logObj.args.join(' ')}`;
}

/** The shape both log files take: `rotki_electron.log` over IPC, `rotki_web.log` over HMR. */
function getLogFileMessage(logObj: LogObject): { level: LogLevel; message: string } {
  const levelMap: Record<string, LogLevel> = {
    debug: LogLevel.DEBUG,
    error: LogLevel.ERROR,
    fatal: LogLevel.CRITICAL,
    info: LogLevel.INFO,
    log: LogLevel.INFO,
    success: LogLevel.INFO,
    trace: LogLevel.TRACE,
    warn: LogLevel.WARNING,
    warning: LogLevel.WARNING,
  };

  const level = levelMap[logObj.type] ?? LogLevel.INFO;
  const tag = logObj.tag ? `[${logObj.tag}] ` : '';
  const message = `[vue] ${tag}${logObj.args.join(' ')}`;

  return { level, message };
}

const { isPackaged, logToFile } = useInterop();

if (isPackaged) {
  consola.addReporter({
    log(logObj) {
      const { level, message } = getLogFileMessage(logObj);
      logToFile(level, message);
    },
  });
}
else {
  const loggerDb = new IndexedDb('db', 1, 'logs');
  consola.addReporter({
    log(logObj): void {
      startPromise(loggerDb.add({
        message: getMessage(logObj),
      }));
    },
  });

  // Dev web only: `import.meta.hot` is undefined in a production build.
  const hot = import.meta.hot;
  if (hot) {
    consola.addReporter({
      log(logObj): void {
        hot.send(DEV_WEB_LOG_EVENT, getLogFileMessage(logObj));
      },
    });
  }
}

consola.error = demoteCancellations(consola.error, consola.debug);
consola.warn = demoteCancellations(consola.warn, consola.debug);

function setLevel(level?: LogLevel): void {
  consola.level = mapToFrontendLogLevel(level);
}

export { consola as logger, setLevel };
