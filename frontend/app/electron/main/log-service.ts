import type { App } from 'electron';
import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import * as util from 'node:util';
import { isLogLevelActive } from '@electron/main/log-level-severity';
import { LogManager } from '@electron/main/log-manager';
import { type LogRotationConfig, RotationTiming } from '@electron/main/log-rotation-config';
import { logLayout } from '@shared/develop-build';
import { LogLevel } from '@shared/log-level';
import { COLIBRI_LOG_FILENAME, pruneSessionLogs } from '@shared/session-log-name';

const ELECTRON_LOG_FILENAME = 'rotki_electron.log';
const CORE_LOG_FILENAME = 'rotkehlchen.log';
const LOG_DIR = 'logs';

// Console only: the log file stays plain so it remains greppable. NO_COLOR is honoured.
const ANSI_RESET = '\u{1B}[0m';
const LEVEL_COLORS: Record<LogLevel, string> = {
  [LogLevel.CRITICAL]: '\u{1B}[1;31m', // bold red
  [LogLevel.ERROR]: '\u{1B}[31m', // red
  [LogLevel.WARNING]: '\u{1B}[33m', // yellow
  [LogLevel.INFO]: '\u{1B}[32m', // green
  [LogLevel.DEBUG]: '\u{1B}[36m', // cyan
  [LogLevel.TRACE]: '\u{1B}[90m', // gray
};
// Colors for the source marker ([main]/[vue]/[starling]) on the console.
const SOURCE_COLORS: Record<string, string> = {
  '[main]': '\u{1B}[35m', // magenta
  '[vue]': '\u{1B}[34m', // blue
  '[starling]': '\u{1B}[95m', // bright magenta
};
const USE_COLOR = !process.env.NO_COLOR;

/**
 * Colorize a known leading source marker (": [main] ...", ": [vue] ...", etc.)
 * for the console. Unknown/absent markers are returned untouched.
 */
function colorizeSource(rest: string): string {
  for (const [tag, color] of Object.entries(SOURCE_COLORS)) {
    const prefix = `: ${tag}`;
    if (rest.startsWith(prefix))
      return `: ${color}${tag}${ANSI_RESET}${rest.slice(prefix.length)}`;
  }
  return rest;
}

export class LogService {
  readonly defaultLogDirectory: string;
  /** `rotki_electron.log`, or for a develop build this session's `<stamp>_rotki_electron.log`. */
  private readonly electronLogFile: string;
  private _logDirectory: string = this.getLogDirectory();
  private readonly logManager: LogManager;
  private currentLogLevel: LogLevel = LogLevel.INFO;
  private rotationConfig: LogRotationConfig = {
    maxFiles: 5,
    maxFileSize: 5 * 1024 * 1024,
    compressRotated: true,
    timing: RotationTiming.HYBRID,
    writeCountThreshold: 100,
    checkInterval: 60_000,
  };

  /**
   * The directory logs are actually written to. Follows `LOGDIR` and so can differ
   * from {@link defaultLogDirectory}. Anything pointing a user at their logs must
   * read this, not the platform default.
   */
  get logDirectory(): string {
    return this._logDirectory;
  }

  get electronLogPath(): string {
    return path.join(this.logDirectory, this.electronLogFile);
  }

  get coreProcessLogPath(): string {
    return path.join(this.logDirectory, CORE_LOG_FILENAME);
  }

  get colibriProcessLogFile(): string {
    return path.join(this.logDirectory, COLIBRI_LOG_FILENAME);
  }

  /**
   * Picks the log folder and file name for the build, and drops a develop build's oldest sessions.
   *
   * @remarks
   * `develop` is core's production rule (see `isDevelopBuild`), so a nightly's Electron and core
   * logs land in the same place.
   */
  constructor(app: App, develop: boolean) {
    const layout = logLayout(develop, ELECTRON_LOG_FILENAME);
    this.electronLogFile = layout.filename;
    app.setAppLogsPath(path.join(app.getPath('appData'), 'rotki', layout.directoryName));
    this.defaultLogDirectory = app.getPath('logs');
    this.logManager = new LogManager(this.logDirectory, this.electronLogFile, this.rotationConfig);
    this.updateLogDirectory();
    if (develop) {
      pruneSessionLogs(this.logDirectory, ELECTRON_LOG_FILENAME);
      pruneSessionLogs(this.logDirectory, COLIBRI_LOG_FILENAME);
    }
    this.logManager.initializeRotationTimer();
  }

  private getLogDirectory(): string {
    if (import.meta.env.VITE_DEV_LOGS) {
      return path.join(import.meta.dirname, '..', '..', LOG_DIR);
    }
    else {
      return this.defaultLogDirectory;
    }
  }

  /** Messages below this level are dropped rather than written. */
  setLogLevel(level: LogLevel): void {
    this.currentLogLevel = level;
  }

  /**
   * Get the current log level
   */
  getLogLevel(): LogLevel {
    return this.currentLogLevel;
  }

  /**
   * Configure log rotation settings
   */
  setRotationConfig(config: Partial<LogRotationConfig>): void {
    const oldTiming = this.rotationConfig.timing;
    this.rotationConfig = { ...this.rotationConfig, ...config };
    this.logManager.updateRotationConfig(this.rotationConfig);

    if (oldTiming !== this.rotationConfig.timing) {
      this.logManager.stopRotationTimer();
      this.logManager.initializeRotationTimer();
    }
  }

  /**
   * Check if a log level should be written based on the current log level
   */
  private shouldLog(level: LogLevel): boolean {
    return isLogLevelActive(level, this.currentLogLevel);
  }

  private getLogLevelString(level: LogLevel): string {
    return level.toUpperCase();
  }

  /**
   * Format the log message with arguments (similar to console.log behavior)
   */
  private formatMessage(...args: any[]): string {
    if (args.length === 0)
      return '';

    if (typeof args[0] === 'string' && args.length > 1) {
      return util.format(...args);
    }

    return args.map((arg) => {
      if (arg instanceof Error) {
        return `${arg.message}\n${arg.stack}`;
      }
      if (typeof arg === 'object') {
        try {
          return JSON.stringify(arg, null, 2);
        }
        catch {
          return String(arg);
        }
      }
      return String(arg);
    }).join(' ');
  }

  private outputToConsole(level: LogLevel, logMessage: string): void {
    /* eslint-disable no-console -- this is the console sink itself; every other path goes through the logger */
    const consoleMethodMap = new Map<LogLevel, (message: string) => void>([
      [LogLevel.DEBUG, console.debug],
      [LogLevel.INFO, console.log],
      [LogLevel.WARNING, console.warn],
      [LogLevel.ERROR, console.error],
      [LogLevel.CRITICAL, console.error],
      [LogLevel.TRACE, console.debug],
    ]);

    const consoleMethod = consoleMethodMap.get(level) ?? console.log;
    /* eslint-enable no-console -- back to the normal ban below this line */
    consoleMethod(logMessage);
  }

  /**
   * Core logging method
   */
  private writeLog(level: LogLevel, source: 'main' | 'forwarded', ...args: any[]): void {
    if (!this.shouldLog(level) || args.length === 0) {
      return;
    }

    try {
      this.logManager.incrementWriteCount();
      this.logManager.checkRotation();

      const timestamp = new Date(Date.now()).toISOString();
      const levelString = this.getLogLevelString(level);
      const message = this.formatMessage(...args);
      // Forwarded logs already carry their own marker, so only main's needs adding.
      const sourceTag = source === 'main' ? '[main] ' : '';
      const rest = `: ${sourceTag}${message}`;

      /* The file keeps the ISO timestamp and plain markers for later reading; stdout drops the
         timestamp, which the terminal already shows, and colours the badge and marker. */
      fs.appendFileSync(this.electronLogPath, `${timestamp} [${levelString}]${rest}\n`, { encoding: 'utf8' });

      if (USE_COLOR) {
        const badge = `${LEVEL_COLORS[level]}[${levelString}]${ANSI_RESET}`;
        this.outputToConsole(level, `${badge}${colorizeSource(rest)}`);
      }
      else {
        this.outputToConsole(level, `[${levelString}]${rest}`);
      }
    }
    catch {
      // Not much we can do if an error happens here.
    }
  }

  /**
   * Log debug message with printf-style formatting
   */
  debug(message?: any, ...optionalParams: any[]): void {
    this.writeLog(LogLevel.DEBUG, 'main', message, ...optionalParams);
  }

  /**
   * Log info message with printf-style formatting
   */
  info(message?: any, ...optionalParams: any[]): void {
    this.writeLog(LogLevel.INFO, 'main', message, ...optionalParams);
  }

  /**
   * Log warning message with printf-style formatting
   */
  warn(message?: any, ...optionalParams: any[]): void {
    this.writeLog(LogLevel.WARNING, 'main', message, ...optionalParams);
  }

  /**
   * Log error message with printf-style formatting
   */
  error(message?: any, ...optionalParams: any[]): void {
    this.writeLog(LogLevel.ERROR, 'main', message, ...optionalParams);
  }

  write(level: LogLevel, message?: any, ...optionalParams: any[]): void {
    this.writeLog(level, 'forwarded', message, ...optionalParams);
  }

  updateLogDirectory(logDirectory: string = this.getLogDirectory()): void {
    if (logDirectory && !fs.existsSync(logDirectory))
      fs.mkdirSync(logDirectory);
    this._logDirectory = logDirectory;
    this.logManager.updateLogDirectory(logDirectory);
  }
}
