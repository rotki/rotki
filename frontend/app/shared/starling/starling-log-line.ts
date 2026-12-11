import { LogLevel } from '../log-level';

/**
 * starling's stderr carries its own tracing output and that of the processes it supervises:
 * `<ISO timestamp> [<service>]  <LEVEL> <target>: <msg>`, where the tag comes from each
 * service's timer (` [starling]` in crates/starling, ` [colibri]` in colibri/src/logging.rs),
 * sometimes with ANSI coloring around the timestamp and level. Lines in no such format (core's
 * Python warnings and tracebacks) come back with no level and no source.
 */
// Matches ANSI SGR sequences (ESC [ ... m) without embedding a control char in source.
const ANSI_PATTERN = new RegExp(`${String.fromCharCode(27)}\\[[0-9;]*m`, 'g');
const TRACING_LINE = /^\d{4}-\d{2}-\d{2}[T ][\d:.]+Z?(?:\s+\[([\w-]+)\])?\s+(TRACE|DEBUG|INFO|WARN|ERROR)\s+(.*)$/;
const TRACING_LEVELS: Record<string, LogLevel> = {
  TRACE: LogLevel.TRACE,
  DEBUG: LogLevel.DEBUG,
  INFO: LogLevel.INFO,
  WARN: LogLevel.WARNING,
  ERROR: LogLevel.ERROR,
};

/** The marker a line goes under when it names no service of its own. */
const DEFAULT_SOURCE = 'starling';

export interface StarlingLogLine {
  /** Undefined for a line in no tracing format, so the caller picks its own default. */
  level: LogLevel | undefined;
  /** The line for the log file: `[<service>] <text>`, without the duplicate timestamp. */
  message: string;
}

/**
 * Split one line of starling's stderr into its level and a message marked with the service that
 * wrote it, so a colibri line stays `[colibri]` rather than passing as starling's.
 */
export function parseStarlingLine(line: string): StarlingLogLine {
  const clean = line.replace(ANSI_PATTERN, '');
  const match = TRACING_LINE.exec(clean);
  if (!match)
    return { level: undefined, message: `[${DEFAULT_SOURCE}] ${clean}` };
  const [, source, level, text] = match;
  return { level: TRACING_LEVELS[level], message: `[${source ?? DEFAULT_SOURCE}] ${text}` };
}
